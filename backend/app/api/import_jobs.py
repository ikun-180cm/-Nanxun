"""导入与蒸馏 API：截图 → 结构化消息 → 人格档案。

三条路由约定（前端按这个接，别的都是可选的）
--------------------------------------------
POST /api/import/jobs                 上传截图，立即返回 job（后台开始识别）
GET  /api/import/jobs/{id}            轮询进度 + 看消息 + 看档案摘要
POST /api/import/jobs/{id}/distill    对已导入的消息跑蒸馏
GET  /api/personas/{id}/profile       看当前人格档案（在 persona_profile.py）
POST /api/personas/{id}/activate      切换当前人格（在 persona_profile.py）

为什么「提交即返回」
--------------------
一次导入 = N 张图 × 1 次大模型视觉调用，60 张要一两分钟。
如果在这里 await 完，nginx/浏览器都会超时，前端也拿不到进度。
所以：落盘 → 建 job（status='pending'）→ 丢线程池 → 立刻 200。
真正的活由 services/pipeline.py 干，每过一个阶段回写一行进度。
"""
from __future__ import annotations

import logging

import re
from collections import Counter
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.api.deps import current_user
from app.config import get_settings
from app.db import get_db
from app.models import ImportJob, ImportMessage, Persona, User
from app.services import distill as distill_svc
from app.services import pipeline, screenshot_ocr
from app.services.task_runner import TaskCancelled, cancel, get as task_get, submit

router = APIRouter(prefix='/import', tags=['import'])
settings = get_settings()

MAX_FILES = 60
MAX_IMAGE_BYTES = 32 * 1024 * 1024
ALLOWED_EXT = {'.jpg', '.jpeg', '.png', '.webp', '.bmp'}
SAFE_NAME = re.compile(r'[^0-9A-Za-z_.\-]+')


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------
def _persona_for(db: Session, user: User, persona_id: int) -> Persona:
    p = (db.query(Persona)
         .filter(Persona.id == persona_id, Persona.user_id == user.id).first())
    if not p:
        raise HTTPException(status_code=404, detail='人格不存在')
    return p


def _job_for(db: Session, user: User, job_id: int) -> ImportJob:
    job = (db.query(ImportJob)
           .filter(ImportJob.id == job_id, ImportJob.user_id == user.id).first())
    if not job:
        raise HTTPException(status_code=404, detail='任务不存在')
    return job


def _job_dir(user_id: int, job_id: int) -> Path:
    d = Path(settings.upload_dir) / f'u{user_id}' / 'import' / f'j{job_id}'
    d.mkdir(parents=True, exist_ok=True)
    return d


def _saved_images(user_id: int, job_id: int) -> list[str]:
    """重试时从磁盘把原图找回来（不把路径塞数据库，任务重启也不丢）。"""
    d = Path(settings.upload_dir) / f'u{user_id}' / 'import' / f'j{job_id}'
    if not d.is_dir():
        return []
    files = [p for p in d.iterdir()
             if p.is_file() and p.suffix.lower() in ALLOWED_EXT]
    return [str(p) for p in sorted(files, key=lambda p: p.name)]


def _ts(value) -> str:
    if not value:
        return ''
    if isinstance(value, datetime):
        return value.strftime('%Y-%m-%d %H:%M:%S')
    return str(value)


def _msg(row: ImportMessage) -> dict:
    return {
        'seq': row.seq,
        'speaker': row.speaker,
        'kind': row.kind,
        'content': row.content,
        'ts': _ts(row.ts),
        'ts_raw': row.ts_raw or '',
        'ts_est': bool(row.ts_est),
        'image_index': row.image_index,
    }


def _count_messages(db: Session, job_id: int) -> tuple[int, int]:
    rows = db.query(ImportMessage.kind, ImportMessage.speaker).filter(
        ImportMessage.job_id == job_id).all()
    texts = [r for r in rows if (r[0] or 'text') == 'text']
    her = [r for r in texts if r[1] == 'other']
    return len(texts), len(her)


