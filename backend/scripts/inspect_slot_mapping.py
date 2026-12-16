"""只读体检：把现有 persona_facts 逐条过一遍 v2 的分槽与分类，先看映射质量再决定是否搬。

跑法（backend/ 下）：
    python scripts/inspect_slot_mapping.py
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import create_engine, text  # noqa: E402

from app.config import get_settings  # noqa: E402
from app.memory import classify, normalize_slot  # noqa: E402


def main() -> int:
    s = get_settings()
    url = (
        f'mysql+pymysql://{s.db_user}:{s.db_password}'
        f'@{s.db_host}:{s.db_port}/{s.db_name}?charset=utf8mb4'
    )
    engine = create_engine(url, future=True)
    with engine.connect() as conn:
        rows = conn.execute(text(
            'SELECT id, persona_id, category, content, time_hint, source '
            'FROM persona_facts ORDER BY persona_id, id'
        )).all()

    print(f'共 {len(rows)} 条事实\n')
    print(f'{"id":>5} {"p":>3} {"slot":<20} {"kind":<10} 内容')
    print('-' * 88)
    stat: dict[str, int] = {}
    for rid, pid, cat, content, hint, src in rows:
        slot = normalize_slot(content or '') or '-'
        kind = classify(content or '')
        stat[slot] = stat.get(slot, 0) + 1
        print(f'{rid:>5} {pid:>3} {slot:<20} {kind:<10} {(content or "")[:40]}')
    print('-' * 88)
    print('槽位分布：', stat)
    free = stat.get('-', 0)
    print(f'定不出槽位的：{free} 条（会以 free: 条目入库，无法被覆盖，属预期）')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
