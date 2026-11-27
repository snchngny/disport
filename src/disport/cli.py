from __future__ import annotations

import argparse
import json
import sys
import threading
import time

from . import __version__
from .backend import Failure
from .standalone import StandaloneBackend as Backend


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise Failure("invalid-argument", "引数を確認してください: " + message)


def parser():
    p = Parser(prog="disport", description="disport CLI/TUI（省略時は選択式TUI）")
    p.add_argument("--version", action="version", version=__version__)
    p.add_argument("--json", action="store_true", help="結果をJSONで表示")
    subs = p.add_subparsers(dest="command")
    subs.add_parser("sessions", help="受信セッションの状態一覧")
    subs.add_parser("disconnect", help="このCLIが起動した受信だけを切断。共有ホストは停止しません")
    subs.add_parser("tui", help="選択式画面を開く")
    update = subs.add_parser("update", help="このrepoの最新stable Releaseを確認・適用")
    update.add_argument("action", choices=["check", "apply"])
    update.add_argument("--expected-version", help="確認したstable versionだけを適用")
    agent = subs.add_parser("agent", help="Mac作業エージェントの管理。映像共有とは別権限")
    agents = agent.add_subparsers(dest="action", required=True)
    agents.add_parser("status", help="部品・認証ストアの準備状態")
    agents.add_parser("configure", help="このPCへの実行権限用キーをOS認証ストアに作成")
    agents.add_parser("copy-key", help="接続用キーを手元のクリップボードへコピー。接続相手の非表示入力だけに貼付")
    agents.add_parser("prepare-executor", help="Mac作業用の公式Codex executor部品を準備")
    agents.add_parser("executor-status", help="Mac作業エージェントの状態")
    agents.add_parser("start", help="設定済みのMac作業エージェントを起動")
    agents.add_parser("stop", help="このdisportのMac作業エージェントを停止")
    agents.add_parser("serve-executor", help="Mac作業エージェントの監督プロセス（内部用）")
    setup = agents.add_parser("configure-executor", help="Windows接続用トークンのハッシュとLAN待受を登録")
    setup.add_argument("--bind", required=True)
    setup.add_argument("--token-sha256", required=True)
    workspace = subs.add_parser("workspace", help="iMacのフォルダーをWindowsのCodexで操作")
    workspaces = workspace.add_subparsers(dest="action", required=True)
    workspaces.add_parser("profiles", help="登録済みWindows CLIサーバー")
    workspaces.add_parser("sessions", help="このMacで作成した作業端末の記録")
    for name in ("attach", "stop"):
        workspaces.add_parser(name).add_argument("session")
    enrollment = workspaces.add_parser("import-host", help="初回のみ：承認済み接続からWindowsの認証をOSストアへ受取")
    enrollment.add_argument("--profile", default="windows")
    enrollment.add_argument("--nonce", required=True)
    for name in ("open", "run", "health", "install-shell"):
        action = workspaces.add_parser(name)
        action.add_argument("--profile", default="windows")
        if name in ("open", "run"):
            action.add_argument("--cwd", "--cd", "-C", default=None, dest="directory")
    serve = agents.add_parser("serve", help="前面で実行エージェントを起動。Ctrl+Cで終了")
    serve.add_argument("--bind", required=True, help="このPCのLAN IPv4。全インターフェース待受はしません")
    serve.add_argument("--port", type=int, default=54020)
    serve.add_argument("--directory", required=True, help="初期作業フォルダー。アクセス制限ではありません")
    pair = subs.add_parser("pair", help="相手の専用共有ホストとペアリング")
    pair.add_argument("target")
    subs.add_parser("status", help="専用共有ホストの状態")
    subs.add_parser("doctor", help="前提診断。映像・入力の検証とは別")
    subs.add_parser("diagnostics", help="専用共有ログから権限・エンコーダーの既知エラーを確認")
    displays = subs.add_parser("displays", help="共有する既存画面を選択。OS解像度は変更しません")
    ds = displays.add_subparsers(dest="action", required=True)
    ds.add_parser("list")
    ds.add_parser("select").add_argument("id")
    subs.add_parser("logs", help="disportの操作ログ（引数や秘密は記録しません）")
    runtime = subs.add_parser("runtime", help="専用OSS部品の状態を確認")
    runtime.add_argument("path", nargs="?")
    host = subs.add_parser("host", help="専用共有ホストを起動（OSログインセッションが必要）")
    host.add_argument("action", choices=["start"])
    sharing = subs.add_parser("sharing", help="自分の画面共有を開始/停止")
    sharing.add_argument("action", choices=["start", "stop"])
    devices = subs.add_parser("devices", help="登録・申請一覧、正確な申請IDの承認/拒否")
    devices.add_argument("action", choices=["list", "pending", "approve", "reject", "remove"])
    devices.add_argument("value", nargs="?")
    config = subs.add_parser("config", help="専用共有ホストの名前/ポート設定")
    config.add_argument("action", choices=["get", "set"])
    config.add_argument("key", choices=["name", "port"], nargs="?")
    config.add_argument("value", nargs="?")
    targets = subs.add_parser("targets", help="接続先の別名。認証情報は保存しません")
    ts = targets.add_subparsers(dest="action", required=True)
    ts.add_parser("list")
    add = ts.add_parser("add")
    add.add_argument("name")
    add.add_argument("host")
    remove = ts.add_parser("remove")
    remove.add_argument("name")
    profiles = subs.add_parser("profiles", help="受信画質のプリセット")
    ps = profiles.add_subparsers(dest="action", required=True)
    ps.add_parser("list")
    add = ps.add_parser("add")
    add.add_argument("name")
    add.add_argument("--resolution")
    add.add_argument("--fps", type=int)
    add.add_argument("--bitrate", type=int, help="Kbps")
    add.add_argument("--codec", choices=["auto", "H.264", "HEVC", "AV1"])
    add.add_argument("--decoder", choices=["auto", "hardware", "software"])
    add.add_argument("--window", choices=["windowed", "fullscreen", "borderless"])
    add.add_argument("--vsync", action=argparse.BooleanOptionalAction, default=None)
    add.add_argument("--pacing", action=argparse.BooleanOptionalAction, default=None)
    remove = ps.add_parser("remove")
    remove.add_argument("name")
    connect = subs.add_parser("connect", help="承認済みの相手から受信を開始")
    connect.add_argument("target")
    connect.add_argument("--profile")
    connect.add_argument("--dry-run", action="store_true", help="起動計画だけを表示")
    permissions = subs.add_parser("permissions", help="権限の案内・OS設定画面を開く")
    permissions.add_argument("--open", choices=["screen", "input", "firewall"])
    wake = subs.add_parser("wake", help="明示したMACへWoLを送信。起動成功とは別")
    wake.add_argument("mac")
    wake.add_argument("--broadcast", required=True)
    return p


