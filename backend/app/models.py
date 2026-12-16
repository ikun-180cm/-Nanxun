"""ORM 数据模型：用户、会话、消息、长期记忆、情绪记录、人格扮演。"""
from datetime import datetime

from sqlalchemy import (
    JSON,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base


class User(Base):
    __tablename__ = 'users'

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    nickname: Mapped[str] = mapped_column(String(64), default='')
    #: 用户性别：male/female，用于人物记忆里把「用户」换成「他/她」（人物视角）
    gender: Mapped[str] = mapped_column(String(16), default='female')
    role: Mapped[str] = mapped_column(String(16), default='user')  # user / admin
    #: 本地安全问答：忘记密码时自助重置（单机无邮箱/短信，用问答代替）
    security_question: Mapped[str] = mapped_column(String(128), default='')
    #: 答案用与密码相同的 PBKDF2 加盐摘要，不明文落库
    security_answer_hash: Mapped[str] = mapped_column(String(255), default='')
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    conversations: Mapped[list['Conversation']] = relationship(back_populates='user')


class Conversation(Base):
    __tablename__ = 'conversations'

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey('users.id'), index=True)
    #: 这段对话属于哪个人格。换人格就换一段对话，否则模型会接着上一个人的上下文说话。
    persona_id: Mapped[int | None] = mapped_column(ForeignKey('personas.id'), nullable=True, index=True)
    title: Mapped[str] = mapped_column(String(128), default='新对话')
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )

    user: Mapped['User'] = relationship(back_populates='conversations')
    messages: Mapped[list['Message']] = relationship(
        back_populates='conversation', order_by='Message.id'
    )


class Message(Base):
    __tablename__ = 'messages'

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    conversation_id: Mapped[int] = mapped_column(ForeignKey('conversations.id'), index=True)
    role: Mapped[str] = mapped_column(String(16), nullable=False)  # user / assistant
    content: Mapped[str] = mapped_column(Text, nullable=False)
    emotion: Mapped[str] = mapped_column(String(32), default='')
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    #: 消息类型：text=文字（content 就是要显示的内容）；voice=语音
    kind: Mapped[str] = mapped_column(String(16), default='text')
    #: 语音文件名（相对存储目录），kind=voice 时有值
    audio: Mapped[str] = mapped_column(String(255), default='')
    #: 语音时长（秒）
    duration: Mapped[float] = mapped_column(Float, default=0.0)
    #: 语音的识别文本。**不默认展示** —— 用户要的是"发语音"，
    #: 文字只是系统理解语义用的，以及供用户右键「语音转文本」时查看。
    transcript: Mapped[str] = mapped_column(Text, default='')
    #: 这条消息从哪来：chat=聊天页；call=语音通话；proactive=她主动发的。
    #: 聊天列表默认只画 chat —— 否则打电话时说的话会同时出现在聊天页
    #: （用户 11-11 列的第 4 条）。
    origin: Mapped[str] = mapped_column(String(16), default='chat', index=True)
    #: 这一轮生成这条回复时的决策快照（JSON）：召回的记忆与相似度、情绪判定、
    #: 音色来源、人格片段、节奏。供前端「为什么这么说」溯源展示用，旧消息为空串。
    meta_json: Mapped[str] = mapped_column(Text, default='')

    conversation: Mapped['Conversation'] = relationship(back_populates='messages')


