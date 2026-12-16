"""声音克隆接口：上传录屏 → 分析 → 挑参考 → 试听 → 保存成音色。

与聊天记录导入同一套「暂存 → 后台跑 → 轮询」模式，
因为分析一段录屏要跑 提音轨 + VAD + 逐段 ASR + 单独合成，
同步接口会直接把请求挂死。
"""
from __future__ import annotations

import logging

import asyncio
import shutil
import uuid
from datetime import datetime
import os
from pathlib import Path

import numpy as np

from fastapi import (APIRouter, Depends, File, Form, HTTPException,
                     UploadFile, status)
from fastapi.responses import FileResponse

from app.api.deps import current_user, current_user_flexible
from app.config import get_settings
from app.db import session_scope
from app.models import Persona, User, VoiceConfig
from app.services import voice_clone as vc


router = APIRouter(prefix='/voice/clone', tags=['voice-clone'])
settings = get_settings()

MAX_BYTES = 512 * 1024 * 1024
ALLOWED_EXT = {'.mp4', '.mov', '.mkv', '.avi', '.m4v', '.webm', '.wav', '.mp3',
               '.m4a', '.aac', '.flac', '.ogg'}
#: 复刻平台只吃 10MB 以内的音频，用户在手机上录的参考素材常常是整段 mp4，
#: 所以上传后统一转码成 16kHz 单声道 wav 并截到 30 秒内，再交给它。
REF_MAX_SEC = 30.0
#: 试听用的默认句子：要能体现语气与韵律，别太短
DEFAULT_PREVIEW = '今天天气不错，我们出去走一走吧。'

#: job_id -> job 状态。进程内即可 —— 分析任务本来就是短生命周期。
_jobs: dict[str, dict] = {}
_tasks: set[asyncio.Task] = set()
_seq = {'n': 0}


def _new_job(user_id: int, persona_id: int | None, video: str) -> str:
    _seq['n'] += 1
    jid = f'{_seq["n"]}-{uuid.uuid4().hex[:8]}'
    _jobs[jid] = {
        'id': jid, 'user_id': user_id, 'persona_id': persona_id,
        'video': video, 'status': 'pending', 'stage': '等待开始',
        'progress': 0, 'error': '',
        'created_at': datetime.now().strftime('%m-%d %H:%M'),
        'analysis': None, 'reference': None, 'preview': None,
    }
    return jid


def _work_dir(user_id: int, jid: str) -> Path:
    d = Path(settings.upload_dir) / f'u{user_id}' / 'clone' / jid
    d.mkdir(parents=True, exist_ok=True)
    return d


def _own(job_id: str, user: User) -> dict:
    j = _jobs.get(job_id)
    if not j or j['user_id'] != user.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, '任务不存在')
    return j


def _wav_samples(data: bytes) -> tuple[np.ndarray, int]:
    """把 TTS 返回的 wav 字节解成 (float32 采样, 采样率)。"""
    import io
    import wave as _wave

    with _wave.open(io.BytesIO(data), 'rb') as w:
        sr = w.getframerate()
        ch = w.getnchannels()
        width = w.getsampwidth()
        raw = w.readframes(w.getnframes())
    if width == 2:
        x = np.frombuffer(raw, dtype='<i2').astype(np.float32) / 32768.0
    elif width == 1:
        x = (np.frombuffer(raw, dtype=np.uint8).astype(np.float32) - 128.0) / 128.0
    elif width == 4:
        x = np.frombuffer(raw, dtype='<i4').astype(np.float32) / 2147483648.0
    else:
        raise RuntimeError(f'不支持的采样位宽：{width * 8} bit')
    if ch > 1:
        x = x.reshape(-1, ch).mean(axis=1)
    return x, sr



