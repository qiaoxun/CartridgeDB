"""MySQL-protocol listener and Doris session management."""
from __future__ import annotations

import ipaddress
import itertools
import math
import os
import re
import sqlite3
import ssl
import struct
import threading
import time
import traceback

from ..daemon import Handler, Middleware, Server
from ..log import log
from ..mysql import auth, wire
from ..version import __version__
from .catalog import Catalog
from .external import (
    ExternalCatalogError,
    ExternalCatalogSecrets,
    SnapshotCatalogImporter,
    normalize_allowed_pg_hosts,
)
from .fe_http import FeHttpMiddleware
from .memory_block import MemoryBlockStore
from .memory_http import MemoryBlockHttpMiddleware
from .prepared import PreparedStatement, count_parameters
from .session import (
    DorisError,
    DorisSession,
    Result,
    _format_double_text,
    _format_float32_text,
    _parse_timezone_offset,
)
from .sql import (
    MAX_RESULT_COLUMNS,
    MAX_SQL_NESTING,
    MAX_SQL_TOKENS,
    describe_select,
    describe_table,
    first_keyword,
    normalize_statement,
    validate_prepared_delete,
    validate_prepared_insert,
    validate_prepared_update,
    with_sql_limits,
)

SERVER_VERSION = f"5.7.99-DorisCompat-v1-CartridgeDB-{__version__}"
AUTH_PLUGIN = auth.MYSQL_NATIVE_PASSWORD
SERVER_CAPABILITIES = wire.SERVER_CAPABILITIES & ~(
    wire.CLIENT_PS_MULTI_RESULTS
    | wire.CLIENT_MULTI_STATEMENTS
)
MAX_PROTOCOL_ROWS = 100_000
MAX_PROTOCOL_QUERY_BYTES = 1024 * 1024
MAX_PREPARED_STATEMENTS = 256
MAX_PREPARED_SQL_BYTES = 8 * 1024 * 1024
MAX_PREPARED_LONG_DATA_BYTES = 8 * 1024 * 1024
PREPARED_LONG_DATA_ENTRY_BYTES = 128
MAX_HANDSHAKE_PACKET_BYTES = 64 * 1024
HANDSHAKE_TIMEOUT_SECONDS = 5.0
COMMAND_PACKET_TIMEOUT_SECONDS = 10.0
IDLE_COMMAND_TIMEOUT_SECONDS = 8 * 60 * 60
MAX_RESPONSE_BYTES = 16 * 1024 * 1024 - 1024
PROTOCOL_QUERY_TIMEOUT = 30.0


