"""聊天记录导入接口：上传截图 -> 后台识别与抽取 -> 查询进度。

流程分两步，原因是 uni.uploadFile 一次只能传一个文件：
    1. 前端逐张上传，全部落到同一个「暂存任务」里
    2. 传完调用 /jobs/{id}/start 才开始后台识别

识别放后台的原因：每张截图要调用一次图像理解（约 1.5-2 秒），
再叠加两次文本抽取，10 张就要 20 秒以上，同步接口会让界面卡死。
"""
from __future__ import annotations

import logging

import asyncio
import uuid
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile, status

from app.api.deps import current_user
from app.config import get_settings
from app.db import session_scope
from app.models import ImportJob, Persona, User
from app.services import importer, persona as persona_svc

router = APIRouter(prefix='/persona/import', tags=['persona-import'])
settings = get_settings()

MAX_FILES = 60
#: 单张体积上限。手机「滚动截屏」的长图可达十几 MB，这里放到 32MB；
#: 真正送模型前会先切片压缩，所以大图不会带来额外的模型开销。
MAX_BYTES = 32 * 1024 * 1024
ALLOWED_EXT = {'.jpg', '.jpeg', '.png', '.webp'}

#: 已上传但尚未开始识别的文件登记表：job_id -> [路径]
_staging: dict[int, list[str]] = {}
#: 保存后台任务引用，防止被垃圾回收中断
_tasks: set[asyncio.Task] = set()


def _user_dir(user_id: int, persona_id: int) -> Path:
    d = Path(settings.upload_dir) / f'u{user_id}' / f'p{persona_id}'
    d.mkdir(parents=True, exist_ok=True)
    return d


@router.post('/upload')
async def upload_screenshots(
    persona_id: int = Form(...),
    job_id: int | None = Form(default=None),
    files: list[UploadFile] = File(...),
    user: User = Depends(current_user),
) -> dict:
    """上传一张或多张截图到暂存区。不传 job_id 则新建一个暂存任务。"""
    p = persona_svc.get_persona(user.id, persona_id)
    if not p:
        raise HTTPException(status.HTTP_404_NOT_FOUND, '人格不存在')
    if not files:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, '没有选择文件')

    if job_id:
        with session_scope() as db:
            j = db.query(ImportJob).filter(
                ImportJob.id == job_id, ImportJob.user_id == user.id
            ).first()
            if not j:
                raise HTTPException(status.HTTP_404_NOT_FOUND, '任务不存在')
            if j.status not in ('pending', 'running'):
                raise HTTPException(status.HTTP_400_BAD_REQUEST, '该任务已结束，请新建')
        paths = _staging.setdefault(job_id, [])
    else:
        job_id = importer.create_job(user.id, persona_id, filename='', fmt='screenshot')
        with session_scope() as db:
            j = db.get(ImportJob, job_id)
            j.status = 'pending'
            j.stage = '等待上传完成'
        paths = _staging.setdefault(job_id, [])

    if len(paths) + len(files) > MAX_FILES:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f'一次最多 {MAX_FILES} 张')

    updir = _user_dir(user.id, persona_id)
    for f in files:
        ext = Path(f.filename or '').suffix.lower()
        if ext not in ALLOWED_EXT:
            raise HTTPException(status.HTTP_400_BAD_REQUEST,
                                f'不支持的格式 {ext or "(无扩展名)"}，仅支持 jpg / png / webp')
        data = await f.read()
        if len(data) > MAX_BYTES:
            raise HTTPException(status.HTTP_400_BAD_REQUEST,
                                f'{f.filename} 超过 {MAX_BYTES // 1024 // 1024}MB，请压缩后重试')
        dest = updir / f'{uuid.uuid4().hex[:12]}{ext}'
        dest.write_bytes(data)
        paths.append(str(dest))

    total = len(paths)
    with session_scope() as db:
        j = db.get(ImportJob, job_id)
        j.filename = f'{total} 张截图'
        j.total_messages = total
        j.stage = f'已上传 {total} 张，等待开始识别'

    return {'job_id': job_id, 'persona_id': persona_id,
            'uploaded': len(paths), 'pending': total}