def _launch(kind: str, job_id: int) -> bool:
    """提交后台任务。同 key 已在跑时返回 False（防止连点重复跑）。"""
    fn = (lambda t: pipeline.run_import_job(t, job_id)) if kind == 'import' \
        else (lambda t: pipeline.run_distill_job(t, job_id))

    async def wrapped(task):
        try:
            await fn(task)
        except TaskCancelled:
            pipeline._update(job_id, status='failed', stage='已取消', error='任务已取消',
                             finished_at=datetime.now())
            raise
        except Exception as exc:  # noqa: BLE001
            pipeline._update(job_id, status='failed', error=f'{type(exc).__name__}: {exc}'[:500],
                             finished_at=datetime.now())
            raise

    label = f'{"导入" if kind == "import" else "蒸馏"} #{job_id}'
    return submit(f'{kind}:{job_id}', kind, wrapped, label=label) is not None


def _job_payload(db: Session, job: ImportJob, *, with_messages: int = 300) -> dict:
    texts, her = _count_messages(db, job.id)
    running = task_get(f'import:{job.id}') or task_get(f'distill:{job.id}')
    profile = distill_svc.current_profile(job.persona_id) if job.persona_id else None
    rows = (db.query(ImportMessage).filter(ImportMessage.job_id == job.id)
            .order_by(ImportMessage.seq.asc()).limit(with_messages).all())
    data = job.to_dict()
    data['text_messages'] = texts
    data['her_messages'] = her
    data['running'] = bool(running and running.finished_at is None)
    data['can'] = {
        'distill': texts > 0 and her > 0 and not data['running'],
        'retry': not data['running'],
        'cancel': data['running'],
        'import_more': bool(_saved_images(job.user_id, job.id)),
    }
    return {'job': data, 'messages': [_msg(r) for r in rows],
            'messages_total': db.query(ImportMessage).filter(
                ImportMessage.job_id == job.id).count(),
            'profile': {'profile_id': profile['profile_id'], 'version': profile['version'],
                        'status': profile['status'], 'summary': profile['summary'],
                        'facts_count': profile['facts_count'],
                        'examples_count': profile['examples_count']} if profile else None}


# ---------------------------------------------------------------------------
# 引擎能力
# ---------------------------------------------------------------------------
@router.post('/cleanup')
def cleanup_uploads(db: Session = Depends(get_db),
                    user: User = Depends(current_user)) -> dict:
    """删掉已经识别完的原图。

    截图是用户最私密的东西，识别完就不该继续躺在服务器上。
    正在跑的任务不能删（重试要用原图），结束的才删。
    """
    root = Path(settings.upload_dir) / f'u{user.id}' / 'import'
    if not root.is_dir():
        return {'removed': 0, 'kept': 0}
    alive = {r[0] for r in db.query(ImportJob.id).filter(
        ImportJob.user_id == user.id,
        ImportJob.status.in_(('pending', 'running')),
    ).all()}
    removed = kept = 0
    for d in root.iterdir():
        if not d.is_dir():
            continue
        job_id = int(d.name[1:]) if d.name[1:].isdigit() else -1
        if job_id in alive:
            kept += 1
            continue
        for p in d.iterdir():
            if p.is_file():
                p.unlink(missing_ok=True)
                removed += 1
        try:
            d.rmdir()
        except OSError as exc:
            logging.getLogger(__name__).debug('忽略异常：exc', exc)
    return {'removed': removed, 'kept': kept}


@router.get('/engine')
def engine_report():
    """前端进来先问一句：OCR 现在走哪条路、能不能用、花不花钱。"""
    return screenshot_ocr.engine_report()


