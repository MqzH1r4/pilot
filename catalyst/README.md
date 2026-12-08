# catalyst

どれほど完璧に見えるチャートでも、決算発表日・売買停止・訴訟によって大きくギャップする可能性があります。セットアップを実際のトレードに進める前に、このツールはウォッチリスト内の各銘柄について最も早く材料が流れる2つのフィードを読み取り、新着情報だけを伝えます。当日の前日比騰落率も併せて出力するため、ヘッドラインと値動きを並べて確認できます。

このフォルダ内のツール（標準ライブラリのみのPython、APIキー不要）：

```bash
python3 "catalyst/catalyst.py"                         # watchlist + plan + portfolio
python3 "catalyst/catalyst.py" --tickers TSLA NVDA --hours 12
python3 "catalyst/catalyst.py" --no-sec --json
```

## 読み書きするファイル・フィード

| ファイル / フィード | 内容 |
| --- | --- |
| `--tickers` または `trader/watchlist.json` | スキャナーのヒット銘柄（screener） |
| `trader/plan.json` | 計画中のトレード（exitplan） |
| `trader/portfolio.json` | 保有ポジション（order が約定を記録） |
| Yahoo Finance ヘッドライン RSS | `https://feeds.finance.yahoo.com/rss/2.0/headline?s=TSLA&region=US&lang=en-US` |
| Yahoo Finance チャートエンドポイント | 前日終値に対する直近価格（非公式、遅延あり） |
| SEC EDGAR 企業 Atom フィード | デフォルトは 8-K（`--forms 8-K,10-Q` で拡張可能）。`trader/config.json` の `sec_user_agent` または環境変数 `SEC_USER_AGENT` が必要（未設定時は注記付きでスキップ） |
| `trader/state/news.json` | 表示済みアイテム（30日間保持）と各銘柄の CIK |

## ルール

- **ヘッドラインは手がかりであり、事実そのものではない。** ユーザーに出来事を伝える前に、記事本文や開示書類を開いて確認すること。情報源を引用しリンクを添えること。有料壁で読めなかった記事を推測で要約せず、読めなかった旨を正直に伝えること。
- **開示書類（ファイリング）はヘッドラインに優先する。** 8-K とニュース見出しの内容が食い違う場合、企業がSECに提出した 8-K が一次情報である。
- **影響範囲を明示する。** 各アイテムには関連ティッカーとタグ（earnings、analyst、legal、deal、capital、people、risk、halt、regulatory、macro）が付与される。`!` マーク付きの開示書類は重要な 8-K 項目を含む：決算結果（2.02）、役員異動（5.02）、減損（2.06）、上場廃止通知（3.01）、過去財務諸表の信頼性喪失（4.02）、破産（1.03）、サイバーインシデント（1.05）。
- **MOVING** は前日終値から 3% 以上動いている銘柄を示す（`--move-pct` で変更可能）。ニュースがないのに大きく動いている場合も必ず言及する。
- **予測はしない。** 公開された事実と前日終値からの乖離だけを報告し、今後の株価動向を予測しないこと。

## 手順

1. チェックを実行：`python3 "catalyst/catalyst.py"`。終了コード 1 は新着なしを意味する。`--all` で既読分も表示、`--json` で機械可読出力、`--dry-run` で状態ファイルを更新せずに実行。
2. 重要なアイテムを優先して読む：すべての `!` 開示書類、earnings / halt / legal / regulatory / risk タグ付き記事、およびすべての MOVING 銘柄。
3. ティッカーごとに簡潔なブリーフを作成する：何が起きたか、情報源とリンク、騰落率、セットアップに対する意味合いを1行（例：「今週決算発表があるため、オーバーナイトのギャップでストップを飛び越えるリスクがある」）。
4. トレードの前提を変える材料（保有期間内の決算発表、売買停止、増資など）があれば、`/trigger` や `/exitplan` に進む前に必ず伝える。ヘッドラインだけで行動してはいけない。

ザラ場中は15分ごとに `/catalyst` を実行するか、毎朝の寄り付き前に定期実行します。

## 実行例

2026年10月19日（月）、TSLA が 10:15 AM ET にオープニングレンジをブレイクアウト。10:15 のチェック（Yahoo Finance の TSLA フィード、8:00 以降16件）では以下の実記事が上位に表示：「Meta and Musk earnings and September pending home sales: What to Watch」（8:00、earnings）、「Tesla-SpaceX Merger Mania Strikes Wall Street Ahead of Earnings」（8:04、earnings、deal）、「Tech Stock Rebound Nudges US Equity Futures Mostly Higher Pre-Bell」（8:02、macro）。ブリーフ例：「Teslaは今週決算発表予定のため夜間ギャップのリスクあり。本日のデイトレードは引け前に決済するため決算跨ぎはしない。新規8-Kなし。」10:52 時点の価格行は `TSLA 366.48 +3.31% vs yesterday's close 354.72 at 10:52 ET  MOVING`。ニュースがない銘柄は水増しせず「ニュースなし」と報告する。

## 決して行わないこと

- 記事内容、引用、数値を捏造・誇張しないこと。
- ニュースを理由に注文を出したり、売買を勧めたりしないこと。
- サーバーに負荷をかけないこと（1銘柄1フィード1リクエスト、呼び出し間に待機を入れ、SECの秒間10リクエスト制限を大きく下回る設計）。

## 安全性

本ツールは教育および補助ツールであり、投資助言ではありません。このツールは情報の読み取りと報告のみを行います。本パックに自動発注機能はなく、`/order` も手動発注用チケットの作成と記録のみを行います（`/guard` の PASS とユーザーによる明示的な yes が必要）。
