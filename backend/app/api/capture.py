"""微信聊天记录采集的 HTTP 接口。

页面只负责「填昵称、看进度、改文本」，真正的截图与 OCR 由后端在本机起子进程完成
（浏览器无法操作微信窗口）。所以这套接口只在「后端与微信同一台 Windows 机器」时可用。
"""
from __future__ import annotations

import subprocess
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from app.api.deps import current_user
from app.config import get_settings
from app.db import get_db
from app.models import Persona, User
from app.services import capture as svc
from sqlalchemy.orm import Session

router = APIRouter(prefix='/capture', tags=['capture'])


class StartIn(BaseModel):
    persona_id: int
    contact: str
    my_nick: str = ''
    subject: str = ''
    target_nick: str = ''


class TextIn(BaseModel):
    text: str


class ClearIn(BaseModel):
    job_ids: list[str] | None = None
    #: shots = 只删截图和中间结果、保留校对后的文本；all = 连文本一起删。
    mode: str = 'shots'
    #: 兼容老前端：显式传 keep_text 时以它为准
    keep_text: bool | None = None


def _wechat_running() -> bool:
    """微信是否在跑。

    注意两件事：
    1. 微信 4.x 的主进程叫 **Weixin.exe**，不是 WeChat.exe；老写法只按 IMAGENAME 过滤
       WeChat.exe，在新版上永远是「没检测到」。
    2. 后端如果是低权限进程、或者被安全软件挡着，可能看不到高权限进程，
       这时宁可返回 False 让前端提示一句，也不要装作看见了。
    """
    try:
        out = subprocess.run(
            ['tasklist', '/FO', 'CSV', '/NH'],
            capture_output=True, text=True, timeout=8,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
            encoding='gbk', errors='replace',
        ).stdout
    except Exception:
        out = ''
    for line in (out or '').splitlines():
        name = line.split('","')[0].strip('"').lower()
        if name.startswith('weixin') or name.startswith('wechat'):
            return True
    # tasklist 在沙箱/低权限进程里常被「拒绝访问」，这时按窗口找：
    # 只要桌面上有一个标题含 微信/WeChat/Weixin 且有正常尺寸的窗口，就算在跑。
    try:
        return _has_wechat_window()
    except Exception:
        return False


