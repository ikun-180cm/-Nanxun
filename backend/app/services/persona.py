"""人格扮演服务：把「AI 应该成为谁」建模成可检索的三层知识。

三层结构与各自回答的问题：
    人格档案 Persona     —— 他/她是个什么样的人（整体基调，直接注入提示词）
    生活细节 PersonaFact —— 他/她经历过什么（向量检索，让 AI 有自己的生活）
    风格样例 StyleExample —— 他/她平时怎么说话（相似情境检索，作为 few-shot 示例）

后两者都走向量检索，因此整个扮演机制本质上是「检索增强生成」，
而不是模型训练——这也是它能与论文题目对接的地方。
"""
from __future__ import annotations

import logging
import math
import os
import re
import sys
import threading
from datetime import datetime, timedelta
from typing import Any

logger = logging.getLogger(__name__)

from app.config import get_settings
from app.db import session_scope
from app.models import (
    Conversation,
    EmotionLog,
    ImportJob,
    ImportMessage,
    Message,
    Persona,
    PersonaFact,
    PersonaProfile,
    StyleExample,
    VoiceConfig,
    VoiceEventLog,
)

settings = get_settings()

FACT_COLLECTION = 'persona_facts'
# 蒸馏抽出但还没经用户确认的事实。留在库里等人工过一遍，
# 确认前不进检索、不进提示词——这是防「她开始编自己生活」的那道闸。
PENDING_SOURCE = 'distill_pending'
STYLE_COLLECTION = 'style_examples'

_lock = threading.Lock()
_seq = 0

#: 向量缓存：(集合名, persona_id) -> (条数, ids, 归一化矩阵)
_persona_index: dict[tuple[str, int], tuple[int, list[int], Any]] = {}


def _invalidate_index(name: str, persona_id: int) -> None:
    """写操作后清掉缓存，下次检索时重建。"""
    _persona_index.pop((name, persona_id), None)


def _index(name: str, persona_id: int):
    """把某个人的事实/示例编码成矩阵（进程内缓存）。

    本条人格的 facts 通常几十到几百条，暴力余弦足够快，
    也省掉了对 chromadb 客户端的依赖（本机装不上，见开发日志瓶颈 8）。
    """
    import numpy as np

    cache_key = (name, persona_id)
    if name == FACT_COLLECTION:
        with session_scope() as db:
            rows = (db.query(PersonaFact.id, PersonaFact.content)
                    .filter(PersonaFact.persona_id == persona_id,
                            # 待确认的事实还没入库，不该进检索（否则会直接说出口）
                            PersonaFact.source != PENDING_SOURCE)
                    .all())
        items = [(int(i), c or '') for i, c in rows if c]
    else:
        with session_scope() as db:
            rows = (db.query(StyleExample.id, StyleExample.situation, StyleExample.utterance)
                    .filter(StyleExample.persona_id == persona_id).all())
        items = [(int(i), f'{s}\n=> {u}') for i, s, u in rows if u]

    cached = _persona_index.get(cache_key)
    if cached is not None and cached[0] == len(items):
        return cached[1], cached[2]
    if not items:
        _persona_index[cache_key] = (0, [], None)
        return [], None

    from app.rag.retriever import embed

    ids = [i for i, _ in items]
    mat = np.asarray(embed([t for _, t in items]), dtype='float32')
    mat /= np.maximum(np.linalg.norm(mat, axis=1, keepdims=True), 1e-8)
    _persona_index[cache_key] = (len(items), ids, mat)
    return ids, mat


def _query(name: str, persona_id: int, query: str, top: int, min_similarity: float):
    """在某个人的索引里找最像的若干条，返回 [(id, 相似度)]。"""
    import numpy as np

    ids, mat = _index(name, persona_id)
    if not ids or mat is None:
        return []

    from app.rag.retriever import embed

    q = np.asarray(embed([query])[0], dtype='float32')
    q /= max(float(np.linalg.norm(q)), 1e-8)
    sims = mat @ q
    order = np.argsort(-sims)[:top]
    return [(ids[i], float(sims[i])) for i in order if float(sims[i]) >= min_similarity]
    return _colls[name]


def _next_id(prefix: str) -> str:
    global _seq
    with _lock:
        _seq += 1
        n = _seq
    return f'{prefix}-{datetime.now().strftime("%Y%m%d%H%M%S")}-{n}'


# ===========================================================================
# 遗忘曲线（艾宾浩斯）
# ===========================================================================
#: 保留率低于此值的记忆会被清理
FORGET_THRESHOLD = 0.25
#: 复述增益指数
ALPHA = 0.5
#: 基础记忆稳定度（天）。
#: 标定依据：普通信息在无复述时约 10 天后衰减到清理阈值，
#: 重要信息约 20 天，关键节点受保护不参与清理。
BASE_STABILITY_DAYS = 7.0

#: 关键节点判定：这些内容按需求必须长期保留，不参与遗忘清理。
#: 依据《系统功能实现总览》中的明确要求——
#: "核心保留内容包含两人第一场共看的电影演唱会、第一次出游、第一次同住、用户标注的重要事件等"
FIRST_TIME_MARKERS = (
    # 「第一次」类共同经历
    '第一次', '初次', '首次', '第一场', '头一回', '头一次',
    '第一个', '第一张', '第一顿', '一起看的第一',
    # 纪念与约定
    '纪念日', '周年', '生日', '约定', '说好', '约好', '答应',
)

#: 达到此重要度即视为关键节点，入库时自动受保护
KEY_MOMENT_IMPORTANCE = 3.0

#: 时间线索词。
#: 抽取出来的生活细节本身不含"发生时间"，只能从内容里认——
#: 这是当前数据的客观限制，认得多少算多少，认不出归入「未标注」。
TIME_CUES: list[tuple[str, str]] = [
    ('元旦', '元旦'), ('新年', '元旦'), ('春节', '春节'), ('过年', '春节'),
    ('元宵', '元宵'), ('清明', '清明'), ('五一', '五一'), ('端午', '端午'),
    ('暑假', '暑假'), ('国庆', '国庆'), ('中秋', '中秋'), ('寒假', '寒假'),
    ('毕业', '毕业季'), ('开学', '开学'),
    ('去年', '去年'), ('今年', '今年'), ('明年', '明年'),
    ('上个月', '近月'), ('下个月', '下月'), ('这学期', '本学期'),
    ('下半年', '下半年'), ('上半年', '上半年'),
    ('前几天', '近日'), ('最近', '近期'),
]

