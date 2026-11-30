"""渠道 PG 锁模块 · 自测（无需真实 PG）。

运行::

    backend/.venv-itc/Scripts/python.exe backend/tests_itc/smoke_channels_pg.py

验证：
1. ``lock_root()`` 按 ``CONNECTOR_LOCK_DIR`` / ``ULTRARAG_DATA_DIR`` 解析锁域根；
2. provider 安装/读取/清除 往返；
3. **零回归保证**：库为 SQLite 时 ``register()`` **不安装** provider（维持原生行为）；
4. provider 存在时 ``PgAdvisoryChannelLock`` 可构造（不发 SQL，无需真库）。
"""

from __future__ import annotations

import sys
import types
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))


def _fail(msg: str) -> int:
    print(f"FAIL: {msg}")
    return 1


def main() -> int:
    import os

    import itc_modules.channels_pg as cp
    from itc_platform.channels.lock import PgAdvisoryChannelLock
    from sqlmodel import create_engine

    # 1) lock_root 解析
    os.environ["CONNECTOR_LOCK_DIR"] = r"E:\tmp\itc-locks"
    got = cp.lock_root()
    if got.name != "itc-locks":
        return _fail(f"lock_root 未用 CONNECTOR_LOCK_DIR：{got}")
    del os.environ["CONNECTOR_LOCK_DIR"]
    os.environ["ULTRARAG_DATA_DIR"] = r"E:\tmp\itc-data"
    if cp.lock_root().name != "itc-data":
        return _fail("lock_root 未回落 ULTRARAG_DATA_DIR")
    print("OK  1) lock_root 环境解析")

    # 2) provider 往返
    cp.clear_channel_lock_provider()
    if cp.get_channel_lock_provider() is not None:
        return _fail("clear 后 provider 非 None")
    fake_provider = object()
    cp.install_channel_lock_provider(fake_provider)  # type: ignore[arg-type]
    if cp.get_channel_lock_provider() is not fake_provider:
        return _fail("install/get 往返失败")
    cp.clear_channel_lock_provider()
    print("OK  2) provider 安装/读取/清除")

    # 3) 零回归：注入 sqlite 的 app.db，register() 不得安装 provider
    fake_engine = create_engine("sqlite://")
    app_pkg = types.ModuleType("app")
    app_db = types.ModuleType("app.db")
    app_db.engine = fake_engine  # type: ignore[attr-defined]
    sys.modules["app"] = app_pkg
    sys.modules["app.db"] = app_db

    cp.clear_channel_lock_provider()
    cp.register(registry=None, ctx={})
    if cp.get_channel_lock_provider() is not None:
        return _fail("SQLite 部署下 register() 竟安装了 provider（零回归被破坏）")
    print("OK  3) SQLite 部署：register() 不安装 provider（维持原生）")

    # 4) provider 可构造（不发 SQL）
    lock = PgAdvisoryChannelLock(fake_engine)
    if lock.held():
        return _fail("未 acquire 却 held()=True")
    print("OK  4) PgAdvisoryChannelLock 可构造，held() 初值 False")

    print("\n全部通过。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
