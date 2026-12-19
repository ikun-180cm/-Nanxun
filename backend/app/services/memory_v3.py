"""记忆 v3 服务层：把 `pipeline.py` 的算法接到数据库、LLM 与提示词上。

调用方只碰这里的四个函数：

    remember_turn(...)   一轮对话结束后异步写入（不阻塞回复）
    prompt_block(...)    生成 `[世界状态] + [记忆参考]` 两段提示词
    consolidate(...)     归档分流 / 语义化 / 聚类成 L2（启动补跑调用）
    stats(...)           运维面板用

算法本身一字不改地放在 `app/memory/pipeline.py`（契约文件），
本文件只做 I/O：LLM 抽取、向量、落库、on_hit 回写。
"""

from __future__ import annotations

import asyncio
from concurrent.futures import TimeoutError as FutureTimeout
import json
import logging
import re
import threading
from datetime import datetime, timedelta
from typing import Any

from app.config import get_settings
from app.db import session_scope
from app.memory import pipeline as P
from app.memory import store
from app.memory.schema import MemoryItem as Row
from sqlalchemy import text as sql_text

logger = logging.getLogger(__name__)

#: 抽取用的系统提示。字段名与 `pipeline.Extraction` 一一对应，多给一个字都不行。
EXTRACT_PROMPT = """你在做记忆抽取。这是「她」的记忆——以书中人物（回复方）的第一人称视角记录。
给定一轮对话（来客说 + 她回），抽出一条"值得记住的情节"。

【视角铁律】gist 一律用人物第一人称写：
  - 「我」只指她自己（书中人物），绝不指来客；
  - 「她 / 他」只指来客（使用者），按来客性别选（未知用「她」）；
  - 严禁出现「用户」「对方」「来客」「使用者」「对方表示」「用户表示」这类官方第三人称称呼。
  例：来客说"我最喜欢打羽毛球" → 写「她说她最喜欢打羽毛球」，不要写「用户表示自己喜欢打羽毛球」。
  例：她说"我今天很累" → 写「我今天很累」，不要写「她今天很累」或「对方今天很累」。

只输出 JSON，不要解释，不要 markdown 代码块：
{"gist": "人物第一人称一句话，≤100字", "entities": ["人名/地名/物名，最多6个"],
 "event_time": "YYYY-MM-DD 或 null", "tier": "T0|T1|T2|T3",
 "pad": [valence, arousal, dominance]}
tier 判据：T3=关系节点或强情绪（分手、告白、大哭、重大变故）；
T2=有情绪或稳定的偏好/状态；T1=普通日常；T0=寒暄废话（可不记）。
pad 三项都在 -1~1 之间，arousal 用 0~1。

【不要记的内容】
- 询问/回忆/确认类对话（"你还记得…吗""我们上次聊到哪""XX好不好吃""几点下班吗"），那只是把已有记忆又说一遍，会自我繁殖；
- 用户「问过什么」本身不是事实（如「用户询问表白时间」）——问题不记，答案才是（且答案多已在库里）；
- 【复述/测试类】用户要求"复述/重复/输出一下/照着说/念一遍/用文本输出'XXX'"以及照做的结果，都是测试口令，不是真实经历，一律不记。例："你用文本输出一下'我喜欢打羽毛球'"→ 不记；"我喜欢打羽毛球"（复述结果）→ 不记。
- 一轮里含多个话题时，只抽其中「来客新陈述的事实」，绝不用「并提到…、又问…」把多个话题缝成一条；没有新事实就返回 {"gist": ""}。

如果这一轮没有任何值得记的内容，返回 {"gist": ""}。"""

MERGE_PROMPT = """把两条关于同一件事的记忆合并成一条人物第一人称陈述，≤120字，
保留时间、地点、情绪这些可检索的细节。「我」= 书中人物，「她/他」= 来客；
禁止出现「用户/对方/来客」等官方称呼。只输出合并后的句子。"""


#: T2 情节到期时的「沉淀成事实」。只抽长期稳定的生活细节，不要一次性事件。
FACT_PROMPT = """从下面这条记忆里抽出"长期稳定、以后还用得上"的事实，供角色扮演时检索。
只输出 JSON，不要解释，不要 markdown：{"facts": ["一句话一条，人物第一人称，≤40字"]}
视角铁律：「我」= 书中人物，「她/他」= 来客；禁止「用户/对方/来客」等官方称呼。
判据：作息、住址、工作单位、称呼、关系、喜好这类长期有效的信息才算事实；
一次性事件（今天去了哪、这顿吃了什么、当时的心情）不算，不要放进来。
如果这条记忆里没有任何长期信息，返回 {"facts": []}。"""

#: 把情节压成一句 gist（细节快逝、gist 留存）。
GIST_PROMPT = """把这条记忆压成一句不超过 60 字的中文概括，保留可检索的关键信息
（谁、在哪、做了什么）。视角铁律：「我」= 书中人物，「她/他」= 来客；
禁止「用户/对方/来客」等官方称呼。只输出这一句，不要前缀。"""


# ------------------------------------------------------------------ 工具

def _now() -> datetime:
    return datetime.now()


# 共享一个后台事件循环，供所有"同步调用 LLM"的线程使用。
# 不能用 asyncio.run：每个线程各建一个循环并发跑时，anyio 的后端模块会被多个线程
# 同时 import，抛 "partially initialized module 'anyio._backends._asyncio' has no
# attribute 'backend_class'"，结果抽取全部退回规则兜底（记忆质量降级）。
_LLM_LOOP: asyncio.AbstractEventLoop | None = None
_LLM_LOOP_THREAD: threading.Thread | None = None
_LLM_LOOP_LOCK = threading.Lock()


def _llm_loop() -> asyncio.AbstractEventLoop:
    """懒启动一个常驻事件循环线程（daemon，跟着进程走）。"""
    global _LLM_LOOP, _LLM_LOOP_THREAD
    with _LLM_LOOP_LOCK:
        if _LLM_LOOP is not None and not _LLM_LOOP.is_closed():
            return _LLM_LOOP
        loop = asyncio.new_event_loop()
        th = threading.Thread(target=loop.run_forever, name='llm-loop', daemon=True)
        th.start()
        _LLM_LOOP = loop
        _LLM_LOOP_THREAD = th
        return loop


def _llm_sync(prompt: str, user: str, *, max_tokens: int = 300, timeout: float = 90.0) -> str:
    """同步调用 LLM：把协程丢进共享事件循环，当前线程阻塞等结果。"""
    from app.services.llm import get_llm
    llm = get_llm()

    async def _run() -> str:
        return await llm.chat(
            [{'role': 'system', 'content': prompt},
             {'role': 'user', 'content': user}],
            temperature=0.2, max_tokens=max_tokens,
        )

    loop = _llm_loop()
    try:
        running = asyncio.get_running_loop()
    except RuntimeError:
        running = None
    if running is loop:                     # 已经在共享循环线程里，直接等
        return loop.run_until_complete(_run())
    fut = asyncio.run_coroutine_threadsafe(_run(), loop)
    try:
        return fut.result(timeout=timeout)
    except FutureTimeout as exc:      # 超时必须取消，否则线程池里会积压僵尸任务
        fut.cancel()
        raise TimeoutError(f'LLM 调用超过 {timeout}s，已取消') from exc


def _parse_json(text: str) -> dict:
    t = (text or '').strip()
    if t.startswith('```'):
        t = t.split('```')[1] if '```' in t[3:] else t.lstrip('`')
        t = t.replace('json', '', 1).strip()
    start, end = t.find('{'), t.rfind('}')
    if start >= 0 and end > start:
        t = t[start:end + 1]
    try:
        return json.loads(t)
    except Exception:
        return {}


def _stage_of(persona_id: int) -> int:
    """关系阶段 0 陌生 / 1 熟识 / 2 亲密 / 3 稳固。读 relationship_state，没有就按消息数估。"""
    try:
        from app.memory.schema import RelationshipState
        with session_scope() as s:
            row = s.query(RelationshipState).filter(
                RelationshipState.persona_id == persona_id).first()
            if row is not None:
                # 优先用 §2.9 的信任分（0..100），它才是关系阶段的权威来源；
                # temperature(-3..3) 只是旧的「今天热不热」温度计，仅作兜底。
                _trust = getattr(row, 'trust', None)
                if _trust is not None:
                    _t = float(_trust or 0.0)
                    if _t < 20:
                        return 0
                    if _t < 45:
                        return 1
                    if _t < 75:
                        return 2
                    return 3
                t = float(row.temperature or 0.0)
                return max(0, min(3, int((t + 3) / 6 * 4)))
    except Exception as exc:
        logging.getLogger(__name__).debug('忽略异常：exc', exc)
    return 1


# ------------------------------------------------------------------ 抽取

#: 复述/测试口令：让对方照着说、复述、用文本输出某句话。这类请求和它的结果
#: 都不是真实经历，无论 LLM 抽取还是规则兜底都要挡掉，避免污染记忆。
_REPEAT_RE = re.compile(
    r'(复述|重复一遍|再说一遍|照着说|念一遍|用文本输出|输出一下|原样输出|'
    r'把你说的.*打出来|把你刚才.*写下来|测试一下|test\s*mode)', re.I)


def _is_repeat_turn(user_text: str, agent_text: str) -> bool:
    """这一轮是不是「让她复述」的测试请求，或复述结果本身。"""
    u = (user_text or '').strip()
    a = (agent_text or '').strip()
    if _REPEAT_RE.search(u):
        return True
    # 复述结果：回复几乎就是用户上句里引号内的内容（"用文本输出'我喜欢打羽毛球'" → "我喜欢打羽毛球"）
    m = re.search(r'[\'「"]([^\'」"]{2,40})[\'」"]', u)
    if m and a and m.group(1).strip() in a and len(a) <= len(m.group(1).strip()) + 6:
        return True
    return False


def _user_gender(user_id: int) -> str:
    """来客性别（male→他 / 其余→她）。抽取要用真实性别，不能写死 female。"""
    try:
        from app.models import User
        with session_scope() as s:
            row = s.query(User.gender).filter(User.id == int(user_id)).first()
        if row and str(row[0] or '').lower() == 'male':
            return 'male'
    except Exception as exc:  # noqa: BLE001
        logging.getLogger(__name__).debug('读用户性别失败，按默认女：%s', exc)
    return 'female'


def _fallback_extraction(user_text: str, agent_text: str, gender: str = 'female') -> P.Extraction:
    text = (user_text or '').strip()
    if _is_repeat_turn(user_text, agent_text):
        return P.Extraction(gist='', entities=[], event_time=None, tier='T0', pad=(0.0, 0.3, 0.0))
    # 规则兜底也走人物视角：把来客的第一人称「我/我的」换成「她/他」，
    # 避免出现「我喜欢打羽毛球」这种被误读成人物喜好的句子。
    from app.services.memory_text import to_persona_view
    gist = to_persona_view(text[:100], gender, 100)
    tier = P.classify_tier(f'{user_text} {agent_text}', 'T1')
    return P.Extraction(gist=gist, entities=[], event_time=None, tier=tier, pad=(0.0, 0.3, 0.0))


