"""把记忆 v2 的表建到目标库，并把旧表数据搬过去（默认只 dry-run）。

用法（在 backend/ 下）：
    python scripts/migrate_memory_v2.py                  # 只打印 DDL 与两边数量，不改库
    python scripts/migrate_memory_v2.py --apply           # 真建表 + 搬数据（幂等）
    python scripts/migrate_memory_v2.py --apply --limit 20  # 小样本试搬

迁移原则（答辩时会被问到，先说清）：
1. **不动旧表**：只读 `persona_facts` / `memories` / `messages`，v2 表是新增的；
   旧表留着当对照，回滚就是把新表 DROP 掉，不需要恢复备份。
2. **能映射的映射，映射不了的不猜**：
   - `persona_facts` 有 content/slot 语义 → 按 text 重新定槽位；槽位定不出来就落 `free:` 条目
   - `persona_facts.time_hint`（今年/近期/未标注）→ 只保留原文进 evidence，不伪造 event_time
   - `messages` 里的对话**不**回灌成事件：事件要「发生了什么」，消息只是「说了什么」，
     硬回灌会把每条闲聊都变成记忆，等于噪声。这一步留到后续版本用 LLM 抽事件。
3. 事件型的 `event_time` 一律留空（NULL），等抽取层补；不拿 ingest_at 冒充 event_time。
"""

from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import create_engine, inspect, text  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402
from sqlalchemy.schema import CreateTable  # noqa: E402

from app.memory import (  # noqa: E402
    Candidate,
    KIND_STATE,
    MemoryBase,
    MemoryItem,
    normalize_slot,
    write_candidate,
)

V2_TABLES = ('memory_items', 'relationship_state', 'memory_write_log')


def db_url() -> str:
    """优先用环境变量，其次读 .env 里的同一套配置，避免把密码写进脚本。"""
    env = os.environ.get('MEMORY_V2_DB_URL')
    if env:
        return env
    from app.config import get_settings  # 延迟 import：dry-run 也不必读全部配置

    s = get_settings()
    user = os.environ.get('DB_USER') or getattr(s, 'db_user', '')
    pwd = os.environ.get('DB_PASSWORD') or getattr(s, 'db_password', '')
    host = os.environ.get('DB_HOST') or getattr(s, 'db_host', '127.0.0.1')
    port = os.environ.get('DB_PORT') or getattr(s, 'db_port', 3306)
    name = os.environ.get('DB_NAME') or getattr(s, 'db_name', 'emotion_companion')
    return f'mysql+pymysql://{user}:{pwd}@{host}:{port}/{name}?charset=utf8mb4'


def ddl(engine) -> list[str]:
    out = []
    for table in MemoryBase.metadata.sorted_tables:
        out.append(str(CreateTable(table).compile(engine)).strip() + ';')
    return out


def old_counts(session: Session) -> dict:
    """旧表的数量，用来判断「该搬多少」。表不存在就返回 0，不让脚本挂掉。"""
    result = {}
    for name in ('persona_facts', 'memories', 'messages', 'personas'):
        try:
            result[name] = session.execute(text(f'SELECT COUNT(*) FROM {name}')).scalar()
        except Exception as exc:  # noqa: BLE001 - 老库可能缺表
            result[name] = f'缺表/不可读：{type(exc).__name__}'
    return result


def backfill_facts(session: Session, *, limit: int = 0) -> dict:
    """把 persona_facts 搬进 memory_items。

    只搬「她的」事实（persona 维度的就是她的）；用户手动写的 source='manual' 保留来源。
    冲突一律按 v2 规则裁决，不强行让新数据赢。
    """
    rows = session.execute(text(
        'SELECT id, persona_id, category, content, protected, source, confidence, time_hint '
        'FROM persona_facts ORDER BY id'
        + (f' LIMIT {limit}' if limit else '')
    )).mappings().all()
    moved, skipped, actions = 0, 0, {}
    persona_user = _persona_owner_map(session)
    for row in rows:
        content = (row['content'] or '').strip()
        if not content:
            skipped += 1
            continue
        user_id = persona_user.get(row['persona_id'])
        if not user_id:
            skipped += 1
            continue
        cand = Candidate(
            value=content,
            kind=KIND_STATE,
            slot=normalize_slot(content),
            source='manual' if (row['source'] or '') == 'manual' else 'distill',
            evidence=(row['time_hint'] or ''),
            confidence=float(row['confidence'] or 1.0),
            importance=2.0 if row['protected'] else 1.0,
        )
        res = write_candidate(session, row['persona_id'], user_id, cand)
        actions[res.action] = actions.get(res.action, 0) + 1
        moved += 1
    return {'read': len(rows), 'written': moved, 'skipped': skipped, 'actions': actions}


def _persona_owner_map(session: Session) -> dict[int, int]:
    try:
        rows = session.execute(text('SELECT id, user_id FROM personas')).all()
    except Exception:  # noqa: BLE001
        return {}
    return {int(r[0]): int(r[1]) for r in rows if r[0] is not None}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument('--apply', action='store_true', help='真建表并搬数据（默认只 dry-run）')
    ap.add_argument('--limit', type=int, default=0, help='只搬前 N 条事实，用于试跑')
    ap.add_argument('--url', default='', help='覆盖数据库连接串')
    args = ap.parse_args()

    url = args.url or db_url()
    engine = create_engine(url, future=True, pool_pre_ping=True)
    print(f'[db] {url.split("@")[-1]}')
    print(f'[db] 已有 v2 表：{inspect(engine).get_table_names() and [t for t in V2_TABLES if t in inspect(engine).get_table_names()]}')

    print('\n=== DDL ===')
    for stmt in ddl(engine):
        print(stmt)
        print()

    with Session(engine) as session:
        print('=== 旧表数量 ===')
        for k, v in old_counts(session).items():
            print(f'  {k}: {v}')

    if not args.apply:
        print('\n[DRY-RUN] 没有改库。加 --apply 才会建表并搬数据。')
        return 0

    MemoryBase.metadata.create_all(engine)
    print('\n[apply] v2 表已创建')

    with Session(engine) as session:
        if args.limit or True:
            # 重复执行不会翻倍：同槽位同值走 NOOP
            stats = backfill_facts(session, limit=args.limit)
            session.commit()
        print('[apply] persona_facts 迁移：', stats)
        total = session.execute(text('SELECT COUNT(*) FROM memory_items')).scalar()
        by_kind = session.execute(text(
            'SELECT kind, status, COUNT(*) FROM memory_items GROUP BY kind, status'
        )).all()
        print(f'[apply] memory_items 共 {total} 条')
        for kind, status, cnt in by_kind:
            print(f'   {kind:10s} {status:8s} {cnt}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
