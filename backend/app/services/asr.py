"""语音识别（SenseVoice）。

选 SenseVoice 而不是纯 ASR 模型的原因：它同时输出**语音情绪**与**声音事件**，
对情感陪伴系统是额外的一层输入 —— 用户嘴上说"没事"，但声音是低落的，
系统能听出来。这比只看文字多一个维度。

另外它也是声音克隆的前置步骤：云端克隆要求参考音频配准确的转写文本。
"""
from __future__ import annotations

import threading
import wave
from dataclasses import dataclass
from pathlib import Path

import numpy as np

SAMPLE_RATE = 16000
MODEL_DIR = (Path(__file__).resolve().parents[2] / 'models'
             / 'sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17')

#: SenseVoice 输出的情绪标签 -> 中文
EMOTION_MAP = {
    'HAPPY': '开心', 'SAD': '难过', 'ANGRY': '生气', 'NEUTRAL': '中性',
    'FEARFUL': '恐惧', 'DISGUSTED': '厌恶', 'SURPRISED': '惊讶',
    'EMO_UNKNOWN': '未识别', '': '未识别',
}

_recognizer = None
_lock = threading.Lock()


@dataclass
class AsrResult:
    text: str = ''
    emotion: str = '未识别'
    event: str = ''
    language: str = ''
    duration: float = 0.0
    raw_emotion: str = ''

    def to_dict(self) -> dict:
        return {
            'text': self.text,
            'emotion': self.emotion,
            'raw_emotion': self.raw_emotion,
            'event': self.event,
            'language': self.language,
            'duration': round(self.duration, 2),
        }


def available() -> bool:
    return _model_path() is not None and (MODEL_DIR / 'tokens.txt').is_file()


def _model_path() -> Path | None:
    """优先用 int8 量化版：体积只有 1/4，CPU 上快得多，精度损失很小。"""
    for name in ('model.int8.onnx', 'model.onnx'):
        p = MODEL_DIR / name
        if p.is_file():
            return p
    return None


def _get_recognizer():
    global _recognizer
    with _lock:
        if _recognizer is None:
            import sherpa_onnx

            model_path = _model_path()
            if model_path is None or not (MODEL_DIR / 'tokens.txt').is_file():
                raise RuntimeError(f'SenseVoice 模型缺失：{MODEL_DIR}')
            _recognizer = sherpa_onnx.OfflineRecognizer.from_sense_voice(
                model=str(model_path),
                tokens=str(MODEL_DIR / 'tokens.txt'),
                num_threads=4,
                use_itn=True,
                language='zh',
                debug=False,
                provider='cpu',
            )
        return _recognizer


#: 判定「没说话」的能量阈值。
#: SenseVoice 在纯静音上会**幻觉出内容**（实测 2 秒静音识别出「我。」），
#: 所以送进模型前先做一次能量检查，避免给用户返回凭空编的字。
SILENCE_RMS = 0.004
#: 低于此时长直接判为没说话
MIN_SPEECH_SECONDS = 0.25


def is_silent(x: np.ndarray, sr: int = SAMPLE_RATE) -> bool:
    """音频是否基本是静音（没有有效语音）。"""
    a = np.asarray(x, dtype=np.float32).reshape(-1)
    if len(a) < int(sr * MIN_SPEECH_SECONDS):
        return True
    win = max(1, int(sr * 0.05))          # 按 50ms 分帧
    frames = [a[i:i + win] for i in range(0, len(a) - win, win)]
    if not frames:
        return True
    rms = np.array([float(np.sqrt((f ** 2).mean())) for f in frames])
    voiced = float((rms > SILENCE_RMS).mean())
    return voiced < 0.15                  # 有声帧不足 15% 视为没说话