def extract_turn(user_text: str, agent_text: str, gender: str = 'female') -> P.Extraction:
    # 复述/测试轮直接挡掉，不调用 LLM（也省一次网络往返）
    if _is_repeat_turn(user_text, agent_text):
        return P.Extraction(gist='', entities=[], event_time=None, tier='T0', pad=(0.0, 0.0, 0.0))
    # 明确告诉抽取器来客性别（男→他/女→她），否则 prompt 里「按来客性别选」没依据，
    # LLM 默认一律写「她」，男性用户就被误记成「她说…」。
    you = '他' if gender == 'male' else '她'
    # 标签用「来客（X）」而非「用户/对方」：前者是记忆主人（书中人物）视角的角色名，
    # 后者是系统开发术语，会诱导抽取器写出「用户表示…」这种官方第三人称。
    payload = f'来客（{you}）：{user_text}\n她（书中人物，记忆主人）：{agent_text}'
    try:
        data = _parse_json(_llm_sync(EXTRACT_PROMPT, payload))
    except Exception as exc:
        logger.warning('[memory] 抽取失败，走规则兜底：%s', exc)
        return _fallback_extraction(user_text, agent_text)

    gist = str(data.get('gist') or '').strip()
    if not gist:
        return P.Extraction(gist='', entities=[], event_time=None, tier='T0', pad=(0.0, 0.0, 0.0))

    ents = data.get('entities') or []
    if not isinstance(ents, list):
        ents = []
    ents = [str(x)[:16] for x in ents][:6]

    et = None
    raw_et = data.get('event_time')
    if raw_et:
        try:
            et = datetime.strptime(str(raw_et)[:10], '%Y-%m-%d')
        except Exception:
            et = None

    pad = data.get('pad') or [0, 0, 0]
    if not isinstance(pad, list) or len(pad) < 3:
        pad = [0, 0, 0]
    try:
        pad = tuple(max(-1.0, min(1.0, float(x))) for x in pad[:3])
    except Exception:
        pad = (0.0, 0.0, 0.0)

    # 输出兜底：LLM 偶尔不听 prompt 仍写「用户表示…」「对方回应…」，
    # 这里统一过一遍人物视角，保证入库的就是「我 / 她·他」口径（性别按来客）。
    if any(w in gist for w in ('用户', '对方', '来客', '使用者')):
        from app.services.memory_text import to_persona_view
        gist = to_persona_view(gist, gender, 120)

    return P.Extraction(
        gist=gist[:120], entities=ents, event_time=et,
        tier=str(data.get('tier') or 'T1'), pad=pad,
    )


def _merge_content(old: str, new: str) -> str:
    try:
        merged = _llm_sync(MERGE_PROMPT, f'旧：{old}\n新：{new}', max_tokens=200).strip()
        if merged:
            if any(w in merged for w in ('用户', '对方', '来客', '使用者')):
                from app.services.memory_text import to_persona_view
                merged = to_persona_view(merged, 'female', 300)
            return merged[:300]
    except Exception as exc:
        logging.getLogger(__name__).debug('忽略异常：exc', exc)
    return (old + '；' + new)[:300]


# ------------------------------------------------------------------ 写入

def _collapse_groups(session, persona_id: int, items: list) -> tuple[list, dict]:
    """把落在同一个近重复连通分量里的记忆折叠成一条（保留输入顺序里的第一条）。

    返回 (kept, groups)，groups = {代表条 id: [被折进来的 id, ...]}。
    只折叠「注入结果」，不碰库：写进去的仍然是每条独立的记忆，只是同一轮不重复摆出来。
    """
    if not items:
        return [], {}
    try:
        from app.memory.schema import MemoryLink
        _ensure_links(session)
        links = session.query(MemoryLink.a_id, MemoryLink.b_id).filter(
            MemoryLink.persona_id == persona_id).all()
    except Exception as exc:  # noqa: BLE001
        logger.warning('[memory] 读近重复边失败：%s', exc)
        return list(items), {}

    parent: dict = {}

    def find(x: int) -> int:
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for a, b in links:
        ra, rb = find(int(a)), find(int(b))
        if ra != rb:
            parent[rb] = ra

    kept, rep, groups = [], {}, {}
    for dm in items:
        root = find(int(dm.id))
        if root in rep:
            groups.setdefault(rep[root], []).append(int(dm.id))
        else:
            rep[root] = int(dm.id)
            kept.append(dm)
    return kept, groups


LINK_NEAR_MIN = 0.85          # 与 FUSE_COS(0.92) 之间的「差不多是一件事」带
LINK_NEAR_SHARED = 2          # 至少共享 2 个中文 bigram，避免只靠语义噪声连边
_LINKS_READY = False


def _ensure_links(session) -> None:
    """首次用到时补建 memory_links（幂等）。"""
    global _LINKS_READY
    if _LINKS_READY:
        return
    try:
        from app.db import engine
        from app.memory.schema import MemoryLink
        MemoryLink.__table__.create(bind=engine, checkfirst=True)
        _LINKS_READY = True
    except Exception as exc:  # noqa: BLE001
        logger.warning('[memory] memory_links 建表失败：%s', exc)


def _link_near_dup(session, user_id: int, persona_id: int, new_id: int,
                   other_id: int, sim: float) -> bool:
    """把两条近重复记忆连一条边。幂等：靠 (a_id,b_id) 唯一约束。"""
    from app.memory.schema import MemoryLink
    a, b = (new_id, other_id) if new_id < other_id else (other_id, new_id)
    if a == b:
        return False
    try:
        _ensure_links(session)
        if session.query(MemoryLink).filter(MemoryLink.a_id == a,
                                            MemoryLink.b_id == b).first():
            return False
        session.add(MemoryLink(user_id=user_id, persona_id=persona_id,
                               a_id=a, b_id=b, sim=float(sim), kind='near'))
        session.flush()
        logger.info('[memory] 近重复建边 %s-%s sim=%.3f', a, b, sim)
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning('[memory] 近重复建边失败：%s', exc)
        return False


def remember_turn(user_id: int, persona_id: int, user_text: str,
                  agent_text: str, *, now: datetime | None = None) -> dict:
    """同步写入；调用方负责丢到线程里。返回 {action, id, tier}。"""
    now = now or _now()
    if not (user_text or '').strip():
        return {'action': 'skip', 'id': 0, 'tier': ''}

    stage = _stage_of(persona_id)
    # 来客性别决定抽取里用「他/她」：注册 male 的必须用「他」，不能写死 female。
    _gender = _user_gender(user_id)

    # 抽取（LLM，最长 90s）必须在开事务之前做完。
    # 原来它作为回调传给 P.ingest，在 session 事务里执行：连接池只有 10 条、
    # pool_timeout=5s，十来个并发就把池占满，整站随后全部超时。
    try:
        _ext = extract_turn(user_text, agent_text or '', _gender)
    except Exception as exc:  # noqa: BLE001
        logger.warning('[memory] 抽取异常，走规则兜底：%s', exc)
        _ext = _fallback_extraction(user_text, agent_text or '', _gender)

    def _cached_extract(_u: str, _a: str):
        return _ext

    with session_scope() as session:
        backends = store.build_backends(session, persona_id)

        # 与事实库去重：这一句如果说的就是某条已知事实，不再单独存一条情节。
        # 起因是库里出现了「她每天十点上班」这种 L3，而 persona_facts 里已有同一句——
        # 同一件事占两个位置，检索时会互相抢 top1，还会让她把事实当「旧事」重讲。
        try:
            _fact_texts = [txt for _subj, _cat, txt in _facts_all(session, persona_id)]
            if _fact_texts:
                _qv = backends.embed(user_text)
                _best_sim, _best_txt = -1.0, ''
                for _ft in _fact_texts:
                    _s = P.cosine(_qv, backends.embed(_ft))
                    if _s > _best_sim:
                        _best_sim, _best_txt = _s, _ft
                if _best_sim >= FACT_DUP_SIM:
                    logger.info('[memory] 与已知事实重复，跳过情节写入 sim=%.3f：%s',
                                _best_sim, _best_txt[:40])
                    return {'action': 'skip_fact_dup', 'id': 0, 'tier': '',
                            'sim': round(_best_sim, 4)}
        except Exception as exc:  # noqa: BLE001
            logger.warning('[memory] 事实去重检查失败（继续写入）：%s', exc)

        # 近重复候选：在插入新行之前问一次「库里最像的是哪条」。
        # 0.85–0.92 这段不该合并（会丢信息），但也不该当作两件独立的事，
        # 所以建一条边，检索/界面按连通分量折叠（见 _collapse_groups）。
        _near_id, _near_sim = 0, 0.0
        try:
            _prev, _psim = store.nearest_existing(session, persona_id,
                                                  backends.embed(user_text))
            if _prev is not None and LINK_NEAR_MIN <= float(_psim) < P.FUSE_COS:
                if len(set(_bigrams(user_text)) & set(_bigrams(_prev.content or ''))) >= LINK_NEAR_SHARED:
                    _near_id, _near_sim = int(_prev.id), float(_psim)
        except Exception as exc:  # noqa: BLE001
            logger.warning('[memory] 近重复预检失败：%s', exc)

        try:
            dm, action, link_id = P.ingest(
                user_text, agent_text or '', now=now, stage=stage,
                embed=backends.embed,
                extract=_cached_extract,
                merge_content=_merge_content,
                nearest_existing=lambda vec: store.nearest_existing(session, persona_id, vec),
            )
        except Exception as exc:
            logger.exception('[memory] ingest 失败：%s', exc)
            return {'action': 'error', 'id': 0, 'tier': ''}

        # P.ingest 只收 stage 这个参数，不会把它写回 dm；不补这一行的话，
        # apply_dm 里 getattr(dm,'stage_at_encoding',0) 永远是 0 → 全部落成「陌生」。
        try:
            dm.stage_at_encoding = _STAGE_NAMES[int(stage)]
        except Exception:  # noqa: BLE001
            dm.stage_at_encoding = '陌生'
        # 亲密度也一起定下来：检索时按关系阶段剪枝（陌生不召回私密）
        try:
            # 写入时就按当前关系阶段封顶：刚说出口的事必须当轮就能被想起，
            # 否则会出现「她刚听你说工资，转头就查不到」的自相矛盾。
            dm.intimacy = min(_intimacy_of(user_text), _ALLOWED_INTIMACY.get(int(stage), 3))
        except Exception:  # noqa: BLE001
            dm.intimacy = 1

        if getattr(dm, 'event_time', None) is None:
            # 抽取器漏了时间时，用「明天/后天/下周X」兜一个出来，否则主动召回没有锚点
            _rt = _relative_time_of(user_text, now)
            if _rt is not None:
                dm.event_time = _rt

        if not (dm.content or '').strip():
            # 抽取说「没什么值得记的」（在吗/晚安）就别插空行
            return {'action': 'skip', 'id': 0, 'tier': dm.importance}

        if action == 'fused':
            row = session.get(Row, dm.id)
            if row is None:
                return {'action': 'error', 'id': 0, 'tier': dm.importance}
            store.apply_dm(row, dm)
            row.vec = (store._pack(backends.embed(dm.content)) or row.vec) if dm.content else row.vec
        else:
            row = Row(
                user_id=user_id, persona_id=persona_id, kind='event',
                subject='persona', slot=dm.importance, slot_key='',   # 与 persona_facts 同一套词表
                value=dm.content, source='chat', evidence=user_text[:400],
                status='active',
            )
            store.apply_dm(row, dm)
            row.vec = (store._pack(backends.embed(dm.content)) or None) if dm.content else None
            # 必须先 add 再 flush：Row() 只是构造对象，未入库时 row.id 是 None，
            # 原来先 flush 再 int(row.id) 会抛 TypeError，整轮记忆静默回滚。
            session.add(row)
            session.flush()
            if _near_id and row.id:
                _link_near_dup(session, user_id, persona_id, int(row.id), _near_id, _near_sim)
            dm.id = int(row.id)

        _result = {'action': action, 'id': int(dm.id), 'tier': dm.importance,
                   'link_id': link_id}
    # bump 必须在事务提交之后：否则别的线程会用新 stamp 缓存一份「缺这条」的矩阵
    if _result.get('action') in ('new', 'fused', 'linked'):
        store.bump(persona_id)
    return _result


# ---------------------------------------------------------------------------
# 连发合并：15 秒内连着发的几句，先攒起来，等安静了再当成一轮去抽取。
# 算法用 pipeline.merge_window（契约文件），这里只负责"等 15 秒再触发"。
# ---------------------------------------------------------------------------

_MQ_LOCK = threading.Lock()
_MQ_PENDING: dict = {}   # (user_id, persona_id) -> [(dt, user_text, agent_text), ...]
_MQ_TIMER: dict = {}     # (user_id, persona_id) -> threading.Timer
MERGE_FLUSH_SECONDS = float(P.MERGE_WINDOW_SECONDS)

def queue_turn(user_id: int, persona_id: int, user_text: str, agent_text: str) -> None:
    """把这一轮塞进合并窗口；窗口内没有新消息就落到库里。"""
    key = (int(user_id), int(persona_id))
    now = datetime.now()
    with _MQ_LOCK:
        _MQ_PENDING.setdefault(key, []).append((now, user_text, agent_text))
        old = _MQ_TIMER.pop(key, None)
        if old is not None:
            old.cancel()
        timer = threading.Timer(MERGE_FLUSH_SECONDS, _flush_turn, args=(key,))
        timer.daemon = True
        _MQ_TIMER[key] = timer
        timer.start()
    logger.info('[memory] 入合并窗口 %s，%ss 内安静就落库', key, MERGE_FLUSH_SECONDS)

