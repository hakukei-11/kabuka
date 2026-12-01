# test_validate_tickers.py

"""公式銘柄マスター検証の標準ライブラリだけを使う単体テスト。

本番通信・CSV生成・LINE通知を実行しない。
略称JSONはschema_version付きの、厳密な三つ組オブジェクト配列を使う。
"""

import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import urllib.error
import xml.etree.ElementTree as ET
import zipfile


import validate_tickers as validator

MAIN_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
DOC_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"


def xlsx_fixture(records=None, *, header=True, worksheet="worksheets/tickers.xml"):
    """B/D/Fの疎な列、共有文字列、inline文字列、空欄を持つ小さなXLSX。"""
    if records is None:
        records = [("6674", "ジーエス・ユアサ コーポレーション", "shared")]

    def tag(name):
        return "{" + MAIN_NS + "}" + name

    sst = ET.Element(tag("sst"))
    strings = []

    def shared(value, phonetic=False):
        position = len(strings)
        strings.append(value)
        item = ET.SubElement(sst, tag("si"))
        if phonetic:
            rich = ET.SubElement(item, tag("r"))
            ET.SubElement(rich, tag("t")).text = value
            reading = ET.SubElement(item, tag("rPh"), {"sb": "0", "eb": "1"})
            ET.SubElement(reading, tag("t")).text = "ヨミガナヲシャメイニマゼナイ"
        else:
            ET.SubElement(item, tag("t")).text = value
        return str(position)

    def cell(row, position, value, mode="inline", phonetic=False):
        item = ET.SubElement(row, tag("c"), {"r": position})
        if value is None:
            return
        if mode == "numeric":
            ET.SubElement(item, tag("v")).text = value
        elif mode == "shared":
            item.set("t", "s")
            ET.SubElement(item, tag("v")).text = shared(value, phonetic)
        else:
            item.set("t", "inlineStr")
            inline = ET.SubElement(item, tag("is"))
            ET.SubElement(inline, tag("t")).text = value

    sheet = ET.Element(tag("worksheet"))
    data = ET.SubElement(sheet, tag("sheetData"))
    if header:
        row = ET.SubElement(data, tag("row"), {"r": "1"})
        cell(row, "A1", None)
        cell(row, "B1", "コード", "shared")
        cell(row, "C1", None)
        cell(row, "D1", "銘柄名", "shared")
        cell(row, "F1", "市場・商品区分", "shared")
    for number, (code, name, mode) in enumerate(records, 2):
        row = ET.SubElement(data, tag("row"), {"r": str(number)})
        code_mode = "numeric" if code.isdecimal() else "inline"
        cell(row, "B" + str(number), code, code_mode)
        cell(row, "C" + str(number), None)
        cell(row, "D" + str(number), name, mode, phonetic=(mode == "shared"))
        cell(row, "F" + str(number), "プライム（内国株式）", "inline")

    workbook = ET.Element(tag("workbook"))
    sheets = ET.SubElement(workbook, tag("sheets"))
    ET.SubElement(sheets, tag("sheet"), {
        "name": "東証上場銘柄一覧", "sheetId": "1", "{" + DOC_REL_NS + "}id": "rId7"
    })
    relationships = ET.Element("{" + REL_NS + "}Relationships")
    ET.SubElement(relationships, "{" + REL_NS + "}Relationship", {
        "Id": "rId7", "Target": worksheet,
        "Type": DOC_REL_NS + "/worksheet"
    })
    ET.SubElement(relationships, "{" + REL_NS + "}Relationship", {
        "Id": "rId8", "Target": "sharedStrings.xml",
        "Type": DOC_REL_NS + "/sharedStrings"
    })
    content_types = (
        '<?xml version="1.0"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '</Types>'
    )
    package_relationships = (
        '<Relationships xmlns="' + REL_NS + '">'
        '<Relationship Id="rId1" Type="' + DOC_REL_NS + '/officeDocument" '
        'Target="xl/workbook.xml"/></Relationships>'
    )
    payload = io.BytesIO()
    with zipfile.ZipFile(payload, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", content_types)
        archive.writestr("_rels/.rels", package_relationships)
        archive.writestr("xl/workbook.xml", ET.tostring(workbook, encoding="utf-8"))
        archive.writestr("xl/_rels/workbook.xml.rels", ET.tostring(relationships, encoding="utf-8"))
        archive.writestr("xl/" + worksheet, ET.tostring(sheet, encoding="utf-8"))
        archive.writestr("xl/sharedStrings.xml", ET.tostring(sst, encoding="utf-8"))
    return payload.getvalue()


def sec_fixture(records=None):
    if records is None:
        records = [("BRK.B", "BERKSHIRE HATHAWAY INC"), ("MRSH", "Marsh & McLennan Companies, Inc.")]
    return json.dumps({str(i): {"cik_str": i + 1, "ticker": code, "title": title}
                       for i, (code, title) in enumerate(records)}).encode("utf-8")


class FakeResponse(io.BytesIO):
    headers = {"Content-Type": "application/octet-stream"}
    status = 200

    def getcode(self):
        return self.status


class NormalizationTests(unittest.TestCase):
    def test_us_share_class_separator(self):
        self.assertEqual(validator.normalize_ticker("BRK.B"), "BRK-B")
        self.assertEqual(validator.normalize_ticker("BRK-B"), "BRK-B")

    def test_japanese_suffix_is_not_a_share_class_separator(self):
        self.assertEqual(validator.normalize_ticker("6674.T"), "6674.T")
        self.assertEqual(validator.normalize_ticker("464A.T"), "464A.T")

    def test_case_and_surrounding_whitespace_are_not_silently_corrected(self):
        for value in ["  BRK.B  ", "brk.b", "464a.t"]:
            with self.subTest(value=value), self.assertRaises(ValueError):
                validator.normalize_ticker(value)

    def test_names_only_apply_nfkc_whitespace_and_case(self):
        self.assertEqual(validator.normalize_name(" ＩＢＭ\t\n"), "ibm")
        self.assertEqual(validator.normalize_name("ＧＳ　ユアサ"), "gsユアサ")
        self.assertNotEqual(validator.normalize_name("GSユアサ"), validator.normalize_name("ジャパンディスプレイ"))


class ConfigTests(unittest.TestCase):
    def load(self, source):
        with tempfile.TemporaryDirectory(prefix="kabuka-ticker-config-") as directory:
            path = Path(directory) / "tickers.py"
            path.write_text(source, encoding="utf-8")
            return validator.load_tickers(path)

    def test_literal_dictionary_loads_without_import_side_effects(self):
        self.assertEqual(self.load('# tickers.py\nraise RuntimeError("do not execute")\nTICKERS = {"464A.T": "QPSホールディングス"}\n'),
                         {"464A.T": "QPSホールディングス"})

    def test_duplicate_keys_are_not_silently_overwritten(self):
        with self.assertRaises(ValueError):
            self.load('TICKERS = {"6674.T": "first", "6674.T": "second"}\n')

    def test_missing_tickers_assignment_is_an_error(self):
        with self.assertRaises(ValueError):
            self.load('OTHER = {"MRSH": "Marsh"}\n')

    def test_empty_tickers_is_an_error(self):
        with self.assertRaises(ValueError):
            self.load('TICKERS = {}\n')

    def test_non_literal_value_is_not_executed(self):
        with self.assertRaises(ValueError):
            self.load('TICKERS = {"MRSH": str("Marsh")}\n')

    def test_non_string_name_is_an_error(self):
        with self.assertRaises(ValueError):
            self.load('TICKERS = {"MRSH": None}\n')

    def test_post_definition_mutations_cannot_bypass_validation(self):
        for extra in [
            'TICKERS["BAD"] = "Wrong company"',
            'TICKERS.update({"BAD": "Wrong company"})',
            'TICKERS: dict = {"BAD": "Wrong company"}',
            'def mutate():\n    TICKERS["BAD"] = "Wrong company"',
        ]:
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                self.load('TICKERS = {"MRSH": "Marsh"}\n' + extra + '\n')


class OfficialParserTests(unittest.TestCase):
    def test_xlsx_sparse_columns_numeric_code_and_shared_name(self):
        self.assertEqual(validator.parse_jpx_xlsx(xlsx_fixture(), minimum_count=1),
                         {"6674.T": "ジーエス・ユアサ コーポレーション"})

    def test_xlsx_inline_name_and_alphanumeric_code(self):
        result = validator.parse_jpx_xlsx(xlsx_fixture([
            ("464A", "QPSホールディングス", "inline"),
            ("4208", "UBE", "inline")
        ]), minimum_count=2)
        self.assertEqual(result, {"464A.T": "QPSホールディングス", "4208.T": "UBE"})

    def test_xlsx_worksheet_relationship_is_used(self):
        result = validator.parse_jpx_xlsx(xlsx_fixture(worksheet="worksheets/official-master.xml"), minimum_count=1)
        self.assertIn("6674.T", result)

    def test_xlsx_phonetic_reading_does_not_become_the_name(self):
        result = validator.parse_jpx_xlsx(xlsx_fixture(), minimum_count=1)
        self.assertNotIn("ヨミガナ", result["6674.T"])

    def test_xlsx_missing_headers_is_official_data_error(self):
        with self.assertRaises(validator.OfficialDataError):
            validator.parse_jpx_xlsx(xlsx_fixture(header=False), minimum_count=1)

    def test_xlsx_undersized_master_is_not_accepted(self):
        with self.assertRaises(validator.OfficialDataError):
            validator.parse_jpx_xlsx(xlsx_fixture(), minimum_count=2)

    def test_non_xlsx_html_is_official_data_error(self):
        with self.assertRaises(validator.OfficialDataError):
            validator.parse_jpx_xlsx(b"<html>temporarily unavailable</html>", minimum_count=1)

    def test_legacy_binary_xls_is_not_silently_empty(self):
        with self.assertRaises(validator.OfficialDataError):
            validator.parse_jpx_xlsx(bytes.fromhex("D0CF11E0A1B11AE1") + b"not xlsx", minimum_count=1)

    def test_sec_json_normalizes_class_and_keeps_mrsh(self):
        self.assertEqual(validator.parse_sec_json(sec_fixture(), minimum_count=2), {
            "BRK-B": "BERKSHIRE HATHAWAY INC", "MRSH": "Marsh & McLennan Companies, Inc."
        })

    def test_sec_json_missing_title_is_official_data_error(self):
        with self.assertRaises(validator.OfficialDataError):
            validator.parse_sec_json(b'{"0":{"ticker":"MRSH"}}', minimum_count=1)

    def test_sec_json_undersized_master_is_official_data_error(self):
        with self.assertRaises(validator.OfficialDataError):
            validator.parse_sec_json(sec_fixture(), minimum_count=3)

    def test_sec_html_is_official_data_error(self):
        with self.assertRaises(validator.OfficialDataError):
            validator.parse_sec_json(b"<html>Access denied</html>", minimum_count=1)


class IdentityValidationTests(unittest.TestCase):
    def test_exact_name_and_normalization_are_accepted(self):
        self.assertEqual(validator.validate_tickers({"IBM": " ＩＢＭ "}, {"IBM": "IBM"}, set()), [])

    def test_existing_code_for_different_company_is_rejected(self):
        issues = validator.validate_tickers({"6674.T": "ジャパンディスプレイ"},
            {"6674.T": "ジーエス・ユアサ コーポレーション"}, set())
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0].ticker, "6674.T")
        self.assertEqual(issues[0].registered_name, "ジャパンディスプレイ")
        self.assertEqual(issues[0].official_name, "ジーエス・ユアサ コーポレーション")
        self.assertTrue(issues[0].reason)

    def test_delisted_code_is_rejected_even_with_an_alias(self):
        issues = validator.validate_tickers({"5595.T": "QPS研究所"},
            {"464A.T": "QPSホールディングス"}, {("5595.T", "QPS研究所", "QPSホールディングス")})
        self.assertEqual(len(issues), 1)

    def test_full_alias_triplet_is_accepted(self):
        aliases = {("6674.T", "GSユアサ", "ジーエス・ユアサ コーポレーション")}
        self.assertEqual(validator.validate_tickers({"6674.T": "GSユアサ"},
            {"6674.T": "ジーエス・ユアサ コーポレーション"}, aliases), [])

    def test_alias_for_another_ticker_does_not_apply(self):
        aliases = {("9999.T", "GSユアサ", "ジーエス・ユアサ コーポレーション")}
        self.assertEqual(len(validator.validate_tickers({"6674.T": "GSユアサ"},
            {"6674.T": "ジーエス・ユアサ コーポレーション"}, aliases)), 1)

    def test_company_name_change_invalidates_old_alias(self):
        aliases = {("6674.T", "GSユアサ", "旧公式名")}
        self.assertEqual(len(validator.validate_tickers({"6674.T": "GSユアサ"},
            {"6674.T": "新公式名"}, aliases)), 1)

    def test_substring_is_not_an_alias(self):
        self.assertEqual(len(validator.validate_tickers({"MRSH": "Marsh"},
            {"MRSH": "Marsh & McLennan Companies, Inc."}, set())), 1)

    def test_separate_alphabet_share_classes_are_preserved(self):
        self.assertEqual(validator.validate_tickers({"GOOG": "Alphabet Class C", "GOOGL": "Alphabet Class A"},
            {"GOOG": "Alphabet Class C", "GOOGL": "Alphabet Class A"}, set()), [])


