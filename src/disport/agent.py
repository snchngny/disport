"""Thin foreground execution-agent adapter; Distant owns RPC, auth and PTY.

Separate from Sunshine pairing: granting video access never grants shell access.
"""
from __future__ import annotations

import hashlib
import ipaddress
from pathlib import Path
import platform
import secrets
import subprocess

import keyring
import psutil
from filelock import FileLock, Timeout

from .backend import Failure


VERSION = "0.20.0"
ARTIFACTS = {
    "win32": ("distant-x86_64-pc-windows-msvc.exe", "7d18271d2f737da0fd6baa523edcabb33a8360089abb652801476b99c408bf6b"),
    "darwin": ("distant-x86_64-apple-darwin", "842a165392868d06cdd7d0ae9c018bb5642ee4cc4b702a27d29d37c87c4db53d"),
}


def binary(root, system):
    if system not in ARTIFACTS or platform.machine().lower() not in {"amd64", "x86_64"}:
        raise Failure("agent-platform", "実行エージェントの部品はIntel Mac・Windows x64用です")
    name, expected = ARTIFACTS[system]
    path = Path(root) / ".local/runtime/agent" / name
    if not path.is_file():
        raise Failure("agent-runtime-missing", "scripts/prepare-agent-runtime.py で実行エージェント部品を準備してください")
    digest = _digest(path)
    if digest != expected:
        raise Failure("agent-runtime-mismatch", "実行エージェント部品のSHA-256が一致しません")
    return path


def _digest(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def key_service(root):
    return "disport-agent-" + hashlib.sha256(str(Path(root).resolve()).encode()).hexdigest()[:20]


def secret(root, create=False):
    try:
        from .credentials import get_password
        value = get_password(key_service(root), "server-key")
        if value is None and create:
            value = secrets.token_hex(32)
            keyring.set_password(key_service(root), "server-key", value)
        if value is None:
            raise Failure("agent-not-configured", "agent configure で別途実行権限を準備してください")
        if len(value) != 64:
            raise ValueError()
        decoded = bytes.fromhex(value)
        if len(decoded) != 32:
            raise ValueError()
        return decoded
    except Failure:
        raise
    except Exception:
        raise Failure("agent-secret-store", "OSの認証ストアを利用できません。平文保存へ切り替えません") from None


def validate_bind(value):
    try:
        address = ipaddress.IPv4Address(value)
    except ValueError:
        raise Failure("agent-bind", "待受先にはこのPCのLAN IPv4アドレスを指定してください") from None
    # Never accept wildcard/public addresses; loopback is useful for local tests.
    if address.is_unspecified or address.is_multicast or address.is_link_local or not (
        address.is_loopback or any(address in ipaddress.ip_network(net) for net in
                                  ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))):
        raise Failure("agent-bind", "待受先はループバックまたはLANのプライベートIPv4に限定しています")
    return str(address)


def plan(root, system, bind, port, directory):
    bind = validate_bind(bind)
    if not 1024 <= port <= 65535:
        raise Failure("agent-port", "ポートは1024〜65535を指定してください")
    directory = Path(directory).expanduser().resolve()
    if not directory.is_dir():
        raise Failure("agent-directory", "実在する初期作業フォルダーを指定してください")
    return [str(binary(root, system)), "server", "listen", "--host", bind,
            "--port", str(port), "--current-dir", str(directory),
            "--key-from-stdin", "--log-level", "off"]


def serve(root, system, bind, port, directory, popen=subprocess.Popen):
    argv = plan(root, system, bind, port, directory)
    key = secret(root)
    state = Path(root) / ".local/standalone"
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        with FileLock(state / "execution-agent.lock", timeout=0):
            # Native stdout contains its credential URI. Never send it to logs/UI.
            # Keep the server attached: no daemon and no shared-process discovery.
            process = popen(argv, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, cwd=directory)
            try:
                process.stdin.write(key)
                process.stdin.close()
                return process.wait()
            except KeyboardInterrupt:
                return 130
            finally:
                stop_owned(process)
    except Timeout:
        raise Failure("agent-busy", "このdisportの実行エージェントはすでに起動しています") from None
    except OSError:
        raise Failure("agent-start-failed", "実行エージェントを起動できませんでした") from None


def stop_owned(process):
    # Snapshot only the descendants of the process launched by this call.
    # psutil Process handles include creation time to protect against PID reuse.
    children = []
    if getattr(process, "pid", None) and process.poll() is None:
        try:
            children = psutil.Process(process.pid).children(recursive=True)
        except psutil.NoSuchProcess:
            pass
    for child in reversed(children):
        try:
            child.terminate()
        except psutil.NoSuchProcess:
            pass
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
    _, alive = psutil.wait_procs(children, timeout=5)
    for child in alive:
        try:
            child.kill()
        except psutil.NoSuchProcess:
            pass
    _, remaining = psutil.wait_procs(alive, timeout=5)
    if remaining:
        raise Failure("agent-cleanup-incomplete", "実行エージェントが起動した処理の終了を確認できませんでした")


def status(root, system):
    path = binary(root, system)
    try:
        configured = bool(secret(root, create=False))
    except Failure as error:
        if error.code != "agent-not-configured":
            raise
        configured = False
    return {"backend": "distant", "version": VERSION, "binary": str(path),
            "configured": configured,
            "video_pairing_grants_execution": False,
            "directory_is_sandbox": False, "autostart": False}


def copy_key(root, system):
    """Explicit local clipboard handoff only; never stdout or a credential file."""
    value = secret(root).hex()
    try:
        if system == "darwin":
            subprocess.run(["/usr/bin/pbcopy"], input=value.encode(), check=True, timeout=5)
        elif system == "win32":
            import win32clipboard
            win32clipboard.OpenClipboard()
            try:
                win32clipboard.EmptyClipboard()
                win32clipboard.SetClipboardText(value, win32clipboard.CF_UNICODETEXT)
            finally:
                win32clipboard.CloseClipboard()
        else:
            raise ValueError()
    except Exception:
        raise Failure("agent-clipboard", "認証キーをクリップボードへコピーできませんでした") from None
    return {"copied": True, "destination": "local-clipboard", "logged": False}