def _flush_turn(key) -> None:
    with _MQ_LOCK:
        items = _MQ_PENDING.pop(key, [])
        _MQ_TIMER.pop(key, None)
    if not items:
        return
    try:
        merged = P.merge_window([(ts, txt) for ts, txt, _ in items])
        agent = items[-1][2] if items else ''
        for seg in merged:
            if not str(seg).strip():
                continue
            out = remember_turn(key[0], key[1], seg, agent)
            logger.info('[memory] 合并落库 %s -> %s id=%s', len(items), out.get('action'), out.get('id'))
    except Exception as exc:  # pragma: no cover
        logger.warning('[memory] 合并写入失败：%s', exc)

def remember_turn_async(user_id: int, persona_id: int, user_text: str,
                        agent_text: str) -> None:
    """回复发出去之后再写，绝不阻塞对话。"""
    try:
        queue_turn(user_id, persona_id, user_text, agent_text)
    except Exception as exc:  # pragma: no cover
        logger.warning('[memory] 入队失败：%s', exc)

def _q_entities(query: str) -> list[str]:
    """实体线索：先取引号/书名号里的词，再退化成「专有名词候选」。"""
    import re
    hits = re.findall(r'[「『"“]([^」』"”]{1,12})[」』"”]', query or '')
    return hits[:4]


def mood_from_emotion(label: str | None, confidence: float = 0.5) -> P.Mood:
    """把系统已有的中文情绪标签粗映射到 PAD。

    这不是精确测量，只用来做「心境一致性」的微弱加成（MOOD_BONUS=0.05）。
    """
    table = {
        '高兴': (0.7, 0.6, 0.3), '喜悦': (0.8, 0.6, 0.3), '开心': (0.7, 0.5, 0.3),
        '悲伤': (-0.7, 0.3, -0.4), '难过': (-0.7, 0.3, -0.4), '低落': (-0.5, 0.2, -0.3),
        '愤怒': (-0.6, 0.8, 0.4), '生气': (-0.6, 0.8, 0.4),
        '恐惧': (-0.6, 0.7, -0.5), '焦虑': (-0.5, 0.7, -0.4), '紧张': (-0.4, 0.7, -0.3),
        '厌恶': (-0.6, 0.5, 0.2), '惊讶': (0.1, 0.8, 0.0), '中性': (0.0, 0.2, 0.0),
        '疲惫': (-0.3, 0.2, -0.4), '困': (-0.3, 0.2, -0.4),
        '喜欢': (0.6, 0.4, 0.2), '爱': (0.8, 0.5, 0.3),
    }
    v, a, d = table.get((label or '').strip(), (0.0, 0.2, 0.0))
    k = max(0.0, min(1.0, confidence))
    return P.Mood(v * k, a * k, d * k)


# 问句里的「槽位实词」：命中的记忆里出现同一个词，说明问的是同一件事。
# 只收名词/动词类实词。时间状语（今天/明天/昨天）故意不收——它们太泛，
# 「我明天穿什么」会被「用户明天要去成都出差」误判成相关（金标负例里有这条）。
_SLOT_KEYWORDS: tuple[str, ...] = (
    '住', '地址', '小区', '城市', '公司', '学校', '上班', '下班', '工作',
    '喜欢', '讨厌', '爱吃', '吃', '喝', '咖啡', '奶茶', '酒', '烟',
    '猫', '狗', '宠物', '名字', '生日', '年龄',
    '医院', '病', '药', '体检', '复查',
    '表白', '恋爱', '分手', '结婚', '男朋友', '女朋友', '老公', '老婆',
    '天气', '下雨', '雪', '热', '冷',
    '游戏', '电影', '追剧', '音乐', '旅行', '出差',
    '钱', '工资', '买房', '贷款', '车',
)

# 槽位词命中时放宽的相似度门槛（低于 0.76，但仍要 0.72 以上）
LEX_GATE_SLOT = 0.72
# 槽位词的口语变体：用户问「我有没有跟你表过白」，字面里没有「表白」二字，
# 但意思就是它。只做少量高确定性的归一，不做泛化改写。
_SLOT_ALIASES: tuple[tuple[str, str], ...] = (
    ('表过白', '表白'), ('表的白', '表白'), ('表的', '表白'),
    ('家住', '住'), ('住在', '住'),
)


def _slot_text(text: str) -> str:
    s = text or ''
    for a, b in _SLOT_ALIASES:
        s = s.replace(a, b)
    return s


# 槽位补检：主检索弃权后，只在「含槽位词的记忆」里再找一次。
# 这类问题的语义相似度天生偏低（问句是「我喜欢吃什么」，记忆是「用户喜欢吃火锅」），
# 但它们恰恰是「她该记得」的核心，不能跟着弃权一起丢。
SLOT_PROBE_MIN = 0.66
# 新情节与某条已知事实的相似度超过它，就认为「这句话说的就是那条事实」，不再存情节
FACT_DUP_SIM = 0.90
# 阶段下标 → 中文名（与 memory/store.py 的 _STAGE_NAMES 保持一致）
_STAGE_NAMES: tuple[str, ...] = ('陌生', '熟识', '亲密', '稳固')

#: 关系阶段 → 允许召回的最高亲密度。
#: 规格 §2.9：陌生/熟识阶段不召回亲密级记忆（刚认识就提私密事最像 bug）。
# 规格 §2.9 只要求「陌生/熟识不召回亲密级」——亲密级=intimacy 2/3，
# 日常(1)在陌生阶段也应可见，否则全新人格连「今天吃了什么」都记不住。
# 熟识(1) 放行到 2：谈工资、说累、聊家里事在这种关系里是日常，
# 只给 1 会把用户「今天刚说的」全挡在门外。真正的私密(3)仍要亲密以上。
_ALLOWED_INTIMACY: dict[int, int] = {0: 1, 1: 2, 2: 3, 3: 3}

#: 亲密度分级用的词。只做「宁高勿低」的粗分：拿不准就当日常（1），
#: 确实涉及隐私/创伤/钱的才升到 3。
_INTIMACY_SEVERE = (
    '秘密', '不敢说', '没人知道', '创伤', '自杀', '抑郁', '焦虑症', '病史',
    '工资', '存款', '欠', '债', '房贷', '网贷', '前任', '离婚', '出轨',
    '家里吵', '家暴', '被打', '确诊', '吃药', '住院', '手术',
)
_INTIMACY_HEALTH = (
    '住院', '手术', '确诊', '病史', '化疗', '抑郁症', '自残', '自杀',
    '家暴', '流产', '肿瘤', '癌', '精神科', '吃药', '复查',
)
_INTIMACY_MONEY = (
    '工资', '存款', '房贷', '欠债', '还债', '借款', '负债', '余额',
)
_INTIMACY_MID = (
    '喜欢你', '爱你', '想你', '亲', '抱', '抱抱', '撒娇', '害羞', '心动',
    '吃醋', '难过', '哭了', '委屈', '孤独', '害怕', '生日', '纪念日',
)


#: 「只跟你说」标记：真正把等级拉到 3 的不是话题本身，是这句话的**分享姿态**。
_INTIMACY_SECRET_MARK = (
    '秘密', '只告诉你', '只跟你说', '别告诉', '不要告诉', '没跟别人说',
    '没人知道', '不敢说', '第一次说', '只跟你说过',
)


_REL_DAY = (
    ('大后天', 3), ('后天', 2), ('明天', 1), ('明早', 1), ('明晚', 1),
    ('今天下午', 0), ('今天晚上', 0), ('今晚', 0), ('今天', 0),
)
_REL_WEEK = ('下周一', '下周二', '下周三', '下周四', '下周五', '下周六', '下周日')


def _relative_time_of(text: str, now):
    """从「明天/后天/下周X」这类说法里兜出一个事件时间。

    抽取器给不出 event_time 时，主动召回就没有锚点可挑（全库 event_time 为空），
    可日常里真正有用的锚点恰恰是这种相对说法。这里只兜最常见的几种，
    抽到了也只是给个日期（时分默认 12:00），够锚点用就行。
    """
    from datetime import datetime as _dt, timedelta as _td

    s = (text or '').strip()
    if not s:
        return None
    base = now or _dt.now()
    for word, delta in _REL_DAY:
        if word in s:
            return (base + _td(days=delta)).replace(hour=12, minute=0, second=0, microsecond=0)
    for idx, word in enumerate(_REL_WEEK, start=1):
        if word in s:
            days = (7 - base.weekday()) + (idx - 1)
            return (base + _td(days=days)).replace(hour=12, minute=0, second=0, microsecond=0)
    return None


def _intimacy_of(text: str) -> int:
    """把一句话粗分成 0 公开 / 1 日常 / 2 亲密 / 3 私密。

    早先「工资/房贷/住院」这类词一出现就打 3，结果「我发了工资」被当成私密，
    关系还在熟识阶段时这条记忆直接被门控藏掉——用户会觉得她「不记得我说过工资」。
    现在只有「敏感话题 + 只跟你说的姿态」才到 3；光有话题算 2（亲密），
    日常开口算 1。
    """
    s = (text or '').strip()
    if not s:
        return 0
    secret = any(k in s for k in _INTIMACY_SECRET_MARK)
    health = any(k in s for k in _INTIMACY_HEALTH)
    money = any(k in s for k in _INTIMACY_MONEY)
    # 3 级只给「秘密」与真健康隐私：这两类在陌生-熟识阶段确实不该被翻出来。
    if secret or health:
        return 3
    # 钱 / 家庭矛盾只是「不该到处说」，不等于亲密；一律打 3 会让熟识阶段根本召不回，
    # 表现为「她刚听你说工资，转头就说不记得」。
    if money or any(k in s for k in _INTIMACY_SEVERE):
        return 2
    if any(k in s for k in _INTIMACY_MID):
        return 2
    return 1





LEX_GATE_SIM = 0.76      # 低于它就必须有词面重叠才认
LEX_GATE_OVERLAP = 2     # 与 top1 共享的中文 bigram 数
PROBE_POOL_CAP = 400     # 探针最多给多少条候选算分（批量 embed 一次过）


def _bigrams(text: str) -> set[str]:
    """中文按字 bigram、英文数字按词，用来判断「问句和记忆有没有真的共享词面」。"""
    import re as _re

    grams: set[str] = set()
    for seg in _re.findall(r"[\u4e00-\u9fff]+|[A-Za-z0-9]+", text or ""):
        if seg.isascii():
            grams.add(seg.lower())
        else:
            grams.update(seg[i:i + 2] for i in range(len(seg) - 1))
    return grams


def _lex_overlap(query: str, content: str) -> int:
    return len(_bigrams(query) & _bigrams(content))


_INTENT_VERBS = [
    ("去哪", ("去", "到", "前往", "赶去", "回", "路过", "奔")),
    ("买什么", ("买", "购", "下单", "抢")),
    ("吃什么", ("吃", "喝", "点", "做饭", "下厨")),
    ("跟谁", ("和", "跟", "陪", "一起", "带着")),
]
_CN_DEMON = re.compile(r"[那这哪][个只条支件张次位种样些点份额部台把]")


def _intent_of(query: str) -> tuple[str, tuple[str, ...]] | None:
    q = query or ""
    if any(k in q for k in ("去哪", "去哪里", "去哪儿", "去的哪里")):
        return _INTENT_VERBS[0]
    if any(k in q for k in ("买什么", "买了什么", "买了啥")):
        return _INTENT_VERBS[1]
    if any(k in q for k in ("吃什么", "吃了什么", "吃了啥", "喝的什么")):
        return _INTENT_VERBS[2]
    if any(k in q for k in ("跟谁", "和谁", "谁一起", "陪谁")):
        return _INTENT_VERBS[3]
    return None


def _apply_time_anchor_rerank(query: str, rank: list) -> list:
    """P3：时间问句下，把带时间锚的候选软加权提上来（软加权，不是硬过滤）。

    实测小霜 243 条记忆仅 33.7% 有 event_time，「元旦表白」那条恰好没有，
    纯结构化直查会查不到；但 detect_time_cue 能从 content 认出「元旦」。
    时间锚 = event_time 非空 OR detect_time_cue(content)!=未标注，组合覆盖，
    加权 ×1.15 提序。不硬过滤——避免误杀没时间标注但语义正确的记忆。
    """
    if not rank or not any(k in (query or '') for k in (
            '什么时候', '啥时候', '几号', '哪天', '多久', '几点',
            '年前', '去年', '那天', '当时', '上次')):
        return rank
    try:
        from app.services.persona import detect_time_cue
    except Exception:  # noqa: BLE001
        return rank
    boosted = []
    for m, sc in rank:
        anchored = bool(getattr(m, 'event_time', None)) or (
            detect_time_cue(m.content or '') not in ('', '未标注'))
        boosted.append((m, sc * (1.15 if anchored else 1.0)))
    boosted.sort(key=lambda x: -x[1])
    return boosted


