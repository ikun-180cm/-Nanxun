"""记忆管线（v3）的存储适配层。

分工：
- `pipeline.py` 只有算法，不碰数据库（与方案文档里的 interface contract 一致）。
- 本文件把 ORM 行 ↔ `pipeline.MemoryItem` 互转，并提供 `RetrievalBackends` 需要的
  embed / dense / sparse / entity / neighbors / rerank 六个回调。

两条硬约束（见 `docs/记忆方案补丁-v3.md` §11/§12）：
1. 任何查询都必须带 persona_id，禁止全库扫描；
2. 候选池 ≤200 条，禁止把整张表物化成 ORM 对象。
"""

from __future__ import annotations

import json
import logging
import math
import threading
from datetime import datetime
from typing import Any, Callable, Iterable, Sequence

import numpy as np

from app.memory import pipeline as P
from app.memory.schema import MemoryItem as Row

logger = logging.getLogger(__name__)

# 每人格一份向量矩阵缓存；写入后 bump 一下即可失效。
_LOCK = threading.RLock()
_MAT_CACHE: dict[int, tuple[int, list[int], np.ndarray]] = {}
_BM25_CACHE: dict[int, tuple[int, Any]] = {}
_STAMP: dict[int, int] = {}


def bump(persona_id: int) -> None:
    """写入/归档后调用：让向量与 BM25 缓存失效。"""
    with _LOCK:
        _STAMP[persona_id] = _STAMP.get(persona_id, 0) + 1


def _stamp(persona_id: int) -> int:
    return _STAMP.get(persona_id, 0)


# ---------------------------------------------------------------- ORM ↔ dataclass

def _entities_of(row: Row) -> list[str]:
    raw = row.entities or '[]'
    try:
        val = json.loads(raw)
        return [str(x) for x in val] if isinstance(val, list) else []
    except Exception:
        return []


def to_dm(row: Row) -> P.MemoryItem:
    return P.MemoryItem(
        id=int(row.id),
        layer=row.layer or 'L3',
        content=row.gist or row.value or '',
        source_text=row.source_text or row.value or '',
        importance=_tier_of(row),
        valence=float(row.valence or 0.0),
        arousal=float(row.arousal or 0.0),
        dominance=float(row.dominance or 0.0),
        entities=_entities_of(row),
        event_time=row.event_time,
        created_at=row.created_at or row.ingest_at or datetime.now(),
        last_hit_at=row.last_hit_at,
        hit_count=int(row.hit_count or 0),
        stability_days=float(row.stability_days or 43.0),
        archived_at=None if row.status != 'archived' else (row.valid_to or row.created_at),
        superseded_by=row.superseded_by,
        stage_at_encoding=_stage_of(row),
        vec=_unpack(row.vec) if getattr(row, 'vec', None) else None,
    )


def _tier_of(row: Row) -> str:
    """v3 的档位字符（T0..T3）借 `slot` 列存；`importance` 是它的权重镜像。

    先读 slot 里的档位字符（v3 自己写的数据），读不到再按 kind 映射 v2 老数据。
    """
    raw = row.slot or ''
    if raw in P.TIERS:
        return raw
    kind = (row.kind or '').lower()
    return {'relation': 'T3', 'preference': 'T2', 'state': 'T2', 'event': 'T1'}.get(kind, 'T1')


def _stage_of(row: Row) -> int:
    mapping = {'陌生': 0, '熟识': 1, '亲密': 2, '稳固': 3}
    s = row.stage_at_encoding or ''
    return mapping.get(s, 0)


def _finite_tau(tau):
    """T3 的 tau 是 math.inf（永不衰减），但 MySQL 的 FLOAT 存不了 inf，
    pymysql 会抛 'inf can not be used with MySQL' —— 表白/分手这类
    最该记住的记忆会 100% 写不进去。落库换成足够大的有限值。"""
    if tau is None:
        return 43.0
    try:
        v = float(tau)
    except (TypeError, ValueError):
        return 43.0
    if v != v or v in (float('inf'), float('-inf')):
        return 36500.0
    return v


