from __future__ import annotations

import datetime as dt
import sqlite3
import unittest
from unittest import mock

from server.doris.session import DorisError, DorisSession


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

    def test_cast_as_datetime_rounds_seconds_and_datetimev2_keeps_scale(self) -> None:
        # 实测（r3 cd_frac_dt/cd_frac_dt3）：AS DATETIME 舍入到秒，
        # DATETIMEV2(6) 保留 6 位小数；偏移字面量换算到会话时区。
        session = self.make_session()
        try:
            result = session.execute(
                "SELECT CAST('2026-06-17T09:11:15.242+00:00' AS DATETIME), "
                "CAST('2026-12-25 06:59:48.547086+00' AS DATETIMEV2(6)), "
                "CAST('2026-06-17T09:11:15.242+00:00' AS DATE), "
                "CAST(CAST('2026-06-17T09:11:15Z' AS DATETIME) AS DATE), "
                "CAST(NULL AS DATETIME), CAST('not-a-date' AS DATETIME)")
            self.assertEqual(result.rows, [(
                "2026-06-17 17:11:15",
                "2026-12-25 14:59:48.547086",
                "2026-06-17",
                "2026-06-17",
                None,
                None,
            )])
        finally:
            session.close()


    # ------------------------------------------------ D-b2 E2: INTERVAL 日期运算
    def test_e2_interval_function_forms_match_doris(self) -> None:
        # 期望值以真实 Doris 4.1.5 协议原始文本实测（mgr_wire 30 例 SAME，
        # 会话 +08:00）。MONTH/YEAR/QUARTER 月末钳制；WEEK = 7 DAY；
        # HOUR/MINUTE/SECOND 提升 DATETIME；DATE 输入 + DAY 及以上结果
        # 为 DATE 文本。
        session = self.make_session()
        cases = [
            ("SELECT DATE_ADD('2024-01-31', INTERVAL 1 DAY)", "2024-02-01"),
            ("SELECT DATE_ADD('2024-01-31', INTERVAL 1 MONTH)", "2024-02-29"),
            ("SELECT DATE_ADD('2024-01-31', INTERVAL 1 YEAR)", "2025-01-31"),
            ("SELECT DATE_ADD('2024-01-31', INTERVAL -1 DAY)",
             "2024-01-30"),
            ("SELECT DATE_ADD('2024-01-31', INTERVAL 1 WEEK)",
             "2024-02-07"),
            ("SELECT DATE_ADD('2024-01-31', INTERVAL 1 QUARTER)",
             "2024-04-30"),
            ("SELECT DATE_SUB('2024-01-31', INTERVAL 1 DAY)",
             "2024-01-30"),
            ("SELECT DATE_ADD('2024-01-31', INTERVAL 1 HOUR)",
             "2024-01-31 01:00:00"),
            ("SELECT DATE_ADD('2024-01-31', INTERVAL 90 MINUTE)",
             "2024-01-31 01:30:00"),
            ("SELECT DATE_ADD('2024-01-31', INTERVAL 1 SECOND)",
             "2024-01-31 00:00:01"),
            ("SELECT DATE_ADD('2024-01-31 10:20:30', INTERVAL 1 HOUR)",
             "2024-01-31 11:20:30"),
            ("SELECT DATE_SUB('2024-03-31', INTERVAL 1 MONTH)",
             "2024-02-29"),
            ("SELECT DATE_ADD('2024-02-29', INTERVAL 1 YEAR)",
             "2025-02-28"),
            ("SELECT years_add('2024-01-31', 1)", "2025-01-31"),
            ("SELECT months_sub('2024-03-31', 1)", "2024-02-29"),
            ("SELECT days_add('2024-01-31', 1)", "2024-02-01"),
            ("SELECT hours_sub('2024-01-31 10:20:30', 2)",
             "2024-01-31 08:20:30"),
            ("SELECT date_add('2024-01-31', 1)", "2024-02-01"),
        ]
        for sql, expected in cases:
            self.assertEqual(session.execute(sql).rows, [(expected,)], sql)

    def test_e2_interval_operator_and_chaining(self) -> None:
        session = self.make_session()
        self.assertEqual(session.execute(
            "SELECT '2024-01-31' + INTERVAL 1 MONTH").rows,
            [("2024-02-29",)])
        self.assertEqual(session.execute(
            "SELECT '2024-01-31' - INTERVAL 1 DAY").rows,
            [("2024-01-30",)])
        self.assertEqual(session.execute(
            "SELECT '2024-01-31 10:20:30' - INTERVAL 1 SECOND").rows,
            [("2024-01-31 10:20:29",)])
        self.assertEqual(session.execute(
            "SELECT DATE_ADD('2024-01-31', INTERVAL 1 MONTH) "
            "+ INTERVAL 1 MONTH").rows, [("2024-03-29",)])

    def test_e2_interval_boundaries_match_doris(self) -> None:
        # 边界：小数截断、'1' 文本数量、0/NULL/'abc'/超 int32 数量 NULL、
        # 超范围报 1105 out of range、MICROSECOND 报 1105 不支持单位、
        # 三参报 3 arguments、int 基座 DATETIME、跨年/小数秒。
        session = self.make_session()
        cases = [
            ("SELECT DATE_ADD('2024-01-31', INTERVAL 1.5 DAY)",
             "2024-02-01"),
            ("SELECT DATE_ADD('2024-01-31', INTERVAL '1' DAY)",
             "2024-02-01"),
            ("SELECT DATE_ADD('2024-01-31', INTERVAL 0 DAY)",
             "2024-01-31"),
            ("SELECT DATE_ADD('2024-01-31', INTERVAL NULL DAY)", None),
            ("SELECT DATE_ADD('2024-01-31', INTERVAL 'abc' DAY)", None),
            ("SELECT DATE_ADD('2024-01-31', INTERVAL 999999999999 DAY)",
             None),
            ("SELECT DATE_ADD('bad', INTERVAL 1 DAY)", None),
            ("SELECT DATE_ADD(NULL, INTERVAL 1 DAY)", None),
            ("SELECT DATE_ADD('2024-01-31', 1)", "2024-02-01"),
            ("SELECT DATE_ADD(20240131, INTERVAL 1 DAY)",
             "2024-02-01 00:00:00"),
            ("SELECT DATE_ADD('2024-12-31 23:59:59', INTERVAL 1 SECOND)",
             "2025-01-01 00:00:00"),
            ("SELECT DATE_ADD('2024-01-31 10:20:30.5', INTERVAL 1 SECOND)",
             "2024-01-31 10:20:31.5"),
            ("SELECT DATEDIFF('2024-01-31', '2024-01-01')", 30),
            ("SELECT DATEDIFF('2024-01-01', '2024-01-31')", -30),
            ("SELECT DATEDIFF('2024-01-31 05:00:00', '2024-01-01')", 30),
            ("SELECT DATEDIFF('bad', '2024-01-01')", None),
            ("SELECT TIMESTAMPDIFF(DAY, '2024-01-01', '2024-01-31')", 30),
        ]
        for sql, expected in cases:
            result = session.execute(sql)
            value = result.rows[0][0]
            if expected is None:
                self.assertIsNone(value, sql)
            else:
                self.assertEqual(value, expected, sql)
        with self.assertRaises(DorisError) as raised:
            session.execute("SELECT DATE_ADD('2024-01-31', "
                            "INTERVAL 9999999 DAY)")
        self.assertEqual(
            raised.exception.message,
            "Operation day_add of 2024-01-31, 9999999 out of range")
        self.assertEqual(raised.exception.code, 1105)
        with self.assertRaises(DorisError) as raised:
            session.execute("SELECT DATE_ADD('2024-01-31', "
                            "INTERVAL 1 MICROSECOND)")
        self.assertEqual(
            raised.exception.message,
            "Unsupported time stamp add time unit: MICROSECOND, "
            "supported time unit: YEAR/QUARTER/MONTH/WEEK/DAY/HOUR/"
            "MINUTE/SECOND")
        self.assertEqual(raised.exception.code, 1105)
        with self.assertRaises(DorisError) as raised:
            session.execute("SELECT DATE_ADD('2024-01-31', INTERVAL 1 DAY, "
                            "INTERVAL 1 DAY)")
        self.assertEqual(
            raised.exception.message,
            "Can not found function 'DATE_ADD' with 3 arguments")
        self.assertEqual(raised.exception.code, 1105)

    def test_e2_interval_parameters_keep_order_and_labels(self) -> None:
        # `?` 数量与次序不变；投影列标签保持原文；DATE 声明（类型码 10）。
        session = self.make_session()
        result = session.execute("SELECT DATE_ADD(?, INTERVAL ? DAY)",
                                 parameters=["2024-01-31", 1])
        self.assertEqual(result.rows, [("2024-02-01",)])
        self.assertEqual(result.columns,
                         ["DATE_ADD(?, INTERVAL ? DAY)"])
        result = session.execute(
            "SELECT DATE_ADD(dt, INTERVAL 1 DAY) FROM "
            "(SELECT CAST('2024-01-31' AS DATE) AS dt) t")
        self.assertEqual(result.rows, [("2024-02-01",)])
        # D-b3 Y5：类型码（真实 DATE(10)/DATETIME(12)）归入已知差异——
        # 声明 DATE/DATETIME 会让二进制协议按类型编码截断值
        # （'…10:20:31.5' -> '…10:20:31'），值优先。
        self.assertIsNone(result.column_types[0])
        result = session.execute(
            "SELECT DATE_ADD(dt, INTERVAL 1 HOUR) FROM "
            "(SELECT CAST('2024-01-31' AS DATE) AS dt) t")
        self.assertEqual(result.rows, [("2024-01-31 01:00:00",)])


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
