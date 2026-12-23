"""Narrow loopback-only Apache Doris FE bootstrap compatibility endpoint."""
from __future__ import annotations

from ..daemon import Handler, Middleware
from ..s3 import http

_BOOTSTRAP_BODY = b'{"status":"OK","msg":"Success"}'


class FeHttpMiddleware(Middleware):
    """Expose only the FE health endpoint; this is not a console or FE API."""

    name = "doris-fe-http"

    def create_handler(self, sock, addr):
        return FeHttpHandler(self, sock, addr)


class FeHttpHandler(Handler):
    def __init__(self, middleware, sock, addr) -> None:
        super().__init__(sock, addr)
        self.mw = middleware
        self.http = http.HttpConnection(sock, max_body=0, read_timeout=10.0)

    def serve_loop(self) -> None:
        try:
            while not self.closed:
                try:
                    request = self.http.read_request()
                except http.HttpError as exc:
                    self.http.write_response(http.HttpResponse(
                        exc.status, exc.reason.encode(), content_type="text/plain"))
                    break
                if request is None:
                    break
                self.mw.requests += 1
                self.http.write_response(self._dispatch(request))
                if not request.keep_alive:
                    break
        finally:
            self.closed = True
            self.http.close()

    @staticmethod
    def _dispatch(request):
        if request.path != "/api/bootstrap" or request.raw_query:
            return http.HttpResponse(404, b"not found", content_type="text/plain")
        if request.method != "GET":
            return http.HttpResponse(405, b"method not allowed", content_type="text/plain",
                                     headers={"Allow": "GET"})
        return http.HttpResponse(200, _BOOTSTRAP_BODY, content_type="application/json")
