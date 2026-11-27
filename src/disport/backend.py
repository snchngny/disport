"""Reuse DeskPort commands. Never read keys, reset peers, or automate OS consent."""
from __future__ import annotations

import ipaddress
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
from filelock import FileLock, Timeout

ROOT = Path(__file__).resolve().parents[2]
LIMIT = 1024 * 1024


class Failure(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def valid_name(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,47}", value):
        raise Failure("invalid-argument", "名前は英数字・ハイフン・下線で48文字までです")
    return value


def valid_host(value: str) -> str:
    value = value.strip()
    if not value or len(value) > 253 or value.startswith("-"):
        raise Failure("invalid-argument", "接続先はIP・ホスト名・登録済み端末IDで指定してください")
    if value.startswith("["):
        match = re.fullmatch(r"\[([0-9a-fA-F:]+)\](?::([0-9]{1,5}))?", value)
        try:
            if not match or ipaddress.ip_address(match[1]).version != 6:
                raise ValueError()
        except ValueError:
            raise Failure("invalid-argument", "IPv6の指定が不正です")
        port = match[2]
    else:
        try:
            address = ipaddress.ip_address(value)
            return f"[{address}]" if address.version == 6 else str(address)
        except ValueError:
            match = re.fullmatch(r"([A-Za-z0-9][A-Za-z0-9._-]*)(?::([0-9]{1,5}))?", value)
            if not match:
                raise Failure("invalid-argument", "IP・ホスト名[:ポート]で指定してください。URLやシェル記号は使えません")
            port = match[2]
    if port and not 1 <= int(port) <= 65535:
        raise Failure("invalid-argument", "ポートは1〜65535です")
    return value


def validate_profile(values: dict) -> dict:
    allowed = {"resolution", "fps", "bitrate", "codec", "decoder", "window", "pacing", "vsync"}
    if not isinstance(values, dict) or set(values) - allowed:
        raise Failure("invalid-config", "未知の画質設定があります")
    result = dict(values)
    if "resolution" in result:
        match = re.fullmatch(r"([1-9][0-9]{1,4})x([1-9][0-9]{1,4})", str(result["resolution"]))
        if not match or any(not 64 <= int(v) <= 16384 for v in match.groups()):
            raise Failure("invalid-argument", "解像度は64〜16384の幅x高さで指定してください")
    for key, maximum in (("fps", 240), ("bitrate", 300000)):
        if key in result and (type(result[key]) is not int or not 1 <= result[key] <= maximum):
            raise Failure("invalid-argument", f"{key} は1〜{maximum}の整数です")
    for key, choices in {
        "codec": {"auto", "H.264", "HEVC", "AV1"},
        "decoder": {"auto", "hardware", "software"},
        "window": {"windowed", "fullscreen", "borderless"},
    }.items():
        if key in result and result[key] not in choices:
            raise Failure("invalid-argument", f"{key} の値が不正です")
    if any(key in result and type(result[key]) is not bool for key in ("pacing", "vsync")):
        raise Failure("invalid-config", "pacing/vsync はtrue/falseです")
    return result


class Store:
    def __init__(self, directory: Path | None = None):
        self.directory = directory or Path(os.environ.get("DISPORT_HOME", os.environ.get("DESKPORT_CLI_HOME", ROOT / ".local")))
        self.path = self.directory / "config.json"
        self.lock = threading.Lock()

    def load(self) -> dict:
        if not self.path.exists():
            return {"schema": 1, "targets": {}, "profiles": {}}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8-sig"))
            if data.get("schema") != 1 or set(data) - {"schema", "runtime", "targets", "profiles"}:
                raise ValueError()
            for name, host in data["targets"].items():
                valid_name(name)
                valid_host(host)
            for name, profile in data["profiles"].items():
                valid_name(name)
                validate_profile(profile)
            return data
        except (ValueError, KeyError, TypeError, AttributeError):
            raise Failure("invalid-config", "CLI設定を読めません。既存DeskPortの設定には変更していません")

    def save(self, data: dict):
        self.directory.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix="config-", suffix=".tmp", dir=self.directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(data, stream, ensure_ascii=False, indent=2)
                stream.write("\n")
            os.replace(name, self.path)
        finally:
            Path(name).unlink(missing_ok=True)

    def update(self, function):
        self.directory.mkdir(parents=True, exist_ok=True)
        try:
            with self.lock, FileLock(self.directory / "config.lock", timeout=2):
                data = self.load()
                function(data)
                self.save(data)
        except Timeout:
            raise Failure("config-busy", "別のCLIが設定を保存中です")

    def event(self, command: str, code: str, elapsed: float):
        # Only fixed action names/codes and timing; no arguments or native output.
        self.directory.mkdir(parents=True, exist_ok=True)
        path = self.directory / "events.jsonl"
        with self.lock, FileLock(self.directory / "events.lock", timeout=2):
            if path.exists() and path.stat().st_size > 256 * 1024:
                os.replace(path, self.directory / "events.previous.jsonl")
            with path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps({"time": int(time.time()), "command": command,
                                         "code": code, "elapsed_ms": round(elapsed * 1000)}) + "\n")