def apply_dm(row: Row, dm: P.MemoryItem) -> None:
    row.layer = dm.layer
    row.gist = dm.content
    row.value = dm.content
    row.source_text = dm.source_text
    # 档位字符（T0..T3）存在 slot，importance 这列是它的权重镜像：
    # 之前写死 1.0，等于全库平局，任何按 importance 排序都拿不到信息
    row.importance = float(P.W_TIER.get(dm.importance, 1.0))
    row.slot = dm.importance
    row.valence = dm.valence
    row.arousal = dm.arousal
    row.dominance = dm.dominance
    row.entities = json.dumps(dm.entities, ensure_ascii=False)
    row.event_time = dm.event_time
    row.created_at = dm.created_at
    row.last_hit_at = dm.last_hit_at
    row.hit_count = dm.hit_count
    row.stability_days = _finite_tau(dm.stability_days)
    row.superseded_by = dm.superseded_by
    # 列里存中文串，dataclass 里是 0..3；之前只读不写，导致门控恒放行
    _stage = getattr(dm, 'stage_at_encoding', 0)
    if isinstance(_stage, str) and _stage:
        row.stage_at_encoding = _stage          # 已经是中文串，直接落
    else:
        try:
            row.stage_at_encoding = _STAGE_NAMES[int(_stage or 0)]
        except Exception:
            row.stage_at_encoding = row.stage_at_encoding or '陌生'

    # 关系门控标记（v3.1）：写入时就定下来，检索时按关系阶段剪枝
    try:
        row.intimacy = int(getattr(dm, 'intimacy', 0) or 0)
    except Exception:  # noqa: BLE001
        row.intimacy = 0


# ---------------------------------------------------------------- 向量

def model_ready() -> bool:
    """底层 bge-m3 是否已就绪（冷启动约 20 秒）。"""
    try:
        from app.rag.retriever import encoder_ready
        return bool(encoder_ready())
    except Exception:  # noqa: BLE001
        return False


def warm_model_async() -> None:
    try:
        from app.rag.retriever import warm_encoder_async
        warm_encoder_async()
    except Exception:  # noqa: BLE001
        pass
    try:
        from app.memory import reranker
        reranker.warm_async()          # cross-encoder 异步预热
    except Exception:  # noqa: BLE001
        pass


def embed(texts: Sequence[str]) -> list[list[float]]:
    """走项目已有的 bge-m3 编码器；导入失败时退化为空向量（检索降级而非崩溃）。"""
    try:
        from app.rag.retriever import embed as _embed
        return _embed(list(texts))
    except Exception as exc:  # pragma: no cover - 模型缺失时的降级路径
        # 这里必须给「和 bge-m3 一样宽」的零向量。早先给的是 8 维，
        # 一旦降级过一次、又恢复，库里就会混进 8 维 blob，
        # 下次 np.vstack 直接 ValueError，记忆读写一起永久失效。
        logger.warning('[memory] 编码器不可用，降级为零向量：%s', exc)
        return [[0.0] * EMBED_DIM for _ in texts]


def _pack(vec: Sequence[float]):
    """打包成全零拒绝的 float32 blob。

    2026-11-27 修：编码器降级时会返回全零向量，之前照样落库，之后这些行的
    余弦恒为 0、永远召不回，还把矩阵撑大。这里对零向量返回 None，写库侧跳过。
    """
    arr = np.asarray(vec, dtype='float32')
    norm = float(np.linalg.norm(arr))
    if norm <= 1e-8:
        return None
    return (arr / norm).tobytes()


def _unpack(blob: bytes) -> np.ndarray:
    return np.frombuffer(blob, dtype='float32')


def ensure_vec(session, row: Row) -> np.ndarray | None:
    """行上没有向量就算一次并落库；返回归一化向量。"""
    if row.vec:
        return _unpack(row.vec)
    text = row.gist or row.value or ''
    if not text:
        return None
    vec = embed([text])[0]
    if not any(vec):
        return None
    row.vec = _pack(vec)
    return _unpack(row.vec)


EMBED_DIM = 1024        # bge-m3 的维度；降级向量与 blob 校验都以它为准
VEC_BYTES = EMBED_DIM * 4


def _matrix(session, persona_id: int) -> tuple[list[int], np.ndarray]:
    """取该人格所有可用 L3 向量（≤ 5 万），带缓存。"""
    stamp = _stamp(persona_id)
    cached = _MAT_CACHE.get(persona_id)
    if cached and cached[0] == stamp:
        return cached[1], cached[2]

    rows = (
        session.query(Row.id, Row.vec)
        .filter(Row.persona_id == persona_id, Row.vec.isnot(None),
                Row.layer == 'L3', Row.status != 'archived')
        .limit(50000)
        .all()
    )
    ids: list[int] = []
    vecs: list[np.ndarray] = []
    dropped = 0
    for rid, blob in rows:
        if not blob:
            continue
        if len(blob) != VEC_BYTES:
            # 历史脏数据（旧版降级写入过 8 维）跳过而不是让整张矩阵崩掉
            dropped += 1
            continue
        ids.append(int(rid))
        vecs.append(_unpack(blob))
    if vecs:
        mat = np.vstack(vecs).astype('float32')
        mat /= np.maximum(np.linalg.norm(mat, axis=1, keepdims=True), 1e-8)
    else:
        mat = np.zeros((0, 1), dtype='float32')

    if dropped:
        logger.warning('[memory] 跳过 %d 条维度不对的向量（应为 %d 字节）', dropped, VEC_BYTES)
    with _LOCK:
        _MAT_CACHE[persona_id] = (stamp, ids, mat)
    return ids, mat


