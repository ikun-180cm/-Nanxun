"""`app.memory` 包里 v3 真正复用的部分。

v1（services/memory.py）与 v2（decay / recall / write / resolve / bridge）已于
2026-11-24 移除；这里只保留 v3 依赖的 schema 常量与表基类。
调用方一律直接 `from app.memory import schema` / `from app.memory import pipeline`。
"""

from app.memory.schema import (  # noqa: F401
    KIND_EVENT,
    KIND_PREFERENCE,
    KIND_RELATION,
    KIND_STATE,
    MemoryBase,
    MemoryItem,
    MemoryWriteLog,
    RelationshipState,
    STATUS_ACTIVE,
    STATUS_ARCHIVED,
    STATUS_FADING,
)
