"""Mac terminal entry for a Windows-hosted Codex working in a Mac directory."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import secrets
import shlex
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from filelock import FileLock

import keyring

from . import executor
from .agent import binary
from .backend import Failure, valid_name
from .standalone import read_json, write_json


def profile_path(root, name):
    return Path(root) / ".local/standalone/cli-hosts" / (valid_name(name) + ".json")


def profiles(root):
    directory = Path(root) / ".local/standalone/cli-hosts"
    return sorted(path.stem for path in directory.glob("*.json")) if directory.exists() else []


def load_profile(root, name, credential=False):
    path = profile_path(root, name)
    if not path.is_file():
        raise Failure("workspace-profile", "WindowsのCLIサーバーとの接続設定がありません")
    profile = read_json(path)
    validate_profile(profile)
    if credential:
        try:
            key = keyring.get_password(profile["credential_service"], profile["credential_user"])
        except Exception:
            raise Failure("workspace-credential", "Windows接続用のOS認証ストアを利用できません") from None
        if not key:
            raise Failure("workspace-credential", "Windows接続用の認証がありません")
        profile = {**profile, "key": key}
    return profile


def validate_profile(profile):
    from pathlib import PureWindowsPath
    required = {"host", "port", "server_cert", "python", "root", "workspace_python",
                "workspace_script", "executor_profile", "credential_service", "credential_user"}
    allowed = required | {"schema", "platform", "server_name"}
    if not required <= profile.keys() or set(profile) - allowed:
        raise Failure("workspace-profile", "接続設定の形式が不正です。秘密はOS認証ストアへ保存してください")
    for name in required - {"port"}:
        if not isinstance(profile[name], str) or not profile[name] or "\0" in profile[name]:
            raise Failure("workspace-profile", "接続設定の値が不正です")
    if type(profile["port"]) is not int or not 1024 <= profile["port"] <= 65535:
        raise Failure("workspace-profile", "接続設定のポートが不正です")
    if not profile["server_cert"].startswith("-----BEGIN CERTIFICATE-----") or "PRIVATE KEY" in profile["server_cert"]:
        raise Failure("workspace-profile", "接続先の公開証明書が不正です")
    for name in ("python", "root", "workspace_python", "workspace_script", "executor_profile"):
        if not PureWindowsPath(profile[name]).is_absolute():
            raise Failure("workspace-profile", "Windows側の実行場所が不正です")


def directory_path(value):
    path = Path(value).expanduser().resolve()
    if not path.is_dir():
        raise Failure("workspace-directory", "実在するMac上の作業フォルダーを選択してください")
    return path


def require_mac():
    if sys.platform != "darwin":
        raise Failure("workspace-platform", "iMacのターミナルから実行してください。Windows上で代わりに起動しません")


def import_host(root, name, nonce, timeout=8):
    """One-time handoff through the already authenticated RustDesk clipboard."""
    require_mac()
    valid_name(name)
    deadline = time.monotonic() + timeout
    incoming = None
    while time.monotonic() < deadline:
        result = subprocess.run(["/usr/bin/pbpaste"], capture_output=True, timeout=3)
        if len(result.stdout) <= 65536:
            try:
                value = json.loads(result.stdout)
                if isinstance(value, dict) and value.get("enrollment_nonce") == nonce:
                    incoming = value
                    break
            except (ValueError, UnicodeError): pass
        time.sleep(.2)
    if incoming is None:
        raise Failure("workspace-enrollment", "接続設定の受渡しが届いていません。秘密をチャットへ送らないでください")
    key = incoming.pop("key", None)
    incoming.pop("enrollment_nonce", None)
    if not isinstance(key, str) or len(key) != 64 or any(c not in "0123456789abcdef" for c in key):
        raise Failure("workspace-enrollment", "接続設定の認証形式が不正です")
    incoming["credential_service"] = "disport-host"
    incoming["credential_user"] = name
    validate_profile(incoming)
    try:
        keyring.set_password("disport-host", name, key)
    except Exception:
        raise Failure("workspace-credential", "接続認証をMacキーチェーンへ保存できませんでした") from None
    write_json(profile_path(root, name), incoming)
    load_profile(root, name)  # Check the public data without rereading any secret.
    subprocess.run(["/usr/bin/pbcopy"], input=b"disport Windows profile imported", timeout=3, check=True)
    return {"profile": name, "imported": True, "secret_store": "OS-keyring"}


def invoke(root, profile, arguments):
    # These existing CLI Host adapters are shipped with the CLI as source.
    from .cli_host_transport.client import invoke as host_invoke
    try:
        return host_invoke(profile, arguments, binary=binary(root, "darwin"))
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        raise Failure("workspace-host-offline", "WindowsのCLIサーバーへ接続できません。LAN・起動・認証を確認してください") from None


def health(root, name):
    require_mac()
    profile = load_profile(root, name, credential=True)
    code = invoke(root, profile, ["health"])
    if code:
        raise Failure("workspace-host-offline", "WindowsのCLIサーバーへ接続できません。起動・LAN・認証設定を確認してください")
    return {"host": name, "reachable": True}


def run(root, name, directory):
    require_mac()
    directory = directory_path(directory)
    profile = load_profile(root, name, credential=True)
    executor.start(root)
    session = "mac-" + secrets.token_hex(6)
    command = [profile["workspace_python"], profile["workspace_script"],
               "--peer-profile", profile["executor_profile"], "--cwd", str(directory)]
    code = invoke(root, profile, ["new", session, "--", *command])
    if code:
        raise Failure("workspace-session", "Windows側の作業セッションを作成できませんでした")
    with FileLock(str(_sessions_path(root)) + ".lock", timeout=2):
        data = sessions(root)
        data["sessions"][session] = {"profile": name, "directory": str(directory),
                                      "created": datetime.now(timezone.utc).isoformat()}
        write_json(_sessions_path(root), data)
    print("WindowsのCodexへ接続します。作業場所: " + str(directory), flush=True)
    print("作業端末ID: " + session, flush=True)
    print("端末から離れる: Ctrl+B → D / 終了する場合はCodexを終了してください", flush=True)
    return invoke(root, profile, ["attach", session])


def _sessions_path(root):
    return Path(root) / ".local/standalone/workspace-sessions.json"


def sessions(root):
    path = _sessions_path(root)
    return read_json(path) if path.is_file() else {"sessions": {}, "live_status": "not_checked"}


def session_action(root, action, session):
    require_mac()
    valid_name(session)
    data = sessions(root)
    record = data["sessions"].get(session)
    if not record:
        raise Failure("workspace-session", "このMacで作成した作業端末IDを選んでください")
    profile = load_profile(root, record["profile"], credential=True)
    if action == "attach": executor.start(root)
    code = invoke(root, profile, [action, session])
    if code:
        raise Failure("workspace-session", "作業端末へ接続できませんでした。Windows側の状態を確認してください")
    if action == "stop":
        with FileLock(str(_sessions_path(root)) + ".lock", timeout=2):
            latest = sessions(root)
            latest["sessions"].pop(session, None)
            write_json(_sessions_path(root), latest)
    return code


def launcher_text(root, name, directory):
    root = Path(root).resolve()
    # shlex.quote protects whitespace, quotes and shell metacharacters in a user-selected folder.
    command = [str(root / ".venv/bin/python"), "-m", "disport", "workspace", "run",
               "--profile", valid_name(name), "--cwd", str(directory)]
    return "#!/bin/sh\n# disport workspace terminal\ncd " + shlex.quote(str(directory)) + " || exit 1\n" + shlex.join(command) + "\n"


def open_terminal(root, name, directory):
    require_mac()
    directory = directory_path(directory)
    health(root, name)
    executor.start(root)
    path = Path(root) / ".local/standalone/terminal-launchers" / (
        hashlib.sha256((name + "\0" + str(directory)).encode()).hexdigest()[:20] + ".command")
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o700)
    with os.fdopen(descriptor, "w") as stream:
        stream.write(launcher_text(root, name, directory))
    path.chmod(0o700)
    subprocess.run(["/usr/bin/open", "-a", "Terminal", str(path)],
                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                   check=True, timeout=10)
    return {"terminal_opened": True, "working_directory": str(directory),
            "host_profile": name, "connection": "not_inferred"}


def install_shell(root, name="windows", home=None):
    require_mac()
    load_profile(root, name)  # Never install a command that points at an unconfigured host.
    root = Path(root).resolve()
    home = Path(home or Path.home())
    directory = home / ".local/bin"
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    marker = "# disport Windows-hosted Codex"
    text = ("#!/bin/sh\n" + marker + "\nexec " +
            shlex.join([str(root / ".venv/bin/python"), "-m", "disport", "workspace", "run",
                        "--profile", valid_name(name)]) + ' --cwd "$PWD" "$@"\n')
    installed = []
    for filename in ("disport-codex", "codex"):
        target = directory / filename
        existing = shutil.which("codex") if filename == "codex" else None
        if existing and Path(existing).resolve() != target.resolve():
            continue
        if target.exists() and (target.is_symlink() or marker not in target.read_text()):
            if filename == "codex":
                continue
            raise Failure("workspace-command-exists", "同名の別コマンドを上書きしません")
        descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o700)
        with os.fdopen(descriptor, "w") as stream: stream.write(text)
        target.chmod(0o700)
        installed.append(filename)
    zshrc = home / ".zshrc"
    current = zshrc.read_text() if zshrc.exists() else ""
    if "# >>> disport PATH >>>" not in current:
        block = '\n# >>> disport PATH >>>\nexport PATH="$HOME/.local/bin:$PATH"\n# <<< disport PATH <<<\n'
        with zshrc.open("a") as stream: stream.write(block)
    return {"commands_installed": installed, "new_terminal_required": True, "profile": name}
