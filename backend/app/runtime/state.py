"""运行时状态：用户在界面上选的东西（用哪个大模型、哪个语音服务、插件开没开）。

为什么不进数据库：这些是"这台机器当前想用哪个服务"的选择，不是业务数据。
放一个 JSON 文件有三个好处——
  1. 改起来不用跑迁移，答辩现场切模型不用重启；
  2. 出问题直接打开文件看，不用连 MySQL；
  3. 备份/演示时整份文件拷走就是一套配置。

写入用「先写临时文件再改名」，避免写一半断电留下半截 JSON。
"""
from __future__ import annotations

import logging

import json
import threading
from pathlib import Path
from typing import Any

from app.config import PROJ_DIR

STATE_PATH = PROJ_DIR / 'runtime' / 'app_state.json'

_DEFAULTS: dict[str, Any] = {
    'llm_model': None,        # None 表示用 .env 里的默认模型
    'speech_provider': None,  # None 表示用 .env 里的 tts_provider
    'plugins': {},            # {插件 id: True/False}，没写的按 manifest 的默认值
}

_LOCK = threading.RLock()
_CACHE: dict[str, Any] | None = None


def _read_file() -> dict[str, Any]:
    if not STATE_PATH.is_file():
        return {}
    try:
        data = json.loads(STATE_PATH.read_text(encoding='utf-8'))
    except Exception:  # noqa: BLE001
        # 文件坏了不能让整个后端起不来，退回默认值并保留现场（下次写入会覆盖）
        broken = STATE_PATH.with_suffix('.broken.json')
        try:
            STATE_PATH.replace(broken)
        except Exception as exc:
            logging.getLogger(__name__).debug('忽略异常：exc', exc)
        return {}
    return data if isinstance(data, dict) else {}


def load() -> dict[str, Any]:
    global _CACHE
    with _LOCK:
        if _CACHE is None:
            _CACHE = {**_DEFAULTS, **_read_file()}
        return dict(_CACHE)


def get(key: str, default: Any = None) -> Any:
    return load().get(key, _DEFAULTS.get(key, default))


def set(key: str, value: Any) -> dict[str, Any]:
    global _CACHE
    with _LOCK:
        data = load()
        data[key] = value
        _CACHE = data
        _write(data)
        return dict(data)


def update(patch: dict[str, Any]) -> dict[str, Any]:
    global _CACHE
    with _LOCK:
        data = load()
        data.update(patch)
        _CACHE = data
        _write(data)
        return dict(data)


def _write(data: dict[str, Any]) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_PATH.with_suffix('.tmp')
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
    tmp.replace(STATE_PATH)


def reset() -> None:
    global _CACHE
    with _LOCK:
        _CACHE = dict(_DEFAULTS)
        if STATE_PATH.is_file():
            STATE_PATH.unlink()


__all__ = ['STATE_PATH', 'load', 'get', 'set', 'update', 'reset']