def _rows_by_ids(session, persona_id: int, ids: Iterable[int]) -> list[Row]:
    ids = list(ids)
    if not ids:
        return []
    rows = (
        session.query(Row)
        .filter(Row.persona_id == persona_id, Row.id.in_(ids))
        .all()
    )
    # IN 不保证顺序，而 retrieve 拿列表下标当位次（RRF 只认位次），
    # 不还原顺序会把最像的一条排到第 20 名、挤出重排池。
    order = {int(i): n for n, i in enumerate(ids)}
    rows.sort(key=lambda r: order.get(int(r.id), 1 << 30))
    return rows


def _top_ids(session, persona_id: int, query_vec: np.ndarray, topk: int) -> list[int]:
    ids, mat = _matrix(session, persona_id)
    if not ids or mat.size == 0:
        return []
    q = np.asarray(query_vec, dtype='float32')
    q = q / (float(np.linalg.norm(q)) or 1.0)
    if q.shape[0] != mat.shape[1]:
        return []
    sims = mat @ q
    k = min(topk, len(ids))
    if 0 < k < len(ids):
        # 全排序 4 万个 float 要 15ms（profile 实测）；只要前 k 个时 argpartition
        # 是 O(n)，再对这 k 个排一次，省掉一半时间。
        part = np.argpartition(-sims, k - 1)[:k]
        order = part[np.argsort(-sims[part])]
    else:
        order = np.argsort(-sims)[:k]
    return [ids[i] for i in order]


def dense_search(session, persona_id: int, query_vec: Sequence[float], topk: int) -> list[P.MemoryItem]:
    ids = _top_ids(session, persona_id, np.asarray(query_vec, dtype='float32'), topk)
    return [to_dm(r) for r in _rows_by_ids(session, persona_id, ids)]


def nearest_existing(session, persona_id: int, query_vec: Sequence[float]) -> tuple[P.MemoryItem | None, float]:
    ids = _top_ids(session, persona_id, np.asarray(query_vec, dtype='float32'), 1)
    if not ids:
        return None, 0.0
    rows = _rows_by_ids(session, persona_id, ids)
    if not rows:
        return None, 0.0
    row = rows[0]
    if not row.vec:
        return to_dm(row), 0.0
    q = np.asarray(query_vec, dtype='float32')
    q /= (float(np.linalg.norm(q)) or 1.0)
    return to_dm(row), float(_unpack(row.vec) @ q)


# ---------------------------------------------------------------- 稀疏（BM25）

_STOP = set('的了啊呢吧嘛哦呀哈是我你她他它们这那就都也还又很太在有个和与')


def _tokenize(text: str) -> list[str]:
    """中文按字 bigram + 英文数字按词；不引 jieba，避免再装依赖。"""
    out: list[str] = []
    buf: list[str] = []
    prev_cjk = ''
    for ch in text.lower():
        if '\u4e00' <= ch <= '\u9fff':
            if buf:
                out.append(''.join(buf)); buf.clear()
            if ch not in _STOP and prev_cjk:
                out.append(prev_cjk + ch)
            if ch not in _STOP:
                out.append(ch)
            prev_cjk = ch
        elif ch.isalnum():
            buf.append(ch); prev_cjk = ''
        else:
            if buf:
                out.append(''.join(buf)); buf.clear()
            prev_cjk = ''
    if buf:
        out.append(''.join(buf))
    return out


class _BM25:
    def __init__(self, docs: list[tuple[int, str]], k1: float = 1.4, b: float = 0.72):
        self.k1, self.b = k1, b
        self.ids: list[int] = []
        self.len: list[int] = []
        # 倒排：token -> [(文档下标, 词频)]。40k 条时 search() 若逐条扫全库，
        # 单次要 170ms（profile 实测），改成倒排后只碰含查询词的文档。
        self.post: dict[str, list[tuple[int, int]]] = {}
        df: dict[str, int] = {}
        for rid, text in docs:
            toks = _tokenize(text)
            counter: dict[str, int] = {}
            for t in toks:
                counter[t] = counter.get(t, 0) + 1
            idx = len(self.ids)
            self.ids.append(rid)
            self.len.append(len(toks))
            for t, f in counter.items():
                self.post.setdefault(t, []).append((idx, f))
                df[t] = df.get(t, 0) + 1
        n = max(len(self.ids), 1)
        self.avg = sum(self.len) / n if self.len else 0.0
        self.idf = {t: math.log(1 + (n - d + 0.5) / (d + 0.5)) for t, d in df.items()}

    def search(self, query: str, topk: int) -> list[int]:
        qt = _tokenize(query)
        if not qt or not self.ids:
            return []
        acc: dict[int, float] = {}
        for t in qt:
            plist = self.post.get(t)
            if not plist:
                continue
            idf = self.idf.get(t, 0.0)
            for idx, f in plist:
                denom = f + self.k1 * (
                    1 - self.b + self.b * self.len[idx] / (self.avg or 1.0))
                acc[idx] = acc.get(idx, 0.0) + idf * f * (self.k1 + 1) / denom
        if not acc:
            return []
        ranked = sorted(acc.items(), key=lambda kv: (-kv[1], kv[0]))[:topk]
        return [self.ids[idx] for idx, _ in ranked]


