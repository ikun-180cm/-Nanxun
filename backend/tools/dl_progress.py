"""单行下载进度显示（不刷屏）。

替代 modelscope 内部 tqdm（非 TTY 下 leave=True 会逐行堆积刷屏）。
用 \\r 回车覆盖同一行 + 百分比/时间节流，整个下载任务只占一行。

显示格式：
    model.safetensors  33%|████████░░░░░░|  745M/2.27G  [01:37<02:46, 9.17MB/s]
    ^下载物名称        ^百分制 ^进度条     ^当前/总量   ^已用<预计  ^速度

用法：
    from dl_progress import SingleLineCallback, finish
    snapshot_download(..., progress_callbacks=[SingleLineCallback])
    finish()   # 任务结束收尾换行
"""
from __future__ import annotations

import sys
import time
from contextlib import contextmanager

try:
    from modelscope_hub._download import ProgressCallback
except ImportError:  # 老版本 modelscope 兜底
    class ProgressCallback:  # type: ignore
        def __init__(self, filename: str, file_size: int):
            self.filename, self.file_size = filename, file_size
        def update(self, size: int) -> None:
            pass
        def end(self) -> None:
            pass


class _Screen:
    """全局单行屏幕：所有文件共享一行，保证不刷屏。"""
    def __init__(self) -> None:
        self.last_line = ''
        self.last_draw = 0.0
        self.active = False

    def draw(self, line: str, *, force: bool = False) -> None:
        now = time.time()
        if line == self.last_line:
            return
        if not force and now - self.last_draw < 0.15:
            return
        self.last_line, self.last_draw = line, now
        pad = max(0, len(self.last_line) - len(line))
        try:
            sys.stdout.write('\r' + line + ' ' * pad)
            sys.stdout.flush()
        except Exception:
            pass
        self.active = True

    def newline(self) -> None:
        if self.active:
            try:
                sys.stdout.write('\n')
                sys.stdout.flush()
            except Exception:
                pass
            self.active, self.last_line = False, ''


_SCREEN = _Screen()


def _human(n: float) -> str:
    for unit in ('B', 'K', 'M', 'G', 'T'):
        if abs(n) < 1024 or unit == 'T':
            if unit == 'B':
                return f'{int(n)}B'
            # 容量保留 1 位小数（2.27G 而非 2G），速度取整
            return f'{n:.1f}{unit}' if n < 100 else f'{n:.0f}{unit}'
        n /= 1024
    return f'{int(n)}B'


def _hms(sec: float) -> str:
    s = max(0, int(sec))
    h, rem = divmod(s, 3600)
    m, ss = divmod(rem, 60)
    return f'{h}:{m:02d}:{ss:02d}' if h else f'{m:02d}:{ss:02d}'


class SingleLineCallback(ProgressCallback):
    """传给 snapshot_download 的进度回调：每文件一实例，共享全局单行。"""

    def __init__(self, filename: str, file_size: int):
        super().__init__(filename, file_size)
        self.done = 0
        self.t0 = time.time()

    def update(self, size: int) -> None:
        self.done += size
        elapsed = max(time.time() - self.t0, 1e-6)
        total = max(self.file_size, 1)
        pct = min(100, int(self.done * 100 / total))
        speed = self.done / elapsed if elapsed > 0 else 0.0
        remain = (total - self.done) / speed if speed > 0 else 0.0
        filled = pct // 2  # 50 格
        bar = '█' * filled + '░' * (50 - filled)
        name = self.filename.split('/')[-1].split('\\')[-1]
        line = (f'{name}  {pct:3d}%|{bar}|  {_human(self.done)}/{_human(total)}  '
                f'[{_hms(elapsed)}<{_hms(remain)}, {_human(speed)}/s]')
        _SCREEN.draw(line)

    def end(self) -> None:
        # 单文件完成不换行（多文件共享一行），由 finish() 统一收尾
        pass


def finish() -> None:
    """整个下载任务结束后调用，收尾换行。"""
    _SCREEN.newline()


class _QuietTqdm:
    """静默 tqdm 替身：支持 with / update / close，但零输出。"""

    def __init__(self, *args, **kwargs):
        pass

    def update(self, *args, **kwargs) -> None:
        pass

    def close(self) -> None:
        pass

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def set_description(self, *args, **kwargs) -> None:
        pass


@contextmanager
def quiet_modelscope_tqdm():
    """临时屏蔽 modelscope 内部所有 tqdm 输出（文件级 + 字节级）。

    modelscope 的 snapshot_download 内部硬编码了两处 tqdm，无 disable 参数；
    它们在输出被捕获时会逐行堆积刷屏。这里在调用期间把 tqdm 换成静默替身，
    进度改由 SingleLineCallback 统一单行显示。退出后自动还原，不影响全局。
    """
    patches = []
    try:
        import tqdm as _tqdm_mod
        patches.append((_tqdm_mod, 'tqdm', _tqdm_mod.tqdm))
        _tqdm_mod.tqdm = _QuietTqdm
        for modname in ('modelscope_hub._download', 'modelscope_hub._upload'):
            try:
                mod = __import__(modname, fromlist=['tqdm'])
                if hasattr(mod, 'tqdm'):
                    patches.append((mod, 'tqdm', mod.tqdm))
                    mod.tqdm = _QuietTqdm
            except ImportError:
                pass
        yield
    finally:
        for mod, attr, original in reversed(patches):
            setattr(mod, attr, original)
