"""主动消息的配置与控制接口。"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.api.deps import current_user
from app.db import get_db
from app.models import Persona, ProactiveConfig, ProactiveLog, User
from app.services import proactive as proactive_svc

router = APIRouter(prefix='/proactive', tags=['proactive'])


class ConfigIn(BaseModel):
    persona_id: int = Field(gt=0)
    enabled: bool = False
    #: [{"start":"09:00","end":"12:00"}]，空 = 不限
    windows: list[dict] | None = None
    min_gap_min: int = Field(default=90, ge=5, le=1440)
    max_per_day: int = Field(default=4, ge=1, le=20)
    channels: dict | None = None


def _own(db: Session, user: User, persona_id: int) -> Persona:
    p = db.query(Persona).filter(
        Persona.id == persona_id, Persona.user_id == user.id).first()
    if not p:
        raise HTTPException(status.HTTP_404_NOT_FOUND, '人格不存在')
    return p


@router.get('/status')
def get_status(user: User = Depends(current_user)) -> dict:
    return proactive_svc.status()


@router.get('/config')
def get_config(persona_id: int = Query(gt=0),
               user: User = Depends(current_user),
               db: Session = Depends(get_db)) -> dict:
    _own(db, user, persona_id)
    cfg = db.query(ProactiveConfig).filter(
        ProactiveConfig.user_id == user.id,
        ProactiveConfig.persona_id == persona_id).first()
    if not cfg:
        return {'persona_id': persona_id, 'enabled': False, 'windows': [],
                'min_gap_min': 90, 'max_per_day': 4,
                'channels': {'text': True, 'voice': False},
                'last_sent_at': '', 'created': False}
    return {
        'persona_id': persona_id,
        'enabled': bool(cfg.enabled),
        'windows': cfg.windows or [],
        'min_gap_min': cfg.min_gap_min,
        'max_per_day': cfg.max_per_day,
        'channels': cfg.channels or {'text': True, 'voice': False},
        'last_sent_at': cfg.last_sent_at.isoformat(sep=' ', timespec='minutes')
        if cfg.last_sent_at else '',
        'created': True,
    }


@router.post('/config')
def save_config(body: ConfigIn, user: User = Depends(current_user),
                db: Session = Depends(get_db)) -> dict:
    _own(db, user, body.persona_id)
    cfg = db.query(ProactiveConfig).filter(
        ProactiveConfig.user_id == user.id,
        ProactiveConfig.persona_id == body.persona_id).first()
    if not cfg:
        cfg = ProactiveConfig(user_id=user.id, persona_id=body.persona_id)
        db.add(cfg)
    cfg.enabled = 1 if body.enabled else 0
    cfg.windows = body.windows or []
    cfg.min_gap_min = body.min_gap_min
    cfg.max_per_day = body.max_per_day
    cfg.channels = body.channels or {'text': True, 'voice': False}
    db.commit()
    return {'ok': True, 'message': '已保存'}


@router.get('/log')
def get_log(persona_id: int = Query(gt=0), limit: int = 50,
            user: User = Depends(current_user),
            db: Session = Depends(get_db)) -> dict:
    _own(db, user, persona_id)
    rows = (db.query(ProactiveLog)
            .filter(ProactiveLog.user_id == user.id,
                    ProactiveLog.persona_id == persona_id)
            .order_by(ProactiveLog.id.desc()).limit(min(limit, 200)).all())
    return {'count': len(rows), 'items': [{
        'id': r.id, 'text': r.text, 'kind': r.kind, 'reason': r.reason,
        'conversation_id': r.conversation_id,
        'created_at': r.created_at.isoformat(sep=' ', timespec='minutes')
        if r.created_at else '',
    } for r in rows]}


@router.post('/tick')
async def manual_tick(persona_id: int | None = None,
                      force: bool = True,
                      user: User = Depends(current_user),
                      db: Session = Depends(get_db)) -> dict:
    """手动触发一次（演示用）。force=True 时跳过时间段/间隔检查，只看每日上限以外。"""
    if persona_id:
        _own(db, user, persona_id)
    actions = await proactive_svc.run_once(force=force, persona_id=persona_id)
    return {'actions': actions}
