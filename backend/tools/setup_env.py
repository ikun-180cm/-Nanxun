"""GPU/CUDA 环境检测 + torch 版本建议（分发安装包首次启动调用）。

设计原则：
1. 检测失败一律降级 CPU——绝不让环境探测挡住应用启动；
2. 只输出 JSON，不做安装动作（安装由调用方按建议执行）；
3. 无第三方依赖，只用标准库 + subprocess。

用法：
    python tools/setup_env.py            # 人读输出
    python tools/setup_env.py --json     # 机器读（JSON）

输出字段：
    has_nvidia, driver_version, cuda_available, max_cuda,
    torch_current, torch_recommend, action, mirrors
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys

# 驱动版本 → 支持的最高 CUDA（NVIDIA 官方对应关系，取常用档）
_DRIVER_CUDA = [
    (525, '12.0'), (530, '12.1'), (535, '12.2'), (545, '12.3'),
    (550, '12.4'), (555, '12.5'), (560, '12.6'), (565, '12.7'),
]

PYPI_MIRRORS = [
    'https://mirrors.aliyun.com/pypi/simple/',
    'https://pypi.tuna.tsinghua.edu.cn/simple',
]
CUDA_INDEX = 'https://download.pytorch.org/whl'


def _run(cmd: list[str], timeout: float = 6.0) -> str:
    try:
        out = subprocess.run(cmd, capture_output=True, text=True,
                             timeout=timeout, check=False)
        return (out.stdout or '') + (out.stderr or '')
    except Exception:  # noqa: BLE001
        return ''


def detect_gpu() -> dict:
    result = {
        'has_nvidia': False,
        'driver_version': '',
        'cuda_available': False,
        'torch_current': '',
        'torch_recommend': 'cpu',
        'max_cuda': '',
        'action': 'use_cpu',
        'reason': '',
        'mirrors': {'pypi': PYPI_MIRRORS, 'cuda': CUDA_INDEX},
    }

    # 1) 当前 torch 版本（只读取元信息，不 import 大依赖）
    try:
        import importlib.metadata as md
        result['torch_current'] = md.version('torch')
    except Exception:  # noqa: BLE001
        pass

    # 2) nvidia-smi
    if not shutil.which('nvidia-smi'):
        result['reason'] = '未找到 nvidia-smi，按 CPU 处理'
        return result
    result['has_nvidia'] = True
    smi = _run(['nvidia-smi', '--query-gpu=name,driver_version',
                '--format=csv,noheader'])
    m = re.search(r'(\d{2,3})\.(\d+)', smi)
    if m:
        result['driver_version'] = m.group(0)

    # 3) 驱动 → 最高 CUDA
    try:
        major = int(m.group(1)) if m else 0
        for ver, cuda in _DRIVER_CUDA:
            if major >= ver:
                result['max_cuda'] = cuda
        if not result['max_cuda']:
            result['max_cuda'] = '11.8' if major >= 520 else ''
    except Exception:  # noqa: BLE001
        pass

    # 4) torch.cuda.is_available() 真实验证（驱动是否够新）
    try:
        code = ("import torch,json;print(json.dumps({"
                "'ok':bool(torch.cuda.is_available()),"
                "'ver':str(torch.version.cuda or '')}))")
        out = _run([sys.executable, '-c', code], timeout=20.0)
        info = json.loads(out.strip().splitlines()[-1])
        result['cuda_available'] = bool(info.get('ok'))
    except Exception:  # noqa: BLE001
        result['reason'] = 'CUDA 可用性检测失败，按 CPU 处理'

    # 5) 决策
    if result['cuda_available'] and result['max_cuda']:
        cu = result['max_cuda'].replace('.', '')
        result['torch_recommend'] = f'cu{cu}'
        result['action'] = 'upgrade_cuda_optional'
        result['reason'] = f'检测到 CUDA {result["max_cuda"]}，可选用 GPU 版加速'
    else:
        result['action'] = 'use_cpu'
        result['torch_recommend'] = 'cpu'
        if not result['reason']:
            result['reason'] = '无可用 CUDA，使用 CPU 版 torch'

    return result


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument('--json', action='store_true', help='输出 JSON')
    args = ap.parse_args()
    info = detect_gpu()
    if args.json:
        print(json.dumps(info, ensure_ascii=False, indent=2))
        return
    print('=== 南熏集 · 环境检测 ===')
    print(f"NVIDIA 显卡: {'是' if info['has_nvidia'] else '否'}")
    print(f"驱动版本: {info['driver_version'] or '未知'}")
    print(f"CUDA 可用: {'是' if info['cuda_available'] else '否'}")
    print(f"当前 torch: {info['torch_current'] or '未安装'}")
    print(f"建议版本: {info['torch_recommend']}")
    print(f"处理方式: {info['action']}")
    print(f"说明: {info['reason']}")


if __name__ == '__main__':
    main()
