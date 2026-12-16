"""响度（LUFS / ITU-R BS.1770-4）计算与标准化。

为什么需要它：只做峰值归一（把最大值压到 0.89）只能保证「不爆音」，
保证不了「听起来一样响」。短句停顿少、能量集中，听着偏响；长句气声多、
能量摊薄，听着偏小。两句语音连着播就会出现「一句正好、一句听不清」。

LUFS 是按人耳等响曲线（K 加权）算出来的响度，流媒体/播客的通行目标约
-16 LUFS。这里用纯 numpy 实现 BS.1770 的门控积分响度，不引新依赖：

1. K 加权滤波（高架 +4dB @1500Hz，高通 38Hz）；
2. 400ms 窗、100ms 步长切片，算每块的均方能量；
3. 绝对门限 -70 LUFS、相对门限 -10LU，两层门控后求积分响度；
4. 换算增益并归一，最后用峰值天花板兜底（防止削波）。

参考：ITU-R BS.1770-4 (2015)，EBU R128。
"""

from __future__ import annotations

import math

import numpy as np


#: BS.1770 在 48kHz 下的两级滤波系数（规范原文，非近似）
_SHELF_B48 = (1.53512485958697, -2.69169618940638, 1.19839281085285)
_SHELF_A48 = (1.0, -1.69065929318241, 0.73248077421585)
_HP_B48 = (1.0, -2.0, 1.0)
_HP_A48 = (1.0, -1.99004745483398, 0.99007225036621)

ABSOLUTE_GATE_LUFS = -70.0
RELATIVE_GATE_LU = -10.0
BLOCK_SEC = 0.4
STEP_SEC = 0.1


def _rbj_shelf_high(fs: float, gain_db: float = 4.0, fc: float = 1500.0,
                    q: float = 0.7071752) -> tuple[tuple, tuple]:
    """非 48k 采样率时的近似：RBJ 高架滤波器（+4dB 抬高频）。"""
    a = 10 ** (gain_db / 40.0)
    w0 = 2 * math.pi * fc / fs
    cos_w, sin_w = math.cos(w0), math.sin(w0)
    alpha = sin_w / (2 * q)
    beta = 2 * math.sqrt(a) * alpha
    b0 = a * ((a + 1) + (a - 1) * cos_w + beta)
    b1 = -2 * a * ((a - 1) + (a + 1) * cos_w)
    b2 = a * ((a + 1) + (a - 1) * cos_w - beta)
    a0 = (a + 1) - (a - 1) * cos_w + beta
    a1 = 2 * ((a - 1) - (a + 1) * cos_w)
    a2 = (a + 1) - (a - 1) * cos_w - beta
    return (b0 / a0, b1 / a0, b2 / a0), (1.0, a1 / a0, a2 / a0)


def _rbj_highpass(fs: float, fc: float = 38.0, q: float = 0.5) -> tuple[tuple, tuple]:
    w0 = 2 * math.pi * fc / fs
    cos_w, sin_w = math.cos(w0), math.sin(w0)
    alpha = sin_w / (2 * q)
    b0 = (1 + cos_w) / 2
    b1 = -(1 + cos_w)
    b2 = (1 + cos_w) / 2
    a0 = 1 + alpha
    a1 = -2 * cos_w
    a2 = 1 - alpha
    return (b0 / a0, b1 / a0, b2 / a0), (1.0, a1 / a0, a2 / a0)


def _biquad(x: np.ndarray, b: tuple, a: tuple) -> np.ndarray:
    """直接 II 型转置，逐样本递推（音频长度几秒，纯 Python 也够快）。"""
    b0, b1, b2 = b
    _, a1, a2 = a
    y = np.empty_like(x)
    x1 = x2 = y1 = y2 = 0.0
    for i in range(x.shape[0]):
        v = x[i]
        out = b0 * v + b1 * x1 + b2 * x2 - a1 * y1 - a2 * y2
        x2, x1 = x1, v
        y2, y1 = y1, out
        y[i] = out
    return y


def _k_weight(x: np.ndarray, fs: int) -> np.ndarray:
    if int(fs) == 48000:
        sb, sa = _SHELF_B48, _SHELF_A48
        hb, ha = _HP_B48, _HP_A48
    else:
        sb, sa = _rbj_shelf_high(float(fs))
        hb, ha = _rbj_highpass(float(fs))
    return _biquad(_biquad(x, sb, sa), hb, ha)


def integrated_lufs(mono: np.ndarray, fs: int) -> float:
    """按 BS.1770 算积分响度（LUFS）。样本太短或全静音返回 -inf。"""
    x = np.asarray(mono, dtype=np.float64).reshape(-1)
    if x.size < int(fs * BLOCK_SEC):
        return float('-inf')
    z = _k_weight(x, fs)
    block = int(round(fs * BLOCK_SEC))
    step = max(1, int(round(fs * STEP_SEC)))
    if z.size < block:
        return float('-inf')
    n = 1 + (z.size - block) // step
    # 用累计和一次性算所有窗的均方，避免 Python 循环切片
    csum = np.concatenate(([0.0], np.cumsum(z * z)))
    starts = np.arange(n) * step
    means = (csum[starts + block] - csum[starts]) / float(block)
    if not np.any(means > 0):
        return float('-inf')

    def _lufs_from(ms: np.ndarray) -> float:
        return -0.691 + 10.0 * math.log10(float(np.mean(ms)))

    # 1) 绝对门控 -70 LUFS
    keep = means > 10 ** ((-70.0 + 0.691) / 10.0)
    if not np.any(keep):
        return float('-inf')
    # 2) 相对门控：以过绝对门限部分的平均能量 -10LU 为界
    rel = _lufs_from(means[keep]) + RELATIVE_GATE_LU
    keep = keep & (means > 10 ** ((rel + 0.691) / 10.0))
    if not np.any(keep):
        return float('-inf')
    return _lufs_from(means[keep])


