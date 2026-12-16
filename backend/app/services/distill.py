"""人格蒸馏：结构化聊天记录 → 可评测、可注入的人格档案。

和离线脚本（tools/distill_kb.py）的区别
----------------------------------------
离线脚本只干一件事：从一堆自由文本里捞「像样的句子」，打分、去重、按场景分桶。
它不知道谁在说话，所以捞出来的常常是半句话、或者是「我」说的话。

这里有三条硬要求（也是本模块和离线脚本的分水岭）：
1. **风格样例必须是完整轮次**：`对方一句 → 她这一句`。只存她那一句，
   注入提示词时就只剩「你说：……」——模型不知道在回应什么，模仿必然跑偏。
   所以样例一律从结构化消息流里成对抽，且丢弃被截断的碎片。
2. **事实必须可溯源**：每条带 `source`（哪个任务、哪种来源）和 `confidence`
   （她明确说过 0.9 / 上下文明显 0.6 / 模糊提到 0.4），另存一句原话做 evidence。
   答辩时被问「这条记忆哪来的」，能点回原话。
3. **风格必须分五维**：词汇 / 句法 / 语用 / 话题 / 时间。
   只写一句「说话随意、爱用语气词」是没法评测也没法模仿的；
   每个维度都要有可量化的证据（平均句长、语气词命中、活跃时段……）。

降级策略
--------
LLM 挂了不能让整条链断掉：五维里的**量化部分全部本地统计**（句长、标点、语气词、
高频片段、活跃时段），LLM 只负责把这堆数字翻译成「能指导模仿的人话」。
模型不可用时，档案仍会产出（status='partial'，summary 由规则拼出来），
`persona_profiles.status` 会如实标注，前端据此提示「建议重跑蒸馏」。
"""
from __future__ import annotations

import logging

import json
import re
import unicodedata
from collections import Counter
from datetime import datetime
from itertools import islice

from app.db import session_scope
from app.models import ImportMessage, Persona, PersonaFact, PersonaProfile, StyleExample
from app.services import relation as relation_svc

#: 她这一句的长度窗口。太短是「嗯/哦」，没有模仿价值；太长多半是转发的长文。
REPLY_MIN, REPLY_MAX = 2, 120
#: 情境（对方那句）最多留这么长，只用于给模型看上下文
PREV_MAX = 120
#: 一次喂给模型的消息条数
DISTILL_BATCH = 40
#: 样例总支数上限（多了提示词塞不下，也没必要）
EXAMPLES_LIMIT = 80
#: 单场景上限，避免全是「哈哈」类
PER_SCENE_LIMIT = 20

#: AI 腔 / 书面腔：命中说明这句不像真人聊天，直接丢
BANNED = (
    '我理解你的感受', '你可以尝试', '建议你', '首先', '其次', '综上', '因此', '然而',
    '总而言之', '希望对你有帮助', '如果你愿意', '作为一个', '需要注意的是',
    '在这种情况下', '我建议', '希望能帮到你', '很高兴为你', '根据你的描述',
)
#: 叙事文特征：出现在聊天里说明是从别处复制的段子/长文
NARRATIVE = ('有一天', '后来我才', '于是我', '那一刻', '最后我们', '从此')

URL_RE = re.compile(r'https?://|www\.|\.com|\.cn\b')
NUM_RE = re.compile(r'\d{4,}')
CJK_RE = re.compile(r'[\u4e00-\u9fff]')

#: 语气词与接话词：这些密度高，说明是口语
FILLERS = ('嗯', '哦', '啊', '吧', '呢', '嘛', '唉', '哎', '呀', '诶', '喔', '噢',
           '额', '哈', '嘿', '嘞', '咯', '啦', '呜', '嗷', 'emmm', 'emm', 'hhh')
ACKS = ('好的', '行吧', '成', '可以', '收到', '知道了', '算了', '没事', '随便',
        '你说呢', '咋了', '怎么了', '干嘛', '在呢', '在的', '睡了', '走了', '等着')
#: 场景词典：选 few-shot 时按场景配比，避免全是一个调子
SCENES = {
    '安慰': ('难过', '哭', '累', '烦', '崩', 'emo', '委屈', '难受', '压力', '不开心', '想死'),
    '吐槽': ('无语', '服了', '离谱', '什么鬼', '绝了', '离谱', 'sb', '傻', '离谱'),
    '关心': ('吃饭', '睡了', '早点', '注意', '身体', '冷', '热', '带伞', '到家', '吃药'),
    '想念': ('想你', '多久', '什么时候', '见', '回来', '等我', '在干嘛', '有空'),
    '玩笑': ('哈哈', '笑死', 'hh', '嘿嘿', '乐', '草', '啊啊啊'),
    '争执': ('凭什么', '你懂', '不是', '别', '算了', '随便你', '不想说'),
    '日常': (),
}

EMOJI_RANGES = ((0x1F300, 0x1FAFF), (0x2600, 0x27BF), (0x2190, 0x21FF), (0xFE0F, 0xFE0F))

# ---------------------------------------------------------------------------
# 文本工具
# ---------------------------------------------------------------------------
_PUNCT_RE = re.compile(r'[\s，。！？、；：“”‘’（）《》…—~～!?,.()\[\]{}"\'`·]')


def norm_text(text: str) -> str:
    """去重用的归一化：去标点、空白、大小写。"""
    return _PUNCT_RE.sub('', (text or '').lower())


def _grams(text: str, k: int = 3) -> set[str]:
    t = norm_text(text)
    if len(t) <= k:
        return {t} if t else set()
    return {t[i:i + k] for i in range(len(t) - k + 1)}


