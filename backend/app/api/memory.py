"""记忆接口：待裁决冲突的查看与裁决。

写入层只负责把冲突「挂起来」，这里负责让人把它合上。
两个接口，一个原则：**人格隔离由请求参数说了算，不信任前端传来的 id 之外的上下文。**
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.api.deps import current_user
from app.db import get_db
from app.models import User

router = APIRouter(prefix='/memory', tags=['memory'])



def _own_persona(db, user, persona_id: int) -> None:
    """这个人格必须属于当前用户，否则 404（不回 403，免得暴露存在性）。"""
    from app.models import Persona

    ok = db.query(Persona.id).filter(
        Persona.id == persona_id, Persona.user_id == user.id).first()
    if not ok:
        raise HTTPException(status.HTTP_404_NOT_FOUND, '人格不存在')


def _shape(item) -> dict:
    """前端只关心这几个字段：她原来怎么说、现在怎么说、什么时候进的库。"""
    return {
        'id': item.id,
        'slot_key': item.slot_key,
        'kind': item.kind,
        'value': item.value,
        'old_id': item.superseded_by,
        'evidence': item.evidence or '',
        'conflict_note': item.conflict_note or '',
        'strength': round(float(item.strength or 0), 3),
        'created_at': item.ingest_at.isoformat(sep=' ', timespec='seconds') if item.ingest_at else '',
        'links': links_out,
    }


@router.get('/v3/stats')
def v3_stats(persona_id: int = Query(gt=0),
             user: User = Depends(current_user),
             db: Session = Depends(get_db)) -> dict:
    """记忆 v3 的运行状态：分了多少层、多少条带向量、有多少进过归档。

    放在这里而不是塞进 /health：它要查数据库，而 health 是给探活用、
    必须永远是 O(1)。
    """
    _own_persona(db, user, persona_id)
    from app.services import memory_v3

    try:
        data = memory_v3.stats(user.id, persona_id)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR,
                            f'读记忆状态失败：{type(exc).__name__}') from exc
    data['persona_id'] = persona_id
    return data




# ===========================================================================
# 记忆图谱：给前端一个"能看见、能改"的记忆网络
# ===========================================================================
class ItemIn(BaseModel):
    value: str = Field(min_length=1, max_length=500)
    importance: float = 1.0


def _node(item, gender: str = 'female') -> dict:
    """图谱节点。z 用「现在有多牢」：越牢越靠前，衰减中的往后沉。"""
    from datetime import datetime

    now = datetime.now()
    age_days = max((now - item.ingest_at).total_seconds() / 86400, 0) if item.ingest_at else 0
    # 入库 gist 已是人物第一人称视角（「她/他」=来客，「我」=人物），
    # 记忆条目页显示的就是 value 原文。星图 display 直接照搬同一份原文，
    # 绝不再过 to_persona_view——任何二次转换都会把「我/她/他」的指代改错
    # （如「她说我一如既往…」→「我说我…」、「我今天六点四十…」→「他今天…」）。
    display = str(item.value or '').strip()
    return {
        'id': item.id,
        'kind': item.kind,
        'subject': item.subject,
        'slot': item.slot_key or item.slot or '',
        'value': item.value,
        # 展示版：照搬记忆条目页的 value 原文，不做任何视角二次转换
        'display': display,
        'status': item.status,
        'importance': round(float(item.importance or 1), 2),
        'strength': round(float(item.strength or 0), 3),
        'confidence': round(float(item.confidence or 0), 2),
        'age_days': round(age_days, 1),
        'hit_count': int(item.hit_count or 0),
        'injected_count': int(item.injected_count or 0),
        'event_time': item.event_time.isoformat(sep=' ', timespec='minutes') if item.event_time else '',
        'ingest_at': item.ingest_at.isoformat(sep=' ', timespec='minutes') if item.ingest_at else '',
        'superseded_by': item.superseded_by,
        'pending_conflict': bool(item.pending_conflict),
        'evidence': (item.evidence or '')[:80],
    }


@router.get('/graph')
def memory_graph(persona_id: int = Query(gt=0),
                 include_archived: bool = False,
                 user: User = Depends(current_user),
                 db: Session = Depends(get_db)) -> dict:
    """把这个人格的记忆拉成一张图。

    节点 = 一条记忆；边有两种，都有人话解释：
      same_slot  —— 同一个槽位的前后版本（"原来住哪" vs "现在住哪"），替代关系
      same_kind  —— 同一类记忆之间的时间邻近（用来看出"那段时间发生了很多事"）
    """
    from app.memory.schema import MemoryItem as MI, MemoryLink

    # 只按 persona_id 过滤：写入层有时拿不到登录态（脚本/迁移），
    # user_id 会是 0。人格本身就是用户的，靠它隔离已经足够，
    # 再加一条 user_id 相等的要求，会把历史记忆整片筛掉（实测 24 条全丢）。
    _own_persona(db, user, persona_id)
    q = db.query(MI).filter(MI.persona_id == persona_id)
    if not include_archived:
        q = q.filter(MI.status != 'archived')
    rows = q.order_by(MI.id.desc()).limit(400).all()
    nodes = [_node(r, user.gender or 'female') for r in rows]

    edges: list[dict] = []
    by_slot: dict[str, list[int]] = {}
    by_kind: dict[str, list[int]] = {}
    for r in rows:
        if r.slot_key:
            by_slot.setdefault(r.slot_key, []).append(r.id)
        by_kind.setdefault(r.kind, []).append(r.id)
    for slot, ids in by_slot.items():
        ids.sort()
        for a, b in zip(ids, ids[1:]):
            edges.append({'source': a, 'target': b, 'kind': 'same_slot', 'label': slot})
    for cid, item in ((r.id, r) for r in rows):
        if item.superseded_by:
            edges.append({'source': cid, 'target': int(item.superseded_by),
                          'kind': 'superseded', 'label': '被取代'})
    # 同类之间的近邻：只连相邻两条，避免 O(n²) 画出毛线团
    for kind, ids in by_kind.items():
        ids.sort()
        for a, b in zip(ids, ids[1:]):
            if a == b:
                continue
            edges.append({'source': a, 'target': b, 'kind': 'same_kind', 'label': kind})

    counts: dict[str, int] = {}
    for n in nodes:
        counts[n['kind']] = counts.get(n['kind'], 0) + 1
    _links = db.query(MemoryLink.a_id, MemoryLink.b_id, MemoryLink.sim).filter(
        MemoryLink.persona_id == persona_id).all()
    links_out = [[int(a), int(b), float(s or 0)] for a, b, s in _links]

    # 心绪天气：最近 7 天这个人格对话的主导情绪，让记忆海能随情绪换色。
    from collections import Counter
    from datetime import datetime, timedelta
    from app.models import Conversation as _Conv, EmotionLog as _EL, Message as _Msg

    mood = {'label': '', 'tone': 'calm', 'counts': {}}
    try:
        conv_ids = [r[0] for r in db.query(_Conv.id).filter(
            _Conv.user_id == user.id, _Conv.persona_id == persona_id).all()]
        since = datetime.now() - timedelta(days=7)
        if conv_ids:
            erows = (db.query(_EL.emotion).join(_Msg, _EL.message_id == _Msg.id)
                     .filter(_Msg.conversation_id.in_(conv_ids), _EL.created_at >= since).all())
            ec = Counter(r[0] or '中性' for r in erows)
            total = sum(ec.values()) or 1
            top, topn = ec.most_common(1)[0] if ec else ('中性', 0)
            neg = sum(n for e, n in ec.items() if e in ('悲伤', '愤怒', '厌恶', '恐惧'))
            pos = sum(n for e, n in ec.items() if e in ('高兴', '喜好'))
            tone = 'gloomy' if neg > pos * 1.2 and neg / total > 0.25 else (
                'warm' if pos > neg and pos / total > 0.25 else 'calm')
            mood = {'label': top, 'tone': tone,
                    'counts': dict(ec), 'negative_ratio': round(neg / total, 2)}
    except Exception:  # noqa: BLE001 - 情绪色是锦上添花，失败就用默认
        pass

    return {
        'persona_id': persona_id,
        'count': len(nodes),
        'by_kind': counts,
        'nodes': nodes,
        'edges': edges,
        'links': links_out,
        'mood': mood,
    }


@router.get('/seek')
def memory_seek(
    persona_id: int = Query(gt=0),
    q: str = Query(min_length=1, max_length=120),
    top_k: int = Query(3, ge=1, le=10),
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
) -> dict:
    """语义寻星：输入一句话，返回最相关的记忆 id（供记忆海镜头飞过去）。

    复用项目已有 bge-m3 编码器与 memory 向量。冷启动/编码器不可用时返回
    available=false，让前端降级到字面匹配，不阻塞。
    """
    _own_persona(db, user, persona_id)
    from app.rag import retriever as rag
    from app.memory import store as mstore

    if not rag.encoder_ready():
        return {'available': False, 'reason': '编码器未就绪', 'items': []}
    try:
        vec = mstore.embed([q])[0]
        if not any(vec):  # 全零向量 = 编码器降级，别返回垃圾召回
            return {'available': False, 'reason': '编码器降级', 'items': []}
        hits = mstore.dense_search(db, persona_id, vec, top_k)
        items = [{'id': int(h.id), 'value': str(h.content or '')[:80]} for h in hits]
        return {'available': True, 'items': items}
    except Exception as exc:  # noqa: BLE001 - 语义寻星失败就让前端降级
        return {'available': False, 'reason': f'{type(exc).__name__}', 'items': []}


@router.patch('/items/{item_id}')
def patch_item(item_id: int, body: ItemIn,
               user: User = Depends(current_user),
               db: Session = Depends(get_db)) -> dict:
    """改一条记忆的正文/重要性。改正文要留痕：旧的写进 conflict_note。"""
    from app.memory.schema import MemoryItem as MI

    item = db.query(MI).filter(MI.id == item_id).first()
    if not item:
        raise HTTPException(status.HTTP_404_NOT_FOUND, '记忆不存在')
    _own_persona(db, user, item.persona_id)
    old = item.value
    item.value = body.value.strip()
    item.importance = max(0.1, min(float(body.importance or 1), 3.0))
    if old and old != item.value:
        item.conflict_note = f'手动改过：{old[:180]}'
        item.evidence = item.evidence or old[:200]
    db.commit()
    return {'id': item.id, 'value': item.value, 'message': '已更新'}


@router.delete('/items/{item_id}')
def delete_item(item_id: int,
                user: User = Depends(current_user),
                db: Session = Depends(get_db)) -> dict:
    """删一条记忆。真删——"删了还影响回复"比删不掉的观感更糟。"""
    from app.memory.schema import MemoryItem as MI

    item = db.query(MI).filter(MI.id == item_id).first()
    if not item:
        raise HTTPException(status.HTTP_404_NOT_FOUND, '记忆不存在')
    _own_persona(db, user, item.persona_id)
    from app.memory.schema import MemoryLink as _ML

    # 删条目必须连带删边，否则 memory_links 里留孤儿边，
    # 折叠分组会算出不带任何记忆的「空组」。
    (db.query(_ML)
       .filter((_ML.a_id == item_id) | (_ML.b_id == item_id))
       .delete(synchronize_session=False))
    print(f'[audit] 删条目连带删边 item={item_id}', flush=True)
    _pid = item.persona_id
    db.delete(item)
    db.commit()
    try:
        from app.memory import store as _store

        # 删完要 bump，否则内存里的矩阵/BM25 还留着这条，下一轮照样能被检索到
        _store.bump(_pid)
    except Exception:  # noqa: BLE001
        pass
    return {'id': item_id, 'message': '已删除'}


@router.post('/v3/forget')
def forget(persona_id: int, include_facts: bool = False, db: Session = Depends(get_db), user=Depends(current_user)):
    """遗忘权：把这个人格的情节记忆整批删掉（可选连事实一起删）。不可恢复。"""
    _own_persona(db, user, persona_id)
    from app.memory.schema import MemoryItem as Row
    from app.models import PersonaFact

    n_items = db.query(Row).filter(Row.persona_id == persona_id).delete(synchronize_session=False)
    from app.memory.schema import MemoryLink as _ML

    n_links = (db.query(_ML).filter(_ML.persona_id == persona_id)
               .delete(synchronize_session=False))
    print(f'[audit] forget 清边 persona={persona_id} links={n_links}', flush=True)
    n_facts = 0
    if include_facts:
        n_facts = (db.query(PersonaFact)
                   .filter(PersonaFact.persona_id == persona_id)
                   .delete(synchronize_session=False))
    db.commit()
    try:
        from app.memory import store as _store

        _store.bump(persona_id)
    except Exception:  # noqa: BLE001
        pass
    return {'ok': True, 'deleted_items': int(n_items), 'deleted_links': int(n_links),
            'deleted_facts': int(n_facts),
            'include_facts': bool(include_facts)}


@router.get('/v3/export')
def v3_export(persona_id: int = Query(gt=0),
              user: User = Depends(current_user),
              db: Session = Depends(get_db)) -> dict:
    """把一个人格的全部记忆导成 JSON（备份/换机/答辩演示用）。

    只导出内容与元数据，不导向量（换模型后向量作废，重新编码即可）。
    """
    _own_persona(db, user, persona_id)
    from app.memory.schema import MemoryItem as MI

    rows = (db.query(MI)
            .filter(MI.persona_id == persona_id)
            .order_by(MI.id)
            .all())
    items = []
    for r in rows:
        items.append({
            'id': r.id,
            'layer': r.layer or 'L3',
            'kind': r.kind,
            'content': r.value,
            'gist': r.gist or '',
            'source_text': r.source_text or '',
            'importance': r.slot or 'T1',
            'valence': r.valence or 0.0,
            'arousal': r.arousal or 0.0,
            'dominance': r.dominance or 0.0,
            'entities': r.entities or '[]',
            'event_time': r.event_time.isoformat() if r.event_time else None,
            'created_at': r.created_at.isoformat() if r.created_at else None,
            'last_hit_at': r.last_hit_at.isoformat() if r.last_hit_at else None,
            'hit_count': r.hit_count or 0,
            'injected_count': r.injected_count or 0,
            'stability_days': r.stability_days,
            'stage_at_encoding': r.stage_at_encoding or '',
            'status': r.status,
            'superseded_by': r.superseded_by,
        })
    return {'persona_id': persona_id, 'count': len(items), 'exported_at': __import__('datetime').datetime.now().isoformat(timespec='seconds'), 'items': items}
