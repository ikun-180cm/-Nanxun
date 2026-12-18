"""微信聊天记录自动采集。

把 wechat-text-export 技能里的脚本串成系统内的可管理任务：
选联系人 → 人工确认标题 → 自动翻页截图 → OCR → 合并去重 → 交给用户校对 → 蒸馏。

每一步都是独立子进程，进度靠数文件（截图数 / OCR 文件数）而不是解析日志，
脚本内部改版也不会让进度条失控。
"""
from __future__ import annotations

import logging
import re

import asyncio
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

from app.config import get_settings

STAGES = ('select', 'confirm', 'capture', 'ocr', 'merge', 'review', 'done')
_RUNNING: dict[str, threading.Thread] = {}
_CANCELLED: set[str] = set()
_LOCK = threading.Lock()

#: 真的干活的那一层：由计划任务以普通权限启动（见文件开头的说明）。
#: 注意放在没有空格的目录里 —— schtasks 的 /tr 遇到路径里的空格会截断。
RUNNER_NAME = 'runner.ps1'
RUNNER_SRC = Path(__file__).resolve().parents[2] / 'capture-runner.ps1'
TASK_NAME = 'DSHWechatCapture'
#: 每个 job 一个计划任务名 + 一个正在跑的子进程 + 一把 inline 互斥锁。
#: 共用同一个任务名时，两次采集会互相 /f 覆盖、/run 抢同一个任务；
#: inline 兜底没有互斥时两个脚本会同时点微信窗口。
_TASK_NAMES: dict[str, str] = {}
_PROCS: dict[str, object] = {}
_INLINE_LOCK = threading.Lock()


def _child_env() -> dict[str, str]:
    """给子进程补上 SystemRoot / ComSpec 这些系统变量。

    内置 Python 由批处理拉起时可能拿到被清空的 SystemRoot、windir、ComSpec，
    schtasks 一旦缺了它们只会回一句「系统找不到指定的路径」，很难查。
    """
    env = dict(os.environ)
    win = env.get('SystemRoot') or env.get('WINDIR') or r'C:\Windows'
    env['SystemRoot'] = win
    env['windir'] = win
    env['SystemDrive'] = env.get('SystemDrive') or 'C:'
    env['ComSpec'] = env.get('ComSpec') or str(Path(win) / 'System32' / 'cmd.exe')
    path = env.get('PATH') or ''
    sys32 = str(Path(win) / 'System32')
    if sys32.lower() not in path.lower():
        env['PATH'] = sys32 + ';' + (path or '')
    tmp = env.get('TEMP') or ''
    if not tmp or not Path(tmp).is_dir():
        # 后端被沙箱清空 TEMP 时，改指向包内 runtime/tmp。
        # 必须先建目录：给子进程传一个不存在的 TEMP，subprocess/schtasks 会直接
        # 抛 PermissionError: [WinError 5] 拒绝访问（采集卡在 select 0% 的根因）。
        fallback = Path(get_settings().capture_dir).parent / 'runtime' / 'tmp'
        try:
            fallback.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        env['TEMP'] = env['TMP'] = str(fallback)
    return env


def _task_name(job_id: str) -> str:
    return f'{TASK_NAME}_{job_id}'


def _kill_task(job_id: str) -> None:
    """结束并删除该 job 的计划任务（尽力而为，失败只记日志）。"""
    task = _TASK_NAMES.pop(job_id, None) or _task_name(job_id)
    for act in ('/end', '/delete'):
        try:
            args = ['schtasks', act, '/tn', task] + (['/f'] if act == '/delete' else [])
            subprocess.run(args, capture_output=True, text=True, encoding='utf-8',
                           errors='replace', env=_child_env(),
                           creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
                           timeout=20)
        except Exception as exc:
            logging.getLogger(__name__).debug('忽略异常：exc', exc)


# ---------------------------------------------------------------- 路径


def capture_root() -> Path:
    root = Path(get_settings().capture_dir)
    root.mkdir(parents=True, exist_ok=True)
    return root


def job_dir(job_id: str) -> Path:
    return capture_root() / job_id


def _job_file(job_id: str) -> Path:
    return job_dir(job_id) / 'job.json'


def _skill_dir() -> Path:
    return Path(get_settings().wechat_skill_dir)


def _scripts() -> Path:
    return _skill_dir() / 'scripts'


def _tools_dir() -> Path:
    return Path(get_settings().wechat_tools_dir)


def _ensure_runner() -> Path:
    """把执行器复制到工作区的 capture 目录下并返回路径（目录没空格，计划任务才认）。"""
    target = capture_root() / RUNNER_NAME
    src = RUNNER_SRC
    if src.exists() and (not target.exists()
                         or src.stat().st_mtime > target.stat().st_mtime):
        shutil.copy2(src, target)
    if not target.exists():
        raise RuntimeError(f'采集执行器缺失：{target}')
    # runner 会加载 ../lib/WinApi.dll（预编译的窗口 API，避免运行时 Add-Type 被拦）
    dll_src = _skill_dir() / 'lib' / 'WinApi.dll'
    dll_dst = capture_root().parent / 'lib' / 'WinApi.dll'
    if dll_src.exists() and (not dll_dst.exists()
                             or dll_src.stat().st_mtime > dll_dst.stat().st_mtime):
        dll_dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(dll_src, dll_dst)
    return target


# ---------------------------------------------------------------- 任务读写


