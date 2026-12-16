"""云端语音合成（阿里云百炼 · qwen-audio-tts）。

为什么换云端：本地两条路都断在 8kHz。
  - sherpa VITS 预置音色：不像本人，调音只能变调，听感发闷；
  - 本地零样本克隆：参考音频来自微信语音，本质是 16kHz，而声码器在
    24kHz 上工作，8kHz 以上全靠脑补，出来就是金属音（该引擎已移除）。
云端在 24kHz 上合成，且支持行内情绪标签，实测相似度与情绪可辨性都过线。

关于情绪标签：这是本模块和本地引擎最大的区别。标签以 `[sad]` 这种形式写在
正文最前面，只改变韵律、不会被念出来（已验证）。一开始我按 CosyVoice 的写法
把「用委屈的语气说」拼在正文前，结果模型把这句指令当正文读了——所以这里
只用行内标签。

关于离线：本系统定位是必须联网，网络不可用时**不做本地降级**，直接抛
OfflineError，由接口层翻译成一句人话给用户看。
"""
from __future__ import annotations

import asyncio
import json
import requests
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

from app.config import get_settings

settings = get_settings()

#: 情绪 -> 行内标签。键取自情绪分类模型的 7 类输出（见 services/voice.py）
EMOTION_TAGS: dict[str, str] = {
    '悲伤': '[sad]',
    '愤怒': '[angry]',
    '高兴': '[happy]',
    '恐惧': '[fear]',
    '厌恶': '[disgust]',
    '惊讶': '[surprised]',
    '喜好': '[happy]',      # 没有更贴的标签，用高兴近似
}

#: 这些标点在行内标签之后仍能正常断句，无需清理
_CACHE_MAX = 120
_CACHE: dict[str, tuple[bytes, dict]] = {}
_CACHE_ORDER: list[str] = []
_CACHE_LOCK = threading.Lock()

_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix='tts-cloud')


class OfflineError(RuntimeError):
    """网络不可用。系统不支持离线，调用方应把这个原因原样告诉用户。"""


class CloudError(RuntimeError):
    """云端返回了错误（鉴权失败、音色不存在、配额用尽等）。"""


def available() -> bool:
    """云端是否已配置好。没配 key 或音色 ID 时调用方应回落到本地。"""
    return bool(settings.dashscope_api_key and settings.cosyvoice_voice_id)


def tag_for(emotion: str | None) -> str:
    return EMOTION_TAGS.get((emotion or '').strip(), '')


# --------------------------------------------------------------------------
# 协议
# --------------------------------------------------------------------------
def _task_msg(action: str, task_id: str, payload: dict) -> str:
    header = {'action': action, 'task_id': task_id, 'streaming': 'duplex'}
    return json.dumps({'header': header, 'payload': payload}, ensure_ascii=False)


def _is_network_error(exc: BaseException) -> bool:
    """区分"网断了"和"服务端拒绝"。

    网络类异常都继承自 OSError（含 socket.gaierror / ConnectionRefusedError）；
    websockets 的握手失败则是 InvalidStatus，属于服务端明确拒绝，不算断网。
    """
    if isinstance(exc, (TimeoutError, OSError)):
        return not getattr(exc, 'status_code', None)
    name = type(exc).__name__
    return name in {'ConnectionClosed', 'ConnectionClosedError', 'InvalidHandshake'}


