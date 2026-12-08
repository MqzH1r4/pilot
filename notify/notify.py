#!/usr/bin/env python3
"""Pilot macOS バックグラウンド通知ツール（launchd + Notification Center）。

Antigravity やターミナルを閉じていても、macOS の launchd を使って
congress / watch / catalyst を定期実行し、新着やアラート発火時だけ
macOS 通知センターに通知を送ります。標準ライブラリのみで動作します。
"""

import argparse
import datetime as _dt
import json
import os
import plistlib
import subprocess
import sys

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LAUNCH_AGENTS_DIR = os.path.expanduser("~/Library/LaunchAgents")
LABEL_PREFIX = "com.pilot.notify."
LOG_DIR = os.path.join(REPO_ROOT, "trader", "logs")

TARGETS = {
    "congress": {
        "script": os.path.join(REPO_ROOT, "congress", "congress.py"),
        "base_args": ["new", "--json"],
        "default_interval": 3600,
        "title": "Pilot 議会議員開示（congress）",
    },
    "watch": {
        "script": os.path.join(REPO_ROOT, "watch", "watch.py"),
        "base_args": ["check", "--json"],
        "default_interval": 60,
        "title": "Pilot 価格アラート（watch）",
    },
    "catalyst": {
        "script": os.path.join(REPO_ROOT, "catalyst", "catalyst.py"),
        "base_args": ["--json"],
        "default_interval": 900,
        "title": "Pilot 速報ニュース（catalyst）",
    },
}


class NotifyError(Exception):
    pass


def _require_macos():
    if sys.platform != "darwin":
        raise NotifyError("この機能は macOS（darwin）専用です。")


def _sanitize_name(name):
    cleaned = "".join(ch if (ch.isalnum() or ch in "-_") else "-" for ch in name.strip().lower())
    cleaned = cleaned.strip("-_")
    if not cleaned:
        raise NotifyError("ジョブ名には英数字・ハイフン・アンダースコアを使用してください。")
    return cleaned


def _plist_path(job_name):
    return os.path.join(LAUNCH_AGENTS_DIR, "%s%s.plist" % (LABEL_PREFIX, job_name))


def _label(job_name):
    return "%s%s" % (LABEL_PREFIX, job_name)


def _split_argv(argv):
    raw = list(sys.argv[1:] if argv is None else argv)
    if "--" in raw:
        idx = raw.index("--")
        return raw[:idx], raw[idx + 1:]
    return raw, []


def _truncate(text, limit=180):
    text = " ".join(str(text or "").split())
    if len(text) <= limit:
        return text
    return text[: limit - 1] + "…"


