"""未接上的话（open loops）：把「昨晚说到一半的事」记下来，第二天接得上。

背景（用户 11-30 报的问题）：前一晚她说「洗完头吹风机坏了只能等它干」，
第二天启动系统她却主动说「头发总算干得差不多了」——听起来像时空错位。

根因不是记忆丢了，是**缺少「这句话属于昨晚」的锚**：
主动消息只带最近 8 条历史，不看时间，也不要求引用来源，
于是模型把昨晚的事当成此刻正在发生的事说了出来。

这个模块只做三件事（纯规则、零 LLM 调用）：
1. 从每一轮对话里认出「没结束的话」，连同时间一起存下来；
2. 按类型给过期时间（自解型 48h / 等对方 72h / 外部事件 7d）；
3. 给主动消息提供一段带时间戳的「没接上的话」，并记录它这次被提过。

真要有变化的是提示词纪律（见 chat._proactive_ctx 的三条硬规则），
这里只负责把「哪件事、什么时候说的」摆到模型面前。
"""
from __future__ import annotations

import json
import logging
import re
import threading
from datetime import datetime, timedelta
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

from app.config import PROJ_DIR

_log = logging.getLogger(__name__)

STORE_PATH = PROJ_DIR / 'runtime' / 'open_loops.json'
_LOCK = threading.Lock()

#: 未闭合话题的类型与过期时长（小时）
EXPIRY = {
    'self_resolving': 48,     # 洗头/在路上/等它自己干 —— 过两天自己就好了
    'awaits_user': 72,        # 明天/回头/下次 —— 等对方来接
    'external_event': 24 * 7,  # 考试/面试/出差 —— 按事件本身
}

#: 认「没结束」的信号词。分三档，先匹配到的档决定类型。
_PATTERNS: tuple[tuple[str, str], ...] = (
    ('self_resolving', r'等[^，。！？]{0,6}(?:干|好|凉|到|完)|洗完头|头发[^，。！？]{0,4}(?:湿|没干)|'
                       r'吹风[^，。！？]{0,4}(?:坏|没)|在路上|还没(?:到家|吃|睡|洗完)|'
                       r'正在(?:排队|开会|加班|洗澡|忙)|马上|待会|等会儿|一会儿|晚点|'
                       r'先(?:去|睡|忙|洗)|暂时'),
    ('awaits_user', r'明天|后天|改天|回头|下次|周末|等你|有空|到时候'),
    ('external_event', r'周[一二三四五六日天]|月[0-9]+[日号]|考试|面试|体检|出差|航班|高铁|'
                       r'约好|报到'),
)

_MIN_LEN = 4
_MAX_TOPIC = 60
_MAX_ITEMS = 24          # 每人最多留存几条，防无限膨胀


def _now() -> datetime:
    return datetime.now()


def _key(user_id: int, persona_id: int) -> str:
    return f'{int(user_id)}:{int(persona_id)}'


def _load() -> dict[str, Any]:
    if not STORE_PATH.is_file():
        return {'v': 1, 'items': {}}
    try:
        data = json.loads(STORE_PATH.read_text(encoding='utf-8'))
        if isinstance(data, dict) and isinstance(data.get('items'), dict):
            return data
    except Exception as exc:  # noqa: BLE001
        _log.warning('[open_loops] 读取失败，按空处理：%s', exc)
    return {'v': 1, 'items': {}}


def _save(data: dict[str, Any]) -> None:
    STORE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = STORE_PATH.with_suffix('.tmp')
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding='utf-8')
    tmp.replace(STORE_PATH)


def _clauses(text: str) -> list[str]:
    parts = re.split(r'[。！？!?\n]|，(?=[^，]{12,})', text or '')
    return [p.strip() for p in parts if p and p.strip()]


def _classify(clause: str) -> str:
    for kind, pat in _PATTERNS:
        if re.search(pat, clause):
            return kind
    return ''