# --------------------------------------------------------------------------
# 上传与后台分析
# --------------------------------------------------------------------------
@router.post('/upload')
async def upload(
    persona_id: int | None = Form(default=None),
    file: UploadFile = File(...),
    user: User = Depends(current_user),
) -> dict:
    if persona_id is not None:
        with session_scope() as db:
            p = db.query(Persona).filter(Persona.id == persona_id,
                                         Persona.user_id == user.id).first()
            if not p:
                raise HTTPException(status.HTTP_404_NOT_FOUND, '人格不存在')

    ext = Path(file.filename or '').suffix.lower()
    if ext not in ALLOWED_EXT:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            f'不支持的格式 {ext or "(无扩展名)"}，请上传 mp4 / mov / m4a / wav 等')

    jid = _new_job(user.id, persona_id, Path(file.filename or '').name)
    work = _work_dir(user.id, jid)
    dest = work / f'source{ext}'

    size = 0
    with open(dest, 'wb') as f:
        while True:
            chunk = await file.read(1 << 20)
            if not chunk:
                break
            size += len(chunk)
            if size > MAX_BYTES:
                f.close()
                dest.unlink(missing_ok=True)
                _jobs.pop(jid, None)
                raise HTTPException(
                    status.HTTP_400_BAD_REQUEST,
                    f'文件超过 {MAX_BYTES // 1024 // 1024}MB，请先剪辑到只保留目标语音')
            f.write(chunk)

    if size < 1024:
        _jobs.pop(jid, None)
        raise HTTPException(status.HTTP_400_BAD_REQUEST, '文件为空')

    job = _jobs[jid]
    job.update(status='running', stage='开始分析', progress=5,
               size_mb=round(size / 1024 / 1024, 1))

    task = asyncio.create_task(_run(user.id, jid, dest, work))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)

    return {'job_id': jid, 'status': 'running',
            'size_mb': job['size_mb'],
            'message': f'开始分析 {job["size_mb"]} MB 的录屏'}


async def _run(user_id: int, jid: str, video: Path, work: Path) -> None:
    job = _jobs.get(jid)
    if not job:
        return

    def on_progress(msg: str) -> None:
        job['stage'] = msg
        job['progress'] = min(90, job.get('progress', 5) + 3)

    try:
        # 统一放到 analysis 子目录：接口层所有取音频的路径都以它为基准，
        # 两边不一致会导致「分段音频不存在」。
        adir = work / 'analysis'
        an = await asyncio.to_thread(vc.analyze_video, video, adir, on_progress)
        job['analysis'] = an.to_dict()
        job['reference'] = an.reference
        if an.reference is None:
            job.update(status='failed',
                       error='；'.join(an.errors) or '没有找到可用的参考音频')
        else:
            job.update(status='done', stage='分析完成', progress=100)
    except Exception as exc:  # noqa: BLE001
        job.update(status='failed', error=f'{type(exc).__name__}: {exc}',
                   stage='失败')
        print(f'[clone] 任务 {jid} 失败：{type(exc).__name__}: {exc}')


# --------------------------------------------------------------------------
# 查询
# --------------------------------------------------------------------------
@router.get('/jobs')
def list_jobs(user: User = Depends(current_user), limit: int = 20) -> dict:
    rows = [j for j in _jobs.values() if j['user_id'] == user.id]
    rows.sort(key=lambda x: x['created_at'], reverse=True)
    return {'count': len(rows), 'items': [_brief(j) for j in rows[:limit]]}


def _brief(j: dict) -> dict:
    an = j.get('analysis') or {}
    return {
        'id': j['id'], 'persona_id': j['persona_id'], 'video': j['video'],
        'status': j['status'], 'stage': j['stage'], 'progress': j['progress'],
        'error': j['error'], 'created_at': j['created_at'],
        'n_segments': an.get('n_segments', 0),
        'audio_seconds': an.get('audio_seconds', 0),
    }


@router.get('/jobs/{job_id}')
def get_job(job_id: str, user: User = Depends(current_user)) -> dict:
    j = _own(job_id, user)
    out = _brief(j)
    if j['status'] in ('done', 'failed'):
        out['analysis'] = j.get('analysis')
        out['reference'] = j.get('reference')
    if j.get('preview'):
        out['preview'] = j['preview']
    return out


