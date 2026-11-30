"""渠道单实例锁 —— PostgreSQL 版（itc 二次开发）。

背景：上游把渠道 connector 的「单实例」语义挂在一个 **SQLite 文件锁**上
（``app/channels/__init__.py`` 的 ``_acquire_connector_process_lock``），文件路径从
SQLite 库路径推导。PG 部署下没有这个文件路径，故锁层整体失效。

本模块用 **PostgreSQL 会话级咨询锁**（``pg_try_advisory_lock``）提供等价语义：
* 取一条**裸连接并持有至进程结束**（会话级锁必须挂在长期存活的连接上，不能被池回收）；
* PG 进程退出/连接断开时锁**自动释放**——这正是它比文件锁更适合容器的地方。

> 渠道的**运行时 SQL 本身已是 PG 安全**（入站/出站全走 ORM，见 service_intake/outbox），
> 本模块只补「谁有权跑 connector 守护」这一层。
"""

from __future__ import annotations

import logging
from typing import Any, Optional

from sqlalchemy import Engine

logger = logging.getLogger("itc.channels.lock")

# 单一部署级命名空间键（8 字节无符号，取自 "itc:channels"，保证为正的 bigint）
LOCK_KEY = int.from_bytes(b"itc:channels", "big") & 0x7FFF_FFFF_FFFF_FFFF


class PgAdvisoryChannelLock:
    """PostgreSQL 会话级咨询锁：整个部署同时只有一个 connector 持有者。"""

    def __init__(self, engine: Engine, *, key: int = LOCK_KEY) -> None:
        self._engine = engine
        self._key = key
        self._raw: Any = None  # 持住的裸连接（未归还池）

    def acquire(self) -> bool:
        """尝试取锁；成功则**持有裸连接**至 ``release()`` 或进程结束。"""
        if self._raw is not None:
            return True
        try:
            raw = self._engine.raw_connection()
        except Exception:
            logger.exception("渠道 PG 锁：取连接失败")
            return False
        try:
            # 会话级咨询锁与事务无关，但避免留下 idle-in-transaction，尽量置 autocommit
            try:
                raw.driver_connection.autocommit = True
            except Exception:
                pass
            cur = raw.cursor()
            try:
                cur.execute("SELECT pg_try_advisory_lock(%s)", (self._key,))
                ok = bool(cur.fetchone()[0])
            finally:
                cur.close()
        except Exception:
            logger.exception("渠道 PG 锁：pg_try_advisory_lock 执行失败")
            try:
                raw.close()
            except Exception:
                pass
            return False
        if not ok:
            raw.close()
            logger.error("渠道 PG 锁：已被另一 connector 进程持有（key=%s）", self._key)
            return False
        self._raw = raw
        logger.info("渠道 PG 锁：已获取（key=%s）", self._key)
        return True

    def held(self) -> bool:
        return self._raw is not None

    def release(self) -> None:
        raw = self._raw
        if raw is None:
            return
        self._raw = None
        try:
            cur = raw.cursor()
            try:
                cur.execute("SELECT pg_advisory_unlock(%s)", (self._key,))
            finally:
                cur.close()
        except Exception:
            logger.exception("渠道 PG 锁：解锁失败（连接将随进程关闭释放）")
        finally:
            try:
                raw.close()
            except Exception:
                pass


_PROVIDER: Optional[PgAdvisoryChannelLock] = None


def install_channel_lock_provider(provider: PgAdvisoryChannelLock) -> None:
    global _PROVIDER
    _PROVIDER = provider


def get_channel_lock_provider() -> Optional[PgAdvisoryChannelLock]:
    """返回已安装的 provider；未启用（SQLite 部署 / 未装模块）时为 ``None``。"""
    return _PROVIDER


def clear_channel_lock_provider() -> None:
    global _PROVIDER
    _PROVIDER = None