def _apply_intent_rerank(query: str, rank: list) -> list:
    """问「去哪儿」时，含「去/到/前往」的候选优先。

    金标里 `我昨天带猫去哪儿了` 的 top1 是「猫把水杯推下桌打碎了」——它有
    「猫」和「昨天」，却没有「去」这个动作。只靠向量相似度分不出「带它出门」
    和「它在屋里闯祸」，所以加一层轻量的意图动词加权。
    """
    hit = _intent_of(query)
    if not hit or not rank:
        return rank
    _name, verbs = hit
    scored = []
    for m, s in rank:
        txt = getattr(m, "content", "") or ""
        bonus = 0.08 if any(v in txt for v in verbs) else 0.0
        scored.append((m, float(s) + bonus, float(s)))
    scored.sort(key=lambda x: x[1], reverse=True)
    return [(m, s) for m, _s2, s in scored]


def _probe_vecs(pool: list, qv) -> list[tuple[object, float]]:
    """探针打分：优先用入库时存下的向量，只对缺向量的那条补算。

    改动前两次探针都要把候选文本重新 embed 一遍（40k 池下这一趟 0.6–1.0s）；
    向量在写入时已经算过并存进 `memory_items.vec`，这里直接点积就够——
    算法完全等价，只是不做重复前向。
    """
    out: list[tuple[object, float]] = []
    missing: list[object] = []
    for m in pool:
        v = getattr(m, "vec", None)
        if v is None:
            missing.append(m)
            continue
        out.append((m, P.cosine(qv, v)))
    if missing:
        vecs = store.embed([(m.content or "") for m in missing])   # 批量，仅补缺
        for m, mv in zip(missing, vecs):
            out.append((m, P.cosine(qv, mv)))
    return out


def _intent_probe(query: str, l3l2: list, backends):
    """意图探针：问「去哪儿」时，在所有候选里按「相似度 + 动作动词」重排。

    pipeline.retrieve 只把过线的 top1 交出来，拿不到完整排序，所以这里自己在
    候选池上重算一次：`猫把水杯推下桌打碎了` 有「猫/昨天」却没有「去」，
    `带团子去宠物医院` 有「去」——补 0.08 就能把后者顶上去。
    """
    hit = _intent_of(query)
    if not hit:
        return None
    _name, verbs = hit
    pool = [m for m in (l3l2 or [])
            if getattr(m, "status", None) != "archived"
            and getattr(m, "superseded_by", None) is None]
    if not pool:
        return None
    # 有「动作动词」的候选先单独成池：问「去哪儿」时，「在屋里打碎杯子」
    # 相似度可能更高，但它不是「去过某地」这类事实，不该排在前面。
    _verb_pool = [m for m in pool if any(v in (m.content or '') for v in verbs)]
    if not _verb_pool:
        # 一条都没提到这个动作，说明这件事根本没记过，探针无从下手。
        # 早返回也顺手挡住了「池子空了就扫全库逐条 embed」的 O(N) 开销
        # （40k 时那一趟要 1 秒以上，是 p95 离群的元凶）。
        return None
    pool = _verb_pool[:PROBE_POOL_CAP]
    try:
        qv = backends.embed(query)
        best, best_key, best_sim = None, -1.0, 0.0
        vecs = _probe_vecs(pool, qv)
        for m, sim in vecs:
            txt = m.content or ""
            key = sim + (0.08 if any(v in txt for v in verbs) else 0.0)
            if key > best_key:
                best, best_key, best_sim = m, key, sim
    except Exception as exc:  # noqa: BLE001
        logger.warning("[memory] 意图探针失败：%s", exc)
        return None
    # 动作动词池已把范围收窄到「真的做过这个动作」的候选，阈值放宽一档：
    if best is None or best_sim < max(0.55, P.ABSTAIN_MIN - 0.10):
        return None
    if _lex_overlap(query, best.content or "") < 1:
        return None
    return best, best_sim


def _pronoun_probe(query: str, l3l2: list, backends):
    """指代探针：「那支笔 / 那个地方」这种问法，把指代词剥掉再找一遍。

    用户口语里常说「我借给前台的那支笔」，而记忆原文是「一支黑色签字笔」。
    指代词会让向量相似度掉到 0.7 左右，被弃权线挡掉；把「那支」剥掉后问
    「我借给前台笔」，相似度和字面重合都够，就能捞回来。
    """
    q = query or ""
    if not _CN_DEMON.search(q):
        return None
    q2 = _CN_DEMON.sub("", q).replace("的的", "的").strip()
    if len(q2) < 3 or q2 == q:
        return None
    pool = [m for m in (l3l2 or [])
            if getattr(m, "status", None) != "archived"
            and getattr(m, "superseded_by", None) is None]
    if not pool:
        return None
    pool = pool[:PROBE_POOL_CAP]
    try:
        qv = backends.embed(q2)
        best, best_sim = None, -1.0
        for m, sim in _probe_vecs(pool, qv):
            if sim > best_sim:
                best, best_sim = m, sim
    except Exception as exc:  # noqa: BLE001
        logger.warning("[memory] 指代探针失败：%s", exc)
        return None
    if best is None or best_sim < P.ABSTAIN_MIN:
        return None
    if _lex_overlap(q2, best.content or "") < 1:
        return None
    return best, best_sim


def _slot_probe(query: str, l3l2: list, backends) -> tuple[object, float, list] | None:
    """主检索弃权后的槽位补检：只在与问句共享槽位词的记忆里找最佳一条。

    只在「查询里出现了槽位词」时触发，所以「你会唱歌吗」「讲个笑话」这类
    不含槽位词的负例根本走不到这里——这是它比放宽全局阈值更安全的原因。
    """
    _qs = _slot_text(query)
    slots = [k for k in _SLOT_KEYWORDS if k in _qs]
    if not slots:
        return None
    cands = [m for m in (l3l2 or [])
             if getattr(m, 'archived_at', None) is None
             and getattr(m, 'superseded_by', None) is None
             and any(k in (m.content or '') for k in slots)]
    if not cands:
        return None
    # 注意：backends.embed 是「单条文本 → 一个向量」的签名（传列表会抛
    # TextEncodeInput / 'float' object is not iterable）。这里逐条算，
    # 候选通常只有 1–5 条，开销可以忽略。
    try:
        qv = backends.embed(query)
        cvs = [backends.embed(m.content or '') for m in cands]
    except Exception as exc:  # noqa: BLE001
        logger.warning('[memory] 槽位补检向量化失败：%s', exc)
        return None
    best_i, best_sim = -1, -1.0
    for i, cv in enumerate(cvs):
        s = P.cosine(qv, cv)
        if s > best_sim:
            best_i, best_sim = i, s
    if best_i < 0 or best_sim < SLOT_PROBE_MIN:
        return None
    hit = cands[best_i]
    shared = [k for k in slots if k in (hit.content or '')]
    return hit, best_sim, shared


def _facts_only(user_id: int, persona_id: int, query: str) -> dict:
    """编码器没就绪时的降级：只给事实，不给情节。"""
    try:
        from app.db import session_scope
        with session_scope() as db:
            facts_text = _facts_all(db, persona_id)
    except Exception as exc:  # noqa: BLE001
        print(f'[memory] 事实降级注入失败：{type(exc).__name__}: {exc}', flush=True)
        facts_text = ''
    if isinstance(facts_text, (list, tuple)):
        facts_text = chr(10).join(str(x) for x in facts_text)
    facts_text = facts_text or ''
    text = ''
    if facts_text:
        # 冷启动这一轮没有情节，但事实必须照常给——用户第一句话问的就是「我是谁」
        text = '[已知事实]' + chr(10) + facts_text
    return {'action': 'abstain', 'text': text, 'injected': [], 'cold_facts_only': True}



# ---- 方案B：查询改写（只在主检索弃权后兜底，N 条改写，零常路开销）----
REWRITE_N = 5
REWRITE_ACCEPT = 0.66
REWRITE_ENABLED = False  # 实测无增益（90→90），默认关闭；留作答辩演示开关
_REWRITE_PROMPT = (
    '把用户这句话改写成 {n} 种更具体的说法，用于在个人长期记忆库里检索。'
    '要求：保留原意、不要换主题、不要加事实，只改变说法；'
    '尽量用"用户…"的陈述句式，越贴近"日记里怎么写"越好。'
    '只输出 JSON 数组，如 ["说法1","说法2"]，不要解释。'
)


def _rewrite_queries(query: str) -> list[str]:
    try:
        raw = _llm_sync(_REWRITE_PROMPT.format(n=REWRITE_N), query, max_tokens=220)
    except Exception:
        return []
    txt = (raw or '').strip()
    i, j = txt.find('['), txt.rfind(']')
    if i >= 0 and j > i:
        try:
            arr = json.loads(txt[i:j + 1])
            out = [str(x).strip() for x in arr if str(x).strip()]
            return out[:REWRITE_N]
        except Exception:
            return []
    return []


def _rewrite_probe(session, persona_id, query, qv, cand) -> object:
    """主检索弃权时用改写句再捞一遍：改写句只用来找候选，命中与否仍按原句相似度判。"""
    variants = _rewrite_queries(query)
    if not variants:
        return None
    by_id = {m.id: m for m in cand}
    picked = []
    for v in variants:
        try:
            vv = store.embed([v])[0]
        except Exception:
            continue
        for m in store.dense_search(session, persona_id, vv, 5):
            if m.id in by_id and all(m.id != x.id for x in picked):
                picked.append(m)
    if not picked:
        return None
    best, best_sim = None, 0.0
    for m in picked[:8]:
        try:
            mv = store.embed([m.content])[0]
        except Exception:
            continue
        s = float(P.cosine(qv, mv))
        if s > best_sim:
            best, best_sim = m, s
    if best is not None and best_sim >= REWRITE_ACCEPT:
        return best
    return None