#: 接话策略：拼在人格提示词的最末尾（「怎么发消息」的硬规则再往后）。
#: 治的是「抢戏」（我说睡不着她回我也睡不着）和「每句都要接」这两个毛病。
#: 接话策略：按她 555 条真实消息的「回应功能」分布校准（tools/humanlikeness.py 实测）。
#: 她本人：追问 5.8%、纯附和 5.2%、玩笑 8.5%、说事/报状态 23.2%、评价感受 16.2%；
#: 系统在旧规则下：追问 27.8%、纯附和 0%、7 字以上 2.8%（她 25.6%）、语气词收尾 41.7%（她 21.1%）。
#: 所以这几条治的是「每轮都反问 + 每条都挂语气词 + 永远两三个字」，不是简单调短。
STRATEGY_RULES = (
    '\n【接话策略】'
    '\n- 不要每轮都反问。一个回合最多问一个问题，多数回合干脆不问——这个人只有 5% 的话是问句。'
    # 这行是按她真实的 11 个样本改的：他喊累/烦时她说的是「没有呀」「没事呀，都很忙」
    # 「压力太大嘞嘛」「确实」「我也不知道」——一句认同或评价，一次都没问过"咋了"。
    '\n- 对方说累/烦/睡不着：给一句短的认同或评价（"确实""压力太大嘞嘛""那就歇会儿"），'
    '或者顺手说一句自己这边的事；不要问"咋了"、不分析原因、不说"我也……"。'
    '\n- 对方问"你在干嘛""吃饭了吗"：从【你的处境】里挑一件具体的事说，'
    '有就说得具体点，没有就说"没干嘛呀"，不编具体事件。'
    '\n- 大约每四个回合里有一个，多说半句到一句完整的（七个字以上），'
    '比如把"还在忙"说成"还在忙呢，等会儿才下班"；其余回合保持原样的短。'
    '\n- 偶尔只用"好滴""嗯呐""要得"这种纯附和，不接内容、不提问。'
    '\n- 语气词（嘛/哦/啦/呀）一轮里挂一次就够，别每句都挂。'
    # 用户实测问她「有没有发语音的功能」，她答「没有」——模型不知道这个能力，
    # 于是把自己说成只会打字。这里只声明能力，不改变口语风格。
    # 2026-11-16 补：只说「你平时也发语音」还不够，被要求发语音时模型仍回
    # 「发不了语音呀」。具体的 [voice] 标记格式写在 chat.build_messages 的
    # 【语音条】里（那一段离生成位置最近、权重更高），这里只留能力口径。
    '\n- 你有发语音的能力，平时也会发（不是每句都发）；对方问你有没有发语音的功能，'
    '就说"有啊"，绝对不要说自己发不了语音或只能打字。'
)

#: 时间分组在页面上的排列顺序（越靠前越"近"）
TIME_ORDER = ['未标注', '下月', '下半年', '明年', '本学期', '近期', '近日',
              '国庆', '中秋', '开学', '暑假', '毕业季', '寒假',
              '今年', '五一', '端午', '清明', '元宵', '春节', '元旦',
              '上半年', '近月', '去年']

TIME_LABELS_SET = set(TIME_ORDER) | {'春节', '元宵', '清明', '五一', '端午',
                                     '中秋', '国庆', '暑假', '寒假', '开学',
                                     '毕业季', '去年', '今年', '明年', '上半年',
                                     '下半年', '本学期', '近月', '下月', '近期',
                                     '未标注'}


def is_valid_time_hint(hint: str) -> bool:
    """时间字段是否可用。

    允许两类：真实日期（1月1日）与预置的时间词（本学期/国庆/未标注）。
    早前这里只认预置词，导致模型抽出的真实日期在入库时被覆盖掉。
    """
    h = (hint or '').strip()
    if not h:
        return False
    if _DATE_RE.search(h):
        return True
    return h in TIME_LABELS_SET


def is_key_moment(content: str) -> bool:
    """判断是否为关键节点（"第一次"类共同经历、纪念日、约定等）。"""
    return any(m in content for m in FIRST_TIME_MARKERS)


def detect_time_cue(content: str) -> str:
    """从内容里认出时间线索；认不出返回「未标注」。"""
    for word, label in TIME_CUES:
        if word in content:
            return label
    return '未标注'


def memory_strength(importance: float, hit_count: int, base: float = 1.0) -> float:
    """记忆强度 S（单位：天）。

    S 越大衰减越慢。被反复提起的记忆 hit_count 增长，衰减随之变慢，
    体现"用进废退"。importance=3 的关键节点在入库时会被标记为受保护。
    """
    return (BASE_STABILITY_DAYS * max(0.1, base)
            * max(0.1, importance) * (1.0 + max(0, hit_count)) ** ALPHA)


def retention(days: float, strength: float) -> float:
    """艾宾浩斯保留率 R = e^(-t/S)。strength 单位为天。"""
    if strength <= 0:
        return 0.0
    return math.exp(-max(0.0, days) / strength)


def forget_days(importance: float, hit_count: int) -> float:
    """该记忆多少天后会衰减到清理阈值以下（用于报告与调试）。"""
    s = memory_strength(importance, hit_count)
    return -s * math.log(FORGET_THRESHOLD)


def fact_retention(fact: PersonaFact) -> float:
    ref = fact.last_hit_at or fact.created_at
    if ref is None:
        return 1.0
    days = (datetime.now() - ref).total_seconds() / 86400.0
    s = memory_strength(fact.importance or 1.0, fact.hit_count or 0, fact.weight or 1.0)
    return retention(days, s)


def run_forgetting(persona_id: int | None = None, dry_run: bool = False) -> dict:
    """执行遗忘清理。

    受保护的关键节点（protected=1，如纪念日、重大事件）永不删除，
    对应设计文档中"解决存储溢出的同时保留关键重要节点记忆"的要求。
    """
    removed, kept, protected = 0, 0, 0
    detail: list[dict] = []

    with session_scope() as db:
        q = db.query(PersonaFact)
        if persona_id:
            q = q.filter(PersonaFact.persona_id == persona_id)
        for f in q.all():
            if f.protected:
                protected += 1
                continue
            r = fact_retention(f)
            if r < FORGET_THRESHOLD:
                detail.append({
                    'id': f.id, 'content': f.content[:40],
                    'retention': round(r, 4),
                    'importance': f.importance, 'hit_count': f.hit_count,
                })
                if not dry_run:
                    _invalidate_index(FACT_COLLECTION, f.persona_id)
                    db.delete(f)
                removed += 1
            else:
                kept += 1

    return {
        'removed': removed, 'kept': kept, 'protected': protected,
        'threshold': FORGET_THRESHOLD, 'dry_run': dry_run,
        'detail': detail[:20],
    }


# ===========================================================================
# 人格档案 CRUD
# ===========================================================================
PERSONA_MODES = ('distill', 'prompt', 'blank')
MODE_LABELS = {
    'distill': '聊天记录蒸馏',
    'prompt': '自定义提示词',
    'blank': '空白创建',
}


def kb_scope_of(mode: str, explicit: str = '') -> str:
    """这个人格该用哪个知识库。

    persona = 她自己的库（蒸馏出的原话/事实），只属于这一个人
    external = 外部公开闲聊语料，只有空白人格才允许用
    none = 什么都不用（纯提示词，最容易露出 AI 味，但最可控）
    """
    if explicit in ('persona', 'external', 'none'):
        return explicit
    return 'external' if mode == 'blank' else 'persona'


def create_persona(user_id: int, data: dict, activate: bool = True) -> int:
    with session_scope() as db:
        # 新建的人格还没有任何素材。如果它一建出来就抢走「扮演中」，
        # 聊天会退化成没有人格的空壳（这个坑踩过两次：17 和 19）。
        # 所以只有当用户当前没有在扮演任何人时，新人格才默认上场。
        has_active = db.query(Persona).filter(
            Persona.user_id == user_id, Persona.is_active == 1
        ).count() > 0
        activate = activate and not has_active
        if activate:
            db.query(Persona).filter(
                Persona.user_id == user_id, Persona.is_active == 1
            ).update({'is_active': 0})
        mode = (data.get('mode') or 'distill').strip()
        if mode not in PERSONA_MODES:
            mode = 'distill'
        p = Persona(
            user_id=user_id,
            name=(data.get('name') or '未命名').strip()[:64],
            relation=(data.get('relation') or '')[:32],
            avatar=data.get('avatar') or '',
            basic_info=data.get('basic_info') or {},
            personality=data.get('personality') or '',
            speaking_style=data.get('speaking_style') or '',
            likes=data.get('likes') or [],
            dislikes=data.get('dislikes') or [],
            background=data.get('background') or '',
            mode=mode,
            custom_prompt=(data.get('custom_prompt') or '').strip(),
            kb_scope=kb_scope_of(mode, (data.get('kb_scope') or '').strip()),
            is_active=1 if activate else 0,
            gender=(data.get('gender') or '')[:16],
            source_stats={'messages': 0, 'facts': 0, 'examples': 0},
        )
        db.add(p)
        db.flush()
        return p.id


