"""事务：BEGIN/COMMIT/ROLLBACK、失败事务 E、保存点与并发连接隔离。"""
from __future__ import annotations

import unittest

from .helper import PgTestServer


class TransactionTest(unittest.TestCase):
    def setUp(self) -> None:
        self.server = PgTestServer()
        self.client = self.server.connect()
        self.client.query("CREATE TABLE t(id INTEGER PRIMARY KEY, v TEXT)")

    def tearDown(self) -> None:
        self.client.terminate()
        self.server.stop()

    def test_begin_insert_commit(self) -> None:
        begin = self.client.query("BEGIN")
        self.assertEqual(begin.tags, ["BEGIN"])
        self.assertEqual(begin.ready, "T")
        insert = self.client.query("INSERT INTO t(v) VALUES ('a')")
        self.assertEqual(insert.tags, ["INSERT 0 1"])
        self.assertEqual(insert.ready, "T")
        visible = self.client.query("SELECT count(*) FROM t")
        self.assertEqual(visible.first_text(), "1")
        self.assertEqual(visible.ready, "T")
        commit = self.client.query("COMMIT")
        self.assertEqual(commit.tags, ["COMMIT"])
        self.assertEqual(commit.ready, "I")

    def test_rollback_discards_rows(self) -> None:
        self.client.query("BEGIN")
        self.client.query("INSERT INTO t(v) VALUES ('a')")
        rollback = self.client.query("ROLLBACK")
        self.assertEqual(rollback.tags, ["ROLLBACK"])
        self.assertEqual(rollback.ready, "I")
        self.assertEqual(
            self.client.query("SELECT count(*) FROM t").first_text(), "0")

    def test_failed_transaction_reports_e_and_25p02(self) -> None:
        self.client.query("BEGIN")
        failed = self.client.query("SELECT * FROM missing")
        self.assertEqual(failed.error.get("C"), "42P01")
        self.assertEqual(failed.ready, "E")
        blocked = self.client.query("INSERT INTO t(v) VALUES ('x')")
        self.assertEqual(blocked.error.get("C"), "25P02")
        self.assertEqual(blocked.ready, "E")
        rollback = self.client.query("ROLLBACK")
        self.assertEqual(rollback.ready, "I")
        self.assertEqual(
            self.client.query("SELECT count(*) FROM t").first_text(), "0")

    def test_commit_in_failed_transaction_rolls_back(self) -> None:
        self.client.query("BEGIN")
        self.client.query("SELECT * FROM missing")
        commit = self.client.query("COMMIT")
        self.assertEqual(commit.tags, ["ROLLBACK"])
        self.assertEqual(commit.ready, "I")

    def test_nested_begin_warns(self) -> None:
        self.client.query("BEGIN")
        nested = self.client.query("BEGIN")
        self.assertEqual(nested.tags, ["BEGIN"])
        self.assertEqual(nested.notice.get("C"), "25001")
        self.assertEqual(nested.ready, "T")
        self.client.query("ROLLBACK")

    def test_rollback_without_transaction_warns(self) -> None:
        reply = self.client.query("ROLLBACK")
        self.assertEqual(reply.tags, ["ROLLBACK"])
        self.assertEqual(reply.notice.get("C"), "25P01")
        self.assertEqual(reply.ready, "I")

    def test_savepoint_rollback_to(self) -> None:
        self.client.query("BEGIN")
        self.client.query("INSERT INTO t(v) VALUES ('a')")
        self.client.query("SAVEPOINT sp1")
        self.client.query("INSERT INTO t(v) VALUES ('b')")
        reply = self.client.query("ROLLBACK TO SAVEPOINT sp1")
        self.assertEqual(reply.tags, ["ROLLBACK"])
        self.assertEqual(reply.ready, "T")
        self.client.query("RELEASE SAVEPOINT sp1")
        self.client.query("COMMIT")
        names = self.client.query("SELECT v FROM t ORDER BY v").texts()
        self.assertEqual(names, [["a"]])

    def test_savepoint_recovers_failed_transaction(self) -> None:
        self.client.query("CREATE TABLE u(id INTEGER PRIMARY KEY, name TEXT UNIQUE)")
        self.client.query("BEGIN")
        self.client.query("SAVEPOINT sp")
        self.client.query("INSERT INTO u(name) VALUES ('a')")
        duplicate = self.client.query("INSERT INTO u(name) VALUES ('a')")
        self.assertEqual(duplicate.error.get("C"), "23505")
        self.assertEqual(duplicate.ready, "E")
        recover = self.client.query("ROLLBACK TO SAVEPOINT sp")
        self.assertEqual(recover.ready, "T")
        self.client.query("INSERT INTO u(name) VALUES ('b')")
        self.client.query("COMMIT")
        self.assertEqual(
            self.client.query("SELECT count(*) FROM u").first_text(), "1")

    def test_two_connections_do_not_see_uncommitted(self) -> None:
        other = self.server.connect()
        try:
            self.client.query("BEGIN")
            self.client.query("INSERT INTO t(v) VALUES ('uncommitted')")
            self.assertEqual(
                other.query("SELECT count(*) FROM t").first_text(), "0")
            self.client.query("COMMIT")
            self.assertEqual(
                other.query("SELECT count(*) FROM t").first_text(), "1")
        finally:
            other.terminate()

    def test_read_then_write_after_concurrent_commit_succeeds(self) -> None:
        """READ COMMITTED 下先读后写遇到其他连接提交，应自动刷新快照而非报 55P03。"""
        other = self.server.connect()
        try:
            self.client.query("BEGIN")
            self.assertEqual(
                self.client.query("SELECT count(*) FROM t").first_text(), "0")
            # 另一连接并发写入并提交，推进 WAL 快照
            other.query("INSERT INTO t(v) VALUES ('from-other')")
            # 同一 DEFERRED 事务随后写入，应成功而非立即撞上 SQLITE_BUSY
            inserted = self.client.query("INSERT INTO t(v) VALUES ('from-self')")
            self.assertEqual(inserted.errors, [])
            self.assertEqual(inserted.tags, ["INSERT 0 1"])
            self.client.query("COMMIT")
            rows = self.client.query("SELECT v FROM t ORDER BY v").texts()
            self.assertEqual(rows, [["from-other"], ["from-self"]])
        finally:
            other.terminate()

    def test_writer_wait_timeout_reports_55p03(self) -> None:
        """隐式写等待写锁超时应报 55P03，而不是 INTERNAL_ERROR。"""
        import tempfile, shutil
        from server.daemon import Server
        from server.pgwire.core import PgWireMiddleware
        from .helper import PgClient

        tmp = tempfile.mkdtemp(prefix="sqliteany_pg_lock_")
        mw = PgWireMiddleware({
            "data_dir": tmp, "port": 0, "bind": "127.0.0.1",
            "busy_timeout_ms": 100, "writer_wait_timeout_seconds": 0.15,
        })
        srv = Server(mw, bind="127.0.0.1", port=0)
        port = srv.start()
        try:
            c1 = PgClient("127.0.0.1", port)
            c2 = PgClient("127.0.0.1", port)
            c1.startup()
            c2.startup()
            try:
                c1.query("CREATE TABLE lock_t(id INTEGER PRIMARY KEY, v TEXT)")
                c1.query("BEGIN")
                c1.query("INSERT INTO lock_t(v) VALUES ('hold')")
                blocked = c2.query("INSERT INTO lock_t(v) VALUES ('wait')")
                self.assertEqual(blocked.error.get("C"), "55P03")
                c1.query("ROLLBACK")
                # 释放锁后应立即恢复可写
                ok = c2.query("INSERT INTO lock_t(v) VALUES ('after')")
                self.assertEqual(ok.tags, ["INSERT 0 1"])
            finally:
                c1.terminate()
                c2.terminate()
        finally:
            srv.shutdown()
            shutil.rmtree(tmp, ignore_errors=True)

    def test_concurrent_autocommit_writes_queue_cleanly(self) -> None:
        """多线程并发自动提交写入应通过按库写锁排队全部成功。"""
        import threading

        errors: list[object] = []

        def worker(worker_id: int) -> None:
            client = self.server.connect()
            try:
                for i in range(20):
                    reply = client.query(
                        f"INSERT INTO t(v) VALUES ('w{worker_id}-{i}')")
                    if reply.errors:
                        errors.append(reply.error)
                        return
            finally:
                client.terminate()

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=15.0)
        self.assertEqual(errors, [])
        self.assertEqual(
            self.client.query("SELECT count(*) FROM t").first_text(), "80")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
