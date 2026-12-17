"""FastAPI 应用入口。"""
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

from app.api import (asr, backup, capture, chat, clock, deskpet, gpu, health, import_jobs, importer, kb,
                     topology, memory, persona, persona_profile, proactive, providers, setup, tts, user,
                     voice_clone, weekly)
from app.config import get_settings

settings = get_settings()


def _warm_up() -> None:
    """后台把首次请求要用的模型先加载好。

    不预热的话，用户重启后端后发的第一句话会卡十几秒（情绪模型 + bge-m3 编码
    + 语料库都在等这一句），前端就一直转「正在输入」。这里用守护线程跑，
    加载失败只打日志，不影响服务可用。
    """
    import threading

    def run() -> None:
        import time as _time

        # 先做两件「便宜但必须做」的事，它们不占 CPU 大块：
        #   1) 把语料库向量读进内存（talk.npz，约 2.5 秒）——不读的话第一句话要等它；
        #   2) 给大模型发一个 1 token 的探活请求——第一次 HTTPS 建连 + 服务端排队
        #      实测要 9 秒，暖过的连接只要 1.3 秒。
        try:
            from app.rag import retriever as _retr
            _retr._get_store()
            print('[startup] 语料库已载入', flush=True)
        except Exception as exc:  # noqa: BLE001
            print(f'[startup] 语料库载入失败（忽略）：{type(exc).__name__}: {exc}', flush=True)
        try:
            import asyncio as _asyncio

            from app.services.llm import get_llm as _get_llm
            _kk = _get_llm()
            if not _kk.is_mock:
                # chat() 是协程：直接调用只会得到 coroutine 对象，
                # 探活请求根本没发出去（RuntimeWarning: never awaited）。
                _asyncio.run(_kk.chat([{'role': 'user', 'content': 'ping'}], max_tokens=1))
                print('[startup] 大模型连接已预热', flush=True)
        except Exception as exc:  # noqa: BLE001
            print(f'[startup] 大模型预热失败（忽略）：{type(exc).__name__}: {exc}', flush=True)

        # 再让用户的开场白跑干净：这台机器上 bge-m3 与情绪模型各要 20 秒纯 CPU，
        # 开机就抢会把第一句话顶到 20 秒以上。延时期间召回/记忆走降级（空结果），
        # 但事实注入和提示词照常，回复质量不受影响；模型读完自动恢复完整能力。
        _time.sleep(16)

        def _warm_emotion_later() -> None:
            _time.sleep(25)
            try:
                from app.services import emotion
                emotion.ensure_loading()
                print('[startup] 情绪模型已在后台开始加载（延迟 25s）', flush=True)
            except Exception as exc:  # noqa: BLE001
                print(f'[startup] 情绪模型预加载失败（忽略）：{type(exc).__name__}: {exc}', flush=True)

        threading.Thread(target=_warm_emotion_later, daemon=True, name='warm-emotion').start()
        try:
            from app.rag import retriever
            # 先把 bge-m3 编码器读进来（~20 秒），再查一次语料库。
            # 读编码器这一步以前是懒加载，导致开机后第一句话要等它 20 秒；
            # 现在挪到启动线程里，用户说话时它早就好了。
            retriever.warm_encoder_async()
            retriever.retrieve('预热', top_k=1)
            print('[startup] 向量检索已预热', flush=True)
        except Exception as exc:  # noqa: BLE001
            print(f'[startup] 向量检索预热失败（忽略）：{type(exc).__name__}: {exc}', flush=True)
        try:
            # 语音识别的模型加载要十几秒，第一条语音消息会白等，这里先把它点着
            from app.services import asr
            if asr.available():
                asr.transcribe(__import__('numpy').zeros(1600, dtype='float32'))
                print('[startup] 语音识别已预热', flush=True)
        except Exception as exc:  # noqa: BLE001
            print(f'[startup] 语音识别预热失败（忽略）：{type(exc).__name__}: {exc}', flush=True)

    threading.Thread(target=run, name='warm-up', daemon=True).start()


