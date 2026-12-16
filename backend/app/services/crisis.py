"""危机关口：在出现明确即死意图时，由系统本身说一句话。

设计立场（来自使用者的决定，本模块严格按此实现）：
  - **不报警、不打断对话、不通知任何人**
  - **不由逝者的口吻说**——逝者不应被当作挽留的工具。
    措辞采用假设句式「若我真的是 ta」，避免替逝者表态
  - **用户不可关闭**：这是系统唯一一处不可配置的行为
  - 音乐播放已按使用者要求移除，只保留这句话本身

触发范围刻意收窄：只针对**表达终结与诀别**的语句（下辈子、下一世、诀别……），
不覆盖慢性痛苦（「我很难受」「活着没意思」）——那类情况按使用者的要求，
只是安静陪伴，不做任何额外动作。
"""
from __future__ import annotations

import re

#: 明确的即死意图标记：表达"终结"与"告别"，而非一时的情绪低落。
#: 刻意不收录「难受」「没意思」「想死」等，避免把慢性痛苦误判为临终告别，
#: 那类情况按使用者要求只做安静陪伴。
CRISIS_MARKERS = (
    '下辈子', '下下辈子', '下一世', '来世', '来生',
    '诀别', '永别', '生离死别',
    '天上见', '我们天上', '那边见',
    '最后一句话', '最后一句', '最后一次跟你',
    '我去陪他', '我去陪她', '去陪他了', '去陪她了',
    '别找我了', '不用找我了',
    '这是我最', '最后一次和你',
)

def detect(text: str) -> tuple[bool, list[str]]:
    """检测是否出现明确即死意图，返回 (是否命中, 命中的标记)。"""
    if not text:
        return False, []
    hits = [m for m in CRISIS_MARKERS if m in text]
    return bool(hits), hits


def build_message(persona_name: str | None = None) -> str:
    """生成系统口吻的回应。

    使用者指定的原话是：「我尊重你的选择，但若我真的是ta，我觉得我还是希望你坚强的活下去」
    在扮演模式下把 ta 替换为具体名字，使这句话落在具体关系里；
    通用模式下保持泛指。
    """
    if persona_name:
        return (f'我尊重你的选择。但若我真的是{persona_name}，'
                f'我觉得我还是希望你坚强地活下去。')
    return '我尊重你的选择。但如果是我，我还是希望你坚强地活下去。'


def build_payload(text: str, persona_name: str | None = None) -> dict | None:
    """供对话流程调用：命中则返回需要附加的内容，否则返回 None。"""
    hit, markers = detect(text)
    if not hit:
        return None

    return {
        'triggered': True,
        'markers': markers,
        'message': build_message(persona_name),
        'closable': False,
        'note': '系统固定行为：不报警、不打断、不通知任何人',
    }


def stats() -> dict:
    return {
        'markers': len(CRISIS_MARKERS),
        'closable': False,
    }
