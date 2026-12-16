"""把模型的一整段话，切成人真的会发出来的几条短消息。

模型的默认习惯是一段 20~40 字、带标点、逻辑完整的「书面回复」；
而目标对象（老徐）的实际统计是：平均 5.1 字一句、84% 不超过 10 字、
94% 不用标点、43.7% 的时候连发两三条。

三条确定性规则是这个模块的全部价值：切条、去标点、删掉没人这么说的话。
它接在插件 on_reply 之后、落库之前，属于「保下界」而不是「改倾向」。
"""
from __future__ import annotations

import random
import re

#: 单条超过这个字数就不像微信了
MAX_LEN = 16
#: 真正人说话不会用的词（出现即丢整条）
BANNED = ('建议', '记得', '其实', '总之', '首先', '其次', '另外', '总结',
          '希望', '注意休息', '不过', '因此', '而且', '另外', '一方面')
#: 句末/句中要删掉的标点（保留 ... 和 ~）
_PUNCT = re.compile(r'[，。；：、,;:"“”‘’（）()\[\]【】]')
_SPLIT = re.compile(r'[。！!？?；;\n]+')
_TAIL_Q = re.compile(r'[？?]\s*$')

#: 拼进 system 提示词最末尾的行为规则。放在最后是因为模型对靠近生成位置的
#: 指令最敏感；内容都是「说不说、说多长、怎么断句」这类可执行规则，
#: 不是人设描述。人格档案决定「她是谁」，这一段决定「她怎么发消息」。
#: 「一个回合发几条」这条规则在 A/B 里换过三版，原因是它直接决定多气泡比例，
#: 而多气泡比例又能被模型自己的历史放大（评测没隔离时会 0%→35%→85% 假性上升）。
#: 现在做成可选档位，用 settings.persona_multi_mode 切，方便复跑同一份用例对比。
_MULTI_HINT = {
    # 旧版：只有 1~2 条，实测（隔离后）多气泡约 8%
    'old': ('一个回合发 1~2 条，最多 3 条，条与条之间用 ||| 隔开，不要换行、不要编号。'),
    # 中间档：允许两条但强调「多数时候一条」，目标是 30~40%
    'soft': ('一个回合发 1~2 条，一般一条就够；确实有两件事要说才分两条，'
             '用 ||| 隔开。两条要是两件事（先接一句短应声，再补半句内容），'
             '同一句话不许拆成两条发（「晚安啦」+「安啦」要合成一条）。'),
    # 激进档：常见两条，实测能到 65~85%，明显高于她本人 37% 的真实比例
    'new': ('一个回合发 1~3 条，常见是 2 条，条与条之间用 ||| 隔开，不要换行、不要编号。'
            '两条要是两件事：先接一句短应声（「好嘛」「哇塞」「行噻」），再补半句内容；'
            '同一句话不许拆成两条发（「晚安啦」+「安啦」这种重复要合成一条）。'),
}

STYLE_RULES = (
    # 长度这条按「她本人的真实分布」重写过（LAOXU.txt 555 条她的消息，mean 5.10 字、
    # 中位 4 字：1~2 字 26.8%、3~4 字 31.4%、5~6 字 16.2%、7 字以上 25.6%）。
    # 我们实测 117 条气泡 mean 3.14、7 字以上 0 条 —— 差距不在「每条都太短」，
    # 而在「一条长的都没有」。所以这里不去抬全体下限（抬了就变书面腔、还容易拆条），
    # 只要求「偶尔多说半句」，把长尾补出来。
    # 长度这条 10-28 试了三版（下限式 5~9 字 / 偶尔半句 / 补长样例）都被打回：
    # 三版实测平均 3.31~3.44 字、7 字以上 0~1.6%，而她本人是 5.10 字、25.6% 在 7 字以上。
    # 规则写得越细，模型越往「短」上收（多气泡也从 35% 掉到 22%）。
    # 所以这一版把长度要求整条撤掉，只留「别写成书面腔」这类语气约束，让样例自己说话。
    _MULTI_HINT['soft'],
    '· 对方问了你问题，先给结论再补半句细节：「有空啊」+「几点嘛」，不要只回「有空」。',
    # 标点：她本人长消息里有逗号（「还不确定，可能三四号就来了」），所以不搞一刀切。
    '· 短句不加标点。说长句时可以用逗号断一下；句末不加句号，问句不用问号。',
    '· 不要用「因此、但是、而且、不过、然后、所以、其实、总之、另外」这类书面对接词，要转折就直接说下一句。',
    '· 不解释、不总结、不给建议。对方说累，你就说你累，不要说「注意休息」。',
    '· 情绪强的时候可以只回一两个字，这时候短就是对的。',
)


def style_rules(mode: str | None = None) -> tuple[str, ...]:
    """按档位返回规则；未知档位退回 soft。"""
    key = (mode or 'soft').strip().lower()
    if key not in _MULTI_HINT:
        key = 'soft'
    return (STYLE_RULES[0].replace(_MULTI_HINT['soft'], _MULTI_HINT[key]),) + STYLE_RULES[1:]


def _clean(one: str) -> str:
    s = (one or '').strip()
    s = s.replace('|||', ' ').strip()
    if not s:
        return ''
    # 问句别用问号收尾，人打字多半直接停（她的语料里问句只占 1.3%）
    s = _TAIL_Q.sub('', s)
    s = _PUNCT.sub('', s)
    s = re.sub(r'\.{4,}', '...', s)
    s = re.sub(r'\s+', ' ', s).strip()
    s = s.strip('—-· ')
    return s