def update_persona(user_id: int, persona_id: int, data: dict) -> bool:
    with session_scope() as db:
        p = db.query(Persona).filter(
            Persona.id == persona_id, Persona.user_id == user_id
        ).first()
        if not p:
            return False
        for field in ('name', 'relation', 'avatar', 'personality',
                      'speaking_style', 'background', 'custom_prompt', 'gender'):
            if field not in data or data[field] is None:
                continue
            value = data[field]
            # 前端整份 PUT 时会把没填的字段发成空串。名字和性别一旦被空串覆盖，
            # 界面上就变成「未命名」「性别未标注」——所以这两个字段空串视为「未改」。
            if field in ('name', 'gender') and isinstance(value, str) and not value.strip():
                continue
            if field == 'name':
                value = value.strip()[:64]
            p.__setattr__(field, value)
        for field in ('basic_info', 'likes', 'dislikes'):
            if field in data and data[field] is not None:
                p.__setattr__(field, data[field])
        # 改创建方式时，没显式给 kb_scope 就按新方式重新推导，
        # 否则「把空白人格改成蒸馏」之后它还在啃外部语料。
        if data.get('mode') in PERSONA_MODES:
            p.mode = data['mode']
            p.kb_scope = kb_scope_of(p.mode, (data.get('kb_scope') or '').strip())
        elif data.get('kb_scope') in ('persona', 'external', 'none'):
            p.kb_scope = data['kb_scope']
    return True


def get_persona(user_id: int, persona_id: int) -> dict | None:
    with session_scope() as db:
        p = db.query(Persona).filter(
            Persona.id == persona_id, Persona.user_id == user_id
        ).first()
        return _persona_dict(p) if p else None


def get_active_persona(user_id: int) -> dict | None:
    with session_scope() as db:
        p = (db.query(Persona)
             .filter(Persona.user_id == user_id, Persona.is_active == 1)
             .order_by(Persona.id.desc()).first())
        return _persona_dict(p) if p else None


def list_personas(user_id: int) -> list[dict]:
    with session_scope() as db:
        from app.models import PersonaTrash

        trashed = {r.persona_id for r in db.query(PersonaTrash).filter(
            PersonaTrash.user_id == user_id).all()}
        rows = (db.query(Persona).filter(Persona.user_id == user_id)
                .order_by(Persona.id.desc()).all())
        out = []
        for p in rows:
            if p.id in trashed:          # 回收站里的不混进正常列表
                continue
            d = _persona_dict(p)
            d['facts'] = db.query(PersonaFact).filter(PersonaFact.persona_id == p.id).count()
            d['examples'] = db.query(StyleExample).filter(
                StyleExample.persona_id == p.id).count()
            out.append(d)
        return out


def activate_persona(user_id: int, persona_id: int | None) -> bool:
    """启用某个人格；传 None 表示退出扮演模式。"""
    with session_scope() as db:
        db.query(Persona).filter(Persona.user_id == user_id).update({'is_active': 0})
        if persona_id:
            p = db.query(Persona).filter(
                Persona.id == persona_id, Persona.user_id == user_id
            ).first()
            if not p:
                return False
            p.is_active = 1
    return True


TRASH_DAYS = 3


def soft_delete_persona(user_id: int, persona_id: int) -> dict | None:
    """把人格放进回收站：默认保留 3 天，期间可恢复，过期由 purge_expired_trash 永久删除。"""
    from datetime import datetime, timedelta

    from app.models import PersonaTrash

    with session_scope() as db:
        p = db.query(Persona).filter(
            Persona.id == persona_id, Persona.user_id == user_id).first()
        if not p:
            return None
        now = datetime.utcnow()
        row = db.query(PersonaTrash).filter(
            PersonaTrash.persona_id == persona_id).first()
        if row:
            # 已经在回收站里：不刷新 deleted_at，否则重复点删除会把 3 天无限顺延
            now = row.deleted_at or now
        else:
            db.add(PersonaTrash(persona_id=persona_id, user_id=user_id,
                                deleted_at=now))
        p.is_active = 0
    return {'persona_id': persona_id,
            'deleted_at': now.isoformat(timespec='seconds'),
            'expires_at': (now + timedelta(days=TRASH_DAYS)).isoformat(timespec='seconds'),
            'keep_days': TRASH_DAYS}


def list_trash(user_id: int) -> list[dict]:
    """回收站里还没到期的那些人（含剩余天数）。"""
    from datetime import datetime, timedelta

    from app.models import PersonaTrash

    out: list[dict] = []
    with session_scope() as db:
        rows = (db.query(PersonaTrash, Persona)
                .join(Persona, Persona.id == PersonaTrash.persona_id)
                .filter(PersonaTrash.user_id == user_id)
                .order_by(PersonaTrash.deleted_at.desc()).all())
        for trash, p in rows:
            d = _persona_dict(p)
            d['deleted_at'] = trash.deleted_at.isoformat(timespec='seconds')
            d['expires_at'] = (trash.deleted_at + timedelta(days=TRASH_DAYS)).isoformat(timespec='seconds')
            d['days_left'] = max(0, TRASH_DAYS - (datetime.utcnow() - trash.deleted_at).days)
            out.append(d)
    return out


def restore_persona(user_id: int, persona_id: int) -> bool:
    from app.models import PersonaTrash

    with session_scope() as db:
        row = db.query(PersonaTrash).filter(
            PersonaTrash.persona_id == persona_id,
            PersonaTrash.user_id == user_id).first()
        if not row:
            return False
        db.delete(row)
        # 恢复后若这个用户没有激活人格，把它重新设为激活；
        # 否则聊天端 get_active_persona() 返回 None，「恢复」看着成功却用不了。
        still = db.query(Persona).filter(
            Persona.user_id == user_id, Persona.is_active == 1,
            Persona.id != persona_id).first()
        if not still:
            p = db.query(Persona).filter(
                Persona.id == persona_id, Persona.user_id == user_id).first()
            if p:
                p.is_active = 1
    return True


def purge_expired_trash() -> int:
    """过期（超过 TRASH_DAYS 天）的人格连同全部数据永久删除，返回删除个数。"""
    from datetime import datetime, timedelta

    from app.models import PersonaTrash

    cutoff = datetime.utcnow() - timedelta(days=TRASH_DAYS)
    with session_scope() as db:
        rows = db.query(PersonaTrash).filter(PersonaTrash.deleted_at < cutoff).all()
        pairs = [(r.persona_id, r.user_id) for r in rows]
    n = 0
    for pid, uid in pairs:
        try:
            if delete_persona(uid, pid):
                n += 1
                logger.info('回收站到期，已永久删除人格 %s（user %s）', pid, uid)
        except Exception:  # noqa: BLE001
            logger.exception('回收站清理失败 persona=%s', pid)
    return n


def purge_persona(user_id: int, persona_id: int) -> bool:
    """彻底删除（回收站里点「彻底删除」时才走这里）。

    只允许删已经进回收站的人格：主列表直接调用会被拒，避免误删。
    """
    from app.models import PersonaTrash

    with session_scope() as db:
        row = db.query(PersonaTrash).filter(
            PersonaTrash.persona_id == persona_id,
            PersonaTrash.user_id == user_id,
        ).first()
        if not row:
            return False
    return delete_persona(user_id, persona_id)


