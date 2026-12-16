"""L1 滚动摘要：把超出窗口的旧对话压成 ≤300 字，挂在历史前面。"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime

from sqlalchemy import text as sql_text

from app.db import engine, session_scope
from app.memory import pipeline as P
from app.models import Message

logger = logging.getLogger(__name__)

# 注意：MySQL 不允许 TEXT 列带 DEFAULT（1101），所以 summary 只写 NOT NULL，
# 空值由代码保证；SQLite 同样接受这个写法。
_TABLE = """
CREATE TABLE IF NOT EXISTS conversation_summary (
    conversation_id INTEGER PRIMARY KEY,
    upto_id         INTEGER NOT NULL,
    summary         TEXT NOT NULL,
    updated_at      DATETIME NULL
)
"""

_SUMMARIZE_PROMPT = """把下面这段早先的对话压成一段第三人称摘要，不超过 %d 字。
保留：谁（用户/她）、什么时候、发生了什么、情绪与偏好这类以后还用得上的信息。
丢掉：寒暄、重复、语气词。不要评论，不要分点，只输出摘要正文。"""


def ensure_table() -> None:
    with engine.begin() as conn:
        conn.execute(sql_text(_TABLE))


def get(conversation_id: int) -> tuple:
    ensure_table()
    with engine.begin() as conn:
        row = conn.execute(
            sql_text("SELECT summary, upto_id FROM conversation_summary WHERE conversation_id = :c"),
            {"c": int(conversation_id)},
        ).first()
    if not row:
        return '', 0
    return (row[0] or ''), int(row[1] or 0)


def _summarize(text: str) -> str:
    from app.services.llm import get_llm

    prompt = _SUMMARIZE_PROMPT % P.CONTEXT_SUMMARY_CHARS
    try:
        llm = get_llm()
        out = asyncio.run(llm.chat(
            [{"role": "system", "content": prompt},
             {"role": "user", "content": text}],
            temperature=0.2, max_tokens=500, reasoning_effort="none",
        ))
    except Exception as exc:
        logger.warning("[l1] 摘要失败，退回截断：%s", exc)
        return text[:P.CONTEXT_SUMMARY_CHARS]
    return (out or "").strip()[:P.CONTEXT_SUMMARY_CHARS]


def maybe_compress(conversation_id: int, keep: int = 30) -> dict:
    ensure_table()
    old_summary, upto_id = get(conversation_id)
    with session_scope() as db:
        latest = db.query(Message.id).filter(
            Message.conversation_id == conversation_id
        ).order_by(Message.id.desc()).limit(keep).all()
        boundary = min([r[0] for r in latest], default=0)
        if not boundary:
            return {"ok": True, "skipped": "no-msg"}
        rows = (db.query(Message)
                .filter(Message.conversation_id == conversation_id,
                        Message.id > upto_id,
                        Message.id < boundary)
                .order_by(Message.id.asc())
                .limit(120)
                .all())
        if not rows:
            return {"ok": True, "skipped": "nothing-new", "upto_id": upto_id}
        lines = []
        for r in rows:
            who = "用户" if r.role == "user" else "本人"
            # 语音消息正文在 transcript 里，content 是空的；否则摘要会把整段语音对话跳过
            body = (r.transcript or r.content or "").strip()
            if not body:
                continue
            stamp = r.created_at.strftime("%m-%d %H:%M") if getattr(r, "created_at", None) else ""
            lines.append("%s%s：%s" % (who, ("(" + stamp + ")") if stamp else "", body))
        pending = "\n".join(lines)
        new_upto = max(r.id for r in rows)
    # 注意：这里不能借 P.compress_context——它是"窗口压缩"语义，
    # 会把 turns[:-15] 之外的部分丢掉再摘要，只传一两段时喂给模型的是空串，
    # 模型对空输入会编出一段像模像样的摘要（实测踩过：凭空出现"上周三晚上"）。
    # 滚动摘要要的是"把旧摘要和新片段一起重写"，所以直接调 _summarize。
    body = ((old_summary + "\n") if old_summary else "") + pending
    if not body.strip():
        return {"ok": True, "skipped": "empty-body"}
    summary = _summarize(body)[:P.CONTEXT_SUMMARY_CHARS]
    if not summary:
        return {"ok": False, "reason": "empty"}
    # MySQL 用 ON DUPLICATE KEY，SQLite 用 INSERT OR REPLACE —— 桌面版要跑 SQLite，
    # 这里按方言分支，别让一句 SQL 把迁移卡住。
    params = {"c": int(conversation_id), "u": int(new_upto), "s": summary, "t": datetime.now()}
    if engine.dialect.name == "sqlite":
        sql = ("INSERT OR REPLACE INTO conversation_summary "
               "(conversation_id, upto_id, summary, updated_at) VALUES (:c, :u, :s, :t)")
    else:
        sql = ("INSERT INTO conversation_summary (conversation_id, upto_id, summary, updated_at) "
               "VALUES (:c, :u, :s, :t) "
               "ON DUPLICATE KEY UPDATE upto_id = VALUES(upto_id), "
               "summary = VALUES(summary), updated_at = VALUES(updated_at)")
    with engine.begin() as conn:
        conn.execute(sql_text(sql), params)
    logger.info("[l1] 会话 %s 摘要更新到 id=%s（%d 字）", conversation_id, new_upto, len(summary))
    return {"ok": True, "upto_id": new_upto, "chars": len(summary)}


def compress_async(conversation_id: int) -> None:
    import threading

    def _run():
        try:
            maybe_compress(conversation_id)
        except Exception as exc:
            logger.warning("[l1] 后台压缩失败：%s", exc)

    threading.Thread(target=_run, daemon=True).start()