class DorisMiddleware(Middleware):
    """A Doris-compatible endpoint backed by one project SQLite database."""

    name = "doris"
    default_port = 9030
    data_file = "doris.db"

    def __init__(self, config: dict) -> None:
        super().__init__(config)
        if not hasattr(sqlite3.Connection, "setlimit"):
            raise ValueError("DorisCompat v1 requires Python 3.11+ for SQLite value limits")
        self.data_dir = os.path.abspath(config.get("data_dir") or "data")
        os.makedirs(self.data_dir, exist_ok=True)
        self.path = os.path.join(self.data_dir, self.data_file)
        self.port = int(config.get("port", self.default_port))
        self.bind = str(config.get("bind") or "127.0.0.1")
        self.auth = _parse_auth(config.get("auth"))
        self.timezone_offset = str(config.get("timezone_offset", "+08:00"))
        _parse_timezone_offset(self.timezone_offset)
        if ((self.auth is None or not self.auth[1])
                and not _is_loopback_bind(self.bind)):
            raise ValueError("doris 非本机监听时必须配置非空密码 auth")
        self.server_version = SERVER_VERSION
        self.started = time.time()
        self.accepted = 0
        self.connections = 0
        self._ids = itertools.count(1)
        self._lock = threading.Lock()
        self._custom_max_protocol_rows = _optional_bounded_int(
            config, "max_protocol_rows", 1, 1_000_000)
        self._custom_max_response_bytes = _optional_bounded_int(
            config, "max_response_bytes", 1024, 64 * 1024 * 1024)
        self._custom_max_query_bytes = _optional_bounded_int(
            config, "max_query_bytes", 64, 16 * 1024 * 1024)
        self.query_timeout_seconds = _bounded_float(
            config, "query_timeout_seconds", PROTOCOL_QUERY_TIMEOUT, 0.05, 300.0)
        self.max_result_columns = _bounded_int(
            config, "max_result_columns", MAX_RESULT_COLUMNS, 1, 4096)
        self.max_sql_tokens = _bounded_int(
            config, "max_sql_tokens", MAX_SQL_TOKENS, 16, 65_536)
        self.max_sql_nesting = _bounded_int(
            config, "max_sql_nesting", MAX_SQL_NESTING, 1, 128)
        self._custom_max_prepared_statements = _optional_bounded_int(
            config, "max_prepared_statements", 1, 4096)
        self.sqlite_busy_timeout_ms = _bounded_int(
            config, "sqlite_busy_timeout_ms", 5000, 1, 60_000)
        self.max_concurrent_writers = _bounded_int(
            config, "max_concurrent_writers", 1, 1, 64)
        self.writer_wait_timeout_seconds = _bounded_float(
            config, "writer_wait_timeout_seconds", 5.0, 0.05, 120.0)
        self._writer_semaphore = threading.BoundedSemaphore(self.max_concurrent_writers)
        self.ssl_context = _build_ssl_context(config.get("tls_cert"), config.get("tls_key"))
        self._init_db()
        self.memory_store = MemoryBlockStore(self.path, reset=True)
        raw_memory_port = config.get("memory_block_port")
        self.memory_block_port = None
        self.memory_block_auth_token = str(config.get("memory_block_auth_token") or "").strip()
        self.memory_block_bind = None
        self._memory_http = None
        self._memory_server = None
        raw_fe_port = config.get("fe_http_port")
        self.fe_http_port = None
        self._fe_http = None
        self._fe_server = None
        self.local_backend = ("127.0.0.1", int(config.get("backend_port", 9050)))
        if not 1 <= self.local_backend[1] <= 65535:
            raise ValueError("backend_port must be between 1 and 65535")
        self.allowed_pg_hosts = normalize_allowed_pg_hosts(config.get("allowed_pg_hosts"))
        raw_persist = config.get("persist_catalog_secrets", True)
        if isinstance(raw_persist, bool):
            self.persist_catalog_secrets = raw_persist
        elif isinstance(raw_persist, (int, float)):
            self.persist_catalog_secrets = bool(raw_persist)
        else:
            self.persist_catalog_secrets = str(raw_persist).strip().lower() not in (
                "0", "false", "no", "off", "否", ""
            )
        secrets_path = (
            os.path.join(self.data_dir, ".doris_catalog_secrets.json")
            if self.persist_catalog_secrets
            else None
        )
        self.catalog_secrets = ExternalCatalogSecrets(path=secrets_path)
        if raw_fe_port is not None:
            if not _is_loopback_bind(self.bind):
                raise ValueError("fe_http_port requires a loopback Doris bind until native TLS exists")
            self.fe_http_port = int(raw_fe_port)
            self._fe_http = FeHttpMiddleware(config)
            self._fe_server = Server(self._fe_http, bind="127.0.0.1",
                                     port=self.fe_http_port)
        if raw_memory_port is not None:
            if not self.memory_block_auth_token:
                raise ValueError(
                    "memory_block_auth_token must be non-empty when memory_block_port is enabled")
            self.memory_block_port = int(raw_memory_port)
            # The transport has no TLS. It is always local, regardless of the Doris bind.
            self.memory_block_bind = "127.0.0.1"
            self._memory_http = MemoryBlockHttpMiddleware(
                store=self.memory_store, auth_token=self.memory_block_auth_token, config=config)
            self._memory_server = Server(self._memory_http, bind=self.memory_block_bind,
                                         port=self.memory_block_port)
        import_root = config.get("snapshot_import_root")
        manifest = config.get("snapshot_manifest")
        if bool(import_root) != bool(manifest):
            raise ValueError("doris 快照目录和 manifest 必须同时配置")
        if import_root:
            root = str(import_root)
            if not os.path.isabs(root):
                root = os.path.join(self.data_dir, root)
            root = os.path.abspath(root)
            try:
                conn = sqlite3.connect(self.path, isolation_level=None, timeout=30.0)
                try:
                    SnapshotCatalogImporter(conn, root).import_manifest(str(manifest))
                finally:
                    conn.close()
            except ExternalCatalogError as exc:
                raise ValueError(f"doris 快照导入失败：{exc}") from None

    @property
    def max_protocol_rows(self) -> int:
        return (MAX_PROTOCOL_ROWS if self._custom_max_protocol_rows is None
                else self._custom_max_protocol_rows)

    @property
    def max_response_bytes(self) -> int:
        return (MAX_RESPONSE_BYTES if self._custom_max_response_bytes is None
                else self._custom_max_response_bytes)

    @property
    def max_query_bytes(self) -> int:
        return (MAX_PROTOCOL_QUERY_BYTES if self._custom_max_query_bytes is None
                else self._custom_max_query_bytes)

    @property
    def max_prepared_statements(self) -> int:
        return (MAX_PREPARED_STATEMENTS if self._custom_max_prepared_statements is None
                else self._custom_max_prepared_statements)

    def _init_db(self) -> None:
        conn = sqlite3.connect(self.path, isolation_level=None, timeout=30.0)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute(f"PRAGMA busy_timeout={self.sqlite_busy_timeout_ms}")
            Catalog(conn)
        finally:
            conn.close()

    def create_handler(self, sock, addr) -> DorisHandler:
        with self._lock:
            connection_id = next(self._ids)
            self.accepted += 1
            self.connections += 1
        return DorisHandler(self, sock, addr, connection_id)

    def _client_closed(self) -> None:
        with self._lock:
            self.connections = max(0, self.connections - 1)

    def start(self) -> None:
        if self._fe_server is not None:
            self.fe_http_port = self._fe_server.start()
        if self._memory_server is not None:
            self.memory_block_port = self._memory_server.start()

    def close(self) -> None:
        if self._fe_server is not None:
            self._fe_server.shutdown()
        if self._memory_server is not None:
            self._memory_server.shutdown()


def _is_loopback_bind(bind: str) -> bool:
    text = bind.strip()
    if text.casefold() == "localhost":
        return True
    try:
        return ipaddress.ip_address(text.strip("[]")).is_loopback
    except ValueError:
        return False