def parse(argv):
    argv = list(argv)
    # JSON works before or after subcommands; no opaque pass-through arguments.
    as_json = "--json" in argv
    argv = [item for item in argv if item != "--json"]
    args = parser().parse_args(argv)
    args.json = as_json
    if args.command == "devices":
        needs_value = args.action in {"approve", "reject", "remove"}
        if needs_value != bool(args.value):
            raise Failure("invalid-argument", "承認・拒否・削除だけに正確なIDを1つ指定してください")
        if args.value and (len(args.value) > 128 or any(ord(c) < 32 for c in args.value)):
            raise Failure("invalid-argument", "IDが不正です")
    if args.command == "config":
        if args.action == "get" and (args.key or args.value):
            raise Failure("invalid-argument", "config get に追加引数は不要です")
        if args.action == "set" and (not args.key or args.value is None):
            raise Failure("invalid-argument", "config set name/port 値 を指定してください")
    return args


def perform(backend, args, cancel=None):
    start = time.monotonic()
    try:
        data = backend.execute(args, cancel=cancel)
        result = {"version": 1, "ok": True, "data": data}
    except Failure as error:
        result = {"version": 1, "ok": False, "code": error.code, "error": str(error)}
    try:
        backend.store.event(args.command, "ok" if result["ok"] else result["code"], time.monotonic() - start)
    except (OSError, TimeoutError):
        result["logging"] = "unavailable"
    return result


def main(argv=None):
    if hasattr(sys.stdout, "reconfigure") and not sys.stdout.isatty():
        sys.stdout.reconfigure(encoding="utf-8")
    raw = list(sys.argv[1:] if argv is None else argv)
    backend = Backend()
    try:
        args = parse(raw)
        if args.command == "workspace" and args.action == "run":
            if args.json:
                raise Failure("invalid-argument", "workspace run は対話用です。JSON出力と同時には使えません")
            from .workspace import run
            from pathlib import Path
            return run(backend.project_root, args.profile, args.directory or str(Path.cwd()))
        if args.command == "workspace" and args.action in ("attach", "stop"):
            from .workspace import session_action
            return session_action(backend.project_root, args.action, args.session)
        if args.command == "agent" and args.action == "serve-executor":
            from .executor import serve
            return serve(backend.project_root)
        if args.command == "agent" and args.action == "serve":
            if args.json:
                raise Failure("invalid-argument", "agent serve はJSONの一発処理ではありません")
            from .agent import serve
            print("実行エージェントを起動します（Ctrl+Cで終了）。映像共有とは別の実行権限です", flush=True)
            return serve(backend.project_root, backend.platform, args.bind, args.port, args.directory)
        if args.command in {None, "tui"}:
            from .tui import DisportApp
            DisportApp(backend).run()
            return 0
        result = perform(backend, args)
        if args.command == "connect" and not args.dry_run and result["ok"] and getattr(backend, "viewer", None):
            if not args.json:
                print(json.dumps(result, ensure_ascii=False), flush=True)
            code = backend.viewer.wait()
            backend.stop_viewer()
            result = {"version": 1, "ok": code == 0, "data": {"viewer_exit": code, "connection": "not_verified"}}
            if code:
                result.update(code="viewer-failed", error="受信部品が失敗して終了しました")
    except Failure as error:
        result = {"version": 1, "ok": False, "code": error.code, "error": str(error)}
    except KeyboardInterrupt:
        if backend.viewer:
            try:
                backend.stop_viewer()
            except Failure:
                pass  # Keep the receipt for explicit state inspection and disconnect.
        result = {"version": 1, "ok": False, "code": "cancelled", "error": "操作を取り消しました。接続記録が残る場合は状態確認後にdisconnectしてください"}
    except OSError:
        result = {"version": 1, "ok": False, "code": "io-failed", "error": "ファイルまたはOS操作を完了できませんでした"}
    print(json.dumps(result, ensure_ascii=False, indent=None if "--json" in raw else 2))
    return 0 if result["ok"] else (2 if result["code"] == "invalid-argument" else 1)
