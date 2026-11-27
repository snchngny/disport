"""Textual owns terminal rendering; the same backend serves CLI and TUI."""
from __future__ import annotations

import asyncio
import json
import shlex
import threading

from rich.text import Text
from textual import on
from textual.app import App, ComposeResult, SystemCommand
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Footer, Header, Input, Label, OptionList, RichLog, Select, Static

from .backend import Failure
from .standalone import StandaloneBackend as Backend
from .cli import parse, perform


class Form(ModalScreen):
    DEFAULT_CSS = """
    Form { align: center middle; }
    Form > VerticalScroll { width: 76; max-width: 95%; height: auto; max-height: 90%;
        border: round $accent; background: $surface; padding: 1 2; }
    Form Input { margin-bottom: 1; }
    Form Horizontal { height: 3; }
    Form Button { margin-right: 1; }
    """
    BINDINGS = [("escape", "cancel", "戻る")]

    def __init__(self, title, fields, message=""):
        super().__init__()
        self.form_title, self.fields, self.message = title, fields, message

    def compose(self) -> ComposeResult:
        with VerticalScroll():
            yield Label(self.form_title)
            if self.message:
                yield Static(self.message, markup=False)
            for index, (name, label, value) in enumerate(self.fields):
                yield Label(label)
                if isinstance(value, list):
                    yield Select([(label, item) for label, item in value], value=value[0][1],
                                 allow_blank=False, id=f"field-{index}")
                else:
                    yield Input(value=value, password=name == "pin", id=f"field-{index}")
            with Horizontal():
                yield Button("実行", id="submit", variant="primary")
                yield Button("戻る", id="cancel")

    def on_mount(self):
        if not self.fields or all(isinstance(value, list) for _, _, value in self.fields):
            self.query_one("#submit", Button).focus()

    @on(Button.Pressed)
    def button(self, event):
        event.stop()
        if event.button.id == "submit":
                self.dismiss({name: self.query_one(f"#field-{index}").value
                          for index, (name, _, _) in enumerate(self.fields)})
        else:
            self.dismiss(None)

    def action_cancel(self):
        self.dismiss(None)


class PermissionScreen(ModalScreen):
    DEFAULT_CSS = """
    PermissionScreen { align: center middle; }
    PermissionScreen > VerticalScroll { width: 86; max-width: 95%; height: auto;
        max-height: 90%; padding: 1 2; border: round $accent; background: $surface; }
    PermissionScreen Button { width: 100%; margin-top: 1; }
    """
    BINDINGS = [("escape", "close", "戻る")]

    def __init__(self, info):
        super().__init__()
        self.info = info

    def compose(self):
        with VerticalScroll():
            yield Label("権限設定 — " + self.info["platform"])
            yield Static("\n\n".join(self.info["steps"]), markup=False)
            yield Static("\n設定画面を開いても許可済みにはなりません。OSの確認は本人が行います。", markup=False)
            labels = {"screen": "画面収録の設定を開く", "input": "アクセシビリティの設定を開く",
                      "firewall": "Windowsファイアウォールを開く"}
            for action in self.info["actions"]:
                yield Button(labels[action], id="permission-" + action)
            yield Button("戻る", id="close", variant="primary")

    @on(Button.Pressed)
    def button(self, event):
        event.stop()
        action = event.button.id
        self.dismiss(action.removeprefix("permission-") if action.startswith("permission-") else None)

    def action_close(self):
        self.dismiss(None)


HOME = [
    ("connect", "相手へ接続"),
    ("share", "画面共有"),
    ("workspace", "Macで作業"),
    ("targets", "接続先"),
    ("settings", "設定・診断"),
    ("updates", "更新"),
]

