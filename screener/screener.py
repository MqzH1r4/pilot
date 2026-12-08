#!/usr/bin/env python3

import argparse
import datetime
import gzip
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

UA = "Mozilla/5.0 (compatible; Pilot/2.0)"
YAHOO_HOSTS = ("https://query2.finance.yahoo.com", "https://query1.finance.yahoo.com")
NASDAQ_FILES = ("nasdaqlisted.txt", "otherlisted.txt")
NASDAQ_URL = "https://www.nasdaqtrader.com/dynamic/SymDir/"
SPARK_MAX = 20
PAUSE = 0.3
BACKOFF = 5.0
SLEEP = time.sleep
BAR_MIN = 5
MAX_CONFIRM = 200
MIN_DAILY_BARS = 30
DEFAULT_UNIVERSE = "trader/universe.txt"
NOTE = "スキャン結果はルールに一致したチャート一覧であり、買い推奨銘柄リストではありません。"

NYSE_HOLIDAYS = {
    "2026-01-01": "元日",
    "2026-01-19": "マーティン・ルーサー・キング・ジュニア記念日",
    "2026-02-16": "ワシントン誕生日",
    "2026-04-03": "聖金曜日",
    "2026-05-25": "メモリアルデー",
    "2026-06-19": "ジューンティーンス",
    "2026-07-03": "独立記念日（振替休日）",
    "2026-09-07": "レイバーデー",
    "2026-11-26": "感謝祭",
    "2026-12-25": "クリスマス",
    "2027-01-01": "元日",
    "2027-01-18": "マーティン・ルーサー・キング・ジュニア記念日",
    "2027-02-15": "ワシントン誕生日",
    "2027-03-26": "聖金曜日",
    "2027-05-31": "メモリアルデー",
    "2027-06-18": "ジューンティーンス（振替休日）",
    "2027-07-05": "独立記念日（振替休日）",
    "2027-09-06": "レイバーデー",
    "2027-11-25": "感謝祭",
    "2027-12-24": "クリスマス（振替休日）",
}
NYSE_EARLY_CLOSE = {
    "2026-11-27": "感謝祭の翌日",
    "2026-12-24": "クリスマスイブ",
    "2027-11-26": "感謝祭の翌日",
}
CALENDAR_YEARS = (2026, 2027)
OPEN = datetime.time(9, 30)
CLOSE = datetime.time(16, 0)
EARLY = datetime.time(13, 0)

SETUPS = [
    ("breakout_20d", "20日終値高値ブレイクアウト"),
    ("bull_flag", "ブルフラッグ"),
    ("reclaim_ma20", "20日移動平均線の奪還"),
    ("oversold", "売られ過ぎ（RSI 30未満）"),
    ("oversold_bounce", "売られ過ぎからの反発"),
]
LABEL = dict(SETUPS)


class ScanError(Exception):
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


def et_to_jst(et_dt):
    return to_jst(eastern_to_utc(et_dt))


def fmt_jst_et_dt(utc):
    return "%s JST（%s ET）" % (to_jst(utc).strftime("%Y-%m-%d %H:%M"), to_eastern(utc).strftime("%H:%M"))


def fmt_jst_et_from_et(et_dt):
    return "%s JST（%s ET）" % (et_to_jst(et_dt).strftime("%Y-%m-%d %H:%M"), et_dt.strftime("%H:%M"))


def fmt_jst_et_time(day, t):
    et = t if isinstance(t, datetime.datetime) else datetime.datetime.combine(day, t)
    jst = et_to_jst(et)
    prefix = "翌 " if jst.date() > day else ""
    return "%s%s JST（%s ET）" % (prefix, jst.strftime("%H:%M"), et.strftime("%H:%M"))


def ts_to_eastern(ts):
    return to_eastern(datetime.datetime(1970, 1, 1) + datetime.timedelta(seconds=int(ts)))


def parse_now(text):
    if not text:
        return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0, tzinfo=None)
    t = text.strip().replace("Z", "+00:00")
    try:
        dt = datetime.datetime.fromisoformat(t)
    except ValueError:
        raise ScanError('--now には "2026-10-19 10:15"（ニューヨーク時刻）または ...Z（UTC）形式で時刻を指定してください')
    if dt.tzinfo is None:
        return eastern_to_utc(dt)
    return (dt - dt.utcoffset()).replace(tzinfo=None)


def parse_hhmm(text, flag="--at"):
    m = re.match(r"^\s*(\d{1,2}):(\d{2})\s*$", text or "")
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        raise ScanError("%s には 10:15 のようなニューヨーク時刻を指定してください" % flag)
    return datetime.time(int(m.group(1)), int(m.group(2)))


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


def clock_label(t):
    h = t.hour % 12 or 12
    return "%d:%02d %s" % (h, t.minute, "AM" if t.hour < 12 else "PM")


def day_label(d):
    return "%s(%s)" % (d.isoformat(), "月火水木金土日"[d.weekday()])


