"""系统存活状态与「开机补跑」。

为什么需要它：用户的机器不是服务器，晚上关机、白天断断续续开着。
cron 定时任务在这种场景下几乎永远不会触发 —— 到点那台机器根本不在。
所以离线的整理工作不能靠「时钟」，只能靠「这次开机离上次活着过了多久」。

约定：
- `last_alive_at` 写在独立的 `system_state` 表里，**不挂在记忆条目上**。
  挂条目上会被 fuse 吞掉，抽取失败也会丢。
- 多个写入点取最大值：启动、干净关闭、每次对话懒更新（5 分钟节流）。
  只依赖「干净关闭」是不够的 —— 断电就没有了。
- 间隔决定补跑档位，见 `pick_mode()`。间隔过长时降级，避免开一次机跑几十分钟。
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timedelta

from sqlalchemy import text

from app.db import engine

logger = logging.getLogger(__name__)

TABLE = 'system_state'
KEY_ALIVE = 'last_alive_at'
KEY_CONSOLIDATE = 'last_consolidate_at'

_created = False
_last_touch = 0.0          # 进程内节流用，避免每轮都写库
TOUCH_INTERVAL = 300.0     # 5 分钟


def ensure_table() -> None:
    global _created
    if _created:
        return
    ddl = (
        f'CREATE TABLE IF NOT EXISTS {TABLE} ('
        ' k VARCHAR(64) NOT NULL PRIMARY KEY,'
        ' v TEXT NULL,'
        ' updated_at DATETIME NULL)'
    )
    try:
        with engine.begin() as conn:
            conn.execute(text(ddl))
        _created = True
    except Exception as exc:  # noqa: BLE001 —— 建表失败不该拦住启动
        logger.warning('[system] 建 system_state 失败（忽略）：%s', exc)


def _put(key: str, value: str) -> None:
    ensure_table()
    now = datetime.now()
    try:
        with engine.begin() as conn:
            row = conn.execute(
                text(f'SELECT k FROM {TABLE} WHERE k = :k'), {'k': key}).first()
            if row:
                conn.execute(
                    text(f'UPDATE {TABLE} SET v = :v, updated_at = :t WHERE k = :k'),
                    {'v': value, 't': now, 'k': key})
            else:
                conn.execute(
                    text(f'INSERT INTO {TABLE} (k, v, updated_at) VALUES (:k, :v, :t)'),
                    {'k': key, 'v': value, 't': now})
    except Exception as exc:  # noqa: BLE001
        logger.warning('[system] 写 %s 失败（忽略）：%s', key, exc)


def _get(key: str) -> str:
    ensure_table()
    try:
        with engine.begin() as conn:
            row = conn.execute(
                text(f'SELECT v FROM {TABLE} WHERE k = :k'), {'k': key}).first()
        return (row[0] or '') if row else ''
    except Exception:  # noqa: BLE001
        return ''


def touch_alive(force: bool = False) -> None:
    """记一笔「这台机器现在活着」。5 分钟内重复调用直接跳过。"""
    global _last_touch
    now = time.time()
    if not force and now - _last_touch < TOUCH_INTERVAL:
        return
    _last_touch = now
    _put(KEY_ALIVE, datetime.now().isoformat(timespec='seconds'))


def last_alive() -> datetime | None:
    raw = _get(KEY_ALIVE)
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw)
    except ValueError:
        return None


def gap_hours() -> float | None:
    at = last_alive()
    if at is None:
        return None
    return max(0.0, (datetime.now() - at).total_seconds() / 3600.0)


def pick_mode(hours: float | None) -> str:
    """按离开时长决定补跑档位。

    阈值不是拍脑袋：记忆的衰减在半衰期尺度上变化很慢，
    6 小时以内的差别小于噪声；超过一周就值得把 L2 主题重新聚一遍。
    超过 30 天降级成 light —— 冷启动直接跑 full 会卡住几分钟，
    用户看到的就是「点了没反应」。
    """
    if hours is None:
        return 'light'      # 第一次运行：做一次轻量归档，别一上来就跑满
    if hours < 6:
        return 'none'
    if hours < 24:
        return 'light'
    if hours <= 24 * 7:
        return 'normal'
    if hours <= 24 * 30:
        return 'full'
    return 'light'


def run_consolidate(mode: str, budget_seconds: float = 180.0) -> dict:
    """对当前活跃人格逐个补跑。任何异常都吞掉——启动环节不能因为整理失败而起不来。"""
    if mode == 'none':
        return {'mode': mode, 'skipped': True}
    from app.db import session_scope
    from app.models import Persona
    from app.services import memory_v3

    started = time.time()
    out = {'mode': mode, 'personas': 0, 'archived': 0, 't3_downgraded': 0, 'errors': 0}
    try:
        with session_scope() as db:
            rows = (db.query(Persona.id, Persona.user_id)
                    .filter(Persona.is_active.is_(True)).limit(6).all())
    except Exception as exc:  # noqa: BLE001
        logger.warning('[system] 取人格失败：%s', exc)
        return {**out, 'error': str(exc)[:100]}

    for pid, uid in rows:
        left = budget_seconds - (time.time() - started)
        if left <= 5:
            break
        try:
            st = memory_v3.consolidate(uid, pid, mode=mode, budget_seconds=min(90.0, left))
            out['personas'] += 1
            out['archived'] += int(st.get('archived') or 0)
            out['t3_downgraded'] += int(st.get('t3_downgraded') or 0)
        except Exception as exc:  # noqa: BLE001
            out['errors'] += 1
            logger.warning('[system] 人格 %s 固化失败：%s', pid, exc)
    if out['errors'] == 0:
        _put(KEY_CONSOLIDATE, datetime.now().isoformat(timespec='seconds'))
    else:
        logger.warning('[system] 本轮固化有 %s 个失败，不推进水位', out['errors'])
    return out


def start_guard() -> None:
    """启动时调用：记存活时间，并按离开时长在后台补跑一次。"""
    prev_gap = gap_hours()
    touch_alive(force=True)
    mode = pick_mode(prev_gap)
    logger.info('[system] 上次在线距今 %.1f 小时，补跑档位 %s',
                prev_gap if prev_gap is not None else -1.0, mode)
    print(f'[startup] 距上次在线 {prev_gap if prev_gap is not None else -1:.1f} 小时 → 补跑 {mode}',
          flush=True)
    if mode == 'none':
        return

    def _run() -> None:
        time.sleep(60)      # 先让服务把模型和其它启动任务拉完
        try:
            out = run_consolidate(mode)
            print(f'[startup] 补跑完成：{out}', flush=True)
        except Exception as exc:  # noqa: BLE001
            logger.warning('[system] 补跑失败：%s', exc)

    threading.Thread(target=_run, name='mem-catchup', daemon=True).start()


def touch_on_exit() -> None:
    try:
        touch_alive(force=True)
    except Exception:  # noqa: BLE001
        pass