def _has_wechat_window() -> bool:
    import ctypes
    from ctypes import wintypes as wt

    user32 = ctypes.windll.user32
    found = []

    @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def _cb(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        n = user32.GetWindowTextLengthW(hwnd)
        if n <= 0:
            return True
        buf = ctypes.create_unicode_buffer(n + 1)
        user32.GetWindowTextW(hwnd, buf, n + 1)
        title = buf.value or ''
        if not any(k in title for k in ('微信', 'WeChat', 'Weixin')):
            return True
        rect = wt.RECT()
        if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            return True
        if rect.right - rect.left < 200 or rect.bottom - rect.top < 200:
            return True
        found.append(hwnd)
        return False

    user32.EnumWindows(_cb, 0)
    return bool(found)


def _wechat_login_state() -> str:
    """微信登录状态：'in' 已登录主窗口 / 'login' 只在登录页 / 'closed' 没窗口。

    登录窗只有 ~440 宽，主窗口 1000+；按宽度区分比看标题可靠（两个都叫「微信」）。
    """
    import ctypes
    from ctypes import wintypes as wt

    user32 = ctypes.windll.user32
    sizes: list[tuple[int, int]] = []

    @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def _cb(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        n = user32.GetWindowTextLengthW(hwnd)
        if n <= 0:
            return True
        buf = ctypes.create_unicode_buffer(n + 1)
        user32.GetWindowTextW(hwnd, buf, n + 1)
        title = buf.value or ''
        if not any(k in title for k in ('微信', 'WeChat', 'Weixin')):
            return True
        rect = wt.RECT()
        if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            return True
        w, h = rect.right - rect.left, rect.bottom - rect.top
        if w < 200 or h < 200:
            # 最小化时 GetWindowRect 只有 (-32000,-32000,219,30) 这种壳，
            # 改用 GetWindowPlacement 里的还原尺寸来判断是登录窗还是主窗。
            class _WP(ctypes.Structure):
                _fields_ = [('length', wt.UINT), ('flags', wt.UINT), ('showCmd', wt.UINT),
                            ('ptMin', wt.POINT), ('ptMax', wt.POINT), ('rcNormal', wt.RECT)]
            wp = _WP()
            wp.length = ctypes.sizeof(_WP)
            if user32.GetWindowPlacement(hwnd, ctypes.byref(wp)):
                w = wp.rcNormal.right - wp.rcNormal.left
                h = wp.rcNormal.bottom - wp.rcNormal.top
        if w < 200 or h < 200:
            return True
        sizes.append((w, h))
        return True

    try:
        user32.EnumWindows(_cb, 0)
    except Exception:
        return 'closed'
    if not sizes:
        return 'closed'
    # 后端是 DPI 不感知进程，读到的尺寸比微信实际窗口小一截（实测主窗 795x647、
    # 登录窗约 299x387），所以用「够宽 或 明显是横的」两条任一满足来判主窗口。
    return 'in' if any(w >= 600 or (h and w / h >= 1.1) for w, h in sizes) else 'login'


@router.get('/status')
def capture_status(user: User = Depends(current_user)):
    s = get_settings()
    skill = Path(s.wechat_skill_dir)
    tools = Path(s.wechat_tools_dir)
    return {
        'ready': (skill / 'scripts' / 'autoscroll_capture.ps1').exists(),
        'skill_dir': str(skill),
        'tools_dir': str(tools),
        'ocr_ready': (tools / 'ocr_batch.py').exists(),
        'root': str(svc.capture_root()),
        'wechat_running': _wechat_running(),
        'wechat_login': _wechat_login_state(),
        'jobs': svc.list_jobs(limit=10),
        'usage': svc.usage(),
    }


@router.post('/jobs')
def start_capture(body: StartIn, user: User = Depends(current_user),
                  db: Session = Depends(get_db)):
    persona = db.get(Persona, body.persona_id)
    if persona is None or persona.user_id != user.id:
        raise HTTPException(404, '人格不存在')
    if not body.contact.strip():
        raise HTTPException(400, '先填目标对象在微信里的昵称')
    state = _wechat_login_state()
    if state == 'closed':
        raise HTTPException(409, '没检测到微信窗口：先在电脑上打开并登录微信，再点开始采集')
    if state == 'login':
        raise HTTPException(409, '微信还停在登录页：先完成登录（能看见聊天列表），再点开始采集')
    job = svc.create(
        persona_id=persona.id, contact=body.contact,
        my_nick=body.my_nick, subject=body.subject or persona.name,
        target_nick=body.target_nick,
    )
    return {'job': job}


@router.get('/jobs/{job_id}')
def get_capture_job(job_id: str, user: User = Depends(current_user)):
    job = svc.load(job_id)
    if not job:
        raise HTTPException(404, '任务不存在')
    return {'job': svc._public(job)}


@router.post('/jobs/{job_id}/confirm')
def confirm_capture(job_id: str, user: User = Depends(current_user)):
    job = svc.confirm(job_id)
    if job is None:
        raise HTTPException(404, '任务不存在')
    return {'job': job}


@router.post('/jobs/{job_id}/cancel')
def cancel_capture(job_id: str, user: User = Depends(current_user)):
    job = svc.cancel(job_id)
    if job is None:
        raise HTTPException(404, '任务不存在')
    return {'job': svc._public(job)}


@router.post('/jobs/{job_id}/resume')
def resume_capture(job_id: str, user: User = Depends(current_user)):
    """截图已经采完但流程中断（比如识别阶段失败）时，从识别接着跑。"""
    job = svc.resume(job_id)
    if job is None:
        raise HTTPException(400, '没有可复用的截图，得重新采集')
    return {'job': job}


@router.get('/jobs/{job_id}/header')
def capture_header(job_id: str, user: User = Depends(current_user)):
    """返回会话标题区截图，让用户确认没切错人。"""
    from fastapi.responses import FileResponse
    path = svc.header_path(job_id)
    if path is None:
        raise HTTPException(404, '还没有标题截图')
    return FileResponse(path, media_type='image/png',
                        headers={'Cache-Control': 'no-store'})


@router.get('/jobs/{job_id}/text')
def get_capture_text(job_id: str, user: User = Depends(current_user)):
    text = svc.read_text(job_id)
    if text is None:
        raise HTTPException(404, '任务不存在')
    return {'text': text, 'report': svc.validate(text)}


@router.post('/jobs/{job_id}/text')
def save_capture_text(job_id: str, body: TextIn, user: User = Depends(current_user)):
    report = svc.write_text(job_id, body.text)
    if report is None:
        raise HTTPException(404, '任务不存在')
    return {'report': report}


@router.post('/jobs/{job_id}/submit')
def submit_capture(job_id: str, user: User = Depends(current_user)):
    result = svc.submit(job_id)
    if result is None:
        raise HTTPException(404, '任务不存在')
    if 'error' in result:
        raise HTTPException(400, result['error'])
    return result


@router.get('/usage')
def capture_usage(user: User = Depends(current_user)):
    return svc.usage()


@router.post('/clear')
def clear_capture(body: ClearIn, user: User = Depends(current_user)):
    # 老前端只传 keep_text；新前端传 mode。mode 优先。
    if body.keep_text is not None:
        keep_text = bool(body.keep_text)
    else:
        keep_text = str(body.mode or 'shots').strip().lower() != 'all'
    return svc.clear(body.job_ids, keep_text=keep_text)