# ---------------------------------------------------------------------------
# 建任务
# ---------------------------------------------------------------------------
@router.post('/jobs')
async def create_import_job(
    persona_id: int = Form(...),
    engine: str = Form('auto'),
    files: list[UploadFile] = File(...),
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    _persona_for(db, user, persona_id)
    files = [f for f in files if f.filename]
    if not files:
        raise HTTPException(status_code=400, detail='没有收到文件')
    if len(files) > MAX_FILES:
        raise HTTPException(status_code=400, detail=f'一次最多 {MAX_FILES} 张截图')

    for f in files:
        ext = Path(f.filename or '').suffix.lower()
        if ext not in ALLOWED_EXT:
            raise HTTPException(status_code=400,
                                detail=f'{f.filename} 不是支持的图片格式（{", ".join(sorted(ALLOWED_EXT))}）')

    report = screenshot_ocr.engine_report()
    if report['engine'] == 'off':
        raise HTTPException(status_code=400, detail=report['note'])
    if report['engine'] == 'llm' and not report['llm']['ready']:
        raise HTTPException(status_code=400, detail=report['note'])

    job = ImportJob(user_id=user.id, persona_id=persona_id,
                    filename=f'{len(files)} 张截图', fmt='screenshot',
                    status='pending', stage='排队中', ocr_engine='',
                    stage_index=0, stage_total=len(pipeline.IMPORT_STAGES),
                    params={'mode': 'screenshot', 'engine': engine, 'images': []})
    db.add(job)
    db.flush()
    job_id = job.id

    d = _job_dir(user.id, job_id)
    paths: list[str] = []
    total_bytes = 0
    for i, f in enumerate(files, 1):
        data = await f.read()
        if not data:
            continue
        if len(data) > MAX_IMAGE_BYTES:
            raise HTTPException(status_code=400, detail=f'{f.filename} 超过 32MB')
        total_bytes += len(data)
        name = SAFE_NAME.sub('_', Path(f.filename or 'x').name)[:60]
        path = d / f'{i:03d}_{name}'
        path.write_bytes(data)
        paths.append(str(path))

    if not paths:
        raise HTTPException(status_code=400, detail='文件都是空的')

    # 原图路径写进 params：重试、换机器、进程重启都还能找回原图
    job.params = {'mode': 'screenshot', 'engine': engine, 'images': paths}
    # 先提交再提交任务：后台线程用独立 session 读 job，行没落库它会找不到。
    db.commit()
    db.refresh(job)
    queued = _launch('import', job_id)
    return {
        'job': job.to_dict(),
        'queued': queued,
        'images': len(paths),
        'bytes': total_bytes,
        'engine': report,
        'next': f'/api/import/jobs/{job_id}',
    }


class TextImportIn(BaseModel):
    persona_id: int
    text: str
    name: str = ''          # 会话里对方的称呼，只用于提示，不影响结构化
    my_name: str = ''       # 记录里「我」被写成了什么（备注名/昵称），用于分句


@router.post('/jobs/text')
def create_text_job(body: TextImportIn, user: User = Depends(current_user),
                    db: Session = Depends(get_db)):
    """粘贴文本也能走同一条链（截图质量不行时的兜底，答辩现场很有用）。

    支持 `我：…` / `对方：…` 前缀，以及 `10月14日 17:17` 这类时间行；
    没前缀的续行归给上一条的说话人（微信多行气泡就是这么来的）。
    """
    _persona_for(db, user, body.persona_id)
    raw = _parse_text_lines(body.text, my_name=body.my_name, her_name=body.name)
    if not raw:
        raise HTTPException(status_code=400, detail='没解析出任何消息')

    messages = screenshot_ocr.renumber(
        screenshot_ocr.propagate_times(screenshot_ocr.structurize(raw)))
    her = sum(1 for m in messages if m.get('speaker') == 'other' and m.get('kind') == 'text')

    # 只挑到「我说的」或只有时间行时，蒸馏一定产出 0 条记忆 0 句原话，
    # 用户会白等一分多钟还得到一个空壳人格。这里直接说清楚。
    if not her:
        raise HTTPException(
            status_code=400,
            detail='这段记录里没有对方的发言（只有「我」或只有时间行）。'
                   '人格蒸馏要的是这个人怎么说话，把对方的回复也一起粘进来。')

    texts = [m for m in messages if m.get('kind') == 'text']
    job = ImportJob(user_id=user.id, persona_id=body.persona_id,
                    filename=f'粘贴文本 {len(messages)} 行', fmt='text',
                    status='done', stage='完成', ocr_engine='text',
                    progress=100, stage_index=len(pipeline.IMPORT_STAGES) - 1,
                    stage_total=len(pipeline.IMPORT_STAGES),
                    total_messages=len(messages), parsed_messages=len(texts),
                    params={'mode': 'text', 'engine': 'text', 'images': [],
                            'source': 'paste'},
                    finished_at=datetime.now())
    db.add(job)
    db.flush()
    # 先把 job 行真正落库：_save_messages 用的是另一个 session，
    # 这里不 commit 的话，那边插 import_messages 会撞外键约束。
    db.commit()
    pipeline._save_messages(job.id, messages)
    db.refresh(job)
    return {'job': job.to_dict(), 'her_messages': her,
            'next': f'/api/import/jobs/{job.id}/distill'}


def _strip_speaker_labels(body: str, known: set[str]) -> str:
    """剥掉正文里残留的「名字：」前缀（最多两层）。

    微信导出偶尔会把两个人的前缀叠成一行：`我：老徐：明天再聊`。
    不剥的话，她的原话里会带上「我：」这种标签，蒸馏出的样例就成了别人的嘴。
    """
    if not body:
        return body
    names = [n for n in known if n and len(n) <= 12]
    if not names:
        return body
    names.sort(key=len, reverse=True)
    pat = re.compile(r'^\s*(?:' + '|'.join(re.escape(n) for n in names) + r')\s*[:：]\s*')
    out = body
    for _ in range(2):                    # 两层足够，再多就是正文里真在引用别人
        new = pat.sub('', out, count=1)
        if new == out:
            break
        out = new
    return out.strip()


def _parse_text_lines(text: str, my_name: str = '', her_name: str = '') -> list[dict]:
    """把「谁：说了什么」的逐行文本切成消息。

    my_name 是用户在记录里的自称（备注名/昵称）。给了它就先按它认「我」——
    导出的聊天记录里自己的名字往往不是「我」，而是「菜阳大王」这类备注。
    her_name 是对方在记录里的称呼，用来剥正文里残留的说话人标签。
    """
    me_re = re.compile(r'^\s*(?:我|自己|本人|user|用户)\s*[:：]\s*(.*)$', re.I)
    her_re = re.compile(r'^\s*(?:她|他|对方|ta|TA|other|target)\s*[:：]\s*(.*)$')
    my_name = (my_name or '').strip()
    my_re = re.compile(r'^\s*' + re.escape(my_name) + r'\s*[:：]\s*(.*)$') if my_name else None
    #: 行首时间戳：微信导出工具普遍写成 `[2024-09-30 19:33] 我：…`。
    #: 不剥掉的话整行会当成上一条的续行，时间维度统计也全丢。
    stamp_re = re.compile(r'^\[\s*([^\[\]]{4,24}?)\s*\]\s*(.*)$')
    #: 任意「名字：内容」的前缀（后面要靠两方推断决定它属于谁）
    name_re = re.compile(r'^\s*([^\s:：\d]{1,8})\s*[:：]\s*(.+)$')
    label_re = re.compile(r'^(?:我|自己|本人|user|用户|她|他|对方|ta|TA|other|target)$', re.I)
    out: list[dict] = []
    last = ''
    #: 正文里可能残留的说话人标签（含本次识别出的双方称呼）
    known_names = {my_name, (her_name or '').strip(), '我', '她', '他', '对方', 'ta', 'TA'} - {''}
    #: 先扫一遍，把所有「行首名字」收集起来，再决定谁是谁。
    #: 原因：微信导出里同一个人可能有多个称呼（"我" / "菜阳大王"），
    #: 只按固定词表认，第二个人称就会被判成「她」，她的原话里就混进了我说的话。
    raw: list[tuple[str, str, str]] = []      # (kind, label, content)
    labels: Counter[str] = Counter()
    for line in (text or '').replace('\r\n', '\n').replace('\r', '\n').split('\n'):
        line = line.rstrip()
        if not line.strip():
            continue
        kind, label, body = 'plain', '', line.strip()
        m = stamp_re.match(line.strip())
        if m:
            head, rest = m.group(1).strip(), m.group(2).strip()
            if screenshot_ocr.looks_like_time(head):
                raw.append(('time', '', head))
                if not rest:
                    continue
                line = rest
            elif rest:
                line = rest
        if screenshot_ocr.looks_like_time(line.strip()):
            raw.append(('time', '', line.strip()))
            continue
        nm = name_re.match(line)
        if nm:
            cand = nm.group(1)
            if not label_re.match(cand) and cand in {'时间', '地点', '备注', '日期', '地址', '电话'}:
                nm = None
            if nm:
                kind, label, body = 'label', cand, nm.group(2).strip()
                labels[cand] += 1
        raw.append((kind, label, body))

    her_name = (her_name or '').strip()
    me_kinds = {'我', '自己', '本人', 'user', '用户'}
    other_kinds = {'她', '他', '对方', 'ta', 'other', 'target'}
    unknown = [k for k in labels
               if k.lower() not in me_kinds and k.lower() not in other_kinds
               and k != my_name and k != her_name]
    # 已有「对方/她」这类明确的对方称呼时，剩下的名字基本就是「我」的备注
    # （否则同一份文件里会出现两个「对方」）。
    unknown_is_me = bool(unknown) and any(k.lower() in other_kinds for k in labels)
    unknown_me = set(unknown) if unknown_is_me else set()

    def owner(label: str) -> str:
        low = label.lower()
        if my_name and label == my_name:
            return 'me'
        # 对方在记录里的称呼（用户填的「对方在微信里的昵称」）优先认成对方，
        # 否则它会被当成「未知名字」，在「已知对方称呼」的语料里被误判成我。
        if her_name and label == her_name:
            return 'other'
        if low in me_kinds:
            return 'me'
        if low in other_kinds:
            return 'other'
        return 'me' if label in unknown_me else 'other'

    for kind, label, body in raw:
        if kind == 'time':
            out.append({'speaker': 'time', 'content': body})
            continue
        if kind == 'label':
            who = owner(label)
            cleaned = _strip_speaker_labels(body, known_names | {label})
            if not cleaned:
                continue
            out.append({'speaker': who, 'content': cleaned})
            last = who
            continue
        # 没有名字前缀的行：算上一条的续行（微信里长句会换行），
        # 但已经堆了 60 字以上就当作新的一条，否则两句会被粘成一句病句。
        body = _strip_speaker_labels(body, known_names)
        if not body:
            continue
        if out and out[-1]['speaker'] in ('me', 'other') and len(out[-1]['content']) < 60:
            out[-1]['content'] = (out[-1]['content'] + body).strip()
            continue
        out.append({'speaker': last or 'other', 'content': body})
        last = last or 'other'
    return out


# ---------------------------------------------------------------------------
# 查询
# ---------------------------------------------------------------------------
@router.get('/jobs')
def list_jobs(limit: int = Query(20, ge=1, le=100), user: User = Depends(current_user),
              db: Session = Depends(get_db)):
    rows = (db.query(ImportJob).filter(ImportJob.user_id == user.id)
            .order_by(ImportJob.id.desc()).limit(limit).all())
    return {'items': [j.to_dict() for j in rows], 'total': len(rows)}


@router.get('/jobs/{job_id}')
def get_job(job_id: int, messages: int = Query(300, ge=0, le=3000),
            user: User = Depends(current_user), db: Session = Depends(get_db)):
    job = _job_for(db, user, job_id)
    return _job_payload(db, job, with_messages=messages)


@router.get('/jobs/{job_id}/messages')
def get_messages(job_id: int, offset: int = Query(0, ge=0), limit: int = Query(500, ge=1, le=3000),
                 user: User = Depends(current_user), db: Session = Depends(get_db)):
    _job_for(db, user, job_id)
    rows = (db.query(ImportMessage).filter(ImportMessage.job_id == job_id)
            .order_by(ImportMessage.seq.asc()).offset(offset).limit(limit).all())
    return {'items': [_msg(r) for r in rows], 'offset': offset, 'limit': limit}


class MessagePatch(BaseModel):
    seq: int
    speaker: str | None = None
    content: str | None = None
    delete: bool = False


class MessagePatchIn(BaseModel):
    items: list[MessagePatch]


@router.patch('/jobs/{job_id}/messages')
def patch_messages(job_id: int, body: MessagePatchIn,
                   user: User = Depends(current_user), db: Session = Depends(get_db)):
    """人工纠正 OCR 的说话人归属 / 错字。演示时被问到「识别错了怎么办」就靠它。"""
    _job_for(db, user, job_id)
    changed = 0
    for item in body.items:
        row = (db.query(ImportMessage)
               .filter(ImportMessage.job_id == job_id, ImportMessage.seq == item.seq).first())
        if not row:
            continue
        if item.delete:
            db.delete(row)
            changed += 1
            continue
        if item.speaker and item.speaker in ('me', 'other', 'time', 'system'):
            row.speaker = item.speaker
        if item.content is not None:
            row.content = item.content
        changed += 1
    db.commit()
    texts, her = _count_messages(db, job_id)
    return {'changed': changed, 'text_messages': texts, 'her_messages': her}


# ---------------------------------------------------------------------------
# 蒸馏 / 重试 / 取消
# ---------------------------------------------------------------------------
@router.post('/jobs/{job_id}/distill')
def start_distill(job_id: int, user: User = Depends(current_user),
                  db: Session = Depends(get_db)):
    job = _job_for(db, user, job_id)
    running = task_get(f'distill:{job_id}') or task_get(f'import:{job_id}')
    if running and running.finished_at is None:
        raise HTTPException(status_code=409, detail='该任务正在跑，等它结束再点')

    texts, her = _count_messages(db, job_id)
    if texts == 0:
        raise HTTPException(status_code=400, detail='还没有结构化消息，先完成导入')
    if her == 0:
        raise HTTPException(status_code=400,
                            detail='没识别到「对方」的发言，先在消息列表里纠正说话人')

    job.status = 'pending'
    job.stage = '排队中'
    job.progress = 0
    job.stage_index = 0
    job.stage_total = len(pipeline.DISTILL_STAGES)
    job.stages = None          # 换了一套阶段，旧的清单要重建
    job.error = ''
    job.failed_stage = ''
    db.commit()

    queued = _launch('distill', job_id)
    db.refresh(job)
    return {'job': job.to_dict(), 'queued': queued, 'her_messages': her,
            'next': f'/api/import/jobs/{job_id}'}

@router.post('/jobs/{job_id}/retry')
def retry_job(job_id: int, user: User = Depends(current_user),
              db: Session = Depends(get_db)):
    """失败重试：有消息就重跑蒸馏，没消息就重新识别（原图还在 uploads 里）。"""
    job = _job_for(db, user, job_id)
    running = task_get(f'import:{job_id}') or task_get(f'distill:{job_id}')
    if running and running.finished_at is None:
        raise HTTPException(status_code=409, detail='该任务正在跑')

    texts, her = _count_messages(db, job_id)
    kind = 'distill' if (texts > 0 and her > 0) else 'import'
    paths: list[str] = []
    if kind == 'import':
        paths = _saved_images(user.id, job_id)
        if not paths:
            raise HTTPException(status_code=400,
                                detail='原图已不在服务器上，请重新上传截图新建任务')

    job.status = 'pending'
    job.stage = '排队中'
    job.progress = 0
    job.stages = None
    job.error = ''
    job.failed_stage = ''
    job.attempts = (job.attempts or 0) + 1
    job.stage_total = len(pipeline.IMPORT_STAGES if kind == 'import' else pipeline.DISTILL_STAGES)
    if kind == 'import':
        job.params = dict(job.params or {}) | {'images': paths}
    db.commit()

    if kind == 'import':
        queued = _launch('import', job_id)
    else:
        queued = _launch('distill', job_id)
    db.refresh(job)
    return {'job': job.to_dict(), 'retry': kind, 'queued': queued,
            'retry_count': job.attempts}


@router.post('/jobs/{job_id}/cancel')
def cancel_job(job_id: int, user: User = Depends(current_user),
               db: Session = Depends(get_db)):
    job = _job_for(db, user, job_id)
    hit = cancel(f'distill:{job_id}') or cancel(f'import:{job_id}')
    if hit:
        job.stage = '正在取消'
        db.commit()
    return {'cancelled': hit, 'job': job.to_dict()}


@router.delete('/jobs/{job_id}')
def delete_job(job_id: int, user: User = Depends(current_user),
               db: Session = Depends(get_db)):
    job = _job_for(db, user, job_id)
    running = task_get(f'import:{job_id}') or task_get(f'distill:{job_id}')
    if running and running.finished_at is None:
        raise HTTPException(status_code=409, detail='任务在跑，先取消')
    db.query(ImportMessage).filter(ImportMessage.job_id == job_id).delete(
        synchronize_session=False)
    db.delete(job)
    db.commit()
    return {'deleted': True}