class AliasLoaderTests(unittest.TestCase):
    def load_document(self, document):
        with tempfile.TemporaryDirectory(prefix="kabuka-alias-test-") as directory:
            path = Path(directory) / "ticker_name_aliases.json"
            path.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8-sig")
            return validator.load_name_aliases(path)

    def document(self, entries):
        return {
            "schema_version": 1,
            "verified_on": "2026-12-01",
            "sources": {"JPX": "https://example.invalid/jpx", "SEC": "https://example.invalid/sec"},
            "aliases": entries,
        }

    def test_triplet_objects_are_normalized_and_bom_is_supported(self):
        loaded = self.load_document(self.document([{
            "ticker": "BRK.B",
            "registered_name": "Ｂｅｒｋｓｈｉｒｅ　Hathaway",
            "official_name": "BERKSHIRE HATHAWAY INC",
        }]))
        self.assertEqual(loaded, {("BRK-B", "berkshirehathaway", "berkshirehathawayinc")})

    def test_missing_schema_is_rejected(self):
        with self.assertRaises(ValueError):
            self.load_document({"aliases": []})

    def test_unsupported_schema_is_rejected(self):
        document = self.document([])
        document["schema_version"] = 2
        with self.assertRaises(ValueError):
            self.load_document(document)

    def test_missing_alias_array_is_rejected(self):
        document = self.document([])
        document.pop("aliases")
        with self.assertRaises(ValueError):
            self.load_document(document)

    def test_incomplete_alias_triplet_is_rejected(self):
        with self.assertRaises(ValueError):
            self.load_document(self.document([{"ticker": "6674.T", "registered_name": "GSユアサ"}]))

    def test_extra_alias_keys_are_rejected(self):
        with self.assertRaises(ValueError):
            self.load_document(self.document([{
                "ticker": "6674.T", "registered_name": "GSユアサ",
                "official_name": "ジーエス・ユアサ コーポレーション", "wildcard": True,
            }]))

    def test_old_pair_or_triple_array_is_rejected(self):
        with self.assertRaises(ValueError):
            self.load_document(self.document([["6674.T", "GSユアサ", "ジーエス・ユアサ コーポレーション"]]))

    def test_duplicate_alias_after_normalization_is_rejected(self):
        aliases = [
            {"ticker": "BRK.B", "registered_name": "Berkshire Hathaway", "official_name": "Berkshire Inc"},
            {"ticker": "BRK-B", "registered_name": "ＢＥＲＫＳＨＩＲＥ　HATHAWAY", "official_name": "BERKSHIRE INC"},
        ]
        with self.assertRaises(ValueError):
            self.load_document(self.document(aliases))

    def test_blank_names_are_rejected(self):
        with self.assertRaises(ValueError):
            self.load_document(self.document([{
                "ticker": "6674.T", "registered_name": "　\t", "official_name": "GSユアサ",
            }]))


