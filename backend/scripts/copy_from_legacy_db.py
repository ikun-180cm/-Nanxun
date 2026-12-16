"""把旧库 emotion_companion 的数据按列名搬到 replica_v2（一次性修复脚本）。

背景：上一版用 INSERT ... SELECT * 直接搬，遇到列类型漂移（persona_facts.protected
从 varchar 变成 int）中途报错；而 TRUNCATE 是 DDL 会隐式提交，所以数据被清空但没搬回来。
本脚本按列名取交集、逐值做类型转换、逐表提交，任何一表失败不影响前面已经搬成功的表。
"""
from __future__ import annotations

import sys

import pymysql

SRC = 'emotion_companion'
DST = 'replica_v2'

ORDER = [
    'users', 'personas', 'persona_profiles', 'persona_facts',
    'conversations', 'messages', 'memories', 'memory_items',
    'memory_write_log', 'relationship_state', 'import_jobs', 'import_messages',
    'emotion_logs', 'voice_configs', 'voice_event_logs', 'style_examples',
]

INT_TYPES = {'tinyint', 'smallint', 'mediumint', 'int', 'bigint'}
FLOAT_TYPES = {'float', 'double', 'decimal'}
TIME_TYPES = {'datetime', 'timestamp', 'date', 'time'}


def coerce(value, dtype):
    if value is None:
        return None
    if dtype in INT_TYPES:
        if isinstance(value, int):
            return value
        if isinstance(value, float):
            return int(value)
        text = str(value).strip().lower()
        if text in ('', 'none', 'null'):
            return None
        if text in ('0', 'false', 'no', 'n'):
            return 0
        if text in ('1', 'true', 'yes', 'y'):
            return 1
        try:
            return int(float(text))
        except ValueError:
            return 1
    if dtype in FLOAT_TYPES:
        try:
            return float(value)
        except (TypeError, ValueError):
            return None
    if dtype in TIME_TYPES:
        if isinstance(value, str) and not value.strip():
            return None
        return value
    return value


def columns(cur, schema, table):
    cur.execute(
        'SELECT COLUMN_NAME AS n, DATA_TYPE AS t FROM information_schema.columns '
        'WHERE table_schema=%s AND table_name=%s ORDER BY ORDINAL_POSITION',
        (schema, table),
    )
    return [(row['n'].strip(), row['t']) for row in cur.fetchall()]


def tables(cur, schema):
    cur.execute('SHOW TABLES FROM `%s`' % schema)
    key = 'Tables_in_%s' % schema
    return [row[key] for row in cur.fetchall()]


def main() -> int:
    conn = pymysql.connect(
        host='127.0.0.1', port=3306, user='app', password='app2027db',
        charset='utf8mb4', autocommit=True, cursorclass=pymysql.cursors.DictCursor,
    )
    cur = conn.cursor()
    src_tables = set(tables(cur, SRC))
    order = [t for t in ORDER if t in src_tables]
    order += [t for t in sorted(src_tables - set(order))]

    report = []
    for table in order:
        src_cols = dict(columns(cur, SRC, table))
        dst_cols = dict(columns(cur, DST, table))
        common = [name for name, _ in columns(cur, SRC, table) if name in dst_cols]
        if not common:
            report.append((table, 'skip', 0, 'no common columns'))
            continue

        select_cols = ','.join('`%s`' % c for c in common)
        cur.execute('SELECT %s FROM `%s`.`%s`' % (select_cols, SRC, table))
        rows = cur.fetchall()
        if not rows:
            report.append((table, 'ok', 0, ''))
            continue

        placeholders = ','.join(['%s'] * len(common))
        sql = 'INSERT INTO `%s`.`%s` (%s) VALUES (%s)' % (
            DST, table, ','.join('`%s`' % c for c in common), placeholders,
        )
        payload = [
            tuple(coerce(row[c], dst_cols[c]) for c in common)
            for row in rows
        ]
        try:
            cur.executemany(sql, payload)
            report.append((table, 'ok', len(rows), ''))
        except Exception as exc:  # noqa: BLE001
            report.append((table, 'FAIL', 0, '%s: %s' % (type(exc).__name__, exc)))
            print('!! %s 失败：%s' % (table, exc), file=sys.stderr)
            print('   SQL: %s' % sql, file=sys.stderr)

    print('表名                     结果   行数  备注')
    for table, status, count, note in report:
        print('%-24s %-6s %5d  %s' % (table, status, count, note))

    print('\n--- replica_v2 现状 ---')
    for table in order:
        cur.execute('SELECT COUNT(*) AS n FROM `%s`.`%s`' % (DST, table))
        print('  %-22s %5d' % (table, cur.fetchone()['n']))

    conn.close()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
