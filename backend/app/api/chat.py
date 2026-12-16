"""对话接口：发送消息、流式回复、会话与消息管理。"""
from __future__ import annotations

import asyncio

import json
import logging
import time
import uuid
from pathlib import Path

from fastapi import (APIRouter, Body, Depends, File, Form, HTTPException, Query,
                     UploadFile, status)
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.api.deps import current_user, current_user_flexible
from app.config import get_settings
from app.db import get_db, session_scope
from app.models import (Conversation, EmotionLog, Message, Persona, User,
                        VoiceEventLog)
from app.services import asr as asr_svc
from app.services import chat as chat_svc

router = APIRouter(tags=['chat'])
settings = get_settings()
logger = logging.getLogger(__name__)

try:
    from zoneinfo import ZoneInfo
    _LOCAL_TZ = ZoneInfo('Asia/Shanghai')
except Exception:  # pragma: no cover - 没有 tzdata 时退回 UTC+8 偏移
    _LOCAL_TZ = None


def _trace_of(msg: Message):
    """取消息溯源快照；老消息没这列，返回 None 让前端不显示入口。"""
    raw = getattr(msg, 'meta_json', '') or ''
    if not raw:
        return None
    try:
        return json.loads(raw)
    except Exception:  # noqa: BLE001
        return None


def _local_ts(dt) -> str:
    """数据库里存的是 UTC 裸时间；返回给前端一律换成本地（东八）字符串。

    旧 chat.vue 直接用本地时间显示，所以以前看起来是对的；新链路把裸时间
    原样丢给了前端，于是晚上 18:54 会显示成上午 10:54。
    """
    if dt is None:
        return ''
    if dt.tzinfo is None:
        from datetime import timezone
        dt = dt.replace(tzinfo=timezone.utc)
    if _LOCAL_TZ is not None:
        dt = dt.astimezone(_LOCAL_TZ)
    else:
        from datetime import timedelta
        dt = dt + timedelta(hours=8)
    return dt.strftime('%Y-%m-%d %H:%M')

#: 语音消息上限
VOICE_MAX_BYTES = 20 * 1024 * 1024