def _trim_silence(x: np.ndarray, sr: int = SAMPLE_RATE, pad: float = 0.45) -> np.ndarray:
    """把首尾的静音切掉，只留下真正有人声的那一段。

    为什么要这一步：通话页从「她说完」就开始录，用户可能隔好几秒才开口，
    于是一句话被包在很长的（对她而言是）静音里。`is_silent()` 判的是
    「有声帧占比」，长静音会把占比压到 15% 以下 —— 明明说了话却被判成没说话，
    前端就收到「没听清，再说一次？」。语音条那条链路没有这种长静音，所以只有通话出问题。
    """
    a = np.asarray(x, dtype=np.float32).reshape(-1)
    win = max(1, int(sr * 0.05))
    n = len(a) // win
    if n < 4:
        return a
    frames = a[:n * win].reshape(n, win)
    rms = np.sqrt((frames ** 2).mean(axis=1))
    peak = float(rms.max()) if len(rms) else 0.0
    if peak <= 0:
        return a
    # 阈值跟着这段自己的峰值走：高声说话和轻声说话都能框住，但不会把底噪当人声
    thr = max(SILENCE_RMS * 0.75, peak * 0.03)
    active = rms > thr
    if not active.any():
        return a
    # 取「最长的一段连续人声」，允许中间断 0.7 秒（换气、词间停顿），
    # 而不是从第一个有声帧到最后一个 —— 录音开头常有一声「咔」，
    # 那样会把中间几秒的静音全留下来，反而又被判成没说话。
    gap = 14                      # 14 帧 = 0.7 秒
    runs = []
    i = 0
    n_f = len(active)
    while i < n_f:
        if not active[i]:
            i += 1
            continue
        start = i
        last = i
        j = i + 1
        while j < n_f:
            if active[j]:
                last = j
            elif j - last > gap:
                break
            j += 1
        runs.append((start, last, int(active[start:last + 1].sum())))
        i = last + 1
    if not runs:
        return a
    # 只丢掉「孤零零的短促响声」（碰桌子、按键盘），其余从第一段有效人声保留到最后一段：
    # 一句话中间的停顿和句首重复词（「拜拜，挂了挂了，拜拜」）都不会被切掉。
    keep = [t for t in runs if t[2] >= 8] or runs
    s0 = keep[0][0]
    e0 = keep[-1][1]
    s = max(0, s0 - int(pad * 20))
    e = min(n, e0 + 1 + int(pad * 20))
    return a[s * win:e * win]


def transcribe(samples: np.ndarray, sample_rate: int = SAMPLE_RATE) -> AsrResult:
    """一段音频 -> 识别结果（文本 + 情绪 + 事件）。"""
    x = np.asarray(samples, dtype=np.float32).reshape(-1)
    if sample_rate != SAMPLE_RATE:
        idx = np.linspace(0, len(x) - 1, int(len(x) * SAMPLE_RATE / sample_rate))
        x = np.interp(idx, np.arange(len(x)), x).astype(np.float32)
    if len(x) == 0:
        return AsrResult()
    # 先切掉首尾静音，再做静音判断/归一化/解码（通话里一句话常被很长的静音包着）
    x = _trim_silence(x)
    # 静音直接返回空：模型会在纯静音上编造内容（实测识别出「我。」）
    if is_silent(x):
        return AsrResult(duration=len(x) / SAMPLE_RATE)
    x = _normalize(x)

    r = _decode(x)
    # 一次没识别出来时再试一次：把音量再拉高一点。
    # 现场反馈「说完一句很容易提示没听清楚」，多半是音量偏小导致整句漏掉，
    # 单纯重录一遍对用户太折腾，这里先自动补一次。
    if not ((getattr(r, 'text', '') or '').strip()):
        x2 = _normalize(x, target_peak=0.98)
        if x2 is not x:
            r2 = _decode(x2)
            if ((getattr(r2, 'text', '') or '').strip()):
                r = r2

    # SenseVoice 的情绪/事件/语言字段带 <|...|> 包裹，要先剥掉
    raw_emo = _strip_tag(getattr(r, 'emotion', '')).upper()
    return AsrResult(
        text=apply_fixups((getattr(r, 'text', '') or '').strip()),
        emotion=EMOTION_MAP.get(raw_emo, raw_emo or '未识别'),
        raw_emotion=raw_emo,
        event=_strip_tag(getattr(r, 'event', '')),
        language=_strip_tag(getattr(r, 'lang', '')),
        duration=len(x) / SAMPLE_RATE,
    )


def _decode(x: np.ndarray):
    """跑一次 SenseVoice，返回它的原始结果对象。"""
    rec = _get_recognizer()
    stream = rec.create_stream()
    stream.accept_waveform(SAMPLE_RATE, x)
    rec.decode_stream(stream)
    return stream.result


def _normalize(x: np.ndarray, target_peak: float = 0.85) -> np.ndarray:
    """把录音拉到统一音量再送模型。

    实测：同一句话在 0.02 峰值时会被识别成完全不相干的同音字，
    拉到 0.85 之后就对了。只放大、不压缩，避免把小噪声也放大成底噪。
    """
    peak = float(np.abs(x).max()) if len(x) else 0.0
    if peak <= 1e-4 or peak >= target_peak:
        return x
    gain = min(target_peak / peak, 40.0)      # 最多放大 40 倍（约 +32dB）
    return np.clip(x * gain, -1.0, 1.0).astype(np.float32)


