"""扩展接口：查/换大模型、查/换语音服务、管插件。

三个接口对应用户提的三个需求：
  /providers/llm     —— 让用户选聊天用哪个大模型
  /providers/speech  —— 让用户选语音合成用哪个服务
  /providers/plugins —— 让用户装/启用自定义插件

读接口不鉴权（前端启动时就要知道有哪些可选），写接口要登录。
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.api.deps import current_user
from app.db import get_db
from app.models import User
from app.plugins import host as plugin_host
from app.providers import llm_catalog, speech

router = APIRouter(tags=['providers'])


class LlmIn(BaseModel):
    id: str


class SpeechIn(BaseModel):
    id: str


class ToggleIn(BaseModel):
    enabled: bool = True


class VoiceRateIn(BaseModel):
    rate: float


@router.get('/providers/voice')
def voice_pref() -> dict:
    """「她发语音」的当前比例（0~1）+ 默认值，给设置页的滑块用。"""
    from app.services import chat as chat_svc

    return {
        'rate': chat_svc.voice_rate(),
        'default': chat_svc.VOICE_REPLY_RATE,
    }


@router.post('/providers/voice')
def set_voice_pref(body: VoiceRateIn, user: User = Depends(current_user)) -> dict:
    """改「她发语音」的比例。

    存 `runtime/app_state.json` 而不是数据库：这是「这台机器当前怎么用」的偏好，
    改完立刻生效，不用重启。
    """
    from app.runtime import state
    from app.services import chat as chat_svc

    rate = max(0.0, min(1.0, float(body.rate)))
    state.set('voice_rate', rate)
    return {'ok': True, 'rate': chat_svc.voice_rate()}



@router.get('/providers')
def list_all() -> dict:
    """一次拿全，前端一个请求就能把「设置」页画出来。"""
    return {
        'llm': {'current': llm_catalog.describe(), 'items': llm_catalog.list_models()},
        'speech': {'current': speech.describe(), 'items': speech.list_providers()},
        'plugins': {'items': plugin_host.list_plugins(),
                    'hooks': plugin_host.HOOKS,
                    'root': str(plugin_host.PLUGIN_ROOT)},
    }


@router.get('/providers/gpu')
def gpu_route() -> dict:
    """显存信息：系统统一走云端，本地 TTS 由插件（MOD）自行接入。"""
    from app.services import vram

    return {
        'vram': vram.route('tts'),
        'local_tts': {'available': False, 'installed': False},
        'rule': '系统统一走云端语音服务；如需本地 TTS，请自行上传插件（MOD）对接 on_tts 钩子',
    }


@router.post('/providers/llm')
def select_llm(body: LlmIn, user: User = Depends(current_user)) -> dict:
    try:
        res = llm_catalog.select(body.id)
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc
    res['note'] = '已切换，下一轮对话生效'
    return res


@router.post('/providers/speech')
def select_speech(body: SpeechIn, user: User = Depends(current_user),
                  db: Session = Depends(get_db)) -> dict:
    try:
        res = speech.select(body.id)
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc

    # 克隆音色 ID 由硅基流动签发、绑在克隆用的模型上；换到别的引擎/服务商后
    # 旧 ID 不被识别，会静默退回预置音色。切引擎前明确提醒用户。
    from app.models import VoiceConfig

    has_clone = db.query(VoiceConfig).filter(
        VoiceConfig.user_id == user.id,
        VoiceConfig.engine == 'cosyvoice2',
        VoiceConfig.cloud_voice_id != '',
    ).count() > 0
    if has_clone and not speech.is_custom():
        res['clone_warning'] = (
            '你已配置了克隆音色。切换到当前语音服务后，原克隆音色 ID 不会被识别，'
            '人物会改用预置音色；如需保留克隆声音，请切回硅基流动 CosyVoice2，'
            '或为人物重新克隆一次。'
        )
    return res


@router.get('/providers/plugins')
def list_plugins() -> dict:
    return {'items': plugin_host.list_plugins(), 'hooks': plugin_host.HOOKS,
            'api_version': plugin_host.API_VERSION,
            'ctx_keys': list(plugin_host.CTX_KEYS),
            'timeout': plugin_host.HOOK_TIMEOUT,
            'budget': plugin_host.HOOK_BUDGET}


@router.get('/providers/plugins/selfcheck')
def plugins_selfcheck(user: User = Depends(current_user)) -> dict:
    """MOD 接口自检：版本握手 / 返回值 / 异常隔离 / 超时隔离 / manifest 合规。

    注意：这个路由必须写在 `/plugins/{plugin_id}/toggle` 之前，
    否则 'selfcheck' 会被当成 plugin_id。
    """
    return plugin_host.selfcheck()


@router.post('/providers/plugins/install')
async def install_plugin(file: UploadFile = File(...),
                         user: User = Depends(current_user)) -> dict:
    """第 8 条：上传自己写的 mod 包（zip），解到 plugins/ 并立即重新扫描。"""
    data = await file.read()
    try:
        return plugin_host.install_from_zip(data, file.filename or 'mod.zip')
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.delete('/providers/plugins/{plugin_id}')
def uninstall_plugin(plugin_id: str, user: User = Depends(current_user)) -> dict:
    """干净卸载一个 MOD：删目录、清启用状态、卸内存模块、重新扫描。"""
    try:
        return plugin_host.uninstall(plugin_id)
    except (ValueError, KeyError) as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post('/providers/plugins/reload')
def reload_plugins(user: User = Depends(current_user)) -> dict:
    """改完 plugin.py 不用重启后端，调这个重新加载。"""
    items = [p.to_dict() for p in plugin_host.scan(reload=True)]
    return {'ok': True, 'count': len(items), 'items': items}


@router.post('/providers/plugins/{plugin_id}/toggle')
def toggle_plugin(plugin_id: str, body: ToggleIn,
                  user: User = Depends(current_user)) -> dict:
    try:
        return plugin_host.toggle(plugin_id, body.enabled)
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc


# --------------------------------------------------------------------------
# 密钥托管：前端直接填 key，不再让人手改 .env 再重启
# --------------------------------------------------------------------------
class KeysIn(BaseModel):
    #: {field: value}，字段白名单见 services/secrets_store.FIELDS
    values: dict[str, str]


@router.get('/providers/keys')
def get_keys() -> dict:
    from app.services import secrets_store

    return secrets_store.status()


@router.post('/providers/keys')
def save_keys(body: KeysIn, user: User = Depends(current_user)) -> dict:
    from app.services import secrets_store

    return secrets_store.save(body.values)


@router.post('/providers/keys/test')
async def test_keys(user: User = Depends(current_user)) -> dict:
    """真打一次模型接口。返回真实回复或真实错误，不做「看起来通过」的假测试。"""
    import time

    from app.services import llm as llm_svc

    client = llm_svc.get_llm()
    started = time.time()
    try:
        reply = await client.chat(
            [{'role': 'user', 'content': '只回两个字：在的'}],
            temperature=0.2, max_tokens=16,
        )
        return {
            'ok': True,
            'mode': type(client).__name__,
            'latency_ms': int((time.time() - started) * 1000),
            'reply': (reply or '')[:40],
        }
    except Exception as exc:  # noqa: BLE001
        return {
            'ok': False,
            'mode': type(client).__name__,
            'latency_ms': int((time.time() - started) * 1000),
            'error': str(exc)[:200],
        }