def _optional_bounded_int(config: dict, key: str,
                          minimum: int, maximum: int) -> int | None:
    raw = config.get(key)
    if raw is None:
        return None
    value = int(raw)
    if not minimum <= value <= maximum:
        raise ValueError(f"doris {key} must be between {minimum} and {maximum}")
    return value


def _bounded_int(config: dict, key: str, default: int,
                 minimum: int, maximum: int) -> int:
    raw = config.get(key)
    value = default if raw is None else int(raw)
    if not minimum <= value <= maximum:
        raise ValueError(f"doris {key} must be between {minimum} and {maximum}")
    return value


def _bounded_float(config: dict, key: str, default: float,
                   minimum: float, maximum: float) -> float:
    raw = config.get(key)
    value = default if raw is None else float(raw)
    if not minimum <= value <= maximum:
        raise ValueError(f"doris {key} must be between {minimum} and {maximum}")
    return value


def _build_ssl_context(cert_path, key_path) -> ssl.SSLContext | None:
    if bool(cert_path) != bool(key_path):
        raise ValueError("doris tls_cert 和 tls_key 必须同时配置")
    if not cert_path:
        return None
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))
    return context


def _parse_auth(raw) -> tuple[str, str] | None:
    if not raw:
        return None
    if isinstance(raw, dict):
        user = str(raw.get("user") or "")
        password = str(raw.get("password") or "")
    else:
        text = str(raw)
        if ":" not in text:
            raise ValueError("doris 的 auth 需要 user:pass 形式")
        user, password = text.split(":", 1)
    if not user:
        raise ValueError("doris 的 auth 用户名不能为空")
    return user, password


