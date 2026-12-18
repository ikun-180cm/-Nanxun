"""声音克隆流水线：录屏 → 音轨 → 语音段 → 识别 → 选参考 → 克隆。

对应《系统功能补丁 · 智能体声音补丁》：
    前置准备：从目标对象的语音录屏里保留音频
    处理流程：分析声音细节 → 调整智能体的声音 → 与目标原声差异不再明显

技术路线（云端零样本克隆）：
    给一段 3-10 秒的参考音频 + 它的准确转写，云端克隆出音色，再用该音色说任意新内容。
    参考音频的转写必须准确，否则克隆质量明显劣化 —— 所以 ASR 是这条链路的必经步骤。
"""
from __future__ import annotations

import io
import copy
import re
import threading
import time
import wave
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from app.config import get_settings

def ref_to_relative(path: str | Path) -> str:
    """把参考音频路径转成相对 uploads 的正斜杠路径（开源分发不含本机盘符）。

    已在 uploads 内的取相对部分；其它位置（老的绝对路径）保留 basename 兜底，
    再配合一次数据迁移把存量行改写到 uploads/u<uid>/voice_refs/ 下。
    """
    if not path:
        return ''
    p = Path(str(path))
    try:
        rel = p.resolve().relative_to(Path(get_settings().upload_dir).resolve())
        return rel.as_posix()
    except (ValueError, OSError):
        return p.name


def ref_to_abs(path: str) -> Path:
    """把库里的参考音频路径解析成实际文件：相对路径按 uploads 锚定，绝对路径原样兼容。"""
    if not path:
        return Path()
    p = Path(path)
    if p.is_absolute():
        return p
    return Path(get_settings().upload_dir) / p


# 一次克隆最多分析多少段（超出只处理前 N 段，避免长录屏把任务拖死）
MAX_SEGMENTS = 120

# 挑参考段时优先的时长（现在默认整段使用，只在极端长时才切，见 vp.REF_MAX_SECONDS）
REF_WANT_SECONDS = 7.0


# 自定义 TTS 的短路时间戳：出错后一段时间内直接用后面的兜底，
# 免得每句话都先等它超时。
_CUSTOM_DOWN_UNTIL = 0.0
from app.services import asr as asr_svc
from app.services import tts_cloud


def _dashscope_safe(resolved):
    """百炼不认硅基流动的 `speech:xxx` 音色名；带着它会静默退回默认音色。

    降级到百炼时把这种音色名摘掉，让它按自己的音色库走（而不是假装有人物的声音）。
    """
    vid = str(getattr(resolved, 'cloud_voice_id', '') or '')
    if not vid.startswith('speech:'):
        return resolved
    safe = copy.copy(resolved)
    safe.cloud_voice_id = ''
    safe.engine = 'vits'
    return safe
from app.services import voice_profile as vp

# ---- 实际引擎状态：给「声息 → 语音合成」卡片实时显示 ----
_ENGINE_STATE = {
    'engine': '', 'provider': '', 'voice': '', 'fallback': '', 'segments': 0, 'at': 0.0,
}


def _mark_engine(*, engine: str, provider: str, voice: str = '',
                 fallback: str = '', segments: int = 0) -> None:
    _ENGINE_STATE.update({
        'engine': engine, 'provider': provider, 'voice': voice,
        'fallback': fallback, 'segments': segments, 'at': time.time(),
    })


def custom_down_seconds() -> float:
    return max(0.0, round(_CUSTOM_DOWN_UNTIL - time.time(), 1))


def engine_state() -> dict:
    d = dict(_ENGINE_STATE)
    d['custom_down_seconds'] = custom_down_seconds()
    d['custom_ready'] = custom_down_seconds() <= 0
    return d


#: 旧系统就是分句合成、句间留白；整段一口气念，长句会显得又平又赶。
_SENT_SPLIT = re.compile(r'(?<=[。！？!?；;])')
_GAP_MS = 100
#: 分句合成结果缓存：(音色, 文本, 语速) → (wav, meta)。短句在对话里会反复出现，缓存后不再等云端。
_SEG_CACHE: dict = {}


def _split_for_tts(text: str, max_len: int = 48) -> list[str]:
    parts = [p.strip() for p in _SENT_SPLIT.split(text or '') if p.strip()]
    out: list[str] = []
    for p in parts:
        if len(p) <= max_len:
            out.append(p)
            continue
        buf = ''
        for seg in re.split(r'(?<=[，,])', p):
            if len(buf) + len(seg) > max_len and buf:
                out.append(buf)
                buf = seg
            else:
                buf += seg
        if buf:
            out.append(buf)
    return out or ([text] if text else [])