def _wav_is_weak(data: bytes, min_seconds: float = 0.45, min_rms: float = 0.004) -> bool:
    """这段 wav 是不是「太短或几乎是静音」。

    respond_call 的第一句走 early 合成（攒够 0.4 秒就早退），短气泡常常
    只拿到开口前那段静音；实测 0.35 秒、数据全零，播出来就是她张了嘴没声。
    这里做个廉价体检，不合格就让调用方整句重合成。
    """
    import array
    import io
    import math
    import wave

    try:
        with wave.open(io.BytesIO(data), 'rb') as w:
            if w.getsampwidth() != 2:
                return False
            n, rate = w.getnframes(), w.getframerate()
            if not rate or n / float(rate) < min_seconds:
                return True
            raw = w.readframes(n)
    except Exception:  # noqa: BLE001
        return False
    a = array.array('h')
    a.frombytes(raw[: len(raw) // 2 * 2])
    if not a:
        return True
    step = max(1, len(a) // 4000)
    s = 0.0
    cnt = 0
    for i in range(0, len(a), step):
        v = a[i] / 32768.0
        s += v * v
        cnt += 1
    return cnt > 0 and math.sqrt(s / cnt) < min_rms

VOICE_MAX_SECONDS = 120
VOICE_ALLOWED_EXT = {'.wav', '.mp3', '.m4a', '.aac', '.ogg', '.opus',
                     '.webm', '.amr', '.silk'}


class SendIn(BaseModel):
    text: str = Field(min_length=1, max_length=2000)
    conversation_id: int | None = None


def _wav_seconds(data: bytes) -> float:
    """直接从 wav 字节量时长。meta 里偶尔没有 duration，落库就会是 0，
    前端只好拿字数估，显示成「2″」。用文件本身兜底最稳。"""
    import io
    import wave

    try:
        with wave.open(io.BytesIO(data), 'rb') as f:
            return round(f.getnframes() / float(f.getframerate() or 1), 2)
    except Exception:  # noqa: BLE001
        return 0.0


def _synth_voice_file(message_id: int, user_id: int) -> str | None:
    """把一条语音消息合成到磁盘，返回文件名；失败返回 None。

    抽出来是因为它有两处调用者：
      1) `POST /chat/voice/{id}`：用户点「听」时的兜底；
      2) `warm_voice()`：消息刚生成就在后台先合成好，这样点开即听，
         不用先等两三秒的「合成中…」。
    """
    from app.services import tts_cloud
    from app.services import voice_clone as vc

    with session_scope() as db:
        m = (db.query(Message)
             .join(Conversation, Conversation.id == Message.conversation_id)
             .filter(Message.id == message_id, Conversation.user_id == user_id)
             .first())
        if not m:
            return None
        if m.audio:  # 已经有了，直接复用
            return m.audio
        text = (m.transcript or m.content or '').strip()
        if not text:
            return None
        pid = (db.query(Conversation.persona_id)
               .filter(Conversation.id == m.conversation_id).scalar())
        ctl = chat_svc.get_controller(user_id, int(pid) if pid else None)
        # 语气：以前这里从不看情绪，所以合成永远是「中性」、行内标签永远不触发，
        # 听起来像播音而不是在说话。这里拿**这句要念的文本**过一遍情绪模型，
        # 然后把 expression 交给 VoiceController（它会决定音高/语速与情绪标签）。
        try:
            from app.services import emotion as _emo
            _r = _emo.analyze_fast(text)
            _label = getattr(_r, 'raw_emotion', None) or getattr(_r, 'emotion', '')
            _conf = float(getattr(_r, 'confidence', 0.0) or 0.0)
            ctl.observe(_label, _conf)
            print(f'[tts] emotion={_label} conf={_conf:.2f} expr={ctl.state.expression!r}', flush=True)
        except Exception as exc:  # noqa: BLE001
            logging.getLogger(__name__).debug('情绪识别失败，按中性合成：%s', exc)
        data, meta = vc.speak(text, ctl.resolve(), False)
        data = tts_cloud.fit_wav(data)
        name = f'msg{message_id}.wav'
        (_voice_dir(user_id) / name).write_bytes(data)
        m.audio = name
        m.duration = float(meta.get('duration') or 0.0) or _wav_seconds(data)
        if not m.transcript:
            m.transcript = text
        m.kind = 'voice'
        if m.role == 'assistant':
            m.content = ''
    return name


def warm_voice(message_id: int, user_id: int) -> None:
    """后台预合成：不阻塞回复，失败也不影响聊天（点开时还有兜底）。"""
    import threading

    def _run() -> None:
        try:
            _synth_voice_file(message_id, user_id)
        except Exception as exc:
            logging.getLogger(__name__).debug('忽略异常：exc', exc)

    threading.Thread(target=_run, daemon=True).start()


class VoiceIn(BaseModel):
    name: str = Field(default='默认音色', max_length=32)
    gender: str = 'female'
    speaker_id: int = 42
    pitch_semitones: float = 0.0
    speed: float = 1.0
    character: float = 0.5


def _voice_profile(body: VoiceIn):
    from app.services.voice import VoiceProfile

    return VoiceProfile(
        gender=body.gender, speaker_id=body.speaker_id,
        pitch_semitones=body.pitch_semitones, speed=body.speed,
        character=body.character, name=body.name,
    )


@router.post('/chat/send')
async def send(
    body: SendIn,
    user: User = Depends(current_user),
) -> dict:
    """非流式：一次性返回完整回复及本轮的情绪、检索、语音信息。"""
    import time as _tt
    _ta = _tt.perf_counter()
    try:
        turn = await chat_svc.respond(user.id, body.text, body.conversation_id)
    except Exception as exc:  # noqa: BLE001
        # 之前这里没有边界：任何异常都变成裸 500，前端只说「Internal Server Error」，
        # 日志里也拿不到堆栈（uvicorn 只写一行）。现在记全栈、回 503 带类型。
        logger.exception('[chat.send] 失败: %s', exc)
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            f'这一轮没回上来（{type(exc).__name__}），稍后再发一次',
        ) from exc
    _tb = _tt.perf_counter()
    out = turn.to_dict()
    print(f'[api] respond={_tb-_ta:.2f}s to_dict={_tt.perf_counter()-_tb:.2f}s', flush=True)
    # 她这次是「发语音」→ 立刻在后台合成好，用户点开就是即时播放
    if out.get('reply_is_voice') and out.get('assistant_message_id'):
        warm_voice(int(out['assistant_message_id']), user.id)
    return out


@router.post('/chat/stream')
async def stream(
    body: SendIn,
    user: User = Depends(current_user),
) -> StreamingResponse:
    """流式：SSE 推送 meta / delta / end 三类事件。"""

    async def gen():
        try:
            async for evt in chat_svc.respond_stream(user.id, body.text, body.conversation_id):
                # 语音条要能「点开就播」，就得在回复刚落库时就开始合成；
                # 非流式接口在下面 send() 里做，流式这边原来漏了这一句 ——
                # 漏掉的后果是流式链路下语音条只能点一下等两三秒才响。
                if (evt.get('type') == 'end' and evt.get('reply_is_voice')
                        and evt.get('assistant_message_id')):
                    warm_voice(int(evt['assistant_message_id']), user.id)
                yield f'data: {json.dumps(evt, ensure_ascii=False)}\n\n'
        except Exception as exc:  # noqa: BLE001
            err = {'type': 'error', 'message': f'{type(exc).__name__}: {exc}'}
            yield f'data: {json.dumps(err, ensure_ascii=False)}\n\n'
        yield 'data: [DONE]\n\n'

    return StreamingResponse(
        gen(),
        media_type='text/event-stream',
        headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'},
    )


@router.post('/chat/conversations')
def create_conversation(
    body: dict | None = Body(default=None),
    user: User = Depends(current_user),
) -> dict:
    """开一段新对话。

    用途一：前端以后要能「清空上下文重来」。
    用途二（现在就要用）：评测必须每条用例一个空会话，
    否则模型看着累积的历史自我强化，同一份用例跑三轮能给出 0% / 35% / 85%。

    前端切了人物之后要按「这一位」开会话：请求里带 persona_id 就用它，
    否则回落到当前激活人格。以前这里忽略 persona_id，切了人之后新会话
    仍绑在旧人格上，两边的消息就串在一起了。
    """
    want = None
    if isinstance(body, dict) and body.get('persona_id'):
        try:
            want = int(body['persona_id'])
        except (TypeError, ValueError):
            want = None
    with session_scope() as db:
        persona_id = None
        if want:
            owned = db.query(Persona).filter(
                Persona.id == want, Persona.user_id == user.id).first()
            if owned:
                persona_id = owned.id
        if persona_id is None:
            active = db.query(Persona).filter(
                Persona.user_id == user.id, Persona.is_active.is_(True)).first()
            if active:
                persona_id = active.id
        conv = Conversation(user_id=user.id, title='新对话', persona_id=persona_id)
        db.add(conv)
        db.flush()
        return {'id': conv.id, 'persona_id': persona_id}


@router.get('/chat/conversations')
def list_conversations(
    persona_id: int | None = None,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
) -> dict:
    query = db.query(Conversation).filter(Conversation.user_id == user.id)
    if persona_id:
        # 前端带着「当前在演谁」来查，免得切了人格还看到上一个人的聊天
        query = query.filter(Conversation.persona_id == persona_id)
    rows = (query
            .order_by(Conversation.updated_at.desc(), Conversation.id.desc())
            .limit(50).all())
    return {
        'count': len(rows),
        'items': [
            {
                'id': c.id, 'title': c.title, 'persona_id': c.persona_id,
                'updated_at': c.updated_at.strftime('%Y-%m-%d %H:%M') if c.updated_at else '',
                'message_count': db.query(Message).filter(Message.conversation_id == c.id).count(),
            }
            for c in rows
        ],
    }


@router.get('/chat/conversations/{conversation_id}/messages')
def list_messages(
    conversation_id: int,
    limit: int = 100,
    after_id: int = 0,
    include_call: bool = False,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
) -> dict:
    conv = db.query(Conversation).filter(
        Conversation.id == conversation_id, Conversation.user_id == user.id
    ).first()
    if not conv:
        raise HTTPException(status.HTTP_404_NOT_FOUND, '会话不存在')
    # after_id>0 时只回增量：前端轮询「她有没有主动发消息」用，
    # 每 15 秒拉一次全量历史太浪费，也会把正在上屏的旧消息重排。
    q = db.query(Message).filter(Message.conversation_id == conversation_id)
    # 通话里说的话（origin='call'）也落在这个会话里，她才能记得；
    # 但聊天页不该看到 —— 用户 11-11 报的第 4 条就是它。
    if not include_call:
        q = q.filter(Message.origin != 'call')
    if after_id:
        rows = (q.filter(Message.id > after_id)
                .order_by(Message.id.asc()).limit(min(limit, 500)).all())
        return {
            'conversation_id': conversation_id,
            'title': conv.title,
            'incremental': True,
            'items': [
                {
                    'id': m.id, 'role': m.role, 'content': m.content,
                    'emotion': m.emotion, 'kind': m.kind or 'text',
                    'audio': m.audio or '', 'duration': m.duration or 0.0,
                    # 增量分支以前漏了 transcript：轮询拿回来的语音条「转文字」
                    # 只能显示占位「[语音]」（用户 11-30 报的「点了只显示语音」）
                    'transcript': m.transcript or '',
                    'origin': m.origin or 'chat',
                    'created_at': _local_ts(m.created_at),
                    'trace': _trace_of(m),
                }
                for m in rows
            ],
        }
    # 取「最近 limit 条」而不是「最前面 limit 条」：会话长了以后，
    # 正序取前 N 条会让界面永远停在最早的那批消息上。
    rows = (q.order_by(Message.id.desc()).limit(min(limit, 500)).all())
    rows.reverse()
    return {
        'conversation_id': conversation_id,
        'title': conv.title,
        'items': [
            {
                'id': m.id, 'role': m.role, 'content': m.content,
                'emotion': m.emotion,
                'kind': m.kind or 'text',
                'audio': m.audio or '',
                'duration': m.duration or 0.0,
                # 识别文本给前端但不默认展示：用户右键「语音转文本」时才显示出来
                'transcript': m.transcript or '',
                'origin': m.origin or 'chat',
                'created_at': _local_ts(m.created_at),
                'trace': _trace_of(m),
            }
            for m in rows
        ],
    }


@router.delete('/chat/conversations/{conversation_id}')
def delete_conversation(
    conversation_id: int,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
) -> dict:
    conv = db.query(Conversation).filter(
        Conversation.id == conversation_id, Conversation.user_id == user.id
    ).first()
    if not conv:
        raise HTTPException(status.HTTP_404_NOT_FOUND, '会话不存在')
    # 情绪日志和语音日志都挂在单条消息上（emotion_logs.message_id / voice_event_logs.message_id），
    # 不先删它们，删消息会撞外键 1451。
    msg_ids = [r[0] for r in db.query(Message.id).filter(
        Message.conversation_id == conversation_id).all()]
    if msg_ids:
        db.query(EmotionLog).filter(EmotionLog.message_id.in_(msg_ids)).delete(
            synchronize_session=False)
        db.query(VoiceEventLog).filter(VoiceEventLog.message_id.in_(msg_ids)).delete(
            synchronize_session=False)
    db.query(Message).filter(Message.conversation_id == conversation_id).delete(
        synchronize_session=False)
    db.delete(conv)
    db.commit()
    return {'deleted': conversation_id}


# --------------------------------------------------------------------------
# 音色配置
# --------------------------------------------------------------------------
@router.get('/voice/configs')
def list_voice_configs(user: User = Depends(current_user)) -> dict:
    items = chat_svc.list_voice_configs(user.id)
    return {'count': len(items), 'items': items}


@router.post('/voice/configs')
def create_voice_config(body: VoiceIn, user: User = Depends(current_user)) -> dict:
    cid = chat_svc.save_voice_config(user.id, _voice_profile(body), activate=True)
    return {'id': cid, 'message': '已保存并启用'}


@router.put('/voice/configs/{config_id}')
def update_voice_config(
    config_id: int,
    body: VoiceIn,
    user: User = Depends(current_user),
) -> dict:
    if not chat_svc.update_voice_config(user.id, config_id, _voice_profile(body)):
        raise HTTPException(status.HTTP_404_NOT_FOUND, '配置不存在')
    return {'id': config_id, 'message': '已更新'}


@router.post('/voice/configs/{config_id}/activate')
def activate_voice_config(config_id: int, user: User = Depends(current_user)) -> dict:
    if not chat_svc.activate_voice_config(user.id, config_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, '配置不存在')
    return {'id': config_id, 'message': '已启用'}


@router.delete('/voice/configs/{config_id}')
def delete_voice_config(config_id: int, user: User = Depends(current_user)) -> dict:
    if not chat_svc.delete_voice_config(user.id, config_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, '配置不存在')
    return {'deleted': config_id}


@router.get('/voice/current')
def current_voice(persona_id: int | None = None,
                  user: User = Depends(current_user)) -> dict:
    """当前生效的语音参数（含是否处于情绪联动状态）。"""
    # 显示「此刻真正会用哪条声音」：强制重读数据库，别拿缓存里的旧 profile
    ctl = chat_svc.get_controller(user.id, persona_id, refresh_profile=True)
    v = ctl.resolve()
    eff = v.to_dict()
    # 参考音频音质检查：早期版本保存的音色参考音频被降到了 16kHz，
    # 高频已丢失、合成会有金属杂音，前端据此提示用户重新克隆。
    if getattr(v, 'is_clone', False):
        sr = chat_svc._ref_sample_rate(getattr(v, 'clone_ref_wav', ''))
        eff['reference_sr'] = sr
        eff['low_quality'] = bool(sr and sr < 44100)
    return {
        'profile': ctl.profile.to_dict(),
        'effective': eff,
        'emotion_state': ctl.state.to_dict(),
    }


# --------------------------------------------------------------------------
# 语音消息
# --------------------------------------------------------------------------
def _voice_dir(user_id: int) -> Path:
    d = Path(settings.upload_dir) / f'u{user_id}' / 'voice'
    d.mkdir(parents=True, exist_ok=True)
    return d


@router.post('/chat/voice')
async def send_voice(
    file: UploadFile = File(...),
    conversation_id: int | None = Form(default=None),
    user: User = Depends(current_user),
) -> dict:
    """发一条语音消息。

    用户要的是**微信那样发语音**，所以：
      - 前端展示成语音气泡，**不显示文字**
      - 但系统内部必须知道说了什么才能回复，所以照常做识别
      - 识别文本存进 transcript，用户右键「语音转文本」时才看到

    同时返回本条语音的识别结果与助手的回复。
    """
    if not asr_svc.available():
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, '语音识别模型未就绪')

    ext = Path(file.filename or '').suffix.lower() or '.webm'
    if ext not in VOICE_ALLOWED_EXT:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f'不支持的音频格式 {ext}')

    d = _voice_dir(user.id)
    name = f'{uuid.uuid4().hex[:16]}{ext}'
    dst = d / name

    size = 0
    with open(dst, 'wb') as f:
        while True:
            chunk = await file.read(1 << 20)
            if not chunk:
                break
            size += len(chunk)
            if size > VOICE_MAX_BYTES:
                f.close()
                dst.unlink(missing_ok=True)
                raise HTTPException(status.HTTP_400_BAD_REQUEST,
                                    f'语音超过 {VOICE_MAX_BYTES // 1024 // 1024}MB')
            f.write(chunk)
    if size < 512:
        dst.unlink(missing_ok=True)
        raise HTTPException(status.HTTP_400_BAD_REQUEST, '录得太短了')

    # 转成 16k 再识别；失败就把文件删掉，不留垃圾
    wav = dst.with_suffix('.16k.wav')
    try:
        from app.api.asr import to_wav16
        to_wav16(dst, wav)
    except Exception as exc:  # noqa: BLE001
        dst.unlink(missing_ok=True)
        raise HTTPException(status.HTTP_400_BAD_REQUEST,
                            f'音频无法解析：{exc}') from exc

    try:
        r = asr_svc.transcribe_wav(wav)
    finally:
        wav.unlink(missing_ok=True)

    if not r.text:
        dst.unlink(missing_ok=True)
        return {'ok': False, 'message': '没有听清，再说一次？',
                'conversation_id': conversation_id or 0}

    if r.duration and r.duration > VOICE_MAX_SECONDS:
        dst.unlink(missing_ok=True)
        raise HTTPException(status.HTTP_400_BAD_REQUEST,
                            f'语音 {r.duration:.0f} 秒，超过 {VOICE_MAX_SECONDS} 秒上限')

    turn = await chat_svc.respond(
        user.id, r.text, conversation_id,
        user_voice={'audio': name, 'duration': round(r.duration, 2)})
    out = turn.to_dict()
    # turn.failed 时上层会拿到 ok=False，别让前端以为这轮成功、把失败气承载当成正常回复
    out['ok'] = not bool(out.get('failed'))
    out['asr'] = r.to_dict()
    return out