def delete_persona(user_id: int, persona_id: int) -> bool:
    """删除人格，连带清掉所有引用它的行。

    数据库里有四张表通过外键指向 personas（import_jobs / persona_facts /
    persona_profiles / style_examples，都是 NO ACTION），只删 facts 和
    examples 会在 commit 时被外键挡住，接口返回 500。
    """
    with session_scope() as db:
        p = db.query(Persona).filter(
            Persona.id == persona_id, Persona.user_id == user_id
        ).first()
        if not p:
            return False

        # 回收站行先删：persona_trash.persona_id 有外键指向 personas，
        # 不先删这条，下面的 DELETE personas 会被 1451 挡住。
        from app.models import PersonaTrash
        db.query(PersonaTrash).filter(
            PersonaTrash.persona_id == persona_id).delete(synchronize_session=False)

        # 这个人的聊天会话也一并清掉，否则会留下指不到人格的孤儿会话，
        # 列表里还会显示，用户看着像「删了没删干净」。
        conv_ids = [c.id for c in db.query(Conversation).filter(
            Conversation.user_id == user_id,
            Conversation.persona_id == persona_id,
        ).all()]
        if conv_ids:
            msg_ids = [m.id for m in db.query(Message.id).filter(
                Message.conversation_id.in_(conv_ids)).all()]
            if msg_ids:
                db.query(EmotionLog).filter(
                    EmotionLog.message_id.in_(msg_ids)).delete(synchronize_session=False)
                db.query(VoiceEventLog).filter(
                    VoiceEventLog.message_id.in_(msg_ids)).delete(synchronize_session=False)
            db.query(Message).filter(
                Message.conversation_id.in_(conv_ids)).delete(synchronize_session=False)
            db.query(Conversation).filter(
                Conversation.id.in_(conv_ids)).delete(synchronize_session=False)

        # 导入任务：先删任务下的消息，再删任务本身
        job_ids = [j.id for j in db.query(ImportJob).filter(
            ImportJob.persona_id == persona_id).all()]
        if job_ids:
            db.query(ImportMessage).filter(
                ImportMessage.job_id.in_(job_ids)).delete(synchronize_session=False)
            db.query(ImportJob).filter(
                ImportJob.id.in_(job_ids)).delete(synchronize_session=False)

        db.query(PersonaProfile).filter(
            PersonaProfile.persona_id == persona_id).delete(synchronize_session=False)
        db.query(PersonaFact).filter(
            PersonaFact.persona_id == persona_id).delete(synchronize_session=False)
        db.query(StyleExample).filter(
            StyleExample.persona_id == persona_id).delete(synchronize_session=False)

        # 人物自己的声音跟着人物一起走：删了人就不该再留一条「无主」音色，
        # 否则它会作为全局兜底，给下一个新建的人套上旧声音（音频文件本身保留）。
        db.query(VoiceConfig).filter(
            VoiceConfig.persona_id == persona_id).delete(synchronize_session=False)

        # 通用兜底：information_schema 里所有带 persona_id 的表都清一遍。
        # 之前漏了 proactive_configs/proactive_logs（NOT NULL + NO ACTION 外键，
        # 到期删除必被 1451 挡住、回收站永远清不掉），以及 memory_items/
        # memory_links/relationship_state（无外键、删完成隐私孤儿）。
        # voice_configs 故意排除：人物删了，音色克隆还得留给用户。
        from sqlalchemy import inspect as _inspect, text as _sql
        try:
            _insp = _inspect(db.get_bind())
            _tables = [
                _t for _t in _insp.get_table_names()
                if any(_c['name'] == 'persona_id' for _c in _insp.get_columns(_t))
            ]
        except Exception as exc:  # noqa: BLE001
            logger.warning('[persona] 枚举 persona_id 表失败：%s', exc)
            _tables = []
        for _t in _tables:
            if _t in ('personas', 'voice_configs'):
                continue
            try:
                db.execute(_sql('delete from `%s` where persona_id = :pid' % _t),
                           {'pid': persona_id})
            except Exception as exc:  # noqa: BLE001
                logger.warning('[persona] 清理表 %s 失败（persona=%s）：%s',
                               _t, persona_id, exc)

        db.delete(p)

    # 同步清理向量缓存（隐私要求：删除人格必须同时删除其全部数据）
    _invalidate_index(FACT_COLLECTION, persona_id)
    _invalidate_index(STYLE_COLLECTION, persona_id)
    return True


def _persona_dict(p: Persona) -> dict:
    mode = getattr(p, 'mode', '') or 'distill'
    return {
        'id': p.id,
        'name': p.name,
        'relation': p.relation,
        'avatar': p.avatar,
        'basic_info': p.basic_info or {},
        'personality': p.personality or '',
        'speaking_style': p.speaking_style or '',
        'likes': p.likes or [],
        'dislikes': p.dislikes or [],
        'background': p.background or '',
        'gender': getattr(p, 'gender', '') or '',
        'mode': mode,
        'mode_label': MODE_LABELS.get(mode, mode),
        'custom_prompt': getattr(p, 'custom_prompt', '') or '',
        'kb_scope': kb_scope_of(mode, getattr(p, 'kb_scope', '') or ''),
        'is_active': p.is_active,
        'source_stats': p.source_stats or {},
        'created_at': p.created_at.strftime('%Y-%m-%d %H:%M') if p.created_at else '',
    }


# ===========================================================================
# 生活细节
# ===========================================================================
def add_facts(persona_id: int, facts: list[dict], source: str = 'chat_log') -> int:
    """批量写入生活细节。facts: [{content, category, importance}]"""
    if not facts:
        return 0

    from app.rag.retriever import embed

    texts = [f['content'].strip() for f in facts if f.get('content', '').strip()]
    if not texts:
        return 0
    vecs = embed(texts)

    added = 0
    with session_scope() as db:
        for f, vec, text in zip(facts, vecs, texts):
            imp = float(f.get('importance') or 1.0)
            # 关键节点自动识别：命中"第一次/纪念日"等语义时直接提到最高重要度
            auto_key = is_key_moment(text)
            if auto_key:
                imp = max(imp, KEY_MOMENT_IMPORTANCE)
            hint = (f.get('time_hint') or '').strip()
            if not is_valid_time_hint(hint):
                hint = detect_time_cue(text)
            row = PersonaFact(
                persona_id=persona_id,
                category=(f.get('category') or 'life')[:24],
                content=text,
                time_hint=hint,
                importance=imp,
                weight=1.0, hit_count=0,
                protected=1 if imp >= KEY_MOMENT_IMPORTANCE else 0,
                source=source,
            )
            db.add(row)
            db.flush()
            added += 1
        _invalidate_index(FACT_COLLECTION, persona_id)
        p = db.query(Persona).filter(Persona.id == persona_id).first()
        if p:
            stats = dict(p.source_stats or {})
            stats['facts'] = (stats.get('facts') or 0) + added
            p.source_stats = stats

    return added


def list_pending_facts(persona_id: int) -> list[dict]:
    """蒸馏抽出来、等着用户过一遍的事实。"""
    with session_scope() as db:
        rows = (db.query(PersonaFact)
                .filter(PersonaFact.persona_id == persona_id,
                        PersonaFact.source == PENDING_SOURCE)
                .order_by(PersonaFact.id)
                .all())
        return [{
            'id': r.id,
            'content': r.content,
            'category': r.category,
            'confidence': round(float(r.confidence or 0.6), 2),
            'evidence': r.evidence or '',
            'time_hint': (r.time_hint or '').strip() or detect_time_cue(r.content or ''),
        } for r in rows]


