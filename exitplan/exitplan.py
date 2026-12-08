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
from decimal import Decimal, InvalidOperation, ROUND_FLOOR, ROUND_HALF_UP

UA = "Mozilla/5.0 (compatible; Pilot/2.0)"
BACKOFF = 5.0
HOSTS = ("query2", "query1")
INTERVALS = {"1m": 60, "5m": 300}
DEFAULTS = {"flat_by": "15:55", "min_reward_risk": 1.0}
ATR_BARS = 14
MIN_RISK_PCT = Decimal("0.05")
CENT = Decimal("0.01")
EPOCH = datetime.datetime(1970, 1, 1)
NOTE = "ストップは計画であり保証ではありません。ギャップや急変動相場では指定価格を超えて約定することがあります。"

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
OPEN = datetime.time(9, 30)
CLOSE = datetime.time(16, 0)
EARLY = datetime.time(13, 0)


class PlanError(Exception):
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


def utc_now():
    return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0, tzinfo=None)


def utc_of(ts):
    return EPOCH + datetime.timedelta(seconds=int(ts))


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
        raise PlanError('--now には "2026-10-19 10:15" のようなニューヨーク時間（または UTC の ...Z）を指定してください')
    if dt.tzinfo is None:
        return eastern_to_utc(dt)
    return (dt - dt.utcoffset()).replace(tzinfo=None)


def parse_hhmm(text, what):
    m = re.match(r"^\s*(\d{1,2}):(\d{2})\s*$", str(text))
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        raise PlanError("%s には 15:55 のようなニューヨーク時間を指定してください（指定値: %r）" % (what, text))
    return datetime.time(int(m.group(1)), int(m.group(2)))


def parse_clock(text, what):
    m = re.match(r"^\s*(\d{1,2}):(\d{2})\s*([AaPp][Mm])?\s*$", str(text))
    if not m:
        raise PlanError("%s には 10:15 AM のような時刻を指定してください（指定値: %r）" % (what, text))
    h, mi = int(m.group(1)), int(m.group(2))
    if m.group(3):
        if not 1 <= h <= 12:
            raise PlanError("%s には 10:15 AM のような時刻を指定してください（指定値: %r）" % (what, text))
        h = h % 12 + (12 if m.group(3).upper() == "PM" else 0)
    if h > 23 or mi > 59:
        raise PlanError("%s には 10:15 AM のような時刻を指定してください（指定値: %r）" % (what, text))
    return datetime.time(h, mi)


def hm(t):
    return "%02d:%02d" % (t.hour, t.minute)


def ampm(t):
    h = t.hour % 12 or 12
    return "%d:%02d %s" % (h, t.minute, "AM" if t.hour < 12 else "PM")


def session(d):
    if d.weekday() >= 5 or d.isoformat() in NYSE_HOLIDAYS:
        return None
    return OPEN, (EARLY if d.isoformat() in NYSE_EARLY_CLOSE else CLOSE)


def D(x, what="数値"):
    try:
        if isinstance(x, float):
            return Decimal(repr(x))
        return Decimal(str(x).strip().lstrip("$").replace(",", ""))
    except (InvalidOperation, ValueError):
        raise PlanError("%s は数値ではありません: %r" % (what, x))


def cents(x):
    return D(x).quantize(CENT, rounding=ROUND_HALF_UP)


def floor_cents(x):
    return D(x).quantize(CENT, rounding=ROUND_FLOOR)


def money(x):
    return "$%s" % format(D(x).quantize(CENT), ",f")


def num(x):
    s = format(D(x).normalize(), "f")
    return s


def ratio(x):
    s = "%.2f" % float(x)
    return s[:-1] if s.endswith("0") else s


WORDS = {1: "one", 2: "two", 3: "three", 4: "four", 5: "five"}


