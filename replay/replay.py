#!/usr/bin/env python3

import argparse
import datetime
import gzip
import json
import math
import os
import random
import re
import statistics
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

UA = "Mozilla/5.0 (compatible; Pilot/2.0)"
PAUSE = 0.5
BACKOFF = 5.0
HOSTS = ("query2", "query1")
INTERVAL = 300
SESSION_BARS = 78
OPEN_MIN = 9 * 60 + 30
CLOSE_MIN = 16 * 60
MIN_SESSIONS = 20
SAMPLE_PATHS = 160
BAND_PATHS = 2000
BAND_Q = (0.05, 0.25, 0.5, 0.75, 0.95)
HIST_BINS = 24
COIN_FLIP = 0.05
STRONG = 0.15
MANY_NEITHER = 0.40
EPOCH = datetime.datetime(1970, 1, 1)
WEEKDAYS = ("月", "火", "水", "木", "金", "土", "日")
NYSE_EARLY_CLOSE = {
    "2026-11-27": "感謝祭の翌日",
    "2026-12-24": "クリスマスイブ",
    "2027-11-26": "感謝祭の翌日",
}
EARLY_MIN = 13 * 60


class TMError(Exception):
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


def eastern_to_utc(local):
    for off in (-4, -5):
        utc = local - datetime.timedelta(hours=off)
        if eastern_offset(utc) == off:
            return utc
    return local + datetime.timedelta(hours=5)


def to_jst(utc):
    return utc.replace(tzinfo=None) + datetime.timedelta(hours=9)


def fmt_jst_et(et_dt, ref_date=None):
    jst = to_jst(eastern_to_utc(et_dt))
    base = ref_date or et_dt.date()
    pref = "翌 " if jst.date() > base else ""
    return "%s%s JST（%s ET）" % (pref, jst.strftime("%H:%M"), et_dt.strftime("%H:%M"))


def fmt_jst_et_min(date_str, minutes):
    day = datetime.date.fromisoformat(date_str)
    h, m = divmod(minutes, 60)
    return fmt_jst_et(datetime.datetime.combine(day, datetime.time(h, m)), day)


def fmt_jst_et_range_min(date_str, start_min, end_min):
    day = datetime.date.fromisoformat(date_str)
    sh, sm = divmod(start_min, 60)
    eh, em = divmod(end_min, 60)
    s_et = datetime.datetime.combine(day, datetime.time(sh, sm))
    e_et = datetime.datetime.combine(day, datetime.time(eh, em))
    sj = to_jst(eastern_to_utc(s_et))
    ej = to_jst(eastern_to_utc(e_et))
    sp = "翌 " if sj.date() > day else ""
    ep = "翌 " if ej.date() > day and ej.date() != sj.date() else ""
    return "%s%s〜%s%s JST（%s〜%s ET）" % (
        sp, sj.strftime("%H:%M"), ep, ej.strftime("%H:%M"),
        s_et.strftime("%H:%M"), e_et.strftime("%H:%M"))


def parse_now(text):
    if not text:
        return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0, tzinfo=None)
    t = text.strip().replace("Z", "+00:00")
    try:
        dt = datetime.datetime.fromisoformat(t)
    except ValueError:
        raise TMError('--now には "2026-10-19 10:15"（ニューヨーク時刻）または ...Z（UTC）形式で時刻を指定してください')
    if dt.tzinfo is None:
        return eastern_to_utc(dt)
    return (dt - dt.utcoffset()).replace(tzinfo=None)


def utc_of(ts):
    return EPOCH + datetime.timedelta(seconds=int(ts))


def parse_clock(text, what):
    m = re.match(r"^\s*(\d{1,2}):(\d{2})\s*(?:([AaPp])\.?\s*[Mm]\.?)?\s*$", str(text or ""))
    if not m:
        raise TMError("%s には 10:15 AM や 15:55 のようなニューヨーク時刻を指定してください（入力値: %r）" % (what, text))
    h, mi, ap = int(m.group(1)), int(m.group(2)), (m.group(3) or "").lower()
    if mi > 59 or h > 23 or (ap and not 1 <= h <= 12):
        raise TMError("%s の %r は有効な時刻ではありません" % (what, text))
    if ap == "p" and h != 12:
        h += 12
    elif ap == "a" and h == 12:
        h = 0
    elif not ap and 1 <= h <= 8:
        h += 12
    return h * 60 + mi


def clock12(minutes):
    h, m = divmod(minutes, 60)
    return "%d:%02d %s" % (h % 12 or 12, m, "AM" if h < 12 else "PM")


def clock24(minutes):
    return "%02d:%02d" % divmod(minutes, 60)


def chart_url(sym, host="query2"):
    return "https://%s.finance.yahoo.com/v8/finance/chart/%s?range=60d&interval=5m" % (
        host, urllib.parse.quote(sym.upper().replace(".", "-")))


def _sleep(seconds):
    time.sleep(seconds)


