"""记忆表结构迁移：给已存在的 `memory_items` 补 v3 需要的列。

为什么不用 alembic：这个项目一直是「启动时 ensure + 手写 SQL」的风格，
再引一套迁移工具会让部署脚本变成两份真相。这里只做一件事——
把 `schema.MemoryItem` 里有、但数据库里还没有的列补上，可重复执行。
"""

from __future__ import annotations

import logging

from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine

logger = logging.getLogger(__name__)

TABLE = 'memory_items'

# 列名 -> (SQLite 类型, MySQL 类型, 默认值 SQL)
_COLUMNS: dict[str, tuple[str, str, str]] = {
    'layer': ("VARCHAR(4)", "VARCHAR(4)", "'L3'"),
    'gist': ("TEXT", "TEXT", "''"),
    'valence': ("FLOAT", "FLOAT", "0"),
    'arousal': ("FLOAT", "FLOAT", "0"),
    'dominance': ("FLOAT", "FLOAT", "0"),
    'entities': ("TEXT", "TEXT", "'[]'"),
    'source_text': ("TEXT", "MEDIUMTEXT", "''"),
    'stability_days': ("FLOAT", "FLOAT", "43"),
    'stage_at_encoding': ("VARCHAR(24)", "VARCHAR(24)", "''"),
    'vec': ("BLOB", "LONGBLOB", None),
    # v3.1：关系门控用（0 公开 / 1 日常 / 2 亲密 / 3 私密）
    'intimacy': ("INTEGER", "INT", "'0'"),
    # v3.1：主动召回用（作为「事件锚点」被主动提起过的时间）
    'anchor_fired_at': ("DATETIME", "DATETIME", None),
}

_NOT_NULL = ('layer', 'gist', 'valence', 'arousal', 'dominance',
             'entities', 'source_text', 'stability_days', 'stage_at_encoding',
             'intimacy')


def _existing_columns(engine: Engine) -> set[str]:
    insp = inspect(engine)
    if TABLE not in insp.get_table_names():
        return set()
    return {c['name'] for c in insp.get_columns(TABLE)}


def ensure_columns(engine: Engine) -> list[str]:
    """返回本次实际新增的列名（空列表 = 已经是最新结构）。"""
    have = _existing_columns(engine)
    if not have:
        # 表还不存在，交给 create_all 建；这里不报错
        return []

    dialect = engine.dialect.name
    added: list[str] = []
    with engine.begin() as conn:
        for name, (sqlite_type, mysql_type, default) in _COLUMNS.items():
            if name in have:
                continue
            col_type = sqlite_type if dialect == 'sqlite' else mysql_type
            parts = [f'ADD COLUMN {name} {col_type}']
            # MySQL 的 TEXT/BLOB 不允许 DEFAULT（1101），只能先加可空列再回填；
            # SQLite 没这个限制，直接带默认值一步到位。
            no_default = dialect != 'sqlite' and col_type in (
                'TEXT', 'MEDIUMTEXT', 'LONGTEXT', 'LONGBLOB', 'BLOB')
            if no_default:
                parts.append('NULL')
            elif name in _NOT_NULL and default is not None:
                parts.append(f'NOT NULL DEFAULT {default}')
            elif default is not None:
                parts.append(f'DEFAULT {default}')
            conn.execute(text(f'ALTER TABLE {TABLE} ' + ' '.join(parts)))
            added.append(name)
            logger.info('[memory] 新增列 %s', name)

        if added:
            try:
                conn.execute(text(
                    f'CREATE INDEX ix_memory_layer ON {TABLE} (persona_id, layer, status)'
                ))
            except Exception:  # 索引可能已存在，忽略
                pass

    # 老数据补默认：L3（这些是 v2 写进来的情节/状态，本来就没有分层）
    if added:
        with engine.begin() as conn:
            conn.execute(text(f"UPDATE {TABLE} SET layer='L3' WHERE layer IS NULL OR layer=''"))
            conn.execute(text(f"UPDATE {TABLE} SET entities='[]' WHERE entities IS NULL"))
            conn.execute(text(f"UPDATE {TABLE} SET gist='' WHERE gist IS NULL"))
            conn.execute(text(f"UPDATE {TABLE} SET source_text=value WHERE source_text IS NULL OR source_text=''"))
            conn.execute(text(f"UPDATE {TABLE} SET stability_days=43 WHERE stability_days IS NULL"))
            for col in ('valence', 'arousal', 'dominance'):
                conn.execute(text(f"UPDATE {TABLE} SET {col}=0 WHERE {col} IS NULL"))
            conn.execute(text(f"UPDATE {TABLE} SET stage_at_encoding='' WHERE stage_at_encoding IS NULL"))

    return added