class CsvMissingTests(unittest.TestCase):
    def audit(self, content, configured=None):
        configured = configured or {"464A.T": "QPSホールディングス", "MRSH": "Marsh & McLennan"}
        with tempfile.TemporaryDirectory(prefix="kabuka-csv-missing-") as directory:
            path = Path(directory) / "old.csv"
            path.write_text(content, encoding="utf-8-sig")
            before = path.read_bytes()
            result = validator.validate_csv(configured, path)
            self.assertEqual(path.read_bytes(), before)
            return result

    def test_bom_csv_without_optional_columns_is_supported(self):
        self.assertEqual(self.audit("銘柄コード\n464A.T\nMRSH\n"), [])

    def test_missing_codes_return_code_and_current_name(self):
        self.assertEqual(self.audit("銘柄コード,終値\nMRSH,150\n"), [("464A.T", "QPSホールディングス")])

    def test_historical_code_does_not_cover_its_successor(self):
        self.assertEqual(self.audit("銘柄コード\n5595.T\nMMC\n"),
            [("464A.T", "QPSホールディングス"), ("MRSH", "Marsh & McLennan")])

    def test_empty_rows_and_duplicates_do_not_hide_missing_codes(self):
        self.assertEqual(self.audit("銘柄コード\nMRSH\n\nMRSH\n"), [("464A.T", "QPSホールディングス")])

    def test_class_separator_in_csv_is_normalized(self):
        self.assertEqual(self.audit("銘柄コード\nBRK.B\n", {"BRK-B": "Berkshire Hathaway"}), [])

    def test_missing_code_column_is_an_error(self):
        with self.assertRaises(ValueError):
            self.audit("銘柄名,終値\nMarsh,150\n")


