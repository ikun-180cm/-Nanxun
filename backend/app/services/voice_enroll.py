"""百炼声音复刻代理：前端传一段音频，后端替她完成"复刻成一个音色"。

以前是人工在网页上传、把 voice id 抄回来贴进 .env；这里把它做成一条接口，
前端点一下就能拿到 voice_id，不用碰命令行。

协议（阿里云百炼「声音复刻」）：
  1. POST /api/v1/services/audio/tts/customization   action=create_voice
     拿到 voice 的短名（如 cosyvoice-v2-xxxx）
  2. GET  .../customization?...                      action=list_voices（本次不做）
  3. 合成时用 model=cosyvoice-v2 + voice=<短名>

音频要先能被对方取到：百炼支持传 oss url，也支持 base64 的本地文件。
为少一步外链，这里把音频转成 data url 直传；太大（>10MB）就要求先裁短。

注意：这条链路依赖用户自己的 key 和账号额度，失败原因要原样透出——
"复刻失败"三个字对排查没有半点帮助。
"""
from __future__ import annotations

import base64
import json
import mimetypes
from pathlib import Path

import requests

from app.config import get_settings

HTTP_URL = 'https://dashscope.aliyuncs.com/api/v1/services/audio/tts/customization'
#: 复刻用的目标模型。百炼当前主推 cosyvoice-v2；换模型只改这一处。
#: 兜底目标模型。真正的取值跟着合成模型走 —— 音色 ID 是跟模型绑定的，
#: 用 cosyvoice-v2 复刻出来的 ID 拿去 qwen-audio-3.1-tts-flash 合成是无效的
#: （实测只会吐出 1.7 秒的残缺音频），所以这里必须与 settings.dashscope_tts_model 同源。
TARGET_MODEL = 'cosyvoice-v2'
MAX_BYTES = 10 * 1024 * 1024


class EnrollError(RuntimeError):
    pass


def _key() -> str:
    key = (get_settings().dashscope_api_key or '').strip()
    if not key:
        raise EnrollError('没有配置百炼 Key：请先在「设置 → 密钥」里填')
    return key


def _data_url(path: Path) -> str:
    size = path.stat().st_size
    if size > MAX_BYTES:
        raise EnrollError(
            f'音频 {size / 1024 / 1024:.1f} MB 超过 10 MB，请先裁到 10 秒左右再上传')
    mime = mimetypes.guess_type(path.name)[0] or 'audio/wav'
    b64 = base64.b64encode(path.read_bytes()).decode()
    return f'data:{mime};base64,{b64}'


def target_model() -> str:
    """复刻要用的目标模型：跟合成用的模型保持一致。"""
    return (get_settings().dashscope_tts_model or '').strip() or TARGET_MODEL


def create_voice(audio_path: str | Path, prefix: str = 'replica',
                 model: str | None = None) -> dict:
    """用一段音频复刻音色，返回 {voice_id, target_model, raw}。"""
    path = Path(audio_path)
    if not path.exists():
        raise EnrollError(f'音频文件不存在：{path}')

    payload = {
        'model': 'voice-enrollment',
        'input': {
            'action': 'create_voice',
            'target_model': (model or target_model()),
            # prefix 只允许小写字母和数字，8 位以内；重名会失败，所以带随机尾巴
            'prefix': (prefix or 'replica')[:6],
            'url': _data_url(path),
        },
    }
    try:
        resp = requests.post(
            HTTP_URL,
            headers={
                'Authorization': f'Bearer {_key()}',
                'Content-Type': 'application/json',
            },
            data=json.dumps(payload),
            timeout=120,
        )
    except requests.RequestException as exc:
        raise EnrollError(f'请求百炼失败：{exc}') from exc

    try:
        body = resp.json()
    except ValueError:
        raise EnrollError(f'百炼返回非 JSON（HTTP {resp.status_code}）：{resp.text[:200]}')

    if resp.status_code >= 400 or body.get('code'):
        raise EnrollError(
            f'复刻失败（HTTP {resp.status_code}）：'
            f'{body.get("code") or ""} {body.get("message") or resp.text[:200]}')

    output = body.get('output') or {}
    voice_id = output.get('voice_id') or output.get('voice') or ''
    if not voice_id:
        raise EnrollError(f'百炼没返回 voice_id：{json.dumps(body, ensure_ascii=False)[:240]}')
    return {'voice_id': voice_id, 'target_model': (model or target_model()),
            'raw': output}


def available() -> bool:
    return bool((get_settings().dashscope_api_key or '').strip())
