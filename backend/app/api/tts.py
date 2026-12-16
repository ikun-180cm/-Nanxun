"""语音合成接口与音色清单。"""
from __future__ import annotations

import logging

import json
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, Depends, Header, HTTPException, Query, status
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.api.deps import parse_token
from app.config import get_settings
from app.db import get_db
from app.models import User
from app.services import chat as chat_svc
from app.services.tts import TTSParams, synthesize

router = APIRouter(tags=['tts'])
settings = get_settings()

#: 试听用的固定句子
PREVIEW_TEXT = '今天心情好一点了吗？我一直在这儿陪着你呢。'


def _auth_optional(
    authorization: str | None = Header(default=None),
    token: str | None = Query(default=None),
    db: Session = Depends(get_db),
) -> User | None:
    """允许从请求头或查询参数传令牌。

    音频播放器（<audio src>）无法自定义请求头，因此需要支持查询参数。
    """
    raw = None
    if authorization and authorization.lower().startswith('bearer '):
        raw = authorization.split(' ', 1)[1].strip()
    elif token:
        raw = token
    if not raw:
        return None
    uid = parse_token(raw)
    return db.get(User, uid) if uid else None


def _require(user: User | None) -> User:
    if not user:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, '缺少或无效的访问令牌')
    return user


def _synth_error(exc: Exception) -> HTTPException:
    """把合成异常翻译成用户看得懂的状态码与文案。

    这个系统以联网为前提，断网时不偷偷降级到本地音色——那样用户听到的是
    一个"勉强能出声但不像那个人"的声音，比明确报错更糟。
    """
    from app.services import tts_cloud

    if 'TTS不可用' in str(exc):
        return HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc))
    if isinstance(exc, tts_cloud.OfflineError):
        return HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE,
                             '现在连不上网，语音要联网才能合成（文字聊天不受影响）')
    if isinstance(exc, tts_cloud.CloudError):
        return HTTPException(status.HTTP_502_BAD_GATEWAY,
                             f'云端语音服务出错：{exc}')
    return HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR,
                         f'合成失败：{type(exc).__name__}: {exc}')


# --------------------------------------------------------------------------
# 音色清单（来自基频分析结果）
# --------------------------------------------------------------------------
_gender_cache: dict | None = None


def _load_gender_map() -> dict:
    global _gender_cache
    if _gender_cache is not None:
        return _gender_cache
    p = Path(settings.tts_model_dir) / 'speaker_gender.json'
    if p.is_file():
        try:
            _gender_cache = json.loads(p.read_text(encoding='utf-8'))
            return _gender_cache
        except Exception as exc:
            logging.getLogger(__name__).debug('忽略异常：exc', exc)
    _gender_cache = {'sample_rate': 16000, 'num_speakers': 0,
                     'male_threshold': 165, 'female_threshold': 200, 'speakers': []}
    return _gender_cache


@router.get('/tts/voices')
def list_voices(gender: str | None = None, limit: int = 200) -> dict:
    """按性别返回可用音色。

    性别由基频（F0）分析得出：低于 165Hz 记为男声，高于等于 200Hz 记为女声，
    中间地带不参与推荐。
    """
    data = _load_gender_map()
    speakers = data.get('speakers', [])
    male_th = data.get('male_threshold', 165)
    female_th = data.get('female_threshold', 200)

    males, females, mid = [], [], []
    for s in speakers:
        f0 = s.get('f0') or 0
        if f0 <= 0:
            continue
        item = {'speaker_id': s['sid'], 'f0': f0}
        if f0 < male_th:
            males.append(item)
        elif f0 >= female_th:
            females.append(item)
        else:
            mid.append(item)

    def decorate(items: list[dict], reverse: bool) -> list[dict]:
        items = sorted(items, key=lambda x: x['f0'], reverse=reverse)
        out = []
        for i, it in enumerate(items[:limit]):
            # 按基频高低给出描述性的音色标签，便于前端展示
            if reverse:
                labels = ['清亮', '明亮', '柔和', '温和', '低柔', '沉稳']
            else:
                labels = ['浑厚', '低沉', '磁性', '稳重', '温和', '清朗']
            out.append({**it, 'label': f'{labels[min(i // max(1, len(items) // 6 or 1), 5)]}',
                        'index': i})
        return out

    seg = None
    if gender == 'male':
        seg = decorate(males, reverse=False)
    elif gender == 'female':
        seg = decorate(females, reverse=True)

    return {
        'sample_rate': data.get('sample_rate', 16000),
        'num_speakers': data.get('num_speakers', len(speakers)),
        'gender_split': {'male': len(males), 'female': len(females), 'mid': len(mid)},
        'gender': gender or 'all',
        'count': len(seg) if seg is not None else len(males) + len(females),
        'items': seg if seg is not None else (decorate(males, False)[:20] + decorate(females, True)[:20]),
    }


