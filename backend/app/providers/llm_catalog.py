"""大模型目录：界面上的「选哪个模型聊天」由这里提供。

分成两层：
  - 清单（proj/config/llm_models.json）：有哪些模型可选、各自要哪把 key；
  - 选择（app/runtime/state.py）：现在用的是哪个。
这样加模型只改 JSON，换模型只在运行时改一个字段，两边都不用碰业务代码。
"""
from __future__ import annotations

import json
import os
from typing import Any

from app.config import PROJ_DIR, get_settings
from app.runtime import state

CATALOG_PATH = PROJ_DIR / 'config' / 'llm_models.json'

#: .env 里的变量名 → Settings 上的字段名。清单里写 key_env，这里翻译成实际取值方式。
_KEY_FIELDS = {
    'LLM_API_KEY': 'llm_api_key',
    'DASHSCOPE_API_KEY': 'dashscope_api_key',
}

_FALLBACK: dict[str, Any] = {
    'default': 'deepseek-flash',
    'models': [{
        'id': 'deepseek-flash',
        'label': 'DeepSeek Flash',
        'vendor': '深度求索',
        'base_url': 'https://api.deepseek.com',
        'model': 'deepseek-flash',
        'key_env': 'LLM_API_KEY',
        'note': '清单文件缺失时的内置兜底',
    }],
}


def _catalog() -> dict[str, Any]:
    if not CATALOG_PATH.is_file():
        return _FALLBACK
    try:
        # utf-8-sig：手改 JSON 时 Windows 记事本 / PowerShell Set-Content 会加 BOM，
        # 用 utf-8 读会 json.loads 失败并静默退回兜底（清单里只剩 deepseek-flash）。
        # 10-28 踩过：改完模型清单，界面上少了两条，排查花了些时间。
        data = json.loads(CATALOG_PATH.read_text(encoding='utf-8-sig'))
    except Exception:  # noqa: BLE001
        # 手改 JSON 改坏了不能拖垮整个服务，退回兜底并在 /api/providers 里能看到
        return _FALLBACK
    if not isinstance(data, dict) or not data.get('models'):
        return _FALLBACK
    return data


def _key_of(entry: dict[str, Any]) -> str:
    settings = get_settings()
    env_name = entry.get('key_env') or 'LLM_API_KEY'
    field = _KEY_FIELDS.get(env_name)
    if field and hasattr(settings, field):
        return (getattr(settings, field) or '').strip()
    return (os.environ.get(env_name) or '').strip()


def key_of(entry: dict[str, Any]) -> str:
    """取某个模型该用的 key（公开版，给 llm.py 组装客户端用）。"""
    return _key_of(entry)


def current_id() -> str:
    """现在用哪个：运行时选择 > .env 的 llm_model > 清单默认。"""
    chosen = state.get('llm_model')
    if chosen:
        return str(chosen)
    settings = get_settings()
    # .env 里配了 llm_model 且清单里有这一条，就认它
    if settings.llm_model and any(m['id'] == settings.llm_model for m in _catalog()['models']):
        return settings.llm_model
    return _catalog().get('default', 'deepseek-flash')


def list_models() -> list[dict[str, Any]]:
    cur = current_id()
    out: list[dict[str, Any]] = []
    for m in _catalog()['models']:
        key = _key_of(m)
        out.append({
            'id': m.get('id'),
            'label': m.get('label') or m.get('id'),
            'vendor': m.get('vendor', ''),
            'model': m.get('model', m.get('id')),
            'base_url': m.get('base_url', ''),
            'note': m.get('note', ''),
            'key_env': m.get('key_env', 'LLM_API_KEY'),
            'available': bool(key),
            'ready': bool(key),
            'current': m.get('id') == cur,
        })
    return out


def get_entry(model_id: str = '') -> dict[str, Any] | None:
    target = model_id or current_id()
    return next((m for m in _catalog()['models'] if m.get('id') == target), None)


def select(model_id: str) -> dict[str, Any]:
    """切换模型。不存在就报错，不在调用时校验 key（切过去发现没 key 会落到模拟模式）。"""
    if not get_entry(model_id):
        raise KeyError(f'没有这个模型：{model_id}')
    state.set('llm_model', model_id)
    return {'ok': True, 'llm_model': model_id}


def describe() -> dict[str, Any]:
    cur = current_id()
    entry = get_entry(cur) or {}
    has_key = bool(_key_of(entry)) if entry else False
    return {
        'current': cur,
        'label': entry.get('label', cur),
        'model': entry.get('model', cur),
        'ready': has_key,
        'mode': 'live' if has_key else 'mock',
        'catalog_path': str(CATALOG_PATH),
        'message': '已配置 key，走真实模型' if has_key
                   else f'清单里的模型需要环境变量 {entry.get("key_env", "LLM_API_KEY")}，未配置时自动用模拟引擎',
    }


__all__ = ['CATALOG_PATH', 'current_id', 'list_models', 'get_entry', 'select', 'describe']
