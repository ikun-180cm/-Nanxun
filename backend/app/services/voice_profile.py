"""目标声音分析：从录屏里提取目标的嗓音特征，并据此校准智能体的音色。

流程（对应《系统功能补丁·智能体声音补丁》）：
    录屏视频 --ffmpeg--> 音轨 --VAD--> 语音段 --说话人嵌入--> 分簇
      --> 声学画像（基频/语速/音色） --> 匹配预置音色 + 校准音高语速

为什么需要说话人分簇：微信语音录屏里同时包含**对方**和**自己**的声音，
不分簇就会把两个人的嗓音混在一起平均，得到的画像没有意义。
"""
from __future__ import annotations

import subprocess
import wave
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from app.config import PROJ_DIR

SAMPLE_RATE = 16000
#: VAD 必须按小块喂。整段一次性送入实测只切出 0.31 秒（16.79 秒音频），
#: 原因是内部缓冲区按固定窗口推进，大块输入会被判成一次极长的语音后丢弃。
VAD_CHUNK_SECONDS = 0.1
#: 单段语音若短于此时长，说话人嵌入不稳定，聚类时降权
MIN_EMBED_SECONDS = 0.6

VOICE_DIR = Path(__file__).resolve().parents[2] / 'models' / 'voice-analysis'
VAD_MODEL = VOICE_DIR / 'silero_vad.onnx'
SPEAKER_MODEL = VOICE_DIR / '3dspeaker_eres2net_base.onnx'


