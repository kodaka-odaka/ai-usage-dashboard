# AI使用量ダッシュボード

ChatGPT と Claude にどれだけ手伝ってもらっているかを、日別の数字で見るためのページ。

- **Claude Code**：PCに残る記録（`~/.claude/projects`）から、10分ごとに自動で集計する。ページの「最新を読み込む」ボタンでGitHub上の最新の数字を読み直せる
- **claude.ai / ChatGPT のチャット**：各サービスの「データをエクスポート」で届くzipを、ダウンロードフォルダに置いておくと次の更新で取り込む（月1回くらい）。claude.aiはファイルの一覧（manifest〜.json）で届くので、その中の `conversations-000.zip` だけをブラウザで保存する（リンクは24時間有効・1回で切れることがある。コマンドからはCloudflareに止められるのでブラウザで開く）
- 集計した**数字だけ**を `docs/data/usage.json` に書き、GitHubにpushする。GitHub Pagesの `docs/index.html` がそれを表示する

## 見られるもの

- AIと作業していた時間（Claude Code / claude.ai / ChatGPT の積み上げ）。やりとりの間が5分以内の時間を足した延べ時間で、Claude Codeを並走させた分はそれぞれ足す
- 依頼回数も `usage.json` には記録している（ページには出していない）
- Claude CodeをAPIで使っていたらいくらか（月別。サブスク月額との比較つき）
- 月別・日別の表、データの取り込み状況

「使用上限の何％か」は各サービスの設定画面でしか見られないため、載せていない。

## GitHubに上がるもの・上がらないもの

| 上がる | 上がらない（PCの中だけ） |
|---|---|
| `docs/`（ページと日別の数字）、スクリプト、設定 | 会話の中身・タイトル・作業フォルダ名、エクスポートのzip、`state/`（集計の途中データ）、`imports/` |

## ファイル

| ファイル | 役割 |
|---|---|
| `update.py` | 集計して `docs/data/usage.json` を書き、変化があれば commit と push |
| `config.json` | プランと月額、為替（1ドル=何円）、zipを探すフォルダ |
| `prices.json` | Claude APIの料金表（API換算に使う）。料金が変わったらここを直す |
| `setup_task.ps1` | Windowsのタスクスケジューラに「10分ごとに update.py を実行」を登録する（`-Minutes 60` で間隔を変えられる） |
| `docs/index.html` | ダッシュボード本体 |
| `state/update.log` | 実行ログ（うまく更新されないときはここを見る） |

## よく使う操作

```powershell
# 手動で更新
python update.py

# 自動更新の登録（1回だけ）／解除
powershell -ExecutionPolicy Bypass -File setup_task.ps1
Unregister-ScheduledTask -TaskName AIUsageDashboard -Confirm:$false
```

## 補足

- Claude Codeは初期設定で30日より古い記録を消すが、集計結果は `state/` に残るので、ダッシュボードの過去分は消えない
- PCが寝ている間は更新されない。起きたあと最初の時刻に追いつく
- ほかのPCで使ったClaude Code、クラウド版のClaude Codeは数えていない