@router.post('/chat/call-reply')
async def call_reply(
    file: UploadFile = File(...),
    conversation_id: int | None = Form(default=None),
    user: User = Depends(current_user),
) -> dict:
    """通话页专用：一次请求拿到「她的回话 + 第一口气泡的语音」。

    为什么单独做一个接口：原来是两步走——先 `/chat/voice` 拿文字，再
    `/tts/current-speak?text=` 拿音频。两步意味着两倍网络往返，而且第二
    次返回的是**整段**回话的音频，合成时间随长度线性增长。打电话时这些
    都算在「对方多久出声」里。

    这里合成**只做第一口气泡**：她先发出一声最短的应答（「哦？」「咋啦」），
    后面的气泡由前端按节奏继续拉 `/tts/current-speak`，听感上就是她一句句说，
    而不是等一长段音频生成完才开口。

    响应头里带 `X-Call-Asr-Ms / X-Call-Think-Ms / X-Call-Tts-Ms`，
    用来在真机上核对 3 秒预算花在哪，不用翻日志。
    """
    import time

    if not asr_svc.available():
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, '语音识别模型未就绪')

    ext = Path(file.filename or '').suffix.lower() or '.webm'
    if ext not in VOICE_ALLOWED_EXT:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f'不支持的音频格式 {ext}')

    d = _voice_dir(user.id)
    name = f'{uuid.uuid4().hex[:16]}{ext}'
    dst = d / name
    size = 0
    with open(dst, 'wb') as f:
        while True:
            chunk = await file.read(1 << 20)
            if not chunk:
                break
            size += len(chunk)
            if size > VOICE_MAX_BYTES:
                f.close()
                dst.unlink(missing_ok=True)
                raise HTTPException(status.HTTP_400_BAD_REQUEST, '语音太大')
            f.write(chunk)
    if size < 512:
        dst.unlink(missing_ok=True)
        raise HTTPException(status.HTTP_400_BAD_REQUEST, '录得太短了')

    t_asr = time.time()
    wav = dst.with_suffix('.16k.wav')
    try:
        from app.api.asr import to_wav16

        to_wav16(dst, wav)
        r = asr_svc.transcribe_wav(wav)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        dst.unlink(missing_ok=True)
        raise HTTPException(status.HTTP_400_BAD_REQUEST,
                            f'音频无法解析：{exc}') from exc
    finally:
        wav.unlink(missing_ok=True)

    if not r.text:
        dst.unlink(missing_ok=True)
        return {'ok': False, 'message': '没有听清，再说一次？'}
    if r.duration and r.duration > VOICE_MAX_SECONDS:
        dst.unlink(missing_ok=True)
        raise HTTPException(status.HTTP_400_BAD_REQUEST, '这段语音太长了')
    asr_ms = int((time.time() - t_asr) * 1000)

    t_think = time.time()
    turn = await chat_svc.respond(
        user.id, r.text, conversation_id,
        user_voice={'audio': name, 'duration': round(r.duration, 2)},
        for_call=True, origin='call')
    think_ms = int((time.time() - t_think) * 1000)

    out = turn.to_dict()
    out['ok'] = True
    out['asr'] = r.to_dict()
    out['timing'] = {'asr_ms': asr_ms, 'think_ms': think_ms, 'tts_ms': 0}

    bubbles = [str(b) for b in (turn.bubbles or []) if str(b).strip()]
    out['bubbles'] = bubbles
    if not bubbles:
        return out

    # 只合成第一口气泡：云端第一包 ~0.9 秒就到，攒够 0.4 秒先开口，
    # 不等整句合成完（整句要 2.2 秒，3 秒目标就没了）。
    # 为什么不用「边生成边合成」：实测流式首字比非流式整句还慢（首字 3.1 秒 vs
    # 整句 2.0 秒），并行反而更久，所以还是整句拿完立刻合成。
    t_tts = time.time()
    try:
        from app.services import voice_clone as vc

        _pid = ((turn.persona or {}).get('persona_id')
                or (turn.persona or {}).get('id'))
        from app.services import voice_resolve as vr

        # early=True 在百炼链路上会截成「够开口的一小段」，通话里听起来就是
        # 最后一个字没说完；这里改成整句合成，宁可晚半秒也不能吞字。
        audio, meta = await asyncio.to_thread(
            vr.synth_for, user.id, int(_pid) if _pid else None, bubbles[0],
            early=False)
        from app.services import tts_cloud

        audio = tts_cloud.fit_wav(audio)
        fast = d / f'{uuid.uuid4().hex[:16]}.reply.wav'
        fast.write_bytes(audio)
        out['audio'] = fast.name
        out['audio_meta'] = {'engine': meta.get('engine'),
                             'duration': meta.get('duration'),
                             'cached': bool(meta.get('cached')),
                             'first_packet': meta.get('first_packet')}
    except Exception as exc:  # noqa: BLE001
        # 合成失败照样把文字给她，通话不中断
        out['audio'] = ''
        out['audio_error'] = f'{type(exc).__name__}: {exc}'
    out['timing']['tts_ms'] = int((time.time() - t_tts) * 1000)
    out['timing']['total_ms'] = (out['timing']['asr_ms'] + out['timing']['think_ms']
                                 + out['timing']['tts_ms'])
    return out


