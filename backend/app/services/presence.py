"""在线状态机：她怎么理解「他现在在不在、在干什么」。

四态（`nap_maybe` 是 busy 的修饰位，不单独成态）：

- ``awake``  最近 ``ACTIVITY_WINDOW_MIN`` 分钟内有用户活动
- ``busy``   工作日 10–60 分钟 / 休息日 10–120 分钟无活动；午睡窗内静默达标记 ``nap_maybe``
- ``away``   超过 busy 上限，或白天关闭系统
- ``asleep`` 夜间先验内静默达标，或夜间关闭系统

判定优先级：**显式声明 > 系统开关 > 静默时长 + 时段 > 时段先验**。

一条硬规矩：推断只能在提示词里写成「可能/大概」，不许陈述成事实——
用户可能在挂机、在开会、在午睡，她都不该把猜测说成「你睡着了」。
"""

from __future__ import annotations

import json
import logging
import re
import threading
from dataclasses import dataclass, asdict
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any

logger = logging.getLogger('presence')

PROJ_DIR = Path(__file__).resolve().parents[2]
STORE = PROJ_DIR / 'runtime' / 'presence.json'
DEFAULT_USER = 34

#: 最近一次「用户活动」多久以内算 awake
ACTIVITY_WINDOW_MIN = 10
#: busy 的上限（分钟），超过就认为离开了
BUSY_MAX = {'work': 60, 'rest': 120}
#: 午睡窗
NAP_WINDOW = {'work': (time(12, 0), time(14, 0)), 'rest': (time(13, 0), time(16, 0))}
NAP_MIN, NAP_MAX = 25, {'work': 90, 'rest': 140}
#: 夜间先验
NIGHT_START = {'work': time(23, 30), 'rest': time(1, 0)}
NIGHT_END = {'work': time(6, 30), 'rest': time(9, 30)}
NIGHT_SILENCE_MIN = {'work': 25, 'rest': 30}
#: 重启叙事：间隔多久算「睡了一觉」而不是「刚离开」
LONG_AWAY_MIN = 240

_LOCK = threading.RLock()

# 显式声明：用户自己说出来，优先级最高，带过期时间（分钟）
_EXPLICIT_RULES: list[tuple[re.Pattern[str], str, int]] = [
    (re.compile(r'(我去睡|我睡了|睡觉去|去睡了|晚安|要睡了|先睡了)'), 'sleep', 600),
    (re.compile(r'(躺一会|躺会儿|眯一会|眯一下|午睡|补个觉|歇一会)'), 'nap', 90),
    (re.compile(r'(在开会|开会|忙|赶工|写东西|赶ddl|加班|晚点聊|回头聊)'), 'busy', 120),
    (re.compile(r'(出门|出去了|在路上|买菜|取快递|下楼|上街)'), 'away', 90),
]


@dataclass
class Presence:
    state: str              # awake | busy | away | asleep
    nap_maybe: bool
    sleep_kind: str         # '' | 'night' | 'nap'
    idle_min: float
    online: bool
    source: str             # explicit | activity | launch | shutdown | inferred
    since: str
    reason: str

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


# ---------------------------------------------------------------- 存储

def _read_all() -> dict[str, Any]:
    if not STORE.is_file():
        return {}
    try:
        return json.loads(STORE.read_text(encoding='utf-8')) or {}
    except Exception:  # noqa: BLE001
        logger.warning('presence.json 读不出来，按空处理')
        return {}


def _write_all(data: dict[str, Any]) -> None:
    try:
        STORE.parent.mkdir(parents=True, exist_ok=True)
        tmp = STORE.with_suffix('.json.tmp')
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
        tmp.replace(STORE)
    except Exception as exc:  # noqa: BLE001
        logger.warning('presence 写盘失败：%s', exc)


def _rec(user_id: int | None = None) -> dict[str, Any]:
    return _read_all().get(str(user_id or DEFAULT_USER), {}) or {}


def _patch(user_id: int | None = None, **kw: Any) -> dict[str, Any]:
    key = str(user_id or DEFAULT_USER)
    with _LOCK:
        all_rec = _read_all()
        cur = dict(all_rec.get(key) or {})
        cur.update(kw)
        all_rec[key] = cur
        _write_all(all_rec)
        return cur


# ---------------------------------------------------------------- 时间工具

def _dt(value: Any) -> datetime | None:
    if not value:
        return None
    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(str(value))
    except Exception:  # noqa: BLE001
        return None


def _mins(now: datetime, then: datetime | None) -> float:
    if not then:
        return 1e9
    return max(0.0, (now - then).total_seconds() / 60.0)


