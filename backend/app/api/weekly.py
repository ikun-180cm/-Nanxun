"""陪伴周报：把一周的对话、记忆、情绪、主动消息聚成一页有温度的回看。

只读聚合，不调大模型（省额度、结果稳定）。所有统计都按 persona 归属过滤，
窗口用「最近 N 个自然日」，和库里存的 UTC 裸时间同一基准，不做时区换算。
"""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from app.api.deps import current_user
from app.db import get_db
from app.models import (Conversation, EmotionLog, Message, Persona,
                        ProactiveLog, User)

router = APIRouter(tags=['report'])


def _clean_line(text: str, limit: int = 40) -> str:
    """取一句完整、像人话的短句；按标点截，绝不切出半截词。"""
    s = str(text or '').strip().replace('\n', ' ')
    if not s:
        return ''
    # 第三人称叙事（抽取器写的事实摘要）不能当成 ta 的原话
    if any(w in s for w in ('用户', '对方', '她回', '他回', '助手')):
        return ''
    # 在第一个句末标点处收住，避免"…未"这种半截
    for mark in ('。', '！', '？', '；', '，'):
        i = s.find(mark)
        if 4 <= i <= limit:
            return s[:i]
    return s[:limit].rstrip('，。！？；、') if len(s) <= limit else ''


def _lead_utterance(db: Session, persona_id: int, user_id: int = 0,
                    since: datetime | None = None) -> str:
    """只取「本时间窗内用户真实说过的一句」——绝不从语料库/事实里编造。

    数据唯一来源：messages 表里该人格会话中 role='user' 的真实消息
    （content 或语音的 transcript）。取不到就返回空串，宁可不写这句。
    """
    if not user_id or not since:
        return ''  # 没有确切的"谁、什么时间窗"，就不可能产生"你说过的话"
    conv_ids = [r[0] for r in db.query(Conversation.id).filter(
        Conversation.user_id == user_id, Conversation.persona_id == persona_id).all()]
    if not conv_ids:
        return ''
    rows = db.query(Message.content, Message.transcript).filter(
        Message.conversation_id.in_(conv_ids),
        Message.role == 'user',
        Message.created_at >= since,
    ).order_by(Message.id.desc()).limit(60).all()
    for content, transcript in rows:
        s = str(content or transcript or '').strip().replace('\n', ' ')
        if 4 <= len(s) <= 50 and s.count('哈') <= 6:
            return _clean_line(s, 40) or s[:40]
    return ''

_SLOT_NAME = {'T0': '随口小事', 'T1': '那段日子的事', 'T2': '慢慢成了习惯', 'T3': '刻在心里的'}
_EMO_WORDS = {
    '中性': '平平淡淡', '高兴': '有说有笑', '悲伤': '有点低落', '喜好': '挺喜欢',
    '愤怒': '有点上火', '厌恶': '不大痛快', '恐惧': '有些担心', '惊讶': '有点意外',
}


def _own_persona(db: Session, user: User, persona_id: int) -> None:
    ok = db.query(Persona.id).filter(Persona.id == persona_id, Persona.user_id == user.id).first()
    if not ok:
        raise HTTPException(status.HTTP_404_NOT_FOUND, '人格不存在')


