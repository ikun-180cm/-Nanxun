"""桌宠层的接口：状态、切换来源、上传图片、本地播放器反代。"""
from __future__ import annotations

import logging

import time
from pathlib import Path

import httpx
from fastapi import (APIRouter, Depends, File, HTTPException, Request,
                     UploadFile, status)
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field

from app.api.deps import current_user_flexible
from app.models import User
from app.services import deskpet

# 播放器一屏要拉十几个素材（rig / layers / 每张切片 / 脚本）。
# 每次都新建连接的话每个 0.6~0.9 秒，加起来就是「卡在载入形象…」。
# 所以：复用连接 + 进程内缓存（5 分钟）。
_client = httpx.Client(timeout=15.0, limits=httpx.Limits(
    max_keepalive_connections=8, max_connections=16))
_cache: dict[str, tuple[float, bytes, str]] = {}
CACHE_TTL = 300.0
CACHE_MAX_BYTES = 64 * 1024 * 1024


def _new_client() -> httpx.Client:
    return httpx.Client(timeout=15.0, limits=httpx.Limits(
        max_keepalive_connections=8, max_connections=16))


def _get(path: str, params: dict):
    """带一次重试的取数：8796 重启后，连接池里会留着已失效的长连接，
    复用它们必然超时，表现出来就是桌宠整片黑 + `取不到 livliv.html`。
    碰到 HTTPError 就把连接池换掉重试一次，用户不用重启后端。"""
    global _client
    url = f'{deskpet.LOCAL_BASE}/{path}'
    try:
        return _client.get(url, params=params)
    except httpx.HTTPError:
        try:
            _client.close()
        except Exception as exc:
            logging.getLogger(__name__).debug('忽略异常：exc', exc)
        _client = _new_client()
        return _client.get(url, params=params)

router = APIRouter(prefix='/deskpet', tags=['deskpet'])


class DeskpetIn(BaseModel):
    persona_id: int | None = None
    source: str | None = None
    image: str | None = None
    project: str | None = None
    character: str | None = None
    camera: bool | None = None
    opacity: float | None = Field(default=None, ge=0.1, le=1.0)
    scale: float | None = Field(default=None, ge=0.3, le=3.0)
    bottom: float | None = Field(default=None, ge=-50, le=80)


def _pid(persona_id: int | None, user_id: int | None) -> int:
    """没带人格 id 就落到「我正在扮演的那个人格」。

    之前 status 不带 id 会读到 persona 0 那个桶（默认值 1.0/1.0），
    而设置页保存时又可能正好没拿到 personaId，于是写桶 0、
    聊天页读真实人格 → 表现为「参数每次都被重置成默认」。
    """
    if persona_id:
        return int(persona_id)
    if user_id:
        try:
            from app.services import persona as persona_svc
            active = persona_svc.get_active_persona(user_id)
            if active and active.get('id'):
                return int(active['id'])
        except Exception as exc:
            logging.getLogger(__name__).debug('忽略异常：exc', exc)
    return 0


@router.get('/status')
def get_status(persona_id: int | None = None,
               user: User = Depends(current_user_flexible)) -> dict:
    """桌宠配置按人格隔离（第 8 项）：前端把当前人格的 id 带上来。"""
    return deskpet.status(_pid(persona_id, getattr(user, 'id', None)))


@router.post('/characters/import')
async def import_character(file: UploadFile = File(...)) -> dict:
    raw = await file.read()
    if len(raw) > 200 * 1024 * 1024:
        raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, '包太大（上限 200MB）')
    try:
        return deskpet.install_pack(file.filename or 'pack.livliv', raw)
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc


@router.get('/characters')
def list_characters() -> list[dict]:
    """角色包列表（第四章「书虫形象」下拉用）。

    必须声明在 `/characters/{path:path}` 之前，否则会被路径参数吃掉。
    """
    return deskpet.characters()


@router.post('/characters/scan')
def scan_characters() -> dict:
    """第 5 条：扫各盘符根目录下的 livliv，把找到的角色包搬进角色库并登记。"""
    return deskpet.scan_livliv()


@router.post('/start')
def start() -> dict:
    """已废弃：播放器内置进后端，不再需要拉起 8796。

    保留这个路由只为老前端不报 404。
    """
    return {'ok': True, 'deprecated': True,
            'message': '播放器已内置，不需要启动 RuiC-2D'}


@router.post('/config')
def set_config(body: DeskpetIn,
               user: User = Depends(current_user_flexible)) -> dict:
    payload = body.model_dump()
    pid = payload.pop('persona_id', None)
    return deskpet.save(_pid(pid, getattr(user, 'id', None)), **payload)


@router.post('/image')
async def upload_image(file: UploadFile = File(...),
                       persona_id: int | None = None) -> dict:
    raw = await file.read()
    if len(raw) > 12 * 1024 * 1024:
        raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, '图片太大（上限 12MB）')
    try:
        return deskpet.save_image(file.filename or 'pet.png', raw, persona_id)
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc


@router.get('/image/{name}')
def get_image(name: str) -> FileResponse:
    try:
        path = deskpet.image_path(name)
    except FileNotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, '没有这张图') from exc
    if not path.exists():
        raise HTTPException(status.HTTP_404_NOT_FOUND, '文件已不在')
    return FileResponse(str(path))


@router.get('/probe', include_in_schema=False)
def probe(mode: str = 'auto') -> Response:
    """临时自检页：验证「同源 iframe / 图片 + 半透明卡」在真实浏览器里成不成。
    用法：/api/deskpet/probe（形象）、/api/deskpet/probe?mode=image（自己的图）。"""
    st = deskpet.status()
    if mode == 'image' and st['image']:
        stage = (f'<img class="pic" src="/api/deskpet/image/{st["image"]}">'
                 f'<div class="veil"></div>')
        note = '图片层：白底会被 multiply 融进纸色'
    else:
        stage = f'<iframe src="{deskpet.player_url()}" allow="microphone; camera"></iframe>'
        note = '形象层：ta 应该从左边和底部露出来'
    if mode == 'direct':
        # 直连 8796 是「编辑器同源广播」的前提（BroadcastChannel 只在同源生效），
        # 这里留一个对照页：整片发灰 = 跨源 iframe 被画了深底。
        stage = (f'<iframe src="{deskpet.LOCAL_BASE}/public/player.html'
                 f'?project={deskpet.DEFAULTS["project"]}&bg=transparent"'
                 f' allow="microphone; camera"></iframe>')
        note = '直连 8796：如果整片发灰，说明跨源 iframe 被画了深底'
    html = f"""<!doctype html><meta charset="utf-8">
<style>
 body{{margin:0;height:100vh;background:#FAF7F2;font:14px/1.6 sans-serif}}
 iframe,.pic{{position:fixed;inset:0;width:100%;height:100%;border:0;z-index:0}}
 .pic{{object-fit:contain;object-position:right bottom;
   -webkit-mask-image:radial-gradient(120% 96% at 62% 62%,#000 52%,rgba(0,0,0,.55) 74%,transparent 92%);
   mask-image:radial-gradient(120% 96% at 62% 62%,#000 52%,rgba(0,0,0,.55) 74%,transparent 92%)}}
 .veil{{position:fixed;inset:0;z-index:0;background:linear-gradient(180deg,
   rgba(250,247,242,.10),rgba(250,247,242,0) 42%,rgba(250,247,242,.22))}}
 .card{{position:fixed;left:22%;top:8%;width:56%;height:84%;z-index:1;
   background:rgba(250,247,242,.90);border-radius:20px;
   box-shadow:0 18px 40px rgba(43,38,34,.10);padding:24px;box-sizing:border-box}}
</style>
{stage}
<div class="card"><b>桌面形象自检</b><br>{note}<br>
 卡上是正常背景；边缘露出来的那部分才该像「一个人站在屋里」。<br>
 当前来源：{st['source']} / {st['kind']}</div>
"""
    return Response(content=html, media_type='text/html; charset=utf-8')


def _safe_file(root: Path, path: str) -> Path:
    """把 URL 路径锁在 root 里（挡住 ../ 与绝对路径）。"""
    base = root.resolve()
    target = (base / path).resolve()
    if target != base and base not in target.parents:
        raise HTTPException(status.HTTP_404_NOT_FOUND, '没有这个文件')
    if not target.is_file():
        raise HTTPException(status.HTTP_404_NOT_FOUND, '没有这个文件')
    return target


@router.get('/livliv/{path:path}')
def get_livliv(path: str) -> FileResponse:
    """内置的 LivLiv 播放页与运行时（替代原来的 8796 反代）。"""
    target = _safe_file(deskpet.LIVLIV_PLAYER_DIR, path)
    # .mjs 不在 mimetypes 里，会被当成 text/plain，浏览器拒绝当模块加载。
    media = {
        '.mjs': 'text/javascript; charset=utf-8',
        '.js': 'text/javascript; charset=utf-8',
        '.css': 'text/css; charset=utf-8',
        '.html': 'text/html; charset=utf-8',
        '.json': 'application/json; charset=utf-8',
        '.wasm': 'application/wasm',
        '.svg': 'image/svg+xml',
    }.get(target.suffix.lower())
    return FileResponse(str(target), media_type=media,
                        headers={'cache-control': 'no-cache'})


@router.get('/characters/{path:path}')
def get_character_asset(path: str) -> FileResponse:
    """角色库：index.json / 封面 / 头像 / *.livliv 包。"""
    return FileResponse(str(_safe_file(deskpet.livliv_dir(), path)),
                        headers={'cache-control': 'no-cache'})


@router.get('/pet/{path:path}')
def proxy_pet(path: str, request: Request) -> Response:
    """老地址：`/pet/...` 迁到内置目录，仍对外可用，不再依赖 8796。"""
    return get_livliv(path)