@router.get('/jobs/{job_id}/file/{name}')
def get_file(job_id: str, name: str,
             user: User = Depends(current_user_flexible)):
    """播放分析过程中产生的音频（原音轨 / 分段 / 参考段 / 试听）。

    这个接口同时支持 ?token= 查询参数 —— 音频播放器无法设置请求头。
    """
    j = _own(job_id, user)
    if '/' in name or '\\' in name or '..' in name:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, '非法文件名')
    base = _work_dir(user.id, job_id)
    for cand in (base / name, base / 'analysis' / name,
                 base / 'analysis' / 'segments' / name):
        if cand.is_file():
            return FileResponse(str(cand), media_type='audio/wav', filename=name)
    raise HTTPException(status.HTTP_404_NOT_FOUND, f'找不到 {name}')


# --------------------------------------------------------------------------
# 参考段确认与试听
# --------------------------------------------------------------------------
@router.post('/jobs/{job_id}/reference')
def set_reference(job_id: str, payload: dict,
                  user: User = Depends(current_user)) -> dict:
    """确认（或修正）用作克隆参考的那一段。

    ASR 难免有错字，而云端克隆要求参考文本与音频严格对应，
    文本不准会明显劣化音质 —— 所以这里允许手工订正。
    """
    j = _own(job_id, user)
    if j['status'] != 'done':
        raise HTTPException(status.HTTP_400_BAD_REQUEST, '任务尚未完成分析')

    ref = dict(j.get('reference') or {})
    if 'index' in payload:
        idx = int(payload['index'])
        trs = (j.get('analysis') or {}).get('transcripts') or []
        if not 1 <= idx <= len(trs):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, '段序号超出范围')
        sel = trs[idx - 1]
        seg_dir = _work_dir(user.id, job_id) / 'analysis' / 'segments'
        # 优先用高采样率那一份。
        # 这里曾经直接拷 seg_00X.wav（16kHz），把 analyze_video 从原轨取到的
        # 48kHz 参考音频覆盖掉，导致每次走完向导参考音频又变回 16k、
        # 合成出现金属杂音。前端"选参考片段"是必经步骤，所以这个坑必踩。
        src = seg_dir / (sel.get('hires_file') or sel['file'])
        if not src.is_file():
            src = seg_dir / sel['file']
        if not src.is_file():
            raise HTTPException(status.HTTP_404_NOT_FOUND, '该段音频不存在')
        dst = _work_dir(user.id, job_id) / 'analysis' / 'reference.wav'
        shutil.copyfile(src, dst)
        ref = {**sel, 'reference_wav': 'reference.wav', 'reference_txt': 'reference.txt'}
        j['preview'] = None      # 换了参考段，之前的试听作废

    if 'text' in payload:
        txt = str(payload['text']).strip()
        if not txt:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, '参考文本不能为空')
        ref['text'] = txt
        (_work_dir(user.id, job_id) / 'analysis' / 'reference.txt').write_text(
            txt, encoding='utf-8')
        j['preview'] = None

    j['reference'] = ref
    return {'job_id': job_id, 'reference': ref}


@router.post('/jobs/{job_id}/preview')
async def make_preview(job_id: str, payload: dict | None = None,
                       user: User = Depends(current_user)) -> dict:
    """用当前参考音频合成一句试听话，并给出客观相似度。"""
    j = _own(job_id, user)
    if j['status'] != 'done':
        raise HTTPException(status.HTTP_400_BAD_REQUEST, '任务尚未完成分析')
    ref = j.get('reference') or {}
    if not ref:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, '还没有选定参考段')

    work = _work_dir(user.id, job_id) / 'analysis'
    try:
        x_ref, sr, txt_ref = vc.load_reference(work)
    except Exception as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST,
                            f'参考音频读取失败：{exc}') from exc

    text = str((payload or {}).get('text') or DEFAULT_PREVIEW).strip()

    def _synth():
        # 本地 ZipVoice 引擎已移除；试听改成「参考音频 → 云端克隆音色 → 用该音色说这句」。
        # 克隆结果挂在这个任务上，同一任务的多次试听不会反复克隆。
        from app.services import tts_custom

        ref_wav = work / 'reference.wav'
        if not ref_wav.is_file():
            raise RuntimeError('参考音频还没落盘，先重新选一次参考段')
        voice = j.get('cloud_voice')
        if not voice:
            voice = tts_custom.clone_voice_cloud(
                str(ref_wav), name=f'pv{job_id.replace("-", "")}', text=txt_ref)
            j['cloud_voice'] = voice
        data, meta = tts_custom.speak(text, voice=voice)
        y, ysr = _wav_samples(data)
        vc.write_wav(work / 'preview.wav', y, ysr)
        # 参考采样率必须显式传：参考音频优先用高采样率原轨，
        # 不传会让基频与音色指标全部失真。
        rep = vc.similarity_report(x_ref, txt_ref, y, ysr,
                                   test_text=text, ref_sr=sr)
        rep['engine'] = 'cloud-clone'
        rep['voice'] = str(voice)[:48]
        return y, ysr, rep

    try:
        y, ysr, rep = await asyncio.to_thread(_synth)
    except RuntimeError as exc:
        # 云端不可用是可解释的失败，不是代码错误
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE,
                            f'TTS 不可用：{exc}') from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR,
                            f'合成失败：{type(exc).__name__}: {exc}') from exc

    sim = rep.get('timbre_similarity')
    verdict = ''
    if sim is not None:
        verdict = ('很接近' if sim > 0.75 else '较接近' if sim > 0.6
                   else '一般' if sim > 0.45 else '差距较明显')
    j['preview'] = {
        'text': text,
        'file': 'preview.wav',
        'duration': round(len(y) / ysr, 2),
        'similarity': sim,
        'verdict': verdict,
        'metrics': rep,
    }
    return {'job_id': job_id, 'preview': j['preview']}


