# Pilot
### 数千のチャート・速報ニュースを追跡して、エントリーとエグジットのタイミングを計り、あらゆる結果を予測するAIスキルです

すべてのツールは標準ライブラリのみのPythonで書かれており、Yahoo Financeのチャート、Nasdaq Traderの銘柄リスト、SEC EDGAR、米下院書記官の公開データを読み取ります。

数千のチャートからセットアップをスキャンし、監視銘柄の速報ニュースを追跡します。さらにセットアップを足ごとに監視してエントリーの瞬間を伝え、別のツールが入る前にストップとターゲットを設定します。

1ドルもリスクに晒す前に、その銘柄自身の直近の足データから当日の残りセッションを10,000回リプレイし、さらに過去に同じセットアップが発生した全日程も再検証して、率直な勝率を提示する「タイムマシン」機能も実装しました。

Pilotは**分析から手動発注用チケットの作成・記録まで**を行うためのスキルであり、自動発注機能は一切含みません。実際に資産が動くスキルではないので安心してご利用いただけます。

## 導入手順

1. リポジトリをクローンします：

```bash
git clone https://github.com/MqzH1r4/pilot.git
cd pilot
```

2. クローンした`pilot`フォルダを**Antigravity**などの`AGENTS.md`に対応したIDEでワークスペースとして開きます。
3. あなたが信頼しているAIモデルを選択し、チャットで「市場をスキャンして」「TSLAのニュースはある？」「タイムマシンを回して」などと話しかけるだけで、対応する手順書に沿ってツールが実行されます。
4. 初回のみSEC 開示情報ツール（ニュースの 8-K、決算アナリスト）を使う場合は`trader/config.json`に`"sec_user_agent": "Your Name you@example.com"`を記載するか、環境変数`SEC_USER_AGENT`を設定します。

各ツールの詳しい説明は各フォルダの`README.md`にあります（例：`screener/README.md`）が、チャットで自然言語で話しかけることで使用できるように実装しました！

ツールはPython 3.8以上で動作し`pip install`は一切不要です。時刻の内部計算や設定ファイルは米国サマータイムに自動対応するためニューヨーク時間（ET）基準で管理し、画面への表示時刻はJSTを主表示、ETも併記で出力します。SECツール（ニュースの開示書類、決算アナリスト）はユーザー識別のために名前とメールアドレスを求めます`trader/config.json`に`"sec_user_agent": "Your Name you@example.com"`と記載するか、環境変数`SEC_USER_AGENT`を設定してください。

## 12のツール一覧

| 名前 | 役割 | 内容 |
| --- | --- | --- |
| `/screener` | チャートスキャナー | 数千のチャートからセットアップをスキャン（オープニングレンジ・ブレイクアウト、フラッグ、売られすぎ反発）。 |
| `/catalyst` | ニュースモニター | 監視銘柄の速報ニュースを追跡し、値動きの要因を抽出。 |
| `/trigger` | エントリータイマー | セットアップを足ごとに監視し、エントリーの瞬間を通知。 |
| `/exitplan` | エグジットプランナー | エントリー前にストップとターゲットを設定し、出口戦略を明確化。 |
| `/replay` | タイムマシン | 1ドルもリスクに晒す前に、10,000回のシミュレーションと過去の全発生事例をリプレイ。 |
| `/guard` | リスクマネージャー | すべての取引を自分のルール上限に照らしてチェックし、超過分をブロック。 |
| `/sizing` | 予算マネージャー | 予算と1トレードあたりの最大損失額に合わせて株数を自動計算。 |
| `/order` | 注文チケットマネージャー | リスクチェック済みの注文を手動発注用チケットとして表示し、判断ログと約定履歴を記録。 |
| `/watch` | 価格アラート | 指定価格・ストップ・寄り付きベルに到達したときに通知。 |
| `/earnings` | 決算アナリスト | 決算報告書を読み取り、前期・前年同期から何が変わったかを要約。 |
| `/congress` | ペロシ・トラッカー | 米国議会議員の株式売買開示（PTR）が公開された直後に読み取り。 |
| `/notify` | macOS バックグラウンド通知 | Antigravity を閉じていても `launchd` で `congress` / `watch` / `catalyst` を定期監視し、macOS 通知センターへ通知。 |

## 使い方

Pilot の基本的な使い方は、**IDE のチャットで AI エージェントに自然言語で話しかけるだけ**です。プロジェクト直下の`AGENTS.md`をもとに、AI エージェントが意図に合ったツールと手順書を自動で選んで実行します。

- 「市場をスキャンして」「今日注目すべき銘柄は？」
- 「TSLA のニュースはある？」「決算を分析して」
- 「入るタイミングを教えて」「ストップとターゲットを設定して」
- 「タイムマシンを回して」「何株買えばいい？」「注文をチェックして」

すべての出力はプロジェクト内の`trader/`フォルダに保存され、各ツールが前のツールの出力を自動で引き継ぎます：

```
screener -> catalyst -> trigger -> exitplan -> replay -> sizing -> guard -> order   （1トレードの流れ）
watch: ストップ、ターゲット、引け前決済                                               （ポジション保有中）
catalyst / earnings / congress                                                      （定期スケジュール実行）
```

## 特定の機能を確実に使いたい場合