def http_get(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def yahoo_get(path):
    last = "応答なし"
    for attempt in (0, 1):
        saw_429 = False
        for host in YAHOO_HOSTS:
            try:
                return http_get(host + path)
            except urllib.error.HTTPError as e:
                last = "HTTP %d" % e.code
                try:
                    body = e.read().decode("utf-8", "replace") if 400 <= e.code < 500 and e.code != 429 else ""
                except Exception:
                    body = ""
                finally:
                    e.close()
                if e.code == 429:
                    saw_429 = True
                    continue
                if e.code >= 500:
                    continue
                if body.strip().startswith("{"):
                    return body
                raise ScanError("Yahoo から %s に対して %s が返されました" % (path.split("?")[0], last))
            except (urllib.error.URLError, OSError) as e:
                last = str(getattr(e, "reason", e))
                continue
        if attempt == 0 and saw_429:
            SLEEP(BACKOFF)
            continue
        break
    raise ScanError("Yahoo から %s に対して %s が返されました" % (path.split("?")[0], last))


def to_yahoo(sym):
    return sym.upper().replace(".", "-")


def spark_path(symbols, rng, interval):
    return "/v7/finance/spark?symbols=%s&range=%s&interval=%s" % (
        ",".join(to_yahoo(s) for s in symbols), rng, interval)


def chart_path(sym, rng, interval):
    return "/v8/finance/chart/%s?range=%s&interval=%s" % (to_yahoo(sym), rng, interval)


def series_from_result(res):
    q = ((res.get("indicators") or {}).get("quote") or [{}])[0] or {}
    t = res.get("timestamp") or []
    n = len(t)

    def col(k):
        v = q.get(k)
        return list(v) + [None] * (n - len(v)) if isinstance(v, list) else None
    return {"t": list(t), "c": col("close") or [None] * n, "o": col("open"), "h": col("high"),
            "l": col("low"), "v": col("volume"), "meta": res.get("meta") or {}}


def parse_spark(text_or_doc, wanted=None):
    doc = json.loads(text_or_doc) if isinstance(text_or_doc, str) else text_or_doc
    sp = (doc or {}).get("spark") if isinstance(doc, dict) else None
    if not isinstance(sp, dict):
        raise ScanError("Yahoo の spark レスポンス形式が想定と異なります")
    err = sp.get("error")
    out = {}
    for item in sp.get("result") or []:
        resp = item.get("response") or []
        if not resp:
            continue
        ysym = item.get("symbol") or (resp[0].get("meta") or {}).get("symbol") or ""
        sym = (wanted or {}).get(ysym.upper(), ysym.upper().replace("-", "."))
        out[sym] = series_from_result(resp[0])
    if err and not out:
        raise ScanError("Yahoo spark エラー: %s" % (err.get("description") or err.get("code") or err))
    return out


def parse_chart(text_or_doc, sym=""):
    try:
        doc = json.loads(text_or_doc) if isinstance(text_or_doc, str) else text_or_doc
        chart = doc["chart"]
    except (ValueError, KeyError, TypeError):
        raise ScanError("%s の Yahoo レスポンスが想定外の形式でした" % sym)
    res = chart.get("result")
    if not res:
        err = chart.get("error") or {}
        raise ScanError("%s のデータがありません: %s" % (sym, err.get("description", "不明なティッカー")))
    return series_from_result(res[0])


def _read_maybe_gz(path):
    if path.endswith(".gz"):
        with gzip.open(path, "rt", encoding="utf-8") as fh:
            return fh.read()
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def _stem(name):
    for ext in (".json.gz", ".json"):
        if name.endswith(ext):
            return name[:-len(ext)]
    return name


def _absorb(doc, name_hint, data, errors):
    if isinstance(doc, dict) and "spark" in doc:
        data.update(parse_spark(doc))
    elif isinstance(doc, dict) and "chart" in doc:
        sym = name_hint
        if not sym:
            try:
                sym = (doc["chart"].get("result") or [{}])[0]["meta"]["symbol"]
            except (AttributeError, KeyError, TypeError, IndexError):
                raise ScanError("ティッカー不明のオフライン v8 チャートです: ファイル名を <TICKER>.json にしてください")
        sym = sym.upper().replace("-", ".")
        try:
            data[sym] = parse_chart(doc, sym)
        except ScanError as e:
            errors[sym] = str(e)
    elif isinstance(doc, dict):
        for k, v in doc.items():
            _absorb(v, k, data, errors)
    else:
        raise ScanError("オフラインファイル %s は spark 応答、v8 チャート、バンドルのいずれでもありません" % name_hint)


def load_offline(path):
    data, errors = {}, {}
    if os.path.isdir(path):
        names = sorted(f for f in os.listdir(path) if f.endswith((".json", ".json.gz")))
        if not names:
            raise ScanError("%s に .json ファイルが見つかりません" % path)
        for f in names:
            try:
                doc = json.loads(_read_maybe_gz(os.path.join(path, f)))
            except ValueError as e:
                raise ScanError("%s は有効な JSON ではありません: %s" % (f, e))
            if isinstance(doc, dict) and ("chart" in doc or "spark" in doc):
                _absorb(doc, "" if "spark" in doc else _stem(f), data, errors)
            else:
                _absorb(doc, "", data, errors)
    elif os.path.isfile(path):
        try:
            doc = json.loads(_read_maybe_gz(path))
        except ValueError as e:
            raise ScanError("%s は有効な JSON ではありません: %s" % (path, e))
        _absorb(doc, "", data, errors)
    else:
        raise ScanError("オフラインのファイルまたはフォルダが見つかりません: %s" % path)
    return data, errors


TICKER = re.compile(r"^[A-Z]{1,5}$|^[A-Z]{1,4}\.[A-Z]$")
ALWAYS_OUT = [
    ("warrant", re.compile(r"\bwarrants?\b")),
    ("unit or right", re.compile(r"\b(units?|rights?),? (each|that|entitling)\b|(?<!the )\brights? to\b")),
    ("note", re.compile(r"\b(notes?|etns?|debentures?)\b")),
    ("coupon", re.compile(r"%")),
    ("depositary", re.compile(r"(?<!american )(?<!global )\bdepositary shares?\b")),
]
COMMON = re.compile(
    r"\bcommon (stock|shares?|units?)\b|\bord(inary)? shares?\b|\bshares? of beneficial interest\b"
    r"|\b(american|global) deposit[ao]ry\b|\bads[s]?\b|\badrs?\b"
    r"|\b(limited partnership|partnership|trust) units?\b|\bl\.?p\.? units?\b"
    r"|\bunits? (of|representing)\b.*\b(limited partner|partnership|beneficial interest|limited liability)")
SOFT_OUT = [
    ("unit", re.compile(r"\bunits?\b")),
    ("right", re.compile(r"\brights?\b")),
    ("bond", re.compile(r"\bbonds?\b")),
    ("preferred", re.compile(r"\bpreferred\b|\bpreference\b")),
]


def classify(row):
    sym = (row.get("Symbol") or row.get("ACT Symbol") or "").strip()
    if (row.get("Test Issue") or "").strip() != "N":
        return "test issue"
    if (row.get("ETF") or "").strip() != "N":
        return "ETF"
    if (row.get("NextShares") or "N").strip() != "N":
        return "NextShares"
    if not TICKER.match(sym):
        return "not a plain ticker"
    if re.search(r"\.[UWR]$", sym):
        return "unit / warrant / right suffix"
    name = " ".join((row.get("Security Name") or "").lower().split())
    for tag, rx in ALWAYS_OUT:
        if rx.search(name):
            return tag
    if COMMON.search(name):
        return "keep"
    for tag, rx in SOFT_OUT:
        if rx.search(name):
            return tag
    return "keep"


def parse_symdir(text):
    lines = [ln for ln in text.replace("\r", "").split("\n") if ln.strip()]
    if not lines or "|" not in lines[0]:
        raise ScanError("Nasdaq Trader の銘柄ディレクトリ形式ではありません")
    hdr = [h.strip() for h in lines[0].split("|")]
    if "Security Name" not in hdr or not ({"Symbol", "ACT Symbol"} & set(hdr)):
        raise ScanError("Nasdaq Trader の銘柄ディレクトリ形式ではありません（ヘッダー: %s）" % lines[0][:60])
    rows, created = [], None
    for ln in lines[1:]:
        if ln.startswith("File Creation Time"):
            m = re.search(r"(\d{2})(\d{2})(\d{4})(\d{2}):(\d{2})", ln)
            if m:
                created = "%s-%s-%s %s:%s" % (m.group(3), m.group(1), m.group(2), m.group(4), m.group(5))
            continue
        rows.append(dict(zip(hdr, ln.split("|"))))
    return rows, created


def build_universe(texts):
    kept, counts, created = {}, {}, None
    for fname in NASDAQ_FILES:
        if fname not in texts:
            raise ScanError("%s が見つかりません" % fname)
        rows, c = parse_symdir(texts[fname])
        created = created or c
        counts["rows"] = counts.get("rows", 0) + len(rows)
        for r in rows:
            why = classify(r)
            counts[why] = counts.get(why, 0) + 1
            if why == "keep":
                sym = (r.get("Symbol") or r.get("ACT Symbol")).strip()
                kept[sym] = " ".join((r.get("Security Name") or "").split())
    return sorted(kept.items()), counts, created


def rsi(closes, n=14):
    if len(closes) < n + 1:
        return None
    g = [max(0.0, closes[i] - closes[i - 1]) for i in range(1, len(closes))]
    lo = [max(0.0, closes[i - 1] - closes[i]) for i in range(1, len(closes))]
    ag, al = sum(g[:n]) / n, sum(lo[:n]) / n
    for i in range(n, len(g)):
        ag = (ag * (n - 1) + g[i]) / n
        al = (al * (n - 1) + lo[i]) / n
    return 100 - 100 / (1 + ag / al) if al else 100.0


def daily_closes(series, now_utc):
    now = to_eastern(now_utc)
    today = now.date()
    s = session(today)
    today_done = s is None or now.time() >= s[1]
    out = {}
    for ts, c in zip(series["t"], series["c"]):
        if c is None:
            continue
        d = ts_to_eastern(ts).date()
        if d > today or (d == today and not today_done):
            continue
        out[d] = float(c)
    return sorted(out.items())


def find_setups(closes):
    c = closes
    last = c[-1]
    hi20 = max(c[-21:-1])
    ma20 = sum(c[-20:]) / 20.0
    ma20_prev = sum(c[-21:-1]) / 20.0
    run = c[-6] / c[-16] - 1
    rng5 = (max(c[-5:]) - min(c[-5:])) / last
    r = rsi(c)
    r_prev = rsi(c[:-1])
    tags = []
    if last > hi20:
        tags.append("breakout_20d")
    if run > 0.10 and rng5 < 0.05:
        tags.append("bull_flag")
    if c[-2] < ma20_prev and last > ma20:
        tags.append("reclaim_ma20")
    if r is not None and r < 30:
        tags.append("oversold")
    if r_prev is not None and r_prev < 30 and last > c[-2]:
        tags.append("oversold_bounce")
    return tags, {"rsi": r, "rsi_prev": r_prev, "high20": hi20, "ma20": ma20,
                  "run_pct": run * 100, "range5_pct": rng5 * 100}


def scan_daily(data, symbols, now_utc, min_price, min_volume):
    hits, dates = [], {}
    counts = {"requested": len(symbols), "fetched": 0, "illiquid": 0, "short": 0, "scanned": 0}
    for sym in symbols:
        s = data.get(sym)
        if not s:
            continue
        counts["fetched"] += 1
        bars = daily_closes(s, now_utc)
        meta = s.get("meta") or {}
        price = meta.get("regularMarketPrice")
        if price is None and bars:
            price = bars[-1][1]
        vol = meta.get("regularMarketVolume")
        if price is None or price < min_price or (min_volume > 0 and (vol is None or vol < min_volume)):
            counts["illiquid"] += 1
            continue
        if len(bars) < MIN_DAILY_BARS:
            counts["short"] += 1
            continue
        counts["scanned"] += 1
        d_last = bars[-1][0]
        dates[d_last] = dates.get(d_last, 0) + 1
        closes = [c for _, c in bars]
        tags, nums = find_setups(closes)
        if tags:
            hits.append({"symbol": sym, "setups": tags, "price": round(closes[-1], 2),
                         "close_date": d_last.isoformat(), "rsi": round(nums["rsi"], 1),
                         "volume": int(vol) if vol is not None else None})
    hits.sort(key=lambda h: (-(h["price"] * (h["volume"] or 0)), h["symbol"]))
    last_date = max(dates, key=lambda d: (dates[d], d)) if dates else None
    counts["hits"] = len(hits)
    return hits, counts, last_date


def slot(day, k):
    return datetime.datetime.combine(day, OPEN) + datetime.timedelta(minutes=BAR_MIN * k)


def session_bars(series, day, cutoff):
    s = session(day)
    close_t = s[1] if s else CLOSE
    out = {}
    hs, ls = series.get("h"), series.get("l")
    for i, ts in enumerate(series["t"]):
        c = series["c"][i]
        if c is None:
            continue
        et = ts_to_eastern(ts)
        if et.date() != day or et.second or et.minute % BAR_MIN:
            continue
        if et.time() < OPEN or et.time() >= close_t:
            continue
        if et + datetime.timedelta(minutes=BAR_MIN) > cutoff:
            continue
        v = series.get("v")
        out[et] = {"start": et, "c": float(c),
                   "h": None if not hs or hs[i] is None else float(hs[i]),
                   "l": None if not ls or ls[i] is None else float(ls[i]),
                   "v": (v[i] or 0) if v else 0}
    return [out[k] for k in sorted(out)]


def usable(bars, day, cutoff, n_range):
    want = int((cutoff - slot(day, 0)).total_seconds() // (BAR_MIN * 60))
    s = session(day)
    if s:
        want = min(want, int((datetime.datetime.combine(day, s[1]) - slot(day, 0)).total_seconds()
                             // (BAR_MIN * 60)))
    if want < n_range or len(bars) != want:
        return False
    return all(b["start"] == slot(day, k) for k, b in enumerate(bars))


def orb_candidate(bars, n_range):
    top = max(b["c"] for b in bars[:n_range])
    return any(b["c"] >= top for b in bars[n_range:])


def orb_hit(bars, n_range):
    rng = bars[:n_range]
    if any(b["h"] is None or b["l"] is None for b in rng):
        return None
    oh = max(b["h"] for b in rng)
    ol = min(b["l"] for b in rng)
    for k in range(n_range, len(bars)):
        b = bars[k]
        if b["c"] > oh:
            closes_at = b["start"] + datetime.timedelta(minutes=BAR_MIN)
            return {"price": round(b["c"], 2), "at": clock_label(closes_at),
                    "bar_start": b["start"].strftime("%H:%M"), "bar_index": k,
                    "or_high": round(oh, 2), "or_low": round(ol, 2),
                    "pct_over": round((b["c"] / oh - 1) * 100, 2), "_t": closes_at}
    return None


def orb_window(now_utc, at, or_minutes, until, explicit_day=None):
    now = to_eastern(now_utc)
    day = explicit_day or now.date()
    if or_minutes < BAR_MIN or or_minutes % BAR_MIN or or_minutes > 120:
        raise ScanError("--or-minutes には 5〜120 の 5 の倍数を指定してください（定番は 15）")
    ok, why = trading_day(day)
    if not ok:
        raise ScanError("%s は取引がありません（%s）: 市場は休場です。営業日のオープニングレンジ確定後に "
                        "orb を実行するか、--offline で過去日をリプレイしてください。" % (day_label(day), why))
    s = session(day)
    range_end = slot(day, or_minutes // BAR_MIN)
    first_close = range_end + datetime.timedelta(minutes=BAR_MIN)
    close_dt = datetime.datetime.combine(day, s[1])
    if at is not None:
        cutoff = datetime.datetime.combine(day, at)
        if explicit_day is None and cutoff > now + datetime.timedelta(seconds=59):
            raise ScanError("--at %s は現在時刻 %sより未来です。" % (at.strftime("%H:%M"), fmt_jst_et_time(day, now)))
        if cutoff > close_dt:
            raise ScanError("--at %s は %s の引け時刻 %sより後です。" % (at.strftime("%H:%M"), day_label(day),
                                                                    fmt_jst_et_time(day, close_dt)))
    else:
        cutoff = now.replace(second=0, microsecond=0)
        if cutoff >= close_dt:
            raise ScanError("%s の市場は %sに終了しました。セッションをリプレイするには --at 10:15 を指定してください。"
                            % (day_label(day), fmt_jst_et_time(day, close_dt)))
    if cutoff < first_close:
        raise ScanError("現在 %sです: %d 分オープニングレンジは %s〜%sで、その後の最初の足は %sに確定します。"
                        "%s以降に orb を再実行してください。"
                        % (fmt_jst_et_time(day, cutoff), or_minutes, fmt_jst_et_time(day, OPEN),
                           fmt_jst_et_time(day, range_end), fmt_jst_et_time(day, first_close),
                           fmt_jst_et_time(day, first_close)))
    if until is not None and cutoff.time() > until:
        raise ScanError("現在 %sで、新規エントリー締切時刻 %s（no_entries_after: %s）を過ぎています: "
                        "今見つかるオープニングレンジ・ブレイクアウトは期限切れです。明日 %s以降に orb を実行するか、"
                        "--at 10:15 で本日をリプレイしてください。" % (fmt_jst_et_time(day, cutoff),
                                                            fmt_jst_et_time(day, until), until.strftime("%H:%M"),
                                                            fmt_jst_et_time(day, first_close)))
    return day, cutoff


def scan_orb(stage1, symbols, day, cutoff, or_minutes, min_price=0.0, min_volume=0, confirm=None,
             max_confirm=None):
    n_range = or_minutes // BAR_MIN
    counts = {"requested": len(symbols), "fetched": 0, "unusable": 0, "illiquid": 0, "scanned": 0,
              "candidates": 0, "confirmed": 0, "unconfirmed": 0}
    hits, failed, cands = [], {}, []
    for sym in symbols:
        s = stage1.get(sym)
        if not s:
            continue
        counts["fetched"] += 1
        bars = session_bars(s, day, cutoff)
        if not usable(bars, day, cutoff, n_range):
            counts["unusable"] += 1
            continue
        vol = sum(b["v"] for b in bars) if s.get("v") else (s.get("meta") or {}).get("regularMarketVolume") or 0
        if bars[-1]["c"] < min_price or vol < min_volume:
            counts["illiquid"] += 1
            continue
        counts["scanned"] += 1
        if orb_candidate(bars, n_range):
            cands.append((sym, bars, bars[-1]["c"] * vol))
    counts["candidates"] = len(cands)
    if confirm is not None and max_confirm and len(cands) > max_confirm:
        cands.sort(key=lambda x: -x[2])
        counts["unconfirmed"] = len(cands) - max_confirm
        cands = cands[:max_confirm]
    for sym, bars, _ in cands:
        full = bars
        if confirm is not None:
            try:
                s2 = confirm(sym)
            except ScanError as e:
                failed[sym] = str(e)
                continue
            full = session_bars(s2, day, cutoff)
            if not usable(full, day, cutoff, n_range):
                failed[sym] = "v8 チャートに欠損足があります"
                continue
        counts["confirmed"] += 1
        h = orb_hit(full, n_range)
        if h:
            hits.append(dict({"symbol": sym, "setups": ["orb"]}, **h))
    hits.sort(key=lambda x: (x["_t"], x["symbol"]))
    for h in hits:
        del h["_t"]
    counts["hits"] = len(hits)
    return hits, counts, failed


def progress(a, msg):
    if not getattr(a, "json", False) and not getattr(a, "quiet", False):
        print(msg, file=sys.stderr)


def fetch_spark(symbols, rng, interval, pause, a=None):
    data, failed = {}, {}
    batches = [symbols[i:i + SPARK_MAX] for i in range(0, len(symbols), SPARK_MAX)]
    for k, batch in enumerate(batches):
        if k and pause:
            SLEEP(pause)
        wanted = {to_yahoo(s): s for s in batch}
        try:
            got = parse_spark(yahoo_get(spark_path(batch, rng, interval)), wanted)
        except (ScanError, ValueError) as e:
            for s in batch:
                failed[s] = str(e)
            continue
        for s in batch:
            if s in got:
                data[s] = got[s]
            else:
                failed[s] = "Yahoo からデータなし"
        if a is not None and len(batches) > 25 and (k + 1) % 50 == 0:
            progress(a, "  spark %d / %d リクエスト完了" % (k + 1, len(batches)))
    return data, failed


def read_symbols(a, offline_syms=None):
    if a.symbols:
        syms = [s for s in re.split(r"[,\s]+", a.symbols.upper()) if s]
    elif a.watchlist:
        syms = symbols_from_file(a.watchlist)
    elif offline_syms is not None and not a.universe:
        syms = sorted(offline_syms)
    else:
        path = a.universe or DEFAULT_UNIVERSE
        if not os.path.exists(path):
            raise ScanError("%s がまだありません: 先に `screener.py universe` を実行するか、--symbols を指定してください" % path)
        syms = symbols_from_file(path)
    out = []
    for s in syms:
        if s not in out:
            out.append(s)
    if a.limit:
        out = out[:a.limit]
    if not out:
        raise ScanError("スキャン対象のティッカーがありません")
    return out


def symbols_from_file(path):
    if not os.path.exists(path):
        raise ScanError("ファイルが見つかりません: %s" % path)
    with open(path, encoding="utf-8") as fh:
        text = fh.read()
    if text.lstrip().startswith(("{", "[")):
        try:
            doc = json.loads(text)
        except ValueError as e:
            raise ScanError("%s は有効な JSON ではありません: %s" % (path, e))
        items = doc.get("hits", []) if isinstance(doc, dict) else doc
        return [str(x.get("symbol") if isinstance(x, dict) else x).upper() for x in items if x]
    out = []
    for ln in text.splitlines():
        ln = ln.strip()
        if ln and not ln.startswith("#"):
            out.append(ln.split("|")[0].strip().upper())
    return out


def read_config(path):
    if not path or not os.path.exists(path):
        return {}
    try:
        with open(path, encoding="utf-8") as fh:
            cfg = json.load(fh)
    except ValueError as e:
        raise ScanError("%s は有効な JSON ではありません: %s" % (path, e))
    return cfg if isinstance(cfg, dict) else {}


def write_json(path, doc):
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, indent=2, ensure_ascii=False)
        fh.write("\n")


def money(x):
    return "${:,.2f}".format(x)


def cmd_universe(a):
    t0 = time.time()
    texts = {}
    for k, fname in enumerate(NASDAQ_FILES):
        if a.offline:
            p = os.path.join(a.offline, fname)
            if not os.path.exists(p):
                raise ScanError("%s に %s が見つかりません" % (a.offline, fname))
            with open(p, encoding="utf-8", errors="replace") as fh:
                texts[fname] = fh.read()
        else:
            if k and a.pause:
                SLEEP(a.pause)
            try:
                texts[fname] = http_get(NASDAQ_URL + fname, timeout=60)
            except urllib.error.HTTPError as e:
                raise ScanError("nasdaqtrader.com から %s に対して HTTP %d が返されました" % (fname, e.code))
            except (urllib.error.URLError, OSError) as e:
                raise ScanError("nasdaqtrader.com に接続できませんでした: %s" % getattr(e, "reason", e))
    kept, counts, created = build_universe(texts)
    if not a.no_write:
        d = os.path.dirname(a.out)
        if d:
            os.makedirs(d, exist_ok=True)
        with open(a.out, "w", encoding="utf-8") as fh:
            for sym, name in kept:
                fh.write("%s|%s\n" % (sym, name))
    dropped = {k: v for k, v in counts.items() if k not in ("keep", "rows")}
    if a.json:
        print(json.dumps({"count": len(kept), "rows": counts.get("rows", 0), "files_created": created,
                          "dropped": dropped, "out": None if a.no_write else a.out,
                          "seconds": round(time.time() - t0, 1)}, indent=2, ensure_ascii=False))
    else:
        created_label = (" [%s 作成]" % fmt_jst_et_from_et(datetime.datetime.strptime(created, "%Y-%m-%d %H:%M"))
                         if created else "")
        print("Nasdaq Trader 銘柄ディレクトリ%s: %s 件。" % (created_label, "{:,}".format(counts.get("rows", 0))))
        print("米国上場の普通株・ADR %s 銘柄を採用しました。" % "{:,}".format(len(kept)))
        print("除外内訳: " + "、".join("%s %s件" % (k, "{:,}".format(v))
                                  for k, v in sorted(dropped.items(), key=lambda kv: -kv[1])) + "。")
        if not a.no_write:
            print("%s に書き出しました（1行1銘柄: SYMBOL|Name）。" % a.out)
    return 0 if kept else 1


def cmd_daily(a):
    t0 = time.time()
    now = parse_now(a.now)
    offline_syms = None
    if a.offline:
        data, failed = load_offline(a.offline)
        offline_syms = sorted(set(data) | set(failed))
    symbols = read_symbols(a, offline_syms)
    if not a.offline:
        progress(a, "%s 銘柄の日足終値を取得中（spark %d リクエスト）..."
                 % ("{:,}".format(len(symbols)), (len(symbols) + SPARK_MAX - 1) // SPARK_MAX))
        data, failed = fetch_spark(symbols, "3mo", "1d", a.pause, a)
    hits, counts, last_date = scan_daily(data, symbols, now, a.min_price, a.min_volume)
    nfailed = len(symbols) - counts["fetched"]
    as_of = ("%s close" % last_date.isoformat()) if last_date else None
    doc = {"created_by": "screener", "created_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "mode": "daily",
           "as_of": as_of, "universe": len(symbols), "scanned": counts["scanned"], "failed": nfailed,
           "source": "yahoo", "filters": {"min_price": a.min_price, "min_volume": a.min_volume},
           "note": NOTE, "hits": hits}
    if a.offline:
        doc["offline"] = os.path.basename(a.offline.rstrip("/"))
    if not a.no_write:
        write_json(a.out, doc)
    if a.json:
        print(json.dumps(dict(doc, counts=counts, seconds=round(time.time() - t0, 1)), indent=2, ensure_ascii=False))
        return 0 if hits else 1
    print("日足スキャン: %s、終値対象 %s まで（Yahoo spark・日足終値のみ）。" % (
        fmt_jst_et_dt(now), last_date.isoformat() if last_date else "なし"))
    print("%s / %s 銘柄のチャートを取得%s。流動性フィルタ（$%s以上・出来高%s株以上）通過 %s 件%s、スキャン対象 %s 件。" % (
        "{:,}".format(counts["fetched"]), "{:,}".format(len(symbols)),
        ("（%s 件は失敗またはデータなし）" % "{:,}".format(nfailed)) if nfailed else "",
        _n(a.min_price), "{:,}".format(a.min_volume),
        "{:,}".format(counts["fetched"] - counts["illiquid"]),
        ("（うち %d 件は %d 日未満）" % (counts["short"], MIN_DAILY_BARS)) if counts["short"] else "",
        "{:,}".format(counts["scanned"])))
    if hits:
        per = [(k, sum(1 for h in hits if k in h["setups"])) for k, _ in SETUPS]
        print("%d 銘柄がセットアップに一致: %s。" % (len(hits),
                                                 "、".join("%s %d件" % (LABEL[k], n) for k, n in per if n)))
        print("売買代金（価格 x 出来高）の大きい順:")
    else:
        print("一致するセットアップはありません。")
    for h in hits[:a.show]:
        print("  %-6s %10s  RSI %5.1f  %s" % (h["symbol"], money(h["price"]), h["rsi"],
                                              "、".join(LABEL[t] for t in h["setups"])))
    if len(hits) > a.show:
        print("  ... 他 %d 件がウォッチリストに含まれています（--show N で表示件数を変更）。" % (len(hits) - a.show))
    if not a.no_write:
        print("%s に書き出しました（モード: daily、%d 件一致）。" % (a.out, len(hits)))
    print(NOTE + " 次のステップ: 気になるチャートを1つ選び、/catalyst TICKER を実行してください。")
    return 0 if hits else 1


def _n(x):
    x = float(x)
    return str(int(x)) if x == int(x) else "%.2f" % x


def cmd_orb(a):
    t0 = time.time()
    now = parse_now(a.now)
    at = parse_hhmm(a.at) if a.at else None
    cfg = read_config(a.config)
    until = parse_hhmm(a.until or cfg.get("no_entries_after") or "15:30", "--until")
    data = failed = None
    explicit_day = None
    offline_syms = None
    if a.offline:
        data, failed = load_offline(a.offline)
        offline_syms = sorted(set(data) | set(failed))
        if not a.now:
            days = [ts_to_eastern(s["t"][-1]).date() for s in data.values() if s["t"]]
            if days:
                explicit_day = max(days)
                if at is None:
                    raise ScanError('オフラインリプレイ: --at HH:MM または --now "YYYY-MM-DD HH:MM" を指定してください')
    day, cutoff = orb_window(now, at, a.or_minutes, until, explicit_day)
    symbols = read_symbols(a, offline_syms)
    confirm = None
    if not a.offline:
        today = to_eastern(parse_now(None)).date()
        if (today - day).days > 6:
            raise ScanError("Yahoo の無料5分足履歴は期間が短いため、%s のリプレイには --offline を使用してください" % day.isoformat())
        rng = "1d" if day == today else "5d"
        progress(a, "第1段階: %s 銘柄の5分足終値を取得中（spark %d リクエスト）..."
                 % ("{:,}".format(len(symbols)), (len(symbols) + SPARK_MAX - 1) // SPARK_MAX))
        data, failed = fetch_spark(symbols, rng, "%dm" % BAR_MIN, a.pause, a)
        done = []

        def confirm(sym):
            if a.pause:
                SLEEP(a.pause)
            done.append(sym)
            if len(done) % 50 == 0:
                progress(a, "  第2段階: v8 チャート %d 件取得済み" % len(done))
            return parse_chart(yahoo_get(chart_path(sym, rng, "%dm" % BAR_MIN)), sym)
    hits, counts, failed2 = scan_orb(data, symbols, day, cutoff, a.or_minutes, a.min_price, a.min_volume, confirm,
                                     a.max_confirm)
    failed = dict(failed or {})
    failed.update(failed2)
    nfailed = len([s for s in symbols if s in failed])
    as_of = "%s %s ET" % (day.isoformat(), cutoff.strftime("%H:%M"))
    doc = {"created_by": "screener", "created_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "mode": "orb",
           "as_of": as_of, "universe": len(symbols), "scanned": counts["scanned"], "failed": nfailed,
           "unconfirmed": counts["unconfirmed"], "source": "yahoo", "or_minutes": a.or_minutes,
           "interval": "%dm" % BAR_MIN,
           "filters": {"min_price": a.min_price, "min_volume": a.min_volume}, "note": NOTE, "hits": hits}
    if a.offline:
        doc["offline"] = os.path.basename(a.offline.rstrip("/"))
    if not a.no_write:
        write_json(a.out, doc)
    if a.json:
        print(json.dumps(dict(doc, counts=counts, seconds=round(time.time() - t0, 1)), indent=2, ensure_ascii=False))
        return 0 if hits else 1
    print("オープニングレンジ・ブレイクアウト スキャン: 米国取引日 %s、%s、%d分レンジ %s〜%s（5分足・Yahoo）。"
          % (day_label(day), fmt_jst_et_time(day, cutoff), a.or_minutes,
             fmt_jst_et_time(day, OPEN), fmt_jst_et_time(day, slot(day, a.or_minutes // BAR_MIN))))
    print("%s / %s 銘柄のチャートを取得%s。有効 %s 件%s、候補 %s 件、実高安値で確定チェック %s 件。"
          % ("{:,}".format(counts["fetched"]), "{:,}".format(len(symbols)),
             ("（%s 件は失敗またはデータなし）" % "{:,}".format(nfailed)) if nfailed else "",
             "{:,}".format(counts["scanned"]),
             ("（%s 件は価格・出来高下限未満）" % "{:,}".format(counts["illiquid"])) if counts["illiquid"] else "",
             "{:,}".format(counts["candidates"]), "{:,}".format(counts["confirmed"])))
    if counts["unconfirmed"]:
        print("一部のみ確認: 残り %s 件の候補は未確認です（売買代金上位 %s 件のみ確認、--max-confirm 0 で全件確認）。"
              % ("{:,}".format(counts["unconfirmed"]), "{:,}".format(a.max_confirm)))
    if hits:
        print("%s時点で %s 銘柄中 %d 銘柄がオープニングレンジ高値を上抜けて引けました:"
              % (fmt_jst_et_time(day, cutoff),
                 ("確認済み %s" % "{:,}".format(counts["confirmed"])) if counts["unconfirmed"]
                 else "{:,}".format(counts["scanned"]), len(hits)))
        for h in hits[:a.show]:
            closes_at = datetime.datetime.combine(day, parse_hhmm(h["bar_start"])) + datetime.timedelta(minutes=BAR_MIN)
            print("  %-21s  %-6s %10s  レンジ %s〜%s  %+.2f%% 上抜け" % (
                fmt_jst_et_time(day, closes_at), h["symbol"], money(h["price"]),
                _p(h["or_low"]), _p(h["or_high"]), h["pct_over"]))
        if len(hits) > a.show:
            print("  ... 他 %d 件がウォッチリストに含まれています（--show N で表示件数を変更）。" % (len(hits) - a.show))
    else:
        print("%s時点でオープニングレンジ高値を上抜けて引けた銘柄はありません。" % fmt_jst_et_time(day, cutoff))
    if not a.no_write:
        print("%s に書き出しました（モード: orb、%d 件一致）。" % (a.out, len(hits)))
    print(NOTE + " 次のステップ: 気になるチャートを1つ選び、/catalyst TICKER と /trigger TICKER を実行してください。")
    return 0 if hits else 1


def _p(x):
    return "{:,.2f}".format(x)


def main(argv=None):
    ap = argparse.ArgumentParser(description="チャートスキャナー（screener）：日足セットアップとオープニングレンジ・ブレイクアウトを検出します。")
    sub = ap.add_subparsers(dest="cmd")

    p = sub.add_parser("universe", help="Nasdaq Trader の銘柄一覧を取得して trader/universe.txt に出力")
    p.add_argument("--out", default=DEFAULT_UNIVERSE)
    p.add_argument("--offline", metavar="DIR", help="nasdaqlisted.txt と otherlisted.txt が入ったフォルダ")
    p.add_argument("--no-write", action="store_true")
    p.add_argument("--pause", type=float, default=PAUSE)
    p.add_argument("--json", action="store_true")

    def common(p, min_price, min_volume):
        g = p.add_mutually_exclusive_group()
        g.add_argument("--symbols", help="ユニバースの代わりにカンマ区切りでティッカーを指定")
        g.add_argument("--watchlist", metavar="FILE", help="watchlist.json（hits）またはティッカー一覧テキストファイル")
        p.add_argument("--universe", help="銘柄一覧ファイル（1行1銘柄 SYMBOL|Name 形式、既定値：%s）" % DEFAULT_UNIVERSE)
        p.add_argument("--limit", type=int, help="先頭 N 銘柄のみスキャン")
        p.add_argument("--min-price", type=float, default=min_price)
        p.add_argument("--min-volume", type=int, default=min_volume)
        p.add_argument("--offline", metavar="PATH", help="ネットワークの代わりに使用するフィクスチャのフォルダまたはファイル")
        p.add_argument("--now", help='現在時刻を上書き指定（ニューヨーク時刻 "2026-10-19 10:15" または UTC ...Z）')
        p.add_argument("--out", default="trader/watchlist.json")
        p.add_argument("--no-write", action="store_true")
        p.add_argument("--pause", type=float, default=PAUSE, help="リクエスト間の待機秒数（既定値：%.1f）" % PAUSE)
        p.add_argument("--show", type=int, default=50, help="標準出力に表示するヒット件数（ファイルには全件書き出し）")
        p.add_argument("--quiet", action="store_true")
        p.add_argument("--json", action="store_true")

    p = sub.add_parser("daily", help="日足終値ベースの寄り付き前セットアップをスキャン")
    common(p, 5.0, 1000000)
    p = sub.add_parser("orb", help="当日のオープニングレンジ・ブレイクアウトをスキャン")
    common(p, 5.0, 0)
    p.add_argument("--or-minutes", type=int, default=15)
    p.add_argument("--max-confirm", type=int, default=MAX_CONFIRM,
                   help="第2段階で取得する v8 チャート上限（売買代金順、既定値：%d、0 で全件）" % MAX_CONFIRM)
    p.add_argument("--at", help="スキャン区切り時刻をニューヨーク時刻 HH:MM で指定")
    p.add_argument("--until", help="新規エントリーの締切時刻 HH:MM（既定値：設定の no_entries_after または 15:30）")
    p.add_argument("--config", default="trader/config.json")
    a = ap.parse_args(argv)
    if not a.cmd:
        ap.print_help()
        return 1
    try:
        return {"universe": cmd_universe, "daily": cmd_daily, "orb": cmd_orb}[a.cmd](a)
    except ScanError as e:
        print("screener.py: %s" % e, file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("screener.py: 中断しました", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