def _banned(one: str) -> bool:
    return any(w in one for w in BANNED)


def split_bubbles(text: str, *, limit: int = 3) -> list[str]:
    """切成 1~3 条短消息。

    优先级：模型自己用 ||| 或换行分好的 > 按句末标点切 > 整段保留。
    """
    raw = (text or '').strip()
    if not raw:
        return []
    parts: list[str] = []
    for chunk in re.split(r'\|\|\||\n', raw):
        chunk = chunk.strip()
        if not chunk:
            continue
        # 模型偶尔用空格把两段话并在一行（「刚下班 累成狗」），当成两次发送；
        # 只在两边都是中文短句时才拆，避免把英文单词撕开。
        if re.search(r'[\u4e00-\u9fa5]{2,}\s+[\u4e00-\u9fa5]{2,}', chunk):
            chunk = re.sub(r'(?<=[\u4e00-\u9fa5])\s+(?=[\u4e00-\u9fa5])', '|||', chunk)
        for piece in re.split(r'\|\|\||\n', chunk):
            piece = piece.strip()
            if not piece:
                continue
            # 一条里还带多个句号 → 继续按标点拆
            sub = [p for p in _SPLIT.split(piece) if p.strip()]
            parts.extend(sub or [piece])

    out: list[str] = []
    for p in parts:
        s = _clean(p)
        if not s or _banned(s):
            continue
        out.append(s)

    if not out:
        # 整段都是「建议你…其实…」这种书面话：不如不切，交给调用方保留原文，
        # 免得切出「不好」这种没头没尾的碎片。
        return []

    # 太长的一条不再硬切（会把词切碎成「…说的那 / 个东西…」），
    # 真人偶尔也发长句，留一条长句不难受。
    if len(out) > limit:
        out = out[:limit - 1] + [' '.join(out[limit - 1:])]
    return out


def _echo_key(s: str) -> str:
    """比「是不是复读」时用的骨架：去掉标点空白和语气词，只留实词。"""
    s = (s or '').strip()
    s = re.sub(r'[\s，。！？、,.!?~…—\-（）()\[\]「」“”"\']+', '', s)
    return s.lower()


def _fallback_ack(style: dict | None) -> str:
    """复读被丢掉后没有话可说时用她本人的应答词，没有就用最中性的。

    只认「应答类」的语气词（嗯/哦/好嘛），别把「嘛」「哈」这种纯尾巴当整句回复。
    """
    acks = ['嗯嗯', '哦哦', '好嘛', '要得']
    for f in (style or {}).get('fillers') or []:
        if isinstance(f, str) and f in {'嗯', '嗯嗯', '哦', '哦哦', '好嘛', '要得', '行嘛', '晓得了'}:
            return f
    return acks[0]


def humanize(text: str, *, style: dict | None = None,
             user_text: str = '') -> list[str]:
    """split_bubbles 的增强版：按本人的统计决定要不要补语气词。

    style 里能拿到 fillers（口头禅/语气词）就用本人的，拿不到就不加，
    绝不凭空造句——随机加「哈」是最容易被一眼看穿的伪拟人。

    user_text 传对方刚才那句。模型偶尔会整句复读对方（盲测里真出现过
    「实在是不想洗锅」→「实在是不想洗锅」），这种气泡直接丢掉；全丢光就
    退回一个她常用的应答词，宁可短也不复读。
    """
    bubbles = split_bubbles(text)
    if not bubbles:
        return []
    if user_text:
        echo_key = _echo_key(user_text)
        # 用户只发了标点/表情时骨架是空串，这时候任何「骨架为空」的气泡都会被误判成复读
        # （实测「！！」→ 回「嗯嗯」被删成兜底），所以空骨架直接跳过这一步。
        if echo_key:
            kept = [b for b in bubbles if _echo_key(b) != echo_key]
            if not kept:
                kept = [_fallback_ack(style)]
            bubbles = kept
    fillers = list((style or {}).get('fillers') or [])
    fillers = [f for f in fillers if isinstance(f, str) and 0 < len(f) <= 2]
    if fillers:
        rng = random.Random()
        for i, b in enumerate(bubbles):
            if len(b) <= 8 and rng.random() < 0.25:
                # 已经有了就别再补一个（「我提前去排队哈嘛」不像人话）
                if any(b.endswith(f) for f in fillers):
                    continue
                bubbles[i] = b + rng.choice(fillers)
    return bubbles


def delays(bubbles: list[str], *, base: float = 1.5, per_char: float = 0.9,
           lo: float = 3.0, hi: float = 8.0) -> list[float]:
    """每条消息发出来之前要等多久（秒）。

    第一条按「想一想 + 打字」估算，夹在 3~8 秒之间（用户明确要求的区间）；
    后续几条短很多，只比打字时间稍长一点，落在 0.8~3.5 秒。
    """
    if not bubbles:
        return []
    # 中文一个人打字大约 3~5 字/秒，读完再回还要加一点「想一想」；
    # 短句落在 3~4 秒，长句才会接近 8 秒，再加一点抖动，免得每次都是整数。
    jitter = random.uniform(-0.35, 0.55)
    first = 2.0 + len(bubbles[0]) * 0.38 + jitter
    out = [max(lo, min(hi, first))]
    for b in bubbles[1:]:
        # 后续几条是「接着打出来」的，只比纯打字慢一点
        out.append(max(0.8, min(2.6, 0.8 + len(b) * 0.12)))
    return [round(x, 2) for x in out]