def parse_stop(text):
    t = str(text).strip().lower()
    if t in ("or-mid", "or_mid", "mid", "or-midpoint"):
        return "or_mid", None
    if t in ("or-low", "or_low", "low"):
        return "or_low", None
    m = re.match(r"^(price|pct|atr):\s*\$?([0-9][0-9,]*\.?[0-9]*)$", t)
    if not m:
        raise PlanError("--stop には or-mid, or-low, price:X, pct:X, atr:K のいずれかを指定してください（指定値: %r）" % text)
    kind, val = m.group(1), D(m.group(2), "--stop")
    if val <= 0:
        raise PlanError("--stop %s には 0 より大きい数値を指定してください" % kind)
    if kind == "pct" and val >= 100:
        raise PlanError("--stop pct:X の X は 100 未満を指定してください")
    return kind, val


def parse_target(text):
    t = str(text).strip()
    m = re.match(r"^([0-9]*\.?[0-9]+)\s*[Rr]$", t)
    if m:
        r = D(m.group(1), "--target")
        if r <= 0:
            raise PlanError("--target には 1R や 2R のように 0 より大きい R 倍数を指定してください")
        return "r", r
    m = re.match(r"^price:\s*\$?([0-9][0-9,]*\.?[0-9]*)$", t.lower())
    if m:
        return "price", D(m.group(1), "--target")
    raise PlanError("--target には 2R, 1R, 1.5R ... または price:X を指定してください（指定値: %r）" % text)


def r_label(r):
    return "%sR（リスクの%s倍）" % (num(r), num(r))


def compute(entry, stop_rule, stop_param, target_rule, target_param, or_high=None, or_low=None,
            atr=None, atr_bars=None):
    e = cents(entry)
    if e <= 0:
        raise PlanError("エントリー価格は $0 より大きい必要があります")
    detail = ""
    if stop_rule in ("or_mid", "or_low"):
        if or_high is None or or_low is None:
            raise PlanError("%s ストップにはオープニングレンジ（--or-high と --or-low）が必要です" % stop_rule.replace("_", "-"))
        oh, ol = cents(or_high), cents(or_low)
        if oh <= ol:
            raise PlanError("オープニングレンジ高値 %s は安値 %s より高い必要があります" % (money(oh), money(ol)))
        if stop_rule == "or_mid":
            raw = (oh + ol) / 2
            label = "オープニングレンジ中央値"
            detail = "(%s + %s) / 2 = $%s" % (money(oh), money(ol), num(raw))
        else:
            raw, label = ol, "オープニングレンジ安値"
    elif stop_rule == "price":
        raw, label = stop_param, "指定価格"
    elif stop_rule == "pct":
        raw = e * (1 - stop_param / 100)
        label = "エントリーの %s%% 下" % num(stop_param)
        detail = "%s x (1 - %s%%) = $%s" % (money(e), num(stop_param), num(raw))
    elif stop_rule == "atr":
        if atr is None:
            raise PlanError("ATR ストップには当日セッションの足データが必要です")
        a = D(round(atr, 6))
        raw = e - stop_param * a
        label = "エントリーの %s x ATR(%d) 下" % (num(stop_param), atr_bars)
        detail = "エントリーまでの %d 本の ATR $%s%s" % (
            atr_bars, num(a.quantize(Decimal("0.0001"))), "（14本未満）" if atr_bars < ATR_BARS else "")
    else:
        raise PlanError("不明なストップ方式です: %r" % stop_rule)
    stop = floor_cents(raw)
    if stop != D(raw):
        detail = (detail + "、切り下げ" if detail else "$%s 切り下げ" % num(raw))
    if stop >= e:
        raise PlanError("ストップ %s（%s）がエントリー価格 %s 以上です。ロングのストップはエントリーより下に設定してください"
                        % (money(stop), label, money(e)))
    if stop <= 0:
        raise PlanError("ストップが %s になります。$0 より高いストップを設定してください" % money(stop))
    risk = e - stop
    floor_risk = e * MIN_RISK_PCT / 100
    if risk < floor_risk:
        raise PlanError("ストップ幅 %s がエントリー価格 %s の 0.05%%（%s）未満です。スプレッドに対して狭すぎるため、"
                        "通常の値動きで損切りにかかります。幅を広げてください。"
                        % (money(risk), money(e), money(floor_risk.quantize(CENT, rounding=ROUND_HALF_UP))))
    if target_rule == "r":
        target = cents(e + target_param * risk)
        t_label = r_label(target_param)
    else:
        target = cents(target_param)
        t_label = None
    if target <= e:
        raise PlanError("ターゲット %s がエントリー価格 %s 以下です。ロングのターゲットはエントリーより上に設定してください"
                        % (money(target), money(e)))
    rr = ((target - e) / risk).quantize(CENT, rounding=ROUND_HALF_UP)
    if t_label is None:
        t_label = "指定価格（%sR）" % ratio(rr)
    return {"entry": e, "stop": stop, "stop_label": label, "stop_detail": detail, "target": target,
            "target_r": target_param if target_rule == "r" else rr, "target_label": t_label,
            "risk": risk, "reward_risk": rr}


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
                    raise PlanError("%s に Yahoo チャートデータがありません（HTTP 404）" % url.split("?")[0])
                last = "HTTP %d" % code
                if code == 429 and attempt == 0:
                    _sleep(BACKOFF)
                    continue
                if code == 429 or code >= 500:
                    break
                raise PlanError("Yahoo が HTTP %d を返しました（%s）" % (code, url.split("?")[0]))
            except urllib.error.URLError as e:
                last = "接続失敗: %s" % (e.reason,)
                break
            except OSError as e:
                last = "ネットワークエラー: %s" % (e,)
                break
    raise PlanError("Yahoo から応答がありません（query2 / query1: %s）。しばらく待ってから再試行してください" % last)


