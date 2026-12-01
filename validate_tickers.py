# validate_tickers.py

"""JPX・SECの公式銘柄マスターとTICKERSを照合する（標準ライブラリのみ）。"""

import argparse
import ast
import csv
import io
import json
import os
import posixpath
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass
from pathlib import Path

JPX_URL = "https://www.jpx.co.jp/markets/statistics-equities/misc/tvdivq0000001vg2-att/data_j.xlsx"
SEC_URL = "https://www.sec.gov/files/company_tickers.json"
DEFAULT_USER_AGENT = (
    "kabuka-ticker-validator/1.0 "
    "(https://github.com/hakukei-11/kabuka; "
    "contact: https://github.com/hakukei-11/kabuka/issues)"
)
BASE_DIR = Path(__file__).resolve().parent
ALIAS_PATH = BASE_DIR / "ticker_name_aliases.json"
MINIMUM_MASTER_COUNT = 1000
MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024
MAX_XML_BYTES = 40 * 1024 * 1024
MAX_ARCHIVE_BYTES = 100 * 1024 * 1024


class OfficialDataError(ValueError):
    """公式データの取得・形式・解析エラー。銘柄の不一致とは区別する。"""


@dataclass(frozen=True)
class ValidationIssue:
    ticker: str
    registered_name: str
    official_name: str
    reason: str


def normalize_ticker(value: str) -> str:
    if not isinstance(value, str) or value != value.strip():
        raise ValueError("証券コードが文字列でないか、前後に空白があります。")
    if value.endswith(".T"):
        if not re.fullmatch(r"[0-9A-Z]{4,5}\.T", value):
            raise ValueError("日本株コードの形式が不正です。")
        return value
    if not re.fullmatch(r"[A-Z][A-Z0-9]*(?:[.-][A-Z0-9]+)?", value):
        raise ValueError("米国株コードの形式が不正です。")
    # 株式クラスの区切りだけを正規化する。日本株の.Tは置換しない。
    return value.replace(".", "-")


def normalize_name(value: str) -> str:
    if not isinstance(value, str):
        raise ValueError("銘柄名が文字列ではありません。")
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", value)).casefold()


def load_tickers(path: Path = BASE_DIR / "tickers.py") -> dict[str, str]:
    """辞書化で消える重複キーも、実行前のASTから検出する。"""
    tree = ast.parse(Path(path).read_text(encoding="utf-8-sig"), filename=str(path))
    definitions = [
        node.value for node in tree.body
        if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == "TICKERS" for target in node.targets)
    ]
    if len(definitions) != 1 or not isinstance(definitions[0], ast.Dict):
        raise ValueError("TICKERSは1つの辞書リテラルとして定義してください。")
    references = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Name) and node.id == "TICKERS"
    ]
    if len(references) != 1:
        raise ValueError("TICKERSの後付け更新・再定義は検証できません。辞書リテラル内で編集してください。")
    entries = {}
    seen = set()
    for key_node, value_node in zip(definitions[0].keys, definitions[0].values):
        if key_node is None:
            raise ValueError("TICKERSの辞書展開は検証できません。")
        code = ast.literal_eval(key_node)
        name = ast.literal_eval(value_node)
        canonical = normalize_ticker(code)
        if canonical in seen:
            raise ValueError(f"TICKERSの証券コードが重複しています: {code}")
        if not isinstance(name, str) or not normalize_name(name):
            raise ValueError(f"TICKERSの銘柄名が空欄または不正です: {code}")
        seen.add(canonical)
        entries[code] = name
    if not entries:
        raise ValueError("TICKERSが空です。")
    return entries