def _wav_seconds(data: bytes) -> float:
    try:
        with wave.open(io.BytesIO(data), 'rb') as w:
            return round(w.getnframes() / float(w.getframerate() or 1), 2)
    except Exception:  # noqa: BLE001
        return 0.0


def _trim_tail(data: bytes, keep_ms: int = 60, thr: float = 0.012) -> bytes:
    """剪掉句尾的静音，只留 keep_ms。分句合成时每句都带一截尾静音，拼起来就变成大停顿。"""
    try:
        with wave.open(io.BytesIO(data), 'rb') as w:
            ch, sw, sr = w.getnchannels(), w.getsampwidth(), w.getframerate()
            frames = w.readframes(w.getnframes())
    except Exception:  # noqa: BLE001
        return data
    if ch != 1 or sw != 2 or not frames:
        return data
    from array import array
    pcm = array('h')
    pcm.frombytes(frames[:len(frames) - (len(frames) % 2)])
    step = max(1, int(sr * 0.01))
    last = 0
    for i in range(0, len(pcm), step):
        chunk = pcm[i:i + step]
        rms = (sum(float(x) * x for x in chunk) / len(chunk)) ** 0.5 / 32768.0 if chunk else 0.0
        if rms > thr:
            last = min(len(pcm), i + step)
    keep = last + int(sr * keep_ms / 1000.0)
    keep = max(step, min(keep, len(pcm)))
    if keep >= len(pcm):
        return data
    buf = io.BytesIO()
    with wave.open(buf, 'wb') as w:
        w.setnchannels(ch)
        w.setsampwidth(sw)
        w.setframerate(sr)
        w.writeframes(pcm[:keep].tobytes())
    return buf.getvalue()


def _concat_wavs(chunks: list[bytes], gap_ms: int = _GAP_MS) -> bytes:
    """把多段 wav 接起来，中间插 gap_ms 的静音。"""
    params = None
    frames: list[bytes] = []
    for d in chunks:
        with wave.open(io.BytesIO(d), 'rb') as w:
            if params is None:
                params = (w.getnchannels(), w.getsampwidth(), w.getframerate())
            frames.append(w.readframes(w.getnframes()))
    if not params or not frames:
        return b''
    ch, sw, sr = params
    gap = b'\x00' * max(1, int(sr * gap_ms / 1000.0)) * ch * sw
    buf = io.BytesIO()
    with wave.open(buf, 'wb') as w:
        w.setnchannels(ch)
        w.setsampwidth(sw)
        w.setframerate(sr)
        w.writeframes(gap.join(frames))
    return buf.getvalue()

SAMPLE_RATE = vp.SAMPLE_RATE



# --------------------------------------------------------------------------
# 参考音频落盘
# --------------------------------------------------------------------------
def write_wav(path: str | Path, samples: np.ndarray, sample_rate: int) -> Path:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    x = np.clip(np.asarray(samples, dtype=np.float32), -1.0, 1.0)
    with wave.open(str(p), 'wb') as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(int(sample_rate))
        w.writeframes((x * 32767).astype(np.int16).tobytes())
    return p


# --------------------------------------------------------------------------
# 录屏分析
# --------------------------------------------------------------------------
@dataclass
class CloneAnalysis:
    video: str = ''
    audio_seconds: float = 0.0
    n_segments: int = 0
    transcripts: list[dict] = field(default_factory=list)
    reference: dict | None = None
    work_dir: str = ''
    errors: list[str] = field(default_factory=list)
    #: 参考音频实际保存的采样率（优先用高采样率原轨，拿不到则 16k）
    reference_sr: int = SAMPLE_RATE

    def to_dict(self) -> dict:
        return {
            'video': self.video,
            'audio_seconds': round(self.audio_seconds, 2),
            'n_segments': self.n_segments,
            'transcripts': self.transcripts,
            'reference': self.reference,
            'reference_sr': self.reference_sr,
            'work_dir': self.work_dir,
            'errors': self.errors,
        }


