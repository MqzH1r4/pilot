#!/usr/bin/env python3

import argparse
import csv
import datetime
import gzip
import io
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

UA = "Mozilla/5.0 (compatible; Pilot/2.0)"
PAUSE = 0.5
BACKOFF = 2.0
YAHOO_HOSTS = ("query2.finance.yahoo.com", "query1.finance.yahoo.com")
HHMM = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")

NYSE_HOLIDAYS = {
    "2026-01-01": "元日",
    "2026-01-19": "キング牧師記念日",
    "2026-02-16": "ワシントン誕生日",
    "2026-04-03": "聖金曜日",
    "2026-05-25": "戦没将兵追悼記念日",
    "2026-06-19": "ジューンティーンス",
    "2026-07-03": "独立記念日（振替休日）",
    "2026-09-07": "レイバー・デー",
    "2026-11-26": "感謝祭",
    "2026-12-25": "クリスマス",
    "2027-01-01": "元日",
    "2027-01-18": "キング牧師記念日",
    "2027-02-15": "ワシントン誕生日",
    "2027-03-26": "聖金曜日",
    "2027-05-31": "戦没将兵追悼記念日",
    "2027-06-18": "ジューンティーンス（振替休日）",
    "2027-07-05": "独立記念日（振替休日）",
    "2027-09-06": "レイバー・デー",
    "2027-11-25": "感謝祭",
    "2027-12-24": "クリスマス（振替休日）",
}
NYSE_EARLY_CLOSE = {
    "2026-11-27": "感謝祭の翌日",
    "2026-12-24": "クリスマス・イブ",
    "2027-11-26": "感謝祭の翌日",
}
WEEKDAYS_JA = ("月曜日", "火曜日", "水曜日", "木曜日", "金曜日", "土曜日", "日曜日")
CALENDAR_YEARS = (2026, 2027)
OPEN = datetime.time(9, 30)
CLOSE = datetime.time(16, 0)
EARLY = datetime.time(13, 0)


class AlertError(Exception):
    pass


def _nth_sunday(year, month, n):
    d = datetime.date(year, month, 1)
    d += datetime.timedelta(days=(6 - d.weekday()) % 7)
    return d + datetime.timedelta(weeks=n - 1)


def eastern_offset(utc):
    y = utc.year
    start = datetime.datetime.combine(_nth_sunday(y, 3, 2), datetime.time(7, 0))
    end = datetime.datetime.combine(_nth_sunday(y, 11, 1), datetime.time(6, 0))
    naive = utc.replace(tzinfo=None)
    return -4 if start <= naive < end else -5


def to_eastern(utc):
    return utc.replace(tzinfo=None) + datetime.timedelta(hours=eastern_offset(utc))


def to_jst(utc):
    if utc.tzinfo is not None:
        utc = utc.astimezone(datetime.timezone.utc)
    return utc.replace(tzinfo=None) + datetime.timedelta(hours=9)


def eastern_to_utc(local):
    for off in (-4, -5):
        utc = local - datetime.timedelta(hours=off)
        if eastern_offset(utc) == off:
            return utc
    return local + datetime.timedelta(hours=5)


def fmt_jst_et_dt(utc):
    return "%s JST（%s ET）" % (to_jst(utc).strftime("%Y-%m-%d %H:%M"), to_eastern(utc).strftime("%H:%M"))


def fmt_jst_et_time(day, t):
    et = datetime.datetime.combine(day, t)
    jst = to_jst(eastern_to_utc(et))
    prefix = "翌 " if jst.date() > day else ""
    return "%s%s JST（%s ET）" % (prefix, jst.strftime("%H:%M"), et.strftime("%H:%M"))


