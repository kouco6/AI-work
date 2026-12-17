"""流程后台 worker：定时触发与 SLA 超时催办轮询。"""

from __future__ import annotations

import logging
import threading
from time import sleep

from sqlmodel import Session

from app.db import engine
from itc_platform.process.engine import process_due_timers, process_due_triggers, seed_builtin_templates

logger = logging.getLogger(__name__)

POLL_SECONDS = 5.0
_stopped = False
_thread: threading.Thread | None = None
_seeded = False


def sweep_once(db: Session) -> dict[str, int]:
    global _seeded
    if not _seeded:
        try:
            seed_builtin_templates(db)
            _seeded = True
        except Exception:
            logger.exception("seed builtin process templates failed")
    return {
        "timers": process_due_timers(db),
        "triggers": process_due_triggers(db),
    }


def _run() -> None:
    while not _stopped:
        try:
            with Session(engine) as db:
                sweep_once(db)
        except Exception:  # noqa: BLE001
            logger.exception("business process worker sweep failed")
        sleep(POLL_SECONDS)


def start_process_worker() -> None:
    global _thread, _stopped
    if _thread is not None and _thread.is_alive():
        return
    _stopped = False
    _thread = threading.Thread(target=_run, name="itc-bp-worker", daemon=True)
    _thread.start()


def stop_process_worker() -> None:
    global _stopped
    _stopped = True