def read_text(path):
    if path.endswith(".gz"):
        with gzip.open(path, "rt", encoding="utf-8") as fh:
            return fh.read()
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def load_chart(sym, interval, day, offline=None):
    ysym = sym.upper().replace(".", "-")
    if offline:
        path = offline
        if os.path.isdir(offline):
            path = os.path.join(offline, ysym + ".json")
            if not os.path.exists(path):
                path += ".gz"
        if not os.path.exists(path):
            raise PlanError("オフラインファイルが見つかりません: %s" % path)
        try:
            text = read_text(path)
        except (OSError, ValueError) as e:
            raise PlanError("%s を読み込めませんでした: %s" % (path, e))
    else:
        back = (to_eastern(utc_now()).date() - day).days
        rng = "1d" if back <= 0 else "5d" if back <= 6 else "1mo" if back <= 28 else "60d"
        if interval == "1m" and back > 6:
            raise PlanError("Yahoo の1分足データは約1週間分のみ保持されています")
        text = yahoo_get("/v8/finance/chart/%s?range=%s&interval=%s" % (ysym, rng, interval))
    try:
        data = json.loads(text)
        res = data["chart"]["result"]
    except (ValueError, KeyError, TypeError):
        raise PlanError("%s について Yahoo から想定外の応答が返されました" % sym)
    if not res:
        err = (data.get("chart") or {}).get("error") or {}
        raise PlanError("%s のデータが Yahoo にありません: %s" % (sym, err.get("description") or "不明なティッカー"))
    r = res[0] or {}
    meta = r.get("meta") or {}
    if str(meta.get("symbol") or ysym).upper() != ysym:
        raise PlanError("チャートファイルの銘柄は %s であり、%s ではありません" % (meta.get("symbol"), sym))
    q = ((r.get("indicators") or {}).get("quote") or [{}])[0] or {}

    def at(key, i):
        arr = q.get(key) or []
        return arr[i] if i < len(arr) else None

    bars = []
    for i, t in enumerate(r.get("timestamp") or []):
        c = at("close", i)
        if t is None or c is None:
            continue
        h, lo = at("high", i), at("low", i)
        bars.append({"t": int(t), "h": float(c if h is None else h), "l": float(c if lo is None else lo),
                     "c": float(c)})
    return {"bars": bars, "data_time": meta.get("regularMarketTime")}


