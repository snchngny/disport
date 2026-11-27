"""Independent CLI: private Sunshine host + a portable Moonlight viewer.

No installed DeskPort application, local DeskPort API or saved GUI credentials.
"""
from __future__ import annotations

import base64
import getpass
import hashlib
import hmac
import http.client
import json
import os
import platform as platform_info
import re
import secrets
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.parse
from pathlib import Path

import keyring
import psutil
from filelock import FileLock, Timeout

from .backend import Backend, Failure, ROOT, Store, validate_profile


def file_hash(path):
    with Path(path).open("rb") as stream:
        digest = hashlib.sha256()
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
        return digest.hexdigest()


def read_json(path, limit=65536):
    if path.stat().st_size > limit:
        raise Failure("invalid-state", "保存データが上限を超えています")
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except (ValueError, UnicodeError):
        raise Failure("invalid-state", "保存データを読めません") from None
    if not isinstance(value, dict):
        raise Failure("invalid-state", "保存データの形式が不正です")
    return value


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_name(path.name + ".tmp-" + secrets.token_hex(8))
    try:
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


class HostAdmin:
    """Only loopback HTTPS, pinned to this installation's generated certificate."""
    def __init__(self, certificate, port, password, username="disport"):
        self.certificate, self.port, self.password = Path(certificate), port, password
        self.username = username

    def request(self, method, path, body=None, authenticate=True):
        if not path.startswith("/api/"):
            raise Failure("invalid-argument", "管理APIのパスが不正です")
        context = ssl.create_default_context(cafile=str(self.certificate))
        context.check_hostname = False  # The self-signed cert has no localhost SAN; exact DER pin below.
        pin = ssl.PEM_cert_to_DER_cert(self.certificate.read_text(encoding="ascii"))
        connection = http.client.HTTPSConnection("127.0.0.1", self.port, timeout=4, context=context)
        try:
            connection.connect()
            if not hmac.compare_digest(connection.sock.getpeercert(binary_form=True), pin):
                raise Failure("certificate-mismatch", "専用ホストの証明書と一致しません")
            headers = {"Content-Type": "application/json", "User-Agent": "disport"}
            if authenticate:
                headers["Authorization"] = "Basic " + base64.b64encode(
                    (self.username + ":" + self.password).encode()).decode("ascii")
            # Sunshine's documented non-browser API accepts non-Origin clients.
            # Do not disable its browser CSRF protection or expose admin on LAN.
            connection.request(method, path, None if body is None else json.dumps(body).encode(), headers)
            response = connection.getresponse()
            raw = response.read(1024 * 1024 + 1)
            if response.status != 200 or len(raw) > 1024 * 1024:
                raise Failure("host-api-failed", "専用ホストの管理要求が拒否されました")
            result = json.loads(raw)
            if not isinstance(result, dict) or result.get("status") is False:
                raise Failure("host-api-failed", "専用ホストの管理処理が完了しませんでした")
            return result
        except (OSError, ValueError, http.client.HTTPException):
            raise Failure("host-unavailable", "専用ホストのHTTPS応答を確認できません") from None
        finally:
            connection.close()


