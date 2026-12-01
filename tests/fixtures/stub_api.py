"""集成平台本地协议替身（tests/ 数据层）。

起一个**真实的本地 HTTP 服务**回应 ``GET /api/v1/culture-results``：走真协议、
真 HTTP、真 Bearer 头，只有对端是本机替身。这样接口 adapter 的行为（分页、
401、超时、部分成功、幂等重投）都是**端到端**跑出来的，不是 mock 出来的返回值。

替身能力（按需开启）：

* ``token``：请求头必须带 ``Authorization: Bearer {token}``，否则回 401
* ``fail_page`` / ``slow_page`` / ``bad_json_page`` / ``bad_shape_page``：制造失败路径
"""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Mapping, Sequence
from urllib.parse import parse_qs, urlparse

DEFAULT_TOKEN = "test-lis-token"


class StubApiServer:
    """本地集成平台替身。用作上下文管理器：``with StubApiServer(items) as s:``。"""

    def __init__(
        self,
        items: Sequence[Mapping[str, Any]] | None = None,
        *,
        token: str = DEFAULT_TOKEN,
        page_size: int = 2,
        total_pages: int | None = None,
        fail_page: int | None = None,
        fail_status: int = 500,
        slow_page: int | None = None,
        slow_seconds: float = 5.0,
        bad_json_page: int | None = None,
        bad_shape_page: int | None = None,
    ) -> None:
        self.items = list(items or [])
        self.token = token
        self.page_size = page_size
        self.total_pages = total_pages
        self.fail_page = fail_page
        self.fail_status = fail_status
        self.slow_page = slow_page
        self.slow_seconds = slow_seconds
        self.bad_json_page = bad_json_page
        self.bad_shape_page = bad_shape_page
        self.requests: list[dict[str, Any]] = []
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    # -- 生命周期 ---------------------------------------------------------

    def start(self) -> "StubApiServer":
        stub = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args: Any) -> None:  # noqa: D401 - 静音默认日志
                return

            def _send(self, status: int, body: bytes, content_type: str = "application/json") -> None:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 约定
                parsed = urlparse(self.path)
                query = parse_qs(parsed.query)
                page = int((query.get("page") or ["1"])[0])
                stub.requests.append(
                    {
                        "path": parsed.path,
                        "page": page,
                        "authorization": self.headers.get("Authorization", ""),
                    }
                )

                if parsed.path != "/api/v1/culture-results":
                    self._send(404, b'{"error":"not found"}')
                    return
                if stub.token and self.headers.get("Authorization", "") != f"Bearer {stub.token}":
                    self._send(401, b'{"error":"token expired"}')
                    return
                if stub.fail_page is not None and page == stub.fail_page:
                    self._send(stub.fail_status, b'{"error":"upstream failure"}')
                    return
                if stub.slow_page is not None and page == stub.slow_page:
                    time.sleep(stub.slow_seconds)
                if stub.bad_json_page is not None and page == stub.bad_json_page:
                    self._send(200, b"{not-json")
                    return
                if stub.bad_shape_page is not None and page == stub.bad_shape_page:
                    self._send(200, json.dumps({"total_pages": 1, "payload": []}).encode("utf-8"))
                    return

                start = (page - 1) * stub.page_size
                chunk = list(stub.items[start : start + stub.page_size])
                if stub.total_pages is None:
                    total_pages = max(1, -(-len(stub.items) // stub.page_size))
                else:
                    total_pages = stub.total_pages
                payload = {
                    "page": page,
                    "page_size": stub.page_size,
                    "total_pages": total_pages,
                    "total_items": len(stub.items),
                    "items": chunk,
                }
                self._send(200, json.dumps(payload, ensure_ascii=False).encode("utf-8"))

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None

    def __enter__(self) -> "StubApiServer":
        return self.start()

    def __exit__(self, *_exc: Any) -> None:
        self.stop()

    @property
    def base_url(self) -> str:
        assert self._server is not None, "服务尚未启动"
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"
