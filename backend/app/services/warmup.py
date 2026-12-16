"""启动预热：把「第一句话」的成本从用户身上挪到开机那几十秒。

实测（本机 4GB 3050，CPU 推理）冷启动开销：
    情绪模型加载 19.8s、记忆向量模型 ~7s、大模型首次连接 43s、TTS 首次 ~3.4s
热起来之后同样一条链路是：情绪 ~0.1s、记忆 ~0.1s、大模型 ~3.5s、TTS ~2.2s。

用户开机后第一次打电话，如果正好撞上冷启动，就是二十几秒的沉默——
这不是网络慢，是模型还没进内存。所以在服务启动后起一个后台线程依次把它们叫醒：
不阻塞启动、失败只打印、不影响任何接口。
"""
from __future__ import annotations

import threading
import time

_LOCK = threading.Lock()
_STATE: dict = {'running': False, 'done': False, 'step': '', 'log': []}


def _note(step: str, ms: int) -> None:
    _STATE['step'] = step
    _STATE['log'].append({'step': step, 'ms': ms, 'at': time.strftime('%H:%M:%S')})
    if len(_STATE['log']) > 20:
        _STATE['log'] = _STATE['log'][-20:]


def _run(user_id: int) -> None:
    from app.services import emotion as emo_svc
    from app.services import persona as persona_svc

    try:
        t = time.time()
        emo_svc.analyze('今天有点累')
        _note('情绪模型', int((time.time() - t) * 1000))
    except Exception as exc:  # noqa: BLE001
        _note(f'情绪模型失败 {type(exc).__name__}', 0)

    try:
        t = time.time()
        p = persona_svc.get_active_persona(user_id)
        pid = (p.get('id') if isinstance(p, dict) else getattr(p, 'id', None))
        _note('记忆向量', int((time.time() - t) * 1000))
    except Exception as exc:  # noqa: BLE001
        _note(f'记忆向量失败 {type(exc).__name__}', 0)

    try:
        t = time.time()
        from app.services import persona_kb

        p = persona_svc.get_active_persona(user_id)
        pid = (p.get('id') if isinstance(p, dict) else getattr(p, 'id', None))
        if pid:
            persona_kb.search(int(pid), '你好', top_k=1)
        _note('人格知识库', int((time.time() - t) * 1000))
    except Exception as exc:  # noqa: BLE001
        _note(f'人格知识库失败 {type(exc).__name__}', 0)

    try:
        t = time.time()
        from app.services import tts_cloud

        if tts_cloud.available():
            tts_cloud.speak('嗯。', None)
        _note('语音合成通道', int((time.time() - t) * 1000))
    except Exception as exc:  # noqa: BLE001
        _note(f'语音通道失败 {type(exc).__name__}', 0)

    try:
        from app.services import llm as llm_svc

        client = llm_svc.get_llm()
        if not client.is_mock:
            import asyncio

            t = time.time()
            asyncio.run(client.chat([{'role': 'user', 'content': '在吗'}],
                                    max_tokens=8))
            _note('大模型连接', int((time.time() - t) * 1000))
    except Exception as exc:  # noqa: BLE001
        _note(f'大模型连接失败 {type(exc).__name__}', 0)

    _STATE['running'] = False
    _STATE['done'] = True
    _STATE['step'] = '完成'


def start(user_id: int = 34) -> dict:
    """后台预热。重复调用无副作用。user_id 只用来取一份真实人格做检索。"""
    with _LOCK:
        if _STATE['running']:
            return {'ok': True, 'message': '已在预热中'}
        _STATE['running'] = True
        _STATE['done'] = False

    th = threading.Thread(target=_run, args=(user_id,), daemon=True,
                          name='warmup')
    th.start()
    return {'ok': True, 'message': '已开始预热（不阻塞启动）'}


def status() -> dict:
    return {
        'running': _STATE['running'],
        'done': _STATE['done'],
        'step': _STATE['step'],
        'log': list(_STATE['log']),
    }