def recall(user_id: int, persona_id: int, query: str, *,
           now: datetime | None = None, mood: P.Mood | None = None,
           session_gap_hours: float | None = None) -> dict:
    # 冷启动：bge-m3 还没读完时不做情节召回（稠密/稀疏两路都要编码器），
    # 只走「全量事实注入」。否则第一句话要陪着等 20 秒读模型。
    from app.memory import store as _st
    if not _st.model_ready():
        return _facts_only(user_id, persona_id, query)
    now = now or _now()
    stage = _stage_of(persona_id)
    with session_scope() as session:
        backends = store.build_backends(session, persona_id)
        qv = backends.embed(query)

        # 任务类指令（写代码/翻译/算数）不该翻记忆库：bge-m3 在中文短句上
        # 把「帮我写段代码」和「表白」也算到 0.69，硬阈值拦不住，只能先判意图。
        _task_q = ('帮我', '给我写', '写一段', '写个', '翻译', '总结一下', '算一下',
                   '怎么做', '怎么才能', '有什么方法', '代码',
                   '讲讲', '讲个', '你觉得我应该', '有什么建议', '该怎么办')
        if any(k in (query or '') for k in _task_q):
            data = {'action': 'abstain', 'injected': [], 'reranked': [],
                    'l4': [], 'samples': [], 'pool_size': 0, 'task_skip': True}
            return data

        # 问的是「对方」的状态（你今天心情怎么样 / 你在干嘛）：
        # 库里存的都是「用户自己的事」，注入进来就是串台。
        # 只要句子里没有「我/咱」，就把这类问句当成与记忆无关。
        _q = (query or '').lower()
        _about_other = any(k in _q for k in ('你', '妳', 'ta')) and             not any(k in _q for k in ('我', '咱'))
        if _about_other:
            return {'action': 'abstain', 'injected': [], 'reranked': [],
                    'l4': [], 'samples': [], 'pool_size': 0, 'task_skip': True,
                    'about_other': True}

        # 外部环境问句（天气/气温/新闻/行情/路况）：问的是世界，不是用户自己。
        # 句中没有「我/咱」时不翻记忆库——否则「今天天气怎么样」会把
        # 「用户说讨厌下雨天」塞进去（金标 2026-11-27 的弃权负例）。
        _external_q = ('天气', '下雨', '气温', '几度', '新闻', '股票', '行情',
                       '汇率', '油价', '限号', '路况', '几点了')
        if any(k in _q for k in _external_q) and not any(k in _q for k in ('我', '咱')):
            return {'action': 'abstain', 'injected': [], 'reranked': [],
                    'l4': [], 'samples': [], 'pool_size': 0, 'task_skip': True,
                    'external': True}

        # 候选池：三路各 20 条，去重后 ≤60，绝不全表物化（补丁 §12.3）
        dense = store.dense_search(session, persona_id, qv, P.DENSE_TOPK)
        sparse = store.sparse_search(session, persona_id, query, P.SPARSE_TOPK)
        ents = _q_entities(query)
        entity = store.entity_lookup(session, persona_id, ents)
        pool: dict[int, P.MemoryItem] = {}
        for seq in (dense, sparse, entity):
            for m in seq:
                pool.setdefault(m.id, m)
        l3l2 = list(pool.values())

        # 关系门控（规格 §2.9）：陌生/熟识不召回亲密级记忆。
        # 拿不准时放行（阀值按 stage 走，稳固 = 3 等于不剪）。
        _allow = _ALLOWED_INTIMACY.get(int(stage), 3)
        if _allow < 3 and l3l2:
            _ids = [m.id for m in l3l2]
            _im = {int(r[0]): int(r[1] or 0) for r in session.query(Row.id, Row.intimacy)
                   .filter(Row.id.in_(_ids)).all()}
            l3l2 = [m for m in l3l2 if _im.get(m.id, 0) <= _allow]

        ws = P.WorldState(now=now, session_gap_hours=session_gap_hours)
        # 「今天好累」这种口语不该把候选池压成当天（会杀掉几个月前的相关记忆），
        # 只有明确的追问时间才解析。
        _time_q = ('上次', '那次', '上回', '前几天', '昨天', '前天', '几号', '哪天',
                   '什么时候', '多久', '那天', '当时', '以前', '去年',
                   # 「三年前/两年前」也要走时间解析，否则会拿最近的事顶替
                   '年前')
        t_i = (P.parse_time_intent(query, now, now - timedelta(days=365 * 20))
               if any(k in (query or '') for k in _time_q) else None)
        # L4 事实库：与问句相关的前 5 条，直取不过时间闸（补丁 §11-2 指出原实现恒为 []）
        _l4 = _facts_for(session, persona_id, qv, query=query, limit=max(P.L4_TOPK, 8))
        data = P.retrieve(
            query, now=now, mood=mood or P.Mood(), stage=stage,
            q_entities=ents, l3l2=l3l2,
            l4_facts=[{'id': rid, 'text': txt, 'sim': round(sim, 4)} for sim, rid, txt in _l4],
            samples=[], backends=backends, time_intent=t_i, ws=ws,
        )
        # 方案B 兜底：主检索弃权时，用改写句再捞一遍（不改变常路延迟）
        if str(data.get('action', '')).startswith('abstain') and not data.get('task_skip') and REWRITE_ENABLED:
            _rh = _rewrite_probe(session, persona_id, query, qv, l3l2)
            if _rh is not None:
                data['action'] = 'inject_top1'
                data['injected'] = [_rh]
                data['rewrite_probe'] = True

        # 语义词面双条件闸：bge-m3 对无关中文短句也能给到 0.69–0.73，
        # 单靠阈值会把「你会唱歌吗」判成命中（实测金标负例 4/6 误注入）。
        # 这里要求「相似度够高」或者「和 top1 真的共享 ≥2 个字组」，否则降级弃权。
        # 意图探针：主检索只交出 top1，问「去哪儿」时可能被「在屋里闯祸」抢走，
        # 所以带动作动词的题目在这里重算一次完整候选。
        if _intent_of(query):
            try:
                _ih = _intent_probe(query, l3l2, backends)
            except Exception as exc:  # noqa: BLE001
                logger.warning('[memory] 意图探针异常：%s', exc)
                _ih = None
            if _ih is not None:
                _hit, _sim = _ih
                data['action'] = 'inject_top1'
                data['injected'] = [_hit]
                data['reranked'] = [(_hit, _sim)]
                data['intent_probe'] = round(_sim, 4)

        # 意图动词重排：问「去哪儿」时，带「去/到/前往」的候选优先
        if data.get('reranked'):
            data['reranked'] = _apply_intent_rerank(query, data['reranked'])
            # P3：时间问句下带时间锚的候选软加权提序（event_time + detect_time_cue 组合）
            data['reranked'] = _apply_time_anchor_rerank(query, data['reranked'])
            _by_score = {id(m): s for m, s in data['reranked']}
            data['injected'] = sorted(
                data.get('injected') or [],
                key=lambda m: _by_score.get(id(m), 0.0), reverse=True)

        if str(data.get('action', '')).startswith('inject'):
            _rank = data.get('reranked') or []
            if _rank:
                # 第三条件：共享槽位实词（住/喜欢/医院/表白…）。只靠 cos + bigram 时，
                # 「我住在哪儿」与「用户住在成都市…」只共享「住在」一组、sim 0.73 会被拦。
                # 注意：必须对**每个**注入候选逐条判，原来只判 top1，
                # 导致第 2~5 名 cos 0.66-0.70 也照样进提示词。
                _sim_by_id = {id(m): float(s) for m, s in _rank}
                _qs_norm = _slot_text(query)
                _kept, _blocked = [], []
                for _m in (data.get('injected') or []):
                    _sim = _sim_by_id.get(id(_m), 0.0)
                    _content = _m.content or ''
                    _ov = _lex_overlap(query, _content)
                    _slot = [k for k in _SLOT_KEYWORDS
                             if k in _qs_norm and k in _content]
                    # P2 完成（2026-12-15）：cross-encoder 已在 pipeline 逐条判相关性，
                    # 旧 bge 余弦刻度闸（0.76/0.72）和字面重合兜底（LEX_GATE_OVERLAP=2）
                    # 都是冗余——实测会误拦 0.55 的「元旦表白」。现在只认
                    # cross-encoder 分数（标定：正例≥0.3），槽位词仅留作审计字段。
                    _pass = _sim >= 0.30
                    if _pass:
                        _kept.append(_m)
                    else:
                        _blocked.append({'sim': round(_sim, 4), 'overlap': _ov,
                                         'slot': _slot[:4]})
                # 时间问句收紧（2026-12-15 按 cross-encoder 刻度重新标定）：
                # 曾用 0.85 卡 bge 余弦；P1 换 cross-encoder 后一度删除，
                # 实测删掉会让「反复追问…表白时间、下班回家」这类历史缝合怪
                # （分数 0.82/0.2）混进「何时」问句的溯源。故恢复，阈值 0.85
                # 是在 cross-encoder 刻度下实测标定的：表白正例 0.89 过、缝合怪 0.82 挡。
                # 「何时」精确答案的根治仍是 P3 结构化直查（memory_items.event_time）。
                if any(k in (query or '') for k in (
                        '什么时候', '啥时候', '几号', '哪天', '多久', '几点',
                        '年前', '去年', '那天', '当时')):
                    _meta_noise = ('反复追问', '追问对方', '问过很多遍', '又问', '询问自己')
                    _strict = [m for m in _kept
                               if _sim_by_id.get(id(m), 0.0) >= 0.85
                               and not any(k in (m.content or '') for k in _meta_noise)]
                    if _strict:
                        _kept = _strict
                if _kept:
                    data['injected'] = _kept
                else:
                    data['action'] = 'abstain'
                    data['injected'] = []
                if _blocked:
                    data['lexical_gate'] = _blocked[:4]

        # 槽位补检：主检索说弃权，但查询里有槽位词 → 在含槽位词的记忆里再捞一次
        if data.get('action') == 'abstain':
            _pr = None
            try:
                _pr = _pronoun_probe(query, l3l2, backends)
            except Exception as exc:  # noqa: BLE001
                logger.warning('[memory] 指代探针异常：%s', exc)
            if _pr is not None:
                _hit, _sim = _pr
                data['action'] = 'inject_top1'
                data['injected'] = [_hit]
                data['reranked'] = [(_hit, _sim)]
                data['pronoun_probe'] = round(_sim, 4)

        if data.get('action') == 'abstain':
            try:
                _probe = _slot_probe(query, l3l2, backends)
            except Exception as exc:  # noqa: BLE001
                logger.warning('[memory] 槽位补检失败：%s', exc)
                _probe = None
            if _probe is not None:
                _hit, _sim, _shared = _probe
                data['action'] = 'inject_top1'
                data['injected'] = [_hit]
                data['reranked'] = [(_hit, _sim)]
                data['slot_probe'] = {'sim': round(_sim, 4), 'kw': _shared[:4]}

        # 近重复折叠：同一个连通分量只留第一条，避免一次注入里出现三条同义记忆
        # 兜底闸：归档 / 被取代的条目一律不许进注入（槽位补检等旁路曾经漏过）
        if data.get('injected'):
            _ids = [int(dm.id) for dm in data['injected'] if dm.id]
            if _ids:
                _dead = {int(r[0]) for r in session.query(Row.id).filter(
                    Row.id.in_(_ids),
                    (Row.status == 'archived') | (Row.superseded_by.isnot(None))
                ).all()}
                if _dead:
                    data['injected'] = [dm for dm in data['injected']
                                        if int(dm.id) not in _dead]
                    data['reranked'] = [(m, sc) for m, sc in (data.get('reranked') or [])
                                        if int(getattr(m, 'id', 0) or 0) not in _dead]

        if data.get('injected'):
            try:
                _kept, _groups = _collapse_groups(session, persona_id, data['injected'])
                if _groups:
                    data['injected'] = _kept
                    data['folded'] = _groups
            except Exception as exc:  # noqa: BLE001
                logger.warning('[memory] 近重复折叠失败：%s', exc)

        # on_hit 是纯函数，副作用落库
        # 2026-11-27 修：不能拿 dm.last_hit_at 判断「这一轮是否被奖励」——
        # 它带着上次命中的旧时间戳，导致 weak hit（sim<P.MIN_SIM_FOR_BOOST）
        # 也会 +hit_count。这里按本轮 reranked 的真实相似度重判一次。
        _sim_now = {int(getattr(m, 'id', 0) or 0): float(s)
                    for m, s in (data.get('reranked') or [])}
        for dm in data.get('injected') or []:
            # 并发安全：hit_count / injected_count 都是「读 → +1 → 写回」，
            # 两个请求同轮命中同一条会互相覆盖。先 with_for_update() 拿行锁再算。
            row = (session.query(Row)
                   .filter(Row.id == dm.id)
                   .with_for_update()
                   .first())
            if row is None:
                continue
            row.injected_count = int(row.injected_count or 0) + 1
            sim_now = _sim_now.get(int(getattr(dm, 'id', 0) or 0), 0.0)
            # 只有 sim 到奖励线才算「命中」；低于线只记注入次数，不动衰减时钟
            if sim_now >= P.MIN_SIM_FOR_BOOST:
                # 2026-11-27 修：原来只把 dm 上的旧字段抄回 row（dm 是 recall 前读出的
                # 快照，stability/last_hit_at 都是旧值），于是 hit_count 涨了、τ 不动。
                # 正确做法：以加锁读到的 row 为准，调契约里的 on_hit() 算新值再落库。
                dm.hit_count = int(row.hit_count or 0)
                dm.stability_days = float(row.stability_days
                                          or P.BASE_TAU.get(row.slot, 43.0))
                dm.importance = row.slot or dm.importance
                dm.archived_at = None          # row 已是 active（上面没过滤到归档）
                if P.on_hit(dm, now, sim_now):
                    row.hit_count = int(dm.hit_count or 0)
                    row.stability_days = float(dm.stability_days)
                    row.last_hit_at = dm.last_hit_at
        # 注意：这里**不能** bump。命中只改 hit_count / last_hit_at / stability_days，
        # 这三列都不进索引（矩阵和 BM25 只看 vec 与 content）——
        # 一 bump 就等于每轮都让索引重建一次，而且是重建在事件循环里。
        # 只有真正改变 content/vec 的写入才 bump（见 remember_turn）。

    data['pool_size'] = len(l3l2)
    return data