def _same(a: str, b: str) -> bool:
    if not a or not b:
        return False
    return SequenceMatcher(None, a, b).ratio() >= 0.72


def _trim(text: str) -> str:
    text = re.sub(r'\s+', ' ', (text or '').strip())
    return text[:_MAX_TOPIC]


def observe(user_id: int, persona_id: int, user_text: str,
            reply: str = '', now: datetime | None = None) -> list[dict]:
    """从一轮对话里认「没结束的话」并存下来。返回本次新增/更新的条目。"""
    now = now or _now()
    found: list[dict] = []
    for who, text in (('对方', user_text or ''), ('你', reply or '')):
        for clause in _clauses(text):
            if len(clause) < _MIN_LEN:
                continue
            # 助手那句多半是在嘱咐对方（「那先拿毛巾擦擦，一会儿再说」），
            # 不是她自己的事，只有带「我」才算她自己没做完的话。
            if who == '你' and '我' not in clause:
                continue
            kind = _classify(clause)
            if not kind:
                continue
            topic = _trim(clause)
            found.append({'kind': kind, 'topic': topic, 'who': who})
    if not found:
        return []

    key = _key(user_id, persona_id)
    changed: list[dict] = []
    with _LOCK:
        data = _load()
        items: list[dict] = data['items'].setdefault(key, [])
        for f in found:
            hit = next((it for it in items if _same(it.get('topic', ''), f['topic'])), None)
            if hit:
                hit['mentions'] = int(hit.get('mentions') or 1) + 1
                hit['last_seen_at'] = now.isoformat(timespec='minutes')
                # 同一件事反复提，把锚点往后挪：以最后一次说的为准
                hit['anchor_time'] = hit['last_seen_at']
                changed.append(hit)
                continue
            item = {
                'id': f'{int(now.timestamp())}-{len(items)}',
                'kind': f['kind'],
                'topic': f['topic'],
                'who': f['who'],
                'opened_at': now.isoformat(timespec='minutes'),
                'anchor_time': now.isoformat(timespec='minutes'),
                'last_seen_at': now.isoformat(timespec='minutes'),
                'mentions': 1,
                'last_mention_at': '',
            }
            items.append(item)
            changed.append(item)
        # 只留最近的 N 条（老的先走）
        items.sort(key=lambda it: it.get('anchor_time') or '', reverse=True)
        del items[_MAX_ITEMS:]
        _save(data)
    return changed


def _expired(item: dict, now: datetime) -> bool:
    try:
        anchor = datetime.fromisoformat(item['anchor_time'])
    except Exception:  # noqa: BLE001
        return True
    hours = EXPIRY.get(item.get('kind') or 'self_resolving', 48)
    return now - anchor > timedelta(hours=hours)


def active(user_id: int, persona_id: int, now: datetime | None = None,
           limit: int = 3, quiet_hours: float = 12.0) -> list[dict]:
    """还没接上、也没过期、且最近没被提过的话。

    quiet_hours：刚提过（<12h）的不再摆出来，避免一天里反复说同一件事。
    """
    now = now or _now()
    key = _key(user_id, persona_id)
    with _LOCK:
        items = list(_load()['items'].get(key, []))
    out: list[dict] = []
    for it in items:
        if _expired(it, now):
            continue
        last = it.get('last_mention_at') or ''
        if last:
            try:
                if now - datetime.fromisoformat(last) < timedelta(hours=quiet_hours):
                    continue
            except Exception:  # noqa: BLE001
                pass
        out.append(it)
    out.sort(key=lambda it: it.get('anchor_time') or '', reverse=True)
    return out[:limit]


