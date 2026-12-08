#!/usr/bin/env python3

import argparse
import datetime
import json
import math
import os
import re
import sys

DEFAULTS = {
    "budget": None,
    "cash_buffer_pct": 10,
    "max_position_pct": 75,
    "max_order_usd": 4000,
    "min_order_usd": 5,
    "max_loss_per_trade_usd": 50,
    "max_daily_loss_usd": 150,
    "max_trades_per_day": 3,
    "max_orders_per_day": 10,
    "min_reward_risk": 1.0,
    "require_stop": True,
    "no_entries_before": "09:45",
    "no_entries_after": "15:30",
    "flat_by": "15:55",
    "fractional": False,
    "broker": "manual",
    "paper": True,
    "blocked": [],
    "allow_options": False,
    "allow_margin": False,
    "allow_short": False,
    "pdt_guard": False,
}
EPS = 1e-9
FRESH_MINUTES = 15
SETUP_WORDS = {"orb": "オープニングレンジ・ブレイクアウト", "flag": "フラッグ", "bounce": "売られすぎ反発"}


class SizeError(Exception):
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


def fmt_et_time_str(text, date_str=None):
    if not text:
        return ""
    s = str(text).strip()
    if "JST" in s:
        return s
    m24 = re.match(r"^([01]?\d|2[0-3]):([0-5]\d)$", s)
    m12 = re.match(r"^(\d{1,2}):([0-5]\d)\s*(AM|PM)$", s, re.IGNORECASE)
    if m24:
        h, m = int(m24.group(1)), int(m24.group(2))
    elif m12:
        h, m, ap = int(m12.group(1)), int(m12.group(2)), m12.group(3).upper()
        if ap == "AM":
            h = 0 if h == 12 else h
        else:
            h = 12 if h == 12 else h + 12
        if not 0 <= h <= 23:
            return s
    else:
        return s
    if date_str:
        try:
            d = datetime.date.fromisoformat(str(date_str))
        except ValueError:
            d = to_eastern(datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)).date()
    else:
        d = to_eastern(datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)).date()
    return fmt_time_jst_et(d, datetime.time(h, m))


def parse_now(text):
    if not text:
        return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0, tzinfo=None)
    t = text.strip().replace("Z", "+00:00")
    try:
        dt = datetime.datetime.fromisoformat(t)
    except ValueError:
        raise SizeError("--now は \"2026-10-19 10:15\"（ニューヨーク時間）または ...Z（UTC）形式で指定してください")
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


def utc_iso(now_utc=None):
    now_utc = now_utc or datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    return now_utc.replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def read_json(path, what):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        raise SizeError("%s が見つかりません: %s" % (what, path))
    except json.JSONDecodeError as e:
        raise SizeError("%s は有効な JSON ではありません: %s" % (path, e))


def load_config(path):
    cfg = dict(DEFAULTS)
    if path and os.path.exists(path):
        cfg.update(read_json(path, "設定ファイル"))
    return cfg


def _f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def parse_weights(data):
    if isinstance(data, dict) and "weights" in data:
        data = data["weights"]
    rows = []
    if isinstance(data, dict):
        for t, w in data.items():
            rows.append({"ticker": t, "name": "", "weight": w})
    elif isinstance(data, list):
        for i, r in enumerate(data):
            if not isinstance(r, dict):
                raise SizeError("weights[%d] は JSON オブジェクトである必要があります" % i)
            t = r.get("ticker") or r.get("symbol")
            w = r.get("weight", r.get("weight_pct", r.get("pct")))
            if not t or w is None:
                raise SizeError("weights[%d] には ticker と weight が必要です" % i)
            rows.append({"ticker": t, "name": r.get("name", ""), "weight": w})
    else:
        raise SizeError("weights はリストまたはオブジェクトである必要があります")
    out = []
    for r in rows:
        try:
            w = float(r["weight"])
        except (TypeError, ValueError):
            raise SizeError("%s の重みが数値ではありません: %r" % (r["ticker"], r["weight"]))
        out.append({"ticker": str(r["ticker"]).strip().upper(), "name": r["name"] or "", "weight": w})
    return out


def weights_from_arg(text):
    out = {}
    for part in text.split(","):
        part = part.strip()
        if not part:
            continue
        if "=" not in part:
            raise SizeError("--weights は TICKER=WEIGHT 形式で指定してください（入力: %r）" % part)
        t, w = part.split("=", 1)
        out[t.strip().upper()] = w.strip()
    return out


