"""RAG 检索：bge-m3 向量化 + 向量库检索。

两条取数路径，行为一致：
  1. 装了 chromadb 客户端 → 走 Chroma（原设计，HNSW 索引）；
  2. 没装 → 走自建 npz 索引（tools/build_index.py 生成，暴力余弦）。
第二条不是"降级凑数"：4 万条向量做一次矩阵乘约 50ms，比启动一个
HNSW 索引还省事，所以哪怕 chromadb 装好了，这条也能当兜底。

模型加载也换掉了 sentence-transformers：bge-m3 的稠密向量就是
「均值池化 + L2 归一化」，用 transformers 十几行就能算，少一整串依赖。
"""
from __future__ import annotations

import json
import sys
import threading
from pathlib import Path
from typing import Any

from app.config import get_settings

_settings = get_settings()

#: 一次编码多少条。显存只有 4GB，批太大反而要换页。
EMBED_BATCH = 16
#: 单条最长 token。聊天语料都很短，512 足够。
EMBED_MAX_LEN = 512

_encoder = None
_store = None
_lock = threading.Lock()


# --------------------------------------------------------------------------
# 编码器
# --------------------------------------------------------------------------
def _get_encoder():
    global _encoder
    if _encoder is not None:
        return _encoder
    with _lock:
        if _encoder is None:
            import torch
            from transformers import AutoModel, AutoTokenizer

            device = 'cuda' if torch.cuda.is_available() else 'cpu'
            tokenizer = AutoTokenizer.from_pretrained(_settings.model_dir)
            model = AutoModel.from_pretrained(_settings.model_dir).to(device)
            model.eval()
            _encoder = (tokenizer, model, device)
    return _encoder


def encoder_ready() -> bool:
    """bge-m3 是否已经读进内存。冷启动要 ~20 秒，调用方可以先问一句再决定等不等。"""
    return _encoder is not None


def warm_encoder_async() -> None:
    """后台把编码器读进来；已经就绪或正在读就什么都不做。"""
    global _encoder
    if _encoder is not None:
        return
    _warm = getattr(sys.modules[__name__], '_warm_thread', None)
    if _warm is not None and _warm.is_alive():
        return
    def _run() -> None:
        try:
            _get_encoder()
        except Exception as exc:  # noqa: BLE001
            print(f'[rag] 编码器预加载失败：{type(exc).__name__}: {exc}', flush=True)
    th = threading.Thread(target=_run, daemon=True, name='warm-encoder')
    sys.modules[__name__]._warm_thread = th
    th.start()


def embed(texts: list[str]) -> list[list[float]]:
    """把文本编码成归一化向量（bge-m3 稠密通道）。"""
    import torch
    import torch.nn.functional as F

    tokenizer, model, device = _get_encoder()
    out: list[list[float]] = []
    for i in range(0, len(texts), EMBED_BATCH):
        batch = texts[i:i + EMBED_BATCH]
        enc = tokenizer(batch, padding=True, truncation=True,
                        max_length=EMBED_MAX_LEN, return_tensors='pt')
        enc = {k: v.to(device) for k, v in enc.items()}
        with torch.no_grad():
            hidden = model(**enc).last_hidden_state
        mask = enc['attention_mask'].unsqueeze(-1).float()
        pooled = (hidden * mask).sum(dim=1) / mask.sum(dim=1).clamp(min=1e-9)
        vecs = F.normalize(pooled, p=2, dim=1)
        out.extend(v.cpu().tolist() for v in vecs)
    return out


# --------------------------------------------------------------------------
# 向量库：Chroma 优先，自建 npz 兜底
# --------------------------------------------------------------------------
class _NpzStore:
    """暴力余弦检索。4 万条 × 1024 维，一次矩阵乘就出结果。"""

    def __init__(self, path: Path):
        import numpy as np

        data = np.load(path, allow_pickle=True)
        self.vectors = data['vectors'].astype('float32')
        self.texts = list(data['texts'])
        self.metas = list(data['metas'])
        self.dim = self.vectors.shape[1]

    def count(self) -> int:
        return int(self.vectors.shape[0])

    def query(self, vec, k: int):
        import numpy as np

        q = np.asarray(vec, dtype='float32')
        norm = (q * q).sum() ** 0.5 or 1.0
        sims = self.vectors @ (q / norm)
        idx = np.argpartition(-sims, min(k, len(sims) - 1))[:k]
        idx = idx[np.argsort(-sims[idx])]
        return [(self.texts[i], self.metas[i], float(sims[i])) for i in idx]