class Runner:
    """Bounded output; timeout/cancel terminate and reap only our direct CLI child."""
    def run(self, argv: list[str], timeout=70, cancel: threading.Event | None = None) -> tuple[int, bytes]:
        output = bytearray()
        exceeded = threading.Event()
        try:
            child = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL, shell=False)
        except OSError:
            raise Failure("launch-failed", "DeskPortを起動できません。ランタイムの場所を確認してください")

        def drain():
            try:
                while True:
                    chunk = child.stdout.read(4096)
                    if not chunk:
                        return
                    if len(output) + len(chunk) <= LIMIT:
                        output.extend(chunk)
                    else:
                        exceeded.set()
            finally:
                child.stdout.close()

        reader = threading.Thread(target=drain, daemon=True)
        reader.start()
        deadline = time.monotonic() + timeout
        failure = None
        try:
            while child.poll() is None:
                if exceeded.is_set():
                    failure = Failure("output-limit", "ランタイムの応答が上限を超えました")
                    break
                if cancel and cancel.is_set():
                    failure = Failure("cancelled", "操作を取り消しました。状態を確認してから再実行してください")
                    break
                if time.monotonic() >= deadline:
                    failure = Failure("timeout", "応答待ちが終了しました。状態を確認してから再実行してください")
                    break
                time.sleep(.02)
        except BaseException:
            child.terminate()
            try:
                child.wait(timeout=3)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
            raise
        finally:
            if failure:
                child.terminate()
                try:
                    child.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait()
            reader.join(timeout=2)
        if failure:
            raise failure
        if reader.is_alive():
            raise Failure("child-stdio-open", "応答経路が閉じていません。子孫の停止は確認できていません")
        if exceeded.is_set():
            raise Failure("output-limit", "ランタイムの応答が上限を超えました")
        return child.returncode, bytes(output)


