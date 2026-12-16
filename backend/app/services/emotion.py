"""情绪识别服务：7 类中文情绪分类，本地推理，单例懒加载。

标签顺序取自模型 config.id2label：
    0=恐惧 1=愤怒 2=厌恶 3=喜好 4=悲伤 5=高兴 6=惊讶
"""
from __future__ import annotations

import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path

from app.config import get_settings

settings = get_settings()

#: 七类情绪（顺序即模型输出下标）
EMOTION_LABELS = ['恐惧', '愤怒', '厌恶', '喜好', '悲伤', '高兴', '惊讶']

#: 负面情绪：用于情绪看板统计与语音联动判断
NEGATIVE = {'恐惧', '愤怒', '厌恶', '悲伤'}
POSITIVE = {'喜好', '高兴'}

#: 模型单独判定所需的置信度门槛。
#: 实测发现该模型对中性文本也会强行贴一个情绪标签（它没有"中性"类），
#: 且真实情绪（如「累死了」0.487）的置信度可能低于中性客套话（如「好的」0.589），
#: 因此不能只靠阈值，需与关键词通道联合判定。
MODEL_TRIGGER_CONFIDENCE = 0.70

#: 明确的正面用语。实测模型会把「谢谢你，我好多了」判为悲伤，故加此兜底：
#: 文本含正面用语且模型给出负面标签时，降级为中性。
POSITIVE_MARKERS = (
    '谢谢', '感谢', '好多了', '好很多', '好一些', '开心', '高兴', '太好了',
    '喜欢', '舒服', '轻松', '放心', '有道理', '明白了',
    # 温情回忆：模型把「你还记得我表白吗 / 怀念」整类句式判成 0.85~0.95 悲伤，
    # 但那是怀念不是悲伤，会让语音用悲伤音色回「2024年1月1号」，听感很怪。
    # 命中后走通道二降级为正面。注意 STRONG_NEGATIVE_MARKERS 的 hit_neg 判定在前，
    # 「想你想得难受」「想死」这类仍按负面处理，不会被这里的「想念/想你」误伤。
    '怀念', '想念', '想你', '表白', '想你了', '怪想', '好想你',
)

#: 强情绪信号词。命中即视为有情绪，不论模型输出如何。
STRONG_NEGATIVE_MARKERS = (
    '不想活', '想死', '自杀', '崩溃', '绝望', '撑不住', '受不了', '活不下',
    '压力好大', '压力很大', '失恋', '分手', '吵架', '被骂',
    '失眠', '睡不着', '做噩梦',
    '难受', '痛苦', '委屈', '压抑', '郁闷', '难过', '伤心', '孤单', '孤独',
    '焦虑', '害怕', '恐惧', '紧张', '担心',
    '烦死', '好烦', '很烦', '讨厌', '生气', '气死',
    '累死', '好累', '很累', '没意思',
)

_tokenizer = None
_model = None
_lock = threading.Lock()

#: 加载失败后的冷却时间。情绪标签只是回复的修饰，读失败不该拖垮聊天，
#: 但也不该每一轮都重试一次 20 秒的加载。
RETRY_COOLDOWN_SEC = 300.0
_failed_at = 0.0


def _reset(reason: str) -> None:
    """把半吊子的模型丢掉，等冷却后重试。"""
    global _tokenizer, _model, _failed_at
    _tokenizer = None
    _model = None
    _failed_at = time.time()
    _ready.clear()
    print(f'[emotion] 重置模型：{reason}')
# 模型加载完成的信号：warmup 在后台读模型，第一句话不用陪着等 20 秒
_ready = threading.Event()


@dataclass
class EmotionResult:
    emotion: str
    confidence: float
    is_negative: bool
    is_positive: bool
    scores: dict[str, float]
    raw_emotion: str = ''          # 模型原始判定（未过规则层）
    adjusted: bool = False         # 是否被规则层修正过
    note: str = ''                 # 修正说明

    def to_dict(self) -> dict:
        return asdict(self)


