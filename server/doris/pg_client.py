"""Minimal stdlib-only PostgreSQL v3 wire client for read-only catalog access."""
from __future__ import annotations

import base64
import hashlib
import hmac
import math
import secrets
import socket
import struct
import time

PROTOCOL_VERSION = 196608  # 3.0
DEFAULT_MAX_ROWS = 100_000
DEFAULT_MAX_BYTES = 64 * 1024 * 1024
DEFAULT_TIMEOUT = 30.0
MAX_MESSAGE_BYTES = 16 * 1024 * 1024
MAX_SCRAM_ITERATIONS = 1_000_000

_AUTH_OK = 0
_AUTH_CLEARTEXT = 3
_AUTH_MD5 = 5
_AUTH_SASL = 10
_AUTH_SASL_CONTINUE = 11
_AUTH_SASL_FINAL = 12

# Common PostgreSQL type OIDs mapped to Doris logical types.
_OID_TO_DORIS = {
    16: "BOOLEAN",       # bool
    20: "BIGINT",        # int8
    21: "SMALLINT",      # int2
    23: "INT",           # int4
    114: "JSON",         # json
    700: "FLOAT",        # float4
    701: "DOUBLE",       # float8
    1082: "DATE",        # date
    1114: "DATETIME",    # timestamp
    1184: "DATETIME",    # timestamptz
    1700: "VARCHAR",     # numeric (kept as exact text locally)
    3802: "JSON",        # jsonb
}
_INT_TYPES = {"BOOLEAN", "SMALLINT", "INT", "BIGINT"}
_FLOAT_TYPES = {"FLOAT", "DOUBLE"}


class PgClientError(Exception):
    """A redacted error communicating with or reading from PostgreSQL."""


def redact_secrets(text: str, secret_values: tuple[str, ...] | list[str] = ()) -> str:
    """Replace any non-empty secret value in text with '***'."""
    redacted = str(text)
    for secret in secret_values:
        if secret:
            redacted = redacted.replace(secret, "***")
    return redacted


def quote_pg_ident(identifier: str) -> str:
    """Double-quote a PostgreSQL identifier after rejecting NUL bytes."""
    if "\x00" in identifier or not identifier:
        raise PgClientError("invalid PostgreSQL identifier")
    return '"' + identifier.replace('"', '""') + '"'


