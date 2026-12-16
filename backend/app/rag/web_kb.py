"""网络常识库（影视/动画/游戏/网络梗）检索。

和 talk 索引分开存：`vectordb/web_kb.npz` 由 `tools/build_web_kb.py` 生成。
不装 chromadb、不进人格语料，避免把「它该懂的世界」混进「她是怎么说话的」。
"""
from __future__ import annotations

import logging
from pathlib import Path

import numpy as np

from app.config import get_settings

log = logging.getLogger(__name__)

MIN_SIM = 0.60          # 低于这个余弦就别往提示词里塞，宁可让她说不知道
MAX_HITS = 3
_CACHE: dict = {}


def _path() -> Path:
    return Path(get_settings().vectordb_dir) / 'web_kb.npz'


def _load() -> dict:
    if _CACHE:
        return _CACHE
    p = _path()
    if not p.is_file():
        _CACHE.update({'ready': False, 'reason': f'缺 {p.name}'})
        return _CACHE
    try:
        d = np.load(p, allow_pickle=True)
        vecs = np.asarray(d['vecs'], dtype='float32')
        vecs /= (np.linalg.norm(vecs, axis=1, keepdims=True) + 1e-8)
        _CACHE.update({
            'ready': True,
            'texts': [str(x) for x in d['texts']],
            'vecs': vecs,
        })
        log.info('[web_kb] 载入 %d 条', len(_CACHE['texts']))
    except Exception as exc:  # noqa: BLE001
        _CACHE.update({'ready': False, 'reason': str(exc)[:120]})
        log.warning('[web_kb] 载入失败：%s', exc)
    return _CACHE


def status() -> dict:
    c = _load()
    return {'ready': bool(c.get('ready')), 'count': len(c.get('texts') or []),
            'reason': c.get('reason', ''), 'path': str(_path())}


def search(query: str, top: int = MAX_HITS, min_sim: float = MIN_SIM) -> list[dict]:
    c = _load()
    if not c.get('ready') or not (query or '').strip():
        return []
    from app.rag.retriever import embed

    v = np.asarray(embed([query])[0], dtype='float32')
    v /= (np.linalg.norm(v) + 1e-8)
    sims = c['vecs'] @ v
    order = np.argsort(-sims)[:top]
    return [{'text': c['texts'][i], 'sim': float(sims[i])}
            for i in order if float(sims[i]) >= min_sim]


def build_block(query: str, max_chars: int = 600) -> tuple[str, list[float]]:
    """返回 (提示词片段, 命中相似度列表)。没命中就返回空串，让调用方什么都不加。"""
    hits = search(query)
    if not hits:
        return '', []
    lines = ['\n【网络常识参考】下面这些是你本来就知道的东西（影视/动画/游戏/网络梗），'
             '可以当成自己的常识直接用，但不要说是「查到的」「资料里写的」：']
    used = 0
    keep: list[float] = []
    for h in hits:
        t = (h['text'] or '').strip()
        if not t or used + len(t) > max_chars:
            continue
        lines.append('- ' + t)
        used += len(t)
        keep.append(round(h['sim'], 3))
    if not keep:
        return '', []
    return '\n'.join(lines), keep
