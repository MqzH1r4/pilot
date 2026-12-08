#!/usr/bin/env python3

import argparse
import datetime
import hashlib
import json
import os
import re
import sys

ORDER_FIELDS = ("symbol", "side", "qty", "notional", "type", "time_in_force", "limit_price",
                 "stop_price", "trail_price", "trail_percent", "extended_hours", "client_order_id",
                 "order_class", "take_profit_limit_price", "stop_loss_stop_price",
                 "stop_loss_limit_price", "advanced_instructions")
STRING_FIELDS = ("qty", "notional", "limit_price", "stop_price", "trail_price", "trail_percent",
                 "take_profit_limit_price", "stop_loss_stop_price", "stop_loss_limit_price")
TIF_WORDS = {"day": "当日中（DAY）", "gtc": "無期限（GTC）", "opg": "寄り付き成行（OPG）",
             "cls": "引け成行（CLS）", "ioc": "即時約定・残取消（IOC）", "fok": "全量即時約定（FOK）"}
SIDE_WORDS = {"buy": "買い", "sell": "売り"}


class TicketError(Exception):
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


def parse_now(text):
    if not text:
        return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0, tzinfo=None)
    t = text.strip().replace("Z", "+00:00")
    try:
        dt = datetime.datetime.fromisoformat(t)
    except ValueError:
        raise TicketError("--now は \"2026-10-19 10:15\"（ニューヨーク時間）または ...Z（UTC）形式で指定してください")
    if dt.tzinfo is None:
        return eastern_to_utc(dt)
    return (dt - dt.utcoffset()).replace(tzinfo=None)


def ny_iso(now_utc):
    off = eastern_offset(now_utc)
    return "%s%+03d:00" % (to_eastern(now_utc).replace(microsecond=0).isoformat(), off)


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


def fmt_iso_jst_et(text):
    if not text:
        return ""
    s = str(text).strip().replace("Z", "+00:00")
    try:
        dt = datetime.datetime.fromisoformat(s)
    except ValueError:
        return str(text)
    if dt.tzinfo is None:
        utc = eastern_to_utc(dt)
    else:
        utc = (dt - dt.utcoffset()).replace(tzinfo=None)
    return fmt_dt_jst_et(utc)


def read_json(path, what, required=True):
    if not path or not os.path.exists(path):
        if required:
            raise TicketError("%s が見つかりません: %s" % (what, path))
        return None
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except json.JSONDecodeError as e:
        raise TicketError("%s は有効な JSON ではありません: %s" % (path, e))


def write_json(path, data):
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    os.replace(tmp, path)


def rec_day(rec):
    return str(rec.get("date") or str(rec.get("at", ""))[:10])


