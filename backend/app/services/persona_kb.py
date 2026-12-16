"""人格专属知识库（知识库 B）。

为什么要有这一层：外部闲聊语料（talk.npz，4875 条 LCCC）学到的是"普通人怎么接话"，
不是"她怎么接话"。人格模式下继续喂它，模型会学成比惨式共情（我说累，她回我也累）。
所以把**她自己的**两样东西单独建一个小库：

  - 原话（style_examples）：她真说过的话 + 当时的对方开场
  - 事实（persona_facts，只收已确认的）：她的处境、偏好、经历

检索到的东西拼进提示词时按「她以前类似的场合这么说过」呈现，
和外部语料那段（【别人是怎么接话的】）分开写，模型才不会混为一谈。

存成 `vectordb/persona_<id>.npz`，字段与 talk.npz 一致（vectors/texts/metas），
直接复用 retriever._NpzStore，不引入第二种存储格式。
"""
from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

from app.config import get_settings

_lock = threading.Lock()
_cache: dict[int, tuple[int, Any]] = {}   # persona_id -> (mtime, store)


def _path(persona_id: int) -> Path:
    return Path(get_settings().vectordb_dir) / f'persona_{int(persona_id)}.npz'


def _collect(persona_id: int) -> list[dict]:
    """把这个人格可检索的素材收成统一形状。"""
    from app.db import session_scope
    from app.models import Persona, PersonaFact, StyleExample

    rows: list[dict] = []
    with session_scope() as db:
        # 「写出来的人格」只有一段人设提示词，没有语料也没有蒸馏事实。
        # 不把它算进知识库的话，用户在提示词模式建完人格、点开知识库看到 0 条，
        # 会以为人设没存进去（11-25 待修改部分_06 第 8 条）。
        p = db.get(Persona, int(persona_id))
        prompt_text = (getattr(p, 'custom_prompt', '') or '').strip() if p else ''
        if len(prompt_text) >= 4:
            rows.append({
                'text': prompt_text,
                'meta': {'kind': 'persona', 'scene': '人设', 'id': persona_id},
            })
        examples = (db.query(StyleExample)
                    .filter(StyleExample.persona_id == persona_id)
                    .all())
        for e in examples:
            utt = (e.utterance or '').strip()
            if len(utt) < 2:
                continue
            rows.append({
                'text': utt,
                'meta': {'kind': 'example', 'scene': (e.situation or '')[:60],
                         'id': e.id},
            })
        facts = (db.query(PersonaFact)
                 .filter(PersonaFact.persona_id == persona_id)
                 .filter(PersonaFact.source != 'distill_pending')
                 .all())
        for f in facts:
            content = (f.content or '').strip()
            if len(content) < 4:
                continue
            rows.append({
                'text': content,
                'meta': {'kind': 'fact', 'scene': (f.category or 'life')[:20],
                         'id': f.id},
            })
    return rows


def build(persona_id: int, force: bool = True) -> dict:
    """重建这个人格的向量库。没有素材就删掉旧库（避免拿到别人的残留）。"""
    import numpy as np

    from app.rag import retriever

    rows = _collect(persona_id)
    path = _path(persona_id)
    if not rows:
        if path.exists():
            path.unlink()
        _cache.pop(int(persona_id), None)
        return {'persona_id': persona_id, 'items': 0, 'path': '', 'built': False}

    vectors = retriever.embed([r['text'] for r in rows])
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix('.tmp.npz')
    np.savez_compressed(
        tmp,
        vectors=np.asarray(vectors, dtype='float32'),
        texts=np.array([r['text'] for r in rows], dtype=object),
        metas=np.array([r['meta'] for r in rows], dtype=object),
    )
    tmp.replace(path)
    _cache.pop(int(persona_id), None)
    return {'persona_id': persona_id, 'items': len(rows),
            'path': str(path), 'built': True}


def _store(persona_id: int):
    """按 mtime 缓存；文件被重建过就自动重新加载。"""
    from app.rag.retriever import _NpzStore

    path = _path(persona_id)
    if not path.exists():
        return None
    mtime = path.stat().st_mtime
    hit = _cache.get(int(persona_id))
    if hit and hit[0] == mtime:
        return hit[1]
    with _lock:
        store = _NpzStore(path)
        _cache[int(persona_id)] = (mtime, store)
        return store


def search(persona_id: int, query: str, top_k: int = 3,
           min_similarity: float = 0.35) -> list[dict]:
    """在她的库里找最贴近当前话题的素材。相似度太低就不给，宁缺毋滥。"""
    store = _store(persona_id)
    if store is None or not (query or '').strip():
        return []
    from app.rag import retriever

    # 冷启动时 bge-m3 首次加载约 20s，且这里多半在 async 事件循环里被同步调用；
    # 未就绪就先返回空，等预热完成后的下一轮再说（与 memory_v3.recall 的降级一致）。
    if not retriever.encoder_ready():
        return []
    try:
        vec = retriever.embed([query])[0]
    except Exception:
        return []
    out: list[dict] = []
    seen: set[str] = set()
    for text, meta, score in store.query(vec, max(top_k * 2, 6)):
        if score < min_similarity:
            continue
        key = (text or '')[:24]
        if key in seen:
            continue
        seen.add(key)
        meta = dict(meta or {})
        meta['score'] = round(float(score), 4)
        out.append({'text': text, 'scene': meta.get('scene', ''),
                    'kind': meta.get('kind', ''), 'score': meta['score']})
        if len(out) >= top_k:
            break
    return out


def stats(persona_id: int) -> dict:
    store = _store(persona_id)
    path = _path(persona_id)
    return {
        'persona_id': persona_id,
        'items': store.count() if store else 0,
        'path': str(path) if path.exists() else '',
        'size_kb': round(path.stat().st_size / 1024, 1) if path.exists() else 0,
    }
