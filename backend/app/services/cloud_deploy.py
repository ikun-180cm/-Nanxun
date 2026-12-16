"""云端 GPU 服务的 SSH 自动部署。

用户在「云 GPU 选型」页填平台给的登录信息，我们远程把 VoxCPM2 服务装起来，
用户不需要敲任何命令。装完返回服务地址，主后端就能用它合成语音。

**安全约定**：
  - 密码/私钥**只在内存里活一次**，不落库、不写日志、不回显。
  - host key 不做校验（AutoAddPolicy）。云实例每次开机 host key 都可能变，
    强制校验会让用户根本连不上；这里以"用户自己填的地址"为信任起点。
    代价是理论上可被中间人攻击——对局域网/个人云实例的场景可以接受。

**进度**：部署是长任务（装 torch 要几分钟），所以跑在后台线程里，
前端轮询 /api/gpu/deploy/{job_id} 拿日志和状态。
"""
from __future__ import annotations

import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

#: 要传到云端的文件。deploy.sh 会在云端完成建环境、装依赖、下模型、起服务全流程。
#: 本文件位于 proj/backend/app/services/，所以要上溯四层才到 proj/。
CLOUD_DIR = Path(__file__).resolve().parents[2] / 'cloud'
UPLOAD_FILES = ['deploy.sh', 'voxcpm_service.py']

#: 单条日志保留上限，防止长时间部署把内存吃光
MAX_LOG_LINES = 400


class DeployError(Exception):
    """部署失败，message 面向用户，不带堆栈。"""


@dataclass
class DeployJob:
    job_id: str
    host: str
    port: int
    user: str
    status: str = 'pending'          # pending|running|ok|failed
    step: str = '准备中'
    progress: int = 0                # 0-100，仅用于进度条
    logs: list[str] = field(default_factory=list)
    service_url: str = ''
    error: str = ''
    gpu: str = ''
    started_at: float = field(default_factory=time.time)
    finished_at: float = 0.0

    def log(self, line: str) -> None:
        for raw in str(line).splitlines():
            s = raw.rstrip()
            if not s:
                continue
            self.logs.append(s)
        if len(self.logs) > MAX_LOG_LINES:
            del self.logs[: len(self.logs) - MAX_LOG_LINES]

    def to_dict(self) -> dict:
        return {
            'job_id': self.job_id,
            'host': self.host,
            'port': self.port,
            'user': self.user,
            'status': self.status,
            'step': self.step,
            'progress': self.progress,
            'logs': self.logs[-120:],
            'service_url': self.service_url,
            'error': self.error,
            'gpu': self.gpu,
            'elapsed': round((self.finished_at or time.time()) - self.started_at, 1),
        }


#: 进程内的任务表。不落库：部署日志是一次性的，且含主机信息，
#: 重启后本来也该让用户重新发起。
_jobs: dict[str, DeployJob] = {}
_lock = threading.Lock()


def get_job(job_id: str) -> DeployJob | None:
    return _jobs.get(job_id)


def start(host: str, port: int, user: str, password: str = '',
          key_text: str = '') -> DeployJob:
    """发起一次部署。立刻返回，实际工作在后台线程里跑。"""
    job = DeployJob(job_id=uuid.uuid4().hex[:12], host=host, port=port, user=user)
    with _lock:
        _jobs[job.job_id] = job
        # 只留最近 20 个任务，避免长跑的内存堆积
        if len(_jobs) > 20:
            for k in sorted(_jobs, key=lambda x: _jobs[x].started_at)[:-20]:
                _jobs.pop(k, None)
    threading.Thread(
        target=_run, args=(job, password, key_text), daemon=True).start()
    return job


def _connect(job: DeployJob, password: str, key_text: str):
    try:
        import paramiko
    except ImportError as exc:
        raise DeployError('后端缺少 paramiko，无法远程部署（请先 pip install paramiko）') from exc

    client = paramiko.SSHClient()
    # 云实例每次开机 host key 都可能变，强制校验会让用户根本连不上。
    # 信任起点是"用户自己填的这台机器"。
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())

    kwargs: dict = {
        'hostname': job.host, 'port': job.port, 'username': job.user,
        'timeout': 20, 'banner_timeout': 30, 'auth_timeout': 30,
        'allow_agent': False, 'look_for_keys': False,
    }
    if key_text.strip():
        import io
        for cls in (paramiko.Ed25519Key, paramiko.RSAKey, paramiko.ECDSAKey):
            try:
                kwargs['pkey'] = cls.from_private_key(io.StringIO(key_text))
                break
            except Exception:  # noqa: BLE001
                continue
        else:
            raise DeployError('私钥格式无法识别（支持 Ed25519 / RSA / ECDSA）')
    else:
        kwargs['password'] = password

    try:
        client.connect(**kwargs)
    except Exception as exc:  # noqa: BLE001
        raise DeployError(_friendly_auth_error(exc, job)) from exc
    return client


