# watch

価格アラートはユーザーがチャートに張り付かなくて済むように数値を監視します。アラートは情報であり、決して注文ではありません：ストップアラートが鳴ってもこのツールが売却することはありません。ブラケット注文を出していればストップロスとテイクプロフィットはすでにブローカー側で待機して執行を担います。アラートはユーザーに何が起きたか、そして引け前にフラットにすべき時刻になったことを伝えます。

```bash
python3 "watch/watch.py" clock                          # NYSE 開場 / 休場、次回開場時刻
python3 "watch/watch.py" add --from-plan                # trader/plan.json からストップ・ターゲット・引け前決済を登録
python3 "watch/watch.py" add --opening-bell
python3 "watch/watch.py" add --symbol TSLA --stop 358.32
python3 "watch/watch.py" add --symbol TSLA --target 370.04
python3 "watch/watch.py" add --at 15:55 --label "flat by close" --before-close
python3 "watch/watch.py" add --symbol KO --pct 3
python3 "watch/watch.py" check                          # 終了コード 0 = いずれかが発火
python3 "watch/watch.py" quote TSLA --write             # -> trader/prices.json
python3 "watch/watch.py" quote --holdings --write       # 保有銘柄 + 計画銘柄
python3 "watch/watch.py" list
python3 "watch/watch.py" reset tsla-plan-stop
```

`--now "2026-10-19 15:55"` で時刻を固定できます（ニューヨーク時間）。`--offline DIR` でネットワークの代わりに保存済み気配ファイルを使用できます。

## 読み書きするファイル

| ファイル | 内容 |
| --- | --- |
| `trader/plan.json` | exitplan のトレード計画（`add --from-plan` で使用） |
| `trader/alerts.json` | アラートルール（このフォルダに `alerts.example.json` を同梱） |
| `trader/state/alerts.json` | どのルールがいつ鳴ったかの記録（1回だけ鳴らすため） |
| `trader/prices.json` | 最新気配値（マージ保存）。sizing と guard が使用 |
| `trader/portfolio.json` | 保有ティッカー（`quote --holdings` で使用） |

## ルール種別

| 種別 | 発火条件 | 再発火 |
| --- | --- | --- |
| `above` / `target` | 価格が `price` 以上 | `reset` 実行後、または `"rearm": true` で価格が一度下回った場合 |
| `below` / `stop` | 価格が `price` 以下 | 同上 |
| `pct_move` | 前日終値（または `ref`）から `pct` % 変動（`direction` で up / down 指定可） | 1日最大1回 |
| `time` | 取引日のニューヨーク時間が `at`（例："15:55"）を経過 | 1取引日1回 |
| `opening_bell` | NYSE が開場中 | 1取引日1回 |

`"date"` が付いたルールはそのニューヨーク日付でのみ監視されます。`--from-plan` で登録したルールには計画の日付が付くため、昨日のストップが今日誤って鳴ることはありません。`"before_close": true` を持つ `time` ルールは 13:00 短縮取引日に3時間繰り上がるため、15:55 の「flat by close」はその日には 12:55 に鳴ります。

## 気配値（Quotes）

- `yahoo`（デフォルト）：`query2.finance.yahoo.com/v8/finance/chart/<TICKER>`。無料の非公式JSONエンドポイントで、1銘柄ずつ0.5秒間隔で取得。429 時は待機して1回リトライ、それでも 429 または 5xx の場合は `query1` を試行。User-Agent は `Pilot/2.0`。
- `stooq`：`stooq.com/q/l/?s=tsla.us&f=sd2t2ohlcv&h&e=csv`。Stooq の無料CSV（2026-10-13 時点では404応答だが、復旧時に備えパーサーを保持）。
- 無料気配値は非公式で遅延しうるため、アラートやサイズ確認には適していますが注文タイミングの厳密な計測には向きません。実際の約定価格はブローカー側の価格です。`trader/prices.json` の各価格には取得時刻が保持され、guard は15分以内の価格のみ使用します。
- 両方とも利用できない場合は、自分の証券会社の画面で最新価格を確認し、`{"as_of": "...Z", "prices": {"TSLA": 366.48}}` の形式で `trader/prices.json` に書き込んでください。