class HttpTests(unittest.TestCase):
    def test_forbidden_does_not_retry_or_become_an_empty_master(self):
        error = urllib.error.HTTPError("https://example.invalid/master", 403, "forbidden", {}, None)
        with patch("urllib.request.urlopen", side_effect=error) as opening, patch("time.sleep") as sleeping:
            with self.assertRaisesRegex(validator.OfficialDataError, "HTTP 403"):
                validator.fetch_bytes("https://example.invalid/master", "test", attempts=3)
            self.assertEqual(opening.call_count, 1)
            sleeping.assert_not_called()

    def test_user_agent_timeout_and_one_successful_request(self):
        with patch("urllib.request.urlopen", return_value=FakeResponse(b"master")) as opening:
            self.assertEqual(validator.fetch_bytes("https://example.invalid/master", "kabuka-test/1.0 test@example.invalid", timeout=7, attempts=3), b"master")
        request = opening.call_args.args[0]
        self.assertIn("kabuka-test", request.get_header("User-agent"))
        self.assertEqual(opening.call_args.kwargs["timeout"], 7)

    def test_timeout_retry_is_finite_and_can_recover(self):
        with patch("urllib.request.urlopen", side_effect=[TimeoutError("timeout"), FakeResponse(b"ok")]) as opening, patch("time.sleep") as sleeping:
            self.assertEqual(validator.fetch_bytes("https://example.invalid/master", "test", timeout=1, attempts=3), b"ok")
            self.assertEqual(opening.call_count, 2)
            self.assertLessEqual(sleeping.call_count, 2)

    def test_exhausted_timeout_is_official_error(self):
        with patch("urllib.request.urlopen", side_effect=TimeoutError("timeout")) as opening, patch("time.sleep") as sleeping:
            with self.assertRaises(validator.OfficialDataError):
                validator.fetch_bytes("https://example.invalid/master", "test", timeout=1, attempts=3)
            self.assertEqual(opening.call_count, 3)
            self.assertLessEqual(sleeping.call_count, 2)

    def test_url_error_is_not_an_empty_master(self):
        with patch("urllib.request.urlopen", side_effect=urllib.error.URLError("network unavailable")), patch("time.sleep"):
            with self.assertRaises(validator.OfficialDataError):
                validator.fetch_bytes("https://example.invalid/master", "test", attempts=2)

    def test_transient_http_error_has_bounded_retries(self):
        error = urllib.error.HTTPError("https://example.invalid/master", 503, "unavailable", {}, None)
        with patch("urllib.request.urlopen", side_effect=error) as opening, patch("time.sleep") as sleeping:
            with self.assertRaises(validator.OfficialDataError):
                validator.fetch_bytes("https://example.invalid/master", "test", attempts=3)
            self.assertLessEqual(opening.call_count, 3)
            self.assertLessEqual(sleeping.call_count, 2)