@router.post('/chat/call-stream')
async def call_stream(
    file: UploadFile = File(...),
    conversation_id: int | None = Form(default=None),
    user: User = Depends(current_user),
):
    """通话用的流式接口：文字和音频各走各的事件，谁先好谁先到。

    为什么不再用 `/chat/call-reply` 那个「一次返回全部」的版本：
    - 那个接口要等**所有气泡都写完**才返回，前端只能整段等；
    - 之后每个气泡还要再走一次 `/tts/current-speak`，排队合成，
      于是「文字早已上屏、声音三秒后才来」；
    - 而且第一个气泡播完才开始合成第二个，中间必然断档。

    这里改成 SSE，一条连接里推三种事件：
    `asr` 识别文本 → `bubble` 每条气泡的文字 → `audio` 每条气泡的音频（base64 wav）
    → `done` 收尾统计。首句在模型写第一行时就开始合成（`respond_call` 里已经在跑），
    其余句一拿到文字就并行塞进线程池，按序号依次下发——文字和声音不再互相等。
    """
    import asyncio
    import base64
    import time

    if not asr_svc.available():
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, '语音识别模型未就绪')

    ext = Path(file.filename or '').suffix.lower() or '.webm'
    if ext not in VOICE_ALLOWED_EXT:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f'不支持的音频格式 {ext}')

    d = _voice_dir(user.id)
    name = f'{uuid.uuid4().hex[:16]}{ext}'
    dst = d / name
    size = 0
    with open(dst, 'wb') as f:
        while True:
            chunk = await file.read(1 << 20)
            if not chunk:
                break
            size += len(chunk)
            if size > VOICE_MAX_BYTES:
                f.close()
                dst.unlink(missing_ok=True)
                raise HTTPException(status.HTTP_400_BAD_REQUEST, '语音太大')
            f.write(chunk)
    if size < 512:
        dst.unlink(missing_ok=True)
        raise HTTPException(status.HTTP_400_BAD_REQUEST, '录得太短了')

    async def _events():
        def sse(kind: str, payload: dict) -> str:
            return f'event: {kind}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n'

        t0 = time.time()
        try:
            t_asr = time.time()
            wav = dst.with_suffix('.16k.wav')
            try:
                from app.api.asr import to_wav16

                to_wav16(dst, wav)
                r = asr_svc.transcribe_wav(wav)
            finally:
                wav.unlink(missing_ok=True)
            asr_ms = int((time.time() - t_asr) * 1000)

            if not r.text:
                yield sse('error', {'message': '没有听清，再说一次？'})
                return
            yield sse('asr', {'text': r.text, 'ms': asr_ms,
                              'duration': round(r.duration or 0.0, 2)})

            t_think = time.time()
            turn, audio_fut = await chat_svc.respond_call(
                user.id, r.text, conversation_id,
                user_voice={'audio': name, 'duration': round(r.duration, 2)})
            # 这一轮是谁在说话，必须以 turn.persona 为准；
            # 之前这里引用的 _pid 在通话入口里根本没定义，后续气泡合成会落到全局音色。
            pid = (turn.persona or {}).get('persona_id')
            think_ms = int((time.time() - t_think) * 1000)

            bubbles = [str(b) for b in (turn.bubbles or []) if str(b).strip()]
            if not bubbles:
                yield sse('error', {'message': '这次没接上话'})
                return
            for i, b in enumerate(bubbles):
                ev = {'index': i, 'text': b,
                      'conversation_id': turn.conversation_id,
                      'message_id': turn.assistant_message_id}
                # 第一句就把情绪带上：桌宠的神态要在她开口前就变，而不是等 done
                if i == 0:
                    try:
                        ev['emotion'] = turn.emotion.to_dict()
                    except Exception as exc:
                        logging.getLogger(__name__).debug('忽略异常：exc', exc)
                yield sse('bubble', ev)

            from app.services import tts_cloud
            from app.services import voice_clone as vc

            def _synth(text: str) -> tuple[bytes, dict]:
                from app.services import voice_resolve as vr

                data, meta = vr.synth_for(
                    user.id, int(pid) if pid else None, text, early=False)
                return tts_cloud.fit_wav(data), meta

            loop = asyncio.get_running_loop()
            # 首句：respond_call 里模型写第一行时就开始合成了，这里只是把它取回来
            first_audio_ms = 0
            try:
                audio, meta = await audio_fut
                first_audio_ms = int((time.time() - t0) * 1000)
                # early 音频不合格（太短/几乎静音）就整句重合成，宁可多等一秒
                if _wav_is_weak(audio):
                    audio, meta = await loop.run_in_executor(None, _synth, bubbles[0])
                    first_audio_ms = int((time.time() - t0) * 1000)
                # early 合成给的 duration 是「提前返回那一段」的时长，
                # 和真正下发的字节长度经常对不上（实测 0.8s vs 真实 2.40s）。
                # 直接量字节，保证前端拿到的时长和音频一致。
                dur = _wav_seconds(audio) or float(meta.get('duration') or 0.0)
                yield sse('audio', {'index': 0, 'ms': first_audio_ms,
                                    'engine': meta.get('engine'),
                                    'duration': round(dur, 2),
                                    'data': base64.b64encode(audio).decode()})
            except Exception as exc:  # noqa: BLE001
                yield sse('audio_error', {'index': 0,
                                          'message': f'{type(exc).__name__}: {exc}'[:160]})

            # 其余句子：流水线深度 1 —— 第 i 句在播时，第 i+1 句已经在合成。
            # 以前是一次性把所有气泡都丢线程池：一来云 TTS 会被瞬时限流，
            # 二来用户挂断后那些合成任务照样跑完、字节没人收，白花钱。
            # 现在最多只有 1 个预取任务在手，断连时在 finally 里取消它。
            next_fut: asyncio.Future | None = None
            try:
                if len(bubbles) > 1:
                    next_fut = loop.run_in_executor(None, _synth, bubbles[1])
                for i in range(1, len(bubbles)):
                    task, next_fut = next_fut, None
                    if i + 1 < len(bubbles):
                        next_fut = loop.run_in_executor(None, _synth, bubbles[i + 1])
                    try:
                        audio, meta = await task
                        dur = _wav_seconds(audio) or float(meta.get('duration') or 0.0)
                        yield sse('audio', {'index': i,
                                            'ms': int((time.time() - t0) * 1000),
                                            'engine': meta.get('engine'),
                                            'duration': round(dur, 2),
                                            'data': base64.b64encode(audio).decode()})
                    except Exception as exc:  # noqa: BLE001
                        yield sse('audio_error', {'index': i,
                                                  'message': f'{type(exc).__name__}: {exc}'[:160]})
            except (GeneratorExit, asyncio.CancelledError):
                raise
            finally:
                if next_fut is not None and not next_fut.done():
                    next_fut.cancel()

            yield sse('done', {
                'conversation_id': turn.conversation_id,
                'user_message_id': turn.user_message_id,
                'assistant_message_id': turn.assistant_message_id,
                'bubbles': bubbles,
                'timing': {'asr_ms': asr_ms, 'think_ms': think_ms,
                           'first_audio_ms': first_audio_ms,
                           'total_ms': int((time.time() - t0) * 1000)},
                'emotion': turn.emotion.to_dict(),
            })
        except Exception as exc:  # noqa: BLE001
            yield sse('error', {'message': f'{type(exc).__name__}: {exc}'[:200]})

    return StreamingResponse(_events(), media_type='text/event-stream',
                             headers={'Cache-Control': 'no-cache',
                                      'X-Accel-Buffering': 'no'})