async def _synth_async(text: str, tag: str, rate: float, fmt: str = 'wav',
                       timeout: float = 30.0,
                       early_bytes: int = 0,
                       voice: str = '') -> tuple[bytes, float]:
    import websockets

    if not settings.dashscope_api_key:
        raise CloudError('未配置 DASHSCOPE_API_KEY')

    task_id = uuid.uuid4().hex
    body = f'{tag}{text}' if tag else text
    payload = {
        'task_group': 'audio',
        'task': 'tts',
        'function': 'SpeechSynthesizer',
        'model': settings.dashscope_tts_model,
        'parameters': {
            'text_type': 'PlainText',
            'voice': (voice or settings.cosyvoice_voice_id),
            'format': fmt,
            'sample_rate': 24000,
            'volume': 50,
            'rate': float(rate),
            'pitch': 1.0,          # 复刻音色不改音高，改了就不是那个人了
        },
        'input': {},
    }
    headers = {'Authorization': f'bearer {settings.dashscope_api_key}'}

    audio = bytearray()
    first: float | None = None
    t0 = time.perf_counter()
    ws = None
    early_done = False
    try:
        ws = await websockets.connect(settings.dashscope_ws_url,
                                      additional_headers=headers,
                                      max_size=None, open_timeout=10,
                                      # websockets 15 默认会读 HTTPS_PROXY/ALL_PROXY，
                                      # 而 Clash 常把 ALL_PROXY 写成 socks://（缺 5），
                                      # 一读就抛 InvalidProxy：百炼是境内服务，直连即可。
                                      proxy=None)
        await ws.send(_task_msg('run-task', task_id, payload))
        while True:
            raw = await asyncio.wait_for(ws.recv(), timeout=timeout)
            if isinstance(raw, (bytes, bytearray)):
                if first is None:
                    first = time.perf_counter() - t0
                audio.extend(raw)
                # early_bytes>0：攒够一小段能播的就收工，不等整句合成完。
                # 通话首句只用它开口，剩下的气泡前端会逐个再要。
                if early_bytes and len(audio) >= early_bytes:
                    early_done = True
                    break
                continue
            evt = json.loads(raw)
            act = evt.get('header', {}).get('event', '')
            if act == 'task-started':
                await ws.send(_task_msg('continue-task', task_id,
                                        {'input': {'text': body}}))
                await ws.send(_task_msg('finish-task', task_id, {'input': {}}))
            elif act == 'task-failed':
                msg = evt.get('header', {}).get('error_message') or str(evt)
                raise CloudError(f'云端合成失败：{msg}')
            elif act == 'task-finished':
                break
    except (CloudError, OfflineError):
        raise
    except Exception as exc:  # noqa: BLE001
        if _is_network_error(exc):
            raise OfflineError('网络不可用，本系统需要联网才能合成语音') from exc
        raise CloudError(f'{type(exc).__name__}: {exc}') from exc
    finally:
        # 早收时**不要**等流式连接正常关闭：服务端还在推剩下的音频，
        # 优雅关闭会一直等它收尾（实测多等 1 秒以上），直接丢掉这条连接。
        if ws is not None:
            try:
                if early_done:
                    await asyncio.wait_for(ws.close(), timeout=0.05)
                else:
                    await ws.close()
            except Exception:  # noqa: BLE001
                pass

    if not audio:
        raise CloudError('云端没有返回音频数据')
    return bytes(audio), (first or 0.0)


def _run_sync(coro):
    """在同步上下文里跑协程；若已在事件循环中，则挪到线程池，避免嵌套循环报错。"""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    return _POOL.submit(asyncio.run, coro).result()


# --------------------------------------------------------------------------
# 对外接口
# --------------------------------------------------------------------------
def _wav_duration(data: bytes, fallback_sr: int = 24000) -> float:
    """从头算时长：优先读 WAV 头的 fmt 段，读不出来就按 24kHz 16bit 单声道估。"""
    try:
        if data[:4] == b'RIFF' and data[8:12] == b'WAVE':
            pos = 12
            sr, ch, bits = fallback_sr, 1, 16
            while pos + 8 <= len(data):
                cid = data[pos:pos + 4]
                size = int.from_bytes(data[pos + 4:pos + 8], 'little')
                if cid == b'fmt ':
                    ch = int.from_bytes(data[pos + 10:pos + 12], 'little') or 1
                    sr = int.from_bytes(data[pos + 12:pos + 16], 'little') or fallback_sr
                    bits = int.from_bytes(data[pos + 22:pos + 24], 'little') or 16
                elif cid == b'data':
                    # 流式合成的 WAV 头里 data 长度常是占位值（0 或 0xFFFFFFFF），
                    # 不能信；用"文件剩余字节数"算才是真的。
                    body = len(data) - (pos + 8)
                    return round(body / (sr * ch * bits / 8), 2)
                pos += 8 + size + (size & 1)
    except Exception:  # noqa: BLE001
        pass
    return round(len(data) / (fallback_sr * 2), 2)


#: 通话开口用：攒到 0.15 秒音频就先返回（24kHz/16bit/单声道）
EARLY_BYTES = 24000 * 2 * 15 // 100


def fit_wav(data: bytes) -> bytes:
    """把 WAV 头里的长度字段改成实际字节数。

    早收（early）时还在流的中间，头里写的仍是整句长度；不改的话播放器会
    以为后面还有数据，时长显示成整句、末尾还可能卡住。
    """
    if len(data) < 44 or data[:4] != b'RIFF':
        return data
    import struct

    buf = bytearray(data)
    struct.pack_into('<I', buf, 4, len(buf) - 8)          # RIFF size
    i = 12
    while i + 8 <= len(buf):
        cid = bytes(buf[i:i + 4])
        size = struct.unpack_from('<I', buf, i + 4)[0]
        if cid == b'data':
            struct.pack_into('<I', buf, i + 4, len(buf) - (i + 8))
            break
        i += 8 + size + (size & 1)
    return bytes(buf)


#: TTS 节点健康探测缓存（30 秒）
_NODE_TTS_CACHE: dict = {}


def _node_alive(node: str, ttl: float = 30.0) -> bool:
    """节点没起来就别每句都等超时——探测一次，30 秒内记住结果。"""
    now = time.time()
    cached = _NODE_TTS_CACHE
    if cached.get('node') == node and now - cached.get('at', 0) < ttl:
        return bool(cached.get('ok'))
    ok = False
    try:
        r = requests.get(node.rstrip('/') + '/health', timeout=2.0)
        ok = r.status_code == 200 and bool(r.json().get('ok'))
    except Exception:  # noqa: BLE001
        ok = False
    _NODE_TTS_CACHE.update({'node': node, 'at': now, 'ok': ok})
    return ok


