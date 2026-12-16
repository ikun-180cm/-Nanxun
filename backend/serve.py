"""启动 FastAPI 服务（供后台任务调用）。

打包成桌面 App 后：
  PORT            监听端口（默认 8000；端口被占时 App 会自动换一个）
  HOST            监听地址（默认 0.0.0.0，手机局域网访问要用）
  HECS_LOG_FILE   日志文件（默认 <工程>/runtime/backend.log），崩溃能留栈
"""
import logging
import logging.handlers
import os
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parent
os.chdir(BACKEND)
sys.path.insert(0, str(BACKEND))

import uvicorn  # noqa: E402


def _setup_log_file() -> str:
    """把日志同时写一份到文件。uvicorn 默认只写 stdout，
    控制台窗口一关（或进程崩了）就没有任何线索，排查时非常被动。"""
    path = os.environ.get('HECS_LOG_FILE', '')
    if not path:
        path = str(BACKEND.parent / 'runtime' / 'backend.log')
    try:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        handler = logging.handlers.RotatingFileHandler(
            path, maxBytes=8 * 1024 * 1024, backupCount=3, encoding='utf-8')
        handler.setFormatter(logging.Formatter(
            '%(asctime)s %(levelname)s %(name)s %(message)s'))
        root = logging.getLogger()
        root.addHandler(handler)
        root.setLevel(logging.INFO)
        logging.getLogger('uvicorn.error').addHandler(handler)
        logging.getLogger('uvicorn.access').addHandler(handler)
        print(f'[serve] 日志写入 {path}', flush=True)
        return path
    except Exception as exc:  # noqa: BLE001
        print(f'[serve] 日志文件不可用：{exc}', flush=True)
        return ''


if __name__ == '__main__':
    _setup_log_file()
    port = int(os.environ.get('PORT', '8000'))
    host = os.environ.get('HOST', '0.0.0.0')
    config = uvicorn.Config(
        'app.main:app',
        host=host,
        port=port,
        log_level='info',
        access_log=True,
    )
    server = uvicorn.Server(config)

    def _watch_exit() -> None:
        # 桌面版调 /api/system/shutdown 后，这里让 uvicorn 走正常退出流程
        try:
            from app.runtime.exit import wait as wait_exit

            wait_exit()
            print('[serve] 收到退出请求，正在关闭…', flush=True)
            server.should_exit = True
        except Exception as exc:  # noqa: BLE001
            print(f'[serve] 退出看门狗异常：{exc}', flush=True)

    import threading

    threading.Thread(target=_watch_exit, daemon=True, name='exit-watch').start()
    server.run()