def fingerprint(order):
    core = {k: order[k] for k in ORDER_FIELDS if k in order and order[k] is not None}
    blob = json.dumps(core, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def _str_num(v):
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        f = float(v)
        return str(int(f)) if f == int(f) else repr(f)
    return str(v)


def _f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def tool_input(order):
    out = {}
    for k in ORDER_FIELDS:
        if k in order and order[k] is not None:
            out[k] = _str_num(order[k]) if k in STRING_FIELDS else order[k]
    return out


def _money(v):
    f = float(v)
    s = "{:,.2f}".format(f)
    return "$" + (s[:-3] if s.endswith(".00") else s)


def _p(v):
    return "%.2f" % float(v)


def is_bracket(order):
    oc = str(order.get("order_class") or "").lower()
    legs = order.get("take_profit_limit_price") is not None or order.get("stop_loss_stop_price") is not None
    return oc == "bracket" or (not oc and legs)


def max_loss(order):
    stop = _f(order.get("stop_loss_stop_price")) or _f((order.get("plan") or {}).get("stop"))
    q = _f(order.get("qty"))
    if not stop or not q:
        return None, stop
    plan = order.get("plan") or {}
    if str(order.get("type", "market")) == "limit" and _f(order.get("limit_price")):
        entry = _f(order["limit_price"])
    elif _f(plan.get("max_loss")) is not None:
        return round(_f(plan["max_loss"]), 2), stop
    else:
        entry = _f(plan.get("entry"))
    if not entry:
        return None, stop
    risk = abs(entry - stop)
    return round(q * int(round(risk * 100)) / 100.0, 2), stop


def _order_how(order):
    typ = str(order.get("type", "market"))
    if typ == "limit" and order.get("limit_price") is not None:
        return "指値（%s）" % _money(order.get("limit_price"))
    if typ == "stop" and order.get("stop_price") is not None:
        return "逆指値（%s）" % _money(order.get("stop_price"))
    if typ == "stop_limit":
        return "逆指値指値（トリガー %s / 指値 %s）" % (_money(order.get("stop_price")), _money(order.get("limit_price")))
    if typ == "market":
        return "成行"
    return typ.replace("_", " ")


def plain_parts(order):
    side_raw = str(order.get("side", "")).lower()
    side = SIDE_WORDS.get(side_raw, side_raw.upper())
    sym = order.get("symbol", "?")
    tif = TIF_WORDS.get(str(order.get("time_in_force", "day")), order.get("time_in_force"))
    how = _order_how(order)
    if is_bracket(order):
        parts = ["%s %s株 %s、%s、%s" % (side, _str_num(order.get("qty")), sym, how, tif)]
        if order.get("stop_loss_stop_price") is not None:
            leg = "損切り（逆指値） $%s" % _p(order["stop_loss_stop_price"])
            if order.get("stop_loss_limit_price") is not None:
                leg += "（指値 $%s）" % _p(order["stop_loss_limit_price"])
            parts.append(leg)
        if order.get("take_profit_limit_price") is not None:
            parts.append("利確（指値） $%s" % _p(order["take_profit_limit_price"]))
        loss, stop = max_loss(order)
        if loss is not None:
            parts.append("ストップ時の最大損失目安: 約%s（$%s で約定した場合。急変動時はさらに不利に約定する可能性あり）"
                         % (_money(loss), _p(stop)))
        return parts
    if order.get("notional") is not None:
        what = "%s %s分" % (sym, _money(order["notional"]))
    else:
        q = _str_num(order.get("qty"))
        what = "%s株 %s" % (q, sym)
    return ["%s %s、%s、%s" % (side, what, how, tif)]


def plain(order):
    return " / ".join(plain_parts(order))


def parse_yes(reply, order=None, batch_symbols=()):
    raw = (reply or "").strip()
    if not raw:
        return False, "返答が空です"
    if raw.lower() != "yes":
        return False, "承認は \"yes\" のみ有効です（それ以外の表現・記号・追加語句は不可）"
    target = plain(order) if order else "この注文"
    return True, "%s に対する明示的な yes" % target


def parse_no(reply, order=None):
    raw = (reply or "").strip()
    if not raw:
        return False, "返答が空です"
    if raw.lower() != "no":
        return False, "見送りは \"no\" のみ有効です（それ以外の表現・記号・追加語句は不可）"
    target = plain(order) if order else "この注文"
    return True, "%s に対する明示的な no" % target


def load_state(path):
    return read_json(path, "ブローカー状態ファイル", required=False) or {"orders": []}


def latest(state, fp, today):
    found = None
    for rec in state.get("orders", []):
        if rec.get("fingerprint") == fp and rec_day(rec) == today:
            found = rec
    return found


def risk_verdict(risk, fp, today):
    if not risk:
        return None, "guard のチェックがまだ実行されていません（guard.py を実行してください）"
    if risk.get("date") != today:
        return None, "リスクチェックの日付が %s で本日ではありません。guard.py を再実行してください" % risk.get("date")
    for r in risk.get("results", []):
        if r.get("fingerprint") == fp:
            return r, None
    return None, "この注文は直近のリスクチェックに含まれていません（変更または新規）。guard.py を再実行してください"


def status_of(order, risk, state, today):
    fp = fingerprint(order)
    rv, why = risk_verdict(risk, fp, today)
    if rv is None:
        return False, "NOT READY: " + why, None
    if rv.get("verdict") != "PASS":
        return False, "BLOCKED（guard によりブロック）: " + "; ".join(rv.get("reasons", [])), rv
    rec = latest(state, fp, today)
    if rec:
        st = rec.get("status")
        at_disp = fmt_iso_jst_et(rec.get("at"))
        if st == "approved":
            return False, "APPROVED（%s に承認済み、手動発注と order.py result の記録待ち）" % at_disp, rv
        return False, "DONE: %s（%s）" % (st, at_disp), rv
    return True, "READY: guard PASS 済み、あなたの yes 待ち", rv


def kind_of(order, rv):
    if rv and rv.get("kind"):
        return rv["kind"]
    return "entry" if str(order.get("side", "")).lower() == "buy" else "exit"


def render(order, idx, total, cfg, risk, state, today):
    ready, label, rv = status_of(order, risk, state, today)
    broker = str(cfg.get("broker", "manual"))
    paper = cfg.get("paper", True)
    acct = "ペーパートレード記録" if paper else "本番取引（実資金）"
    side_raw = str(order.get("side", "")).lower()
    side_jp = SIDE_WORDS.get(side_raw, side_raw.upper())
    sym = order.get("symbol", "?")
    tif_jp = TIF_WORDS.get(str(order.get("time_in_force", "day")), order.get("time_in_force"))
    how_jp = _order_how(order)
    lines = ["注文 %d / %d（%s / 手動発注: %s）" % (idx, total, acct, broker)]
    lines.append("  【エントリー注文（共通入力項目）】")
    lines.append("    銘柄（ティッカー）: %s" % sym)
    lines.append("    売買区分: %s" % side_jp)
    if order.get("notional") is not None:
        lines.append("    注文金額: %s" % _money(order["notional"]))
    else:
        lines.append("    数量: %s株" % _str_num(order.get("qty")))
    lines.append("    注文方法: %s" % how_jp)
    lines.append("    有効期限: %s" % tif_jp)
    if is_bracket(order):
        lines.append("  【決済注文（ブラケット / OCO）】")
        if order.get("stop_loss_stop_price") is not None:
            sl = "$%s" % _p(order["stop_loss_stop_price"])
            if order.get("stop_loss_limit_price") is not None:
                sl += "（指値 $%s）" % _p(order["stop_loss_limit_price"])
            lines.append("    損切り（逆指値）: %s" % sl)
        if order.get("take_profit_limit_price") is not None:
            lines.append("    利確（指値）: $%s" % _p(order["take_profit_limit_price"]))
        loss, stop = max_loss(order)
        if loss is not None:
            lines.append("    ストップ時の最大損失目安: 約%s（$%s で約定した場合。急変動時はさらに不利に約定する可能性あり）"
                         % (_money(loss), _p(stop)))
    if order.get("why"):
        lines.append("  理由: " + order["why"])
    lines.append("  状態: " + label)
    for w in (rv or {}).get("warnings", []):
        lines.append("  注意: " + w)
    lines.append("  手動入力用パラメータ（JSON）:")
    for l in json.dumps(tool_input(order), indent=2, ensure_ascii=False).splitlines():
        lines.append("    " + l)
    if is_bracket(order):
        lines.append("  ※ ブラケット（IFDOCO）非対応の証券会社では、①まずエントリー注文を出し、")
        lines.append("     ②約定後に利確（指値）と損切り（逆指値）のOCO注文を入れてください。")
    if ready:
        lines.append("  この1件のチケットを承認する場合は \"yes\"、見送る場合は \"no\" と返信してください。")
        lines.append("  自動発注は行われません。ご自身の証券会社の画面・アプリから手動で発注してください。")
    return "\n".join(lines), ready


def ticket_json(order, idx, cfg, risk, state, today):
    ready, label, rv = status_of(order, risk, state, today)
    loss, stop = max_loss(order)
    return {"index": idx, "ready": ready, "status": label, "plain": plain(order),
            "fingerprint": fingerprint(order), "paper": bool(cfg.get("paper", True)),
            "broker": cfg.get("broker", "manual"),
            "order_fields": tool_input(order), "why": order.get("why", ""),
            "bracket": is_bracket(order), "max_loss": loss, "stop": stop}


def apply_fill(portfolio_path, cfg, symbol, side, qty, price, date):
    pf = read_json(portfolio_path, "ポートフォリオファイル", required=False)
    if pf is None:
        budget = cfg.get("budget")
        if not budget:
            raise TicketError("%s がまだ存在せず、初期化する budget も設定ファイルにありません" % portfolio_path)
        pf = {"cash": float(budget), "positions": []}
    symbol = symbol.upper()
    qty, price = float(qty), float(price)
    if qty <= 0 or price <= 0:
        raise TicketError("約定記録には正の数量（qty）と価格（price）が必要です")
    cost = round(qty * price, 2)
    pos = None
    for p in pf.setdefault("positions", []):
        if str(p.get("ticker", "")).upper() == symbol:
            pos = p
    if side == "buy":
        if pos is None:
            pos = {"ticker": symbol, "shares": 0.0, "lots": []}
            pf["positions"].append(pos)
        lots = pos.setdefault("lots", [])
        lots.append({"id": "%s-%d" % (symbol, len(lots) + 1), "date": date, "shares": qty, "cost": cost})
        pos["shares"] = round(float(pos.get("shares", 0)) + qty, 6)
        pf["cash"] = round(float(pf.get("cash", 0)) - cost, 2)
    else:
        if pos is None or float(pos.get("shares", 0)) + 1e-9 < qty:
            raise TicketError("%s を %s株売却として記録できません: ポートフォリオの保有株数は %s株です"
                              % (symbol, _str_num(qty), pos.get("shares", 0) if pos else 0))
        left = qty
        for lot in sorted(pos.get("lots", []), key=lambda l: l.get("date", "")):
            if left <= 1e-9:
                break
            take = min(left, float(lot["shares"]))
            per = float(lot["cost"]) / float(lot["shares"]) if float(lot["shares"]) else 0
            lot["cost"] = round(float(lot["cost"]) - per * take, 2)
            lot["shares"] = round(float(lot["shares"]) - take, 6)
            left -= take
        pos["lots"] = [l for l in pos.get("lots", []) if float(l["shares"]) > 1e-9]
        pos["shares"] = round(float(pos["shares"]) - qty, 6)
        if pos["shares"] <= 1e-9:
            pf["positions"].remove(pos)
        pf["cash"] = round(float(pf.get("cash", 0)) + cost, 2)
    write_json(portfolio_path, pf)
    return pf


def log_fill(state_path, now, today, symbol, side, qty, price):
    state = load_state(state_path)
    state.setdefault("orders", []).append({
        "at": ny_iso(now), "date": today, "status": "filled", "symbol": symbol.upper(), "side": side,
        "qty": _str_num(float(qty)), "price": float(price),
        "plain": "%s %s株 %s（単価 $%s）" % (
            SIDE_WORDS.get(side, side.upper()), _str_num(float(qty)), symbol.upper(), _p(price))})
    write_json(state_path, state)


def _clock(a):
    now = parse_now(getattr(a, "now", None))
    today = getattr(a, "today", None) or to_eastern(now).date().isoformat()
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", today):
        raise TicketError("--today は 2026-10-19 のような形式で指定してください")
    return now, today


def _load(a):
    doc = read_json(a.orders, "注文ファイル（先に sizing または order.py flatten を実行してください）")
    orders = doc.get("orders", doc) if isinstance(doc, dict) else doc
    if not isinstance(orders, list) or not orders:
        raise TicketError("%s に注文が含まれていません" % a.orders)
    cfg = read_json(a.config, "設定ファイル", required=False) or {}
    risk = read_json(a.risk, "リスクチェックファイル", required=False)
    state = load_state(a.state)
    now, today = _clock(a)
    return orders, cfg, risk, state, today, now


def _pick(orders, index):
    if index is None:
        raise TicketError("対象の注文番号を指定してください: --index N")
    if not 1 <= index <= len(orders):
        raise TicketError("注文 %d は存在しません（全 %d 件）" % (index, len(orders)))
    return orders[index - 1]


def cmd_show(a):
    orders, cfg, risk, state, today, now = _load(a)
    picks = [(a.index, _pick(orders, a.index))] if a.index else list(enumerate(orders, 1))
    if a.json:
        out = [ticket_json(o, i, cfg, risk, state, today) for i, o in picks]
        print(json.dumps(out[0] if a.index else out, indent=2, ensure_ascii=False))
        return 0 if any(t["ready"] for t in out) else 1
    blocks, any_ready = [], False
    for i, o in picks:
        text, ready = render(o, i, len(orders), cfg, risk, state, today)
        blocks.append(text)
        any_ready = any_ready or ready
    print("\n\n".join(blocks))
    print("\n1件ずつ確認：1回の yes で承認できるのは1件のチケットのみです。本ツールは教育・補助目的であり、投資助言ではありません。")
    return 0 if any_ready else 1


def cmd_approve(a):
    orders, cfg, risk, state, today, now = _load(a)
    order = _pick(orders, a.index)
    ready, label, rv = status_of(order, risk, state, today)
    if not ready:
        raise TicketError("注文 %d は承認できません（準備未完了）: %s" % (a.index, label))
    ok, why = parse_yes(a.reply, order, [o.get("symbol", "") for o in orders])
    if not ok:
        print("未記録: %s。注文 %d のチケットを再度確認してください。" % (why, a.index))
        return 1
    loss, stop = max_loss(order)
    rec = {"at": ny_iso(now), "date": today, "index": a.index, "fingerprint": fingerprint(order),
           "symbol": str(order.get("symbol", "")).upper(), "side": order.get("side"),
           "qty": order.get("qty"), "kind": kind_of(order, rv), "max_loss": loss, "stop": stop,
           "plain": plain(order), "status": "approved", "reply": a.reply,
           "paper": bool(cfg.get("paper", True)), "broker": cfg.get("broker", "manual")}
    state.setdefault("orders", []).append(rec)
    write_json(a.state, state)
    print("注文 %d への承認（yes）を記録しました: %s" % (a.index, plain(order)))
    print("以下の内容でご自身の証券会社の画面・アプリから手動発注してください:")
    print(json.dumps(tool_input(order), indent=2, ensure_ascii=False))
    print("手動発注が終わったら結果を記録してください: order.py result --index %d --status "
          "placed|denied|failed" % a.index)
    return 0


def cmd_decline(a):
    orders, cfg, risk, state, today, now = _load(a)
    order = _pick(orders, a.index)
    ok, why = parse_no(a.reply, order)
    if not ok:
        print("未記録: %s。注文 %d のチケットを再度確認してください。" % (why, a.index))
        return 1
    rec = {"at": ny_iso(now), "date": today, "index": a.index, "fingerprint": fingerprint(order),
           "symbol": str(order.get("symbol", "")).upper(), "side": order.get("side"),
           "plain": plain(order), "status": "declined", "reply": a.reply}
    state.setdefault("orders", []).append(rec)
    write_json(a.state, state)
    print("記録しました: 注文 %d（%s）は見送り（no）としました。" % (a.index, plain(order)))
    return 0


def cmd_result(a):
    orders, cfg, risk, state, today, now = _load(a)
    order = _pick(orders, a.index)
    fp = fingerprint(order)
    rec = latest(state, fp, today)
    if not rec or rec.get("status") != "approved":
        raise TicketError("注文 %d は本日の承認（yes）記録がありません。先に approve を実行してください" % a.index)
    new = {"at": ny_iso(now), "date": today, "index": a.index, "fingerprint": fp, "symbol": rec["symbol"],
           "side": rec["side"], "plain": rec["plain"], "status": a.status}
    for k in ("qty", "kind", "max_loss", "stop"):
        if rec.get(k) is not None:
            new[k] = rec[k]
    if a.broker_id:
        new["broker_order_id"] = a.broker_id
    if a.note:
        new["note"] = a.note
    state["orders"].append(new)
    write_json(a.state, state)
    print("注文 %d の結果を %s として記録しました。" % (a.index, a.status))
    if a.status == "placed" and a.filled_qty and a.filled_price:
        apply_fill(a.portfolio, cfg, rec["symbol"], rec["side"], a.filled_qty, a.filled_price, today)
        log_fill(a.state, now, today, rec["symbol"], rec["side"], a.filled_qty, a.filled_price)
        print("約定内容を %s に反映しました。" % a.portfolio)
    elif a.status == "placed":
        print("約定したら以下で記録してください: order.py fill --symbol %s --side %s --qty Q --price P"
              % (rec["symbol"], rec["side"]))
        if rec.get("kind") == "entry" and is_bracket(order):
            print("後から損切り（逆指値）や利確（指値）が約定した場合も同様に記録してください。")
    return 0


def cmd_fill(a):
    cfg = read_json(a.config, "設定ファイル", required=False) or {}
    now = parse_now(a.now)
    date = a.date or to_eastern(now).date().isoformat()
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", date):
        raise TicketError("--date は 2026-10-19 のような形式で指定してください")
    pf = apply_fill(a.portfolio, cfg, a.symbol, a.side, a.qty, a.price, date)
    log_fill(a.state, now, date, a.symbol, a.side, a.qty, a.price)
    side_jp = SIDE_WORDS.get(str(a.side).lower(), a.side)
    print("約定を記録しました: %s %s株 %s（単価 %s、日付 %s、保存先 %s）。現在の現金残高: %s"
          % (side_jp, a.qty, a.symbol.upper(), _money(a.price), date, a.portfolio, _money(pf["cash"])))
    return 0


def cmd_flatten(a):
    cfg = read_json(a.config, "設定ファイル", required=False) or {}
    sym = a.symbol.strip().upper()
    now, today = _clock(a)
    source = "手動指定 --qty"
    if a.qty is not None:
        qty = _f(a.qty)
        if qty is None or qty <= 0:
            raise TicketError("--qty には保有株数を指定してください（例: --qty 8）")
    else:
        pf = read_json(a.portfolio, "ポートフォリオファイル", required=False) or {}
        qty = sum(_f(p.get("shares", p.get("qty"))) or 0 for p in pf.get("positions", [])
                  if str(p.get("ticker") or p.get("symbol") or "").upper() == sym)
        source = a.portfolio
        if qty <= 1e-9:
            raise TicketError("決済対象がありません: %s に %s の保有株がありません。証券口座を確認し、保有している場合は --qty を指定してください" % (a.portfolio, sym))
    plan = read_json(a.plan, "プランファイル", required=False) or {}
    flat_by = (plan.get("flat_by") if str(plan.get("symbol", "")).upper() == sym else None) \
        or cfg.get("flat_by") or "15:55"
    flat_disp = fmt_et_time_str(flat_by, today)
    order = {"symbol": sym, "side": "sell", "qty": _str_num(qty), "type": "market", "time_in_force": "day",
             "why": "%s までに引け前決済（%s のデイトレードを終了、数量参照元: %s）"
             % (flat_disp, sym, source)}
    old = read_json(a.orders, "注文ファイル", required=False)
    replaced = len(old.get("orders", [])) if isinstance(old, dict) else 0
    doc = {"created_by": "order", "created_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "status": "proposed",
           "paper": bool(cfg.get("paper", True)),
           "note": "引け前決済（フラット化）用チケット。guard のチェックとあなたの yes 後に手動発注してください。",
           "source": "order.py flatten %s on %s" % (sym, today), "orders": [order]}
    write_json(a.orders, doc)
    print("引け前決済（%s）: %s（締切 %s）" % (sym, plain(order), flat_disp))
    print("%s に書き出しました%s。" % (a.orders, ("（以前の注文案 %d 件を置き換えました）" % replaced) if replaced else ""))
    if a.qty is None:
        print("数量は %s から取得しました。手動発注前にご自身の証券口座で %s の保有株数を確認してください。" % (source, sym))
    print("次の手順:")
    print("  1. guard（guard.py）を実行。保有株を閉じるだけの売りは日次上限やエントリー時間帯でブロックされません。")
    print("  2. order.py show で確認し、yes で承認します。")
    print("  3. 証券会社の画面に未約定の損切り（逆指値）・利確（指値）注文が残っている場合は先に取消し、")
    print("     成行売りを手動発注してから order.py result で約定を記録してください。")
    return 0


def cmd_log(a):
    state = load_state(a.state)
    now, today = _clock(a)
    rows = [r for r in state.get("orders", []) if a.all or rec_day(r) == today]
    if not rows:
        print("%s記録された判断はありません。" % ("" if a.all else "本日"))
        return 1
    for r in rows:
        extra = (" ID:" + r["broker_order_id"]) if r.get("broker_order_id") else ""
        reply = (' 返答:"%s"' % r["reply"]) if r.get("reply") and r["status"] in ("approved", "declined") else ""
        loss = (" 最大損失:%s" % _money(r["max_loss"])) if r.get("max_loss") is not None and r["status"] == "placed" else ""
        idx = ("#%s" % r["index"]) if r.get("index") is not None else "  "
        print("%s  %s %-9s %s%s%s%s" % (fmt_iso_jst_et(r.get("at")), idx, r.get("status"), r.get("plain"), reply, loss, extra))
    placed = sum(1 for r in rows if r.get("status") == "placed")
    print("%sの発注記録: %d件" % ("累計" if a.all else "本日", placed))
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="手動発注チケットと承認（yes）管理ツール（order）。自動発注は行いません。")
    sub = ap.add_subparsers(dest="cmd")

    def clock(p):
        p.add_argument("--now", help="現在時刻として扱うニューヨーク時間（例：\"2026-10-19 10:15\"）")
        p.add_argument("--today", help="基準日 YYYY-MM-DD（既定：ニューヨークの本日）")

    def common(p):
        p.add_argument("--orders", default="trader/orders.json")
        p.add_argument("--config", default="trader/config.json")
        p.add_argument("--risk", default="trader/state/risk.json")
        p.add_argument("--state", default="trader/state/broker.json")
        clock(p)

    p = sub.add_parser("show", help="注文チケットを表示する")
    common(p)
    p.add_argument("--index", type=int)
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("approve", help="1件の注文に対する明示的な yes を記録する")
    common(p)
    p.add_argument("--index", type=int, required=True)
    p.add_argument("--reply", required=True, help="ユーザーの返答を一字一句そのまま指定")
    p = sub.add_parser("decline", help="1件の注文に対する明示的な no を記録する")
    common(p)
    p.add_argument("--index", type=int, required=True)
    p.add_argument("--reply", required=True, help="ユーザーの返答を一字一句そのまま指定")
    p = sub.add_parser("result", help="手動発注後の結果を記録する")
    common(p)
    p.add_argument("--index", type=int, required=True)
    p.add_argument("--status", required=True, choices=["placed", "denied", "failed"])
    p.add_argument("--broker-id")
    p.add_argument("--note")
    p.add_argument("--filled-qty")
    p.add_argument("--filled-price")
    p.add_argument("--portfolio", default="trader/portfolio.json")
    p = sub.add_parser("fill", help="約定内容を trader/portfolio.json に記録する")
    p.add_argument("--symbol", required=True)
    p.add_argument("--side", required=True, choices=["buy", "sell"])
    p.add_argument("--qty", required=True)
    p.add_argument("--price", required=True)
    p.add_argument("--date", help="約定日 YYYY-MM-DD（既定：ニューヨークの本日）")
    p.add_argument("--now")
    p.add_argument("--portfolio", default="trader/portfolio.json")
    p.add_argument("--config", default="trader/config.json")
    p.add_argument("--state", default="trader/state/broker.json")
    p = sub.add_parser("flatten", help="flat_by までに保有ポジションを閉じる売りチケットを作成する")
    p.add_argument("--symbol", required=True)
    p.add_argument("--qty", help="証券口座で保有している株数（既定：trader/portfolio.json から取得）")
    p.add_argument("--orders", default="trader/orders.json", help="チケットの出力先ファイル")
    p.add_argument("--portfolio", default="trader/portfolio.json")
    p.add_argument("--plan", default="trader/plan.json")
    p.add_argument("--config", default="trader/config.json")
    clock(p)
    p = sub.add_parser("log", help="本日の判断・発注履歴を表示する")
    p.add_argument("--state", default="trader/state/broker.json")
    clock(p)
    p.add_argument("--all", action="store_true")
    a = ap.parse_args(argv)
    if not a.cmd:
        ap.print_help()
        return 1
    try:
        return {"show": cmd_show, "approve": cmd_approve, "decline": cmd_decline, "result": cmd_result,
                "fill": cmd_fill, "flatten": cmd_flatten, "log": cmd_log}[a.cmd](a)
    except TicketError as e:
        print("order.py: %s" % e, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