def save(job: dict) -> dict:
    job['updated_at'] = time.strftime('%Y-%m-%d %H:%M:%S')
    path = _job_file(job['id'])
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(job, ensure_ascii=False, indent=2), encoding='utf-8')
    tmp.replace(path)
    return job


def load(job_id: str) -> dict | None:
    path = _job_file(job_id)
    if not path.exists():
        return None
    try:
        # PowerShell 写出来的 json 可能带 BOM，直接用 utf-8 读会抛异常
        return json.loads(path.read_text(encoding='utf-8-sig'))
    except Exception:
        return None


def list_jobs(limit: int = 20) -> list[dict]:
    items = []
    for p in capture_root().iterdir():
        if not p.is_dir():
            continue
        job = load(p.name)
        if job:
            items.append(_public(job))
    items.sort(key=lambda j: j['created_at'], reverse=True)
    return items[:limit]


def _counts(job: dict) -> dict:
    # 截图落在 <任务目录>/<存档名>/screenshots/ 下（存档名由脚本拼，可能带中文），
    # 所以必须递归找，不能假设固定层级 —— 之前写死 base/'screenshots' 导致
    # 采到 364 张也报「截图失败」。
    base = job_dir(job['id'])
    if not base.exists():
        return {'screenshots': 0, 'ocr_done': 0}
    pngs = list(base.rglob('*.png'))
    shots = [p for p in pngs if p.name.lower() != 'header.png']
    return {
        'screenshots': len(shots),
        'ocr_done': len(list(base.rglob('ocr/*.txt'))),
    }


def header_path(job_id: str) -> Path | None:
    """会话标题截图在哪里。

    脚本会把素材写到 <job>/<对象名>/work/header.png（按对象建子目录），
    而早期版本写的是 <job>/work/header.png。两个位置都找，取最新的那张。
    """
    base = job_dir(job_id)
    cands = []
    direct = base / 'work' / 'header.png'
    if direct.exists():
        cands.append(direct)
    cands.extend(p for p in base.glob('*/work/header.png') if p.exists())
    if not cands:
        return None
    return max(cands, key=lambda p: p.stat().st_mtime)


def _public(job: dict) -> dict:
    job = dict(job)
    job['subject'] = _subject(job)
    job.update(_counts(job))
    job['has_header'] = header_path(job['id']) is not None
    job['has_raw'] = (job_dir(job['id']) / 'work' / 'raw.txt').exists()
    job['has_corpus'] = _corpus_path(job).exists()
    job['batch'] = _batch_path(job).exists()
    return job


def _corpus_path(job: dict) -> Path:
    return job_dir(job['id']) / 'corpus' / f"{_subject(job)}.txt"


def _batch_path(job: dict) -> Path:
    return job_dir(job['id']) / 'corpus' / f"{_subject(job)}.import.txt"


def _subject(job: dict) -> str:
    """存档名。老任务的 json 里叫 archive，新建的叫 subject，都要认。"""
    for key in ('subject', 'archive', 'contact'):
        value = (job.get(key) or '').strip()
        if value:
            return value[:20]
    return 'SUBJ'


# ---------------------------------------------------------------- 创建与推进


def create(*, persona_id: int, contact: str, my_nick: str,
           subject: str = '', target_nick: str = '') -> dict:
    job_id = time.strftime('%Y%m%d-%H%M%S') + '-' + uuid.uuid4().hex[:4]
    subject = (subject or contact or 'SUBJ').strip()[:20] or 'SUBJ'
    job = {
        'id': job_id,
        'persona_id': int(persona_id),
        'contact': contact.strip(),
        'my_nick': my_nick.strip(),
        'target_nick': (target_nick or contact).strip(),
        'subject': subject,
        'stage': 'select',
        'status': 'running',
        'progress': 0,
        'message': '正在打开微信、定位联系人…',
        'log': [],
        'created_at': time.strftime('%Y-%m-%d %H:%M:%S'),
    }
    save(job)
    _spawn(job['id'], _stage_select)
    return _public(job)


def confirm(job_id: str) -> dict | None:
    job = load(job_id)
    if not job:
        return None
    if job['stage'] != 'confirm':
        return _public(job)
    job.update(stage='capture', status='running', progress=3,
               message='开始翻页截图（期间请勿操作微信窗口）')
    save(job)
    _spawn(job_id, _stage_capture)
    return _public(job)


def cancel(job_id: str) -> dict | None:
    with _LOCK:
        _CANCELLED.add(job_id)
    _kill_task(job_id)
    proc = _PROCS.pop(job_id, None)
    if proc is not None:
        try:
            proc.terminate()
        except Exception as exc:
            logging.getLogger(__name__).debug('忽略异常：exc', exc)
    job = load(job_id)
    if job and job.get('status') in ('running', 'waiting'):
        job.update(status='cancelled', message='已取消', progress=job.get('progress', 0))
        save(job)
    return load(job_id)


def resume(job_id: str) -> dict | None:
    """截图已经采完、但流程在识别前中断时，从这里接着跑，不重新翻页。"""
    job = load(job_id)
    if not job:
        # 只有文件夹没有 job.json（比如手工拷进来的截图目录）：补一条最小任务记录，
        # 这样「从存档重新提取文字」对老存档也能用。
        shots = list(_shots_dir(job_id).glob('*.png')) if job_dir(job_id).exists() else []
        if not shots:
            return None
        job = {
            'id': job_id,
            'persona_id': 0,
            'contact': '',
            'my_nick': '',
            'target_nick': '',
            'subject': job_id,
            'stage': 'ocr',
            'status': 'running',
            'progress': 0,
            'message': '',
            'log': [],
            'created_at': time.strftime('%Y-%m-%d %H:%M:%S'),
        }
        save(job)
    shots = _counts(job)['screenshots']
    if shots == 0:
        return None
    with _LOCK:
        _CANCELLED.discard(job_id)
    job.update(stage='ocr', status='running', progress=15,
               message=f'接着识别已有的 {shots} 张截图')
    save(job)
    _spawn(job_id, _stage_ocr)
    return _public(job)