def confirm_pending_facts(persona_id: int, keep_ids: list[int],
                          patch: dict[int, str] | None = None) -> dict:
    """确认蒸馏抽出的事实：留下的转正，没被勾选的直接删掉。

    确认这个动作才让事实"入库"（进检索、进提示词）。没确认就删，
    所以最坏情况是白抽一场，不会让库里混进假事实。
    """
    keep = {int(i) for i in (keep_ids or [])}
    patch = patch or {}
    kept = dropped = 0
    with session_scope() as db:
        rows = (db.query(PersonaFact)
                .filter(PersonaFact.persona_id == persona_id,
                        PersonaFact.source == PENDING_SOURCE).all())
        for r in rows:
            if r.id in keep:
                fix = (patch.get(r.id) or '').strip()
                if fix:
                    r.content = fix[:120]
                r.source = 'distill'
                hint = (r.time_hint or '').strip()
                r.time_hint = hint if is_valid_time_hint(hint) else detect_time_cue(r.content or '')
                kept += 1
            else:
                db.delete(r)
                dropped += 1
        _invalidate_index(FACT_COLLECTION, persona_id)
    return {'kept': kept, 'dropped': dropped}


def set_protected(persona_id: int, fact_id: int, protected: bool = True,
                  importance: float | None = None) -> bool:
    """让用户手动标注/取消关键事件（对应"用户标注的重要事件"这一要求）。"""
    with session_scope() as db:
        row = db.query(PersonaFact).filter(
            PersonaFact.id == fact_id, PersonaFact.persona_id == persona_id
        ).first()
        if not row:
            return False
        row.protected = 1 if protected else 0
        if importance is not None:
            row.importance = float(importance)
        elif protected:
            row.importance = max(row.importance or 1.0, KEY_MOMENT_IMPORTANCE)
    return True


def update_fact(persona_id: int, fact_id: int, data: dict) -> bool:
    """用户校对蒸馏出来的记忆：改文字 / 类别 / 时间提示 / 重要度。

    蒸馏是猜的，用户才是唯一权威 —— 所以允许逐条改，改过的标 manual_edited，
    下次重新蒸馏时不会被覆盖回去（蒸馏只写 source='distill' 的行）。
    """
    fields = ('category', 'time_hint')
    with session_scope() as db:
        row = db.query(PersonaFact).filter(
            PersonaFact.id == fact_id, PersonaFact.persona_id == persona_id
        ).first()
        if not row:
            return False
        if data.get('content'):
            row.content = str(data['content']).strip()[:500]
        for name in fields:
            if name in data:
                setattr(row, name, str(data[name] or '')[:24])
        if data.get('importance') is not None:
            row.importance = float(data['importance'])
        row.source = 'manual_edited'
    _invalidate_index(FACT_COLLECTION, persona_id)
    return True


def delete_fact(persona_id: int, fact_id: int) -> bool:
    """删掉一条记错的记忆。删了就是删了，不靠"忘记曲线"慢慢淡出。"""
    with session_scope() as db:
        row = db.query(PersonaFact).filter(
            PersonaFact.id == fact_id, PersonaFact.persona_id == persona_id
        ).first()
        if not row:
            return False
        db.delete(row)
    _invalidate_index(FACT_COLLECTION, persona_id)
    return True


def update_example(persona_id: int, example_id: int, data: dict) -> bool:
    """校对一条风格原话：情境或她说的话说错了，就让用户直接改。"""
    with session_scope() as db:
        row = db.query(StyleExample).filter(
            StyleExample.id == example_id,
            StyleExample.persona_id == persona_id,
        ).first()
        if not row:
            return False
        if 'situation' in data:
            row.situation = str(data['situation'] or '')[:300]
        if data.get('utterance'):
            row.utterance = str(data['utterance']).strip()[:300]
        if data.get('scene'):
            row.scene = str(data['scene'])[:24]
        row.source = 'manual_edited'
    _invalidate_index(STYLE_COLLECTION, persona_id)
    return True


def delete_example(persona_id: int, example_id: int) -> bool:
    with session_scope() as db:
        row = db.query(StyleExample).filter(
            StyleExample.id == example_id,
            StyleExample.persona_id == persona_id,
        ).first()
        if not row:
            return False
        db.delete(row)
    _invalidate_index(STYLE_COLLECTION, persona_id)
    return True


def _relation_label(raw: str) -> str:
    """把库里的 relation 归一成中文再写进提示词。

    库里可能是 lover / family / friend，也可能是用户手写的中文；
    归一后再转标签，避免提示词里出现「你和对方的关系：lover」这种中英混排。
    """
    try:
        from app.services import relation as relation_svc
        key = relation_svc.key_of(raw)
        label = relation_svc.LABELS.get(key) if key else ''
        if label:
            return label
    except Exception:  # noqa: BLE001 - 归一失败就用原值，不影响主流程
        pass
    return (raw or '').strip()


def _bucket_of(category: str, content: str) -> str:
    """事实归桶。与 build_persona_prompt() 里的分桶规则保持一致。"""
    c = (content or '').strip()
    if category in ('event', 'relation'):
        return 'past'
    if category == 'preference' or c.startswith(('认为', '觉得', '喜欢', '讨厌', '不喜欢')):
        return 'opinion'
    return 'life'


FACT_HIGH_SIM = 0.80   # top1 到这个分数：话题确实对得上，直接注入
FACT_FLOOR_SIM = 0.72  # 低于这个分数：连擦边都算不上，一律不注入


def pick_by_gap(facts: list[dict], threshold: float = 0.05,
                high: float = FACT_HIGH_SIM, floor: float = FACT_FLOOR_SIM) -> list[dict]:
    """决定这一轮要不要把事实注入提示词。

    实测（2026-10-27，30 条用例逐条算过）：事实检索的 top1 绝对分是**有**分辨力的
    ——「你今天几点下班」0.877、「实习忙不忙」0.821，而「晚上吃啥子嘛」只有 0.642。
    所以用两条路放行：

    1. top1 ≥ high（0.80）：话题明确对上，全注入；
    2. top1 ≥ floor（0.70）且 同桶 top1−top2 ≥ threshold（0.05）：有明显更贴的一条，
       把整批注入交给分桶逻辑。

    两条都不满足就一条都不注入——硬塞「她家没养宠物」比不说话更出戏。
    （早期只按间距判，结果 30 条用例里 25 条都在注入，等于没筛。）
    """
    if not facts:
        return []
    top = facts[0]
    top_sim = float(top.get('similarity') or 0)
    if top_sim >= high:
        return facts
    if top_sim < floor:
        return []
    bucket = _bucket_of(top.get('category') or 'life', top.get('content') or '')
    same = [f for f in facts
            if _bucket_of(f.get('category') or 'life', f.get('content') or '') == bucket]
    if len(same) <= 1:
        return facts
    gap = float(same[0].get('similarity') or 0) - float(same[1].get('similarity') or 0)
    if gap < threshold:
        return []
    return facts


def recall_facts(persona_id: int, query: str, limit: int = 6,
                 min_similarity: float = 0.0, refresh: bool = True) -> list[dict]:
    """检索与当前话题相关的生活细节，让 AI 有自己的生活可以提及。"""
    from app.memory import store as _mem_store
    if not _mem_store.model_ready():
        # 编码器还没读完（冷启动约 20 秒）：这一轮先不注入，别让用户陪着等
        return []
    picked = _query(FACT_COLLECTION, persona_id, query,
                    top=max(limit * 3, 10), min_similarity=min_similarity)
    if not picked:
        return []

    info: dict[int, tuple[str, str, float, int, str]] = {}
    with session_scope() as db:
        for r in db.query(PersonaFact).filter(
                PersonaFact.id.in_([p[0] for p in picked])).all():
            # 时间锚在召回时就解析好：库里没填就按内容里认出来的算，
            # 注入提示词时每条前面带 [今年]/[近期]/[未标注]，减少"不分时间乱说"。
            hint = (r.time_hint or '').strip() or detect_time_cue(r.content or '')
            info[r.id] = (r.content or '', r.category or 'life',
                          r.importance or 1.0, r.hit_count or 0, hint)

    out = []
    for fid, sim in picked:
        doc, category, imp, _hits, hint = info.get(fid, ('', 'life', 1.0, 0, '未标注'))
        if not doc:
            continue
        # 关键节点的记忆更"牢"，在排序上给予加权
        out.append({
            'fact_id': fid, 'content': doc,
            'category': category,
            'time_hint': hint or '未标注',
            'similarity': round(sim, 4), 'importance': imp,
            'score': round(sim * (1.0 + 0.15 * (imp - 1.0)), 4),
        })

    out.sort(key=lambda x: -x['score'])
    out = out[:limit]
    if refresh and out:
        _touch_facts([o['fact_id'] for o in out if o['fact_id']])
    return out