#: 词典纠错的默认文件（相对工程根）；用户可以自己往里加词
FIXUP_PATH = Path(__file__).resolve().parents[2] / 'config' / 'asr_fixups.json'


def _load_fixups() -> list[tuple[str, str]]:
    """读 config/asr_fixups.json：{"错写": "正确写法"}，按错写长度倒序匹配。

    SenseVoice 是通用模型，商品名、品牌名、网络口语这些它没见过，
    经常给出同音字（比如把「瑞幸」听成「瑞星」）。这里做一层兜底替换，
    既不依赖模型，也不影响正常句子。
    """
    try:
        import json as _json
        raw = _json.loads(FIXUP_PATH.read_text('utf-8'))
    except Exception:                          # noqa: BLE001
        return []
    pairs = []
    if isinstance(raw, dict):
        for bad, good in raw.items():
            # 下划线开头的是分组说明（_说明 / _分组_品牌与商品 …），不参与替换
            if not isinstance(bad, str) or bad.startswith('_'):
                continue
            if isinstance(good, str) and bad and good and bad != good:
                pairs.append((bad, good))
    pairs.sort(key=lambda kv: len(kv[0]), reverse=True)
    return pairs


_fixups_cache: list[tuple[str, str]] | None = None


def apply_fixups(text: str) -> str:
    """按 config/asr_fixups.json 做同音字纠错（长的先匹配）。"""
    global _fixups_cache
    if not text:
        return text
    if _fixups_cache is None:
        _fixups_cache = _load_fixups()
    out = text
    for bad, good in _fixups_cache:
        if bad in out:
            out = out.replace(bad, good)
    return out


def _strip_tag(v: str | None) -> str:
    """去掉 SenseVoice 输出的 <|XXX|> 包裹。"""
    s = (v or '').strip()
    if s.startswith('<|') and s.endswith('|>'):
        s = s[2:-2]
    return s.strip()


def transcribe_wav(path: str | Path) -> AsrResult:
    with wave.open(str(path), 'rb') as w:
        raw = w.readframes(w.getnframes())
        ch, sr = w.getnchannels(), w.getframerate()
    x = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    if ch > 1:
        x = x.reshape(-1, ch).mean(axis=1)
    return transcribe(x, sr)


def transcribe_segments(segments, min_seconds: float = 0.3) -> list[dict]:
    """批量识别若干语音段，返回每段的文本与情绪。"""
    out = []
    for i, seg in enumerate(segments):
        if getattr(seg, 'dur', 0) < min_seconds:
            continue
        r = transcribe(seg.samples)
        if r.text:
            out.append({
                'index': i,
                'start': round(getattr(seg, 'start', 0.0), 2),
                'dur': round(getattr(seg, 'dur', 0.0), 2),
                **r.to_dict(),
            })
    return out


def pick_reference(segments, results: list[dict],
                   want_seconds: float = 7.0) -> dict | None:
    """从识别结果里挑一段最适合做克隆参考的音频。

    挑选标准：文本够长（信息量足，克隆更稳）、时长在合理区间、
    情绪中性（带强烈情绪的音色会污染克隆）。

    注意不要为了"短"而牺牲完整性：参考音频被截断会让文本对不上，
    对音质的伤害比"参考稍长"大得多。
    """
    if not results:
        return None
    best, best_score = None, -1e9
    for r in results:
        dur = r['dur']
        if dur < 2.0 or dur > 20.0:
            continue
        n_char = len(r['text'])
        if n_char < 6:
            continue
        score = 0.0
        # 时长：偏向接近理想值，但超过 6 秒不再加分 —— 完整性优先
        if dur <= want_seconds:
            score -= abs(dur - want_seconds) * 0.25
        else:
            score -= (dur - want_seconds) * 0.06
        score += min(n_char, 60) * 0.10          # 文本信息量
        if r['emotion'] in ('中性', '未识别'):
            score += 1.2                          # 中性情绪优先
        elif r['emotion'] == '开心':
            score += 0.3
        if r.get('event'):
            score -= 0.5                          # 有笑声/掌声等事件的不理想
        if score > best_score:
            best, best_score = r, score
    return best