## NYSE カレンダー

通常立会時間はニューヨーク時間 9:30 AM〜4:00 PM。土日および以下の休場日は休場（nyse.com/markets/hours-calendars 2026-10-13 確認）：

- 2026年：1/1、1/19、2/16、4/3（聖金曜日）、5/25、6/19、7/3（独立記念日振替）、9/7、11/26、12/25。13:00 短縮取引日：11/27、12/24。
- 2027年：1/1、1/18、2/15、3/26（聖金曜日）、5/31、6/18（ジューンティーンス振替）、7/5（独立記念日振替）、9/6、11/25、12/24（クリスマス振替）。13:00 短縮取引日：11/26。

サマータイムはツール内部で計算するため、OSのタイムゾーン設定に依存しません。上記以外の年については休場日リスト不明と表示します。

## 手順

1. exitplan が計画を書き出した直後に `add --from-plan` を実行し、登録された3つのアラート（ストップ、ターゲット、引け前決済時刻）をユーザーに復唱して確認します。
2. ポジション保有中は、数分おきに `check` を実行します。各実行では当日ルールに含まれる銘柄だけを取得し、各アラートは1回だけ鳴らします。チェックは遅延気配値を読むものでありライブフィードではないため、2回のチェックの間に価格が水準を通過する可能性があります。
3. 発火した内容を1行ずつユーザーに伝えます。ストップまたはターゲットのアラートが鳴った場合は証券会社側で注文が約定している可能性があるため、自分の証券口座画面で確認し order で約定を記録します。「Flat by close」が鳴った場合は未決済ポジションを閉じる準備をします：order の `flatten` で決済チケットを作成し、guard を通してユーザーの yes 後に手動で決済します。決して勝手に売買してはいけません。

## 実行例

2026年10月19日（月）の TSLA：10:15 AM エントリー 364.18、ストップ 358.32、ターゲット 370.04、引け前決済 15:55。`add --from-plan` で `tsla-plan-stop`、`tsla-plan-target`、`tsla-flat-by` が当日付で登録されます。10:53 の `check` では 10:52 の実価格 366.48（ストップとターゲットの間）を取得：

```
NYSE OPEN (2026-10-19 10:53 New York, regular session).
Nothing hit. 3 rule(s) watched today, TSLA $366.48.
```

15:55 PM：

```
ALERT Flat by close: it is 15:55 New York (set for 15:55), the market closes at 16:00. If TSLA is still
open, close it: order flatten --symbol TSLA builds the sell ticket, then guard and your yes.
```

通知は1回だけです。翌朝には計画の3つのアラートは監視対象外となり、`add --opening-bell` を設定していれば 9:30 に寄り付きベルが鳴ります。

## ルール

- アラートは価格や時刻に関する事実であり、事実としてそのまま伝えること。
- 無料の遅延・非公式気配値を決してライブ価格として提示しないこと。
- 新しいルールを登録したら必ずユーザーに確認すること（ティッカー、種別、水準、日付）。

## 決して行わないこと

注文の発注・取消・変更、気配値をライブと称すること、今後の価格予測は一切行いません。

## 安全性

- 本ツールは投資補助ツールであり、投資助言ではありません。PASS はルールチェックの結果であり、推奨ではありません。
- 本パックは分析から注文チケット作成・記録までのみを行い、自動発注機能は一切含みません。実際の発注は必ずユーザー自身が自分の証券会社の画面・アプリから手動で行います。
- デフォルトはペーパートレード記録（`"paper": true`）です。本番取引の記録へ切り替える場合は、ユーザー自身の判断で設定ファイルを変更してください。
- order がチケットを承認・記録するのは、guard が当日その注文に PASS を出し、ユーザーがチャット上でその1件の注文に対して明示的に yes と入力した場合のみです。
- 設定で許可されユーザーが確認しない限り、オプション取引、信用取引、空売り、レバレッジは計画・許容しません。
