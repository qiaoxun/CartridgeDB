from __future__ import annotations

import datetime as dt
import sqlite3
import unittest
from unittest import mock

from server.doris.session import DorisSession


class DorisDateTimeTest(unittest.TestCase):
    def make_session(self, timezone_offset: str = "+08:00") -> DorisSession:
        return DorisSession(
            sqlite3.connect(":memory:", isolation_level=None),
            timezone_offset=timezone_offset,
        )

    def test_now_and_current_timestamp_are_statement_stable(self) -> None:
        session = self.make_session()
        first = dt.datetime(2026, 7, 2, 0, 41, 41, tzinfo=dt.timezone.utc)
        second = dt.datetime(2026, 7, 2, 0, 41, 42, tzinfo=dt.timezone.utc)
        try:
            with mock.patch("server.doris.session._utc_now", side_effect=[first, second]):
                result = session.execute(
                    "SELECT NOW(), NOW(), CURRENT_TIMESTAMP(), CURRENT_TIMESTAMP")
                self.assertEqual(result.rows, [(
                    "2026-07-02 08:41:41", "2026-07-02 08:41:41",
                    "2026-07-02 08:41:41", "2026-07-02 08:41:41",
                )])
                self.assertEqual(session.execute("SELECT NOW()").rows,
                                 [("2026-07-02 08:41:42",)])
        finally:
            session.close()

    def test_now_is_stable_across_rows_in_one_statement(self) -> None:
        session = self.make_session()
        try:
            session.execute("CREATE DATABASE analytics")
            session.use_database("analytics")
            session.execute(
                "CREATE TABLE samples (value INT) DUPLICATE KEY(value)")
            session.execute("INSERT INTO samples VALUES (1), (2), (3)")
            result = session.execute("SELECT NOW() FROM samples")
            self.assertEqual(len({row[0] for row in result.rows}), 1)
        finally:
            session.close()

    def test_from_unixtime_uses_configured_offset_and_mysql_format(self) -> None:
        session = self.make_session()
        try:
            result = session.execute(
                "SELECT FROM_UNIXTIME(0), FROM_UNIXTIME(-1), FROM_UNIXTIME(0.5), "
                "FROM_UNIXTIME(0, '%Y-%m-%d %H:%i:%s'), "
                "FROM_UNIXTIME(2147483647)")
            self.assertEqual(result.rows, [(
                "1970-01-01 08:00:00", "1970-01-01 07:59:59",
                "1970-01-01 08:00:00.500000", "1970-01-01 08:00:00",
                "2038-01-19 11:14:07",
            )])
            self.assertEqual(session.execute(
                "SELECT FROM_UNIXTIME(?, ?)",
                parameters=(0, b"%Y-%m-%d %H:%i:%s")).rows,
                [("1970-01-01 08:00:00",)])
        finally:
            session.close()

    def test_timezone_offset_is_explicit_validated_and_applies_to_epoch(self) -> None:
        session = self.make_session("-05:30")
        try:
            self.assertEqual(session.execute("SELECT FROM_UNIXTIME(0)").rows,
                             [("1969-12-31 18:30:00",)])
            with mock.patch("server.doris.session._utc_now", return_value=dt.datetime(
                    2026, 7, 2, 0, 41, 41, tzinfo=dt.timezone.utc)):
                self.assertEqual(session.execute("SELECT NOW()").rows,
                                 [("2026-07-01 19:11:41",)])
        finally:
            session.close()
        for invalid in ("Asia/Shanghai", "+14:01", "0800"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.make_session(invalid)

    def test_timestamp_diff_and_add_support_usl_units_and_calendar_edges(self) -> None:
        session = self.make_session()
        try:
            result = session.execute(
                "SELECT TIMESTAMPDIFF(SECOND, '1970-01-01 00:00:00', "
                "'1970-01-01 00:00:02'), "
                "TIMESTAMPDIFF(MINUTE, '2024-01-01 00:00:00', "
                "'2024-01-01 00:02:59'), "
                "TIMESTAMPDIFF(QUARTER, '2024-01-01', '2024-10-01'), "
                "TIMESTAMPDIFF(MONTH, '2024-01-31', '2024-02-28'), "
                "TIMESTAMPADD(MONTH, 1, '2024-01-31 12:30:00'), "
                "TIMESTAMPADD(QUARTER, -1, '2024-04-30 12:30:00'), "
                "TIMESTAMPADD(WEEK, 1, '2024-02-25 00:00:00'), "
                "TIMESTAMPADD(DAY, -1, '2024-03-01'), "
                "TIMESTAMPADD(HOUR, 1, '2024-02-29 23:30:00'), "
                "TIMESTAMPADD(MINUTE, -1, '2024-01-01 00:00:00'), "
                "TIMESTAMPADD(SECOND, 1, '2023-12-31 23:59:59')")
            self.assertEqual(result.rows, [(2, 2, 3, 0,
                "2024-02-29 12:30:00", "2024-01-30 12:30:00",
                "2024-03-03 00:00:00", "2024-02-29 00:00:00",
                "2024-03-01 00:30:00", "2023-12-31 23:59:00",
                "2024-01-01 00:00:00")])
        finally:
            session.close()

    def test_timestamp_diff_uses_exact_integer_arithmetic_for_large_dates(self) -> None:
        session = self.make_session()
        try:
            self.assertEqual(session.execute(
                "SELECT TIMESTAMPDIFF(SECOND, '1000-01-01 00:00:00', "
                "'2024-01-01 00:00:00.999999')").rows,
                [(32_314_291_200,)])
        finally:
            session.close()

    def test_date_trunc_uses_doris_value_then_unit_order(self) -> None:
        session = self.make_session()
        try:
            result = session.execute(
                "SELECT DATE_TRUNC('2024-05-19 12:34:56', 'quarter'), "
                "DATE_TRUNC('2024-05-19 12:34:56', 'week'), "
                "DATE_TRUNC('2024-05-19 12:34:56', 'minute')")
            self.assertEqual(result.rows, [("2024-04-01 00:00:00",
                "2024-05-13 00:00:00", "2024-05-19 12:34:00")])
        finally:
            session.close()

    def test_timestamp_add_preserves_input_fractional_seconds(self) -> None:
        session = self.make_session()
        try:
            self.assertEqual(session.execute(
                "SELECT TIMESTAMPADD(SECOND, 1, '2024-01-01 00:00:00.500000')"
            ).rows, [("2024-01-01 00:00:01.500000",)])
        finally:
            session.close()

    def test_negative_timestamp_diff_truncates_toward_zero_and_months_symmetrically(self) -> None:
        session = self.make_session()
        try:
            self.assertEqual(session.execute(
                "SELECT TIMESTAMPDIFF(MINUTE, '2024-01-01 00:02:59', "
                "'2024-01-01 00:00:00'), "
                "TIMESTAMPDIFF(MONTH, '2024-02-28', '2024-01-31'), "
                "TIMESTAMPDIFF(MONTH, '2024-01-31', '2024-02-28')").rows,
                [(-2, 0, 0)])
        finally:
            session.close()

    def test_null_invalid_and_out_of_range_arguments_return_null(self) -> None:
        session = self.make_session()
        try:
            result = session.execute(
                "SELECT FROM_UNIXTIME(), FROM_UNIXTIME(NULL), FROM_UNIXTIME('bad'), "
                "FROM_UNIXTIME(1, '%Q'), "
                "TIMESTAMPDIFF(SECOND, NULL, '2024-01-01'), "
                "TIMESTAMPDIFF(BOGUS, '2024-01-01', '2024-01-02'), "
                "TIMESTAMPADD(DAY, 'bad', '2024-01-01'), "
                "DATE_TRUNC('not-a-date', 'day'), "
                "DATE_TRUNC('2024-01-01', 'bogus'), "
                "FROM_UNIXTIME(1e100)")
            self.assertEqual(result.rows, [(None,) * 10])
        finally:
            session.close()

    def test_timestamp_add_and_diff_propagate_null(self) -> None:
        session = self.make_session()
        try:
            self.assertEqual(session.execute(
                "SELECT TIMESTAMPADD(DAY, 1, NULL), "
                "TIMESTAMPDIFF(DAY, '2024-01-01', NULL)").rows,
                [(None, None)])
        finally:
            session.close()

    def test_unix_timestamp_matches_now_across_offsets_and_is_statement_stable(self) -> None:
        fixed_first = dt.datetime(2026, 7, 2, 0, 41, 41, 750_000, tzinfo=dt.timezone.utc)
        fixed_second = dt.datetime(2026, 7, 2, 0, 41, 45, tzinfo=dt.timezone.utc)
        expected_first = int(fixed_first.timestamp())
        expected_second = int(fixed_second.timestamp())
        for offset in ("+08:00", "+00:00", "-05:30"):
            with self.subTest(offset=offset):
                session = self.make_session(offset)
                try:
                    with mock.patch("server.doris.session._utc_now",
                                    side_effect=[fixed_first, fixed_second]):
                        result = session.execute(
                            "SELECT UNIX_TIMESTAMP(), UNIX_TIMESTAMP(), "
                            "UNIX_TIMESTAMP(NOW()), UNIX_TIMESTAMP('1970-01-01 00:00:00')")
                        tz = dt.timezone(dt.timedelta(
                            hours=int(offset[1:3]) * (1 if offset[0] == "+" else -1),
                            minutes=int(offset[4:6]) * (1 if offset[0] == "+" else -1)))
                        epoch_wall = int(dt.datetime(1970, 1, 1, 0, 0, 0, tzinfo=tz).timestamp())
                        self.assertEqual(result.rows, [(
                            expected_first, expected_first, expected_first, epoch_wall)])
                        self.assertEqual(
                            session.execute("SELECT UNIX_TIMESTAMP()").rows,
                            [(expected_second,)])
                finally:
                    session.close()

    def test_unix_timestamp_null_invalid_out_of_range_and_extra_args(self) -> None:
        session = self.make_session()
        try:
            result = session.execute(
                "SELECT UNIX_TIMESTAMP(NULL), UNIX_TIMESTAMP('not-a-date'), "
                "UNIX_TIMESTAMP(''), UNIX_TIMESTAMP(1e100), "
                "UNIX_TIMESTAMP('2024-01-01', '%Y-%m-%d')")
            self.assertEqual(result.rows, [(None, None, None, None, None)])
        finally:
            session.close()

    def test_year_extracts_from_date_datetime_and_returns_null_on_invalid(self) -> None:
        session = self.make_session()
        try:
            result = session.execute(
                "SELECT YEAR('2024-05-19'), YEAR('2025-12-31 23:59:59'), "
                "YEAR('2026-01-01T00:00:00Z'), YEAR(NULL), YEAR('not-a-date')")
            self.assertEqual(result.rows, [(2024, 2025, 2026, None, None)])
        finally:
            session.close()

    def test_cast_as_datetime_and_date_preserves_full_value(self) -> None:
        session = self.make_session()
        try:
            result = session.execute(
                "SELECT CAST('2026-06-17T09:11:15.242+00:00' AS DATETIME), "
                "CAST('2026-12-25 06:59:48.547086+00' AS DATETIMEV2(6)), "
                "CAST('2026-06-17T09:11:15.242+00:00' AS DATE), "
                "CAST(CAST('2026-06-17T09:11:15Z' AS DATETIME) AS DATE), "
                "CAST(NULL AS DATETIME), CAST('not-a-date' AS DATETIME)")
            self.assertEqual(result.rows, [(
                "2026-06-17 17:11:15.242000",
                "2026-12-25 14:59:48.547086",
                "2026-06-17",
                "2026-06-17",
                None,
                None,
            )])
        finally:
            session.close()


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