def _touch_facts(ids: list[int]) -> None:
    """命中后增加复述次数（提升记忆强度）并记录时间。"""
    if not ids:
        return
    with session_scope() as db:
        for r in db.query(PersonaFact).filter(PersonaFact.id.in_(ids)).all():
            r.hit_count = (r.hit_count or 0) + 1
            r.last_hit_at = datetime.now()


def list_facts(persona_id: int, limit: int = 200) -> list[dict]:
    with session_scope() as db:
        rows = (db.query(PersonaFact).filter(PersonaFact.persona_id == persona_id,
                                             PersonaFact.source != PENDING_SOURCE)
                .order_by(PersonaFact.importance.desc(), PersonaFact.id.desc())
                .limit(limit).all())
        return [{
            'id': r.id, 'category': r.category, 'content': r.content,
            'time_hint': r.time_hint or detect_time_cue(r.content),
            'importance': r.importance, 'hit_count': r.hit_count,
            'protected': bool(r.protected),
            'evidence': r.evidence or '',
            'retention': round(fact_retention(r), 4),
            'created_at': r.created_at.strftime('%Y-%m-%d') if r.created_at else '',
        } for r in rows]


def list_key_moments(user_id: int, persona_id: int | None = None) -> list[dict]:
    """列出受保护的关键节点，对应"保留关键重要节点记忆"的要求。"""
    with session_scope() as db:
        q = (db.query(PersonaFact, Persona.name)
             .join(Persona, Persona.id == PersonaFact.persona_id)
             .filter(Persona.user_id == user_id, PersonaFact.protected == 1))
        if persona_id:
            q = q.filter(PersonaFact.persona_id == persona_id)
        rows = q.order_by(PersonaFact.importance.desc(), PersonaFact.id).all()
        return [{
            'id': f.id, 'persona_id': f.persona_id, 'persona': name,
            'content': f.content, 'category': f.category,
            'importance': f.importance, 'hit_count': f.hit_count,
            'auto': is_key_moment(f.content),
            'time_cue': detect_time_cue(f.content),
            'created_at': f.created_at.strftime('%Y-%m-%d') if f.created_at else '',
        } for f, name in rows]


_DATE_RE = re.compile(r'(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]')


def time_sort_key(label: str) -> tuple:
    """时间分组的排序键：真实日期按日历排，其余按预置顺序，「未标注」垫底。"""
    if not label or label == '未标注':
        return (9, 0, 0)
    m = _DATE_RE.search(label)
    if m:
        return (0, int(m.group(1)), int(m.group(2)))
    if label in TIME_ORDER:
        return (1, TIME_ORDER.index(label), 0)
    return (5, 0, 0)


def build_memory_page(user_id: int, persona_id: int) -> dict:
    """组织「回忆」页所需的数据。

    页面以三种方式组织：
      重点回忆 —— 受保护的关键节点，最重要的共同经历
      按时间   —— 优先用聊天记录里的时间分隔条定出的真实日期；
                 没有日期的按预置时间词归类，仍认不出的归入「未标注」
      按类别   —— 生活 / 经历 / 喜好 / 关系
    """
    facts = list_facts(persona_id, limit=2000)

    # list_facts 已带上 time_hint（优先用真实日期，退回关键词识别）
    for f in facts:
        f['time_cue'] = f.get('time_hint') or '未标注'
        f['is_key'] = bool(f.get('protected')) or is_key_moment(f['content'])

    key_moments = [f for f in facts if f['is_key']]
    key_moments.sort(key=lambda x: (time_sort_key(x['time_cue']), -x['importance']))

    by_time: dict[str, list[dict]] = {}
    for f in facts:
        by_time.setdefault(f['time_cue'], []).append(f)
    time_groups = [
        {'label': k, 'count': len(v), 'dated': bool(_DATE_RE.search(k)), 'items': v}
        for k, v in sorted(by_time.items(), key=lambda kv: time_sort_key(kv[0]))
    ]

    cat_names = {'life': '此人的生活', 'event': '经历', 'preference': '喜好', 'relation': '你们之间'}
    by_cat: dict[str, list[dict]] = {}
    for f in facts:
        by_cat.setdefault(f['category'], []).append(f)
    cat_groups = [
        {'key': k, 'label': cat_names.get(k, k), 'count': len(v), 'items': v}
        for k, v in sorted(by_cat.items(), key=lambda kv: -len(kv[1]))
    ]

    dated = sum(g['count'] for g in time_groups if g['dated'])
    p = get_persona(user_id, persona_id) or {}
    return {
        'persona': p,
        'total': len(facts),
        'dated_count': dated,
        'key_moments': key_moments,
        'time_groups': time_groups,
        'category_groups': cat_groups,
    }


def backfill_time_cues() -> dict:
    """按关键词粗略统计有多少条能认出时间（不调用模型）。"""
    with session_scope() as db:
        rows = db.query(PersonaFact).all()
        counts: dict[str, int] = {}
        for f in rows:
            lab = f.time_hint or detect_time_cue(f.content)
            counts[lab] = counts.get(lab, 0) + 1
        return {'total': len(rows), 'by_cue': counts}


#: 时间标注允许的取值（给大模型的候选集合）
TIME_LABELS = ['元旦', '春节', '元宵', '清明', '五一', '端午', '中秋', '国庆',
               '暑假', '寒假', '开学', '毕业季', '去年', '今年', '明年',
               '上半年', '下半年', '本学期', '近月', '下月', '近期', '未标注']

TIME_PROMPT = '''下面是一批关于某人生活细节的陈述。请为每一条判断它对应的**时间线索**。

时间线索只能从下面这些里选一个（认不出来就选「未标注」）：
{tlabels}

判断依据：
- 陈述里直接提到的时间词（「今年国庆」「这学期」「去年」）
- 由内容能合理推断的阶段（「准备考研」这类长期状态归入「未标注」）

输出格式：每行一条，形如「序号|时间线索」，例如：
1|今年国庆
2|未标注
只输出这些行，不要任何解释。

陈述列表：
{items}'''