def _in_night(now: datetime, kind: str) -> bool:
    start, end = NIGHT_START[kind], NIGHT_END[kind]
    t = now.time()
    if start <= end:
        return start <= t <= end
    return t >= start or t <= end


def _in_nap_window(now: datetime, kind: str) -> bool:
    a, b = NAP_WINDOW[kind]
    return a <= now.time() <= b


def is_rest_day(day: date | None = None) -> bool:
    """休息日 = 周末或法定节假日（含调休）。库不可用时退回只看周末。"""
    day = day or date.today()
    try:
        from chinese_calendar import is_workday  # type: ignore

        return not bool(is_workday(day))
    except Exception:  # noqa: BLE001
        return day.weekday() >= 5


def _kind(now: datetime) -> str:
    return 'rest' if is_rest_day(now.date()) else 'work'


# ---------------------------------------------------------------- 写事件

def mark_activity(user_id: int | None = None, when: datetime | None = None) -> None:
    """用户有任何互动（发消息 / 接电话 / 提交蒸馏 / 点继续）都要调一下。"""
    now = when or datetime.now()
    _patch(user_id, last_activity_at=now.isoformat(timespec='seconds'),
           explicit=None, source='activity')


def mark_launch(user_id: int | None = None, when: datetime | None = None) -> None:
    """系统启动。只证明「在线」，不证明「醒着」。"""
    now = when or datetime.now()
    rec = _rec(user_id)
    prev_shutdown = _dt(rec.get('last_shutdown_at'))
    boot_note = ''
    if prev_shutdown:
        gap = _mins(now, prev_shutdown)
        if gap >= LONG_AWAY_MIN:
            boot_note = f'离开了 {gap / 60:.1f} 小时'
        else:
            boot_note = f'离开了 {int(gap)} 分钟'
    _patch(user_id, last_launch_at=now.isoformat(timespec='seconds'),
           last_activity_at=now.isoformat(timespec='seconds'),
           boot_note=boot_note, source='launch', explicit=None)


def mark_shutdown(user_id: int | None = None, when: datetime | None = None) -> None:
    now = when or datetime.now()
    _patch(user_id, last_shutdown_at=now.isoformat(timespec='seconds'),
           source='shutdown', explicit=None)


def set_explicit(text: str, user_id: int | None = None,
                 when: datetime | None = None) -> str:
    """从用户这句话里认「我去睡了 / 在开会 / 出门」之类的显式声明。"""
    now = when or datetime.now()
    for pattern, kind, minutes in _EXPLICIT_RULES:
        if pattern.search(text or ''):
            until = now + timedelta(minutes=minutes)
            _patch(user_id,
                   explicit={'kind': kind,
                             'text': (text or '')[:40],
                             'until': until.isoformat(timespec='seconds')},
                   source='explicit')
            return kind
    return ''


# ---------------------------------------------------------------- 判定

def _compute(rec: dict[str, Any], now: datetime) -> Presence:
    kind = _kind(now)
    last_launch = _dt(rec.get('last_launch_at'))
    last_shutdown = _dt(rec.get('last_shutdown_at'))
    online = bool(last_launch) and (not last_shutdown or last_launch > last_shutdown)
    last_act = _dt(rec.get('last_activity_at')) or last_launch
    idle = _mins(now, last_act)
    since = (last_act or now).isoformat(timespec='seconds')

    # 1) 显式声明优先
    ex = rec.get('explicit') or {}
    ex_until = _dt(ex.get('until'))
    if ex and ex_until and ex_until > now:
        k = str(ex.get('kind') or '')
        if k == 'sleep':
            return Presence('asleep', False, 'night', idle, online, 'explicit', since,
                            '他说了要去睡')
        if k == 'nap':
            return Presence('busy', True, 'nap', idle, online, 'explicit', since,
                            '他说了要躺一会儿')
        if k == 'busy':
            return Presence('busy', False, '', idle, online, 'explicit', since,
                            '他说了在忙')
        if k == 'away':
            return Presence('away', False, '', idle, online, 'explicit', since,
                            '他说了要出门')

    # 2) 系统关着：夜间当睡，白天当离开
    if not online:
        night = _in_night(now, kind)
        return Presence('asleep' if night else 'away', False,
                        'night' if night else '', 1e9, False, 'shutdown', since,
                        '系统在夜间关闭' if night else '系统在白天关闭')

    # 3) 有活动
    if idle <= ACTIVITY_WINDOW_MIN:
        return Presence('awake', False, '', idle, True, 'activity', since, '刚还在说话')

    # 4) 夜间先验
    if _in_night(now, kind) and idle >= NIGHT_SILENCE_MIN[kind]:
        return Presence('asleep', False, 'night', idle, True, 'inferred', since,
                        f'{kind == "rest" and "休息日" or "工作日"}夜间静默')

    # 5) 午睡窗
    if _in_nap_window(now, kind) and NAP_MIN <= idle <= NAP_MAX[kind]:
        return Presence('busy', True, 'nap', idle, True, 'inferred', since, '午睡窗内静默')

    # 6) busy → away
    if idle <= BUSY_MAX[kind]:
        return Presence('busy', False, '', idle, True, 'inferred', since, '短暂静默')
    return Presence('away', False, '', idle, True, 'inferred', since, '长时间无活动')