def fmt_utc_stamp(raw):
    if not raw or not re.match(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$", raw):
        return raw or ""
    return fmt_jst_et_dt(datetime.datetime.strptime(raw, "%Y-%m-%dT%H:%M:%SZ"))


def parse_now(text):
    if not text:
        return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0, tzinfo=None)
    t = text.strip().replace("Z", "+00:00")
    try:
        dt = datetime.datetime.fromisoformat(t)
    except ValueError:
        raise AlertError("--now には \"2026-10-19 10:15\"（ニューヨーク時間）または ...Z（UTC）のような時刻を指定してください")
    if dt.tzinfo is None:
        return eastern_to_utc(dt)
    return (dt - dt.utcoffset()).replace(tzinfo=None)


def trading_day(d):
    if d.weekday() >= 5:
        return False, "週末"
    name = NYSE_HOLIDAYS.get(d.isoformat())
    if name:
        return False, "NYSE 休場日: " + name
    return True, ""


def session(d):
    ok, _ = trading_day(d)
    if not ok:
        return None
    return OPEN, (EARLY if d.isoformat() in NYSE_EARLY_CLOSE else CLOSE)


def market_status(now_utc):
    local = to_eastern(now_utc)
    d = local.date()
    ok, reason = trading_day(d)
    st = {"now_new_york": local.strftime("%Y-%m-%d %H:%M"), "date": d.isoformat(),
          "weekday": WEEKDAYS_JA[local.weekday()], "calendar_known": d.year in CALENDAR_YEARS,
          "open": False, "reason": reason, "early_close": NYSE_EARLY_CLOSE.get(d.isoformat())}
    s = session(d)
    if s:
        o, c = s
        st["opens"], st["closes"] = o.strftime("%H:%M"), c.strftime("%H:%M")
        if o <= local.time() < c:
            st["open"] = True
            st["reason"] = "通常取引時間"
        elif local.time() < o:
            st["reason"] = "開場前"
        else:
            st["reason"] = "取引終了後"
    nd = d if (s and local.time() < s[0]) else d + datetime.timedelta(days=1)
    for _ in range(15):
        if session(nd):
            st["next_open"] = "%s 09:30" % nd.isoformat()
            break
        nd += datetime.timedelta(days=1)
    return st


def stooq_url(sym):
    return "https://stooq.com/q/l/?s=%s.us&f=sd2t2ohlcv&h&e=csv" % sym.lower().replace(".", "-")


def yahoo_url(sym, host=YAHOO_HOSTS[0]):
    return "https://%s/v8/finance/chart/%s?range=1d&interval=1d" % (host, sym.upper().replace(".", "-"))


def parse_stooq(text, sym):
    rows = list(csv.DictReader(io.StringIO(text.strip())))
    if not rows:
        raise AlertError("Stooq から %s のデータが返されませんでした" % sym)
    r = {k.strip().lower(): (v or "").strip() for k, v in rows[0].items() if k}
    close = r.get("close", "")
    if not close or close.upper() == "N/D":
        raise AlertError("Stooq に %s のデータがありません（ティッカーを確認してください）" % sym)

    def f(k):
        v = r.get(k, "")
        try:
            return float(v)
        except ValueError:
            return None
    return {"symbol": sym.upper(), "price": float(close), "open": f("open"), "high": f("high"),
            "low": f("low"), "prev_close": None, "time": ("%s %s" % (r.get("date", ""), r.get("time", ""))).strip(),
            "source": "stooq"}