def _load() -> None:
    global _tokenizer, _model
    if _model is not None and _tokenizer is not None:
        return
    with _lock:
        if _model is None or _tokenizer is None:
            from transformers import AutoModelForSequenceClassification, AutoTokenizer

            path = settings.emotion_model_dir
            if not Path(path).is_dir():
                raise FileNotFoundError(f'情绪模型目录不存在：{path}')
            _tokenizer = AutoTokenizer.from_pretrained(path)
            # low_cpu_mem_usage=False：默认的 meta-device 装载在本机的
            # transformers 4.56 + accelerate 组合下会留下 meta 权重，
            # 加载看起来成功、第一次 forward 才炸（Tensor on device cpu
            # is not on the expected device meta）。
            _model = AutoModelForSequenceClassification.from_pretrained(
                path, low_cpu_mem_usage=False,
            )
            # 服务进程里（warmup 线程与首个请求并发加载时）transformers 4.56 +
            # accelerate 1.10 仍可能留下 meta 权重，且不止第一个参数——
            # 原来只查 first.is_meta 会漏。这里遍历全部参数、强制 CPU 落地，
            # 任何 meta 张量就地 materialize；彻底消灭后再放行。
            _meta_left = [n for n, p in _model.named_parameters() if p.is_meta]
            if _meta_left:
                print(f'[emotion] 发现 {len(_meta_left)} 个 meta 参数，强制重载到 CPU：{_meta_left[:3]}')
                # to_empty 会把 meta 参数在指定 device 上重新分配（值需随后载入）；
                # 但权重文件已在磁盘，直接重新 from_pretrained 到 CPU 更稳。
                del _model
                _model = AutoModelForSequenceClassification.from_pretrained(
                    path, low_cpu_mem_usage=False, device_map={'': 'cpu'},
                )
                _meta_left = [n for n, p in _model.named_parameters() if p.is_meta]
                if _meta_left:
                    raise RuntimeError(f'情绪模型仍有 meta 张量：{_meta_left[:3]}')
            _model.eval()
            _ready.set()


_load_thread: threading.Thread | None = None


def is_ready() -> bool:
    return _model is not None and _tokenizer is not None


def ensure_loading() -> None:
    """起一个后台线程把模型读进内存；已经在读/读完就什么都不做。"""
    global _load_thread
    if is_ready():
        return
    if _failed_at and (time.time() - _failed_at) < RETRY_COOLDOWN_SEC:
        return
    if _load_thread is not None and _load_thread.is_alive():
        return
    _load_thread = threading.Thread(target=_load_safe, daemon=True,
                                    name='emotion-load')
    _load_thread.start()


def _load_safe() -> None:
    try:
        _load()
    except Exception as exc:  # noqa: BLE001
        try:
            _reset(f'{type(exc).__name__}: {exc}')
        except Exception:  # noqa: BLE001
            print(f'[emotion] 模型加载失败：{exc}')


def analyze_fast(text: str, wait_ms: int = 900) -> EmotionResult:
    """回复链路上用这个：模型没就绪时最多等 wait_ms，等不到先按中性返回。

    冷启动时情绪模型要读 20 秒；让用户陪着等没有意义——情绪标签只是回复
    的一个修饰，晚一轮生效不会有人发现，但「第一句话卡 17 秒」会被发现。
    """
    if is_ready():
        return analyze(text)
    ensure_loading()
    if _ready.wait(max(0, wait_ms) / 1000.0):
        return analyze(text)
    return EmotionResult('中性', 0.0, False, False, {},
                         note='情绪模型加载中，本轮先按中性处理')


