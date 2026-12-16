"""语音识别接口：把用户录的一段话转成文字，顺带给出语音情绪。

前端按住说话录的是 mp3/aac/webm/m4a，格式五花八门，所以统一用 ffmpeg
转成 16kHz 单声道再送 SenseVoice。

除了文字，还返回**语音情绪**：嘴上说"没事"但声音是低落的，这一层信息
是纯文本对话拿不到的，对陪伴型系统很有价值。
"""
from __future__ import annotations

import asyncio
import subprocess
import uuid
from pathlib import Path

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile, status

from app.api.deps import current_user
from app.config import get_settings
from app.models import User
from app.services import asr as asr_svc

router = APIRouter(prefix='/asr', tags=['asr'])
settings = get_settings()

#: 单次录音上限（秒）—— 超过就拒绝，避免有人传整张专辑上来
MAX_SECONDS = 120
MAX_BYTES = 20 * 1024 * 1024
ALLOWED_EXT = {'.wav', '.mp3', '.m4a', '.aac', '.ogg', '.opus', '.webm', '.amr'}


def _ffmpeg() -> str:
    # 第 9 条：不再写死本机目录。复用 voice_profile 那套查找顺序：
    # PATH -> FFMPEG_SEARCH_ROOTS 环境变量 -> 工程相对位置（env / environment）。
    from ..services.voice_profile import _find_ffmpeg
    return _find_ffmpeg()


def to_wav16(src: Path, dst: Path) -> None:
    """转成 16kHz 单声道 wav。"""
    # 后端用 pythonw 跑，没有控制台可以继承；ffmpeg 是控制台程序，
    # 不加 CREATE_NO_WINDOW 就会在每次录音结束时弹一个黑窗口闪一下。
    r = subprocess.run(
        [_ffmpeg(), '-y', '-i', str(src), '-ac', '1', '-ar', '16000',
         '-acodec', 'pcm_s16le', str(dst)],
        capture_output=True, timeout=300,
        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    if r.returncode != 0 or not dst.is_file():
        tail = (r.stderr or b'').decode('utf-8', 'ignore')[-200:]
        raise RuntimeError(f'音频转码失败：{tail}')


@router.get('/status')
def status_() -> dict:
    """识别模型是否就绪（前端可据此决定要不要显示麦克风按钮）。"""
    return {'available': asr_svc.available(), 'engine': 'sensevoice',
            'max_seconds': MAX_SECONDS}


@router.post('/transcribe')
async def transcribe(
    file: UploadFile = File(...),
    with_emotion: bool = Query(default=True),
    user: User = Depends(current_user),
) -> dict:
    """录一段话 -> 文字（+ 语音情绪）。"""
    if not asr_svc.available():
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE,
                            '语音识别模型未就绪')

    ext = Path(file.filename or '').suffix.lower() or '.wav'
    if ext not in ALLOWED_EXT:
        raise HTTPException(status.HTTP_400_BAD_REQUEST,
                            f'不支持的音频格式 {ext}')

    work = Path(settings.upload_dir) / f'u{user.id}' / 'asr'
    work.mkdir(parents=True, exist_ok=True)
    raw = work / f'{uuid.uuid4().hex[:12]}{ext}'

    size = 0
    with open(raw, 'wb') as f:
        while True:
            chunk = await file.read(1 << 20)
            if not chunk:
                break
            size += len(chunk)
            if size > MAX_BYTES:
                f.close()
                raw.unlink(missing_ok=True)
                raise HTTPException(status.HTTP_400_BAD_REQUEST,
                                    f'录音超过 {MAX_BYTES // 1024 // 1024}MB')
            f.write(chunk)

    if size < 512:
        raw.unlink(missing_ok=True)
        raise HTTPException(status.HTTP_400_BAD_REQUEST, '录音过短')

    wav = raw.with_suffix('.16k.wav')
    try:
        to_wav16(raw, wav)
    except Exception as exc:  # noqa: BLE001
        raw.unlink(missing_ok=True)
        raise HTTPException(status.HTTP_400_BAD_REQUEST,
                            f'音频无法解析：{exc}') from exc
    finally:
        raw.unlink(missing_ok=True)

    try:
        import soundfile as sf
        info = sf.info(str(wav))
        if info.duration > MAX_SECONDS:
            raise HTTPException(status.HTTP_400_BAD_REQUEST,
                                f'录音 {info.duration:.0f} 秒，超过 {MAX_SECONDS} 秒上限')
        result = await asyncio.to_thread(asr_svc.transcribe_wav, wav)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR,
                            f'识别失败：{type(exc).__name__}: {exc}') from exc
    finally:
        wav.unlink(missing_ok=True)

    out = result.to_dict()
    if not with_emotion:
        out.pop('emotion', None)
        out.pop('raw_emotion', None)
    out['ok'] = bool(out.get('text'))
    if not out['ok']:
        out['message'] = '没有识别到内容，可能是录音太短或环境太吵'
    return out