class EmotionLog(Base):
    """情绪记录：供情绪看板统计与趋势分析。"""

    __tablename__ = 'emotion_logs'

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey('users.id'), index=True)
    message_id: Mapped[int | None] = mapped_column(ForeignKey('messages.id'), nullable=True)
    emotion: Mapped[str] = mapped_column(String(32), default='neutral')
    score: Mapped[float] = mapped_column(Float, default=0.0)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class VoiceConfig(Base):
    """用户的音色配置。一个用户可保存多套，其中一套为启用状态。"""

    __tablename__ = 'voice_configs'

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey('users.id'), index=True)
    name: Mapped[str] = mapped_column(String(64), default='默认音色')
    gender: Mapped[str] = mapped_column(String(8), default='female')   # male / female
    speaker_id: Mapped[int] = mapped_column(Integer, default=42)
    pitch_semitones: Mapped[float] = mapped_column(Float, default=0.0)  # -4 ~ +4
    speed: Mapped[float] = mapped_column(Float, default=1.0)            # 0.6 ~ 1.5
    character: Mapped[float] = mapped_column(Float, default=0.5)        # 0 沉稳 ~ 1 活泼
    is_active: Mapped[int] = mapped_column(Integer, default=0)

    # ---- 声音克隆（云端复刻）----
    #: 合成引擎：vits = 预置音色库；cosyvoice2 = 云端复刻音色
    engine: Mapped[str] = mapped_column(String(16), default='vits')
    #: 音色托管在哪：cloud = 云端复刻（当前唯一路径）
    provider: Mapped[str] = mapped_column(String(16), default='cloud')
    #: 云端复刻音色 ID。非空时合成优先用它，.env 的全局音色只作兜底
    cloud_voice_id: Mapped[str] = mapped_column(String(128), default='')
    #: 克隆音色归属于哪个人格（同一个用户可能给多个人格各配一个声音）
    persona_id: Mapped[int | None] = mapped_column(
        ForeignKey('personas.id'), nullable=True, index=True)
    #: 参考音频文件与它的准确转写 —— 克隆时两者一起喂给模型
    clone_ref_wav: Mapped[str] = mapped_column(String(255), default='')
    clone_ref_text: Mapped[str] = mapped_column(Text, default='')
    #: 建这个音色时测得的音色相似度，便于在界面上标示可信度
    clone_similarity: Mapped[float] = mapped_column(Float, default=0.0)

    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class VoiceEventLog(Base):
    """情绪联动记录：便于说明"何时触发了联动、如何生效、何时回归基线"。"""

    __tablename__ = 'voice_event_logs'

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey('users.id'), index=True)
    message_id: Mapped[int | None] = mapped_column(ForeignKey('messages.id'), nullable=True)
    source: Mapped[str] = mapped_column(String(16), default='baseline')  # baseline / emotion
    emotion: Mapped[str] = mapped_column(String(32), default='')
    confidence: Mapped[float] = mapped_column(Float, default=0.0)
    tone: Mapped[str] = mapped_column(String(32), default='')
    pitch_semitones: Mapped[float] = mapped_column(Float, default=0.0)
    speed: Mapped[float] = mapped_column(Float, default=1.0)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


# ---------------------------------------------------------------------------
# 人格扮演
# ---------------------------------------------------------------------------
class Persona(Base):
    """被扮演的目标对象的人格档案。

    注意与 Memory 的区别：
      Memory   记录的是「用户」的信息——让 AI 知道在跟谁说话
      Persona  描述的是「AI 应该成为谁」——让 AI 知道自己是谁
    """

    __tablename__ = 'personas'

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey('users.id'), index=True)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    relation: Mapped[str] = mapped_column(String(32), default='')   # 与用户的关系
    avatar: Mapped[str] = mapped_column(String(255), default='')
    basic_info: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    personality: Mapped[str] = mapped_column(Text, default='')
    speaking_style: Mapped[str] = mapped_column(Text, default='')
    likes: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    dislikes: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    background: Mapped[str] = mapped_column(Text, default='')
    is_active: Mapped[int] = mapped_column(Integer, default=0)
    #: 创建方式，决定「用哪个知识库、走哪条提示词分支」：
    #:   distill = 聊天记录蒸馏（知识库 B：她的原话 + 事实）
    #:   prompt  = 自定义提示词（知识库 B：提示词 + 用户手加的事实）
    #:   blank   = 空白创建，只选关系（知识库 A：外部闲聊语料）
    mode: Mapped[str] = mapped_column(String(16), default='distill', index=True)
    #: 'female' / 'male' / ''（未知）。提示词与界面文案据此决定用「她」还是「他」。
    gender: Mapped[str] = mapped_column(String(16), default='')
    #: prompt 模式下用户粘贴的人设提示词；distill/blank 留空
    custom_prompt: Mapped[str] = mapped_column(Text, default='')
    #: 知识库范围：persona = 只用她自己的库，external = 用外部通用库，none = 都不用。
    #: 留空则按 mode 推导（见 services/persona.py: kb_scope_of）。
    kb_scope: Mapped[str] = mapped_column(String(16), default='')
    source_stats: Mapped[dict | None] = mapped_column(JSON, nullable=True)  # 统计：导入消息数等
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )

    facts: Mapped[list['PersonaFact']] = relationship(back_populates='persona')
    examples: Mapped[list['StyleExample']] = relationship(back_populates='persona')


