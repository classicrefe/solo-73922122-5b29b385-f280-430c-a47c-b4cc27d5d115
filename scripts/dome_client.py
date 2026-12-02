"""自测脚本共用的极简 JSON HTTP 客户端（仅标准库）。"""

from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Optional

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


class HttpError(Exception):
    def __init__(self, status: int, payload: Any) -> None:
        self.status = status
        self.payload = payload
        super().__init__(f"HTTP {status}: {json.dumps(payload, ensure_ascii=False)[:600]}")


def request(
    method: str,
    path: str,
    body: Optional[dict[str, Any]] = None,
    base_url: str = "http://127.0.0.1:8000",
    timeout: float = 30.0,
) -> tuple[int, Any]:
    url = base_url.rstrip("/") + path
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8")
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            payload = {"raw": raw}
        raise HttpError(exc.code, payload) from exc


def get(path: str, **kw: Any) -> tuple[int, Any]:
    return request("GET", path, **kw)


def post(path: str, body: Optional[dict[str, Any]] = None, **kw: Any) -> tuple[int, Any]:
    return request("POST", path, body=body, **kw)


def wait_health(base_url: str, timeout: float = 30.0) -> None:
    import time

    deadline = time.time() + timeout
    last: Optional[Exception] = None
    while time.time() < deadline:
        try:
            status, _ = get("/api/health", base_url=base_url, timeout=3)
            if status == 200:
                return
        except Exception as exc:  # noqa: BLE001
            last = exc
        time.sleep(0.25)
    raise RuntimeError(f"服务在 {timeout}s 内未就绪: {last}")
