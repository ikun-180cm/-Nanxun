"""轻量结构迁移：给已存在的老库补新增列。

沿用项目既有风格（见 memory/migrate.py）：启动时 ensure、不引迁移框架、
可重复执行。新建库由 models.py 的 create_all 直接带上这些列，这里只补老库。

- users：安全问答两列
- messages：meta_json（对话溯源快照）
"""
from __future__ import annotations

import logging

from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine

logger = logging.getLogger(__name__)

#: 表名 -> {列名: (sqlite类型, 其它方言类型, 默认值SQL)}
_TABLE_COLUMNS: dict[str, dict[str, tuple[str, str, str]]] = {
    'users': {
        'security_question': ('VARCHAR(128)', 'VARCHAR(128)', "''"),
        'security_answer_hash': ('VARCHAR(255)', 'VARCHAR(255)', "''"),
        'gender': ('VARCHAR(16)', 'VARCHAR(16)', "'female'"),
    },
    'messages': {
        'meta_json': ('TEXT', 'TEXT', "''"),
    },
}


def ensure_columns(engine: Engine) -> list[str]:
    """返回本次实际新增的列（形如「users.x」），空列表 = 已是最新结构。"""
    insp = inspect(engine)
    tables = set(insp.get_table_names())
    added: list[str] = []
    for table, columns in _TABLE_COLUMNS.items():
        if table not in tables:
            continue
        existing = {c['name'] for c in insp.get_columns(table)}
        for name, (sqlite_type, mysql_type, default_sql) in columns.items():
            if name in existing:
                continue
            col_type = sqlite_type if engine.dialect.name == 'sqlite' else mysql_type
            ddl_default = '' if default_sql is None else f' DEFAULT {default_sql}'
            try:
                with engine.begin() as conn:
                    conn.execute(text(f'ALTER TABLE {table} ADD COLUMN {name} {col_type}{ddl_default}'))
                added.append(f'{table}.{name}')
            except Exception as exc:  # noqa: BLE001
                logger.warning('[db] %s 补列 %s 失败：%s', table, name, exc)
    return added
