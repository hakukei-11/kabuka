# test_export_data_failures.py

"""価格通信とLINEを模擬し、一時CSVだけで失敗ログ・継続動作を検証する。"""

import contextlib
import csv
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pandas as pd

import export_data

ANALYSIS_AT = "2026-12-02 01:00:00"
TICKERS = {"MRSH": "Marsh & McLennan", "AAPL": "Apple", "464A.T": "QPSホールディングス"}
COLUMNS = [
    "分析実行日時", "取引日", "銘柄コード", "銘柄名", "始値", "高値", "安値", "終値",
    "出来高", "前日比", "前日比率(%)", "RSI", "MACD", "Signal", "5MA", "10MA", "25MA",
    "ATR14", "20日高値", "20日安値", "25MAタッチ", "20日安値タッチ", "陽線",
    "終値位置(%)", "反発初動", "判定", "反発確度スコア",
]


def result(ticker):
    return {
        "分析実行日時": ANALYSIS_AT, "取引日": "2026-12-01",
        "銘柄コード": ticker, "銘柄名": TICKERS[ticker], "終値": 100.0,
        "出来高": 1000, "RSI": 40.0, "反発確度スコア": 60,
        "20日安値タッチ": False,
    }


class ExportFailureTests(unittest.TestCase):
    def export(self, outcomes, expected_error=None):
        original_to_csv = pd.DataFrame.to_csv
        output = io.StringIO()
        with tempfile.TemporaryDirectory(prefix="kabuka-export-failures-") as directory:
            path = Path(directory) / "test.csv"

            def write_csv(frame, requested_path, **kwargs):
                self.assertEqual(requested_path, "data/2026/12/data_20261202.csv")
                return original_to_csv(frame, path, **kwargs)

            with patch.object(export_data, "TICKERS", TICKERS), patch.object(
                export_data, "get_analysis_executed_at", return_value=ANALYSIS_AT
            ), patch.object(
                export_data, "analyze_ticker", side_effect=outcomes
            ) as analyze, patch.object(
                export_data.os, "makedirs"
            ), patch.object(
                pd.DataFrame, "to_csv", autospec=True, side_effect=write_csv
            ) as saving, patch.object(
                export_data, "send_line"
            ) as notifying, patch.object(
                export_data.requests, "post", side_effect=AssertionError("Live LINE is forbidden")
            ), contextlib.redirect_stdout(output):
                if expected_error is not None:
                    with self.assertRaisesRegex(RuntimeError, expected_error):
                        export_data.main()
                else:
                    export_data.main()
            rows, columns = [], []
            if path.exists():
                raw = path.read_bytes()
                self.assertTrue(raw.startswith(b"\xef\xbb\xbf"))
                reader = csv.DictReader(io.StringIO(raw.decode("utf-8-sig")))
                columns = reader.fieldnames
                rows = list(reader)
        return output.getvalue(), rows, columns, analyze, saving, notifying

    def test_partial_failure_logs_identity_and_continues_with_unchanged_schema(self):
        first, last = result("MRSH"), result("464A.T")
        log, rows, columns, analyze, saving, notifying = self.export([
            (first, None), (None, None), (last, None),
        ])
        self.assertIn("WARNING: データ取得・分析失敗: AAPL (Apple)", log)
        self.assertIn("分析対象銘柄数: 3, 分析成功銘柄数: 2, 分析失敗銘柄数: 1", log)
        self.assertIn("失敗した銘柄コードと名称:\n- AAPL (Apple)", log)
        self.assertEqual([row["銘柄コード"] for row in rows], ["MRSH", "464A.T"])
        self.assertEqual(columns, COLUMNS)
        self.assertEqual(analyze.call_count, 3)
        self.assertEqual(saving.call_count, 1)
        expected_message = (
            "株価分析CSVを保存しました。\n"
            "ファイル: data/2026/12/data_20261202.csv\n"
            f"分析実行日時: {ANALYSIS_AT}\n\n"
            + export_data.build_validated_candidates_message([first, last], "2026-12-01")
        )
        notifying.assert_called_once_with(expected_message)

    def test_all_failure_keeps_original_exception_without_csv_or_notification(self):
        log, rows, _, analyze, saving, notifying = self.export(
            [(None, None)] * 3, "保存対象となる分析結果がありません。"
        )
        self.assertIn("分析対象銘柄数: 3, 分析成功銘柄数: 0, 分析失敗銘柄数: 3", log)
        for code, name in TICKERS.items():
            self.assertIn(f"WARNING: データ取得・分析失敗: {code} ({name})", log)
        self.assertEqual(analyze.call_count, 3)
        self.assertEqual(rows, [])
        saving.assert_not_called()
        notifying.assert_not_called()

    def test_all_success_has_summary_without_failure_warning(self):
        log, rows, _, _, saving, notifying = self.export([
            (result(code), None) for code in TICKERS
        ])
        self.assertIn("分析対象銘柄数: 3, 分析成功銘柄数: 3, 分析失敗銘柄数: 0", log)
        self.assertNotIn("WARNING:", log)
        self.assertNotIn("失敗した銘柄コードと名称:", log)
        self.assertEqual(len(rows), 3)
        self.assertEqual(saving.call_count, 1)
        self.assertEqual(notifying.call_count, 1)

    def test_unexpected_exception_is_not_silently_swallowed(self):
        _, rows, _, analyze, saving, notifying = self.export(
            [RuntimeError("unexpected analysis failure")], "unexpected analysis failure"
        )
        self.assertEqual(analyze.call_count, 1)
        self.assertEqual(rows, [])
        saving.assert_not_called()
        notifying.assert_not_called()


if __name__ == "__main__":
    unittest.main()