# ------------------------------------------------------------------ 提示词

def world_block(now: datetime | None = None, session_gap_hours: float | None = None) -> str:
    now = now or _now()
    return P.world_prompt_block(P.WorldState(now=now, session_gap_hours=session_gap_hours))


# ---------------------------------------------------------------- L4 事实库
_FACT_STAMP: dict = {}
_FACT_CACHE: dict = {}


def _fact_version(session, persona_id: int) -> int:
    """事实表的轻量版本号：行数 + 最大 id。变了就重建缓存。"""
    try:
        n, mx = session.execute(
            sql_text('SELECT COUNT(*), COALESCE(MAX(id),0) FROM persona_facts WHERE persona_id=:p'),
            {'p': persona_id}).fetchone()
        return int(n or 0) * 1000003 + int(mx or 0)
    except Exception:
        return 0


def _fact_index(session, persona_id: int):
    """返回 [(id, text, vec)]，按 persona 缓存；新增事实时才重算。"""
    ver = _fact_version(session, persona_id)
    hit = _FACT_CACHE.get(persona_id)
    if hit and _FACT_STAMP.get(persona_id) == ver:
        return hit
    rows = session.execute(
        sql_text('SELECT id, category, content FROM persona_facts WHERE persona_id=:p ORDER BY id'),
        {'p': persona_id}).fetchall()
    kept = [(int(r[0]), (r[2] or '').strip()) for r in rows]
    kept = [(rid, txt) for rid, txt in kept if txt]
    texts = [txt for _, txt in kept]
    vecs = store.embed(texts) if texts else []
    items = []
    for (rid, txt), v in zip(kept, vecs):
        items.append((rid, txt, v))
    _FACT_CACHE[persona_id] = items
    _FACT_STAMP[persona_id] = ver
    return items


#: 问句 → 事实用词的口语映射。事实写的是「家住成都市…」「16 点下班」，
#: 而用户问的是「地址」「几点」，字面 bigram 对不上，先补一层同义扩展。
_EXPAND = (
    (('地址', '住哪', '住哪儿', '家在', '门牌', '住址'), ' 住在 家住 号 小区 门牌'),
    (('几点', '什么时候', '多久', '啥时候'), ' 点 上班 下班 起床 睡觉 出门'),
    (('生日', '多大', '几岁'), ' 生日 年 月 号 岁'),
    (('名字', '叫什么', '咋称呼'), ' 叫 名字 称呼'),
    (('上班', '工作', '单位'), ' 上班 工作 单位 店 '),
    (('回家', '到家'), ' 回家 到家 '),
)


def _expand_query(query: str) -> str:
    q = query or ''
    extra = []
    for keys, add in _EXPAND:
        if any(k in q for k in keys):
            extra.append(add)
    return q + ''.join(extra) if extra else q


def _facts_all(session, persona_id: int, char_cap: int = 2000,
               query: str = '') -> list:
    """取这个人格的事实：与当前问句相关的优先，其次关系基线，最后按 id 补足。

    原实现按 id 全量塞进 char_cap。人格导入后事实有 179 条时，排在后面的
    等于没给模型（2026-11-26 实测「工资」那条落到第 3979 字符，她答不上来）。
    现在三段取：① 与问句字面重合最高的事实（最多 24 条）
    ② subject=relation 的关系基线（最多 6 条）③ 其余按 id 顺序补到 char_cap。
    query 为空时退回原来的「按 id 全量」行为。
    """
    try:
        rows = session.execute(
            sql_text('SELECT id, category, content, subject FROM persona_facts '
                     'WHERE persona_id=:p ORDER BY id'),
            {'p': persona_id}).fetchall()
    except Exception as exc:
        logger.warning('[memory] 事实库读取失败：%s', exc)
        return []
    items = []
    for rid, cat, content, subject in rows:
        txt = (content or '').strip()
        if txt:
            items.append((int(rid), (subject or 'unknown'), (cat or 'fact'), txt))
    if not items:
        return []

    order = list(items)
    if query:
        scored = sorted(items, key=lambda it: _lex_overlap(query, it[3]),
                        reverse=True)
        head = [it for it in scored if _lex_overlap(query, it[3]) > 0][:24]
        rel = [it for it in items if it[1] == 'relation'][:6]
        taken = {it[0] for it in head + rel}
        order = head + rel + [it for it in items if it[0] not in taken]

    out, total, seen = [], 0, set()
    for _rid, subject, cat, txt in order:
        if txt in seen:
            continue
        if total + len(txt) > char_cap and out:
            break
        out.append((subject, cat, txt))
        seen.add(txt)
        total += len(txt)
    return out


def _facts_for(session, persona_id: int, qv, query: str = '',
               limit: int = 8, char_cap: int = 560) -> list:
    """挑事实：字面重合优先、语义相似兜底，并按字面去重。

    事实库是「关于对方的硬信息」（住址、作息、关系），问句里往往出现
    「地址 / 几点 / 上班」这类词，但事实本身写的是「住在成都市…」「16 点下班」，
    纯 cosine 分不出该给哪条（bge-m3 对短句普遍 0.4–0.7）。所以这里用
    字面 bigram 重合做第一信号，语义分只当兜底。_lex_overlap 定义在本文件上方。
    """
    try:
        items = _fact_index(session, persona_id)
    except Exception as exc:
        logger.warning('[memory] 事实库读取失败：%s', exc)
        return []
    if not items:
        return []
    import math

    _q = _expand_query(query)
    _expanded = _q != (query or '')
    scored = []
    for rid, txt, v in items:
        sim = 0.0
        try:
            dot = sum(a * b for a, b in zip(qv, v))
            na = math.sqrt(sum(a * a for a in qv)) or 1.0
            nb = math.sqrt(sum(b * b for b in v)) or 1.0
            sim = dot / (na * nb)
        except Exception:
            sim = 0.0
        ov = _lex_overlap(_q, txt) if _q else 0
        # 字面重合一票顶 0.35 相似度；问句无字面命中时纯靠 sim 排序
        score = ov * 0.35 + sim
        scored.append((score, ov, sim, rid, txt))

    scored.sort(key=lambda x: x[0], reverse=True)

    picked, seen = [], []
    total = 0
    for score, ov, sim, rid, txt in scored:
        # 事实库的信噪比靠字面：没有任何字面重合时，只有非常像才放行
        # （实测 bge-m3 对无关短句也有 0.65–0.75，光看 sim 会把全部事实都放进来）
        _need = 1 if _expanded else 2
        if ov < _need and sim < 0.80:
            continue
        grams = set(_bigrams(txt))
        dup = False
        for prev in seen:
            inter = len(grams & prev)
            union = len(grams | prev) or 1
            if inter / union >= 0.55:
                dup = True
                break
        if dup:
            continue
        if total + len(txt) > char_cap and picked:
            break
        picked.append((round(sim, 4), rid, txt))
        seen.append(grams)
        total += len(txt)
        if len(picked) >= limit:
            break
    return picked


def _render(items: list) -> str:
    if not items:
        return ''
    lines = []
    for m in items:
        ts = P.relative_time_str(m.event_time or m.created_at, _now())
        lines.append(f'- {ts}：{m.content}')
    return '\n'.join(lines)


def prompt_block(user_id: int, persona_id: int, query: str, *,
                 now: datetime | None = None, mood: P.Mood | None = None,
                 session_gap_hours: float | None = None) -> tuple[str, dict]:
    """返回 (要拼进 system prompt 的文本, 运维元数据)。异常一律降级为空串。"""
    now = now or _now()
    try:
        data = recall(user_id, persona_id, query, now=now, mood=mood,
                      session_gap_hours=session_gap_hours)
    except Exception as exc:
        logger.warning('[memory] 检索失败，本轮不注入：%s', exc)
        return '', {'error': str(exc)[:120], 'action': 'error'}

    # 相似分：reranked 里 (item, score)，按 id 取，供「为什么这么说」溯源如实展示。
    _scores = {int(getattr(m, 'id', 0) or 0): float(sc)
               for m, sc in (data.get('reranked') or [])}
    # shown：这一轮真正注入提示词的记忆内容，trace_meta 会写进 messages.meta_json。
    # 以前 trace 的 memories 恒空（v1/v2 已移除），前端因此永远显示
    # 「没调用记忆，顺着当下聊的接的」——即便实际注入了 5 条。这里如实带出。
    _shown = [{'id': int(m.id),
               'content': str(m.content or '')[:80],
               'similarity': round(_scores.get(int(m.id), 0.0), 3)}
              for m in (data.get('injected') or []) if m.id]
    meta = {
        'action': data.get('action'),
        'pool_size': data.get('pool_size'),
        'injected': [m.id for m in data.get('injected') or []],
        'sim1': round(data['reranked'][0][1], 4) if data.get('reranked') else 0.0,
        'shown': _shown,
    }
    body = _render(data.get('injected') or [])
    # 全量事实：每轮都带上这个人格的全部已知事实（用户明确要求），
    # 不再走 pipeline 的 l4[:L4_TOPK] 截断。
    try:
        with session_scope() as _s:
            _rows = _facts_all(_s, persona_id, query=query)
    except Exception as exc:
        logger.warning('[memory] 全量事实注入失败：%s', exc)
        _rows = []
    # 按「这条事实讲的是谁」分组：用户自己的作息 vs 她自己的作息。
    # 用户 2026-11-24 指出：11 条事实里混着两个人的作息，没有「我」的是她的。
    # 不分组的话她会把「10 点上班」当成用户的事，答错人称。
    _by_subject = {'user': [], 'persona': [], 'relation': [], 'unknown': []}
    for _subj, _cat, _txt in _rows:
        _key = _subj if _subj in _by_subject else 'unknown'
        if _key == 'unknown' and _cat == 'relation':
            _key = 'relation'
        _by_subject[_key].append(_txt)
    l4_lines = []
    if _by_subject['user']:
        l4_lines.append('· 关于用户本人（他说「我」时指的就是这些）：')
        l4_lines += [f"  - {x}" for x in _by_subject['user']]
    if _by_subject['persona']:
        l4_lines.append('· 关于你自己（你的作息与习惯，不是用户的）：')
        l4_lines += [f"  - {x}" for x in _by_subject['persona']]
    if _by_subject['relation']:
        l4_lines.append('· 你们之间：')
        l4_lines += [f"  - {x}" for x in _by_subject['relation']]
    if _by_subject['unknown']:
        l4_lines.append('· 其它：')
        l4_lines += [f"  - {x}" for x in _by_subject['unknown']]
    parts = []
    if body:
        parts.append(f'[记忆参考]\n{body}\n（以上是你们之间真实发生过的事；与当前话题无关就不要提。）')
    if l4_lines:
        parts.append('[已知事实]\n' + '\n'.join(l4_lines) +
                     '\n（这些是你已经知道、关于对方的事实。被问到时直接照实回答，'
                     '不要说「记不清」「不知道」，也不要顺着对方猜。）')
    if not parts:
        return '', meta
    meta['l4'] = len(l4_lines)
    # 溯源用：把真正注入的已知事实前 5 条带出去。_facts_all 已按相关性排序，
    # 全量塞进 trace 会撑大库，这里截断；subject 让前端知道是「她自己」还是「用户」。
    # 上一版只记了 l4 条数，前端于是只看到 v3 召回为空 → 误报「没调用记忆」，
    # 而「下午16点下班」这类回答依据其实来自这里。
    # 关键：溯源展示必须沿用 _rows 的「相关性排序」，不能用下面按 subject
    # 分组后的 _by_subject——那会把「住哪/几点上班」这类常驻背景顶到前面，
    # 用户问「表白那天」却看到一堆作息，误以为检索全错了。
    # 只带与当前问句有字面重合的事实；常驻背景照常进 prompt 给模型，但
    # 不塞进「想起的事」面板（它不是「想起」的，是每轮常驻的）。
    _facts_flat = []
    for _subj, _cat, _txt in _rows:
        if _lex_overlap(query or '', _txt) > 0:
            _facts_flat.append({'subject': _subj, 'content': str(_txt)[:80]})
    meta['l4_shown'] = _facts_flat[:5]
    return '\n'.join(parts), meta


# ------------------------------------------------------------------ 固化