# --------------------------------------------------------------------------
# 保存成音色
# --------------------------------------------------------------------------
@router.post('/jobs/{job_id}/save')
def save_as_voice(job_id: str, payload: dict,
                  user: User = Depends(current_user)) -> dict:
    """把这次的克隆结果保存成一条音色配置，可绑定到某个人格。"""
    j = _own(job_id, user)
    ref = j.get('reference') or {}
    if j['status'] != 'done' or not ref:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, '还没有可保存的克隆结果')

    work = _work_dir(user.id, job_id) / 'analysis'
    src = work / 'reference.wav'
    if not src.is_file():
        raise HTTPException(status.HTTP_400_BAD_REQUEST, '参考音频不存在')

    name = str(payload.get('name') or '').strip() or f'克隆音色 {j["video"][:12]}'
    persona_id = payload.get('persona_id', j.get('persona_id'))
    activate = bool(payload.get('activate', True))
    if not persona_id:
        raise HTTPException(status.HTTP_400_BAD_REQUEST,
                            '先告诉系统这是谁的声音（缺少 persona_id）')

    # 参考音频存到固定位置，与任务目录解耦（任务目录将来会清）
    voices = Path(settings.upload_dir) / f'u{user.id}' / 'voice_refs'
    voices.mkdir(parents=True, exist_ok=True)
    keep = voices / f'{job_id}.wav'
    shutil.copyfile(src, keep)

    preview = j.get('preview') or {}
    pname = ''
    with session_scope() as db:
        p = db.query(Persona).filter(Persona.id == persona_id,
                                     Persona.user_id == user.id).first()
        if not p:
            raise HTTPException(status.HTTP_404_NOT_FOUND, '人格不存在')
        pname = p.name
        exists = (db.query(VoiceConfig)
                  .filter(VoiceConfig.user_id == user.id,
                          VoiceConfig.persona_id == persona_id,
                          VoiceConfig.clone_ref_wav != '')
                  .first())
        if exists:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                f'「{p.name}」已经有绑定的声音了；人物声音一经确定不能再改。'
                '如果你是想重做这个人的音色，请先把 ta 彻底删除：残页 → 彻底删除，再重新创建；'
                '如果只是想换个称呼，直接在「目标对象署名」里改个名字，系统会按新名字建一个人。')
        # 只走云端克隆：每个角色一条 voice_id，说话时按人物取。
        # 云端不可用时不落库——否则会留下一条永远合成不了的音色配置。
        cloud_voice = ''
        cloud_err = ''
        ref_text = str(ref.get('text') or '').strip()
        if not ref_text:
            t = work / 'reference.txt'
            if t.is_file():
                ref_text = t.read_text(encoding='utf-8').strip()[:300]
        if not ref_text:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                '这段参考音频没有识别出文字，克隆出来的音色会不可用；请换一段安静的录音重试',
            )
        try:
            from app.services.tts_custom import clone_voice_cloud
            cloud_voice = clone_voice_cloud(str(keep), name, ref_text)
        except Exception as exc:  # noqa: BLE001
            cloud_err = f'{type(exc).__name__}: {exc}'
            print(f'[clone] 云端克隆失败：{cloud_err}', flush=True)
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                'TTS不可用，请切换别的TTS模型或自行前往服务商充值额度',
            ) from exc
        if activate:
            db.query(VoiceConfig).filter(VoiceConfig.user_id == user.id).update(
                {'is_active': 0}, synchronize_session=False)
        row = VoiceConfig(
            user_id=user.id,
            name=name[:64],
            gender=str(payload.get('gender') or 'female')[:8],
            speaker_id=0,
            engine='cosyvoice2',
            cloud_voice_id=cloud_voice,
            persona_id=persona_id,
            clone_ref_wav=vc.ref_to_relative(keep),
            clone_ref_text=str(ref.get('text') or ''),
            clone_similarity=float(preview.get('similarity') or 0.0),
            is_active=1 if activate else 0,
        )
        db.add(row)
        db.flush()
        vid = row.id

    return {'voice_id': vid, 'name': name, 'persona_id': persona_id,
            'similarity': preview.get('similarity'),
            'engine': 'cosyvoice2',
            'cloud_voice_id': cloud_voice, 'cloud_error': cloud_err,
            'activated': activate,
            'message': f'已把「{name}」绑到 {pname} 上，往后就用这条声音说话'}