def _soft_limit(y: np.ndarray, ceiling: float, knee_ratio: float = 0.6) -> np.ndarray:
    """软限幅：低于拐点原样通过，超过拐点用 tanh 平滑压到 ceiling 以内。

    直接按比例缩放会把响度一起压下去（一轮轮拉不上去），而削波会破音。
    软限幅只动峰值附近那一小截，语音上听不出来，却能让 LUFS 真的到目标。
    """
    knee = float(ceiling) * float(knee_ratio)
    span = max(1e-6, float(ceiling) - knee)
    a = np.abs(y)
    over = a > knee
    if not np.any(over):
        return y
    out = np.array(y, dtype=np.float32, copy=True)
    sign = np.sign(out[over])
    out[over] = sign * (knee + span * np.tanh((a[over] - knee) / span))
    return out


def flatten_dynamics(y: np.ndarray, fs: int, hop: float = 0.1,
                     max_cut_db: float = 6.0, smooth_frames: int = 3,
                     floor_db: float = -45.0) -> tuple[np.ndarray, dict]:
    """压平句内动态：只削弱「突然变响」的段落，不抬静音。

    背景：整体 LUFS 归一化只保证「每句之间」一样响，句子里若有后段突然拔高
    （TTS 常见），听感仍是「前面正常、后面轰」。这里按 100ms 包络算缺口，
    gain 永远 ≤0（不放大），再平滑成几百毫秒的缓变曲线，避免机械感。
    """
    x = np.asarray(y, dtype=np.float32).reshape(-1)
    info = {'frames': 0, 'max_cut_db': 0.0, 'target_db': 0.0}
    if x.size < fs // 5:
        return x, info
    n = max(1, int(hop * fs))
    cnt = max(1, 1 + (x.size - n) // n)
    starts = np.arange(cnt) * n
    csum = np.concatenate(([0.0], np.cumsum(np.square(x, dtype=np.float64))))
    means = (csum[starts + n] - csum[starts]) / float(n)
    env = 10.0 * np.log10(np.maximum(means, 1e-12))
    voiced = env > floor_db
    info['frames'] = int(cnt)
    if int(voiced.sum()) < 3:
        return x, info
    target = float(np.median(env[voiced]))
    gain = np.zeros_like(env)
    gain[voiced] = np.minimum(0.0, target - env[voiced])
    gain = np.clip(gain, -float(max_cut_db), 0.0)
    k = max(1, int(smooth_frames))
    if k > 1:
        gain = np.convolve(gain, np.ones(k) / k, mode='same')
    centers = (np.arange(cnt) + 0.5) * n
    curve = np.interp(np.arange(x.size), centers, gain)
    out = (x * np.power(10.0, curve / 20.0)).astype(np.float32)
    info['max_cut_db'] = round(float(-gain.min()), 2)
    info['target_db'] = round(target, 2)
    return out, info


def normalize_lufs(mono: np.ndarray, fs: int, target: float = -16.0,
                   peak_ceiling: float = 0.95,
                   tolerance: float = 0.5) -> tuple[np.ndarray, dict]:
    """把整段音频的响度拉到 target LUFS，返回 (处理后波形, 明细)。

    - 偏差 < tolerance 就不动，避免每句都被轻微重采样；
    - 增益限制在 [0.1, 8]，防止极端素材把气声放大成噪声；
    - 超峰用软限幅（不是硬缩放），这样「想变响」不会被天花板吃掉；
    - 每轮拉完重测一次，最多三轮，典型 2 轮收敛到 ±0.5 LU。
    """
    y = np.asarray(mono, dtype=np.float32).reshape(-1)
    before = integrated_lufs(y, fs)
    info = {'lufs_before': round(before, 2), 'target': target, 'gain_db': 0.0,
            'passes': 0, 'peak_limited': False}
    if not math.isfinite(before):
        info['skipped'] = 'silent'
        return y, info
    if abs(target - before) < tolerance:
        info['skipped'] = 'within_tolerance'
        info['lufs_after'] = round(before, 2)
        return y, info

    total_db = 0.0
    for _ in range(3):
        cur = integrated_lufs(y, fs)
        if not math.isfinite(cur):
            break
        delta = target - cur
        if abs(delta) < tolerance:
            break
        gain = min(8.0, max(0.1, 10 ** (delta / 20.0)))
        y = (y * gain).astype(np.float32)
        total_db += 20.0 * math.log10(gain)
        if float(np.max(np.abs(y))) > peak_ceiling:
            y = _soft_limit(y, peak_ceiling)
            info['peak_limited'] = True
        info['passes'] += 1
    # 兜底：软限幅理论上不会超，但浮点误差下再夹一次
    peak = float(np.max(np.abs(y))) if y.size else 0.0
    if peak > 0.995:
        y = (y * (0.995 / peak)).astype(np.float32)
    info['gain_db'] = round(total_db, 2)
    info['lufs_after'] = round(integrated_lufs(y, fs), 2)
    return y, info