def load_prices(path):
    if not path:
        return {}
    data = read_json(path, "価格ファイル")
    prices = data.get("prices", data) if isinstance(data, dict) else {}
    out = {}
    for t, p in prices.items():
        try:
            out[str(t).upper()] = float(p)
        except (TypeError, ValueError):
            continue
    return out


def price_time(doc, sym):
    det = ((doc or {}).get("detail") or {}).get(sym) or {}
    for key in ("time", "fetched"):
        t = parse_utc(det.get(key))
        if t:
            return t
    return parse_utc((doc or {}).get("as_of"))


def fresh_price(doc, sym, now_utc, minutes=FRESH_MINUTES):
    if not isinstance(doc, dict):
        return None, None, False
    p = _f((doc.get("prices") or {}).get(sym))
    if p is None or p <= 0:
        return None, None, False
    t = price_time(doc, sym)
    if t is None:
        return p, None, False
    age = (now_utc - t).total_seconds()
    return p, t, -60 <= age <= minutes * 60


def round_cent(x):
    return math.floor(float(x) * 100 + 0.5 + EPS) / 100.0


def shares_for(usd, per_share):
    u, p = int(round(float(usd) * 100)), int(round(float(per_share) * 100))
    if p <= 0 or u <= 0:
        return 0
    return u // p


def _price(x):
    return "%.2f" % round_cent(x)


def _num(x):
    x = round(float(x), 2)
    if abs(x - round(x)) < 0.005:
        return str(int(round(x)))
    return "%.2f" % x


def money(x):
    x = float(x)
    if abs(x - round(x)) < 0.005:
        return "$" + "{:,.0f}".format(round(x))
    return "$" + "{:,.2f}".format(x)