@asynccontextmanager
async def lifespan(app: FastAPI):    # 启动时不加载向量模型，避免开发期每次重启都占用显存；
    # 首次检索请求会触发懒加载。
    # 但「导入 / 蒸馏」的后台任务是进程内的，重启后内存里的线程没了，
    # 库里却还留着 running —— 不收拾就会永远转圈，所以启动时先扫一遍。
    try:
        from app.services import pipeline
        orphans = pipeline.recover_orphans()
        if orphans:
            print(f'[startup] 清理了 {len(orphans)} 个中断的导入/蒸馏任务：{orphans}', flush=True)
    except Exception as exc:  # noqa: BLE001 —— 收拾残局失败不该阻止服务启动
        print(f'[startup] 清理僵尸任务失败（忽略）：{type(exc).__name__}: {exc}', flush=True)
    # 首次启动自动下载（分发路线C）：安装向导勾选页写 runtime/download_pref.json，
    # 后端就绪后由 auto_setup 后台补下模型；开发机没有 pref 文件则不动作。
    try:
        from app.services import auto_setup
        auto_setup.start()
    except Exception as exc:  # noqa: BLE001 —— 下载失败不能阻止服务启动
        print(f'[startup] 自动下载钩子失败（忽略）：{type(exc).__name__}: {exc}', flush=True)
    # 完整包：首次启动按 GPU 后台装 torch（体积太大不进安装包）。缺失才装，装过跳过。
    try:
        from app.services import torch_bootstrap
        torch_bootstrap.start()
    except Exception as exc:  # noqa: BLE001 —— torch 安装失败不阻止服务启动
        print(f'[startup] torch 引导失败（忽略）：{type(exc).__name__}: {exc}', flush=True)
    _warm_up()
    # 通话预热（第 2 项）：情绪/记忆/TTS/大模型四段冷启动实测合计 70 秒以上，
    # 全部挪到开机后台线程，用户第一通电话不至于先等二十几秒。
    try:
        from app.services import warmup as warmup_svc
        warmup_svc.start()
    except Exception as exc:  # noqa: BLE001
        print(f'[startup] 通话预热启动失败（忽略）：{type(exc).__name__}: {exc}', flush=True)
    # 老库升级：v3 新加的那十列只在启动时补，否则「Unknown column」会被
    # prompt_block 吞成空串，整条记忆链路静默失效。
    try:
        from app.memory.migrate import ensure_columns
        from app.db import engine as _engine
        _added = ensure_columns(_engine)
        if _added:
            print(f'[startup] memory_items 补列：{_added}', flush=True)
        from app.db_migrate import ensure_columns as ensure_extra_columns
        _extra_added = ensure_extra_columns(_engine)
        if _extra_added:
            print(f'[startup] 补列：{_extra_added}', flush=True)
    except Exception as exc:  # noqa: BLE001
        print(f'[startup] 补列失败（忽略）：{type(exc).__name__}: {exc}', flush=True)

    # 回收站到期清理：人格删掉后保留 3 天，开机时把过期的连同数据永久删掉。
    try:
        # 新表（persona_trash）靠 create_all 建；它只补缺失的表，不动已有表。
        from app.db import create_all_tables
        create_all_tables()
        from app.services import persona as persona_svc
        purged = persona_svc.purge_expired_trash()
        if purged:
            print(f'[startup] 回收站到期，已永久删除 {purged} 个人格', flush=True)
    except Exception as exc:  # noqa: BLE001
        print(f'[startup] 回收站清理失败（忽略）：{type(exc).__name__}: {exc}', flush=True)

    # 上次进程退出时还挂着的导入/蒸馏任务：重启后补投，否则前端会永远停在 0%。
    try:
        from app.models import ImportJob
        from app.api.import_jobs import _launch
        from app.db import SessionLocal as _SL
        _db = _SL()
        try:
            stuck = _db.query(ImportJob).filter(ImportJob.status == 'pending').all()
            for _j in stuck:
                _kind = 'distill' if (_j.stage or '').startswith('待蒸馏') else 'import'
                if _launch(_kind, _j.id):
                    print(f'[startup] 补投后台任务 {_kind} #{_j.id}', flush=True)
        finally:
            _db.close()
    except Exception as exc:  # noqa: BLE001
        print(f'[startup] 补投挂起任务失败（忽略）：{type(exc).__name__}: {exc}', flush=True)

    # 存活时间 + 开机补跑：用户的机器晚上关机，cron 在这个场景里几乎永不触发，
    # 只能靠「这次开机离上次活着多久」决定要做多少整理。
    try:
        from app.services import system_state as system_state_svc
        system_state_svc.start_guard()
    except Exception as exc:  # noqa: BLE001
        print(f'[startup] 存活守卫启动失败（忽略）：{type(exc).__name__}: {exc}', flush=True)

    # 主动消息调度：她按你设的时段自己来找你（第 1 项）
    try:
        from app.services import proactive as proactive_svc
        proactive_svc.start()
    except Exception as exc:  # noqa: BLE001
        print(f'[startup] 主动消息调度启动失败（忽略）：{type(exc).__name__}: {exc}', flush=True)
    # 在线状态：启动只证明「系统在」，不证明「人醒着」；判定交给 presence 的四态机
    try:
        from app.services import presence as presence_svc
        presence_svc.mark_launch()
        print(f'[startup] presence: {presence_svc.prompt_line()}', flush=True)
    except Exception as exc:  # noqa: BLE001
        print(f'[startup] presence 启动失败（忽略）：{type(exc).__name__}: {exc}', flush=True)
    yield
    try:
        from app.services import presence as presence_svc
        presence_svc.mark_shutdown()
    except Exception:  # noqa: BLE001
        pass
    try:
        from app.services import proactive as proactive_svc
        proactive_svc.stop()
    except Exception:  # noqa: BLE001
        pass
    try:
        from app.services import system_state as system_state_svc
        system_state_svc.touch_on_exit()
    except Exception:  # noqa: BLE001
        pass
    try:
        from app.services import task_runner
        task_runner.shutdown(cancel_all=True)
    except Exception:  # noqa: BLE001
        pass


