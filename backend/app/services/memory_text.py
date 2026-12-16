"""记忆摘要 → 人物第一人称视角（展示用，不改库里的原文）。

记忆是「人物的记忆」，所以从人物视角讲：
  - 「用户」= 使用者 → 按用户性别称「她 / 他」
  - 「对方」= 人物自己 → 但抽取器偶尔也用它指用户，需看主语判断
  - 「她 / 他」作主语且指人物 → 「我」（保守判断）
  - 「自己」在这类摘要里多指主语（用户）→ 跟「用户」一样还原成「她 / 他」；
    但「她自己 / 他自己」指人物，保留为「我自己」（不跟着用户走）

只改代词指代，不改动作、事实、时间——这是视角还原，不是编造。
原文始终保留在库里；这里只产出展示版本。
"""
from __future__ import annotations

import re


def _you(gender: str) -> str:
    return '他' if gender == 'male' else '她'


def to_persona_view(text: str, gender: str = 'female', limit: int = 60) -> str:
    """第三人称摘要 → 人物第一人称视角展示版。"""
    s = str(text or '').strip().replace('\n', ' ')
    if not s:
        return ''
    you = _you(gender)
    PH = '\x00YOU\x00'   # 占位符：避免「她/他」既指用户又指人物时误换
    SELF = '\x00SELF\x00'  # 「她/他自己」= 人物自己，先护住再还原成「我自己」

    # 特殊：原文以「我」开头且无「用户/对方」= 用户手写的事实（如「我…向她表白」）。
    # 这里「我」是用户、「她/他」是人物，正好是常规情况的逆向映射。
    if re.match(r'^我', s) and '用户' not in s and '对方' not in s:
        s = re.sub(r'^我', PH, s)          # 我(用户) → 占位
        s = re.sub(r'(她|他)', '我', s)     # 她/他(人物) → 我
        s = s.replace(PH, you)             # 用户 → 她/他
    else:
        # 常规：用户 → 占位符（最后还原成 她/他）
        s = s.replace('用户', PH)
        # 「她/他自己」= 人物自己，护住，别被后面的「自己→用户」带走
        s = re.sub(r'(她|他)自己', SELF, s)
        # 对方：句首是「她/他」指人物时，「对方」= 用户；否则 = 人物自己
        person_subj = bool(re.match(r'^(她|他)', s))
        s = s.replace('对方', PH if person_subj else '我')
        # 剩余的「她/他」都指人物 → 我（用户已被占位符保护）
        s = re.sub(r'(她|他)', '我', s)
        # 剩下的「自己」= 主语用户 → 跟用户一样还原（如「对方不哄自己」→「我不哄她」）
        s = s.replace('自己', PH)
        s = s.replace(SELF, '我自己')
        s = s.replace(PH, you)


    # 按标点收完整句，不硬切
    parts = [p.strip() for p in re.split(r'(?<=[。！？；])', s) if p.strip()]
    if not parts:
        return ''
    out = parts[0]
    if len(out) < limit and len(parts) > 1:
        out += parts[1]
    if len(out) <= limit:
        return out
    if len(parts[0]) <= limit:
        return parts[0]
    cut = s[:limit]
    sep = max(cut.rfind('，'), cut.rfind('、'), cut.rfind('；'))
    return cut[:sep] if sep >= 20 else cut.rstrip('，、；： ')