def _friendly_auth_error(exc: Exception, job: DeployJob) -> str:
    """把 paramiko 的英文异常翻译成用户能照着做的提示。

    这一层不能省：用户看到的原文是
    "NoValidConnectionsError: [Errno None] Unable to connect to port 59"，
    完全不知道该改什么。
    """
    name = type(exc).__name__
    text = str(exc).lower()
    if 'authentication' in name.lower() or 'auth' in text:
        return (f'{job.user}@{job.host}:{job.port} 密码或密钥不对。'
                f'请回平台页面重新复制一次（注意密码里可能含特殊字符）。')
    if 'timed out' in text or 'timeout' in name.lower():
        return (f'连接 {job.host}:{job.port} 超时。'
                f'请确认实例已开机、地址和端口没抄错，'
                f'且平台的安全组放行了该端口。')
    if 'novalidconnections' in name.lower() or 'refused' in text:
        return (f'{job.host}:{job.port} 连不上。'
                f'通常是实例没开机、端口写错，或平台的防火墙没放行。')
    if 'unreachable' in text or 'getaddrinfo' in text or 'name or service' in text:
        return f'找不到主机 {job.host}，地址可能抄错了。'
    if 'private key' in text or 'not a valid' in text:
        return '私钥文件格式不对，或者贴的不是私钥内容。'
    return f'SSH 连接失败：{type(exc).__name__}: {exc}'


