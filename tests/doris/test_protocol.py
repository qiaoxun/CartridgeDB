from __future__ import annotations

import struct
import tempfile
import unittest
from unittest import mock

from server.doris.core import (
    COMMAND_PACKET_TIMEOUT_SECONDS,
    IDLE_COMMAND_TIMEOUT_SECONDS,
    MAX_PROTOCOL_QUERY_BYTES,
    DorisHandler,
    DorisMiddleware,
)
from server.mysql import wire
from tests.mysql.helper import MyClient

from .helper import AuthError, DorisServer, QueryError


class _TrackingSocket:
    def __init__(self, data: bytes) -> None:
        self.data = data
        self.offset = 0
        self.recv_sizes = []

    def recv(self, size: int) -> bytes:
        self.recv_sizes.append(size)
        end = min(self.offset + size, len(self.data))
        chunk = self.data[self.offset:end]
        self.offset = end
        return chunk


class _GeneratedPacketSocket:
    def __init__(self, length: int) -> None:
        self.header = length.to_bytes(3, "little") + b"\x00"
        self.remaining = length

    def recv(self, size: int) -> bytes:
        if self.header:
            chunk, self.header = self.header[:size], self.header[size:]
            return chunk
        size = min(size, self.remaining)
        self.remaining -= size
        return bytes(size)


class _StalledSocket:
    def __init__(self, header: bytes) -> None:
        self.header = header

    def fileno(self) -> int:
        return 0

    def recv(self, _size: int) -> bytes:
        if self.header:
            header, self.header = self.header, b""
            return header
        raise AssertionError("discard read should wait for socket readiness")


class _PartialSocket:
    def __init__(self, data: bytes) -> None:
        self.data = data

    def fileno(self) -> int:
        return 0

    def recv(self, _size: int) -> bytes:
        if not self.data:
            raise AssertionError("read should time out before requesting more data")
        chunk, self.data = self.data[:1], self.data[1:]
        return chunk