def size_trade(plan, cfg, budget=None, limit=None, price=None, cash=None, today=None):
    c = dict(DEFAULTS)
    c.update(cfg or {})
    if not isinstance(plan, dict):
        raise SizeError("プランが JSON オブジェクトではありません")
    sym = str(plan.get("symbol") or "").strip().upper()
    if not sym:
        raise SizeError("プランに銘柄（symbol）がありません（exitplan を実行してください）")
    side = str(plan.get("side") or "buy").strip().lower()
    if side != "buy":
        raise SizeError("本ツールは買い（ロング）のデイトレードのみ対応しています（プランの side: %r）" % side)
    if today and plan.get("date") and str(plan["date"]) != today:
        raise SizeError("プランの日付は %s ですが、ニューヨークの本日は %s です。exitplan で新しいプランを作成してください"
                        % (plan["date"], today))
    entry_plan, stop, target = _f(plan.get("entry")), _f(plan.get("stop")), _f(plan.get("target"))
    for name, label_ja, v in (("entry", "エントリー価格", entry_plan),
                              ("stop", "ストップ価格", stop),
                              ("target", "ターゲット価格", target)):
        if v is None or v <= 0:
            raise SizeError("プランには正の%s（%s）が必要です（exitplan を実行してください）。"
                            "ブラケット注文には entry・stop・target の3つが必要です" % (label_ja, name))
    blocked = {str(b).upper() for b in (c.get("blocked") or [])}
    if sym in blocked:
        raise SizeError("%s はブロックリストに含まれています" % sym)

    budget = float(budget if budget is not None else (c.get("budget") or 0))
    if budget <= 0:
        raise SizeError("予算が未設定です: --budget を指定するか、trader/config.json に \"budget\" を設定してください")
    buf_pct = float(c.get("cash_buffer_pct") or 0)
    if not 0 <= buf_pct < 100:
        raise SizeError("cash_buffer_pct は 0 以上 100 未満で指定してください")

    if limit is not None:
        ref, ref_from = round_cent(limit), "limit"
    elif price is not None and round_cent(price) > round_cent(entry_plan):
        ref, ref_from = round_cent(price), "price"
    else:
        ref, ref_from = round_cent(entry_plan), "plan"
    stop, target = round_cent(stop), round_cent(target)
    if stop >= ref:
        raise SizeError("ストップ価格 $%s がエントリー価格 $%s を下回っていません。"
                        "買いトレードではストップをエントリーより下に設定してください"
                        % (_price(stop), _price(ref)))
    if target <= ref:
        raise SizeError("ターゲット価格 $%s がエントリー価格 $%s を上回っていません（すでに値動きが達成済みです）。"
                        "見送るか、exitplan で新しいプランを作成してください" % (_price(target), _price(ref)))
    risk_c = int(round((ref - stop) * 100))
    reward_c = int(round((target - ref) * 100))
    risk = risk_c / 100.0

    cash_buffer = round(budget * buf_pct / 100.0, 2)
    available = budget - cash_buffer
    cash_note = "予算 %s から現金バッファ %s を控除" % (money(budget), money(cash_buffer))
    if cash is not None and cash - cash_buffer < available - 0.005:
        available = cash - cash_buffer
        cash_note = "trader/portfolio.json の現金 %s からバッファ %s を控除" % (money(cash), money(cash_buffer))
    available = max(round(available, 2), 0.0)

    limits = []
    max_loss = _f(c.get("max_loss_per_trade_usd"))
    if max_loss:
        limits.append({"name": "max loss", "usd": max_loss, "per": risk, "shares": shares_for(max_loss, risk),
                       "how": "最大損失 %s / 1株リスク $%s" % (money(max_loss), _price(risk))})
    cap_pct = _f(c.get("max_position_pct"))
    if cap_pct:
        cap = round(budget * cap_pct / 100.0, 2)
        limits.append({"name": "position cap", "usd": cap, "per": ref, "shares": shares_for(cap, ref),
                       "how": "%s の %s%% = %s / $%s" % (money(budget), _num(cap_pct), money(cap), _price(ref))})
    max_order = _f(c.get("max_order_usd"))
    if max_order:
        limits.append({"name": "max order", "usd": max_order, "per": ref, "shares": shares_for(max_order, ref),
                       "how": "%s / $%s" % (money(max_order), _price(ref))})
    limits.append({"name": "cash", "usd": available, "per": ref, "shares": shares_for(available, ref),
                   "how": "%s = %s / $%s" % (cash_note, money(available), _price(ref))})

    qty = max(0, min(l["shares"] for l in limits))
    bound = [l["name"] for l in limits if l["shares"] == qty]
    for l in limits:
        l["binds"] = l["name"] == bound[0]
    cost = round(qty * ref, 2)
    loss = round(qty * risk_c / 100.0, 2)
    refusal = None
    if qty == 0:
        if bound[0] == "max loss":
            refusal = ("1株あたりのリスク %s（エントリー $%s - ストップ $%s）が1トレード最大損失 %s を超えています。"
                       "注文なし。このトレードは見送るか、exitplan でより近いストップを計画してください。"
                       % (money(risk), _price(ref), _price(stop), money(max_loss)))
        else:
            limit_label = {"position cap": "ポジション比率上限", "max order": "1注文最大金額",
                           "cash": "現金余力"}.get(bound[0], bound[0])
            refusal = ("%s 1株の価格 %s が%sの上限（%s）を超えています。注文なし。"
                       % (sym, money(ref), limit_label, limits[[l["name"] for l in limits].index(bound[0])]["how"]))
    elif _f(c.get("min_reward_risk")) and reward_c < _f(c["min_reward_risk"]) * risk_c - EPS:
        refusal = ("リスクリワード比 %.2f（ターゲット $%s、エントリー $%s、ストップ $%s）が下限 %s 未満のため、"
                   "guard でブロックされます。注文なし。見送るか、exitplan で新しいプランを作成してください。"
                   % (reward_c / float(risk_c), _price(target), _price(ref), _price(stop), _num(c["min_reward_risk"])))
    elif cost < float(c.get("min_order_usd") or 0) - 0.005:
        refusal = ("%s %d株の金額 %s が最小注文金額 %s 未満です。注文なし。"
                   % (sym, qty, money(cost), money(c["min_order_usd"])))
    return {
        "symbol": sym, "side": "buy", "setup": plan.get("setup", ""), "date": plan.get("date"),
        "entry_time": plan.get("entry_time", ""), "entry_plan": round_cent(entry_plan),
        "entry": ref, "entry_from": ref_from, "stop": stop, "target": target,
        "risk_per_share": risk, "reward_risk": round(reward_c / float(risk_c), 2),
        "stop_label": plan.get("stop_label", ""), "target_label": plan.get("target_label", ""),
        "budget": budget, "cash_buffer_pct": buf_pct, "cash_buffer": cash_buffer, "cash_available": available,
        "max_loss_per_trade_usd": max_loss, "limits": limits, "qty": qty, "bound_by": bound[0],
        "cost": cost, "max_loss": loss, "flat_by": plan.get("flat_by") or c.get("flat_by"),
        "order_type": "limit" if limit is not None else "market", "refusal": refusal,
    }


