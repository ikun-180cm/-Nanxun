"""健康检查与系统自检接口。"""
from fastapi import APIRouter, Depends
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import get_db

router = APIRouter(tags=['health'])
settings = get_settings()


@router.get('/health')
def health() -> dict:
    """基础存活探针。"""
    return {'status': 'ok', 'app': settings.app_name}


@router.get('/health/db')
def health_db(db: Session = Depends(get_db)) -> dict:
    """数据库连通性检查。

    旧版写死 MySQL 的 VERSION()/DATABASE()，系统改用 SQLite 后探针自己报错，
    导致 /health/all 永远 degraded（假警报）。这里按方言分别取值。
    """
    try:
        dialect = db.get_bind().dialect.name
        if dialect == 'sqlite':
            version = db.execute(text('SELECT sqlite_version()')).scalar()
            row = db.execute(text('PRAGMA database_list')).first()
            dbname = row[2] if row else ''
        else:  # mysql / mariadb 等，保留旧行为
            version = db.execute(text('SELECT VERSION()')).scalar()
            dbname = db.execute(text('SELECT DATABASE()')).scalar()
        return {'status': 'ok', 'dialect': dialect, 'version': version, 'database': dbname}
    except Exception as exc:  # noqa: BLE001 - 探针需要把错误如实返回
        return {'status': 'error', 'detail': f'{type(exc).__name__}: {exc}'}


@router.get('/health/vector')
def health_vector() -> dict:
    """向量库连通性检查（同时会触发模型加载）。"""
    try:
        from app.rag import retriever

        info = retriever.stats()
        return {'status': 'ok', **info}
    except Exception as exc:  # noqa: BLE001
        return {'status': 'error', 'detail': f'{type(exc).__name__}: {exc}'}


@router.get('/health/llm')
def health_llm() -> dict:
    """大模型接入状态：未配 Key 时为 mock 模式。"""
    try:
        from app.services.llm import llm_status

        st = llm_status()
        return {'status': 'ok', 'ready': st['ready'], **st}
    except Exception as exc:  # noqa: BLE001
        return {'status': 'error', 'detail': f'{type(exc).__name__}: {exc}'}


@router.get('/health/emotion')
def health_emotion() -> dict:
    """情绪识别模型状态。"""
    try:
        from app.services import emotion

        return {'status': 'ok', **emotion.stats()}
    except Exception as exc:  # noqa: BLE001
        return {'status': 'error', 'detail': f'{type(exc).__name__}: {exc}'}


@router.get('/health/warmup')
def health_warmup() -> dict:
    """通话预热进度：开始/完成、每段耗时。"""
    from app.services import warmup

    return {'status': 'ok', **warmup.status()}


@router.post('/health/warmup')
def health_warmup_start() -> dict:
    """手动再热一次（重启后没等到自动预热、或中途失败时用）。"""
    from app.services import warmup

    return warmup.start()


@router.get('/health/all')
def health_all(db: Session = Depends(get_db)) -> dict:
    """汇总探针：一次看清所有依赖是否就绪。"""
    out: dict = {'status': 'ok', 'components': {}}

    out['components']['db'] = health_db(db)
    for name, fn in (('vector', health_vector), ('llm', health_llm), ('emotion', health_emotion)):
        try:
            out['components'][name] = fn()
        except Exception as exc:  # noqa: BLE001
            out['components'][name] = {'status': 'error', 'detail': f'{type(exc).__name__}: {exc}'}


    try:
        from app.services import warmup

        out['components']['warmup'] = {'status': 'ok', **warmup.status()}
    except Exception as exc:  # noqa: BLE001
        out['components']['warmup'] = {'status': 'error', 'detail': f'{type(exc).__name__}: {exc}'}

    if any(c.get('status') != 'ok' for c in out['components'].values()):
        out['status'] = 'degraded'
    return out


@router.post('/system/bye')
def system_bye() -> dict:
    """前端/启动器在关闭前调用：记一次「最后一次活着」，供下次启动判断补跑强度。

    只写时间戳，不做任何耗时工作 —— 关闭流程要快。
    """
    import datetime as _dt

    try:
        from app.services import system_state

        system_state.touch_on_exit()
        return {'ok': True, 'bye_at': _dt.datetime.now().isoformat(timespec='seconds')}
    except Exception as exc:  # noqa: BLE001 - 关闭流程不允许抛错
        return {'ok': False, 'detail': f'{type(exc).__name__}: {exc}'}

@router.post('/system/shutdown')
def system_shutdown() -> dict:
    """桌面版关闭时调用：请 uvicorn 正常退出（关 lifespan、落盘），而不是被 taskkill。"""
    try:
        from app.runtime import exit as exit_mod

        exit_mod.request_exit('desktop quit')
        return {'ok': True}
    except Exception as exc:  # noqa: BLE001
        return {'ok': False, 'detail': f'{type(exc).__name__}: {exc}'}

