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
    def test_set_charset_statements_over_mysql_protocol(self) -> None:
        with DorisServer() as server:
            client = server.connect()
            try:
                for statement in (
                        "SET NAMES 'utf8' COLLATE 'utf8_general_ci'",
                        "SET NAMES utf8 COLLATE utf8_general_ci",
                        "SET CHARACTER SET 'utf8' COLLATE utf8_general_ci"):
                    with self.subTest(statement=statement):
                        result = client.query(statement)
                        self.assertTrue(result.ok)
                        self.assertEqual(result.rows, [])
                for statement in (
                        "SET NAMES 'utf8' COLLATE 'utf8_general_ci' trailing",
                        "SET NAMES utf8 COLLATE utf8_general_ci = 'x'",
                        "SET NAMES utf8' OR 1=1 --"):
                    with self.subTest(statement=statement), self.assertRaises(QueryError):
                        client.query(statement)
            finally:
                client.close()

    def test_comment_prefixed_queries_and_prepared_parameters_over_protocol(self) -> None:
        with DorisServer() as server:
            client = server.connect()
            try:
                client.query("CREATE DATABASE analytics")
                client.init_db("analytics")
                client.query("-- schema\nCREATE TABLE events (id INT, label VARCHAR(20)) DUPLICATE KEY(id)")
                statement_id, count = client.prepare(
                    "/* ignored ? */ INSERT INTO events VALUES (?, ?) -- ignored ?")
                self.assertEqual(count, 2)
                client.execute(statement_id, [7, "kept"])
                self.assertEqual(client.query("# show\nSELECT id, label FROM events").rows,
                                 [["7", "kept"]])
            finally:
                client.close()

    def test_identical_add_column_is_a_noop_over_protocol_and_prepared_execution(self) -> None:
        with DorisServer() as server:
            client = server.connect()
            try:
                client.query("CREATE DATABASE analytics")
                client.init_db("analytics")
                client.query("CREATE TABLE events (id INT) DUPLICATE KEY(id)")
                statement = "ALTER TABLE events ADD COLUMN domain_id VARCHAR(255) NOT NULL DEFAULT ''"
                client.query(statement)
                self.assertTrue(client.query(statement).ok)
                with self.assertRaises(QueryError) as prepared:
                    client.prepare(statement)
                self.assertEqual(prepared.exception.code, 1235)
                statement_id, count = client.prepare("SELECT ?")
                self.assertEqual(count, 1)
                self.assertEqual(client.execute(statement_id, [7]).rows, [[7]])
                with self.assertRaises(QueryError) as raised:
                    client.query("ALTER TABLE events ADD COLUMN domain_id VARCHAR(128) NOT NULL DEFAULT ''")
                self.assertEqual(raised.exception.code, 1060)
                self.assertEqual(raised.exception.sqlstate, "42S21")
                self.assertIn("already exists", raised.exception.message)
                self.assertIn("domain_id", raised.exception.message)
            finally:
                client.close()

    def test_usl_duplicate_add_column_error_contains_already_exists_over_protocol(self) -> None:
        with DorisServer() as server:
            client = server.connect()
            try:
                client.query("CREATE DATABASE analytics")
                client.init_db("analytics")
                client.query(
                    "CREATE TABLE events (id INT, domain_id VARCHAR(255) NOT NULL) "
                    "DUPLICATE KEY(id)")
                before_desc = client.query("DESC events").rows
                with self.assertRaises(QueryError) as raised:
                    client.query(
                        "ALTER TABLE events ADD COLUMN domain_id VARCHAR(255) NOT NULL DEFAULT ''")
                self.assertEqual(raised.exception.code, 1060)
                self.assertEqual(raised.exception.sqlstate, "42S21")
                self.assertIn("already exists", raised.exception.message)
                self.assertIn("domain_id", raised.exception.message)
                self.assertEqual(client.query("DESC events").rows, before_desc)
            finally:
                client.close()

    def test_non_comment_dash_dash_and_version_comments_fail_over_protocol(self) -> None:
        with DorisServer() as server:
            client = server.connect()
            try:
                self.assertEqual(client.query("SELECT 1--2").rows, [["3"]])
                for statement in ("--not-a-comment\nSELECT 1", "/*!40101 SELECT 1 */"):
                    with self.subTest(statement=statement), self.assertRaises(QueryError) as raised:
                        client.query(statement)
                    self.assertEqual(raised.exception.code,
                                     1064 if statement.startswith("--") else 1235)
                for statement in ("--not-a-comment\nSELECT ?", "/*!40101 SELECT ? */"):
                    with self.subTest(statement=statement), self.assertRaises(QueryError) as raised:
                        client.prepare(statement)
                    self.assertEqual(raised.exception.code, 1235)
            finally:
                client.close()

    def test_dash_runs_and_cr_line_comments_work_over_protocol_and_prepare(self) -> None:
        with DorisServer() as server:
            client = server.connect()
            try:
                self.assertEqual(client.query("SELECT 1---2").rows, [["-1"]])
                self.assertEqual(client.query("SELECT 1----2").rows, [["3"]])
                self.assertEqual(client.query("-- comment\rSELECT 1").rows, [["1"]])
                self.assertEqual(client.query("# comment\r\nSELECT 1").rows, [["1"]])
                statement_id, count = client.prepare("-- ignored ?\rSELECT ?")
                self.assertEqual(count, 1)
                self.assertEqual(client.execute(statement_id, [8]).rows, [[8]])
                for statement, expected in (("SELECT 1---?", -1),
                                            ("SELECT 1----?", 3)):
                    with self.subTest(statement=statement):
                        statement_id, count = client.prepare(statement)
                        self.assertEqual(count, 1)
                        self.assertEqual(client.execute(statement_id, [2]).rows,
                                         [[expected]])
            finally:
                client.close()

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

    def test_bounded_show_and_information_schema_metadata_over_protocol(self) -> None:
        with DorisServer() as server:
            client = server.connect()
            try:
                client.query("CREATE DATABASE analytics")
                client.query("CREATE DATABASE archive")
                client.query("CREATE DATABASE analytical")
                client.init_db("analytics")
                client.query("CREATE TABLE events (id INT) DUPLICATE KEY(id)")
                client.query("CREATE TABLE event_1 (id INT) DUPLICATE KEY(id)")
                client.query("CREATE TABLE `event%` (id INT) DUPLICATE KEY(id)")

                # SHOW … LIKE 区分大小写（与 Doris 4.1.5 一致），用小写模式验证过滤。
                self.assertEqual(client.query("SHOW DATABASES LIKE 'anal%'").rows,
                                 [["analytical"], ["analytics"]])
                self.assertEqual(client.query("SHOW TABLES LIKE 'eve_t%'").rows,
                                 [["event%"], ["event_1"], ["events"]])
                self.assertEqual(client.query(r"SHOW TABLES LIKE 'event\\_%'").rows,
                                 [["event_1"]])
                self.assertEqual(client.query(r"SHOW TABLES LIKE 'event\\%'").rows,
                                 [["event%"]])

                full = client.query("SHOW FULL TABLES IN analytics")
                self.assertEqual(full.columns, ["Tables_in_analytics", "Table_type"])
                self.assertEqual(full.column_types, [
                    wire.MYSQL_TYPE_VAR_STRING, wire.MYSQL_TYPE_VAR_STRING])
                self.assertEqual(full.rows, [
                    ["event%", "BASE TABLE"], ["event_1", "BASE TABLE"],
                    ["events", "BASE TABLE"]])

                status = client.query("SHOW TABLE STATUS LIKE 'event%'")
                self.assertEqual(status.columns, [
                    "Name", "Engine", "Version", "Row_format", "Rows", "Avg_row_length",
                    "Data_length", "Max_data_length", "Index_length", "Data_free",
                    "Auto_increment", "Create_time", "Update_time", "Check_time",
                    "Collation", "Checksum", "Create_options", "Comment"])
                self.assertEqual(status.column_types, [
                    wire.MYSQL_TYPE_VAR_STRING, wire.MYSQL_TYPE_VAR_STRING,
                    wire.MYSQL_TYPE_LONG, wire.MYSQL_TYPE_VAR_STRING,
                    wire.MYSQL_TYPE_LONGLONG, wire.MYSQL_TYPE_LONGLONG,
                    wire.MYSQL_TYPE_LONGLONG, wire.MYSQL_TYPE_LONGLONG,
                    wire.MYSQL_TYPE_LONGLONG, wire.MYSQL_TYPE_LONGLONG,
                    wire.MYSQL_TYPE_LONGLONG, wire.MYSQL_TYPE_DATETIME,
                    wire.MYSQL_TYPE_DATETIME, wire.MYSQL_TYPE_DATETIME,
                    wire.MYSQL_TYPE_VAR_STRING, wire.MYSQL_TYPE_LONGLONG,
                    wire.MYSQL_TYPE_VAR_STRING, wire.MYSQL_TYPE_VAR_STRING])
                self.assertEqual([row[:4] for row in status.rows], [
                    ["event%", "OLAP", "10", "Dynamic"],
                    ["event_1", "OLAP", "10", "Dynamic"],
                    ["events", "OLAP", "10", "Dynamic"]])

                views = client.query(
                    "SELECT TABLE_SCHEMA, TABLE_NAME, VIEW_DEFINITION "
                    "FROM information_schema.views")
                self.assertEqual(views.columns, [
                    "TABLE_SCHEMA", "TABLE_NAME", "VIEW_DEFINITION"])
                self.assertEqual(views.column_types, [
                    wire.MYSQL_TYPE_VAR_STRING] * 3)
                self.assertEqual(views.rows, [])
                system_tables = client.query(
                    "SHOW FULL TABLES FROM information_schema")
                self.assertTrue(system_tables.rows)
                self.assertTrue(all(row[1] == "SYSTEM VIEW"
                                    for row in system_tables.rows))
                # 实测 Doris 4.1.5：系统视图行名输出为小写。
                self.assertIn(["views", "SYSTEM VIEW"], system_tables.rows)
                self.assertIn(["routines", "SYSTEM VIEW"], system_tables.rows)
                self.assertFalse(any("_doris_" in row[0]
                                     for row in system_tables.rows))
                routines = client.query(
                    "SELECT ROUTINE_NAME, ROUTINE_TYPE FROM "
                    "information_schema.routines ORDER BY ROUTINE_NAME")
                self.assertEqual(routines.columns, ["ROUTINE_NAME", "ROUTINE_TYPE"])
                self.assertEqual(routines.column_types, [
                    wire.MYSQL_TYPE_VAR_STRING, wire.MYSQL_TYPE_VAR_STRING])
                self.assertEqual(routines.rows[0], ["ARRAY_CONTAINS", "FUNCTION"])
                self.assertIn(["VERSION", "FUNCTION"], routines.rows)
                self.assertNotIn(["NOT_A_FUNCTION", "FUNCTION"], routines.rows)

                with mock.patch("server.doris.core.MAX_PROTOCOL_ROWS", 1), \
                        self.assertRaises(QueryError) as bounded:
                    client.query("SHOW TABLE STATUS")
                self.assertEqual(bounded.exception.code, 1406)
                for statement in (
                        "SHOW DATABASES LIKE 1",
                        "SHOW FULL TABLES WHERE 1=1",
                        "SHOW TABLE STATUS LIKE 4"):
                    with self.subTest(statement=statement), \
                            self.assertRaises(QueryError):
                        client.query(statement)
                client.ping()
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

    def test_autocommit_off_ddl_clears_in_trans_flag_and_persists_across_rollback_and_disconnect(self) -> None:
        with DorisServer() as server:
            writer = server.connect()
            observer = server.connect()
            try:
                writer.query("CREATE DATABASE analytics")
                writer.init_db("analytics")
                observer.init_db("analytics")
                writer.query("CREATE TABLE source (id INT) DUPLICATE KEY(id)")
                writer.query("INSERT INTO source VALUES (10)")

                status = writer.query("SET AUTOCOMMIT = 0").status
                self.assertEqual(status & wire.SERVER_STATUS_AUTOCOMMIT, 0)
                self.assertEqual(status & wire.SERVER_STATUS_IN_TRANS, 0)

                status = writer.query("SELECT id FROM source").status
                self.assertEqual(status & wire.SERVER_STATUS_AUTOCOMMIT, 0)
                self.assertTrue(status & wire.SERVER_STATUS_IN_TRANS)

                status = writer.query(
                    "CREATE TABLE model__dbt_tmp AS SELECT id FROM source").status
                self.assertEqual(status & wire.SERVER_STATUS_AUTOCOMMIT, 0)
                self.assertEqual(status & wire.SERVER_STATUS_IN_TRANS, 0)
                self.assertEqual(observer.query("SELECT id FROM model__dbt_tmp").rows, [["10"]])

                status = writer.query("DROP TABLE IF EXISTS model").status
                self.assertEqual(status & wire.SERVER_STATUS_AUTOCOMMIT, 0)
                self.assertEqual(status & wire.SERVER_STATUS_IN_TRANS, 0)

                status = writer.query("ALTER TABLE model__dbt_tmp RENAME TO model").status
                self.assertEqual(status & wire.SERVER_STATUS_AUTOCOMMIT, 0)
                self.assertEqual(status & wire.SERVER_STATUS_IN_TRANS, 0)
                self.assertEqual(observer.query("SELECT id FROM model").rows, [["10"]])

                status = writer.query("ROLLBACK").status
                self.assertEqual(status & wire.SERVER_STATUS_AUTOCOMMIT, 0)
                self.assertEqual(status & wire.SERVER_STATUS_IN_TRANS, 0)
                writer.close()

                self.assertEqual(observer.query("SELECT id FROM model").rows, [["10"]])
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

    def test_auto_increment_and_last_insert_id_over_text_and_prepared_protocols(self) -> None:
        with DorisServer() as server:
            client = server.connect()
            try:
                client.query("CREATE DATABASE analytics")
                client.init_db("analytics")
                client.query(
                    "CREATE TABLE generated (id BIGINT NOT NULL AUTO_INCREMENT, value INT) "
                    "DUPLICATE KEY(id)")
                inserted = client.query(
                    "INSERT INTO generated (value) VALUES (10)")
                self.assertEqual(inserted.insert_id, 1)
                self.assertEqual(client.query("SELECT LAST_INSERT_ID()").rows, [["1"]])

                statement_id, count = client.prepare(
                    "INSERT INTO generated (value) VALUES (?)")
                self.assertEqual(count, 1)
                prepared = client.execute(statement_id, [20])
                self.assertEqual(prepared.insert_id, 2)
                self.assertEqual(client.query("SELECT LAST_INSERT_ID()").rows, [["2"]])
                zero_id, zero_count = client.prepare(
                    "INSERT INTO generated (id, value) VALUES (?, ?)")
                self.assertEqual(zero_count, 2)
                zero_insert = client.execute(zero_id, [0, 30])
                self.assertEqual(zero_insert.insert_id, 3)
                self.assertEqual(client.query("SELECT LAST_INSERT_ID()").rows, [["3"]])
                self.assertEqual(client.query(
                    "SELECT id, value FROM generated ORDER BY id").rows,
                    [["1", "10"], ["2", "20"], ["3", "30"]])
                client.reset_connection()
                self.assertEqual(client.query("SELECT LAST_INSERT_ID()").rows, [["0"]])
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

    def test_prepared_unique_key_cte_compound_insert_select_preserves_parameter_order(self) -> None:
        with DorisServer() as server:
            client = server.connect()
            try:
                client.query("CREATE DATABASE analytics")
                client.query("USE analytics")
                client.query(
                    "CREATE TABLE target (id INT NOT NULL, domain_id VARCHAR(20) NOT NULL) "
                    "UNIQUE KEY(id)")
                client.query("CREATE TABLE source (id INT) DUPLICATE KEY(id)")
                client.query("CREATE TABLE other (id INT) DUPLICATE KEY(id)")
                client.query("INSERT INTO target VALUES (2, 'stale')")
                client.query("INSERT INTO source VALUES (4), (5)")
                client.query("INSERT INTO other VALUES (2)")

                statement_id, count = client.prepare(
                    "INSERT INTO target (id) WITH picked AS ("
                    "SELECT id FROM source WHERE id > ?) "
                    "SELECT id FROM picked UNION ALL SELECT id FROM other ORDER BY id LIMIT ?")
                self.assertEqual(count, 2)
                self.assertEqual(client.execute(statement_id, [3, 2]).affected, 2)
                self.assertEqual(
                    client.query("SELECT id, domain_id FROM target ORDER BY id").rows,
                    [["2", ""], ["4", ""]])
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

    def test_wider_types_have_prepared_result_metadata(self) -> None:
        with DorisServer() as server:
            client = server.connect()
            try:
                client.query("CREATE DATABASE analytics")
                client.init_db("analytics")
                client.query(
                    "CREATE TABLE emulated (id INT, wide LARGEINT, "
                    "amount DECIMAL256(76,8), payload JSONB, clock TIMEV2(6)) "
                    "DUPLICATE KEY(id)")
                large = "170141183460469231731687303715884105727"
                amount = "12345678901234567890123456789012345678901234567890.12345678"
                client.query(
                    f"INSERT INTO emulated VALUES (1, {large}, {amount}, "
                    "'{\"n\":1}', '12:34:56.123456')")
                statement_id, _ = client.prepare(
                    "SELECT wide, amount, payload, clock FROM emulated WHERE id = ?")
                self.assertEqual(client.prepared_result_metadata, [
                    ("wide", wire.MYSQL_TYPE_VAR_STRING),
                    ("amount", wire.MYSQL_TYPE_NEWDECIMAL),
                    ("payload", wire.MYSQL_TYPE_VAR_STRING),
                    ("clock", wire.MYSQL_TYPE_VAR_STRING)])
                result = client.execute(statement_id, [1])
                self.assertEqual(result.rows, [[large, amount, '{"n":1}', "12:34:56.123456"]])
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

    def test_text_and_prepared_delete_protocol_lifecycle(self) -> None:
        with DorisServer() as server:
            client = server.connect()
            try:
                client.query("CREATE DATABASE analytics")
                client.init_db("analytics")
                client.query(
                    "CREATE TABLE `order items` (id INT, label VARCHAR(32)) "
                    "DUPLICATE KEY(id)")
                client.query(
                    "INSERT INTO `order items` VALUES "
                    "(1, 'first'), (1, 'second'), (2, ''' OR 1=1 --')")

                text_delete = client.query(
                    "DELETE FROM analytics.`order items` AS item WHERE item.id = 1")
                self.assertEqual(text_delete.affected, 2)

                statement_id, count = client.prepare(
                    "DELETE FROM `order items` item WHERE item.label = ?")
                self.assertEqual(count, 1)
                injection = client.execute(statement_id, ["' OR 1=1 --"])
                self.assertEqual(injection.affected, 1)
                no_match = client.execute(statement_id, ["missing"])
                self.assertEqual(no_match.affected, 0)
                self.assertEqual(client.query(
                    "SELECT id, label FROM `order items`").rows, [])
                self.assertEqual(client.query("SELECT 1").rows, [["1"]])
            finally:
                client.close()

    def test_delete_unsupported_protocol_forms_are_rejected_without_mutation(self) -> None:
        with DorisServer() as server:
            client = server.connect()
            try:
                client.query("CREATE DATABASE analytics")
                client.init_db("analytics")
                client.query("CREATE TABLE events (id INT) DUPLICATE KEY(id)")
                client.query("CREATE TABLE source (id INT) DUPLICATE KEY(id)")
                client.query("INSERT INTO events VALUES (1)")
                client.query("INSERT INTO source VALUES (1)")
                statements = (
                    "DELETE FROM information_schema.tables WHERE TABLE_NAME = 'events'",
                    "DELETE events FROM events JOIN events other ON events.id = other.id",
                    "DELETE FROM events PARTITION (p0) WHERE id = 1",
                    "DELETE FROM events WHERE id IN (SELECT id FROM source)",
                    "DELETE FROM events WHERE id = 1 RETURNING id",
                )
                for statement in statements:
                    with self.subTest(statement=statement):
                        with self.assertRaises(QueryError) as raised:
                            client.query(statement)
                        expected = 1044 if "information_schema" in statement else 1235
                        self.assertEqual(raised.exception.code, expected)
                        self.assertEqual(client.query("SELECT id FROM events").rows,
                                         [["1"]])
                with self.assertRaises(QueryError) as unsupported_subquery:
                    client.prepare(
                        "DELETE FROM events WHERE id IN (SELECT id FROM source)")
                self.assertEqual(unsupported_subquery.exception.code, 1235)
                self.assertEqual(client.query("SELECT id FROM events").rows,
                                 [["1"]])
                with self.assertRaises(QueryError) as unsupported_prepare:
                    client.prepare("DELETE FROM events WHERE id = ? RETURNING id")
                self.assertEqual(unsupported_prepare.exception.code, 1235)
                self.assertEqual(client.query("SELECT id FROM events").rows,
                                 [["1"]])
            finally:
                client.close()

    def test_datetime_functions_over_text_and_prepared_protocols(self) -> None:
        with DorisServer(timezone_offset="-05:30") as server:
            client = server.connect()
            try:
                text = client.query(
                    "SELECT FROM_UNIXTIME(0), "
                    "DATE_TRUNC('2024-05-19 12:34:56', WEEK), "
                    "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP()")
                self.assertEqual(text.rows[0][:2], [
                    "1969-12-31 18:30:00", "2024-05-13 00:00:00"])
                self.assertEqual(text.rows[0][2], text.rows[0][3])

                statement_id, count = client.prepare(
                    "SELECT FROM_UNIXTIME(?), "
                    "TIMESTAMPDIFF(SECOND, ?, ?), NOW(), CURRENT_TIMESTAMP()")
                self.assertEqual(count, 3)
                self.assertEqual([kind for _name, kind in client.prepared_result_metadata], [
                    wire.MYSQL_TYPE_DATETIME, wire.MYSQL_TYPE_LONGLONG,
                    wire.MYSQL_TYPE_DATETIME, wire.MYSQL_TYPE_DATETIME,
                ])
                prepared = client.execute(statement_id, [
                    0, "1970-01-01 00:00:00", "1970-01-01 00:00:02"])
                self.assertEqual(prepared.rows[0][:2], ["1969-12-31 18:30:00", 2])
                self.assertEqual(prepared.rows[0][2], prepared.rows[0][3])
                format_id, format_count = client.prepare(
                    "SELECT FROM_UNIXTIME(?, ?)")
                self.assertEqual(format_count, 2)
                formatted = client.execute(
                    format_id, [0, "%Y-%m-%d %H:%i:%s"])
                self.assertEqual(formatted.rows, [["1969-12-31 18:30:00"]])

                client.query("CREATE DATABASE dt_cast_db")
                client.init_db("dt_cast_db")
                client.query(
                    "CREATE TABLE equipment AS "
                    "SELECT CAST('2026-06-17T09:11:15.242+00:00' AS DATETIME) AS created_time, "
                    "CAST('2026-06-17T09:11:15.242+00:00' AS DATE) AS created_date")
                load_id, _ = client.prepare(
                    "SELECT created_time, created_date FROM equipment")
                loaded = client.execute(load_id, [])
                # 实测（r3 cd_frac_dt）：AS DATETIME 舍入到秒。
                self.assertEqual(loaded.rows, [[
                    "2026-06-17 03:41:15", "2026-06-17"]])
            finally:
                client.close()

    def test_prepared_string_functions_report_doris_result_types(self) -> None:
        with DorisServer() as server:
            client = server.connect()
            try:
                statement_id, count = client.prepare(
                    "SELECT LEFT(CAST(? AS VARCHAR), 2), "
                    "RIGHT(CAST(? AS VARCHAR), 2), "
                    "MURMUR_HASH3_64(CAST(? AS VARCHAR))")
                self.assertEqual(count, 3)
                self.assertEqual(client.prepared_result_metadata, [
                    ("LEFT(CAST(? AS VARCHAR), 2)", wire.MYSQL_TYPE_VAR_STRING),
                    ("RIGHT(CAST(? AS VARCHAR), 2)", wire.MYSQL_TYPE_VAR_STRING),
                    ("MURMUR_HASH3_64(CAST(? AS VARCHAR))", wire.MYSQL_TYPE_LONGLONG),
                ])
                result = client.execute(statement_id, ["é🙂", "Aé🙂Z", "hello"])
                self.assertEqual(result.rows, [["é🙂", "🙂Z", -3215607508166160593]])
                self.assertEqual(
                    client.execute(statement_id, [None, None, None]).rows,
                    [[None, None, None]])

                client.query("CREATE DATABASE analytics")
                client.init_db("analytics")
                client.query(
                    "CREATE TABLE hash_inputs (value VARCHAR(20)) "
                    "DUPLICATE KEY(value)")
                client.query("INSERT INTO hash_inputs VALUES ('hello')")
                generated_id, generated_count = client.prepare(
                    "SELECT MURMUR_HASH3_64(CAST(value AS VARCHAR)) "
                    "FROM hash_inputs")
                self.assertEqual(generated_count, 0)
                self.assertEqual(client.prepared_result_metadata[0][1],
                                 wire.MYSQL_TYPE_LONGLONG)
                self.assertEqual(client.execute(generated_id, []).rows,
                                 [[-3215607508166160593]])

                binary_id, binary_count = client.prepare(
                    "SELECT LEFT(CAST(? AS BLOB), 2), "
                    "RIGHT(CAST(? AS BLOB), 2)")
                self.assertEqual(binary_count, 2)
                self.assertEqual(client.prepared_result_metadata, [
                    ("LEFT(CAST(? AS BLOB), 2)", wire.MYSQL_TYPE_BLOB),
                    ("RIGHT(CAST(? AS BLOB), 2)", wire.MYSQL_TYPE_BLOB),
                ])
                binary_result = client.execute(binary_id, ["é🙂", "é🙂"])
                self.assertEqual(binary_result.rows, [["é", b"\x99\x82"]])
            finally:
                client.close()

    def test_prepared_cte_result_metadata_preserves_source_column_types(self) -> None:
        with DorisServer() as server:
            client = server.connect()
            try:
                client.query("CREATE DATABASE analytics")
                client.init_db("analytics")
                client.query(
                    "CREATE TABLE source (label VARCHAR(20), id BIGINT) "
                    "DUPLICATE KEY(id)")
                client.query("INSERT INTO source VALUES ('x', 2)")

                statements = (
                    ("WITH c AS (SELECT id AS renamed FROM source) "
                     "SELECT renamed FROM c WHERE 0"),
                    ("WITH c (renamed) AS (SELECT id FROM source) "
                     "SELECT renamed FROM c WHERE 0"),
                    ("WITH c (renamed) AS (SELECT id FROM source) "
                     "SELECT * FROM c WHERE 0"),
                )
                for statement in statements:
                    with self.subTest(statement=statement):
                        statement_id, count = client.prepare(statement)
                        self.assertEqual(count, 0)
                        self.assertEqual(client.prepared_result_metadata, [
                            ("renamed", wire.MYSQL_TYPE_LONGLONG)])
                        self.assertEqual(client.execute(statement_id, []).rows, [])
                computed_id, computed_count = client.prepare(
                    "WITH computed AS (SELECT id + 1 AS id FROM source) "
                    "SELECT id FROM computed WHERE id = ?")
                self.assertEqual(computed_count, 1)
                self.assertEqual(client.prepared_result_metadata,
                                 [("id", wire.MYSQL_TYPE_VAR_STRING)])
                self.assertEqual(client.execute(computed_id, [3]).rows, [["3"]])

            finally:
                client.close()

    def test_prepared_set_operations_preserve_metadata_ordering_and_parameters(self) -> None:
        with DorisServer() as server:
            client = server.connect()
            try:
                client.query("CREATE DATABASE analytics")
                client.init_db("analytics")
                client.query(
                    "CREATE TABLE source (id BIGINT, label VARCHAR(20)) "
                    "DUPLICATE KEY(id)")
                client.query(
                    "CREATE TABLE other (id BIGINT, label VARCHAR(20)) "
                    "DUPLICATE KEY(id)")
                client.query(
                    "INSERT INTO source VALUES (1, 'a'), (1, 'a'), (2, 'b'), (3, 'c')")
                client.query(
                    "INSERT INTO other VALUES (1, 'a'), (2, 'x'), (4, 'd')")

                statement_id, count = client.prepare(
                    "SELECT id AS chosen, label FROM analytics.source WHERE id >= ? "
                    "UNION ALL SELECT id AS ignored, label FROM analytics.other "
                    "WHERE id <= ? ORDER BY chosen DESC LIMIT ?")

                self.assertEqual(count, 3)
                self.assertEqual(client.prepared_result_metadata, [
                    ("chosen", wire.MYSQL_TYPE_LONGLONG),
                    ("label", wire.MYSQL_TYPE_VAR_STRING)])
                result = client.execute(statement_id, [2, 2, 3])
                self.assertEqual(result.columns, ["chosen", "label"])
                self.assertEqual(result.column_types, [
                    wire.MYSQL_TYPE_LONGLONG, wire.MYSQL_TYPE_VAR_STRING])
                self.assertEqual(result.rows, [[3, "c"], [2, "b"], [2, "x"]])

                cte_id, cte_count = client.prepare(
                    "WITH picked AS (SELECT id FROM analytics.source WHERE id >= ? "
                    "UNION SELECT id FROM analytics.other WHERE id <= ?) "
                    "SELECT id FROM picked WHERE id < ? ORDER BY id DESC LIMIT ?")
                self.assertEqual(cte_count, 4)
                self.assertEqual(client.prepared_result_metadata,
                                 [("id", wire.MYSQL_TYPE_LONGLONG)])
                self.assertEqual(client.execute(cte_id, [2, 2, 4, 2]).rows,
                                 [[3], [2]])

                intersect_id, intersect_count = client.prepare(
                    "SELECT id FROM analytics.source WHERE id >= ? "
                    "INTERSECT SELECT id FROM analytics.other WHERE id <= ? "
                    "ORDER BY id")
                self.assertEqual(intersect_count, 2)
                self.assertEqual(client.prepared_result_metadata,
                                 [("id", wire.MYSQL_TYPE_LONGLONG)])
                self.assertEqual(client.execute(intersect_id, [2, 2]).rows, [[2]])

                except_id, except_count = client.prepare(
                    "SELECT id FROM analytics.source WHERE id >= ? "
                    "EXCEPT SELECT id FROM analytics.other WHERE id <= ? "
                    "ORDER BY id")
                self.assertEqual(except_count, 2)
                self.assertEqual(client.prepared_result_metadata,
                                 [("id", wire.MYSQL_TYPE_LONGLONG)])
                self.assertEqual(client.execute(except_id, [2, 2]).rows, [[3]])
            finally:
                client.close()

    def test_prepared_set_operations_reject_invalid_forms(self) -> None:
        with DorisServer() as server:
            client = server.connect()
            try:
                client.query("CREATE DATABASE analytics")
                client.init_db("analytics")
                client.query("CREATE TABLE source (id INT) DUPLICATE KEY(id)")
                client.query("CREATE TABLE other (id INT) DUPLICATE KEY(id)")

                with self.assertRaises(QueryError) as mismatch:
                    client.prepare(
                        "SELECT id FROM source UNION SELECT id, id FROM other")
                self.assertEqual(mismatch.exception.code, 1064)
                with self.assertRaises(QueryError) as grouping_sets:
                    client.prepare(
                        "SELECT id FROM source GROUP BY GROUPING SETS ((id), ())")
                self.assertEqual(grouping_sets.exception.code, 1235)
                with self.assertRaises(QueryError) as unsupported_all:
                    client.prepare(
                        "SELECT id FROM source INTERSECT ALL SELECT id FROM other")
                self.assertEqual(unsupported_all.exception.code, 1235)
                self.assertEqual(client.query("SELECT 1").rows, [["1"]])
            finally:
                client.close()

    def test_prepared_cte_metadata_is_scoped_and_consistent(self) -> None:
        with DorisServer() as server:
            client = server.connect()
            try:
                client.query("CREATE DATABASE analytics")
                client.init_db("analytics")
                client.query(
                    "CREATE TABLE source (id BIGINT) DUPLICATE KEY(id)")
                client.query("INSERT INTO source VALUES (1), (2)")
                client.query(
                    "CREATE TABLE source_text (id VARCHAR(20)) DUPLICATE KEY(id)")
                client.query("INSERT INTO source_text VALUES ('x')")

                computed_id, _ = client.prepare(
                    "WITH computed AS (SELECT id + 1 AS id FROM source) "
                    "SELECT id FROM computed ORDER BY id")
                computed = client.execute(computed_id, [])
                self.assertEqual(client.prepared_result_metadata,
                                 [("id", wire.MYSQL_TYPE_VAR_STRING)])
                self.assertEqual(computed.column_types,
                                 [wire.MYSQL_TYPE_VAR_STRING])
                self.assertEqual(computed.rows, [["2"], ["3"]])

                dependent_id, _ = client.prepare(
                    "WITH first_cte AS (SELECT id FROM source), "
                    "unrelated AS (SELECT id FROM source_text), "
                    "second_cte AS (SELECT id FROM first_cte) "
                    "SELECT id FROM second_cte ORDER BY id")
                dependent = client.execute(dependent_id, [])
                self.assertEqual(client.prepared_result_metadata,
                                 [("id", wire.MYSQL_TYPE_LONGLONG)])
                self.assertEqual(dependent.column_types,
                                 [wire.MYSQL_TYPE_LONGLONG])
                self.assertEqual(dependent.rows, [[1], [2]])

                named_id, _ = client.prepare(
                    "WITH named (renamed) AS (SELECT id FROM source) "
                    "SELECT renamed FROM named WHERE 0")
                named = client.execute(named_id, [])
                self.assertEqual(client.prepared_result_metadata,
                                 [("renamed", wire.MYSQL_TYPE_LONGLONG)])
                self.assertEqual(named.column_types,
                                 [wire.MYSQL_TYPE_LONGLONG])
                self.assertEqual(named.rows, [])
            finally:
                client.close()

    def test_prepared_forward_cte_metadata_and_execution(self) -> None:
        with DorisServer() as server:
            client = server.connect()
            try:
                client.query("CREATE DATABASE analytics")
                client.init_db("analytics")
                client.query(
                    "CREATE TABLE source (id BIGINT) DUPLICATE KEY(id)")
                client.query("INSERT INTO source VALUES (1), (2), (3)")

                statement_id, count = client.prepare(
                    "WITH first_rows AS (SELECT id FROM later_rows), "
                    "later_rows AS (SELECT id FROM source) "
                    "SELECT id FROM first_rows WHERE id > ?")

                self.assertEqual(count, 1)
                self.assertEqual(client.prepared_result_metadata,
                                 [("id", wire.MYSQL_TYPE_LONGLONG)])
                result = client.execute(statement_id, [1])
                self.assertEqual(result.column_types, [wire.MYSQL_TYPE_LONGLONG])
                self.assertEqual(result.rows, [[2], [3]])
            finally:
                client.close()

    def test_prepared_ctes_preserve_parameter_order_and_rewrite_base_tables(self) -> None:
        with DorisServer() as server:
            client = server.connect()
            try:
                client.query("CREATE DATABASE analytics")
                client.init_db("analytics")
                client.query(
                    "CREATE TABLE events (id INT, score INT) DUPLICATE KEY(id)")
                client.query("INSERT INTO events VALUES (1, 10), (2, 20), (3, 30)")

                statement_id, count = client.prepare(
                    "WITH high_scores AS (SELECT id FROM analytics.events "
                    "WHERE score >= ?), selected AS (SELECT id FROM high_scores "
                    "WHERE id <= ?) SELECT id FROM selected WHERE id >= ? ORDER BY id")

                self.assertEqual(count, 3)
                self.assertEqual(client.execute(statement_id, [15, 3, 2]).rows,
                                 [[2], [3]])
                self.assertEqual(client.execute(statement_id, [25, 3, 3]).rows,
                                 [[3]])
            finally:
                client.close()

    def test_prepared_nested_queries_preserve_textual_parameter_order(self) -> None:
        with DorisServer() as server:
            client = server.connect()
            try:
                client.query("CREATE DATABASE analytics")
                client.init_db("analytics")
                client.query(
                    "CREATE TABLE groups (id INT, active INT) DUPLICATE KEY(id)")
                client.query(
                    "CREATE TABLE events (id INT, group_id INT, score INT) "
                    "DUPLICATE KEY(id)")
                client.query("INSERT INTO groups VALUES (1, 1), (2, 1), (3, 0)")
                client.query(
                    "INSERT INTO events VALUES (10, 1, 8), (11, 1, 4), (12, 2, 9)")

                statement_id, count = client.prepare(
                    "SELECT d.id, (SELECT COUNT(*) FROM analytics.events e2 "
                    "WHERE e2.group_id = d.id AND e2.score >= ?) AS matches "
                    "FROM (SELECT id FROM analytics.groups WHERE active = ?) AS d "
                    "WHERE EXISTS (SELECT 1 FROM analytics.events e "
                    "WHERE e.group_id = d.id AND e.score > ?) "
                    "AND d.id IN (SELECT group_id FROM analytics.events "
                    "WHERE score >= ?) ORDER BY d.id")
                self.assertEqual(count, 4)
                self.assertEqual(
                    client.execute(statement_id, [8, 1, 7, 8]).rows,
                    [[1, 1], [2, 1]])
            finally:
                client.close()

    def test_prepared_select_metadata_parameter_count_and_bound_execution(self) -> None:
        with DorisServer() as server:
            client = server.connect()
            try:
                statement_id, count = client.prepare(
                    "SELECT ? AS value /* ? */ -- ?\n, '?' AS literal")
                self.assertEqual(count, 1)
                self.assertEqual(client.prepared_parameter_metadata, [
                    ("?", wire.MYSQL_TYPE_VAR_STRING)])
                self.assertEqual(client.prepared_result_metadata, [
                    ("value", wire.MYSQL_TYPE_VAR_STRING),
                    ("literal", wire.MYSQL_TYPE_VAR_STRING)])
                result = client.execute(statement_id, ["bound"])
                self.assertEqual(result.rows, [["bound", "?"]])
                self.assertEqual(client.query("SELECT 1").rows, [["1"]])
            finally:
                client.close()

    def test_prepared_like_in_null_range_limit_and_parameter_order(self) -> None:
        with DorisServer() as server:
            client = server.connect()
            try:
                client.query("CREATE DATABASE analytics")
                client.init_db("analytics")
                client.query(
                    "CREATE TABLE events (id INT, label VARCHAR(32), score INT) "
                    "DUPLICATE KEY(id)")
                client.query(
                    "INSERT INTO events VALUES "
                    "(1, 'Alpha', 10), (2, 'beta', 20), "
                    "(3, '100%_done', 30), (4, NULL, 40)")

                like_id, _ = client.prepare(
                    "SELECT id FROM events WHERE label LIKE ? ORDER BY id")
                self.assertEqual(client.execute(like_id, ["A%"]).rows, [[1]])
                self.assertEqual(
                    client.query("SELECT id FROM events WHERE label LIKE 'A%'").rows,
                    [["1"]])

                lower_id, _ = client.prepare(
                    "SELECT id FROM events WHERE "
                    "LOWER(CAST(label AS CHAR)) LIKE LOWER(?) ORDER BY id")
                self.assertEqual(client.execute(lower_id, ["%LPH%"]).rows, [[1]])

                escaped_id, _ = client.prepare(
                    "SELECT id FROM events WHERE label LIKE ? ESCAPE '\\\\'")
                self.assertEqual(
                    client.execute(escaped_id, [r"100\%\_done"]).rows, [[3]])

                filters_id, count = client.prepare(
                    "SELECT ? AS marker, id FROM events "
                    "WHERE id >= ? AND id <= ? AND id IN (?, ?, ?) "
                    "AND label = ? ORDER BY id DESC LIMIT ? OFFSET ?")
                self.assertEqual(count, 9)
                self.assertEqual(client.execute(filters_id, [
                    "first", 1, 4, 4, 2, 3, "beta", 2, 0]).rows,
                    [["first", 2]])
                self.assertEqual(client.execute(filters_id, [
                    "second", 2, 4, 4, 2, 3, "100%_done", 1, 0]).rows,
                    [["second", 3]])

                null_id, _ = client.prepare(
                    "SELECT id FROM events WHERE label IS ? AND score >= ? "
                    "AND score < ? ORDER BY id DESC LIMIT ?")
                self.assertEqual(client.execute(null_id, [None, 30, 50, 1]).rows,
                                 [[4]])

                equality_id, _ = client.prepare(
                    "SELECT id FROM events WHERE label = ? AND score BETWEEN ? AND ?")
                self.assertEqual(
                    client.execute(equality_id, ["beta", 20, 20]).rows, [[2]])

                injection_id, _ = client.prepare(
                    "SELECT id FROM events WHERE label = ? ORDER BY id")
                self.assertEqual(
                    client.execute(injection_id, ["' OR 1=1 --"]).rows, [])

                with self.assertRaises(QueryError) as literal_escape:
                    client.query(
                        "SELECT id FROM events WHERE label LIKE "
                        "'100\\\\%\\\\_done' ESCAPE '\\\\'")
                self.assertEqual(literal_escape.exception.code, 1235)
                with self.assertRaises(QueryError) as unsafe_prepared_pattern:
                    client.prepare(
                        "SELECT id FROM events WHERE label LIKE ? || '%' ")
                self.assertEqual(unsafe_prepared_pattern.exception.code, 1235)
                with self.assertRaises(QueryError) as dynamic_like:
                    client.query(
                        "SELECT id FROM events WHERE label LIKE label || '%' ")
                self.assertEqual(dynamic_like.exception.code, 1235)
                with self.assertRaises(QueryError) as unbound_parameter:
                    client.query("SELECT id FROM events WHERE label LIKE ?")
                self.assertEqual(unbound_parameter.exception.code, 1235)
            finally:
                client.close()

    def test_prepared_insert_select_and_repeated_execution(self) -> None:
        with DorisServer() as server:
            client = server.connect()
            try:
                client.query("CREATE DATABASE analytics")
                client.init_db("analytics")
                client.query(
                    "CREATE TABLE events (id BIGINT, label VARCHAR(20)) "
                    "DUPLICATE KEY(id)")
                statement_id, count = client.prepare(
                    "INSERT INTO events VALUES (?, ?)")
                self.assertEqual(count, 2)
                self.assertEqual(client.execute(statement_id, [1, "alpha"]).affected, 1)
                self.assertEqual(client.execute(statement_id, [2, "beta"]).affected, 1)
                select_id, _ = client.prepare(
                    "SELECT id, label FROM events WHERE id = ?")
                self.assertEqual(client.execute(select_id, [2]).rows, [[2, "beta"]])
                self.assertEqual(
                    client.execute(select_id, [1], send_types=False).rows,
                    [[1, "alpha"]])
            finally:
                client.close()

    def test_prepared_insert_with_implicit_defaults_preserves_bound_parameters(self) -> None:
        with DorisServer() as server:
            client = server.connect()
            try:
                client.query("CREATE DATABASE analytics")
                client.init_db("analytics")
                client.query(
                    "CREATE TABLE metadata (id INT NOT NULL, domain_id VARCHAR(20) NOT NULL) "
                    "DUPLICATE KEY(id)")
                statement_id, count = client.prepare(
                    "INSERT INTO metadata (id) VALUES (?)")
                self.assertEqual(count, 1)
                self.assertEqual(client.execute(statement_id, [1]).affected, 1)
                select_id, count = client.prepare(
                    "INSERT INTO metadata (id) SELECT ?")
                self.assertEqual(count, 1)
                self.assertEqual(client.execute(select_id, [2]).affected, 1)
                client.query(
                    "CREATE TABLE source (id INT, label VARCHAR(20)) DUPLICATE KEY(id)")
                client.query("INSERT INTO source VALUES (3, 'alpha')")
                filtered_id, count = client.prepare(
                    "INSERT INTO metadata (id) SELECT id FROM source WHERE label LIKE ?")
                self.assertEqual(count, 1)
                self.assertEqual(client.execute(filtered_id, ["alpha%"]).affected, 1)
                self.assertEqual(client.query(
                    "SELECT id, domain_id FROM metadata ORDER BY id").rows,
                    [["1", ""], ["2", ""], ["3", ""]])
            finally:
                client.close()

    def test_prepared_zero_parameters_and_values_are_bound_not_interpolated(self) -> None:
        with DorisServer() as server:
            client = server.connect()
            try:
                statement_id, count = client.prepare("SELECT 1 AS answer")
                self.assertEqual(count, 0)
                self.assertEqual(client.execute(statement_id, []).rows, [[1]])
                bound_id, _ = client.prepare("SELECT ? AS value")
                self.assertEqual(
                    client.execute(bound_id, ["' OR 1=1 --"]).rows,
                    [["' OR 1=1 --"]])
            finally:
                client.close()

    def test_prepared_null_and_malformed_parameters(self) -> None:
        with DorisServer() as server:
            client = server.connect()
            try:
                statement_id, _ = client.prepare("SELECT ? AS value")
                self.assertEqual(client.execute(statement_id, [None]).rows, [[None]])
                client.io.reset()
                client.io.write_packet(
                    bytes([wire.COM_STMT_EXECUTE]) + struct.pack("<I", statement_id)
                    + b"\x00\x01\x00\x00\x00\x00")
                malformed = client.io.read_packet()
                self.assertEqual(malformed[0], 0xFF)
                self.assertEqual(struct.unpack_from("<H", malformed, 1)[0], 1210)
                unsupported = (bytes([wire.COM_STMT_EXECUTE])
                               + struct.pack("<IBI", statement_id, 0, 1)
                               + b"\x00\x01\xff\x00")
                client.io.reset()
                client.io.write_packet(unsupported)
                unsupported_error = client.io.read_packet()
                self.assertEqual(unsupported_error[0], 0xFF)
                self.assertEqual(struct.unpack_from("<H", unsupported_error, 1)[0],
                                 1235)
                self.assertEqual(client.query("SELECT 1").rows, [["1"]])
            finally:
                client.close()

    def test_prepared_reset_close_unknown_ids_and_session_isolation(self) -> None:
        with DorisServer() as server:
            first = server.connect()
            second = server.connect()
            try:
                first_id, _ = first.prepare("SELECT ?")
                with self.assertRaises(QueryError) as isolated:
                    second.execute(first_id, [1])
                self.assertEqual(isolated.exception.code, 1243)
                second_id, _ = second.prepare("SELECT ?")
                self.assertEqual(second.execute(second_id, [8]).rows, [[8]])
                with self.assertRaises(QueryError) as unknown:
                    first.execute(9999, [])
                self.assertEqual(unknown.exception.code, 1243)
                first.io.reset()
                first.io.write_packet(bytes([wire.COM_STMT_RESET])
                                      + struct.pack("<I", first_id))
                self.assertEqual(first.io.read_packet()[0], 0x00)
                self.assertEqual(first.execute(first_id, [7]).rows, [[7]])
                first.io.reset()
                first.io.write_packet(bytes([wire.COM_STMT_CLOSE])
                                      + struct.pack("<I", first_id))
                with self.assertRaises(QueryError):
                    first.execute(first_id, [7])
                self.assertEqual(second.execute(second_id, [8]).rows, [[8]])
            finally:
                first.close()
                second.close()

    def test_prepared_long_data_execute_and_reset(self) -> None:
        with DorisServer() as server:
            client = server.connect()
            try:
                statement_id, _ = client.prepare("SELECT ? AS payload")
                client.io.reset()
                client.io.write_packet(
                    bytes([wire.COM_STMT_SEND_LONG_DATA])
                    + struct.pack("<IH", statement_id, 0) + b"payload")
                execute = (bytes([wire.COM_STMT_EXECUTE])
                           + struct.pack("<IBI", statement_id, 0, 1)
                           + b"\x00\x01"
                           + struct.pack("<H", wire.MYSQL_TYPE_VAR_STRING))
                client.io.reset()
                client.io.write_packet(execute)
                result = client._read_result(binary=True)
                self.assertEqual(result.rows, [["payload"]])

                client.io.reset()
                client.io.write_packet(bytes([wire.COM_STMT_SEND_LONG_DATA])
                                       + struct.pack("<IH", statement_id, 0)
                                       + b"discarded")
                client.io.reset()
                client.io.write_packet(bytes([wire.COM_STMT_RESET])
                                       + struct.pack("<I", statement_id))
                self.assertEqual(client.io.read_packet()[0], 0x00)
                self.assertEqual(
                    client.execute(statement_id, ["normal"]).rows,
                    [["normal"]])
            finally:
                client.close()

    def test_reset_connection_releases_prepared_statement_ids(self) -> None:
        with DorisServer() as server:
            client = server.connect()
            try:
                statement_id, _ = client.prepare("SELECT ?")
                client.reset_connection()
                with self.assertRaises(QueryError) as raised:
                    client.execute(statement_id, [1])
                self.assertEqual(raised.exception.code, 1243)
            finally:
                client.close()

    def test_prepared_insert_is_validated_without_mutation(self) -> None:
        with DorisServer() as server:
            client = server.connect()
            try:
                client.query("CREATE DATABASE analytics")
                client.init_db("analytics")
                with self.assertRaises(QueryError) as missing_table:
                    client.prepare("INSERT INTO missing VALUES (?)")
                self.assertEqual(missing_table.exception.code, 1146)
                client.query("CREATE TABLE events (id INT) DUPLICATE KEY(id)")
                with self.assertRaises(QueryError) as returning:
                    client.prepare(
                        "INSERT INTO events VALUES (?) RETURNING id")
                self.assertEqual(returning.exception.code, 1235)
                self.assertEqual(client.query("SELECT id FROM events").rows, [])
            finally:
                client.close()

    def test_prepared_statement_memory_is_bounded_per_connection(self) -> None:
        with DorisServer() as server:
            client = server.connect()
            try:
                with mock.patch("server.doris.core.MAX_PREPARED_STATEMENTS", 1):
                    statement_id, _ = client.prepare("SELECT 1")
                    with self.assertRaises(QueryError) as too_many:
                        client.prepare("SELECT 2")
                    self.assertEqual(too_many.exception.code, 1461)
                    self.assertEqual(client.execute(statement_id, []).rows, [[1]])
                with mock.patch("server.doris.core.MAX_PREPARED_SQL_BYTES", 5):
                    with self.assertRaises(QueryError) as too_large:
                        client.prepare("SELECT 123")
                    self.assertEqual(too_large.exception.code, 1461)
            finally:
                client.close()

    def test_prepared_long_data_has_a_connection_wide_limit(self) -> None:
        with DorisServer() as server:
            client = server.connect()
            try:
                first_id, _ = client.prepare("SELECT ?")
                second_id, _ = client.prepare("SELECT ?")
                with mock.patch("server.doris.core.MAX_PREPARED_LONG_DATA_BYTES", 256):
                    client.io.reset()
                    client.io.write_packet(
                        bytes([wire.COM_STMT_SEND_LONG_DATA])
                        + struct.pack("<IH", first_id, 0) + b"1234")
                    client.io.reset()
                    client.io.write_packet(
                        bytes([wire.COM_STMT_SEND_LONG_DATA])
                        + struct.pack("<IH", second_id, 0) + b"x")
                    execute = (bytes([wire.COM_STMT_EXECUTE])
                               + struct.pack("<IBI", second_id, 0, 1)
                               + b"\x00\x01"
                               + struct.pack("<H", wire.MYSQL_TYPE_VAR_STRING))
                    client.io.reset()
                    client.io.write_packet(execute)
                    over_limit = client.io.read_packet()
                    self.assertEqual(over_limit[0], 0xFF)
                    self.assertEqual(struct.unpack_from("<H", over_limit, 1)[0],
                                     1406)
            finally:
                client.close()

    def test_prepared_time_parameters_and_binary_time_results(self) -> None:
        with DorisServer() as server:
            client = server.connect()
            try:
                client.query("CREATE DATABASE analytics")
                client.init_db("analytics")
                client.query(
                    "CREATE TABLE moments (id INT, value TIME) DUPLICATE KEY(id)")
                client.query("INSERT INTO moments VALUES (1, '49:02:03.123456')")
                select_id, _ = client.prepare(
                    "SELECT value FROM moments WHERE id = ?")
                self.assertEqual(client.prepared_result_metadata[0][1],
                                 wire.MYSQL_TYPE_TIME)
                result = client.execute(select_id, [1])
                self.assertEqual(result.column_types, [wire.MYSQL_TYPE_TIME])
                self.assertEqual(result.rows, [["49:02:03.123456"]])

                time_id, _ = client.prepare("SELECT ? AS value, ? AS extra")
                with self.assertRaises(ValueError):
                    wire.encode_binary_value("839:00:00", wire.MYSQL_TYPE_TIME)
                with self.assertRaises(ValueError):
                    wire.decode_binary_value(
                        b"\x08" + struct.pack("<BI3B", 0, 35, 0, 0, 0),
                        0, wire.MYSQL_TYPE_TIME)
                values = [
                    (0, 0, 12, 34, 56, 0, "12:34:56"),
                    (1, 2, 1, 2, 3, 123456, "-49:02:03.123456"),
                ]
                for sign, days, hour, minute, second, micros, expected in values:
                    with self.subTest(expected=expected):
                        payload = (bytes([wire.COM_STMT_EXECUTE])
                                   + struct.pack("<IBI", time_id, 0, 1)
                                   + b"\x00\x01"
                                   + struct.pack("<HH", wire.MYSQL_TYPE_TIME,
                                                 wire.MYSQL_TYPE_LONGLONG))
                        if micros:
                            payload += b"\x0c" + struct.pack(
                                "<BI3BI", sign, days, hour, minute, second, micros)
                        else:
                            payload += b"\x08" + struct.pack(
                                "<BI3B", sign, days, hour, minute, second)
                        payload += struct.pack("<q", 7)
                        client.io.reset()
                        client.io.write_packet(payload)
                        self.assertEqual(
                            client._read_result(binary=True).rows, [[expected, 7]])
            finally:
                client.close()

    def test_prepared_datetime_fractional_seconds_round_trip(self) -> None:
        with DorisServer() as server:
            client = server.connect()
            try:
                client.query("CREATE DATABASE analytics")
                client.init_db("analytics")
                client.query(
                    "CREATE TABLE moments (id INT, value DATETIME) DUPLICATE KEY(id)")
                client.query(
                    "INSERT INTO moments VALUES (1, '2024-02-03 04:05:06.123456')")
                statement_id, _ = client.prepare(
                    "SELECT value FROM moments WHERE id = ?")
                self.assertEqual(client.prepared_result_metadata[0][1],
                                 wire.MYSQL_TYPE_DATETIME)
                self.assertEqual(
                    client.execute(statement_id, [1]).rows,
                    [["2024-02-03 04:05:06.123456"]])

                parameter_id, _ = client.prepare("SELECT ? AS value, ? AS extra")
                datetime_value = (
                    bytes([wire.COM_STMT_EXECUTE])
                    + struct.pack("<IBI", parameter_id, 0, 1)
                    + b"\x00\x01"
                    + struct.pack("<HH", wire.MYSQL_TYPE_DATETIME,
                                  wire.MYSQL_TYPE_LONGLONG)
                    + b"\x0b"
                    + struct.pack("<HBBBBBI", 2024, 2, 3, 4, 5, 6, 123456)
                    + struct.pack("<q", 9)
                )
                client.io.reset()
                client.io.write_packet(datetime_value)
                self.assertEqual(
                    client._read_result(binary=True).rows,
                    [["2024-02-03 04:05:06.123456", 9]])
            finally:
                client.close()

    def test_empty_long_data_entries_count_toward_memory_limit(self) -> None:
        with DorisServer() as server:
            client = server.connect()
            try:
                statement_id, _ = client.prepare("SELECT ?, ?")
                with mock.patch("server.doris.core.MAX_PREPARED_LONG_DATA_BYTES", 128):
                    for parameter in (0, 1):
                        client.io.reset()
                        client.io.write_packet(
                            bytes([wire.COM_STMT_SEND_LONG_DATA])
                            + struct.pack("<IH", statement_id, parameter))
                    execute = (bytes([wire.COM_STMT_EXECUTE])
                               + struct.pack("<IBI", statement_id, 0, 1)
                               + b"\x00\x01"
                               + struct.pack("<HH", wire.MYSQL_TYPE_VAR_STRING,
                                             wire.MYSQL_TYPE_VAR_STRING))
                    client.io.reset()
                    client.io.write_packet(execute)
                    raised = client.io.read_packet()
                    self.assertEqual(raised[0], 0xFF)
                    self.assertEqual(struct.unpack_from("<H", raised, 1)[0], 1406)
            finally:
                client.close()

    def test_prepared_date_parameter_round_trips_as_date(self) -> None:
        with DorisServer() as server:
            client = server.connect()
            try:
                client.query("CREATE DATABASE analytics")
                client.init_db("analytics")
                client.query(
                    "CREATE TABLE calendar (id INT, value DATE) DUPLICATE KEY(id)")
                statement_id, _ = client.prepare(
                    "INSERT INTO calendar VALUES (?, ?)")
                payload = (bytes([wire.COM_STMT_EXECUTE])
                           + struct.pack("<IBI", statement_id, 0, 1)
                           + b"\x00\x01"
                           + struct.pack("<HH", wire.MYSQL_TYPE_LONG, wire.MYSQL_TYPE_DATE)
                           + struct.pack("<i", 1)
                           + b"\x04"
                           + struct.pack("<HBB", 2024, 2, 3))
                client.io.reset()
                client.io.write_packet(payload)
                self.assertEqual(client.io.read_packet()[0], 0x00)
                select_id, _ = client.prepare(
                    "SELECT value FROM calendar WHERE id = ?")
                self.assertEqual(client.prepared_result_metadata[0][1],
                                 wire.MYSQL_TYPE_DATE)
                self.assertEqual(
                    client.execute(select_id, [1]).rows, [["2024-02-03"]])
            finally:
                client.close()

    def test_prepared_binary_result_rejects_invalid_stored_date(self) -> None:
        with DorisServer() as server:
            client = server.connect()
            try:
                client.query("CREATE DATABASE analytics")
                client.init_db("analytics")
                client.query(
                    "CREATE TABLE calendar (id INT, value DATE) DUPLICATE KEY(id)")
                client.query("INSERT INTO calendar VALUES (1, '2024-02-31')")
                statement_id, _ = client.prepare(
                    "SELECT value FROM calendar WHERE id = ?")
                with self.assertRaises(QueryError) as raised:
                    client.execute(statement_id, [1])
                self.assertEqual(raised.exception.code, 1210)
            finally:
                client.close()

    def test_prepared_binary_result_rejects_malformed_date_suffix(self) -> None:
        with DorisServer() as server:
            client = server.connect()
            try:
                client.query("CREATE DATABASE analytics")
                client.init_db("analytics")
                client.query(
                    "CREATE TABLE calendar (id INT, value DATE) DUPLICATE KEY(id)")
                client.query("INSERT INTO calendar VALUES (1, '2024-02-03-99')")
                statement_id, _ = client.prepare(
                    "SELECT value FROM calendar WHERE id = ?")
                with self.assertRaises(QueryError) as raised:
                    client.execute(statement_id, [1])
                self.assertEqual(raised.exception.code, 1210)
            finally:
                client.close()

    def test_prepared_binary_date_rejects_malformed_suffix(self) -> None:
        with DorisServer() as server:
            client = server.connect()
            try:
                client.query("CREATE DATABASE analytics")
                client.init_db("analytics")
                client.query(
                    "CREATE TABLE calendar (id INT, value DATE) DUPLICATE KEY(id)")
                client.query("INSERT INTO calendar VALUES (1, '2024-02-03 garbage')")
                statement_id, _ = client.prepare(
                    "SELECT value FROM calendar WHERE id = ?")
                with self.assertRaises(QueryError) as raised:
                    client.execute(statement_id, [1])
                self.assertEqual(raised.exception.code, 1210)
            finally:
                client.close()

    def test_prepared_insert_rejects_invalid_date_and_datetime_fields(self) -> None:
        with DorisServer() as server:
            client = server.connect()
            try:
                client.query("CREATE DATABASE analytics")
                client.init_db("analytics")
                client.query(
                    "CREATE TABLE moments (id INT, day DATE, value DATETIME) "
                    "DUPLICATE KEY(id)")
                statement_id, _ = client.prepare(
                    "INSERT INTO moments VALUES (?, ?, ?)")
                cases = (
                    (1, (2024, 13, 1), (2024, 2, 3, 4, 5, 6)),
                    (2, (2024, 2, 3), (2024, 2, 3, 24, 0, 0)),
                )
                for row_id, date_fields, datetime_fields in cases:
                    payload = (
                        bytes([wire.COM_STMT_EXECUTE])
                        + struct.pack("<IBI", statement_id, 0, 1)
                        + b"\x00\x01"
                        + struct.pack("<HHH", wire.MYSQL_TYPE_LONG,
                                      wire.MYSQL_TYPE_DATE,
                                      wire.MYSQL_TYPE_DATETIME)
                        + struct.pack("<i", row_id)
                        + b"\x04" + struct.pack("<HBB", *date_fields)
                        + b"\x07" + struct.pack("<HBBBBB", *datetime_fields)
                    )
                    client.io.reset()
                    client.io.write_packet(payload)
                    error = client.io.read_packet()
                    self.assertEqual(error[0], 0xFF)
                    self.assertEqual(struct.unpack_from("<H", error, 1)[0], 1210)
                self.assertEqual(client.query("SELECT id FROM moments").rows, [])
            finally:
                client.close()

    def test_prepared_integer_results_promote_when_sqlite_value_exceeds_declared_width(self) -> None:
        with DorisServer() as server:
            client = server.connect()
            try:
                client.query("CREATE DATABASE analytics")
                client.init_db("analytics")
                client.query(
                    "CREATE TABLE values_table (id INT, small_value TINYINT) "
                    "DUPLICATE KEY(id)")
                # 实测 19030（D-b5 g13 写入侧全口径）：越界整数字面量 200
                # 写入 TINYINT 置 NULL（不再按 SQLite 原样存储提升 SHORT）。
                client.query("INSERT INTO values_table VALUES (1, 200)")
                statement_id, _ = client.prepare(
                    "SELECT small_value FROM values_table WHERE id = ?")
                result = client.execute(statement_id, [1])
                self.assertEqual(result.column_types, [wire.MYSQL_TYPE_TINY])
                self.assertEqual(result.rows, [[None]])
                literal_id, _ = client.prepare("SELECT 2147483648 AS wide_value")
                self.assertEqual(client.prepared_result_metadata[0][1],
                                 wire.MYSQL_TYPE_LONGLONG)
                literal = client.execute(literal_id, [])
                self.assertEqual(literal.column_types, [wire.MYSQL_TYPE_LONGLONG])
                self.assertEqual(literal.rows, [[2_147_483_648]])
            finally:
                client.close()

    def test_prepared_protocol_rejects_multi_table_delete(self) -> None:
        with DorisServer() as server:
            client = server.connect()
            try:
                with self.assertRaises(QueryError) as raised:
                    client.prepare(
                        "DELETE FROM t JOIN other ON t.id = other.id WHERE t.id = ?")
                self.assertEqual(raised.exception.code, 1235)
            finally:
                client.close()

    def test_text_and_prepared_update_protocol_lifecycle(self) -> None:
        with DorisServer() as server:
            client = server.connect()
            try:
                client.query("CREATE DATABASE analytics")
                client.init_db("analytics")
                client.query(
                    "CREATE TABLE events (id INT, revision INT, label VARCHAR(32)) "
                    "DUPLICATE KEY(id)")
                client.query(
                    "INSERT INTO events VALUES (1, 10, 'one'), (2, 20, 'two')")

                text_update = client.query(
                    "UPDATE events SET revision = revision + 1 WHERE id = 1")
                self.assertEqual(text_update.affected, 1)

                statement_id, count = client.prepare(
                    "UPDATE analytics.events t SET revision = revision + ? "
                    "WHERE t.id = ?")
                self.assertEqual(count, 2)
                prepared_update = client.execute(statement_id, [5, 2])
                self.assertEqual(prepared_update.affected, 1)
                self.assertEqual(client.query(
                    "SELECT id, revision FROM events ORDER BY id").rows,
                    [["1", "11"], ["2", "25"]])

                client.query(
                    "CREATE TABLE settings (id INT NOT NULL, value VARCHAR(16)) "
                    "UNIQUE KEY(id)")
                client.query("INSERT INTO settings VALUES (1, 'one'), (2, 'two')")
                conflict_id, _ = client.prepare(
                    "UPDATE settings SET id = ? WHERE id = ?")
                with self.assertRaises(QueryError) as conflict:
                    client.execute(conflict_id, [1, 2])
                self.assertEqual(conflict.exception.code, 1062)

                label_id, _ = client.prepare(
                    "UPDATE events t SET label = ? WHERE t.id = ?")
                client.execute(label_id, ["' OR 1=1 --", 1])
                self.assertEqual(client.query(
                    "SELECT id, label FROM events ORDER BY id").rows,
                    [["1", "' OR 1=1 --"], ["2", "two"]])
                self.assertEqual(client.query("SELECT 1").rows, [["1"]])
            finally:
                client.close()

    def test_prepared_row_number_reports_bigint_and_executes_parameters(self) -> None:
        with DorisServer() as server:
            client = server.connect()
            try:
                client.query("CREATE DATABASE analytics")
                client.init_db("analytics")
                client.query(
                    "CREATE TABLE scores (id INT, team VARCHAR(8), score INT) "
                    "DUPLICATE KEY(id)")
                client.query(
                    "INSERT INTO scores VALUES (1, 'a', 20), (2, 'a', 10)")
                statement_id, count = client.prepare(
                    "SELECT id, ROW_NUMBER() OVER (PARTITION BY team "
                    "ORDER BY CASE WHEN score IS NULL THEN 1 ELSE 0 END, score) "
                    "AS position FROM scores WHERE team = ? ORDER BY position")

                self.assertEqual(count, 1)
                self.assertEqual(client.prepared_result_metadata, [
                    ("id", wire.MYSQL_TYPE_LONG),
                    ("position", wire.MYSQL_TYPE_LONGLONG),
                ])
                self.assertEqual(client.execute(statement_id, ["a"]).rows,
                                 [[2, 1], [1, 2]])
            finally:
                client.close()

    def test_prepared_slice1_functions_windows_and_qualify_metadata(self) -> None:
        with DorisServer() as server:
            client = server.connect()
            try:
                client.query("CREATE DATABASE analytics")
                client.init_db("analytics")
                client.query(
                    "CREATE TABLE scores (id INT, team VARCHAR(8), score INT, label VARCHAR(16)) "
                    "DUPLICATE KEY(id)")
                client.query(
                    "INSERT INTO scores VALUES "
                    "(1, 'a', 20, 'hi'), (2, 'a', 20, 'tie'), (3, 'a', 10, 'lo'), "
                    "(4, 'b', 5, 'top')")

                fn_id, fn_count = client.prepare(
                    "SELECT UNIX_TIMESTAMP(?), YEAR(?), GREATEST(?, ?)")
                self.assertEqual(fn_count, 4)
                self.assertEqual([kind for _name, kind in client.prepared_result_metadata], [
                    wire.MYSQL_TYPE_LONGLONG,
                    wire.MYSQL_TYPE_LONG,
                    wire.MYSQL_TYPE_VAR_STRING,
                ])
                fn_rows = client.execute(
                    fn_id, ["1970-01-01 08:00:00", "2025-03-04", 10, 20]).rows
                self.assertEqual(fn_rows, [[0, 2025, 20]])

                win_id, win_count = client.prepare(
                    "SELECT id, DENSE_RANK() OVER (PARTITION BY team ORDER BY score DESC) AS dr, "
                    "FIRST_VALUE(label) OVER (PARTITION BY team ORDER BY score, id) AS fv "
                    "FROM scores WHERE team = ? "
                    "QUALIFY ROW_NUMBER() OVER (PARTITION BY team ORDER BY id) <= ? "
                    "ORDER BY id")
                self.assertEqual(win_count, 2)
                self.assertEqual(client.prepared_result_metadata, [
                    ("id", wire.MYSQL_TYPE_LONG),
                    ("dr", wire.MYSQL_TYPE_LONGLONG),
                    ("fv", wire.MYSQL_TYPE_VAR_STRING),
                ])
                self.assertEqual(
                    client.execute(win_id, ["a", 2]).rows,
                    [[1, 1, "lo"], [2, 1, "lo"]])
            finally:
                client.close()

    def test_prepared_bitmap_aggregate_reports_blob_metadata(self) -> None:
        with DorisServer() as server:
            client = server.connect()
            try:
                statement_id, count = client.prepare(
                    "SELECT bitmap_agg(entity_id) AS bm FROM "
                    "(SELECT ? AS entity_id UNION ALL SELECT ?)")
                self.assertEqual(count, 2)
                self.assertEqual(client.prepared_result_metadata,
                                 [("bm", wire.MYSQL_TYPE_BLOB)])
                self.assertEqual(client.execute(statement_id, [7, 7]).rows,
                                 [["SABM1\x00\x00\x00\x01" + (7).to_bytes(8, "big").decode("latin1")]])
            finally:
                client.close()

    def test_ctas_and_insert_overwrite_work_over_mysql_protocol(self) -> None:
        with DorisServer() as server:
            client = server.connect()
            try:
                client.query("CREATE DATABASE analytics")
                client.init_db("analytics")
                client.query(
                    "CREATE TABLE source (id INT NOT NULL, label VARCHAR(20)) "
                    "DUPLICATE KEY(id)")
                client.query("INSERT INTO source VALUES (1, 'one'), (2, 'two')")
                client.query(
                    "CREATE TABLE copied UNIQUE KEY(id) AS "
                    "SELECT id, label FROM source WHERE id >= 1")
                self.assertEqual(client.query(
                    "SELECT id, label FROM copied ORDER BY id").rows,
                    [["1", "one"], ["2", "two"]])

                client.query(
                    "CREATE TABLE target (id INT NOT NULL, label VARCHAR(20)) "
                    "UNIQUE KEY(id)")
                client.query("INSERT INTO target VALUES (9, 'old')")
                statement_id, count = client.prepare(
                    "INSERT OVERWRITE TABLE target SELECT id, label FROM source "
                    "WHERE label = ? AND id = ? ORDER BY id")
                self.assertEqual(count, 2)
                client.execute(statement_id, ["two", 2])
                self.assertEqual(client.query("SELECT id, label FROM target").rows,
                                 [["2", "two"]])
                client.query("INSERT OVERWRITE target SELECT id, label FROM source WHERE 0")
                self.assertEqual(client.query("SELECT COUNT(*) FROM target").rows, [["0"]])
                self.assertEqual(client.query("SELECT 1").rows, [["1"]])
            finally:
                client.close()

    def test_prepared_recursive_cte_executes_with_bound_parameters(self) -> None:
        with DorisServer() as server:
            client = server.connect()
            try:
                statement_id, count = client.prepare(
                    "WITH RECURSIVE seq(n, label) AS ("
                    "SELECT ?, 'seed' "
                    "UNION ALL "
                    "SELECT n + 1, CONCAT(label, 'x') FROM seq WHERE n < ?) "
                    "SELECT n, label FROM seq ORDER BY n")
                self.assertEqual(count, 2)
                self.assertEqual(
                    client.prepared_result_metadata,
                    [("n", wire.MYSQL_TYPE_VAR_STRING),
                     ("label", wire.MYSQL_TYPE_VAR_STRING)])
                # Untyped `?` anchor output is reported and encoded as VARCHAR.
                self.assertEqual(
                    client.execute(statement_id, [1, 5]).rows,
                    [["1", "seed"], ["2", "seedx"], ["3", "seedxx"],
                     ["4", "seedxxx"], ["5", "seedxxxx"]])

                client.query("CREATE DATABASE analytics")
                client.init_db("analytics")
                client.query(
                    "CREATE TABLE nodes (id INT NOT NULL, parent_id INT) "
                    "UNIQUE KEY(id)")
                client.query(
                    "INSERT INTO nodes VALUES (1, NULL), (2, 1), (3, 2), (4, 1)")
                tree_id, tree_count = client.prepare(
                    "WITH RECURSIVE tree(id) AS ("
                    "SELECT id FROM nodes WHERE id = ? "
                    "UNION ALL "
                    "SELECT n.id FROM nodes n JOIN tree t ON n.parent_id = t.id) "
                    "SELECT id FROM tree ORDER BY id")
                self.assertEqual(tree_count, 1)
                self.assertEqual(
                    client.prepared_result_metadata,
                    [("id", wire.MYSQL_TYPE_LONG)])
                self.assertEqual(
                    client.execute(tree_id, [1]).rows,
                    [[1], [2], [3], [4]])
            finally:
                client.close()

    def test_named_unique_constraint_over_mysql_protocol(self) -> None:
        with DorisServer() as server:
            client = server.connect()
            try:
                client.query("CREATE DATABASE analytics")
                client.init_db("analytics")
                client.query(
                    "CREATE TABLE settings (tenant_id INT NOT NULL, "
                    "name VARCHAR(32) NOT NULL, email VARCHAR(100)) "
                    "UNIQUE KEY(tenant_id, name)")
                client.query(
                    "ALTER TABLE settings ADD CONSTRAINT uq_settings UNIQUE "
                    "(tenant_id, name)")
                client.query(
                    "ALTER TABLE settings ADD CONSTRAINT uq_email UNIQUE (email)")
                create_sql = client.query("SHOW CREATE TABLE settings").rows[0][1]
                self.assertIn(
                    "CONSTRAINT `uq_settings` UNIQUE (`tenant_id`, `name`)", create_sql)
                self.assertIn("CONSTRAINT `uq_email` UNIQUE (`email`)", create_sql)
                client.query("INSERT INTO settings VALUES (1, 'first', 'a@example.test')")
                with self.assertRaises(QueryError) as duplicate:
                    client.query(
                        "INSERT INTO settings VALUES (2, 'second', 'a@example.test')")
                self.assertEqual(duplicate.exception.code, 1062)
                with self.assertRaises(QueryError) as unsupported:
                    client.query(
                        "ALTER TABLE settings ADD CONSTRAINT ck_name CHECK (name <> '')")
                self.assertEqual(unsupported.exception.code, 1235)
                self.assertEqual(client.query("SELECT COUNT(*) FROM settings").rows, [["1"]])
            finally:
                client.close()

    def test_mysql_async_server_variable_protocol_metadata(self) -> None:
        with DorisServer() as server:
            client = server.connect()
            try:
                result = client.query(
                    "SELECT @@socket AS socket_path, @@session.max_allowed_packet AS packet, "
                    "@@global.wait_timeout AS timeout")
                self.assertEqual(result.rows, [[None, str(16 * 1024 * 1024 - 1024), "28800"]])
                self.assertEqual(result.columns, ["socket_path", "packet", "timeout"])
                self.assertEqual(result.column_types, [
                    wire.MYSQL_TYPE_VAR_STRING,
                    wire.MYSQL_TYPE_LONGLONG,
                    wire.MYSQL_TYPE_LONGLONG,
                ])
                statement_id, parameter_count = client.prepare(
                    "SELECT @@socket AS socket_path, @@max_allowed_packet AS packet, "
                    "@@wait_timeout AS timeout")
                self.assertEqual(parameter_count, 0)
                self.assertEqual(client.prepared_result_metadata, [
                    ("socket_path", wire.MYSQL_TYPE_VAR_STRING),
                    ("packet", wire.MYSQL_TYPE_LONGLONG),
                    ("timeout", wire.MYSQL_TYPE_LONGLONG),
                ])
                prepared = client.execute(statement_id, [])
                self.assertEqual(prepared.rows, [[None, 16 * 1024 * 1024 - 1024, 8 * 60 * 60]])
                self.assertEqual(prepared.column_types, [
                    wire.MYSQL_TYPE_VAR_STRING,
                    wire.MYSQL_TYPE_LONGLONG,
                    wire.MYSQL_TYPE_LONGLONG,
                ])
            finally:
                client.close()

    def test_mysql_async_server_variables_do_not_consume_aliases_or_order_by(self) -> None:
        cases = [
            ("SELECT @@socket socket_path", ["socket_path"], [[None]],
             [wire.MYSQL_TYPE_VAR_STRING]),
            ("SELECT @@max_allowed_packet packet, @@wait_timeout timeout",
             ["packet", "timeout"],
             [[str(16 * 1024 * 1024 - 1024), "28800"]],
             [wire.MYSQL_TYPE_LONGLONG, wire.MYSQL_TYPE_LONGLONG]),
            ("SELECT @@wait_timeout AS wait_value ORDER BY 1", ["wait_value"],
             [["28800"]], [wire.MYSQL_TYPE_LONGLONG]),
        ]
        with DorisServer() as server:
            client = server.connect()
            try:
                for statement, columns, direct_rows, column_types in cases:
                    with self.subTest(protocol="direct", statement=statement):
                        result = client.query(statement)
                        self.assertEqual(result.columns, columns)
                        self.assertEqual(result.rows, direct_rows)
                        self.assertEqual(result.column_types, column_types)

                    with self.subTest(protocol="prepared", statement=statement):
                        statement_id, parameter_count = client.prepare(statement)
                        self.assertEqual(parameter_count, 0)
                        self.assertEqual(client.prepared_result_metadata,
                                         list(zip(columns, column_types)))
                        prepared = client.execute(statement_id, [])
                        self.assertEqual(prepared.rows, [
                            [None if value is None else int(value) if type_id
                             == wire.MYSQL_TYPE_LONGLONG else value
                             for value, type_id in zip(direct_rows[0], column_types)]
                        ])
                        self.assertEqual(prepared.column_types, column_types)
            finally:
                client.close()

    def test_prepared_wide_complex_query_crosses_null_bitmap_boundary(self) -> None:
        with DorisServer() as server:
            client = server.connect()
            try:
                client.query("CREATE DATABASE wide_proto")
                client.init_db("wide_proto")
                client.query(
                    "CREATE TABLE items (id INT, grp VARCHAR(8), v INT) "
                    "DUPLICATE KEY(id)")
                client.query("INSERT INTO items VALUES (1, 'a', 10), (2, 'b', 20)")
                # 18 columns crosses the 2-byte -> 3-byte binary NULL bitmap boundary
                # (position = col_index + 2: col 13 -> byte 1 bit 7, col 14 -> byte 2 bit 0).
                sql = (
                    "SELECT "
                    "NULL AS c0, id AS c1, grp AS c2, v AS c3, v + 1 AS c4, "
                    "NULL AS c5, NULL AS c6, abs(v) AS c7, v + 2 AS c8, "
                    "v + 3 AS c9, v + 4 AS c10, v + 5 AS c11, v + 6 AS c12, "
                    "NULL AS c13, NULL AS c14, v + 7 AS c15, v + 8 AS c16, "
                    "NULL AS c17 "
                    "FROM items WHERE id >= ? GROUP BY id, grp, v ORDER BY id"
                )
                statement_id, parameter_count = client.prepare(sql)
                self.assertEqual(parameter_count, 1)
                self.assertEqual(len(client.prepared_result_metadata), 18)
                result = client.execute(statement_id, [1])
                self.assertEqual(len(result.columns), 18)
                self.assertEqual(result.rows, [
                    [None, 1, "a", 10, 11, None, None, 10, 12,
                     13, 14, 15, 16, None, None, 17, 18, None],
                    [None, 2, "b", 20, 21, None, None, 20, 22,
                     23, 24, 25, 26, None, None, 27, 28, None],
                ])
            finally:
                client.close()

    def test_prepared_insert_parenthesized_select_with_bindings(self) -> None:
        with DorisServer() as server:
            client = server.connect()
            try:
                client.query("CREATE DATABASE proto_paren_ins")
                client.init_db("proto_paren_ins")
                client.query(
                    "CREATE TABLE source (id INT NOT NULL, label VARCHAR(32)) "
                    "DUPLICATE KEY(id)")
                client.query(
                    "CREATE TABLE dup_target (id INT NOT NULL, label VARCHAR(32)) "
                    "DUPLICATE KEY(id)")
                client.query(
                    "CREATE TABLE uniq_target (id INT NOT NULL, label VARCHAR(32)) "
                    "UNIQUE KEY(id)")
                client.query("INSERT INTO source VALUES (1, 'one'), (2, 'two')")
                client.query("INSERT INTO uniq_target VALUES (1, 'old'), (3, 'keep')")

                for table in ("dup_target", "uniq_target"):
                    statement_id, parameter_count = client.prepare(
                        f"INSERT INTO {table} (id, label)\n"
                        "(\n"
                        "  SELECT id, label FROM source WHERE id >= ?\n"
                        ")"
                    )
                    self.assertEqual(parameter_count, 1)
                    client.execute(statement_id, [1])

                self.assertEqual(
                    client.query("SELECT id, label FROM dup_target ORDER BY id").rows,
                    [["1", "one"], ["2", "two"]])
                self.assertEqual(
                    client.query("SELECT id, label FROM uniq_target ORDER BY id").rows,
                    [["1", "one"], ["2", "two"], ["3", "keep"]])
            finally:
                client.close()

    def test_prepared_describe_returns_column_schema_and_validates_errors(self) -> None:
        with DorisServer() as server:
            client = server.connect()
            try:
                client.query("CREATE DATABASE analytics")
                client.init_db("analytics")
                client.query(
                    "CREATE TABLE links (src_id BIGINT NOT NULL, dst_id BIGINT NOT NULL) "
                    "UNIQUE KEY(src_id, dst_id) DISTRIBUTED BY HASH(src_id) BUCKETS AUTO")
                statement_id, parameter_count = client.prepare("DESCRIBE analytics.links")
                self.assertEqual(parameter_count, 0)
                result = client.execute(statement_id, [])
                self.assertEqual(
                    result.columns,
                    ["Field", "Type", "Null", "Key", "Default", "Extra", "Comment"])
                self.assertEqual(result.rows[0][:3], ["src_id", "BIGINT", "NO"])
                with self.assertRaises(QueryError) as missing:
                    client.prepare("DESC analytics.no_such_table")
                self.assertEqual(missing.exception.code, 1146)
                with self.assertRaises(QueryError) as param:
                    client.prepare("DESCRIBE analytics.links ?")
                self.assertEqual(param.exception.code, 1235)
            finally:
                client.close()


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