def _bm25(session, persona_id: int) -> _BM25:
    stamp = _stamp(persona_id)
    cached = _BM25_CACHE.get(persona_id)
    if cached and cached[0] == stamp:
        return cached[1]
    rows = (
        session.query(Row.id, Row.value)
        .filter(Row.persona_id == persona_id, Row.status != 'archived',
                Row.layer.in_(('L2', 'L3')))
        .limit(50000)
        .all()
    )
    index = _BM25([(int(r[0]), r[1] or '') for r in rows])
    with _LOCK:
        _BM25_CACHE[persona_id] = (stamp, index)
    return index


def sparse_search(session, persona_id: int, query: str, topk: int) -> list[P.MemoryItem]:
    ids = _bm25(session, persona_id).search(query, topk)
    return [to_dm(r) for r in _rows_by_ids(session, persona_id, ids)]


# ---------------------------------------------------------------- 实体 / 邻居 / 重排

def entity_lookup(session, persona_id: int, names: Sequence[str], topk: int = 20) -> list[P.MemoryItem]:
    names = [n for n in names if n][:6]
    if not names:
        return []
    rows: list[Row] = []
    for name in names:
        hit = (
            session.query(Row)
            .filter(Row.persona_id == persona_id, Row.status != 'archived',
                    Row.entities.like(f'%{name}%'))
            .limit(topk)
            .all()
        )
        rows.extend(hit)
        if len(rows) >= topk:
            break
    seen: set[int] = set()
    out: list[P.MemoryItem] = []
    for row in rows:
        if row.id in seen:
            continue
        seen.add(row.id)
        out.append(to_dm(row))
    return out[:topk]


def neighbors(session, persona_id: int, memory_id: int) -> list[int]:
    """v3 首版不做图扩散：没有边表，返回空列表（结构保留，后续可接）。"""
    return []


def make_rerank(session, persona_id: int) -> Callable[[str, list], list]:
    """Cross-encoder 精排（替代同模型二次余弦）。

    双编码器（query 和 passage 各自编码）看不出否定/语义相反，实测把
    「就是单纯吃不下去」打到 0.66 以上。CrossEncoder 联合编码能区分，
    实测正例 0.99、语义相反 0.02。返回 [(条目, score01)] 降序。
    失败时给同分保持 RRF 原序——行为可预测，不因异常乱序。
    """
    from app.memory import reranker as _rr

    def _rerank(query: str, items: list) -> list:
        if not items:
            return []
        # MemoryItem 没有 gist/value，真字段是 content。
        texts = [(dm.content or '')[:120] for dm in items]
        try:
            scores = _rr.score_pairs(query, texts)
        except Exception as exc:  # noqa: BLE001
            # 降级必须给出能过 abstain_decision 的分数（全 0.0 会整组弃权）：
            # top1=0.50 走 inject，其余按 RRF 顺序递减，保住原序且仍 > MIN。
            print(f'[memory] cross-encoder 失败，降级保 RRF 原序：{type(exc).__name__}: {exc}')
            return [(dm, max(_rr.FALLBACK_MIN,
                             _rr.FALLBACK_TOP - i * _rr.FALLBACK_STEP))
                    for i, dm in enumerate(items)]
        scored = [(dm, float(s)) for dm, s in zip(items, scores)]
        scored.sort(key=lambda x: -x[1])
        return scored
    return _rerank


def build_backends(session, persona_id: int) -> P.RetrievalBackends:
    return P.RetrievalBackends(
        embed=lambda text: embed([text])[0],
        dense_search=lambda vec, k: dense_search(session, persona_id, vec, k),
        sparse_search=lambda q, k: sparse_search(session, persona_id, q, k),
        entity_lookup=lambda names: entity_lookup(session, persona_id, names),
        neighbors=lambda mid: neighbors(session, persona_id, mid),
        rerank=make_rerank(session, persona_id),
    )
