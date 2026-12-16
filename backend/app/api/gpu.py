"""云 GPU 选型接口：推荐列表、本机自检、SSH 解析、手动刷新。

设计边界（有意为之，见 services/gpu_market.py 的模块说明）：
  - 不做实时库存聚合：平台没有公开 API，硬做会非常脆弱
  - 不代收代付：需要商户资质，且等于转售云服务
  用户在我们这里选型、拿部署方案，付款与开机在平台自己的页面完成。
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app.api.deps import current_user
from app.models import User
from app.services import cloud_deploy as deploy_svc
from app.services import gpu_market as gm

router = APIRouter(prefix='/gpu', tags=['gpu'])


class SshIn(BaseModel):
    command: str = Field(default='', max_length=400)


class DeployIn(BaseModel):
    #: 前端可以直接给已解析好的字段；也可以把整条 ssh 指令丢进 command 让后端自己拆。
    #: 密码与私钥**只在内存中活一次**，不落库、不写日志。
    command: str = Field(default='', max_length=400)
    host: str = Field(default='', max_length=200)
    port: int = Field(default=0, ge=0, le=65535)
    user: str = Field(default='', max_length=64)
    password: str = Field(default='', max_length=200)
    key_text: str = Field(default='', max_length=8000)


class RefreshIn(BaseModel):
    platforms: list[str] | None = None


@router.get('/recommend')
def recommend(user: User = Depends(current_user)) -> dict:
    """符合条件（显存 12-24GB、带宽 ≥600GB/s）的云 GPU，按性价比排序。"""
    return gm.recommend()


@router.get('/local')
def local(user: User = Depends(current_user)) -> dict:
    """本机能不能扛住 VoxCPM2。

    判据是**显存够不够装下模型**：装不下时每步都要走 PCIe，
    实测慢约 60 倍（46 秒一句）。
    """
    return gm.check_local_gpu()


@router.post('/parse-ssh')
def parse_ssh(body: SshIn, user: User = Depends(current_user)) -> dict:
    """把用户从平台复制的 ssh 指令拆成主机/端口/用户。

    让用户分别填三个字段出错率很高，而平台页面上能一键复制的
    就是这一整行，直接粘进来自动拆最省事。
    """
    return gm.parse_ssh(body.command)


@router.post('/refresh')
def refresh(body: RefreshIn | None = None,
            user: User = Depends(current_user)) -> dict:
    """手动触发一次价格重抓。

    抓不到的平台会**保留上次的价格**并如实回报失败原因，
    绝不用猜的数据覆盖已知价格。
    """
    return gm.refresh(body.platforms if body else None)


@router.post('/deploy')
def deploy(body: DeployIn, user: User = Depends(current_user)) -> dict:
    """远程把 VoxCPM2 服务装到用户的云机器上。

    立刻返回 job_id，实际工作在后台线程里跑（装 torch + 下 4.6GB 模型要十几分钟），
    前端轮询 /api/gpu/deploy/{job_id} 拿实时日志和进度。
    """
    host, port, uname = body.host.strip(), body.port or 22, body.user.strip() or 'root'
    if body.command.strip():
        parsed = gm.parse_ssh(body.command)
        if not parsed.get('ok'):
            raise HTTPException(400, parsed.get('message', 'SSH 指令无法解析'))
        host, port, uname = parsed['host'], parsed['port'], parsed['user']
    if not host:
        raise HTTPException(400, '请提供云主机的登录信息（粘贴 ssh 指令，或填主机与用户名）')
    if not body.password and not body.key_text.strip():
        raise HTTPException(400, '请提供登录密码或私钥')

    job = deploy_svc.start(host=host, port=port, user=uname,
                           password=body.password, key_text=body.key_text)
    return {'job_id': job.job_id, 'host': host, 'port': port, 'user': uname}


@router.get('/deploy/{job_id}')
def deploy_status(job_id: str, since: int = 0,
                  user: User = Depends(current_user)) -> dict:
    """读部署进度。since 用于增量拉日志，避免每次重传全部。"""
    job = deploy_svc.get_job(job_id)
    if job is None:
        raise HTTPException(404, '这个部署任务不存在或已过期')
    d = job.to_dict()
    total = len(job.logs)
    if since > 0:
        d['logs'] = job.logs[since:]
    d['log_total'] = total
    return d
