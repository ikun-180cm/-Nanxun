"""系统时钟：把现实时间搬进系统。

三件事：
1. 可偏移的「现在」——演示/答辩时能把时间调到晚上 20 点看她在活跃时段的表现，
   而不用真等到晚上。偏移量存在 runtime 状态里（分钟），默认 0。
2. 时段判定——上午/下午/晚上/深夜，供提示词与「在不在线」用。
3. 节日表——她的时间画像里写了「跨年、节日会准点发祝福」，那系统就得知道今天是什么节。

刻意不做的事：不按真实时区换算（本机就是 +08:00），不处理夏令时。
"""
from __future__ import annotations

from datetime import datetime, timedelta

from app.runtime import state as runtime_state

#: 运行时可调的时间偏移（分钟）。演示用：+300 就是把「现在」往后推 5 小时。
OFFSET_KEY = 'clock_offset_minutes'

#: 固定公历节日：月-日 -> (名字, 她可能说的话)
FIXED_FESTIVALS: dict[tuple[int, int], tuple[str, str]] = {
    (1, 1): ('元旦', '新年快乐'),
    (2, 14): ('情人节', '情人节快乐'),
    (5, 1): ('劳动节', '五一快乐'),
    (6, 1): ('儿童节', '六一快乐'),
    (10, 1): ('国庆节', '国庆快乐'),
    (12, 25): ('圣诞节', '圣诞快乐'),
    (12, 31): ('跨年夜', '新年快乐'),
}

#: 农历节日按年份写死（2026-2027 够用，答辩期内不吃闰月）。
LUNAR_FESTIVALS: dict[tuple[int, int, int], tuple[str, str]] = {
    (2026, 9, 25): ('中秋节', '中秋快乐'),
    (2026, 9, 26): ('中秋节', '中秋快乐'),
    (2027, 2, 6): ('春节', '新年快乐'),
    (2027, 2, 7): ('春节', '新年快乐'),
}


def offset_minutes() -> int:
    try:
        return int(runtime_state.get(OFFSET_KEY) or 0)
    except (TypeError, ValueError):
        return 0


def set_offset(minutes: int) -> int:
    """设置时间偏移（分钟），返回生效后的值。"""
    minutes = int(minutes)
    runtime_state.set(OFFSET_KEY, minutes)
    return minutes


def now() -> datetime:
    """系统眼里的「现在」= 本机时间 + 偏移。"""
    return datetime.now() + timedelta(minutes=offset_minutes())


def period_label(dt: datetime | None = None) -> str:
    """时段的中文说法，写进提示词让她知道现在大概是什么时候。"""
    h = (dt or now()).hour
    if h < 5:
        return '深夜'
    if h < 8:
        return '清早'
    if h < 11:
        return '上午'
    if h < 13:
        return '中午'
    if h < 18:
        return '下午'
    if h < 23:
        return '晚上'
    return '深夜'


def weekday_label(dt: datetime | None = None) -> str:
    names = ['周一', '周二', '周三', '周四', '周五', '周六', '周日']
    return names[(dt or now()).weekday()]


def festival(dt: datetime | None = None) -> tuple[str, str] | None:
    """今天是不是节日。是就返回 (名字, 她常说的祝福)。"""
    dt = dt or now()
    hit = LUNAR_FESTIVALS.get((dt.year, dt.month, dt.day))
    if hit:
        return hit
    return FIXED_FESTIVALS.get((dt.month, dt.day))


def _peak_hours(style: dict | None) -> list[int]:
    """从蒸馏画像里拿她的活跃高峰小时，拿不到就给个默认。"""
    style = style or {}
    hours: list[int] = []
    t = style.get('time') if isinstance(style.get('time'), dict) else {}
    for src in (t.get('peak_hours'), (t.get('evidence') or {}).get('peak_hours')):
        if isinstance(src, list):
            for x in src:
                try:
                    h = int(str(x).strip())
                except (TypeError, ValueError):
                    continue
                if 0 <= h <= 23 and h not in hours:
                    hours.append(h)
    return hours or [20, 17, 15]


def is_active_now(style: dict | None = None, dt: datetime | None = None) -> bool:
    """她现在是不是"会秒回"的状态：活跃高峰前后各 1 小时算在内。"""
    dt = dt or now()
    peaks = _peak_hours(style)
    h = dt.hour
    return any(abs(h - p) <= 1 or abs(h - p) >= 23 for p in peaks)


def is_sleeping(style: dict | None = None, dt: datetime | None = None) -> bool:
    """深夜 + 不在她的活跃时段 = 大概率睡了。

    要求「深夜」和「不活跃」同时成立，否则 20 点活跃的人凌晨 1 点也会被误判成醒着。
    """
    dt = dt or now()
    if not (0 <= dt.hour < 7):
        return False
    return not is_active_now(style, dt)


def pace(style: dict | None = None, dt: datetime | None = None) -> dict:
    """这一刻她回消息的节奏系数。

    multiplier 直接乘到每条气泡的延迟上：
    - 活跃：1.0（正常）
    - 醒着但不活跃：1.8（可能在忙）
    - 深夜/睡了：3.2（醒了才回，回复也会更短）
    """
    dt = dt or now()
    if is_sleeping(style, dt):
        mode, mult = 'asleep', 3.2
    elif is_active_now(style, dt):
        mode, mult = 'active', 1.0
    else:
        mode, mult = 'busy', 1.8
    return {
        'mode': mode,
        'multiplier': mult,
        'period': period_label(dt),
        'hour': dt.hour,
        'peak_hours': _peak_hours(style),
        'now': dt.strftime('%Y-%m-%d %H:%M'),
    }


def presence_text(p: dict) -> str:
    """给聊天页头部用的状态文案。"""
    if p['mode'] == 'asleep':
        return f'这个点大概睡了 · 醒了会回你'
    if p['mode'] == 'active':
        return f'{p["period"]} · 一般在忙别的，回得快'
    return f'{p["period"]} · 可能没空，回得慢'


def prompt_block(style: dict | None = None, dt: datetime | None = None) -> str:
    """写进提示词的【现在】块：日期、星期、几点、是否节日、她这个点在干嘛。"""
    dt = dt or now()
    lines = [f'【现在】{dt.month}月{dt.day}日 {weekday_label(dt)} {dt.strftime("%H:%M")}（{period_label(dt)}）']
    fest = festival(dt)
    if fest:
        lines.append(f'今天是{fest[0]}。这个人平时这天会说「{fest[1]}」，可以自然提一句，但别像群发祝福。')
    p = pace(style, dt)
    if p['mode'] == 'asleep':
        lines.append('这个点这个人通常已经睡了，回得慢、话更少；被叫醒可以不高兴，也可以第二天再回。')
    elif p['mode'] == 'busy':
        lines.append('这个点这个人一般不在手机上，回得慢一些，先说自己在忙什么再回话。')
    else:
        # 别把 Python 列表原样塞进提示词（会变成 "[20, 17, 15] 点"，模型也照抄）
        peaks = '、'.join(str(h) for h in p['peak_hours'])
        lines.append(f'这是这个人平时活跃的时段（常在 {peaks} 点前后），回得快。')
    return '\n'.join(lines)
