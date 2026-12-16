"""用户与情绪看板接口。"""
from __future__ import annotations

from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.api.deps import create_token, current_user, hash_password, verify_password
from app.db import get_db
from sqlalchemy import text

from app.models import Conversation, EmotionLog, User
from app.services import persona as persona_service

router = APIRouter(tags=['user'])


#: 密码最短长度：前后端统一为 8（原后端 6 / 前端 8 不一致，6 位能注册却登不进）
MIN_PASSWORD_LEN = 8


class RegisterIn(BaseModel):
    username: str = Field(min_length=2, max_length=32)
    password: str = Field(min_length=MIN_PASSWORD_LEN, max_length=64)
    nickname: str = Field(default='', max_length=32)
    gender: str = Field(default='female', pattern='^(male|female)$')
    question: str = Field(default='', max_length=128)
    answer: str = Field(default='', max_length=64)


class LoginIn(BaseModel):
    username: str
    password: str


class ResetPasswordIn(BaseModel):
    username: str
    question: str = Field(default='', max_length=128)
    answer: str = Field(default='', max_length=64)
    old_password: str = Field(default='', max_length=64)
    new_password: str = Field(min_length=MIN_PASSWORD_LEN, max_length=64)


@router.post('/user/register')
def register(body: RegisterIn, db: Session = Depends(get_db)) -> dict:
    if db.query(User).filter(User.username == body.username).first():
        raise HTTPException(status.HTTP_409_CONFLICT, '用户名已被占用')
    u = User(
        username=body.username,
        password_hash=hash_password(body.password),
        nickname=body.nickname or body.username,
        gender=body.gender,
        security_question=body.question.strip(),
        security_answer_hash=hash_password(body.answer.strip()) if body.answer.strip() else '',
    )
    db.add(u)
    db.commit()
    db.refresh(u)
    return {'user_id': u.id, 'username': u.username, 'nickname': u.nickname,
            'token': create_token(u.id)}


@router.post('/user/login')
def login(body: LoginIn, db: Session = Depends(get_db)) -> dict:
    u = db.query(User).filter(User.username == body.username).first()
    if not u or not verify_password(body.password, u.password_hash):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, '用户名或密码错误')
    return {'user_id': u.id, 'username': u.username, 'nickname': u.nickname,
            'token': create_token(u.id)}


@router.post('/user/reset-password')
def reset_password(body: ResetPasswordIn, db: Session = Depends(get_db)) -> dict:
    """本地自助重置密码（单机无邮箱/短信）。

    两条路径，任选其一通过即可：
      1. 注册时设过安全问答 → 用户名 + 问题 + 答案；
      2. 旧账号没设问答   → 用户名 + 原密码兜底。
    答案/原密码校验失败一律 401，不区分是账号不存在还是凭据错（防账号枚举）。
    """
    u = db.query(User).filter(User.username == body.username).first()
    if not u:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, '用户名或凭据错误')

    by_answer = (
        bool(u.security_answer_hash)
        and body.question.strip() == (u.security_question or '')
        and verify_password(body.answer.strip(), u.security_answer_hash)
    )
    by_old = bool(body.old_password) and verify_password(body.old_password, u.password_hash)
    if not by_answer and not by_old:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, '用户名或凭据错误')

    u.password_hash = hash_password(body.new_password)
    db.commit()
    return {'ok': True, 'username': u.username,
            'note': '密码已重置，请用新密码登录。'}


@router.get('/user/me')
def me(user: User = Depends(current_user)) -> dict:
    return {'user_id': user.id, 'username': user.username,
            'nickname': user.nickname, 'gender': user.gender or 'female'}


@router.patch('/user/me')
def update_me(
    nickname: str = '',
    gender: str = '',
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
) -> dict:
    u = db.get(User, user.id)
    if nickname:
        u.nickname = nickname[:32]
    if gender in ('male', 'female'):
        u.gender = gender
    db.commit()
    return {'user_id': u.id, 'nickname': u.nickname, 'gender': u.gender or 'female'}


@router.get('/user/overview')
def overview(user: User = Depends(current_user), db: Session = Depends(get_db)) -> dict:
    """首页汇总：会话数、消息数、记忆数、最近情绪。"""
    conv_ids = [c.id for c in db.query(Conversation).filter(Conversation.user_id == user.id).all()]
    from app.models import Message

    n_msg = 0
    if conv_ids:
        n_msg = db.query(Message).filter(Message.conversation_id.in_(conv_ids)).count()
    from app.memory.schema import MemoryItem

    n_mem = db.query(MemoryItem).filter(MemoryItem.user_id == user.id).count()
    last = (db.query(EmotionLog).filter(EmotionLog.user_id == user.id)
            .order_by(EmotionLog.id.desc()).first())
    return {
        'user_id': user.id,
        'nickname': user.nickname,
        'conversations': len(conv_ids),
        'messages': n_msg,
        'memories': n_mem,
        'last_emotion': last.emotion if last else '',
        'last_emotion_at': last.created_at.strftime('%Y-%m-%d %H:%M') if last else '',
    }