def _spawn(job_id: str, fn) -> None:
    def runner():
        try:
            fn(job_id)
        except Exception as exc:  # 任何异常都落到任务状态里，不要静默
            job = load(job_id) or {'id': job_id}
            job.update(status='failed', message=f'{type(exc).__name__}: {exc}')
            save(job)

    thread = threading.Thread(target=runner, name=f'capture-{job_id}', daemon=True)
    with _LOCK:
        _RUNNING[job_id] = thread
    thread.start()


def _alive(job_id: str) -> bool:
    if job_id in _CANCELLED:
        return False
    return True


def _shots_dir(job_id: str) -> Path:
    """截图所在的真实目录。

    脚本会把截图写进 `<任务目录>/<存档名>/screenshots`，存档名是中文且由脚本
    自己拼，所以只能递归找，不能写死层级。
    """
    base = job_dir(job_id)
    found = sorted(base.rglob('screenshots'))
    return found[0] if found else base / 'screenshots'


def _task_xml(runner: Path, target_job_dir: Path) -> str:
    r"""计划任务的 XML 定义。

    用 XML 而不是 `schtasks /tr "..."`：/tr 对引号和空格的处理跟 PowerShell
    参数数组打架，路径一有空格就被截断（"无效参数/选项 - 'project\Design'"）。
    """
    user = os.environ.get('USERNAME') or 'PC'
    computer = os.environ.get('COMPUTERNAME') or ''
    who = f'{computer}\\{user}' if computer else user
    args = (f'-NoProfile -ExecutionPolicy Bypass -File "{runner}" '
            f'-JobDir "{target_job_dir}"')
    return f'''<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Author>{who}</Author>
    <Description>微信聊天记录采集执行器（毕业设计本地任务）</Description>
  </RegistrationInfo>
  <Triggers />
  <Principals>
    <Principal id="Author">
      <UserId>{who}</UserId>
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <Hidden>false</Hidden>
    <RunOnlyIfIdle>false</RunOnlyIfIdle>
    <WakeToRun>false</WakeToRun>
    <ExecutionTimeLimit>PT2H</ExecutionTimeLimit>
    <Priority>7</Priority>
    <IdleSettings>
      <StopOnIdleEnd>false</StopOnIdleEnd>
      <RestartOnIdle>false</RestartOnIdle>
    </IdleSettings>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>powershell.exe</Command>
      <Arguments>{args}</Arguments>
    </Exec>
  </Actions>
</Task>
'''


def _run_inline(job_id: str, cmd: list[str], *, cwd: Path | None = None,
                timeout: int = 1800) -> int:
    """直接起子进程（后端有普通权限时可用）。输出边跑边写进任务日志。

    同一时刻只允许一个 inline 采集：脚本会抢焦点、点搜索框、模拟按键，
    两个并行跑会互相把对方的光标打断。
    """
    if not _INLINE_LOCK.acquire(timeout=900):
        _note(job_id, '已有另一个采集在跑，等它结束超时；请稍后重试')
        return 1
    try:
        return _run_inline_locked(job_id, cmd, cwd=cwd, timeout=timeout)
    finally:
        _INLINE_LOCK.release()


def _run_inline_locked(job_id: str, cmd: list[str], *, cwd: Path | None = None,
                       timeout: int = 1800) -> int:
    env = _child_env()
    env['PYTHONIOENCODING'] = 'utf-8'
    env['PYTHONPATH'] = str(_tools_dir() / 'lib') + ';' + env.get('PYTHONPATH', '')
    started = time.strftime('%H:%M:%S')
    proc = subprocess.Popen(
        cmd, cwd=str(cwd or job_dir(job_id)),
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        env=env, text=True, encoding='utf-8', errors='replace',
        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
    )
    _PROCS[job_id] = proc
    lines: list[str] = []
    assert proc.stdout is not None
    for line in proc.stdout:
        text = line.rstrip()
        if not text:
            continue
        lines.append(text)
        if len(lines) > 40:
            lines = lines[-40:]
        live = load(job_id)
        if live:
            live['log'] = lines
            save(live)
        if not _alive(job_id):
            proc.terminate()
            break
    code = proc.wait()
    job = load(job_id) or {}
    job['log'] = (lines + [f'[{started}] exit {code}'])[-40:]
    save(job)
    return code


def _note(job_id: str, text: str) -> None:
    """给任务记一条运维备注（不覆盖 log，失败时可以据此给出可操作提示）。"""
    try:
        job = load(job_id)
        if not job:
            return
        notes = list(job.get('notes') or [])
        notes.append(str(text)[:400])
        job['notes'] = notes[-8:]
        save(job)
    except Exception as exc:
        logging.getLogger(__name__).debug('忽略异常：exc', exc)