def parse_yahoo(text, sym):
    try:
        data = json.loads(text)
        res = data["chart"]["result"]
    except (ValueError, KeyError, TypeError):
        raise AlertError("Yahoo から %s の予期しない応答が返されました" % sym)
    if not res:
        err = (data.get("chart") or {}).get("error") or {}
        raise AlertError("Yahoo に %s のデータがありません: %s" % (sym, err.get("description", "不明なティッカー")))
    m = res[0].get("meta", {})
    price = m.get("regularMarketPrice")
    if price is None:
        raise AlertError("Yahoo に %s の価格データがありません" % sym)
    t = m.get("regularMarketTime")
    when = (datetime.datetime.fromtimestamp(t, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            if t else "")
    q = (res[0].get("indicators", {}).get("quote") or [{}])[0]
    opens = [x for x in (q.get("open") or []) if x is not None]
    return {"symbol": sym.upper(), "price": float(price), "open": opens[0] if opens else None,
            "high": m.get("regularMarketDayHigh"), "low": m.get("regularMarketDayLow"),
            "prev_close": m.get("previousClose") or m.get("chartPreviousClose"), "time": when,
            "currency": m.get("currency"), "source": "yahoo"}


_urlopen = urllib.request.urlopen
_sleep = time.sleep


def _get(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
    try:
        with _urlopen(req, timeout=timeout) as r:
            return 200, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        try:
            body = e.read().decode("utf-8", "replace")
        except Exception:
            body = ""
        finally:
            try:
                e.close()
            except Exception:
                pass
        return e.code, body
    except urllib.error.URLError as e:
        raise AlertError("%s に接続できませんでした: %s" % (url.split("/")[2], e.reason))


def fetch(url, timeout=20):
    code, text = _get(url, timeout)
    if code != 200:
        raise AlertError("%s が HTTP %d を返しました" % (url.split("?")[0], code))
    return text


def fetch_yahoo(sym, timeout=20):
    last = None
    for host in YAHOO_HOSTS:
        url = yahoo_url(sym, host)
        code, text = _get(url, timeout)
        if code == 429:
            _sleep(BACKOFF)
            code, text = _get(url, timeout)
        if code == 200:
            return text
        if code == 404 and text.strip().startswith("{"):
            return text
        last = (url, code)
        if code != 429 and code < 500:
            break
    raise AlertError("%s が HTTP %d を返しました" % (last[0].split("?")[0], last[1]))


def _offline_text(folder, source, sym):
    ext = "csv" if source == "stooq" else "json"
    base = os.path.join(folder, "%s-%s.%s" % (source, sym, ext))
    if os.path.exists(base):
        with open(base, encoding="utf-8") as fh:
            return fh.read()
    if os.path.exists(base + ".gz"):
        with gzip.open(base + ".gz", "rt", encoding="utf-8") as fh:
            return fh.read()
    raise AlertError("オフライン用の気配値ファイルが見つかりません: %s" % base)


def get_quotes(symbols, source="yahoo", offline=None, pause=PAUSE):
    quotes, errors = {}, []
    for i, sym in enumerate(symbols):
        sym = sym.upper()
        try:
            if offline:
                text = _offline_text(offline, source, sym)
            else:
                if i and pause:
                    _sleep(pause)
                text = fetch(stooq_url(sym)) if source == "stooq" else fetch_yahoo(sym)
            quotes[sym] = parse_stooq(text, sym) if source == "stooq" else parse_yahoo(text, sym)
        except AlertError as e:
            errors.append(str(e))
    return quotes, errors


def write_prices(path, quotes, now_utc, source):
    old = {}
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as fh:
                old = json.load(fh)
        except (ValueError, OSError):
            old = {}
    prices = dict(old.get("prices", {}))
    detail = dict(old.get("detail", {}))
    stamp = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    for s, q in quotes.items():
        prices[s] = q["price"]
        detail[s] = {"prev_close": q.get("prev_close"), "time": q.get("time"), "source": q.get("source"),
                     "fetched": stamp}
    doc = {"as_of": stamp, "source": source,
           "note": ("アラートおよびポジションサイズ確認用の遅延気配値です。実際の約定価格は証券会社の価格になります。"
                    "detail.fetched は各価格を取得した時刻です。"),
           "prices": prices, "detail": detail}
    _write(path, doc)
    return doc


def _write(path, doc):
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    os.replace(tmp, path)


def _read(path, default):
    if not path or not os.path.exists(path):
        return default
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except ValueError as e:
        raise AlertError("%s は有効な JSON ではありません: %s" % (path, e))


PRICE_TYPES = {"above", "below", "stop", "target", "pct_move", "opening_bell", "time"}
NO_QUOTE = {"opening_bell", "time"}


def _hhmm(text):
    m = HHMM.match(str(text or "").strip())
    if not m:
        return None
    return datetime.time(int(m.group(1)), int(m.group(2)))


def validate(rule):
    t = rule.get("type")
    if t not in PRICE_TYPES:
        raise AlertError("ルール %s: 不明な種別 %r です" % (rule.get("id"), t))
    if t not in NO_QUOTE and not rule.get("symbol"):
        raise AlertError("ルール %s には symbol（銘柄コード）が必要です" % rule.get("id"))
    if t in ("above", "below", "stop", "target") and not isinstance(rule.get("price"), (int, float)):
        raise AlertError("ルール %s には数値の price（価格）が必要です" % rule.get("id"))
    if t == "pct_move" and not isinstance(rule.get("pct"), (int, float)):
        raise AlertError("ルール %s には数値の pct（変動率）が必要です" % rule.get("id"))
    if t == "time" and _hhmm(rule.get("at")) is None:
        raise AlertError("ルール %s の \"at\" には \"15:55\" のようなニューヨーク時間を指定してください" % rule.get("id"))
    if rule.get("date") and not re.match(r"^\d{4}-\d{2}-\d{2}$", str(rule["date"])):
        raise AlertError("ルール %s: date は YYYY-MM-DD 形式で指定してください" % rule.get("id"))


def active(rule, today):
    return not rule.get("date") or str(rule["date"]) == today


def _rang_today(stamp, today):
    if not stamp:
        return False
    try:
        utc = datetime.datetime.strptime(stamp[:19], "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return stamp[:10] == today
    return to_eastern(utc).date().isoformat() == today


def ring_time(rule, status):
    at = _hhmm(rule.get("at"))
    if rule.get("before_close") and status.get("early_close"):
        at = (datetime.datetime.combine(datetime.date(2000, 1, 1), at) - datetime.timedelta(hours=3)).time()
    return at


def evaluate(rules, quotes, status, state, now_utc):
    state = json.loads(json.dumps(state or {}))
    rung = state.setdefault("rung", {})
    today = status["date"]
    local = to_eastern(now_utc)
    stamp = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    rings = []
    for r in rules:
        validate(r)
        rid = r.get("id") or "%s-%s" % (r.get("symbol", "market"), r["type"])
        if not active(r, today):
            continue
        typ = {"stop": "below", "target": "above"}.get(r["type"], r["type"])
        if typ == "opening_bell":
            if status["open"] and not _rang_today(rung.get(rid), today):
                early_note = ("（本日は %s 短縮取引終了: %s）" % (fmt_jst_et_time(local.date(), EARLY), status["early_close"])
                              if status.get("early_close") else "")
                rings.append({"id": rid, "symbol": "", "message": "オープニングベル: %s、NYSE が開場しました%s。"
                              % (fmt_jst_et_dt(now_utc), early_note)})
                rung[rid] = stamp
            continue
        if typ == "time":
            at = ring_time(r, status)
            if status.get("opens") and local.time() >= at and not _rang_today(rung.get(rid), today):
                label = r.get("label") or "時刻アラート"
                d = local.date()
                msg = "%s: %s、設定時刻 %s" % (label, fmt_jst_et_time(d, local.time()), fmt_jst_et_time(d, at))
                msg += ("、市場は %sに終了します。" % fmt_jst_et_time(d, _hhmm(status["closes"]))) if status["open"] else \
                    "、本日の市場は終了しています。"
                sym = str(r.get("symbol") or "").upper()
                if sym:
                    msg += (" %s のポジションがまだ残っている場合は決済してください: order flatten --symbol %s で売りチケットを作成し、"
                            "guard の確認とあなたの yes の後に発注してください。" % (sym, sym))
                rings.append({"id": rid, "symbol": sym, "message": msg})
                rung[rid] = stamp
            continue
        sym = r["symbol"].upper()
        q = quotes.get(sym)
        if not q:
            continue
        p = q["price"]
        if typ in ("above", "below"):
            hit = p >= r["price"] if typ == "above" else p <= r["price"]
            if hit and rid not in rung:
                word = "以上" if typ == "above" else "以下"
                label = {"stop": "ストップ", "target": "ターゲット"}.get(r["type"], "アラート水準")
                rings.append({"id": rid, "symbol": sym, "message": "%s %s $%.2f: %s $%s %sに到達しました%s。"
                              % (sym, "現在値" if status["open"] else "直近値", p, label, _n(r["price"]), word,
                                 ("（" + r["note"] + "）") if r.get("note") else "")})
                rung[rid] = stamp
            elif not hit and rid in rung and r.get("rearm"):
                del rung[rid]
        elif typ == "pct_move":
            ref = r.get("ref") or q.get("prev_close") or q.get("open")
            if not ref:
                continue
            move = 100.0 * (p / float(ref) - 1)
            want = r.get("direction")
            hit = abs(move) >= r["pct"] and (not want or (want == "up") == (move > 0))
            if hit and not _rang_today(rung.get(rid), today):
                rings.append({"id": rid, "symbol": sym, "message": "%s が %+.2f%% 変動し $%.2f になりました（基準 $%.2f）。"
                              % (sym, move, p, float(ref))})
                rung[rid] = stamp
    state["last_check"] = stamp
    return rings, state


def _n(x):
    x = float(x)
    return str(int(x)) if x == int(x) else "%.2f" % x


def rules_from_plan(plan, cfg_flat_by=None):
    if not isinstance(plan, dict) or not plan.get("symbol"):
        raise AlertError("トレード計画に symbol がありません（先に exitplan を実行してください）")
    sym = str(plan["symbol"]).upper()
    out = []
    for key, typ, word in (("stop", "stop", "plan stop"), ("target", "target", "plan target")):
        v = plan.get(key)
        if not isinstance(v, (int, float)) or v <= 0:
            raise AlertError("トレード計画に %s がありません（exitplan を実行してください）" % key)
        label = plan.get("%s_label" % key)
        out.append({"id": "%s-plan-%s" % (sym.lower(), key), "symbol": sym, "type": typ, "price": float(v),
                    "note": word + (": " + label if label else "")})
    flat = plan.get("flat_by") or cfg_flat_by or "15:55"
    if _hhmm(flat) is None:
        raise AlertError("トレード計画の flat_by %r は 15:55 のような時刻形式ではありません" % flat)
    out.append({"id": "%s-flat-by" % sym.lower(), "symbol": sym, "type": "time", "at": flat,
                "label": "flat by close", "before_close": True})
    if plan.get("date"):
        for r in out:
            r["date"] = str(plan["date"])
    return out


def holdings(a):
    syms = []
    pf = _read(a.portfolio, {})
    for p in pf.get("positions", []) if isinstance(pf, dict) else []:
        syms.append(str(p.get("ticker") or p.get("symbol") or "").upper())
    plan = _read(a.plan, {})
    if isinstance(plan, dict) and plan.get("symbol"):
        syms.append(str(plan["symbol"]).upper())
    return [s for s in syms if s]


def _dedupe(items):
    out = []
    for s in items:
        if s and s not in out:
            out.append(s)
    return out


def cmd_clock(a):
    now_utc = parse_now(a.now)
    st = market_status(now_utc)
    if a.json:
        print(json.dumps(st, indent=2, ensure_ascii=False))
    else:
        jst = to_jst(now_utc)
        print("%s（%s）: NYSE %s、%s。" % (fmt_jst_et_dt(now_utc), WEEKDAYS_JA[jst.weekday()],
                                          "開場中" if st["open"] else "休場中", st["reason"]))
        if st.get("opens"):
            d = datetime.date.fromisoformat(st["date"])
            print("本日の取引時間: %s - %s%s。" % (
                fmt_jst_et_time(d, _hhmm(st["opens"])),
                fmt_jst_et_time(d, _hhmm(st["closes"])),
                ("（短縮取引: %s）" % st["early_close"]) if st.get("early_close") else ""))
        if not st["open"] and st.get("next_open"):
            next_utc = eastern_to_utc(datetime.datetime.strptime(st["next_open"], "%Y-%m-%d %H:%M"))
            print("次回開場: %s。" % fmt_jst_et_dt(next_utc))
        if not st["calendar_known"]:
            print("休場日リストは %s 年のみ対応しています。この日付は nyse.com で確認してください。" % "・".join(map(str, CALENDAR_YEARS)))
    return 0 if st["open"] else 1


def cmd_quote(a):
    syms = _dedupe([s.upper() for s in a.symbols] + (holdings(a) if a.holdings else []))
    if not syms:
        raise AlertError("ティッカーを指定してください（例: watch.py quote TSLA KO、または --holdings）")
    now = parse_now(a.now)
    quotes, errors = get_quotes(syms, a.source, a.offline)
    if a.write and quotes:
        write_prices(a.write, quotes, now, a.source)
    if a.json:
        print(json.dumps({"quotes": quotes, "errors": errors}, indent=2, ensure_ascii=False))
    else:
        for s in syms:
            q = quotes.get(s)
            if q:
                chg = ""
                if q.get("prev_close"):
                    chg = "（前日終値 $%.2f 比 %+.2f%%）" % (q["prev_close"], 100.0 * (q["price"] / q["prev_close"] - 1))
                print("%-6s $%.2f%s  %s  [%s]" % (s, q["price"], chg, fmt_utc_stamp(q.get("time", "")), q["source"]))
        for e in errors:
            print("エラー: " + e)
        if a.write and quotes:
            print("%d件の価格を %s に書き込みました。" % (len(quotes), a.write))
        print("気配値は無料・遅延・非公式であり、アラート確認専用です。実際の約定価格は証券会社の価格になります。")
    return 0 if quotes else 1


def cmd_check(a):
    doc = _read(a.rules, None)
    if not doc or not doc.get("rules"):
        raise AlertError("%s にルールがありません。watch.py add --from-plan などで追加してください" % a.rules)
    rules = doc["rules"]
    now = parse_now(a.now)
    status = market_status(now)
    watched = [r for r in rules if active(r, status["date"])]
    syms = _dedupe([str(r.get("symbol", "")).upper() for r in watched if r.get("type") not in NO_QUOTE])
    quotes, errors = (get_quotes(syms, a.source, a.offline) if syms else ({}, []))
    state = _read(a.state, {})
    rings, state = evaluate(rules, quotes, status, state, now)
    if not a.no_write:
        _write(a.state, state)
        if quotes:
            write_prices(a.prices_out, quotes, now, a.source)
    if a.json:
        print(json.dumps({"market": status, "rings": rings, "errors": errors,
                          "quotes": {s: q["price"] for s, q in quotes.items()}}, indent=2, ensure_ascii=False))
    else:
        print("NYSE %s: %s、%s" % ("開場中" if status["open"] else "休場中", fmt_jst_et_dt(now), status["reason"]))
        for r in rings:
            print("ALERT " + r["message"])
        if not rings:
            print("該当なし。本日監視中: %d件%s" % (
                len(watched), ("（" + ", ".join("%s $%.2f" % (s, quotes[s]["price"]) for s in syms if s in quotes) + "）")
                if quotes else ""))
        for e in errors:
            print("エラー: " + e)
        if rings:
            print("アラートは情報であり注文ではありません。証券会社の口座画面で損切り・利確の約定有無を確認し、"
                  "約定していれば記録してください（order.py fill）。手動で決済する場合は order.py flatten "
                  "で決済チケットを作成し、guard とあなたの yes 後に手動発注してください。")
    return 0 if rings else 1


def cmd_add(a):
    doc = _read(a.rules, {"rules": []})
    doc.setdefault("rules", [])
    if a.from_plan:
        plan = _read(a.plan, None)
        if plan is None:
            raise AlertError("%s にトレード計画が見つかりません（先に exitplan を実行してください）" % a.plan)
        cfg = _read(a.config, {}) if a.config else {}
        new = rules_from_plan(plan, (cfg or {}).get("flat_by"))
        ids = {r["id"] for r in new}
        doc["rules"] = [r for r in doc["rules"] if r.get("id") not in ids] + new
        state = _read(a.state, {})
        if state.get("rung"):
            for i in ids:
                state["rung"].pop(i, None)
            _write(a.state, state)
        _write(a.rules, doc)
        for r in new:
            print("登録しました %s: %s" % (r["id"], json.dumps(r, ensure_ascii=False)))
        print("ポジション保有中は数分おきに watch.py check を実行してください（定期実行）。"
              "無料気配値は遅延するため、実際の損切り・利確は証券会社側で設定した注文に任せてください。")
        return 0
    if a.opening_bell:
        rule = {"id": a.id or "opening-bell", "type": "opening_bell"}
    elif a.at:
        if _hhmm(a.at) is None:
            raise AlertError("--at には 15:55 のようなニューヨーク時間を指定してください")
        rule = {"id": a.id or ("time-%s" % a.at.replace(":", "")), "type": "time", "at": a.at,
                "label": a.label or "時刻アラート"}
        if a.symbol:
            rule["symbol"] = a.symbol.upper()
        if a.before_close:
            rule["before_close"] = True
    else:
        if not a.symbol:
            raise AlertError("--symbol を指定してください（または --from-plan、--at、--opening-bell）")
        sym = a.symbol.upper()
        if a.above is not None:
            rule = {"type": "above", "price": a.above}
        elif a.below is not None:
            rule = {"type": "below", "price": a.below}
        elif a.stop is not None:
            rule = {"type": "stop", "price": a.stop}
        elif a.target is not None:
            rule = {"type": "target", "price": a.target}
        elif a.pct is not None:
            rule = {"type": "pct_move", "pct": a.pct}
            if a.direction:
                rule["direction"] = a.direction
        else:
            raise AlertError("--above、--below、--stop、--target、--pct のいずれかを指定してください")
        val = rule.get("price", rule.get("pct"))
        rule = dict({"id": a.id or ("%s-%s-%s" % (sym.lower(), rule["type"], _n(val)))}, symbol=sym, **rule)
        if a.rearm:
            rule["rearm"] = True
        if a.note:
            rule["note"] = a.note
    if a.date:
        rule["date"] = a.date
    validate(rule)
    if any(r.get("id") == rule["id"] for r in doc["rules"]):
        raise AlertError("ID %s のルールはすでに存在します" % rule["id"])
    doc["rules"].append(rule)
    _write(a.rules, doc)
    print("登録しました %s: %s" % (rule["id"], json.dumps(rule, ensure_ascii=False)))
    return 0


def cmd_list(a):
    doc = _read(a.rules, {"rules": []})
    state = _read(a.state, {})
    if not doc.get("rules"):
        print("登録されているルールはまだありません。")
        return 1
    for r in doc["rules"]:
        rid = r.get("id")
        rung = state.get("rung", {}).get(rid)
        print("%-24s %s%s" % (rid, json.dumps({k: v for k, v in r.items() if k != "id"}, ensure_ascii=False),
                              ("  [発火済み %s]" % fmt_utc_stamp(rung)) if rung else ""))
    return 0


def cmd_reset(a):
    state = _read(a.state, {})
    if a.id not in state.get("rung", {}):
        print("%s はまだ発火していません（リセット不要です）。" % a.id)
        return 1
    del state["rung"][a.id]
    _write(a.state, state)
    print("%s を再有効化しました。" % a.id)
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="価格アラートと NYSE カレンダー（watch）。")
    sub = ap.add_subparsers(dest="cmd")

    def net(p):
        p.add_argument("--source", default="yahoo", choices=["yahoo", "stooq"])
        p.add_argument("--offline", metavar="DIR", help="ネットワークを使わず <source>-<TICKER>.json|csv ファイルを読み込む")
        p.add_argument("--now", help="指定時刻として実行する（オフセット省略時はニューヨーク時間）")
        p.add_argument("--json", action="store_true")

    p = sub.add_parser("clock", help="NYSE が開場中か確認する")
    p.add_argument("--now")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("quote", help="最新の遅延気配値を取得する")
    net(p)
    p.add_argument("symbols", nargs="*")
    p.add_argument("--holdings", action="store_true", help="ポートフォリオとトレード計画の銘柄を追加する")
    p.add_argument("--portfolio", default="trader/portfolio.json")
    p.add_argument("--plan", default="trader/plan.json")
    p.add_argument("--write", nargs="?", const="trader/prices.json", metavar="PATH",
                   help="prices.json に保存する（デフォルト：trader/prices.json）")
    p = sub.add_parser("check", help="全ルールを確認し、到達したアラートを通知する")
    net(p)
    p.add_argument("--rules", default="trader/alerts.json")
    p.add_argument("--state", default="trader/state/alerts.json")
    p.add_argument("--prices-out", default="trader/prices.json")
    p.add_argument("--no-write", action="store_true")
    p = sub.add_parser("add", help="アラートルールを追加する")
    p.add_argument("--rules", default="trader/alerts.json")
    p.add_argument("--state", default="trader/state/alerts.json")
    p.add_argument("--symbol")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--above", type=float)
    g.add_argument("--below", type=float)
    g.add_argument("--stop", type=float)
    g.add_argument("--target", type=float)
    g.add_argument("--pct", type=float)
    g.add_argument("--opening-bell", action="store_true")
    g.add_argument("--at", metavar="HH:MM", help="時刻アラート（ニューヨーク時間）")
    g.add_argument("--from-plan", action="store_true", help="トレード計画からストップ・ターゲット・引け前決済を一括登録する")
    p.add_argument("--plan", default="trader/plan.json")
    p.add_argument("--config", default="trader/config.json", help="計画に flat_by がない場合に参照する設定ファイル")
    p.add_argument("--label", help="時刻アラートの表示ラベル（例：\"flat by close\"）")
    p.add_argument("--before-close", action="store_true",
                   help="13:00 短縮取引日に3時間前倒しする時刻アラートとして登録する")
    p.add_argument("--date", help="このルールを指定したニューヨーク日付のみ監視する（YYYY-MM-DD）")
    p.add_argument("--direction", choices=["up", "down"])
    p.add_argument("--rearm", action="store_true")
    p.add_argument("--note")
    p.add_argument("--id")
    p = sub.add_parser("list", help="登録済みルールの一覧を表示する")
    p.add_argument("--rules", default="trader/alerts.json")
    p.add_argument("--state", default="trader/state/alerts.json")
    p = sub.add_parser("reset", help="発火済みルールを再有効化する")
    p.add_argument("id")
    p.add_argument("--state", default="trader/state/alerts.json")
    a = ap.parse_args(argv)
    if not a.cmd:
        ap.print_help()
        return 1
    try:
        return {"clock": cmd_clock, "quote": cmd_quote, "check": cmd_check, "add": cmd_add,
                "list": cmd_list, "reset": cmd_reset}[a.cmd](a)
    except AlertError as e:
        print("watch.py: %s" % e, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