def session_bars(chart, day, interval, upto_slot=None, now_utc=None):
    step = INTERVALS[interval]
    s = session(day)
    if not s:
        return []
    open_dt = datetime.datetime.combine(day, s[0])
    close_dt = datetime.datetime.combine(day, s[1])
    if now_utc is None and chart.get("data_time"):
        now_utc = utc_of(chart["data_time"])
    local = to_eastern(now_utc) if now_utc else None
    out = {}
    for b in chart["bars"]:
        if b["t"] % step:
            continue
        et = to_eastern(utc_of(b["t"]))
        if et.date() != day or not (open_dt <= et < close_dt):
            continue
        if local and et + datetime.timedelta(seconds=step) > local:
            continue
        slot = int((et - open_dt).total_seconds()) // step
        if upto_slot is not None and slot > upto_slot:
            continue
        out[slot] = b
    return [out[k] for k in sorted(out)]


def atr_of(bars, n=ATR_BARS):
    trs, prev = [], None
    for b in bars:
        tr = b["h"] - b["l"]
        if prev is not None:
            tr = max(tr, abs(b["h"] - prev), abs(b["l"] - prev))
        trs.append(tr)
        prev = b["c"]
    use = trs[-n:]
    return sum(use) / len(use), len(use)


def read_json(path, what):
    if not path or not os.path.exists(path):
        raise PlanError("%s が %s に見つかりません" % (what, path))
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except ValueError as e:
        raise PlanError("%s は有効な JSON ではありません: %s" % (path, e))


def read_config(path):
    cfg = dict(DEFAULTS)
    if path and os.path.exists(path):
        doc = read_json(path, "設定ファイル")
        for k in DEFAULTS:
            if doc.get(k) is not None:
                cfg[k] = doc[k]
    return cfg


def resolve_flat_by(day, explicit, cfg, entry_time):
    t = parse_hhmm(explicit or cfg.get("flat_by") or DEFAULTS["flat_by"], "--flat-by" if explicit else "flat_by")
    note = ""
    s = session(day) if day else None
    if s:
        close_dt = datetime.datetime.combine(day, s[1])
        at = datetime.datetime.combine(day, t)
        if at >= close_dt:
            if explicit:
                raise PlanError("--flat-by %s は %s の引け時刻 %s 以降です" % (
                    fmt_jst_et(at, day), day, fmt_jst_et(close_dt, day)))
            moved = at - (datetime.datetime.combine(day, CLOSE) - close_dt)
            if moved.time() <= OPEN:
                raise PlanError("設定の flat_by %s は引け時刻以降です" % fmt_jst_et(at, day))
            t = moved.time()
            note = "%s 短縮取引日（%s）のため前倒し" % (
                fmt_jst_et(close_dt, day), NYSE_EARLY_CLOSE.get(day.isoformat(), ""))
    if entry_time and entry_time >= t:
        et_s = fmt_jst_et(datetime.datetime.combine(day, entry_time), day) if day else ampm(entry_time)
        fb_s = fmt_jst_et(datetime.datetime.combine(day, t), day) if day else hm(t)
        raise PlanError("エントリー時刻 %s が引け前決済時刻 %s 以降のため、保有時間がありません"
                        % (et_s, fb_s))
    return hm(t), note