async def enrich_time_hints(persona_id: int, batch: int = 60) -> dict:
    """用大模型给已有记忆补时间标注。

    抽取生活细节时并没有同时记录时间（那是当时的疏漏），
    这里做一次补偿：一次性把全部记忆交给模型判断时间归属。
    """
    from app.services.llm import get_llm

    with session_scope() as db:
        rows = (db.query(PersonaFact)
                .filter(PersonaFact.persona_id == persona_id)
                .order_by(PersonaFact.id).all())
        items = [(r.id, r.content) for r in rows]

    if not items:
        return {'updated': 0, 'total': 0}

    client = get_llm()
    if client.is_mock:
        raise RuntimeError('时间标注需要接入真实大模型')

    updated = 0
    label_set = set(TIME_LABELS)
    for start in range(0, len(items), batch):
        chunk = items[start:start + batch]
        listing = '\n'.join(f'{i + 1}. {c}' for i, (_, c) in enumerate(chunk))
        raw = await client.chat(
            [{'role': 'user', 'content': TIME_PROMPT.format(
                tlabels=' / '.join(TIME_LABELS), items=listing)}],
            temperature=0.1, max_tokens=2000, reasoning_effort='none',
        )
        mapping: dict[int, str] = {}
        for line in (raw or '').splitlines():
            line = line.strip().lstrip('-·• ').strip()
            if '|' not in line:
                continue
            a, _, b = line.partition('|')
            try:
                idx = int(re.sub(r'[^\d]', '', a) or 0)
            except ValueError:
                continue
            lab = b.strip()
            if lab not in label_set:
                lab = detect_time_cue(chunk[idx - 1][1]) if 1 <= idx <= len(chunk) else '未标注'
            if 1 <= idx <= len(chunk):
                mapping[chunk[idx - 1][0]] = lab

        with session_scope() as db:
            for fid, lab in mapping.items():
                r = db.get(PersonaFact, fid)
                if r and r.time_hint != lab:
                    r.time_hint = lab
                    updated += 1

    return {'updated': updated, 'total': len(items)}


# ===========================================================================
# 风格样例
# ===========================================================================
def add_examples(persona_id: int, examples: list[dict]) -> int:
    """批量写入风格样例。examples: [{situation, utterance}]"""
    pairs = [(e.get('situation', '').strip(), e.get('utterance', '').strip())
             for e in examples if e.get('utterance', '').strip()]
    if not pairs:
        return 0

    from app.rag.retriever import embed

    # 用「情境」做检索键：用户说了什么 → 找出目标对象当时怎么回应
    keys = [f'{s}\n{_snippet(u)}' if s else u for s, u in pairs]
    vecs = embed(keys)

    added = 0
    with session_scope() as db:
        for (sit, utt), vec in zip(pairs, vecs):
            if len(utt) > 300:
                utt = utt[:300]
            row = StyleExample(persona_id=persona_id, situation=sit[:300],
                               utterance=utt, tokens=len(utt))
            db.add(row)
            db.flush()
            added += 1
        _invalidate_index(STYLE_COLLECTION, persona_id)
        p = db.query(Persona).filter(Persona.id == persona_id).first()
        if p:
            stats = dict(p.source_stats or {})
            stats['examples'] = (stats.get('examples') or 0) + added
            p.source_stats = stats
    return added


def _snippet(text: str, n: int = 40) -> str:
    return text[:n]


def recall_examples(persona_id: int, situation: str, limit: int = 5,
                    min_similarity: float = 0.25) -> list[dict]:
    """检索相似情境下目标对象的真实回应，作为 few-shot 示例。

    A7：只取 2 条（原 5 条）。5 条里只要有一条是长句，模型就会跟着写长句，
    而她的真实风格是平均 5 个字 —— 少而准比多而杂更保风格。
    另外对 len(utterance) > 40 的条目降权：那是多气泡粘连的长段，
    留着会让 2 条样例里的风格被带跑偏。
    """
    from app.memory import store as _mem_store
    if not _mem_store.model_ready():
        # 编码器还没读完（冷启动约 20 秒）：这一轮先不注入，别让用户陪着等
        return []
    picked = _query(STYLE_COLLECTION, persona_id, situation,
                    top=max(limit * 4, 12), min_similarity=min_similarity)
    if not picked:
        return []

    content: dict[int, tuple[str, str]] = {}
    scene_of: dict[int, str] = {}
    with session_scope() as db:
        for r in db.query(StyleExample).filter(
                StyleExample.id.in_([p[0] for p in picked])).all():
            content[r.id] = (r.situation, r.utterance)
            scene_of[r.id] = r.scene or ''

    out = []
    for eid, sim in picked:
        sit, utt = content.get(eid, ('', ''))
        if not utt:
            continue
        # 长样例降权 0.05（不是直接删：真人的长消息也有参考价值，只是别优先）
        score = sim - (0.05 if len(utt) > 40 else 0)
        out.append({'example_id': eid, 'situation': sit, 'utterance': utt,
                    'scene': scene_of.get(eid, ''),
                    'similarity': round(sim, 4), 'score': round(score, 4)})

    out.sort(key=lambda x: -x['score'])
    picked = _diversify(out, limit)
    return _ensure_one_long(picked, out)


def _visible_len(text: str) -> int:
    return len(re.sub(r'\s+', '', text or ''))


def _ensure_one_long(picked: list[dict], pool: list[dict], *, want: int = 8) -> list[dict]:
    """保证注入的样例里至少有一条「长句」。

    为什么：她本人 555 条消息里 25.6% 在 7 字以上（均值 5.10、中位 4），
    而我们实测的气泡均值只有 3.1、7 字以上 0 条。差距不在「每条都太短」，
    而在「一条长的都没有」——注入的样例若全是两三个字，模型学不到长句。
    所以先按相关度+场景轮换选，若一条都不够长，就用池子里最长的一条替换最后一位。
    """
    if not picked or not pool:
        return picked
    if any(_visible_len(p.get('utterance', '')) >= want for p in picked):
        return picked
    longest = max(pool, key=lambda p: _visible_len(p.get('utterance', '')))
    if _visible_len(longest.get('utterance', '')) < want:
        return picked
    if any(p['example_id'] == longest['example_id'] for p in picked):
        return picked
    return picked[:-1] + [longest] if len(picked) > 1 else [longest]


def _diversify(cands: list[dict], limit: int, *, slack: float = 0.05) -> list[dict]:
    """按场景轮换取样例：第一条取分最高的，后面优先换一个场景。

    为什么这么做：两条样例同场景时，模型学到的是同一种口吻反复用；
    实测「我睡不着，心里好乱」原来注入的两条一个安慰一个想念，
    而「你那边冷吗」注入的是日常+争执，都不贴题。改成「高分优先 + 场景轮换」后
    两条至少覆盖两个场景，代价是第二条的相似度允许低 0.05。

    10-28 修正：原来只用 0.05 一档，limit=4 时实测「我今天好累啊」四条全是安慰
    （第 6 名才出现想念，分数只差 0.083），等于轮换没生效。改成逐档放宽
    （0.05 → 0.10 → 0.15 …，上限 0.20），仍要求分数不低于最高分减该档。
    """
    if not cands:
        return []
    picked = [cands[0]]
    used = {cands[0].get('scene') or ''}
    rest = cands[1:]
    while len(picked) < limit and rest:
        fresh = None
        # 一档一档放宽：宁可第二条相似度低一点，也要换个场景
        for step in (1, 2, 3, 4):
            floor = max(picked[0]['score'] - slack * step, 0.0)
            fresh = next((c for c in rest
                          if (c.get('scene') or '') not in used and c['score'] >= floor), None)
            if fresh:
                break
        nxt = fresh or rest[0]
        picked.append(nxt)
        used.add(nxt.get('scene') or '')
        rest = [c for c in rest if c is not nxt]
    return picked[:limit]


def list_examples(persona_id: int, limit: int = 200) -> list[dict]:
    with session_scope() as db:
        rows = (db.query(StyleExample).filter(StyleExample.persona_id == persona_id)
                .order_by(StyleExample.id.desc()).limit(limit).all())
        return [{'id': r.id, 'situation': r.situation, 'utterance': r.utterance}
                for r in rows]