# --------------------------------------------------------------------------
# 合成
# --------------------------------------------------------------------------
@router.get('/tts/speak')
def speak(
    text: str = Query(min_length=1, max_length=600),
    speaker_id: int = 42,
    pitch: float = 0.0,
    speed: float = 1.0,
    character: float = 0.5,
    user: User | None = Depends(_auth_optional),
) -> Response:
    """返回 WAV 音频，可直接作为 <audio src> 使用。"""
    _require(user)
    params = TTSParams(speaker_id=speaker_id, pitch_semitones=pitch,
                       speed=speed, character=character)
    try:
        data, meta = synthesize(text, params)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR,
                            f'合成失败：{type(exc).__name__}: {exc}') from exc
    if not data:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, '文本为空')
    return Response(
        content=data,
        media_type='audio/wav',
        headers={
            'X-Cache': 'hit' if meta.get('cached') else 'miss',
            'X-Duration': str(meta.get('duration', 0)),
            'X-Elapsed': str(meta.get('elapsed', 0)),
            'Cache-Control': 'no-cache',
        },
    )


class SpeakIn(BaseModel):
    text: str = Field(min_length=1, max_length=600)
    speaker_id: int = 42
    pitch_semitones: float = 0.0
    speed: float = 1.0
    character: float = 0.5


@router.get('/tts/preview')
def preview(
    speaker_id: int = 42,
    pitch: float = 0.0,
    speed: float = 1.0,
    character: float = 0.5,
    user: User | None = Depends(_auth_optional),
) -> Response:
    """试听：用固定句子合成，音色设置页在用户调参后即时对比。

    关键：这里必须跟随「当前选中的语音服务」。以前直接调本地引擎，
    结果设置页切到云端克隆音色后点试听，听到的还是本地预置嗓
    （实测切换前后字节完全一致），会被当成「切换没生效」。
    """
    u = _require(user)
    from app.providers import speech as speech_provider

    if speech_provider.uses_voice_clone():
        from app.services import voice_clone as vc

        ctl = chat_svc.get_controller(u.id)
        try:
            data, meta = vc.speak(PREVIEW_TEXT, ctl.resolve())
        except Exception as exc:  # noqa: BLE001
            raise _synth_error(exc) from exc
        return Response(
            content=data, media_type='audio/wav',
            headers={
                'X-Cache': 'hit' if meta.get('cached') else 'miss',
                'X-Duration': str(meta.get('duration', 0)),
                'X-Elapsed': str(meta.get('elapsed', 0)),
                'X-Engine': str(meta.get('engine', 'cloud')),
            },
        )

    params = TTSParams(speaker_id=speaker_id, pitch_semitones=pitch,
                       speed=speed, character=character)
    try:
        data, meta = synthesize(PREVIEW_TEXT, params)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR,
                            f'合成失败：{type(exc).__name__}: {exc}') from exc
    return Response(
        content=data, media_type='audio/wav',
        headers={
            'X-Cache': 'hit' if meta.get('cached') else 'miss',
            'X-Duration': str(meta.get('duration', 0)),
            'X-Elapsed': str(meta.get('elapsed', 0)),
            'X-Engine': 'local',
        },
    )


@router.post('/tts/synthesize')
def synthesize_json(
    body: SpeakIn,
    user: User | None = Depends(_auth_optional),
) -> dict:
    """返回 base64 编码的音频，便于前端用 JS 直接播放。"""
    import base64

    _require(user)
    params = TTSParams(speaker_id=body.speaker_id, pitch_semitones=body.pitch_semitones,
                       speed=body.speed, character=body.character)
    try:
        data, meta = synthesize(body.text, params)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR,
                            f'合成失败：{type(exc).__name__}: {exc}') from exc
    return {
        'audio_base64': base64.b64encode(data).decode(),
        'mime': 'audio/wav',
        'meta': meta,
    }