def _llm_facts(text: str) -> list[str]:
    """语义化第一步：这条情节里有哪些长期事实。"""
    raw = _llm_sync(FACT_PROMPT, (text or '')[:600], max_tokens=300)
    data = _parse_json(raw)
    facts = data.get('facts')
    if not isinstance(facts, list):
        return []
    out = []
    for f in facts:
        if isinstance(f, str):
            f = f.strip()
            if 4 <= len(f) <= 120:
                out.append(f)
    return out[:4]


def _llm_gist(text: str) -> str:
    """语义化第二步：把情节压成一句 gist。失败就截断兜底，绝不返回空。"""
    try:
        body = _llm_sync(GIST_PROMPT, (text or '')[:600], max_tokens=120)
        body = (body or '').strip().strip('"').strip()
    except Exception as exc:
        logger.warning('[memory] gist 生成失败：%s', exc)
        body = ''
    if not body:
        body = (text or '')[:60]
    return body[:120]


# 时间替换类冲突：pipeline 的 _NEGATION_PAIRS 只认「喜欢/讨厌」这种反义词对，
# 治不了「住在成都 → 搬到重庆」「在店里上班 → 离职」这类"旧状态被新事件取代"。
# 这一层不碰 pipeline（权威算法在那边），在服务层补一条「同槽位 + 变更动词」的判定。
_SLOT_WORDS = {
    'residence': ('住', '搬', '小区', '城市', '家'),
    'work': ('上班', '工作', '公司', '入职', '离职', '辞职', '转正', '工资', '店'),
    'relation': ('情侣', '恋爱', '表白', '分手', '结婚', '老公', '老婆', '对象'),
    'health': ('病', '住院', '手术', '体检', '药'),
}
_CHANGE_MARKERS = ('搬到', '搬去', '搬了', '搬家', '换了', '换到', '改成', '改为',
                   '不再', '不做了', '离职', '辞职', '分手', '离婚', '毕业', '退休')


def _slots_of(text: str) -> set:
    return {name for name, words in _SLOT_WORDS.items()
            if any(w in text for w in words)}


def _temporal_override(new_fact: str, l4: list) -> Optional[int]:
    """新事实带「变更动词」且与旧事实同槽位 → 返回要覆盖的旧事实 id。"""
    if not any(m in new_fact for m in _CHANGE_MARKERS):
        return None
    new_slots = _slots_of(new_fact)
    if not new_slots:
        return None
    for fid, old in reversed(l4):
        if not old or any(m in old for m in _CHANGE_MARKERS):
            continue
        if (new_slots & _slots_of(old)) and old.strip() != new_fact.strip():
            return int(fid)
    return None


# 数值/时刻型替换：同一句话只改了时间或数字（10:00 -> 10:30、六千 -> 八千），
# 没有「搬到 / 换了」这类变更动词，靠「带时间词 + 余弦高」判定是同一件事的新取值。
_TIME_HINT = re.compile(r'(\d{1,2}\s*[:：]\s*\d{2})|(\d{1,2}\s*点(半|\d{1,2}分?)?)'
                        r'|(凌晨|早上|上午|中午|下午|傍晚|晚上|半夜)')
_NUM_HINT = re.compile(r'[0-9０-９一二三四五六七八九十百千万两]{1,4}\s*'
                       r'(点|分|时|小时|分钟|块钱|块|元|万|千|百|岁|次|天|个月|年)')


def _has_time(text: str) -> bool:
    return bool(_TIME_HINT.search(text or ''))


def _has_number(text: str) -> bool:
    return bool(_NUM_HINT.search(text or ''))


def _numeric_override(new_fact: str, l4: list, embed) -> Optional[int]:
    """同一条事实只改了个数 -> 返回要覆盖的旧事实 id。

    判据（两个都必须成立）：
      1. 两条都带时间/数字，否则不是「改值」而是「另一件事」；
      2. 余弦 >= 0.85（都带时间）/ 0.88（靠槽位词兜底）。
    只在显式传了 embed 回调时才跑，embed 失败直接返回 None（宁可不覆盖，也不要乱覆盖）。
    """
    if not (_has_time(new_fact) or _has_number(new_fact)):
        return None
    try:
        nv = embed(new_fact)
    except Exception:
        return None
    new_slots = _slots_of(new_fact)
    for fid, old in reversed(l4):
        if not old or old.strip() == new_fact.strip():
            continue
        both_time = _has_time(new_fact) and _has_time(old)
        both_num = _has_number(new_fact) and _has_number(old)
        if not (both_time or both_num):
            continue
        if not (both_time or (new_slots & _slots_of(old))):
            continue
        try:
            ov = embed(old)
        except Exception:
            continue
        sim = float(P.cosine(nv, ov))   # P.cosine 返回的本来就是相似度（1 = 完全一致）
        need = 0.85 if both_time else 0.88
        if sim >= need:
            return int(fid)
    return None


_PRED_RE = re.compile(r'^(?:用户|她|他)?\s*(喜欢|爱|讨厌|不吃|不吃|吃|喝|玩|看|听|住|在|做|上班|下班)')


def _pred_obj(text: str) -> tuple[str, str]:
    """把一句话拆成（谓词, 宾语）。拆不出来就返回 ('', text)。"""
    t = (text or '').strip().rstrip('。！!？?')
    for lead in ('用户', '我', '她', '他'):
        if t.startswith(lead):
            t = t[len(lead):].strip()
    m = _PRED_RE.match(t)
    if not m:
        return '', t
    pred = m.group(1)
    obj = t[m.end():].strip()
    obj = re.sub(r'^(很|挺|超|特别|比较|不太)?(喜欢|爱|讨厌|吃|喝|玩|看)?', '', obj).strip()
    return pred, obj


def _subsumption_override(new_fact: str, l4: list) -> Optional[int]:
    """「喜欢面」→「喜欢红烧牛肉面」这类**收窄**：用更具体的那条覆盖旧的泛化那条。

    判定：谓词相同（喜欢/爱/吃/喝…）且旧宾语是新宾语的子串（或反过来），
    取更长的那个当最终内容。注意这只处理「范围收窄」，不处理「喜欢/讨厌」这种反转
    ——那由 pipeline 的 detect_conflict 负责，两件事不能混。
    """
    np_, no_ = _pred_obj(new_fact)
    if not np_ or not no_ or len(no_) < 1:
        return None
    for row in l4:
        op, oo = _pred_obj(getattr(row, 'content', '') or '')
        if not op or not oo:
            continue
        if op != np_:
            continue
        if oo == no_:
            continue
        # 「面」⊂「红烧牛肉面」→ 新的更具体，覆盖旧的
        if oo in no_ and len(no_) > len(oo):
            return int(row.id)
        # 反过来的情形（旧的具体、新的泛化）不覆盖：泛化不构成新信息
    return None


def _write_facts(session, persona_id: int, facts: list[str], now: datetime) -> int:
    """把事实写进 persona_facts；与现有事实冲突时就地更新那一条，不留重复行。

    为什么是"就地更新"而不是"标 superseded 再加一条"：这张表会被整段注入提示词，
    同一个槽位留两行互相打架的内容，模型会随机挑一条，等于把矛盾交给了运气。
    """
    from app.models import PersonaFact

    facts = [f.strip() for f in (facts or []) if f and f.strip()]
    if not facts:
        return 0

    rows = (session.query(PersonaFact.id, PersonaFact.content)
            .filter(PersonaFact.persona_id == persona_id).all())
    l4 = [(int(r[0]), (r[1] or '')) for r in rows]
    written = 0
    for fact in facts:
        if any(fact == old.strip() for _fid, old in l4):
            continue
        ov_id = _temporal_override(fact, l4)
        if ov_id is None:
            ov_id = _numeric_override(fact, l4, lambda s: store.embed([s])[0])
        if ov_id is None:
            ov_id = _subsumption_override(fact, l4)
        if ov_id is not None:
            session.query(PersonaFact).filter(PersonaFact.id == ov_id).update(
                {PersonaFact.content: fact,
                 PersonaFact.confidence: 0.9,
                 PersonaFact.weight: 1.0}, synchronize_session=False)
            l4 = [(fid, fact if fid == ov_id else txt) for fid, txt in l4]
            logger.info('[memory] 事实时间替换 id=%s -> %s', ov_id, fact[:40])
            written += 1
            continue
        try:
            action, old_id = P.apply_fact(fact, l4, lambda s: store.embed([s])[0])
        except Exception as exc:
            logger.warning('[memory] 事实比对失败，按新增处理：%s', exc)
            action, old_id = 'add', None
        if action == 'override' and old_id is not None:
            session.query(PersonaFact).filter(PersonaFact.id == old_id).update(
                {PersonaFact.content: fact,
                 PersonaFact.confidence: 0.9,
                 PersonaFact.weight: 1.0}, synchronize_session=False)
            l4 = [(fid, fact if fid == old_id else txt) for fid, txt in l4]
            logger.info('[memory] 事实覆盖 id=%s -> %s', old_id, fact[:40])
            written += 1
            continue
        subject = 'user' if fact.startswith('用户') else 'persona'
        category = 'relation' if any(k in fact for k in ('关系', '情侣', '表白',
                                                         '喜欢', '爱')) else 'life'
        row = PersonaFact(persona_id=persona_id, category=category, content=fact,
                          subject=subject, importance=1.0, weight=1.0, hit_count=0,
                          protected=0, source='semanticize-w', confidence=0.8,
                          evidence='')
        session.add(row)
        session.flush()
        l4.append((int(row.id), fact))
        written += 1
    return written


