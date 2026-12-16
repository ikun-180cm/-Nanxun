"""语音合成服务：本地 sherpa-onnx VITS，支持音色 / 音高 / 语速 / 性格调节。

音高实现（对应设计文档中的方案）：
    重采样倍率 k = 1/r 使音高变为 r 倍（样本数放大 k 倍 -> 播放变慢 -> 音高降为 1/k）
    同时让 TTS 以 speed = k 合成，使时长先缩短为 1/k，重采样再放大 k 倍 -> 净时长不变
    由于 VITS 的 length_scale 与实际时长并非严格线性，再加一次实测校准（最多 3 轮）

性能：16kHz 模型单句约 1.4 秒；结果按 (文本, 参数) 哈希缓存，重复播放不再合成。
"""
from __future__ import annotations

import logging

import hashlib
import os
import re
import threading
import time
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path

from app.config import get_settings

settings = get_settings()

_tts = None
_lock = threading.Lock()

#: 音高调节限制在半音范围内，超出后重采样失真明显
PITCH_LIMIT = 6.0
#: 单次合成的最大字符数，超过则分句处理
MAX_CHUNK_CHARS = 60
#: 句间停顿（秒）
GAP_SECONDS = 0.18

# --------------------------------------------------------------------------
# 文本归一化
# --------------------------------------------------------------------------
# 该模型的发音词典不含阿拉伯数字与部分标点，未归一化时会静默丢弃（OOV），
# 导致「还有3天」被读成「还有天」。这里统一转成中文后再合成。
_DIGITS = '零一二三四五六七八九'
_DIGIT_TENS = '一二三四五六七八九'   # 十位用