def bracket_order(s):
    if s["refusal"] or s["qty"] <= 0:
        return None
    o = {"symbol": s["symbol"], "side": "buy", "qty": str(int(s["qty"])), "type": s["order_type"],
         "time_in_force": "day"}
    if s["order_type"] == "limit":
        o["limit_price"] = _price(s["entry"])
    setup = SETUP_WORDS.get(s["setup"], s["setup"] or "デイトレード")
    bound_jp = {
        "max loss": "1トレード最大損失 %s" % money(s["max_loss_per_trade_usd"] or 0),
        "position cap": "ポジション比率上限",
        "max order": "1注文最大金額",
        "cash": "現金バッファ控除後の現金余力",
    }[s["bound_by"]]
    why = ("%s %s: %d株（上限要因: %s、ストップ時 %d × $%s = %s）"
           % (s["symbol"], setup, s["qty"], bound_jp,
              s["qty"], _price(s["risk_per_share"]), money(s["max_loss"])))
    o.update({
        "order_class": "bracket",
        "take_profit_limit_price": _price(s["target"]),
        "stop_loss_stop_price": _price(s["stop"]),
        "why": why,
        "plan": {"entry": s["entry"], "stop": s["stop"], "target": s["target"],
                 "risk_per_share": s["risk_per_share"], "max_loss": s["max_loss"], "setup": s["setup"],
                 "entry_time": s["entry_time"], "flat_by": s["flat_by"]},
    })
    return o


def plan_report(s, order, notes=()):
    lines = []
    setup = SETUP_WORDS.get(s["setup"], s["setup"] or "セットアップ")
    lines.append("%s 買い（%s）、計画エントリー $%s%s" % (
        s["symbol"], setup, _price(s["entry_plan"]),
        ("（" + fmt_et_time_str(s["entry_time"], s.get("date")) + "）") if s["entry_time"] else ""))
    lines.append("ストップ $%s%s。ターゲット $%s%s。" % (
        _price(s["stop"]), ("（" + s["stop_label"] + "）") if s["stop_label"] else "",
        _price(s["target"]), ("（" + s["target_label"] + "）") if s["target_label"] else ""))
    for n in notes:
        lines.append(n)
    src = {"plan": "計画のエントリー価格", "price": "計画より高い最新価格",
           "limit": "指定した指値価格"}[s["entry_from"]]
    lines.append("計算基準価格: $%s（%s）。1株あたりリスク: $%s（エントリー $%s - ストップ $%s）。リスクリワード比: %.2f"
                 % (_price(s["entry"]), src, _price(s["risk_per_share"]), _price(s["entry"]), _price(s["stop"]),
                    s["reward_risk"]))
    lines.append("")
    lines.append("各上限の株数（整数株のみ・最小値が採用されます）:")
    limit_labels = {"max loss": "最大損失", "position cap": "比率上限", "max order": "最大注文", "cash": "現金余力"}
    for l in s["limits"]:
        lines.append("  %s（%s）  %s  ->  %d株%s" % (
            limit_labels.get(l["name"], l["name"]), l["name"], l["how"], l["shares"],
            "  <- 上限要因" if l["binds"] else ""))
    lines.append("")
    if order is None:
        lines.append("注文なし: " + s["refusal"])
        lines.append("本ツールは教育・補助目的であり、投資助言ではありません。")
        return "\n".join(lines)
    lines.append("算出サイズ: %s %d株 = %s（基準価格 $%s）。ストップ時の最大損失目安: %d × $%s = %s"
                 % (s["symbol"], s["qty"], money(s["cost"]), _price(s["entry"]), s["qty"],
                    _price(s["risk_per_share"]), money(s["max_loss"])))
    lines.append("ストップは計画であり保証ではありません。急変動時は $%s より不利な価格で約定する可能性があります。" % _price(s["stop"]))
    lines.append("")
    lines.append("手動発注用ブラケット注文案（自動発注は行われません）:")
    how = "指値 $%s" % order["limit_price"] if order["type"] == "limit" else "成行"
    lines.append("  買い %s株 %s、%s、当日中（DAY）、利確（指値） $%s、損切り（逆指値） $%s"
                 % (order["qty"], order["symbol"], how, order["take_profit_limit_price"],
                    order["stop_loss_stop_price"]))
    if s["flat_by"]:
        lines.append("引け前決済（%s）: 未決済分は手動で閉じます（watch で通知、order flatten で決済チケット作成）。"
                     % fmt_et_time_str(s["flat_by"], s.get("date")))
    lines.append("")
    lines.append("次の手順: guard でチェックし、order で手動発注用チケットを確認・承認します。")
    lines.append("本ツールは教育・補助目的であり、投資助言ではありません。")
    return "\n".join(lines)