# ===========================================================================
# 提示词组装
# ===========================================================================
def build_persona_prompt(persona: dict, user_text: str) -> tuple[str, dict]:
    """组装扮演提示词，返回 (提示词片段, 检索统计)。"""
    pid = persona['id']
    name = persona['name']
    mode = persona.get('mode') or 'distill'
    custom = (persona.get('custom_prompt') or '').strip()

    lines = [f'\n【你是谁】你现在要扮演「{name}」，一个真实存在的人。']
    if persona.get('relation'):
        lines.append(f'你和对方的关系：{_relation_label(persona["relation"])}')

    # 性别：决定别人提到你时用「他」还是「她」。留空就不写，避免瞎猜。
    _g = (persona.get('gender') or '').strip().lower()
    if _g in ('male', 'female'):
        _lab, _pron = ('男生', '他') if _g == 'male' else ('女生', '她')
        lines.append(f'你的性别：{_lab}（别人提到你时用「{_pron}」；你说话时不用第三人称自称）')

    bi = persona.get('basic_info') or {}
    if bi:
        items = '；'.join(f'{k}:{v}' for k, v in bi.items() if v)
        if items:
            lines.append(f'基本情况：{items}')

    if persona.get('personality'):
        lines.append(f'性格：{persona["personality"]}')
    if persona.get('speaking_style'):
        lines.append(f'说话风格：{persona["speaking_style"]}')
    if persona.get('likes'):
        lines.append(f'喜欢的：{"、".join(map(str, persona["likes"]))}')
    if persona.get('dislikes'):
        lines.append(f'讨厌的：{"、".join(map(str, persona["dislikes"]))}')
    if persona.get('background'):
        lines.append(f'你们的过往：{persona["background"]}')

    # prompt 模式：用户粘的那段人设提示词原样进来，放在结构化字段之后、
    # 扮演要求之前——它是这段人设最具体的描述，不该被我们拼的模板冲淡。
    if custom:
        lines.append(f'\n【人设设定】以下是这个人的设定，严格遵守：\n{custom}')

    lines.append(
        '\n扮演要求：'
        '\n- 你就是这个人，用本人的方式说话，不要像助手那样礼貌周全'
        '\n- 可以有情绪、可以敷衍、可以主动提起自己的事，真人不会每次都认真回应'
        '\n- 不要自称 AI，不要跳出角色，不要解释自己在扮演'
    )

    # 空白人格没有任何素材：这时候最大的风险不是「不像她」，而是「编出她的生活」。
    # 与其硬演，不如让她只按关系聊，把具体经历留白。
    if mode == 'blank':
        lines.append(
            '\n你没有关于对方的任何具体记忆，也不掌握自己的详细经历。'
            '\n只按关系该有的语气接话，聊当下、聊小事、聊情绪；'
            '\n不要编具体的地址、单位、人名、日期、见闻——不记得就说不记得。'
        )

    # 记忆 v2 打开时，事实由 memory_items 统一注入（见 chat.build_messages），
    # 这里再注入一次就会出现两个【你的处境】、同一句话贴两遍，白占预算还容易矛盾。
    # 空白人格没有素材，也不该去检索别的人格的事实——它本来就没内容。
    if mode == 'blank':
        facts, examples = [], []
    else:
        # 事实只由 memory_v3 的【已知事实】注入（全量、分 subject、带性别）；
        # persona 这层再挑一份只会重复贴两遍，还多 20 秒冷启动。
        facts: list = []
        # 弃权：没有哪条明显更贴这个话题时，一条都不注入（见 pick_by_gap 的注释）
        facts = pick_by_gap(facts, get_settings().persona_fact_gap)
        examples = recall_examples(
            pid, user_text,
            # 通话档只想尽快出第一句：chat.respond_call 会把它临时压到 2
            limit=getattr(sys.modules[__name__], '_CALL_LIMIT', None)
            or get_settings().persona_examples_limit)

    if facts:
        # 事实要分三桶，否则「认为摆摊挺累的」会被模型当成「我今天摆了一天摊」。
        # 抽取器分不清"她说了什么"和"她经历了什么"，只能在注入这层区分。
        # 每行前面带时间锚：让模型分得清「近期在忙实习」和「去年去过哪」。
        life, opinion, past = [], [], []
        for f in facts:
            c = (f.get('content') or '').strip()
            cat = f.get('category') or 'life'
            hint = (f.get('time_hint') or '未标注').strip()
            item = f'· [{hint}] {c}'
            if cat in ('event', 'relation'):
                past.append(item)
            elif cat == 'preference' or c.startswith(('认为', '觉得', '喜欢', '讨厌', '不喜欢')):
                opinion.append(item)
            else:
                life.append(item)

        if life:
            lines.append('\n【你的处境】这些是你自己的真实情况：')
            lines.extend(life)
        if opinion:
            lines.append('\n【你对一些事的看法】这些只是你的态度，不是你的经历——'
                         '可以拿出来说，但不能说成"我今天做了…"：')
            lines.extend(opinion)
        if past:
            lines.append('\n【你们之间发生过的事】可以提起来回忆，但别编没记录过的细节：')
            lines.extend(past)

        lines.append(
            '\n标记 [未标注] 的事，你记不清具体是什么时候，别主动说，对方问起就含糊带过。'
        )

        lines.append(
            '\n上面这些是你知道的事实，不是剧本。'
            '\n没有写在这些事实里的具体经历——今天做了什么、去了哪、见了谁、跟谁吃了什么——'
            '\n不要编造。被问到就含糊过去，比如"就那样""忙死了""累成狗"，'
            '\n这比编一个具体的、可以被对方戳穿的情节要像真人得多。'
        )

    if examples:
        # 放在倒数第二：比事实更靠近生成位置，模仿效果最强
        lines.append('\n【你平时这么说话】以下是你说过的话，注意你的语气、长度和用词习惯：')
        for e in examples:
            if e['situation']:
                lines.append(f'对方说：{e["situation"][:60]}')
            # 她连发多条时样例里存的是换行；这里换成 |||，和 STYLE_RULES 要求的
            # 输出格式对齐，模型才看得懂这是一次回两三条，而不是一句长话。
            # PERSONA_EXAMPLE_FORMAT=newline 可退回旧行为，用于 A/B 归因。
            _utt = e['utterance'][:120]
            if os.environ.get('PERSONA_EXAMPLE_FORMAT', 'pipe') != 'newline':
                _utt = _utt.replace(chr(10), ' ||| ')
            lines.append(f'你说：{_utt}')

    # 接话策略放在最末尾（「怎么发消息」的硬规则由 chat.build_messages() 再往后追加）。
    # 这几条治的是「抢戏」和「每句都要接」：光说「短句」模型还是会把话题拉回自己身上。
    lines.append(STRATEGY_RULES)

    # 「怎么发消息」的硬规则不在这里拼：它必须放在整个 system 提示词的最末尾，
    # 由 chat.build_messages() 追加（见 humanize.STYLE_RULES）。

    return '\n'.join(lines), {
        'persona_id': pid, 'name': name,
        # 关系类型：插件（如恋爱滤镜）需要按关系决定是否生效。
        # build_messages 也会补这个字段，但主动消息等路径直接调本函数，
        # 所以在这里就带上，保证所有调用点一致。
        'relation': persona.get('relation') or '',
        'mode': mode,
        'kb_scope': kb_scope_of(mode, persona.get('kb_scope') or ''),
        'custom_prompt': bool(custom),
        'facts': len(facts), 'examples': len(examples),
        'fact_preview': [f['content'][:36] for f in facts],
        'example_preview': [e['utterance'][:36] for e in examples],
    }


def stats() -> dict:
    with session_scope() as db:
        return {
            'personas': db.query(Persona).count(),
            'facts': db.query(PersonaFact).count(),
            'examples': db.query(StyleExample).count(),
            # 向量是进程内按人格缓存算的，不单独存库；这两个数只作参考
            'fact_vectors': db.query(PersonaFact).count(),
            'style_vectors': db.query(StyleExample).count(),
        }