def _run(job: DeployJob, password: str, key_text: str) -> None:
    client = None
    try:
        job.status = 'running'
        job.step = '正在连接云主机'
        job.progress = 3
        job.log(f'连接 {job.user}@{job.host}:{job.port}')
        client = _connect(job, password, key_text)
        job.log('✓ 连接成功')

        # ---- 1. 探硬件 ----
        job.step = '检查云端显卡'
        job.progress = 8
        out = _exec(client, 'nvidia-smi --query-gpu=name,memory.total '
                            '--format=csv,noheader 2>&1 || true')
        job.log(f'nvidia-smi: {out.strip() or "(无输出)"}')
        if 'NVIDIA' not in out and 'nvidia-smi' not in out:
            raise DeployError(
                '这台机器上没有检测到 NVIDIA 显卡。VoxCPM2 在纯 CPU 上跑一次要 900 多秒，'
                '无法用于对话。请在平台上换一台带 GPU 的实例。')
        job.gpu = out.strip().splitlines()[0]
        if 'MiB' in job.gpu:
            try:
                mb = int(job.gpu.split(',')[-1].strip().split()[0])
                if mb < 8000:
                    job.log(f'⚠ 显存只有 {mb/1024:.1f}GB，'
                            f'VoxCPM2 需要约 5.5GB，可能会因溢出而变慢')
            except Exception:  # noqa: BLE001
                pass

        # ---- 2. 检查环境 ----
        job.step = '检查云端环境'
        job.progress = 14
        py = _exec(client, 'python3 --version 2>&1 || python --version 2>&1 || echo NO_PY')
        job.log(f'Python: {py.strip()}')
        if 'NO_PY' in py:
            raise DeployError('这台机器上找不到 python3，请换一个带 Python 的镜像。')
        disk = _exec(client, "df -h / | tail -1 | awk '{print $4}'")
        job.log(f'根分区可用空间: {disk.strip()}（模型需要约 5GB）')

        # ---- 3. 上传 ----
        job.step = '上传部署文件'
        job.progress = 20
        remote_dir = '/root/voxcpm-cloud'
        _exec(client, f'mkdir -p {remote_dir}/run')
        sftp = client.open_sftp()
        try:
            for name in UPLOAD_FILES:
                local = CLOUD_DIR / name
                if not local.is_file():
                    raise DeployError(f'缺少部署文件 {local}')
                sftp.put(str(local), f'{remote_dir}/{name}')
                job.log(f'  ↑ {name} ({local.stat().st_size // 1024} KB)')
        finally:
            sftp.close()
        _exec(client, f'chmod +x {remote_dir}/deploy.sh')
        job.log('✓ 文件已上传')

        # ---- 4. 跑部署脚本（长任务，流式输出）----
        job.step = '安装依赖并下载模型（约 5-15 分钟）'
        job.progress = 25
        job.log('开始执行 deploy.sh，这一步最久（要装 torch 和下载 4.6GB 模型）…')
        code = _exec_stream(client, f'cd {remote_dir} && bash deploy.sh 2>&1', job)
        if code != 0:
            tail = '\n'.join(job.logs[-6:])
            raise DeployError(
                f'部署脚本执行失败（退出码 {code}）。最后几行日志：\n{tail}')

        # ---- 5. 取服务地址 ----
        job.step = '确认服务可访问'
        job.progress = 92
        ip = _exec(client, "curl -fsS --max-time 5 ifconfig.me 2>/dev/null "
                           "|| hostname -I | awk '{print $1}'").strip().splitlines()
        public = ip[0].strip() if ip and ip[0].strip() else job.host
        port = _exec(client, "grep -oP 'PORT=\\K[0-9]+' /root/voxcpm-cloud/run/*.pid 2>/dev/null "
                             "|| echo 9880").strip() or '9880'
        health = _exec(client, 'curl -fsS --max-time 10 http://127.0.0.1:9880/health || echo FAIL')
        if 'FAIL' in health or '"model_loaded"' not in health:
            raise DeployError('服务已启动，但自检没通过。请查看云端日志：'
                              'tail -f /root/voxcpm-cloud/run/service.log')
        job.log(f'health: {health.strip()[:200]}')

        job.service_url = f'http://{public}:{port}'
        job.progress = 100
        job.step = '部署完成'
        job.status = 'ok'
        job.log(f'✓ 云端服务地址：{job.service_url}')
        job.log('请在平台控制台放行该端口，否则本机访问不到。')

    except DeployError as exc:
        job.status = 'failed'
        job.error = str(exc)
        job.step = '部署失败'
        job.log(f'✗ {exc}')
    except Exception as exc:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        job.status = 'failed'
        job.error = f'{type(exc).__name__}: {exc}'
        job.step = '部署失败'
        job.log(f'✗ 意外错误：{job.error}')
    finally:
        job.finished_at = time.time()
        if client is not None:
            try:
                client.close()
            except Exception:  # noqa: BLE001
                pass


def _exec(client, cmd: str, timeout: int = 120) -> str:
    _in, out, err = client.exec_command(cmd, timeout=timeout)
    text = out.read().decode('utf-8', 'ignore')
    etext = err.read().decode('utf-8', 'ignore')
    return text + etext


def _exec_stream(client, cmd: str, job: DeployJob, timeout: int = 3600) -> int:
    """执行长命令并把输出实时写进 job.log。

    为什么要流式：装 torch + 下载 4.6GB 模型要十几分钟，
    如果等命令跑完才返回，用户在这十几分钟里看不到任何反馈，
    会以为卡死了。
    """
    _in, out, err = client.exec_command(cmd, timeout=timeout, get_pty=True)
    chan = out.channel
    buf = ''
    deadline = time.time() + timeout
    while True:
        if chan.recv_ready():
            chunk = chan.recv(4096).decode('utf-8', 'ignore')
            buf += chunk
            while '\n' in buf:
                line, buf = buf.split('\n', 1)
                job.log(line)
                # 用关键行推一点进度，让进度条不是死的
                low = line.lower()
                if 'step 3/6' in line or '安装依赖' in line:
                    job.progress = max(job.progress, 35)
                elif 'step 4/6' in line or '下载模型' in line:
                    job.progress = max(job.progress, 55)
                elif 'step 5/6' in line or '启动服务' in line:
                    job.progress = max(job.progress, 78)
                elif 'step 6/6' in line or '自检' in line:
                    job.progress = max(job.progress, 88)
        elif chan.exit_status_ready() and not chan.recv_ready():
            break
        if time.time() > deadline:
            raise DeployError('部署超时（超过 60 分钟）')
        time.sleep(0.2)
    if buf.strip():
        job.log(buf)
    return chan.recv_exit_status()
