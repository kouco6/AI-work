"""渠道 PG 开关模块（itc 二次开发）。

作用：在 **PostgreSQL 部署**下为渠道 connector 安装「单实例锁 provider」，替代上游
写死的 SQLite 文件锁。装配（.env）::

    STAFFDECK_HARNESS_MODULES=...,itc_modules.channels_pg:register

`register()` 为**纯副作用**（`discover_and_install` 只要 register 可调用即可，无需
`registry.install`）：仅当库为 PostgreSQL 时构造并安装 provider；SQLite 部署不安装
（provider 保持 None），从而**完全不改原生行为**。

锁域（文件锁目录）：飞书子进程的 binding 锁仍走文件，本模块统一把锁域根重定向到
``CONNECTOR_LOCK_DIR``（或 ``ULTRARAG_DATA_DIR``），保证容器内落在持久卷上。
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any, Mapping

from itc_platform.channels.lock import (
    PgAdvisoryChannelLock,
    clear_channel_lock_provider,
    get_channel_lock_provider,
    install_channel_lock_provider,
)

logger = logging.getLogger("itc.channels_pg")

__all__ = [
    "register",
    "lock_root",
    "get_channel_lock_provider",
    "install_channel_lock_provider",
    "clear_channel_lock_provider",
]


def lock_root() -> Path:
    """channel connector 的文件锁域根。

    优先 ``CONNECTOR_LOCK_DIR``；否则回落 ``ULTRARAG_DATA_DIR``（容器内 = /data）；
    再否则当前目录。飞书的 binding 锁落在此根下的 ``connector-locks/``。
    """
    base = (
        os.environ.get("CONNECTOR_LOCK_DIR", "").strip()
        or os.environ.get("ULTRARAG_DATA_DIR", "").strip()
        or "."
    )
    return Path(base).expanduser().resolve()


def register(registry: Any, ctx: Mapping[str, Any]) -> None:
    """按库类型安装 PG 渠道锁 provider（纯副作用）。"""
    try:
        from app.db import engine

        backend = engine.url.get_backend_name()
    except Exception:
        logger.exception("channels_pg：探测数据库失败，跳过（渠道回退原生行为）")
        return

    if backend == "postgresql":
        install_channel_lock_provider(PgAdvisoryChannelLock(engine))
        logger.info("channels_pg：已安装 PG 咨询锁 provider（锁域根=%s）", lock_root())
    else:
        logger.info("channels_pg：库为 %s，非 PG——不安装锁 provider（维持原生）", backend)
