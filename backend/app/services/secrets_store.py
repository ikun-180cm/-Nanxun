"""密钥托管：让前端直接填 key，而不是每次人工改 .env。

设计取舍
--------
- 存哪：还是 `backend/.env`，不引第二处真源。读的时候按行改，不重写整个文件，
  注释和顺序都保留（手改过 .env 的人会感谢这一点）。
- 不存哪：不落数据库、不落日志、不进 git（.env 已在 .gitignore）。
- 回显：接口只回「是否存在 + 后四位」，永远不回明文。
- 生效：写完立刻更新进程内 Settings 单例，再让 LLM / TTS 取一次，
  这样不用重启后端就能用上新 key——"前端直接接入"如果还要重启，
  和让人手动改 .env 没区别。
"""
from __future__ import annotations

import os
import re
import threading
from pathlib import Path
from typing import Any

from app.config import BACKEND_DIR, get_settings

ENV_PATH = Path(BACKEND_DIR) / '.env'
_lock = threading.Lock()

#: 允许前端写入的字段白名单。写死白名单，避免变成"任意环境变量注入"。
FIELDS: dict[str, dict[str, Any]] = {
    'llm_api_key': {
        'env': 'LLM_API_KEY', 'label': '对话模型 Key',
        'hint': 'DeepSeek / 通义 等 OpenAI 兼容接口的 key',
    },
    'llm_base_url': {
        'env': 'LLM_BASE_URL', 'label': '对话模型地址',
        'hint': '例如 https://api.deepseek.com；换平台时一起改',
    },
    'llm_model': {
        'env': 'LLM_MODEL', 'label': '对话模型名',
        'hint': '例如 deepseek-flash / qwen-max',
    },
    'dashscope_api_key': {
        'env': 'DASHSCOPE_API_KEY', 'label': '百炼 Key（语音）',
        'hint': '语音合成与声音克隆都用它',
    },
    'dashscope_tts_model': {
        'env': 'DASHSCOPE_TTS_MODEL', 'label': '语音模型',
        'hint': '例如 qwen-audio-3.1-tts-flash',
    },
    'cosyvoice_voice_id': {
        'env': 'COSYVOICE_VOICE_ID', 'label': '克隆音色 ID',
        'hint': '克隆成功后自动填；也可手动粘贴',
    },
    # ---- 自定义语音（OpenAI 兼容 /audio/speech）----
    'custom_tts_base_url': {
        'env': 'CUSTOM_TTS_BASE_URL', 'label': '语音接口地址',
        'hint': '已预填硅基流动 https://api.siliconflow.cn/v1（填到 /v1 即可，系统自动拼接口）',
    },
    'custom_tts_api_key': {
        'env': 'CUSTOM_TTS_API_KEY', 'label': '语音接口 Key',
        'hint': '只填这项即可；在 siliconflow.cn 申请，只存后端不回显',
    },
    'custom_tts_model': {
        'env': 'CUSTOM_TTS_MODEL', 'label': '语音模型名',
        'hint': '已预填 FunAudioLLM/CosyVoice2-0.5B',
    },
    'custom_tts_voice': {
        'env': 'CUSTOM_TTS_VOICE', 'label': '音色名',
        'hint': '不用填：克隆后自动绑定该人物的音色；要用固定预置音色才手填',
    },
}

_LINE_RE = re.compile(r'^([A-Za-z_][A-Za-z0-9_]*)\s*=')


def _read_env() -> dict[str, str]:
    out: dict[str, str] = {}
    if not ENV_PATH.exists():
        return out
    for raw in ENV_PATH.read_text(encoding='utf-8-sig', errors='replace').splitlines():
        m = _LINE_RE.match(raw.strip())
        if m:
            k, _, v = raw.strip().partition('=')
            out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def _write_env(values: dict[str, str]) -> None:
    """按行替换，不存在的键追加到末尾。保留注释与空行。"""
    lines: list[str] = []
    if ENV_PATH.exists():
        lines = ENV_PATH.read_text(encoding='utf-8-sig', errors='replace').splitlines()

    pending = dict(values)
    for i, raw in enumerate(lines):
        m = _LINE_RE.match(raw.strip())
        if not m:
            continue
        key = m.group(1)
        if key in pending:
            lines[i] = f'{key}={pending.pop(key)}'
    for key, val in pending.items():
        lines.append(f'{key}={val}')
    ENV_PATH.write_text('\n'.join(lines).rstrip() + '\n', encoding='utf-8')


def _reload_runtime(keys: list[str]) -> None:
    """把新值推给进程内的 Settings 与依赖它的模块。

    pydantic-settings 的 Settings 是模块级单例，`get_settings()` 上有 lru_cache；
    业务代码里有的模块在 import 时抓了一份 `settings`，所以两件事都要做。
    """
    for env_key in keys:
        # os.environ 也要设：pydantic 重新实例化时会优先读环境变量
        val = _read_env().get(env_key, '')
        if val:
            os.environ[env_key] = val

    get_settings.cache_clear()  # type: ignore[attr-defined]
    fresh = get_settings()

    import app.services.chat as chat_svc
    import app.services.llm as llm_svc

    if hasattr(chat_svc, 'settings'):
        chat_svc.settings = fresh
    if hasattr(llm_svc, 'settings'):
        llm_svc.settings = fresh

    # tts_cloud 也在 import 时抓了一份 settings，换 key/换音色后不刷新，
    # 就会一直用旧值 —— 复刻完「没生效」有一半是这里。
    import app.services.tts_cloud as tts_cloud_svc

    if hasattr(tts_cloud_svc, 'settings'):
        tts_cloud_svc.settings = fresh
    # 模型客户端里有缓存（按 key/base_url 建 client），换 key 必须让它重建
    for fn in ('reset_client', 'clear_cache', '_reset'):
        f = getattr(llm_svc, fn, None)
        if callable(f):
            try:
                f()
            except Exception:  # noqa: BLE001  清缓存失败不该让保存失败
                pass


def status() -> dict:
    """给界面看的：每个字段有没有值、后四位是什么。"""
    env = _read_env()
    items = []
    for field, meta in FIELDS.items():
        cur = env.get(meta['env'], '') or getattr(get_settings(), field, '') or ''
        cur = str(cur)
        items.append({
            'field': field,
            'env': meta['env'],
            'label': meta['label'],
            'hint': meta['hint'],
            'configured': bool(cur),
            # 只回后四位：够确认「换对了」，又不足以泄露
            'tail': cur[-4:] if len(cur) >= 8 else ('' if not cur else '***'),
            # 地址、模型名不是秘密，回明文让界面能预填；
            # 带 key 的字段一律不回明文（value 恒为空串）。
            'value': '' if 'key' in field else cur,
        })
    return {'items': items, 'env_path': str(ENV_PATH)}


def save(values: dict[str, str]) -> dict:
    """保存若干字段。空字符串 = 清除该字段。"""
    clean: dict[str, str] = {}
    for field, value in (values or {}).items():
        meta = FIELDS.get(field)
        if not meta:
            continue
        v = (value or '').strip()
        # 值里不能有换行，否则会把 .env 写坏
        v = v.replace('\n', '').replace('\r', '')
        clean[meta['env']] = v
    if not clean:
        return {'saved': [], 'message': '没有可保存的字段'}
    with _lock:
        _write_env(clean)
        _reload_runtime(list(clean))
    return {'saved': sorted(clean), 'message': f'已保存 {len(clean)} 项'}


def get_env(name: str, default: str = '') -> str:
    return _read_env().get(name, default)