class Backend:
    def __init__(self, store=None, runner=None, platform=None):
        self.store = store or Store()
        self.runner = runner or Runner()
        self.platform = platform or sys.platform
        self.viewer = None

    def runtime(self) -> Path:
        config = self.store.load()
        explicit = os.environ.get("DESKPORT_RUNTIME") or config.get("runtime")
        if explicit:
            path = Path(explicit).expanduser()
            if path.suffix == ".app":
                path = path / "Contents/MacOS/DeskPort"
            if not path.is_file():
                raise Failure("runtime-missing", "指定したDeskPortが見つかりません")
            return path.resolve()
        candidates = []
        if self.platform == "darwin":
            candidates = [Path("/Applications/DeskPort.app/Contents/MacOS/DeskPort")]
        elif self.platform == "win32":
            candidates = [Path(os.environ.get("LOCALAPPDATA", "")) / "Programs/DeskPort/DeskPort.exe",
                          Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "DeskPort/DeskPort.exe"]
        for path in candidates:
            if path.is_file():
                return path.resolve()
        raise Failure("runtime-missing", "設定から既存DeskPortの実行ファイルを指定してください")

    def configure_runtime(self, value: str) -> dict:
        path = Path(value).expanduser().resolve()
        binary = path / "Contents/MacOS/DeskPort" if path.suffix == ".app" else path
        if not binary.is_file() or binary.name.lower() not in {"deskport.exe", "deskport"}:
            raise Failure("invalid-runtime", "既存DeskPort.exe または DeskPort.app を選んでください")
        self.store.update(lambda data: data.update(runtime=str(path)))
        return {"runtime": str(binary)}

    def native(self, args: list[str], timeout=70, cancel=None) -> dict:
        code, raw = self.runner.run([str(self.runtime()), *args, "--json"], timeout, cancel)
        result = None
        for line in raw.decode("utf-8-sig", errors="replace").splitlines():
            try:
                item = json.loads(line)
                if isinstance(item, dict) and type(item.get("ok")) is bool and item.get("version") == 1:
                    result = item
            except ValueError:
                continue
        if result is None:
            raise Failure("invalid-response", "ランタイムから制御応答を取得できませんでした")
        if code or not result["ok"]:
            # Do not echo arbitrary native logs or error strings.
            native_code = result.get("code", "runtime-failed")
            safe = native_code if re.fullmatch(r"[a-z0-9-]{1,64}", str(native_code)) else "runtime-failed"
            raise Failure(safe, "DeskPortが操作を完了できませんでした。状態・権限・起動状況を確認してください")
        if not isinstance(result.get("data"), dict):
            raise Failure("invalid-response", "応答データの形式が不正です")
        return result["data"]

    def permission_info(self) -> dict:
        if self.platform == "darwin":
            return {"platform": "macOS", "steps": [
                "DeskPortを /Applications に置き、固定署名を維持します",
                "画面収録でDeskPortと同梱Sunshineの実際の要求元を許可します",
                "アクセシビリティで入力を要求した同梱ホストを許可します",
                "権限を変更後、DeskPortを再起動して診断します。Terminalへの追加許可は不要です"],
                "can_auto_grant": False, "actions": ["screen", "input"]}
        if self.platform == "win32":
            return {"platform": "Windows", "steps": [
                "通常の共有と受信はログイン中のユーザーで実行します",
                "Windowsファイアウォールで現在のDeskPortと同梱ホストの必要なLAN通信を許可します",
                "仮想ディスプレイは必要な場合だけ既存DeskPortの導入手順を使います",
                "管理者権限の画面操作にはOS側の制約があります。UAC承認は本人が行います"],
                "can_auto_grant": False, "actions": ["firewall"]}
        return {"platform": self.platform, "steps": ["試作の対象はWindowsとmacOSです"],
                "can_auto_grant": False, "actions": []}

    def open_permission(self, kind: str) -> dict:
        allowed = self.permission_info()["actions"]
        if kind not in allowed:
            raise Failure("unsupported", "このOSではその権限画面を開けません")
        if self.platform == "darwin":
            anchor = {"screen": "Privacy_ScreenCapture", "input": "Privacy_Accessibility"}[kind]
            argv = ["/usr/bin/open", "x-apple.systempreferences:com.apple.preference.security?" + anchor]
        else:
            argv = [str(Path(os.environ.get("SystemRoot", "C:/Windows")) / "System32/control.exe"),
                    "/name", "Microsoft.WindowsFirewall"]
        self.runner.run(argv, timeout=10)
        return {"opened": kind, "granted": "not_verified", "note": "OS画面で本人が許可してください"}

    def target(self, name: str) -> str:
        return valid_host(self.store.load()["targets"].get(name, name))

    def connect_plan(self, target: str, profile: str | None = None) -> dict:
        config = self.store.load()
        target = self.target(target)
        values = {}
        if profile:
            if profile not in config["profiles"]:
                raise Failure("profile-missing", "画質プロファイルがありません")
            values = validate_profile(config["profiles"][profile])
        return {"target": target, "profile": profile, "options": values,
                "transport": "native-session-control-v1", "requires_idle_runtime": False,
                "note": "既存DeskPortの端末承認・セッション管理を使用します。計画は接続成功ではありません"}

    @property
    def receipt_path(self):
        return self.store.directory / "viewer.json"

    def _receipt(self):
        if not self.receipt_path.exists():
            return None
        try:
            if self.receipt_path.stat().st_size > 4096:
                raise ValueError()
            data = json.loads(self.receipt_path.read_text(encoding="utf-8"))
            if (not isinstance(data, dict) or set(data) != {"id", "owner", "runtime"} or
                not re.fullmatch(r"[a-f0-9]{32}", data["owner"]) or
                not re.fullmatch(r"[a-fA-F0-9-]{36}", data["id"])):
                raise ValueError()
            if data["runtime"] != str(self.runtime()):
                raise Failure("runtime-changed", "接続を開始した本体と現在の本体が違います。元の本体を指定してください")
            return data
        except (ValueError, TypeError, KeyError):
            raise Failure("invalid-receipt", "接続記録を読めません。既存セッションは終了していません")

    def _session(self, identity):
        data = self.native(["sessions", "get", identity], timeout=5)
        session = data.get("session")
        if not isinstance(session, dict) or session.get("id", "").lower() != identity.lower() or session.get("state") not in {
            "starting", "connected", "stopping", "disconnected", "failed", "error", "ended"}:
            raise Failure("invalid-response", "セッション状態の応答が不正です")
        return session

    def start_viewer(self, target, profile=None, cancel=None) -> dict:
        if cancel and cancel.is_set():
            raise Failure("cancelled", "接続を取り消しました")
        plan = self.connect_plan(target, profile)
        state = self.start_host(cancel)["status"]
        if state.get("viewerControlVersion") != 1:
            raise Failure("runtime-upgrade-required", "本体が接続制御APIに未対応です。対応版DeskPortへ更新してください。旧streamは実行しません")
        devices = self.native(["devices", "list"], cancel=cancel).get("devices")
        if not isinstance(devices, list):
            raise Failure("invalid-response", "端末一覧の応答が不正です")
        matches = [d for d in devices if isinstance(d, dict) and plan["target"].lower() in {
            str(d.get("id", "")).lower(), str(d.get("hostId", "")).lower(), str(d.get("address", "")).lower()}]
        if len(matches) != 1:
            raise Failure("target-ambiguous", "登録済み端末IDを指定してください。一意に特定できません")
        peer = matches[0]
        identity = peer.get("hostId") or peer.get("id")
        if (not isinstance(identity, str) or not re.fullmatch(r"[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}", identity)
            or peer.get("ready") is not True or peer.get("granted") is not True):
            raise Failure("not-approved", "接続先の端末承認と準備完了を確認してください")
        self.store.directory.mkdir(parents=True, exist_ok=True)
        try:
            with FileLock(self.store.directory / "viewer.lock", timeout=2):
                if self._receipt():
                    raise Failure("viewer-busy", "このCLIの接続記録が残っています。状態確認後にdisconnectしてください")
                receipt = {"id": identity.lower(), "owner": uuid.uuid4().hex, "runtime": str(self.runtime())}
                # Save before sending: timeout/cancellation cannot lose ownership of an accepted request.
                fd = os.open(self.receipt_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as stream:
                    json.dump(receipt, stream)
                self.viewer = receipt
                options = dict(plan["options"], owner=receipt["owner"])
                try:
                    result = self.native(["sessions", "open", receipt["id"], json.dumps(options, separators=(",", ":"))], cancel=cancel)
                except Failure as error:
                    if error.code not in {"transport", "timeout", "cancelled", "protocol", "invalid-response", "output-limit"}:
                        self.receipt_path.unlink(missing_ok=True)
                        self.viewer = None
                    raise
                if not isinstance(result.get("session"), dict) or result["session"].get("id") != receipt["id"]:
                    raise Failure("invalid-response", "接続受付を確認できません。接続記録を保持しています")
                return {"viewer": "requested", "connection": "starting", "session": result["session"],
                        "note": "本体が受信を管理します。sessionsで状態確認、disconnectでこのCLIの受信だけ終了できます"}
        except Timeout:
            raise Failure("viewer-busy", "別のCLIが接続操作中です")

    def stop_viewer(self) -> dict:
        self.store.directory.mkdir(parents=True, exist_ok=True)
        try:
            with FileLock(self.store.directory / "viewer.lock", timeout=2):
                receipt = self._receipt()
                if not receipt:
                    return {"viewer": "not_owned", "note": "このCLIが開始した受信はありません"}
                try:
                    result = self.native(["sessions", "close", receipt["id"], receipt["owner"]])
                except Failure as error:
                    if error.code not in {"not-found", "not-owned"}:
                        raise
                    result = {"connection": "not_owned", "code": error.code}
                if result.get("connection") != "not_owned":
                    session = result.get("session")
                    if (not isinstance(session, dict) or session.get("id") != receipt["id"] or
                        session.get("state") not in {"stopping", "disconnected", "error"}):
                        raise Failure("invalid-response", "切断受付を確認できません。接続記録を保持しました")
                # Native close releases only the matching session; never terminate the owner process.
                self.receipt_path.unlink(missing_ok=True)
                self.viewer = None
                return {"viewer": "close_requested", **result}
        except Timeout:
            raise Failure("viewer-busy", "別のCLIが接続操作中です")

    def start_host(self, cancel=None) -> dict:
        try:
            return {"owner": "existing", "status": self.native(["status"], timeout=5, cancel=cancel)}
        except Failure as error:
            if error.code != "unavailable":
                raise
        runtime = self.runtime()
        if cancel and cancel.is_set():
            raise Failure("cancelled", "背景起動を取り消しました")
        if self.platform == "darwin":
            bundle = runtime.parents[2]
            if bundle.suffix != ".app":
                raise Failure("invalid-runtime", "Macでは署名済みDeskPort.appを指定してください")
            self.runner.run(["/usr/bin/open", "-g", "-a", str(bundle), "--args", "--background"], timeout=10)
        elif self.platform == "win32":
            # Launch as an ordinary persistent desktop app, not an admin service.
            child = subprocess.Popen([str(runtime), "--background"], stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, shell=False)
            threading.Thread(target=child.wait, daemon=True).start()
        else:
            raise Failure("unsupported", "ホスト起動はWindows/Mac向けです")
        for _ in range(5):
            try:
                return {"owner": "desktop_app", "status": self.native(["status"], timeout=3, cancel=cancel)}
            except Failure as error:
                # Only retry this read-only startup status query, never a mutation.
                if error.code not in {"unavailable", "timeout", "transport", "protocol"}:
                    raise
                time.sleep(.2)
        raise Failure("startup-unverified", "本体起動を確認できません。自動再起動せず、状態を確認してください")

    def doctor(self) -> dict:
        checks = {"platform": self.platform, "permissions": self.permission_info(),
                  "capabilities": {"management": True, "legacy_gamestream_entry": False,
                                   "deskport_bound_connect": False,
                                   "resident_connect": False, "session_disconnect_api": False,
                                   "display_selection_api": False, "automatic_permission_grant": False}}
        try:
            checks["runtime"] = str(self.runtime())
            checks["host"] = self.native(["status"], timeout=5)
            supported = checks["host"].get("viewerControlVersion") == 1
            for key in ("deskport_bound_connect", "resident_connect", "session_disconnect_api"):
                checks["capabilities"][key] = supported
        except Failure as error:
            checks["host"] = {"available": False, "code": error.code}
        checks["acceptance"] = "前提診断です。映像・入力・遅延の成功を示すものではありません"
        return checks

    def execute(self, args, cancel=None) -> dict:
        command = args.command
        if command == "doctor":
            return self.doctor()
        if command == "logs":
            path = self.store.directory / "events.jsonl"
            if path.exists() and path.stat().st_size > LIMIT:
                raise Failure("output-limit", "操作ログが上限を超えています")
            lines = path.read_text(encoding="utf-8").splitlines()[-30:] if path.exists() else []
            return {"events": [json.loads(line) for line in lines]}
        if command == "status":
            return self.native(["status"], cancel=cancel)
        if command == "host":
            return self.start_host(cancel)
        if command == "sessions":
            return self.native(["sessions", "list"], cancel=cancel)
        if command == "disconnect":
            return self.stop_viewer()
        if command == "permissions":
            return self.open_permission(args.open) if args.open else self.permission_info()
        if command == "runtime":
            return self.configure_runtime(args.path) if args.path else {"path": str(self.runtime())}
        if command in {"sharing", "devices", "config"}:
            native = [command, args.action]
            if getattr(args, "value", None) is not None:
                native.append(args.value)
            if command == "config" and args.action == "set":
                native = ["config", "set", args.key, args.value]
            return self.native(native, cancel=cancel)
        if command in {"targets", "profiles"}:
            collection = self.store.load()[command]
            if args.action == "list":
                return {command: collection}
            name = valid_name(args.name)
            if args.action == "remove":
                if name not in collection:
                    raise Failure("not-found", "指定した項目はありません")
                self.store.update(lambda data: data[command].pop(name))
                return {"removed": name}
            if command == "targets":
                value = valid_host(args.host)
            else:
                value = validate_profile({key: getattr(args, key) for key in
                    ("resolution", "fps", "bitrate", "codec", "decoder", "window", "pacing", "vsync")
                    if getattr(args, key, None) is not None})
            self.store.update(lambda data: data[command].update({name: value}))
            return {"saved": name, "value": value}
        if command == "connect":
            return self.connect_plan(args.target, args.profile) if args.dry_run else self.start_viewer(args.target, args.profile, cancel)
        if command == "wake":
            mac = args.mac.replace(":", "").replace("-", "")
            if not re.fullmatch("[0-9a-fA-F]{12}", mac):
                raise Failure("invalid-argument", "MACアドレスが不正です")
            address = ipaddress.IPv4Address(args.broadcast)
            if address.is_multicast or address.is_loopback:
                raise Failure("invalid-argument", "LANのブロードキャスト先を指定してください")
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as stream:
                stream.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                stream.sendto(b"\xff" * 6 + bytes.fromhex(mac) * 16, (str(address), 9))
            return {"sent": True, "awake": "not_verified"}
        raise Failure("unsupported", "この試作では未対応です")