@router.post('/chat/voice/{message_id}')
async def make_voice(
    message_id: int,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
) -> dict:
    """把一条回复合成为语音条（点「听」时的兜底；正常情况已被 warm_voice 预合成）。

    为什么不在回复链路里同步合成：文字先上屏才自然，每条回复都等 TTS 会把
    「秒回」拖成两三秒。所以回复时只在后台预合成（`warm_voice`），
    用户点开时文件基本已经在磁盘上，直接播放。
    """
    import asyncio

    m = (db.query(Message)
         .join(Conversation, Conversation.id == Message.conversation_id)
         .filter(Message.id == message_id, Conversation.user_id == user.id)
         .first())
    if not m:
        raise HTTPException(status.HTTP_404_NOT_FOUND, '消息不存在')
    if m.audio:
        return {'audio': m.audio, 'duration': float(m.duration or 0.0),
                'cached': True}
    if not (m.transcript or m.content or '').strip():
        raise HTTPException(status.HTTP_400_BAD_REQUEST, '这条没有可以念的文字')

    try:
        name = await asyncio.to_thread(_synth_voice_file, message_id, user.id)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status.HTTP_502_BAD_GATEWAY,
                            f'语音合成失败：{type(exc).__name__}: {exc}'[:180]) from exc
    if not name:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, '这条没有可以念的文字')
    db.expire_all()
    m = (db.query(Message)
         .join(Conversation, Conversation.id == Message.conversation_id)
         .filter(Message.id == message_id, Conversation.user_id == user.id)
         .first())
    dur = float((m.duration if m else 0) or 0.0)
    if dur <= 0 and name:
        # 后台预合成与本次合成偶尔撞车，行里的 duration 还是 0；用文件本身兜底，
        # 否则前端只能按字数估时长，8 个字就显示成「2″」。
        try:
            dur = _wav_seconds((_voice_dir(user.id) / name).read_bytes())
        except OSError:
            dur = 0.0
    return {'audio': name, 'duration': dur}


@router.get('/chat/audio/{name}')
def get_audio(
    name: str,
    user: User = Depends(current_user_flexible),
):
    """读取自己的语音消息。

    用 flexible 依赖而不是普通依赖：浏览器的 <audio> 标签不能自定义请求头，
    音频地址只能把令牌挂在查询参数上。
    """
    # 只允许纯文件名，挡住 ../ 之类的路径穿越
    safe = Path(name).name
    if safe != name or not safe:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, '文件名非法')
    p = _voice_dir(user.id) / safe
    if not p.is_file():
        raise HTTPException(status.HTTP_404_NOT_FOUND, '语音不存在')
    return FileResponse(str(p), media_type='audio/wav' if p.suffix == '.wav'
                        else 'audio/mpeg', filename=safe)