def analyze_video(video_path: str | Path, work_dir: str | Path,
                  on_progress=None) -> CloneAnalysis:
    """录屏视频 -> 可用的克隆参考音频。"""
    vp_path = Path(video_path)
    work = Path(work_dir)
    work.mkdir(parents=True, exist_ok=True)
    res = CloneAnalysis(video=vp_path.name, work_dir=str(work))

    def step(msg: str) -> None:
        if on_progress:
            on_progress(msg)

    # 1. 提取音轨
    step('提取音轨')
    wav = work / 'audio.wav'
    vp.extract_audio(vp_path, wav)
    samples = vp.read_wav_mono(wav)
    res.audio_seconds = len(samples) / SAMPLE_RATE
    if res.audio_seconds < 2:
        res.errors.append(f'音频只有 {res.audio_seconds:.1f} 秒，太短')
        return res

    # 另存一份高采样率音轨：VAD 与 ASR 要 16k，但克隆的参考音频用高采样率
    # 音质更好（16k 只剩 8kHz 以下成分，声码器要脑补高频）。
    hires, hires_sr = _load_hires(wav, samples)

    # 2. 切成语音段
    step('切分语音段')
    spans = vp.vad_segments(samples)
    # 长句要再切开：实测长参考（7.77s）克隆出来杂音明显多于短参考（5s）。
    # 切点落在能量谷，尽量不切断字；每段之后会各自单独识别，文本自然对应。
    spans = vp.split_long_segments(samples, spans)
    segs = []
    for a, b in spans:
        clip = samples[a:b]
        d = len(clip) / SAMPLE_RATE
        if d >= 0.3:
            segs.append(vp.SpeechSegment(samples=clip, start=a / SAMPLE_RATE, dur=d))
    res.n_segments = len(segs)
    if not segs:
        res.errors.append('没有检测到语音')
        return res
    if len(segs) > MAX_SEGMENTS:
        segs = segs[:MAX_SEGMENTS]
        res.errors.append(f'语音段过多，只处理前 {MAX_SEGMENTS} 段')

    # 3. 逐段识别
    seg_dir = work / 'segments'
    seg_dir.mkdir(exist_ok=True)
    rows = []
    for i, s in enumerate(segs, 1):
        step(f'识别第 {i}/{len(segs)} 段')
        try:
            r = asr_svc.transcribe(s.samples)
        except Exception as exc:
            res.errors.append(f'第 {i} 段识别失败：{type(exc).__name__}')
            continue
        if not r.text:
            continue
        f = seg_dir / f'seg_{i:03d}.wav'
        write_wav(f, s.samples, SAMPLE_RATE)
        # 同时留一份高采样率的：用户在"选参考片段"那一步挑某一段时，
        # 前端会把这一段的音频覆盖成 reference.wav。若只有 16k 版本，
        # 好不容易从原轨取到的高频就又被降采样掉了
        # —— 这正是金属杂音反复出现的原因（见 set_reference）。
        hi = ''
        if hires is not None:
            a = int(s.start * hires_sr)
            b = int((s.start + s.dur) * hires_sr)
            clip = hires[a:b]
            if len(clip) > hires_sr // 2:
                hf = seg_dir / f'seg_{i:03d}.hi.wav'
                write_wav(hf, clip, hires_sr)
                hi = hf.name
        rows.append({
            'index': i,
            'start': round(s.start, 2),
            'dur': round(s.dur, 2),
            'file': f.name,
            'hires_file': hi,
            **r.to_dict(),
        })
    res.transcripts = rows
    if not rows:
        res.errors.append('所有语音段都没识别出文字')
        return res

    # 4. 挑一段最合适的做参考
    step('挑选参考音频')
    best = asr_svc.pick_reference(segs, rows, want_seconds=REF_WANT_SECONDS)
    if best is None:
        # 放宽条件：直接取最长的那段
        best = max(rows, key=lambda r: r['dur'])
        res.errors.append('没有完全符合条件的参考段，已退回取最长的一段')

    # 用段序号定位，不能用 start 的浮点值比对 —— rows 里的 start 是 round 过的，
    # 和 segs 里的原始值永远不相等。
    idx = int(best.get('index', 0))
    chosen = segs[idx - 1] if 1 <= idx <= len(segs) else None
    if chosen is None:
        res.errors.append('参考段定位失败，已取识别结果里最长的一段')
        chosen = max(segs, key=lambda s: s.dur)

    # 参考音频从**高采样率原轨**里切，而不是用降到 16k 的那份：
    # 16k 只剩 8kHz 以下的成分，云端克隆再往上补高频时全靠脑补，所以参考尽量用原轨。
    ref_wav = work / 'reference.wav'
    ref_dur = chosen.dur
    if hires is not None:
        a48 = int(chosen.start * hires_sr)
        b48 = int((chosen.start + chosen.dur) * hires_sr)
        clip = hires[a48:b48]
        if len(clip) > hires_sr:      # 至少 1 秒才用
            write_wav(ref_wav, clip, hires_sr)
            res.reference_sr = hires_sr
        else:
            write_wav(ref_wav, chosen.samples, SAMPLE_RATE)
            res.reference_sr = SAMPLE_RATE
    else:
        write_wav(ref_wav, chosen.samples, SAMPLE_RATE)
        res.reference_sr = SAMPLE_RATE

    (work / 'reference.txt').write_text(best['text'], encoding='utf-8')
    res.reference = {**best, 'reference_wav': ref_wav.name,
                     'reference_txt': 'reference.txt',
                     'reference_dur': round(ref_dur, 2),
                     'sample_rate': res.reference_sr}
    step('完成')
    return res


