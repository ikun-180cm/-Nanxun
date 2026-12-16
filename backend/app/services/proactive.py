"""主动消息调度（第 1 项：她会按你设的时间段和频率自己来找你）。

三条约束，缺一个就会变成骚扰或死寂：
  1. 只在你设的时间段里发（windows）
  2. 两次之间至少隔 min_gap_min 分钟
  3. 一天最多 max_per_day 条

另外还有一条不写在配置里的：
  她睡觉的时候不发。作息来自 clock.pace()（从她的画像里算出来的活跃时段），
  mode=asleep 时直接跳过——半夜被"她"叫醒比不发更像 bug。

线程模型：一个 daemon 线程，60 秒扫一次。不用 APScheduler——
只为一个低频任务引依赖不划算，而且 uvicorn 多进程时会重复调度。
"""
from __future__ import annotations

import asyncio
import random
import threading
from datetime import datetime, time as dtime, timedelta

from app.db import session_scope
from app.models import Persona, ProactiveConfig, ProactiveLog, User

_tick_lock = threading.Lock()
_thread: threading.Thread | None = None
_stop = threading.Event()

#: 扫描间隔（秒）。60 秒足够准，也不会把 CPU 占住。
TICK_SECONDS = 60


def _parse_hm(text: str) -> dtime | None:
    try:
        h, m = (text or '').strip().split(':')[:2]
        return dtime(int(h), int(m))
    except Exception:  # noqa: BLE001
        return None


def _in_windows(cfg: ProactiveConfig, now: datetime) -> bool:
    windows = cfg.windows or []
    if not windows:
        return True
    cur = now.time()
    for w in windows:
        start, end = _parse_hm(w.get('start', '')), _parse_hm(w.get('end', ''))
        if not start or not end:
            continue
        if start <= end:
            if start <= cur <= end:
                return True
        elif cur >= start or cur <= end:   # 跨零点，比如 22:00-01:00
            return True
    return False


def _sent_today(user_id: int, persona_id: int) -> int:
    start = datetime.combine(datetime.now().date(), dtime.min)
    with session_scope() as db:
        return (db.query(ProactiveLog)
                .filter(ProactiveLog.user_id == user_id,
                        ProactiveLog.persona_id == persona_id,
                        ProactiveLog.created_at >= start)
                .count())


def _due(cfg: ProactiveConfig, now: datetime) -> tuple[bool, str]:
    """这一刻该不该发，以及为什么。"""
    if not cfg.enabled:
        return False, 'off'
    if not _in_windows(cfg, now):
        return False, 'out_of_window'
    if cfg.last_sent_at:
        gap = (now - cfg.last_sent_at).total_seconds() / 60
        if gap < float(cfg.min_gap_min or 0):
            return False, f'gap_{int(gap)}m'
    if _sent_today(cfg.user_id, cfg.persona_id) >= int(cfg.max_per_day or 0):
        return False, 'daily_cap'
    # 在场状态闸门：他在忙 / 在睡 / 在午休 / 已经下线时，这条不发。
    # 放在时段与上限都通过之后，是为了「为什么不发」的理由更好读。
    try:
        from app.services import presence as presence_svc
        ok, why, _soft = presence_svc.proactive_gate(cfg.user_id, now)
        if not ok:
            return False, f'presence_{why}'
    except Exception:  # noqa: BLE001
        pass
    return True, 'window'


def _asleep(persona_style: dict | None) -> bool:
    try:
        from app.services import clock as clock_svc

        return clock_svc.pace(persona_style).get('mode') == 'asleep'
    except Exception:  # noqa: BLE001
        return False


