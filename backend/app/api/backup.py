"""整库备份：一次导出，勾出一份能离线读懂的 JSON。

为什么不用前端把各接口拼起来：
- 人物、事实、原话、会话、记忆、音色、主动陪伴散在七个表里；
- 前端拼会在中途被打断时留下「半个备份」，最糟的情况是用户以为备好了；
- 这里一次事务读出来，字段名稳定，版本号写进去，未来还能升级。

备份不含密钥明文，也不含音频二进制（只保留路径 / 编号）。
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, Depends
from fastapi.responses import Response
from sqlalchemy.orm import Session

from app.api.deps import current_user
from app.db import get_db
from app.models import (
    Conversation,
    Message,
    Persona,
    PersonaFact,
    PersonaProfile,
    ProactiveConfig,
    StyleExample,
    User,
    VoiceConfig,
)

router = APIRouter(prefix='/system', tags=['backup'])

BACKUP_VERSION = 2


def _iso(v) -> str | None:
    return v.isoformat(sep=' ') if v else None


def _persona(db: Session, p: Persona) -> dict:
    prof = db.query(PersonaProfile).filter(PersonaProfile.persona_id == p.id).first()
    return {
        'id': p.id,
        'name': p.name,
        'relation': getattr(p, 'relation', None),
        'gender': getattr(p, 'gender', None),
        'prompt': getattr(p, 'custom_prompt', None),
        'active': bool(getattr(p, 'is_active', False)),
        'created_at': _iso(getattr(p, 'created_at', None)),
        'profile': {
            'speech_style': getattr(p, 'speaking_style', None),
            'personality': getattr(p, 'personality', None),
            'background': getattr(p, 'background', None),
            'style': getattr(prof, 'style', None),
            'profile': getattr(prof, 'profile', None),
            'summary': getattr(prof, 'summary', None),
        } if prof else None,
    }


@router.get('/backup')
def export_backup(user: User = Depends(current_user), db: Session = Depends(get_db)):
    """一次导出全部：人、事实、原话、会话与消息、记忆、音色、主动陪伴。"""
    personas = db.query(Persona).filter(Persona.user_id == user.id).all()
    pids = [p.id for p in personas]

    facts = db.query(PersonaFact).filter(PersonaFact.persona_id.in_(pids)).all() if pids else []
    examples = db.query(StyleExample).filter(StyleExample.persona_id.in_(pids)).all() if pids else []
    convs = db.query(Conversation).filter(Conversation.user_id == user.id).all()
    cids = [c.id for c in convs]
    msgs = (db.query(Message).filter(Message.conversation_id.in_(cids))
            .order_by(Message.id).all()) if cids else []

    memories: list[dict] = []
    try:
        from app.memory.schema import MemoryItem
        rows = db.query(MemoryItem).filter(MemoryItem.persona_id.in_(pids)).all() if pids else []
        for r in rows:
            memories.append({
                'id': getattr(r, 'id', None),
                'persona_id': getattr(r, 'persona_id', None),
                'kind': getattr(r, 'kind', None),
                'slot': getattr(r, 'slot', None),
                'title': getattr(r, 'gist', None),
                'content': getattr(r, 'value', None),
                'importance': getattr(r, 'importance', None),
                'hit_count': getattr(r, 'hit_count', None),
                'layer': getattr(r, 'layer', None),
                'subject': getattr(r, 'subject', None),
                'source_text': getattr(r, 'source_text', None),
                'evidence': getattr(r, 'evidence', None),
                'confidence': getattr(r, 'confidence', None),
                'status': getattr(r, 'status', None),
                'created_at': _iso(getattr(r, 'created_at', None)),
            })
    except Exception:  # noqa: BLE001 - 备份不能因为记忆表版本差异整体失败
        memories = []

    voices = db.query(VoiceConfig).filter(VoiceConfig.user_id == user.id).all()
    pro = db.query(ProactiveConfig).filter(ProactiveConfig.user_id == user.id).all()

    deskpet = None
    try:
        f = Path(__file__).resolve().parents[2] / 'runtime' / 'deskpet.json'
        if f.exists():
            deskpet = json.loads(f.read_text('utf-8'))
    except Exception:  # noqa: BLE001
        deskpet = None

    data = {
        'version': BACKUP_VERSION,
        'exported_at': datetime.now().isoformat(sep=' ', timespec='seconds'),
        'user': {'id': user.id, 'username': getattr(user, 'username', ''),
                 'display_name': getattr(user, 'nickname', '')},
        'personas': [_persona(db, p) for p in personas],
        'facts': [{'persona_id': f.persona_id, 'fact': f.content,
                   'kind': f.category, 'weight': f.weight,
                   'subject': f.subject, 'importance': f.importance,
                   'time_hint': f.time_hint, 'evidence': f.evidence,
                   'confidence': f.confidence} for f in facts],
        'examples': [{'persona_id': e.persona_id, 'text': e.utterance,
                      'tag': e.scene, 'situation': e.situation,
                      'source': e.source, 'confidence': e.confidence} for e in examples],
        'conversations': [{'id': c.id, 'persona_id': c.persona_id,
                           'title': getattr(c, 'title', None),
                           'created_at': _iso(getattr(c, 'created_at', None)),
                           'messages': [{'who': m.role, 'body': m.content,
                                         'kind': getattr(m, 'kind', None),
                                         'emotion': getattr(m, 'emotion', None),
                                         'origin': getattr(m, 'origin', None),
                                         'transcript': getattr(m, 'transcript', None),
                                         'created_at': _iso(getattr(m, 'created_at', None))}
                                        for m in msgs if m.conversation_id == c.id]}
                          for c in convs],
        'memories': memories,
        'voices': [{'id': v.id, 'persona_id': getattr(v, 'persona_id', None),
                    'name': getattr(v, 'name', None), 'engine': getattr(v, 'engine', None),
                    'provider': getattr(v, 'provider', None),
                    'is_active': bool(getattr(v, 'is_active', False)),
                    'similarity': getattr(v, 'clone_similarity', None),
                    'cloud_voice_id': getattr(v, 'cloud_voice_id', None)} for v in voices],
        'proactive': [{'persona_id': getattr(p, 'persona_id', None),
                       'enabled': bool(getattr(p, 'enabled', False)),
                       'windows': getattr(p, 'windows', None),
                       'min_gap_min': getattr(p, 'min_gap_min', None),
                       'max_per_day': getattr(p, 'max_per_day', None),
                       'channels': getattr(p, 'channels', None)} for p in pro],
        'deskpet': deskpet,
        'counts': {
            'personas': len(personas), 'facts': len(facts), 'examples': len(examples),
            'conversations': len(convs), 'messages': len(msgs), 'memories': len(memories),
            'voices': len(voices),
        },
    }
    body = json.dumps(data, ensure_ascii=False, indent=2)
    return Response(content=body, media_type='application/json; charset=utf-8',
                    headers={'Content-Disposition':
                             'attachment; filename="nanxun-backup.json"'})
