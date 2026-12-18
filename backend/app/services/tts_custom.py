"""自定义语音：两种协议，按接口地址自动判断。

**OpenAI 兼容**（OpenAI、硅基流动、自建 openai-tts 网关）：

    POST {CUSTOM_TTS_BASE_URL}/audio/speech
    Authorization: Bearer {CUSTOM_TTS_API_KEY}
    {"model": "...", "voice": "...", "input": "...", "response_format": "wav"}
    -> 200，body 是 wav/mp3 音频字节

**百炼原生**（填 `dashscope.aliyuncs.com` 就走这条；百炼的 TTS 不在
OpenAI 兼容路径上 —— 兼容模式只开放了 chat/embedding 那些，`/audio/speech`
会 404，所以这里单独走它的多模态生成接口）：

    POST https://dashscope.aliyuncs.com/api/v1/services/aigc/multimodal-generation/generation
    {"model": "qwen3-tts-flash", "input": {"text": "...", "voice": "Cherry"}}
    -> 200，JSON 里 output.audio.url 是一个带签名的 wav 地址，再 GET 下来

这一层不做克隆、不做情绪标签：情绪已经在 voice_clone 那一层算进 speed/pitch，
而第三方网关普遍不认 [sad] 这种行内标签，硬塞会被念出来。
"""

from __future__ import annotations

import io
import wave

import httpx

try:
    import soundfile as sf
except Exception:  # noqa: BLE001 - 缺库时退化成不润色
    sf = None  # type: ignore[assignment]

from app.config import get_settings

#: 百炼原生 TTS 的路径（兼容模式里没有 audio/speech）
_DS_NATIVE_PATH = '/api/v1/services/aigc/multimodal-generation/generation'


def available() -> bool:
    s = get_settings()
    return bool((s.custom_tts_base_url or '').strip() and (s.custom_tts_model or '').strip())


#: 硅基流动的 CosyVoice2 认「自然语言指令」，比百炼的行内 [tag] 更容易听出差别
#: （同句实测：高兴基频 +8%、生气能量 +39%、悲伤能量 -14%）。
_SF_INSTRUCTIONS = {
    '高兴': '用特别高兴、兴奋、上扬的语气说，语速快一点',
    '开心': '用特别高兴、兴奋、上扬的语气说，语速快一点',
    '喜悦': '用特别高兴、兴奋、上扬的语气说，语速快一点',
    '悲伤': '用很低落、委屈、难过的语气说，语速慢一点',
    '难过': '用很低落、委屈、难过的语气说，语速慢一点',
    '愤怒': '用明显生气、压着火气的语气说，语调重一点',
    '生气': '用明显生气、压着火气的语气说，语调重一点',
    '恐惧': '用紧张、发慌、声音发抖的语气说',
    '惊讶': '用很意外、惊讶、语调上扬的语气说',
    '厌恶': '用嫌弃、不耐烦的语气说',
    '中性': '',
}


def instruction_for(emotion: str | None) -> str:
    """把情绪名翻成给 CosyVoice2 的自然语言指令；不认识的情绪返回空串。"""
    return _SF_INSTRUCTIONS.get((emotion or '').strip(), '')


def _is_siliconflow() -> bool:
    return 'siliconflow' in (get_settings().custom_tts_base_url or '')


def _is_dashscope() -> bool:
    return 'dashscope.aliyuncs.com' in (get_settings().custom_tts_base_url or '')


def _sf_base() -> str:
    """归一化 OpenAI 兼容 TTS 的地址到 base。

    用户可能填到 /v1，也可能直接贴完整的 /audio/speech 或
    /uploads/audio/voice（硅基流动克隆接口）。统一剥掉尾缀，
    避免下游二次拼接变成 /uploads/audio/voice/uploads/audio/voice → 404。
    """
    base = (get_settings().custom_tts_base_url or '').strip().rstrip('/')
    for tail in ('/uploads/audio/voice', '/audio/speech'):
        if base.endswith(tail):
            base = base[: -len(tail)].rstrip('/')
            break
    return base