class SecConnectionConfigurationTests(unittest.TestCase):
    AGENT = "kabuka-test/1.0 operator@example.invalid"

    def test_missing_or_blank_configuration_is_explicit_error(self):
        for settings in [{}, {"SEC_USER_AGENT": ""}, {"SEC_USER_AGENT": "   "}]:
            with self.subTest(settings=bool(settings)), patch.dict(validator.os.environ, settings, clear=True):
                with self.assertRaisesRegex(ValueError, "SEC接続設定不足"):
                    validator.get_sec_user_agent()

    def test_controls_non_ascii_and_oversized_headers_are_rejected_without_value(self):
        for value in [
            self.AGENT + "\r\n", self.AGENT + "\nInjected: header",
            self.AGENT + "\t", self.AGENT + "日本語", self.AGENT + "x" * 513,
        ]:
            with self.subTest(length=len(value)), patch.dict(validator.os.environ, {"SEC_USER_AGENT": value}):
                with self.assertRaises(ValueError) as raised:
                    validator.get_sec_user_agent()
                self.assertNotIn("operator@example.invalid", str(raised.exception))

    def test_contact_email_is_required(self):
        with patch.dict(validator.os.environ, {"SEC_USER_AGENT": validator.DEFAULT_USER_AGENT}):
            with self.assertRaisesRegex(ValueError, "管理者メール"):
                validator.get_sec_user_agent()

    def test_project_name_is_required_along_with_email(self):
        with patch.dict(validator.os.environ, {"SEC_USER_AGENT": "operator@example.invalid"}):
            with self.assertRaisesRegex(ValueError, "プロジェクト名"):
                validator.get_sec_user_agent()

    def test_valid_declared_identity_only_trims_surrounding_spaces(self):
        with patch.dict(validator.os.environ, {"SEC_USER_AGENT": "  " + self.AGENT + "  "}):
            self.assertEqual(validator.get_sec_user_agent(), self.AGENT)

    def test_contact_is_only_sent_to_sec_and_not_logged(self):
        output = io.StringIO()
        with patch.dict(validator.os.environ, {"SEC_USER_AGENT": self.AGENT}), patch.object(
            validator, "fetch_bytes", return_value=b"mock"
        ) as fetching, patch.object(
            validator, "parse_jpx_xlsx", return_value={"6674.T": "GSユアサ"}
        ), patch.object(
            validator, "parse_sec_json", return_value={"MRSH": "Marsh & McLennan"}
        ), contextlib.redirect_stdout(output):
            names = validator.fetch_official_masters()
        self.assertEqual(fetching.call_args_list[0].args, (validator.JPX_URL, validator.DEFAULT_USER_AGENT))
        self.assertEqual(fetching.call_args_list[1].args, (validator.SEC_URL, self.AGENT))
        self.assertEqual(len(names), 2)
        self.assertNotIn(self.AGENT, output.getvalue())
        self.assertNotIn("operator@example.invalid", output.getvalue())

    def test_missing_configuration_fails_before_any_http_request(self):
        with patch.dict(validator.os.environ, {}, clear=True), patch.object(validator, "fetch_bytes") as fetching:
            with self.assertRaisesRegex(ValueError, "SEC_USER_AGENT"):
                validator.fetch_official_masters()
            fetching.assert_not_called()

    def test_configuration_failure_returns_two_without_logging_contact(self):
        output, errors = io.StringIO(), io.StringIO()
        secret = self.AGENT + "\nInvalid"
        with patch.dict(validator.os.environ, {"SEC_USER_AGENT": secret}), patch.object(
            validator, "load_tickers", return_value={"MRSH": "Marsh & McLennan"}
        ), patch.object(
            validator, "load_name_aliases", return_value=set()
        ), patch.object(
            validator, "fetch_bytes"
        ) as fetching, contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            code = validator.main([])
        self.assertEqual(code, 2)
        fetching.assert_not_called()
        self.assertIn("設定・入力ファイル検証失敗", errors.getvalue())
        self.assertIn("SEC_USER_AGENT", errors.getvalue())
        self.assertNotIn("operator@example.invalid", output.getvalue() + errors.getvalue())

    def test_both_workflows_wire_the_repository_secret(self):
        for name in ["daily_export.yml", "ticker_master_validation.yml"]:
            with self.subTest(workflow=name):
                source = (validator.BASE_DIR / ".github" / "workflows" / name).read_text(encoding="utf-8")
                self.assertIn("SEC_USER_AGENT: ${{ secrets.SEC_USER_AGENT }}", source)