@router.delete('/jobs/{job_id}')
def drop_job(job_id: str, user: User = Depends(current_user)) -> dict:
    """删掉任务及其上传的视频（隐私：录屏原文件不该长期留着）。"""
    j = _own(job_id, user)
    work = _work_dir(user.id, job_id)
    n = 0
    for p in sorted(work.rglob('*'), reverse=True):
        try:
            if p.is_file():
                p.unlink()
                n += 1
            elif p.is_dir():
                p.rmdir()
        except Exception as exc:
            logging.getLogger(__name__).debug('忽略异常：exc', exc)
    try:
        work.rmdir()
    except Exception as exc:
        logging.getLogger(__name__).debug('忽略异常：exc', exc)
    _jobs.pop(job_id, None)
    return {'deleted_files': n, 'message': '任务与上传文件已删除'}


# --------------------------------------------------------------------------
# 云端复刻代理（百炼）：前端传一段音频，后端代她复刻出音色
# --------------------------------------------------------------------------
def _deploy_cloud_voice(user_id: int, voice_id: str) -> int:
    """把刚复刻出的云端音色部署到这个用户：落库 + 激活 + 刷新内存态。

    以前这里只写 .env 的全局 COSYVOICE_VOICE_ID —— 等于把「一个人的音色」
    改成「所有人的音色」，既没有归属记录，还得重启后端才生效（tts_cloud
    在 import 时抓了一份 settings）。现在的顺序是：记到 voice_configs 行上、
    把该用户其它行停用、让 VoiceController 重读一次配置；.env 保持不动，
    它只是没有音色行时的兜底。
    """
    with session_scope() as db:
        rows = (
            db.query(VoiceConfig)
            .filter(VoiceConfig.user_id == user_id)
            .order_by(VoiceConfig.is_active.desc(), VoiceConfig.id.desc())
            .all()
        )
        cfg = rows[0] if rows else None
        if cfg is None:
            cfg = VoiceConfig(user_id=user_id, name='云端复刻音色')
            db.add(cfg)
            db.flush()
        cfg.provider = 'cloud'
        cfg.cloud_voice_id = voice_id
        # 老行可能还停在 vits；既然云端音色已经兜住了，就把引擎标成 cosyvoice2。
        ref = (cfg.clone_ref_wav or '').strip()
        if cfg.engine != 'cosyvoice2' and ref:
            cfg.engine = 'cosyvoice2'
        for row in rows:
            row.is_active = 0
        cfg.is_active = 1
        cfg_id = cfg.id

    # 控制器里缓存着上一份 profile，不重读的话这一轮还是旧音色。
    # 必须带上 persona_id：只刷新 (用户, 0) 那份的话，这个人物自己缓存着的
    # 旧 profile 不会动 —— 表现就是「刚克隆完还用自己的声音，聊两句变回别人」。
    try:
        from app.services import chat as chat_svc

        chat_svc.get_controller(user_id, persona_id, refresh_profile=True)
    except Exception as exc:  # noqa: BLE001
        print(f'[voice] 复刻后刷新控制器失败：{exc}')
    return cfg_id


