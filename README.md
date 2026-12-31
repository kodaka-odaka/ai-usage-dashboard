# AI使用量ダッシュボード

ChatGPT と Claude にどれだけ手伝ってもらっているかを、日別の数字で見るためのページ。

- **Claude Code**：PCに残る記録（`~/.claude/projects`）から、10分ごとに自動で集計する。会話を引き継いで同じ発言が2つの記録に入っても、1回だけ数える。ページの「最新を読み込む」ボタンでGitHub上の最新の数字を読み直せる
- **Codex**：PCに残る記録（`~/.codex/sessions` と `~/.codex/archived_sessions`）から、Claude Codeと同じく10分ごとに自動で集計する。サブエージェント・自動レビューの分は時間に足さない（トークン数だけ数える）。クラウドで動かしたタスクは入らない
- **claude.ai / ChatGPT のチャット**：各サービスの「データをエクスポート」で届くzipを、ダウンロードフォルダに置いておくと次の更新で取り込む（月1回くらい）。claude.aiはファイルの一覧（manifest〜.json）で届くので、その中の `conversations-000.zip` だけをブラウザで保存する（リンクは24時間有効・1回で切れることがある。コマンドからはCloudflareに止められるのでブラウザで開く）
- 集計した**数字だけ**を、PCごとに `docs/data/pcs/<PCのID>.json` に書く。全PCの分を足した `docs/data/usage.json` をGitHubにpushし、GitHub Pagesの `docs/index.html` がそれを表示する
- **複数のPC**：Claude Code・Codexの記録はPCの中にしか残らないので、使っているPCそれぞれで集計を動かす（下の「別のPCを足す」）。push の前に他のPCの分を pull して足し直すので、同時に動いてもぶつからない。チャットのエクスポートは2台で取り込んでも二重に数えない（日ごとに大きい方を使う）

## 見られるもの

- AIと作業していた時間（Claude Code / Codex / claude.ai / ChatGPT の積み上げ）。やりとりの間が5分以内の時間を足した延べ時間で、Claude Code・Codexを並走させた分はそれぞれ足す
- 依頼回数・トークン数も `usage.json` には記録している（ページには出していない）。CodexはAPIの料金表がないので、API換算はClaude Codeだけ
- Claude CodeをAPIで使っていたらいくらか（月別。サブスク月額との比較つき）
- 月別・日別の表、データの取り込み状況

「使用上限の何％か」は各サービスの設定画面でしか見られないため、載せていない。

## GitHubに上がるもの・上がらないもの

| 上がる | 上がらない（PCの中だけ） |
|---|---|
| `docs/`（ページと日別の数字、PCの表示名）、スクリプト、設定 | 会話の中身・タイトル・作業フォルダ名、エクスポートのzip、`state/`（集計の途中データ）、`imports/`、`config.local.json` |

## ファイル

| ファイル | 役割 |
|---|---|
| `update.py` | このPCの分を集計して `docs/data/pcs/` に書き、全PCの分を足して `docs/data/usage.json` を作り、変化があれば commit・pull・push |
| `config.json` | 全PC共通の設定：記録のフォルダ（`claude_code_dir`・`codex_dir`）、プランと月額、為替（1ドル=何円）、zipを探すフォルダ |
| `config.local.json` | このPCだけの設定：PCのID・表示名（最初の実行で作られる）。`claude_code_dir` `codex_dir` などを書けば、このPCだけ上書きできる |
| `.gitattributes` | 2台が同時に `usage.json` を書いたとき、pull で止まらないようにする設定（直後に作り直す） |
| `restore.json` | 集計から消えてしまった分を戻すための数字（PCのID・日付ごと）。2026-12-24 に ThinkPad の記録が短くなって消えた分を、公開データの履歴から入れた |
| `prices.json` | Claude APIの料金表（API換算に使う）。料金が変わったらここを直す |
| `setup_task.ps1` | PCの準備（表示名・コミットの名前）、1回目の集計、タスクスケジューラへの「10分ごとに update.py を実行」の登録（`-PcName 名前`、`-Minutes 60` で間隔を変えられる） |
| `docs/index.html` | ダッシュボード本体 |
| `state/update.log` | 実行ログ（うまく更新されないときはここを見る） |

## よく使う操作

「データの取り込み状況」のCodex欄で、PCごとの最終利用日とその日の稼働時間を確認できる。最終利用日は依頼・応答・稼働時間のいずれかがあった日で、PCの更新日時とは異なる。

Codexが古い記録を圧縮した場合も、元の `.jsonl` と `.jsonl.zst` は1件として扱う。Python 3.14以降では標準で読み取れる。3.13以前では集計に使うPythonで一度 `python -m pip install backports.zstd` を実行する。未導入でも通常の記録と集計済みの数字は残り、読み飛ばした件数が `state/update.log` に出る。

```powershell
# 手動で更新
python update.py

# ローカルの記録だけ集計し、GitHubに送らずに確認
python update.py --no-push

# 自動更新の登録（PCごとに1回だけ）／解除
powershell -ExecutionPolicy Bypass -File setup_task.ps1 -PcName "ThinkPad"
Unregister-ScheduledTask -TaskName AIUsageDashboard -Confirm:$false
```

## 別のPCを足す

1. そのPCに Python と Git を入れる
2. PowerShell で
   ```powershell
   git clone https://github.com/kodaka-odaka/ai-usage-dashboard.git $HOME\ai-usage-dashboard
   powershell -ExecutionPolicy Bypass -File $HOME\ai-usage-dashboard\setup_task.ps1 -PcName "名前"
   ```
   名前はページに出るので、個人名などは避ける。初回だけGitHubへのサインインを聞かれる
3. 10分以内に、ページの「データの取り込み状況」にそのPCの行が増える。そのPCに残っている記録（Claude Codeは標準で30日分、Codexは残っている分すべて）までさかのぼって足される

コードを直すときは1台で直してpushすれば、ほかのPCは次の集計のときにpullして新しい版で動く。コードを編集中（コミットしていない変更がある）のPCは、その間だけ同期を見送る。

## 補足

- このPCの集計日時とGitHubの表示がずれたときは、まず `state/update.log` の最後を確認する。同期の失敗はタスクの終了コード1として記録する。`git add` に失敗した場合は、その回の同期をそこで止め、次回に再試行する。
- `index.lock` のエラーが続くときは、Gitやエディターの操作が終わっていることと、同じロックが残り続けていることを確認する。変更を退避してから古いロックだけをリポジトリの外に移す。更新スクリプトはロックを自動で削除しない。

- Claude Codeは初期設定で30日より古い記録を消すが、集計結果は `state/` に残るので、ダッシュボードの過去分は消えない。同じ会話の記録があとから短くなったときも、一度数えた分は残す（`update.log` に「記録が前より短くなっていた」と出る）
- PCが寝ている間は更新されない。起きたあと最初の時刻に追いつく
- 集計を入れていないPCで使ったClaude Code・Codex、クラウドで動かしたClaude Code・Codexは数えていない
- 2台とも動いていると、GitHub Pagesの更新が1時間に10回を超えることがあり、そのときは表示の反映が少し遅れる