SECTIONS = {
    "share": [
        ("status", "共有の状態"),
        ("share-start", "自分の画面を共有"), ("share-stop", "自分の共有を停止"),
        ("displays", "共有できる画面の一覧"), ("display-select", "共有する画面を選択"),
        ("pending", "接続申請を確認"),
        ("approve", "接続申請を承認"),
    ],
    "workspace": [
        ("workspace-open", "このフォルダーでCodexを開く"),
        ("executor-start", "Mac作業エージェントを起動"),
        ("executor-status", "Mac作業エージェントの状態"),
        ("executor-stop", "Mac作業エージェントを停止"),
    ],
    "targets": [
        ("targets-list", "保存した接続先"), ("devices", "登録済み端末"),
        ("target-add", "接続先の別名を保存"), ("pair", "相手とペアリング"),
    ],
    "settings": [
        ("profiles", "画質プリセット一覧"), ("profile-add", "画質プリセットを保存"),
        ("permissions", "権限設定の案内・OS画面"), ("doctor", "診断・対応機能"),
        ("sessions", "受信セッションの状態"), ("logs", "操作ログ"),
    ],
    "updates": [("update-check", "GitHub Releaseを確認"),
                ("update-apply", "確認したReleaseを適用")],
}

SECTION_LABELS = dict(HOME)
SECTION_ORDER = tuple(SECTIONS)
# Test and command helpers use this route map instead of assuming that every
# operation occupies a row in the home OptionList.
MENU = {action: (section, index) for section, actions in SECTIONS.items()
        for index, (action, _) in enumerate(actions)}
MENU["connect"] = ("home", 0)
MENU["disconnect"] = ("shortcut", "d")

ACTION_LABELS = {action: label for action, label in HOME}
ACTION_LABELS.update({action: label for actions in SECTIONS.values() for action, label in actions})