class _ChromaStore:
    def __init__(self, client_collection):
        self.c = client_collection

    def count(self) -> int:
        return int(self.c.count())

    def query(self, vec, k: int):
        res = self.c.query(query_embeddings=[vec], n_results=k,
                           include=['documents', 'distances', 'metadatas'])
        out = []
        for doc, dist, meta in zip(res['documents'][0], res['distances'][0],
                                   res['metadatas'][0]):
            out.append((doc, meta or {}, 1 - float(dist)))
        return out


def _get_store():
    """按「Chroma → npz → 空」的顺序取一个能用的向量库。"""
    global _store
    if _store is not None:
        return _store
    with _lock:
        if _store is not None:
            return _store
        try:
            import chromadb

            client = chromadb.PersistentClient(path=_settings.vectordb_dir)
            _store = _ChromaStore(client.get_collection(_settings.collection_name))
        except Exception:  # noqa: BLE001
            npz = Path(_settings.vectordb_dir) / f'{_settings.collection_name}.npz'
            if npz.is_file():
                _store = _NpzStore(npz)
            else:
                _store = None
    return _store


def retrieve(query: str, top_k: int | None = None,
             relation: str | None = None) -> list[dict[str, Any]]:
    """返回 [{text, source, relation, scene, tone, similarity}]，按相似度降序。

    relation 给了就先按关系过滤：蒸馏库里恋人/亲人/朋友三类语料混在一起，
    用父亲的语料去回答恋人会串味。过滤后条数不够就不再从别的关系里补。
    向量库不可用时返回空列表，并在 stats() 里能看到 degraded 标记。
    """
    store = _get_store()
    if store is None:
        return []
    if not encoder_ready():
        # 冷启动：编码器还没读完（约 20 秒）。这一轮先不召回，别让用户陪着等；
        # 后台点着，等下一句话时它已经在内存里了。
        return []
    k = top_k or _settings.top_k
    vec = embed([query])[0]
    # 过滤时要多取一些，否则前排被别的关系占满
    fetch = k * 6 if relation else k
    related: list[dict[str, Any]] = []
    generic: list[dict[str, Any]] = []
    for text, meta, sim in store.query(vec, fetch):
        meta = meta or {}
        rel = meta.get('relation', '') or '通用'
        if relation and rel not in (relation, '通用'):
            continue
        item = {
            'text': text,
            'source': meta.get('source', ''),
            'relation': rel,
            'scene': meta.get('scene', ''),
            'tone': meta.get('tone', ''),
            'similarity': round(float(sim), 4),
        }
        # 关系专属的排前面，通用只用来补位。
        # 通用有 2768 条，不分开的话它会靠数量占满 top_k，关系过滤等于没做。
        (generic if (relation and rel == '通用') else related).append(item)
    return (related + generic)[:k]


#: 兼容老调用名
search = retrieve


def build_context(query: str, top_k: int | None = None, max_chars: int = 1200,
                  relation: str | None = None) -> str:
    """把检索结果拼成可注入提示词的「说话方式参考」。

    这些片段的作用是**告诉模型正常人怎么接话**，不是给它抄内容，
    所以每条都只截一小段，并带上场景标签。
    """
    hits = retrieve(query, top_k, relation=relation)
    parts: list[str] = []
    used = 0
    for h in hits:
        tag = h.get('scene') or ''
        body = h['text'][:160]
        seg = f'· [{tag}] {body}' if tag else f'· {body}'
        if used + len(seg) > max_chars:
            break
        parts.append(seg)
        used += len(seg)
    return '\n'.join(parts)


def stats() -> dict[str, Any]:
    store = _get_store()
    info: dict[str, Any] = {
        'collection': _settings.collection_name,
        'vector_dir': _settings.vectordb_dir,
        'model_dir': _settings.model_dir,
        'degraded': store is None,
    }
    if isinstance(store, _NpzStore):
        info.update(backend='npz', count=store.count(), dim=store.dim)
    elif isinstance(store, _ChromaStore):
        info.update(backend='chroma', count=store.count())
    return info
