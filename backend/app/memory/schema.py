"""记忆 v2 的数据模型。

设计要点（改动这里之前先读一遍）：

1. 按「对象类型」分，而不是按用途分层：
   - state       状态型（她在大四 / 在成都某保险公司实习）——有真假、会被更新、需要有效期区间
   - event       事件型（某天吵了一架）——不可被更新，只能被引用；**没有有效期**
   - preference  偏好（爱吃火锅）——介于两者之间，可被更强的证据覆盖
   - relation    关系节点（第一次见面、分手）——关键节点，受保护、几乎不衰减
2. 两侧时间：`event_time` 是「什么时候发生的」，`ingest_at` 是「什么时候记进来的」。
   两者分开，才能回答「她去年说的」和「我上个月才知道的」。
3. 删除只发生在用户显式操作；系统内部的遗忘是 `status` 三档迁移（active/fading/archived），
   归档条目仍可被检索，只是不进默认提示词。
4. 同一 (persona, subject, slot) 同时最多一条 active 状态；冲突未裁决时，新值以 fading 入库并打
   `pending_conflict` 标记，注入时并列呈现「你以前说 X，后来又说 Y」。
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    func,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

# SQLite 只有 INTEGER PRIMARY KEY 才能自增；BigInteger 主键在 SQLite 上会报 NOT NULL。
# 用 with_variant 让同一份模型在 MySQL 用 BIGINT、在 SQLite 用 INTEGER。
PK = BigInteger().with_variant(Integer, 'sqlite')

KIND_STATE = 'state'
KIND_EVENT = 'event'
KIND_PREFERENCE = 'preference'
KIND_RELATION = 'relation'
KINDS = (KIND_STATE, KIND_EVENT, KIND_PREFERENCE, KIND_RELATION)
# 只有这三种可以有有效期；事件型永远没有，写错会污染所有时间查询。
KINDS_WITH_VALIDITY = (KIND_STATE, KIND_PREFERENCE, KIND_RELATION)

STATUS_ACTIVE = 'active'
STATUS_FADING = 'fading'
STATUS_ARCHIVED = 'archived'
STATUSES = (STATUS_ACTIVE, STATUS_FADING, STATUS_ARCHIVED)

SUBJECT_HER = 'her'
SUBJECT_ME = 'me'
SUBJECTS = (SUBJECT_HER, SUBJECT_ME)

SOURCE_DISTILL = 'distill'
SOURCE_MANUAL = 'manual'
SOURCE_CHAT = 'chat'
SOURCE_HISTORY = 'import_history'


class MemoryBase(DeclarativeBase):
    """v2 记忆模块自己的 Base。

    故意不复用 `app.models.Base`：这一层要能独立建表、独立在 SQLite 上跑单测，
    迁移期也不该因为旧 ORM 的改动而连锁失败。
    """


class MemoryItem(MemoryBase):
    __tablename__ = 'memory_items'

    id: Mapped[int] = mapped_column(PK, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    persona_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)

    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    subject: Mapped[str] = mapped_column(String(16), nullable=False, default=SUBJECT_HER)
    slot: Mapped[str] = mapped_column(String(48), nullable=False, default='')
    value: Mapped[str] = mapped_column(Text, nullable=False)

    # --- v3（记忆管线）新增：L2 主题 / L3 情节共用本表，用 layer 区分 ---
    # L2 是由 L3 聚类后固化出来的主题摘要，L3 是单条情节。
    layer: Mapped[str] = mapped_column(String(4), nullable=False, default='L3', server_default='L3')
    # gist：给 T2/T3 归档时压缩出的短摘要（L2 也用这个字段存摘要正文）
    gist: Mapped[str] = mapped_column(Text, nullable=False, default='', server_default='')
    # 情绪三维（PAD）。缺失时一律 0.0，表示「没有情绪标记」，不是「中性」
    valence: Mapped[float] = mapped_column(Float, nullable=False, default=0.0, server_default='0')
    arousal: Mapped[float] = mapped_column(Float, nullable=False, default=0.0, server_default='0')
    dominance: Mapped[float] = mapped_column(Float, nullable=False, default=0.0, server_default='0')
    # 实体（人/地/物）的 JSON 数组，供倒排检索用
    entities: Mapped[str] = mapped_column(Text, nullable=False, default='[]', server_default='[]')
    # 融合/压缩的原文，便于「这条记忆是从哪几句来的」溯源
    source_text: Mapped[str] = mapped_column(Text, nullable=False, default='', server_default='')
    # 稳定度天数 τ（v3 以 τ 为准，与 v1 的半衰期 H 是 H = τ·ln2 的关系）
    stability_days: Mapped[float] = mapped_column(Float, nullable=False, default=43.0, server_default='43')
    # 编码时的关系阶段（陌生/熟识/亲密/稳固），用于阶段门控
    stage_at_encoding: Mapped[str] = mapped_column(
        String(24), nullable=False, default='', server_default=''
    )
    # 关系门控标记（v3.1）：0 公开 / 1 日常 / 2 亲密 / 3 私密。
    # 陌生、熟识阶段不召回 2/3 级，避免刚认识就提起私密事。
    intimacy: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default='0')
    # 主动召回的「事件锚点」用：这条记忆被当作由头主动提起过的时间。
    anchor_fired_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # 归一化后的 float32 向量（1024 维 = 4096 字节）。NULL 表示还没算过
    vec: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)

    event_time: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    valid_to: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    ingest_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    source: Mapped[str] = mapped_column(String(24), nullable=False, default=SOURCE_CHAT)
    evidence: Mapped[str] = mapped_column(Text, default='')
    confidence: Mapped[float] = mapped_column(Float, default=1.0)
    importance: Mapped[float] = mapped_column(Float, default=1.0)
    strength: Mapped[float] = mapped_column(Float, default=1.0)
    status: Mapped[str] = mapped_column(String(8), nullable=False, default=STATUS_ACTIVE)

    slot_key: Mapped[str] = mapped_column(String(96), nullable=False, default='')
    pending_conflict: Mapped[int] = mapped_column(Integer, default=0)
    conflict_note: Mapped[str] = mapped_column(String(200), default='')

    superseded_by: Mapped[int | None] = mapped_column(PK, nullable=True)
    hit_count: Mapped[int] = mapped_column(Integer, default=0)
    injected_count: Mapped[int] = mapped_column(Integer, default=0)
    used_count: Mapped[int] = mapped_column(Integer, default=0)

    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    last_hit_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    __table_args__ = (
        CheckConstraint(
            "kind IN ('state','event','preference','relation')",
            name='ck_memory_kind',
        ),
        CheckConstraint(
            "status IN ('active','fading','archived')",
            name='ck_memory_status',
        ),
        # 事件型不许有有效期；状态/偏好/关系节点必须有 slot_key 才能去重
        CheckConstraint(
            "(kind = 'event' AND valid_to IS NULL)"
            " OR (kind <> 'event' AND slot_key <> '')",
            name='ck_memory_kind_fields',
        ),
        Index('ix_memory_persona_status', 'persona_id', 'status'),
        Index('ix_memory_slot', 'persona_id', 'subject', 'slot_key', 'status'),
        Index('ix_memory_event_time', 'persona_id', 'event_time'),
        # v3：L2/L3 分层检索的主索引
        Index('ix_memory_layer', 'persona_id', 'layer', 'status'),
    )

    def __repr__(self) -> str:  # pragma: no cover - 调试用
        return f'<MemoryItem {self.id} {self.kind} {self.subject}/{self.slot_key} {self.value[:16]!r}>'


class MemoryLink(MemoryBase):
    """两条「差不多是一件事」的记忆之间的边（0.85 ≤ cos < 0.92）。

    融合阈值 FUSE_COS=0.92 只吃「几乎逐字相同」；低于它的近重复如果直接合并会丢信息
    （「喜欢吃面」和「喜欢吃红烧牛肉面」是两件事），所以这里只建边、不合并：
    写入不丢、检索按连通分量折叠成一条、界面按组展开。
    """

    __tablename__ = 'memory_links'
    __table_args__ = (
        UniqueConstraint('a_id', 'b_id', name='uq_memory_link_pair'),
    )

    id = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id = mapped_column(Integer, index=True, default=0)
    persona_id = mapped_column(Integer, index=True, default=0)
    a_id = mapped_column(Integer, index=True, default=0)
    b_id = mapped_column(Integer, index=True, default=0)
    sim = mapped_column(Float, default=0.0)
    kind = mapped_column(String(16), default='near')
    created_at = mapped_column(DateTime, default=datetime.utcnow)


class RelationshipState(MemoryBase):
    """关系温度：让「吵完架第二天不会立刻撒娇」成为系统状态，而不是提示词里的一句话。"""

    __tablename__ = 'relationship_state'

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    persona_id: Mapped[int] = mapped_column(Integer, nullable=False, unique=True)

    temperature: Mapped[float] = mapped_column(Float, default=0.0)  # -3 冷 .. +3 热
    # ---- 关系弧线（规格 §2.9）：信任分 / 阶段 / 披露深度 ----
    trust: Mapped[float] = mapped_column(Float, default=12.0)
    stage: Mapped[str] = mapped_column(String(8), default='陌生')
    disclosure: Mapped[int] = mapped_column(Integer, default=0)
    interactions: Mapped[int] = mapped_column(Integer, default=0)
    last_interact_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    first_seen_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    unresolved_event_id: Mapped[int | None] = mapped_column(PK, nullable=True)
    last_conflict_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_warm_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )


class MemoryWriteLog(MemoryBase):
    """写入裁决的审计日志：答辩时能指着某一行说「这里为什么覆盖」。"""

    __tablename__ = 'memory_write_log'

    id: Mapped[int] = mapped_column(PK, primary_key=True, autoincrement=True)
    persona_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    candidate: Mapped[str] = mapped_column(Text, nullable=False)
    slot_key: Mapped[str] = mapped_column(String(96), default='')
    old_value: Mapped[str] = mapped_column(Text, default='')
    new_value: Mapped[str] = mapped_column(Text, default='')
    action: Mapped[str] = mapped_column(String(16), nullable=False)  # ADD/UPDATE/CONFLICT/NOOP
    reason: Mapped[str] = mapped_column(String(200), default='')
    decided_by: Mapped[str] = mapped_column(String(16), default='rule')  # rule / llm
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
