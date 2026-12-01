"""院感监测系统本地协议替身（tests/ 数据层）。

起一个**真实的本地 HTTP 服务**回应 ``POST /api/v1/infection-cases``：走真协议、
真 HTTP、真 Bearer 头、真 ``Idempotency-Key`` 头，只有对端是本机替身。这样出站
客户端的行为（鉴权、幂等键、回执、401 / 429 / 5xx / 超时 / 坏响应）都是**端到端**
跑出来的，不是 mock 出来的返回值。

替身能力（按需开启）：

* ``token``：请求头必须带 ``Authorization: Bearer {token}``，否则回 401
* ``require_idempotency_key``：缺 ``Idempotency-Key`` 头回 400（默认开）
* ``fail_status`` / ``slow_seconds`` / ``bad_json`` / ``missing_receipt``：
  制造失败路径

**幂等**：同一个 ``Idempotency-Key`` 重复投递 → 返回**同一个回执号**（并记录
两次请求），与院感监测系统的幂等语义一致。
"""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Mapping
from urllib.parse import urlparse

DEFAULT_TOKEN = "test-report-token"


class StubReportServer:
    """本地院感监测系统替身。用作上下文管理器：``with StubReportServer() as s:``。"""

    def __init__(
        self,
        *,
        token: str = DEFAULT_TOKEN,
        fail_status: int | None = None,
        fail_times: int = 0,
        peer_code: str = "",
        slow_seconds: float = 0.0,
        bad_json: bool = False,
        missing_receipt: bool = False,
        require_idempotency_key: bool = True,
    ) -> None:
        self.token = token
        self.fail_status = fail_status
        #: 前 N 次请求失败、之后成功（测退避重试：先失败再成功）
        self.fail_times = int(fail_times)
        #: 失败时响应体里带的**对端业务错误码**（原样留档用）
        self.peer_code = peer_code
        self.slow_seconds = slow_seconds
        self.bad_json = bad_json
        self.missing_receipt = missing_receipt
        self.require_idempotency_key = require_idempotency_key
        #: 收到的每一次请求（路径 / 头 / 原始 body）
        self.requests: list[dict[str, Any]] = []
        #: 只读探针收到的 GET 请求（与 POST 分开记账）
        self.get_requests: list[dict[str, Any]] = []
        self._receipts: dict[str, str] = {}
        self._counter = 0
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    # -- 生命周期 ---------------------------------------------------------

    @property
    def base_url(self) -> str:
        """替身地址（形如 ``http://127.0.0.1:8765``）。"""

        if self._server is None:
            raise RuntimeError("替身未启动")
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    def start(self) -> "StubReportServer":
        stub = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args: Any) -> None:  # noqa: D401 - 静音默认日志
                return

            def _send(
                self, status: int, body: bytes, content_type: str = "application/json"
            ) -> None:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 约定
                """只读探针端点（doctor 用）。

                体检只做**只读**探测：用 ``GET`` 确认地址可达、token 是不是
                被拒。因此本替身的 GET 与 POST **分开记账** ——
                ``stub.get_requests`` 记 GET，``stub.requests`` 记 POST，
                断言「体检没产生写请求」时看的是后者。
                """

                parsed = urlparse(self.path)
                headers = {k.lower(): v for k, v in self.headers.items()}
                stub.get_requests.append({"path": parsed.path, "headers": headers})

                if headers.get("authorization") != f"Bearer {stub.token}":
                    self._send(401, b'{"error":"unauthorized"}')
                    return
                if stub.fail_status:
                    self._send(stub.fail_status, b'{"error":"stub failure"}')
                    return
                self._send(200, b'{"status":"ok"}')

            def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 约定
                parsed = urlparse(self.path)
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                headers = {k.lower(): v for k, v in self.headers.items()}
                stub.requests.append(
                    {"path": parsed.path, "headers": headers, "body": raw}
                )

                if stub.slow_seconds:
                    time.sleep(stub.slow_seconds)

                if headers.get("authorization") != f"Bearer {stub.token}":
                    self._send(401, b'{"error":"unauthorized"}')
                    return
                if stub.require_idempotency_key and not headers.get("idempotency-key"):
                    self._send(400, b'{"error":"idempotency-key required"}')
                    return
                # 前 N 次失败、之后成功（测退避重试）
                failed_times = sum(
                    1 for item in stub.requests if item.get("__failed__")
                )
                if stub.fail_status and (
                    not stub.fail_times or failed_times < stub.fail_times
                ):
                    stub.requests[-1]["__failed__"] = True
                    if stub.peer_code:
                        payload = json.dumps(
                            {"code": stub.peer_code, "message": "stub failure"}
                        ).encode("utf-8")
                    else:
                        payload = b'{"error":"stub failure"}'
                    self._send(stub.fail_status, payload)
                    return
                if stub.bad_json:
                    self._send(200, b"not-json-at-all")
                    return
                if stub.missing_receipt:
                    self._send(200, b'{"ok":true}')
                    return

                key = headers.get("idempotency-key") or ""
                if key in stub._receipts:
                    receipt = stub._receipts[key]
                else:
                    stub._counter += 1
                    receipt = f"RCPT-{stub._counter:04d}"
                    stub._receipts[key] = receipt
                body = json.dumps({"receipt_no": receipt, "accepted": True}).encode("utf-8")
                self._send(201, body)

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

    def __enter__(self) -> "StubReportServer":
        return self.start()

    def __exit__(self, *_exc: Any) -> None:
        self.stop()

    # -- 取数 -------------------------------------------------------------

    def request_bodies(self) -> list[dict[str, Any]]:
        """把收到的请求体解析成 JSON 列表（按到达顺序）。"""

        result: list[dict[str, Any]] = []
        for item in self.requests:
            try:
                result.append(json.loads(item["body"].decode("utf-8")))
            except (UnicodeDecodeError, json.JSONDecodeError):
                result.append({"__unparsable__": item["body"][:200].decode("utf-8", "replace")})
        return result

    def headers_of(self, index: int = 0) -> Mapping[str, str]:
        """取第 N 次请求的头（小写键）。"""

        return self.requests[index]["headers"]
