"""语音配置服务：用户自定义基线 + 情绪驱动的临时覆盖 + 平复后自动回归。

设计要点（对应需求）：
  1. 默认情况下**完全执行用户的自定义设置**（基线）
  2. 检测到用户情绪波动时，在基线上**叠加**情绪偏移，临时覆盖
  3. 情绪平复后**自动回到基线**，用户设置不被篡改
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field, replace

# ---------- 合法范围 ----------
PITCH_MIN, PITCH_MAX = -4.0, 4.0        # 半音
SPEED_MIN, SPEED_MAX = 0.6, 1.5
CHARACTER_MIN, CHARACTER_MAX = 0.0, 1.0  # 沉稳 -> 活泼

# ---------- 情绪标签（7 类模型的真实输出，顺序取自模型 config.id2label）----------
# 0=恐惧 1=愤怒 2=厌恶 3=喜好 4=悲伤 5=高兴 6=惊讶
EMOTION_LABELS = ['恐惧', '愤怒', '厌恶', '喜好', '悲伤', '高兴', '惊讶']
NEUTRAL_LABELS = {'惊讶'}                # 视为中性、不触发覆盖

# ---------- 情绪 -> 语音偏移 ----------
# pitch 单位半音；speed 为乘数；两者都叠加在用户基线上
EMOTION_OVERRIDES: dict[str, dict] = {
    '悲伤': {'pitch': -1.5, 'speed': 0.88, 'tone': '温柔安抚'},
    '恐惧': {'pitch': -1.0, 'speed': 0.90, 'tone': '稳定情绪'},
    '愤怒': {'pitch': -0.5, 'speed': 0.85, 'tone': '缓和降温'},
    '厌恶': {'pitch': -0.5, 'speed': 0.95, 'tone': '平稳克制'},
    '高兴': {'pitch': +1.0, 'speed': 1.05, 'tone': '愉悦共鸣'},
    '喜好': {'pitch': +0.5, 'speed': 1.02, 'tone': '亲切回应'},
    '惊讶': {'pitch': 0.0, 'speed': 1.00, 'tone': '自然'},
}

# 触发覆盖所需的最低置信度（与 emotion.MODEL_TRIGGER_CONFIDENCE 保持一致）
CONFIDENCE_THRESHOLD = 0.70   # 干预阈值：够高才临时改写语气并提示用户
#: 语气阈值。比干预阈值低很多：日常聊天几乎判不到 0.7，
#: 但不带情绪的声音听起来永远是「一个调」。这一层只让声音有起伏，
#: 不改写人格提示词、不弹「情绪变化」提示。
EXPRESSION_THRESHOLD = 0.22
# 连续多少条中性消息后判定"情绪已平复"（滞回，避免来回抖动）
CALM_STREAK_TO_RELEASE = 2


def _clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


@dataclass
class VoiceProfile:
    """用户自定义的语音基线。"""

    gender: str = 'female'          # male / female
    speaker_id: int = 42            # 模型说话人编号
    pitch_semitones: float = 0.0    # -4 ~ +4
    speed: float = 1.0              # 0.6 ~ 1.5
    character: float = 0.5          # 0 = 沉稳, 1 = 活泼
    name: str = '默认音色'           # 配置名，便于保存多套

    # ---- 声音克隆 ----
    #: 合成引擎：vits = 预置音色库；cosyvoice2 = 云端克隆音色
    engine: str = 'vits'
    persona_id: int | None = None   # 这个克隆音色属于哪个人格
    clone_ref_wav: str = ''         # 参考音频路径
    clone_ref_text: str = ''        # 参考音频的准确转写
    voice_id: int = 0               # 对应的 voice_configs.id，便于回溯
    #: 云端复刻音色 ID（硅基流动/百炼返回）。非空时云端合成优先用它
    cloud_voice_id: str = ''

    @property
    def is_clone(self) -> bool:
        return self.engine == 'cosyvoice2' and bool(self.clone_ref_wav)

    def normalized(self) -> 'VoiceProfile':
        return replace(
            self,
            pitch_semitones=_clamp(self.pitch_semitones, PITCH_MIN, PITCH_MAX),
            speed=_clamp(self.speed, SPEED_MIN, SPEED_MAX),
            character=_clamp(self.character, CHARACTER_MIN, CHARACTER_MAX),
            gender=self.gender if self.gender in ('male', 'female') else 'female',
        )

    def to_dict(self) -> dict:
        d = asdict(self)
        d['is_clone'] = self.is_clone
        return d


@dataclass
class EmotionState:
    """运行时情绪状态（不落库，或仅落情绪日志）。"""

    current: str = '中性'
    confidence: float = 0.0
    override_active: bool = False
    calm_streak: int = 0
    #: 语气层情绪（不到干预阈值但足以让声音有起伏）
    expression: str = ''
    expression_conf: float = 0.0
    history: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class ResolvedVoice:
    """最终用于合成的语音参数（含来源说明，便于前端展示与调试）。"""

    speaker_id: int
    pitch_semitones: float
    speed: float
    noise_scale: float
    source: str             # baseline / emotion / clone
    tone: str = ''          # 情绪覆盖时的语气说明
    emotion: str = '中性'
    detail: str = ''
    #: 克隆音色信息。非空时合成要走云端克隆音色，而不是预置音色库。
    clone_ref_wav: str = ''
    clone_ref_text: str = ''
    engine: str = 'vits'
    voice_name: str = ''
    #: 云端音色 ID；为空则退回 .env 的全局音色
    cloud_voice_id: str = ''

    @property
    def is_clone(self) -> bool:
        return self.engine == 'cosyvoice2' and bool(self.clone_ref_wav)

    def to_dict(self) -> dict:
        d = asdict(self)
        d['is_clone'] = self.is_clone
        return d


def character_to_noise_scale(character: float) -> float:
    """把"沉稳<->活泼"映射到模型的 noise_scale。

    noise_scale 越大，合成结果的随机/起伏越强，听感越活泼；
    越小则越平稳。取值区间参考 VITS 常见用法。
    """
    c = _clamp(character, CHARACTER_MIN, CHARACTER_MAX)
    return round(0.35 + c * 0.45, 3)   # 0.35 ~ 0.80


class VoiceController:
    """情绪驱动的语音参数控制器（每用户一个实例）。"""

    def __init__(self, profile: VoiceProfile | None = None):
        self.profile = (profile or VoiceProfile()).normalized()
        self.state = EmotionState()

    # ---------- 对外接口 ----------

    def update_profile(self, profile: VoiceProfile) -> None:
        """用户修改自定义设置。覆盖状态不因此重置，但下一句就用新基线。"""
        self.profile = profile.normalized()

    def observe(self, emotion: str, confidence: float) -> EmotionState:
        """每收到一条用户消息调用一次，更新情绪状态机。

        返回更新后的状态（便于前端/日志观察）。
        """
        self.state.history.append(emotion)
        if len(self.state.history) > 20:
            self.state.history = self.state.history[-20:]

        self.state.current = emotion
        self.state.confidence = confidence

        # 语气层：只要不是中性、且过语气阈值，就记下来给合成用
        if emotion not in NEUTRAL_LABELS and confidence >= EXPRESSION_THRESHOLD:
            self.state.expression = emotion
            self.state.expression_conf = confidence
        else:
            self.state.expression = ''
            self.state.expression_conf = 0.0

        # 是否属于需要干预的情绪
        actionable = emotion in EMOTION_OVERRIDES and emotion not in NEUTRAL_LABELS
        strong_enough = confidence >= CONFIDENCE_THRESHOLD

        if actionable and strong_enough:
            self.state.override_active = True
            self.state.calm_streak = 0
        else:
            # 中性或置信度不足：累计平复计数
            self.state.calm_streak += 1
            if self.state.override_active and self.state.calm_streak >= CALM_STREAK_TO_RELEASE:
                self.state.override_active = False
                self.state.current = '中性'

        return self.state

    def _clone_fields(self) -> dict:
        """克隆音色的附加字段。

        克隆音色不走预置音色库，而是把参考音频交给云端克隆音色合成。
        情绪联动对克隆音色只调语速与音高，音色本身不变 ——
        云端音色决定了音色，变调会破坏"像本人"这个前提。
        """
        p = self.profile
        return {
            'engine': p.engine,
            'clone_ref_wav': p.clone_ref_wav if p.is_clone else '',
            'clone_ref_text': p.clone_ref_text if p.is_clone else '',
            'voice_name': p.name,
            'cloud_voice_id': p.cloud_voice_id,
        }

    def resolve(self) -> ResolvedVoice:
        """算出本轮合成应使用的参数。"""
        p = self.profile.normalized()
        base_noise = character_to_noise_scale(p.character)
        extra = self._clone_fields()

        if not self.state.override_active:
            soft = EMOTION_OVERRIDES.get(self.state.expression)
            if soft:
                # 只按半档走：音高 ±半格、语速往该情绪的 50% 靠
                sp_pitch = p.pitch_semitones + soft['pitch'] * 0.5
                sp_speed = p.speed * (1 + (soft['speed'] - 1) * 0.5)
                return ResolvedVoice(
                    speaker_id=p.speaker_id,
                    pitch_semitones=round(_clamp(sp_pitch, PITCH_MIN, PITCH_MAX), 2),
                    speed=round(_clamp(sp_speed, SPEED_MIN, SPEED_MAX), 2),
                    noise_scale=base_noise,
                    source='tone',
                    tone=soft['tone'],
                    emotion=self.state.expression,
                    detail=(f"语气随「{self.state.expression}」轻微变化"
                            f"（置信度 {self.state.expression_conf:.2f}）"),
                    **extra,
                )
            return ResolvedVoice(
                speaker_id=p.speaker_id,
                pitch_semitones=round(p.pitch_semitones, 2),
                speed=round(p.speed, 2),
                noise_scale=base_noise,
                source='clone' if p.is_clone else 'baseline',
                tone='',
                emotion='中性',
                detail='使用克隆音色' if p.is_clone else '使用用户自定义设置',
                **extra,
            )

        ov = EMOTION_OVERRIDES.get(self.state.current)
        if not ov:
            self.state.override_active = False
            return self.resolve()

        pitch = _clamp(p.pitch_semitones + ov['pitch'], PITCH_MIN, PITCH_MAX)
        speed = _clamp(p.speed * ov['speed'], SPEED_MIN, SPEED_MAX)
        return ResolvedVoice(
            speaker_id=p.speaker_id,
            pitch_semitones=round(pitch, 2),
            speed=round(speed, 2),
            noise_scale=base_noise,
            source='clone' if p.is_clone else 'emotion',
            tone=ov['tone'],
            emotion=self.state.current,
            detail=f"检测到「{self.state.current}」（置信度 {self.state.confidence:.2f}），"
                   f"临时调整为「{ov['tone']}」；情绪平复后将自动回到你的自定义设置",
            **extra,
        )