def normalise(rows, blocked=(), top=None):
    blocked = {str(b).upper() for b in (blocked or [])}
    dropped, keep, seen = [], [], set()
    for r in rows:
        if r["ticker"] in seen:
            raise SizeError("%s が重み一覧に重複して指定されています" % r["ticker"])
        seen.add(r["ticker"])
        if r["ticker"] in blocked:
            dropped.append({"ticker": r["ticker"], "reason": "ブロックリストに含まれているため"})
        elif r["weight"] <= 0:
            dropped.append({"ticker": r["ticker"], "reason": "重みが 0 以下のため"})
        else:
            keep.append(dict(r))
    keep.sort(key=lambda r: -r["weight"])
    if top:
        for r in keep[top:]:
            dropped.append({"ticker": r["ticker"], "reason": "上位 %d 銘柄に含まれないため" % top})
        keep = keep[:top]
    total = sum(r["weight"] for r in keep)
    for r in keep:
        r["source_weight"] = r["weight"]
        r["weight"] = 100.0 * r["weight"] / total if total else 0.0
    return keep, dropped


def allocate(rows, investable, cap):
    alloc, capped = {}, set()
    active = [r for r in rows]
    money_left = investable
    while active:
        wsum = sum(r["weight"] for r in active)
        trial = {r["ticker"]: money_left * r["weight"] / wsum for r in active}
        over = [r for r in active if trial[r["ticker"]] > cap + EPS]
        if not over:
            alloc.update(trial)
            break
        for r in over:
            alloc[r["ticker"]] = cap
            capped.add(r["ticker"])
            money_left -= cap
        active = [r for r in active if r["ticker"] not in capped]
        if money_left <= EPS:
            for r in active:
                alloc[r["ticker"]] = 0.0
            break
    return alloc, capped


def round_to_unit(exact, capped, order, cap, unit):
    def units(x):
        return int(math.floor(x / unit + EPS))

    cap_u = units(cap)
    total_u = units(sum(exact.values()))
    out = {}
    for t, v in exact.items():
        out[t] = cap_u if t in capped else int(math.floor(v / unit + 0.5 + EPS))
    diff = total_u - sum(out.values())
    takers = [t for t in order if t not in capped]
    guard = 0
    while diff != 0 and takers and guard < 100000:
        moved = False
        for t in takers:
            if diff == 0:
                break
            if diff > 0 and out[t] + 1 <= cap_u:
                out[t] += 1
                diff -= 1
                moved = True
            elif diff < 0 and out[t] > 0:
                out[t] -= 1
                diff += 1
                moved = True
        if not moved:
            break
        guard += 1
    return {t: round(u * unit, 2) for t, u in out.items()}


def whole_shares(dollars, prices, order, cap, cash):
    shares = {}
    for t in order:
        shares[t] = int(math.floor(dollars[t] / prices[t] + EPS)) if dollars[t] > 0 else 0
    spent = sum(shares[t] * prices[t] for t in order)
    left = cash - spent
    while True:
        best, gap = None, None
        for t in order:
            p = prices[t]
            if p > left + EPS or (shares[t] + 1) * p > cap + EPS:
                continue
            g = dollars[t] - shares[t] * p
            if best is None or g > gap + EPS:
                best, gap = t, g
        if best is None:
            break
        shares[best] += 1
        left -= prices[best]
    return shares