def _parse_scram_kv(payload: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for part in payload.split(","):
        if "=" not in part:
            raise PgClientError("malformed SCRAM server message")
        key, value = part.split("=", 1)
        if key in values:
            raise PgClientError("duplicate field in SCRAM server message")
        values[key] = value
    return values


def _sasl_escape_username(user: str) -> str:
    return user.replace("=", "=3D").replace(",", "=2C")


def _decode_pg_error(payload: bytes, secret_values: tuple[str, ...]) -> str:
    fields: dict[str, str] = {}
    for raw in payload.split(b"\x00"):
        if not raw:
            continue
        code = chr(raw[0])
        fields[code] = raw[1:].decode("utf-8", errors="replace")
    message = fields.get("M") or "PostgreSQL error"
    sqlstate = fields.get("C")
    if sqlstate:
        message = f"[{sqlstate}] {message}"
    return redact_secrets(message, secret_values)


def _decode_cstr(buf: bytes, offset: int) -> tuple[str, int]:
    end = buf.find(b"\x00", offset)
    if end < 0:
        raise PgClientError("malformed PostgreSQL protocol message")
    return buf[offset:end].decode("utf-8", errors="replace"), end + 1


def _coerce_value(raw: bytes | None, doris_type: str):
    if raw is None:
        return None
    text = raw.decode("utf-8", errors="replace")
    if doris_type == "BOOLEAN":
        lowered = text.lower()
        if lowered in {"t", "true", "1", "yes", "on"}:
            return 1
        if lowered in {"f", "false", "0", "no", "off"}:
            return 0
        raise PgClientError("invalid PostgreSQL boolean value")
    if doris_type in {"SMALLINT", "INT", "BIGINT"}:
        try:
            return int(text)
        except ValueError as exc:
            raise PgClientError("invalid PostgreSQL integer value") from exc
    if doris_type in _FLOAT_TYPES:
        try:
            number = float(text)
        except ValueError as exc:
            raise PgClientError("invalid PostgreSQL float value") from exc
        return number if math.isfinite(number) else text
    return text


def sqlite_type_for_doris(doris_type: str) -> str:
    if doris_type in _INT_TYPES:
        return "INTEGER"
    if doris_type in _FLOAT_TYPES:
        return "REAL"
    return "TEXT"


class PgClient:
    """Short-lived, plain-TCP PostgreSQL v3 client enforcing strict bounds."""

    def __init__(
        self,
        host: str,
        port: int,
        database: str,
        user: str,
        password: str,
        *,
        timeout: float = DEFAULT_TIMEOUT,
        max_rows: int = DEFAULT_MAX_ROWS,
        max_bytes: int = DEFAULT_MAX_BYTES,
    ) -> None:
        self.host = host
        self.port = int(port)
        self.database = database
        self.user = user
        self.password = password
        self.timeout = float(timeout)
        self.max_rows = int(max_rows)
        self.max_bytes = int(max_bytes)
        self._secrets = (password,) if password else ()
        self._sock: socket.socket | None = None
        self._deadline = 0.0

    def _remaining(self) -> float:
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise PgClientError("PostgreSQL query timed out")
        return remaining

    def _send_all(self, data: bytes) -> None:
        assert self._sock is not None
        self._sock.settimeout(self._remaining())
        try:
            self._sock.sendall(data)
        except (OSError, TimeoutError) as exc:
            raise PgClientError(redact_secrets(f"PostgreSQL send failed: {exc}", self._secrets)) from None

    def _recv_exact(self, size: int) -> bytes:
        assert self._sock is not None
        buf = bytearray()
        while len(buf) < size:
            self._sock.settimeout(self._remaining())
            try:
                chunk = self._sock.recv(size - len(buf))
            except (OSError, TimeoutError) as exc:
                raise PgClientError(redact_secrets(f"PostgreSQL receive failed: {exc}", self._secrets)) from None
            if not chunk:
                raise PgClientError("PostgreSQL connection closed unexpectedly")
            buf.extend(chunk)
        return bytes(buf)

    def _send_msg(self, tag: bytes, payload: bytes) -> None:
        self._send_all(tag + struct.pack("!I", len(payload) + 4) + payload)

    def _read_msg(self) -> tuple[bytes, bytes]:
        header = self._recv_exact(5)
        tag = header[:1]
        length = struct.unpack("!I", header[1:])[0]
        if length < 4 or length > MAX_MESSAGE_BYTES:
            raise PgClientError("PostgreSQL message length out of bounds")
        return tag, self._recv_exact(length - 4)

    def connect(self) -> None:
        self._deadline = time.monotonic() + self.timeout
        try:
            sock = socket.create_connection(
                (self.host, self.port), timeout=self._remaining()
            )
        except (OSError, TimeoutError) as exc:
            raise PgClientError(
                redact_secrets(
                    f"could not connect to PostgreSQL {self.host}:{self.port}: {exc}",
                    self._secrets,
                )
            ) from None
        self._sock = sock
        params = [
            ("user", self.user),
            ("database", self.database),
            ("client_encoding", "UTF8"),
            ("application_name", "SQLiteAnything-DorisCompat"),
        ]
        body = struct.pack("!I", PROTOCOL_VERSION)
        for key, value in params:
            body += key.encode("utf-8") + b"\x00" + value.encode("utf-8") + b"\x00"
        body += b"\x00"
        self._send_all(struct.pack("!I", len(body) + 4) + body)
        self._authenticate()

    def _authenticate(self) -> None:
        scram_state: dict | None = None
        while True:
            tag, payload = self._read_msg()
            if tag == b"R":
                if len(payload) < 4:
                    raise PgClientError("malformed PostgreSQL auth message")
                code = struct.unpack("!I", payload[:4])[0]
                if code == _AUTH_OK:
                    continue
                if code == _AUTH_CLEARTEXT:
                    self._send_msg(b"p", self.password.encode("utf-8") + b"\x00")
                elif code == _AUTH_MD5:
                    if len(payload) != 8:
                        raise PgClientError("malformed PostgreSQL MD5 challenge")
                    salt = payload[4:8]
                    inner = hashlib.md5(
                        self.password.encode("utf-8") + self.user.encode("utf-8")
                    ).hexdigest().encode("ascii")
                    digest = "md5" + hashlib.md5(inner + salt).hexdigest()
                    self._send_msg(b"p", digest.encode("ascii") + b"\x00")
                elif code == _AUTH_SASL:
                    mechanisms = [
                        item.decode("ascii", errors="ignore")
                        for item in payload[4:].split(b"\x00")
                        if item
                    ]
                    if "SCRAM-SHA-256" not in mechanisms:
                        raise PgClientError("PostgreSQL server does not offer SCRAM-SHA-256")
                    nonce = base64.b64encode(secrets.token_bytes(18)).decode("ascii")
                    client_first_bare = f"n={_sasl_escape_username(self.user)},r={nonce}"
                    client_first = f"n,,{client_first_bare}".encode("utf-8")
                    mech = b"SCRAM-SHA-256\x00"
                    self._send_msg(
                        b"p", mech + struct.pack("!I", len(client_first)) + client_first
                    )
                    scram_state = {"nonce": nonce, "client_first_bare": client_first_bare}
                elif code == _AUTH_SASL_CONTINUE:
                    if scram_state is None:
                        raise PgClientError("unexpected SCRAM continue message")
                    server_first = payload[4:].decode("utf-8")
                    fields = _parse_scram_kv(server_first)
                    server_nonce = fields.get("r", "")
                    salt_b64 = fields.get("s", "")
                    iter_raw = fields.get("i", "")
                    if (
                        not server_nonce.startswith(scram_state["nonce"])
                        or len(server_nonce) <= len(scram_state["nonce"])
                        or not iter_raw.isdigit()
                    ):
                        raise PgClientError("invalid SCRAM server challenge")
                    iterations = int(iter_raw)
                    if iterations < 1 or iterations > MAX_SCRAM_ITERATIONS:
                        raise PgClientError("SCRAM iteration count out of bounds")
                    try:
                        salt = base64.b64decode(salt_b64, validate=True)
                    except ValueError as exc:
                        raise PgClientError("invalid SCRAM salt") from exc
                    salted_password = hashlib.pbkdf2_hmac(
                        "sha256", self.password.encode("utf-8"), salt, iterations
                    )
                    client_key = hmac.new(salted_password, b"Client Key", hashlib.sha256).digest()
                    stored_key = hashlib.sha256(client_key).digest()
                    client_final_no_proof = f"c=biws,r={server_nonce}"
                    auth_message = (
                        f"{scram_state['client_first_bare']},"
                        f"{server_first},"
                        f"{client_final_no_proof}"
                    ).encode("utf-8")
                    client_signature = hmac.new(stored_key, auth_message, hashlib.sha256).digest()
                    proof = bytes(a ^ b for a, b in zip(client_key, client_signature))
                    server_key = hmac.new(salted_password, b"Server Key", hashlib.sha256).digest()
                    expected_server_sig = hmac.new(server_key, auth_message, hashlib.sha256).digest()
                    scram_state["expected_server_sig"] = expected_server_sig
                    client_final = (
                        f"{client_final_no_proof},p={base64.b64encode(proof).decode('ascii')}"
                    ).encode("utf-8")
                    self._send_msg(b"p", client_final)
                elif code == _AUTH_SASL_FINAL:
                    if scram_state is None or "expected_server_sig" not in scram_state:
                        raise PgClientError("unexpected SCRAM final message")
                    server_final = payload[4:].decode("utf-8")
                    fields = _parse_scram_kv(server_final)
                    if "v" not in fields:
                        raise PgClientError("SCRAM server final missing signature")
                    try:
                        server_sig = base64.b64decode(fields["v"], validate=True)
                    except ValueError as exc:
                        raise PgClientError("invalid SCRAM server signature") from exc
                    if not hmac.compare_digest(server_sig, scram_state["expected_server_sig"]):
                        raise PgClientError("SCRAM server signature verification failed")
                else:
                    raise PgClientError(f"unsupported PostgreSQL auth code: {code}")
            elif tag in {b"S", b"K", b"N"}:
                continue
            elif tag == b"Z":
                return
            elif tag == b"E":
                raise PgClientError(_decode_pg_error(payload, self._secrets))
            else:
                raise PgClientError("unexpected PostgreSQL startup message")

    def simple_query(self, sql: str) -> tuple[list[dict], list[tuple]]:
        """Execute one read-only SQL query and return (columns, rows)."""
        self._deadline = time.monotonic() + self.timeout
        self._send_msg(b"Q", sql.encode("utf-8") + b"\x00")
        columns: list[dict] = []
        rows: list[tuple] = []
        total_bytes = 0
        error_message: str | None = None
        while True:
            tag, payload = self._read_msg()
            if tag == b"T":
                if len(payload) < 2:
                    raise PgClientError("malformed RowDescription")
                count = struct.unpack("!H", payload[:2])[0]
                offset = 2
                columns = []
                for _ in range(count):
                    name, offset = _decode_cstr(payload, offset)
                    if offset + 18 > len(payload):
                        raise PgClientError("truncated RowDescription")
                    _table_oid, _attr_num, type_oid, _typlen, _typmod, _fmt = struct.unpack(
                        "!IhIhih", payload[offset:offset + 18]
                    )
                    offset += 18
                    doris_type = _OID_TO_DORIS.get(type_oid, "VARCHAR")
                    columns.append({
                        "name": name,
                        "type": doris_type,
                        "nullable": True,
                        "default": None,
                    })
            elif tag == b"D":
                if len(payload) < 2:
                    raise PgClientError("malformed DataRow")
                if len(rows) >= self.max_rows:
                    raise PgClientError(
                        f"external PostgreSQL table exceeds row limit ({self.max_rows})"
                    )
                count = struct.unpack("!H", payload[:2])[0]
                if count != len(columns):
                    raise PgClientError("DataRow width does not match RowDescription")
                offset = 2
                row_values = []
                for column in columns:
                    if offset + 4 > len(payload):
                        raise PgClientError("truncated DataRow")
                    length = struct.unpack("!i", payload[offset:offset + 4])[0]
                    offset += 4
                    if length < 0:
                        raw = None
                    else:
                        if offset + length > len(payload):
                            raise PgClientError("truncated DataRow value")
                        raw = payload[offset:offset + length]
                        offset += length
                        total_bytes += length
                        if total_bytes > self.max_bytes:
                            raise PgClientError(
                                f"external PostgreSQL table exceeds byte limit ({self.max_bytes})"
                            )
                    row_values.append(_coerce_value(raw, column["type"]))
                rows.append(tuple(row_values))
            elif tag in {b"C", b"I", b"N", b"S"}:
                continue
            elif tag == b"E":
                error_message = _decode_pg_error(payload, self._secrets)
            elif tag == b"Z":
                if error_message is not None:
                    raise PgClientError(error_message)
                return columns, rows
            else:
                raise PgClientError("unexpected PostgreSQL query message")

    def ping(self) -> None:
        self.simple_query("SELECT 1")

    def fetch_table(self, schema: str, table: str) -> tuple[list[dict], list[tuple]]:
        query = (
            f"SELECT * FROM {quote_pg_ident(schema)}.{quote_pg_ident(table)} "
            f"LIMIT {self.max_rows + 1}"
        )
        return self.simple_query(query)

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.settimeout(1.0)
                self._sock.sendall(b"X\x00\x00\x00\x04")
            except OSError:
                pass
            try:
                self._sock.close()
            finally:
                self._sock = None

    def __enter__(self) -> PgClient:
        self.connect()
        return self

    def __exit__(self, *exc) -> None:
        self.close()