async def run_once(force: bool = False, persona_id: int | None = None) -> list[dict]:
    """扫一遍所有配置，该发就发。返回本次动作列表（给 /api/proactive/tick 用）。"""
    from app.services import chat as chat_svc

    now = datetime.now()
    actions: list[dict] = []
    with session_scope() as db:
        q = db.query(ProactiveConfig).filter(ProactiveConfig.enabled == 1)
        if persona_id:
            q = q.filter(ProactiveConfig.persona_id == persona_id)
        configs = [(c.id, c.user_id, c.persona_id, c.min_gap_min, c.max_per_day,
                    c.last_sent_at, c.windows, c.enabled) for c in q.all()]

    for cid, user_id, pid, _gap, _cap, last, _windows, _en in configs:
        with session_scope() as db:
            cfg = db.get(ProactiveConfig, cid)
            if cfg is None:
                continue
            if not force:
                ok, reason = _due(cfg, now)
                if not ok:
                    actions.append({'persona_id': pid, 'sent': False, 'reason': reason})
                    continue
            persona = db.get(Persona, pid)
            if not persona or persona.user_id != user_id or persona.is_active != 1:
                actions.append({'persona_id': pid, 'sent': False, 'reason': 'not_active'})
                continue
            style = persona.speaking_style and None or None  # 保留位：作息从 profile 取
            if not force and _asleep(style):
                actions.append({'persona_id': pid, 'sent': False, 'reason': 'asleep'})
                continue

        # 先试「事件锚点」（规格 §7：主动召回只走事件锚点）；
        # 拿不到锚点才回落到随机寒暄。
        anchor = None
        try:
            from app.services import anchors as anchor_svc

            anchor = anchor_svc.pick(pid, now)
        except Exception:  # noqa: BLE001 - 锚点不可用不影响主动消息
            anchor = None
        if anchor:
            hint = anchor_svc.hint_of(anchor)
        else:
            hint = random.choice(chat_svc.PROACTIVE_HINTS)
        out = await chat_svc.proactive_say(user_id, pid, hint=hint)
        if not out.get('ok'):
            actions.append({'persona_id': pid, 'sent': False,
                            'reason': 'generate_failed', 'error': out.get('error')})
            continue
        # 主动发来的若是一条语音，先在后台合成好：用户点开就是即时播放
        if (out.get('kind') or 'text') == 'voice' and out.get('message_id'):
            try:
                from app.api.chat import warm_voice
                warm_voice(int(out['message_id']), user_id)
            except Exception:  # noqa: BLE001 - 预合成失败不影响这条消息本身
                pass
        if anchor:
            try:
                from app.services import anchors as anchor_svc

                anchor_svc.mark_fired(anchor['id'])
            except Exception as exc:  # noqa: BLE001
                print(f'[proactive] 记录锚点失败：{exc}')
        with session_scope() as db:
            cfg = db.get(ProactiveConfig, cid)
            if cfg:
                cfg.last_sent_at = datetime.now()
            db.add(ProactiveLog(user_id=user_id, persona_id=pid,
                                conversation_id=out.get('conversation_id'),
                                message_id=out.get('message_id'),
                                kind=out.get('kind') or 'text',
                                text=out.get('text') or '',
                                reason=('anchor' if anchor else ('manual' if force else 'window'))))
        actions.append({'persona_id': pid, 'sent': True, 'text': out.get('text'),
                        'kind': out.get('kind') or 'text',
                        'conversation_id': out.get('conversation_id')})
    return actions


def _loop() -> None:
    while not _stop.is_set():
        try:
            if not _tick_lock.locked():
                with _tick_lock:
                    asyncio.run(run_once())
        except Exception as exc:  # noqa: BLE001  调度器挂了不能拖垮服务
            print(f'[proactive] tick 失败：{exc}')
        _stop.wait(TICK_SECONDS)


def start() -> None:
    global _thread
    if _thread and _thread.is_alive():
        return
    _stop.clear()
    _thread = threading.Thread(target=_loop, name='proactive-scheduler', daemon=True)
    _thread.start()
    print('[proactive] 调度线程已启动（60s 一跳）')


def stop() -> None:
    _stop.set()


def status() -> dict:
    with session_scope() as db:
        cfgs = db.query(ProactiveConfig).all()
        items = []
        for c in cfgs:
            items.append({
                'persona_id': c.persona_id,
                'enabled': bool(c.enabled),
                'windows': c.windows or [],
                'min_gap_min': c.min_gap_min,
                'max_per_day': c.max_per_day,
                'channels': c.channels or {'text': True, 'voice': False},
                'last_sent_at': c.last_sent_at.isoformat(sep=' ', timespec='minutes')
                if c.last_sent_at else '',
                'sent_today': _sent_today(c.user_id, c.persona_id),
            })
    return {
        'running': bool(_thread and _thread.is_alive()),
        'tick_seconds': TICK_SECONDS,
        'items': items,
    }
