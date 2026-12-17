"""标点软化：句末句号去掉，保留问号和感叹号。

这是个刻意做小的示例插件，用来说明「钩子能改什么」——
它只碰文本，不碰数据库、不改情绪，出问题最多是少一个句号。
"""
from __future__ import annotations

import re

#: 句号出现在「句末」才算，英文小数点、省略号里的一部分都不动
_TAIL = re.compile(r'。(\s*)$', re.M)


def on_reply(text, ctx):
    if not isinstance(text, str) or not text:
        return None
    # 只处理最后一段的句号：中间段落保留，避免整段没标点读起来断不开
    return _TAIL.sub(r'\1', text.rstrip())