class CliTests(unittest.TestCase):
    CONFIGURED = {"464A.T": "QPSホールディングス", "MRSH": "Marsh & McLennan"}

    def run_cli(self, arguments=None, *, official=None, fetch_error=None, settings_error=None, alias_error=None):
        output, errors = io.StringIO(), io.StringIO()
        configured = dict(self.CONFIGURED)
        if official is None:
            official = dict(configured)
        with patch.object(validator, "load_tickers", return_value=configured, side_effect=settings_error), patch.object(
            validator, "load_name_aliases", return_value=set(), side_effect=alias_error
        ), patch.object(
            validator, "fetch_official_masters", return_value=official, side_effect=fetch_error
        ) as fetcher, contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            code = validator.main([] if arguments is None else arguments)
        return code, output.getvalue(), errors.getvalue(), fetcher.call_count

    def test_success_returns_zero_and_logs_exact_counts(self):
        code, output, errors, calls = self.run_cli()
        self.assertEqual(code, 0)
        self.assertIn("検証予定件数: 2", output)
        self.assertIn("検証件数: 2, 正常件数: 2, エラー件数: 0", output)
        self.assertEqual(errors, "")
        self.assertEqual(calls, 1)

    def test_mismatch_returns_one_with_identity_and_reason(self):
        code, output, errors, _ = self.run_cli(official={
            "464A.T": "別の会社", "MRSH": "Marsh & McLennan"
        })
        self.assertEqual(code, 1)
        self.assertIn("検証件数: 2, 正常件数: 1, エラー件数: 1", output)
        self.assertIn("コード=464A.T", output)
        self.assertIn("登録名=QPSホールディングス", output)
        self.assertIn("公式名=別の会社", output)
        self.assertIn("理由=", output)
        self.assertEqual(errors, "")

    def test_missing_official_code_is_not_reported_as_fetch_failure(self):
        code, output, errors, _ = self.run_cli(official={"MRSH": "Marsh & McLennan"})
        self.assertEqual(code, 1)
        self.assertIn("コード=464A.T", output)
        self.assertIn("未掲載", output)
        self.assertNotIn("未判定", output + errors)

    def test_external_failure_returns_two_and_is_not_a_company_mismatch(self):
        code, output, errors, _ = self.run_cli(fetch_error=validator.OfficialDataError("SEC公式データ取得・解析失敗: timeout"))
        self.assertEqual(code, 2)
        self.assertIn("SEC公式データ取得・解析失敗", errors)
        self.assertIn("銘柄の一致・不一致は未判定", errors)
        self.assertNotIn("設定・入力ファイル検証失敗", errors)
        self.assertNotIn("正常件数", output)
        self.assertNotIn("エラー件数", output)

    def test_bad_settings_return_two_before_network_access(self):
        code, output, errors, calls = self.run_cli(settings_error=ValueError("duplicate ticker"))
        self.assertEqual(code, 2)
        self.assertIn("設定・入力ファイル検証失敗", errors)
        self.assertIn("duplicate ticker", errors)
        self.assertEqual(calls, 0)
        self.assertNotIn("正常件数", output)

    def test_bad_alias_input_returns_two_before_network_access(self):
        code, _, errors, calls = self.run_cli(alias_error=ValueError("invalid alias triplet"))
        self.assertEqual(code, 2)
        self.assertIn("設定・入力ファイル検証失敗", errors)
        self.assertEqual(calls, 0)

    def test_csv_missing_returns_one_and_warns_about_historical_master_dates(self):
        with tempfile.TemporaryDirectory(prefix="kabuka-cli-csv-") as directory:
            path = Path(directory) / "historical.csv"
            path.write_text("銘柄コード\nMRSH\n", encoding="utf-8-sig")
            before = path.read_bytes()
            code, output, errors, _ = self.run_cli(["--csv", str(path)])
            self.assertEqual(path.read_bytes(), before)
        self.assertEqual(code, 1)
        self.assertIn("正常件数: 2, エラー件数: 0", output)
        self.assertIn("CSV欠落: 464A.T (QPSホールディングス)", output)
        self.assertIn("CSV欠落件数: 1", output)
        self.assertIn("時点差", output)
        self.assertEqual(errors, "")

    def test_complete_csv_returns_zero_without_mutation(self):
        with tempfile.TemporaryDirectory(prefix="kabuka-cli-csv-") as directory:
            path = Path(directory) / "complete.csv"
            path.write_text("銘柄コード\n464A.T\nMRSH\n", encoding="utf-8-sig")
            before = path.read_bytes()
            code, output, errors, _ = self.run_cli(["--csv", str(path)])
            self.assertEqual(path.read_bytes(), before)
        self.assertEqual(code, 0)
        self.assertIn("CSV欠落件数: 0", output)
        self.assertEqual(errors, "")

    def test_malformed_csv_returns_two_not_missing_every_ticker(self):
        with tempfile.TemporaryDirectory(prefix="kabuka-cli-csv-") as directory:
            path = Path(directory) / "malformed.csv"
            path.write_text("銘柄名\nMarsh\n", encoding="utf-8-sig")
            code, output, errors, _ = self.run_cli(["--csv", str(path)])
        self.assertEqual(code, 2)
        self.assertIn("設定・入力ファイル検証失敗", errors)
        self.assertNotIn("CSV欠落件数", output)

    def test_missing_csv_file_returns_two_without_creating_a_file(self):
        with tempfile.TemporaryDirectory(prefix="kabuka-cli-csv-") as directory:
            path = Path(directory) / "not-created.csv"
            code, _, errors, _ = self.run_cli(["--csv", str(path)])
            self.assertFalse(path.exists())
        self.assertEqual(code, 2)
        self.assertIn("設定・入力ファイル検証失敗", errors)


if __name__ == "__main__":
    unittest.main()