#: 合成前要清掉的内容。
#: 大模型很爱在句子里夹 emoji、颜文字和 markdown 标记，
#: 直接送进 TTS 会把这些符号的"读法"念出来（甚至念成"下划线""星号"），
#: 听感非常怪异。这里在合成前统一剥掉，只留真正要读的文字。
_RE_URL = re.compile(r'https?://\S+|www\.\S+')
_RE_MD = re.compile(r'[*_`~#>]+|\[([^\]]*)\]\([^)]*\)')
#: 成对的颜文字，如 (╯‵□′)╯、(๑•̀ㅂ•́)و
_RE_KAOMOJI = re.compile(r'[(（][^\u4e00-\u9fff]{1,24}[)）]')
#: emoji / 符号 / 装饰性字符。
#: 只保留中日韩汉字、**半角**字母数字、常用中英标点 —— 注意不能用 \w，
#: 它会把韩文、西里尔等字符也放进来（颜文字里就常有韩文字母）。
_RE_KEEP = re.compile(
    r'[^\u4e00-\u9fff\u3040-\u30ffA-Za-z0-9，。！？、；：""''（）《》…—\-.,!?;:\'"()\[\] ]')
_RE_SPACE = re.compile(r'\s{2,}')
_RE_EMPTY_PAIR = re.compile(r'[（(]\s*[)）]')


def sanitize_for_tts(text: str) -> str:
    """把"能看但不能读"的东西去掉，只留要念的文字。

    为什么要做：模型回复里常带 emoji 和颜文字，直接合成会把符号念出来，
    听起来像机器在念乱码。清理后语速与停顿也更自然。
    """
    if not text:
        return ''
    s = str(text)
    s = _RE_URL.sub('', s)
    s = _RE_MD.sub(lambda m: m.group(1) or '', s)   # 链接保留文字、去掉标记
    s = _RE_KAOMOJI.sub('', s)
    s = _RE_KEEP.sub('', s)
    s = _RE_EMPTY_PAIR.sub('', s)
    s = _RE_SPACE.sub(' ', s)
    return s.strip(' \t\r\n，。、；：,.!?;:')


