"""首次启动 / 模型管理 API（分发路线C 用）。

只做三件事：查状态、后台触发下载、读进度。不阻塞对话、不引入新依赖。
下载由 tools/fetch_models.py 子进程执行，进度写 runtime/setup_progress.json。
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from app.api.deps import current_user
from app.config import BACKEND_DIR, PROJ_DIR
from app.models import User

router = APIRouter()

_TOOLS = BACKEND_DIR / 'tools'
_PROGRESS = BACKEND_DIR / 'runtime' / 'setup_progress.json'


class DownloadIn(BaseModel):
    tier: str = 'core'


def _run_tool(name: str, args: list[str], timeout: float = 30.0) -> dict:
    script = _TOOLS / name
    if not script.is_file():
        raise HTTPException(500, f'工具不存在：{script}')
    try:
        out = subprocess.run(
            [sys.executable, str(script)] + args,
            capture_output=True, text=True, timeout=timeout, check=False,
        )
        text = (out.stdout or '').strip()
        if not text:
            return {'error': (out.stderr or '无输出')[:300]}
        # 工具输出是 indent=2 的多行 JSON，必须整体解析；
        # 只在前面夹了非 JSON 日志行时才退而取最后一段。
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            start = text.find('{')
            return json.loads(text[start:]) if start >= 0 else {'error': text[:300]}
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, f'执行失败：{type(exc).__name__}: {exc}') from exc


@router.get('/setup/status')
def setup_status(user: User = Depends(current_user)) -> dict:
    models = _run_tool('fetch_models.py', ['--list']) if (_TOOLS / 'fetch_models.py').is_file() else {}
    gpu = _run_tool('setup_env.py', ['--json']) if (_TOOLS / 'setup_env.py').is_file() else {}
    return {
        'models': models,
        'gpu': gpu,
        'core_ready': all(v.get('installed') for k, v in models.items()
                          if isinstance(v, dict) and v.get('core')),
    }


@router.post('/setup/download')
def setup_download(body: DownloadIn, user: User = Depends(current_user)) -> dict:
    if body.tier not in ('core', 'full'):
        raise HTTPException(400, 'tier 只能是 core 或 full')
    _PROGRESS.parent.mkdir(parents=True, exist_ok=True)
    _PROGRESS.write_text(json.dumps({
        'tier': body.tier, 'status': 'running', 'started_at': __import__('datetime').datetime.now().isoformat(),
    }, ensure_ascii=False), encoding='utf-8')
    # 后台跑，不阻塞 API；进度由 download 脚本自己扫目录/后续可扩展
    log = _PROGRESS.with_suffix('.log')
    cmd = [sys.executable, str(_TOOLS / 'fetch_models.py'), body.tier, '--json']
    try:
        with log.open('w', encoding='utf-8') as fh:
            subprocess.Popen(cmd, stdout=fh, stderr=subprocess.STDOUT,
                             cwd=str(BACKEND_DIR))
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, f'启动下载失败：{exc}') from exc
    return {'ok': True, 'tier': body.tier, 'log': str(log)}


@router.get('/setup/progress')
def setup_progress(user: User = Depends(current_user)) -> dict:
    if not _PROGRESS.exists():
        return {'status': 'idle'}
    try:
        return json.loads(_PROGRESS.read_text(encoding='utf-8'))
    except Exception:  # noqa: BLE001
        return {'status': 'unknown'}


@router.get('/setup/gpu')
def setup_gpu(user: User = Depends(current_user)) -> dict:
    return _run_tool('setup_env.py', ['--json'], timeout=30.0)
