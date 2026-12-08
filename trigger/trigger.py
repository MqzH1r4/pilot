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
PAUSE = 0.5
BACKOFF = 5.0
GRACE = 2
SETTLE = 60
HOSTS = ("query2", "query1")
INTERVALS = {"1m": 60, "5m": 300}
DEFAULTS = {"no_entries_before": "09:45", "no_entries_after": "15:30"}
EPOCH = datetime.datetime(1970, 1, 1)

NYSE_HOLIDAYS = {
    "2026-01-01": "New Year's Day",
    "2026-01-19": "Martin Luther King, Jr. Day",
    "2026-02-16": "Washington's Birthday",
    "2026-04-03": "Good Friday",
    "2026-05-25": "Memorial Day",
    "2026-06-19": "Juneteenth National Independence Day",
    "2026-07-03": "Independence Day (observed)",
    "2026-09-07": "Labor Day",
    "2026-11-26": "Thanksgiving Day",
    "2026-12-25": "Christmas Day",
    "2027-01-01": "New Year's Day",
    "2027-01-18": "Martin Luther King, Jr. Day",
    "2027-02-15": "Washington's Birthday",
    "2027-03-26": "Good Friday",
    "2027-05-31": "Memorial Day",
    "2027-06-18": "Juneteenth National Independence Day (observed)",
    "2027-07-05": "Independence Day (observed)",
    "2027-09-06": "Labor Day",
    "2027-11-25": "Thanksgiving Day",
    "2027-12-24": "Christmas Day (observed)",
}
NYSE_EARLY_CLOSE = {
    "2026-11-27": "day after Thanksgiving",
    "2026-12-24": "Christmas Eve",
    "2027-11-26": "day after Thanksgiving",
}
CALENDAR_YEARS = (2026, 2027)
OPEN = datetime.time(9, 30)
CLOSE = datetime.time(16, 0)
EARLY = datetime.time(13, 0)


class EntryError(Exception):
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


def fmt_jst_et(et_dt, ref_date=None, seconds=False):
    jst = to_jst(eastern_to_utc(et_dt))
    base = ref_date or et_dt.date()
    pref = "翌 " if jst.date() > base else ""
    fmt = "%H:%M:%S" if seconds else "%H:%M"
    return "%s%s JST（%s ET）" % (pref, jst.strftime(fmt), et_dt.strftime(fmt))


def fmt_jst_et_dt(et_dt, seconds=False):
    jst = to_jst(eastern_to_utc(et_dt))
    fmt = "%H:%M:%S" if seconds else "%H:%M"
    if jst.date() == et_dt.date():
        return "%s %s JST（%s ET）" % (jst.strftime("%Y-%m-%d"), jst.strftime(fmt), et_dt.strftime(fmt))
    return "%s %s JST（%s %s ET）" % (jst.strftime("%Y-%m-%d"), jst.strftime(fmt),
                                    et_dt.strftime("%Y-%m-%d"), et_dt.strftime(fmt))


def fmt_jst_et_range(start_et, end_et, ref_date=None):
    base = ref_date or start_et.date()
    sj = to_jst(eastern_to_utc(start_et))
    ej = to_jst(eastern_to_utc(end_et))
    sp = "翌 " if sj.date() > base else ""
    ep = "翌 " if ej.date() > base and ej.date() != sj.date() else ""
    return "%s%s〜%s%s JST（%s〜%s ET）" % (
        sp, sj.strftime("%H:%M"), ep, ej.strftime("%H:%M"),
        start_et.strftime("%H:%M"), end_et.strftime("%H:%M"))


def utc_now():
    return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0, tzinfo=None)


def utc_of(ts):
    return EPOCH + datetime.timedelta(seconds=int(ts))


def ts_of(utc):
    return int((utc.replace(tzinfo=None) - EPOCH).total_seconds())


def iso(utc):
    return utc.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_now(text):
    if not text:
        return utc_now()
    t = text.strip()
    if t.upper().endswith(" ET"):
        t = t[:-3].strip()
    if re.match(r"^\d{1,2}:\d{2}$", t):
        t = "%s %s" % (to_eastern(utc_now()).date().isoformat(), t.zfill(5))
    t = t.replace("Z", "+00:00")
    try:
        dt = datetime.datetime.fromisoformat(t)
    except ValueError:
        raise EntryError('--now には "2026-10-19 10:15" のようなニューヨーク時間（または UTC の ...Z）を指定してください')
    if dt.tzinfo is None:
        return eastern_to_utc(dt)
    return (dt - dt.utcoffset()).replace(tzinfo=None)


def parse_hhmm(text, what):
    m = re.match(r"^\s*(\d{1,2}):(\d{2})\s*$", str(text))
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        raise EntryError("%s には 15:30 のようなニューヨーク時間を指定してください（指定値: %r）" % (what, text))
    return datetime.time(int(m.group(1)), int(m.group(2)))


def hm(t):
    return "%02d:%02d" % (t.hour, t.minute)


def short(t):
    return "%d:%02d" % (t.hour, t.minute)


