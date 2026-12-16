"""数据库连接与会话管理。"""
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.engine.url import make_url
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.config import get_settings

settings = get_settings()

# 池子要显式配：默认 5+10 太小，而后台的记忆抽取线程会拿着连接去等 LLM
# （最长 60 秒）。池满时请求线程会在事件循环里同步等 30 秒——
# 表现就是「整站卡死，然后记忆静默消失」。
_ENV = __import__('os').environ
_POOL = dict(
    pool_pre_ping=True,
    pool_recycle=3600,
    echo=False,
    pool_size=int(_ENV.get('DB_POOL_SIZE', '10')),
    max_overflow=int(_ENV.get('DB_MAX_OVERFLOW', '10')),
    pool_timeout=float(_ENV.get('DB_POOL_TIMEOUT', '5')),
)
if settings.database_url.startswith('sqlite'):
    # SQLite 是单写者，连接池开大只会互相等锁
    _POOL.pop('pool_size', None)
    _POOL.pop('max_overflow', None)
    # 自动建库目录：安装包首次运行时 db/ 可能不存在（白名单打包只带源码），
    # 否则 sqlite 报 "unable to open database file" → 注册/登录全 500。
    # 用 SQLAlchemy 自己的解析器取路径，与 create_engine 的解释完全一致
    # （urlparse 对 Windows 盘符会多出前导斜杠，不能用）。
    _db_path = make_url(settings.database_url).database
    if _db_path and _db_path != ':memory:':
        Path(_db_path).parent.mkdir(parents=True, exist_ok=True)

engine = create_engine(settings.database_url, **_POOL)

SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)


class Base(DeclarativeBase):
    pass


def get_db() -> Generator[Session, None, None]:
    """FastAPI 依赖注入用。"""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


@contextmanager
def session_scope() -> Generator[Session, None, None]:
    """服务层用的事务上下文：正常提交，异常回滚，最终关闭。"""
    db = SessionLocal()
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()

def create_all_tables() -> list[str]:
    """把「所有」表建出来，返回表名列表。

    注意：v2 记忆模块有自己的 `MemoryBase`（app/memory/schema.py 里写明是故意的，
    为了能独立建表、在 SQLite 上跑单测），所以只调 `Base.metadata.create_all`
    会漏掉 memory_items —— 全新库上表现为「检索失败：no such table: memory_items」。
    """
    import app.models  # noqa: F401  让 ORM 类注册到 Base.metadata
    from app.memory import schema as memory_schema
    from sqlalchemy import inspect

    Base.metadata.create_all(bind=engine)
    memory_schema.MemoryBase.metadata.create_all(bind=engine)
    try:
        from app.services import system_state
        system_state.ensure_table()
    except Exception as exc:  # noqa: BLE001  没起得来也不该挡住建表
        print(f'[db] system_state 建表跳过：{exc}', flush=True)
    return inspect(engine).get_table_names()

def ensure_memory_links() -> bool:
    """运行期补建 memory_links（新表，靠 create_all(checkfirst) 幂等）。"""
    try:
        from app.memory import schema as _ms
        _ms.MemoryLink.__table__.create(bind=engine, checkfirst=True)
        return True
    except Exception as exc:  # noqa: BLE001
        import logging
        logging.getLogger(__name__).warning('[db] memory_links 建表失败：%s', exc)
        return False
