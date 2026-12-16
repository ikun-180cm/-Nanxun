"""
记忆存储算法 v2（完整可落地实现）
====================================================================
依据：《记忆存储与检索落地方案v2.md》§3~§6 + 《心智机制-系统映射规格v1》
      + 心理学机制讨论结论（艾宾浩斯判定、情感消逝偏差、线索驱动、
      扩散激活、测试效应、心境一致性、语义化、阶段门控）。
取代 memory_decay.py（B4 草案）；标注【初代】的参数与机制沿袭自该文件。
2026-11-19 增补：G 节 世界状态层（时间/环境敏感性）——修复"白天说困→晚安"
类时感缺失 bug：LLM 上下文无时钟时，作息类回复是模式联想不是推理，
必须每轮实时注入世界状态块做锚定。

时间口径说明（重要）：本文件沿用初代的 exp(-Δt/τ) 形式，τ 为平均寿命，
半衰期 = τ·ln2。规格 v1 中写的 7/30/180 天是半衰期，换算成 τ 即
10/43/260 天（BASE_TAU）。两套口径不要混用。

外部依赖以回调注入：embed / extract / rerank / dense_search / sparse_search /
entity_lookup / neighbors——本文件只定义算法本体，接入层按 FastAPI 工程
现状对接（bge-m3、Chroma、jieba+BM25、SQLite）。

自检：python memory_pipeline.py  （纯数学部分，无需任何外部依赖）
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Callable, Optional

# ====================================================================
# A. 参数区（全部可调参数集中此处）
# ====================================================================

# --- 档位（v1 四档） ---
TIERS = ("T0", "T1", "T2", "T3")
TIER_ORDER = {t: i for i, t in enumerate(TIERS)}            # T0=0 ... T3=3
W_TIER = {"T0": 1.0, "T1": 1.5, "T2": 2.0, "T3": 3.0}       # effective_weight 档位权重
S_MAX = {"T0": 30.0, "T1": 475.0, "T2": 1585.0, "T3": math.inf}   # τ 天花板【初代映射+T0新增】
# 基准 τ：由 v1 半衰期 7/30/180d 除以 ln2 换算；T3 不衰减
BASE_TAU = {"T0": 10.0, "T1": 43.0, "T2": 260.0, "T3": math.inf}

# --- 写入【初代】 ---
MERGE_WINDOW_SECONDS = 15         # 用户连发消息合并窗
CONTEXT_COMPRESS_RATIO = 0.8      # L1 窗口用量达 80% 主动压缩
CONTEXT_COMPRESS_TURNS = 15       # 压缩后保留轮数
CONTEXT_SUMMARY_CHARS = 300       # 历史摘要字数上限

# --- 查重融合 / 冲突 ---
FUSE_COS = 0.92                   # >0.92 触发融合（合并为一条）
LINK_COS = 0.85                   # 0.85~0.92 仅建关联边（扩散激活用）
CONFLICT_SIM = 0.72               # 反义词对命中且相似度≥此值才算真冲突

# --- 衰减 / 命中增强 ---
HIT_STRETCH = 1.2                 # 命中一次 τ ×1.2【初代，v1 的 2^n 方案已否决】
MIN_SIM_FOR_BOOST = 0.82          # 相似度低于此不奖励（2026-11-24 由 0.72 抬高：与弃权线 0.66/0.74 拉开，防压线条目靠奖励养肥）
MAX_HITS = 50                     # 命中计数上限【初代】
ARCHIVE_R = 0.15                  # R<0.15 分流（替代初代 R<0.1 一刀切）

# --- 每周固化【初代】 ---
CONSOLIDATE_R_LOW, CONSOLIDATE_R_HIGH = 0.15, 0.65
CLUSTER_COS = 0.6
CONSOLIDATE_MIN_CLUSTER = 3
L2_BASE_TAU = 90.0                # L2 主题摘要基线 τ【初代】

# --- 检索 ---
DENSE_TOPK, SPARSE_TOPK = 20, 20
RRF_K = 60
MOOD_BONUS = 0.05                 # 心境同色加成上限（加成非过滤）
NIGHT_EMOTION_BIAS = 0.03         # 深夜/夜晚 T2/T3 微加成（待验证构造物：由 ws 开关触发，消融无增益即移除）
EXPAND_ACT = 0.5                  # 一跳扩散激活系数（只进 RRF 排名，不重复加分）
_WEIGHT_ALPHA = 0.3               # 档位权重的温和指数：w^0.3 ∈ [1.0, 1.39]，防止压过 RRF 名次
RERANK_POOL = 24                  # 进重排的候选数（8→24，cross-encoder 从更大池捞被 RRF 埋没的真答案）
INJECT_TOPK = 5                   # 最终注入条数
L4_TOPK = 5                       # 事实库直取条数【初代】
SAMPLE_TOPK = (2, 4)              # 样例库条数区间【初代】
# 2026-11-23 用真实库标定（12 条探针，正例 0.806~0.897，负例 0.613~0.778）：
# 原 0.80/0.72/0.05 会把「我的猫叫什么」这类 0.759 的命中全部弃权。
# 2026-12-15 用 cross-encoder(bge-reranker-v2-m3) 分数重新标定：
# 实测正例 0.49~0.99（强相关 0.9+，语义对但字面松散 0.3~0.5），负例 ≤0.01，
# 中间 0.01~0.3 基本空档。旧值 0.74/0.66 是 bge-m3 余弦刻度，不适用于 reranker。
ABSTAIN_DIRECT = 0.50             # ≥0.5 强相关直接注入
ABSTAIN_MIN = 0.12                # 0.12~0.5 走 top1（救回语义对但分数低的）
ABSTAIN_GAP = 0.05                # top1-top2 最小间距（修掉原 0.0 恒真的假条件）
STAGE_BLOCK_TIERS = ("T2", "T3")  # 编码阶段高于当前关系阶段时屏蔽的档位

# --- 心境 EMA（v1） ---
MOOD_ALPHA = 0.3

# --- 情感词表【初代 auto_importance】 ---
_EMOTIONAL_STRONG = re.compile(
    r'(想你|爱你|难过|哭|伤心|生气|吵架|分手|害怕|担心|激动|惊喜|委屈|'
    r'心里话|真心话|失眠|压力|崩溃|抑郁|孤独|舍不得|加油|对不起|原谅)'
)
_EMOTIONAL_MILD = re.compile(r'(哈哈|嘿嘿|哇塞|好烦|累死|开心|好吃|好看|累了|困了)')

_NEGATION_PAIRS = [("喜欢", "讨厌"), ("爱", "恨"), ("想", "不想"),
                   ("要", "不要"), ("是", "不是"), ("在", "不在")]


# ====================================================================
# B. 数据结构（SQLite memories 表行的内存态）
# ====================================================================

@dataclass
class MemoryItem:
    id: int
    layer: str                                  # 'L2' | 'L3'（L4 走独立事实表）
    content: str
    source_text: str = ""                       # 用户原话，追溯依据【初代】
    diary: str = ""                             # 绑定日记片段【初代】
    importance: str = "T1"
    valence: float = 0.0                        # -1~1
    arousal: float = 0.0                        # 0~1
    dominance: float = 0.0                      # -1~1
    entities: list = field(default_factory=list)
    event_time: Optional[datetime] = None       # 事件发生时间（≠created_at）
    created_at: datetime = field(default_factory=datetime.now)
    last_hit_at: Optional[datetime] = None
    hit_count: int = 0
    stability_days: float = 43.0                # τ，基准见 BASE_TAU
    archived_at: Optional[datetime] = None
    superseded_by: Optional[int] = None
    stage_at_encoding: int = 0                  # 入库时关系阶段 0~3
    vec: object = None                          # 入库时算好的向量（探针复用，省一次前向）


@dataclass
class Extraction:
    """LLM 抽取产物（一次调用产全字段，v2 §3 第2步）"""
    gist: str                                   # 第三人称事件描述 ≤100 字
    entities: list
    event_time: Optional[datetime]
    tier: str                                   # LLM 判断档位，词表可兜底升档
    pad: tuple                                  # (valence, arousal, dominance)


@dataclass
class Mood:
    valence: float = 0.0
    arousal: float = 0.0
    dominance: float = 0.0


@dataclass
class RetrievalBackends:
    """检索外部依赖束（FastAPI 启动时构造一次）"""
    embed: Callable                             # text -> vec
    dense_search: Callable                      # (vec, topk) -> [MemoryItem]
    sparse_search: Callable                     # (query, topk) -> [MemoryItem]
    entity_lookup: Callable                     # [实体名] -> [MemoryItem]
    neighbors: Callable                         # memory_id -> [memory_id]
    rerank: Callable                            # (query, [item]) -> [(item, sim)] 降序


# ====================================================================
# C. 基础函数
# ====================================================================

def cosine(a: list, b: list) -> float:
    num = sum(x * y for x, y in zip(a, b))
    da = math.sqrt(sum(x * x for x in a))
    db = math.sqrt(sum(y * y for y in b))
    return num / (da * db) if da and db else 0.0


def _day(d: datetime) -> datetime:
    return datetime(d.year, d.month, d.day)


def _later(a: Optional[datetime], b: Optional[datetime]) -> Optional[datetime]:
    if a is None:
        return b
    if b is None:
        return a
    return max(a, b)


# ====================================================================
# D. 心境（PAD EMA）
# ====================================================================

def pad_ema(prev: Mood, pad: tuple) -> Mood:
    """心境 = α·当轮PAD + (1-α)·旧心境，α=0.3（v1）。每轮对话末更新。"""
    v, a, d = pad
    return Mood(
        valence=MOOD_ALPHA * v + (1 - MOOD_ALPHA) * prev.valence,
        arousal=MOOD_ALPHA * a + (1 - MOOD_ALPHA) * prev.arousal,
        dominance=MOOD_ALPHA * d + (1 - MOOD_ALPHA) * prev.dominance,
    )


# ====================================================================
# E. 写入管线
# ====================================================================

def _topic_words(text: str) -> set[str]:
    """粗话题指纹：2-gram + 关键实词，用来判断相邻消息是否同一话题。"""
    import re
    t = re.sub(r'[，。！？、\s…]', '', str(text or ''))
    if len(t) < 2:
        return {t} if t else set()
    grams = {t[i:i + 2] for i in range(len(t) - 1)}
    # 单字实词（名词/动词）也纳入，短句「卤肉饭」「下班」才不会被判成无关
    grams |= {c for c in t if len(c.strip())}
    return grams


def merge_window(msgs: list, gap_seconds: float = MERGE_WINDOW_SECONDS) -> list:
    """用户连发消息合并：相邻两条间隔 ≤15s 且话题相关才合并。

    2026-12-15 修：原来只看时间间隔，把 15s 内连发的「表白吗 / 卤肉饭好吃不 /
    下班回家吗 / 工作累」4 个不同话题拼成一段，抽出「用户反复追问表白时间、
    下班回家」这种缝合怪记忆，污染检索。现在加话题指纹：相邻两句几乎无
    重合（Jaccard<0.18）就拆段，真正连发（同话题补述）仍合并。
    """
    out: list = []
    buf: list = []
    prev_words: set[str] = set()
    for i, (t, txt) in enumerate(msgs):
        words = _topic_words(txt)
        time_gap = buf and (t - msgs[i - 1][0]).total_seconds() > gap_seconds
        # 话题断裂：与上一句几乎无重合，且不是明显的追问承接（「那…」「还有…」）
        topic_break = (buf and prev_words and words
                       and not any(txt.strip().startswith(k) for k in (
                           '那', '还', '又', '然后', '接着', '另外', '对了', '而且', '并且'))
                       and len(words & prev_words) / max(1, len(words | prev_words)) < 0.18)
        if time_gap or topic_break:
            out.append(" ".join(buf))
            buf = []
        buf.append(txt)
        prev_words = words
    if buf:
        out.append(" ".join(buf))
    return out


def classify_tier(text: str, llm_tier: str) -> str:
    """② 档位判定：LLM 判断为底，情感词表硬规则只能升不能降【初代词表】。
    强情绪词→≥T3；轻度情绪词→≥T2。"""
    tier = llm_tier if llm_tier in TIERS else "T1"
    if _EMOTIONAL_STRONG.search(text):
        return max(tier, "T3", key=lambda t: TIER_ORDER[t])
    if _EMOTIONAL_MILD.search(text):
        return max(tier, "T2", key=lambda t: TIER_ORDER[t])
    return tier


def ingest(turn_text: str, agent_text: str, *, now: datetime, stage: int,
           embed: Callable, extract: Callable,
           merge_content: Callable,
           nearest_existing: Callable) -> tuple:
    """写入管线算法核（v2 §3 五步；①⑤的持久化操作由调用方执行）。

    返回 (条目, 动作, 关联id)：
      'new'    → 条目全库插入（SQLite / Chroma / entity_index / BM25）
      'fused'  → 返回的是被更新的旧条目：调用方更新其向量与实体索引，丢弃新条目
      'linked' → 插入新条目，并在 entity_index 中与其与关联id 双向建边
    nearest_existing(vec) -> (旧条目|None, 余弦)：实接 Chroma 时为
      同层未归档条目的 query top1，禁止全库重编码。
    """
    text = f"{turn_text} {agent_text}".strip()
    ex = extract(turn_text, agent_text)                     # ② 一次 LLM 调用产全字段
    tier = classify_tier(text, ex.tier)
    vec = embed(ex.gist)
    best, best_cos = nearest_existing(vec)                  # ③ 查重

    item = MemoryItem(
        id=0, layer="L3", content=ex.gist, source_text=turn_text,
        importance=tier,
        valence=ex.pad[0], arousal=ex.pad[1], dominance=ex.pad[2],
        entities=list(ex.entities), event_time=ex.event_time,
        created_at=now, stability_days=BASE_TAU[tier], stage_at_encoding=stage,
    )
    if best is not None and best_cos > FUSE_COS:
        fuse(best, item, llm_merge=merge_content)
        return best, "fused", best.id
    if best is not None and best_cos >= LINK_COS:
        return item, "linked", best.id
    return item, "new", None


def fuse(old: MemoryItem, new: MemoryItem, *, llm_merge: Callable) -> None:
    """③ 融合合并（cos>FUSE_COS）：旧条目吸收新条目。
    规则：正文 LLM 合并；valence 取绝对值较大者；created_at 取最早；
    hit_count 取较大；last_hit_at 取较新；档位只升不降；实体并集；源文本拼接。"""
    old.content = llm_merge(old.content, new.content)
    if abs(new.valence) > abs(old.valence):
        old.valence = new.valence
    old.arousal = max(old.arousal, new.arousal)
    old.created_at = min(old.created_at, new.created_at)
    old.hit_count = max(old.hit_count, new.hit_count)
    old.last_hit_at = _later(old.last_hit_at, new.last_hit_at)
    if TIER_ORDER[new.importance] > TIER_ORDER[old.importance]:
        old.importance = new.importance
        old.stability_days = max(old.stability_days, BASE_TAU[new.importance])
    old.entities = list(dict.fromkeys(old.entities + new.entities))
    old.source_text = f"{old.source_text}\n---\n{new.source_text}".strip()


def detect_conflict(new_fact: str, old_facts: list, embed: Callable) -> Optional[str]:
    """反义词对共现 且 语义相似度≥CONFLICT_SIM 才算真冲突【初代+相似度闸门】。"""
    for old in old_facts:
        pair_hit = any((p in new_fact and n in old) or (n in new_fact and p in old)
                       for p, n in _NEGATION_PAIRS)
        if pair_hit and cosine(embed(new_fact), embed(old)) >= CONFLICT_SIM:
            return old
    return None


def apply_fact(new_fact: str, l4_facts: list, embed: Callable) -> tuple:
    """L4 事实写入（矛盾覆盖，v2 §4.4）。l4_facts = [(fact_id, 文本), ...]。
    返回 (动作, 被覆盖fact_id)：'add' 直接新增；'override' 时调用方将旧事实
    标 superseded（保留一代历史），新事实生效。A/B 蒸馏以 L4 现行事实为准。"""
    old = detect_conflict(new_fact, [t for _, t in l4_facts], embed)
    if old is None:
        return "add", None
    fid = next(i for i, t in l4_facts if t == old)
    return "override", fid


def compress_context(turns: list, used_ratio: float, *, llm_summarize: Callable) -> tuple:
    """L1 工作记忆压缩【初代】：窗口用量≥80% 时保留最近 15 轮，
    其余合并为 ≤300 字摘要。返回 (保留轮次, 摘要)。"""
    if used_ratio < CONTEXT_COMPRESS_RATIO:
        return turns, ""
    keep = turns[-CONTEXT_COMPRESS_TURNS:]
    old = turns[:-CONTEXT_COMPRESS_TURNS]
    summary = llm_summarize(old)[:CONTEXT_SUMMARY_CHARS]
    return keep, summary


# ====================================================================
# F. 衰减与遗忘
# ====================================================================

def effective_tau(m: MemoryItem) -> float:
    """H_eff = τ × (1 + 0.5·arousal·|valence|)。
    情感只调制衰减速率，不写回存储值（v2 §4.1 修订）。"""
    return m.stability_days * (1.0 + 0.5 * m.arousal * abs(m.valence))


def retention(m: MemoryItem, now: datetime) -> float:
    """R(t)：T3 恒为 1（不衰减）；归档/被取代为 0；其余 exp(-Δt/τ_eff)。
    Δt 从 last_hit_at（无则 created_at）起算【初代】。"""
    if m.archived_at is not None or m.superseded_by is not None:
        return 0.0
    if m.importance == "T3":
        return 1.0
    ref = m.last_hit_at or m.created_at
    dt = max(0.0, (now - ref).total_seconds() / 86400.0)
    return math.exp(-dt / effective_tau(m))


def effective_weight(m: MemoryItem, now: datetime) -> float:
    """effective_weight = W档位 × R【初代 effective_weight 四档化】。"""
    return W_TIER[m.importance] * retention(m, now)


def on_hit(m: MemoryItem, now: datetime, similarity: float) -> bool:
    """检索即强化（测试效应）：sim≥0.72 才奖励【初代】。
    τ×1.2 封顶 S_MAX；hit_count 封顶 MAX_HITS；last_hit_at 重置。"""
    if m.archived_at is not None or similarity < MIN_SIM_FOR_BOOST:
        return False
    if m.hit_count < MAX_HITS:
        m.stability_days = min(m.stability_days * HIT_STRETCH, S_MAX[m.importance])
        m.hit_count += 1
    m.last_hit_at = now
    return True


def semanticize(m: MemoryItem, now: datetime, llm_facts: Callable,
                llm_gist: Callable) -> list:
    """T2 语义化（v2 §4.3）：持久事实→L4（返回值由调用方写入事实表并确认计数+1）；
    本体压 gist、效价随行、随后归档——细节快逝、gist 留存（情感消逝偏差改造）。"""
    m.source_text = m.source_text or m.content
    facts = llm_facts(m.content)
    m.content = llm_gist(m.content)
    m.archived_at = now
    return facts


def cluster_by_cos(items: list, embed: Callable, thresh: float) -> list:
    """贪心聚类：与簇内任一成员 cos>thresh 即并入。周任务候选量级（数百条）
    下 O(N²) 可接受；更大规模换近邻图连通分量。"""
    vecs = [embed(m.content) for m in items]
    assigned: list = []
    for i, v in enumerate(vecs):
        for cl in assigned:
            if any(cosine(v, vecs[j]) > thresh for j in cl):
                cl.append(i)
                break
        else:
            assigned.append([i])
    return [[items[i] for i in cl] for cl in assigned]


def weekly_job(l3_items: list, *, now: datetime, embed: Callable,
               llm_summary: Callable, llm_facts: Callable,
               llm_gist: Callable) -> tuple:
    """每周固化任务（v2 §4.2/§4.3）。返回 (新增L2列表, 统计dict)。

    步骤1  R<ARCHIVE_R 分流：T0/T1 归档；T2 语义化；T3 只压缩正文不归档。
    步骤2  R∈[0.15,0.65] 向量聚类，簇≥3 条合并为一条 L2，源 L3 归档【初代】。
    调用方持久化：L2 插入三库；被归档/融合条目同步 Chroma 与索引。
    """
    stats = {"archived": 0, "semanticized": 0, "compressed": 0, "l2_built": 0}

    # 步骤1：分流
    for m in l3_items:
        if m.layer != "L3" or m.archived_at is not None or m.superseded_by is not None:
            continue
        r = retention(m, now)
        if r >= ARCHIVE_R:
            continue
        if m.importance in ("T0", "T1"):
            m.archived_at = now
            stats["archived"] += 1
        elif m.importance == "T2":
            semanticize(m, now, llm_facts, llm_gist)
            stats["semanticized"] += 1
        else:                                   # T3：细节转 gist，正文留存于 source_text，不归档
            m.source_text = m.source_text or m.content
            m.content = llm_gist(m.content)
            stats["compressed"] += 1

    # 步骤2：聚类固化
    cands = [m for m in l3_items
             if m.layer == "L3" and m.archived_at is None and m.superseded_by is None
             and CONSOLIDATE_R_LOW <= retention(m, now) < CONSOLIDATE_R_HIGH]
    l2_new: list = []
    for cl in cluster_by_cos(cands, embed, CLUSTER_COS):
        if len(cl) < CONSOLIDATE_MIN_CLUSTER:
            continue                            # 偶发事件不提炼【初代/Sun 2023】
        val = max((c.valence for c in cl), key=abs)
        l2 = MemoryItem(
            id=0, layer="L2",
            content=llm_summary([c.content for c in cl]),
            importance=max(cl, key=lambda c: TIER_ORDER[c.importance]).importance,
            valence=val,
            arousal=max(c.arousal for c in cl),
            entities=sorted({e for c in cl for e in c.entities}),
            created_at=now, stability_days=L2_BASE_TAU,
            stage_at_encoding=max(c.stage_at_encoding for c in cl),  # 取最严口径防早期泄露
        )
        l2_new.append(l2)
        for c in cl:
            c.archived_at = now
        stats["l2_built"] += 1
    return l2_new, stats


# ====================================================================
# G. 世界状态层（时间与环境敏感性）
#    "14:00 说困 → 晚安"类 bug 的根因层：LLM 上下文里没有时钟，
#    "困→晚安"是模式联想不是推理。每轮把世界状态块注入 system prompt
#    （放在记忆块之前），作息/饮食/约期类回答即被时钟约束。
# ====================================================================

# 时段划分 [start, end)，覆盖 0~23 全部小时
DAYPARTS = (("清晨", 5, 8), ("上午", 8, 12), ("午间", 12, 14),
            ("下午", 14, 18), ("傍晚", 18, 20), ("夜晚", 20, 23),
            ("深夜", 23, 24), ("深夜", 0, 5))

DAYPART_HINTS = {
    "清晨": "早起时段：问候宜轻，可关心睡眠质量与今日安排",
    "上午": "工作/上课时段：避免把话题引向休息与娱乐",
    "午间": "午饭午休窗口：对方说困可建议小憩",
    "下午": "工作/上课时段：对方说困是午困——建议短暂休息，禁止晚安式催睡",
    "傍晚": "下班放学过渡期：可聊今日见闻与晚饭",
    "夜晚": "自由时段：闲聊与谈心均合适",
    "深夜": "就寝窗口：对方说困应支持入睡；不展开兴奋性新话题；留意情绪脆弱信号",
}

_WEEKDAY_CN = ("星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日")


@dataclass
class WorldState:
    """世界状态快照。每轮实时构造——now 必须现场取系统时钟，
    启动时缓存是时感类 bug 的常见根源。weather/location/is_holiday 为
    可选挂钩：没接 API 就留 None，注入块中自动省略、不猜测。
    节假日表由调用方注入，勿在代码里硬编码调休安排（每年国务院安排不同）。"""
    now: datetime
    location: Optional[str] = None
    weather: Optional[str] = None
    is_holiday: Optional[bool] = None
    session_gap_hours: Optional[float] = None    # 距上次会话结束的小时数


def daypart(now: datetime) -> str:
    h = now.hour
    for name, s, e in DAYPARTS:
        if s <= h < e:
            return name
    return "深夜"


def session_gap_hint(gap_hours: Optional[float]) -> str:
    """会话间隔 → 问候校准（会话恢复的轻量版）。"""
    if gap_hours is None:
        return "首次对话：自然自我认识，不假装延续旧话题"
    if gap_hours < 1:
        return "刚聊过不久：直接延续当前话题，不需要问候仪式"
    if gap_hours < 6:
        return "几小时前聊过：可自然承接上一段话题"
    if gap_hours < 24:
        return "昨天或今天早些时候聊过：问候一句即可"
    if gap_hours < 24 * 7:
        days = max(1, round(gap_hours / 24))
        return f"隔了约{days}天：开场可自然提'几天没聊'，接续未闭合话题"
    if gap_hours < 24 * 30:
        days = round(gap_hours / 24)
        return f"有约{days}天没聊：问候宜升温，可主动关心近况"
    return f"很久没聊（约{round(gap_hours / 24)}天）：开场宜表达想念，不查岗、不追问去向"


def relative_time_str(dt: datetime, now: datetime) -> str:
    """记忆条目的相对时间表述（注入模板用，替代模糊的'上次/以前'）。
    未来时间返回计划表述。"""
    delta = (now - dt).total_seconds() / 86400.0
    if delta >= 0:
        if delta < 1 / 24:
            return "刚刚"
        if delta < 1:
            return "今天早些时候"
        if delta < 2:
            return "昨天"
        if delta < 30:
            return f"约{round(delta)}天前"
        if delta < 365:
            return f"约{round(delta / 30)}个月前"
        years = delta / 365
        return f"约{years:.1f}年前" if years < 10 else "很久以前"
    future = -delta
    if future < 1:
        return "今天晚些时候"
    if future < 30:
        return f"约{round(future)}天后"
    return f"约{round(future / 30)}个月后"


def world_prompt_block(ws: WorldState) -> str:
    """生成注入 system prompt 的世界状态块（每轮实时生成）。"""
    dp = daypart(ws.now)
    lines = [
        "[世界状态]",
        f"现在时间：{ws.now.year}年{ws.now.month}月{ws.now.day}日 "
        f"{_WEEKDAY_CN[ws.now.weekday()]} {ws.now.hour:02d}:{ws.now.minute:02d}（{dp}）",
        f"时段校准：{dp}——{DAYPART_HINTS[dp]}",
    ]
    if ws.is_holiday is not None:
        lines.append("日历：" + ("节假日" if ws.is_holiday else "工作日"))
    if ws.session_gap_hours is not None:
        lines.append(f"对话间隔：{session_gap_hint(ws.session_gap_hours)}")
    if ws.weather:
        loc = f"{ws.location} " if ws.location else ""
        lines.append(f"环境：{loc}{ws.weather}")
    lines.append(
        "使用规则：涉及时间、作息、饮食、约期的回答必须与上述状态一致；"
        "上述未给出的信息不得虚构（如未给天气就不要提天气）。"
    )
    return "\n".join(lines)


# ====================================================================
# H. 检索耦合（存储算法的闭环面：命中即反馈回存储）
# ====================================================================

def _range_or_empty(start: datetime, end: datetime, system_birth: datetime) -> tuple:
    if start < system_birth:
        return ("empty",)                       # 绝不编造：请求时间早于系统诞生
    return ("range", start, end)


_CN_DIGIT = {'一': 1, '二': 2, '两': 2, '三': 3, '四': 4, '五': 5,
             '六': 6, '七': 7, '八': 8, '九': 9}


def _cn2int(token: str) -> int:
    """把「三／十二／二十」这种中文数字转成 int；认不出就回 0。

    用户嘴上说的是「三年前」，正则 \d 匹配不到汉字，于是时间窗根本没生效，
    结果拿上周的成都出差去回答了「三年前去过几次成都」。
    """
    if not token:
        return 0
    if token == '十':
        return 10
    if '十' in token:
        head, _, tail = token.partition('十')
        tens = _CN_DIGIT.get(head, 1) if head else 1
        units = _CN_DIGIT.get(tail, 0) if tail else 0
        return tens * 10 + units
    return _CN_DIGIT.get(token, 0)


def parse_time_intent(text: str, now: datetime, system_birth: datetime) -> tuple:
    """时间意图解析【初代规则表】。返回：
      ('range', start, end) → L3/L2 加时间过滤
      ('none',)             → 纯语义（小时候/以前/上次聊XX）
      ('empty',)            → 请求时间超出系统年限 → 返回空，不编造
    季节词（去年冬天/夏天）暂并入"去年"区间，节气细映射为扩展点。"""
    day = _day(now)
    if re.search(r"小时候|以前|早年|当年|上次聊|上次说", text):
        return ("none",)
    m = re.search(r"([0-9]+|[一二两三四五六七八九十]+)\s*年前", text)
    if m:
        tok = m.group(1)
        n = int(tok) if tok.isdigit() else _cn2int(tok)
        # 「三年前」指的是那一年前后，不是「从三年前到今天」——
        # 后者会把上周的记忆也放进来（金标里「三年前去过成都」就命中了 3 天前的出差）。
        anchor = datetime(day.year - n, day.month, day.day)
        return _range_or_empty(anchor, anchor + timedelta(days=366), system_birth)
    if "去年" in text:
        return _range_or_empty(datetime(day.year - 1, 1, 1), datetime(day.year, 1, 1), system_birth)
    if re.search(r"这周|本周", text):
        monday = day - timedelta(days=day.weekday())
        return _range_or_empty(monday, day + timedelta(days=1), system_birth)
    if "上周" in text:
        monday = day - timedelta(days=day.weekday())
        return _range_or_empty(monday - timedelta(days=7), monday, system_birth)
    if "上个月" in text:
        first = datetime(day.year, day.month, 1)
        prev_last = first - timedelta(days=1)
        return _range_or_empty(datetime(prev_last.year, prev_last.month, 1), first, system_birth)
    if "昨天" in text:
        return _range_or_empty(day - timedelta(days=1), day, system_birth)
    if "前天" in text:
        return _range_or_empty(day - timedelta(days=2), day - timedelta(days=1), system_birth)
    if re.search(r"今天|刚才|刚刚", text):
        return _range_or_empty(day, day + timedelta(days=1), system_birth)
    return ("none",)


def _eff_time(m: MemoryItem) -> datetime:
    return m.event_time or m.created_at


def rrf_scores(rankings: list, k: int = RRF_K) -> dict:
    """Reciprocal Rank Fusion：score(d) = Σ 1/(k + rank)。"""
    out: dict = {}
    for rk in rankings:
        for pos, mid in enumerate(rk):
            out[mid] = out.get(mid, 0.0) + 1.0 / (k + pos + 1)
    return out


def abstain_decision(sim1: float, sim2: float) -> str:
    """双条件弃权（作用于重排相似度 0~1 刻度，2026-12-15 改 cross-encoder 标定）：
      'inject'      top1≥0.50 直注（强相关，top5 里 ≥0.12 的都进）
      'inject_top1' 0.12≤top1<0.50 且 top1-top2≥0.05 只注 top1
      'abstain'     否则整组弃权
    注意：排序分（RRF 刻度）与门槛分（reranker 分数刻度）是两套刻度——
    RRF 只决定先后，阈值判断只认重排分数，二者不得混用。"""
    if sim1 >= ABSTAIN_DIRECT:
        return "inject"
    if sim1 >= ABSTAIN_MIN and (sim1 - sim2) >= ABSTAIN_GAP:
        return "inject_top1"
    return "abstain"


def retrieve(query: str, *, now: datetime, mood: Mood, stage: int,
             q_entities: list, l3l2: list, l4_facts: list, samples: list,
             backends: RetrievalBackends, time_intent: Optional[tuple] = None,
             ws: Optional[WorldState] = None) -> dict:
    """检索主流程（v2 §5，初代骨架保留）。

    返回 dict：
      action    'inject' | 'inject_top1' | 'abstain' | 'empty'
      injected  注入的记忆条目（注入后已执行 on_hit）
      reranked  [(条目, 重排相似度)] 降序，调试与运维面板用
      l4        事实库直取（永不过滤时间【初代】）
      samples   说话风格样例（2~4 条由调用方按 prompt 余量取）
    """
    base = {"injected": [], "reranked": [],
            "l4": list(l4_facts[:L4_TOPK]),
            "samples": list(samples[:SAMPLE_TOPK[1]])}

    # 0) 时间过滤：只作用于 L3/L2【初代】；'empty' 直接返回空，绝不编造
    if time_intent and time_intent[0] == "empty":
        return {**base, "action": "empty"}
    pool = [m for m in l3l2
            if m.archived_at is None and m.superseded_by is None]
    if time_intent and time_intent[0] == "range":
        _, s, e = time_intent
        pool = [m for m in pool if s <= _eff_time(m) < e]

    # 1) 阶段门控（v1）：编码阶段高于当前关系阶段的 T2/T3 屏蔽
    pool = [m for m in pool
            if not (m.importance in STAGE_BLOCK_TIERS and m.stage_at_encoding > stage)]
    pool_ids = {m.id for m in pool}
    by_id = {m.id: m for m in l3l2}
    if not pool_ids:
        return {**base, "action": "abstain"}

    # 2) 候选生成：稠密 ∪ 稀疏 ∪ 实体倒排 ∪ 一跳扩散（只扩一跳，不递归）
    qv = backends.embed(query)
    dense_rank = [m.id for m in backends.dense_search(qv, DENSE_TOPK) if m.id in pool_ids]
    sparse_rank = [m.id for m in backends.sparse_search(query, SPARSE_TOPK) if m.id in pool_ids]
    seeds = [m for m in backends.entity_lookup(q_entities) if m.id in pool_ids]
    entity_rank = [m.id for m in sorted(seeds, key=lambda m: effective_weight(m, now), reverse=True)]
    expand_rank: list = []
    act: dict = {}
    for sd in seeds:
        for nid in backends.neighbors(sd.id):
            nb = by_id.get(nid)
            if nb is not None and nid in pool_ids and nid not in expand_rank:
                expand_rank.append(nid)
                act[nid] = max(act.get(nid, 0.0), EXPAND_ACT * effective_weight(nb, now))
    cands = set(dense_rank) | set(sparse_rank) | set(entity_rank) | set(expand_rank)
    if not cands:
        return {**base, "action": "abstain"}

    # 3) 排序分 = RRF(四路) × 档位权重^α，再乘心境/夜间的小加成
    #    2026-11-27 修：RRF 是「名次刻度」(单路 1/(60+rank)≈0.016，四路合计≤0.065)，
    #    而 T2/T3 的权重是 2.0/3.0——直接相乘会让档位彻底压过名次（T2 的第 8 名
    #    能盖过 T1 的第 1 名），金标 91/100 的回归就是这里来的。
    #    改成 w^α（α=0.3：1.0→1.0，1.5→1.13，2.0→1.23，3.0→1.39），档位只做温和调节；
    #    心境/夜间也改成乘法（原来 +0.05 是 RRF 量级的近一倍，等于加成盖过名次）。
    #    扩散激活不再重复加：expand_rank 已经进了 RRF。
    rrf = rrf_scores([dense_rank, sparse_rank, entity_rank, expand_rank])
    night_on = ws is not None and daypart(ws.now) in ("深夜", "夜晚")

    def order_score(mid: int) -> float:
        m = by_id[mid]
        s = rrf.get(mid, 0.0) * (max(0.2, effective_weight(m, now)) ** _WEIGHT_ALPHA)
        if mood.valence != 0 and (m.valence >= 0) == (mood.valence >= 0):
            s *= 1.0 + MOOD_BONUS * abs(m.valence)      # 心境一致性：加成不是过滤
        if night_on and m.importance in ("T2", "T3"):
            s *= 1.0 + NIGHT_EMOTION_BIAS
        return s

    pool_items = sorted(cands, key=order_score, reverse=True)[:RERANK_POOL]

    # 4) 重排 → 门槛分（cosine 刻度）→ 双条件弃权
    reranked = backends.rerank(query, [by_id[i] for i in pool_items])
    sim1 = reranked[0][1] if reranked else 0.0
    sim2 = reranked[1][1] if len(reranked) > 1 else 0.0
    gate = abstain_decision(sim1, sim2)

    if gate == "inject":
        injected = [m for m, s in reranked[:INJECT_TOPK] if s >= ABSTAIN_MIN]
    elif gate == "inject_top1":
        injected = [reranked[0][0]]
    else:
        injected = []

    # 5) 检索即强化：只奖励真正注入的（测试效应），弱相关不奖励
    if injected:
        sim_map = {m.id: s for m, s in reranked}
        for m in injected:
            on_hit(m, now, sim_map[m.id])

    return {**base, "action": gate, "injected": injected, "reranked": reranked}


# ====================================================================
# I. 自检（python memory_pipeline.py，纯数学无外部依赖）
# ====================================================================

class MockEmbed:
    """自检用确定性嵌入：词袋 one-hot（真实系统换 bge-m3）。"""
    def __init__(self, vocab):
        self.vocab = {w: i for i, w in enumerate(vocab)}

    def __call__(self, text):
        v = [0.0] * len(self.vocab)
        for w, i in self.vocab.items():
            if w in text:
                v[i] = 1.0
        return v


if __name__ == "__main__":
    V = ["吃饭", "爬山", "加班", "难过", "散步", "天气", "面试", "沮丧", "吉他"]
    emb = MockEmbed(V)
    T0 = datetime(2026, 11, 16, 15, 0)

    print("=== 1. 各档位 90 天保持率（τ 口径） ===")
    for tier, tau in (("T0", 10.0), ("T1", 43.0), ("T2", 260.0)):
        m = MemoryItem(id=1, layer="L3", content="", importance=tier,
                       stability_days=tau, created_at=T0 - timedelta(days=90))
        print(f"  {tier}(τ={tau:.0f}d): R(90d)={retention(m, T0):.3f}")
    m3 = MemoryItem(id=2, layer="L3", content="", importance="T3",
                    stability_days=math.inf, created_at=T0 - timedelta(days=90))
    print(f"  T3: R(90d)={retention(m3, T0):.3f}（不衰减）")

    print("\n=== 2. 情感调制 H_eff（同为 T2·500 天前） ===")
    calm = MemoryItem(id=3, layer="L3", content="", importance="T2",
                      valence=0.1, arousal=0.1, stability_days=260.0,
                      created_at=T0 - timedelta(days=500))
    hot = MemoryItem(id=4, layer="L3", content="", importance="T2",
                     valence=-0.7, arousal=0.7, stability_days=260.0,
                     created_at=T0 - timedelta(days=500))
    print(f"  平淡事件 R={retention(calm, T0):.3f}  高唤醒负性 R={retention(hot, T0):.3f}"
          f"  ← 情绪事件忘得更慢（杏仁核加权）")

    print("\n=== 3. 命中增强 ×1.2 与封顶 ===")
    mb = MemoryItem(id=5, layer="L3", content="", importance="T1", stability_days=43.0)
    for i in range(3):
        on_hit(mb, T0, 0.9)
    print(f"  3 次命中后 τ: 43 → {mb.stability_days:.1f}  hit_count={mb.hit_count}")
    ml = MemoryItem(id=6, layer="L3", content="", importance="T1",
                    stability_days=470.0, hit_count=49)
    on_hit(ml, T0, 0.9)
    print(f"  接近天花板: 470 → {ml.stability_days:.1f}（封顶 S_MAX=475）")
    print(f"  弱相似不奖励: {on_hit(mb, T0, 0.5)}")

    print("\n=== 4. 双条件弃权 ===")
    for s1, s2 in ((0.85, 0.50), (0.75, 0.72), (0.75, 0.68), (0.50, 0.49)):
        print(f"  top1={s1} top2={s2} → {abstain_decision(s1, s2)}")

    print("\n=== 5. 时间意图 ===")
    birth = datetime(2026, 1, 1)
    for q in ("昨天我们聊什么了", "3年前我们去过哪", "小时候的事", "上周吃了啥"):
        print(f"  \"{q}\" → {parse_time_intent(q, T0, birth)[0]}")

    print("\n=== 6. 每周固化：聚类≥3 才合并 ===")
    five = [MemoryItem(id=10 + i, layer="L3", content=f"第{i}次一起吃饭",
                       importance="T1", stability_days=43.0,
                       last_hit_at=T0 - timedelta(days=30)) for i in range(5)]
    two = [MemoryItem(id=20, layer="L3", content="去散步了", importance="T1",
                      stability_days=43.0, last_hit_at=T0 - timedelta(days=30)),
           MemoryItem(id=21, layer="L3", content="天气不错", importance="T1",
                      stability_days=43.0, last_hit_at=T0 - timedelta(days=30))]
    l2s, st = weekly_job(five + two, now=T0, embed=emb,
                         llm_summary=lambda xs: "最近常一起吃饭",
                         llm_facts=lambda c: [], llm_gist=lambda c: c)
    print(f"  5 条吃饭 + 2 条偶发 → L2 {len(l2s)} 条, 统计 {st}")
    print(f"  源 L3 已归档: {[m.archived_at is not None for m in five]}")

    print("\n=== 7. T2 语义化 / T0 归档分流（R<0.15） ===")
    t2_old = MemoryItem(id=30, layer="L3", content="今天面试搞砸了，特别沮丧",
                        importance="T2", valence=-0.7, arousal=0.7,
                        stability_days=260.0, created_at=T0 - timedelta(days=700))
    t0_old = MemoryItem(id=31, layer="L3", content="随口聊了天气", importance="T0",
                        valence=0.0, arousal=0.1, stability_days=10.0,
                        created_at=T0 - timedelta(days=60))
    _, st2 = weekly_job([t0_old], now=T0, embed=emb,
                        llm_summary=lambda xs: "",
                        llm_facts=lambda c: [], llm_gist=lambda c: c)
    facts_out = semanticize(t2_old, T0,
                            llm_facts=lambda c: ["用户经历过面试挫折"],
                            llm_gist=lambda c: "经历过一次面试挫折（负面）")
    print(f"  T0 归档统计 {st2}")
    print(f"  T2 → 语义化: facts={facts_out}, "
          f"gist=\"{t2_old.content}\", 归档={t2_old.archived_at is not None}")
    print(f"  T0 → 直接归档: {t0_old.archived_at is not None}")

    print("\n=== 8. 查重融合 ===")
    old_m = MemoryItem(id=40, layer="L3", content="用户想学吉他", importance="T1",
                       valence=0.2, hit_count=3,
                       created_at=T0 - timedelta(days=10))
    new_m = MemoryItem(id=0, layer="L3", content="用户想学吉他弹唱", importance="T1",
                       valence=-0.5, created_at=T0, entities=["吉他"])
    fuse(old_m, new_m, llm_merge=lambda a, b: a + "（升级：想学弹唱）")
    print(f"  正文=\"{old_m.content}\" valence={old_m.valence}（取|大者） "
          f"hit_count={old_m.hit_count}（取大） entities={old_m.entities}")

    print("\n=== 9. 矛盾覆盖（反义词对 + 语义闸门双判据） ===")
    def conf_embed(t):
        base = list(emb(t))
        if "香菜" in t:                     # 模拟真实 bge-m3 下两句语义高度相近
            base[0], base[1] = 1.0, 0.95
        return base
    l4 = [(1, "我讨厌香菜"), (2, "我喜欢爬山")]
    print(f"  \"我喜欢香菜\" → {apply_fact('我喜欢香菜', l4, conf_embed)}（应 override id=1）")
    print(f"  \"我喜欢爬山\" → {apply_fact('我喜欢爬山', l4, conf_embed)}（应 add：词对命中但语义不近）")

    print("\n=== 10. 端到端检索（桩注入） ===")
    now = T0
    m1 = MemoryItem(id=100, layer="L3", content="上周一起吃了顿饭", importance="T1",
                    stability_days=43.0, created_at=now - timedelta(days=30))
    m2 = MemoryItem(id=101, layer="L3", content="我们一起去爬山了", importance="T2",
                    valence=0.8, arousal=0.6, stability_days=260.0,
                    created_at=now - timedelta(days=90))
    m3 = MemoryItem(id=102, layer="L3", content="加班到很晚", importance="T0",
                    stability_days=10.0, created_at=now - timedelta(days=3))
    store = [m1, m2, m3]

    def dense_search(vec, k):
        scored = sorted(store, key=lambda m: cosine(vec, emb(m.content)), reverse=True)
        return scored[:k]

    def sparse_search(q, k):
        return [m for m in store if any(w in m.content for w in V)][:k]

    def entity_lookup(ents):
        return [m for m in store if any(e in m.content for e in ents)]

    def neighbors(mid):
        return []

    def rerank(q, items):
        qv = emb(q)
        pairs = [(m, cosine(qv, emb(m.content))) for m in items]
        return sorted(pairs, key=lambda p: p[1], reverse=True)

    bk = RetrievalBackends(embed=emb, dense_search=dense_search,
                           sparse_search=sparse_search, entity_lookup=entity_lookup,
                           neighbors=neighbors, rerank=rerank)
    mood = Mood(valence=0.4, arousal=0.3)
    ti = parse_time_intent("上次一起爬山的那个周末", now, birth)
    r = retrieve("上次一起爬山的那个周末", now=now, mood=mood, stage=2,
                 q_entities=["爬山", "周末"], l3l2=store,
                 l4_facts=["用户喜欢户外"], samples=["语气示例A"],
                 backends=bk, time_intent=ti)
    print(f"  动作={r['action']}  注入={[m.content for m in r['injected']]}")
    print(f"  m2 命中后 τ: 260 → {m2.stability_days:.1f}  hit_count={m2.hit_count}")
    r2 = retrieve("我们去过泰山吗", now=now, mood=mood, stage=2, q_entities=[],
                  l3l2=store, l4_facts=[], samples=[], backends=bk,
                  time_intent=parse_time_intent("我们去过泰山吗", now, birth))
    print(f"  无关查询 → 动作={r2['action']}（弃权，绝不编造）")

    print("\n=== 11. 世界状态层（'14:00 说困→晚安'bug 的根因修复） ===")
    ws_pm = WorldState(now=datetime(2026, 11, 19, 14, 0), location="成都",
                       weather="多云 12°C", is_holiday=False,
                       session_gap_hours=72.0)
    print(f"  14:00 时段判定: {daypart(ws_pm.now)}")
    print("  --- 注入块 ---")
    print(world_prompt_block(ws_pm))
    print("  ---")
    print(f"  相对时间: 90天前→{relative_time_str(ws_pm.now - timedelta(days=90), ws_pm.now)}"
          f"  2小时前→{relative_time_str(ws_pm.now - timedelta(hours=2), ws_pm.now)}"
          f"  3天后→{relative_time_str(ws_pm.now + timedelta(days=3), ws_pm.now)}")
    ws_night = WorldState(now=datetime(2026, 11, 19, 23, 30))
    r3 = retrieve("上次一起爬山的那个周末", now=now, mood=mood, stage=2,
                  q_entities=["爬山"], l3l2=store, l4_facts=[], samples=[],
                  backends=bk,
                  time_intent=parse_time_intent("上次一起爬山的那个周末", now, birth),
                  ws=ws_night)
    print(f"  深夜检索（{daypart(ws_night.now)}，T2/T3 加成 {NIGHT_EMOTION_BIAS}）→ "
          f"动作={r3['action']} 注入={[m.content for m in r3['injected']]}")
    print("\n自检完成。")