自然言語での対話ではなく、**特定の機能やオプションを確実に指定して実行したい場合**は、以下のコマンドを直接実行してください。すべて標準ライブラリのみのPythonで動作し、データ取得ツールは公開エンドポイントに配慮したアクセスを行います。

```bash
python3 screener/screener.py universe                                # 米国株 約5,900銘柄（Nasdaq Trader）
python3 screener/screener.py daily                                   # 寄り付き前セットアップ（全銘柄）
python3 screener/screener.py orb --at 10:15                          # 現時点のオープニングレンジ・ブレイクアウト
python3 catalyst/catalyst.py --tickers TSLA --hours 12                  # ヘッドライン、8-K、当日の値動き
python3 trigger/trigger.py check TSLA --setup orb                   # waiting / triggered / expired
python3 trigger/trigger.py watch TSLA --every 30                    # トリガー発火まで足ごとに監視
python3 exitplan/exitplan.py plan --stop or-mid --target 1R --write     # -> trader/plan.json
python3 replay/replay.py run --write                  # 10,000回リプレイ + 過去検証
python3 sizing/sizing.py --write                                  # -> trader/orders.json
python3 guard/guard.py                                           # 注文ごとの PASS / BLOCK
python3 order/order.py show                                   # チケット表示（READY / 未承認）
python3 watch/watch.py add --from-plan                        # ストップ、ターゲット、引け前決済
python3 watch/watch.py check                                  # 到達したアラートを1回だけ通知
python3 earnings/earnings.py TSLA                                   # 四半期業績、成長率、EPS
python3 congress/congress.py index --member pelosi                     # 今年のPTR一覧
python3 notify/notify.py install congress --name pelosi -- --member pelosi --read  # macOS バックグラウンド通知（launchd）
```

## 注意事項

**投資助言ではありません。** 本ソフトウェアは公開データを読み取り計算を行うツールにすぎません。あなたの状況を知ることはなく、未来を予測することもできません。デイトレードを行う人の大半は損失を出します。資金を失う可能性があります。判断はすべて自己責任で行い、助言が必要な場合は有資格の専門家にご相談ください。

**自動発注は一切行いません。** 本パックは分析、サイズ計算、リスクチェック、および手動発注用チケットの作成・記録のみを行います。ブローカーのAPI接続や自動発注機能は含まれておらず、実際の発注は常にユーザー自身が自分の証券会社の画面・アプリから手動で行います。`/order`のチケット承認も、`/guard`が PASS し、ユーザーがチャット上で明示的に`yes`と入力した後にのみ記録されます。明示的に有効化しない限り、オプション・信用・空売り・レバレッジは計画・許容しません。

**ペーパー記録がデフォルト。** `config.example.json`では`"paper": true`がデフォルトです。証券口座のAPIキーやパスワードは不要であり、チャットにも決して入力しないでください。

**Time Machineはシミュレーションであり予測ではありません。** その銘柄自身の直近60日分の5分足から構築されています。決算発表、売買停止、突発ニュースなど、過去60日に起きなかった事象が未来に起こることはあります。確率はあくまで現実確認の目安として扱い、保証とはみなさないでください。

**ストップは計画であり保証ではありません。** 急変動相場やギャップを跨ぐ場面では、ストップ注文は指定価格より大きく不利な価格で約定することがあります。表示される最大損失はストップ価格で約定した場合の目安です。

**データは無料・非公式です。** Yahoo Finance のチャートエンドポイントは公式APIではないため、遅延・仕様変更・レート制限が発生する可能性があります。スキャナーとエントリータイマーはティック単位ではなく1分足・5分足を使用します。重要な判断の前には必ずブローカーの画面で確認してください。

**デイトレード規制。** FINRAは2026年6月4日に$25,000のPDT最低残高要件を撤廃しましたが、ブローカーによっては2027年10月20日まで段階的に移行するため旧ルールが適用される場合があります。該当する場合は`"pdt_guard": true`を設定すると`/guard`がデイトレード回数をカウントします。

**議会議員の取引は公開情報でありインサイダー情報ではありません。** 議員はSTOCK法に基づき、$1,000 を超える取引を45日以内に開示する義務があります。ペロシ・トラッカーはその公開書類が投稿された直後に読み取るものです。

**税金。** デイトレードの利益は短期キャピタルゲイン扱いとなり、頻繁な売買はウォッシュセール（仮装売買）の対象になりやすくなります。本ツールは税務助言ではありません。

## ファイル構成

```
screener/     README.md, screener.py
catalyst/     README.md, catalyst.py
trigger/      README.md, trigger.py
exitplan/     README.md, exitplan.py
replay/       README.md, replay.py
guard/        README.md, guard.py
sizing/       README.md, sizing.py, config.example.json, targets.example.json
order/        README.md, order.py
watch/        README.md, watch.py, alerts.example.json
earnings/     README.md, earnings.py, metrics.example.json
congress/     README.md, congress.py
notify/       README.md, notify.py
AGENTS.md     IDE の AI エージェント向け指示書（言葉から手順書への対応表）
```

Copyright (c) 2026 "Pilot" by Hiraku Matsuo from Cerinal Japan. All Rights Reserved.

Pilot の改変・再配布は禁止します（詳細は [LICENSE](LICENSE) を参照）。

Cerinalは、新しい Web サービス「PBC」を 2027年1月9日（109、ワンオクの日）に公開予定です。ぜひ公開日以降に https://www.cerinal.com/ にアクセスしてみてください。J
