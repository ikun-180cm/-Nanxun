"""把 v1 `memories` 迁回 v3 `memory_items`（L3）。

背景：v3 上线时把 53 条 `source='fact_bridge'` 的旧条目当噪声清掉了，
但 v1 `memories` 表一直没动（76 条），所以历史可以重放。

默认 dry-run，只打印会写多少条；`--apply` 才真写。
跳过：空值、`她…` 开头的人格事实（那些归 `persona_facts`）。
幂等：同 persona 下 `value` 已存在则跳过。
"""
from __future__ import annotations

import argparse
from datetime import datetime

from sqlalchemy import text

from app.db import engine, session_scope
from app.memory import store
from app.memory.schema import MemoryItem as Row


def _load_v1():
    with engine.begin() as c:
        rows = c.execute(text(
            "SELECT id, user_id, persona_id, category, content, created_at "
            "FROM memories WHERE content IS NOT NULL AND content <> '' ORDER BY id"
        )).fetchall()
    return rows


def _skip(value: str) -> bool:
    v = (value or "").strip()
    if not v:
        return True
    if v.startswith("她"):
        return True           # 人格事实，归 persona_facts
    return False


def run(apply: bool = False) -> dict:
    rows = _load_v1()
    plan, skipped, dup = [], 0, 0
    with session_scope() as s:
        for r in rows:
            _id, uid, pid, category, content, ctime = r
            value = content
            if pid is None:
                skipped += 1          # 没有归属人格的老数据不迁（v3 强制 persona_id 非空）
                continue
            if _skip(value):
                skipped += 1
                continue
            exists = (s.query(Row.id)
                      .filter(Row.persona_id == pid, Row.value == value)
                      .first())
            if exists:
                dup += 1
                continue
            plan.append(dict(user_id=uid or 9, persona_id=pid, category=category or "event",
                             value=value,
                             event_time=ctime or datetime.now(),
                             created_at=ctime or datetime.now()))
    out = {"v1_rows": len(rows), "skipped": skipped, "duplicated": dup,
           "to_write": len(plan), "applied": 0}
    if not apply or not plan:
        return out

    texts = [p["value"] for p in plan]
    vecs = store.embed(texts)
    with session_scope() as s:
        for p, v in zip(plan, vecs):
            row = Row(user_id=p["user_id"], persona_id=p["persona_id"],
                      kind="event", subject="user", slot="T1", slot_key="",
                      value=p["value"], source="rehydrate", status="active",
                      event_time=p["event_time"], created_at=p["created_at"])
            row.gist = p["value"][:120]
            row.source_text = p["value"]
            row.stability_days = 43.0
            row.vec = store._pack(v)
            s.add(row)
        s.flush()
        out["applied"] = len(plan)
    store.bump(None)
    return out


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="真正写入（默认只演练）")
    a = ap.parse_args()
    print(run(apply=a.apply))
