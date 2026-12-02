#!/usr/bin/env python3
"""场次 E2E 专用的服务托管器：在独立线程内跑真实 uvicorn，并支持原地重启。

本沙箱禁止跨进程 kill（EPERM），无法用信号重启子进程；uvicorn Server 支持
should_exit 优雅停机，因此用「同一进程内先后两个 Server 实例 + 同一个 SQLite
文件」等价模拟进程重启：lifespan 完整关闭（worker 停止）并重新启动
（init_db、worker 重连、startup_lock_info 重新读取在映锁）。

在正常 Linux/Docker 环境，scripts/selftest.sh 也可改用 DOME_E2E_RESTART_CMD
注入真正的进程级 stop/start 命令；本托管器两条路都保留。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


class UvicornHost:
    def __init__(self, host: str, port: int) -> None:
        self.host = host
        self.port = port
        self._server = None
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._instance = 0

    def _wait_health(self, timeout: float = 15.0) -> None:
        deadline = time.time() + timeout
        last = None
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(f"http://{self.host}:{self.port}/api/health", timeout=2) as resp:
                    if resp.status == 200:
                        return
            except Exception as exc:  # noqa: BLE001
                last = exc
            time.sleep(0.15)
        raise RuntimeError(f"服务未在 {timeout}s 内就绪: {last}")

    def start(self) -> int:
        import uvicorn

        with self._lock:
            if self._server is not None:
                raise RuntimeError("服务已在运行")
            cfg = uvicorn.Config("app.main:app", host=self.host, port=self.port, log_level="warning")
            self._server = uvicorn.Server(cfg)
            self._thread = threading.Thread(target=self._server.run, name=f"dome-host-{self._instance}", daemon=True)
            self._thread.start()
            self._wait_health()
            self._instance += 1
            return self._instance

    def stop(self) -> None:
        with self._lock:
            if self._server is None:
                return
            self._server.should_exit = True
            assert self._thread is not None
            self._thread.join(timeout=15)
            if self._thread.is_alive():
                raise RuntimeError("uvicorn 未能在 15s 内优雅停止")
            self._server = None
            self._thread = None

    def restart(self) -> int:
        self.stop()
        return self.start()

    @property
    def instance(self) -> int:
        return self._instance


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8124)
    ap.add_argument("--control", default="/tmp/dome-session-host.sock",
                    help="控制文件路径：写入 restart/stop 命令，回读结果")
    args = ap.parse_args()

    host = UvicornHost(args.host, args.port)
    gen = host.start()
    print(json.dumps({"event": "started", "instance": gen}), flush=True)

    # 轻量控制环：通过控制文件接受 restart/stop，避免跨进程信号
    ctrl = Path(args.control)
    if ctrl.exists():
        ctrl.unlink()
    try:
        while True:
            time.sleep(0.1)
            if not ctrl.exists():
                continue
            cmd = ctrl.read_text(encoding="utf-8").strip()
            if not cmd:
                continue
            ctrl.unlink(missing_ok=True)
            try:
                if cmd == "restart":
                    gen = host.restart()
                    Path(str(ctrl) + ".result").write_text(
                        json.dumps({"ok": True, "instance": gen}), encoding="utf-8")
                elif cmd == "stop":
                    host.stop()
                    Path(str(ctrl) + ".result").write_text(json.dumps({"ok": True}), encoding="utf-8")
                    break
                else:
                    Path(str(ctrl) + ".result").write_text(
                        json.dumps({"ok": False, "error": f"unknown cmd {cmd}"}), encoding="utf-8")
            except Exception as exc:  # noqa: BLE001
                Path(str(ctrl) + ".result").write_text(
                    json.dumps({"ok": False, "error": repr(exc)}), encoding="utf-8")
    finally:
        host.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