@router.get('/report/weekly')
def weekly_report(
    persona_id: int = Query(gt=0),
    days: int = Query(7, ge=1, le=90),
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
) -> dict:
    """最近 days 天的关系小结。days=7 周报，30 月报，均由前端选择。"""
    _own_persona(db, user, persona_id)
    since = datetime.now() - timedelta(days=days)
    name = (db.query(Persona.name).filter(Persona.id == persona_id).scalar() or 'ta')

    # 这个人格的会话 id
    conv_ids = [r[0] for r in db.query(Conversation.id).filter(
        Conversation.user_id == user.id, Conversation.persona_id == persona_id).all()]

    msg_count = 0
    if conv_ids:
        msg_count = db.query(Message.id).filter(
            Message.conversation_id.in_(conv_ids),
            Message.role == 'assistant',
            Message.created_at >= since,
        ).count()

    # 主动消息
    proactive = db.query(ProactiveLog).filter(
        ProactiveLog.user_id == user.id,
        ProactiveLog.persona_id == persona_id,
        ProactiveLog.created_at >= since,
    ).all()

    # 情绪分布（按这个人格的会话消息关联）
    emo_counter: Counter[str] = Counter()
    if conv_ids:
        rows = db.query(EmotionLog.emotion).join(
            Message, EmotionLog.message_id == Message.id
        ).filter(
            Message.conversation_id.in_(conv_ids),
            EmotionLog.created_at >= since,
        ).all()
        emo_counter = Counter(r[0] or '中性' for r in rows)

    # 记忆：窗口内新增的 + 窗口内被想起的（last_hit_at）
    from app.memory.schema import MemoryItem as MI
    new_memories = db.query(MI).filter(MI.persona_id == persona_id, MI.ingest_at >= since).count()
    hit_rows = db.query(MI.slot, MI.hit_count).filter(
        MI.persona_id == persona_id, MI.last_hit_at >= since, MI.hit_count > 0).all()
    slot_counter: Counter[str] = Counter((r[0] or 'T1').upper() for r in hit_rows)
    total_hits = sum(int(r[1] or 0) for r in hit_rows)

    # 引子只取本窗口内用户真实说过的话；没有就不写（绝不编造）
    lead_text = _lead_utterance(db, persona_id, user.id, since)

    # 生成人话小结
    parts: list[str] = []
    parts.append(f'这 {days} 天，你们聊了 {msg_count} 来回。')
    if proactive:
        parts.append(f'{name} 主动找了你 {len(proactive)} 次。')
    else:
        parts.append(f'{name} 没有主动开口，安安静静地等着。')
    if new_memories or total_hits:
        bits = []
        if new_memories:
            bits.append(f'新记下 {new_memories} 件事')
        if total_hits:
            bits.append(f'把 {len(hit_rows)} 件旧事又想了一遍')
        parts.append('ta 脑子里' + '、'.join(bits) + '。')
    else:
        parts.append('这段时间没有新记忆落下来。')
    if slot_counter:
        top_slot, _ = slot_counter.most_common(1)[0]
        parts.append(f'最常想起的是「{_SLOT_NAME.get(top_slot, top_slot)}」那一类。')
    if emo_counter:
        top_emo, _ = emo_counter.most_common(1)[0]
        parts.append(f'你们的对话大多是{_EMO_WORDS.get(top_emo, top_emo)}的。')
    if lead_text:
        parts.append(f'你说过的一句：「{lead_text}」')

    return {
        'persona_id': persona_id,
        'name': name,
        'days': days,
        'range': {'from': since.strftime('%Y-%m-%d'), 'to': datetime.now().strftime('%Y-%m-%d')},
        'stats': {
            'messages': msg_count,
            'proactive': len(proactive),
            'new_memories': new_memories,
            'hit_memories': len(hit_rows),
            'total_hits': total_hits,
            'emotions': dict(emo_counter),
            'slots': dict(slot_counter),
        },
        'summary': ''.join(parts),
        'lead_memory': lead_text,
    }


#: 事件册主题：按关键词把事实/记忆归到几类「共同经历」。纯规则，不调模型。
_MOMENT_THEMES = (
    ('milestone', '走到一起的日子', '01', ('表白', '情侣', '在一起', '纪念日', '生日', '确认关系', '恋爱')),
    ('together', '一起做过的事', '02', ('一起', '我们', '追剧', '打游戏', '泡脚', '吃饭', '吃席', '逛街', '旅行', '看电影')),
    ('routine', '日常里的默契', '03', ('每天', '早上', '中午', '晚上', '上班', '下班', '习惯', '作息', '起床')),
    ('affection', '亲昵的说法', '04', ('宝宝', '爱你', '想你', '亲亲', '抱抱', '老公', '老婆', '表达亲密')),
    ('feelings', '那些情绪时刻', '05', ('开心', '高兴', '难过', '悲伤', '生气', '疲惫', '撒娇', '想念', '担心')),
)