class DisportApp(App):
    TITLE = "disport"
    SUB_TITLE = "通常は端末内、映像・OS設定だけ別ウィンドウ"
    CSS = """
    Screen { background: $background; }
    #body { height: 1fr; }
    #menu { width: 38; min-width: 26; border: round $accent; }
    #panel { width: 1fr; padding: 0 1; }
    #result { height: 1fr; border: round $primary; }
    #command { height: auto; min-height: 3; padding: 1; background: $surface; }
    #notice { height: auto; min-height: 2; }
    """
    BINDINGS = [("q", "quit", "終了"), ("ctrl+c", "quit", "終了"),
                ("f5", "refresh", "状態更新"), ("escape", "back", "戻る"),
                ("c", "quick_connect", "接続"), ("d", "quick_disconnect", "切断"),
                ("m", "quick_workspace", "Mac作業"), ("u", "quick_update", "更新確認")]

    def __init__(self, backend=None):
        super().__init__()
        self.backend = backend or Backend()
        self.busy = False
        self.cancel = threading.Event()
        self.quitting = False
        self.section = "home"
        self.visible_actions = [action for action, _ in HOME]
        self.update_preview = None
        self.restart_required = False

    def compose(self):
        yield Header(show_clock=True)
        yield Static("↑↓とEnterで選択 · c 接続 · d 切断 · m Mac作業 · u 更新確認 · Ctrl+P コマンド検索", id="notice")
        yield Static("本体: 確認中 / 受信: このTUIで未起動", id="state", markup=False)
        with Horizontal(id="body"):
            yield OptionList(*(label for _, label in HOME), id="menu")
            with Vertical(id="panel"):
                yield Static("disport doctor", id="command", markup=False)
                yield RichLog(id="result", wrap=True, markup=False, max_lines=300)
        yield Footer()

    def get_system_commands(self, screen):
        yield from super().get_system_commands(screen)
        for action, label in ACTION_LABELS.items():
            if action in SECTIONS:
                continue
            yield SystemCommand(label, "disportの操作", lambda action=action: self.open_action(action))
        yield SystemCommand("受信を切断", "自分が開始した受信だけを終了", self.action_quick_disconnect)

    def on_mount(self):
        self.query_one("#menu").focus()
        self.dispatch(["doctor"])
        self.set_interval(1, self.check_viewer)

    def check_viewer(self):
        viewer = self.backend.viewer
        if viewer and viewer.poll() is not None:
            self.query_one("#result", RichLog).write(Text("受信プロセスが終了しました。終了コード: " + str(viewer.returncode)))
            self.backend.viewer = None

    def action_focus_menu(self):
        self.query_one("#menu").focus()

    def set_section(self, section):
        self.section = section
        menu = self.query_one("#menu", OptionList)
        if section == "home":
            self.visible_actions = [action for action, _ in HOME]
            menu.set_options([label for _, label in HOME])
            self.query_one("#command", Static).update("disport")
        else:
            actions = SECTIONS[section]
            self.visible_actions = ["__back__", *(action for action, _ in actions)]
            menu.set_options(["← 戻る", *(label for _, label in actions)])
            self.query_one("#command", Static).update(f"disport / {SECTION_LABELS[section]}")
        menu.highlighted = 0
        menu.focus()

    def action_back(self):
        if self.section != "home":
            self.set_section("home")
        else:
            self.action_focus_menu()

    def action_quick_connect(self):
        if self.screen is self.screen_stack[0]:
            self.open_action("connect")

    def action_quick_disconnect(self):
        if self.screen is self.screen_stack[0]:
            self.dispatch(["disconnect"])

    def action_quick_workspace(self):
        if self.screen is self.screen_stack[0]:
            self.set_section("workspace")
            self.open_action("workspace-open")

    def action_quick_update(self):
        if self.screen is self.screen_stack[0]:
            self.dispatch(["update", "check"])

    def action_refresh(self):
        self.dispatch(["status"])

    def dispatch(self, argv):
        if self.restart_required:
            self.query_one("#notice", Static).update("更新済みです。qで終了して、disportを起動し直してください")
            return
        if self.busy:
            self.query_one("#notice", Static).update("実行中です。完了まで待ってください。操作の自動再実行はしません")
            return
        self.busy = True
        if argv == ["update", "check"]:
            self.update_preview = None
        self.cancel.clear()
        self.query_one("#command", Static).update("disport " + shlex.join(argv))
        self.query_one("#notice", Static).update("実行中…（メニューは表示されたままです）")
        self.run_worker(self.execute_command(argv), exit_on_error=False)

    async def execute_command(self, argv):
        try:
            args = parse(argv)
            if args.command == "connect" and not args.dry_run:
                result = {"version": 1, "ok": True, "data": await asyncio.to_thread(
                    self.backend.start_viewer, args.target, args.profile, self.cancel)}
                self.backend.store.event("connect", "viewer-requested", 0)
            else:
                result = await asyncio.to_thread(perform, self.backend, args, self.cancel)
            if argv == ["update", "check"] and result.get("ok"):
                self.update_preview = result.get("data", {})
            text = json.dumps(result, ensure_ascii=False, indent=2)
            self.query_one("#result", RichLog).write(Text(text))
            if result["ok"]:
                data = result["data"]
                host = data.get("host", data.get("status", data))
                if isinstance(host, dict) and "running" in host:
                    self.query_one("#state", Static).update("自分の共有: " +
                        ("起動中" if host["running"] else "停止") + " / 登録端末: " + str(host.get("devices", "?")) +
                        " / 映像・入力の成功とは別の状態です")
            if argv[:2] == ["update", "apply"] and result.get("ok") and result["data"].get("restart_required"):
                self.restart_required = True
                self.query_one("#notice", Static).update("更新完了。qで終了して、disportを起動し直してください")
            else:
                self.query_one("#notice", Static).update("完了" if result["ok"] else "未完了 — 結果の案内を確認してください")
        except Failure as error:
            self.query_one("#result", RichLog).write(Text(f"{error.code}: {error}"))
            self.query_one("#notice", Static).update("未完了。自動再試行しません")
        except Exception:
            self.query_one("#result", RichLog).write(Text("内部エラー。秘密を含み得る例外本文は表示していません"))
            self.query_one("#notice", Static).update("未完了")
        finally:
            self.busy = False
            if self.quitting:
                await self.cleanup_owned_viewer()
                self.exit()

    def form(self, title, fields, build, message=""):
        def done(values):
            if values is not None:
                self.dispatch(build(values))
        self.push_screen(Form(title, fields, message), done)

    def open_action(self, action):
        if self.busy:
            return
        if action == "update-check":
            self.dispatch(["update", "check"])
            return
        if action == "update-apply":
            if not self.update_preview:
                self.query_one("#notice", Static).update("先にGitHub Releaseを確認してください")
                return
            preview = self.update_preview
            if not preview.get("update_available"):
                self.query_one("#notice", Static).update("利用できる新しいstable Releaseはありません")
                return
            if preview.get("git_managed"):
                self.query_one("#notice", Static).update("Git管理のソースはGitで更新してください")
                return
            version = preview["latest_version"]
            self.form("更新内容を確認", [], lambda _: ["update", "apply", "--expected-version", version],
                      f"{preview.get('current_version', '現在の版')} → {version}\n"
                      "設定・端末登録・鍵を保持して更新します。完了後はTUIを起動し直してください\n\n" +
                      str(preview.get("release_notes", "変更内容はReleaseページで確認できます"))[:6000])
            return
        self._open_existing_action(action)

    @on(OptionList.OptionSelected, "#menu")
    def selected(self, event):
        if self.busy:
            return
        if self.section == "home":
            action = self.visible_actions[event.option_index]
            if action in SECTIONS:
                self.set_section(action)
            else:
                self.open_action(action)
            return
        if event.option_index == 0:
            self.set_section("home")
            return
        action = self.visible_actions[event.option_index]
        self.open_action(action)

    def _open_existing_action(self, action):
        direct = {"status": ["status"], "targets-list": ["targets", "list"], "host": ["host", "start"], "share-start": ["sharing", "start"],
                  "devices": ["devices", "list"], "pending": ["devices", "pending"],
                  "sessions": ["sessions"], "profiles": ["profiles", "list"], "displays": ["displays", "list"], "doctor": ["doctor"], "logs": ["logs"],
                  "executor-start": ["agent", "start"], "executor-status": ["agent", "executor-status"]}
        if action in direct:
            self.dispatch(direct[action])
        elif action == "disconnect":
            self.dispatch(["disconnect"])
        elif action == "share-stop":
            self.form("自分の共有を停止しますか？", [], lambda _: ["sharing", "stop"],
                      "このPCへ接続中の相手も切断されます。RustDeskは変更しません")
        elif action == "approve":
            def approve(values):
                self.backend.approval_pin = values["pin"]
                return ["devices", "approve", values["id"]]
            self.form("申請を承認", [("id", "申請一覧に表示された正確なID", ""), ("pin", "相手が指定した4桁PIN（保存しません）", "")],
                      approve, "相手を確認した申請だけ承認してください")
        elif action == "pair":
            def pair(values):
                self.backend.pair_pin = values["pin"]
                return ["pair", values["target"]]
            self.form("相手とペアリング", [("target", "接続先の別名またはIP:ポート", ""),
                      ("pin", "相手でも承認する4桁PIN（保存しません）", "")], pair)
        elif action == "workspace-open":
            from pathlib import Path
            from .workspace import profiles
            available = [(name, name) for name in profiles(self.backend.project_root)]
            self.form("iMacの作業フォルダー", [("profile", "WindowsのCLIサーバー", available or "windows"),
                      ("directory", "このMac上のフォルダー", str(Path.home() / "Documents"))],
                      lambda v: ["workspace", "open", "--profile", v["profile"], "--cwd", v["directory"]],
                      "Mac作業エージェントを起動し、選択した場所でCodexを使うターミナルを開きます。\n"
                      "画面共有の接続状態とは別です。Windowsに同名フォルダーを作りません")
        elif action == "executor-stop":
            self.form("Mac作業エージェントを停止", [], lambda _: ["agent", "stop"],
                      "このエージェントに接続中のCLIのMac作業を中断します。映像共有とRustDeskは停止しません")
        elif action == "agent-status":
            self.dispatch(["agent", "status"])
        elif action == "agent-configure":
            self.form("このPCへのコマンド実行を準備", [], lambda _: ["agent", "configure"],
                      "映像共有とは別権限です。認証した相手は、このユーザーとしてファイル操作・コマンド実行できます。\n"
                      "キーをOSの認証ストアに保存します。待受は別ターミナルの agent serve で明示的に起動します")
        elif action == "agent-copy-key":
            self.form("接続用キーをコピー", [], lambda _: ["agent", "copy-key"],
                      "実行権限を渡す相手の非表示キー入力だけに貼り付けてください。\n"
                      "チャットへ送らないでください。コピー後はクリップボードを上書きしてください")
        elif action == "display-select":
            choices = [(f"{item['name']} ({item['width']}x{item['height']})", item["id"])
                       for item in self.backend.displays()]
            self.form("共有する画面", [("id", "画面", choices)],
                      lambda v: ["displays", "select", v["id"]],
                      "共有を停止してから選択してください。OSの解像度は変更しません")
        elif action == "target-add":
            self.form("接続先の別名", [("name", "別名（例: imac）", ""), ("host", "IP・ホスト名・端末ID", "")],
                      lambda v: ["targets", "add", v["name"], v["host"]])
        elif action == "profile-add":
            self.form("画質プリセット", [("name", "名前", "lan4k"), ("resolution", "受信解像度", "3840x2160"),
                      ("fps", "FPS", "30"), ("bitrate", "ビットレート Kbps", "35000")],
                      lambda v: ["profiles", "add", v["name"], "--resolution", v["resolution"],
                                 "--fps", v["fps"], "--bitrate", v["bitrate"], "--codec", "H.264",
                                 "--decoder", "hardware", "--window", "windowed"],
                      "対応する解像度・FPSは機器次第です。相手の画面設定は既存の共有ポリシーに従います")
        elif action == "connect":
            data = self.backend.store.load()
            names = ", ".join(data["targets"]) or "なし"
            profiles = ", ".join(data["profiles"]) or "なし"
            target_choices = [(name, name) for name in data["targets"]] or ""
            profile_names = sorted(data["profiles"], key=lambda name: (name != "lan1080", name != "lan4k", name))
            profile_choices = [(name, name) for name in profile_names] + [("Moonlightの既定値", "")]
            self.form("受信する相手", [("target", "接続先の別名/IP/端末ID", target_choices),
                      ("profile", "画質プリセット", profile_choices)],
                      lambda v: ["connect", v["target"]] + (["--profile", v["profile"]] if v["profile"] else []),
                      f"登録先: {names}\n画質: {profiles}\n相手の専用共有ホストと先にペアリングしてください。既存DeskPortは使いません")
        elif action == "permissions":
            self.push_screen(PermissionScreen(self.backend.permission_info()),
                             lambda kind: self.dispatch(["permissions", "--open", kind]) if kind else None)

    async def action_quit(self):
        if self.busy:
            self.quitting = True
            self.cancel.set()
            self.query_one("#notice", Static).update("子コマンドの終了を確認中…")
        else:
            await self.cleanup_owned_viewer()
            self.exit()

    async def cleanup_owned_viewer(self):
        if self.backend.viewer:
            try:
                await asyncio.to_thread(self.backend.stop_viewer)
            except Failure as error:
                self.query_one("#result", RichLog).write(Text(f"{error.code}: 切断を確認できません。接続記録を保持しました"))

    def on_unmount(self):
        self.cancel.set()