def create_app() -> FastAPI:
    app = FastAPI(title=settings.app_name, version='0.1.0', lifespan=lifespan)

    origins = ['*'] if settings.cors_origins == '*' else [
        o.strip() for o in settings.cors_origins.split(',') if o.strip()
    ]
    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins,
        allow_credentials=True,
        allow_methods=['*'],
        allow_headers=['*'],
    )

    app.include_router(health.router, prefix='/api')
    app.include_router(kb.router, prefix='/api')
    app.include_router(user.router, prefix='/api')
    # 记忆层 v2 必须先于 chat 注册：chat 里有 /memory/{memory_id}，
    # 会把 /memory/graph 当成 memory_id='graph' 接走（422 而不是 200）。
    app.include_router(memory.router, prefix='/api')
    app.include_router(proactive.router, prefix='/api')
    app.include_router(deskpet.router, prefix='/api')
    app.include_router(chat.router, prefix='/api')
    app.include_router(tts.router, prefix='/api')
    app.include_router(persona.router, prefix='/api')
    app.include_router(importer.router, prefix='/api')
    # 产品化的「导入 → 蒸馏 → 档案」链路（新链路，与上面的旧 importer 并存）
    app.include_router(import_jobs.router, prefix='/api')
    app.include_router(persona_profile.router, prefix='/api')
    app.include_router(voice_clone.router, prefix='/api')
    app.include_router(asr.router, prefix='/api')
    app.include_router(gpu.router, prefix='/api')
    # 扩展接口：换大模型 / 换语音服务 / 管插件
    app.include_router(providers.router, prefix='/api')
    # 解耦部署拓扑（第 11 项）：前端看得到 LLM/TTS 节点在哪、活着没
    app.include_router(topology.router, prefix='/api')
    app.include_router(capture.router, prefix='/api')
    # 系统时钟：查「她那边现在几点」，也能把时间往后拨做演示
    app.include_router(clock.router, prefix='/api')
    app.include_router(backup.router, prefix='/api')
    app.include_router(weekly.router, prefix='/api')
    app.include_router(setup.router, prefix='/api')
    @app.get('/api/info')
    def info() -> dict:
        return {
            'app': settings.app_name,
            'version': '0.1.0',
            'docs': '/docs',
            'frontend': '已挂载' if Path(settings.h5_dir).is_dir() else '未构建',
        }

    # 记忆海（3d-memory-sea，MIT）：纯 canvas 单页，挂成静态目录给 iframe 用。
    # 必须挂在这个 '/' 兜底之前，否则会被 H5 的 catch-all 抢走。
    _sea_dir = Path(__file__).resolve().parent / 'static' / 'mindsea'
    if _sea_dir.is_dir():
        from fastapi.staticfiles import StaticFiles as _SF
        app.mount('/sea', _SF(directory=str(_sea_dir), html=True), name='sea')

    # 挂载前端 H5 构建产物：前后端同源，手机通过局域网访问也是同一地址。
    # 注意：不能让任何 @app.get('/') 抢在它前面，否则首页会返回 JSON 而不是页面。
    h5_dir = Path(settings.h5_dir)
    if h5_dir.is_dir() and (h5_dir / 'index.html').is_file():
        app.mount('/', StaticFiles(directory=str(h5_dir), html=True), name='h5')
    else:
        @app.get('/')
        def root_no_ui() -> dict:
            return {
                'app': settings.app_name,
                'docs': '/docs',
                'hint': f'前端未构建，未找到 {h5_dir}/index.html',
            }

    return app


app = create_app()