@router.get('/report/moments')
def relationship_moments(
    persona_id: int = Query(gt=0),
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
) -> dict:
    """关系事件册：从人格事实与深层记忆里挑出值得回看的共同时刻，按主题分册。

    用规则归类（关键词命中），不调大模型——结果稳定、不花额度。
    每条附来源（事实/记忆）与重要度，前端做成可翻的卡片。
    """
    _own_persona(db, user, persona_id)
    from app.memory.schema import MemoryItem as MI
    from app.models import PersonaFact

    # 汇总候选：人格事实 + T2/T3 深层记忆
    candidates: list[dict] = []
    for f in db.query(PersonaFact).filter(PersonaFact.persona_id == persona_id).all():
        text = (f.content or '').strip()
        if text:
            candidates.append({'text': text, 'source': '事实',
                               'weight': float(f.importance or 1), 'hits': 0})
    for m in db.query(MI).filter(MI.persona_id == persona_id, MI.slot.in_(['T2', 'T3'])).all():
        text = (m.value or '').strip()
        if text:
            candidates.append({'text': text, 'source': '记忆',
                               'weight': float(m.importance or 1),
                               'hits': int(m.hit_count or 0)})

    buckets: dict[str, list[dict]] = {k[0]: [] for k in _MOMENT_THEMES}
    for c in candidates:
        for key, _label, _no, words in _MOMENT_THEMES:
            if any(w in c['text'] for w in words):
                buckets[key].append(c)
                break  # 一条只归一个主题，避免重复

    from app.services.memory_text import to_persona_view

    chapters = []
    for key, label, no, _words in _MOMENT_THEMES:
        items = sorted(buckets[key], key=lambda x: (x['weight'] * 10 + min(x['hits'], 10)), reverse=True)
        chapters.append({
            'key': key, 'label': label, 'no': no,
            # 人物第一人称视角：用户→她/他(按性别)，人物→我；事实不变
            'items': [{'text': to_persona_view(i['text'], user.gender or 'female', 60),
                       'source': i['source'], 'hits': i['hits']} for i in items[:6]],
        })
    total = sum(len(c['items']) for c in chapters)
    return {
        'persona_id': persona_id,
        'chapters': [c for c in chapters if c['items']],
        'total': total,
    }


@router.get('/report/diary')
def voice_diary(
    persona_id: int = Query(gt=0),
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
) -> dict:
    """今日语音日记文案：把今天的对话聚成 ta 的第一人称独白。

    只返回文字，前端拿去调 /tts/current-speak 用 ta 的声音播放。
    default 不落库、不调 LLM，点一次生成一次，不偷跑云端额度。
    """
    _own_persona(db, user, persona_id)
    from app.memory.schema import MemoryItem as MI

    today = datetime.now().strftime('%Y-%m-%d')
    since = datetime.now() - timedelta(days=1)
    name = (db.query(Persona.name).filter(Persona.id == persona_id).scalar() or 'ta')

    conv_ids = [r[0] for r in db.query(Conversation.id).filter(
        Conversation.user_id == user.id, Conversation.persona_id == persona_id).all()]
    msgs = 0
    if conv_ids:
        msgs = db.query(Message.id).filter(
            Message.conversation_id.in_(conv_ids),
            Message.role == 'user', Message.created_at >= since).count()
    proactive = db.query(ProactiveLog.id).filter(
        ProactiveLog.user_id == user.id, ProactiveLog.persona_id == persona_id,
        ProactiveLog.created_at >= since).count()
    new_mem = db.query(MI.id).filter(
        MI.persona_id == persona_id, MI.ingest_at >= since).count()
    lead_text = _lead_utterance(db, persona_id, user.id, since)

    lines = [f'今天是 {int(today[5:7])} 月 {int(today[8:10])} 日。']
    if msgs:
        lines.append(f'你跟我说了 {msgs} 回话，我都听着。')
    else:
        lines.append('今天你说得不多，我也没敢吵你。')
    if proactive:
        lines.append(f'有 {proactive} 次我先开了口，就是想看看你在不在。')
    if new_mem:
        lines.append(f'我把 {new_mem} 件小事收进了心里。')
    if lead_text:
        lines.append(f'今天你说过「{lead_text}」。')
    lines.append('往后也这样，慢慢说，我都在。')

    return {
        'persona_id': persona_id,
        'name': name,
        'date': today,
        'text': ''.join(lines),
    }
