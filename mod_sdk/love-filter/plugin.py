"""恋爱滤镜 —— 一个真正能看到效果的 MOD 示例。

挂在 on_reply（模型回复生成后、落库前），对她的文字做轻量甜化：

  · 句末句号 → 「呀 / 呢 / 嘛 / 啦」，让语气软下来；
  · 每隔几句把「。」换成「~」，像微信里拖长的尾音；
  · 偶尔在句尾加一个小表情（🍵/✨/💛），但不刷屏；
  · 问号、感叹号、引号、数字、链接一律不碰——不破坏语义。

刻意保持确定性（同一句输入永远同一句输出），方便验证「插件真的生效了」。
不联网、不读文件、不写库，2 秒 budget 内稳稳跑完。

用法：上传本文件夹打成的 zip 到「MOD 上传」，或在 plugins/ 里启用。
"""
from __future__ import annotations

import re

# 句尾语气词轮换表：按句子序号取，避免句句都一样
_ENDINGS = ('呀', '呢', '嘛', '啦', '哦')
_EMOJIS = ('✨', '💛', '🍵')

# 只匹配中文句号结尾（前面是正常字，不是小数点/省略号的一部分）
_PERIOD_TAIL = re.compile(r'(?<!\.)。(\s*)$')
# 分句用的标点（保留在结果里）
_SPLIT = re.compile(r'(?<=[。！？~])')


def _sweeten_line(line: str, idx: int) -> str:
    """甜化一行文本；idx 用来轮换语气词和表情，保证确定性。"""
    s = line.rstrip()
    if not s:
        return line

    # 1) 句末句号 → 语气词（每隔一句用波浪号，像拖尾音）
    if _PERIOD_TAIL.search(s):
        if idx % 3 == 0:
            s = _PERIOD_TAIL.sub('~\\1', s)
        else:
            ending = _ENDINGS[idx % len(_ENDINGS)]
            s = _PERIOD_TAIL.sub(ending + '\\1', s)

    # 2) 偶尔加一个小表情：只加在整段最后一行，且不重复刷
    if idx % 4 == 3 and s and s[-1] not in '！？~✨💛🍵':
        s = s + _EMOJIS[(idx // 4) % len(_EMOJIS)]

    return s


def on_reply(value, ctx):
    """hook: 回复落库前润色。返回新文本；返回 None 表示不改。

    只对恋人关系生效——给普通朋友/陌生人加嗲是串台。
    ctx['persona'] 由宿主在 on_reply 时传入，含 relation 字段。
    """
    if not isinstance(value, str) or not value.strip():
        return None

    persona = ctx.get('persona') or {}
    relation = str(persona.get('relation') or '').strip().lower()
    # 宿主用英文 'lover'，人格档案里也可能写中文「恋人/情侣/对象」
    if relation not in ('lover', '恋人', '情侣', '对象', '男朋友', '女朋友'):
        return None

    # 按行处理，每行内按句切分，逐句轮换
    out_lines = []
    sentence_idx = 0
    for raw_line in value.split('\n'):
        if not raw_line.strip():
            out_lines.append(raw_line)
            continue
        parts = _SPLIT.split(raw_line)
        sweetened = []
        for part in parts:
            if part.strip():
                sweetened.append(_sweeten_line(part, sentence_idx))
                sentence_idx += 1
            else:
                sweetened.append(part)
        out_lines.append(''.join(sweetened))

    result = '\n'.join(out_lines)

    # 3) 末尾甜签：不管前面有没有句号都加，保证「一眼看出插件生效」。
    #    已有的「标点软化」插件会先删句末句号，所以不能只靠句号变换。
    #    用确定性轮换（按回复长度取模），同一句输入永远同一句输出。
    last = result.rstrip()
    if last and last[-1] not in '✨💛🍵':
        tail = _EMOJIS[len(last) % len(_EMOJIS)]
        result = last + tail

    return result if result != value else None