def _num_to_chinese(n: int) -> str:
    """0-99 读作中文数量（十二、二十、三）；更长的按位读（二零二六，适合年份）。"""
    if n < 0:
        return '负' + _num_to_chinese(-n)
    if n < 10:
        return _DIGITS[n]
    if n < 20:
        return '十' + (_DIGITS[n % 10] if n % 10 else '')
    if n < 100:
        return _DIGIT_TENS[n // 10 - 1] + '十' + (_DIGITS[n % 10] if n % 10 else '')
    return ''.join(_DIGITS[int(c)] for c in str(n))


_NUM_RE = re.compile(r'\d+')

#: 词典不支持的标点 -> 替换为支持的等价标点
_PUNCT_MAP = {
    '（': '，', '）': '，', '(': '，', ')': '，',
    '「': '', '」': '', '“': '', '”': '', '"': '',
    '『': '', '』': '', '《': '', '》': '',
    '【': '', '】': '', '[': '', ']': '', '{': '', '}': '',
    '—': '，', '～': '，', '~': '，', '-': '，',
    '·': '', '•': '', '*': '', '#': '', '@': '', '&': '',
    '％': '，', '%': '，', '￥': '，', '$': '', '=': '，',
    '/': '，', '\\': '，', '|': '，', '_': '', '^': '',
    '<': '', '>': '', '+': '，', "'": '', '`': '',
}

#: 保留的标点（词典支持）
_KEEP_PUNCT = set('，。！？；：、,.!?;:…')


def normalize_text(text: str) -> str:
    """把文本规范成模型能正确发音的形式。"""
    t = text or ''
    # 全角数字 -> 半角
    t = t.translate({ord(c): ord(d) for c, d in zip('０１２３４５６７８９', '0123456789')})
    # 数字 -> 中文
    t = _NUM_RE.sub(lambda m: _num_to_chinese(int(m.group())), t)
    # 标点替换
    t = ''.join(_PUNCT_MAP.get(c, c) for c in t)
    # 去掉词典不支持的残留符号（保留中日韩文字、字母、空白与已确认标点）
    out = []
    for c in t:
        if c in _KEEP_PUNCT or c.isspace() or c.isalnum() or '\u4e00' <= c <= '\u9fff':
            out.append(c)
    return ''.join(out).strip()


@dataclass
class TTSParams:
    speaker_id: int = 42
    pitch_semitones: float = 0.0
    speed: float = 1.0
    character: float = 0.5

    @property
    def noise_scale(self) -> float:
        from app.services.voice import character_to_noise_scale

        return character_to_noise_scale(self.character)

    def cache_key(self, text: str) -> str:
        raw = f'{text}|{self.speaker_id}|{self.pitch_semitones:.3f}|{self.speed:.3f}|{self.character:.3f}'
        return hashlib.sha256(raw.encode()).hexdigest()[:24]


# --------------------------------------------------------------------------
# 模型加载
# --------------------------------------------------------------------------
def _find(name: str, root: str) -> str | None:
    for dp, _, fn in os.walk(root):
        if name in fn:
            return os.path.join(dp, name)
    return None


def _load():
    global _tts
    if _tts is not None:
        return _tts
    with _lock:
        if _tts is None:
            import sherpa_onnx

            root = settings.tts_model_dir
            if not Path(root).is_dir():
                raise FileNotFoundError(f'TTS 模型目录不存在：{root}')

            onnx = None
            for dp, _, fn in os.walk(root):
                for f in fn:
                    if f.endswith('.onnx') and 'int8' not in f:
                        onnx = os.path.join(dp, f)
                        break
                if onnx:
                    break
            tokens = _find('tokens.txt', root)
            lexicon = _find('lexicon.txt', root)
            dict_dir = os.path.join(root, 'dict')
            if not onnx or not tokens:
                raise FileNotFoundError(f'模型文件不完整：onnx={onnx} tokens={tokens}')

            cfg = sherpa_onnx.OfflineTtsConfig(
                model=sherpa_onnx.OfflineTtsModelConfig(
                    vits=sherpa_onnx.OfflineTtsVitsModelConfig(
                        model=onnx, tokens=tokens, lexicon=lexicon,
                        dict_dir=dict_dir if os.path.isdir(dict_dir) else None,
                    ),
                    num_threads=4, provider='cpu',
                )
            )
            _tts = sherpa_onnx.OfflineTts(cfg)
    return _tts


#: 时长噪声强度。VITS 的时长预测器带随机性，同一文本每次合成时长会波动；
#: 实测 0.2 时波动最小（约 0.7%），比默认值稳定得多，也让语速听感更一致。
DURATION_NOISE = 0.2


def _synth_once(text: str, speed: float, params: TTSParams):
    """单次合成。

    注意：sherpa-onnx 的位置参数形式不接受 noise_scale，必须用 GenerationConfig；
    且其 extra 字段要求 Mapping[str, str]，数值需转成字符串。
    """
    import numpy as np
    import sherpa_onnx

    tts = _load()
    cfg = sherpa_onnx.GenerationConfig()
    cfg.sid = params.speaker_id
    cfg.speed = max(0.1, speed)
    cfg.extra = {
        'noise_scale': f'{params.noise_scale:.4f}',
        'noise_scale_w': f'{DURATION_NOISE:.4f}',
    }

    audio = tts.generate(text, cfg)
    return np.asarray(audio.samples, dtype=np.float32), audio.sample_rate


def _resample(x, k: float):
    import numpy as np

    from scipy.signal import resample_poly

    f = Fraction(k).limit_denominator(500)
    return np.asarray(resample_poly(x, f.numerator, f.denominator), dtype=np.float32)


def _semitone_ratio(semitones: float) -> float:
    return 2.0 ** (semitones / 12.0)


#: 实测拟合：模型的实际时长倍率 ≈ speed^(-SPEED_EXPONENT)，仅 0.63 左右。
#: 即 speed 参数对时长的影响远弱于标称，直接使用会让"语速 0.8×"只能做到 1.1 倍时长。
#: 校正后按 1/SPEED_EXPONENT 次方放大，使用户设定的语速与实际听感一致。
#: 实测校正后 0.6~1.5 倍范围内误差均小于 5%。
SPEED_EXPONENT = 0.632
_SPEED_INV = 1.0 / SPEED_EXPONENT


def model_speed(user_speed: float) -> float:
    """把用户设定的语速换算成模型参数，使其真实时长倍率约为 1/user_speed。"""
    return max(0.05, float(user_speed)) ** _SPEED_INV


# --------------------------------------------------------------------------
# 分句
# --------------------------------------------------------------------------
_SENT_SPLIT = re.compile(r'(?<=[。！？!?；;\n])')


def split_sentences(text: str, max_chars: int = MAX_CHUNK_CHARS) -> list[str]:
    """先归一化，再按标点分句，并按长度上限二次切分。"""
    text = normalize_text(text)
    if not text:
        return []
    parts = [p.strip() for p in _SENT_SPLIT.split(text) if p.strip()]
    out: list[str] = []
    for p in parts:
        while len(p) > max_chars:
            # 优先在逗号处断开
            idx = max(p.rfind('，', 0, max_chars), p.rfind(',', 0, max_chars))
            if idx < max_chars // 2:
                idx = max_chars
            out.append(p[:idx].strip())
            p = p[idx:].strip()
        if p:
            out.append(p)
    return out


# --------------------------------------------------------------------------
# 合成
# --------------------------------------------------------------------------
def synthesize(text: str, params: TTSParams) -> tuple[bytes, dict]:
    """合成语音，返回 (WAV 字节, 元信息)。

    优先命中缓存；音高为 0 时只合成一次，否则做带校准的变调。
    """
    import numpy as np
    import soundfile as sf
    from io import BytesIO

    t0 = time.time()
    key = params.cache_key(normalize_text(text))
    cache_dir = Path(settings.tts_cache_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache_file = cache_dir / f'{key}.wav'

    meta = {
        'cached': False,
        'cache_key': key,
        'sentences': 0,
        'duration': 0.0,
        'sample_rate': 0,
        'elapsed': 0.0,
        'pitch_applied': False,
    }

    if cache_file.exists() and cache_file.stat().st_size > 1000:
        data = cache_file.read_bytes()
        meta.update(cached=True, elapsed=round(time.time() - t0, 3))
        try:
            info = sf.info(BytesIO(data))
            meta['duration'] = round(info.duration, 3)
            meta['sample_rate'] = info.samplerate
        except Exception as exc:
            logging.getLogger(__name__).debug('忽略异常：exc', exc)
        return data, meta

    sentences = split_sentences(text)
    if not sentences:
        return b'', meta
    meta['sentences'] = len(sentences)

    pitch = max(-PITCH_LIMIT, min(PITCH_LIMIT, float(params.pitch_semitones)))
    ratio = _semitone_ratio(pitch)
    sr = 16000
    segments: list[np.ndarray] = []

    for sent in sentences:
        if abs(pitch) < 0.01:
            samples, sr = _synth_once(sent, model_speed(params.speed), params)
        else:
            samples, sr = _synth_shifted(sent, ratio, params)
        segments.append(samples)
        if len(sentences) > 1:
            segments.append(np.zeros(int(sr * GAP_SECONDS), dtype=np.float32))

    if segments and len(sentences) > 1:
        segments.pop()  # 去掉末尾停顿

    audio = np.concatenate(segments) if segments else np.zeros(1, dtype=np.float32)
    # 防削波
    peak = float(np.max(np.abs(audio))) if audio.size else 0.0
    if peak > 0.99:
        audio = audio * (0.99 / peak)

    buf = BytesIO()
    sf.write(buf, audio, sr, format='WAV', subtype='PCM_16')
    data = buf.getvalue()

    try:
        cache_file.write_bytes(data)
    except Exception as exc:
        logging.getLogger(__name__).debug('忽略异常：exc', exc)
    meta.update(duration=round(len(audio) / sr, 3), sample_rate=sr,
                pitch_applied=abs(pitch) >= 0.01, elapsed=round(time.time() - t0, 3))
    return data, meta


def _synth_shifted(text: str, ratio: float, params: TTSParams, max_iter: int = 7):
    """变调 + 语速补偿 + 实测校准，使音高变为 ratio 倍且时长不变。

    校准策略：阻尼迭代 + 保留历史最优。

    为什么不能直接用"时长 ∝ 1/语速"整步修正：该关系只是全局近似，
    局部灵敏度实测约 1.19（大于 1），整步修正会过冲并来回振荡、
    越调越差。因此：
      - 每轮只按偏差的 0.6 次方调整（阻尼，把回路增益压到 1 以下）
      - 同时记录偏差最小的一轮结果，即使振荡也返回最优解
    """
    k = 1.0 / ratio                      # 重采样倍率：样本数放大 k 倍 -> 音高降为 1/k
    base_samples, sr = _synth_once(text, model_speed(params.speed), params)
    target_dur = len(base_samples) / sr   # 目标时长 = 用户设定语速下的原始时长
    if target_dur <= 0:
        return _resample(base_samples, k), sr

    u_eff = params.speed
    best_dev = float('inf')
    best_out = _resample(base_samples, k)

    for _ in range(max_iter):
        src, sr = _synth_once(text, model_speed(u_eff * k), params)
        out = _resample(src, k)
        dur = len(out) / sr
        dev = abs(dur - target_dur) / target_dur
        if dev < best_dev:
            best_dev, best_out = dev, out
        if dev < 0.03:
            break
        u_eff *= (dur / target_dur) ** 0.6
    return best_out, sr


def synthesize_wav(text: str, params: TTSParams) -> bytes:
    return synthesize(text, params)[0]


def clear_cache() -> int:
    d = Path(settings.tts_cache_dir)
    if not d.is_dir():
        return 0
    n = 0
    for f in d.glob('*.wav'):
        try:
            f.unlink()
            n += 1
        except Exception as exc:
            logging.getLogger(__name__).debug('忽略异常：exc', exc)
    return n


def stats() -> dict:
    d = Path(settings.tts_cache_dir)
    files = list(d.glob('*.wav')) if d.is_dir() else []
    size = sum(f.stat().st_size for f in files)
    tts = _tts
    return {
        'model_dir': settings.tts_model_dir,
        'loaded': tts is not None,
        'sample_rate': tts.sample_rate if tts else 0,
        'num_speakers': tts.num_speakers if tts else 0,
        'cache_files': len(files),
        'cache_size_mb': round(size / 1024 / 1024, 2),
    }
