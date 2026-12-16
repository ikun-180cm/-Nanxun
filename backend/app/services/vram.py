"""显存探测：决定本地模型能不能跑。

用户定的策略只有一条——**显存 <= 8GB 走云端，> 8GB 才用本地模型**。
这里只做「查清有多少显存」这一件事，不给建议；判断留给调用方。

三条来源依次尝试，前一条失败才走下一条：
1. `nvidia-smi --query-gpu=memory.total --format=csv,noheader,nounits`
   —— 不需要 torch，后端跑在 CPU 环境下也能问出显卡；
2. `torch.cuda.get_device_properties(0).total_memory`
   —— 有些驱动下 nvidia-smi 不在 PATH 里；
3. 都没有 → 返回 0，调用方据此认定「没有可用显卡」。
"""
from __future__ import annotations

import shutil
import subprocess
from functools import lru_cache

#: 本机策略阈值（GB）。超过它才启用本地 TTS / 本地大模型。
LOCAL_VRAM_THRESHOLD_GB = 8.0


@lru_cache(maxsize=1)
def probe() -> dict:
    """返回 {'total_gb': float, 'name': str, 'source': str}。"""
    smi = shutil.which('nvidia-smi')
    if smi:
        try:
            out = subprocess.run(
                [smi, '--query-gpu=memory.total,name', '--format=csv,noheader,nounits'],
                capture_output=True, text=True, timeout=8,
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
            )
            line = (out.stdout or '').strip().splitlines()
            if line:
                parts = [p.strip() for p in line[0].split(',')]
                if len(parts) >= 2 and parts[0].isdigit():
                    return {'total_gb': round(int(parts[0]) / 1024, 1),
                            'name': parts[1], 'source': 'nvidia-smi'}
        except Exception:  # noqa: BLE001
            pass

    try:
        import torch  # 可选依赖，没有也正常

        if torch.cuda.is_available():
            props = torch.cuda.get_device_properties(0)
            return {'total_gb': round(props.total_memory / 1024 ** 3, 1),
                    'name': props.name, 'source': 'torch'}
    except Exception:  # noqa: BLE001
        pass

    return {'total_gb': 0.0, 'name': '', 'source': 'none'}


def total_gb() -> float:
    return float(probe()['total_gb'])


def allow_local(threshold: float = LOCAL_VRAM_THRESHOLD_GB) -> bool:
    """显存够不够跑本地模型。0（没查到）一律按「不够」处理。"""
    return total_gb() > threshold


def route(channel: str = 'tts') -> dict:
    """给界面看的一句话结论。"""
    info = probe()
    enough = info['total_gb'] > LOCAL_VRAM_THRESHOLD_GB
    if not info['name']:
        why = '没有检测到 NVIDIA 显卡，本地模型不启用'
    elif enough:
        why = f"显存 {info['total_gb']}GB > {LOCAL_VRAM_THRESHOLD_GB:g}GB，可以用本地模型"
    else:
        why = f"显存 {info['total_gb']}GB ≤ {LOCAL_VRAM_THRESHOLD_GB:g}GB，走云端"
    return {
        'channel': channel,
        'vram_gb': info['total_gb'],
        'gpu': info['name'],
        'source': info['source'],
        'threshold_gb': LOCAL_VRAM_THRESHOLD_GB,
        'prefer_local': enough,
        'prefer_cloud': not enough,
        'reason': why,
    }