def mark_mentioned(user_id: int, persona_id: int, loop_ids: list[str],
                   now: datetime | None = None) -> None:
    now = now or _now()
    ids = {str(x) for x in loop_ids if x}
    if not ids:
        return
    key = _key(user_id, persona_id)
    with _LOCK:
        data = _load()
        hit = False
        for it in data['items'].get(key, []):
            if str(it.get('id')) in ids:
                it['last_mention_at'] = now.isoformat(timespec='minutes')
                it['mention_count'] = int(it.get('mention_count') or 0) + 1
                hit = True
        if hit:
            _save(data)


def _phrase_when(anchor: str, now: datetime) -> str:
    """把锚点说成人话：昨晚 22:41 / 今天 08:10 / 前天 21:03。"""
    try:
        at = datetime.fromisoformat(anchor)
    except Exception:  # noqa: BLE001
        return '之前'
    days = (now.date() - at.date()).days
    hm = at.strftime('%H:%M')
    if days == 0:
        return f'今天 {hm}'
    if days == 1:
        return f'昨晚 {hm}' if at.hour >= 18 or now.hour < 6 else f'昨天 {hm}'
    if days == 2:
        return f'前天 {hm}'
    return f'{at.month}月{at.day}日 {hm}'


def prompt_block(user_id: int, persona_id: int, now: datetime | None = None) -> tuple[str, list[str]]:
    """给提示词用的段落，返回 (文本, 用到的 loop id 列表)。空串表示没有可接的话。"""
    now = now or _now()
    items = active(user_id, persona_id, now)
    if not items:
        return '', []
    lines = ['\n【没接上的话（这些是过去的事，不是现在正在发生）】']
    ids: list[str] = []
    for it in items:
        when = _phrase_when(it.get('anchor_time') or '', now)
        who = it.get('who') or '对方'
        topic = _trim(it.get('topic') or '')
        if not topic:
            continue
        lines.append(f'- {when}，{who}说：{topic}')
        ids.append(str(it.get('id') or ''))
    if not ids:
        return '', []
    return '\n'.join(lines), ids


def peek(user_id: int, persona_id: int) -> list[dict]:
    """调试/测试用：不看 quiet 窗口，把当前所有未过期的条目列出来。"""
    now = _now()
    key = _key(user_id, persona_id)
    with _LOCK:
        items = list(_load()['items'].get(key, []))
    return [it for it in items if not _expired(it, now)]


def _grams(text: str, n: int = 3) -> set[str]:
    t = re.sub(r'[，。！？、…：；\s]', '', text or '')
    return {t[i:i + n] for i in range(max(0, len(t) - n + 1))}


def _cchars(text: str) -> set[str]:
    return set(re.sub(r'[^\u4e00-\u9fff]', '', text or ''))


def mentioned_in(user_id: int, persona_id: int, text: str,
                 now: datetime | None = None) -> list[str]:
    """这句话提到的是哪几条「没接上的话」——用来记「已经提过了」，避免天天说同一件。

    判定放宽到「共用 3 个汉字 + 至少一个两字词原样出现」，因为模型往往只提一个词：
    话题「洗完头了，吹风机坏了，头发只能等它自己干」→ 回复「你昨晚那头发今天干了没」
    只共用了「头发」，用 3-gram 会漏。
    """
    if not (text or '').strip():
        return []
    g = _grams(text)
    tc = _cchars(text)
    out: list[str] = []
    for it in active(user_id, persona_id, now, limit=6, quiet_hours=0.0):
        topic = str(it.get('topic') or '')
        if not topic:
            continue
        shared = len(g & _grams(topic))
        two = any(topic[i:i + 2] in text for i in range(max(0, len(topic) - 1)))
        common = len(_cchars(topic) & tc)
        # 共同 3-gram ≥2；或「共用 ≥3 个汉字 + 有个两字词原样出现」；
        # 或话题里有连续 5 字原样出现在这句话里
        inline = any(topic[i:i + 5] in text for i in range(max(0, len(topic) - 4)))
        if shared >= 2 or (common >= 3 and two) or inline:
            out.append(str(it.get('id') or ''))
    return out