@router.get('/tts/current-speak')
def speak_current(
    text: str = Query(min_length=1, max_length=600),
    persona_id: int | None = Query(default=None),
    user: User | None = Depends(_auth_optional),
) -> Response:
    """按当前生效的语音参数合成（含情绪联动状态）。

    会自动分派：启用的是克隆音色就走云端克隆音色，否则走预置音色库。
    """
    u = _require(user)
    emotion = None
    # 合成前先判这句话的情绪：tts_custom 的「用…语气说」指令只认
    # resolved.emotion，不判就是永远的「中性」——听感上就是一条平线。
    try:
        from app.services import emotion as _emo

        _r = _emo.analyze_fast(text)
        _label = getattr(_r, 'raw_emotion', None) or getattr(_r, 'emotion', '') or ''
        if _label:
            emotion = (_label, float(getattr(_r, 'confidence', 0.0) or 0.0))
    except Exception as exc:  # noqa: BLE001 - 判情绪失败不能影响出声
        print(f'[tts] current-speak 情绪判定跳过：{type(exc).__name__}: {exc}')

    from app.services import voice_resolve as vr

    try:
        data, meta = vr.synth_for(
            u.id, int(persona_id) if persona_id else None, text, emotion=emotion)
    except Exception as exc:  # noqa: BLE001 - 统一由 _synth_error 翻成人话
        raise _synth_error(exc) from exc

    dec = vr.resolve_for(u.id, int(persona_id) if persona_id else None)
    print(f'[tts] current-speak p={dec.persona_id} engine={dec.engine} '
          f'voice={dec.voice} fallback={meta.get("fallback") or "-"}', flush=True)

    # 注意：HTTP 响应头必须能用 latin-1 编码，中文需先做百分号编码
    return Response(
        content=data, media_type='audio/wav',
        headers={
            'X-Voice-Source': 'clone' if meta.get('cloud_voice_id') else 'preset',
            'X-Voice-Engine': str(meta.get('engine', 'vits')),
            'X-Voice-Name': quote(str(meta.get('voice') or ''), safe=''),
            'X-Voice-Fallback': str(meta.get('fallback') or ''),
            'X-Persona': str(meta.get('persona_id') or ''),
            'X-Emotion': quote(str((emotion or ('', 0))[0]), safe=''),
            'X-Cache': 'hit' if meta.get('cached') else 'miss',
            # 同一句话的音频会随情绪状态变化，别让浏览器按 URL 缓存旧的一版
            # （旧版流式 wav 头是坏的，缓存住就会一直卡在 0:00）。
            'Cache-Control': 'no-store',
        },
    )


@router.get('/tts/engine-status')
def engine_status(user: User | None = Depends(_auth_optional)) -> dict:
    """「声息 → 语音合成」卡片用它显示**实际**在用哪个引擎。"""
    _require(user)
    from app.providers import speech as speech_provider
    from app.services import voice_clone as vc

    st = vc.engine_state()
    cur = speech_provider.current_id()
    entry = speech_provider.active_entry() or {}
    st.update({
        'selected': cur,
        'selected_label': entry.get('label') or cur,
        'selected_vendor': entry.get('vendor') or '',
    })
    return st


@router.get('/tts/stats')
def tts_stats() -> dict:
    from app.services import tts_cloud
    from app.services.tts import stats as tts_stats_fn

    return {
        'provider': settings.tts_provider,
        'cloud': tts_cloud.stats(),
        'local': tts_stats_fn(),
    }


@router.post('/tts/cache/clear')
def clear_tts_cache(user: User | None = Depends(_auth_optional)) -> dict:
    _require(user)
    from app.services import tts_cloud
    from app.services.tts import clear_cache
    from app.services.voice_clone import clear_tts_cache as clear_clone_cache

    return {'cleared': clear_cache() + clear_clone_cache() + tts_cloud.clear_cache()}
