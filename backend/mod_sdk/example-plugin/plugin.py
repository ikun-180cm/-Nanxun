"""MOD SDK 示例插件。

这就是插件的全部：一个普通 Python 文件，导出若干钩子函数即可。
宿主会在对应时机调用它们，签名统一为 (value, ctx)。

打包时把整个文件夹压成 zip：
    manifest.json  ← 必需
    plugin.py      ← 必需
    （可附其它资源文件）
"""


def on_prompt(value, ctx):
    """提示词组装完成后调用。value 是 system 文本，返回新的 system 文本。

    ctx 保证有这些键（值可能是 None）：
        hook       当前钩子名，这里是 'on_prompt'
        host       {'api_version': 1, 'hooks': [...], 'timeout': 2, 'budget': 4}
        persona    当前人格 dict（可能 None）
        user_id    当前用户 id
        history    近期对话消息列表

    只做轻量字符串处理。别在这里联网、读大文件或写死循环——
    超时会被宿主放弃等待（默认 2 秒，manifest 最多放宽到 5 秒）。
    """
    if not isinstance(value, str):
        return value
    return value + '\n\n[示例插件提醒] 说话自然一点，像老朋友，别用书面语。'


# ---- 其它钩子的写法（签名完全一样，改个函数名即可）--------------------
# def on_user_message(value, ctx):
#     """用户消息入库前：可清洗或拦截。返回 None 表示拦下这条。"""
#     return value
#
# def on_reply(value, ctx):
#     """模型回复生成后、落库前：可润色。返回新的回复文本。"""
#     return value