def _similar(a: str, b: str, threshold: float = 0.72) -> bool:
    """3-gram 集合的 Jaccard 相似度。短句用精确比较就够。"""
    na, nb = norm_text(a), norm_text(b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    if len(na) <= 6 or len(nb) <= 6:
        return na in nb or nb in na
    ga, gb = _grams(a), _grams(b)
    if not ga or not gb:
        return False
    return len(ga & gb) / len(ga | gb) >= threshold


def dedupe(items: list[str], threshold: float = 0.72) -> list[str]:
    kept: list[str] = []
    for text in items:
        if not text:
            continue
        if any(_similar(text, k, threshold) for k in kept):
            continue
        kept.append(text)
    return kept


def is_emoji(ch: str) -> bool:
    cp = ord(ch)
    return any(lo <= cp <= hi for lo, hi in EMOJI_RANGES) or unicodedata.category(ch) == 'So'


def cjk_len(text: str) -> int:
    return len(CJK_RE.findall(text or '')) or len(text or '')


# ---------------------------------------------------------------------------
# 一、把消息流切成轮次
# ---------------------------------------------------------------------------
def _text_messages(messages: list[dict]) -> list[dict]:
    return [m for m in messages if m.get('kind', 'text') == 'text']


def build_turn_pairs(messages: list[dict]) -> list[dict]:
    """消息流 → [{'prev': 对方那句, 'reply': 她这句, 'ts':…, 'bubbles': n}]

    坐标系（和 models.ImportMessage 一致，别搞混）：
        speaker='me'    = 用户本人（截图右侧、绿气泡）
        speaker='other' = 目标对象「她」（截图左侧、灰气泡）
    所以 reply 取 other，情境 prev 取 me。

    三个细节，都是真聊天的形态决定的：
    - 她连发三条（"在" / "我刚到家" / "你呢"）其实是一句话，合并成一条，
      否则 few-shot 里全是碎片，模型会学着把一句话拆成三条发。
    - 情境取合并前**最近一条用户发言**，不是"上一行"。
    - 中间夹着时间条/图片占位时，情境仍然成立（用户说"看这个[图片]"）。
    """
    pairs: list[dict] = []
    prev_other: str | None = None
    buf: list[str] = []
    buf_bubbles = 0
    buf_ts: datetime | None = None

    def flush() -> None:
        nonlocal buf, buf_bubbles, buf_ts, prev_other
        if buf:
            reply = _join_bubbles(buf)
            if reply:
                pairs.append({'prev': prev_other or '', 'reply': reply,
                              'ts': buf_ts, 'bubbles': buf_bubbles})
        buf, buf_bubbles, buf_ts = [], 0, None
        # 情境只对它紧邻的那一轮负责：不清空的话，后面每一轮都会拖着
        # 前面所有用户发言，few-shot 里的「情境」就会越来越不像当时那句话。
        prev_other = ''

    for m in _text_messages(messages):
        speaker = m.get('speaker')
        content = (m.get('content') or '').strip()
        if not content:
            continue
        if speaker == 'me':
            flush()
            # 连续多条用户消息：拼起来当情境，最后一句更接近「她在回应什么」
            prev_other = f'{prev_other} {content}'.strip() if prev_other and len(
                prev_other) < PREV_MAX else content
            prev_other = prev_other[-PREV_MAX:]
        elif speaker == 'other':
            buf.append(content)
            buf_bubbles += 1
            buf_ts = buf_ts or m.get('ts')
        # system 忽略
    flush()
    return pairs


def _join_bubbles(bubbles: list[str]) -> str:
    """连发多条怎么合并：短碎片粘连，成句的各占一行。

    原来的实现是「上一句没标点就硬接下一个」，结果她连发三条会被粘成
    「我真的头脑一热就很难受真的好糟糕但是我真的很不开心」这种病句，
    few-shot 里全是这种样本，模型学到的就是「把三句话挤成一句」。
    现在只有很短的口语碎片（≤6 字，且不像完整句）才粘，其余保留换行，
    让「一次回复拆几条发」这个特征能被模型看见。
    """
    parts = [b.strip() for b in bubbles if b.strip()]
    if not parts:
        return ''
    out = parts[0]
    for p in parts[1:]:
        ends_open = out and out[-1] not in '。！？!?…~～，,、\n'
        # 「我刚」+「到家了」这种才合并；「我真的很难受」+「好糟糕」各占一行
        if ends_open and len(out) <= 6 and not out.endswith(('，', ',')):
            out += p
        else:
            out += '\n' + p
    return out.strip()


# ---------------------------------------------------------------------------
# 二、样例打分与筛选
# ---------------------------------------------------------------------------
def score_reply(reply: str) -> float:
    """口语度打分，越低越像 AI 或越像转发。参考离线脚本的权重重新配过。"""
    text = (reply or '').strip()
    if not text:
        return -99.0
    score = 0.0
    n = len(text)
    if 4 <= n <= 40:
        score += 4.0
    elif 40 < n <= REPLY_MAX:
        score += 2.5
    elif n < 4:
        score -= 2.0
    else:
        score -= 4.0

    spoken = sum(text.count(f) for f in FILLERS) + sum(text.count(a) for a in ACKS)
    score += min(spoken * 1.1, 4.0)
    if '你' in text:
        score += min(text.count('你') * 0.8, 2.4)
    if '?' in text or '？' in text:
        score += min(text.count('?') + text.count('？'), 2.0) * 0.9
    if any(is_emoji(ch) for ch in text):
        score += 0.6

    sentences = [s for s in re.split(r'[。！？!?…~～\n]', text) if s.strip()]
    if sentences:
        avg = sum(len(s) for s in sentences) / len(sentences)
        if avg <= 14:
            score += 2.0
    for bad in BANNED:
        if bad in text:
            score -= 8.0
    if any(w in text for w in NARRATIVE):
        score -= 3.0
    if URL_RE.search(text):
        score -= 10.0
    if NUM_RE.search(text):
        score -= 6.0
    third = sum(text.count(w) for w in ('他', '她', '他们'))
    first_second = text.count('我') + text.count('你')
    if third > first_second:
        score -= 4.0
    if text.startswith(('[', '（', '(')) and len(text) <= 12:
        score -= 3.0   # [图片] 之类占位，或者括号里的动作描写
    return round(score, 2)


def tag_scene(prev: str, reply: str) -> str:
    blob = f'{prev} {reply}'
    best, best_hit = '日常', 0
    for name, words in SCENES.items():
        hit = sum(1 for w in words if w and w in blob)
        if hit > best_hit:
            best, best_hit = name, hit
    return best


def tag_query(text: str) -> str:
    """只按用户这句话判场景，用于检索样例时做「同场景优先」。

    tag_scene 吃的是「情境 + 她的回应」，这里只有用户那句话，所以只复用词表，
    不能复用函数。判不出来就是「日常」，不做猜测。
    """
    blob = (text or '').strip()
    best, best_hit = '日常', 0
    for name, words in SCENES.items():
        hit = sum(1 for w in words if w and w in blob)
        if hit > best_hit:
            best, best_hit = name, hit
    return best


def _truncate_sentences(text: str, limit: int = REPLY_MAX) -> str:
    """超长回复按整句截断 —— 绝不在半句处切，那正是离线脚本被诟病的"碎片"。"""
    if len(text) <= limit:
        return text
    out = ''
    for chunk in re.split(r'(?<=[。！？!?…~～\n])', text):
        if len(out) + len(chunk) > limit:
            break
        out += chunk
    return out.strip()


def build_examples(pairs: list[dict], limit: int = EXAMPLES_LIMIT) -> list[dict]:
    """从轮次里挑出高质量 few-shot 样例。纯规则，不花 token。"""
    scored: list[dict] = []
    for p in pairs:
        reply = (p.get('reply') or '').strip()
        prev = (p.get('prev') or '').strip()
        if not prev or len(prev) < 1:
            continue                     # 没有情境的单独一句，学不到「怎么接话」
        if cjk_len(reply) < REPLY_MIN:
            continue
        if URL_RE.search(prev) or URL_RE.search(reply):
            continue
        # 正文开头出现「名字：」说明这行原本就是一条带说话人的记录，没切开，
        # 留着会把别人的话当成她的原话（线上真出现过「菜阳大王：nnd…」）。
        if re.match(r'^[^\s:：\d]{1,6}[：:]', reply):
            continue
        reply = _truncate_sentences(reply)
        s = score_reply(reply)
        if s < 2.0:
            continue                     # 太像 AI / 太像转发 / 太短
        scene = tag_scene(prev, reply)
        scored.append({
            'situation': prev[:PREV_MAX],
            'utterance': reply,
            'scene': scene,
            'score': s,
            'ts': p.get('ts'),
        })

    scored.sort(key=lambda x: -x['score'])
    kept: list[dict] = []
    scene_count: Counter[str] = Counter()
    for item in scored:
        if len(kept) >= limit:
            break
        if scene_count[item['scene']] >= PER_SCENE_LIMIT:
            continue
        if any(_similar(item['utterance'], k['utterance']) for k in kept):
            continue
        # 置信度：把 -?~10 分的打分压到 0.4~1.0，前端能直接画质量条
        item['confidence'] = round(min(1.0, max(0.35, 0.45 + item['score'] / 20.0)), 2)
        kept.append(item)
        scene_count[item['scene']] += 1
    return kept


# ---------------------------------------------------------------------------
# 三、事实抽取
# ---------------------------------------------------------------------------
FACT_PROMPT = '''下面是一段微信聊天记录，说话人是「我」和「她」（她是我们要建模的人）。
请只从「她」的发言里，抽取关于**她本人**的、长期有效的信息，输出 JSON 数组。

每条格式：
{"fact": "一句话，主语省略，20~40字", "category": "life|preference|event|relation", "confidence": 0.9, "evidence": "她的原话片段，不超过30字"}

要抽（只抽这五类，别的不许编）：
- life：她的处境、工作或学业、住哪、身体状况、日常作息
- preference：喜欢/讨厌的东西、口味、习惯、审美
- event：她经历过的具体事件（有时间的更值钱）
- relation：她和「我」的关系状态、称呼、互动模式

绝对不要抽（这几类是最容易把对话带偏的假事实）：
- **观点与评价**：她"觉得/认为"某事好或坏（"认为摆摊也挺累的"）——看法随手就变，不写
- **情绪与状态**：难过、烦、睡不着、累、心情不好——只写在那一刻成立，不写
- **只在当时成立的事**（"现在忙""刚睡醒""在吃饭"）
- 关于「我」的信息 —— 只能说她的
- 你的脑补。只写她明确说过、或上下文里明显暗示的
- 寒暄、语气词、表情、玩笑话、她的猜测（"估计是""应该是"）

输出要求：
- 只输出 JSON 数组，不要解释，不要 ``` 代码块
- 没有可抽的就输出 []
- confidence：她明确说过的 0.9；上下文明显但不直说 0.6；只提了一句 0.4
- evidence 必须是记录里原样出现的字，不能改写

聊天记录：
{chat}
'''


def _fmt_chat(messages: list[dict], name: str = '她') -> str:
    lines = []
    for m in messages:
        kind = m.get('kind') or 'text'
        if kind == 'time':
            raw = m.get('ts_raw') or m.get('content') or ''
            if raw:
                lines.append(f'【{raw}】')
            continue
        if kind != 'text':
            who = '我' if m.get('speaker') == 'me' else name
            lines.append(f'{who}：{m.get("content") or ""}')
            continue
        who = '我' if m.get('speaker') == 'me' else name
        lines.append(f'{who}：{m.get("content")}')
    return '\n'.join(lines)


def _json_array(raw: str) -> list[dict]:
    """从模型输出里抠出 JSON 数组。容忍 ```json 围栏与被截断的尾部。"""
    text = (raw or '').strip()
    if not text:
        return []
    start = text.find('[')
    end = text.rfind(']')
    if start >= 0 and end > start:
        try:
            data = json.loads(text[start:end + 1])
            if isinstance(data, list):
                return [d for d in data if isinstance(d, dict)]
        except json.JSONDecodeError as exc:
            logging.getLogger(__name__).debug('忽略异常：exc', exc)
    # 被截断：逐个对象抢救
    out: list[dict] = []
    depth = 0
    buf = ''
    for ch in text[start:] if start >= 0 else text:
        if ch == '{':
            depth += 1
        if depth:
            buf += ch
        if ch == '}' and depth:
            depth -= 1
            if depth == 0:
                try:
                    obj = json.loads(buf)
                    if isinstance(obj, dict):
                        out.append(obj)
                except json.JSONDecodeError as exc:
                    logging.getLogger(__name__).debug('忽略异常：exc', exc)
                buf = ''
    return out


VALID_CATEGORIES = {'life', 'preference', 'event', 'relation'}

# 模型偶尔还是会漏出「观点/情绪」类句子。这些不是她长期的处境，
# 进库之后会被当成"她自己的生活"讲出来（旧版本就因此胡说"我今天摆了一天摊"），
# 所以在 parse 这一层再拦一道，prompt 只是第一道。
OPINION_MARKERS = (
    '认为', '觉得', '希望', '想要', '打算要', '讨厌', '喜欢和', '比较喜欢',
    '心情', '情绪', '难过', '开心不起来', '压力大', '焦虑', '烦',
)
# 这些词出现说明是"当时的状态"而不是长期信息
TRANSIENT_MARKERS = ('今天', '刚才', '刚刚', '现在正', '这会儿', '刚睡', '正在', '今晚', '昨天')



def _keepable_fact(content: str, category: str) -> bool:
    """把「观点/情绪/当时状态」挡在事实库外面。

    这里宁可错杀：抽漏一条她少说一件事，抽错一条她就会开始编。
    """
    if category not in VALID_CATEGORIES:
        return False
    if any(w in content for w in OPINION_MARKERS):
        return False
    if any(w in content for w in TRANSIENT_MARKERS):
        return False
    # 「称呼对方为老徐」这种是我们自己解析时给的称呼，不是她说的事，纯噪音
    if content.startswith('称呼') or '称呼对方' in content:
        return False
    return True


def parse_facts(raw: str) -> list[dict]:
    facts = []
    for obj in _json_array(raw):
        content = str(obj.get('fact') or obj.get('content') or '').strip()
        if len(content) < 4:
            continue
        if any(b in content for b in BANNED):
            continue
        cat = str(obj.get('category') or 'life').strip().lower()
        if cat not in VALID_CATEGORIES:
            cat = 'life'
        if not _keepable_fact(content, cat):
            continue
        try:
            conf = float(obj.get('confidence') or 0.6)
        except (TypeError, ValueError):
            conf = 0.6
        evidence = str(obj.get('evidence') or '').strip()[:64]
        # 依据太短多半只是名字或语气词，留着反而误导「有出处」
        if len(evidence) < 4:
            evidence = ''
        facts.append({
            'content': content[:120],
            'category': cat,
            'confidence': round(min(1.0, max(0.2, conf)), 2),
            'evidence': evidence,
        })
    return facts


def dedupe_facts(facts: list[dict]) -> list[dict]:
    """同一件事常被抽两遍（不同批次、不同措辞）。保留置信度高的那条。"""
    facts = sorted(facts, key=lambda f: -float(f.get('confidence') or 0))
    kept: list[dict] = []
    for f in facts:
        if any(_similar(f['content'], k['content'], 0.66) for k in kept):
            continue
        kept.append(f)
    return kept


async def extract_facts(messages: list[dict], *, client=None,
                        on_batch=None, cancel=None, name: str = '她',
                        relation: str = '') -> list[dict]:
    """分批抽事实。on_batch(done, total, got) 让流水线能报进度。

    relation 只影响"重点看什么细节"：恋人盯称呼与共同经历，亲人盯家里的事，
    朋友盯共同话题。不传就按通用规则抽。
    """
    from app.services.llm import get_llm

    client = client or get_llm()
    batches = [list(b) for b in _chunks(messages, DISTILL_BATCH)]
    all_facts: list[dict] = []
    failed = 0
    hint = relation_svc.fact_hint(relation)
    for i, batch in enumerate(batches, 1):
        if cancel is not None:
            cancel.check()
        if on_batch:
            on_batch(i, len(batches), len(all_facts))
        chat = _fmt_chat(batch, name)
        if hint:
            chat = f'【关系背景】{hint}\n\n{chat}'
        try:
            raw = await client.chat(
                # 用 replace 而不是 format：提示词里有 JSON 示例的裸大括号，
                # format 会把它当成占位符，KeyError 还被下面的 except 吞掉，
                # 结果是"蒸馏成功、事实 0 条"——最难查的那种 bug。
                [{'role': 'user', 'content': FACT_PROMPT.replace('{chat}', chat)}],
                temperature=0.2, max_tokens=1600, reasoning_effort='none',
            )
        except Exception as exc:  # noqa: BLE001 —— 单批失败不该毁掉整个任务
            failed += 1
            print(f'[distill] 第{i}批事实抽取失败：{type(exc).__name__}: {exc}', flush=True)
            continue
        got = parse_facts(raw)
        all_facts.extend(got)
        print(f'[distill] 事实 {i}/{len(batches)}：本批 {len(got)} 条', flush=True)
    # 全批失败和"她确实没透露生活信息"是两件事，不能都报成功
    if batches and failed == len(batches):
        raise RuntimeError(f'事实抽取全部失败（{failed}/{len(batches)} 批），请检查模型调用')
    return dedupe_facts(all_facts)


def _chunks(items: list, size: int):
    if size <= 0:
        size = 40
    it = iter(items)
    while True:
        chunk = list(islice(it, size))
        if not chunk:
            return
        yield chunk


# ---------------------------------------------------------------------------
# 四、风格五维
# ---------------------------------------------------------------------------
STYLE_PROMPT = '''下面是一个真实的人（下称「她」）的聊天记录片段，以及从全部记录里统计出来的数字。
请总结她的说话风格，输出 JSON 对象，五个维度都要有。

{{
 "vocabulary":  {{"summary": "用词特点", "keywords": ["她常说的实词"], "fillers": ["语气词"], "favorite_phrases": ["口头禅"]}},
 "syntax":      {{"summary": "句子怎么组织"}},
 "pragmatics":  {{"summary": "怎么接话、怎么称呼对方", "openers": ["开头常用"], "acks": ["回应常用"]}},
 "topics":      {{"summary": "爱聊什么"}},
 "time":        {{"summary": "什么时候活跃、回复快慢"}},
 "behavior":    {{"rules": ["可以直接照做的回话规则，8~10 条"], "avoid": ["绝对不能出现的写法"]}}
}}

要求：
- 每条 summary 40~80 字，必须具体到能指导模仿，例如
  「句子很短，多数不超过 10 字，几乎不用逗号，一句话发一条」
  不要写「性格开朗」「表达自然」这种放之四海皆准的废话
- behavior.rules 写成祈使句、可执行、带数字，例如
  「一条只写一件事，5~9 字」「不用句号，用语气词断句」「对方说烦心事先给一句短反应，不分析原因」
- behavior.avoid 写她从来不会出现的写法，例如「不称呼名字」「不出现『建议』『注意休息』这类词」
- keywords / fillers / favorite_phrases / openers / acks 必须来自原文，不许自己造
- 只描述**怎么说话**，不评价她是什么人
- 下面给的统计数字是硬事实，summary 里引用的比例、字数要和它对得上，不许编
- 只输出 JSON，不要解释，不要代码块

统计数字：
{stats}

聊天记录（节选）：
{chat}
'''

DIMENSIONS = ('vocabulary', 'syntax', 'pragmatics', 'topics', 'time')
DIM_LABELS = {
    'vocabulary': '词汇', 'syntax': '句法', 'pragmatics': '语用',
    'topics': '话题', 'time': '时间',
}


def _her_texts(messages: list[dict]) -> list[str]:
    """她的发言（speaker='other'）。她自己说的话才是风格学料，用户的不算。"""
    return [(m.get('content') or '').strip()
            for m in _text_messages(messages) if m.get('speaker') == 'other']


def local_style_stats(messages: list[dict], pairs: list[dict]) -> dict:
    """五维里的量化证据：全部本地算，不花 token，LLM 挂了也有东西可讲。"""
    her = [t for t in _her_texts(messages) if t]
    if not her:
        return {'messages': 0}

    lens = [len(t) for t in her]
    avg_len = round(sum(lens) / len(lens), 1)
    short = sum(1 for n in lens if n <= 8)
    no_punct = sum(1 for t in her if not re.search(r'[，。！？,\.!\?…~～]', t))
    q = sum(1 for t in her if '?' in t or '？' in t)
    ex = sum(1 for t in her if '!' in t or '！' in t)
    ell = sum(1 for t in her if '…' in t or '...' in t or '。。' in t)
    emoji = Counter(ch for t in her for ch in t if is_emoji(ch))
    filler_hit = Counter({f: sum(t.count(f) for t in her) for f in FILLERS})
    filler_hit = Counter({k: v for k, v in filler_hit.items() if v > 0})
    ack_hit = Counter({a: sum(t.count(a) for t in her) for a in ACKS})
    ack_hit = Counter({k: v for k, v in ack_hit.items() if v > 0})

    # 高频片段：2~3 字，出现 ≥3 次。用来提示"她常说什么"，比词性分析靠谱
    grams: Counter[str] = Counter()
    for t in her:
        clean = CJK_RE.findall(t)
        s = ''.join(clean)
        for k in (2, 3):
            for i in range(len(s) - k + 1):
                grams[s[i:i + k]] += 1
    stop = set('你我他她的了吗呢啊吧是在这就都很不有和也会要去说个什么怎么')
    keywords = [(w, c) for w, c in grams.most_common(400)
                if c >= 3 and not set(w) <= stop and w not in ('什么', '怎么', '可以')]
    # 去掉被更长的同频片段包含的短片段
    picked: list[str] = []
    for w, c in keywords:
        if any(w in longer and grams.get(longer, 0) >= c * 0.8 for longer in picked):
            continue
        picked.append(w)
        if len(picked) >= 12:
            break

    multi = sum(1 for p in pairs if p.get('bubbles', 1) >= 2)
    hours = Counter()
    for m in messages:
        if m.get('kind') == 'time':
            from app.services.screenshot_ocr import parse_time_anchor

            anchor = parse_time_anchor(m.get('ts_raw') or m.get('content') or '')
            if anchor and anchor.get('hour') is not None:
                hours[anchor['hour']] += 1
        elif m.get('ts'):
            hours[m['ts'].hour] += 1

    return {
        'messages': len(her),
        'avg_len': avg_len,
        'max_len': max(lens),
        'short_ratio': round(short / len(her), 3),
        'no_punct_ratio': round(no_punct / len(her), 3),
        'question_ratio': round(q / len(her), 3),
        'exclaim_ratio': round(ex / len(her), 3),
        'ellipsis_ratio': round(ell / len(her), 3),
        'emoji_ratio': round(sum(emoji.values()) / len(her), 3),
        'multi_bubble_ratio': round(multi / len(pairs), 3) if pairs else 0.0,
        'fillers': dict(filler_hit.most_common(8)),
        'acks': dict(ack_hit.most_common(8)),
        'keywords': picked,
        'emoji_top': [e for e, _ in emoji.most_common(6)],
        'active_hours': dict(sorted(hours.items())),
        'peak_hours': [h for h, _ in hours.most_common(3)],
        'turns': len(pairs),
    }


def _stats_brief(stats: dict) -> str:
    keys = ('messages', 'avg_len', 'max_len', 'short_ratio', 'no_punct_ratio',
            'question_ratio', 'ellipsis_ratio', 'emoji_ratio', 'multi_bubble_ratio',
            'fillers', 'acks', 'keywords', 'emoji_top', 'peak_hours', 'turns')
    return json.dumps({k: stats.get(k) for k in keys if k in stats},
                      ensure_ascii=False, indent=1)


def _rule_style(stats: dict) -> dict:
    """没有 LLM 时的降级档案：把数字翻译成人话。"""
    avg = stats.get('avg_len') or 0
    short = stats.get('short_ratio') or 0
    fillers = '、'.join(list(stats.get('fillers') or {})[:4]) or '不明显'
    kw = '、'.join(list(stats.get('keywords') or [])[:6]) or '—'
    peak = '、'.join(f'{h}点' for h in (stats.get('peak_hours') or [])) or '未识别'
    return {
        'vocabulary': {'summary': f'高频用词：{kw}；语气词以「{fillers}」为主。',
                       'keywords': list(stats.get('keywords') or [])[:12],
                       'fillers': list((stats.get('fillers') or {}).keys())[:8],
                       'favorite_phrases': []},
        'syntax': {'summary': f'平均每句 {avg} 字，{int(short * 100)}% 的句子不超过 8 字，'
                              f'{int((stats.get("no_punct_ratio") or 0) * 100)}% 完全不带标点。'},
        'pragmatics': {'summary': f'{int((stats.get("question_ratio") or 0) * 100)}% 的话是反问或提问，'
                                  f'{int((stats.get("multi_bubble_ratio") or 0) * 100)}% 的情况会连发多条。',
                       'openers': [], 'acks': list((stats.get('acks') or {}).keys())[:8]},
        'topics': {'summary': f'共 {stats.get("turns", 0)} 个对话轮次，高频片段：{kw}。',
                   'top': list(stats.get('keywords') or [])[:8]},
        'time': {'summary': f'活跃时段：{peak}（据时间戳分隔条统计）。'},
    }


def _merge_style(stats: dict, llm_style: dict) -> dict:
    base = _rule_style(stats)
    out: dict = {}
    for dim in DIMENSIONS:
        merged = dict(base.get(dim) or {})
        got = (llm_style or {}).get(dim)
        if isinstance(got, dict):
            for k, v in got.items():
                if v in (None, '', [], {}):
                    continue
                merged[k] = v
        merged['evidence'] = {k: stats.get(k) for k in
                             ('avg_len', 'short_ratio', 'question_ratio',
                              'multi_bubble_ratio', 'peak_hours') if k in stats}
        out[dim] = merged

    # 行为规则单独存一份：five-dim 是「分析」，rules 才是「照做」的东西，
    # 提示词里能执行的只有后者（SillyTavern 的 PList / example dialogue 同一个思路）。
    got = (llm_style or {}).get('behavior') or {}
    rules = [str(r).strip() for r in (got.get('rules') or []) if str(r).strip()]
    avoid = [str(r).strip() for r in (got.get('avoid') or []) if str(r).strip()]
    if not rules:
        # LLM 没给（或字段写歪了）就退到统计规则，至少保证提示词里有可执行的约束
        fallback = _rule_behavior(stats)
        rules, avoid = fallback['rules'], fallback['avoid']
    out['behavior'] = {'rules': rules[:12], 'avoid': avoid[:8]}
    return out


def _rule_behavior(stats: dict) -> dict:
    """没有 LLM 时的行为规则：全部由统计数字直接翻译，不会编。"""
    avg = stats.get('avg_len') or 0
    short = int((stats.get('short_ratio') or 0) * 100)
    nop = int((stats.get('no_punct_ratio') or 0) * 100)
    multi = int((stats.get('multi_bubble_ratio') or 0) * 100)
    fillers = '、'.join(list((stats.get('fillers') or {}).keys())[:4]) or '语气词'
    rules = [
        f'一条消息只说一件事，平均 {max(int(round(avg)), 3)} 字左右，别写成一段话',
        f'{short}% 的情况下不超过 8 个字，能短就短',
        f'基本不用标点（{nop}% 的消息完全没有标点），用「{fillers}」这类语气词断句',
        f'可以连发：{multi}% 的情况会一次发两三条，第一条最短',
        '对方说话后先接一句短的，再决定要不要多说，别一上来就分析原因',
        '拿不准的事就说「估计是」「不晓得」，别编具体时间地点',
    ]
    return {'rules': rules, 'avoid': ['不用句号结尾', '不称呼对方名字', '不出现书面语和总结句']}


async def build_style(messages: list[dict], pairs: list[dict], *, client=None,
                      cancel=None, name: str = '她', relation: str = '') -> tuple[dict, str]:
    """返回 (五维字典, 是否用上了大模型: 'llm' | 'rule')。

    relation 决定风格该重点总结哪几处（称呼/撒娇 / 方言唠叨 / 互损玩笑）。
    """
    from app.services.llm import get_llm

    client = client or get_llm()
    stats = local_style_stats(messages, pairs)
    sample = _fmt_chat(messages[:120], name)
    hint = relation_svc.style_hint(relation)
    if hint:
        sample = f'【关系背景】{hint}\n\n{sample}'
    llm_style: dict = {}
    mode = 'rule'
    try:
        if getattr(client, 'is_mock', True):
            raise RuntimeError('mock 模型，跳过风格总结')
        if cancel is not None:
            cancel.check()
        raw = await client.chat(
            [{'role': 'user', 'content': STYLE_PROMPT.format(
                stats=_stats_brief(stats), chat=sample)}],
            temperature=0.3, max_tokens=1800, reasoning_effort='none',
        )
        llm_style = _json_object(raw)
        if llm_style:
            mode = 'llm'
    except Exception as exc:  # noqa: BLE001
        print(f'[distill] 风格总结走规则降级：{type(exc).__name__}: {exc}', flush=True)
    return _merge_style(stats, llm_style), mode


def _json_object(raw: str) -> dict:
    text = (raw or '').strip()
    start, end = text.find('{'), text.rfind('}')
    if start < 0 or end <= start:
        return {}
    try:
        data = json.loads(text[start:end + 1])
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


def style_text(style: dict) -> str:
    """给 personas.speaking_style 用的一段人话（也直接进提示词）。

    五维是给用户看的「分析」；behavior.rules 是给模型执行的行为约束，
    必须排在后面——越靠近生成位置，约束越强。
    """
    lines = []
    for dim in DIMENSIONS:
        part = (style or {}).get(dim) or {}
        summary = (part.get('summary') or '').strip()
        if summary:
            lines.append(f'· {DIM_LABELS[dim]}：{summary}')
    behavior = (style or {}).get('behavior') or {}
    rules = [r for r in (behavior.get('rules') or []) if str(r).strip()]
    avoid = [r for r in (behavior.get('avoid') or []) if str(r).strip()]
    if rules:
        lines.append('· 回话时要做到：')
        for i, r in enumerate(rules, 1):
            lines.append(f'  {i}. {r}')
    if avoid:
        lines.append('· 绝对不要：' + '；'.join(avoid))
    return '\n'.join(lines)


# ---------------------------------------------------------------------------
# 五、组装与落库
# ---------------------------------------------------------------------------
def compose_profile(*, persona_name: str, job_id: int | None, messages: list[dict],
                    pairs: list[dict], facts: list[dict], style: dict,
                    examples: list[dict], style_mode: str) -> dict:
    her = _her_texts(messages)
    stamps = [m['ts'] for m in messages if m.get('ts')]
    corpus = {
        'messages': len([m for m in messages if (m.get('kind') or 'text') == 'text']),
        'her_messages': len(her),
        'turns': len(pairs),
        'with_time': len(stamps),
        'span': {
            'start': min(stamps).strftime('%Y-%m-%d %H:%M') if stamps else '',
            'end': max(stamps).strftime('%Y-%m-%d %H:%M') if stamps else '',
        },
    }
    coverage = round(len(examples) / max(len(pairs), 1), 3)
    return {
        'schema': 'persona-profile/v1',
        'generated_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'persona_name': persona_name,
        'job_id': job_id,
        'style_mode': style_mode,
        'corpus': corpus,
        'facts': facts,
        'style': style,
        'examples': [{k: e[k] for k in ('situation', 'utterance', 'scene', 'confidence')}
                     for e in examples],
        'scores': {
            'facts': len(facts),
            'examples': len(examples),
            'turn_coverage': coverage,
            'avg_confidence': round(
                sum(f['confidence'] for f in facts) / len(facts), 3) if facts else 0.0,
        },
    }


def persist_profile(*, persona_id: int, job_id: int | None, profile: dict,
                    facts: list[dict], examples: list[dict],
                    replace_job: bool = True,
                    facts_source: str = 'distill') -> dict:
    """把档案与素材写库，返回 {profile_id, version, facts, examples}。

    先插事实/样例再定格档案快照：快照里的计数要和表里对得上。
    重跑同一任务时先删掉该任务上次写的行（replace_job=True），否则会翻倍。

    facts_source='distill_pending' 表示"抽出来了但还没经用户确认"：
    这些行留在库里等人工过一遍，确认前不会进提示词（recall_facts 会跳过）。
    """
    from app.services import persona as persona_svc

    style = profile.get('style') or {}
    corpus = profile.get('corpus') or {}
    summary = style_text(style)

    with session_scope() as db:
        if replace_job and job_id:
            db.query(PersonaFact).filter(
                PersonaFact.job_id == job_id,
                PersonaFact.source.in_(['distill', 'distill_pending']),
            ).delete(synchronize_session=False)
            db.query(StyleExample).filter(
                StyleExample.job_id == job_id, StyleExample.source == 'distill'
            ).delete(synchronize_session=False)

        existing = {norm_text(c) for (c,) in db.query(PersonaFact.content)
                    .filter(PersonaFact.persona_id == persona_id).all() if c}
        n_facts = 0
        for f in facts:
            key = norm_text(f['content'])
            if not key or key in existing:
                continue
            existing.add(key)
            db.add(PersonaFact(
                persona_id=persona_id,
                category=f.get('category') or 'life',
                content=f['content'],
                time_hint='',
                importance=2.0 if f.get('confidence', 0) >= 0.85 else 1.0,
                weight=1.0, hit_count=0, protected=0,
                source=facts_source,
                confidence=float(f.get('confidence') or 0.6),
                job_id=job_id,
                evidence=f.get('evidence') or '',
            ))
            n_facts += 1

        existing_ex = {norm_text(u) for (u,) in db.query(StyleExample.utterance)
                       .filter(StyleExample.persona_id == persona_id).all() if u}
        n_ex = 0
        for e in examples:
            key = norm_text(e['utterance'])
            if not key or key in existing_ex:
                continue
            existing_ex.add(key)
            utterance = e['utterance']
            db.add(StyleExample(
                persona_id=persona_id,
                situation=(e.get('situation') or '')[:300],
                utterance=utterance[:300],
                tokens=len(utterance),
                scene=(e.get('scene') or '日常')[:24],
                source='distill',
                confidence=float(e.get('confidence') or 0.6),
                job_id=job_id,
                ts=e.get('ts'),
            ))
            n_ex += 1

        version = (db.query(PersonaProfile.version)
                   .filter(PersonaProfile.persona_id == persona_id)
                   .order_by(PersonaProfile.version.desc()).first())
        next_version = (version[0] + 1) if version else 1
        db.query(PersonaProfile).filter(
            PersonaProfile.persona_id == persona_id,
            PersonaProfile.is_current == 1,
        ).update({'is_current': 0}, synchronize_session=False)

        snapshot = dict(profile)
        snapshot['version'] = next_version
        row = PersonaProfile(
            persona_id=persona_id, job_id=job_id, version=next_version,
            is_current=1,
            status='ready' if profile.get('style_mode') == 'llm' else 'partial',
            corpus=corpus,
            style=style,
            profile=snapshot,
            summary=summary,
            facts_count=len(facts),
            examples_count=len(examples),
        )
        db.add(row)
        db.flush()
        profile_id = row.id

        p = db.get(Persona, persona_id)
        if p:
            if summary:
                p.speaking_style = summary
            stats = dict(p.source_stats or {})
            stats.update({
                'messages': (stats.get('messages') or 0) + int(corpus.get('messages') or 0),
                'distill_version': next_version,
                'distilled_at': snapshot['generated_at'],
                'distilled_messages': corpus.get('messages', 0),
                'turns': corpus.get('turns', 0),
            })
            p.source_stats = stats

    persona_svc._invalidate_index(persona_svc.FACT_COLLECTION, persona_id)
    persona_svc._invalidate_index(persona_svc.STYLE_COLLECTION, persona_id)
    return {'profile_id': profile_id, 'version': next_version,
            'facts': n_facts, 'examples': n_ex}


def load_messages(job_id: int) -> list[dict]:
    """从库里读回某个任务的结构化消息（校对页与重跑蒸馏都用它）。"""
    with session_scope() as db:
        rows = (db.query(ImportMessage)
                .filter(ImportMessage.job_id == job_id)
                .order_by(ImportMessage.seq.asc()).all())
        return [{'seq': r.seq, 'speaker': r.speaker, 'kind': r.kind,
                 'content': r.content, 'ts': r.ts, 'ts_raw': r.ts_raw,
                 'ts_est': r.ts_est, 'image_index': r.image_index,
                 'score': r.score} for r in rows]


def current_profile(persona_id: int) -> dict | None:
    with session_scope() as db:
        row = (db.query(PersonaProfile)
               .filter(PersonaProfile.persona_id == persona_id,
                       PersonaProfile.is_current == 1)
               .order_by(PersonaProfile.id.desc()).first())
        return _profile_dict(row) if row else None


def _profile_dict(row: PersonaProfile) -> dict:
    return {
        'profile_id': row.id,
        'persona_id': row.persona_id,
        'job_id': row.job_id,
        'version': row.version,
        'is_current': bool(row.is_current),
        'status': row.status,
        'corpus': row.corpus or {},
        'style': row.style or {},
        'summary': row.summary or '',
        'facts_count': row.facts_count,
        'examples_count': row.examples_count,
        'created_at': row.created_at.strftime('%Y-%m-%d %H:%M') if row.created_at else '',
        'profile': row.profile or {},
    }


def list_profiles(persona_id: int, limit: int = 20) -> list[dict]:
    with session_scope() as db:
        rows = (db.query(PersonaProfile)
                .filter(PersonaProfile.persona_id == persona_id)
                .order_by(PersonaProfile.id.desc()).limit(limit).all())
        return [{'profile_id': r.id, 'version': r.version, 'job_id': r.job_id,
                 'is_current': bool(r.is_current), 'status': r.status,
                 'facts_count': r.facts_count, 'examples_count': r.examples_count,
                 'created_at': r.created_at.strftime('%Y-%m-%d %H:%M') if r.created_at else ''}
                for r in rows]