def consolidate(user_id: int, persona_id: int, *, mode: str = 'light',
                budget_seconds: float = 180.0, now: datetime | None = None) -> dict:
    """归档分流 + 语义化 + 聚类成 L2。

    这是**唯一**在生产里跑的固化路径。pp/memory/pipeline.py 里那份
    weekly_job() 是权威文件里的参考实现，本项目没有接它——两者的差别在于：
      · weekly_job 是「拿一批 MemoryItem 进来、算完返回」，不碰数据库；
      · 这里要处理 keyset 分页、外键、语义化后写 persona_facts、失败回滚，
        还必须能按预算中断（用户晚上关机，跑不完要能续）。
    结论：不是重复实现，是「算法」与「落库调度」的分层。weekly_job 保留原样
    作为对照物，改算法参数仍以它为唯一依据，但不要再接一条并行的固化路径，
    否则同一条记忆会被两套规则轮流归档。

    两个关键点（都是审查里指出来的）：
    1. **分页**：用 keyset（id > last_id）而不是 limit(5000)。没有 ORDER BY 的
       limit 每次都只看同一批，表一变大后半截永远轮不到归档。
    2. **不物化 vec**：归档判定只需要几列标量；把 1024 维 blob 拉进 ORM
       再只用来算 retention，是纯粹的浪费。向量只在聚类这一步按需取。
    """
    now = now or _now()
    started = datetime.now()
    out = {'mode': mode, 'archived': 0, 't3_downgraded': 0, 'clusters': 0,
           'semanticized': 0, 'facts': 0, 'scanned': 0, 'elapsed': 0.0}

    def _left() -> float:
        return budget_seconds - (datetime.now() - started).total_seconds()

    with session_scope() as session:
        # ① T3 容量上限：按最近命中时间保留 200 条，其余降档 T2
        t3_ids = [
            int(r[0]) for r in (
                session.query(Row.id)
                .filter(Row.persona_id == persona_id, Row.layer == 'L3',
                        Row.status != 'archived', Row.slot == 'T3')
                .order_by(Row.last_hit_at.asc(), Row.id.asc())
                .limit(2000).all()
            )
        ]
        demote = t3_ids[:max(0, len(t3_ids) - 200)]
        if demote:
            session.query(Row).filter(Row.id.in_(demote)).update(
                {Row.slot: 'T2', Row.stability_days: P.BASE_TAU['T2']},
                synchronize_session=False)
            out['t3_downgraded'] = len(demote)

        # ② 归档分流：keyset 分页
        last_id = 0
        batch = 300
        # 这三个列表必须在循环外初始化：原来写在 while 体内，
        # 没有任何待归档记忆的人格会直接 break 到循环后，触发 UnboundLocalError。
        archive_ids: list[int] = []
        shrink: list[tuple[int, str]] = []
        sem_todo: list[tuple] = []
        while _left() > 5:
            rows = (
                session.query(Row.id, Row.value, Row.gist, Row.slot,
                              Row.stability_days, Row.created_at, Row.last_hit_at,
                              Row.valence, Row.arousal)
                .filter(Row.persona_id == persona_id, Row.layer == 'L3',
                        Row.status != 'archived', Row.id > last_id)
                .order_by(Row.id.asc()).limit(batch).all()
            )
            if not rows:
                break
            last_id = int(rows[-1][0])
            out['scanned'] += len(rows)

            archive_ids = []
            shrink = []
            sem_todo = []
            for rid, value, gist, slot, stab, created, hit, val, aro in rows:
                m = _Light(slot or 'T1', stab or P.BASE_TAU.get(slot or 'T1', 43.0),
                           created or now, hit, val or 0.0, aro or 0.0)
                if P.retention(m, now) >= P.ARCHIVE_R:
                    continue
                if (slot or 'T1') in ('T0', 'T1'):
                    archive_ids.append(int(rid))
                elif (slot or 'T1') == 'T2':
                    # 语义化：把细节压成 gist、把事实沉淀进 persona_facts
                    # （旧版本在这里直接截断前 60 字，等于把记忆丢了一半）
                    sem_todo.append((int(rid), value or '', slot or 'T2',
                                     stab, created, hit, val or 0.0, aro or 0.0))
                # T3 永不归档，靠上面的容量上限控总量

            if archive_ids:
                session.query(Row).filter(Row.id.in_(archive_ids)).update(
                    # 不写 valid_to：kind='event' 写了会违反 ck_memory_kind_fields
                    {Row.status: 'archived'}, synchronize_session=False)
                out['archived'] += len(archive_ids)
            for rid, body in shrink:
                session.query(Row).filter(Row.id == rid).update(
                    {Row.status: 'archived',
                     Row.gist: body, Row.value: body}, synchronize_session=False)
                out['archived'] += 1
            session.commit()

        # ②' 语义化：T2 到期前把细节压成 gist、事实沉淀进 persona_facts
        # 单次最多 6 条，因为每条要两次 LLM 调用，不能把补跑预算吃完
        for (rid, value, slot, stab, created, hit, val, aro) in sem_todo[:6]:
            if _left() <= 10:
                break
            if not (value or '').strip():
                continue
            m = P.MemoryItem(rid, 'L3', value, source_text=value, importance=slot,
                             valence=val, arousal=aro,
                             stability_days=stab or P.BASE_TAU.get(slot, 43.0),
                             created_at=created or now, last_hit_at=hit)
            try:
                facts = P.semanticize(m, now, _llm_facts, _llm_gist)
            except Exception as exc:
                logger.warning('[memory] 语义化失败 id=%s：%s', rid, exc)
                continue
            n = _write_facts(session, persona_id, facts, now)
            session.query(Row).filter(Row.id == rid).update(
                {Row.status: 'archived', Row.gist: m.content[:300], Row.value: m.content},
                synchronize_session=False)
            out['archived'] += 1
            out['semanticized'] += 1
            out['facts'] += n
        if out['semanticized']:
            session.commit()

        # ③ 聚类成 L2（只在 normal / full 档做，light 只做归档）
        if mode in ('normal', 'full') and _left() > 10:
            out['clusters'] = _cluster_to_l2(session, user_id, persona_id, now,
                                             budget_left=_left(), out=out)

        store.bump(persona_id)
        out['elapsed'] = round((datetime.now() - started).total_seconds(), 2)
    return out


class _Light:
    """retention() 只要这几个字段，用轻量对象顶上，别为它加载整行。"""
    # retention() 还会读 archived_at / superseded_by 做短路判断，这里一并给出。
    __slots__ = ('importance', 'stability_days', 'created_at', 'last_hit_at',
                 'valence', 'arousal', 'archived_at', 'superseded_by')

    def __init__(self, importance, stability_days, created_at, last_hit_at,
                 valence, arousal, archived_at=None, superseded_by=None):
        self.importance = importance
        self.stability_days = stability_days
        self.created_at = created_at
        self.last_hit_at = last_hit_at
        self.valence = valence
        self.arousal = arousal
        self.archived_at = archived_at
        self.superseded_by = superseded_by


def _cluster_to_l2(session, user_id: int, persona_id: int, now: datetime, *,
                   budget_left: float, out: dict) -> int:
    """把「衰减到中段、又讲的是同一件事」的几条合成一条 L2 主题。

    用已有的 vec 直接算余弦（numpy），不重新调编码器——
    4 万条规模下这一步是唯一会做 O(n²) 的地方，所以候选硬上限 300 条。
    """
    import numpy as np

    cand = (
        session.query(Row.id, Row.value, Row.vec, Row.slot, Row.stability_days,
                      Row.created_at, Row.last_hit_at, Row.valence, Row.arousal)
        .filter(Row.persona_id == persona_id, Row.layer == 'L3',
                Row.status != 'archived', Row.vec.isnot(None))
        .order_by(Row.id.desc()).limit(1200).all()
    )
    picked = []
    for rid, value, vec, slot, stab, created, hit, val, aro in cand:
        if not vec or len(vec) != store.VEC_BYTES:
            continue
        m = _Light(slot or 'T1', stab or 43.0, created or now, hit, val or 0.0, aro or 0.0)
        r = P.retention(m, now)
        if P.CONSOLIDATE_R_LOW <= r < P.CONSOLIDATE_R_HIGH:
            picked.append((int(rid), value or '', np.frombuffer(vec, dtype='float32')))
        if len(picked) >= 300:
            break
    if len(picked) < P.CONSOLIDATE_MIN_CLUSTER:
        return 0

    ids = [x[0] for x in picked]
    mat = np.vstack([x[2] for x in picked])
    mat /= np.maximum(np.linalg.norm(mat, axis=1, keepdims=True), 1e-8)
    sim = mat @ mat.T

    # 按「质心」聚类，而不是阈值图上的连通分量。
    #
    # 原来用 union-find 单链接聚类，会把 A—B、B—C 串成一组，可 A 和 C 其实毫无关系：
    # 实测「北京出差」四条与「考研复习」四条被并成了一条 L2 主题，等于把两件事混成一件。
    # 改成贪心质心法——每条新成员必须与「已有成员的均值」足够像，链条断在这里。
    # union-find 的初衷（顺序无关）在质心法里用「先按 vec 排好序」近似保证。
    # 光看余弦不够：bge-m3 对**无关**的中文短句也能给到 0.67–0.68，
    # 而同一件事的两句常常只有 0.71（实测「北京出差」内部 0.712 / 跨主题 0.676），
    # 单靠阈值必然要么把两件事并成一件、要么一件也聚不起来。
    # 所以再加一道字面闸：必须共享 ≥2 个中文 bigram（「北京」「酒店」「考研」这类实词才会重合）。
    grams = [_bigrams(picked[k][1]) for k in range(len(ids))]
    order = sorted(range(len(ids)), key=lambda k: -float(mat[k].sum()))
    used = [False] * len(ids)
    groups: list[list[int]] = []
    for i in order:
        if used[i]:
            continue
        used[i] = True
        members = [i]
        centroid = mat[i].copy()
        for j in order:
            if used[j]:
                continue
            c = centroid / max(float(np.linalg.norm(centroid)), 1e-8)
            cos_c = float(mat[j] @ c)
            shared = len(grams[i] & grams[j])
            # 两道闸**同时**满足才并：余弦 ≥0.72 且字面重合 ≥1 个 bigram。
            #
            # 实测（同一批 8 条）：同一件事的两句余弦只有 0.712，而无关的两句能到 0.676 ——
            # bge-m3 在这个尺度上分不开「同主题」和「同领域」，单靠阈值一定会错并。
            # 所以宁可漏并：把两件不相干的事写成一条主题（「今天做真题」和「明天去北京出差」
            # 混在一起），比没聚起来严重得多——前者是记忆错了，后者只是少一条摘要。
            # 2026-11-27：放宽到「强余弦 + 1 个字面重合」或「中等余弦 + 2 个重合」。
            # 原来死守 (0.75, 2) 会把「同一件事换个说法」全漏掉（实测 cos 0.79/0.80 但 shared=1）。
            if (cos_c >= 0.78 and shared >= 1) or (cos_c >= 0.72 and shared >= 2):
                members.append(j)
                used[j] = True
                centroid = centroid + mat[j]
        if len(members) >= P.CONSOLIDATE_MIN_CLUSTER:
            groups.append(members)
        else:
            for j in members[1:]:
                used[j] = False

    made = 0
    for members in groups:
        if len(members) < P.CONSOLIDATE_MIN_CLUSTER:
            continue
        if budget_left <= 5 or made >= 20:
            break
        joined = '；'.join(picked[i][1][:40] for i in members)[:300]
        # L2 是「主题摘要」，不是把几条原句用分号串起来：串起来喂给检索会让余弦摊薄，
        # 也是给用户看的一条不像人话的记忆。这里用 GIST_PROMPT 压成一句，失败退回拼接。
        try:
            body = _llm_gist(joined) or joined
        except Exception as exc:
            logger.warning('[memory] L2 摘要失败，退回拼接：%s', exc)
            body = joined
        body = (body or joined)[:300]
        dm = P.MemoryItem(0, layer='L2', content=body, source_text=body,  # id 只是占位，真实 id 由 flush 赋值
                          importance='T2', created_at=now,
                          stability_days=P.L2_BASE_TAU,
                          event_time=now, hit_count=0)
        # kind 只能是 state/event/preference/relation（ck_memory_kind），
        # 主题摘要按「概括性事件」落库：event 要求 valid_to IS NULL，slot_key 留空。
        row = Row(user_id=user_id, persona_id=persona_id, kind='event',
                  subject='her', slot='T2', slot_key='', value=body,
                  source='consolidate', status='active')
        store.apply_dm(row, dm)
        row.gist = body
        try:
            row.vec = store._pack(store.embed([body])[0]) or None  # L2 也要能进稠密召回
        except Exception:
            row.vec = None
        session.add(row)
        session.flush()          # 需要 row.id 才能把源条目的 superseded_by 指过去
        session.query(Row).filter(
            Row.id.in_([picked[i][0] for i in members])
        ).update({Row.superseded_by: int(row.id), Row.status: 'archived'},
                 synchronize_session=False)
        out['archived'] = int(out.get('archived') or 0) + len(members)
        made += 1
    session.flush()
    return made


# ------------------------------------------------------------------ 运维

def stats(user_id: int, persona_id: int) -> dict:
    with session_scope() as session:
        base = session.query(Row).filter(Row.persona_id == persona_id)
        total = base.count()
        l3 = base.filter(Row.layer == 'L3').count()
        l2 = base.filter(Row.layer == 'L2').count()
        active = base.filter(Row.status == 'active').count()
        archived = base.filter(Row.status == 'archived').count()
        vec_ok = base.filter(Row.vec.isnot(None)).count()
        by_tier = {t: base.filter(Row.slot == t).count() for t in ('T0', 'T1', 'T2', 'T3')}
    return {'total': total, 'l3': l3, 'l2': l2, 'active': active,
            'archived': archived, 'with_vec': vec_ok, 'by_tier': by_tier}

# ---- 方案A：同义词/槽位词扩充（追加，不改原定义）----
_SLOT_KEYWORDS = tuple(dict.fromkeys(tuple(_SLOT_KEYWORDS) + (('手机', '屏幕', '搬家', '搬', '方言', '四川话', '跑步', '公里', '周末', '电影', '比赛', '马拉松', '半马', '绿萝', '植物', '房租', '租房', '路由器', '网', '教练', '小林', '闺蜜', '朋友', '疫苗', '医院', '快递', '外婆', '寄', '生日', '考研', '转正', '失眠', '焦虑', '心情', '面试', '相机', '智齿', '牙', '感冒', '同事', '领导', '批评', '工资', '存款', '猫', '狗', '宠物', '咖啡', '火锅', '面', '橘子', '家乡', '老家'))))
_SLOT_ALIASES = tuple(_SLOT_ALIASES) + (
    ('住哪儿', '住'), ('住在哪', '住'), ('家在哪儿', '住'), ('家在', '住'),
    ('几点上班', '上班'), ('上班时间', '上班'), ('几点下班', '下班'), ('下班时间', '下班'),
    ('干什么工作', '工作'), ('做什么工作', '工作'), ('什么工作', '工作'),
    ('学什么', '学'), ('学了什么', '学'), ('在学', '学'),
    ('哪儿去', '去'), ('去哪儿', '去'), ('去哪里', '去'),
)
