"""语音的唯一权威：人物 → 音色配置 → 引擎，以及唯一的合成入口。

以前「用谁的声音」散在四处：chat.py 的首句、chat.py 的 `_synth`、`/tts/current-speak`、
`/tts/speak`，各自拼参数、各自决定降级。这里把它们收敛成两个函数：

    resolve_for(user_id, persona_id)      # 这个人物现在该用什么声音
    synth_for(user_id, persona_id, text)  # 按这个声音合成，返回 (wav, meta)

约束：音色只由 `voice_configs` 里绑定到 persona 的那一行决定（没有则回落该用户
`is_active=1` 的全局行）；引擎只由 `app.providers.speech` 当前选中项决定。
调用方不再自己查库、不再自己挑引擎。
"""
from __future__ import annotations

import time
from dataclasses import dataclass


@dataclass
class VoiceDecision:
    """一次合成真正用到的参数，便于接口层原样回报给前端。"""

    persona_id: int | None
    name: str
    engine: str
    voice: str
    cloud_voice_id: str
    provider: str


def _controller(user_id: int, persona_id: int | None = None):
    # 延迟导入：chat 服务会反过来用到语音，模块级 import 会成环。
    from app.services import chat as chat_svc

    return chat_svc.get_controller(user_id, persona_id)


def resolve_for(user_id: int, persona_id: int | None = None) -> VoiceDecision:
    """这个人物此刻该用的声音（不触发生成）。"""
    ctl = _controller(user_id, persona_id)
    v = ctl.resolve()
    try:
        from app.providers import speech as speech_provider

        provider = speech_provider.current_id()
    except Exception:  # noqa: BLE001 - 状态展示不该影响合成
        provider = ''
    return VoiceDecision(
        persona_id=persona_id,
        name=str(getattr(v, 'voice_name', '') or ''),
        engine=str(getattr(v, 'engine', '') or ''),
        voice=str(getattr(v, 'voice_name', '') or ''),
        cloud_voice_id=str(getattr(v, 'cloud_voice_id', '') or ''),
        provider=str(provider or ''),
    )


def synth_for(
    user_id: int,
    persona_id: int | None,
    text: str,
    *,
    early: bool = False,
    emotion: tuple[str, float] | None = None,
) -> tuple[bytes, dict]:
    """按「这个人物」的声音合成一句，返回 (wav 字节, meta)。

    meta 里固定带上 `persona_id / engine / voice / fallback / degraded`，
    降级不再静默：调用方把 `fallback` 透出去，前端就能说明「这次不是 ta 的原声」。
    """
    ctl = _controller(user_id, persona_id)
    if emotion and emotion[0]:
        try:
            ctl.observe(str(emotion[0]), float(emotion[1] or 0.0))
        except Exception:  # noqa: BLE001 - 情绪失败不影响出声
            pass

    v = ctl.resolve()
    from app.services import voice_clone as vc

    t0 = time.time()
    data, meta = vc.speak(text, v, early=early, persona_id=persona_id)
    meta = dict(meta or {})
    meta['persona_id'] = persona_id
    meta['engine'] = str(meta.get('engine') or getattr(v, 'engine', '') or '')
    meta['voice'] = str(meta.get('voice') or getattr(v, 'voice_name', '') or '')
    meta['cloud_voice_id'] = str(getattr(v, 'cloud_voice_id', '') or '')
    meta['fallback'] = str(meta.get('fallback') or '')
    meta['degraded'] = bool(meta['fallback'])
    meta['ms'] = int((time.time() - t0) * 1000)
    return data, meta