def _load_hires(wav16: Path, fallback: np.ndarray) -> tuple[np.ndarray | None, int]:
    """尽量取一份高采样率音轨用于克隆参考。

    源视频/音频多半是 44.1k 或 48k，而流水线的 VAD 与 ASR 都用 16k，
    所以高采样率那份要单独解码一次。拿不到就返回 None，退回 16k。
    """
    import shutil
    import subprocess

    ff = shutil.which('ffmpeg')
    if not ff:
        return None, SAMPLE_RATE
    out = wav16.with_name('audio_hires.wav')
    for sr in (48000, 44100):
        try:
            r = subprocess.run(
                [ff, '-y', '-i', str(wav16), '-ac', '1', '-ar', str(sr),
                 '-acodec', 'pcm_s16le', str(out)],
                capture_output=True, timeout=600,
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            if r.returncode == 0 and out.is_file():
                # 必须用 read_wav_mono_sr —— read_wav_mono 会重采样到 16k，
                # 那样返回的数据是 16k 却标着 48k，后面按 48k 算区间会取错片段。
                x, real_sr = vp.read_wav_mono_sr(out)
                if real_sr == sr and len(x) > sr:
                    return x, real_sr
        except Exception:
            continue
    return None, SAMPLE_RATE


def load_reference(work_dir: str | Path) -> tuple[np.ndarray, int, str]:
    """读出已保存的参考音频与文本。

    返回的采样率是**实际文件里的采样率**，不是固定 16k ——
    参考音频优先用高采样率原轨（见 analyze_video），
    调用方必须按真实采样率把它交给云端克隆，否则音色会不对。
    """
    work = Path(work_dir)
    ref = work / 'reference.wav'
    x, sr = vp.read_wav_mono_sr(ref)
    text = (work / 'reference.txt').read_text(encoding='utf-8').strip()
    return x, sr, text


# --------------------------------------------------------------------------
# 相似度评估
# --------------------------------------------------------------------------
def _to_16k(x: np.ndarray, sr: int) -> np.ndarray:
    """统一重采样到 16kHz。

    说话人嵌入模型与基频估计器都按 16kHz 训练，
    把 24kHz 的音频（云端克隆的输出采样率）直接喂进去量到的是噪声，
    必须先重采样再测量。
    """
    a = np.asarray(x, dtype=np.float32).reshape(-1)
    if sr == SAMPLE_RATE or len(a) == 0:
        return a
    idx = np.linspace(0, len(a) - 1, int(len(a) * SAMPLE_RATE / sr))
    return np.interp(idx, np.arange(len(a)), a).astype(np.float32)


#: 频谱偏差的频段划分（Hz），覆盖对"金属感"最敏感的中高频
SPEC_BANDS = [(500, 1000), (1000, 2000), (2000, 3000),
              (3000, 4000), (4000, 5000), (5000, 6000)]


def _band_spectrum(x: np.ndarray, sr: int, n_fft: int = 1024) -> np.ndarray:
    """平均幅度谱（dB），只统计有声帧。"""
    hop = n_fft // 4
    frames = [x[i:i + n_fft] * np.hanning(n_fft)
              for i in range(0, max(1, len(x) - n_fft), hop)]
    if not frames:
        return np.zeros(n_fft // 2 + 1)
    S = np.abs(np.fft.rfft(np.array(frames), axis=1))
    e = S.sum(axis=1)
    S = S[e >= np.percentile(e, 40)] if len(S) > 2 else S
    return 20 * np.log10(S.mean(axis=0) + 1e-9)


def spectral_deviation(ref: np.ndarray, ref_sr: int,
                       test: np.ndarray, test_sr: int) -> float:
    """逐频段比较两者的频谱包络，返回平均绝对偏差（dB）。

    用途是量化"金属感"：克隆输出系统性偏亮时这个值会明显变大。
    实测未校正约 7 dB，频谱匹配后降到 1 dB 以内。
    """
    a = _to_16k(ref, ref_sr)
    b = _to_16k(test, test_sr)
    if len(a) < 2048 or len(b) < 2048:
        return 0.0
    sa = _band_spectrum(a, SAMPLE_RATE)
    sb = _band_spectrum(b, SAMPLE_RATE)
    freqs = np.fft.rfftfreq(1024, 1 / SAMPLE_RATE)
    diffs = []
    for lo, hi in SPEC_BANDS:
        m = (freqs >= lo) & (freqs < hi)
        if m.any():
            diffs.append(float(sb[m].mean() - sa[m].mean()))
    return float(np.mean([abs(d) for d in diffs])) if diffs else 0.0


def similarity_report(ref_samples: np.ndarray, ref_text: str,
                      test_samples: np.ndarray, test_sr: int,
                      test_text: str = '', ref_sr: int = SAMPLE_RATE) -> dict:
    """给出"克隆像不像"的客观指标。

    参考音频与克隆音频的采样率**都要显式传进来**：
    说话人嵌入模型和基频估计器都按 16kHz 训练，任何一边喂错采样率，
    量出来的都是噪声而不是音色（这个坑踩过两次，所以不再用默认值省事）。

    三个维度：
      音色相似度 —— 说话人嵌入的余弦相似度，最直接的"像不像"
      基频偏差   —— 音高是否对上
      语速偏差   —— 节奏是否对上
    再加一条：把克隆音频重新识别一遍，看文字对不对得上（可懂度）
    """
    out: dict = {}
    ref16 = _to_16k(ref_samples, ref_sr)
    tst16 = _to_16k(test_samples, test_sr)

    try:
        e_ref = vp.speaker_embedding(ref16)
        e_tst = vp.speaker_embedding(tst16)
        out['timbre_similarity'] = round(float(e_ref @ e_tst), 4)
    except Exception as exc:
        out['timbre_similarity'] = None
        out['error_embedding'] = f'{type(exc).__name__}'

    f_ref = vp.estimate_f0(ref16)
    f_tst = vp.estimate_f0(tst16)
    if len(f_ref) and len(f_tst):
        m_ref, m_tst = float(np.median(f_ref)), float(np.median(f_tst))
        out['f0_ref'] = round(m_ref, 1)
        out['f0_clone'] = round(m_tst, 1)
        out['f0_diff_hz'] = round(abs(m_ref - m_tst), 1)
        out['f0_diff_semitones'] = round(abs(12 * np.log2(m_tst / m_ref)), 2)
    else:
        out['f0_ref'] = out['f0_clone'] = None

    out['rate_ref'] = round(vp.estimate_syllable_rate(ref16), 2)
    out['rate_clone'] = round(vp.estimate_syllable_rate(tst16), 2)

    # 频谱偏差：克隆输出相对参考音频的包络偏离量（dB）。
    # 这是"金属感"最直接的量化指标 —— 实测未校正时约 7 dB，校正后 <1 dB。
    try:
        out['spectral_deviation'] = round(
            spectral_deviation(ref16, SAMPLE_RATE, test_samples, test_sr), 2)
    except Exception:
        out['spectral_deviation'] = None

    if test_text:
        try:
            back = asr_svc.transcribe(tst16)
            out['asr_text'] = back.text
            out['asr_match'] = _text_match(test_text, back.text)
        except Exception as exc:
            out['asr_text'] = ''
            out['asr_match'] = None
            out['error_asr'] = f'{type(exc).__name__}'
    return out


def _text_match(a: str, b: str) -> float:
    """字符级重合度（去掉标点后比对），用于判断克隆音频是否清晰可懂。"""
    import re

    ca = re.sub(r'[^\w]', '', a)
    cb = re.sub(r'[^\w]', '', b)
    if not ca or not cb:
        return 0.0
    same = sum(1 for x, y in zip(ca, cb) if x == y)
    return round(same / max(len(ca), len(cb)), 4)


# --------------------------------------------------------------------------
# 统一合成入口：按引擎分派
# --------------------------------------------------------------------------
#: 合成结果缓存：同样的（文本+音色）不重复合成。
#: 前端点语音条才合成，第一次要等几秒；有了缓存，重播和重复的句子就是秒开。
_TTS_CACHE: dict[str, tuple[bytes, dict]] = {}
_TTS_CACHE_ORDER: list[str] = []
_TTS_CACHE_MAX = 200
_TTS_LOCK = threading.Lock()


def _cache_key(text: str, resolved, persona_id: int | None = None) -> str:
    return '|'.join([
        text,
        f'p:{persona_id or 0}',
        str(getattr(resolved, 'voice_name', '') or ''),
        str(getattr(resolved, 'cloud_voice_id', '') or ''),
        str(getattr(resolved, 'clone_ref_wav', '') or ''),
        str(getattr(resolved, 'speaker_id', '') or ''),
        str(getattr(resolved, 'engine', '') or ''),
        str(getattr(resolved, 'pitch_semitones', '')),
        str(getattr(resolved, 'speed', '')),
        # 情绪决定云端用哪个行内标签，同一句话在不同情绪下声音不一样，必须进 key
        str(getattr(resolved, 'emotion', '')),
    ])


def clear_tts_cache() -> int:
    with _TTS_LOCK:
        n = len(_TTS_CACHE)
        _TTS_CACHE.clear()
        _TTS_CACHE_ORDER.clear()
    return n


def speak(text: str, resolved, early: bool = False,
          persona_id: int | None = None) -> tuple[bytes, dict]:
    """按解析出的语音参数合成，自动分派到预置音色或克隆音色。

    early=True 只对云端有效：不等整句合成完，拿到够 0.4 秒的一小段就返回，
    用于通话先开口（本地 VoxCPM 是整段推理，没有「早收」这回事，忽略即可）。

    克隆音色**不套用变调与变速**：音色来自参考音频，一改音高就不再是
    那个人的声音了，等于把"像本人"这个前提毁掉。情绪联动对克隆音色
    只体现在文字语气上，声音本身保持忠实。
    """
    import io
    import wave as _wave

    # 先把不能读的符号清掉（emoji、颜文字、markdown），否则会被念出来
    clean_text = sanitize_for_tts(text)
    if not clean_text:
        clean_text = '嗯。'          # 整句都是表情时给个应答，别合成空串

    key = _cache_key(clean_text, resolved, persona_id)
    # early=True 拿到的是「够 0.4 秒就早退」的半截音频（通话先开口用）。
    # 它既不能进缓存、也不能读缓存 —— 否则同一句话在聊天里点开会播到一半就断，
    # 而且这种断音频会被当成整句永久存下来。
    if not early:
        with _TTS_LOCK:
            if key in _TTS_CACHE:
                data, meta = _TTS_CACHE[key]
                # 老缓存里可能还记着「人物音色名」，而自定义引擎实际用的是平台音色；
                # 命中缓存时按当前配置纠正一次，状态行才不会被旧记录带偏。
                if str(meta.get('engine')) == 'custom':
                    meta = {**meta, 'voice': get_settings().custom_tts_voice or meta.get('voice', '')}
                    _mark_engine(engine='custom', provider='custom-tts',
                                 voice=meta.get('voice', ''),
                                 segments=int(meta.get('segments', 1) or 1))
                return data, {**meta, 'cached': True}

    # 云端优先。这个系统以联网为前提，云端在 24kHz 上合成，还能按情绪改变韵律；
    # 断网或额度不足时**不降级**，直接抛出可读错误，由接口层翻成人话。
    # 走哪条由「语音服务目录」决定（/api/providers/speech 可以切），
    # 不再读 .env 里写死的 tts_provider。
    from app.providers import speech as speech_provider

    # 内置本地 VoxCPM2 合成路径已移除：系统统一走云端（硅基流动 / 百炼 / 自定义 TTS）。
    # 如需本地 TTS，请通过插件（MOD）自行接入，宿主保留 on_tts 钩子供对接。

    # 用户自己接的 OpenAI 兼容 TTS：地址/模型配全就走它，优先于百炼。
    # 云端一旦报错（常见是 418 额度/模型不可用），短暂冷却后改走百炼，
    # 否则每句都要先等一次超时。原来设 10 分钟太长：配置刚改好/网络瞬时抖动
    # 也会静默降级 10 分钟，用户以为「语音坏了要预热」。改成 60 秒，
    # 成功一次即清零（见下方 _CUSTOM_DOWN_UNTIL = 0），恢复更快。
    global _CUSTOM_DOWN_UNTIL
    if speech_provider.is_custom() and time.time() >= _CUSTOM_DOWN_UNTIL:
        from app.services import tts_custom

        if not tts_custom.available():
            raise RuntimeError('自定义语音没配全：需要接口地址与模型名')
        try:
            pv = str(getattr(resolved, 'cloud_voice_id', '') or '').strip() or None
            _sp = float(getattr(resolved, 'speed', 1.0) or 1.0)
            _factor = max(0.55, 1.0 + 1.8 * (_sp - 1.0)) if _sp > 1.0 else 1.0

            def _best(txt: str, early_flag: bool = False, relaxed: bool = False):
                # 硅基流动的克隆音色对极短句不稳定：同一句能给出 0.52s / 0.74s / 1.73s / 6.61s，
                # 太短会吞尾字，太长（明显超过这句话该有的长度）通常夹着气息或杂音。
                # 按合理时长窗口挑最接近的一条，不用「取最长」。
                #
                # 例外：长度 ≤4 且不带标点的极短词（典型是 "mua" 这种拟声词）。这类词
                # 被截到 0.3~0.5s 时只剩一个爆破音，听感直接从「mua」变成「叭」。
                # 对它们多采样几次，并在窗口内取**最长**的一条：短词的时长不足基本等于
                # 发音被砍掉，宁长勿缺；长词仍按原逻辑取最接近期望时长的一条。
                short = len(txt.strip()) <= 4 and not any(c in txt for c in '。！？!?，,、；;…')
                ck = (str(pv), txt, round(_sp, 2), bool(early_flag))
                hit = _SEG_CACHE.get(ck)
                if hit:
                    return hit
                expect = (0.32 * len(txt) + 0.35) / _factor
                low, high = expect * (0.55 if relaxed else 0.70), expect * (1.90 if relaxed else 1.70)
                max_tries = 3 if short else (1 if (relaxed or early_flag) else 2)
                takes = []
                tries = 0
                while True:
                    d_n, m_n = tts_custom.speak(txt, resolved, early=early_flag, voice=pv)
                    dur = float(m_n.get('duration') or 0)
                    takes.append((dur, d_n, m_n))
                    if early_flag or (low <= dur <= high) or tries >= max_tries:
                        break
                    tries += 1
                if len(takes) == 1:
                    out = (takes[0][1], takes[0][2])
                else:
                    inside = [t for t in takes if low <= t[0] <= high]
                    pool = inside or [t for t in takes if t[0] <= high] or takes
                    if short:
                        out = max(pool, key=lambda t: t[0])[1:]
                    else:
                        out = min(pool, key=lambda t: abs(t[0] - expect))[1:]
                if len(_SEG_CACHE) > 240:
                    _SEG_CACHE.clear()
                _SEG_CACHE[ck] = out
                return out

            segs = [clean_text] if early else _split_for_tts(clean_text)
            if len(segs) <= 1:
                data, meta = _best(clean_text, early)
            else:
                # 多句并行合成：串行时三句要等三次网络往返，用户会先干等好几秒。
                from concurrent.futures import ThreadPoolExecutor
                with ThreadPoolExecutor(max_workers=min(4, len(segs))) as _pool:
                    chunks = list(_pool.map(lambda s: _trim_tail(_best(s, False, True)[0]), segs))
                data = _concat_wavs(chunks, _GAP_MS) or chunks[0]
                meta = {
                    'engine': 'custom', 'voice': getattr(resolved, 'voice_name', ''),
                    'duration': _wav_seconds(data), 'cached': False,
                    'pitch_applied': 0.0,
                    'speed_applied': round(float(getattr(resolved, 'speed', 1.0) or 1.0), 3),
                    'segments': len(segs),
                }
            meta = {**meta, 'voice': meta.get('voice') or (get_settings().custom_tts_voice or resolved.voice_name)}
            _mark_engine(engine=str(meta.get('engine', 'custom')),
                         provider='custom-tts', voice=meta.get('voice', ''),
                         segments=int(meta.get('segments', 1) or 1))
            if not early:
                _cache_put(key, data, meta)
            _CUSTOM_DOWN_UNTIL = 0.0  # 成功一次即解除冷却，不用等满 60 秒
            return data, meta
        except Exception as exc:  # noqa: BLE001
            # 云端密钥失效 / 引擎返回 418：之后 10 分钟直接走百炼。
            print(f'[tts] 自定义 TTS 失败，改走百炼：{type(exc).__name__}: {exc}')
            _CUSTOM_DOWN_UNTIL = time.time() + 60
            if tts_cloud.available():
                try:
                    data, meta = tts_cloud.speak(clean_text, _dashscope_safe(resolved), early=early)
                    meta = {**meta, 'voice': meta.get('voice') or resolved.voice_name,
                            'fallback': 'dashscope'}
                    _mark_engine(engine=str(meta.get('engine', 'dashscope')),
                                 provider='dashscope', voice=meta.get('voice', ''),
                                 fallback='custom-failed')
                    if not early:
                        _cache_put(key, data, meta)
                    return data, meta
                except Exception as exc2:  # noqa: BLE001
                    print(f'[tts] 百炼兜底也失败：{type(exc2).__name__}: {exc2}')

    # 自定义引擎冷却期间也要继续出声：直接走百炼。
    cooling = speech_provider.is_custom() and time.time() < _CUSTOM_DOWN_UNTIL
    if (speech_provider.is_cloud() or cooling) and tts_cloud.available():
        try:
            data, meta = tts_cloud.speak(clean_text, _dashscope_safe(resolved), early=early)
            meta = {**meta, 'voice': meta.get('voice') or resolved.voice_name}
            if cooling:
                meta['fallback'] = 'custom-cooldown'
            _mark_engine(engine=str(meta.get('engine', 'dashscope')),
                         provider='dashscope', voice=meta.get('voice', ''),
                         fallback=meta.get('fallback', ''))
            if not early:
                _cache_put(key, data, meta)
            return data, meta
        except Exception as exc:  # noqa: BLE001
            print(f'[tts] 百炼云端失败：{type(exc).__name__}: {exc}')

    # 云端两条都不可用时宁可明确报错，也不静默换成「不像她」的声音。
    if getattr(resolved, 'is_clone', False):
        raise RuntimeError('TTS不可用，请切换别的TTS模型或自行前往服务商充值额度')

    from app.services.tts import TTSParams, synthesize

    params = TTSParams(
        speaker_id=resolved.speaker_id,
        pitch_semitones=resolved.pitch_semitones,
        speed=resolved.speed,
        character=0.5,
    )
    data, meta = synthesize(clean_text, params)
    meta = {**meta, 'engine': 'vits', 'voice': resolved.voice_name}
    _mark_engine(engine='vits', provider='local-vits', voice=str(resolved.voice_name))
    _cache_put(key, data, meta)
    return data, meta


def _cache_put(key: str, data: bytes, meta: dict) -> None:
    """写入合成缓存，超过上限就丢掉最早的（FIFO 即可）。"""
    with _TTS_LOCK:
        if key not in _TTS_CACHE:
            _TTS_CACHE_ORDER.append(key)
        _TTS_CACHE[key] = (data, meta)
        while len(_TTS_CACHE_ORDER) > _TTS_CACHE_MAX:
            old = _TTS_CACHE_ORDER.pop(0)
            _TTS_CACHE.pop(old, None)
