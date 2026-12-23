"""Authenticated narrow HTTP transport for local Doris memory blocks."""
from __future__ import annotations

import hmac
import json

from ..daemon import Handler, Middleware
from ..s3 import http
from .memory_block import MAX_REQUEST_BYTES, MemoryBlockError, MemoryBlockStore


class MemoryBlockHttpMiddleware(Middleware):
    name = "doris-memory-block"

    def __init__(self, *, store: MemoryBlockStore, auth_token: str, config: dict) -> None:
        super().__init__(config)
        if not isinstance(auth_token, str) or not auth_token:
            raise ValueError("memory_block_auth_token must be non-empty when the listener is enabled")
        self.store, self.auth_token = store, auth_token
        self.max_body = MAX_REQUEST_BYTES

    def create_handler(self, sock, addr):
        return MemoryBlockHttpHandler(self, sock, addr)


class MemoryBlockHttpHandler(Handler):
    def __init__(self, middleware, sock, addr) -> None:
        super().__init__(sock, addr)
        self.mw = middleware
        self.http = http.HttpConnection(sock, max_body=middleware.max_body, read_timeout=10.0)

    def serve_loop(self) -> None:
        try:
            while not self.closed:
                try:
                    request = self.http.read_request()
                except http.HttpError as exc:
                    self.http.write_response(http.HttpResponse(exc.status, exc.reason.encode(), content_type="text/plain"))
                    break
                if request is None:
                    break
                self.mw.requests += 1
                response = self._dispatch(request)
                self.http.write_response(response)
                if not request.keep_alive:
                    break
        finally:
            self.closed = True
            self.http.close()

    def _dispatch(self, request):
        token = request.header("auth-token", "")
        if not hmac.compare_digest(token, self.mw.auth_token):
            return http.HttpResponse(401, b"unauthorized", content_type="text/plain")
        parts = request.path.split("/")
        if len(parts) not in {4, 5} or parts[:3] != ["", "api", "memory_block"]:
            return http.HttpResponse(404, b"not found", content_type="text/plain")
        session_id = parts[3]
        name = parts[4] if len(parts) == 5 else None
        try:
            if request.method == "PUT" and name is not None:
                if request.header("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
                    return http.HttpResponse(415, b"application/json required", content_type="text/plain")
                payload = json.loads(request.body.decode("utf-8"))
                if not isinstance(payload, dict) or set(payload) != {"columns", "types", "data"}:
                    raise MemoryBlockError("body must contain only columns, types, and data")
                self.mw.store.put(session_id, name, payload["columns"], payload["types"], payload["data"])
                return http.HttpResponse(200, b"{}", content_type="application/json")
            if request.method == "DELETE":
                if name is None:
                    self.mw.store.delete_session(session_id)
                else:
                    self.mw.store.delete(session_id, name)
                return http.HttpResponse(200, b"{}", content_type="application/json")
            return http.HttpResponse(405, b"method not allowed", content_type="text/plain")
        except (MemoryBlockError, UnicodeDecodeError, json.JSONDecodeError):
            return http.HttpResponse(400, b"invalid memory block request", content_type="text/plain")