def size(rows, cfg, budget=None, prices=None, whole=None, cents=False, top=None):
    budget = float(budget if budget is not None else (cfg.get("budget") or 0))
    if budget <= 0:
        raise SizeError("予算が未設定です: --budget を指定するか、trader/config.json に \"budget\" を設定してください")
    buf_pct = float(cfg.get("cash_buffer_pct", 10))
    cap_pct = float(cfg.get("max_position_pct", 25))
    min_order = float(cfg.get("min_order_usd", 5) or 0)
    if not 0 <= buf_pct < 100:
        raise SizeError("cash_buffer_pct は 0 以上 100 未満で指定してください")
    if not 0 < cap_pct <= 100:
        raise SizeError("max_position_pct は 0 より大きく 100 以下で指定してください")
    if whole is None:
        whole = not cfg.get("fractional", True)
    prices = prices or {}

    keep, dropped = normalise(rows, cfg.get("blocked"), top)
    if not keep:
        raise SizeError("サイジング対象がありません: ブロックリスト適用後に有効な重みが残りませんでした")

    cash_buffer = round(budget * buf_pct / 100.0, 2)
    investable = round(budget - cash_buffer, 2)
    cap = round(budget * cap_pct / 100.0, 2)
    unit = 0.01 if (cents or whole) else 1.0

    if whole:
        missing = [r["ticker"] for r in keep if not prices.get(r["ticker"])]
        if missing:
            raise SizeError("整数株計算には以下の銘柄の価格が必要です: %s（trader/prices.json に追加してください。"
                            "例: watch の watch.py quote %s --write）"
                            % (", ".join(missing), " ".join(missing)))

    while True:
        live = [dict(r) for r in keep]
        tot = sum(r["source_weight"] for r in live)
        for r in live:
            r["weight"] = 100.0 * r["source_weight"] / tot
        exact, capped = allocate(live, investable, cap)
        order = [r["ticker"] for r in sorted(live, key=lambda r: -exact[r["ticker"]])]
        dollars = round_to_unit(exact, capped, order, cap, unit)
        shares = None
        if whole:
            shares = whole_shares(dollars, prices, order, cap, sum(dollars.values()))
            dollars = {t: round(shares[t] * prices[t], 2) for t in order}
        small = [r for r in live if dollars[r["ticker"]] < min_order - EPS]
        if not small:
            break
        worst = min(small, key=lambda r: (r["source_weight"], r["ticker"]))
        if whole and shares is not None and shares[worst["ticker"]] == 0 and prices.get(worst["ticker"], 0) > 0:
            reason = ("1株価格 $%s が配分枠を超えているため、整数株で購入できません"
                      % _num(prices[worst["ticker"]]))
        else:
            reason = "配分額（$%s）が最小注文金額（$%s）未満のため" % (
                _num(dollars[worst["ticker"]]), _num(min_order))
        dropped.append({"ticker": worst["ticker"], "reason": reason})
        keep = [r for r in keep if r["ticker"] != worst["ticker"]]
        if not keep:
            raise SizeError("すべての銘柄の配分額が最小注文金額を下回りました。予算を増やすか銘柄数を減らしてください")

    positions = []
    for r in sorted(live, key=lambda r: -r["weight"]):
        t = r["ticker"]
        p = {"ticker": t, "name": r["name"], "weight": round(r["weight"], 2),
             "source_weight": r["source_weight"], "dollars": dollars[t],
             "capped": t in capped}
        if prices.get(t):
            p["price"] = prices[t]
            p["shares"] = shares[t] if whole else round(dollars[t] / prices[t], 4)
        positions.append(p)
    invested = round(sum(p["dollars"] for p in positions), 2)
    return {
        "budget": budget, "cash_buffer_pct": buf_pct, "cash_buffer": cash_buffer,
        "investable": investable, "max_position_pct": cap_pct, "cap": cap,
        "min_order_usd": min_order, "whole_shares": bool(whole),
        "positions": positions, "invested": invested,
        "idle": round(investable - invested, 2), "dropped": dropped,
    }


def orders_from(result, source=""):
    out = []
    for p in result["positions"]:
        if p["dollars"] <= 0:
            continue
        why = "配分比率 %.2f%%" % p["weight"]
        if source:
            why = "%s（重み参照元: %s）" % (why, source)
        if p["capped"]:
            why += "（予算 %s の上限 %s%% を適用）" % (money(result["budget"]), _num(result["max_position_pct"]))
        o = {"symbol": p["ticker"], "side": "buy"}
        if result["whole_shares"]:
            o["qty"] = str(int(p["shares"]))
        else:
            o["notional"] = _num(p["dollars"])
        o.update({"type": "market", "time_in_force": "day", "why": why})
        out.append(o)
    return out


