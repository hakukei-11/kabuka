# README.md

## kabuka

yfinanceの株価を分析し、GitHub Actionsで日次CSVを作成するプロジェクトです。

## 銘柄マスターの事前検証

`tickers.py` を編集したときは、Python 3.10以上で次を実行してください。
検証スクリプトは標準ライブラリのみを使い、追加のpip installは不要です。
実行前に、後述のSEC_USER_AGENTを設定してください。

```bash
python validate_tickers.py
python validate_tickers.py --csv data/2026/11/data_20261130.csv
python -B -S -m unittest -v test_validate_tickers
```

CSVパスは確認したい実在ファイルへ変更してください。CSVは読み取り専用です。
過去CSVには、現在のマスターとの時点差による欠落が発生し得ます。
旧MMC・5595.Tの行は、現MRSH・464A.Tの行としては扱いません。
QPSの旧・新価格系列の結合や過去CSV・過去レポートの書換えは行いません。

照合元は次の公式データだけです。

- JPX「東証上場銘柄一覧」: https://www.jpx.co.jp/markets/statistics-equities/misc/tvdivq0000001vg2-att/data_j.xlsx
- SEC EDGAR: https://www.sec.gov/files/company_tickers.json

証券コードを主キーに、日本株の英数字コードと米国株クラス区切り
（BRK.B / BRK-B）を扱います。名前の自動正規化はUnicode NFKC・
空白除去・大文字小文字の統一に限り、部分一致や類似度は使いません。

### 略称の追加・更新

`ticker_name_aliases.json` の各要素は、`ticker`・`registered_name`・
`official_name` の三つ組です。コードだけ、または登録名だけの許可はしません。
2026-12-02時点で日本株21件・米国株103件の略称を公式名と照合して登録しました。
社名変更後に公式名が変われば、過去の三つ組は一致せず検証エラーになります。

エラーが出た場合は、まず取引所・SECや発行会社の一次資料でコードと法人の
同一性、株式クラスを確認してください。誤登録を許可リストへ追加して
エラーを消すことや、公式データから許可リストを自動生成することは避けてください。
正しい略称だと確認できた場合だけ三つ組と確認日を更新し、テストを再実行します。
指定外銘柄の追加・削除は別途確認してください。

### 通信と終了コード

SECのUser-Agentは、環境変数`SEC_USER_AGENT`へプロジェクト名と実際の
管理者メールアドレスを設定してください。未設定・空欄・メールなし・
改行入り等の不正設定では、外部へ通信する前に終了コード2で停止します。
自動的にGitのメールやGitHubアカウントから連絡先を流用しません。
JPXへの通信はプロジェクトの既定User-Agentを使い、SEC用の連絡先を送りません。
設定値は検証スクリプトのログ・エラーメッセージへ出力しません。
トークン等の秘密情報をこの変数へ含めないでください。

SEC公式のアクセス案内:
https://www.sec.gov/search-filings/edgar-search-assistance/accessing-edgar-data

ローカルPowerShellで一時設定する場合は、値を画面や履歴へ表示しないよう
次の方法で入力できます。入力値は`kabuka/1.0`、空白、管理者メールの形式です。
他人の連絡先・架空のメール・説明用のサンプル値をそのまま使わないでください。

```powershell
$kabukaSecInput = Read-Host "SEC用User-Agent（プロジェクト名と管理者メール）" -AsSecureString
$env:SEC_USER_AGENT = [System.Net.NetworkCredential]::new("", $kabukaSecInput).Password
python validate_tickers.py
Remove-Item Env:\SEC_USER_AGENT
Remove-Variable kabukaSecInput
```

- 終了コード0: 全銘柄が一致し、指定時はCSV欠落もなし。
- 終了コード1: 未掲載コード、未承認名、またはCSV欠落を検出。
- 終了コード2: 取得失敗・解析失敗・少なすぎる公式データ、または設定・入力エラー。

通信は既定で1回20秒、最大3回です。再試行対象は一時的通信障害と
HTTP 408 / 429 / 500 / 502 / 503 / 504に限ります。
403は即座に取得失敗とし、空マスターや正常判定に置換しません。
証明書検証は無効化しません。JPX一覧は月次公表のため直近変更の反映に
遅れがあり得ます。取得先の形式変更も対応が必要なエラーとして停止します。
正しい識別情報でも配信側の制限等で403になることがあり、
User-Agent設定だけで解消するとは限りません。403を無視したり、
非公式ミラーや古いテストデータで本番検証を成功扱いにしたりしません。
継続する場合はSECのFAQを確認してください。問い合わせの送信は自動では行いません。
https://www.sec.gov/about/webmaster-frequently-asked-questions

## GitHub Actions

リポジトリの`Settings → Secrets and variables → Actions → New repository secret`
から、名前を`SEC_USER_AGENT`、値をプロジェクト名と実際の管理者メールにして
保存してください。値をソースコードやこのチャットへ貼る必要はありません。
両ワークフローの公式照合ステップだけにSecretを渡します。
フォークからのPR等、Secretを利用できない実行も検証成功とは扱いません。
Secretの保存だけでは検証は再実行されません。
確認は`Ticker Master Validation`の失敗ジョブだけを再実行し、
本番のDaily ExportやStock Close Update Checkerをテスト目的で実行しないでください。

Daily Exportの`Run export_data.py`直前に`Validate ticker master`を実行します。
失敗時はCSV生成・LINE通知・候補追跡・バックテスト・CSVコミットへ進みません。
ログにはJPX/SECの取得・解析失敗、またはコード・登録名・公式名・不一致理由を
出力するので、単なる価格取得失敗と区別してください。

別の`Ticker Master Validation`はマスター関係のPRと修正ブランチのpushを検証します。
Python 3.10で標準ライブラリだけの単体テストと公式照合を行う読み取り専用CIです。
CSV生成・LINE通知・日次スケジュール実行は行いません。

本番ワークフローの手動実行にはCSV生成とLINE通知を伴うため、
検証のためだけには実行しないでください。
