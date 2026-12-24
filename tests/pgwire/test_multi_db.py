"""Opt-in multi-database routing and multi-user authentication for pgwire."""
from __future__ import annotations

import os
import tempfile
import unittest

from server.config import _coerce_option
from server.pgwire.core import PgWireMiddleware

from .helper import PgTestServer


class MultiDbConfigCoercionTest(unittest.TestCase):
    def test_config_coerces_databases_and_users(self) -> None:
        self.assertEqual(
            _coerce_option("pgwire", "databases", "bi_semantic_dw, usl-web"),
            ["bi_semantic_dw", "usl-web"],
        )
        self.assertEqual(
            _coerce_option("pgwire", "databases", ["a", "b"]),
            ["a", "b"],
        )
        users = {"postgres": {"password": "pw", "databases": ["a"]}}
        self.assertEqual(_coerce_option("pgwire", "users", users), users)
        with self.assertRaises(ValueError):
            _coerce_option("pgwire", "users", "postgres:pw")


class MultiDbValidationTest(unittest.TestCase):
    def test_rejects_path_traversal_and_invalid_names(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            for bad in ("../escape", "a/b", "a\\b", "has.dot", ""):
                if not bad:
                    continue
                with self.assertRaises(ValueError):
                    PgWireMiddleware({"data_dir": tmp, "databases": [bad]})

    def test_rejects_invalid_user_entries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                PgWireMiddleware({"data_dir": tmp, "users": {"etl": ""}})
            with self.assertRaises(ValueError):
                PgWireMiddleware({
                    "data_dir": tmp,
                    "users": {"etl": {"password": "pw", "databases": []}},
                })


class MultiDbIsolationAndAuthTest(unittest.TestCase):
    def setUp(self) -> None:
        self.server = PgTestServer(
            database="bi_semantic_dw",
            databases=["bi_semantic_dw", "usl-web", "etl_metadata", "ootb_catalog"],
            users={
                "postgres": {
                    "password": "pg-pw",
                    "databases": ["bi_semantic_dw", "usl-web", "etl_metadata", "ootb_catalog"],
                },
                "etl": {"password": "etl-pw", "databases": ["etl_metadata"]},
                "ootb": "ootb-pw",
            },
        )

    def tearDown(self) -> None:
        self.server.stop()

    def test_databases_are_isolated_sqlite_files_including_hyphen(self) -> None:
        self.assertTrue(os.path.isfile(os.path.join(self.server.middleware.db_dir, "usl-web.db")))
        self.assertTrue(os.path.isfile(os.path.join(self.server.middleware.db_dir, "etl_metadata.db")))

        c_web = self.server.connect_raw(user="postgres", database="usl-web")
        c_etl = self.server.connect_raw(user="etl", database="etl_metadata")
        try:
            self.assertEqual(c_web.startup(password="pg-pw").ready, "I")
            self.assertEqual(c_etl.startup(password="etl-pw").ready, "I")
            self.assertEqual(c_web.query("SELECT current_database()").first_text(), "usl-web")
            self.assertEqual(c_etl.query("SELECT current_database()").first_text(), "etl_metadata")

            c_web.query("CREATE TABLE items(id INTEGER PRIMARY KEY, v TEXT)")
            c_web.query("INSERT INTO items VALUES (1, 'from-web')")
            c_etl.query("CREATE TABLE items(id INTEGER PRIMARY KEY, v TEXT)")
            c_etl.query("INSERT INTO items VALUES (1, 'from-etl')")

            self.assertEqual(c_web.query("SELECT v FROM items").first_text(), "from-web")
            self.assertEqual(c_etl.query("SELECT v FROM items").first_text(), "from-etl")
        finally:
            c_web.terminate()
            c_etl.terminate()

    def test_user_db_permissions_and_unknown_db_errors(self) -> None:
        c_denied = self.server.connect_raw(user="etl", database="usl-web")
        try:
            reply = c_denied.startup(password="etl-pw")
            self.assertEqual(reply.error.get("C"), "42501")
            self.assertEqual(reply.ready, "CLOSED")
        finally:
            c_denied.close()

        c_bad_pw = self.server.connect_raw(user="etl", database="etl_metadata")
        try:
            reply = c_bad_pw.startup(password="wrong")
            self.assertEqual(reply.error.get("C"), "28P01")
            self.assertEqual(reply.ready, "CLOSED")
        finally:
            c_bad_pw.close()

        c_missing = self.server.connect_raw(user="postgres", database="no_such_db")
        try:
            reply = c_missing.startup(password="pg-pw")
            self.assertEqual(reply.error.get("C"), "3D000")
            self.assertEqual(reply.ready, "CLOSED")
        finally:
            c_missing.close()

        # String-shorthand user can access any configured DB.
        c_ootb = self.server.connect_raw(user="ootb", database="ootb_catalog")
        try:
            self.assertEqual(c_ootb.startup(password="ootb-pw").ready, "I")
            self.assertEqual(c_ootb.query("SELECT current_user").first_text(), "ootb")
        finally:
            c_ootb.terminate()


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