def report(result, orders, source=""):
    r = result
    lines = []
    if source:
        lines.append("重み参照元: %s" % source)
    lines.append("予算 %s、現金バッファ %s%%（%s）、投資可能額 %s、1銘柄上限 %s%%（%s）"
                 % (money(r["budget"]), _num(r["cash_buffer_pct"]), money(r["cash_buffer"]),
                    money(r["investable"]), _num(r["max_position_pct"]), money(r["cap"])))
    lines.append("")
    has_price = any("price" in p for p in r["positions"])
    head = "%-7s %-22s %8s %11s" % ("銘柄", "名称", "比率", "金額")
    if has_price:
        head += " %10s %10s" % ("株価", "株数")
    lines.append(head + "  備考")
    for p in r["positions"]:
        row = "%-7s %-22s %7.2f%% %11s" % (p["ticker"], (p["name"] or "")[:22], p["weight"], money(p["dollars"]))
        if has_price:
            row += " %10s %10s" % (money(p["price"]) if "price" in p else "", p.get("shares", ""))
        if p["capped"]:
            row += "  上限 %s%% 適用" % _num(r["max_position_pct"])
        lines.append(row)
    lines.append("%-7s %-22s %8s %11s" % ("", "投資合計", "", money(r["invested"])))
    lines.append("%-7s %-22s %8s %11s" % ("", "現金バッファ", "", money(r["cash_buffer"])))
    lines.append("%-7s %-22s %8s %11s" % ("", "未投資残額", "", money(r["idle"])))
    if r["idle"] >= 1:
        lines.append("")
        lines.append("未投資残額 %s: %s" % (money(r["idle"]), (
            "整数株では端数が割り切れないため" if r["whole_shares"]
            else "全銘柄が上限に達しているため（銘柄を追加するか max_position_pct を引き上げてください）")))
    for d in r["dropped"]:
        lines.append("除外 %s: %s" % (d["ticker"], d["reason"]))
    lines.append("")
    lines.append("手動発注用注文案（自動発注は行われません）:")
    for o in orders:
        amount = ("金額 %s" % o["notional"]) if "notional" in o else ("%s株" % o["qty"])
        lines.append("  %s %s %s、%s、%s" % (o["side"], o["symbol"], amount, o["type"], o["time_in_force"]))
    lines.append("")
    lines.append("これらの買い注文にはストップがありません。\"require_stop\" が true の間は guard でブロックされ、デイトレード上限も適用されます。")
    lines.append("次の手順: guard で全注文をチェックし、order で手動発注用チケットを1件ずつ確認します。")
    lines.append("本ツールは教育・補助目的であり、投資助言ではありません。")
    return "\n".join(lines)


def write_orders(path, orders, cfg, source="", now_utc=None):
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    doc = {
        "created_by": "sizing",
        "created_at": utc_iso(now_utc),
        "status": "proposed",
        "paper": bool(cfg.get("paper", True)),
        "note": ("手動発注用の注文案です。guard のチェックとチャット上の yes 後に、ご自身の証券会社から手動で発注してください。"),
        "source": source,
        "orders": orders,
    }
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    os.replace(tmp, path)


def run_plan(a, cfg):
    now = parse_now(a.now)
    today = to_eastern(now).date().isoformat()
    plan = read_json(a.plan, "プランファイル（先に exitplan を実行するか、重み配分には --weights を指定してください）")
    limit = None
    if a.limit is not None:
        if a.limit == "plan":
            limit = _f((plan or {}).get("entry"))
        else:
            limit = _f(a.limit)
            if limit is None or limit <= 0:
                raise SizeError("--limit には価格を指定してください（例: --limit 364.00）")
    sym = str((plan or {}).get("symbol") or "").upper()
    notes, price = [], None
    ppath = a.prices or ("trader/prices.json" if os.path.exists("trader/prices.json") else None)
    if ppath and limit is None and sym:
        pdoc = read_json(ppath, "価格ファイル")
        p, t, fresh = fresh_price(pdoc, sym, now)
        if p is not None and fresh:
            price = p
            if round_cent(p) > round_cent(_f(plan.get("entry")) or 0):
                t_et = to_eastern(t)
                notes.append("%s の最新価格 $%s（%s 時点）が計画エントリー $%s を上回っているため、"
                             "リスクが大きくなります。$%s を基準にサイジングしました。"
                             % (sym, _price(p), fmt_time_jst_et(t_et.date(), t_et.time().replace(second=0, microsecond=0)),
                                _price(plan.get("entry")), _price(p)))
        elif p is not None:
            notes.append("%s（%s 内）の価格は%sのため未使用（%d分以上経過）。計画エントリー価格でサイジングしました。"
                         % (sym, ppath, (fmt_dt_jst_et(t) + " 時点")
                            if t else "時刻不明", FRESH_MINUTES))
    cash = None
    if a.portfolio and os.path.exists(a.portfolio):
        pf = read_json(a.portfolio, "ポートフォリオファイル")
        cash = _f(pf.get("cash")) if isinstance(pf, dict) else None
    s = size_trade(plan, cfg, a.budget, limit, price, cash, today)
    order = bracket_order(s)
    if order and a.write:
        src = "trader/plan.json (%s %s %s)" % (s["symbol"], s["setup"] or "plan", s["date"] or today)
        write_orders(a.write, [order], cfg, src, now)
    if a.json:
        print(json.dumps({"sizing": s, "orders": [order] if order else [], "notes": notes}, indent=2, ensure_ascii=False))
    else:
        print(plan_report(s, order, notes))
        if order and a.write:
            print("提案ブラケット注文 1件を %s に書き出しました" % a.write)
    return 0 if order else 1


