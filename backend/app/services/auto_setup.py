"""首次启动自动下载（分发路线C · 安装向导勾选的资源）。

链路：
  NSIS 安装向导勾选页 → 写 runtime/download_pref.json（core / full / none）
  → 应用首次启动、后端就绪 → 本模块读偏好
  → 若模型未齐且偏好不是 none，后台跑 tools/fetch_models.py 下载
  → 下载后把 pref 标记 done，避免每次启动都重复触发。

设计原则：
- 完全后台，不阻塞服务启动（线程里跑）；
- 任何异常都吞掉只记日志，绝不让下载失败阻止应用启动；
- 只在「打包分发态」生效（有 pref 文件才动），开发机没有 pref 就什么都不做。
"""
from __future__ import annotations

import json
import subprocess
import sys
import threading
from pathlib import Path

from app.config import BACKEND_DIR

_PREF = BACKEND_DIR / 'runtime' / 'download_pref.json'
_TOOL = BACKEND_DIR / 'tools' / 'fetch_models.py'
_LOG = BACKEND_DIR / 'runtime' / 'auto_setup.log'


def _log(msg: str) -> None:
    line = f'[auto_setup] {msg}'
    print(line, flush=True)
    try:
        _LOG.parent.mkdir(parents=True, exist_ok=True)
        with _LOG.open('a', encoding='utf-8') as fh:
            fh.write(line + '\n')
    except Exception:  # noqa: BLE001
        pass


def _core_missing() -> bool:
    """核心三件套是否缺失。复用 fetch_models --list 的判定。"""
    try:
        out = subprocess.run(
            [sys.executable, str(_TOOL), '--list'],
            capture_output=True, text=True, timeout=30, check=False,
        )
        data = json.loads((out.stdout or '').strip())
        return not all(
            v.get('installed') for v in data.values()
            if isinstance(v, dict) and v.get('core')
        )
    except Exception as exc:  # noqa: BLE001
        _log(f'状态检测失败，保守认为需下载：{type(exc).__name__}: {exc}')
        return True


def _download_worker(tier: str) -> None:
    _log(f'开始后台下载 tier={tier}')
    try:
        with _LOG.open('a', encoding='utf-8') as fh:
            proc = subprocess.Popen(
                [sys.executable, str(_TOOL), tier, '--json'],
                stdout=fh, stderr=subprocess.STDOUT, cwd=str(BACKEND_DIR),
            )
        code = proc.wait(timeout=3600)
        _log(f'下载结束 tier={tier} exit={code}')
        _mark_done(tier, 'ok' if code == 0 else f'exit_{code}')
    except Exception as exc:  # noqa: BLE001
        _log(f'下载异常：{type(exc).__name__}: {exc}')
        _mark_done(tier, 'error')


def _mark_done(tier: str, result: str) -> None:
    try:
        _PREF.write_text(json.dumps({
            'tier': tier, 'status': 'done', 'result': result,
        }, ensure_ascii=False), encoding='utf-8')
    except Exception:  # noqa: BLE001
        pass


def start() -> None:
    """在 lifespan 启动时调用；无偏好文件或 none 则立即返回。"""
    if not _PREF.is_file() or not _TOOL.is_file():
        return
    try:
        pref = json.loads(_PREF.read_text(encoding='utf-8'))
    except Exception as exc:  # noqa: BLE001
        _log(f'读取偏好失败（忽略）：{exc}')
        return
    tier = str(pref.get('tier', 'none')).lower()
    if tier not in ('core', 'full'):
        _log(f'偏好为 {tier}，跳过自动下载')
        return
    if pref.get('status') == 'done':
        _log('偏好已标记 done，跳过')
        return
    if not _core_missing():
        _log('核心模型已齐，跳过自动下载')
        _mark_done(tier, 'already_ready')
        return
    threading.Thread(target=_download_worker, args=(tier,),
                     daemon=True, name='auto-setup').start()
