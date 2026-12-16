"""API 依赖：令牌签发与校验。

采用 HMAC 签名的自包含令牌（user_id + 签发时间），不引入额外依赖。
对毕业设计场景足够：无需服务端会话表，重启后旧令牌仍可用。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import time

from fastapi import Depends, Header, HTTPException, Query, status
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import get_db
from app.models import User

settings = get_settings()

#: 令牌有效期（秒），默认 30 天
TOKEN_TTL = 30 * 24 * 3600


def hash_password(password: str, salt: str | None = None) -> str:
    """PBKDF2-HMAC-SHA256 加盐哈希，返回 salt$hash。"""
    salt = salt or base64.b16encode(hashlib.sha256(str(time.time()).encode()).digest()[:8]).decode()
    dk = hashlib.pbkdf2_hmac('sha256', password.encode(), salt.encode(), 120_000)
    return f'{salt}${base64.b16encode(dk).decode()}'


def verify_password(password: str, stored: str) -> bool:
    try:
        salt, _, _ = stored.partition('$')
    except ValueError:
        return False
    if not salt:
        return False
    return hmac.compare_digest(hash_password(password, salt), stored)


def _secret() -> bytes:
    """签名密钥：配置优先；否则用 runtime/jwt_secret 里的随机值（首次自动生成）。

    路径相对项目根推导，不写盘符——换机器/打包成 app 都能用。
    """
    if settings.jwt_secret:
        return settings.jwt_secret.encode()
    from pathlib import Path

    from app.config import BACKEND_DIR

    f = Path(BACKEND_DIR) / 'runtime' / 'jwt_secret'
    try:
        if f.is_file():
            cached = f.read_text('utf-8').strip()
            if cached:
                return cached.encode()
        f.parent.mkdir(parents=True, exist_ok=True)
        secret = base64.urlsafe_b64encode(os.urandom(32)).decode()
        f.write_text(secret, 'utf-8')
        return secret.encode()
    except Exception:  # noqa: BLE001 - 落盘失败也要能签令牌（只是重启后会失效）
        return base64.urlsafe_b64encode(os.urandom(32)).decode().encode()


def create_token(user_id: int) -> str:
    payload = json.dumps({'uid': user_id, 'iat': int(time.time())}, separators=(',', ':'))
    b = base64.urlsafe_b64encode(payload.encode()).rstrip(b'=')
    sig = hmac.new(_secret(), b, hashlib.sha256).digest()
    return f'{b.decode()}.{base64.urlsafe_b64encode(sig).rstrip(b"=").decode()}'


def parse_token(token: str) -> int | None:
    try:
        b, sig = token.split('.')
        expect = hmac.new(_secret(), b.encode(), hashlib.sha256).digest()
        got = base64.urlsafe_b64decode(sig + '=' * (-len(sig) % 4))
        if not hmac.compare_digest(expect, got):
            return None
        data = json.loads(base64.urlsafe_b64decode(b + '=' * (-len(b) % 4)))
        if time.time() - data.get('iat', 0) > TOKEN_TTL:
            return None
        return int(data['uid'])
    except Exception:
        return None


def current_user(
    authorization: str | None = Header(default=None),
    db: Session = Depends(get_db),
) -> User:
    """从 Authorization: Bearer <token> 解析当前用户。"""
    if not authorization or not authorization.lower().startswith('bearer '):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, '缺少访问令牌')
    uid = parse_token(authorization.split(' ', 1)[1].strip())
    if uid is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, '令牌无效或已过期')
    user = db.get(User, uid)
    if not user:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, '用户不存在')
    return user


def current_user_flexible(
    authorization: str | None = Header(default=None),
    token: str | None = Query(default=None),
    db: Session = Depends(get_db),
) -> User:
    """允许从请求头**或查询参数**传令牌。

    音频、图片这类要交给浏览器原生标签加载的资源没法自定义请求头
    （<audio src> / <img src>），只能把令牌挂在查询参数上。
    """
    raw = None
    if authorization and authorization.lower().startswith('bearer '):
        raw = authorization.split(' ', 1)[1].strip()
    elif token:
        raw = token
    if not raw:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, '缺少访问令牌')
    uid = parse_token(raw)
    if uid is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, '令牌无效或已过期')
    user = db.get(User, uid)
    if not user:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, '用户不存在')
    return user
