"""关系决定蒸馏与对话的视角。

同一个人，在恋人面前和在父母面前说话方式是两套的：
- 恋人：撒娇、称呼、晚安安可、吃醋、共同计划
- 亲人：方言、家常事务、催与唠叨、报平安
- 朋友：互损、玩笑、约饭、共同朋友

蒸馏时把关系当作**先验**喂给模型，它才知道"该盯什么细节"；
不选关系也能跑，只是抽出来的东西更泛。
"""

RELATION_KEYS = ('lover', 'family', 'friend')

LABELS = {
    'lover': '恋人',
    'family': '亲人',
    'friend': '朋友',
}

# 事实抽取时该重点找什么
FACT_HINTS = {
    'lover': (
        '两人是恋人关系。优先抽：本人怎么称呼对方（昵称/小名/老公宝宝之类）、'
        '两人共同经历过的事（约会、旅行、吵架和好）、本人撒娇或吃醋时的表达、'
        '本人关心对方身体作息的具体说法、两人计划过的事。'
    ),
    'family': (
        '两人是亲人关系。优先抽：本人在家庭里的角色与位置、'
        '家里的具体事务（做饭、买菜、身体、看病、催回家、催婚）、'
        '本人怎么称呼对方（妈/爸/奶奶之类）、逢年过节家中的习惯、'
        '本人叮嘱或唠叨的内容。'
    ),
    'friend': (
        '两人是朋友关系。优先抽：共同认识的人、一起做的事（吃饭、打游戏、出门玩）、'
        '互相吐槽或互损的话题、本人的工作或学校日常、'
        '本人约人时的说法、共同玩过的梗。'
    ),
}

# 风格总结时该看哪几处
STYLE_HINTS = {
    'lover': (
        '两人是恋人关系。风格总结要点：称呼与昵称、撒娇和讨哄的说法、'
        '表达想念与吃醋的方式、早安晚安的固定话术、'
        '生气时与和好时的语气差别、表情与语气词密度。'
    ),
    'family': (
        '两人是亲人关系。风格总结要点：亲属称呼、方言词与土话、'
        '命令式和关心式短句（快去吃饭 / 别熬夜）、'
        '唠叨与叮嘱的句式、报平安和问候家人的固定说法、说话时的辈分语气。'
    ),
    'friend': (
        '两人是朋友关系。风格总结要点：玩笑与互损的尺度、'
        '约时间和约饭的说法、共同梗和口头禅、'
        '吐槽时的夸张方式、称呼对方的叫法与起外号习惯。'
    ),
}


def key_of(rel) -> str | None:
    """把各种写法的关系名归一到 lover / family / friend。

    认不出来返回 None —— 宁可当"没指定"，也不要硬套一个错误的关系。
    """
    if not rel:
        return None
    r = str(rel).strip()
    if not r:
        return None
    if r in RELATION_KEYS:
        return r
    for key, label in LABELS.items():
        if r == label:
            return key
    if any(w in r for w in ('恋人', '对象', '男友', '女友', '男朋友', '女朋友', '老公',
                            '老婆', '媳妇', '爱人', '前任', '男友', '暗恋')):
        return 'lover'
    if any(w in r for w in ('亲', '妈', '爸', '爷', '奶', '姥', '姨', '舅', '叔',
                            '哥', '姐', '弟', '妹', '女儿', '儿子', '家人', '父亲', '母亲')):
        return 'family'
    if any(w in r for w in ('朋友', '同学', '同事', '舍友', '室友', '闺蜜', '兄弟', '哥们')):
        return 'friend'
    return None


def label_of(rel) -> str:
    key = key_of(rel)
    return LABELS.get(key, '') if key else (str(rel) if rel else '')


def fact_hint(rel) -> str:
    hint = FACT_HINTS.get(key_of(rel), '')
    if not hint:
        return ''
    # 关系是先验，不是许可：不加这句，模型会顺手编一个"恋人间的昵称"出来
    return (hint + '\n注意：以上只是重点方向，只写聊天记录里真的出现过的内容；'
            '没有出现过的称呼、经历、说法一律不要编。')


def style_hint(rel) -> str:
    hint = STYLE_HINTS.get(key_of(rel), '')
    if not hint:
        return ''
    return (hint + '\n注意：以上只是重点方向，只总结聊天记录里真实体现的说话方式；'
            '没有证据的说法宁可留空，也不要套模板。')
