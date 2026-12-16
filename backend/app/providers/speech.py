"""语音服务目录：界面上的「用哪个语音引擎说话」由这里提供。

分两层：清单在 config/speech_providers.json，当前选择在 runtime state。
系统统一使用云端实现：

* 云端 WebSocket 合成（`tts_cloud`，百炼 Qwen-Audio-TTS / CosyVoice）
* 自定义 OpenAI 兼容 TTS（`tts_custom`，如硅基流动 CosyVoice2 克隆音色）
* `auto`：固定解析为云端百炼。

内置本地 VoxCPM 已移除。如需本地 TTS，由用户自行上传插件（MOD）对接
`on_tts` 钩子；`sherpa-onnx VITS` 老路也已下线。
"""
from __future__ import annotations

import json
from typing import Any

from app.config import PROJ_DIR, get_settings
from app.runtime import state

CATALOG_PATH = PROJ_DIR / 'config' / 'speech_providers.json'

#: 兼容 .env 里的老写法 tts_provider=cloud|local。
#: local 老值现已映射到云端百炼（内置本地 VoxCPM 已移除，本地 TTS 由插件自行接入）。
_LEGACY = {'cloud': 'dashscope-qwen-tts', 'local': 'dashscope-qwen-tts'}

_FALLBACK: dict[str, Any] = {
    'default': 'auto',
    'providers': [
        {'id': 'auto', 'label': '自动（按显存选）', 'vendor': '系统',
         'kind': 'auto', 'status': 'ready', 'note': '内置兜底'},
        {'id': 'dashscope-qwen-tts', 'label': '百炼 · Qwen-Audio-TTS', 'vendor': '阿里百炼',
         'kind': 'cloud-ws', 'status': 'ready', 'note': '内置兜底'},
    ],
}


def _catalog() -> dict[str, Any]:
    if not CATALOG_PATH.is_file():
        return _FALLBACK
    try:
        data = json.loads(CATALOG_PATH.read_text(encoding='utf-8'))
    except Exception:  # noqa: BLE001
        return _FALLBACK
    if not isinstance(data, dict) or not data.get('providers'):
        return _FALLBACK
    return data


def current_id() -> str:
    chosen = state.get('speech_provider')
    if chosen:
        return str(chosen)
    legacy = (get_settings().tts_provider or 'cloud').strip().lower()
    return _LEGACY.get(legacy, _catalog().get('default', 'auto'))


def active_entry() -> dict[str, Any]:
    cur = current_id()
    return next((p for p in _catalog()['providers'] if p.get('id') == cur), {})


def resolve() -> dict[str, Any]:
    """把 `auto` 解析成具体一个服务。系统统一走云端，本地 TTS 由插件自行接入。"""
    entry = active_entry()
    if entry.get('kind') != 'auto':
        return entry
    return next((p for p in _catalog()['providers']
                 if p.get('id') == 'dashscope-qwen-tts'), {})


def is_cloud() -> bool:
    """解析之后是不是云端合成。断网时云端抛 OfflineError，由上层翻成人话。"""
    return resolve().get('kind') == 'cloud-ws'


def is_custom() -> bool:
    """用户自己接的 OpenAI 兼容 TTS（/audio/speech）。"""
    return resolve().get('kind') == 'custom-http'


def custom_ready() -> bool:
    """自定义语音配没配全：地址 + 模型是最低要求，Key 允许为空（本地自建服务）。"""
    from app.config import get_settings

    s = get_settings()
    return bool((s.custom_tts_base_url or '').strip() and (s.custom_tts_model or '').strip())


def uses_voice_clone() -> bool:
    """当前引擎是不是走 voice_clone.speak（云端三条路）。

    内置本地 VoxCPM 已移除；本地 TTS 由插件自行接入（on_tts 钩子）。
    """
    return is_cloud()


def list_providers() -> list[dict[str, Any]]:
    cur = current_id()
    resolved = resolve().get('id', '')
    out: list[dict[str, Any]] = []
    for p in _catalog()['providers']:
        if p.get('hidden'):
            continue
        pid = p.get('id')
        ready = p.get('status', 'ready') == 'ready'
        if pid in ('dashscope-qwen-tts', 'dashscope-cosyvoice'):
            from app.services import tts_cloud

            ready = ready and tts_cloud.available()
        elif p.get('kind') == 'custom-http':
            ready = ready and custom_ready()
        out.append({
            'id': pid,
            'label': p.get('label', pid),
            'vendor': p.get('vendor', ''),
            'kind': p.get('kind', ''),
            'status': p.get('status', 'ready'),
            'note': p.get('note', ''),
            'available': bool(ready),
            'current': pid == cur,
            'resolved': pid == resolved and pid != 'auto',
        })
    return out


def select(provider_id: str) -> dict[str, Any]:
    entry = next((p for p in _catalog()['providers'] if p.get('id') == provider_id), None)
    if not entry:
        raise KeyError(f'没有这个语音服务：{provider_id}')
    if entry.get('status') != 'ready':
        raise ValueError(f'{entry.get("label", provider_id)} 还没接上，目前只留了位置')
    state.set('speech_provider', provider_id)
    return {'ok': True, 'speech_provider': provider_id}


def describe() -> dict[str, Any]:
    from app.services import vram

    entry = active_entry()
    real = resolve()
    return {
        'current': entry.get('id', current_id()),
        'label': entry.get('label', ''),
        'kind': entry.get('kind', ''),
        'resolved': real.get('id', ''),
        'resolved_kind': real.get('kind', ''),
        'mode': 'cloud' if is_cloud() else 'local',
        'route': vram.route('tts') if entry.get('kind') == 'auto' else {},
        'catalog_path': str(CATALOG_PATH),
    }


__all__ = ['CATALOG_PATH', 'current_id', 'active_entry', 'resolve', 'is_cloud',
           'uses_voice_clone', 'list_providers', 'select', 'describe']