class PersonaFact(Base):
    """关于目标对象的生活细节，用于扮演时检索「自己的生活」。"""

    __tablename__ = 'persona_facts'

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    persona_id: Mapped[int] = mapped_column(ForeignKey('personas.id'), index=True)
    category: Mapped[str] = mapped_column(String(24), default='life')
    # 这条事实讲的是谁：user=用户本人 / persona=她(角色) / relation=两人关系
    subject: Mapped[str] = mapped_column(String(12), default='unknown')  # life/preference/event/relation
    content: Mapped[str] = mapped_column(Text, nullable=False)
    #: 时间线索（元旦 / 今年国庆 / 这学期 / 去年…）。用于「回忆」页按时间归位。
    time_hint: Mapped[str] = mapped_column(String(24), default='')
    importance: Mapped[float] = mapped_column(Float, default=1.0)   # 1 普通 / 2 重要 / 3 关键节点
    weight: Mapped[float] = mapped_column(Float, default=1.0)       # 遗忘曲线用的记忆强度 S
    hit_count: Mapped[int] = mapped_column(Integer, default=0)
    protected: Mapped[int] = mapped_column(Integer, default=0)      # 关键节点受保护，不参与清理
    source: Mapped[str] = mapped_column(String(32), default='chat_log')
    #: 抽取置信度。低于阈值的条目在提示词里降权，或在面板上标成「待确认」。
    confidence: Mapped[float] = mapped_column(Float, default=1.0)
    #: 这条事实是哪个导入任务蒸馏出来的（溯源：用户能点回去看原始对话）
    job_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    #: 原文依据：抽取时引用的那句原话（截断到 64 字），用于人工复核
    evidence: Mapped[str] = mapped_column(String(64), default='')
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    last_hit_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    persona: Mapped['Persona'] = relationship(back_populates='facts')


class StyleExample(Base):
    """目标对象的真实发言样例，检索出来后作为 few-shot 示例注入提示词。

    这是让扮演"像活人"的关键：模型模仿的是真实的人的说话方式，
    而不是被要求"表现得亲切一点"。
    """

    __tablename__ = 'style_examples'

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    persona_id: Mapped[int] = mapped_column(ForeignKey('personas.id'), index=True)
    situation: Mapped[str] = mapped_column(Text, default='')   # 对方说了什么（情境）
    utterance: Mapped[str] = mapped_column(Text, nullable=False)  # 目标对象怎么回应的
    tokens: Mapped[int] = mapped_column(Integer, default=0)
    #: 场景标签（安慰/吐槽/关心/想念/玩笑/争执/日常），选 few-shot 时按场景配比
    scene: Mapped[str] = mapped_column(String(24), default='日常')
    #: 来源：chat_log = 从真实聊天记录成对抽出；distill = 离线蒸馏；manual = 手工录入
    source: Mapped[str] = mapped_column(String(32), default='chat_log')
    #: 质量分（0~1）。按口语度、长度、去重后打分，低分样例不进 few-shot
    confidence: Mapped[float] = mapped_column(Float, default=1.0)
    job_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    #: 这句发生在什么时候（只有截图里带完整日期时才非空）
    ts: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    persona: Mapped['Persona'] = relationship(back_populates='examples')


