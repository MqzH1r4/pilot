#!/usr/bin/env python3

import argparse
import datetime
import hashlib
import json
import os
import re
import sys

DEFAULTS = {
    "budget": None, "cash_buffer_pct": 10, "max_position_pct": 75, "max_order_usd": 4000,
    "min_order_usd": 5, "max_loss_per_trade_usd": 50, "max_daily_loss_usd": 150, "max_trades_per_day": 3,
    "max_orders_per_day": 10, "min_reward_risk": 1.0, "require_stop": True,
    "no_entries_before": "09:45", "no_entries_after": "15:30", "flat_by": "15:55",
    "paper": True, "blocked": [], "allow_options": False, "allow_margin": False, "allow_short": False,
    "pdt_guard": False,
}
ORDER_FIELDS = ("symbol", "side", "qty", "notional", "type", "time_in_force", "limit_price",
                 "stop_price", "trail_price", "trail_percent", "extended_hours", "client_order_id",
                 "order_class", "take_profit_limit_price", "stop_loss_stop_price",
                 "stop_loss_limit_price", "advanced_instructions")
PRICE_FIELDS = ("qty", "notional", "limit_price", "stop_price", "take_profit_limit_price",
                "stop_loss_stop_price", "stop_loss_limit_price")
TYPES = {"market", "limit", "stop", "stop_limit", "trailing_stop"}
TIFS = {"day", "gtc", "opg", "cls", "ioc", "fok"}
OCC = re.compile(r"^[A-Z]{1,6}\d{6}[CP]\d{8}$")
TICKER = re.compile(r"^[A-Z]{1,5}([.\-][A-Z]{1,2})?$")
HHMM = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")
CENT = 0.005
FRESH_MINUTES = 15
REF_WORDS = {"plan": "計画のエントリー価格", "price": "最新価格", "limit": "指値価格",
             "stop price": "ストップ価格", "stale price": "古い価格"}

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


class RiskError(Exception):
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


def fmt_dt_jst_et(utc):
    return "%s JST（%s ET）" % (to_jst(utc).strftime("%Y-%m-%d %H:%M"), to_eastern(utc).strftime("%H:%M"))


def fmt_time_jst_et(d, t):
    utc = eastern_to_utc(datetime.datetime.combine(d, t))
    jst = to_jst(utc)
    prefix = "翌 " if jst.date() > d else ""
    return "%s%s JST（%s ET）" % (prefix, jst.strftime("%H:%M"), t.strftime("%H:%M"))


def parse_now(text):
    if not text:
        return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0, tzinfo=None)
    t = text.strip().replace("Z", "+00:00")
    try:
        dt = datetime.datetime.fromisoformat(t)
    except ValueError:
        raise RiskError('--now には "2026-10-19 10:15"（ニューヨーク時間）または ...Z（UTC）の形式で時刻を指定してください')
    if dt.tzinfo is None:
        return eastern_to_utc(dt)
    return (dt - dt.utcoffset()).replace(tzinfo=None)