@router.get('/emotion/dashboard')
def emotion_dashboard(
    days: int = 30,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
) -> dict:
    """情绪看板：分布、趋势、负面占比。"""
    since = datetime.now() - timedelta(days=max(1, min(days, 365)))
    rows = (db.query(EmotionLog)
            .filter(EmotionLog.user_id == user.id, EmotionLog.created_at >= since)
            .order_by(EmotionLog.id).all())

    dist: dict[str, int] = {}
    daily: dict[str, dict[str, int]] = {}
    for r in rows:
        dist[r.emotion] = dist.get(r.emotion, 0) + 1
        day = r.created_at.strftime('%m-%d') if r.created_at else ''
        if day:
            daily.setdefault(day, {})
            daily[day][r.emotion] = daily[day].get(r.emotion, 0) + 1

    negative = {'恐惧', '愤怒', '厌恶', '悲伤'}
    n_neg = sum(v for k, v in dist.items() if k in negative)
    total = sum(dist.values()) or 1

    # 找出最频繁的情绪
    top = max(dist.items(), key=lambda kv: kv[1])[0] if dist else ''

    return {
        'days': days,
        'total': sum(dist.values()),
        'distribution': dist,
        'top_emotion': top,
        'negative_ratio': round(n_neg / total, 3),
        'trend': [{'date': d, **v} for d, v in sorted(daily.items())],
    }


@router.delete('/user/me')
def delete_me(user: User = Depends(current_user), db: Session = Depends(get_db)) -> dict:
    """注销当前账号：把人、人格、会话、导入、记忆、音色一并删掉。

    先在独立事务里逐个人格硬删（复用 persona.delete_persona，它处理了
    persona_facts / persona_profiles / style_examples / import_jobs 的外键），
    再按 user_id 清掉剩下的行。
    """
    uid = user.id
    pids = [r[0] for r in db.execute(
        text('SELECT id FROM personas WHERE user_id = :u'), {'u': uid}).fetchall()]
    for pid in pids:
        persona_service.delete_persona(uid, pid)

    conv_ids = [r[0] for r in db.execute(text(
        'SELECT id FROM conversations WHERE user_id = :u'), {'u': uid}).fetchall()]

    def run(sql: str, **params):
        db.execute(text(sql), params)

    if conv_ids:
        ids = ','.join(str(int(i)) for i in conv_ids)
        run(f'DELETE FROM conversation_summary WHERE conversation_id IN ({ids})')
        run(f'DELETE FROM messages WHERE conversation_id IN ({ids})')
    run('DELETE FROM emotion_logs WHERE user_id = :u', u=uid)
    run('DELETE FROM voice_event_logs WHERE user_id = :u', u=uid)
    run('DELETE FROM proactive_logs WHERE user_id = :u', u=uid)
    run('DELETE FROM proactive_configs WHERE user_id = :u', u=uid)
    run('DELETE FROM import_messages WHERE job_id IN '
        '(SELECT id FROM import_jobs WHERE user_id = :u)', u=uid)
    run('DELETE FROM import_jobs WHERE user_id = :u', u=uid)
    run('DELETE FROM conversations WHERE user_id = :u', u=uid)
    run('DELETE FROM relationship_state WHERE user_id = :u', u=uid)
    run('DELETE FROM memory_links WHERE user_id = :u', u=uid)
    run('DELETE FROM memory_items WHERE user_id = :u', u=uid)
    if pids:
        ids = ','.join(str(int(i)) for i in pids)
        run(f'DELETE FROM memory_write_log WHERE persona_id IN ({ids})')
    run('DELETE FROM persona_trash WHERE user_id = :u', u=uid)
    run('DELETE FROM voice_configs WHERE user_id = :u', u=uid)
    run('DELETE FROM users WHERE id = :u', u=uid)
    db.commit()

    # 桌宠配置里属于这些人格的分桶一起清掉
    try:
        from app.services import deskpet as deskpet_service
        data = deskpet_service._read_raw()
        bucket = data.get('personas') or {}
        for pid in pids:
            bucket.pop(str(pid), None)
        deskpet_service._write(data)
    except Exception:  # noqa: BLE001
        pass

    return {'deleted': True, 'personas': len(pids), 'conversations': len(conv_ids)}