class DorisProtocolTest(unittest.TestCase):
    def test_handshake_ping_and_query_without_database(self) -> None:
        with DorisServer() as server:
            client = server.connect()
            try:
                self.assertIn("DorisCompat-v1", client.server_version)
                self.assertEqual(client.server_plugin, "mysql_native_password")
                client.ping()
                result = client.query("SELECT 1 AS answer")
                self.assertEqual(result.columns, ["answer"])
                self.assertEqual(result.rows, [["1"]])
            finally:
                client.close()

    def test_oversized_command_packet_is_bounded_during_receive(self) -> None:
        body = bytes(100_000)
        frame = len(body).to_bytes(3, "little") + b"\x00" + body
        sock = _TrackingSocket(frame)
        packet_io = wire.PacketIO(sock)
        with self.assertRaises(ValueError):
            packet_io.read_packet(max_size=1024)
        self.assertEqual(sock.offset, len(frame))
        self.assertLessEqual(max(sock.recv_sizes), 64 * 1024)

        with DorisServer() as server:
            client = server.connect()
            try:
                sql_limit = 64
                sql_at_limit = "SELECT 1" + " " * (sql_limit - len("SELECT 1"))
                sql_over_limit = sql_at_limit + " "
                with mock.patch("server.doris.core.MAX_PROTOCOL_QUERY_BYTES", sql_limit):
                    self.assertEqual(client.query(sql_at_limit).rows, [["1"]])
                    with self.assertRaises(QueryError) as too_large:
                        client.query(sql_over_limit)
                    self.assertEqual(too_large.exception.code, wire.ER_DATA_TOO_LONG)
                with self.assertRaises(QueryError) as too_large:
                    client.query("SELECT " + "x" * (MAX_PROTOCOL_QUERY_BYTES + 1))
                self.assertEqual(too_large.exception.code, wire.ER_DATA_TOO_LONG)
                self.assertEqual(client.query("SELECT 1").rows, [["1"]])
            finally:
                client.close()

    def test_continuation_packet_limit_closes_command_loop(self) -> None:
        sock = _GeneratedPacketSocket(0xFFFFFF)
        packet_io = wire.PacketIO(sock)
        with self.assertRaises(wire.PacketTooLarge) as too_large:
            packet_io.read_packet(max_size=1024)
        self.assertTrue(too_large.exception.has_continuation)

        handler = DorisHandler(mock.Mock(), mock.Mock(), ("127.0.0.1", 0), 1)
        handler.io = mock.Mock()
        handler.io.read_packet.side_effect = too_large.exception
        handler._send_error = mock.Mock()
        handler._command_loop()
        handler.io.read_packet.assert_called_once_with(
            max_size=MAX_PROTOCOL_QUERY_BYTES + 1,
            timeout=COMMAND_PACKET_TIMEOUT_SECONDS,
            timeout_after_first_byte=True,
            idle_timeout=IDLE_COMMAND_TIMEOUT_SECONDS)
        handler._send_error.assert_called_once_with(
            wire.ER_DATA_TOO_LONG,
            "SQL 超过 DorisCompat v1 的 1 MiB 限制", "22001")

    def test_oversized_handshake_response_is_rejected(self) -> None:
        with DorisServer() as server:
            client = MyClient("127.0.0.1", server.port)
            write_packet = client.io.write_packet

            def oversized_handshake(payload: bytes) -> None:
                write_packet(payload + bytes(64 * 1024 + 1))

            client.io.write_packet = oversized_handshake
            try:
                with self.assertRaises(AuthError):
                    client.handshake()
            finally:
                client.close()

        with DorisServer() as server:
            client = MyClient("127.0.0.1", server.port)
            write_packet = client.io.write_packet

            def malformed_handshake(payload: bytes) -> None:
                offset = 32 + len(client.user.encode()) + 1
                write_packet(payload[:offset] + b"\xfc\x01")

            client.io.write_packet = malformed_handshake
            try:
                with self.assertRaises(AuthError):
                    client.handshake()
            finally:
                client.close()

        with DorisServer() as server:
            client = MyClient("127.0.0.1", server.port)
            write_packet = client.io.write_packet

            def truncated_secure_auth(payload: bytes) -> None:
                offset = 32 + len(client.user.encode()) + 1
                capabilities = int.from_bytes(payload[:4], "little")
                capabilities &= ~wire.CLIENT_PLUGIN_AUTH_LENENC_CLIENT_DATA
                write_packet(capabilities.to_bytes(4, "little") + payload[4:offset])

            client.io.write_packet = truncated_secure_auth
            try:
                with self.assertRaises(AuthError):
                    client.handshake()
            finally:
                client.close()

        with DorisServer() as server:
            client = MyClient("127.0.0.1", server.port)
            write_packet = client.io.write_packet

            def missing_database(payload: bytes) -> None:
                offset = 32 + len(client.user.encode()) + 1 + 1
                write_packet(payload[:offset])

            client.io.write_packet = missing_database
            try:
                with self.assertRaises(AuthError):
                    client.handshake()
            finally:
                client.close()

        with DorisServer() as server:
            client = MyClient("127.0.0.1", server.port)
            write_packet = client.io.write_packet

            def missing_plugin(payload: bytes) -> None:
                offset = 32 + len(client.user.encode()) + 1 + 1 + 1
                write_packet(payload[:offset])

            client.io.write_packet = missing_plugin
            try:
                with self.assertRaises(AuthError):
                    client.handshake()
            finally:
                client.close()

        with DorisServer() as server:
            client = MyClient("127.0.0.1", server.port)
            write_packet = client.io.write_packet

            def malformed_attributes(payload: bytes) -> None:
                capabilities = int.from_bytes(payload[:4], "little")
                capabilities |= wire.CLIENT_CONNECT_ATTRS
                write_packet(capabilities.to_bytes(4, "little") + payload[4:]
                             + b"\xfc\x01")

            client.io.write_packet = malformed_attributes
            try:
                with self.assertRaises(AuthError):
                    client.handshake()
            finally:
                client.close()

    def test_oversized_packet_drain_has_a_deadline(self) -> None:
        sock = _StalledSocket((512).to_bytes(3, "little") + b"\x00")
        with mock.patch("select.select", return_value=([], [], [])), \
                self.assertRaises(TimeoutError):
            wire.PacketIO(sock).read_packet(max_size=64)

        idle = _StalledSocket(b"")
        with mock.patch("select.select", return_value=([], [], [])), \
                self.assertRaises(TimeoutError):
            wire.PacketIO(idle).read_packet(
                timeout=1.0, timeout_after_first_byte=True, idle_timeout=0.01)

        partial = _PartialSocket((10).to_bytes(3, "little") + b"\x00x")
        ready = ([partial], [], [])
        with mock.patch("select.select", side_effect=[ready] * 4 + [([], [], [])]), \
                self.assertRaises(TimeoutError):
            wire.PacketIO(partial).read_packet(
                timeout=1.0, timeout_after_first_byte=True)

    def test_text_row_serializes_blob_payload_without_repr_expansion(self) -> None:
        blob = bytes(5 * 1024 * 1024)
        row = wire.build_text_row([blob])
        prefix = wire.lenenc_int(len(blob))
        self.assertEqual(row[:len(prefix)], prefix)
        self.assertEqual(len(row), len(prefix) + len(blob))
        self.assertEqual(memoryview(row)[len(prefix):], blob)

        with DorisServer() as server:
            client = server.connect()
            try:
                client.io.reset()
                client.io.write_packet(b"\x03SELECT X'FF' AS binary_value")
                count, _ = wire.read_lenenc_int(client.io.read_packet(), 0)
                self.assertEqual(count, 1)
                column = client.io.read_packet()
                offset = 0
                for _ in range(6):
                    _, offset = wire.read_lenenc_str(column, offset)
                self.assertEqual(column[offset], 0x0C)
                offset += 1
                charset = struct.unpack_from("<H", column, offset)[0]
                offset += 2 + 4
                type_code = column[offset]
                offset += 1
                flags = struct.unpack_from("<H", column, offset)[0]
                self.assertEqual(charset, wire.BINARY_CHARSET)
                self.assertEqual(type_code, wire.MYSQL_TYPE_BLOB)
                self.assertTrue(flags & wire.BINARY_FLAG)
                row_packet = client.io.read_packet()
                value_length, value_offset = wire.read_lenenc_int(row_packet, 0)
                self.assertEqual(row_packet[value_offset:value_offset + value_length], b"\xff")
                self.assertEqual(client.io.read_packet()[0], 0xFE)

                client.io.reset()
                client.io.write_packet(b"\x03SELECT X'FF' AS binary_value WHERE 0")
                count, _ = wire.read_lenenc_int(client.io.read_packet(), 0)
                self.assertEqual(count, 1)
                empty_column = client.io.read_packet()
                offset = 0
                for _ in range(6):
                    _, offset = wire.read_lenenc_str(empty_column, offset)
                self.assertEqual(empty_column[offset], 0x0C)
                offset += 1
                empty_charset = struct.unpack_from("<H", empty_column, offset)[0]
                offset += 2 + 4
                empty_type = empty_column[offset]
                offset += 1
                empty_flags = struct.unpack_from("<H", empty_column, offset)[0]
                self.assertEqual(empty_charset, wire.BINARY_CHARSET)
                self.assertEqual(empty_type, wire.MYSQL_TYPE_BLOB)
                self.assertTrue(empty_flags & wire.BINARY_FLAG)
                self.assertEqual(client.io.read_packet()[0], 0xFE)
                empty_function = client.query("SELECT zeroblob(1) AS payload WHERE 0")
                self.assertEqual(empty_function.rows, [])
                self.assertEqual(empty_function.column_types, [wire.MYSQL_TYPE_BLOB])
                empty_cast = client.query("SELECT CAST('x' AS BLOB) WHERE 0")
                self.assertEqual(empty_cast.rows, [])
                self.assertEqual(empty_cast.column_types, [wire.MYSQL_TYPE_BLOB])
            finally:
                client.close()

    def test_result_terminators_support_both_eof_modes(self) -> None:
        with DorisServer() as server:
            for deprecate_eof in (True, False):
                with self.subTest(deprecate_eof=deprecate_eof):
                    client = server.connect(deprecate_eof=deprecate_eof)
                    try:
                        result = client.query("SELECT 1 AS value")
                        self.assertEqual(result.rows, [["1"]])
                    finally:
                        client.close()

    def test_transaction_capability_and_status_flags_in_both_eof_modes(self) -> None:
        with DorisServer() as server:
            for index, deprecate_eof in enumerate((True, False)):
                with self.subTest(deprecate_eof=deprecate_eof):
                    client = server.connect(deprecate_eof=deprecate_eof)
                    try:
                        self.assertTrue(client.capabilities & wire.CLIENT_TRANSACTIONS)
                        client.query(f"CREATE DATABASE status_{index}")
                        client.init_db(f"status_{index}")
                        client.query("CREATE TABLE events (id INT) DUPLICATE KEY(id)")
                        status = client.query("SET AUTOCOMMIT = 0").status
                        self.assertEqual(status & wire.SERVER_STATUS_AUTOCOMMIT, 0)
                        self.assertEqual(status & wire.SERVER_STATUS_IN_TRANS, 0)
                        status = client.query("SELECT id FROM events").status
                        self.assertEqual(status & wire.SERVER_STATUS_AUTOCOMMIT, 0)
                        self.assertTrue(status & wire.SERVER_STATUS_IN_TRANS)
                        status = client.query("INSERT INTO events VALUES (1)").status
                        self.assertEqual(status & wire.SERVER_STATUS_AUTOCOMMIT, 0)
                        self.assertTrue(status & wire.SERVER_STATUS_IN_TRANS)
                        status = client.query("SELECT id FROM events").status
                        self.assertEqual(status & wire.SERVER_STATUS_AUTOCOMMIT, 0)
                        self.assertTrue(status & wire.SERVER_STATUS_IN_TRANS)
                        status = client.query("COMMIT").status
                        self.assertEqual(status & wire.SERVER_STATUS_AUTOCOMMIT, 0)
                        self.assertEqual(status & wire.SERVER_STATUS_IN_TRANS, 0)
                        status = client.query("SET AUTOCOMMIT = 1").status
                        self.assertTrue(status & wire.SERVER_STATUS_AUTOCOMMIT)
                        self.assertEqual(status & wire.SERVER_STATUS_IN_TRANS, 0)
                    finally:
                        client.close()

    def test_reset_connection_rolls_back_and_restores_session_defaults(self) -> None:
        with DorisServer() as server:
            writer = server.connect()
            observer = server.connect()
            try:
                writer.query("CREATE DATABASE analytics")
                writer.init_db("analytics")
                observer.init_db("analytics")
                writer.query("CREATE TABLE events (id INT) DUPLICATE KEY(id)")
                writer.query("SET AUTOCOMMIT = 0")
                writer.query("INSERT INTO events VALUES (1)")

                reset = writer.reset_connection()

                self.assertTrue(reset.status & wire.SERVER_STATUS_AUTOCOMMIT)
                self.assertEqual(reset.status & wire.SERVER_STATUS_IN_TRANS, 0)
                self.assertEqual(observer.query("SELECT id FROM events").rows, [])
                with self.assertRaises(QueryError) as raised:
                    writer.query("SELECT id FROM events")
                self.assertEqual(raised.exception.code, 1046)
            finally:
                writer.close()
                observer.close()

    def test_disconnect_rolls_back_uncommitted_insert(self) -> None:
        with DorisServer() as server:
            writer = server.connect()
            writer.query("CREATE DATABASE analytics")
            writer.init_db("analytics")
            writer.query("CREATE TABLE events (id INT) DUPLICATE KEY(id)")
            writer.query("SET AUTOCOMMIT = 0")
            writer.query("INSERT INTO events VALUES (1)")
            writer.close()

            observer = server.connect(database="analytics")
            try:
                self.assertEqual(observer.query("SELECT id FROM events").rows, [])
            finally:
                observer.close()

    def test_database_table_insert_and_query_over_mysql_protocol(self) -> None:
        with DorisServer() as server:
            client = server.connect()
            try:
                client.query("CREATE DATABASE analytics")
                client.init_db("analytics")
                client.query(
                    "CREATE TABLE events (id BIGINT, label VARCHAR(20)) "
                    "DUPLICATE KEY(id) DISTRIBUTED BY HASH(id) BUCKETS 2")
                inserted = client.query(
                    "INSERT INTO events VALUES (3, 'gamma'), (3, 'alpha')")
                result = client.query("SELECT id, label FROM events ORDER BY label")
                self.assertEqual(inserted.affected, 2)
                self.assertEqual(result.rows, [["3", "alpha"], ["3", "gamma"]])
            finally:
                client.close()

    def test_unique_key_replaces_row_over_mysql_protocol(self) -> None:
        with DorisServer() as server:
            client = server.connect()
            try:
                client.query("CREATE DATABASE analytics")
                client.query("USE analytics")
                client.query(
                    "CREATE TABLE settings (id BIGINT NOT NULL, value VARCHAR(20)) "
                    "UNIQUE KEY(id)")
                client.query("INSERT INTO settings VALUES (1, 'old'), (1, 'new')")

                result = client.query("SELECT id, value FROM settings")

                self.assertEqual(result.rows, [["1", "new"]])
            finally:
                client.close()

    def test_unselected_database_and_unknown_database_errors(self) -> None:
        with DorisServer() as server:
            client = server.connect()
            try:
                with self.assertRaises(QueryError) as no_database:
                    client.query(
                        "CREATE TABLE events (id INT) DUPLICATE KEY(id)")
                self.assertEqual(no_database.exception.code, 1046)
                with self.assertRaises(QueryError) as missing:
                    client.init_db("missing")
                self.assertEqual(missing.exception.code, 1049)
            finally:
                client.close()

    def test_empty_select_result_keeps_declared_column_type(self) -> None:
        with DorisServer() as server:
            client = server.connect()
            try:
                client.query("CREATE DATABASE analytics")
                client.init_db("analytics")
                client.query(
                    "CREATE TABLE events (id BIGINT, label VARCHAR(20)) "
                    "DUPLICATE KEY(id)")
                result = client.query("SELECT id FROM events WHERE id = 1")
                self.assertEqual(result.rows, [])
                self.assertEqual(result.column_types, [wire.MYSQL_TYPE_LONGLONG])
            finally:
                client.close()

    def test_empty_wildcard_projection_keeps_types_when_mixed_with_expression(self) -> None:
        with DorisServer() as server:
            client = server.connect()
            try:
                client.query("CREATE DATABASE analytics")
                client.init_db("analytics")
                client.query(
                    "CREATE TABLE events (id BIGINT, label VARCHAR(20)) "
                    "DUPLICATE KEY(id)")
                result = client.query("SELECT *, 1 AS literal FROM events WHERE 0")
                self.assertEqual(result.rows, [])
                self.assertEqual(result.column_types, [
                    wire.MYSQL_TYPE_LONGLONG,
                    wire.MYSQL_TYPE_VAR_STRING,
                    wire.MYSQL_TYPE_LONG,
                ])
            finally:
                client.close()

    def test_configured_authentication_and_rejected_credentials(self) -> None:
        with DorisServer(auth="root:secret") as server:
            client = server.connect(user="root", password="secret")
            client.close()
            with self.assertRaises(AuthError):
                server.connect(user="root", password="wrong")

    def test_protocol_result_row_and_byte_limits_return_errors(self) -> None:
        with DorisServer() as server:
            client = server.connect()
            try:
                client.query("CREATE DATABASE analytics")
                client.init_db("analytics")
                client.query("CREATE TABLE events (id INT) DUPLICATE KEY(id)")
                client.query("INSERT INTO events VALUES (1), (2), (3)")
                with mock.patch("server.doris.core.MAX_PROTOCOL_ROWS", 2), \
                        self.assertRaises(QueryError) as too_many:
                    client.query("SELECT id FROM events")
                self.assertEqual(too_many.exception.code, 1406)
                client.query("CREATE DATABASE extra")
                with mock.patch("server.doris.core.MAX_PROTOCOL_ROWS", 2), \
                        self.assertRaises(QueryError) as show_too_many:
                    client.query("SHOW DATABASES")
                self.assertEqual(show_too_many.exception.code, 1406)
                with mock.patch("server.doris.core.MAX_RESPONSE_BYTES", 4), \
                        self.assertRaises(QueryError) as too_large:
                    client.query("SELECT 'oversized response'")
                self.assertEqual(too_large.exception.code, 1406)
                with mock.patch("server.doris.core.MAX_RESPONSE_BYTES", 4), \
                        self.assertRaises(QueryError) as column_metadata_too_large:
                    client.query("SELECT 1 AS response_alias WHERE 0")
                self.assertEqual(column_metadata_too_large.exception.code, 1406)
                client.ping()
            finally:
                client.close()

    def test_non_loopback_bind_requires_configured_authentication(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sqliteany_doris_bind_") as tmp:
            with self.assertRaisesRegex(ValueError, "auth"):
                DorisMiddleware({"data_dir": tmp, "bind": "0.0.0.0"})
            with self.assertRaisesRegex(ValueError, "非空密码"):
                DorisMiddleware({
                    "data_dir": tmp, "bind": "0.0.0.0", "auth": "root:"})
            middleware = DorisMiddleware({
                "data_dir": tmp, "bind": "0.0.0.0", "auth": "root:secret"})
            self.assertEqual(middleware.auth, ("root", "secret"))

    def test_insert_returning_is_rejected_before_mutation_and_connection_survives(self) -> None:
        with DorisServer() as server:
            client = server.connect()
            try:
                client.query("CREATE DATABASE analytics")
                client.init_db("analytics")
                client.query("CREATE TABLE events (id INT) DUPLICATE KEY(id)")
                with self.assertRaises(QueryError) as raised:
                    client.query("INSERT INTO events VALUES (1) RETURNING id")
                self.assertEqual(raised.exception.code, 1235)
                self.assertEqual(client.query("SELECT id FROM events").rows, [])
                client.ping()
            finally:
                client.close()

    def test_prepared_statement_is_rejected_without_closing_connection(self) -> None:
        with DorisServer() as server:
            client = server.connect()
            try:
                with self.assertRaises(QueryError) as raised:
                    client.prepare("SELECT 1")
                self.assertEqual(raised.exception.code, 1235)
                client.ping()
            finally:
                client.close()


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