def run_weights(a, cfg):
    source = ""
    if a.weights:
        rows = parse_weights(weights_from_arg(a.weights))
    else:
        data = read_json(a.targets, "重みファイル")
        rows = parse_weights(data)
        if isinstance(data, dict):
            source = data.get("source", "")
    prices = load_prices(a.prices)
    if not prices and os.path.exists("trader/prices.json") and not a.prices:
        prices = load_prices("trader/prices.json")
    whole = True if a.whole_shares else None
    result = size(rows, cfg, a.budget, prices, whole, a.cents, a.top)
    orders = orders_from(result, source)
    if a.write:
        write_orders(a.write, orders, cfg, source, parse_now(a.now))
    if a.json:
        print(json.dumps({"result": result, "orders": orders}, indent=2, ensure_ascii=False))
    else:
        print(report(result, orders, source))
        if a.write:
            print("提案注文 %d件を %s に書き出しました" % (len(orders), a.write))
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="予算と1トレード最大損失に合わせてデイトレードの株数を計算する（sizing）。")
    ap.add_argument("--plan", default="trader/plan.json", help="トレードプランファイル（既定：trader/plan.json）")
    ap.add_argument("--config", default="trader/config.json", help="ルール設定ファイル（既定：trader/config.json）")
    ap.add_argument("--budget", type=float, help="設定ファイルの budget を上書きする")
    ap.add_argument("--limit", nargs="?", const="plan", metavar="PRICE",
                    help="成行の代わりに指値注文にする（計画エントリー価格または指定 PRICE）")
    ap.add_argument("--prices", help="価格 JSON ファイル（既定：存在すれば trader/prices.json）")
    ap.add_argument("--portfolio", default="trader/portfolio.json",
                    help="ポートフォリオファイル（存在すれば現金残高で上限を制限）")
    ap.add_argument("--now", help="現在時刻として扱うニューヨーク時間（例：\"2026-10-19 10:15\"）")
    ap.add_argument("--write", nargs="?", const="trader/orders.json", metavar="PATH",
                    help="注文案の出力先（既定：trader/orders.json）")
    ap.add_argument("--json", action="store_true", help="レポートの代わりに JSON を出力する")
    g = ap.add_argument_group("重み配分モード（複数銘柄へ予算を配分）")
    g.add_argument("--weights", help="インライン重み指定（例：AAPL=22.04,AXP=17.14）")
    g.add_argument("--targets", help="重みファイル（{\"weights\": [{\"ticker\", \"weight\"}]} 形式）")
    g.add_argument("--top", type=int, help="重みの大きい上位 N 銘柄のみ残す")
    g.add_argument("--whole-shares", action="store_true", help="整数株のみに限定する（--prices が必要）")
    g.add_argument("--cents", action="store_true", help="1ドル単位ではなく1セント単位で金額を計算する")
    a = ap.parse_args(argv)
    try:
        cfg = load_config(a.config)
        if a.weights or a.targets:
            return run_weights(a, cfg)
        if a.top or a.whole_shares or a.cents:
            raise SizeError("--top、--whole-shares、--cents は --weights または --targets と併用してください")
        return run_plan(a, cfg)
    except SizeError as e:
        print("sizing.py: %s" % e, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