# --------------------------------------------------------------------------
# 一、音频获取
# --------------------------------------------------------------------------
def extract_audio(video_path: str | Path, out_wav: str | Path) -> Path:
    """用 ffmpeg 把录屏视频的音轨转成 16kHz 单声道 wav。"""
    ffmpeg = _find_ffmpeg()
    out = Path(out_wav)
    out.parent.mkdir(parents=True, exist_ok=True)
    cmd = [ffmpeg, '-y', '-i', str(video_path),
           '-vn', '-ac', '1', '-ar', str(SAMPLE_RATE),
           '-acodec', 'pcm_s16le', str(out)]
    # pythonw 起的后端没有控制台，ffmpeg 不隐藏就会闪黑窗
    r = subprocess.run(cmd, capture_output=True, timeout=1800,
                       creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    if r.returncode != 0 or not out.is_file():
        tail = (r.stderr or b'').decode('utf-8', 'ignore')[-300:]
        raise RuntimeError(f'ffmpeg 提取音轨失败：{tail}')
    return out


def _extra_roots() -> list:
    """第 9 条：第三方依赖的落地目录不写死在代码里。

    优先读环境变量（FFMPEG_SEARCH_ROOTS，分号/逗号分隔），
    其次用工程自身的相对位置去猜，最后才看 PATH。
    """
    import os
    raw = os.environ.get('FFMPEG_SEARCH_ROOTS', '').strip()
    out = []
    if raw:
        for piece in raw.replace(',', ';').split(';'):
            piece = piece.strip()
            if piece:
                out.append(Path(piece))
    base = PROJ_DIR.parent if str(PROJ_DIR) else Path.cwd()
    for rel in ('env', 'environment', '../env', '../environment'):
        cand = (base / rel)
        if cand.is_dir():
            out.append(cand)
    return out


def _find_ffmpeg() -> str:
    import shutil
    exe = shutil.which('ffmpeg')
    if exe:
        return exe
    for root in _extra_roots():
        if root.is_dir():
            for p in root.rglob('ffmpeg.exe'):
                return str(p)
    raise RuntimeError('找不到 ffmpeg：装好后加入 PATH，或用 FFMPEG_SEARCH_ROOTS 指定目录')


def read_wav_mono(path: str | Path) -> np.ndarray:
    """读成 16kHz 单声道（VAD、ASR、说话人嵌入都按 16k 工作）。"""
    x, sr = read_wav_mono_sr(path)
    if sr == SAMPLE_RATE:
        return x
    idx = np.linspace(0, len(x) - 1, int(len(x) * SAMPLE_RATE / sr))
    return np.interp(idx, np.arange(len(x)), x).astype(np.float32)


def read_wav_mono_sr(path: str | Path) -> tuple[np.ndarray, int]:
    """读成单声道，**不做任何重采样**，返回 (波形, 原始采样率)。

    克隆的参考音频不能用固定 16k —— 16k 只剩 8kHz 以下的成分，
    云端克隆虽有模型兜底，高频细节也会明显变差。

    注意：这里绝不能顺手做重采样再返回原始采样率，
    那样数据是 16k、标签是 48k，调用方按 48k 算时间区间就会取错片段
    （这个坑踩过，参考音频被截成了 0.41 秒）。
    """
    with wave.open(str(path), 'rb') as w:
        if w.getsampwidth() != 2:
            raise ValueError('只支持 16bit wav')
        raw = w.readframes(w.getnframes())
        ch, sr = w.getnchannels(), w.getframerate()
    x = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    if ch > 1:
        x = x.reshape(-1, ch).mean(axis=1)
    return x, sr


# --------------------------------------------------------------------------
# 二、语音切分
# --------------------------------------------------------------------------
#: VAD 切点前后保留的余量（秒）。
#: 实测：VAD 会在能量刚起跳的位置下刀，把开头的字咬掉 ——
#: 用户素材切在 0.358s，识别结果从「我爱吃橘子」变成「不爱吃橘子」，
#: 且参考音频本身缺了起音，后续克隆拿到的音频与文本对不上。
VAD_PAD_SECONDS = 0.30


def pad_spans(spans: list[tuple[int, int]],
              total: int,
              pad: float = VAD_PAD_SECONDS) -> list[tuple[int, int]]:
    """给语音段前后留余量，避免咬掉起音。

    余量不与相邻段重叠：向左最多到上一段结尾，向右最多到下一段开头。
    """
    p = int(pad * SAMPLE_RATE)
    out: list[tuple[int, int]] = []
    for i, (a, b) in enumerate(spans):
        left = max(0, a - p)
        if out:
            left = max(left, out[-1][1])        # 不越过上一段
        right = min(total, b + p)
        if i + 1 < len(spans):
            right = min(right, spans[i + 1][0])  # 不侵入下一段
        out.append((left, max(right, b)))
    return out


def vad_segments(samples: np.ndarray, threshold: float = 0.5,
                 min_silence: float = 0.35, min_speech: float = 0.25,
                 pad: bool = True) -> list[tuple[int, int]]:
    """返回语音段的 (起始样本, 结束样本)。"""
    import sherpa_onnx

    if not VAD_MODEL.is_file():
        raise RuntimeError(f'缺少 VAD 模型：{VAD_MODEL}')

    cfg = sherpa_onnx.VadModelConfig()
    cfg.silero_vad.model = str(VAD_MODEL)
    cfg.silero_vad.threshold = threshold
    cfg.silero_vad.min_silence_duration = min_silence
    cfg.silero_vad.min_speech_duration = min_speech
    cfg.silero_vad.max_speech_duration = 20.0
    cfg.sample_rate = SAMPLE_RATE

    vad = sherpa_onnx.VoiceActivityDetector(cfg, buffer_size_in_seconds=120)
    step = int(SAMPLE_RATE * VAD_CHUNK_SECONDS)
    found: list[tuple[int, int]] = []

    def drain() -> None:
        while not vad.empty():
            seg = vad.front
            n = len(seg.samples)
            found.append((int(seg.start), int(seg.start) + n))
            vad.pop()

    for i in range(0, len(samples), step):
        chunk = samples[i:i + step]
        if len(chunk) < step:
            chunk = np.pad(chunk, (0, step - len(chunk)))
        vad.accept_waveform(chunk)
        drain()
    vad.flush()
    drain()
    return pad_spans(found, len(samples)) if pad else found


#: 做克隆参考的时长策略。
#:
#: 早前设成"超过 6 秒就切到 5 秒"，依据是一次盲听认为短参考杂音更少 ——
#: 但那次比较是**被污染的**：长参考那一路的开头被 VAD 咬掉了，
#: 文本也是错的（「我爱吃」变「不爱吃」），并不是"输在长度上"。
#: 而且硬切会把字劈开（「追个剧，一觉睡」被切成「追个距离」+「觉睡到大天亮」），
#: 反而制造出错误的参考文本。
#:
#: 现在的策略：默认整段使用，只在极端长（>12 秒）时才在能量谷切开。
REF_TARGET_SECONDS = 5.0
REF_MAX_SECONDS = 12.0
REF_MIN_SECONDS = 1.2


def split_long_segments(samples: np.ndarray,
                        spans: list[tuple[int, int]],
                        target: float = REF_TARGET_SECONDS,
                        max_len: float = REF_MAX_SECONDS,
                        min_len: float = REF_MIN_SECONDS
                        ) -> list[tuple[int, int]]:
    """把过长的语音段切开，让每段都适合做克隆参考。

    切点选在目标位置附近的能量谷，尽量不把一个字切成两半。
    """
    sr = SAMPLE_RATE
    tgt, mx, mn = int(target * sr), int(max_len * sr), int(min_len * sr)
    search = int(0.8 * sr)          # 在目标点 ±0.8 秒内找能量谷
    win = 400

    out: list[tuple[int, int]] = []
    for a, b in spans:
        cur = a
        while b - cur > mx:
            want = cur + tgt
            # 切点下界：距本段起点至少 min_len；上界：距终点至少 min_len。
            # 早前这里写成 min(b - lo, ...)，段长不够时上下界会交叉，
            # 导致 while 直接 break、整段切不开。
            s0 = max(cur + mn, want - search)
            s1 = min(b - mn, want + search)
            if s1 > s0:
                seg = samples[s0:s1]
                e = np.array([np.abs(seg[i:i + win]).mean()
                              for i in range(0, max(1, len(seg) - win), 200)])
                cut = (int(np.argmin(e)) * 200 + s0) if len(e) else want
            else:
                cut = want
            cut = min(max(cut, cur + mn), b - mn)
            if cut <= cur or cut >= b:
                break
            out.append((cur, cut))
            cur = cut
        if b - cur >= int(0.4 * sr):
            out.append((cur, b))
    return out


# --------------------------------------------------------------------------
# 三、说话人分簇
# --------------------------------------------------------------------------
@dataclass
class SpeechSegment:
    samples: np.ndarray
    start: float
    dur: float
    embedding: np.ndarray | None = None
    cluster: int = 0

    @property
    def usable(self) -> bool:
        return self.dur >= MIN_EMBED_SECONDS


_extractor = None


def _get_extractor():
    global _extractor
    if _extractor is None:
        import sherpa_onnx

        if not SPEAKER_MODEL.is_file():
            raise RuntimeError(f'缺少说话人模型：{SPEAKER_MODEL}')
        cfg = sherpa_onnx.SpeakerEmbeddingExtractorConfig(model=str(SPEAKER_MODEL))
        _extractor = sherpa_onnx.SpeakerEmbeddingExtractor(cfg)
    return _extractor


def speaker_embedding(samples: np.ndarray) -> np.ndarray:
    ex = _get_extractor()
    st = ex.create_stream()
    st.accept_waveform(SAMPLE_RATE, samples.astype(np.float32))
    st.input_finished()
    v = np.array(ex.compute(st), dtype=np.float32)
    return v / (np.linalg.norm(v) + 1e-9)


def cluster_speakers(segments: list[SpeechSegment]) -> int:
    """把语音段聚成 2 簇（对方 / 自己），返回簇数。

    做法：以最不相似的两段作为种子，其余按余下相似度归到较近的一簇，
    再做一轮以簇内均值重新归类的迭代。两人对话场景簇数固定为 2。
    """
    usable = [s for s in segments if s.usable and s.embedding is not None]
    if len(usable) < 2:
        for s in segments:
            s.cluster = 0
        return 1

    embs = np.array([s.embedding for s in usable])
    sim = embs @ embs.T
    np.fill_diagonal(sim, 9.0)
    i, j = np.unravel_index(np.argmin(sim), sim.shape)
    if sim[i, j] > 0.6:
        # 最不相似的两段也很像 —— 大概率只有一个人在说话
        for s in segments:
            s.cluster = 0
        return 1

    cents = [embs[i].copy(), embs[j].copy()]
    for _ in range(8):
        labels = np.argmax(embs @ np.array(cents).T, axis=1)
        new = []
        for c in (0, 1):
            sel = embs[labels == c]
            new.append(sel.mean(axis=0) if len(sel) else cents[c])
        new = [v / (np.linalg.norm(v) + 1e-9) for v in new]
        if all(float(a @ b) > 0.999 for a, b in zip(new, cents)):
            cents = new
            break
        cents = new

    labels = np.argmax(embs @ np.array(cents).T, axis=1)
    for s, lab in zip(usable, labels):
        s.cluster = int(lab)
    # 太短、没算嵌入的段跟着前一段走
    last = 0
    for s in segments:
        if s.embedding is None:
            s.cluster = last
        else:
            last = s.cluster
    return 2


# --------------------------------------------------------------------------
# 四、声学画像
# --------------------------------------------------------------------------
def estimate_f0(x: np.ndarray, sr: int = SAMPLE_RATE,
                fmin: float = 60.0, fmax: float = 400.0,
                frame_ms: float = 40.0, hop_ms: float = 20.0) -> np.ndarray:
    """自相关法逐帧估基频，返回浊音帧的 f0 序列（Hz）。"""
    from scipy.signal import butter, filtfilt

    if len(x) < int(sr * frame_ms / 1000) * 2:
        return np.array([])

    nyq = sr / 2
    b, a = butter(4, [fmin / nyq, min(fmax, nyq * 0.95) / nyq], btype='band')
    try:
        y = filtfilt(b, a, x)
    except Exception:
        y = x

    frame = int(sr * frame_ms / 1000)
    hop = int(sr * hop_ms / 1000)
    lo, hi = int(sr / fmax), int(sr / fmin)
    out = []

    for s in range(0, len(y) - frame, hop):
        fr = y[s:s + frame]
        rms = float(np.sqrt((fr ** 2).mean()))
        if rms < 0.01:                      # 静音/清音，跳过
            continue
        fr = fr - fr.mean()
        ac = np.correlate(fr, fr, mode='full')[frame - 1:]
        if ac[0] <= 0:
            continue
        ac = ac / ac[0]
        seg = ac[lo:min(hi, len(ac))]
        if len(seg) < 3:
            continue
        k = int(np.argmax(seg))
        # 抛物插值提高精度
        if 0 < k < len(seg) - 1:
            y0, y1, y2 = seg[k - 1], seg[k], seg[k + 1]
            denom = (y0 - 2 * y1 + y2)
            off = 0.5 * (y0 - y2) / denom if abs(denom) > 1e-9 else 0.0
        else:
            off = 0.0
        peak = float(seg[k])
        if peak < 0.3:                      # 自相关峰太低，判为非周期
            continue
        lag = lo + k + off
        if lag > 0:
            out.append(sr / lag)
    return np.array(out)


def estimate_syllable_rate(x: np.ndarray, sr: int = SAMPLE_RATE) -> float:
    """估计语速（音节/秒）。

    没有 ASR 时用能量峰计数做近似：汉语是音节节拍语言，
    每个音节的元音核会产生一个能量峰，峰数除以语音时长即语速。
    """
    from scipy.signal import find_peaks

    if len(x) < sr // 2:
        return 0.0
    hop = int(sr * 0.01)
    frames = np.array([np.sqrt((x[i:i + hop] ** 2).mean())
                       for i in range(0, len(x) - hop, hop)])
    if len(frames) < 10:
        return 0.0
    frames = frames / (frames.max() + 1e-9)
    peaks, _ = find_peaks(frames, height=0.25, distance=int(0.12 / 0.01))
    voiced = float((frames > 0.05).sum()) * 0.01
    return float(len(peaks) / voiced) if voiced > 0.3 else 0.0


@dataclass
class VoiceProfile:
    """目标嗓音的声学画像。"""
    n_segments: int = 0
    total_seconds: float = 0.0
    n_clusters: int = 1
    f0_median: float = 0.0
    f0_p10: float = 0.0
    f0_p90: float = 0.0
    f0_std: float = 0.0
    syllable_rate: float = 0.0
    rms: float = 0.0
    embedding: np.ndarray | None = None
    segments: list = field(default_factory=list)

    def summary(self) -> dict:
        return {
            'n_segments': self.n_segments,
            'total_seconds': round(self.total_seconds, 2),
            'n_clusters': self.n_clusters,
            'f0_median': round(self.f0_median, 1),
            'f0_p10': round(self.f0_p10, 1),
            'f0_p90': round(self.f0_p90, 1),
            'f0_std': round(self.f0_std, 1),
            'f0_range': round(self.f0_p90 - self.f0_p10, 1),
            'syllable_rate': round(self.syllable_rate, 2),
            'rms': round(self.rms, 4),
        }


def build_profile(segments: list[SpeechSegment],
                  cluster: int | None = None) -> VoiceProfile:
    """把若干语音段汇总成一份嗓音画像。cluster 为 None 时用全部段。"""
    picked = [s for s in segments if cluster is None or s.cluster == cluster]
    prof = VoiceProfile()
    if not picked:
        return prof

    prof.n_segments = len(picked)
    prof.total_seconds = float(sum(s.dur for s in picked))

    f0s = []
    srs = []
    energies = []
    embs = []
    for s in picked:
        x = s.samples
        energies.append(float(np.sqrt((x ** 2).mean())))
        f = estimate_f0(x)
        if len(f):
            f0s.append(f)
        r = estimate_syllable_rate(x)
        if r > 0:
            srs.append(r)
        if s.embedding is not None:
            embs.append(s.embedding)

    if f0s:
        allf = np.concatenate(f0s)
        # 去掉离群（清音误判常产生八度跳变）
        lo, hi = np.percentile(allf, [5, 95])
        allf = allf[(allf >= lo) & (allf <= hi)]
        if len(allf):
            prof.f0_median = float(np.median(allf))
            prof.f0_p10 = float(np.percentile(allf, 10))
            prof.f0_p90 = float(np.percentile(allf, 90))
            prof.f0_std = float(allf.std())
    if srs:
        prof.syllable_rate = float(np.median(srs))
    if energies:
        prof.rms = float(np.median(energies))
    if embs:
        v = np.mean(np.array(embs), axis=0)
        prof.embedding = v / (np.linalg.norm(v) + 1e-9)
    return prof


# --------------------------------------------------------------------------
# 五、整段分析
# --------------------------------------------------------------------------
def analyze_audio(samples: np.ndarray) -> tuple[list[SpeechSegment], int]:
    """一段音频 -> 语音段列表（含嵌入与簇号）与实际用到的簇数。"""
    spans = vad_segments(samples)
    segs: list[SpeechSegment] = []
    for a, b in spans:
        clip = samples[a:b]
        dur = len(clip) / SAMPLE_RATE
        if dur < 0.25:
            continue
        emb = None
        if dur >= MIN_EMBED_SECONDS:
            try:
                emb = speaker_embedding(clip)
            except Exception:
                emb = None
        segs.append(SpeechSegment(samples=clip, start=a / SAMPLE_RATE,
                                  dur=dur, embedding=emb))
    n_clusters = cluster_speakers(segs)
    return segs, n_clusters


# --------------------------------------------------------------------------
# 六、预置音色库（匹配用的比对池）
# --------------------------------------------------------------------------
BANK_DIR = Path(__file__).resolve().parents[2] / 'models' / 'voice-bank'
#: 建库用的样板句。选日常口语短句，保证各音色都在同样的内容上比较。
BANK_SENTENCE = '今天天气不错，我们出去走走吧'
#: 分帧切句，避免合成长句时各音色时长差异过大影响嵌入
BANK_CHUNK = '今天天气不错'


def build_voice_bank(force: bool = False, n_speakers: int | None = None,
                     on_progress=None) -> dict:
    """给每个预置音色合成样板句、算嵌入与基频，结果缓存到磁盘。

    为什么要建这个库：目标嗓音的嵌入要和"候选音色"的嵌入比对才能选出最像的，
    而候选音色的嵌入只能靠合成出来再提取 —— 这一步慢（187 个约几分钟），
    所以算一次就存下来复用。
    """
    import json

    from app.services.tts import TTSParams, synthesize_wav

    BANK_DIR.mkdir(parents=True, exist_ok=True)
    meta_path = BANK_DIR / 'bank.json'
    npy_path = BANK_DIR / 'bank_emb.npy'

    if meta_path.is_file() and npy_path.is_file() and not force:
        meta = json.loads(meta_path.read_text('utf-8'))
        embs = np.load(npy_path)
        if len(meta.get('voices', [])) == len(embs):
            meta['embeddings'] = [embs[i] for i in range(len(embs))]
            meta['cached'] = True
            return meta

    voices = _candidate_voices()
    if n_speakers:
        voices = voices[:n_speakers]
    total = len(voices)
    print(f'[voice-bank] 开始为 {total} 个音色建库')

    recs, embs = [], []
    for i, v in enumerate(voices, 1):
        sid = int(v['id'])
        try:
            wav = synthesize_wav(BANK_CHUNK, TTSParams(speaker_id=sid, speed=1.0))
            x = _wav_bytes_to_mono(wav)
            emb = speaker_embedding(x)
            f0 = estimate_f0(x)
            recs.append({
                'id': sid,
                'name': v.get('name', ''),
                'gender': v.get('gender', ''),
                'f0_median': round(float(np.median(f0)), 1) if len(f0) else float(v.get('f0') or 0),
                'f0_std': round(float(f0.std()), 1) if len(f0) else 0.0,
            })
            embs.append(emb)
        except Exception as exc:
            print(f'[voice-bank] 音色 {sid} 失败，跳过：{type(exc).__name__}')
        if on_progress:
            on_progress(i, total)

    arr = np.array(embs, dtype=np.float32)
    np.save(npy_path, arr)
    meta_path.write_text(json.dumps({
        'sentence': BANK_CHUNK,
        'count': len(recs),
        'voices': recs,
    }, ensure_ascii=False, indent=2), encoding='utf-8')
    print(f'[voice-bank] 完成 {len(recs)} 个音色，已缓存')
    return {
        'sentence': BANK_CHUNK,
        'count': len(recs),
        'voices': recs,
        'embeddings': [arr[i] for i in range(len(recs))],
        'cached': False,
    }


def _candidate_voices() -> list[dict]:
    """候选音色清单。

    复用已有的 speaker_gender.json（它是按基频分析出来的，已带性别与 F0），
    没有时退回按 speaker_id 从 0 枚举。
    """
    import json

    from app.config import get_settings

    p = Path(get_settings().tts_model_dir) / 'speaker_gender.json'
    out: list[dict] = []
    if p.is_file():
        try:
            data = json.loads(p.read_text(encoding='utf-8'))
            male_th = data.get('male_threshold', 165)
            female_th = data.get('female_threshold', 200)
            for s in data.get('speakers', []):
                f0 = float(s.get('f0') or 0)
                if f0 <= 0:
                    continue
                gender = 'male' if f0 < male_th else ('female' if f0 >= female_th else '')
                out.append({'id': s['sid'], 'f0': f0, 'gender': gender,
                            'name': f'音色{s["sid"]}'})
        except Exception:
            out = []
    if out:
        return out
    n = 187
    return [{'id': i, 'f0': 0.0, 'gender': '', 'name': f'音色{i}'} for i in range(n)]


def _wav_bytes_to_mono(data: bytes) -> np.ndarray:
    import io
    import wave as _wave

    with _wave.open(io.BytesIO(data), 'rb') as w:
        raw = w.readframes(w.getnframes())
        ch, sr = w.getnchannels(), w.getframerate()
    x = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    if ch > 1:
        x = x.reshape(-1, ch).mean(axis=1)
    if sr != SAMPLE_RATE:
        idx = np.linspace(0, len(x) - 1, int(len(x) * SAMPLE_RATE / sr))
        x = np.interp(idx, np.arange(len(x)), x).astype(np.float32)
    return x


@dataclass
class VoiceMatch:
    speaker_id: int
    name: str
    gender: str
    timbre_similarity: float      # 音色嵌入余弦相似度
    f0_median: float              # 该音色自己的基频
    pitch_semitones: float        # 需要把音高移多少半音才等于目标
    score: float                  # 综合得分


def match_voice(profile: VoiceProfile, bank: dict,
                f0_weight: float = 0.35, top_k: int = 5) -> list[VoiceMatch]:
    """在预置音色库里找最接近目标嗓音的几个候选。

    打分同时看两个维度：
      音色相似度（嵌入余弦）—— 决定"像不像那个人"
      基频接近度            —— 决定"音高对不对"，可用变调补偿，所以权重低一些

    只靠音高匹配会选错人（实测两个不同音色的基频可以几乎相同），
    只靠音色匹配则音高会偏，因此两者加权。
    """
    if profile.embedding is None or not bank.get('voices'):
        return []

    voices = bank['voices']
    embs = bank.get('embeddings') or []
    out: list[VoiceMatch] = []

    for i, v in enumerate(voices):
        if i >= len(embs) or embs[i] is None:
            continue
        sim = float(np.clip(profile.embedding @ np.asarray(embs[i]), -1.0, 1.0))
        vf0 = float(v.get('f0_median') or 0.0)
        if profile.f0_median > 0 and vf0 > 0:
            semi = 12.0 * np.log2(profile.f0_median / vf0)
            # 变调超过 6 个半音会明显失真，按超出量惩罚
            f0_pen = max(0.0, abs(semi) - 3.0) / 9.0
            f0_score = max(0.0, 1.0 - abs(semi) / 12.0)
        else:
            semi, f0_score, f0_pen = 0.0, 0.5, 0.0
        score = (1 - f0_weight) * sim + f0_weight * f0_score - f0_pen
        out.append(VoiceMatch(
            speaker_id=int(v['id']),
            name=str(v.get('name', '')),
            gender=str(v.get('gender', '')),
            timbre_similarity=round(sim, 4),
            f0_median=vf0,
            pitch_semitones=round(float(np.clip(semi, -12.0, 12.0)), 2),
            score=round(float(score), 4),
        ))

    out.sort(key=lambda m: -m.score)
    return out[:top_k]


def pitch_semitones_to(target_f0: float, source_f0: float) -> float:
    """把音高从 source_f0 移到 target_f0 需要的半音数。"""
    if target_f0 <= 0 or source_f0 <= 0:
        return 0.0
    return float(np.clip(12.0 * np.log2(target_f0 / source_f0), -12.0, 12.0))


def speed_ratio(target_rate: float, source_rate: float) -> float:
    """语速校准系数：让合成语速贴近目标语速。"""
    if target_rate <= 0 or source_rate <= 0:
        return 1.0
    return float(np.clip(target_rate / source_rate, 0.7, 1.4))