class ImportJob(Base):
    """聊天记录导入任务，支持大文件异步处理与进度查询。"""

    __tablename__ = 'import_jobs'

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey('users.id'), index=True)
    persona_id: Mapped[int] = mapped_column(ForeignKey('personas.id'), index=True)
    filename: Mapped[str] = mapped_column(String(255), default='')
    fmt: Mapped[str] = mapped_column(String(32), default='auto')
    status: Mapped[str] = mapped_column(String(16), default='pending')  # pending/running/done/failed
    stage: Mapped[str] = mapped_column(String(32), default='')
    total_messages: Mapped[int] = mapped_column(Integer, default=0)
    parsed_messages: Mapped[int] = mapped_column(Integer, default=0)
    extracted_facts: Mapped[int] = mapped_column(Integer, default=0)
    extracted_examples: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str] = mapped_column(Text, default='')
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    # ---- 阶段化与断点续跑（v2：刷新不丢进度、失败可重试）----
    #: 0~100 的总进度。前端进度条只认这个数，不用自己按阶段猜。
    progress: Mapped[int] = mapped_column(Integer, default=0)
    #: 第几个阶段 / 共几个阶段，方便前端画「第 3/7 步」
    stage_index: Mapped[int] = mapped_column(Integer, default=0)
    stage_total: Mapped[int] = mapped_column(Integer, default=0)
    #: 每个阶段的明细：[{key,label,status,started_at,finished_at,note}]
    #: 存库而不是存内存，页面刷新后阶段条仍然完整。
    stages: Mapped[list | None] = mapped_column(JSON, nullable=True)
    #: 跑到一半失败时停在哪个阶段，重试从这里续跑，不用重新 OCR
    failed_stage: Mapped[str] = mapped_column(String(24), default='')
    #: 已经尝试过几次（含手动重试）
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    #: 本次任务用到的参数与产物路径：{ocr_engine, images:[...], options:{...}}
    params: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    ocr_engine: Mapped[str] = mapped_column(String(24), default='')
    #: 最近一次心跳。进程被杀时靠它判断任务是死是活。
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )

    def to_dict(self) -> dict:
        """API 统一序列化。

        params 里存的是「本次任务的参数与产物」（原图路径、实际引擎、档案 id），
        前端不想每次都去翻 JSON，所以这里把常用字段摊平出来。
        """
        params = self.params or {}

        def fmt(value) -> str:
            return value.strftime('%Y-%m-%d %H:%M:%S') if value else ''

        return {
            'id': self.id,
            'user_id': self.user_id,
            'persona_id': self.persona_id,
            'filename': self.filename or '',
            'fmt': self.fmt or '',
            'mode': params.get('mode') or 'screenshot',
            'status': self.status,
            'stage': self.stage or '',
            'progress': int(self.progress or 0),
            'stage_index': int(self.stage_index or 0),
            'stage_total': int(self.stage_total or 0),
            'stages': self.stages or [],
            'total_messages': int(self.total_messages or 0),
            'parsed_messages': int(self.parsed_messages or 0),
            'extracted_facts': int(self.extracted_facts or 0),
            'extracted_examples': int(self.extracted_examples or 0),
            'error': self.error or '',
            'failed_stage': self.failed_stage or '',
            'attempts': int(self.attempts or 0),
            'engine': params.get('engine') or self.ocr_engine or '',
            'engine_used': params.get('engine_used') or self.ocr_engine or '',
            'images': len(params.get('images') or []),
            'profile_id': params.get('profile_id'),
            'profile_version': params.get('profile_version'),
            'distill_mode': params.get('distill_mode') or '',
            'started_at': fmt(self.created_at),
            'heartbeat_at': fmt(self.heartbeat_at),
            'finished_at': fmt(self.finished_at),
            'created_at': fmt(self.created_at),
            'updated_at': fmt(self.updated_at),
        }


