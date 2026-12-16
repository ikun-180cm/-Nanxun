"""人格档案的读接口 + 激活切换。

为什么单独一个 router
---------------------
任务书里的契约是 `GET /api/personas/{id}/profile`，而老的 `api/persona.py` 前缀是
`/persona`（单数，这是历史包袱，前端已经在用，不能改）。所以这里挂一个新的
`/personas` 前缀，只放「档案」相关的新接口，两边互不影响。
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.api.deps import current_user
from app.db import get_db
from app.models import Persona, PersonaFact, PersonaProfile, StyleExample, User
from app.services import distill as distill_svc
from app.services import persona as persona_svc

router = APIRouter(prefix='/personas', tags=['persona-profile'])


def _persona_for(db: Session, user: User, persona_id: int) -> Persona:
    p = (db.query(Persona)
         .filter(Persona.id == persona_id, Persona.user_id == user.id).first())
    if not p:
        raise HTTPException(status_code=404, detail='人格不存在')
    return p


def _fact_dict(f: PersonaFact) -> dict:
    return {
        'id': f.id,
        'category': f.category,
        'content': f.content,
        'confidence': round(float(f.confidence or 0), 2),
        'evidence': f.evidence or '',
        'source': f.source or '',
        'job_id': f.job_id,
        'importance': float(f.importance or 0),
        'time_hint': f.time_hint or '',
        'protected': bool(f.protected),
    }


def _example_dict(e: StyleExample) -> dict:
    return {
        'id': e.id,
        'situation': e.situation or '',
        'utterance': e.utterance or '',
        'scene': e.scene or '',
        'confidence': round(float(e.confidence or 0), 2),
        'source': e.source or '',
        'job_id': e.job_id,
        'ts': e.ts.strftime('%Y-%m-%d %H:%M') if e.ts else '',
    }


@router.get('/{persona_id}/profile')
def get_profile(persona_id: int, facts_limit: int = Query(500, ge=0, le=2000),
                examples_limit: int = Query(300, ge=0, le=2000),
                user: User = Depends(current_user), db: Session = Depends(get_db)):
    """当前生效的人格档案：五维风格、事实、成对样例、版本与就绪度。"""
    p = _persona_for(db, user, persona_id)

    profile = distill_svc.current_profile(persona_id)
    versions = distill_svc.list_profiles(persona_id, limit=20)

    # 待确认的事还没入库：档案里不列、也不计入条数，
    # 否则「8 条记忆」里混着 4 条用户还没点头的东西，数字看着就假。
    pending_src = persona_svc.PENDING_SOURCE
    fq = (db.query(PersonaFact)
          .filter(PersonaFact.persona_id == persona_id,
                  PersonaFact.source != pending_src)
          .order_by(PersonaFact.confidence.desc(), PersonaFact.id.desc()))
    facts = [_fact_dict(f) for f in fq.limit(facts_limit).all()] if facts_limit else []
    eq = (db.query(StyleExample).filter(StyleExample.persona_id == persona_id)
          .order_by(StyleExample.confidence.desc(), StyleExample.id.desc()))
    examples = [_example_dict(e) for e in eq.limit(examples_limit).all()] if examples_limit else []

    by_category: dict[str, int] = {}
    by_scene: dict[str, int] = {}
    for f in fq.all():
        by_category[f.category] = by_category.get(f.category, 0) + 1
    for e in eq.all():
        key = e.scene or '未分类'
        by_scene[key] = by_scene.get(key, 0) + 1

    total_facts = db.query(PersonaFact).filter(
        PersonaFact.persona_id == persona_id, PersonaFact.source != pending_src).count()
    pending_facts = db.query(PersonaFact).filter(
        PersonaFact.persona_id == persona_id, PersonaFact.source == pending_src).count()
    total_examples = db.query(StyleExample).filter(
        StyleExample.persona_id == persona_id).count()

    return {
        'persona': persona_svc.get_persona(user.id, persona_id),
        'is_active': bool(p.is_active),
        'profile': profile,
        'versions': versions,
        'facts': facts,
        'examples': examples,
        'stats': {
            'facts_total': total_facts,
            'pending_total': pending_facts,
            'examples_total': total_examples,
            'by_category': by_category,
            'by_scene': by_scene,
        },
        'readiness': {
            'has_profile': bool(profile),
            'style_mode': (profile or {}).get('profile', {}).get('style_mode', ''),
            'status': (profile or {}).get('status', ''),
            'prompt_ready': bool(profile and (total_facts or total_examples)),
            'note': _readiness_note(profile, total_facts, total_examples),
        },
    }


def _readiness_note(profile: dict | None, facts: int, examples: int) -> str:
    if not profile:
        return '还没有蒸馏过：先导入聊天记录，再点「开始蒸馏」'
    if profile.get('status') == 'partial':
        return '风格总结用了规则降级（模型不可用），建议配置 API Key 后重跑蒸馏'
    if facts < 5:
        return f'只抽到 {facts} 条事实，素材可能偏少，建议再多导几张截图'
    if examples < 10:
        return f'只有 {examples} 条对话样例，few-shot 效果会打折'
    return '档案就绪，可以拿去驱动对话了'


@router.get('/{persona_id}/profiles')
def list_profiles(persona_id: int, user: User = Depends(current_user),
                  db: Session = Depends(get_db)):
    _persona_for(db, user, persona_id)
    return {'items': distill_svc.list_profiles(persona_id, limit=50)}


@router.get('/{persona_id}/prompt')
def preview_prompt(persona_id: int, text: str = Query('你好呀', max_length=500),
                   user: User = Depends(current_user)):
    """把「档案 → 提示词」这一步摊开给人看。答辩时被问"怎么保证像"，直接放这段。"""
    p = persona_svc.get_persona(user.id, persona_id)
    if not p:
        raise HTTPException(status_code=404, detail='人格不存在')
    prompt, info = persona_svc.build_persona_prompt(p, text)
    return {'prompt': prompt, 'info': info, 'chars': len(prompt)}


class ActivateIn(BaseModel):
    force: bool = False


@router.post('/{persona_id}/activate')
def activate_persona(persona_id: int, body: ActivateIn | None = None,
                     user: User = Depends(current_user), db: Session = Depends(get_db)):
    """切换当前人格。没有档案默认 409（模型不知道该怎么扮演），force=true 才强推。"""
    p = _persona_for(db, user, persona_id)
    profile = distill_svc.current_profile(persona_id)
    if not profile and not (body and body.force):
        raise HTTPException(status_code=409,
                            detail='该人格还没有档案，先导入并蒸馏（或传 force=true 强制激活）')
    if not persona_svc.activate_persona(user.id, persona_id):
        raise HTTPException(status_code=400, detail='激活失败')
    # activate_persona 用的是另一个 session，这里必须结束自己的事务再读，
    # 否则 MySQL 的 REPEATABLE READ 快照会把 is_active 读成旧值。
    db.commit()
    db.refresh(p)
    return {'ok': True, 'persona_id': persona_id, 'is_active': bool(p.is_active),
            'profile': {'version': profile['version'], 'status': profile['status'],
                        'summary': profile['summary']} if profile else None}


@router.post('/{persona_id}/profiles/{profile_id}/activate')
def rollback_profile(persona_id: int, profile_id: int,
                     user: User = Depends(current_user), db: Session = Depends(get_db)):
    """回到历史版本。答辩时"换个版本对比效果"就靠它。"""
    _persona_for(db, user, persona_id)
    row = (db.query(PersonaProfile)
           .filter(PersonaProfile.id == profile_id,
                   PersonaProfile.persona_id == persona_id).first())
    if not row:
        raise HTTPException(status_code=404, detail='档案版本不存在')

    db.query(PersonaProfile).filter(
        PersonaProfile.persona_id == persona_id,
        PersonaProfile.is_current == 1,
    ).update({'is_current': 0}, synchronize_session=False)
    row.is_current = 1
    p = db.get(Persona, persona_id)
    if p and row.summary:
        p.speaking_style = row.summary
    db.commit()
    persona_svc._invalidate_index(persona_svc.STYLE_COLLECTION, persona_id)
    return {'ok': True, 'profile_id': row.id, 'version': row.version}
