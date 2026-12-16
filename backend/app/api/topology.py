"""节点拓扑与健康状态（第 11 项：解耦部署）。

前端要能看见「编排层 + LLM 节点 + TTS 节点」三个东西各自在哪、活着没，
不然解耦只是嘴上说说——出问题时人只能猜。

GET /api/providers/topology
    {
      "orchestrator": {...},            # 本进程（网关/编排层）
      "nodes": [{id, kind, url, mode, ok, detail}...],
      "mode": "split" | "inproc"        # 现在到底是不是分离部署
    }
"""
from __future__ import annotations

import time

import httpx
from fastapi import APIRouter, Depends

from app.api.deps import current_user
from app.config import get_settings
from app.models import User

router = APIRouter(prefix='/providers', tags=['providers'])

_settings = get_settings()


def _probe(url: str) -> dict:
    """同步探一次节点 /health；失败不抛，交给前端显示。"""
    t0 = time.perf_counter()
    try:
        r = httpx.get(url.rstrip('/') + '/health', timeout=2.5)
        ms = round((time.perf_counter() - t0) * 1000)
        if r.status_code >= 400:
            return {'ok': False, 'detail': f'HTTP {r.status_code}', 'ms': ms}
        body = r.json()
        return {'ok': bool(body.get('ok')), 'detail': body, 'ms': ms}
    except Exception as exc:  # noqa: BLE001
        return {'ok': False, 'detail': f'{type(exc).__name__}: {exc}'[:160], 'ms': None}


@router.get('/topology')
def topology(user: User = Depends(current_user)) -> dict:
    s = get_settings()
    llm_url = (getattr(s, 'llm_node_url', '') or '').strip()
    tts_url = (getattr(s, 'tts_node_url', '') or '').strip()
    nodes = []
    if llm_url:
        nodes.append({'id': 'llm', 'kind': 'LLM 推理', 'url': llm_url,
                      'mode': '独立进程', 'protocol': 'OpenAI 兼容 /v1',
                      **_probe(llm_url)})
    if tts_url:
        nodes.append({'id': 'tts', 'kind': 'TTS 推理', 'url': tts_url,
                      'mode': '独立进程', 'protocol': 'POST /v1/tts',
                      **_probe(tts_url)})
    split = bool(llm_url or tts_url)
    return {
        'mode': 'split' if split else 'inproc',
        'orchestrator': {
            'kind': '编排层（会话 + 分句 + 时序）',
            'url': '本进程 :8000',
            'holds_llm_key': not bool(llm_url),
            'holds_tts_key': not bool(tts_url),
        },
        'nodes': nodes,
        'hint': ('分离部署：编排层不持密钥，LLM/TTS 各自独立扩缩容'
                 if split else
                 '当前是单进程部署：LLM 与 TTS 都在编排层里直连云端。'
                 '要分离部署，把 LLM_NODE_URL / TTS_NODE_URL 指到 services/ 下的节点。'),
    }
