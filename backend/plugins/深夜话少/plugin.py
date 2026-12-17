"""深夜话少：凌晨 0 点到 5 点，给提示词补一条约束。

演示两件事：
  1. on_prompt 拿到的 value 是拼好的 system 文本，改完返回就会生效；
  2. ctx 里有本轮信息（hour / user_text / emotion），插件可以据此判断。
"""
from __future__ import annotations

_HINT = (
    '\n【此刻的状态】现在是凌晨，对方也还没睡。'
    '这种情况下真人话很少：不追问、不讲道理、不排比句，'
    '一句话能说完就别说三句；可以只说半句然后停住。'
)


def on_prompt(system_text, ctx):
    hour = ctx.get('hour')
    if hour is None:
        import datetime as _dt
        hour = _dt.datetime.now().hour
    if 0 <= int(hour) < 5:
        return system_text + _HINT
    return None