def gather(a):
    if a.symbol and a.from_path:
        raise PlanError("--from と --symbol は同時に指定できません")
    if a.side in ("sell", "short"):
        raise PlanError("v2 はロング専用のため空売りエントリーのストップは非対応です。買い（buy）で計画してください。")
    if a.symbol:
        if a.entry is None:
            raise PlanError("--symbol には --entry PRICE の指定が必要です")
        if (a.or_high is None) != (a.or_low is None):
            raise PlanError("--or-high と --or-low は両方指定するか、両方省略してください")
        info = {"symbol": a.symbol.upper(), "entry": a.entry, "setup": a.setup or ("orb" if a.or_high is not None else "level"),
                "date": a.date, "entry_time": a.time, "entry_bar": a.entry_bar, "interval": a.interval or "5m",
                "or_high": a.or_high, "or_low": a.or_low, "or_minutes": a.or_minutes, "source": "flags"}
    else:
        path = a.from_path or "trader/entry.json"
        doc = read_json(path, "エントリー情報（先に /trigger を実行するか、--symbol と --entry を指定してください）")
        if str(doc.get("side") or "buy").lower() not in ("buy", "long"):
            raise PlanError("%s の売買区分は %s ですが、v2 はロング専用です" % (path, doc.get("side")))
        if doc.get("status") != "triggered" and a.entry is None:
            raise PlanError("%s では %s の状態が %s であり、triggered ではありません。発火後に計画するか、事前計画として --entry PRICE を指定してください"
                            % (path, doc.get("symbol"), doc.get("status") or "不明"))
        orr = doc.get("opening_range") or {}
        info = {"symbol": str(doc.get("symbol") or "").upper(), "entry": a.entry if a.entry is not None else doc.get("price"),
                "setup": a.setup or doc.get("setup") or "orb", "date": a.date or doc.get("date"),
                "entry_time": a.time or (doc.get("time") if a.entry is None else None),
                "entry_bar": a.entry_bar if a.entry_bar is not None else (doc.get("bar_index") if a.entry is None else None),
                "interval": a.interval or doc.get("interval") or "5m",
                "or_high": a.or_high if a.or_high is not None else orr.get("high"),
                "or_low": a.or_low if a.or_low is not None else orr.get("low"),
                "or_minutes": orr.get("minutes") or a.or_minutes, "source": path}
        if not info["symbol"] or info["entry"] is None:
            raise PlanError("%s に銘柄または価格がありません" % path)
    if info["interval"] not in INTERVALS:
        raise PlanError("interval には 5m または 1m を指定してください")
    return info