def fetch_bytes(url: str, user_agent: str, timeout: int = 20, attempts: int = 3) -> bytes:
    """最大3回・各20秒。403等の恒久エラーは再試行で連打しない。"""
    if not user_agent.strip():
        raise OfficialDataError("User-Agentが未設定です。")
    if not 1 <= attempts <= 3 or not 1 <= timeout <= 30:
        raise ValueError("通信回数は1～3、タイムアウトは1～30秒で指定してください。")
    for attempt in range(attempts):
        request = urllib.request.Request(
            url, headers={"User-Agent": user_agent, "Accept": "*/*"}
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                payload = response.read(MAX_DOWNLOAD_BYTES + 1)
            if len(payload) > MAX_DOWNLOAD_BYTES:
                raise OfficialDataError("公式データがダウンロード上限を超えています。")
            if not payload:
                raise OfficialDataError("公式データの応答が空です。")
            return payload
        except urllib.error.HTTPError as error:
            retryable = error.code in {408, 429, 500, 502, 503, 504}
            if retryable and attempt + 1 < attempts:
                time.sleep(attempt + 1)
                continue
            raise OfficialDataError(
                f"HTTP {error.code}: 公式データを取得できません: {url}"
            ) from error
        except (urllib.error.URLError, TimeoutError, OSError) as error:
            if attempt + 1 < attempts:
                time.sleep(attempt + 1)
                continue
            # 証明書検証を無効化せず、取得失敗として停止する。
            raise OfficialDataError(
                f"通信失敗（{attempts}回試行、{type(error).__name__}）: {url}"
            ) from error
    raise OfficialDataError(f"公式データを取得できません: {url}")


def _tag(element: ET.Element) -> str:
    return element.tag.rsplit("}", 1)[-1]


def _cell_text(element: ET.Element) -> str:
    # rPh（読み仮名）のtは会社名へ連結しない。
    parts = []
    for child in element:
        if _tag(child) == "t":
            parts.append(child.text or "")
        elif _tag(child) == "r":
            parts.extend(node.text or "" for node in child if _tag(node) == "t")
    return "".join(parts)


def _xml(archive: zipfile.ZipFile, path: str) -> ET.Element:
    try:
        info = archive.getinfo(path)
        if info.file_size > MAX_XML_BYTES:
            raise OfficialDataError(f"XLSX内XMLが上限を超えています: {path}")
        return ET.fromstring(archive.read(path))
    except (KeyError, ET.ParseError, RuntimeError) as error:
        raise OfficialDataError(f"XLSX内XMLを解析できません: {path}") from error


def _column(reference: str) -> int:
    match = re.fullmatch(r"([A-Z]+)[1-9][0-9]*", reference)
    if not match:
        raise OfficialDataError(f"XLSXセルの位置属性が不正です: {reference}")
    result = 0
    for letter in match.group(1):
        result = result * 26 + ord(letter) - ord("A") + 1
    return result - 1


def parse_jpx_xlsx(payload: bytes, minimum_count: int = MINIMUM_MASTER_COUNT) -> dict[str, str]:
    try:
        with zipfile.ZipFile(io.BytesIO(payload)) as archive:
            if sum(info.file_size for info in archive.infolist()) > MAX_ARCHIVE_BYTES:
                raise OfficialDataError("XLSXの展開サイズが上限を超えています。")
            workbook = _xml(archive, "xl/workbook.xml")
            relationships = _xml(archive, "xl/_rels/workbook.xml.rels")
            targets = {
                item.get("Id"): item.get("Target")
                for item in relationships if _tag(item) == "Relationship"
                and item.get("TargetMode") != "External"
            }
            sheets = [item for item in workbook.iter() if _tag(item) == "sheet"]
            if not sheets:
                raise OfficialDataError("JPX XLSXにワークシートがありません。")
            shared = []
            if "xl/sharedStrings.xml" in archive.namelist():
                shared = [
                    _cell_text(item) for item in _xml(archive, "xl/sharedStrings.xml")
                    if _tag(item) == "si"
                ]
            for sheet in sheets:
                relationship_id = next(
                    (value for key, value in sheet.attrib.items() if key.endswith("}id")), None
                )
                target = targets.get(relationship_id)
                if not target:
                    raise OfficialDataError("XLSXのワークシート参照を解決できません。")
                path = posixpath.normpath(
                    target.lstrip("/") if target.startswith("/") else posixpath.join("xl", target)
                )
                if not path.startswith("xl/") or ".." in path.split("/"):
                    raise OfficialDataError("XLSXのワークシート参照先が不正です。")
                table = _xml(archive, path)
                header = None
                names = {}
                for row in (item for item in table.iter() if _tag(item) == "row"):
                    values = {}
                    for cell in row:
                        if _tag(cell) != "c":
                            continue
                        column = _column(cell.get("r", ""))
                        if column in values:
                            raise OfficialDataError("XLSXに同じ列のセルが重複しています。")
                        if cell.get("t") == "inlineStr":
                            inline = next((node for node in cell if _tag(node) == "is"), None)
                            text = _cell_text(inline) if inline is not None else ""
                        else:
                            value = next((node for node in cell if _tag(node) == "v"), None)
                            text = value.text or "" if value is not None else ""
                            if cell.get("t") == "s":
                                try:
                                    shared_index = int(text)
                                    if shared_index < 0:
                                        raise ValueError
                                    text = shared[shared_index]
                                except (ValueError, IndexError) as error:
                                    raise OfficialDataError("XLSX共有文字列の参照が不正です。") from error
                            elif cell.get("t") == "e":
                                raise OfficialDataError("XLSXにエラーセルが含まれています。")
                        values[column] = text.strip()
                    if header is None:
                        headings = {value: key for key, value in values.items()}
                        if "コード" in headings and "銘柄名" in headings:
                            header = (headings["コード"], headings["銘柄名"])
                        continue
                    code, name = (values.get(column, "") for column in header)
                    if not code and not name:
                        continue
                    code = unicodedata.normalize("NFKC", code).upper()
                    code = re.sub(r"\.0+$", "", code)
                    if not re.fullmatch(r"[0-9A-Z]{4,5}", code) or not normalize_name(name):
                        raise OfficialDataError(f"JPXのコードまたは銘柄名が不正です: {code}")
                    ticker = code + ".T"
                    if ticker in names:
                        raise OfficialDataError(f"JPXマスター内のコード重複: {ticker}")
                    names[ticker] = name
                if header is not None:
                    if len(names) < minimum_count:
                        raise OfficialDataError(f"JPXマスターが異常に少数です: {len(names)}件")
                    return names
            raise OfficialDataError("JPX XLSXに必須列「コード」「銘柄名」がありません。")
    except OfficialDataError:
        raise
    except (zipfile.BadZipFile, OSError, ValueError, OverflowError, EOFError) as error:
        raise OfficialDataError("JPX公式データが有効なXLSXではありません。") from error


def parse_sec_json(payload: bytes, minimum_count: int = MINIMUM_MASTER_COUNT) -> dict[str, str]:
    try:
        records = json.loads(payload.decode("utf-8-sig"))
        if not isinstance(records, dict):
            raise OfficialDataError("SEC JSONの最上位形式が変更されています。")
        names = {}
        for entry in records.values():
            if not isinstance(entry, dict) or not {"ticker", "title", "cik_str"} <= entry.keys():
                raise OfficialDataError("SEC JSONの必須フィールドがありません。")
            code, name = entry["ticker"], entry["title"]
            if not str(entry["cik_str"]).isdigit() or not isinstance(name, str) or not normalize_name(name):
                raise OfficialDataError("SEC JSONのCIKまたは銘柄名が不正です。")
            canonical = normalize_ticker(code)
            if canonical.endswith(".T"):
                raise OfficialDataError("SEC JSONに日本株形式のコードが含まれています。")
            if canonical in names:
                raise OfficialDataError(f"SECマスター内のコード重複: {canonical}")
            names[canonical] = name
        if len(names) < minimum_count:
            raise OfficialDataError(f"SECマスターが異常に少数です: {len(names)}件")
        return names
    except OfficialDataError:
        raise
    except (UnicodeError, json.JSONDecodeError, ValueError, TypeError) as error:
        raise OfficialDataError("SEC公式データをJSON銘柄マスターとして解析できません。") from error


def load_name_aliases(path: Path = ALIAS_PATH) -> set[tuple[str, str, str]]:
    document = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    if not isinstance(document, dict) or document.get("schema_version") != 1:
        raise ValueError("略称許可リストの形式が不正です。")
    entries = document.get("aliases")
    if not isinstance(entries, list):
        raise ValueError("略称許可リストにaliases配列がありません。")
    result = set()
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) != {"ticker", "registered_name", "official_name"}:
            raise ValueError("略称は証券コード・登録名・公式名の三つ組で指定してください。")
        alias = (
            normalize_ticker(entry["ticker"]),
            normalize_name(entry["registered_name"]),
            normalize_name(entry["official_name"]),
        )
        if not alias[1] or not alias[2] or alias in result:
            raise ValueError("略称許可リストに空欄または重複があります。")
        result.add(alias)
    return result