def _endpoint() -> str:
    base = (get_settings().custom_tts_base_url or '').strip().rstrip('/')
    if not base:
        return ''
    if _is_dashscope():
        # 用户可能填主机、填到 /api/v1、也可能直接贴完整路径，三种都接住
        if '/services/aigc/multimodal-generation' in base:
            return base
        for tail in ('/api/v1', '/compatible-mode/v1'):
            if base.endswith(tail):
                base = base[: -len(tail)]
        return base + _DS_NATIVE_PATH
    # OpenAI 兼容：先归一化（剥掉用户可能贴的完整接口尾缀），再拼 /audio/speech
    return _sf_base() + '/audio/speech'


def _lang_of(text: str) -> str:
    """百炼的 language_type 只影响发音，中文文本用 Chinese 最稳。"""
    for ch in text:
        if '\u4e00' <= ch <= '\u9fff':
            return 'Chinese'
    return 'English'



def _fix_streaming_wav(data: bytes) -> bytes:
    """把「流式 wav」的假头部改成正常头部。

    百炼 OSS 上取下来的 wav 头里 RIFF 长度写的是 0x7FFFFFFF（边生成边写、
    最后没回填），`wave` 会照这个长度解析出 10 亿帧、时长算成四万多秒。
    这里按真实字节数重写一遍头部，其它情况原样返回。
    """
    if data[:4] != b'RIFF' or len(data) < 44:
        return data
    riff_size = int.from_bytes(data[4:8], 'little')
    if riff_size != 0x7FFFFFFF and riff_size + 8 <= len(data):
        return data
    try:
        i = data.find(b'fmt ')
        if i < 0:
            return data
        channels = int.from_bytes(data[i + 10:i + 12], 'little')
        rate = int.from_bytes(data[i + 12:i + 16], 'little')
        bits = int.from_bytes(data[i + 22:i + 24], 'little')
        j = data.find(b'data')
        if j < 0 or not channels or not rate or not bits:
            return data
        payload = data[j + 8:]
        out = io.BytesIO()
        with wave.open(out, 'wb') as w:
            w.setnchannels(channels)
            w.setsampwidth(max(1, bits // 8))
            w.setframerate(rate)
            w.writeframes(payload)
        return out.getvalue()
    except Exception:
        return data


def _as_wav(data: bytes) -> bytes:
    """第三方经常直接吐 mp3（即使 response_format=wav）。统一转成 16k 单声道 wav。"""
    data = _fix_streaming_wav(data)
    if data[:4] == b'RIFF':
        return data
    try:
        from app.services.tts_cloud import fit_wav

        return fit_wav(data)
    except Exception:
        # 转不了就原样返回，播放器多半也能放
        return data


def _wav_seconds(data: bytes) -> float:
    try:
        with wave.open(io.BytesIO(data), 'rb') as w:
            return round(w.getnframes() / float(w.getframerate() or 1), 2)
    except Exception:
        return 0.0


def _polish(data: bytes) -> bytes:
    """修「前面一小段几乎没声、然后突然变大」的听感。

    硅基流动的 CosyVoice2 会在句首留 100~300ms 静音，峰值又落在后半句，
    直接播就像「先小声嘀咕再吼一嗓子」。这里做三件事：
    1) 按峰值的 1% 裁掉句首静音（留 20ms 余量）；句尾整段保留——最后一个字
       的收尾常低于这个阈值，裁掉会听成「字没说出口」；
    2) 按 BS.1770（LUFS）把整段拉到 -16 LUFS，四个情绪听起来一样响；
       峰值天花板仍是 0.89，宁可略轻也不削波；
    3) 首尾各 5ms 淡入淡出，消掉爆音。
    失败就原样返回——宁可音色不完美，也不能让这句话没声。
    """
    try:
        import numpy as np

        from app.services import audio_levels

        y, sr = sf.read(io.BytesIO(data), dtype='float32')
        if y.ndim > 1:
            y = y.mean(axis=1)
        if len(y) < sr * 0.05:
            return data
        peak = float(np.max(np.abs(y))) or 1.0
        idx = np.where(np.abs(y) > peak * 0.01)[0]
        if len(idx) > 0:
            # 只裁句首的起始静音。句尾一律整段保留：最后一个字的收尾（鼻音、
            # 气声、擦音的尾巴）经常低于峰值的 1%，按阈值裁会听成「字没说出口」。
            pad = int(sr * 0.02)
            a = max(0, int(idx[0]) - pad)
            y = y[a:]
        # 句内动态压平：只削「后段突然轰」的那一截，避免一条语音前轻后响
        y, flat = audio_levels.flatten_dynamics(y, int(sr), max_cut_db=6.0)
        if abs(flat.get('max_cut_db', 0.0)) >= 1.0:
            print(f"[tts] 句内压平 {flat.get('max_cut_db')} dB"
                  f"（{flat.get('frames')} 帧）")
        # 响度归一：峰值归一只管「不炸」，LUFS 才管「一样响」
        y, lvl = audio_levels.normalize_lufs(y, int(sr), target=-16.0,
                                             peak_ceiling=0.89)
        if abs(lvl.get('gain_db', 0.0)) >= 1.0:
            print(f"[tts] 响度归一 {lvl.get('lufs_before')} -> "
                  f"{lvl.get('lufs_after')} LUFS（{lvl.get('gain_db')} dB）")
        fade = max(1, int(sr * 0.005))
        if len(y) > fade * 2:
            y[:fade] *= np.linspace(0.0, 1.0, fade)
            y[-fade:] *= np.linspace(1.0, 0.0, fade)
        buf = io.BytesIO()
        sf.write(buf, y, sr, format='WAV', subtype='PCM_16')
        return buf.getvalue()
    except Exception as exc:  # noqa: BLE001 - 润色失败不能影响出声
        print(f'[tts] 音频润色跳过：{type(exc).__name__}: {exc}')
        return data


def clone_voice_cloud(wav_path: str, name: str, text: str = '') -> str:
    """把参考音频传到硅基流动，换一个云端 voice_id 回来。

    这是「人物音色绑定」的云端方案：每个角色一条 voice，说话时只传这条 id，
    音色不会随着模型/人物切换串台。
    """
    s = get_settings()
    if not _is_siliconflow():
        raise RuntimeError('当前语音服务不是硅基流动，无法云端克隆')
    import httpx
    from pathlib import Path as _Path
    p = _Path(wav_path)
    if not p.is_file():
        raise RuntimeError('参考音频不存在')
    # 归一化地址：用户可能填到 /v1，也可能直接贴完整 /uploads/audio/voice，
    # 两种都接住，避免二次拼接导致 404。
    url = _sf_base() + '/uploads/audio/voice'
    # 硅基流动的 customName 只收字母/数字/_/-，中文名会被 400 拒掉
    import re as _re
    slug = _re.sub(r'[^A-Za-z0-9_-]+', '', (name or 'voice'))[:48] or 'voice'
    with httpx.Client(timeout=120) as c:
        r = c.post(url,
                   headers={'Authorization': f'Bearer {s.custom_tts_api_key}'},
                   data={'model': s.custom_tts_model,
                         'customName': slug,
                         'text': (text or '')[:500]},
                   files={'file': (p.name, p.read_bytes(), 'audio/wav')})
    if r.status_code >= 400:
        raise RuntimeError(f'云端克隆失败：{r.status_code} {r.text[:160]}')
    j = r.json()
    vid = j.get('uri') or j.get('id') or j.get('voice')
    if not vid:
        raise RuntimeError(f'云端克隆返回里没有音色 id：{str(j)[:160]}')
    print(f'[tts] clone cloud ok voice={str(vid)[:36]}', flush=True)
    return str(vid)


def speak(text: str, resolved=None, early: bool = False,
          voice: str | None = None) -> tuple[bytes, dict]:
    """合成一句话。返回 (wav 字节, meta)。voice 优先于环境里的默认音色。"""
    s = get_settings()
    url = _endpoint()
    if not url:
        raise RuntimeError('自定义语音没配接口地址（CUSTOM_TTS_BASE_URL）')

    voice = (voice or s.custom_tts_voice or '').strip()
    # 音色行里如果记了云端 voice_id，**只在没配音色名时**才用它。
    # 反过来会踩坑：克隆出来的 voice_id 是绑在旧模型上的，换成 qwen3-tts-flash
    # 之后那个 id 不合法，接口直接 400「voice does not exist」。
    if not voice:
        voice = (getattr(resolved, 'cloud_voice_id', '') or '').strip() if resolved else ''
    if not voice:
        raise RuntimeError('自定义语音没配音色名（CUSTOM_TTS_VOICE）')

    speed = float(getattr(resolved, 'speed', 1.0) or 1.0) if resolved else 1.0
    tag = ''
    headers = {'Content-Type': 'application/json'}
    key = (s.custom_tts_api_key or '').strip()
    if key:
        headers['Authorization'] = f'Bearer {key}'

    if _is_dashscope():
        # 情绪标签：百炼这批 TTS 认 [sad]/[happy] 这类行内标签（实测同一句话
        # sad 基频 -8.8%、happy +12.7%，时长也差 9~21%，标签不会被念出来）。
        # 之前这里一条都没传，所以用户听到的「情绪」永远是参考音频那一个调。
        try:
            from app.services.tts_cloud import tag_for

            tag = tag_for(getattr(resolved, 'emotion', None) if resolved else None)
        except Exception as exc:  # noqa: BLE001 - 标签失败不能影响出声
            print(f'[tts] 情绪标签不可用：{type(exc).__name__}: {exc}')
        spoken = text if (not tag or text.lstrip().startswith('[')) else f'{tag}{text}'
        body = {
            'model': (s.custom_tts_model or '').strip(),
            'input': {
                'text': spoken,
                'voice': voice,
                'language_type': _lang_of(text),
            },
        }
        with httpx.Client(timeout=60.0) as client:
            r = client.post(url, json=body, headers=headers)
            if r.status_code >= 400:
                snippet = r.text[:300] if r.text else ''
                raise RuntimeError(f'自定义语音返回 {r.status_code}：{snippet}')
            js = r.json()
            audio = ((js.get('output') or {}).get('audio') or {})
            raw_url = (audio.get('url') or '').strip()
            if raw_url:
                dr = client.get(raw_url, timeout=60.0)
                if dr.status_code >= 400:
                    raise RuntimeError(f'音频下载失败 {dr.status_code}')
                raw = dr.content
            else:
                import base64

                b64 = (audio.get('data') or '').strip()
                if not b64:
                    raise RuntimeError('百炼没有返回音频地址')
                raw = base64.b64decode(b64)
    else:
        body = {
            'model': (s.custom_tts_model or '').strip(),
            'voice': voice,
            'input': text,
            'response_format': 'wav',
        }
        # CosyVoice2 这类模型支持「用…的语气说」的自然语言指令：
        # 百炼那边只有 [sad]/[happy] 行内标签，差异小到听不出来；
        # 硅基流动这边给整句指令，同一个克隆音色就能拉开差距。
        instr = instruction_for(getattr(resolved, 'emotion', None)) if resolved else ''
        if instr and _is_siliconflow():
            body['instruction'] = instr
            tag = instr
        if abs(speed - 1.0) > 0.02:
            body['speed'] = round(speed, 3)
        with httpx.Client(timeout=60.0) as client:
            r = client.post(url, json=body, headers=headers)
        if r.status_code >= 400:
            snippet = r.text[:300] if r.text else ''
            raise RuntimeError(f'自定义语音返回 {r.status_code}：{snippet}')
        raw = r.content
        if sf is not None and _is_siliconflow():
            raw = _polish(raw)

    if not raw:
        raise RuntimeError('自定义语音返回了空音频')

    data = _as_wav(raw)
    meta = {
        'engine': 'custom',
        'voice': voice,
        'emotion': (getattr(resolved, 'emotion', '') if resolved else ''),
        'tag': locals().get('tag', ''),
        'duration': _wav_seconds(data),
        'cached': False,
        'pitch_applied': 0.0,
        'speed_applied': round(speed, 3),
    }
    # 一行可追踪的引擎标记：排查「为什么听起来不像克隆音色」时先看这里。
    print(f'[tts] engine=custom voice={voice[:28]} bytes={len(data)} '
          f'sec={meta["duration"]} instr={meta["tag"][:18]}', flush=True)
    return data, meta