class ImportMessage(Base):
    """从截图里识别出来的一条消息（导入链路的产物）。

    为什么不复用 messages 表：那张表存的是「用户 ⇄ AI」的对话（role=user/assistant），
    而这里存的是「用户 ⇄ 目标对象」的历史聊天记录，字段含义完全不同
    （说话人只有 me/other、时间是可缺的锚点、带 OCR 置信度）。
    混在一张表里，任何一次会话列表查询都要额外过滤，得不偿失。
    """

    __tablename__ = 'import_messages'

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    job_id: Mapped[int] = mapped_column(ForeignKey('import_jobs.id'), index=True)
    #: 全序：同一任务内按截图顺序 + 图内顺序排列，合并去重后重新编号
    seq: Mapped[int] = mapped_column(Integer, default=0)
    #: me = 用户本人（截图右侧）；other = 目标对象（左侧）；system = 撤回/拍一拍等提示
    #: time = 时间戳分隔条；media = 图片/语音/表情等非文本气泡
    speaker: Mapped[str] = mapped_column(String(16), default='other')
    kind: Mapped[str] = mapped_column(String(16), default='text')  # text/media/time/system
    content: Mapped[str] = mapped_column(Text, default='')
    #: 时间锚点原文（"10月14日 17:17"），保留原样便于校对
    ts_raw: Mapped[str] = mapped_column(String(32), default='')
    #: 只有拿到「年月日 + 时分」时才落成真正的时间，否则留空——不猜。
    ts: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    #: 1 = 时间是从上方时间条继承来的（不是这条消息自带的），界面要标"约"
    ts_est: Mapped[int] = mapped_column(Integer, default=0)
    #: 来自第几张截图（从 0 开始），校对时能定位回原图
    image_index: Mapped[int] = mapped_column(Integer, default=0)
    #: OCR 置信度（本地引擎有；大模型视觉没有就留 0）
    score: Mapped[float] = mapped_column(Float, default=0.0)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class PersonaProfile(Base):
    """一次蒸馏产出的人格档案（可版本化，可回滚）。

    三张旧表（persona_facts / style_examples / personas 本身）是「可用素材」，
    这张表是「素材的定格快照」：同一人格可以导出多版档案，
    出问题能回到上一版，答辩时也能讲清"第 2 版比第 1 版多了什么"。
    """

    __tablename__ = 'persona_profiles'

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    persona_id: Mapped[int] = mapped_column(ForeignKey('personas.id'), index=True)
    job_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    version: Mapped[int] = mapped_column(Integer, default=1)
    #: 1 = 当前生效版本（同一人格只允许一个为 1）
    is_current: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(16), default='ready')  # ready/partial
    #: 语料统计：{messages, her_messages, turns, span:{start,end}}
    corpus: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    #: 风格五维：{vocabulary, syntax, pragmatics, topics, time}，每维含 summary + 证据
    style: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    #: 完整档案（前端 GET /profile 直接拿它渲染，不再二次拼装）
    profile: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    summary: Mapped[str] = mapped_column(Text, default='')
    facts_count: Mapped[int] = mapped_column(Integer, default=0)
    examples_count: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class ProactiveConfig(Base):
    """主动发消息的配置：她按你设的时间段和频率主动找你。

    只存「什么时候可以发」，真正发不发还要过三道闸：
    作息（clock.pace）、每天上限、两次之间的最小间隔。
    """

    __tablename__ = 'proactive_configs'

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey('users.id'), index=True)
    persona_id: Mapped[int] = mapped_column(ForeignKey('personas.id'), index=True)
    enabled: Mapped[int] = mapped_column(Integer, default=0)
    #: 允许发送的时间段，[{"start":"09:00","end":"12:00"}, ...]，空表示不限
    windows: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    #: 两次主动消息之间的最小间隔（分钟）
    min_gap_min: Mapped[int] = mapped_column(Integer, default=90)
    #: 每天最多几条
    max_per_day: Mapped[int] = mapped_column(Integer, default=4)
    #: 渠道：{"text":true,"voice":false}（语音条 = 文本 + TTS 音频）
    channels: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    #: 最近一次发送时间，用于间隔与每日上限
    last_sent_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )


class ProactiveLog(Base):
    """主动消息的发送记录。用于每日上限、频率审计，以及前端「她找过你几次」。"""

    __tablename__ = 'proactive_logs'

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey('users.id'), index=True)
    persona_id: Mapped[int] = mapped_column(ForeignKey('personas.id'), index=True)
    conversation_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    message_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    kind: Mapped[str] = mapped_column(String(16), default='text')  # text / voice
    text: Mapped[str] = mapped_column(Text, default='')
    #: 为什么发：window / idle / festival，便于复现策略
    reason: Mapped[str] = mapped_column(String(32), default='')
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), index=True)


class PersonaTrash(Base):
    """Persona moved to the recycle bin: restorable for 3 days."""
    __tablename__ = 'persona_trash'

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    persona_id: Mapped[int] = mapped_column(
        ForeignKey('personas.id'), index=True, unique=True)
    user_id: Mapped[int] = mapped_column(ForeignKey('users.id'), index=True)
    deleted_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, index=True)