def analyze(text: str) -> EmotionResult:
    """识别单条文本的情绪。

    流程：模型推理 -> 置信度门槛 -> 关键词规则校正 -> 返回。
    模型原始判定保留在 raw_emotion 字段，便于评估规则层的影响。
    """
    import torch

    text = (text or '').strip()
    if not text:
        return EmotionResult('中性', 0.0, False, False, {})

    try:
        _load()
    except Exception as exc:  # noqa: BLE001
        _reset(f'加载失败 {type(exc).__name__}: {exc}')
        return EmotionResult('中性', 0.0, False, False, {},
                             note='情绪模型不可用，本轮按中性处理')
    assert _tokenizer is not None and _model is not None

    try:
        inputs = _tokenizer(text, return_tensors='pt', truncation=True, max_length=128)
        with torch.no_grad():
            logits = _model(**inputs).logits[0]
    except Exception as exc:  # noqa: BLE001
        # 情绪标签只是回复的修饰：模型坏了也必须是「本轮按中性」，不能让聊天 500。
        _reset(f'推理失败 {type(exc).__name__}: {exc}')
        return EmotionResult('中性', 0.0, False, False, {},
                             note='情绪模型不可用，本轮按中性处理')

    if getattr(_model.config, 'problem_type', '') == 'multi_label_classification':
        probs = torch.sigmoid(logits)
    else:
        probs = torch.softmax(logits, dim=-1)

    idx = int(torch.argmax(probs).item())
    confidence = float(probs[idx].item())
    raw_label = EMOTION_LABELS[idx] if idx < len(EMOTION_LABELS) else '中性'
    scores = {EMOTION_LABELS[i]: round(float(probs[i]), 4) for i in range(len(EMOTION_LABELS))}

    label = raw_label
    adjusted = False
    note = ''

    hit_pos = [w for w in POSITIVE_MARKERS if w in text]
    hit_neg = [w for w in STRONG_NEGATIVE_MARKERS if w in text]

    if hit_neg and hit_pos:
        # 正负信号混合（如「谢谢你，但我还是很累」）：模型够自信就听模型，否则倾向负面
        if confidence >= MODEL_TRIGGER_CONFIDENCE:
            label = raw_label
            note = '正负信号混合，采用模型判定'
        else:
            label = raw_label if raw_label in NEGATIVE else '悲伤'
            confidence = max(confidence, MODEL_TRIGGER_CONFIDENCE)
            note = '正负信号混合，倾向负面处理'
        adjusted = True
    elif hit_neg:
        # 通道一：强情绪词命中 —— 不论模型输出，直接判定为需要关怀
        label = raw_label if raw_label in NEGATIVE else '悲伤'
        if confidence < MODEL_TRIGGER_CONFIDENCE:
            confidence = MODEL_TRIGGER_CONFIDENCE
        adjusted = True
        note = f'命中强情绪词（{"、".join(hit_neg[:3])}）'
    elif hit_pos:
        # 通道二：正面用语命中 —— 无需依赖模型置信度
        label = raw_label if raw_label in POSITIVE else '喜好'
        if confidence < MODEL_TRIGGER_CONFIDENCE:
            confidence = MODEL_TRIGGER_CONFIDENCE
        adjusted = True
        note = f'命中正面用语（{"、".join(hit_pos[:3])}）'
    elif confidence >= MODEL_TRIGGER_CONFIDENCE:
        # 通道三：模型高置信判定
        pass
    else:
        # 三通道皆不成立 —— 视为中性，不触发语音联动
        label = '中性'
        adjusted = raw_label != '中性'
        if adjusted:
            note = f'模型判定「{raw_label}」但置信度仅 {confidence:.2f}（<{MODEL_TRIGGER_CONFIDENCE}），视为中性'

    return EmotionResult(
        emotion=label,
        confidence=round(confidence, 4),
        is_negative=label in NEGATIVE,
        is_positive=label in POSITIVE,
        scores=scores,
        raw_emotion=raw_label,
        adjusted=adjusted,
        note=note,
    )


def analyze_batch(texts: list[str]) -> list[EmotionResult]:
    return [analyze(t) for t in texts]


def stats() -> dict:
    """供健康检查使用。"""
    return {
        'model_dir': settings.emotion_model_dir,
        'labels': EMOTION_LABELS,
        'loaded': _model is not None,
    }