def _get(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def fetch_chart(sym):
    last = None
    for n, host in enumerate(HOSTS):
        if n:
            _sleep(PAUSE)
        for attempt in (0, 1):
            url = chart_url(sym, host)
            try:
                return _get(url)
            except urllib.error.HTTPError as e:
                last = e.code
                try:
                    e.close()
                except Exception:
                    pass
                if e.code == 429 and attempt == 0:
                    _sleep(BACKOFF)
                    continue
                if e.code == 429 or e.code >= 500:
                    break
                if e.code == 404:
                    raise TMError("Yahoo に %s のチャートがありません（HTTP 404）: ティッカーを確認してください" % sym.upper())
                raise TMError("Yahoo から %s に対して HTTP %d が返されました" % (sym.upper(), e.code))
            except urllib.error.URLError as e:
                raise TMError("Yahoo に接続できませんでした: %s" % e.reason)
            except OSError as e:
                raise TMError("Yahoo に接続できませんでした: %s" % e)
    if last == 429:
        raise TMError("Yahoo でレート制限（HTTP 429）が発生しています。1分ほど待ってから再実行してください。")
    raise TMError("Yahoo の両ホストから %s に対して HTTP %s が返されました。しばらくしてから再実行してください。" % (sym.upper(), last))


def read_offline(path, sym):
    if os.path.isdir(path):
        for name in ("%s-60d5m.json" % sym.upper(), "%s-60d5m.json.gz" % sym.upper()):
            if os.path.exists(os.path.join(path, name)):
                path = os.path.join(path, name)
                break
        else:
            raise TMError("%s に %s-60d5m.json(.gz) が見つかりません" % (path, sym.upper()))
    if not os.path.exists(path):
        raise TMError("オフラインチャートファイルが見つかりません: %s" % path)
    opener = gzip.open if path.endswith(".gz") else open
    try:
        with opener(path, "rt", encoding="utf-8") as fh:
            return fh.read()
    except OSError as e:
        raise TMError("%s を読み込めませんでした: %s" % (path, e))


def chart_result(text, sym):
    try:
        data = json.loads(text)
    except ValueError:
        raise TMError("%s の Yahoo レスポンスが JSON ではありません" % sym.upper())
    chart = data.get("chart") if isinstance(data, dict) else None
    if not isinstance(chart, dict):
        raise TMError("%s の Yahoo レスポンスが想定外の形式でした" % sym.upper())
    res = chart.get("result")
    if not res:
        err = chart.get("error") or {}
        raise TMError("Yahoo に %s のデータがありません: %s" % (sym.upper(), err.get("description") or "不明なティッカー"))
    return res[0]


def parse_bars(result, now_utc):
    meta = result.get("meta") or {}
    stamps = result.get("timestamp") or []
    q = ((result.get("indicators") or {}).get("quote") or [{}])[0] or {}
    cols = [q.get(k) or [] for k in ("open", "high", "low", "close", "volume")]
    as_of = now_utc
    rmt = meta.get("regularMarketTime")
    if isinstance(rmt, (int, float)) and utc_of(rmt) < as_of:
        as_of = utc_of(rmt)
    dropped = {"no_price": 0, "off_grid": 0, "not_complete": 0, "outside_hours": 0}
    bars = {}
    for i, ts in enumerate(stamps):
        o, h, l, c, v = [col[i] if i < len(col) else None for col in cols]
        if ts is None or None in (o, h, l, c):
            dropped["no_price"] += 1
            continue
        ts = int(ts)
        if ts % INTERVAL:
            dropped["off_grid"] += 1
            continue
        start = utc_of(ts)
        local = to_eastern(start)
        mins = local.hour * 60 + local.minute - OPEN_MIN
        if mins < 0 or mins >= SESSION_BARS * 5:
            dropped["outside_hours"] += 1
            continue
        if start + datetime.timedelta(seconds=INTERVAL) > as_of:
            dropped["not_complete"] += 1
            continue
        bars[ts] = {"date": local.date().isoformat(), "slot": mins // 5, "start": local.strftime("%H:%M"),
                    "o": o, "h": h, "l": l, "c": c, "v": v or 0}
    return meta, [bars[t] for t in sorted(bars)], dropped


def split_sessions(bars):
    days = {}
    for b in bars:
        days.setdefault(b["date"], {})[b["slot"]] = b
    return days


def full_sessions(days, before):
    full, short = [], []
    for d in sorted(days):
        if d >= before:
            continue
        s = days[d]
        if len(s) == SESSION_BARS:
            full.append((d, [s[i] for i in range(SESSION_BARS)]))
        else:
            short.append({"date": d, "bars": len(s)})
    return full, short


def build_pool(sessions):
    pool = [[] for _ in range(SESSION_BARS)]
    for _, D in sessions:
        for i in range(1, SESSION_BARS):
            pc = D[i - 1]["c"]
            pool[i].append((D[i]["o"] / pc, D[i]["h"] / pc, D[i]["l"] / pc, D[i]["c"] / pc))
    return pool


def pct(a, q):
    return a[min(len(a) - 1, int(q * len(a)))]


def simulate(pool, entry, stop, target, k, last, replays=10000, seed=19, window=2, side="buy"):
    long = side == "buy"
    risk = (entry - stop) if long else (stop - entry)
    r_target = round(((target - entry) if long else (entry - target)) / risk, 4)

    def slot(rng, i):
        return i if window == 0 else min(SESSION_BARS - 1, max(1, i + rng.randint(-window, window)))

    rng = random.Random(seed)
    choice = rng.choice
    outcomes, closes, paths = [], [], []
    for n in range(replays):
        p = entry
        outcome = None
        keep = n < SAMPLE_PATHS
        path = [entry]
        for i in range(k + 1, last + 1):
            o, h, l, c = choice(pool[slot(rng, i)])
            hi, lo, cl = p * h, p * l, p * c
            if outcome is None:
                if long:
                    if lo <= stop:
                        outcome = "stop"
                    elif hi >= target:
                        outcome = "target"
                else:
                    if hi >= stop:
                        outcome = "stop"
                    elif lo <= target:
                        outcome = "target"
            p = cl
            if keep:
                path.append(round(p, 2))
        outcomes.append(outcome or "close")
        closes.append(p)
        if keep:
            paths.append(path)
    cnt = {x: outcomes.count(x) for x in ("target", "stop", "close")}
    green = sum(1 for o, p in zip(outcomes, closes)
                if o == "target" or (o == "close" and (p > entry if long else p < entry)))
    Rs = [r_target if o == "target" else -1.0 if o == "stop" else ((p - entry) if long else (entry - p)) / risk
          for o, p in zip(outcomes, closes)]
    srt = sorted(closes)
    rng = random.Random(seed)
    choice = rng.choice
    allp = []
    for n in range(BAND_PATHS):
        p = entry
        path = [entry]
        for i in range(k + 1, last + 1):
            o, h, l, c = choice(pool[slot(rng, i)])
            p = p * c
            path.append(p)
        allp.append(path)
    bands = []
    for j in range(last - k + 1):
        col = sorted(pp[j] for pp in allp)
        bands.append([round(pct(col, q), 2) for q in BAND_Q])
    lo_, hi_ = pct(srt, 0.01), pct(srt, 0.99)
    W = (hi_ - lo_) / HIST_BINS
    bins = [0] * HIST_BINS
    for c in srt:
        b = int((c - lo_) / W) if W > 0 else 0
        if 0 <= b < HIST_BINS:
            bins[b] += 1
    return {
        "replays": replays, "seed": seed, "window": window, "bars_left": last - k,
        "p_target": round(cnt["target"] / replays, 4), "p_stop": round(cnt["stop"] / replays, 4),
        "p_neither": round(cnt["close"] / replays, 4), "p_green": round(green / replays, 4),
        "median_close": round(pct(srt, 0.5), 2), "p5_close": round(pct(srt, 0.05), 2),
        "p95_close": round(pct(srt, 0.95), 2), "avg_R": round(statistics.mean(Rs), 3),
        "r_at_target": r_target, "band_paths": BAND_PATHS, "bands": bands, "sample_paths": paths,
        "hist": {"lo": round(lo_, 2), "hi": round(hi_, 2), "bins": bins},
    }


def cents_away(x, long):
    c = round(x * 100, 4)
    return (math.floor(c) if long else math.ceil(c)) / 100.0


def opening_range(D, n):
    rows = [D[i] for i in range(n)]
    return max(b["h"] for b in rows), min(b["l"] for b in rows)


def rule_stop(rule, oh, ol, entry, long):
    r = rule["stop_rule"]
    if r == "or_mid":
        return cents_away((oh + ol) / 2, long)
    if r in ("or_low", "or_high"):
        return cents_away(ol if long else oh, long)
    frac = rule["stop_pct"] / 100.0
    return cents_away(entry * (1 - frac) if long else entry * (1 + frac), long)


def history_replay(sessions, rule, last, side="buy"):
    long = side == "buy"
    n = rule["or_minutes"] // 5
    trades = []
    for d, D in sessions:
        oh, ol = opening_range(D, n)
        kk = next((i for i in range(n, last + 1) if (D[i]["c"] > oh if long else D[i]["c"] < ol)), None)
        if kk is None:
            continue
        e = round(D[kk]["c"], 2)
        s = rule_stop(rule, oh, ol, e, long)
        risk = (e - s) if long else (s - e)
        if risk <= 0:
            continue
        t = round(e + rule["target_r"] * risk, 2) if long else round(e - rule["target_r"] * risk, 2)
        oc = None
        for b in D[kk + 1:last + 1]:
            if (b["l"] <= s) if long else (b["h"] >= s):
                oc = "stop"
                break
            if (b["h"] >= t) if long else (b["l"] <= t):
                oc = "target"
                break
        cl = D[last]["c"]
        R = ((t - e) if long else (e - t)) / risk if oc == "target" else -1.0 if oc == "stop" else \
            ((cl - e) if long else (e - cl)) / risk
        trades.append({"date": d, "time": clock12(OPEN_MIN + 5 * (kk + 1)), "entry": e, "stop": s, "target": t,
                       "outcome": oc or "close", "R": round(R, 2)})
    return {
        "sessions": len(sessions), "triggered": len(trades),
        "target": sum(1 for x in trades if x["outcome"] == "target"),
        "stop": sum(1 for x in trades if x["outcome"] == "stop"),
        "close": sum(1 for x in trades if x["outcome"] == "close"),
        "green": sum(1 for x in trades if x["R"] > 0),
        "avg_R": round(statistics.mean(x["R"] for x in trades), 3) if trades else None,
        "rule": rule, "trades": trades,
    }


def _num(v, what):
    try:
        x = float(v)
    except (TypeError, ValueError):
        raise TMError("プランの %s には数値を指定してください（入力値: %r）" % (what, v))
    if not x > 0 or math.isinf(x):
        raise TMError("プランの %s には正の価格を指定してください（入力値: %r）" % (what, v))
    return x


def load_plan(a, now_utc):
    if a.symbol:
        missing = [f for f in ("entry", "stop", "target", "entry_time") if getattr(a, f) is None]
        if missing:
            raise TMError("--symbol 指定時は %s もあわせて指定してください" % ", ".join("--" + m.replace("_", "-") for m in missing))
        raw = {"symbol": a.symbol, "side": a.side, "date": a.date or to_eastern(now_utc).date().isoformat(),
               "entry": a.entry, "stop": a.stop, "target": a.target, "entry_time": a.entry_time,
               "setup": a.setup, "opening_range": {"minutes": a.or_minutes}, "stop_rule": a.stop_rule,
               "interval": "5m"}
        src = "flags"
    else:
        if not os.path.exists(a.plan):
            raise TMError("%s にプランがありません: 先に /exitplan を実行するか、--symbol --date --entry --stop "
                          "--target --entry-time を指定してください" % a.plan)
        try:
            with open(a.plan, encoding="utf-8") as fh:
                raw = json.load(fh)
        except ValueError as e:
            raise TMError("%s は有効な JSON ではありません: %s" % (a.plan, e))
        if not isinstance(raw, dict):
            raise TMError("%s はトレードプラン形式ではありません" % a.plan)
        src = a.plan
    return normalize_plan(raw, src)


def normalize_plan(raw, src="flags"):
    sym = str(raw.get("symbol") or "").strip().upper()
    if not re.match(r"^[A-Z][A-Z0-9.\-]{0,9}$", sym):
        raise TMError("プランに有効なティッカーシンボルが必要です（入力値: %r）" % raw.get("symbol"))
    side = str(raw.get("side") or "buy").lower()
    if side not in ("buy", "sell"):
        raise TMError("side は buy または sell を指定してください（入力値: %r）" % raw.get("side"))
    interval = str(raw.get("interval") or "5m")
    if interval != "5m":
        raise TMError("5分足のみ対応しています（プランの指定: %s）: Yahoo の無料データは5分足が60日分あるのに対し、"
                      "1分足は約7日分しかなく十分なリプレイ母集団を作れません" % interval)
    try:
        date = datetime.date.fromisoformat(str(raw.get("date") or "")).isoformat()
    except ValueError:
        raise TMError("プランに 2026-10-19 のような日付が必要です（入力値: %r）" % raw.get("date"))
    entry, stop, target = (_num(raw.get(k), k) for k in ("entry", "stop", "target"))
    long = side == "buy"
    if long and not stop < entry < target:
        raise TMError("買い（buy）では stop < entry < target である必要があります（stop=%s, entry=%s, target=%s）" % (stop, entry, target))
    if not long and not target < entry < stop:
        raise TMError("売り（sell）では target < entry < stop である必要があります（target=%s, entry=%s, stop=%s）" % (target, entry, stop))
    k = None
    if raw.get("entry_time"):
        close_min = parse_clock(raw["entry_time"], "entry_time")
        if (close_min - OPEN_MIN) % 5:
            raise TMError("entry_time %s は5分グリッド上ではありません（足の確定時刻を指定してください。例: 10:15 AM）"
                          % raw["entry_time"])
        k = (close_min - OPEN_MIN) // 5 - 1
    if raw.get("entry_bar") is not None:
        try:
            kb = int(raw["entry_bar"])
        except (TypeError, ValueError):
            raise TMError("entry_bar には足の番号（整数）を指定してください（入力値: %r）" % raw["entry_bar"])
        if k is not None and kb != k:
            raise TMError("プラン内で矛盾があります: entry_bar は %d ですが、entry_time %s は %d 本目です"
                          % (kb, raw["entry_time"], k))
        k = kb
    if k is None:
        raise TMError("プランには entry_time（エントリー足の確定時刻、例: 10:15 AM）または entry_bar が必要です")
    if not 0 <= k <= SESSION_BARS - 2:
        raise TMError("リプレイ対象の足を残すため、エントリーは %s の間に確定している必要があります"
                      "（入力値: %s）" % (fmt_jst_et_range_min(date, OPEN_MIN + 5, CLOSE_MIN - 5),
                                       fmt_jst_et_min(date, OPEN_MIN + 5 * (k + 1))))
    orng = raw.get("opening_range") or {}
    or_min = orng.get("minutes", 15) if isinstance(orng, dict) else 15
    try:
        or_min = int(or_min)
    except (TypeError, ValueError):
        raise TMError("opening_range.minutes には数値を指定してください")
    if or_min < 5 or or_min % 5 or or_min >= 390:
        raise TMError("opening_range.minutes には5の倍数を指定してください（入力値: %s）" % or_min)
    risk = (entry - stop) if long else (stop - entry)
    return {
        "symbol": sym, "side": side, "date": date, "setup": str(raw.get("setup") or "orb"),
        "entry": entry, "entry_time": clock12(OPEN_MIN + 5 * (k + 1)), "entry_bar": k,
        "stop": stop, "target": target, "risk_per_share": round(risk, 2),
        "target_r": round(((target - entry) if long else (entry - target)) / risk, 2),
        "opening_range": dict(orng, minutes=or_min) if isinstance(orng, dict) else {"minutes": or_min},
        "stop_rule": str(raw.get("stop_rule") or "auto"), "interval": "5m",
        "flat_by": raw.get("flat_by"), "from": src,
    }


def resolve_rule(plan, entry_day):
    if plan["setup"].lower() != "orb":
        return None
    long = plan["side"] == "buy"
    n = plan["opening_range"]["minutes"] // 5
    rule = {"setup": "orb", "or_minutes": plan["opening_range"]["minutes"], "stop_rule": plan["stop_rule"],
            "target_r": plan["target_r"],
            "stop_pct": round(100.0 * plan["risk_per_share"] / plan["entry"], 4)}
    far = "or_low" if long else "or_high"
    if rule["stop_rule"] == "auto":
        rule["stop_rule"] = "pct"
        if all(i in entry_day for i in range(n)):
            oh, ol = opening_range(entry_day, n)
            if abs(cents_away((oh + ol) / 2, long) - plan["stop"]) < 0.005:
                rule["stop_rule"] = "or_mid"
            elif abs(cents_away(ol if long else oh, long) - plan["stop"]) < 0.005:
                rule["stop_rule"] = far
    elif rule["stop_rule"] in ("or_low", "or_high") and rule["stop_rule"] != far:
        rule["stop_rule"] = "pct"
    elif rule["stop_rule"] not in ("or_mid", far):
        rule["stop_rule"] = "pct"
    if rule["stop_rule"] != "pct":
        del rule["stop_pct"]
    return rule


def _until_disp(mc, date=None):
    t = mc.get("until") or "16:00"
    if date:
        return fmt_jst_et_min(date, int(t[:2]) * 60 + int(t[3:]))
    return "%s ET" % t


def lean(mc):
    pt, ps = mc["p_target"], mc["p_stop"]
    if pt + ps <= 0:
        return None
    r = mc.get("r_at_target") or 1.0
    share, even = pt / (pt + ps), 1.0 / (1.0 + r)
    return share - even, share, even


def verdict(mc, date=None):
    pt, ps = mc["p_target"], mc["p_stop"]
    lv = lean(mc)
    if lv is None:
        u = _until_disp(mc, date)
        return "%s までにターゲットにもストップにも到達したリプレイはありません: すべて %s 時点の価格で決まります。" % (u, u)
    d, share, even = lv
    r = mc.get("r_at_target") or 1.0
    one_r = abs(r - 1.0) < 0.005
    if abs(d) < COIN_FLIP:
        head = "ほぼ五分五分" if one_r else "損益分岐点付近"
    elif abs(d) < STRONG:
        head = "ターゲット寄り" if d > 0 else "ストップ寄り"
    else:
        head = "大きくターゲット寄り" if d > 0 else "大きくストップ寄り"
    odds = "ターゲット先着 %.1f %% vs ストップ先着 %.1f %%" % (100 * pt, 100 * ps)
    if one_r:
        return "%s: %s。" % (head, odds)
    return ("%s: %gR では決着したリプレイのうち %.0f %% でターゲット先着が必要ですが、"
            "結果は %.0f %% でした（%s）。" % (head, round(r, 2), 100 * even, 100 * share, odds))


def verdict_notes(mc, date=None):
    notes = []
    pn = mc.get("p_neither", 0)
    if pn > MANY_NEITHER and lean(mc) is not None:
        u = _until_disp(mc, date)
        notes.append("リプレイの %.1f %% は %s までにどちらも未到達で、%s 時点の価格で決まります。"
                     % (100 * pn, u, u))
    lv = lean(mc)
    avg = mc.get("avg_R")
    if lv and abs(lv[0]) >= COIN_FLIP and avg is not None and avg != 0 and (avg > 0) != (lv[0] > 0):
        notes.append("それでも平均Rは %+.3f です: どちらも未到達だったリプレイが逆方向へ引き寄せています。" % avg)
    return notes


def time_machine(text, plan, now_utc, replays=10000, seed=19, window=2, until=None, source="yahoo"):
    if not 1 <= replays <= 1000000:
        raise TMError("--replays は 1〜1,000,000 の範囲で指定してください")
    if not 0 <= window <= 10:
        raise TMError("--window は 0〜10 本の範囲で指定してください")
    sym = plan["symbol"]
    result = chart_result(text, sym)
    meta, bars, dropped = parse_bars(result, now_utc)
    msym = str(meta.get("symbol") or "").upper()
    if msym and msym != sym.replace(".", "-"):
        raise TMError("データは %s のものですが、プランは %s です" % (msym, sym))
    gran = meta.get("dataGranularity")
    if gran and gran != "5m":
        raise TMError("データの時間足は %s です。タイムマシンには5分足が必要です" % gran)
    if not bars:
        raise TMError("データ内に %s の確定済み5分足がありません" % sym)
    k = plan["entry_bar"]
    early = plan["date"] in NYSE_EARLY_CLOSE
    end_min = EARLY_MIN if early else CLOSE_MIN
    until_min = end_min if until is None else parse_clock(until, "--until")
    if (until_min - OPEN_MIN) % 5 or until_min > end_min:
        raise TMError("--until は5分グリッド上で %s%s 以前を指定してください"
                      % (fmt_jst_et_min(plan["date"], end_min), "（短縮取引）" if early else ""))
    last = (until_min - OPEN_MIN) // 5 - 1
    if last <= k:
        raise TMError("--until %s では %s エントリー後にリプレイできる足が残りません" % (
            fmt_jst_et_min(plan["date"], until_min), fmt_jst_et_min(plan["date"], OPEN_MIN + 5 * (k + 1))))
    days = split_sessions(bars)
    entry_day = days.get(plan["date"], {})
    if k not in entry_day:
        if not entry_day:
            reason = "その日の足がありません"
        else:
            last_s = entry_day[max(entry_day)]["start"]
            reason = "データは %s の足までしかありません" % fmt_jst_et_min(
                plan["date"], int(last_s[:2]) * 60 + int(last_s[3:]))
        raise TMError("エントリー足がデータ内にありません: %s の %s における %s の確定足（%s 確定）が見つかりません（%s）"
                      % (plan["date"], sym, fmt_jst_et_min(plan["date"], OPEN_MIN + 5 * k),
                         fmt_jst_et_min(plan["date"], OPEN_MIN + 5 * (k + 1)), reason))
    eb = entry_day[k]
    warn = []
    if not eb["l"] - 0.01 <= plan["entry"] <= eb["h"] + 0.01:
        warn.append("プランのエントリー価格 %.2f は該当足の高安値レンジ（%.2f〜%.2f）の外にあります"
                    % (plan["entry"], eb["l"], eb["h"]))
    sessions, short = full_sessions(days, plan["date"])
    if len(sessions) < MIN_SESSIONS:
        raise TMError("データ内の %s より前の完全な営業日が %s は %d 日しかありません。タイムマシンには最低 %d 営業日必要です"
                      % (plan["date"], sym, len(sessions), MIN_SESSIONS))
    pool = build_pool(sessions)
    mc = simulate(pool, plan["entry"], plan["stop"], plan["target"], k, last, replays, seed, window, plan["side"])
    mc = dict(mc, until=clock24(until_min), pool_sessions=len(sessions), pool_from=sessions[0][0],
              pool_to=sessions[-1][0],
              band_times=[clock24(OPEN_MIN + 5 * (j + 1)) for j in range(k, last + 1)])
    rule = resolve_rule(plan, entry_day)
    plan_out = {kk: v for kk, v in plan.items() if v is not None}
    if rule:
        plan_out["stop_rule"] = rule["stop_rule"]
        history = history_replay(sessions, rule, last, plan["side"])
    else:
        history = {"sessions": len(sessions), "triggered": 0, "rule": None, "trades": [],
                   "note": "スキップ: 過去リプレイはオープニングレンジ・ブレイクアウト（orb）のみ対応しています"
                           "（このプランのセットアップ: %r）" % plan["setup"]}
    last_bar = bars[-1]
    return {
        "created_by": "replay",
        "created_at": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source": source,
        "data": {"symbol": msym or sym, "interval": "5m", "range": "60d",
                 "last_bar": "%s %s ET" % (last_bar["date"], last_bar["start"]),
                 "dropped": dropped, "short_sessions_left_out": short},
        "plan": plan_out,
        "mc": mc,
        "history": history,
        "verdict": verdict(mc, plan["date"]),
        "verdict_notes": verdict_notes(mc, plan["date"]),
        "warnings": warn,
        "note": ("%s 自身の直近 %d 営業日から構築したシミュレーションです。予測ではありません: 決算・ニュース・売買停止などにより、"
                 "過去セッションにない値動きが起こり得ます。同じシードなら同じ数値になります。" % (sym, len(sessions))),
    }


def pc(x):
    return "%.1f %%" % (100.0 * x)


def report(doc):
    p, m, h = doc["plan"], doc["mc"], doc["history"]
    long = p["side"] == "buy"
    until_min = int(m["until"][:2]) * 60 + int(m["until"][3:])
    until = fmt_jst_et_min(p["date"], until_min)
    entry_min = OPEN_MIN + 5 * (p["entry_bar"] + 1)
    entry_t = fmt_jst_et_min(p["date"], entry_min)
    span = fmt_jst_et_range_min(p["date"], entry_min, until_min)
    wd = WEEKDAYS[datetime.date.fromisoformat(p["date"]).weekday()]
    r = p["target_r"]
    side_jp = "買い" if long else "売り"
    lines = [
        "%s %s（%s(%s)）: エントリー $%.2f（%s / %d本目）、ストップ $%.2f、ターゲット $%.2f（%sR、1株リスク $%.2f）"
        % (p["symbol"], side_jp, p["date"], wd, p["entry"], entry_t, p["entry_bar"], p["stop"],
           p["target"], ("%g" % r), p["risk_per_share"]),
        "当日残りセッションを %s 回リプレイ（%s、5分足 %d本、シード %d）"
        % ("{:,}".format(m["replays"]), span, m["bars_left"], m["seed"]),
        "各足は %s 自身の直近 %d 営業日（%s〜%s）の同時間帯（前後%d本）の5分足から抽出。"
        % (p["symbol"], m["pool_sessions"], m["pool_from"], m["pool_to"], m["window"]),
        "",
        "  ターゲット先着  %s" % pc(m["p_target"]),
        "  ストップ先着    %s" % pc(m["p_stop"]),
        "  未決着          %-8s %s 時点でまだ保有中" % (pc(m["p_neither"]), until),
        "  プラス圏        %-8s ターゲット先着、または %s 時点でエントリーより%s" % (pc(m["p_green"]),
                                                                       until, "上" if long else "下"),
        "",
        "  %s 時点の価格分布: 中央値 $%.2f、90%% のリプレイが $%.2f〜$%.2f の範囲"
        % (until, m["median_close"], m["p5_close"], m["p95_close"]),
        "  平均R: %+.3f（1R = $%.2f リスク：ターゲットで %sR、ストップで -1R）"
        % (m["avg_R"], p["risk_per_share"], ("+%g" % m["r_at_target"])),
        "",
    ]
    if h.get("rule"):
        ru = h["rule"]
        stop_words = {"or_mid": "オープニングレンジ中央値", "or_low": "オープニングレンジ安値",
                      "or_high": "オープニングレンジ高値"}.get(ru["stop_rule"],
                                                           "エントリーから %.2f %%" % ru.get("stop_pct", 0))
        if h["triggered"]:
            lines.append("過去実績: 同じルール（%d分レンジ、ストップ=%s、%gRターゲット）を過去 %d 営業日に適用したところ %d 回発火："
                         "ターゲット %d回、ストップ %d回、未決着 %d回。平均R %+.3f。"
                         % (ru["or_minutes"], stop_words, ru["target_r"], h["sessions"], h["triggered"],
                            h["target"], h["stop"], h["close"], h["avg_R"]))
        else:
            lines.append("過去実績: 過去 %d 営業日で同じルールは1度も発火しませんでした。" % h["sessions"])
    else:
        lines.append("過去実績: " + h.get("note", "スキップ"))
    lines += ["", doc["verdict"]] + list(doc.get("verdict_notes") or []) + [""]
    for w in doc.get("warnings") or []:
        lines.append("注意: " + w)
    if doc["data"]["short_sessions_left_out"]:
        lines.append("短縮取引日・欠損日 %d 件を除外: %s"
                     % (len(doc["data"]["short_sessions_left_out"]),
                        ", ".join(x["date"] for x in doc["data"]["short_sessions_left_out"])))
    lines.append(doc["note"] + " 同じ結果を再現するには --seed %d を指定してください。" % m["seed"])
    return lines


def render_chart(doc, height=17):
    p, m = doc["plan"], doc["mc"]
    bands, times = m["bands"], m["band_times"]
    lo = min([b[0] for b in bands] + [p["stop"], p["target"]])
    hi = max([b[4] for b in bands] + [p["stop"], p["target"]])
    pad = (hi - lo) * 0.04 or 0.01
    lo, hi = lo - pad, hi + pad
    step = (hi - lo) / (height - 1)

    def row(price):
        return max(0, min(height - 1, int(round((hi - price) / step))))
    grid = [[" "] * len(bands) for _ in range(height)]
    for j, b in enumerate(bands):
        r5, r25, r50, r75, r95 = [row(x) for x in b]
        for r in range(r95, r5 + 1):
            grid[r][j] = "."
        for r in range(r75, r25 + 1):
            grid[r][j] = ":"
        grid[r50][j] = "*"
    marks = {row(p["target"]): "target", row(p["stop"]): "stop"}
    if row(p["entry"]) not in marks:
        marks[row(p["entry"])] = "entry"
    mark_labels = {"target": "ターゲット", "stop": "ストップ", "entry": "エントリー"}
    for r in (row(p["target"]), row(p["stop"])):
        grid[r] = ["-" if ch == " " else ch for ch in grid[r]]
    day = datetime.date.fromisoformat(p["date"])
    entry_min = OPEN_MIN + 5 * (p["entry_bar"] + 1)
    out = ["%s %s、%s エントリーからのリプレイ経路 %s 本（シード %d）" % (
        p["symbol"], p["date"], fmt_jst_et_min(p["date"], entry_min),
        "{:,}".format(m.get("band_paths", BAND_PATHS)), m["seed"])]
    for r in range(height):
        label = marks.get(r)
        price = {"target": p["target"], "stop": p["stop"], "entry": p["entry"]}.get(label, hi - r * step)
        left = ("%9.2f |" % price) if (label or r in (0, height - 1)) else "          |"
        out.append(left + "".join(grid[r]) + ("  " + mark_labels[label] if label else ""))
    axis = [" "] * len(bands)
    for j in sorted({0, len(bands) // 2, len(bands) - 1}):
        t = times[j]
        et_dt = datetime.datetime.combine(day, datetime.time(int(t[:2]), int(t[3:])))
        lab = to_jst(eastern_to_utc(et_dt)).strftime("%H:%M")
        s = max(0, min(j, len(bands) - len(lab)))
        axis[s:s + len(lab)] = list(lab)
    out.append("          +" + "-" * len(bands))
    out.append("           " + "".join(axis))
    start_min = int(times[0][:2]) * 60 + int(times[0][3:])
    end_min = int(times[-1][:2]) * 60 + int(times[-1][3:])
    out.append("横軸: JST（%s）" % fmt_jst_et_range_min(p["date"], start_min, end_min))
    out.append("* 中央値   : 経路の中央50%   . 経路の90%   - ストップ・ターゲット")
    return out


def _write(path, doc):
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, indent=1, ensure_ascii=False)
        fh.write("\n")


def compute(a):
    now = parse_now(a.now)
    plan = load_plan(a, now)
    if a.offline:
        text, source = read_offline(a.offline, plan["symbol"]), "offline"
    else:
        text, source = fetch_chart(plan["symbol"]), "yahoo"
    return time_machine(text, plan, now, a.replays, a.seed, a.window, a.until, source)


def cmd_run(a):
    doc = compute(a)
    if a.write:
        _write(a.write, doc)
    if a.json:
        slim = dict(doc, mc={k: v for k, v in doc["mc"].items() if k != "sample_paths"})
        print(json.dumps(slim, indent=2, ensure_ascii=False))
    else:
        print("\n".join(report(doc)))
        if a.write:
            print("%s に書き出しました。" % a.write)
        print("次のステップ: /sizing で資金枠と1トレードあたりの最大損失に合わせて株数を算出します。")
    return 0


def cmd_chart(a):
    if a.from_file:
        if not os.path.exists(a.from_file):
            raise TMError("%s がありません: 先に replay.py run --write を実行してください" % a.from_file)
        try:
            with open(a.from_file, encoding="utf-8") as fh:
                doc = json.load(fh)
            doc["mc"]["bands"]
        except (ValueError, KeyError, TypeError):
            raise TMError("%s はタイムマシンの結果ファイルではありません" % a.from_file)
    else:
        doc = compute(a)
    print("\n".join(render_chart(doc)))
    print("\n".join([doc.get("verdict", "")] + list(doc.get("verdict_notes") or [])))
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="タイムマシン（replay）：計画中のデイトレードをリプレイします。")
    sub = ap.add_subparsers(dest="cmd")

    def common(p):
        p.add_argument("--plan", default="trader/plan.json", help="exitplan で作成したトレードプラン")
        p.add_argument("--symbol", help="フラグでプランを指定する場合のティッカーシンボル")
        p.add_argument("--side", default="buy", choices=["buy", "sell"])
        p.add_argument("--date", help="プランの対象日 YYYY-MM-DD（既定値：ニューヨーク時刻の当日）")
        p.add_argument("--entry", type=float)
        p.add_argument("--stop", type=float)
        p.add_argument("--target", type=float)
        p.add_argument("--entry-time", help='エントリー足の終値時刻（例："10:15 AM"）')
        p.add_argument("--setup", default="orb")
        p.add_argument("--or-minutes", type=int, default=15)
        p.add_argument("--stop-rule", default="auto", choices=["auto", "or_mid", "or_low", "or_high", "pct"])
        p.add_argument("--replays", type=int, default=10000)
        p.add_argument("--seed", type=int, default=19)
        p.add_argument("--window", type=int, default=2, help="同時間帯の前後何本分から過去足を抽出するか")
        p.add_argument("--until", help="各リプレイの終了時刻（既定値：引けの 16:00）")
        p.add_argument("--offline", metavar="FILE", help="保存済み Yahoo チャート JSON（.json または .json.gz、ネットワーク不使用）")
        p.add_argument("--now", help='現在時刻を上書き指定（ニューヨーク時刻 "2026-10-19 10:15" または UTC ISO ...Z）')

    p = sub.add_parser("run", help="プランをリプレイ（10,000回のシミュレーション＋過去実績）")
    common(p)
    p.add_argument("--json", action="store_true")
    p.add_argument("--write", nargs="?", const="trader/timemachine.json", metavar="PATH",
                   help="結果を JSON ファイルに保存（既定値：trader/timemachine.json）")
    p = sub.add_parser("chart", help="リプレイ結果の ASCII ファンチャートを表示")
    common(p)
    p.add_argument("--from", dest="from_file", nargs="?", const="trader/timemachine.json", metavar="PATH",
                   help="再計算せず保存済みの結果ファイルから描画する")
    a = ap.parse_args(argv)
    if not a.cmd:
        ap.print_help()
        return 1
    try:
        return {"run": cmd_run, "chart": cmd_chart}[a.cmd](a)
    except TMError as e:
        print("replay.py: %s" % e, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