def send_macos_notification(title, message, subtitle="", sound="Glass"):
    _require_macos()
    script = (
        "on run argv\n"
        "  set t to item 1 of argv\n"
        "  set s to item 2 of argv\n"
        "  set m to item 3 of argv\n"
        "  set snd to item 4 of argv\n"
        "  if s is not \"\" then\n"
        "    if snd is not \"\" then\n"
        "      display notification m with title t subtitle s sound name snd\n"
        "    else\n"
        "      display notification m with title t subtitle s\n"
        "    end if\n"
        "  else\n"
        "    if snd is not \"\" then\n"
        "      display notification m with title t sound name snd\n"
        "    else\n"
        "      display notification m with title t\n"
        "    end if\n"
        "  end if\n"
        "end run\n"
    )
    proc = subprocess.run(
        ["osascript", "-e", script, title, subtitle, message, sound or ""],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise NotifyError("macOS 通知の送信に失敗しました: %s" % (proc.stderr.strip() or proc.stdout.strip()))


def _append_log(job_name, text):
    os.makedirs(LOG_DIR, exist_ok=True)
    path = os.path.join(LOG_DIR, "notify-%s.log" % job_name)
    stamp = _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with open(path, "a", encoding="utf-8") as fh:
        fh.write("[%s] %s\n" % (stamp, text))


def _format_congress(data):
    fresh = data.get("new") or []
    if not fresh:
        return []
    out = []
    for item in fresh[:3]:
        name = item.get("name") or "議員"
        district = item.get("district") or ""
        filed = item.get("filed") or ""
        doc_id = item.get("doc_id") or ""
        sub = "%s%s" % (name, ("（%s）" % district) if district else "")
        body = "新しい開示（PTR）が公開されました（提出日 %s / 文書 %s）。" % (filed, doc_id)
        out.append((TARGETS["congress"]["title"], sub, body))
    if len(fresh) > 3:
        out.append((
            TARGETS["congress"]["title"],
            "他 %d 件の新着開示" % (len(fresh) - 3),
            "詳細は Antigravity で congress を実行して確認してください。",
        ))
    return out


def _format_watch(data):
    rings = data.get("rings") or []
    if not rings:
        return []
    out = []
    for r in rings[:3]:
        sym = r.get("symbol") or ""
        msg = _truncate(r.get("message") or "アラート条件に到達しました。")
        out.append((TARGETS["watch"]["title"], sym, msg))
    if len(rings) > 3:
        out.append((
            TARGETS["watch"]["title"],
            "他 %d 件のアラート" % (len(rings) - 3),
            "詳細は Antigravity で watch を確認してください。",
        ))
    return out


def _format_catalyst(data):
    items = [i for i in (data.get("items") or []) if i.get("new")]
    if not items:
        return []
    out = []
    for item in items[:3]:
        tickers = ", ".join(item.get("tickers") or [])
        title = _truncate(item.get("title") or "新着ニュース")
        source = item.get("source") or ""
        sub = "%s%s" % (tickers, (" [%s]" % source) if source else "")
        out.append((TARGETS["catalyst"]["title"], sub, title))
    if len(items) > 3:
        out.append((
            TARGETS["catalyst"]["title"],
            "他 %d 件の新着ニュース" % (len(items) - 3),
            "詳細は Antigravity で catalyst を確認してください。",
        ))
    return out


FORMATTERS = {
    "congress": _format_congress,
    "watch": _format_watch,
    "catalyst": _format_catalyst,
}


def cmd_test(args):
    send_macos_notification(
        "Pilot 通知テスト",
        "Antigravity を閉じていても、このように macOS 通知が届きます。",
        subtitle="macOS 通知センター連携",
        sound=args.sound,
    )
    print("テスト通知を送信しました。通知が表示されない場合は「システム設定 > 通知 > スクリプトエディタ」を確認してください。")
    return 0


def cmd_run(args, extra):
    spec = TARGETS[args.target]
    cmd = [sys.executable, spec["script"]] + list(spec["base_args"]) + list(extra)
    if args.dry_run and args.target in ("congress", "catalyst") and "--dry-run" not in cmd:
        cmd.append("--dry-run")
    if args.dry_run and args.target == "watch" and "--no-write" not in cmd:
        cmd.append("--no-write")

    proc = subprocess.run(cmd, cwd=REPO_ROOT, capture_output=True, text=True)
    if proc.returncode not in (0, 1):
        err = (proc.stderr or proc.stdout or "").strip()
        _append_log(args.name or args.target, "ERROR rc=%d: %s" % (proc.returncode, err))
        if err:
            print(err, file=sys.stderr)
        return proc.returncode

    if proc.returncode == 1:
        return 0

    try:
        data = json.loads(proc.stdout)
    except ValueError as exc:
        _append_log(args.name or args.target, "JSON_PARSE_ERROR: %s" % exc)
        print("JSON 解析に失敗しました: %s" % exc, file=sys.stderr)
        return 2

    notifications = FORMATTERS[args.target](data)
    if not notifications:
        return 0

    job_label = args.name or args.target
    for title, sub, body in notifications:
        _append_log(job_label, "NOTIFY %s | %s | %s" % (title, sub, body))
        if args.dry_run:
            print("[DRY-RUN] %s | %s | %s" % (title, sub, body))
        else:
            send_macos_notification(title, body, subtitle=sub, sound=args.sound)
    return 0


def _launchctl_domain():
    return "gui/%d" % os.getuid()


def _is_loaded(label):
    proc = subprocess.run(
        ["launchctl", "print", "%s/%s" % (_launchctl_domain(), label)],
        capture_output=True,
        text=True,
    )
    return proc.returncode == 0


def cmd_install(args, extra):
    _require_macos()
    spec = TARGETS[args.target]
    job_name = _sanitize_name(args.name or args.target)
    interval = args.every if args.every is not None else spec["default_interval"]
    if interval < 15:
        raise NotifyError("チェック間隔（--every）は 15 秒以上を指定してください。")

    prog_args = [sys.executable, os.path.abspath(__file__), "run", args.target, "--name", job_name]
    if args.sound != "Glass":
        prog_args += ["--sound", args.sound]
    if extra:
        prog_args += ["--"] + list(extra)

    os.makedirs(LAUNCH_AGENTS_DIR, exist_ok=True)
    os.makedirs(LOG_DIR, exist_ok=True)
    plist_file = _plist_path(job_name)
    label = _label(job_name)
    launchd_log = os.path.join(LOG_DIR, "launchd-%s.log" % job_name)

    plist_data = {
        "Label": label,
        "ProgramArguments": prog_args,
        "WorkingDirectory": REPO_ROOT,
        "StartInterval": int(interval),
        "RunAtLoad": True,
        "StandardOutPath": launchd_log,
        "StandardErrorPath": launchd_log,
        "EnvironmentVariables": {
            "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
        },
    }

    with open(plist_file, "wb") as fh:
        plistlib.dump(plist_data, fh)

    domain = _launchctl_domain()
    subprocess.run(["launchctl", "bootout", domain, plist_file], capture_output=True, text=True)
    proc = subprocess.run(["launchctl", "bootstrap", domain, plist_file], capture_output=True, text=True)
    if proc.returncode != 0:
        raise NotifyError("launchctl bootstrap に失敗しました: %s" % (proc.stderr.strip() or proc.stdout.strip()))

    print("macOS バックグラウンド通知を登録しました。")
    print("  ジョブ名 : %s" % job_name)
    print("  対象     : %s" % args.target)
    print("  実行間隔 : %d 秒ごと" % interval)
    if extra:
        print("  追加引数 : %s" % " ".join(extra))
    print("  設定場所 : %s" % plist_file)
    print("  ログ場所 : %s" % os.path.join(LOG_DIR, "notify-%s.log" % job_name))
    return 0


def cmd_list(_args):
    _require_macos()
    if not os.path.isdir(LAUNCH_AGENTS_DIR):
        print("登録されている Pilot 通知ジョブはありません。")
        return 1

    files = sorted(
        f for f in os.listdir(LAUNCH_AGENTS_DIR)
        if f.startswith(LABEL_PREFIX) and f.endswith(".plist")
    )
    if not files:
        print("登録されている Pilot 通知ジョブはありません。")
        return 1

    for fname in files:
        path = os.path.join(LAUNCH_AGENTS_DIR, fname)
        try:
            with open(path, "rb") as fh:
                data = plistlib.load(fh)
        except Exception:
            data = {}
        label = data.get("Label") or fname[:-6]
        job_name = label[len(LABEL_PREFIX):] if label.startswith(LABEL_PREFIX) else label
        interval = data.get("StartInterval")
        prog = data.get("ProgramArguments") or []
        status = "稼働中" if _is_loaded(label) else "停止中"
        extra_str = ""
        if "--" in prog:
            extra_str = "  args: " + " ".join(prog[prog.index("--") + 1:])
        target = prog[3] if len(prog) > 3 else "?"
        print("%-20s [%s] target=%-9s every=%ss%s" % (job_name, status, target, interval, extra_str))
    return 0


def cmd_remove(args):
    _require_macos()
    if args.all:
        if not os.path.isdir(LAUNCH_AGENTS_DIR):
            print("削除対象のジョブはありません。")
            return 0
        files = sorted(
            f for f in os.listdir(LAUNCH_AGENTS_DIR)
            if f.startswith(LABEL_PREFIX) and f.endswith(".plist")
        )
        if not files:
            print("削除対象のジョブはありません。")
            return 0
        domain = _launchctl_domain()
        for fname in files:
            path = os.path.join(LAUNCH_AGENTS_DIR, fname)
            subprocess.run(["launchctl", "bootout", domain, path], capture_output=True, text=True)
            os.remove(path)
            print("削除しました: %s" % fname)
        return 0

    if not args.name:
        raise NotifyError("削除するジョブ名を指定するか、--all を指定してください。")
    job_name = _sanitize_name(args.name)
    plist_file = _plist_path(job_name)
    if not os.path.isfile(plist_file):
        raise NotifyError("ジョブ %s は見つかりませんでした（%s）。" % (job_name, plist_file))
    subprocess.run(["launchctl", "bootout", _launchctl_domain(), plist_file], capture_output=True, text=True)
    os.remove(plist_file)
    print("macOS バックグラウンド通知ジョブ '%s' を停止・削除しました。" % job_name)
    return 0


def build_parser():
    ap = argparse.ArgumentParser(description="Pilot macOS バックグラウンド通知ツール（launchd）")
    sub = ap.add_subparsers(dest="cmd")

    p = sub.add_parser("test", help="macOS 通知センターにテスト通知を送信する")
    p.add_argument("--sound", default="Glass", help="通知音（空文字で無音）")

    p = sub.add_parser("run", help="対象ツールを1回実行し、新着・発火があれば macOS 通知を送る")
    p.add_argument("target", choices=sorted(TARGETS.keys()))
    p.add_argument("--name", help="ログ記録用のジョブ名")
    p.add_argument("--sound", default="Glass", help="通知音（空文字で無音）")
    p.add_argument("--dry-run", action="store_true", help="通知送信や状態更新を行わず結果だけ表示する")

    p = sub.add_parser("install", help="macOS launchd に定期チェックジョブを登録する")
    p.add_argument("target", choices=sorted(TARGETS.keys()))
    p.add_argument("--name", help="ジョブ名（省略時は対象ツール名）")
    p.add_argument("--every", type=int, help="実行間隔（秒）。省略時は対象ごとの既定値")
    p.add_argument("--sound", default="Glass", help="通知音（空文字で無音）")

    sub.add_parser("list", help="登録済みの Pilot 通知ジョブを一覧表示する")

    p = sub.add_parser("remove", help="登録済みの Pilot 通知ジョブを停止・削除する")
    p.add_argument("name", nargs="?", help="削除するジョブ名")
    p.add_argument("--all", action="store_true", help="すべての Pilot 通知ジョブを削除する")

    return ap


def main(argv=None):
    ap = build_parser()
    main_argv, extra = _split_argv(argv)
    args = ap.parse_args(main_argv)
    if not args.cmd:
        ap.print_help()
        return 2
    try:
        if args.cmd == "run":
            return cmd_run(args, extra)
        if args.cmd == "install":
            return cmd_install(args, extra)
        handlers = {
            "test": cmd_test,
            "list": cmd_list,
            "remove": cmd_remove,
        }
        return handlers[args.cmd](args)
    except NotifyError as exc:
        print("notify: %s" % exc, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
