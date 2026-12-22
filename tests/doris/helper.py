from __future__ import annotations

import shutil
import tempfile
from typing import Self

from server.daemon import Server
from server.doris import DorisMiddleware
from tests.mysql.helper import AuthError, MyClient, QueryError


class DorisServer:
    """Start a Doris middleware on a temporary directory and an ephemeral port."""

    def __init__(self, **config) -> None:
        self.tmp = tempfile.mkdtemp(prefix="sqliteany_doris_")
        options = {"data_dir": self.tmp, "port": 0, "bind": "127.0.0.1"}
        options.update(config)
        self.middleware = DorisMiddleware(options)
        self.server = Server(self.middleware, bind="127.0.0.1", port=0)
        self.port = self.server.start()
        self.middleware.port = self.port

    def connect(self, **kwargs) -> MyClient:
        client = MyClient("127.0.0.1", self.port, **kwargs)
        try:
            client.handshake()
            return client
        except Exception:
            client.close()
            raise

    def stop(self) -> None:
        self.server.shutdown()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc) -> None:
        self.stop()


__all__ = ["AuthError", "DorisServer", "QueryError"]