def validate_tickers(
    configured: dict[str, str],
    official: dict[str, str],
    aliases: set[tuple[str, str, str]],
) -> list[ValidationIssue]:
    allowed = {
        (normalize_ticker(code), normalize_name(local), normalize_name(remote))
        for code, local, remote in aliases
    }
    issues = []
    seen = set()
    for code, name in configured.items():
        try:
            canonical = normalize_ticker(code)
            if canonical in seen:
                raise ValueError("正規化後の証券コードが重複しています。")
            seen.add(canonical)
            if not isinstance(name, str) or not normalize_name(name):
                raise ValueError("登録名が空欄または不正です。")
        except ValueError as error:
            issues.append(ValidationIssue(str(code), str(name), "", str(error)))
            continue
        remote = official.get(canonical)
        if remote is None:
            issues.append(ValidationIssue(code, name, "", "公式マスターにコードが存在しません。"))
        elif (
            normalize_name(name) != normalize_name(remote)
            and (canonical, normalize_name(name), normalize_name(remote)) not in allowed
        ):
            issues.append(ValidationIssue(code, name, remote, "公式名不一致（未承認の略称・旧名）。"))
    return issues


def validate_csv(configured: dict[str, str], path: Path) -> list[tuple[str, str]]:
    with Path(path).open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        if not reader.fieldnames or "銘柄コード" not in reader.fieldnames:
            raise ValueError("CSVに必須列「銘柄コード」がありません。")
        present = set()
        for row_number, row in enumerate(reader, 2):
            code = row.get("銘柄コード")
            if not code:
                raise ValueError(f"CSVの証券コードが空欄です: {row_number}行")
            present.add(normalize_ticker(code))
    return [
        (code, name) for code, name in configured.items()
        if normalize_ticker(code) not in present
    ]