def speak(text: str, resolved, early: bool = False) -> tuple[bytes, dict]:
    """按解析出的语音参数合成。resolved 需要 emotion / speed / voice_name。

    early=True 时不等整句合成完——云端第一包约 0.9~1.1 秒就到了，
    拿到够 0.4 秒的一小段立刻返回，先把嘴张开。
    代价是这句话会被截短（通话里只用于第一口气泡）。
    """
    text = (text or '').strip()
    if not text:
        return b'', {'engine': 'cloud', 'duration': 0.0}

    # 行内音色优先：这一行音色配置里带了云端音色 ID 就用它，
    # 否则退回 .env 的全局音色（老数据的兜底路径）
    cloud_voice = (getattr(resolved, 'cloud_voice_id', '') or '').strip()

    # 第 11 项：配了独立 TTS 节点就整段交给它，编排层不再碰密钥与协议细节
    node = (getattr(settings, 'tts_node_url', '') or '').strip()
    if node and _node_alive(node):
        try:
            resp = requests.post(
                node.rstrip('/') + '/v1/tts',
                json={'text': text,
                      'voice': cloud_voice or (getattr(resolved, 'voice_name', '') or ''),
                      'emotion': getattr(resolved, 'emotion', '') or '',
                      'early': bool(early)},
                timeout=60)
        except Exception as exc:  # noqa: BLE001
            # 节点挂了不该把整通电话弄哑：退回进程内直连，并留一行日志
            print(f'[tts] 节点不可用（{exc}），退回进程内合成')
        else:
            if resp.status_code >= 400:
                raise CloudError(f'TTS 节点返回 {resp.status_code}：{resp.text[:200]}')
            data = resp.content
            if not data:
                raise CloudError('TTS 节点返回空音频')
            return data, {
                'engine': resp.headers.get('X-Tts-Engine', 'node'),
                'node': node,
                'emotion': getattr(resolved, 'emotion', ''),
                'duration': _wav_duration(data),
                'elapsed': 0.0,
                'cached': False,
                'sample_rate': 24000,
            }

    tag = tag_for(getattr(resolved, 'emotion', None))
    rate = float(getattr(resolved, 'speed', 1.0) or 1.0)
    rate = max(0.5, min(2.0, rate))
    key = f'{cloud_voice}|{tag}|{rate:.2f}|{text}'

    if not early:
        with _CACHE_LOCK:
            if key in _CACHE:
                data, meta = _CACHE[key]
                return data, {**meta, 'cached': True}

    t0 = time.perf_counter()
    # 云端 WebSocket 偶发断连/超时（实测同一句话十次里有一次抛 OfflineError），
    # 这一句就直接没声音了。重试一次，第二次一般就能成。
    for _attempt in (0, 1):
        try:
            data, first = _run_sync(_synth_async(
                text, tag, rate, early_bytes=(EARLY_BYTES if early else 0),
                voice=cloud_voice))
            break
        except (OfflineError, CloudError) as exc:
            if _attempt == 1:
                raise
            print(f'[tts] 合成失败，0.6 秒后重试一次：{type(exc).__name__}: {exc}')
            time.sleep(0.6)
    elapsed = round(time.perf_counter() - t0, 3)

    # 百炼流式 wav 的头里 RIFF/data 长度写的是 0x7FFFFFFF，浏览器会一直等那 1GB
    # 数据，表现为「时长为 2 秒但进度永远停在 0:00」。整段合成时按真实字节重写头。
    if not early:
        try:
            from app.services.tts_custom import _fix_streaming_wav

            data = _fix_streaming_wav(data)
        except Exception as exc:  # noqa: BLE001
            print(f'[tts] 修 wav 头失败（{exc}），按原样返回')

    meta = {
        'engine': 'cloud',
        'model': settings.dashscope_tts_model,
        'voice': cloud_voice or getattr(resolved, 'voice_name', ''),
        'emotion': getattr(resolved, 'emotion', ''),
        'tag': tag,
        'duration': _wav_duration(data),
        'first_packet': round(first, 3),
        'elapsed': elapsed,
        'cached': False,
        'sample_rate': 24000,
    }

    if early:
        return data, meta

    with _CACHE_LOCK:
        if key not in _CACHE:
            _CACHE_ORDER.append(key)
        _CACHE[key] = (data, meta)
        while len(_CACHE_ORDER) > _CACHE_MAX:
            _CACHE.pop(_CACHE_ORDER.pop(0), None)
    return data, meta


def clear_cache() -> int:
    with _CACHE_LOCK:
        n = len(_CACHE)
        _CACHE.clear()
        _CACHE_ORDER.clear()
    return n


def stats() -> dict:
    with _CACHE_LOCK:
        return {'engine': 'cloud', 'cached': len(_CACHE), 'max': _CACHE_MAX}
