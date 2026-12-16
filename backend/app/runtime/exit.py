"""进程退出信号。

桌面版（Electron）关闭时先调 `/api/system/shutdown`，这里置位，
`serve.py` 里的看门狗把它翻译成 `server.should_exit = True` —— 走 uvicorn
的正常退出流程（关闭 lifespan、落盘 SQLite），而不是直接 taskkill。
"""
from __future__ import annotations

import threading

_EVENT = threading.Event()


def request_exit(reason: str = '') -> None:
    _EVENT.set()


def exiting() -> bool:
    return _EVENT.is_set()


def wait(timeout: float | None = None) -> bool:
    return _EVENT.wait(timeout)