def get_sec_user_agent() -> str:
    """管理者が明示設定したSEC用識別情報だけを使う。値はエラーへ含めない。"""
    raw_value = os.environ.get("SEC_USER_AGENT", "")
    value = raw_value.strip()
    if not value:
        raise ValueError(
            "SEC接続設定不足: SEC_USER_AGENTにプロジェクト名と実際の管理者メールを"
            "設定してください。GitHub Actionsでは同名のRepository secretを使用します。"
        )
    if len(raw_value) > 512 or any(ord(character) < 32 or ord(character) > 126 for character in raw_value):
        raise ValueError("SEC_USER_AGENTは512文字以内のASCIIの1行で設定してください。")
    contact = re.search(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}", value)
    if contact is None:
        raise ValueError("SEC_USER_AGENTには実際の管理者メールアドレスを含めてください。")
    if not re.search(r"[A-Za-z0-9]", value[:contact.start()]):
        raise ValueError("SEC_USER_AGENTにはメールアドレスの前にプロジェクト名も含めてください。")
    return value


def fetch_official_masters() -> dict[str, str]:
    sec_user_agent = get_sec_user_agent()
    result = {}
    for label, url, parser, user_agent in [
        ("JPX", JPX_URL, parse_jpx_xlsx, DEFAULT_USER_AGENT),
        ("SEC", SEC_URL, parse_sec_json, sec_user_agent),
    ]:
        try:
            names = parser(fetch_bytes(url, user_agent))
        except OfficialDataError as error:
            raise OfficialDataError(f"{label}公式データ取得・解析失敗: {error}") from error
        print(f"{label}公式マスター取得・解析成功: {len(names)}件")
        result.update(names)
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--csv", type=Path, help="日次CSVの銘柄欠落も検証する（書換えなし）")
    arguments = parser.parse_args(argv)
    try:
        configured = load_tickers()
        aliases = load_name_aliases()
        print(f"検証予定件数: {len(configured)}")
        official = fetch_official_masters()
        issues = validate_tickers(configured, official, aliases)
        for issue in issues:
            print(
                f"ERROR: コード={issue.ticker} | 登録名={issue.registered_name} | "
                f"公式名={issue.official_name or '（未掲載）'} | 理由={issue.reason}"
            )
        print(
            f"検証件数: {len(configured)}, 正常件数: {len(configured) - len(issues)}, "
            f"エラー件数: {len(issues)}"
        )
        missing = []
        if arguments.csv is not None:
            print("注意: 過去CSVは現在の銘柄マスターとの時点差による欠落が生じ得ます。")
            missing = validate_csv(configured, arguments.csv)
            for code, name in missing:
                print(f"ERROR: CSV欠落: {code} ({name})")
            print(f"CSV欠落件数: {len(missing)}")
        return 1 if issues or missing else 0
    except OfficialDataError as error:
        print(f"ERROR: {error}。銘柄の一致・不一致は未判定です。", file=sys.stderr)
        return 2
    except (OSError, UnicodeError, ValueError, SyntaxError) as error:
        print(f"ERROR: 設定・入力ファイル検証失敗: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
