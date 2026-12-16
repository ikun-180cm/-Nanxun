"""进程内后台任务调度：让重活在 uvicorn 里跑，但不挡住任何请求。

为什么不用 celery / rq / apscheduler
-----------------------------------
本机没有 Redis，也不允许为这个功能加依赖。导入与蒸馏的使用频率是「用户点了才有」，
一个 2 线程的池子就够，进程重启后靠数据库里的阶段记录续跑（见 pipeline.recover_orphans）。

两条铁律
--------
1. **任务绝不能跑在事件循环线程上。** pymysql 是同步驱动，一次 200ms 的查询就能
   把事件循环卡住 200ms —— 期间前端轮询进度的请求全部排队，表现就是「进度条不动」。
   所以每个任务在自己线程里用 `asyncio.run` 起一个独立事件循环：
   同步的 DB 调用和在那个循环里跑的 httpx 请求互不干扰。
2. **进程重启后的 running 任务是僵尸。** 内存里的任务已经没了，数据库还写着 running，
   前端刷新就是永远转圈。pipeline.recover_orphans() 在 lifespan 里把它们标成 failed，
   并保留 failed_stage 供重试。
"""
from __future__ import annotations

import asyncio
import inspect
import threading
import time
import traceback
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any

#: 同时跑几个重活。OCR 主要是网络等待（大模型视觉），蒸馏主要是网络等待，
#: 2 个足够，再多也只是抢同一份带宽和同一台机器的 CPU。
MAX_WORKERS = 2


class TaskCancelled(Exception):
    """用户取消，或进程准备退出。流水线捕获它，把任务标成 cancelled。"""


@dataclass
class BackgroundTask:
    """一个在跑的活。流水线拿它当「取消令牌 + 名字」用。"""

    key: str                      # 去重键，例：f'import:{job_id}'
    kind: str                     # import / distill
    label: str = ''
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    error: str = ''
    meta: dict[str, Any] = field(default_factory=dict)
    cancel_event: threading.Event = field(default_factory=threading.Event)

    @property
    def cancelled(self) -> bool:
        return self.cancel_event.is_set()

    @property
    def elapsed(self) -> float:
        return round((self.finished_at or time.time()) - self.started_at, 1)

    def check(self) -> None:
        """在每个耗时步骤之间调一次：用户点了取消就立刻刹车。"""
        if self.cancel_event.is_set():
            raise TaskCancelled('任务已取消')

    def to_dict(self) -> dict[str, Any]:
        return {
            'key': self.key, 'kind': self.kind, 'label': self.label,
            'elapsed': self.elapsed, 'error': self.error,
            'running': self.finished_at is None,
        }


_pool: ThreadPoolExecutor | None = None
_pool_lock = threading.Lock()
_active: dict[str, BackgroundTask] = {}
_active_lock = threading.Lock()


def _get_pool() -> ThreadPoolExecutor:
    global _pool
    with _pool_lock:
        if _pool is None:
            _pool = ThreadPoolExecutor(max_workers=MAX_WORKERS,
                                       thread_name_prefix='bg-task')
        return _pool


def submit(key: str, kind: str, fn: Callable[[BackgroundTask], Any], *,
           label: str = '') -> BackgroundTask | None:
    """提交一个后台任务。同一个 key 已经在跑时返回 None（幂等，防连点）。

    fn 可以是普通函数，也可以是 async 函数；async 的会在工作线程里用
    独立事件循环执行，不会碰到主循环。
    """
    with _active_lock:
        if key in _active:
            return None
        task = BackgroundTask(key=key, kind=kind, label=label or key)
        _active[key] = task

    def _runner() -> None:
        try:
            if inspect.iscoroutinefunction(fn):
                asyncio.run(fn(task))
            else:
                result = fn(task)
                if inspect.isawaitable(result):
                    asyncio.run(result)
        except TaskCancelled as exc:
            task.error = str(exc)
        except Exception as exc:  # noqa: BLE001 —— 后台任务不能把异常丢给没人接的 Future
            task.error = f'{type(exc).__name__}: {exc}'
            print(f'[task] {key} 失败：{task.error}', flush=True)
            traceback.print_exc()
        finally:
            task.finished_at = time.time()
            with _active_lock:
                _active.pop(key, None)

    try:
        _get_pool().submit(_runner)
    except RuntimeError:
        # 池子已关闭（应用正在退出），不算错误
        with _active_lock:
            _active.pop(key, None)
        return None
    return task


def cancel(key: str) -> bool:
    """请求取消。只是置标志位，真正的刹车点在流水线的 check() 调用处。"""
    with _active_lock:
        task = _active.get(key)
    if not task:
        return False
    task.cancel_event.set()
    return True


def is_running(key: str) -> bool:
    with _active_lock:
        return key in _active


def get(key: str) -> BackgroundTask | None:
    with _active_lock:
        return _active.get(key)


def snapshot() -> list[dict[str, Any]]:
    with _active_lock:
        return [t.to_dict() for t in _active.values()]


def wait_idle(timeout: float = 60.0) -> bool:
    """等所有任务结束（测试与优雅退出用）。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        with _active_lock:
            if not _active:
                return True
        time.sleep(0.1)
    return False


def shutdown(cancel_all: bool = True) -> None:
    """应用退出：先请求取消，再关池子。不等长任务，uvicorn 不该被我们拖着。"""
    global _pool
    if cancel_all:
        with _active_lock:
            for task in _active.values():
                task.cancel_event.set()
    with _pool_lock:
        pool, _pool = _pool, None
    if pool is not None:
        pool.shutdown(wait=False, cancel_futures=True)