class StandaloneBackend(Backend):
    def __init__(self, store=None, runner=None, platform=None, project_root=None):
        self.project_root = Path(project_root or ROOT).resolve()
        super().__init__(store or Store(self.project_root / ".local/standalone"), runner, platform)
        self.approval_pin = None
        self.pair_pin = None
        self._children = {}

    def component(self, name):
        manifest = self.project_root / ".local/runtime/manifest.json"
        if not manifest.is_file():
            raise Failure("runtime-missing", "独立CLI用のSunshine/Moonlight部品を準備してください。既存DeskPortは使いません")
        data = read_json(manifest)
        if data.get("schema") != 1 or data.get("platform") != self.platform:
            raise Failure("invalid-runtime", "実行環境の定義がこのOSと一致しません")
        entry = data.get(name)
        if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
            raise Failure("runtime-missing", "必要な独立CLI部品がありません")
        path = (manifest.parent / entry["path"]).resolve()
        if not path.is_relative_to(manifest.parent.resolve()) or not path.is_file():
            raise Failure("invalid-runtime", "部品は専用runtimeフォルダー内に置いてください")
        allowed = {"Moonlight", "Moonlight.exe"} if name == "viewer" else {"Sunshine", "sunshine", "sunshine.exe", "deskport-host.exe"}
        if path.name not in allowed or file_hash(path) != entry.get("sha256"):
            raise Failure("runtime-hash-mismatch", "部品の名前またはSHA-256が定義と一致しません")
        return path

    def runtime(self):
        return self.component("viewer")

    def configure_runtime(self, value):
        raise Failure("unsupported", "既存GUIアプリは指定できません。専用runtimeのmanifest.jsonを使います")

    def target(self, target):
        host = super().target(target)
        endpoint = urllib.parse.urlsplit("//" + host)
        if endpoint.port is not None:
            return host
        name = endpoint.hostname
        return ("[" + name + "]" if ":" in name else name) + ":53989"

    def displays(self):
        from .displays import enumerate_displays
        return enumerate_displays(self.platform)

    def selected_display(self):
        choices = self.displays()
        path = self.store.directory / "display-settings.json"
        if path.exists():
            saved = read_json(path, 4096)
            matches = [item for item in choices if item["id"] == saved.get("id")]
        else:
            matches = [item for item in choices if item.get("primary")]
        if len(matches) != 1:
            raise Failure("display-unavailable", "共有する画面を一意に確認できません。displays listで選び直してください")
        selected = matches[0]
        pattern = r"win:\\\\\.\\DISPLAY[0-9]{1,10}" if self.platform == "win32" else r"mac:[0-9]{1,10}"
        if not re.fullmatch(pattern, selected["id"]):
            raise Failure("invalid-display", "画面の識別子が不正です")
        return selected

    def host_settings(self):
        path = self.store.directory / "host-settings.json"
        value = read_json(path, 4096) if path.exists() else {"name": "disport", "port": 53989}
        if (set(value) != {"name", "port"} or not isinstance(value["name"], str) or
            not 1 <= len(value["name"]) <= 64 or any(ord(c) < 32 or ord(c) == 127 for c in value["name"]) or
            type(value["port"]) is not int or not 1024 <= value["port"] <= 65514):
            raise Failure("invalid-state", "共有ホストの設定が不正です")
        return value

    def encoder_policy(self):
        version = platform_info.mac_ver()[0]
        legacy_intel = (self.platform == "darwin" and platform_info.machine() == "x86_64"
                        and version and int(version.split(".")[0]) < 12)
        return {"encoder": "software" if legacy_intel else "auto",
                "reason": "legacy_intel_macos_videotoolbox_compatibility" if legacy_intel else "native_default"}

    def _credential(self, create=False):
        service = "disport-cli-" + hashlib.sha256(str(self.store.directory.resolve()).encode()).hexdigest()[:20]
        backend = keyring.get_keyring()
        if type(backend).__module__ not in {"keyring.backends.Windows", "keyring.backends.macOS"}:
            raise Failure("keychain-unavailable", "Windows資格情報マネージャー／Macキーチェーンが必要です")
        try:
            from .credentials import get_password
            value = get_password(service, "sunshine-admin")
            if value is None:
                if not create:
                    raise Failure("credential-missing", "専用ホストの資格情報がOSストアにありません。上書きしません")
                value = secrets.token_urlsafe(32)
                keyring.set_password(service, "sunshine-admin", value)
            return value
        except Failure:
            raise
        except Exception:
            raise Failure("keychain-unavailable", "OSの資格情報ストアを利用できません") from None

    def _process(self, kind):
        receipt = self.store.directory / (kind + "-process.json")
        if not receipt.exists():
            return None
        data = read_json(receipt, 4096)
        try:
            process = psutil.Process(data["pid"])
            if (abs(process.create_time() - data["created"]) > .01 or
                os.path.normcase(str(Path(process.exe()).resolve())) != os.path.normcase(data["executable"])):
                raise Failure("ownership-mismatch", "保存したプロセスの所有確認が一致しません。停止しません")
            if kind == "host" and str(self.store.directory / "host-state/sunshine.conf") not in process.cmdline():
                raise Failure("ownership-mismatch", "専用ホストの起動引数と一致しません。停止しません")
            return process
        except psutil.NoSuchProcess:
            receipt.unlink(missing_ok=True)
            return None
        except (KeyError, TypeError, psutil.AccessDenied):
            raise Failure("ownership-unverified", "プロセスの所有を確認できません。停止しません") from None

    def _save_process(self, kind, child):
        try:
            process = psutil.Process(child.pid)
        except psutil.NoSuchProcess:
            child.wait()
            raise Failure("component-exited", "起動した部品がすぐに終了しました") from None
        write_json(self.store.directory / (kind + "-process.json"), {
            "pid": child.pid, "created": process.create_time(), "executable": str(Path(process.exe()).resolve())})
        self._children[kind] = child
        threading.Thread(target=child.wait, daemon=True).start()

    def _stop_process(self, kind):
        process = self._process(kind)
        if process:
            try:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except psutil.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)
            except psutil.NoSuchProcess:
                pass
        (self.store.directory / (kind + "-process.json")).unlink(missing_ok=True)
        return bool(process)

    def _admin(self):
        if not self._process("host"):
            raise Failure("host-unavailable", "このCLIの共有ホストは起動していません")
        settings = self.host_settings()
        control = self.store.directory / "host-state/control.json"
        username = read_json(control).get("username", "disport") if control.is_file() else "disport"
        if username not in {"disport", "deskport-cli"}:
            raise Failure("host-identity", "共有ホストの既存ユーザー名を確認してください。認証を自動で作り直しません")
        return HostAdmin(self.store.directory / "host-state/credentials/cert.pem", settings["port"] + 1, self._credential(), username)

    def _status(self):
        running = bool(self._process("host"))
        ready = False
        if running:
            try:
                self._admin().request("GET", "/api/config")
                ready = True
            except Failure:
                pass
        return {"running": running, "ready": ready, "independent": True, "installed_deskport_required": False,
                "port": self.host_settings()["port"], "devices": "unknown", "media_acceptance": "not_inferred"}

    def start_host(self, cancel=None):
        self.store.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        with FileLock(self.store.directory / "host.lock", timeout=2):
            if self._process("host"):
                return {"owner": "this_cli", "status": self._status()}
            if cancel and cancel.is_set():
                raise Failure("cancelled", "共有開始を取り消しました")
            binary = self.component("host")
            display = self.selected_display()
            settings = self.host_settings()
            directory = self.store.directory / "host-state"
            directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            (directory / "credentials").mkdir(exist_ok=True, mode=0o700)
            credentials_exist = (directory / "control.json").is_file()
            password = self._credential(create=not credentials_exist)
            apps = directory / "apps.json"
            if not apps.exists():
                write_json(apps, {"env": {}, "apps": [{"name": "Desktop", "image-path": "desktop.png"}]})
            paths = {"file_apps": apps, "file_state": directory / "state.json", "credentials_file": directory / "control.json",
                     "pkey": directory / "credentials/key.pem", "cert": directory / "credentials/cert.pem",
                     "log_path": directory / "sunshine.log"}
            log_path = paths["log_path"]
            if log_path.is_file():
                os.replace(log_path, directory / "sunshine.previous.log")
            log_path.touch(mode=0o600)
            configuration = "\n".join(f"{key} = {path.as_posix()}" for key, path in paths.items())
            configuration += (f"\nsunshine_name = {settings['name']}\nport = {settings['port']}\n"
                "upnp = disabled\nsystem_tray = disabled\norigin_web_ui_allowed = pc\naddress_family = ipv4\n"
                "min_log_level = 2\ndd_configuration_option = disabled\n")
            if self.platform == "win32":
                # Native QSV speed preset; other hardware encoders ignore this option.
                configuration += "qsv_preset = veryfast\n"
            if self.encoder_policy()["encoder"] == "software":
                # Big Sur cannot use the modified host's live VideoToolbox
                # property path safely. x264 avoids that native path entirely.
                configuration += "encoder = software\nsw_preset = ultrafast\nsw_tune = zerolatency\n"
            config = directory / "sunshine.conf"
            output = display["id"].split(":", 1)[1]
            configuration += f"output_name = {output}\n"
            if self.platform == "win32":
                mapping = directory / "windows-capture-output"
                mapping.write_text(output + "\n", encoding="utf-8")
                os.chmod(mapping, 0o600)
            config.write_text(configuration, encoding="utf-8")
            os.chmod(config, 0o600)
            env = dict(os.environ, DESKPORT_HOST_STATE_DIR=str(directory), DESKPORT_SMART_STREAMING="1")
            if self.platform == "darwin":
                env["DESKPORT_CAPTURE_DISPLAY"] = output
                env.pop("DESKPORT_CAPTURE_DISPLAY_FILE", None)
            flags = subprocess.CREATE_NO_WINDOW if self.platform == "win32" else 0
            if self.platform == "darwin":
                from .macos import launch_host
                child = launch_host(binary, config, env)
            else:
                child = subprocess.Popen([str(binary), str(config)], cwd=binary.parent, env=env,
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=flags)
            self._save_process("host", child)
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                if cancel and cancel.is_set():
                    self._stop_process("host")
                    raise Failure("cancelled", "共有開始を取り消しました")
                if child.poll() is not None:
                    raise Failure("host-exited", "共有ホストが終了しました。OS権限と機器の対応を確認してください")
                certificate = directory / "credentials/cert.pem"
                if certificate.is_file():
                    admin = HostAdmin(certificate, settings["port"] + 1, password)
                    try:
                        if not credentials_exist:
                            try:
                                with socket.create_connection(("127.0.0.1", settings["port"] + 1), timeout=.5):
                                    pass
                            except OSError:
                                time.sleep(.2)
                                continue
                            # Exactly one initialization mutation after TLS is available.
                            credentials_exist = True
                            admin.request("POST", "/api/password", {"newUsername": "disport", "newPassword": password,
                                "confirmNewPassword": password}, authenticate=False)
                        admin.request("GET", "/api/config")
                        return {"owner": "this_cli", "status": self._status()}
                    except Failure as error:
                        if (directory / "control.json").exists():
                            credentials_exist = True
                        if error.code not in {"host-unavailable"}:
                            raise
                time.sleep(.2)
            raise Failure("host-startup-unknown", "起動確認が時間切れです。状態を確認してください。自動再起動しません")

    def _viewer_directory(self):
        directory = self.store.directory / "moonlight"
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        (directory / "portable.dat").touch()
        return directory

    def _viewer_settings(self):
        from .protocol.identity import Identity, read_settings, save_settings
        root = self._viewer_directory()
        organization = "moonlight-stream.com" if self.platform == "darwin" else "Moonlight Game Streaming Project"
        correct = root / organization / "Moonlight.ini"
        legacy = root / "Moonlight Game Streaming Project/Moonlight.ini"
        receipt = self.store.directory / "migration/qt-organization-v1.json"
        if self.platform != "darwin" or not legacy.exists() or receipt.exists():
            return correct
        old = read_settings(legacy)
        if "General" not in old or not all(key in old["General"] for key in ["certificate", "key", "uniqueid"]):
            raise Failure("invalid-state", "旧CLIの鍵が不完全です。自動生成・上書きしません")
        Identity(legacy)  # Validate the existing key pair without regenerating it.
        current = read_settings(correct)
        if "hosts" in current and any(key.endswith("\\srvcert") and value.strip() not in {"", "@ByteArray()", '"@ByteArray()"'}
                                     for key, value in current["hosts"].items()):
            raise Failure("profile-migration-conflict", "Mac用表示設定に承認済み端末があります。旧設定を自動で上書きしません")
        if correct.exists():
            backup = receipt.parent / "native-unpaired-profile.ini"
            backup.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            if backup.exists():
                raise Failure("profile-migration-incomplete", "移行の途中状態があります。バックアップを確認してください")
            descriptor = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(correct.read_bytes())
        if "General" not in current:
            current["General"] = {}
        for key in ["certificate", "key", "uniqueid"]:
            current["General"][key] = old["General"][key]
        if "hosts" in old:
            current["hosts"] = dict(old["hosts"])
        save_settings(correct, current)
        write_json(receipt, {"completed": True, "scope": "private_cli_profile", "existing_identity_preserved": True})
        return correct

    def connect_plan(self, target, profile=None):
        host = self.target(target)
        data = self.store.load()
        if profile and profile not in data["profiles"]:
            raise Failure("profile-missing", "画質プリセットがありません")
        options = validate_profile(data["profiles"].get(profile, {}))
        argv = [str(self.runtime()), "stream", host, "Desktop", "--no-quit-after", "--absolute-mouse"]
        for key, flag in {"resolution": "resolution", "fps": "fps", "bitrate": "bitrate",
                          "codec": "video-codec", "decoder": "video-decoder", "window": "display-mode"}.items():
            if key in options:
                argv += ["--" + flag, str(options[key])]
        for key, flag in (("pacing", "frame-pacing"), ("vsync", "vsync")):
            if key in options:
                argv.append("--" + ("" if options[key] else "no-") + flag)
        return {"argv": argv, "target": host, "profile": profile, "independent": True,
                "renderer": "Moonlight/SDL", "connection": "not_verified"}

    def start_viewer(self, target, profile=None, cancel=None):
        self.store.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        with FileLock(self.store.directory / "viewer.lock", timeout=2):
            if self._process("viewer"):
                raise Failure("viewer-busy", "このCLIの受信画面が開いています")
            if cancel and cancel.is_set():
                raise Failure("cancelled", "接続を取り消しました")
            plan = self.connect_plan(target, profile)
            self._viewer_settings()
            from .discovery import resolve
            resolved, discovery = resolve(self, target, cancel)
            plan["argv"][2] = resolved
            child = subprocess.Popen(plan["argv"], cwd=self._viewer_directory(), stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self._save_process("viewer", child)
            self.viewer = child
            return {"viewer": "started", "pid": child.pid, "connection": "not_verified",
                    "target": resolved, "discovery": discovery,
                    "note": "専用のMoonlight表示部品を起動しました。映像・入力の確認は別です"}

    def stop_viewer(self):
        self.store.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        with FileLock(self.store.directory / "viewer.lock", timeout=2):
            stopped = self._stop_process("viewer")
            self.viewer = None
            return {"viewer": "stopped" if stopped else "not_owned", "sharing_stopped": False}

    def pair(self, target, pin, cancel=None):
        if not re.fullmatch(r"[0-9]{4}", pin):
            raise Failure("invalid-argument", "PINは数字4桁です")
        if cancel and cancel.is_set():
            raise Failure("cancelled", "ペアリングを取り消しました")
        from .protocol.identity import Identity, read_settings, save_settings, qt_bytes
        from .protocol.http_client import NvHTTP
        from .protocol.server import ServerInfo
        from .protocol.pairing import pair
        from .protocol.exceptions import WrongPinError, PairingAlreadyInProgress
        endpoint = urllib.parse.urlsplit("//" + self.target(target))
        port = endpoint.port or 53989
        if port <= 5:
            raise Failure("invalid-argument", "接続先のポートが不正です")
        self.store.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        lock = FileLock(self.store.directory / "viewer.lock", timeout=2)
        try:
            lock.acquire()
        except Timeout:
            raise Failure("viewer-busy", "別のCLIが受信・ペアリングの操作中です") from None
        try:
            if self._process("viewer"):
                raise Failure("viewer-busy", "受信を終了してからペアリングしてください")
            settings = self._viewer_settings()
            identity = Identity(settings)
            http = NvHTTP(endpoint.hostname, identity, port, cancel=cancel)
            info = http.open_http("serverinfo")
            http.verify_response_status(info)
            value = lambda key: http.get_xml_string(info, key) or ""
            app_version = value("appversion") or "7.1.0"
            if int(app_version.split('.')[0]) < 7:
                raise Failure("unsupported-server", "このCLIは現行GameStream互換の共有ホストを対象にします")
            old = read_settings(settings)
            host_id = value("uniqueid")
            if not re.fullmatch(r"[a-fA-F0-9-]{36}", host_id):
                raise Failure("invalid-response", "共有ホストの識別子が不正です")
            for section in ["hosts"]:
                if section not in old:
                    continue
                count = int(old[section].get("size", "0"))
                if not 0 <= count <= 1000:
                    raise Failure("invalid-state", "保存端末の件数が不正です")
                for i in range(1, count + 1):
                    if old[section].get(f"{i}\\uuid", "").lower() == host_id.lower() and old[section].get(f"{i}\\srvcert"):
                        from .protocol.identity import pem_value
                        http.server_cert_pem = pem_value(old[section][f"{i}\\srvcert"])
            if http.server_cert_pem:
                try:
                    secure_info = http.open_https("serverinfo")
                    if http.get_xml_string(secure_info, "PairStatus") == "1":
                        return {"paired": True, "already_paired": True, "connection": "not_started"}
                except Exception:
                    # A revoked client can pair again with the SAME pinned server.
                    pass
            previous_pin = http.server_cert_pem
            certificate = pair(http, identity, pin, ServerInfo(app_version=app_version), timeout=90)
            if previous_pin and previous_pin != certificate:
                raise Failure("certificate-mismatch", "保存したサーバー証明書と違います。信頼を自動で置き換えません")
            if cancel and cancel.is_set():
                raise Failure("cancelled", "ペアリングを取り消しました。相手の承認一覧も確認してください")
            parser = read_settings(settings)
            if "hosts" not in parser:
                parser["hosts"] = {"size": "0"}
            hosts = parser["hosts"]
            count = int(hosts.get("size", "0"))
            index = next((i for i in range(1, count + 1) if hosts.get(f"{i}\\uuid", "").lower() == host_id.lower()), count + 1)
            for key, data in {"hostname": "CLI peer", "uuid": host_id, "manualaddress": endpoint.hostname,
                "manualport": str(port), "srvcert": qt_bytes(certificate), "nvidiasw": "false", "customname": "false"}.items():
                hosts[f"{index}\\{key}"] = data
            hosts["size"] = str(max(index, count))
            save_settings(settings, parser)
            return {"paired": True, "connection": "not_started", "gui_used": False}
        except Failure:
            raise
        except WrongPinError:
            raise Failure("wrong-pin", "相手で承認したPINと一致しません") from None
        except PairingAlreadyInProgress:
            raise Failure("pair-busy", "相手は別のペアリング処理中です") from None
        except Exception:
            raise Failure("pair-failed", "ペアリングを完了できませんでした。相手の申請・証明書・状態を確認してください") from None
        finally:
            lock.release()

    def native(self, args, timeout=70, cancel=None):
        if args == ["status"]:
            return self._status()
        if args == ["sharing", "start"]:
            return self.start_host(cancel)["status"]
        if args == ["sharing", "stop"]:
            self._stop_process("host")
            return self._status()
        if args == ["config", "get"]:
            return self.host_settings()
        if args[:2] == ["config", "set"] and len(args) == 4:
            if self._process("host"):
                raise Failure("host-busy", "共有を停止してから名前・ポートを変更してください")
            settings = self.host_settings()
            if args[2] == "name" and 1 <= len(args[3]) <= 64 and not any(ord(c) < 32 or ord(c) == 127 for c in args[3]):
                settings["name"] = args[3]
            elif args[2] == "port" and args[3].isdigit() and 1024 <= int(args[3]) <= 65514:
                settings["port"] = int(args[3])
            else:
                raise Failure("invalid-argument", "名前またはポートが不正です")
            write_json(self.store.directory / "host-settings.json", settings)
            return settings
        if args == ["devices", "pending"]:
            return {"requests": self._admin().request("GET", "/api/pin").get("pairings", [])}
        if args == ["devices", "list"]:
            clients = self._admin().request("GET", "/api/clients/list").get("named_certs", [])
            if not isinstance(clients, list):
                raise Failure("invalid-response", "端末一覧の形式が不正です")
            return {"devices": [{k: client[k] for k in ["uuid", "name", "enabled"] if k in client}
                                for client in clients if isinstance(client, dict)]}
        if args[:2] in [["devices", "approve"], ["devices", "reject"]] and len(args) == 3:
            if not re.fullmatch(r"[a-fA-F0-9]{32}", args[2]):
                raise Failure("invalid-argument", "申請一覧の正確なIDを指定してください")
            if args[1] == "reject":
                return self._admin().request("DELETE", "/api/pin", {"pairing_id": args[2]})
            pin = self.approval_pin
            self.approval_pin = None
            if pin is None:
                pin = getpass.getpass("相手で指定した4桁PIN: ")
            if not re.fullmatch(r"[0-9]{4}", pin):
                raise Failure("invalid-argument", "PINは数字4桁です")
            return self._admin().request("POST", "/api/pin", {"pairing_id": args[2], "pin": pin, "name": "disport viewer"})
        if args[:2] == ["devices", "remove"] and len(args) == 3:
            devices = self.native(["devices", "list"])["devices"]
            if len([item for item in devices if item.get("uuid") == args[2]]) != 1:
                raise Failure("not-found", "承認一覧の正確な端末IDと一致しません")
            return self._admin().request("POST", "/api/clients/unpair", {"uuid": args[2]})
        if args == ["sessions", "list"]:
            process = self._process("viewer")
            return {"sessions": [] if not process else [{"pid": process.pid, "state": "process_running",
                "video_verified": False, "input_verified": False}]}
        raise Failure("unsupported", "この独立CLIでは未対応の操作です")

    def doctor(self):
        components = {}
        for name in ["host", "viewer"]:
            try: components[name] = {"available": True, "path": str(self.component(name))}
            except Failure as error: components[name] = {"available": False, "code": error.code}
        return {"platform": self.platform, "independent": True, "installed_deskport_required": False,
                "components": components, "host": self._status(), "permissions": self.permission_info(),
                "media_diagnostics": self.media_diagnostics(), "encoder_policy": self.encoder_policy(),
                "acceptance": "部品と状態の確認です。映像・入力・速度の成功は推定しません"}

    def media_diagnostics(self):
        path = self.store.directory / "host-state/sunshine.log"
        result = {"log_available": path.is_file(), "issues": [], "video_verified": False}
        if not path.is_file():
            return result
        # Return known classifications only, never arbitrary server log text,
        # paths, PINs, certificate material or remote client data.
        with path.open("rb") as stream:
            size = path.stat().st_size
            stream.seek(max(0, size - 131072))
            raw = stream.read(131072).decode("utf-8", errors="replace").lower()
        patterns = {"screen_permission_missing": ["no screen capture permission"],
                    "hardware_encoder_unavailable": ["cannot create compression session", "hardware encoder may be busy"],
                    "encoder_initialization_failed": ["unable to find display or encoder", "video failed to find working encoder"]}
        result["issues"] = [code for code, markers in patterns.items() if any(marker in raw for marker in markers)]
        result["scan_bytes"] = min(size, 131072)
        return result

    def permission_info(self):
        result = super().permission_info()
        result["steps"] = ["このCLI専用のSunshineホストを許可します。既存DeskPortの設定は変更しません",
            "Macは画面収録とアクセシビリティ、Windowsは専用ホストのLAN受信を必要時に許可します",
            "通常の設定と承認はTUIで行い、OSの権限画面だけ開きます。Terminalの追加権限は不要です"]
        return result

    def execute(self, args, cancel=None):
        if args.command == "update":
            from . import updater
            return (updater.check(self.project_root) if args.action == "check" else
                    updater.apply(self.project_root, expected_version=args.expected_version))
        if args.command == "workspace":
            from . import workspace
            if args.action == "profiles":
                return {"profiles": workspace.profiles(self.project_root)}
            if args.action == "sessions":
                return workspace.sessions(self.project_root)
            if args.action == "import-host":
                return workspace.import_host(self.project_root, args.profile, args.nonce)
            if args.action == "health":
                return workspace.health(self.project_root, args.profile)
            if args.action == "install-shell":
                return workspace.install_shell(self.project_root, args.profile)
            if args.action == "open":
                return workspace.open_terminal(self.project_root, args.profile,
                                               args.directory or str(Path.home()))
            raise Failure("invalid-argument", "workspace run は通常のターミナルから実行してください")
        if args.command == "agent":
            from . import agent
            from . import executor
            if args.action == "prepare-executor":
                return executor.prepare(self.project_root)
            if args.action == "configure-executor":
                return executor.configure(self.project_root, args.bind, args.token_sha256)
            if args.action == "executor-status":
                return executor.status(self.project_root)
            if args.action == "start":
                return executor.start(self.project_root)
            if args.action == "stop":
                return executor.stop(self.project_root)
            if args.action == "configure":
                agent.binary(self.project_root, self.platform)
                agent.secret(self.project_root, create=True)
                return agent.status(self.project_root, self.platform)
            if args.action == "copy-key":
                return agent.copy_key(self.project_root, self.platform)
            if args.action == "status":
                return agent.status(self.project_root, self.platform)
            raise Failure("invalid-argument", "agent serve は別ターミナルから起動してください")
        if args.command == "displays":
            if args.action == "list":
                result = {"displays": self.displays(), "selection": None}
                try:
                    result["selection"] = self.selected_display()
                except Failure as error:
                    result["selection_error"] = error.code
                return result
            if self._process("host"):
                raise Failure("host-busy", "共有を停止してから画面を変更してください")
            if len([item for item in self.displays() if item["id"] == args.id]) != 1:
                raise Failure("display-unavailable", "現在接続中の画面IDを正確に指定してください")
            write_json(self.store.directory / "display-settings.json", {"id": args.id})
            return {"selected": args.id, "os_mode_changed": False}
        if args.command == "diagnostics":
            return self.media_diagnostics()
        if args.command == "pair":
            pin = self.pair_pin
            self.pair_pin = None
            if pin is None:
                pin = getpass.getpass("相手で承認する4桁PIN（保存しません）: ")
            return self.pair(args.target, pin, cancel)
        return super().execute(args, cancel)