def _ffmpeg_exe() -> str:
    """本机的 ffmpeg：先看 PATH，再看项目约定过的两个环境目录。"""
    exe = shutil.which('ffmpeg')
    if exe:
        return exe
    from app.services import voice_profile as vp
    try:
        return vp._find_ffmpeg()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status.HTTP_400_BAD_REQUEST,
                            '本机找不到 ffmpeg，没法从视频里取人声；'
                            '请改传 wav / mp3，或把 ffmpeg 加进 PATH') from exc


def _speech_start(src: Path) -> float:
    """开头若是静音/空镜，找第一段人声的起点。

    直接从 0 秒截 30 秒，遇到「前 8 秒没说话」的录屏会拿一整段静音去复刻，
    出来的是个含糊的音色。这里用 ffmpeg 的 silencedetect 排一下雷。
    """
    import re
    import subprocess

    cmd = [_ffmpeg_exe(), '-hide_banner', '-nostats', '-i', str(src),
           '-vn', '-af', 'silencedetect=noise=-35dB:d=0.4', '-f', 'null', '-']
    try:
        # pythonw 后端没有控制台，ffmpeg 不隐藏就会闪黑窗
        r = subprocess.run(cmd, capture_output=True, timeout=300,
                           creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    except Exception:  # noqa: BLE001
        return 0.0
    log = (r.stderr or b'').decode('utf-8', 'ignore')
    starts = [float(x) for x in re.findall(r'silence_start:\s*([0-9.]+)', log)]
    ends = [float(x) for x in re.findall(r'silence_end:\s*([0-9.]+)', log)]
    # 只有「一上来就是静音」才需要跳；中间停顿不管
    if starts and ends and starts[0] <= 0.6 and ends[0] > starts[0]:
        return max(0.0, ends[0] - 0.2)
    return 0.0


def _to_ref_wav(src: Path, dst: Path) -> float:
    """把任意音视频转成 16kHz 单声道 wav 参考音频，最多取 REF_MAX_SEC 秒。

    复刻平台要 10MB 以内的音频，而用户的参考素材经常是整段 mp4（几十 MB）。
    在这里统一转码 + 截取，前端就不用管格式和大小了。返回实际取到多少秒。
    """
    import subprocess
    import wave

    start = _speech_start(src)
    cmd = [_ffmpeg_exe(), '-y', '-hide_banner', '-loglevel', 'error']
    if start > 0:
        # -ss 放在 -i 前是快速定位，省得把整段视频解码一遍
        cmd += ['-ss', f'{start:.2f}']
    cmd += ['-i', str(src),
            # -vn 去掉视频轨；-t 截 REF_MAX_SEC 秒；16k/单声道够复刻用，也压得住体积
            '-vn', '-ac', '1', '-ar', '16000', '-acodec', 'pcm_s16le',
            '-t', f'{REF_MAX_SEC:g}', str(dst)]
    r = subprocess.run(cmd, capture_output=True, timeout=300,
                       creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    if r.returncode != 0 or not dst.is_file() or dst.stat().st_size == 0:
        tail = (r.stderr or b'').decode('utf-8', 'ignore')[-300:]
        raise HTTPException(status.HTTP_400_BAD_REQUEST,
                            f'取不出人声：{tail.strip() or "这个文件里没有音轨"}')
    with wave.open(str(dst), 'rb') as w:
        frames = w.getnframes()
        rate = w.getframerate() or 1
    return frames / float(rate)


@router.post('/cloud/enroll')
async def cloud_enroll(
    file: UploadFile = File(...),
    persona_id: int = Form(0),
    user: User = Depends(current_user),
) -> dict:
    """把上传的音视频交给百炼复刻；成功就直接写进当前音色配置。

    视频（mp4/mov/…）与各种音频都收：先 ffmpeg 转成 16kHz 单声道、截 30 秒内，
    再送复刻平台 —— 用户不需要自己剪。
    """
    import tempfile
    from app.services import voice_enroll

    if not voice_enroll.available():
        raise HTTPException(status.HTTP_400_BAD_REQUEST,
                            '没有配置百炼 Key，请先在「设置 → 密钥」里填写')
    suffix = (Path(file.filename or 'a.wav').suffix or '.wav').lower()
    if suffix not in ALLOWED_EXT:
        raise HTTPException(status.HTTP_400_BAD_REQUEST,
                            f'{suffix} 不支持，请传 mp4 / mov / wav / mp3 / m4a')

    # mkstemp 会返回一个还开着的文件句柄；Windows 下不关它，
    # 后面的 write_bytes / unlink 都会吃 WinError 32，
    # 于是复刻明明成功了，接口却 500 —— 这就是「复刻永远失败」的真相。
    fd, tmp_name = tempfile.mkstemp(suffix=suffix)
    tmp = Path(tmp_name)
    ref = Path(tmp_name + '.ref.wav')
    try:
        os.close(fd)
        # 分块落盘：整段 mp4 可能几十上百 MB，不该一次性读进内存
        size = 0
        with tmp.open('wb') as fh:
            while True:
                chunk = await file.read(1 << 20)
                if not chunk:
                    break
                size += len(chunk)
                if size > MAX_BYTES:
                    raise HTTPException(
                        status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                        f'文件超过 {MAX_BYTES // 1024 // 1024}MB，请先剪一段')
                fh.write(chunk)
        if size == 0:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, '空文件')

        seconds = _to_ref_wav(tmp, ref)
        if seconds < 3.0:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                f'只取到 {seconds:.1f} 秒人声，太短了；请换一段有连续说话的素材')

        try:
            info = voice_enroll.create_voice(ref, prefix='replica')
        except voice_enroll.EnrollError as exc:
            # 原样透出：『复刻失败』对排查没有帮助
            raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(exc)) from exc
    finally:
        for p in (tmp, ref):
            try:
                p.unlink(missing_ok=True)
            except OSError:
                # 删不掉就留着，别让它盖掉真正的错误
                print(f'[voice] 临时文件删不掉：{p}')

    # 直接生效：先落到当前音色配置并激活，再让内存里的控制器重读一遍配置
    cfg_id = _deploy_cloud_voice(user.id, info['voice_id'])
    return {
        'ok': True,
        'voice_id': info['voice_id'],
        'target_model': info['target_model'],
        'voice_config_id': cfg_id,
        'ref_seconds': round(seconds, 1),
        'message': f'复刻完成，已设为当前音色（参考音频取 {seconds:.1f} 秒）',
    }


