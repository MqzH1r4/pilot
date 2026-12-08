# notify

Antigravity やターミナルを閉じていても、macOS の `launchd` を使って `congress`・`watch`・`catalyst` をバックグラウンドで定期実行し、新着開示・価格アラート・速報ニュースがあったときだけ **macOS 通知センター** に通知を送るツールです。標準ライブラリのみの Python で動作します（macOS 専用）。

## 主なコマンド

```bash
# 通知テスト（macOS 通知センターの許可確認）
python3 "notify/notify.py" test

# ペロシ氏の新着開示（PTR）を1時間ごとに監視して macOS 通知
python3 "notify/notify.py" install congress --name pelosi --every 3600 -- --member pelosi --read

# 価格アラート（watch）を1分ごとに監視して macOS 通知
python3 "notify/notify.py" install watch --name alerts --every 60

# ウォッチリストの速報ニュース（catalyst）を15分ごとに監視して macOS 通知
python3 "notify/notify.py" install catalyst --name news --every 900

# 登録中のバックグラウンド通知を一覧表示
python3 "notify/notify.py" list

# 特定の通知ジョブを停止・削除（すべて削除する場合は --all）
python3 "notify/notify.py" remove pelosi
python3 "notify/notify.py" remove --all
```

## 対象ツールと既定のチェック間隔

| 対象（target） | 実行されるツール | 既定の実行間隔（`--every`） | 通知されるタイミング |
| --- | --- | --- | --- |
| `congress` | `congress/congress.py new --json` | `3600` 秒（1時間） | 未確認の新しい開示書類（PTR）が公開されたとき |
| `watch` | `watch/watch.py check --json` | `60` 秒（1分） | `trader/alerts.json` のストップ・ターゲット・価格・時刻条件に到達したとき |
| `catalyst` | `catalyst/catalyst.py --json` | `900` 秒（15分） | 監視銘柄に未読の新着ニュース・8-K が届いたとき |

## 読み書きするファイル

- `~/Library/LaunchAgents/com.pilot.notify.<ジョブ名>.plist`：macOS `launchd` の定期実行設定ファイル
- `trader/logs/notify-<ジョブ名>.log`：通知履歴・エラーログ
- `trader/logs/launchd-<ジョブ名>.log`：`launchd` の標準出力・標準エラーログ

## 手順（AI エージェント向け）

1. ユーザーから「Antigravity を閉じていても通知して」「ペロシが開示したら macOS で通知して」「バックグラウンド通知を設定して」などの依頼を受けたら、まず対象（`congress` / `watch` / `catalyst`）と条件（議員名・監視間隔など）を確認する。
2. `notify/notify.py install ...` で `launchd` にジョブを登録する。
   - `watch` を登録する場合は、事前に `trader/alerts.json` にアラートが登録されているか確認する。
   - `catalyst` を登録する場合は、事前に `trader/watchlist.json` 等が存在するか確認し、SEC 8-K も含める場合は `trader/config.json` に `sec_user_agent` が設定されていることを確認する。
3. 必要に応じて `notify/notify.py test` でテスト通知を送り、ユーザーに macOS の通知バナーが届くか確認してもらう（届かない場合は「システム設定 > 通知 > スクリプトエディタ」で通知を許可するよう案内する）。
4. 停止や一覧確認を求められたら `notify/notify.py list` / `notify/notify.py remove <ジョブ名>` を使う。

## 注意事項

- macOS（`darwin`）専用です。Mac がスリープ中または電源オフの間は実行されず、スリープ解除後の次回チェック時に未確認分がまとめて通知されます。
- 既読管理は各ツール（`trader/state/pelosi.json`、`trader/state/alerts.json`、`trader/state/news.json`）が行うため、同じ内容が何度も重複通知されることはありません。
- 本ツールは通知のみを行い、自動発注は一切行いません。
