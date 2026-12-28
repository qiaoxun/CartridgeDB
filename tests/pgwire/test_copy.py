"""COPY FROM STDIN 子协议 + CREATE TABLE (LIKE ...) 改写。

psycopg 大批量插入（USL api_data_loader 的 _bulk_insert_via_copy）走
``COPY 暂存表 FROM STDIN`` 文本流；此处用手工报文覆盖子协议各分支。
"""
from __future__ import annotations

import unittest

from .helper import PgTestServer


class CopyInTest(unittest.TestCase):
    def setUp(self) -> None:
        self.server = PgTestServer()
        self.client = self.server.connect()

    def tearDown(self) -> None:
        self.client.terminate()
        self.server.stop()

    def _copy_in(self, sql: str, data: bytes) -> tuple[bytes, list[int], object]:
        """Parse/Bind/Execute → CopyInResponse → d/c → Sync，返回 (响应体, 消息序, 最终回复)。"""
        client = self.client
        client.parse("", sql)
        client.bind("", "", [])
        client.execute("", 0)
        while True:  # 排掉 1/2（ParseComplete/BindComplete）直到 CopyInResponse
            mtype, body = client.read_message()
            if mtype in (b"G", b"E"):
                break
        self.assertEqual(mtype, b"G", "Execute 应回 CopyInResponse")
        # 布局: Int8 总格式(0) + Int16 列数 + 每列 Int16
        self.assertEqual(int(body[0]), 0)
        count = int.from_bytes(body[1:3], "big")
        codes = [int.from_bytes(body[i:i + 2], "big") for i in range(3, len(body), 2)]
        client.send(b"d", data)
        client.send(b"c")
        client.sync()
        reply = client.collect()
        return body, count, codes, reply

    def test_copy_in_basic_text_rows(self) -> None:
        self.client.query(
            "CREATE TABLE t(id INTEGER PRIMARY KEY, name TEXT, note TEXT)")
        response, count, codes, reply = self._copy_in(
            'COPY "t" ("id", "name", "note") FROM STDIN',
            b"1\thello\t\\N\n2\t\\N\tplain\n3\tquote\\ttab\tesc\\\\end\n")
        self.assertEqual(int(response[0]), 0)                  # Int8 总格式 = 文本
        self.assertEqual(count, 3)
        self.assertEqual(reply.tags, ["COPY 3"])
        self.assertEqual(reply.ready, "I")
        rows = self.client.query(
            "SELECT id, name, note FROM t ORDER BY id").texts()
        self.assertEqual(rows, [
            ["1", "hello", None],
            ["2", None, "plain"],
            ["3", "quote\ttab", "esc\\end"],
        ])

    def test_copy_in_empty_and_zero_rows(self) -> None:
        self.client.query("CREATE TABLE t(a INT)")
        _, _, _, reply = self._copy_in('COPY "t" ("a") FROM STDIN', b"")
        self.assertEqual(reply.tags, ["COPY 0"])
        self.assertEqual(reply.ready, "I")

    def test_copy_in_column_count_mismatch_fails(self) -> None:
        self.client.query("CREATE TABLE t(a INT, b INT)")
        _, _, _, reply = self._copy_in('COPY "t" ("a", "b") FROM STDIN', b"1\n")
        self.assertTrue(reply.errors, "列数不符应报错")
        # 自动提交上下文里出错：事务状态仍是 I
        self.assertEqual(reply.ready, "I")

    def test_copy_in_octal_and_special_escapes(self) -> None:
        self.client.query("CREATE TABLE t(v TEXT)")
        self._copy_in('COPY "t" ("v") FROM STDIN',
                      b"\\101\\102\\n\n"  # \101\102 -> AB，随后字面 \n
                      )
        rows = self.client.query("SELECT v FROM t").texts()
        self.assertEqual(rows, [["AB\n"]])

    def test_copy_in_params_rejected(self) -> None:
        self.client.query("CREATE TABLE t(a INT)")
        client = self.client
        client.parse("", "COPY t (a) FROM STDIN ($1)")
        client.bind("", "", [b"1"])
        client.execute("", 0)
        reply = client.collect()
        self.assertTrue(reply.errors)

    def test_copy_describe_statement_returns_no_data(self) -> None:
        """psycopg 会先 Describe 语句：COPY 应回 NoData 而不是报不支持。"""
        self.client.query("CREATE TABLE t(a INT)")
        client = self.client
        client.parse("", "COPY t (a) FROM STDIN")
        client.describe("S", "")
        client.sync()
        reply = client.collect()
        self.assertEqual(reply.order, [b"1", b"t", b"n", b"Z"])
        self.assertEqual(reply.ready, "I")

    def test_copy_in_via_simple_query(self) -> None:
        """psycopg copy 默认走简单查询协议：Query → G → d → c → C+Z。"""
        self.client.query("CREATE TABLE t(a INT, b TEXT)")
        client = self.client
        client.send(b"Q", b'COPY "t" ("a", "b") FROM STDIN\x00')
        while True:
            mtype, body = client.read_message()
            if mtype in (b"G", b"E"):
                break
        self.assertEqual(mtype, b"G")
        client.send(b"d", b"7\tseven\n")
        client.send(b"c")
        reply = client.collect()
        self.assertEqual(reply.tags, ["COPY 1"])
        self.assertEqual(reply.ready, "I")
        rows = client.query("SELECT a, b FROM t").texts()
        self.assertEqual(rows, [["7", "seven"]])

    def test_temp_stage_like_on_commit_drop_upsert(self) -> None:
        """复现 api_data_loader._bulk_insert_via_copy 的完整语句序列。"""
        self.client.query(
            'CREATE TABLE "public"."base" '
            '("id" VARCHAR(16) PRIMARY KEY, "v" NUMERIC(12,2))')
        self.client.query(
            "INSERT INTO \"base\" (\"id\", \"v\") VALUES ('x', 1.00)")
        ddl = self.client.query(
            'CREATE TEMP TABLE "_insert_rows_stage" '
            '(LIKE "public"."base") ON COMMIT DROP')
        self.assertIn("CREATE TABLE", ddl.tags)
        _, _, _, reply = self._copy_in(
            'COPY "_insert_rows_stage" ("id", "v") FROM STDIN',
            b"x\t9.99\ny\t2.50\n")
        self.assertEqual(reply.tags, ["COPY 2"])
        result = self.client.query(
            'INSERT INTO "public"."base" ("id", "v") '
            'SELECT "id", "v" FROM "_insert_rows_stage" '
            'ON CONFLICT ("id") DO UPDATE SET "v" = EXCLUDED."v"')
        self.assertEqual(result.tags, ["INSERT 0 2"])
        rows = self.client.query(
            "SELECT id, v FROM base ORDER BY id").texts()
        self.assertEqual(rows, [["x", "9.99"], ["y", "2.5"]])

    def test_temp_stage_like_schema_qualified(self) -> None:
        """loader 的真实形态：LIKE 目标带非 public schema（workflow UUID 库）。"""
        self.client.query('CREATE SCHEMA IF NOT EXISTS "wf-uuid"')
        self.client.query(
            'CREATE TABLE "wf-uuid"."stg" ("order_id" VARCHAR(24) '
            'PRIMARY KEY, "amount" NUMERIC)')
        ddl = self.client.query(
            'CREATE TEMP TABLE "_insert_rows_stage" '
            '(LIKE "wf-uuid"."stg") ON COMMIT DROP')
        self.assertIn("CREATE TABLE", ddl.tags)
        _, _, _, reply = self._copy_in(
            'COPY "_insert_rows_stage" ("order_id", "amount") FROM STDIN',
            b"SO-1\t7.00\n")
        self.assertEqual(reply.tags, ["COPY 1"])
        result = self.client.query(
            'INSERT INTO "wf-uuid"."stg" ("order_id", "amount") '
            'SELECT "order_id", "amount" FROM "_insert_rows_stage" '
            'ON CONFLICT ("order_id") DO UPDATE SET "amount" = EXCLUDED."amount"')
        self.assertEqual(result.tags, ["INSERT 0 1"])
        rows = self.client.query(
            'SELECT "order_id", "amount" FROM "wf-uuid"."stg"').texts()
        self.assertEqual(rows, [["SO-1", "7"]])

    def test_information_schema_numeric_columns(self) -> None:
        """information_schema.columns 需带 numeric_precision/numeric_scale。"""
        self.client.query("CREATE TABLE t(a NUMERIC(12,2), b TEXT)")
        rows = self.client.query(
            "SELECT column_name, numeric_precision, numeric_scale "
            "FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = 't' "
            "ORDER BY ordinal_position").texts()
        self.assertEqual(rows, [["a", None, None], ["b", None, None]])

    def test_copy_in_implicit_transaction_is_atomic(self) -> None:
        """隐式事务下的 COPY IN 遇唯一约束冲突应整体回滚，不留半截数据。"""
        self.client.query("CREATE TABLE t(id INTEGER PRIMARY KEY, name TEXT)")
        self.client.query("INSERT INTO t(id, name) VALUES (1, 'existing')")
        _, _, _, reply = self._copy_in(
            'COPY "t" ("id", "name") FROM STDIN',
            b"2\tnew\n1\tdup\n")
        self.assertTrue(reply.errors)
        self.assertEqual(reply.error.get("C"), "23505")
        self.assertEqual(reply.ready, "I")
        rows = self.client.query("SELECT id, name FROM t ORDER BY id").texts()
        self.assertEqual(rows, [["1", "existing"]])

    def test_copy_in_and_concurrent_writes_succeed(self) -> None:
        """批量 COPY IN 与另一连接并发写应排队全部成功。"""
        import threading

        self.client.query("CREATE TABLE t(id INTEGER PRIMARY KEY, v TEXT)")
        bulk_lines = "".join(f"{i}\trow-{i}\n" for i in range(1, 501)).encode("utf-8")
        errors: list[object] = []

        def writer() -> None:
            other = self.server.connect()
            try:
                for i in range(1000, 1020):
                    r = other.query(f"INSERT INTO t(id, v) VALUES ({i}, 'w-{i}')")
                    if r.errors:
                        errors.append(r.error)
                        return
            finally:
                other.terminate()

        thread = threading.Thread(target=writer)
        thread.start()
        _, _, _, reply = self._copy_in('COPY "t" ("id", "v") FROM STDIN', bulk_lines)
        thread.join(timeout=15.0)
        self.assertEqual(errors, [])
        self.assertEqual(reply.tags, ["COPY 500"])
        self.assertEqual(
            self.client.query("SELECT count(*) FROM t").first_text(), "520")

    def test_concurrent_temp_stage_copy_upsert_after_read(self) -> None:
        """复现 api_data_loader 并发：两连接先 SELECT 再 CREATE TEMP TABLE + COPY + INSERT main。"""
        import threading

        self.client.query('CREATE TABLE "public"."t1" ("id" TEXT PRIMARY KEY, "v" TEXT)')
        self.client.query('CREATE TABLE "public"."t2" ("id" TEXT PRIMARY KEY, "v" TEXT)')
        c1 = self.server.connect()
        c2 = self.server.connect()
        errors: list[object] = []
        ready = threading.Barrier(2)

        def run_load(client, table: str, prefix: str) -> None:
            try:
                client.query("BEGIN")
                # 两个连接先各自执行 SELECT 固定同一旧快照 S1
                client.query(f'SELECT count(*) FROM "public"."{table}"')
                ready.wait(timeout=5.0)
                # 随后各自走 temp stage -> COPY -> INSERT INTO main -> COMMIT
                ddl = client.query(
                    'CREATE TEMP TABLE "_stage" '
                    f'(LIKE "public"."{table}") ON COMMIT DROP')
                if ddl.errors:
                    errors.append((table, "ddl", ddl.error))
                    return
                client.send(b"Q", b'COPY "_stage" ("id", "v") FROM STDIN\x00')
                while True:
                    mtype, _body = client.read_message()
                    if mtype in (b"G", b"E"):
                        break
                if mtype != b"G":
                    errors.append((table, "copy_start", mtype))
                    return
                payload = "".join(
                    f"{prefix}-{i}\tval-{i}\n" for i in range(1, 201)
                ).encode("utf-8")
                client.send(b"d", payload)
                client.send(b"c")
                copy_reply = client.collect()
                if copy_reply.errors:
                    errors.append((table, "copy", copy_reply.error))
                    return
                ins = client.query(
                    f'INSERT INTO "public"."{table}" ("id", "v") '
                    'SELECT "id", "v" FROM "_stage" '
                    'ON CONFLICT ("id") DO UPDATE SET "v" = EXCLUDED."v"')
                if ins.errors:
                    errors.append((table, "insert", ins.error))
                    return
                commit = client.query("COMMIT")
                if commit.errors:
                    errors.append((table, "commit", commit.error))
            except Exception as exc:  # noqa: BLE001
                errors.append((table, "exc", repr(exc)))

        try:
            t1 = threading.Thread(target=run_load, args=(c1, "t1", "a"))
            t2 = threading.Thread(target=run_load, args=(c2, "t2", "b"))
            t1.start()
            t2.start()
            t1.join(timeout=15.0)
            t2.join(timeout=15.0)
            self.assertEqual(errors, [])
            self.assertEqual(
                self.client.query('SELECT count(*) FROM "public"."t1"').first_text(), "200")
            self.assertEqual(
                self.client.query('SELECT count(*) FROM "public"."t2"').first_text(), "200")
        finally:
            c1.terminate()
            c2.terminate()


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