def build_plan(a, now_utc):
    info = gather(a)
    cfg = read_config(a.config)
    stop_text = a.stop
    if not stop_text:
        if info["setup"] != "orb":
            raise PlanError("%s セットアップにはデフォルトのオープニングレンジ・ストップがありません。--stop price:X, pct:X, atr:K のいずれかを指定してください"
                            % info["setup"])
        stop_text = "or-mid"
    stop_rule, stop_param = parse_stop(stop_text)
    target_rule, target_param = parse_target(a.target or "2R")
    day = None
    if info["date"]:
        try:
            day = datetime.date.fromisoformat(str(info["date"]))
        except ValueError:
            raise PlanError("日付は YYYY-MM-DD 形式で指定してください（指定値: %r）" % info["date"])
    else:
        day = to_eastern(now_utc).date()
    entry_time = parse_clock(info["entry_time"], "エントリー時刻") if info["entry_time"] else None
    atr = atr_n = None
    if stop_rule == "atr":
        chart = load_chart(info["symbol"], info["interval"], day, a.offline)
        bars = session_bars(chart, day, info["interval"], info["entry_bar"], parse_now(a.now) if a.now else None)
        if len(bars) < 3:
            raise PlanError("ATR ストップには %s の %s におけるエントリーまでの確定 %s 足が3本以上必要です（取得: %d本）"
                            % (info["symbol"], day, info["interval"], len(bars)))
        atr, atr_n = atr_of(bars)
    c = compute(info["entry"], stop_rule, stop_param, target_rule, target_param, info["or_high"], info["or_low"],
                atr, atr_n)
    flat_by, flat_note = resolve_flat_by(day, a.flat_by, cfg, entry_time)
    orr = None
    if info["or_high"] is not None and info["or_low"] is not None:
        orr = {"high": float(cents(info["or_high"])), "low": float(cents(info["or_low"])),
               "minutes": int(info["or_minutes"] or 15)}
    plan = {"created_by": "exitplan", "symbol": info["symbol"], "side": "buy", "date": day.isoformat(),
            "setup": info["setup"], "entry": float(c["entry"]),
            "entry_time": ampm(entry_time) if entry_time else None,
            "entry_bar": info["entry_bar"], "interval": info["interval"], "opening_range": orr,
            "stop": float(c["stop"]), "stop_rule": stop_rule, "stop_label": c["stop_label"],
            "target": float(c["target"]), "target_r": float(c["target_r"]), "target_label": c["target_label"],
            "risk_per_share": float(c["risk"]), "reward_risk": float(c["reward_risk"]), "flat_by": flat_by,
            "stop_detail": c["stop_detail"], "created_at": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"), "note": NOTE}
    if atr is not None:
        plan["atr"] = round(atr, 4)
        plan["atr_bars"] = atr_n
    warnings = []
    if flat_note:
        fb_dt = datetime.datetime.combine(day, parse_hhmm(flat_by, "flat_by"))
        warnings.append("引け前決済 %s: %s。" % (fmt_jst_et(fb_dt, day), flat_note))
    mrr = cfg.get("min_reward_risk")
    try:
        if mrr is not None and c["reward_risk"] < D(mrr):
            warnings.append("リスクリワード比 %s が設定の min_reward_risk %s を下回っています（guard でチェックされます）。"
                            % (ratio(c["reward_risk"]), num(D(mrr))))
    except PlanError:
        pass
    today = to_eastern(now_utc).date()
    if day != today:
        warnings.append("この計画は %s 向けであり、本日（%s）向けではありません。" % (day.isoformat(), today.isoformat()))
    return plan, warnings


def describe(plan):
    day = datetime.date.fromisoformat(plan["date"])
    setup = {"orb": "オープニングレンジ・ブレイクアウト", "level": "水準上抜け確定"}.get(plan["setup"], plan["setup"])
    e = D(plan["entry"])
    risk = D(plan["risk_per_share"])
    pct = (risk / e * 100).quantize(CENT, rounding=ROUND_HALF_UP)
    when = ""
    if plan.get("entry_time"):
        et_dt = datetime.datetime.combine(day, parse_clock(plan["entry_time"], "entry_time"))
        when = "（%s" % fmt_jst_et(et_dt, day)
        if plan.get("entry_bar") is not None:
            when += " / %d本目" % plan["entry_bar"]
        when += "）"
    out = ["エグジット計画: %s ロング、%s、%s（%s足）" % (
        plan["symbol"], day.strftime("%Y-%m-%d"), setup, "5分" if plan["interval"] == "5m" else "1分")]
    out.append("  エントリー    %s%s" % (money(plan["entry"]), when))
    out.append("  ストップ      %s  %s%s" % (money(plan["stop"]), plan["stop_label"],
                                             ("（" + plan["stop_detail"] + "）") if plan.get("stop_detail") else ""))
    out.append("  ターゲット    %s  %s" % (money(plan["target"]), plan["target_label"]))
    out.append("  1株リスク     %s（エントリー比 %s%%）" % (money(plan["risk_per_share"]), pct))
    out.append("  リスクリワード %s" % ratio(plan["reward_risk"]))
    fb_dt = datetime.datetime.combine(day, parse_hhmm(plan["flat_by"], "flat_by"))
    out.append("  引け前決済    %s（勝敗にかかわらず当日決済・持ち越しなし）" % fmt_jst_et(fb_dt, day))
    out.append("エントリー前に設定します。ストップに到達したら撤退し、決して損切り幅を広げないでください。")
    out.append(NOTE)
    return out


def cmd_plan(a):
    now = parse_now(a.now)
    plan, warnings = build_plan(a, now)
    if a.write:
        d = os.path.dirname(a.write)
        if d:
            os.makedirs(d, exist_ok=True)
        with open(a.write, "w", encoding="utf-8") as fh:
            json.dump(plan, fh, indent=2, ensure_ascii=False)
            fh.write("\n")
    if a.json:
        print(json.dumps(dict(plan, warnings=warnings), indent=2, ensure_ascii=False))
        return 0
    for line in describe(plan):
        print(line)
    for w in warnings:
        print("注意: " + w)
    if a.write:
        print("%s に保存しました。" % a.write)
    print("次へ: /replay でシミュレーションし、その後 /sizing で最大損失に合わせて株数を計算します。発注は行われていません。")
    return 0


def cmd_show(a):
    if not os.path.exists(a.plan):
        print("%s に計画がまだありません。exitplan.py plan --write で作成してください。" % a.plan)
        return 1
    plan = read_json(a.plan, "エグジット計画")
    for k in ("symbol", "date", "entry", "stop", "target", "risk_per_share", "reward_risk", "flat_by"):
        if plan.get(k) is None:
            raise PlanError("%s に %r がありません。exitplan.py plan --write で計画を作り直してください" % (a.plan, k))
    if a.json:
        print(json.dumps(plan, indent=2, ensure_ascii=False))
        return 0
    for line in describe(dict({"setup": "orb", "interval": "5m", "stop_label": "", "target_label": ""}, **plan)):
        print(line)
    today = to_eastern(parse_now(a.now)).date().isoformat()
    if plan["date"] != today:
        print("注意: この計画は %s 向けであり、本日（%s）向けではありません。" % (plan["date"], today))
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="エグジットプランナー（exitplan）：エントリー前にストップとターゲットを設定します。")
    sub = ap.add_subparsers(dest="cmd")
    p = sub.add_parser("plan", help="ストップとターゲットを設定")
    p.add_argument("--from", dest="from_path", metavar="PATH", help="計画の元となる entry.json（デフォルト trader/entry.json）")
    p.add_argument("--symbol")
    p.add_argument("--entry", type=float, help="エントリー価格（--from 併用時は事前計画用の価格）")
    p.add_argument("--or-high", type=float)
    p.add_argument("--or-low", type=float)
    p.add_argument("--or-minutes", type=int, default=15)
    p.add_argument("--setup", choices=["orb", "level"])
    p.add_argument("--date", help="セッション日付 YYYY-MM-DD（デフォルト：エントリーの日付または当日）")
    p.add_argument("--time", help="エントリー時刻（例：10:15 AM）")
    p.add_argument("--entry-bar", type=int)
    p.add_argument("--interval", choices=["5m", "1m"])
    p.add_argument("--side", default="buy", choices=["buy", "long", "sell", "short"], help="v2 は買い（buy）専用")
    p.add_argument("--stop", help="ストップ方式：or-mid（ORB デフォルト）、or-low、price:X、pct:X、atr:K")
    p.add_argument("--target", help="ターゲット方式：2R（デフォルト）、1R、1.5R、price:X")
    p.add_argument("--flat-by", help="引け前決済時刻 HH:MM ニューヨーク時間（デフォルト：設定の flat_by または 15:55）")
    p.add_argument("--config", default="trader/config.json")
    p.add_argument("--offline", metavar="PATH", help="ATR ストップ用の保存済み Yahoo チャート JSON")
    p.add_argument("--now", help='指定したニューヨーク時間として実行（例："2026-10-19 10:15"）')
    p.add_argument("--write", nargs="?", const="trader/plan.json", metavar="PATH",
                   help="計画をファイルに保存（デフォルト trader/plan.json）")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("show", help="現在のエグジット計画を表示")
    p.add_argument("--plan", default="trader/plan.json")
    p.add_argument("--now")
    p.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    if not a.cmd:
        ap.print_help()
        return 1
    try:
        return {"plan": cmd_plan, "show": cmd_show}[a.cmd](a)
    except PlanError as e:
        print("exitplan.py: %s" % e, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
