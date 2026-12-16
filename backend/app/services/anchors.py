"""主动召回的「事件锚点」。

原来的主动消息是 `random.choice(PROACTIVE_HINTS)`——到点就发一句模板寒暄，
和「她记得你的事」没有关系。规格 §7 要求「主动召回只走事件锚点」：

    挑一条**还没过期的未来事件**（event_time 在未来几天内、还没被提起过），
    把它当作由头，让她像忽然想起来那样问一句。

三条约束，跟主动消息本身一样：
  1. 只挑未来的事件（过去的应该走「你上次说的那件事」而不是「你明天要…」）
  2. 同一件事 7 天内不重复提（`anchor_fired_at` 落库）
  3. 只是「建议由头」，最终说成什么由模型决定——不要在这里拼句子

拿不到锚点时返回 None，调用方回落到原来的随机寒暄。
"""
from __future__ import annotations

from datetime import datetime, timedelta

from app.db import session_scope
from app.memory.schema import MemoryItem as Row

#: 往前看几天的事件算「值得提一句」
ANCHOR_LOOKAHEAD_DAYS = 3
#: 同一件事多久之内不重复提
ANCHOR_FIRED_TTL_DAYS = 7
#: 最多看多少条候选（按 event_time 从近到远）
ANCHOR_SCAN = 20


def pick(persona_id: int, now: datetime | None = None) -> dict | None:
    """挑一条可以用作由头的未来事件；没有就返回 None。"""
    now = now or datetime.now()
    soon = now + timedelta(days=ANCHOR_LOOKAHEAD_DAYS)
    stale = now - timedelta(days=ANCHOR_FIRED_TTL_DAYS)
    try:
        with session_scope() as db:
            rows = (
                db.query(Row)
                .filter(
                    Row.persona_id == persona_id,
                    Row.layer == 'L3',
                    Row.status == 'active',
                    Row.event_time.isnot(None),
                    Row.event_time >= now,
                    Row.event_time <= soon,
                )
                .order_by(Row.event_time.asc())
                .limit(ANCHOR_SCAN)
                .all()
            )
            for r in rows:
                fired = r.anchor_fired_at
                if fired is not None and fired >= stale:
                    continue  # 最近提过，跳过
                return {
                    'id': r.id,
                    'text': (r.gist or r.value or '').strip(),
                    'event_time': r.event_time,
                }
    except Exception as exc:  # noqa: BLE001 - 锚点只是锦上添花，查不到不能影响主动消息
        print(f'[anchors] pick 失败：{exc}')
    return None


def mark_fired(item_id: int, now: datetime | None = None) -> None:
    """记下「这件事已经提过了」。"""
    try:
        with session_scope() as db:
            row = db.get(Row, int(item_id))
            if row is not None:
                row.anchor_fired_at = now or datetime.now()
    except Exception as exc:  # noqa: BLE001
        print(f'[anchors] mark_fired 失败：{exc}')


def hint_of(anchor: dict) -> str:
    """把锚点变成给模型的「由头」，不是最终句子。"""
    text = anchor.get('text') or ''
    when = anchor.get('event_time')
    if isinstance(when, datetime):
        this_year = datetime.now().year
        if when.year == this_year:
            stamp = when.strftime('%m月%d日 %H:%M')
        else:
            stamp = when.strftime('%Y年%m月%d日')
    else:
        stamp = ''
    return (
        f'（由头：用户之前提过「{text}」'
        + (f'，时间在 {stamp} 前后' if stamp else '')
        + '。像忽然想起来那样主动问一句，别复述原话，也别一次说完，'
        '两三句就够。）'
    )
