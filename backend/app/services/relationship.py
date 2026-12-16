"""关系弧线：信任分 / 阶段 / 披露深度。

规格来源：`心智机制-系统映射规格v1.md` §2.9（第 98–102 行）
  · 状态变量：披露深度（0 公开 → 4 深层隐私）、信任分（0~100）、
    阶段（陌生 <20 / 熟识 20–45 / 亲密 45–75 / 稳固 >75）
  · 信任计分：正向互动 +1；破裂后成功修复 +2；
    每自然日无互动按半衰期 14 天衰减，但有阶段基线托底
  · 检索门控：陌生/熟识阶段不召回亲密级记忆

设计取舍（写在这里，免得以后有人以为是漏了）：
1. 阶段由信任分**推导**，不单独维护 —— 手工改阶段会和 trust 打架。
2. 「基线托底」意味着长时间不说话，信任分不会掉到比当前阶段的基线下限还低；
   否则放两周回来会从「亲密」掉回「陌生」，体验上是断片而不是冷淡。
3. 披露深度只升不降（说过的话收不回来），单独记在 disclosure 上，供后续门控用。
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta
from typing import Any

import sqlalchemy as sa

from app.db import session_scope
from app.memory.schema import RelationshipState

# ---------------------------------------------------------------- 常量

HALF_LIFE_DAYS = 14.0      # 无互动时的信任衰减半衰期
POSITIVE_GAIN = 1.0        # 一次正向互动
REPAIR_GAIN = 2.0          # 破裂后修复（比没吵过还高，照抄规格）
START_TRUST = 12.0         # 新关系的起点：落在「陌生」区间

# 人格里已经写明的关系，决定信任分的起点。
# 否则一个「恋人」人格会从「陌生 12 分」开始，第一句话就在跟女朋友说「你好，初次见面」。
_RELATION_START: tuple[tuple[tuple[str, ...], float], ...] = (
    (('lover', '恋人', '情侣', '老公', '老婆', '男朋友', '女朋友', '对象', '爱人', '伴侣'), 58.0),
    (('family', '家人', '亲人', '父母', '女儿', '儿子', '姐', '妹', '哥', '弟'), 82.0),
    (('friend', '朋友', '同学', '同事', '室友', '闺蜜'), 28.0),
    (('colleague', '同事', '搭档'), 26.0),
)
MAX_TRUST = 100.0

# (阶段名, 该阶段的上界)；顺序即高低
_STAGES: tuple[tuple[str, float], ...] = (
    ('陌生', 20.0),
    ('熟识', 45.0),
    ('亲密', 75.0),
    ('稳固', 101.0),
)

# 阶段基线：衰减不会把信任压到基线以下
_BASELINE: dict[str, float] = {
    '陌生': 10.0,
    '熟识': 22.0,
    '亲密': 48.0,
    '稳固': 78.0,
}

# 每个阶段给她的行为分寸。写进提示词，而不是靠模型自己猜。
_HINTS: dict[str, str] = {
    '陌生': '你们还没那么熟。保持礼貌和距离，别用亲密称呼，也别主动说太私密的话。',
    '熟识': '你们算熟人了。可以开玩笑、接话，但别突然黏人或用昵称。',
    '亲密': '你们是亲近的关系。可以撒娇、用昵称、提旧事，说话可以短一点、随意一点。',
    '稳固': '你们已经很稳了。可以直接提过去的事、互相依赖，不用客套。',
}


# ---------------------------------------------------------------- 纯函数

def stage_of(trust: float) -> str:
    """信任分 → 阶段名。"""
    t = float(trust or 0.0)
    for name, ceil in _STAGES:
        if t < ceil:
            return name
    return _STAGES[-1][0]


def baseline_of(stage: str) -> float:
    """该阶段的信任基线（衰减托底）。"""
    return float(_BASELINE.get(stage, _BASELINE['陌生']))


def decayed(trust: float, stage: str, days: float) -> float:
    """按半衰期把信任往基线压：baseline + (trust-baseline) * 0.5**(days/14)。"""
    if days <= 0:
        return float(trust)
    base = baseline_of(stage)
    return base + (float(trust) - base) * math.pow(0.5, days / HALF_LIFE_DAYS)


# ---------------------------------------------------------------- 读写

def _ensure_columns(db) -> None:
    """补列（老库在没有 Alembic 的情况下也能升上来）。"""
    want = {
        'trust': "ALTER TABLE relationship_state ADD COLUMN trust FLOAT NOT NULL DEFAULT 12",
        'stage': "ALTER TABLE relationship_state ADD COLUMN stage VARCHAR(8) NOT NULL DEFAULT '陌生'",
        'disclosure': "ALTER TABLE relationship_state ADD COLUMN disclosure INT NOT NULL DEFAULT 0",
        'interactions': "ALTER TABLE relationship_state ADD COLUMN interactions INT NOT NULL DEFAULT 0",
        'last_interact_at': 'ALTER TABLE relationship_state ADD COLUMN last_interact_at DATETIME NULL',
        'first_seen_at': 'ALTER TABLE relationship_state ADD COLUMN first_seen_at DATETIME NULL',
    }
    # SQLite 不支持 SHOW COLUMNS，统一用 inspector（MySQL/SQLite 通用）。
    from sqlalchemy import inspect as _inspect
    try:
        have = {c['name'] for c in _inspect(db.get_bind()).get_columns('relationship_state')}
    except Exception:  # noqa: BLE001  表还没建时跳过补列
        have = set()
    for col, ddl in want.items():
        if col not in have:
            db.execute(sa.text(ddl))


def start_trust_for(relation: str) -> float:
    """人格里写明的关系 → 信任分起点。认不出就当陌生人。"""
    r = (relation or '').strip().lower()
    if not r:
        return START_TRUST
    for keys, val in _RELATION_START:
        for k in keys:
            if k in r:
                return val
    return START_TRUST


def _get_or_create(db, user_id: int, persona_id: int, relation: str = '') -> RelationshipState:
    row = (
        db.query(RelationshipState)
        .filter(RelationshipState.user_id == int(user_id))
        .filter(RelationshipState.persona_id == int(persona_id))
        .one_or_none()
    )
    if row is None:
        _start = start_trust_for(relation)
        row = RelationshipState(
            user_id=int(user_id),
            persona_id=int(persona_id),
            temperature=0.0,
            trust=_start,
            stage=stage_of(_start),
            disclosure=0,
            interactions=0,
            first_seen_at=datetime.now(),
            last_interact_at=None,
        )
        db.add(row)
        try:
            db.flush()
        except sa.exc.IntegrityError:
            # 并发首建：另一个线程已经插进同一 persona，回滚后重查那一行
            db.rollback()
            row = (
                db.query(RelationshipState)
                .filter(RelationshipState.user_id == int(user_id))
                .filter(RelationshipState.persona_id == int(persona_id))
                .one()
            )
    return row


def _roll_to_now(row: RelationshipState, now: datetime) -> None:
    """把上一次互动到现在的空窗期补上衰减。"""
    if not row.last_interact_at:
        return
    days = max(0.0, (now - row.last_interact_at).total_seconds() / 86400.0)
    if days <= 0:
        return
    cur = float(row.trust if row.trust is not None else START_TRUST)
    stage = row.stage or stage_of(cur)
    row.trust = max(0.0, min(MAX_TRUST, decayed(cur, stage, days)))
    row.stage = stage_of(row.trust)


def touch(
    user_id: int,
    persona_id: int,
    *,
    positive: bool = True,
    repair: bool = False,
    disclosure: int = 0,
    relation: str = '',
    now: datetime | None = None,
) -> dict[str, Any]:
    """记一次互动。每轮回复落库后调用。

    positive=False 表示这一轮是负向互动（吵架/被训），只衰减不加分。
    repair=True 表示这次是「吵完之后的修复」，按规格 +2。
    """
    now = now or datetime.now()
    with session_scope() as db:
        _ensure_columns(db)
        _get_or_create(db, user_id, persona_id, relation)
        # 并发的读改写会丢更新（8 线程测出来只 +3 而不是 +8），这里先拿行锁再算。
        # populate_existing 必须有：_get_or_create 刚读过这一行，identity map 里还是旧值，
        # 不加它时 FOR UPDATE 发出的 SQL 拿回来的新值会被丢掉，6 线程就只加 1。
        row = (
            db.query(RelationshipState)
            .filter_by(user_id=user_id, persona_id=persona_id)
            .populate_existing()
            .with_for_update()
            .one()
        )
        _roll_to_now(row, now)

        if repair:
            row.trust = min(MAX_TRUST, float(row.trust) + REPAIR_GAIN)
            row.last_warm_at = now
        elif positive:
            row.trust = min(MAX_TRUST, float(row.trust) + POSITIVE_GAIN)
            row.last_warm_at = now
        elif row.last_conflict_at is None:
            row.last_conflict_at = now

        row.interactions = int(row.interactions or 0) + 1
        row.last_interact_at = now
        row.disclosure = max(int(row.disclosure or 0), int(disclosure or 0))
        row.stage = stage_of(float(row.trust))

        return {
            'trust': round(float(row.trust), 2),
            'stage': row.stage,
            'disclosure': int(row.disclosure or 0),
            'interactions': int(row.interactions or 0),
        }


def summary(user_id: int, persona_id: int, relation: str = '') -> dict[str, Any]:
    """只读：当前信任分/阶段/认识天数（会把空窗衰减算进去，不写库）。"""
    now = datetime.now()
    with session_scope() as db:
        _ensure_columns(db)
        row = (
            db.query(RelationshipState)
            .filter(RelationshipState.user_id == int(user_id))
            .filter(RelationshipState.persona_id == int(persona_id))
            .one_or_none()
        )
        if row is None:
            _s = start_trust_for(relation)
            return {
                'trust': _s,
                'stage': stage_of(_s),
                'disclosure': 0,
                'interactions': 0,
                'days_known': 0,
                'days_idle': 0,
            }
        trust = float(row.trust if row.trust is not None else START_TRUST)
        stage = row.stage or stage_of(trust)
        days_idle = 0.0
        if row.last_interact_at:
            days_idle = max(0.0, (now - row.last_interact_at).total_seconds() / 86400.0)
            trust = decayed(trust, stage, days_idle)
        days_known = 0
        if row.first_seen_at:
            days_known = max(0, (now - row.first_seen_at).days)
        return {
            'trust': round(trust, 2),
            'stage': stage_of(trust),
            'disclosure': int(row.disclosure or 0),
            'interactions': int(row.interactions or 0),
            'days_known': days_known,
            'days_idle': round(days_idle, 2),
        }


def prompt_line(user_id: int, persona_id: int, relation: str = '') -> str:
    """提示词里那一行。查不到就返回空串（不编造关系）。"""
    try:
        s = summary(int(user_id), int(persona_id), relation)
    except Exception:  # noqa: BLE001
        return ''
    stage = s['stage']
    hint = _HINTS.get(stage, '')
    bits = [f'你们现在的关系阶段：{stage}（信任 {s["trust"]:.0f}/100）']
    if s['days_known'] >= 1:
        bits.append(f'认识 {s["days_known"]} 天')
    if s['days_idle'] >= 3:
        bits.append(f'有 {s["days_idle"]:.0f} 天没聊了，别装作昨天刚聊过')
    line = '；'.join(bits) + '。'
    if hint:
        line += hint
    return line