@router.get('/cloud/current')
def cloud_current(user: User = Depends(current_user)) -> dict:
    """当前生效的音色是哪一行、有没有云端音色 ID。

    设置页「我的声音」那一行读它：只上传过参考音频、还没有复刻记录时，
    前端要能直说「现在用的是默认音色」而不是装作已经复刻过了。
    """
    with session_scope() as db:
        cfg = (
            db.query(VoiceConfig)
            .filter(VoiceConfig.user_id == user.id, VoiceConfig.is_active == 1)
            .order_by(VoiceConfig.id.desc())
            .first()
        )
        if cfg is None:
            return {'ok': True, 'has_voice': False, 'voice_id': '',
                    'name': '', 'engine': '', 'provider': '',
                    'tail': '', 'clone_similarity': 0.0}
        vid = (getattr(cfg, 'cloud_voice_id', '') or '').strip()
        ref = (cfg.clone_ref_wav or '').strip()
        return {
            'ok': True,
            'has_voice': bool(vid),
            'voice_id': vid,
            'name': cfg.name or '',
            'engine': cfg.engine or '',
            'provider': getattr(cfg, 'provider', '') or '',
            # 只回尾号：完整 ID 是凭据，没必要出现在界面上
            'tail': vid[-8:] if vid else '',
            'clone_similarity': float(cfg.clone_similarity or 0.0),
            'ref_exists': bool(ref and Path(ref).is_file()),
        }