def ampm(t):
    h = t.hour % 12 or 12
    return "%d:%02d %s" % (h, t.minute, "AM" if t.hour < 12 else "PM")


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


def next_open(d):
    nd = d + datetime.timedelta(days=1)
    for _ in range(15):
        if session(nd):
            return "%s 09:30" % nd.isoformat()
        nd += datetime.timedelta(days=1)
    return None


def yahoo_symbol(sym):
    return sym.upper().replace(".", "-")


def chart_path(sym, rng, interval):
    return "/v8/finance/chart/%s?range=%s&interval=%s" % (yahoo_symbol(sym), rng, interval)


def chart_range(day, today, interval):
    back = (today - day).days
    if back <= 0:
        return "1d"
    if back <= 6:
        return "5d"
    if interval == "1m":
        raise EntryError("Yahoo の1分足データは約1週間分のみ保持されています。%s には --interval 5m を使用してください" % day)
    if back <= 28:
        return "1mo"
    if back <= 58:
        return "60d"
    raise EntryError("Yahoo の5分足データは約60日分のみ保持されています。%s は古すぎます" % day)


def _open_url(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def _sleep(seconds):
    time.sleep(seconds)


def yahoo_get(path):
    last = "応答なし"
    for host in HOSTS:
        url = "https://%s.finance.yahoo.com%s" % (host, path)
        for attempt in (0, 1):
            try:
                return _open_url(url)
            except urllib.error.HTTPError as e:
                code, body = e.code, None
                try:
                    if code == 404:
                        body = e.read().decode("utf-8", "replace")
                except Exception:
                    body = None
                finally:
                    e.close()
                if code == 404:
                    if body:
                        return body
                    raise EntryError("%s に Yahoo チャートデータがありません（HTTP 404）" % url.split("?")[0])
                last = "HTTP %d" % code
                if code == 429 and attempt == 0:
                    _sleep(BACKOFF)
                    continue
                if code == 429 or code >= 500:
                    break
                raise EntryError("Yahoo が HTTP %d を返しました（%s）" % (code, url.split("?")[0]))
            except urllib.error.URLError as e:
                last = "接続失敗: %s" % (e.reason,)
                break
            except OSError as e:
                last = "ネットワークエラー: %s" % (e,)
                break
    raise EntryError("Yahoo から応答がありません（query2 / query1: %s）。しばらく待ってから再試行してください" % last)


def parse_chart(text, sym):
    try:
        data = json.loads(text)
        res = data["chart"]["result"]
    except (ValueError, KeyError, TypeError):
        raise EntryError("%s について Yahoo から想定外の応答が返されました" % sym)
    if not res:
        err = (data.get("chart") or {}).get("error") or {}
        raise EntryError("%s のデータが Yahoo にありません: %s" % (sym, err.get("description") or "不明なティッカー"))
    r = res[0] or {}
    meta = r.get("meta") or {}
    q = ((r.get("indicators") or {}).get("quote") or [{}])[0] or {}

    def at(key, i):
        arr = q.get(key) or []
        return arr[i] if i < len(arr) else None

    bars = []
    for i, t in enumerate(r.get("timestamp") or []):
        c = at("close", i)
        if t is None or c is None:
            continue
        o, h, lo = at("open", i), at("high", i), at("low", i)
        bars.append({"t": int(t), "o": float(c if o is None else o), "h": float(c if h is None else h),
                     "l": float(c if lo is None else lo), "c": float(c), "v": int(at("volume", i) or 0)})
    return {"symbol": str(meta.get("symbol") or sym).upper(), "meta": meta, "bars": bars,
            "prev_close": meta.get("previousClose") or meta.get("chartPreviousClose"),
            "data_time": meta.get("regularMarketTime")}


def read_text(path):
    if path.endswith(".gz"):
        with gzip.open(path, "rt", encoding="utf-8") as fh:
            return fh.read()
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def offline_file(path, sym):
    if os.path.isdir(path):
        for name in (sym + ".json", sym + ".json.gz", yahoo_symbol(sym) + ".json", yahoo_symbol(sym) + ".json.gz"):
            p = os.path.join(path, name)
            if os.path.exists(p):
                return p
        raise EntryError("%s 用のオフラインファイルが %s に見つかりません（%s.json が必要です）" % (sym, path, sym))
    if not os.path.exists(path):
        raise EntryError("オフラインファイルが見つかりません: %s" % path)
    return path


def get_chart(sym, interval, day=None, offline=None, today=None):
    sym = sym.upper()
    if offline:
        f = offline_file(offline, sym)
        try:
            text = read_text(f)
        except (OSError, ValueError) as e:
            raise EntryError("%s を読み込めませんでした: %s" % (f, e))
    else:
        today = today or to_eastern(utc_now()).date()
        text = yahoo_get(chart_path(sym, chart_range(day or today, today, interval), interval))
    ch = parse_chart(text, sym)
    if ch["symbol"] != yahoo_symbol(sym):
        raise EntryError("チャートファイルの銘柄は %s であり、%s ではありません" % (ch["symbol"], sym))
    gran = ch["meta"].get("dataGranularity")
    if gran and gran != interval:
        raise EntryError("%s のデータは %s 足であり %s 足ではありません。--interval %s を指定してください" % (sym, gran, interval, gran))
    return ch


def read_config(path):
    cfg = dict(DEFAULTS)
    if path and os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as fh:
                doc = json.load(fh)
        except ValueError as e:
            raise EntryError("%s は有効な JSON ではありません: %s" % (path, e))
        for k in DEFAULTS:
            if doc.get(k):
                cfg[k] = doc[k]
    for k in DEFAULTS:
        parse_hhmm(cfg[k], k)
    return cfg


def r2(x):
    return None if x is None else round(float(x), 2) + 0.0


def early_cutoff(day, t, close_dt):
    at = datetime.datetime.combine(day, t)
    if at < close_dt:
        return at
    moved = at - (datetime.datetime.combine(day, CLOSE) - close_dt)
    return moved if moved.time() > OPEN else close_dt


def evaluate(chart, now_utc, setup="orb", or_minutes=15, interval="5m", level=None,
             min_volume_x=None, cfg=None):
    cfg = cfg or dict(DEFAULTS)
    if interval not in INTERVALS:
        raise EntryError("--interval には 5m または 1m を指定してください")
    step = INTERVALS[interval]
    if or_minutes <= 0 or (or_minutes * 60) % step:
        raise EntryError("--or-minutes には %s 足の整数倍の分数を指定してください" % interval)
    if setup not in ("orb", "level"):
        raise EntryError("--setup には orb または level を指定してください")
    if setup == "level" and level is None:
        raise EntryError("--setup level には --level PRICE の指定が必要です（例: 20日高値）")
    n_or = or_minutes * 60 // step
    local = to_eastern(now_utc)
    day = local.date()
    res = {"symbol": chart["symbol"], "setup": setup, "side": "buy", "date": day.isoformat(),
           "interval": interval, "or_minutes": or_minutes, "now": local.strftime("%Y-%m-%d %H:%M:%S"), "status": "waiting",
           "phase": "", "reason": "", "opening_range": None, "level": None, "trigger": None,
           "last": None, "forming": None, "min_volume_x": min_volume_x,
           "prev_close": chart.get("prev_close"), "calendar_known": day.year in CALENDAR_YEARS, "_bars": []}
    dt = chart.get("data_time")
    res["data_time"] = to_eastern(utc_of(dt)).strftime("%Y-%m-%d %H:%M:%S") if dt else None
    ok, why = trading_day(day)
    if not ok:
        res.update(status="no-data", phase="closed", reason="本日の NYSE は休場です（%s）" % why,
                   next_open=next_open(day))
        return res
    o, c = session(day)
    open_dt = datetime.datetime.combine(day, o)
    close_dt = datetime.datetime.combine(day, c)
    early = c != CLOSE
    before = datetime.datetime.combine(day, parse_hhmm(cfg["no_entries_before"], "no_entries_before"))
    cutoff = early_cutoff(day, parse_hhmm(cfg["no_entries_after"], "no_entries_after"), close_dt)
    or_end = open_dt + datetime.timedelta(minutes=or_minutes)
    res.update(opens=hm(o), closes=hm(c), early_close=NYSE_EARLY_CLOSE.get(day.isoformat()),
               no_entries_before=hm(before), no_entries_after=hm(cutoff))

    by_slot = {}
    for b in chart["bars"]:
        if b["t"] % step:
            continue
        et = to_eastern(utc_of(b["t"]))
        if et.date() != day or not (open_dt <= et < close_dt):
            continue
        slot = int((et - open_dt).total_seconds()) // step
        by_slot[slot] = dict(b, et=et, end=et + datetime.timedelta(seconds=step), slot=slot)
    bars, pending = [], None
    now_ts = ts_of(now_utc)
    top = max(by_slot) if by_slot else -1
    for slot in sorted(by_slot):
        b = by_slot[slot]
        end_ts = b["t"] + step
        if end_ts <= now_ts:
            if dt is None or dt >= end_ts or slot < top or now_ts >= end_ts + SETTLE:
                bars.append(b)
            else:
                pending = b
                res["forming"] = {"bar_start": hm(b["et"]), "closes": ampm(b["end"]), "price": r2(b["c"])}
                res["lag_note"] = ("Yahoo の最終約定時刻は %s で、%s 足の確定前です。Yahoo のデータが追いつき次第"
                                   "（最大1分）確定として扱います" % (fmt_jst_et(to_eastern(utc_of(dt)), day, seconds=True),
                                                                   fmt_jst_et(b["et"], day)))
        elif b["et"] <= local:
            res["forming"] = {"bar_start": hm(b["et"]), "closes": ampm(b["end"]), "price": r2(b["c"])}
    res["_bars"] = bars
    res["bars_closed"] = len(bars)

    if local < open_dt:
        res.update(phase="pre-open", reason="NYSE は %s に開場します%s" % (
            fmt_jst_et(open_dt, day),
            "。%d分オープニングレンジは %s に確定します" % (or_minutes, fmt_jst_et(or_end, day)) if setup == "orb" else ""))
        return res

    or_bars = [b for b in bars if b["slot"] < n_or]
    avg_vol = (sum(b["v"] for b in or_bars) / float(len(or_bars))) if or_bars else None
    if or_bars:
        res["opening_range"] = {"high": r2(max(b["h"] for b in or_bars)), "low": r2(min(b["l"] for b in or_bars)),
                                "minutes": or_minutes, "bars": len(or_bars), "of": n_or,
                                "complete": local >= or_end, "avg_volume": int(round(avg_vol))}
    if setup == "orb":
        if local < or_end:
            res.update(phase="forming", reason="レンジ足 %d / %d 本が確定済み（レンジ確定は %s）" % (
                len(or_bars), n_or, fmt_jst_et(or_end, day)))
            return res
        if not or_bars:
            res.update(status="no-data", phase="open", reason="Yahoo からオープニングレンジの足データが返されませんでした")
            return res
        lvl = max(b["h"] for b in or_bars)
    else:
        lvl = float(level)
    res["level"] = r2(lvl)

    first_slot = n_or if setup == "orb" else 0
    trig, thin = None, []
    for b in bars:
        if b["slot"] < first_slot or b["end"] < before or b["end"] > cutoff:
            continue
        if b["c"] > lvl:
            vx = (b["v"] / avg_vol) if avg_vol else None
            if min_volume_x and (vx is None or vx < min_volume_x):
                thin.append(b)
                continue
            trig = b
            break
    last = bars[-1] if bars else None
    if last:
        res["last"] = {"bar_start": hm(last["et"]), "close": r2(last["c"]),
                       "vs_level_pct": r2(100.0 * (last["c"] / lvl - 1))}

    if trig:
        vx = (trig["v"] / avg_vol) if avg_vol else None
        res.update(status="triggered", phase="open" if local < close_dt else "after-close",
                   reason="%s 足が%sを終値で上抜けました" % (fmt_jst_et(trig["et"], day), "レンジ高値" if setup == "orb" else "基準水準"))
        res["trigger"] = {"time": ampm(trig["end"]), "close_time": hm(trig["end"]), "bar_start": hm(trig["et"]),
                          "bar_index": trig["slot"], "price": r2(trig["c"]), "close": trig["c"],
                          "volume": trig["v"], "volume_x": r2(vx), "pct_over": r2(100.0 * (trig["c"] / lvl - 1))}
        res["minutes_since"] = int((local - trig["end"]).total_seconds() // 60)
        if dt and utc_of(dt) < eastern_to_utc(trig["end"]):
            res["data_note"] = ("Yahoo の最終約定時刻は %s で、この足の確定前です。終値が数セント変動する可能性があります"
                                % fmt_jst_et(to_eastern(utc_of(dt)), day, seconds=True))
        return res
    if not bars:
        res.update(status="no-data", phase="open", reason="Yahoo から %s の足データがまだ返されていません" % day.isoformat())
        return res
    what = "レンジ高値 $%.2f の終値上抜け" % lvl if setup == "orb" else "$%.2f の終値上抜け" % lvl
    if local >= cutoff and not (pending and pending["end"] <= cutoff):
        res.update(status="expired", phase="after-close" if local >= close_dt else "after-cutoff",
                   reason="新規エントリー締切の %s%s までに%sがありませんでした" % (
                       fmt_jst_et(cutoff, day), "（本日は %s 短縮取引日）" % fmt_jst_et(close_dt, day) if early else "", what))
        return res
    res["phase"] = "open"
    if last["c"] > lvl and last in thin:
        res["reason"] = "%s 足は $%.2f で上抜け確定しましたが、出来高はレンジ平均の %.2f倍で条件 %.2f倍未満です" % (
            fmt_jst_et(last["et"], day), last["c"], last["v"] / avg_vol if avg_vol else 0, min_volume_x)
    elif last["c"] > lvl and last["end"] < before:
        res["reason"] = "%s 足は $%.2f で上抜け確定しましたが、設定により %s 以前はエントリー対象外です" % (
            fmt_jst_et(last["et"], day), last["c"], fmt_jst_et(before, day))
    else:
        gap = lvl - last["c"]
        res["reason"] = "直近終値 $%.2f（%s 足）、%s より $%.2f %s（%+.2f%%）" % (
            last["c"], fmt_jst_et(last["et"], day),
            "レンジ高値 $%.2f" % lvl if setup == "orb" else "基準水準 $%.2f" % lvl,
            abs(gap), "下" if gap >= 0 else "上",
            100.0 * (last["c"] / lvl - 1))
    return res


def public(res):
    return {k: v for k, v in res.items() if not k.startswith("_")}


def entry_doc(res, now_utc):
    t = res.get("trigger") or {}
    orr = res.get("opening_range")
    return {"created_by": "trigger", "symbol": res["symbol"], "setup": res["setup"], "side": "buy",
            "date": res["date"], "status": res["status"], "time": t.get("time"), "bar_start": t.get("bar_start"),
            "bar_index": t.get("bar_index"), "price": t.get("price"), "level": res.get("level"),
            "interval": res["interval"],
            "opening_range": {"high": orr["high"], "low": orr["low"], "minutes": orr["minutes"]} if orr else None,
            "source": "yahoo", "checked_at": iso(now_utc), "reason": res.get("reason")}


def write_json(path, doc):
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, indent=2, ensure_ascii=False)
        fh.write("\n")


LABEL = {"triggered": "TRIGGERED", "waiting": "WAITING", "expired": "EXPIRED", "no-data": "NO DATA"}
PHASE_LABEL = {"pre-open": "開場前", "forming": "レンジ形成中", "closed": "休場中"}
SHORT = {"pre-open": "not open", "forming": "forming", "closed": "closed"}


def setup_name(res):
    if res["setup"] == "orb":
        return "オープニングレンジ・ブレイクアウト（%d分レンジ）" % res["or_minutes"]
    return "$%.2f の終値上抜け" % res["level"] if res["level"] is not None else "基準水準の終値上抜け"


def describe(res):
    day = datetime.date.fromisoformat(res["date"])
    when = datetime.datetime.strptime(res["now"], "%Y-%m-%d %H:%M:%S")
    bars = "5分足" if res["interval"] == "5m" else "1分足"
    head = "%s  %s  %s（%s、Yahoo 無料データ・遅延の可能性あり）" % (
        res["symbol"], fmt_jst_et_dt(when), setup_name(res), bars)
    if res.get("data_time") and res["data_time"] <= res["now"] and res["data_time"][:10] == res["date"]:
        dt_et = datetime.datetime.strptime(res["data_time"], "%Y-%m-%d %H:%M:%S")
        head += "、データ時刻 %s" % fmt_jst_et(dt_et, day, seconds=True)
    out = [head]
    orr = res.get("opening_range")
    if orr:
        start = datetime.datetime.combine(day, parse_hhmm(res["opens"], "opens"))
        end = start + datetime.timedelta(minutes=orr["minutes"])
        out.append("オープニングレンジ %s: 高値 $%.2f、安値 $%.2f（%d / %d 本%s）。" % (
            fmt_jst_et_range(start, end, day), orr["high"], orr["low"], orr["bars"], orr["of"],
            "" if orr["complete"] else "、形成中"))
    label = PHASE_LABEL.get(res["phase"]) or LABEL.get(res["status"], res["status"].upper())
    t = res.get("trigger")
    if t:
        trig_close = datetime.datetime.combine(day, parse_hhmm(t["close_time"], "close_time"))
        trig_start = datetime.datetime.combine(day, parse_hhmm(t["bar_start"], "bar_start"))
        out.append("TRIGGERED %s @ $%.2f: %s 足（%d本目）が%s $%.2f を終値で上抜けました（%+.2f%%%s）。" % (
            fmt_jst_et(trig_close, day), t["price"], fmt_jst_et(trig_start, day), t["bar_index"],
            "レンジ高値" if res["setup"] == "orb" else "基準水準", res["level"], t["pct_over"],
            ("、レンジ平均出来高の %.2f倍" % t["volume_x"]) if res.get("min_volume_x") and t.get("volume_x") else ""))
        step = INTERVALS[res["interval"]] // 60
        if res.get("minutes_since", 0) > step and res.get("last"):
            last_start = datetime.datetime.combine(day, parse_hhmm(res["last"]["bar_start"], "bar_start"))
            out.append("これは %d 分前の発火です。直近終値は $%.2f（%s 足）です。遅れてエントリーすると"
                       "価格・ストップ幅・勝率が変わるため別トレードになります。" % (
                           res["minutes_since"], res["last"]["close"], fmt_jst_et(last_start, day)))
        if res.get("data_note"):
            out.append(res["data_note"] + "。")
        if res.get("minutes_since", 0) > step:
            out.append("発注は行われていません。")
        else:
            out.append("トレードする場合は今がエントリーのタイミングです。発注は行われていません。")
        out.append("次へ: 購入前にストップとターゲットを設定してください: /exitplan "
                   "(exitplan.py plan --from trader/entry.json)。")
    else:
        out.append("%s  %s。" % (label, res["reason"]))
        f = res.get("forming")
        if res.get("lag_note") and res["status"] == "waiting":
            out.append(res["lag_note"] + "。")
        elif f and res["status"] == "waiting" and res["phase"] in ("open", "forming"):
            f_start = datetime.datetime.combine(day, parse_hhmm(f["bar_start"], "bar_start"))
            f_end = f_start + datetime.timedelta(seconds=INTERVALS[res["interval"]])
            out.append("%s 足は現在形成中です（現時点 $%.2f、%s 確定予定）。足が確定するまで判定には含めません。" % (
                fmt_jst_et(f_start, day), f["price"], fmt_jst_et(f_end, day)))
        if res["status"] == "expired":
            out.append("本日のこのセットアップでのエントリーはありません。発注は行われていません。")
        if res.get("next_open"):
            no_dt = datetime.datetime.strptime(res["next_open"], "%Y-%m-%d %H:%M")
            out.append("次回開場: %s。" % fmt_jst_et_dt(no_dt))
    if res.get("early_close"):
        cl_dt = datetime.datetime.combine(day, parse_hhmm(res["closes"], "closes"))
        co_dt = datetime.datetime.combine(day, parse_hhmm(res["no_entries_after"], "no_entries_after"))
        out.append("本日は %s 短縮取引日（%s）です。新規エントリーは %s までです。" % (
            fmt_jst_et(cl_dt, day), res["early_close"], fmt_jst_et(co_dt, day)))
    if not res.get("calendar_known"):
        out.append("休場日リストは %s 年のみ対応しています。この日付は nyse.com でご確認ください。" % "・".join(map(str, CALENDAR_YEARS)))
    return out


def bar_line(b, res):
    day = b["et"].date()
    start = fmt_jst_et(b["et"], day)
    orr = res.get("opening_range") or {}
    lvl = res.get("level")
    t = res.get("trigger")
    n_or = orr.get("of") or 0
    if res["setup"] == "orb" and b["slot"] < n_or:
        seen = [x for x in res["_bars"] if x["slot"] <= b["slot"]]
        note = "ここまでのレンジ $%.2f 〜 $%.2f" % (min(x["l"] for x in seen), max(x["h"] for x in seen))
        if b["slot"] == n_or - 1:
            note = "オープニングレンジ確定: 高値 $%.2f、安値 $%.2f" % (orr["high"], orr["low"])
    elif t and t["bar_index"] == b["slot"]:
        trig_close = datetime.datetime.combine(day, parse_hhmm(t["close_time"], "close_time"))
        note = "TRIGGERED: $%.2f を終値で上抜け（%+.2f%%）。エントリーする場合: %s、$%.2f" % (
            lvl, t["pct_over"], fmt_jst_et(trig_close, day), t["price"])
    elif lvl is None:
        note = ""
    elif b["c"] > lvl:
        note = "$%.2f 上抜け" % lvl
        if res["setup"] == "level" or b["slot"] >= n_or:
            avg = orr.get("avg_volume")
            if res.get("min_volume_x") and avg:
                note += "、ただし出来高 %.2f倍（条件 %.2f倍未満）" % (b["v"] / float(avg), res["min_volume_x"])
            elif b["end"] < datetime.datetime.combine(day, parse_hhmm(res["no_entries_before"], "x")):
                bef_dt = datetime.datetime.combine(day, parse_hhmm(res["no_entries_before"], "x"))
                note += "、ただし %s 以前はエントリー対象外" % fmt_jst_et(bef_dt, day)
    else:
        note = "$%.2f より $%.2f 下" % (lvl, lvl - b["c"])
    return "%s 足  終値 $%.2f  %s" % (start, b["c"], note)


class SimClock(object):

    def __init__(self, start):
        self.t = start

    def now(self):
        return self.t

    def sleep(self, seconds):
        self.t += datetime.timedelta(seconds=max(1, int(round(seconds))))


def watch_loop(provider, clock, sleep, emit, opts, every=30, until=None, max_errors=5, on_trigger=None):
    step = INTERVALS[opts.get("interval", "5m")]
    printed, errors, said_preopen, first = -1, 0, False, True
    next_fetch = None
    while True:
        now = clock()
        if next_fetch is not None and now < next_fetch:
            sleep(max(1, min(every, (next_fetch - now).total_seconds())))
            continue
        local = to_eastern(now)
        day = local.date()
        s = session(day)
        if not s:
            emit("%s: 本日は休場です（%s）。監視対象はありません。" % (day.isoformat(), trading_day(day)[1]))
            return 1, None
        open_dt = datetime.datetime.combine(day, s[0])
        close_dt = datetime.datetime.combine(day, s[1])
        if local < open_dt + datetime.timedelta(seconds=step):
            if not said_preopen:
                emit("%s  %s: 最初の足が確定する %s から監視します。" % (
                    fmt_jst_et(local, day), "開場前" if local < open_dt else "開場済み・確定足なし",
                    fmt_jst_et(open_dt + datetime.timedelta(seconds=step), day)))
                said_preopen = True
            next_fetch = eastern_to_utc(open_dt) + datetime.timedelta(seconds=step + GRACE)
            continue
        try:
            chart = provider(now)
            errors = 0
        except EntryError as e:
            errors += 1
            emit("%s  足データの取得に失敗しました: %s" % (fmt_jst_et(local, day, seconds=True), e))
            if errors >= max_errors:
                emit("%d 回連続で取得に失敗したため監視を停止します。" % errors)
                return 1, None
            next_fetch = now + datetime.timedelta(seconds=every)
            continue
        res = evaluate(chart, now, **opts)
        bars = res["_bars"]
        lines = describe(res)
        fresh = first
        if first:
            emit(lines[0])
            if len(lines) > 1 and lines[1].startswith("オープニングレンジ"):
                emit(lines[1])
            if bars and not res.get("trigger"):
                emit(bar_line(bars[-1], res))
            printed = bars[-1]["slot"] if bars else -1
            first = False
        else:
            for b in bars:
                if b["slot"] > printed:
                    emit(bar_line(b, res))
                    printed = b["slot"]
        if res["status"] == "triggered":
            for line in lines[1:]:
                if line.startswith("オープニングレンジ") or (line.startswith("TRIGGERED") and not fresh):
                    continue
                emit(line)
            if on_trigger:
                on_trigger(res, now)
            return 0, res
        if res["status"] == "expired" or local >= close_dt:
            emit("EXPIRED  %s。" % (res["reason"] or "発火しないまま取引終了しました"))
            return 1, res
        if until and local >= until:
            emit("--until %s に到達したため発火なしで監視を終了しました。%s。" % (fmt_jst_et(until, day), res["reason"]))
            return 1, res
        cur_slot = int((local - open_dt).total_seconds()) // step
        expected_last = cur_slot - 1
        behind = (not bars) or bars[-1]["slot"] < expected_last
        if behind:
            wait = every
        else:
            nxt = open_dt + datetime.timedelta(seconds=(cur_slot + 1) * step + GRACE)
            wait = (nxt - local).total_seconds()
        cutoff = datetime.datetime.combine(day, parse_hhmm(res.get("no_entries_after") or "15:30", "cutoff"))
        for stop_at in (until, cutoff, close_dt):
            if stop_at and stop_at > local:
                wait = min(wait, (stop_at - local).total_seconds())
        next_fetch = now + datetime.timedelta(seconds=max(1, wait))


def _opts(a, cfg):
    if a.side in ("sell", "short"):
        raise EntryError("v2 はロング専用のため空売りエントリーは非対応です。買い（--side buy）を監視してください。")
    if a.setup == "orb" and a.level is not None:
        raise EntryError("--level は --setup level 専用です（orb の基準水準はレンジ高値になります）")
    if a.min_volume_x is not None and a.min_volume_x <= 0:
        raise EntryError("--min-volume-x には 0 より大きい値を指定してください")
    if a.level is not None and a.level <= 0:
        raise EntryError("--level には 0 より大きい価格を指定してください")
    return {"setup": a.setup, "or_minutes": a.or_minutes, "interval": a.interval, "level": a.level,
            "min_volume_x": a.min_volume_x, "cfg": cfg}


def _load(a, sym, now):
    real_today = to_eastern(utc_now()).date()
    if a.offline and now is None:
        ch = get_chart(sym, a.interval, offline=a.offline)
        return ch, (utc_of(ch["data_time"]) if ch.get("data_time") else utc_now())
    now = now or utc_now()
    return get_chart(sym, a.interval, to_eastern(now).date(), a.offline, real_today), now


def cmd_check(a):
    cfg = read_config(a.config)
    opts = _opts(a, cfg)
    sym = a.symbol.upper()
    chart, now = _load(a, sym, parse_now(a.now) if a.now else None)
    res = evaluate(chart, now, **opts)
    if a.write:
        write_json(a.write, entry_doc(res, now))
    if a.json:
        print(json.dumps(public(res), indent=2, ensure_ascii=False))
    else:
        for line in describe(res):
            print(line)
        if a.write:
            print("%s に保存しました（status: %s）。" % (a.write, res["status"]))
    return 0 if res["status"] == "triggered" else 1


def cmd_watch(a):
    cfg = read_config(a.config)
    opts = _opts(a, cfg)
    sym = a.symbol.upper()
    if a.every <= 0:
        raise EntryError("--every には 0 より大きい秒数を指定してください")
    start = parse_now(a.now) if a.now else None
    if a.offline or start is not None:
        if start is None:
            start = _load(a, sym, None)[1]
        clock = SimClock(start)
        now_fn, sleep_fn = clock.now, clock.sleep
    else:
        now_fn, sleep_fn = utc_now, _sleep
    real_today = to_eastern(utc_now()).date()

    def provider(now):
        return get_chart(sym, a.interval, to_eastern(now).date(), a.offline, real_today)

    until = None
    if a.until:
        t = parse_hhmm(a.until, "--until")
        until = datetime.datetime.combine(to_eastern(now_fn()).date(), t)

    def on_trigger(res, now):
        write_json(a.out, entry_doc(res, now))
        print("%s に保存しました。" % a.out, flush=True)

    def emit(line):
        print(line, flush=True)

    code, _ = watch_loop(provider, now_fn, sleep_fn, emit, opts, every=a.every, until=until,
                         on_trigger=on_trigger)
    return code


def cmd_watchlist(a):
    cfg = read_config(a.config)
    opts = _opts(a, cfg)
    if not os.path.exists(a.watchlist):
        raise EntryError("%s にウォッチリストがありません。先に /screener を実行してヒット銘柄を書き出してください" % a.watchlist)
    try:
        with open(a.watchlist, encoding="utf-8") as fh:
            doc = json.load(fh)
    except ValueError as e:
        raise EntryError("%s は有効な JSON ではありません: %s" % (a.watchlist, e))
    hits = [h for h in (doc.get("hits") or []) if isinstance(h, dict) and h.get("symbol")]
    if not hits:
        raise EntryError("%s にヒット銘柄がありません。スキャナーで監視対象が見つかりませんでした" % a.watchlist)
    if a.offline and not os.path.isdir(a.offline):
        raise EntryError("watchlist の --offline には <TICKER>.json を含むフォルダを指定してください")
    now = parse_now(a.now) if a.now else None
    rows = []
    for i, h in enumerate(hits):
        sym = str(h["symbol"]).upper()
        o = dict(opts)
        if a.setup == "level" and o["level"] is None:
            o["level"] = h.get("level")
        try:
            if a.setup == "level" and o["level"] is None:
                raise EntryError('基準水準が必要です。--level PRICE を指定するか、ウォッチリストに "level" を含めてください')
            if i and not a.offline:
                _sleep(PAUSE)
            chart, when = _load(a, sym, now)
            rows.append((sym, evaluate(chart, when, **o), None))
        except EntryError as e:
            rows.append((sym, None, str(e)))
    if a.json:
        print(json.dumps([{"symbol": s, "result": public(r) if r else None, "error": e} for s, r, e in rows],
                         indent=2, ensure_ascii=False))
    else:
        print("%-6s  %-9s  %-22s  %-8s  %-9s  %-9s  %s" % ("SYMBOL", "STATUS", "TIME", "PRICE", "LEVEL", "LAST", "VS LEVEL"))
        for s, r, e in rows:
            if e:
                print("%-6s  エラー: %s" % (s, e))
                continue
            t = r.get("trigger") or {}
            last = r.get("last") or {}
            status = SHORT.get(r["phase"], r["status"]) if r["status"] != "triggered" else "triggered"
            if t:
                rday = datetime.date.fromisoformat(r["date"])
                t_disp = fmt_jst_et(datetime.datetime.combine(rday, parse_hhmm(t["close_time"], "close_time")), rday)
            else:
                t_disp = "-"
            print("%-6s  %-9s  %-22s  %-8s  %-9s  %-9s  %s" % (
                s, status[:9], t_disp, ("$%.2f" % t["price"]) if t else "-",
                ("$%.2f" % r["level"]) if r.get("level") is not None else "-",
                ("$%.2f" % last["close"]) if last else "-",
                ("%+.2f%%" % last["vs_level_pct"]) if last.get("vs_level_pct") is not None else "-"))
        n = sum(1 for _, r, _ in rows if r and r["status"] == "triggered")
        print("%d / %d 銘柄が発火しました。銘柄を選び、trigger.py check <TICKER> --write と /exitplan を実行してください。" % (n, len(rows)))
        print("Yahoo 無料データ（非公式・遅延の可能性あり）。発注は行われていません。")
    return 0 if any(r and r["status"] == "triggered" for _, r, _ in rows) else 1


def main(argv=None):
    ap = argparse.ArgumentParser(description="エントリータイマー（trigger）：セットアップを足ごとに監視します。")
    sub = ap.add_subparsers(dest="cmd")

    def common(p):
        p.add_argument("--setup", choices=["orb", "level"], default="orb")
        p.add_argument("--or-minutes", type=int, default=15, help="オープニングレンジの長さ（分、デフォルト 15）")
        p.add_argument("--interval", choices=["5m", "1m"], default="5m")
        p.add_argument("--level", type=float, help="終値で上抜けるべき基準価格（--setup level 用）")
        p.add_argument("--min-volume-x", type=float, help="レンジ足平均出来高に対するトリガー足の最小出来高倍率")
        p.add_argument("--side", default="buy", choices=["buy", "long", "sell", "short"], help="v2 は買い（buy）専用")
        p.add_argument("--now", help='指定したニューヨーク時間として実行（例："2026-10-19 10:15"）')
        p.add_argument("--offline", metavar="PATH", help="保存済み Yahoo チャート JSON（.json / .json.gz）またはフォルダ")
        p.add_argument("--config", default="trader/config.json")

    p = sub.add_parser("check", help="現時点でのセットアップ状態を確認")
    p.add_argument("symbol")
    common(p)
    p.add_argument("--write", nargs="?", const="trader/entry.json", metavar="PATH",
                   help="結果をファイルに保存（デフォルト trader/entry.json）")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("watch", help="発火または期限切れまで足ごとに監視")
    p.add_argument("symbol")
    common(p)
    p.add_argument("--every", type=float, default=30, help="Yahoo データ遅延時のポーリング間隔（秒）")
    p.add_argument("--until", help="監視を終了するニューヨーク時間（HH:MM）")
    p.add_argument("--out", default="trader/entry.json", help="発火時の出力先ファイル")
    p = sub.add_parser("watchlist", help="trader/watchlist.json の全ヒット銘柄を確認")
    common(p)
    p.add_argument("--watchlist", default="trader/watchlist.json")
    p.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    if not a.cmd:
        ap.print_help()
        return 1
    try:
        return {"check": cmd_check, "watch": cmd_watch, "watchlist": cmd_watchlist}[a.cmd](a)
    except EntryError as e:
        print("trigger.py: %s" % e, file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("trigger.py: 中断しました。", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
