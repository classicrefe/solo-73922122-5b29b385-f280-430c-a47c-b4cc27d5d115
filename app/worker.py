"""后台更正作业 worker（守护线程）。

领单/完工请求只读写已提交的接缝与工单，绝不等待本线程的更正重算；
worker 串行认领作业，避免多条更正并发应用互相覆盖。
"""

from __future__ import annotations

import logging
import threading

from . import storage

log = logging.getLogger("dome.worker")


class CorrectionWorker:
    def __init__(self, poll_interval: float = 0.05) -> None:
        self._poll_interval = poll_interval
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(
            target=self._loop, name="correction-worker", daemon=True
        )
        self._thread.start()
        log.info("correction worker started")

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout)

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                job = storage.claim_pending_job()
                if job is None:
                    self._stop.wait(self._poll_interval)
                    continue
                storage.run_correction_job(int(job["id"]))
            except Exception:
                log.exception("correction worker iteration failed")
                self._stop.wait(0.2)