def current(user_id: int | None = None, now: datetime | None = None) -> Presence:
    now = now or datetime.now()
    try:
        return _compute(_rec(user_id), now)
    except Exception as exc:  # noqa: BLE001
        logger.warning('presence 判定失败，退回 awake：%s', exc)
        return Presence('awake', False, '', 0.0, True, 'fallback',
                        now.isoformat(timespec='seconds'), '判定失败')


# ---------------------------------------------------------------- 给提示词 / 闸门

def _fmt_idle(minutes: float) -> str:
    if minutes >= 1e8:
        return ''
    if minutes < 60:
        return f'{int(minutes)} 分钟'
    if minutes < 60 * 24:
        return f'{minutes / 60:.1f} 小时'
    return f'{minutes / 1440:.1f} 天'


def prompt_line(user_id: int | None = None, now: datetime | None = None) -> str:
    """给【世界状态】块用的一行：他现在的状态 + 她该怎么应对。"""
    now = now or datetime.now()
    p = current(user_id, now)
    clock = now.strftime('%H:%M')
    rest = '（休息日）' if is_rest_day(now.date()) else ''
    idle = _fmt_idle(p.idle_min)
    if p.state == 'awake':
        return f'现在是 {clock}{rest}，对方刚还在跟你说话。'
    if p.state == 'busy' and p.nap_maybe:
        return (f'现在是 {clock}{rest}，对方已经 {idle}没说话，**可能在午休**。'
                '先别发消息，等对方回来再说；不确定就先不提这事。')
    if p.state == 'busy':
        return (f'现在是 {clock}{rest}，对方已经 {idle}没说话，**可能在忙**。'
                '别催，也不要问「你怎么不回」；想说话就留一句轻的。')
    if p.state == 'away':
        return (f'现在是 {clock}{rest}，对方已经 {idle}没说话，**也许出门了**。'
                '可以留一句话，但别问「你去哪了」，也别催。')
    # asleep
    if not p.online:
        return (f'现在是 {clock}{rest}，系统刚启动（之前关着），**对方大概不在**。'
                '别发消息；等对方开口你再接。')
    return (f'现在是 {clock}{rest}，对方已经 {idle}没说话，**大概率睡了**。'
            '别发消息、别打电话，等对方醒了再聊。')


def restart_note(user_id: int | None = None, now: datetime | None = None) -> str:
    """重启时的一句旁白：区分「睡了一觉」和「刚走开一下」。"""
    rec = _rec(user_id)
    prev = _dt(rec.get('last_shutdown_at'))
    if not prev:
        return ''
    gap = _mins(now or datetime.now(), prev)
    night = _in_night(now or datetime.now(), _kind(now or datetime.now()))
    if gap >= LONG_AWAY_MIN and night:
        return f'对方离开了 {gap / 60:.1f} 小时，可能是睡了一觉。'
    if gap >= LONG_AWAY_MIN:
        return f'对方离开了 {gap / 60:.1f} 小时。'
    return f'对方刚才离开了一会儿（{int(gap)} 分钟）。'


def proactive_gate(user_id: int | None = None,
                   now: datetime | None = None) -> tuple[bool, str, bool]:
    """主动消息闸门：返回 (能不能发, 原因, 是否只能发「轻」消息)。"""
    p = current(user_id, now)
    if p.state == 'asleep':
        return False, 'asleep', False
    if p.state == 'busy' and p.nap_maybe:
        return False, 'nap', False
    if p.state == 'away':
        return True, 'away', True
    if p.state == 'busy':
        return True, 'busy', True
    return True, 'awake', False


def status(user_id: int | None = None) -> dict[str, Any]:
    """给接口/自检看的完整快照。"""
    now = datetime.now()
    p = current(user_id, now)
    return {'presence': p.as_dict(),
            'rest_day': is_rest_day(now.date()),
            'line': prompt_line(user_id, now),
            'gate': dict(zip(('allow', 'reason', 'soft'), proactive_gate(user_id, now))),
            'boot_note': restart_note(user_id, now)}
