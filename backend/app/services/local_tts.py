"""本地 TTS 桥：把 VoxCPM 2.0 拉成一个常驻子进程用。

为什么是子进程而不是 import：voxcpm 只装在 `env-voxcpm`（Python 3.10 + 自己那份
torch），后端跑在 anaconda 3.12 上，两套 torch 不能同进程共存。于是约定一个
**行协议**：后端往 stdin 写一行 JSON，worker 合成完往 stdout 写一行 JSON。

模型只加载一次（加载要几十秒到几分钟），之后每次合成只是一次前向。合成是串行的
——4GB 显卡同时跑两路一定爆，而且语音天然是一句接一句，不需要并行。
"""
from __future__ import annotations

import json
import subprocess
import threading
import time
from pathlib import Path

from app.config import PROJ_DIR

#: voxcpm 的独立环境（含它自己的 torch/torchaudio）
VENV_PY = PROJ_DIR / 'env-voxcpm' / 'Scripts' / 'python.exe'
WORKER = PROJ_DIR / 'tools' / 'voxcpm_tts.py'
MODEL_DIR = PROJ_DIR / 'models' / 'voxcpm2'
OUT_DIR = PROJ_DIR / 'out' / 'local_tts'

_LOCK = threading.Lock()
_PROC: subprocess.Popen | None = None
_READY_INFO: dict = {}
_LAST_ERROR = ''


def available() -> bool:
    """三样齐了才算可用：独立环境、worker 脚本、权重目录。"""
    return VENV_PY.is_file() and WORKER.is_file() and MODEL_DIR.is_dir()


def status() -> dict:
    return {
        'available': available(),
        'running': _PROC is not None and _PROC.poll() is None,
        'venv': str(VENV_PY) if VENV_PY.is_file() else '',
        'model_dir': str(MODEL_DIR) if MODEL_DIR.is_dir() else '',
        'sample_rate': _READY_INFO.get('sample_rate', 0),
        'device': _READY_INFO.get('device', ''),
        'error': _LAST_ERROR,
    }


def _start(device: str = 'cpu') -> subprocess.Popen:
    global _PROC, _READY_INFO, _LAST_ERROR
    if _PROC is not None and _PROC.poll() is None:
        return _PROC
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    _PROC = subprocess.Popen(
        [str(VENV_PY), str(WORKER), '--model', str(MODEL_DIR), '--device', device],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        text=True, encoding='utf-8', bufsize=1,
        cwd=str(PROJ_DIR),
        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
    )
    line = _PROC.stdout.readline() if _PROC.stdout else ''
    try:
        hello = json.loads(line)
    except Exception:  # noqa: BLE001
        hello = {'ok': False, 'error': f'worker 没打招呼：{line[:200]}'}
    if not hello.get('ok'):
        _LAST_ERROR = str(hello.get('error') or '子进程启动失败')
        raise RuntimeError(_LAST_ERROR)
    _READY_INFO = hello
    _LAST_ERROR = ''
    return _PROC


def stop() -> None:
    global _PROC
    if _PROC is not None:
        try:
            _PROC.stdin.close()          # type: ignore[union-attr]
        except Exception:  # noqa: BLE001
            pass
        try:
            _PROC.terminate()
            _PROC.wait(timeout=8)
        except Exception:  # noqa: BLE001
            try:
                _PROC.kill()
            except Exception:  # noqa: BLE001
                pass
        _PROC = None


def speak_wav(text: str, ref_wav: str | Path | None = None,
              ref_text: str = '', device: str = 'cpu',
              steps: int = 10, timeout: float = 600) -> tuple[bytes, dict]:
    """合成一句话，返回 (wav 字节, 元信息)。

    ref_wav 给了就走「音色参考」——这是 VoxCPM 的零样本复刻入口，
    参考音频 5~15 秒、尽量干净；不给就是模型自己的默认音色。
    """
    if not available():
        raise RuntimeError('本地 VoxCPM 未安装：缺少 env-voxcpm 或 models/voxcpm2')
    text = (text or '').strip()
    if not text:
        raise RuntimeError('空文本不合成')

    with _LOCK:
        proc = _start(device)
        out = OUT_DIR / f'tts_{int(time.time() * 1000)}.wav'
        req = {'text': text, 'out': str(out), 'steps': steps}
        if ref_wav and Path(ref_wav).is_file():
            req['prompt'] = str(ref_wav)
            if ref_text:
                req['prompt_text'] = ref_text

        t0 = time.time()
        try:
            proc.stdin.write(json.dumps(req, ensure_ascii=False) + '\n')  # type: ignore[union-attr]
            proc.stdin.flush()                                            # type: ignore[union-attr]
        except Exception as exc:  # noqa: BLE001
            stop()
            raise RuntimeError(f'和本地语音进程失联：{exc}') from exc

        line = ''
        deadline = time.time() + timeout
        while time.time() < deadline:
            line = proc.stdout.readline() if proc.stdout else ''
            if line:
                break
            if proc.poll() is not None:
                break
            time.sleep(0.05)
        if not line:
            stop()
            raise RuntimeError('本地语音进程没有回话（可能显存不足被杀）')

        try:
            res = json.loads(line)
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(f'本地语音回包解析失败：{line[:200]}') from exc
        if not res.get('ok'):
            raise RuntimeError(str(res.get('error') or '本地合成失败'))

        data = Path(res['wav']).read_bytes()
        meta = {
            'engine': 'voxcpm2',
            'cached': False,
            'duration': res.get('seconds', 0),
            'sample_rate': res.get('sample_rate', 0),
            'elapsed': round(time.time() - t0, 2),
            'device': device,
        }
        return data, meta