@router.post('/jobs/{job_id}/start')
async def start_job(job_id: int, user: User = Depends(current_user)) -> dict:
    """开始后台识别。"""
    with session_scope() as db:
        j = db.query(ImportJob).filter(
            ImportJob.id == job_id, ImportJob.user_id == user.id
        ).first()
        if not j:
            raise HTTPException(status.HTTP_404_NOT_FOUND, '任务不存在')
        if j.status != 'pending':
            raise HTTPException(status.HTTP_400_BAD_REQUEST, f'任务当前状态为 {j.status}，无法启动')
        j.status = 'running'
        j.stage = '开始识别'
        persona_id = j.persona_id

    paths = _staging.get(job_id, [])
    if not paths:
        with session_scope() as db:
            j = db.get(ImportJob, job_id)
            j.status = 'failed'
            j.error = '没有已上传的截图'
        raise HTTPException(status.HTTP_400_BAD_REQUEST, '没有已上传的截图')

    task = asyncio.create_task(_run(user.id, persona_id, list(paths), job_id))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)

    return {'job_id': job_id, 'status': 'running', 'images': len(paths),
            'message': f'开始识别 {len(paths)} 张截图'}


async def _run(user_id: int, persona_id: int, paths: list[str], job_id: int) -> None:
    try:
        await importer.run_import(user_id, persona_id, image_paths=paths, job_id=job_id)
    except Exception as exc:  # noqa: BLE001
        print(f'[import] 任务 {job_id} 失败：{type(exc).__name__}: {exc}')
    finally:
        _staging.pop(job_id, None)


@router.get('/jobs')
def list_jobs(user: User = Depends(current_user), limit: int = 20) -> dict:
    with session_scope() as db:
        rows = (db.query(ImportJob, Persona.name)
                .join(Persona, Persona.id == ImportJob.persona_id)
                .filter(ImportJob.user_id == user.id)
                .order_by(ImportJob.id.desc())
                .limit(min(limit, 100)).all())
        return {'count': len(rows), 'items': [
            {
                'id': j.id, 'persona': name, 'persona_id': j.persona_id,
                'filename': j.filename, 'status': j.status, 'stage': j.stage,
                'total_messages': j.total_messages,
                'extracted_facts': j.extracted_facts,
                'extracted_examples': j.extracted_examples,
                'error': j.error,
                'pending_upload': len(_staging.get(j.id, [])),
                'created_at': j.created_at.strftime('%m-%d %H:%M') if j.created_at else '',
            } for j, name in rows
        ]}


@router.get('/jobs/{job_id}')
def get_job(job_id: int, user: User = Depends(current_user)) -> dict:
    j = importer.get_job(user.id, job_id)
    if not j:
        raise HTTPException(status.HTTP_404_NOT_FOUND, '任务不存在')
    j['pending_upload'] = len(_staging.get(job_id, []))
    return j


@router.get('/jobs/{job_id}/result')
def job_result(job_id: int, user: User = Depends(current_user)) -> dict:
    """任务完成后返回抽取到的人格素材概览。"""
    j = importer.get_job(user.id, job_id)
    if not j:
        raise HTTPException(status.HTTP_404_NOT_FOUND, '任务不存在')
    pid = j['persona_id']
    return {
        'job': j,
        'facts': persona_svc.list_facts(pid, limit=50),
        'examples': persona_svc.list_examples(pid, limit=30),
        'persona': persona_svc.get_persona(user.id, pid),
    }


@router.post('/jobs/{job_id}/cancel')
def cancel_job(job_id: int, user: User = Depends(current_user)) -> dict:
    with session_scope() as db:
        j = db.query(ImportJob).filter(
            ImportJob.id == job_id, ImportJob.user_id == user.id
        ).first()
        if not j:
            raise HTTPException(status.HTTP_404_NOT_FOUND, '任务不存在')
        if j.status in ('done', 'failed'):
            return {'job_id': job_id, 'status': j.status, 'message': '任务已结束'}
        j.status = 'failed'
        j.error = '用户取消'
        j.finished_at = datetime.now()
    _staging.pop(job_id, None)
    return {'job_id': job_id, 'status': 'failed', 'message': '已取消'}


@router.post('/cleanup')
def cleanup_uploads(user: User = Depends(current_user)) -> dict:
    """删除已上传的截图原文件（识别完成后建议清理，保护隐私）。"""
    base = Path(settings.upload_dir) / f'u{user.id}'
    n = 0
    if base.is_dir():
        for f in base.rglob('*'):
            if f.is_file():
                try:
                    f.unlink()
                    n += 1
                except Exception as exc:
                    logging.getLogger(__name__).debug('忽略异常：exc', exc)
    return {'deleted': n}