class DorisHandler(Handler):
    """A MySQL-protocol connection running an independent Doris session."""

    def __init__(self, middleware: DorisMiddleware, sock, addr,
                 connection_id: int) -> None:
        super().__init__(sock, addr)
        self.mw = middleware
        self.io = wire.PacketIO(sock)
        self.connection_id = connection_id
        self.capabilities = 0
        self.scramble = auth.generate_scramble()
        self.session: DorisSession | None = None
        self.prepared: dict[int, PreparedStatement] = {}
        self._statement_ids = itertools.count(1)
        self._prepared_sql_bytes = 0
        self._prepared_long_data_bytes = 0

    def serve_loop(self) -> None:
        try:
            if self._handshake():
                self._command_loop()
        except (EOFError, OSError):
            pass
        finally:
            self._close_session()
            self.close()
            self.mw._client_closed()

    def _handshake(self) -> bool:
        self.io.reset()
        capabilities = SERVER_CAPABILITIES
        if self.mw.ssl_context is not None:
            capabilities |= wire.CLIENT_SSL
        self._write(wire.build_handshake(
            server_version=self.mw.server_version,
            connection_id=self.connection_id,
            scramble=self.scramble,
            auth_plugin=AUTH_PLUGIN,
            capabilities=capabilities,
        ))
        try:
            raw_response = self.io.read_packet(
                max_size=MAX_HANDSHAKE_PACKET_BYTES,
                timeout=HANDSHAKE_TIMEOUT_SECONDS)
            if (self.mw.ssl_context is not None
                    and len(raw_response) == 32
                    and struct.unpack_from("<I", raw_response, 0)[0] & wire.CLIENT_SSL):
                self.sock = self.mw.ssl_context.wrap_socket(
                    self.sock, server_side=True)
                self.io.sock = self.sock
                raw_response = self.io.read_packet(
                    max_size=MAX_HANDSHAKE_PACKET_BYTES,
                    timeout=HANDSHAKE_TIMEOUT_SECONDS)
            response = wire.parse_handshake_response(raw_response)
        except (EOFError, ValueError, ssl.SSLError, OSError) as exc:
            if not isinstance(exc, ssl.SSLError):
                self._send_error(wire.ER_UNKNOWN_ERROR, f"握手失败：{exc}")
            return False
        if not response["capabilities"] & wire.CLIENT_PROTOCOL_41:
            self._send_error(wire.ER_NOT_SUPPORTED_YET, "只支持 MySQL 4.1+ 协议")
            return False
        self.capabilities = response["capabilities"] & capabilities
        user = str(response["user"] or "")
        token = response["auth_response"]
        plugin = response["plugin"] or AUTH_PLUGIN
        if plugin != AUTH_PLUGIN:
            self._write(wire.build_auth_switch(AUTH_PLUGIN, self.scramble))
            try:
                token = self.io.read_packet(
                    max_size=MAX_HANDSHAKE_PACKET_BYTES,
                    timeout=HANDSHAKE_TIMEOUT_SECONDS)
            except EOFError:
                return False
            except wire.PacketTooLarge:
                self._send_error(wire.ER_DATA_TOO_LONG,
                                 "认证包超过大小限制", "22001")
                return False
        if not self._authenticate(user, token):
            self._send_error(
                wire.ER_ACCESS_DENIED_ERROR,
                f"Access denied for user '{user}'@'localhost'",
                "28000")
            return False

        try:
            self.session = self._open_session()
            if user:
                # D-a2 R8：CURRENT_USER 报告认证用户（实测 'root'@'%' 形态）。
                self.session.current_user = f"'{user}'@'%'"
            database = response["database"]
            if database:
                self.session.use_database(database)
        except DorisError as exc:
            self._send_error(exc.code, exc.message, exc.sqlstate)
            self._close_session()
            return False
        self._write(wire.build_ok(
            status=self._status_flags(),
            capabilities=self.capabilities,
        ))
        if self.mw.verbose:
            log("INFO", f"[doris] 客户端已连接 {self.addr} user={user}")
        return True

    def _open_session(self) -> DorisSession:
        conn = sqlite3.connect(self.mw.path, isolation_level=None,
                               timeout=30.0, check_same_thread=False)
        conn.execute(f"PRAGMA busy_timeout={self.mw.sqlite_busy_timeout_ms}")
        return DorisSession(conn, timezone_offset=self.mw.timezone_offset,
                            local_backend=self.mw.local_backend,
                            mysql_max_allowed_packet=self.mw.max_response_bytes,
                            mysql_wait_timeout=IDLE_COMMAND_TIMEOUT_SECONDS,
                            allowed_pg_hosts=self.mw.allowed_pg_hosts,
                            catalog_secrets=self.mw.catalog_secrets,
                            max_result_columns=self.mw.max_result_columns,
                            max_sql_tokens=self.mw.max_sql_tokens,
                            max_sql_nesting=self.mw.max_sql_nesting,
                            writer_semaphore=self.mw._writer_semaphore,
                            writer_wait_timeout=self.mw.writer_wait_timeout_seconds)

    def _authenticate(self, user: str, token: bytes) -> bool:
        expected = self.mw.auth
        if expected is None:
            return True
        expected_user, password = expected
        if user != expected_user:
            return False
        if not password:
            return not token
        return auth.verify(AUTH_PLUGIN, password, self.scramble, token)

    def _command_loop(self) -> None:
        while not self.closed:
            try:
                max_query = self.mw.max_query_bytes
                query_limit = (max_query if isinstance(max_query, int)
                               else MAX_PROTOCOL_QUERY_BYTES)
                payload = self.io.read_packet(
                    max_size=query_limit + 1,
                    timeout=COMMAND_PACKET_TIMEOUT_SECONDS,
                    timeout_after_first_byte=True,
                    idle_timeout=IDLE_COMMAND_TIMEOUT_SECONDS)
            except wire.PacketTooLarge as exc:
                self._send_error(wire.ER_DATA_TOO_LONG,
                                 "SQL 超过 DorisCompat v1 的 1 MiB 限制", "22001")
                if exc.has_continuation:
                    return
                continue
            if not payload:
                self._send_error(wire.ER_UNKNOWN_COM_ERROR, "空命令包")
                continue
            command, body = payload[0], payload[1:]
            with self.mw._lock:
                self.mw.requests += 1
            try:
                if command == wire.COM_QUIT:
                    return
                if command == wire.COM_PING:
                    self._send_ok()
                    continue
                if command == wire.COM_INIT_DB:
                    self._init_database(body)
                    continue
                if command == wire.COM_RESET_CONNECTION:
                    if self.session is not None:
                        self.session.reset()
                    self._clear_prepared()
                    self._send_ok()
                    continue
                if command == wire.COM_QUERY:
                    self._query(body)
                    continue
                if command == wire.COM_STMT_PREPARE:
                    self._prepare_statement(body)
                    continue
                if command == wire.COM_STMT_EXECUTE:
                    self._execute_statement(body)
                    continue
                if command == wire.COM_STMT_SEND_LONG_DATA:
                    self._statement_long_data(body)
                    continue
                if command == wire.COM_STMT_RESET:
                    self._reset_statement(body)
                    continue
                if command == wire.COM_STMT_CLOSE:
                    self._close_statement(body)
                    continue
                self._send_error(wire.ER_UNKNOWN_COM_ERROR,
                                 f"不支持的 MySQL 命令：0x{command:02x}", "08S01")
            except DorisError as exc:
                self._send_error(exc.code, exc.message, exc.sqlstate)
            except sqlite3.Error as exc:
                self._send_error(wire.ER_UNKNOWN_ERROR, str(exc))
            except Exception:  # noqa: BLE001
                log("ERROR", f"[doris] 命令异常 {self.addr}: {traceback.format_exc()}")
                self._write(wire.build_err(wire.ER_UNKNOWN_ERROR,
                                           "内部错误：服务端异常"))

    def _init_database(self, payload: bytes) -> None:
        try:
            if self.session is None:
                raise DorisError("连接会话未初始化")
            self.session.use_database(payload.decode("utf-8"))
            self._send_ok()
        except (DorisError, UnicodeDecodeError) as exc:
            self._send_error(
                exc.code if isinstance(exc, DorisError) else 1049,
                exc.message if isinstance(exc, DorisError) else "数据库名不是 UTF-8",
                exc.sqlstate if isinstance(exc, DorisError) else "42000")

    def _query(self, payload: bytes) -> None:
        if len(payload) > self.mw.max_query_bytes:
            self._send_error(wire.ER_DATA_TOO_LONG,
                             f"SQL 超过 DorisCompat v1 的 {self.mw.max_query_bytes} 字节限制", "22001")
            return
        try:
            if self.session is None:
                raise DorisError("连接会话未初始化")
            statement = payload.decode("utf-8")
            result = self.session.execute(
                statement, max_rows=self.mw.max_protocol_rows,
                max_bytes=self.mw.max_response_bytes, timeout=self.mw.query_timeout_seconds)
        except UnicodeDecodeError:
            self._send_error(wire.ER_PARSE_ERROR, "SQL 不是 UTF-8", "42000")
            return
        except DorisError as exc:
            self._send_error(exc.code, exc.message, exc.sqlstate)
            return
        if result.truncated or len(result.rows) > self.mw.max_protocol_rows:
            self._send_error(wire.ER_DATA_TOO_LONG,
                             "查询结果超过 DorisCompat v1 的行数或字节上限", "22001")
            return
        self._send_result(result)

    def _prepare_statement(self, payload: bytes) -> None:
        try:
            if self.session is None:
                raise DorisError("连接会话未初始化")
            with with_sql_limits(self.mw.max_sql_tokens, self.mw.max_sql_nesting):
                statement = normalize_statement(payload.decode("utf-8"))
                statement_bytes = len(payload)
                if (len(self.prepared) >= self.mw.max_prepared_statements
                        or self._prepared_sql_bytes + statement_bytes
                        > MAX_PREPARED_SQL_BYTES):
                    raise DorisError("prepared statement 连接内存上限已达到",
                                     code=1461, sqlstate="42000")
                head = first_keyword(statement)
                if head not in {"SELECT", "INSERT", "UPDATE", "DELETE", "DESC", "DESCRIBE"}:
                    raise DorisError(
                        "DorisCompat v1 预处理仅支持 SELECT、INSERT、UPDATE、DELETE 和 DESCRIBE",
                        code=1235, sqlstate="42000")
                parameter_count = count_parameters(statement)
            if head == "SELECT":
                result = describe_select(self.session, statement, parameter_count)
            elif head in {"DESC", "DESCRIBE"}:
                result = describe_table(self.session, statement, parameter_count)
            else:
                result = Result([], [])
                if head == "INSERT":
                    validate_prepared_insert(self.session, statement, parameter_count)
                elif head == "UPDATE":
                    validate_prepared_update(self.session, statement, parameter_count)
                else:
                    validate_prepared_delete(self.session, statement, parameter_count)
            statement_id = next(self._statement_ids)
            self.prepared[statement_id] = PreparedStatement(
                statement_id, statement, parameter_count)
            self._prepared_sql_bytes += statement_bytes
            result_types = [
                _column_type([], index, result.column_types[index]
                             if index < len(result.column_types) else None)
                for index in range(len(result.columns))
            ]
            response = b"\x00" + struct.pack(
                "<IHHBH", statement_id, len(result.columns), parameter_count, 0, 0)
            self._write(response)
            for index in range(parameter_count):
                self._write(wire.build_column(
                    "?", wire.MYSQL_TYPE_VAR_STRING,
                    schema=self.session.database or ""))
            if parameter_count and not (self.capabilities & wire.CLIENT_DEPRECATE_EOF):
                self._write(wire.build_eof(
                    status=self._status_flags(), capabilities=self.capabilities))
            for name, type_code in zip(result.columns, result_types):
                self._write(wire.build_column(
                    name, type_code,
                    charset=(wire.BINARY_CHARSET if type_code == wire.MYSQL_TYPE_BLOB
                             else wire.UTF8MB4_GENERAL_CI),
                    flags=(wire.BINARY_FLAG | wire.BLOB_FLAG
                           if type_code == wire.MYSQL_TYPE_BLOB else 0),
                    schema=self.session.database or ""))
            if result.columns and not (self.capabilities & wire.CLIENT_DEPRECATE_EOF):
                self._write(wire.build_eof(
                    status=self._status_flags(), capabilities=self.capabilities))
        except DorisError as exc:
            self._send_error(exc.code, exc.message, exc.sqlstate)
        except (UnicodeDecodeError, struct.error, ValueError) as exc:
            self._send_error(wire.ER_PARSE_ERROR, str(exc), "42000")

    def _execute_statement(self, payload: bytes) -> None:
        if len(payload) < 9:
            self._send_error(wire.ER_UNKNOWN_ERROR, "COM_STMT_EXECUTE 包过短")
            return
        statement_id = struct.unpack_from("<I", payload)[0]
        statement = self.prepared.get(statement_id)
        if statement is None:
            self._send_error(1243, f"Unknown prepared statement handler ({statement_id})",
                             "HY000")
            return
        try:
            flags = payload[4]
            iteration_count = struct.unpack_from("<I", payload, 5)[0]
            if flags != 0 or iteration_count != 1:
                raise DorisError("DorisCompat v1 不支持游标或批量预处理执行",
                                 code=1235, sqlstate="42000")
            count = statement.parameter_count
            offset = 9
            bitmap_size = (count + 7) // 8
            if len(payload) < offset + bitmap_size:
                raise DorisError("COM_STMT_EXECUTE 参数位图不完整",
                                 code=1210, sqlstate="HY000")
            null_bitmap = payload[offset:offset + bitmap_size]
            offset += bitmap_size
            has_new_types = False
            if count:
                if offset >= len(payload):
                    raise DorisError("COM_STMT_EXECUTE 缺少参数类型标志",
                                     code=1210, sqlstate="HY000")
                has_new_types = payload[offset]
                if has_new_types not in (0, 1):
                    raise DorisError("COM_STMT_EXECUTE 参数类型标志无效",
                                     code=1210, sqlstate="HY000")
                offset += 1
                if has_new_types:
                    if len(payload) < offset + count * 2:
                        raise DorisError("COM_STMT_EXECUTE 参数类型区不完整",
                                         code=1210, sqlstate="HY000")
                    parameter_types = []
                    for index in range(count):
                        type_code = payload[offset + index * 2]
                        flags = payload[offset + index * 2 + 1]
                        if flags & 0x7F:
                            raise DorisError(
                                "COM_STMT_EXECUTE 参数类型标志无效",
                                code=1210, sqlstate="HY000")
                        parameter_types.append((type_code, bool(flags & 0x80)))
                    statement.parameter_types = parameter_types
                    offset += count * 2
                elif len(statement.parameter_types) != count:
                    raise DorisError("COM_STMT_EXECUTE 未提供参数类型",
                                     code=1210, sqlstate="HY000")
            if statement.long_data_error:
                raise DorisError("预处理长数据超过 8 MiB 限制", code=1406,
                                 sqlstate="22001")
            values = []
            supported_types = {
                wire.MYSQL_TYPE_TINY, wire.MYSQL_TYPE_SHORT, wire.MYSQL_TYPE_LONG,
                wire.MYSQL_TYPE_INT24, wire.MYSQL_TYPE_LONGLONG,
                wire.MYSQL_TYPE_YEAR, wire.MYSQL_TYPE_FLOAT, wire.MYSQL_TYPE_DOUBLE,
                wire.MYSQL_TYPE_DATE, wire.MYSQL_TYPE_NEWDATE,
                wire.MYSQL_TYPE_TIME, wire.MYSQL_TYPE_DATETIME,
                wire.MYSQL_TYPE_TIMESTAMP, wire.MYSQL_TYPE_DATETIME2,
                wire.MYSQL_TYPE_TIMESTAMP2, wire.MYSQL_TYPE_DECIMAL,
                wire.MYSQL_TYPE_NEWDECIMAL, wire.MYSQL_TYPE_VARCHAR,
                wire.MYSQL_TYPE_BIT, wire.MYSQL_TYPE_JSON, wire.MYSQL_TYPE_ENUM,
                wire.MYSQL_TYPE_SET, wire.MYSQL_TYPE_TINY_BLOB,
                wire.MYSQL_TYPE_MEDIUM_BLOB, wire.MYSQL_TYPE_LONG_BLOB,
                wire.MYSQL_TYPE_BLOB, wire.MYSQL_TYPE_VAR_STRING,
                wire.MYSQL_TYPE_STRING,
            }
            string_types = {
                wire.MYSQL_TYPE_DECIMAL, wire.MYSQL_TYPE_NEWDECIMAL,
                wire.MYSQL_TYPE_VARCHAR, wire.MYSQL_TYPE_BIT, wire.MYSQL_TYPE_JSON,
                wire.MYSQL_TYPE_ENUM, wire.MYSQL_TYPE_SET,
                wire.MYSQL_TYPE_TINY_BLOB, wire.MYSQL_TYPE_MEDIUM_BLOB,
                wire.MYSQL_TYPE_LONG_BLOB, wire.MYSQL_TYPE_BLOB,
                wire.MYSQL_TYPE_VAR_STRING, wire.MYSQL_TYPE_STRING,
            }
            for index in range(count):
                type_code, unsigned = statement.parameter_types[index]
                if type_code != wire.MYSQL_TYPE_NULL and type_code not in supported_types:
                    raise DorisError(f"不支持的预处理参数类型：{type_code}",
                                     code=1235, sqlstate="42000")
                is_null = bool(null_bitmap[index // 8] & (1 << (index % 8)))
                if is_null or type_code == wire.MYSQL_TYPE_NULL:
                    values.append(None)
                    continue
                if index in statement.long_data:
                    if type_code not in string_types:
                        raise DorisError("长数据参数必须使用字符串或二进制类型",
                                         code=1210, sqlstate="HY000")
                    value = bytes(statement.long_data[index])
                else:
                    value, offset = wire.decode_binary_value(
                        payload, offset, type_code, unsigned)
                values.append(value)
            if offset != len(payload):
                raise DorisError("COM_STMT_EXECUTE 包含多余参数数据",
                                 code=1210, sqlstate="HY000")
            if self.session is None:
                raise DorisError("连接会话未初始化")
            result = self.session.execute(
                statement.sql, parameters=values, max_rows=self.mw.max_protocol_rows,
                max_bytes=self.mw.max_response_bytes, timeout=self.mw.query_timeout_seconds)
            if result.truncated:
                raise DorisError(
                    "查询结果超过 DorisCompat v1 的行数或字节上限",
                    code=wire.ER_DATA_TOO_LONG, sqlstate="22001")
            self._send_result(result, binary=True)
        except DorisError as exc:
            self._send_error(exc.code, exc.message, exc.sqlstate)
        except (IndexError, struct.error, ValueError, OverflowError) as exc:
            self._send_error(1210, f"COM_STMT_EXECUTE 参数格式错误：{exc}", "HY000")
        finally:
            self._reset_prepared_statement(statement)

    def _statement_long_data(self, payload: bytes) -> None:
        if len(payload) < 6:
            return
        statement_id, parameter_id = struct.unpack_from("<IH", payload)
        statement = self.prepared.get(statement_id)
        if statement is None or parameter_id >= statement.parameter_count:
            return
        if statement.long_data_error:
            return
        data = payload[6:]
        current = statement.long_data.get(parameter_id)
        current_size = len(current) if current is not None else 0
        entry_cost = PREPARED_LONG_DATA_ENTRY_BYTES if current is None else 0
        if (current_size + len(data) > MAX_PREPARED_LONG_DATA_BYTES
                or self._prepared_long_data_bytes + len(data) + entry_cost
                > MAX_PREPARED_LONG_DATA_BYTES):
            statement.long_data_error = True
            return
        if current is None:
            current = bytearray()
            statement.long_data[parameter_id] = current
        current.extend(data)
        self._prepared_long_data_bytes += len(data) + entry_cost

    def _reset_statement(self, payload: bytes) -> None:
        if len(payload) != 4:
            self._send_error(wire.ER_UNKNOWN_ERROR, "COM_STMT_RESET 包格式错误")
            return
        statement_id = struct.unpack("<I", payload)[0]
        statement = self.prepared.get(statement_id)
        if statement is None:
            self._send_error(1243, f"Unknown prepared statement handler ({statement_id})")
            return
        self._reset_prepared_statement(statement)
        self._send_ok()

    def _close_statement(self, payload: bytes) -> None:
        if len(payload) == 4:
            statement = self.prepared.pop(struct.unpack("<I", payload)[0], None)
            if statement is not None:
                self._prepared_sql_bytes -= statement.sql_size
                self._reset_prepared_statement(statement)

    def _reset_prepared_statement(self, statement: PreparedStatement) -> None:
        self._prepared_long_data_bytes -= sum(
            PREPARED_LONG_DATA_ENTRY_BYTES + len(data)
            for data in statement.long_data.values())
        statement.reset()

    def _clear_prepared(self) -> None:
        self.prepared.clear()
        self._prepared_sql_bytes = 0
        self._prepared_long_data_bytes = 0

    def _send_result(self, result: Result, *, binary: bool = False) -> None:
        if not result.columns:
            self._send_ok(result.affected_rows, result.last_insert_id)
            return
        type_codes = [
            _column_type(result.rows, index,
                         result.column_types[index]
                         if index < len(result.column_types) else None)
            for index in range(len(result.columns))
        ]
        # 文本协议按 declared 类型渲染浮点（实测 Doris 4.1.5 outfmt：DOUBLE
        # 列输出最短往返文本且整数值无小数点，FLOAT 按 32 位值）；二进制协议
        # 照旧发送二进制 double。declared 为 DOUBLE/FLOAT 以外的列（含 DECIMAL
        # 字面量与无 declared 的表达式）不做处理。
        # D-b4 P2-1：非有限浮点（NaN/±inf）无论列类型推断一律渲染
        # NaN / Infinity / -Infinity（实测 g12：1e308 * 10 -> Infinity、
        # 1e308 * 10 * 0 -> NaN，与列推断无关）。
        float_renderers = _float_renderers(result.column_types)
        rendered_rows = result.rows
        if not binary:
            renderers = float_renderers if float_renderers is not None \
                else [None] * len(result.columns)
            rendered_rows = [
                tuple(_protocol_text_value(value, renderer)
                      for renderer, value in zip(renderers, row))
                for row in result.rows
            ]
        column_packets = [
            wire.build_column(
                name, type_code,
                charset=(wire.BINARY_CHARSET
                         if type_code == wire.MYSQL_TYPE_BLOB
                         else wire.UTF8MB4_GENERAL_CI),
                flags=(wire.BINARY_FLAG | wire.BLOB_FLAG
                       if type_code == wire.MYSQL_TYPE_BLOB else 0),
                schema=(self.session.database if self.session and self.session.database else ""))
            for name, type_code in zip(result.columns, type_codes)
        ]
        column_count = wire.lenenc_int(len(result.columns))
        status = self._status_flags()
        eof_packets = ([] if self.capabilities & wire.CLIENT_DEPRECATE_EOF else
                       [wire.build_eof(status=status, capabilities=self.capabilities)])
        eof_packets.append(wire.build_eof(
            status=status, capabilities=self.capabilities))
        response_bytes = len(column_count) + 4
        response_bytes += sum(len(packet) + 4 for packet in column_packets)
        response_bytes += sum(len(packet) + 4 for packet in eof_packets)
        row_packets = []
        for row in rendered_rows:
            packet = (wire.build_binary_row(row, type_codes) if binary
                      else wire.build_text_row(row))
            response_bytes += len(packet) + 4
            if len(packet) >= 0xFFFFFF or response_bytes > self.mw.max_response_bytes:
                self._send_error(wire.ER_DATA_TOO_LONG,
                                 "单次查询响应超过 DorisCompat v1 的字节上限", "22001")
                return
            row_packets.append(packet)
        if response_bytes > self.mw.max_response_bytes:
            self._send_error(wire.ER_DATA_TOO_LONG,
                             "单次查询响应超过 DorisCompat v1 的字节上限", "22001")
            return
        self._write(column_count)
        for packet in column_packets:
            self._write(packet)
        if eof_packets and not self.capabilities & wire.CLIENT_DEPRECATE_EOF:
            self._write(eof_packets[0])
        for packet in row_packets:
            self._write(packet)
        self._write(eof_packets[-1])

    def _status_flags(self) -> int:
        status = 0
        if self.session is None or self.session.autocommit:
            status |= wire.SERVER_STATUS_AUTOCOMMIT
        if self.session is not None and self.session.in_transaction:
            status |= wire.SERVER_STATUS_IN_TRANS
        return status

    def _send_ok(self, affected_rows: int = 0, last_insert_id: int = 0) -> None:
        self._write(wire.build_ok(
            affected_rows=affected_rows,
            last_insert_id=last_insert_id,
            status=self._status_flags(),
            capabilities=self.capabilities,
        ))

    def _send_error(self, code: int, message: str, sqlstate: str = "HY000") -> None:
        self._write(wire.build_err(code, message, sqlstate))

    def _write(self, payload: bytes) -> None:
        self.io.write_packet(payload)

    def _close_session(self) -> None:
        self._clear_prepared()
        if self.session is not None:
            try:
                self.session.close()
            except (sqlite3.Error, DorisError):
                pass
            self.session = None


def _promote_integer_type(values: list, minimum_type: int) -> int:
    types = (wire.MYSQL_TYPE_TINY, wire.MYSQL_TYPE_SHORT,
             wire.MYSQL_TYPE_LONG, wire.MYSQL_TYPE_LONGLONG)
    bounds = {
        wire.MYSQL_TYPE_TINY: (-128, 127),
        wire.MYSQL_TYPE_SHORT: (-32_768, 32_767),
        wire.MYSQL_TYPE_LONG: (-2_147_483_648, 2_147_483_647),
        wire.MYSQL_TYPE_LONGLONG: (-(1 << 63), (1 << 63) - 1),
    }
    start = types.index(minimum_type)
    if not all(isinstance(value, int) for value in values):
        return minimum_type
    for type_code in types[start:]:
        lower, upper = bounds[type_code]
        if all(lower <= value <= upper for value in values):
            return type_code
    return wire.MYSQL_TYPE_LONGLONG


def _float_renderers(column_types) -> list | None:
    """按 declared 类型为各列返回浮点文本渲染函数（非浮点列为 None）；
    整列表都不含 DOUBLE/FLOAT 时返回 None（避免逐行重建）。"""
    renderers = []
    for index in range(len(column_types)):
        declared = column_types[index] if index < len(column_types) else None
        base = re.split(r"[<(]", declared, maxsplit=1)[0].strip().upper() \
            if declared else ""
        if base == "DOUBLE":
            renderers.append(_format_double_text)
        elif base in {"FLOAT", "REAL"}:
            renderers.append(_format_float32_text)
        else:
            renderers.append(None)
    return renderers if any(renderers) else None


def _protocol_text_value(value, renderer):
    """文本协议单元格渲染：非有限浮点一律 NaN / Infinity / -Infinity
    （D-b4 P2-1 实测，与列类型推断无关）；其余按 declared 渲染器。"""
    if isinstance(value, float) and not math.isfinite(value):
        if math.isnan(value):
            return "NaN"
        return "Infinity" if value > 0 else "-Infinity"
    if renderer is not None and value is not None:
        return renderer(value)
    return value


def _column_type(rows: list[tuple], index: int, declared_type: str | None = None) -> int:
    values = [row[index] for row in rows if row[index] is not None]
    if any(isinstance(value, (bytes, bytearray, memoryview)) for value in values):
        return wire.MYSQL_TYPE_BLOB
    if declared_type:
        base = re.split(r"[<(]", declared_type, maxsplit=1)[0].strip().upper()
        if base in {"TINYINT", "BOOL", "BOOLEAN"}:
            return _promote_integer_type(values, wire.MYSQL_TYPE_TINY)
        if base in {"SMALLINT", "INT2"}:
            return _promote_integer_type(values, wire.MYSQL_TYPE_SHORT)
        if base in {"INT", "INTEGER", "INT1", "INT4", "YEAR"}:
            return _promote_integer_type(values, wire.MYSQL_TYPE_LONG)
        if base in {"BIGINT", "INT8"}:
            return _promote_integer_type(values, wire.MYSQL_TYPE_LONGLONG)
        if base in {"FLOAT", "REAL"}:
            return wire.MYSQL_TYPE_FLOAT
        if base == "DOUBLE":
            return wire.MYSQL_TYPE_DOUBLE
        if base in {
                "DECIMAL", "DECIMALV2", "DECIMALV3", "DECIMAL32", "DECIMAL64",
                "DECIMAL128", "DECIMAL256", "NUMERIC"}:
            return wire.MYSQL_TYPE_NEWDECIMAL
        if base in {"BINARY", "VARBINARY", "BLOB", "TINYBLOB",
                    "MEDIUMBLOB", "LONGBLOB", "BITMAP"}:
            return wire.MYSQL_TYPE_BLOB
        if base in {"DATE", "DATEV2"}:
            return wire.MYSQL_TYPE_DATE
        if base == "TIME":
            return wire.MYSQL_TYPE_TIME
        if base in {"DATETIME", "DATETIMEV2"}:
            return wire.MYSQL_TYPE_DATETIME
        return wire.MYSQL_TYPE_VAR_STRING
    values = [row[index] for row in rows if row[index] is not None]
    if not values:
        return wire.MYSQL_TYPE_VAR_STRING
    if all(isinstance(value, int) and not isinstance(value, bool) for value in values):
        return wire.MYSQL_TYPE_LONGLONG
    if all(isinstance(value, (int, float)) for value in values):
        return wire.MYSQL_TYPE_DOUBLE
    return wire.MYSQL_TYPE_VAR_STRING


__all__ = ["DorisHandler", "DorisMiddleware"]