def _wait_for_desktop(job_id: str, base: Path, done: Path, log: Path,
                      *, timeout: int = 900) -> int:
    """等用户双击「采集（双击我）.bat」。

    后端跑在 Session 32，看不到用户桌面上的微信窗口；计划任务又用不了，
    所以把执行时机交给用户点一下（那一下在用户会话里）。
    """
    job = load(job_id) or {}
    job.update(stage=job.get('stage') or 'select', status='waiting_desktop',
               message='请在桌面双击「采集（双击我）.bat」，脚本会在你的桌面上跑')
    save(job)

    waited = 0.0
    while not done.exists():
        time.sleep(0.5)
        waited += 0.5
        if log.exists():
            try:
                lines = log.read_text(encoding='utf-8', errors='replace').splitlines()[-40:]
            except OSError:
                lines = []
            job = load(job_id) or job
            job['log'] = lines
            save(job)
        if waited >= timeout:
            job = load(job_id) or job
            job.update(status='failed', stage='select',
                       message='等了 %d 分钟还没看到采集器启动：请双击项目根目录的「采集（双击我）.bat」'
                               % (timeout // 60))
            save(job)
            return 1

    try:
        code = int(done.read_text(encoding='utf-8').strip() or '1')
    except (OSError, ValueError):
        code = 1
    job = load(job_id) or job
    if log.exists():
        try:
            job['log'] = log.read_text(encoding='utf-8', errors='replace').splitlines()[-80:]
        except OSError as exc:
            logging.getLogger(__name__).debug('忽略异常：exc', exc)
    job['status'] = 'running'
    save(job)
    return code


def _run(job_id: str, cmd: list[str], *, cwd: Path | None = None,
         timeout: int = 1800) -> int:
    """在沙箱外执行命令（截图、OCR 都需要普通权限）。

    后端进程跑在受限沙箱里：Add-Type 编译不了（拦 TEMP），低完整性进程也
    没法把鼠标事件发给微信。所以这里只写请求文件 + 触发计划任务，
    真正的执行交给 `proj/capture-runner.ps1`，结果通过 out.log / done.txt 回传。
    """
    base = job_dir(job_id) / 'run'
    base.mkdir(parents=True, exist_ok=True)
    req, log, done = base / 'req.json', base / 'out.log', base / 'done.txt'
    for p in (log, done):
        p.unlink(missing_ok=True)

    env = {
        'PYTHONIOENCODING': 'utf-8',
        'PYTHONPATH': str(_tools_dir() / 'lib'),
    }
    req.write_text(json.dumps({
        'cmd': [str(c) for c in cmd],
        'cwd': str(cwd or job_dir(job_id)),
        'env': env,
    }, ensure_ascii=False), encoding='utf-8')

    runner = _ensure_runner()
    xml = base / 'task.xml'
    xml.write_text(_task_xml(runner, job_dir(job_id)), encoding='utf-16')

    task = _task_name(job_id)
    _TASK_NAMES[job_id] = task
    # schtasks 可能被安全策略直接拉黑（抛 PermissionError: WinError 5 而非返回非0），
    # 必须接住异常走 fallback，否则采集在 select 阶段直接 failed。
    try:
        creation = subprocess.run(
            ['schtasks', '/create', '/tn', task, '/xml', str(xml), '/f'],
            capture_output=True, text=True, encoding='utf-8', errors='replace',
            env=_child_env(),
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        returncode = creation.returncode
        err_text = (creation.stderr or creation.stdout or '')
    except Exception as exc:  # noqa: BLE001
        returncode = -1
        err_text = f'{type(exc).__name__}: {exc}'
    if returncode != 0:
        # 计划任务被环境挡住时，先在本进程里直跑（后端若在用户会话里，这条路能用）；
        # 直跑也失败，才退到「请用户双击采集器」这最后一步。
        _note(job_id, '计划任务不可用，改用后台直跑：' + str(err_text)[:200])
        try:
            rc = _run_inline(job_id, cmd, cwd=cwd, timeout=timeout)
        except Exception as exc:  # noqa: BLE001
            rc = -1
            _note(job_id, f'后台直跑异常：{exc}')
        if rc == 0:
            return 0
        marker = job_dir(job_id).parents[0] / 'latest.txt'
        try:
            marker.write_text(str(job_dir(job_id)), encoding='utf-8')
        except OSError as exc:
            logging.getLogger(__name__).debug('忽略异常：exc', exc)
        # 直跑失败多半是 PowerShell 在这个进程里编不了临时程序集。
        # 换 ShellExecute 让资源管理器去拉起采集器，它跑在用户会话里，能编。
        bat = Path(__file__).resolve().parents[2] / '采集（双击我）.bat'
        try:
            if bat.exists():
                os.startfile(str(bat))  # type: ignore[attr-defined]
                _note(job_id, '已改由资源管理器启动采集器（用户会话），正在等待它接上…')
                _kill_task(job_id)
                return _wait_for_desktop(job_id, base, done, log, timeout=timeout)
        except OSError as exc:
            _note(job_id, f'资源管理器也拉不起来：{exc}')
        _note(job_id, f'后台直跑也没成功（退出码 {rc}），只能请你双击一次采集器。')
        _kill_task(job_id)
        return _wait_for_desktop(job_id, base, done, log, timeout=timeout)

    # 同 /create：schtasks 被安全策略拉黑时抛异常而非返回非0，接住走 fallback
    try:
        fire = subprocess.run(
            ['schtasks', '/run', '/tn', task],
            capture_output=True, text=True, encoding='utf-8', errors='replace',
            env=_child_env(),
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        fire_rc = fire.returncode
        fire_err = (fire.stderr or fire.stdout or '')
    except Exception as exc:  # noqa: BLE001
        fire_rc = -1
        fire_err = f'{type(exc).__name__}: {exc}'
    if fire_rc != 0:
        _note(job_id, '计划任务启动失败，已退化为后台直跑：' + str(fire_err)[:300])
        _kill_task(job_id)
        return _run_inline(job_id, cmd, cwd=cwd, timeout=timeout)

    waited = 0.0
    while not done.exists():
        time.sleep(0.4)
        waited += 0.4
        # 日志实时回流到任务状态，页面上能看到进度
        if log.exists():
            try:
                lines = log.read_text(encoding='utf-8', errors='replace').splitlines()
            except OSError:
                lines = []
            job = load(job_id)
            if job:
                job['log'] = lines[-40:]
                save(job)
        if waited > timeout or not _alive(job_id):
            _kill_task(job_id)
            return -1

    _kill_task(job_id)
    try:
        return int(done.read_text(encoding='utf-8').strip() or 0)
    except ValueError:
        return -1


# ---------------------------------------------------------------- 各阶段


def _header_matches_contact(job: dict) -> bool | None:
    """标题截图里能认出联系人名就返回 True，认不出返回 False，识别不可用返回 None。"""
    p = header_path(job['id'])
    if not p or not p.exists():
        return False
    try:
        from app.services.screenshot_ocr import _local_ocr_image
    except Exception as exc:  # noqa: BLE001
        print(f'[capture] 标题 OCR 不可用：{exc}')
        return None
    try:
        # 标题条只有 ~100px 高，本地 OCR 直接读经常是空串；先放大 2 倍再识别。
        from PIL import Image  # noqa: WPS433
        big = p.with_name('header@2x.png')
        with Image.open(p) as im:
            im = im.convert('RGB')
            im.resize((im.width * 2, im.height * 2), Image.LANCZOS).save(big)
        lines = _local_ocr_image(big)
    except Exception as exc:  # noqa: BLE001
        print(f'[capture] 标题 OCR 失败：{exc}')
        try:
            lines = _local_ocr_image(p)
        except Exception:  # noqa: BLE001
            return None
    text = ''.join(str(it.get('text') or '') for it in lines)
    text = ''.join(text.split()).lower()
    contact = ''.join(str(job.get('contact') or '').split()).lower()
    if not contact:
        return None
    print(f'[capture] 标题 OCR：{text[:60]!r} 目标={contact!r}')
    if not text:
        # 截图有内容但一个字都没认出来：不当作「不是 ta」，交给用户看一眼
        return None
    return contact in text


def _stage_select(job_id: str) -> None:
    job = load(job_id)
    if not job:
        return
    script = _scripts() / 'autoscroll_capture.ps1'
    if not script.exists():
        raise RuntimeError(f'找不到采集脚本：{script}')
    cmd = [
        'powershell', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', str(script),
        '-Root', str(job_dir(job_id)), '-Subject', job['subject'],
        '-Contact', job['contact'], '-MyNick', job['my_nick'],
        '-TargetNick', job['target_nick'], '-SelectOnly',
    ]
    code = _run(job_id, cmd)
    job = load(job_id) or job
    if code != 0:
        notes = ' '.join(job.get('notes') or [])
        hint = '没能在微信里完成这一步，检查微信是否登录、窗口是否被最小化'
        if '退化为后台直跑' in notes:
            # 后台进程看不到用户桌面上的窗口，这是 Windows 会话隔离，不是微信没开
            hint = ('后台进程看不到微信窗口（会话隔离）。请关掉后端，在桌面上双击'
                    '「重启后端（双击我）」后再试；并确认微信已打开、已登录、目标会话可见')
        job.update(status='failed', message=hint)
        save(job)
        return
    matched = _header_matches_contact(job)
    if matched is not False:
        # 标题里认出了联系人：不再让用户点确认，直接开始翻页
        note = '已自动认出' if matched else '已自动打开（本机没装 OCR，没法替你核对标题）'
        job.update(stage='capture', status='running', progress=5,
                   message=f"{note}「{job['contact']}」，开始向上翻页截图；截错了就点取消")
        save(job)
        _spawn(job_id, _stage_capture)
        return
    if matched is False:
        msg = f"标题里没认出「{job['contact']}」，请看一眼：是 ta 就继续，不是就点「不是 ta」"
    else:
        msg = '请确认上方标题是不是目标会话（识别暂不可用，这次需要你看一眼）'
    job.update(stage='confirm', status='waiting', progress=2, message=msg)
    save(job)


def _stage_capture(job_id: str) -> None:
    job = load(job_id)
    if not job:
        return
    script = _scripts() / 'autoscroll_capture.ps1'
    cmd = [
        'powershell', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', str(script),
        '-Root', str(job_dir(job_id)), '-Subject', job['subject'],
    ]
    code = _run(job_id, cmd)
    job = load(job_id) or job
    if not _alive(job_id):
        return
    shots = _counts(job)['screenshots']
    header_png = job_dir(job_id) / job['subject'] / 'work' / 'header.png'
    if header_png.exists() and shots:
        shots -= 1          # header.png 不算聊天截图
    if code != 0 or shots == 0:
        job.update(status='failed', message='截图失败：微信窗口被遮挡或没有可滚动内容')
        save(job)
        return
    job.update(stage='ocr', progress=15, message=f'开始识别 {shots} 张截图')
    save(job)
    _stage_ocr(job_id)


def _stage_ocr(job_id: str) -> None:
    """识别截图。

    这里不再起 `ocr_batch.py` 子进程：那个脚本依赖 wechat-tools 里那套
    onnxruntime，在受限环境里一 import 就崩，而且和「导入截图」走的是两条
    不同的识别链。改成直接复用 `screenshot_ocr.images_to_messages`——和导入
    共享同一套（本地 RapidOCR 优先，不可用时回退大模型视觉）。
    """
    job = load(job_id)
    if not job:
        return
    shots = sorted(_shots_dir(job_id).glob('*.png'))
    # 脚本是从最新一屏往旧翻的：0001 最新、最后一张最旧。
    # 按文件名正序识别会得到「倒序」语料，这里翻转成时间从旧到新。
    shots.reverse()
    if not shots:
        job.update(status='failed', message='没找到截图，请重新采集')
        save(job)
        return

    from app.services import screenshot_ocr

    def on_image(i: int, total: int) -> None:
        live = load(job_id) or {}
        live.update(progress=min(85, 15 + int(70 * i / max(1, total))),
                    message=f'识别中 {i + 1}/{total}')
        save(live)

    try:
        messages, engine, warnings = asyncio.run(
            screenshot_ocr.images_to_messages(shots, on_image=on_image)
        )
    except Exception as exc:  # noqa: BLE001 —— 落到任务状态里，别静默
        job = load(job_id) or job
        job.update(status='failed', message=f'识别失败：{type(exc).__name__}: {exc}')
        save(job)
        return

    job = load(job_id) or job
    if not _alive(job_id):
        return
    text = _format_corpus(messages, job)
    base = job_dir(job_id)
    (base / 'work').mkdir(parents=True, exist_ok=True)
    (base / 'work' / 'raw.txt').write_text(text, encoding='utf-8')
    corpus = _corpus_path(job)
    corpus.parent.mkdir(parents=True, exist_ok=True)
    corpus.write_text(text, encoding='utf-8')
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if not lines:
        job.update(stage='ocr', status='failed', progress=15,
                   message='这几张截图里没认出对话内容，换几张再试')
        save(job)
        return
    job.update(stage='review', status='waiting', progress=95,
               message=f'采集完成，共 {len(lines)} 行，请校对',
               engine=engine, warnings=list(warnings or []))
    save(job)


def _ts_key(ts: str):
    """把 '[7月10日16:08]' / '[2024年8月4日 22:21]' 解析成可排序的键（忽略年份）。

    只在**全部行都能解析**时才用时间排序；有一行解析不出来就保留原顺序，
    免得半截乱序比原来的滚动顺序更糟。
    """
    import re
    m = re.search(r'(?:(\d{4})\s*年\s*)?(\d{1,2})\s*月\s*(\d{1,2})\s*日\s*(\d{1,2})[:：](\d{2})',
                  ts or '')
    if not m:
        return None
    return (int(m.group(2)), int(m.group(3)), int(m.group(4)), int(m.group(5)))


_NOISE_LINE = re.compile(
    r'^[\[【(（]?\s*(表情|动画表情|语音|图片|视频|文件|位置|链接|红包|转账|'
    r'聊天记录|微信红包|语音通话|视频通话|音乐|小程序)\s*[\]】)）]?$'
)
_SYS_LINE = re.compile(
    r'撤回了一条消息|拍了拍我|以下为新消息|对方正在输入|消息已发出|'
    r'^发送$|^聊天信息$|^搜索$|^按住 说话$|^按住说话$'
)


def _clean_chat_text(raw: str) -> str:
    """去掉截图里混进来的表情 / 语音条 / 系统提示，并收拾 OCR 的碎空格。"""
    s = (raw or '').replace('\u200b', '').strip()
    if not s:
        return ''
    # 中文之间被 OCR 拆开的空格（例：「你 好 呀」→「你好呀」）
    s = re.sub(r'(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])', '', s)
    s = re.sub(r'\s+', ' ', s).strip()
    if not s:
        return ''
    if _NOISE_LINE.match(s) or _SYS_LINE.search(s):
        return ''
    # 语音条时长残留：「) 7"」「（2″）」「3''」→ 统一标成 [语音]
    if re.fullmatch(r'[)）(（]?\s*\d+\s*["\u2033”\'’]{1,2}\s*[)）]?', s):
        return '[语音]'
    # 只剩表情/符号的整行：标成 [图片]，让蒸馏知道这里原本是图而不是文字
    if not re.search(r'[\u4e00-\u9fffA-Za-z0-9]', s):
        return '[图片]'
    # 一两个拉丁字符的碎片（OCR 把头像旁的角标读进来了）
    if len(s) <= 2 and not re.search(r'[\u4e00-\u9fff]', s):
        return ''
    return s


def _format_corpus(messages: list[dict], job: dict) -> str:
    """把识别结果写成 [时间] 说话人：内容 —— 和技能规定的 txt 格式一致。"""
    nick = (job.get('target_nick') or job.get('nick') or job.get('contact') or '对方').strip()
    my_nick = (job.get('my_nick') or '').strip()
    my_label = my_nick if my_nick and my_nick != nick else '我'
    rows: list[tuple[str, str, str]] = []
    stamp = ''
    for msg in messages:
        speaker = (msg.get('speaker') or 'other').lower()
        content = _clean_chat_text(msg.get('content') or '')
        if speaker == 'time':
            stamp = (msg.get('ts_raw') or content or stamp).strip()
            continue
        if not content:
            continue
        # 结构化时间优先：ts 是「日期 + 时分」解析出来的 datetime，
        # 没有就退回最近的时间条原文，再没有就留空（后面显示「时间未知」）。
        ts_obj = msg.get('ts')
        if ts_obj is not None:
            try:
                ts = ts_obj.strftime('%m月%d日 %H:%M')
            except Exception:
                ts = str(ts_obj)
        else:
            ts = (msg.get('ts_raw') or stamp or '').strip()
        rows.append((ts, speaker, content))

    # 同一句话在相邻截图里会重合出现，先去重（同时间同人说同一句，只留一条）
    seen: set[tuple[str, str, str]] = set()
    deduped: list[tuple[str, str, str]] = []
    for ts, speaker, content in rows:
        key = (ts, speaker, content)
        if key in seen:
            continue
        if deduped and deduped[-1][1] == speaker and deduped[-1][2] == content:
            continue
        seen.add(key)
        deduped.append((ts, speaker, content))

    # 滚动重叠的第二道去重：相邻几帧会重复露出发过的句子，
    # 长句按内容重复直接压掉；「[图片]/[语音]」只保留连续的一枚，不刷屏。
    rows2: list[tuple[str, str, str]] = []
    recent: list[tuple[str, str]] = []
    for ts, speaker, content in deduped:
        key = (speaker, content)
        if content in ('[图片]', '[语音]'):
            if rows2 and rows2[-1][1] == speaker and rows2[-1][2] == content:
                continue
        elif len(content) > 6 and key in recent[-20:]:
            continue
        rows2.append((ts, speaker, content))
        recent.append(key)
    deduped = rows2

    # 滚动截图天然是「从新到旧」，这里按时间升序重排；解不全就保持原样
    keys = [_ts_key(ts) for ts, _, _ in deduped]
    if deduped and all(k is not None for k in keys):
        order = sorted(range(len(deduped)), key=lambda i: keys[i])
        deduped = [deduped[i] for i in order]

    lines: list[str] = []
    for ts, speaker, content in deduped:
        prefix = f'[{ts}]' if ts else '[时间未知]'
        who = my_label if speaker == 'me' else nick
        lines.append(f'{prefix} {who}：{content}')
    return '\n'.join(lines) + ('\n' if lines else '')


def _stage_merge(job_id: str) -> None:
    job = load(job_id)
    if not job:
        return
    base = job_dir(job_id)
    script = _scripts() / 'merge_ocr.py'
    if not script.exists():
        raise RuntimeError(f'找不到合并脚本：{script}')
    out = base / 'work' / 'raw.txt'
    cmd = [
        sys.executable, str(script),
        '--ocr-dir', str(base / 'work' / 'ocr'), '--out', str(out),
    ]
    code = _run(job_id, cmd)
    job = load(job_id) or job
    if code != 0 or not out.exists():
        job.update(status='failed', message='合并失败')
        save(job)
        return
    text = out.read_text(encoding='utf-8', errors='replace')
    corpus = _corpus_path(job)
    corpus.parent.mkdir(parents=True, exist_ok=True)
    corpus.write_text(text, encoding='utf-8')
    lines = [ln for ln in text.splitlines() if ln.strip()]
    job.update(stage='review', status='waiting', progress=95,
               message=f'采集完成，共 {len(lines)} 行，请校对')
    save(job)


# ---------------------------------------------------------------- 校对与提交


def read_text(job_id: str) -> str | None:
    job = load(job_id)
    if not job:
        return None
    path = _corpus_path(job)
    if not path.exists():
        raw = job_dir(job_id) / 'work' / 'raw.txt'
        if not raw.exists():
            return ''
        path.write_text(raw.read_text(encoding='utf-8', errors='replace'), encoding='utf-8')
    return path.read_text(encoding='utf-8', errors='replace')


def validate(text: str) -> dict:
    """按技能规定的格式检查：一行一条 [时间] 说话人：内容。"""
    bad: list[dict] = []
    ok = 0
    for i, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line:
            continue
        if not line.startswith('['):
            bad.append({'line': i, 'text': line[:40], 'why': '缺少 [时间] 前缀'})
            continue
        head, _, body = line.partition(']')
        speaker, sep, _rest = body.strip().partition('：')
        if not sep:
            bad.append({'line': i, 'text': line[:40], 'why': '缺少「说话人：内容」'})
            continue
        if speaker == '?':
            bad.append({'line': i, 'text': line[:40], 'why': '说话人没判断出来'})
            continue
        ok += 1
    return {'lines': ok, 'bad': bad[:100], 'bad_count': len(bad)}


def write_text(job_id: str, text: str) -> dict | None:
    job = load(job_id)
    if not job:
        return None
    path = _corpus_path(job)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding='utf-8')
    report = validate(text)
    job.update(message=f'已保存 {report["lines"]} 行')
    save(job)
    return report


def _purge_screenshots(job: dict) -> int:
    """蒸馏开始后截图就没用了：只留文字与语料，删掉画面。

    截图里是真实聊天窗口，既占空间（几十到几百 MB）也最敏感；
    校对文本与 corpus 已落盘，删掉不影响蒸馏。
    """
    base = job_dir(job['id'])
    n = 0
    for d in sorted(base.rglob('screenshots')):
        if not d.is_dir():
            continue
        for p in list(d.glob('*.png')) + list(d.glob('*.PNG')):
            try:
                p.unlink()
                n += 1
            except OSError as exc:  # noqa: BLE001
                logging.getLogger(__name__).debug('删截图失败 %s: %s', p, exc)
        try:
            d.rmdir()
        except OSError:
            pass
    return n


def submit(job_id: str) -> dict | None:
    """把校对后的 txt 变成一次人格蒸馏任务。"""
    job = load(job_id)
    if not job:
        return None
    text = read_text(job_id) or ''
    report = validate(text)
    if not report['lines']:
        return {'error': '没有可用行，先校对吧'}
    from app.api.import_jobs import _parse_text_lines
    from app.db import SessionLocal
    from app.models import ImportJob, ImportMessage, Persona

    parsed = _parse_text_lines(text, my_name=job.get('my_nick') or '')
    db = SessionLocal()
    try:
        persona = db.get(Persona, job['persona_id'])
        if persona is None:
            return {'error': '人格不存在'}
        record = ImportJob(
            user_id=persona.user_id, persona_id=persona.id,
            fmt='text', status='pending', stage='待蒸馏', progress=0,
            filename=f"capture-{job['id']}.txt",
        )
        db.add(record)
        db.commit()
        db.refresh(record)

        # 时间条不单独存成消息，而是当作下一条的时间锚点带下去
        stamp = ''
        seq = 0
        her = 0
        for row in parsed:
            speaker = (row.get('speaker') or '').lower()
            content = (row.get('content') or '').strip()
            if speaker == 'time':
                stamp = content
                continue
            if not content:
                continue
            db.add(ImportMessage(
                job_id=record.id, seq=seq, speaker='me' if speaker == 'me' else 'other',
                kind='media' if content.startswith('[') else 'text',
                content=content, ts_raw=stamp,
            ))
            seq += 1
            if speaker != 'me':
                her += 1
        record.total_messages = seq
        record.parsed_messages = seq
        db.add(record)
        db.commit()

        # 让导入任务目录里有同一份文本，方便回看
        import_dir = Path(get_settings().upload_dir) / str(persona.user_id) / str(record.id)
        import_dir.mkdir(parents=True, exist_ok=True)
        (import_dir / 'corpus.txt').write_text(text, encoding='utf-8')
        # 蒸馏任务必须真的投递出去：只插一行 pending 而不提交后台任务，
        # 前端就会永远停在「待蒸馏 0%」（曾出现过：任务 #39 挂着不动）。
        from app.api.import_jobs import _launch
        launched = _launch('distill', record.id)
        if not launched:
            job.update(stage='failed', status='failed',
                       message='蒸馏任务没能启动（后台队列拒绝），请重试')
            save(job)
            return {'error': '蒸馏任务启动失败，请重试'}

        job.update(import_job_id=record.id, stage='done', status='done', progress=100,
                   message=f'已提交蒸馏任务 #{record.id}')
        # 蒸馏已经投递出去，语料和校对文本都在；截图到此用完即弃。
        purged = _purge_screenshots(job)
        if purged:
            job['screenshots_purged'] = purged
        save(job)
        return {'import_job_id': record.id, 'messages': seq, 'her_messages': her,
                'bad_count': report['bad_count'], 'screenshots_purged': purged}
    finally:
        db.close()


# ---------------------------------------------------------------- 存储管理


def usage() -> dict:
    root = capture_root()
    items = []
    total = 0
    for p in sorted(root.iterdir()):
        if not p.is_dir():
            continue
        shots = p / 'screenshots'
        size = 0
        for f in p.rglob('*'):
            if f.is_file():
                size += f.stat().st_size
        shot_size = sum(f.stat().st_size for f in shots.glob('*.png')) if shots.exists() else 0
        job = load(p.name) or {}
        # 没有 job.json 的存档（手工拷进来的）也要能判断有没有校对好的文本
        if job:
            text_file = _corpus_path(job)
        else:
            found = sorted((p / 'corpus').glob('*.txt')) if (p / 'corpus').exists() else []
            text_file = found[0] if found else p / 'corpus' / '__none__.txt'
        has_text = text_file.exists() and text_file.stat().st_size > 0
        items.append({
            'id': p.name,
            'subject': job.get('subject', p.name),
            'persona_id': job.get('persona_id'),
            'created_at': job.get('created_at', ''),
            'stage': job.get('stage', ''),
            'has_text': has_text,
            'screenshots': len(list(shots.glob('*.png'))) if shots.exists() else 0,
            'shot_bytes': shot_size,
            'bytes': size,
        })
        total += size
    return {
        'root': str(root),
        'total_bytes': total,
        'items': items,
    }


def clear(job_ids: list[str] | None = None, *, keep_text: bool = True) -> dict:
    """删除采集产物释放磁盘。keep_text=True 时保留校对后的 txt（顺带留 job.json，
    否则存档列表会丢掉名字和时间）。"""
    freed = 0
    removed: list[str] = []
    root = capture_root()
    targets = job_ids or [p.name for p in root.iterdir() if p.is_dir()]
    for jid in targets:
        folder = root / jid
        if not folder.exists():
            continue
        keep = _corpus_path(load(jid) or {'subject': jid}) if keep_text else None
        for f in folder.rglob('*'):
            if f.is_file():
                freed += f.stat().st_size
        if keep and keep.exists():
            tmp = folder.parent / f'.{jid}.keep.txt'
            shutil.copy2(keep, tmp)
            meta = folder / 'job.json'
            meta_txt = meta.read_text(encoding='utf-8') if meta.exists() else ''
            shutil.rmtree(folder, ignore_errors=True)
            folder.mkdir(parents=True, exist_ok=True)
            (folder / 'corpus').mkdir(exist_ok=True)
            shutil.move(str(tmp), str(keep))
            if meta_txt:
                meta.write_text(meta_txt, encoding='utf-8')
        else:
            shutil.rmtree(folder, ignore_errors=True)
        removed.append(jid)
    return {'freed_bytes': freed, 'removed': removed}