def parse_utc(text):
    if not text:
        return None
    try:
        dt = datetime.datetime.fromisoformat(str(text).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is not None:
        dt = (dt - dt.utcoffset()).replace(tzinfo=None)
    return dt


def trading_day(d):
    if d.weekday() >= 5:
        return False, "週末"
    name = NYSE_HOLIDAYS.get(d.isoformat())
    if name:
        return False, "NYSE 休場日: " + name
    return True, ""


def hhmm(value, key):
    if value in (None, "", False):
        return None
    m = HHMM.match(str(value).strip())
    if not m:
        raise RiskError('%s には "09:45" のようなニューヨーク時間を指定してください（指定値: %r）' % (key, value))
    return datetime.time(int(m.group(1)), int(m.group(2)))


def _shift(t, hours):
    dt = datetime.datetime.combine(datetime.date(2000, 1, 1), t) - datetime.timedelta(hours=hours)
    return dt.time()


def window_check(now_et, c):
    before = hhmm(c.get("no_entries_before"), "no_entries_before")
    after = hhmm(c.get("no_entries_after"), "no_entries_after")
    if before is None and after is None:
        return [], []
    warns = []
    d, t = now_et.date(), now_et.time().replace(second=0, microsecond=0)
    if d.year not in CALENDAR_YEARS:
        warns.append("休場日リストは %s 年のみ対応しています。%s は nyse.com でご確認ください"
                     % ("・".join(map(str, CALENDAR_YEARS)), d.isoformat()))
    ok, why = trading_day(d)
    stamp = fmt_dt_jst_et(eastern_to_utc(now_et))
    if not ok:
        return ["window: 本日は休場です（%s、%s）" % (why, stamp)], warns
    close = EARLY if d.isoformat() in NYSE_EARLY_CLOSE else CLOSE
    if t < OPEN or now_et.time() >= close:
        return ["window: 現在は時間外です（%s、取引時間 %s〜%s）"
                % (stamp, fmt_time_jst_et(d, OPEN), fmt_time_jst_et(d, close))], warns
    if close == EARLY and after is not None:
        after = _shift(after, 3)
        warns.append("本日は短縮取引日（%s、終了 %s）です。新規エントリーは %s までです"
                     % (NYSE_EARLY_CLOSE[d.isoformat()], fmt_time_jst_et(d, EARLY), fmt_time_jst_et(d, after)))
    if before is not None and t < before:
        return ["window: %s 以前は新規エントリー不可です（現在 %s）" % (fmt_time_jst_et(d, before),
                                                               fmt_time_jst_et(d, t))], warns
    if after is not None and t > after:
        return ["window: %s 以降は新規エントリー不可です（現在 %s）" % (fmt_time_jst_et(d, after),
                                                              fmt_time_jst_et(d, t))], warns
    return [], warns


def business_days(today, n=5):
    out, d = [], today
    for _ in range(40):
        if trading_day(d)[0]:
            out.append(d.isoformat())
            if len(out) == n:
                break
        d -= datetime.timedelta(days=1)
    return out


def read_json(path, what, required=True):
    if not path or not os.path.exists(path):
        if required:
            raise RiskError("%s が %s に見つかりません" % (what, path))
        return None
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except json.JSONDecodeError as e:
        raise RiskError("%s は有効な JSON ではありません: %s" % (path, e))


def fingerprint(order):
    core = {k: order[k] for k in ORDER_FIELDS if k in order and order[k] is not None}
    blob = json.dumps(core, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def _f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def money(x):
    return "$" + "{:,.2f}".format(float(x)).replace(".00", "")


def _cent(x):
    return int(float(x) * 100 + 0.5 + 1e-9) / 100.0


def _p(x):
    return "%.2f" % float(x)


def account(cfg, portfolio, prices):
    warnings = []
    if portfolio is None:
        budget = _f(cfg.get("budget"))
        if not budget:
            raise RiskError("trader/portfolio.json がなく設定に budget もないため、注文の照合元がありません")
        return {"cash": budget, "shares": {}, "values": {}}, warnings
    cash = _f(portfolio.get("cash"))
    if cash is None:
        raise RiskError('portfolio.json に数値の "cash" が必要です')
    shares, values = {}, {}
    for p in portfolio.get("positions", []):
        t = str(p.get("ticker") or p.get("symbol") or "").upper()
        if not t:
            continue
        n = _f(p.get("shares", p.get("qty")))
        if n is None:
            n = sum(_f(l.get("shares")) or 0 for l in p.get("lots", []))
        shares[t] = shares.get(t, 0) + n
        if prices.get(t):
            values[t] = shares[t] * prices[t]
        else:
            basis = sum(_f(l.get("cost")) or 0 for l in p.get("lots", []))
            values[t] = basis
            warnings.append("%s の価格がないため、取得原価 %s で評価しました" % (t, money(basis)))
    return {"cash": cash, "shares": shares, "values": values}, warnings


def rec_day(rec):
    return str(rec.get("date") or str(rec.get("at", ""))[:10])


def rec_is_entry(rec):
    k = rec.get("kind")
    if k:
        return k == "entry"
    return str(rec.get("side", "")).lower() == "buy"


def placed_today(state, today):
    out = []
    for rec in (state or {}).get("orders", []):
        if rec.get("status") == "placed" and rec_day(rec) == today:
            out.append(rec)
    return out


def day_trades(state, today):
    days = set(business_days(datetime.date.fromisoformat(today)))
    sides = {}
    for rec in (state or {}).get("orders", []):
        if rec.get("status") not in ("placed", "filled"):
            continue
        d = rec_day(rec)
        if d not in days:
            continue
        key = (d, str(rec.get("symbol", "")).upper())
        sides.setdefault(key, set()).add(str(rec.get("side", "")).lower())
        if d == today and rec.get("status") == "placed" and rec_is_entry(rec):
            sides[key].add("pending")
    hits = sorted("%s %s" % k for k, s in sides.items()
                  if ("buy" in s and "sell" in s) or (k[0] == today and "pending" in s))
    return len(hits), hits


def check(orders, cfg, portfolio=None, prices=None, state=None, today=None, now=None, price_times=None):
    c = dict(DEFAULTS)
    c.update(cfg or {})
    prices = {str(k).upper(): float(v) for k, v in (prices or {}).items() if _f(v)}
    now_utc = now or parse_now(None)
    now_et = to_eastern(now_utc)
    today = today or now_et.date().isoformat()
    acct, top_warn = account(c, portfolio, prices)
    blocked = {str(b).upper() for b in c.get("blocked") or []}
    done_today = placed_today(state, today)
    count_today = len(done_today)
    entries_today = [r for r in done_today if rec_is_entry(r)]
    loss_today = 0.0
    for r in entries_today:
        ml = _f(r.get("max_loss"))
        if ml is None:
            top_warn.append("本日発注済みのエントリー（%s %s）に最大損失の記録がないため、"
                            "日次損失の累計に含めていません" % (r.get("side"), r.get("symbol")))
        else:
            loss_today += ml
    placed_keys = {(str(r.get("symbol", "")).upper(), r.get("side")) for r in done_today}
    win_reasons, win_warns = window_check(now_et, c)
    pdt_n, pdt_list = day_trades(state, today) if c.get("pdt_guard") else (0, [])
    seen = set()
    results = []
    batch_entries, batch_loss = 0, 0.0
    if not c.get("paper", True):
        top_warn.append('本番口座（"paper": false）: これらの注文は実際の資金を使用します')
    top_warn.extend(win_warns)

    def fresh(sym):
        if sym not in prices:
            return None
        if price_times is None:
            return prices[sym]
        t = price_times.get(sym)
        if t is None:
            return None
        age = (now_utc - t).total_seconds()
        return prices[sym] if -60 <= age <= FRESH_MINUTES * 60 else None

    for i, o in enumerate(orders, 1):
        reasons, warns, info = [], [], []
        later = []
        sym = str(o.get("symbol", "")).strip().upper()
        side = str(o.get("side", "")).strip().lower()
        typ = str(o.get("type", "market")).strip().lower()
        tif = str(o.get("time_in_force", "day")).strip().lower()
        qty, notional = o.get("qty"), o.get("notional")
        plan = o.get("plan") if isinstance(o.get("plan"), dict) else {}
        oc = str(o.get("order_class") or "").strip().lower()
        legs = o.get("take_profit_limit_price") is not None or o.get("stop_loss_stop_price") is not None
        bracket = oc == "bracket" or (not oc and legs)
        value = None

        if not sym:
            reasons.append("format: 銘柄（symbol）が指定されていません")
        if side not in ("buy", "sell"):
            reasons.append("format: side には buy または sell を指定してください（指定値: %r）" % o.get("side"))
        if (qty is None) == (notional is None):
            reasons.append("format: qty と notional はどちらか一方のみ指定してください")
        for k in PRICE_FIELDS:
            if o.get(k) is not None:
                v = _f(o.get(k))
                if v is None or v <= 0:
                    reasons.append("format: %s には正の数値を指定してください（指定値: %r）" % (k, o.get(k)))
                elif not isinstance(o.get(k), str):
                    warns.append('place_stock_order の型に合わせ、%s は文字列（"%s"）で指定してください'
                                 % (k, o.get(k)))
        if typ not in TYPES:
            reasons.append("format: 不明な注文種別です: %r" % typ)
        if tif not in TIFS:
            reasons.append("format: 不明な time_in_force です: %r" % tif)
        if notional is not None and (typ != "market" or tif != "day"):
            reasons.append("format: 金額指定（notional）注文は market かつ time_in_force day である必要があります")
        if typ in ("limit", "stop_limit") and o.get("limit_price") is None:
            reasons.append("format: %s 注文には limit_price が必要です" % typ)
        if typ in ("stop", "stop_limit") and o.get("stop_price") is None:
            reasons.append("format: %s 注文には stop_price が必要です" % typ)
        if o.get("extended_hours") and not (typ == "limit" and tif in ("day", "gtc")):
            reasons.append("format: 時間外取引（extended_hours）は limit 注文かつ time_in_force day または gtc が必要です")
        if o.get("stop_loss_limit_price") is not None and o.get("stop_loss_stop_price") is None:
            reasons.append("format: stop_loss_limit_price には stop_loss_stop_price が必要です")
        if bracket:
            if notional is not None:
                reasons.append("format: ブラケット注文は金額指定（notional）ではなく整数株（qty）で指定してください")
            elif _f(qty) is not None and abs(_f(qty) - round(_f(qty))) > 1e-9:
                reasons.append("format: ブラケット注文は整数株のみ対応しています（指定値 qty: %r）" % qty)
            if tif not in ("day", "gtc"):
                reasons.append("format: ブラケット注文の time_in_force は day または gtc である必要があります（指定値: %r）" % tif)
            if o.get("take_profit_limit_price") is None or o.get("stop_loss_stop_price") is None:
                reasons.append("format: ブラケット注文には take_profit_limit_price と "
                               "stop_loss_stop_price の両方が必要です")
        elif oc or o.get("advanced_instructions"):
            warns.append("高度な注文（%s）: 承認前に各レッグを確認してください"
                         % (oc or "advanced_instructions"))

        if sym and OCC.match(sym.replace(" ", "")):
            if not c.get("allow_options"):
                reasons.append('asset: %s はオプション契約ですが、オプション取引は無効です'
                               '（"allow_options": false）' % sym)
            else:
                warns.append("オプション注文: オプションは支払額の 100%% を失う可能性があります")
        elif sym and ("/" in sym or not TICKER.match(sym)):
            reasons.append("asset: %s は米国株・ETF のティッカー形式ではありません。"
                           "本ツールは米国株・ETF のみ対象です" % sym)

        plan_entry = _f(plan.get("entry"))
        live = fresh(sym)
        ref, ref_from = None, None
        if typ in ("limit", "stop_limit"):
            ref, ref_from = _f(o.get("limit_price")), "limit"
        elif typ == "stop":
            ref, ref_from = _f(o.get("stop_price")), "stop price"
        if ref is None:
            cands = [(p, w) for p, w in ((plan_entry, "plan"), (live, "price")) if p]
            if cands:
                ref, ref_from = max(cands, key=lambda x: x[0])
                ref = _cent(ref)
                if live and ref_from == "price" and plan_entry and live > plan_entry + CENT:
                    info.append("%s の最新価格 %s が計画エントリー %s を上回っているため、%s を基準にリスクを計算します"
                                % (sym, _p(ref), _p(plan_entry), _p(ref)))
            elif sym in prices:
                ref, ref_from = prices[sym], "stale price"
        if plan_entry and live is None and sym in prices and price_times is not None and typ == "market":
            warns.append("trader/prices.json の %s 価格は %d 分以上古いため使用しません"
                         % (sym, FRESH_MINUTES))
        q = _f(qty)
        if notional is not None and _f(notional):
            value = _f(notional)
        elif q:
            if ref:
                value = q * ref

        held = acct["shares"].get(sym, 0.0)
        held_value = acct["values"].get(sym, 0.0)
        exiting = False
        if side == "sell" and held > 1e-9:
            if q is not None:
                exiting = q <= held + 1e-9
            elif value is not None:
                exiting = value <= held_value + CENT
        elif side == "buy" and held < -1e-9 and q is not None:
            exiting = q <= -held + 1e-9
        kind = "exit" if exiting else "entry"
        if kind == "entry" and value is None and q:
            later.append("price: %s の %s株注文を評価する価格がありません。"
                         "trader/prices.json に追加してください（watch: watch.py quote %s --write）"
                         % (sym, qty, sym))

        if sym in blocked:
            later.append("blocked: %s はブロックリストに含まれています" % sym)
        if value is not None:
            if value < float(c.get("min_order_usd") or 0) - CENT:
                later.append("size: %s は最小注文金額 %s 未満です"
                             % (money(value), money(c["min_order_usd"])))
            if c.get("max_order_usd") and value > float(c["max_order_usd"]) + CENT:
                later.append("size: %s は最大注文金額 %s を超えています"
                             % (money(value), money(c["max_order_usd"])))

        cash = acct["cash"]
        total = cash + sum(acct["values"].values())
        buffer_usd = total * float(c.get("cash_buffer_pct") or 0) / 100.0
        if value is not None and side == "buy" and kind == "entry":
            after_cash = cash - value
            if after_cash < -CENT and not c.get("allow_margin"):
                later.append("cash: %s 必要ですが現金残高は %s しかなく、信用取引（借入）になります"
                             % (money(value), money(cash)))
            elif after_cash < buffer_usd - CENT:
                later.append("cash: 注文後の現金残高 %s が現金バッファ %s%%（%s）を下回ります"
                             % (money(max(after_cash, 0)), _pct(c["cash_buffer_pct"]), money(buffer_usd)))
            pos_after = held_value + value
            limit = total * float(c.get("max_position_pct") or 100) / 100.0
            if total > 0 and pos_after > limit + CENT:
                later.append("position: %s の評価額が %s（口座 %s の %.1f%%）となり、上限 %s%% を超えます"
                             % (sym, money(pos_after), money(total), 100.0 * pos_after / total,
                                _pct(c["max_position_pct"])))
        if side == "sell" and sym and kind == "entry":
            if q is not None:
                over = q > held + 1e-9
            elif value is not None:
                over = value > held_value + CENT
            else:
                over = held <= 0
            if over and not c.get("allow_short"):
                reasons.append("short: 保有株数（%s株）を超えて %s を売却しようとしていますが、空売りは無効です。"
                               "購入済みの場合は先に約定を記録してください（order.py fill）" % (_num(held), sym))

        max_loss = risk_ps = rr = stop = target = None
        if kind == "entry" and side in ("buy", "sell"):
            long = side == "buy"
            leg_stop, plan_stop = _f(o.get("stop_loss_stop_price")), _f(plan.get("stop"))
            stop = leg_stop if leg_stop else plan_stop
            target = _f(o.get("take_profit_limit_price")) or _f(plan.get("target"))
            if leg_stop and plan_stop and abs(leg_stop - plan_stop) > CENT:
                warns.append("ブラケットのストップ %s が計画のストップ %s と異なります。"
                             "ブローカー側ではブラケットの値が使われます" % (_p(leg_stop), _p(plan_stop)))
            if stop and not leg_stop:
                warns.append("ストップ %s は計画上のみでブローカーには設定されていません。"
                             "ストップアラートを設定してください（watch: watch.py add --from-plan）" % _p(stop))
            if not stop:
                if c.get("require_stop", True):
                    later.append('stop: ストップがありません。すべてのエントリーにストップが必要です（"require_stop": true）。'
                                 'exitplan / sizing でブラケットの stop_loss_stop_price を設定してください')
                else:
                    warns.append("ストップなし: 最大損失に上限がないため、日次損失の累計には含めません")
            elif ref:
                if (long and stop >= ref - CENT) or (not long and stop <= ref + CENT):
                    later.append("stop: %s のストップ %s はエントリー %s より%sに設定する必要があります"
                                 % (side, _p(stop), _p(ref), "下" if long else "上"))
                else:
                    risk_c = int(round(abs(ref - stop) * 100))
                    risk_ps = risk_c / 100.0
                    shares = q if q is not None else ((value or 0) / ref)
                    max_loss = round(shares * risk_ps, 2)
                    cap = _f(c.get("max_loss_per_trade_usd"))
                    if cap and max_loss > cap + CENT:
                        later.append("loss: %s株 x 1株リスク %s = ストップ時損失 %s（1トレード上限 %s 超過）"
                                     % (_num(shares), _p(risk_ps), money(max_loss), money(cap)))
                    min_rr = _f(c.get("min_reward_risk"))
                    if target:
                        if (long and target <= ref + CENT) or (not long and target >= ref - CENT):
                            later.append("target: ターゲット %s はエントリー %s より%sに設定する必要があります"
                                         % (_p(target), _p(ref), "上" if long else "下"))
                        else:
                            rr = round(int(round(abs(target - ref) * 100)) / float(risk_c), 2)
                            if min_rr and rr < min_rr - 1e-9:
                                later.append("reward:risk: %.2f（ターゲット %s、エントリー %s、ストップ %s）が"
                                             "下限 %s 未満です" % (rr, _p(target), _p(ref), _p(stop), _num(min_rr)))
                    elif min_rr:
                        later.append("reward:risk: リスクリワード比を計算するためのターゲットがありません（min_reward_risk %s）"
                                     % _num(min_rr))
            daily = _f(c.get("max_daily_loss_usd"))
            if daily and max_loss is not None:
                used = loss_today + batch_loss
                if used + max_loss > daily + CENT:
                    later.append("daily loss: 本日の既存リスク %s + 今回 %s = %s（日次損失上限 %s 超過）"
                                 % (money(used), money(max_loss), money(used + max_loss), money(daily)))
            cap_t = int(c.get("max_trades_per_day") or 0)
            if cap_t and len(entries_today) + batch_entries >= cap_t:
                later.append("trades: 本日発注済み %d回 + 本バッチ先行通過 %d回（1日上限 %d回）"
                             % (len(entries_today), batch_entries, cap_t))
            later.extend(win_reasons)
            if c.get("pdt_guard") and pdt_n >= 3:
                later.append('pdt: 直近5営業日でデイトレードが %d回（%s）あり、4回目でブローカーの '
                             'PDT ルールに抵触します（"pdt_guard": true）'
                             % (pdt_n, ", ".join(pdt_list)))
            if stop and ref and risk_ps:
                info.append("エントリー $%s（%s）、ストップ $%s、ターゲット %s: 1株リスク $%s"
                            % (_p(ref), REF_WORDS.get(ref_from, ref_from), _p(stop),
                               ("$" + _p(target)) if target else "なし", _p(risk_ps)))
                info.append("最大損失 %s%s、リスクリワード比 %s%s"
                            % (money(max_loss), ("（上限 %s）" % money(c["max_loss_per_trade_usd"]))
                               if _f(c.get("max_loss_per_trade_usd")) else "",
                               ("%.2f" % rr) if rr is not None else "n/a",
                               ("（下限 %s）" % _num(c["min_reward_risk"])) if _f(c.get("min_reward_risk")) else ""))
            if daily or cap_t:
                info.append("本日の事前累計: %d / %s回、日次損失 %s / %s"
                            % (len(entries_today) + batch_entries, cap_t or "無制限",
                               money(loss_today + batch_loss), money(daily) if daily else "上限なし"))

        key = (sym, side)
        if key in seen:
            later.append("duplicate: このバッチ内に %s %s の注文が重複しています" % (side, sym))
        if key in placed_keys:
            later.append("duplicate: 本日すでに %s %s の注文が発注済みです" % (side, sym))
        passed_so_far = sum(1 for r in results if r["verdict"] == "PASS")
        cap_n = int(c.get("max_orders_per_day") or 0)
        if cap_n and count_today + passed_so_far >= cap_n:
            later.append("daily limit: 本日発注済み %d件 + 本バッチ先行通過 %d件（1日上限 %d件）"
                         % (count_today, passed_so_far, cap_n))
        seen.add(key)

        if kind == "entry":
            reasons.extend(later)
        else:
            warns.extend("エグジット（ブロック対象外）: " + x for x in later)

        verdict = "BLOCK" if reasons else "PASS"
        if verdict == "PASS":
            if kind == "entry" and side in ("buy", "sell"):
                batch_entries += 1
                batch_loss += max_loss or 0.0
            if side == "buy":
                if value is not None:
                    acct["cash"] -= value
                    acct["values"][sym] = acct["values"].get(sym, 0.0) + value
                if q is not None:
                    acct["shares"][sym] = held + q
                elif ref and value is not None:
                    acct["shares"][sym] = held + value / ref
            elif side == "sell":
                if value is not None:
                    acct["cash"] += value
                    acct["values"][sym] = max(acct["values"].get(sym, 0.0) - value, 0.0)
                if q is not None:
                    acct["shares"][sym] = held - q
                elif ref and value is not None:
                    acct["shares"][sym] = held - value / ref
        results.append({
            "index": i, "symbol": sym, "side": side, "kind": kind,
            "amount": money(_f(notional) or 0) if notional is not None else ("%s株" % qty),
            "value_usd": round(value, 2) if value is not None else None,
            "entry_ref": round(ref, 2) if ref else None, "entry_ref_from": ref_from,
            "stop": stop, "target": target, "risk_per_share": risk_ps, "max_loss": max_loss,
            "reward_risk": rr, "fingerprint": fingerprint(o), "verdict": verdict,
            "reasons": reasons, "warnings": warns, "info": info,
        })

    return {
        "date": today,
        "now_new_york": now_et.strftime("%Y-%m-%d %H:%M"),
        "paper": bool(c.get("paper", True)),
        "results": results,
        "pass": sum(1 for r in results if r["verdict"] == "PASS"),
        "block": sum(1 for r in results if r["verdict"] == "BLOCK"),
        "warnings": top_warn,
        "cash_after": round(acct["cash"], 2),
        "today": {"orders_placed": count_today, "entries_placed": len(entries_today),
                  "loss_at_risk": round(loss_today, 2), "day_trades_5d": pdt_n if c.get("pdt_guard") else None},
    }


def _pct(x):
    x = float(x)
    return str(int(x)) if x == int(x) else ("%.2f" % x)


def _num(x):
    x = float(x)
    return str(int(x)) if x == int(x) else ("%.4f" % x).rstrip("0")


def report(res):
    lines = []
    for w in res["warnings"]:
        lines.append("警告: " + w)
    if res["warnings"]:
        lines.append("")
    for r in res["results"]:
        lines.append("%-5s #%d %s %s %s, %s" % (r["verdict"], r["index"], r["side"], r["symbol"], r["amount"],
                                                r["kind"]))
        for x in r.get("info", []):
            lines.append("          " + x)
        for x in r["reasons"]:
            lines.append("        - " + x)
        for x in r["warnings"]:
            lines.append("        ~ " + x)
    lines.append("")
    try:
        now_disp = fmt_dt_jst_et(eastern_to_utc(datetime.datetime.strptime(res["now_new_york"], "%Y-%m-%d %H:%M")))
    except (TypeError, ValueError):
        now_disp = str(res.get("now_new_york") or "")
    lines.append("PASS %d件 / BLOCK %d件（%s）。通過後の現金残高: %s（%s）。"
                 % (res["pass"], res["block"], now_disp, money(res["cash_after"]),
                    "ペーパー記録" if res["paper"] else "本番取引"))
    if res["block"]:
        lines.append("BLOCK された注文は承認できません。注文内容またはルールを見直して再チェックしてください。")
    else:
        lines.append("すべての注文が通過しました。次に order で手動発注用チケットを確認・承認してください。")
    lines.append("本ツールは教育・補助目的であり、投資助言ではありません。")
    return "\n".join(lines)


def load_prices(pdoc):
    if not isinstance(pdoc, dict):
        return {}, {}
    prices = pdoc.get("prices", pdoc)
    if not isinstance(prices, dict):
        return {}, {}
    out, times = {}, {}
    as_of = parse_utc(pdoc.get("as_of"))
    detail = pdoc.get("detail") or {}
    for s, p in prices.items():
        if _f(p) is None:
            continue
        s = str(s).upper()
        out[s] = float(p)
        d = detail.get(s) or {}
        times[s] = parse_utc(d.get("time")) or parse_utc(d.get("fetched")) or as_of
    return out, times


def main(argv=None):
    ap = argparse.ArgumentParser(description="注文案をリスク上限と照合してチェックします（guard）。")
    ap.add_argument("--orders", default="trader/orders.json")
    ap.add_argument("--config", default="trader/config.json")
    ap.add_argument("--portfolio", default="trader/portfolio.json",
                    help="口座状態ファイル（未作成時は budget を原資とする新規口座とみなす）")
    ap.add_argument("--prices", default="trader/prices.json")
    ap.add_argument("--state", default="trader/state/broker.json", help="order が記録した本日の発注履歴")
    ap.add_argument("--now", help='指定したニューヨーク時間として実行（例："2026-10-19 10:15"）')
    ap.add_argument("--today", help="判定対象日 YYYY-MM-DD（デフォルト：ニューヨーク時間の当日）")
    ap.add_argument("--out", default="trader/state/risk.json", help="判定結果の保存先ファイル")
    ap.add_argument("--no-write", action="store_true", help="判定結果をファイルに記録しない")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    try:
        now = parse_now(a.now)
        if a.today and not re.match(r"^\d{4}-\d{2}-\d{2}$", a.today):
            raise RiskError("--today には 2026-10-19 のような日付を指定してください")
        doc = read_json(a.orders, "注文ファイル（先に sizing を実行してください）")
        orders = doc.get("orders", doc) if isinstance(doc, dict) else doc
        if not isinstance(orders, list) or not orders:
            raise RiskError("%s に注文がありません" % a.orders)
        cfg = read_json(a.config, "設定ファイル", required=False) or {}
        portfolio = read_json(a.portfolio, "ポートフォリオ", required=False)
        pdoc = read_json(a.prices, "価格ファイル", required=False) or {}
        prices, times = load_prices(pdoc)
        state = read_json(a.state, "ブローカー履歴", required=False)
        res = check(orders, cfg, portfolio, prices, state, a.today, now, times)
        if pdoc.get("as_of"):
            res["prices_as_of"] = pdoc["as_of"]
        if not a.no_write:
            d = os.path.dirname(a.out)
            if d:
                os.makedirs(d, exist_ok=True)
            rec = dict(res)
            rec["checked_at"] = datetime.datetime.now(datetime.timezone.utc).replace(
                microsecond=0, tzinfo=None).strftime("%Y-%m-%dT%H:%M:%SZ")
            rec["orders_file"] = a.orders
            tmp = a.out + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(rec, fh, indent=2, ensure_ascii=False)
                fh.write("\n")
            os.replace(tmp, a.out)
    except RiskError as e:
        print("guard.py: %s" % e, file=sys.stderr)
        return 1
    print(json.dumps(res, indent=2, ensure_ascii=False) if a.json else report(res))
    return 1 if res["block"] else 0


if __name__ == "__main__":
    sys.exit(main())
