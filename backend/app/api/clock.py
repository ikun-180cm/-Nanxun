"""系统时钟接口：查「系统现在几点」、把时间往后拨一点做演示。

为什么需要它：她的作息（20 点最活跃、半夜会睡）写在蒸馏画像里，
如果只看本机真实时间，演示时永远是下午三点，「晚上回得快」「半夜不回」这类行为
根本没法在答辩现场演出来。改系统时间又不现实，所以给一个「时间偏移」旋钮。
"""
from __future__ import annotations

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from app.api.deps import current_user
from app.models import User
from app.services import clock as clock_svc

router = APIRouter(tags=['clock'])


class ClockIn(BaseModel):
    #: 相对本机时间的偏移，单位分钟。+180 = 往后拨三小时，-120 = 往前拨两小时。
    offset_minutes: int = 0


def _snapshot() -> dict:
    now = clock_svc.now()
    fest = clock_svc.festival(now)
    return {
        'now': now.strftime('%Y-%m-%d %H:%M'),
        'offset_minutes': clock_svc.offset_minutes(),
        'period': clock_svc.period_label(now),
        'weekday': clock_svc.weekday_label(now),
        'is_weekend': now.weekday() >= 5,
        'festival': (None if not fest else {'name': fest[0], 'greeting': fest[1]}),
    }


@router.get('/clock')
def get_clock(user: User = Depends(current_user)) -> dict:
    return _snapshot()


@router.post('/clock')
def set_clock(body: ClockIn, user: User = Depends(current_user)) -> dict:
    clock_svc.set_offset(body.offset_minutes)
    return _snapshot()
