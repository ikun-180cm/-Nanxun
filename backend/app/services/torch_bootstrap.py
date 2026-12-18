"""首次启动按本机 GPU 情况后台安装 torch（完整分发包专用）。

完整包把 envs/ 一起打进来，但 torch 体积太大（CUDA 版 4GB+）不进包，
改为首次启动时由本模块调 tools/install_torch.py 探测 GPU 后装匹配版本：
有 CUDA → CUDA 版；无 CUDA → CPU 版。

设计原则（与 auto_setup 一致）：
- 完全后台线程，不阻塞服务启动；
- 只在「torch 缺失」时装，装过就不再动（用标记文件防重复）；
- 任何异常都吞掉只记日志，绝不让安装失败阻止应用启动；
- 装完需要重启后端才生效（torch 是进程级 import），日志里提示。
"""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import threading
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[2]
_TOOL = BACKEND_DIR / 'tools' / 'install_torch.py'
_MARK = BACKEND_DIR / 'runtime' / 'torch_setup.json'
_PY = BACKEND_DIR / 'envs' / 'py312' / 'python.exe'


def _log(msg: str) -> None:
    print(f'[torch-bootstrap] {msg}', flush=True)


def _torch_available() -> bool:
    return importlib.util.find_spec('torch') is not None


def install_worker() -> None:
    if not _TOOL.is_file():
        _log(f'找不到安装脚本 {_TOOL}，跳过')
        return
    python = str(_PY) if _PY.is_file() else sys.executable
    cmd = [python, '-u', str(_TOOL), '--yes']
    _log(f'后台安装 torch：{" ".join(cmd)}')
    try:
        with open(BACKEND_DIR / 'runtime' / 'torch_install.log', 'a',
                  encoding='utf-8') as fh:
            fh.write('\n=== install start ===\n')
            proc = subprocess.Popen(cmd, stdout=fh, stderr=subprocess.STDOUT,
                                    cwd=str(BACKEND_DIR))
            code = proc.wait(timeout=7200)
        # 以「能不能 import」为准，不能只看 pip 退出码：
        # pip 可能装到别的 site-packages（尤其换过 python 路径后），
        # 退出码 0 却让本进程依然 import 不到，旧逻辑会误标 done 永久跳过。
        ok = code == 0 and _torch_available()
        _MARK.parent.mkdir(parents=True, exist_ok=True)
        _MARK.write_text(json.dumps({
            'status': 'done' if ok else 'failed',
            'exit': code,
            'need_restart': True,
        }, ensure_ascii=False), encoding='utf-8')
        _log(f'torch 安装结束 exit={code} import_ok={ok}；请重启后端使其生效')
    except Exception as exc:  # noqa: BLE001
        _log(f'安装异常（忽略）：{type(exc).__name__}: {exc}')


def start() -> None:
    """在 lifespan 启动时调用。仅 torch 缺失且未标记完成时才后台装。"""
    if _torch_available():
        _log('torch 已可用，跳过')
        return
    if _MARK.is_file():
        try:
            if json.loads(_MARK.read_text(encoding='utf-8')).get('status') == 'done':
                # 标记说 done 但本进程 import 不到 = 标记失效（常见于换包/换 python 路径）。
                # 清掉标记重试，避免「永远跳过、编码器永远降级」。
                _MARK.unlink(missing_ok=True)
                _log('标记 done 但 torch 仍不可 import：清除标记，重新安装')
        except Exception:  # noqa: BLE001
            pass
    threading.Thread(target=install_worker, daemon=True,
                     name='torch-bootstrap').start()
