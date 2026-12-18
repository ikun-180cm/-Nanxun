"""按本机 GPU 情况，安装匹配的 torch（安装包首次运行时调用）。

设计：
- 复用 setup_env.detect_gpu() 的探测结果（有 NVIDIA + 可用 CUDA → 装 CUDA 版；
  否则装 CPU 版），避免把 4GB 的 CUDA torch 打进安装包。
- 版本与开发基线对齐（2.3.1）；torchvision / torchaudio 一起装，保证功能一致。
- 国内镜像优先，失败退回官方源；pip 自带缓存 + 重试，中断后重跑会续用缓存。
- 装完 import 验证，输出 JSON 供调用方判断。

用法：
    python tools/install_torch.py --check          # 只检查当前状态（JSON）
    python tools/install_torch.py --yes            # 探测 + 安装（非交互）
    python tools/install_torch.py --yes --python P # 指定目标 python（包内 envs/py312/python.exe）
    python tools/install_torch.py --yes --force    # 已装也重装（版本不符时用）
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from setup_env import detect_gpu  # noqa: E402

# 与开发版基线一致
TORCH_VER = '2.3.1'
TV_VER = '0.18.1'       # torch 2.3.1 对应 torchvision
TA_VER = '2.3.1'        # torchaudio
PYTORCH_INDEX = 'https://download.pytorch.org/whl'
# CPU 版源：官方 download.pytorch.org/whl/cpu（实测可达 200）。
# 原来的阿里云 mirrors.aliyun.com/pytorch-wheels/cpu 路径已失效（/torch/ 404/502），
# 导致安装必失败、bootstrap 却标记 done，torch 永远装不上。
# 注意：不要改用普通 PyPI 镜像——那边 torch 2.3.1 的 win wheel 带 CUDA 依赖
# （nvidia-* 数 GB），跟「CPU 版小体积」的设计目标冲突。
CPU_INDEX = 'https://download.pytorch.org/whl/cpu'


def _run(cmd: list[str], timeout: float | None = None) -> tuple[int, str]:
    try:
        p = subprocess.run(cmd, capture_output=True, text=True,
                           timeout=timeout, encoding='utf-8', errors='replace')
        return p.returncode, (p.stdout or '') + (p.stderr or '')
    except subprocess.TimeoutExpired as exc:
        return 124, str(exc)
    except FileNotFoundError as exc:
        return 127, str(exc)


def _torch_status(python: str) -> dict:
    code, out = _run([python, '-c',
        'import torch,json; print(json.dumps({"v":torch.__version__,"cuda":torch.cuda.is_available()}))'],
        timeout=30)
    if code == 0:
        try:
            return json.loads(out.strip().splitlines()[-1])
        except Exception:
            return {'raw': out.strip()[:200]}
    return {'missing': True}


def plan(python: str) -> dict:
    """探测 GPU + 当前 torch 状态，给出安装计划（不执行）。"""
    gpu = detect_gpu()
    cur = _torch_status(python)
    rec = gpu.get('torch_recommend') or 'cpu'
    # torch 2.3.1 官方只发布 cu118 / cu121 wheels；驱动支持更高版本时
    # 也要 clamp 到 torch 支持的最高档，否则 pip 找不到对应 wheel。
    SUPPORTED_CUDA = ('cu121', 'cu118')
    cuda = rec.startswith('cu')
    if cuda:
        if rec not in SUPPORTED_CUDA:
            rec = SUPPORTED_CUDA[0]  # clamp 到 2.3.1 支持的最高 CUDA
        idx = f'{PYTORCH_INDEX}/{rec}'
        pkg_ver = f'{TORCH_VER}+{rec}'
        tvv = f'{TV_VER}+{rec}'
        tav = f'{TA_VER}+{rec}'
    else:
        idx = CPU_INDEX
        pkg_ver = TORCH_VER
        tvv = TV_VER
        tav = TA_VER
    need = bool(cur.get('missing')) or not str(cur.get('v', '')).startswith(TORCH_VER)
    return {
        'python': python,
        'gpu': gpu,
        'current': cur,
        'target': pkg_ver,
        'index': idx,
        'need_install': need,
        'packages': [
            f'torch=={pkg_ver}',
            f'torchvision=={tvv}',
            f'torchaudio=={tav}',
        ],
        'reason': ('GPU+Cuda 可用，装 CUDA 版' if cuda else '无可用 CUDA，装 CPU 版'),
    }


def install(python: str, p: dict, force: bool = False) -> dict:
    if not p['need_install'] and not force:
        return {'ok': True, 'skipped': True, 'current': p['current']}
    cmd = [python, '-m', 'pip', 'install', '--disable-pip-version-check',
           '--timeout', '60', '--retries', '5',
           '--index-url', p['index']]
    # 官方 pytorch 源需要额外信任主机（部分镜像自签）
    if p['index'].startswith(PYTORCH_INDEX):
        cmd += ['--trusted-host', 'download.pytorch.org']
    else:
        host = p['index'].split('//')[1].split('/')[0]
        cmd += ['--trusted-host', host]
    cmd += p['packages']
    print(f'[torch] 安装目标: {p["target"]}  源: {p["index"]}', flush=True)
    print(f'[torch] 命令: {" ".join(cmd)}', flush=True)
    code, out = _run(cmd, timeout=7200)
    tail = '\n'.join(out.strip().splitlines()[-15:])
    print(tail, flush=True)
    if code != 0:
        # 国内镜像失败 → 退回官方源重试一次
        fallback = [python, '-m', 'pip', 'install', '--disable-pip-version-check',
                    '--timeout', '60', '--retries', '3',
                    '--index-url', f'{PYTORCH_INDEX}/cpu' if 'cpu' in p['index']
                    else p['index']]
        if p['index'].startswith(PYTORCH_INDEX):
            fallback += ['--trusted-host', 'download.pytorch.org']
        fallback += p['packages']
        print('[torch] 镜像失败，退回官方源重试', flush=True)
        code2, out2 = _run(fallback, timeout=7200)
        if code2 != 0:
            return {'ok': False, 'error': (out + out2)[-1000:], 'exit': code2}
    after = _torch_status(python)
    ok = not after.get('missing')
    return {'ok': ok, 'after': after, 'target': p['target'], 'index': p['index']}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument('--check', action='store_true', help='只输出状态与计划')
    ap.add_argument('--yes', action='store_true', help='执行安装')
    ap.add_argument('--force', action='store_true', help='已装也重装')
    ap.add_argument('--python', default=str(HERE.parent / 'envs' / 'py312' / 'python.exe'),
                    help='目标 python（默认包内 envs/py312/python.exe）')
    args = ap.parse_args()

    if not Path(args.python).exists():
        print(json.dumps({'ok': False, 'error': f'python 不存在: {args.python}'}, ensure_ascii=False))
        return
    p = plan(args.python)
    if args.check:
        print(json.dumps(p, ensure_ascii=False, indent=2))
        return
    if not args.yes:
        print(json.dumps({'ok': False, 'error': '需 --yes 确认安装，或 --check 只看计划'},
                         ensure_ascii=False))
        return
    res = install(args.python, p, force=args.force)
    print(json.dumps(res, ensure_ascii=False), flush=True)


if __name__ == '__main__':
    main()
