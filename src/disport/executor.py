"""Official Codex execution environment behind a small TLS transport adapter.

The Windows harness owns AI/auth; filesystem and commands stay on this Mac.
No Codex account credentials are needed by the executor.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
from http import HTTPStatus
import io
import ipaddress
import json
import logging
import os
from pathlib import Path
import secrets
import signal
import socket
import ssl
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from filelock import FileLock, Timeout
import keyring
import psutil

from .agent import _digest, key_service, validate_bind, stop_owned
from .backend import Failure
from .standalone import read_json, write_json

EXECUTOR_VERSION = "0.172.0"
ARCHIVE_SHA256 = "963978a3ad5466b91dd6d7cdbf3fd8b9eee8c8bce1ab9c390cd15791584f5900"
BINARY_SHA256 = "992bcbb5a9b4ef363b4007474f8b71af2ee7cbe3bd6c34d1f89eb9e7374740ec"
EXECUTOR_NAME = "codex-exec-server-x86_64-apple-darwin"
SERVER_NAME = "disport-exec-server"


def state_dir(root):
    return Path(root) / ".local/standalone/executor"


def native_binary(root):
    path = Path(root) / ".local/runtime/executor" / EXECUTOR_NAME
    if not path.is_file() or _digest(path) != BINARY_SHA256:
        raise Failure("executor-runtime", "Mac作業エージェントの固定版実行部品を準備してください")
    return path


def prepare(root):
    target = Path(root) / ".local/runtime/executor" / EXECUTOR_NAME
    if target.exists():
        native_binary(root)
        target.chmod(0o700)
        return {"prepared": True, "downloaded": False}
    url = ("https://github.com/openai/codex/releases/download/"
           f"rust-v{EXECUTOR_VERSION}/{EXECUTOR_NAME}.tar.gz")
    request = urllib.request.Request(url, headers={"User-Agent": "disport"})
    with urllib.request.urlopen(request, timeout=60) as response:
        archive = response.read(64 * 1024 * 1024 + 1)
    if hashlib.sha256(archive).hexdigest() != ARCHIVE_SHA256:
        raise Failure("executor-runtime", "実行部品のアーカイブSHA-256が一致しません")
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as package:
        item = package.getmember(EXECUTOR_NAME)
        if not item.isfile() or item.size > 128 * 1024 * 1024:
            raise Failure("executor-runtime", "実行部品のアーカイブ形式が不正です")
        binary = package.extractfile(item).read()
    if hashlib.sha256(binary).hexdigest() != BINARY_SHA256:
        raise Failure("executor-runtime", "実行部品のSHA-256が一致しません")
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o700)
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(binary)
    return {"prepared": True, "downloaded": True}


def configure(root, bind, token_sha256, port=54021, inner_port=54022):
    bind = validate_bind(bind)
    if bind == "127.0.0.1" or ipaddress.ip_address(bind).is_loopback:
        raise Failure("executor-bind", "相手から接続できるこのMacのLAN IPv4を指定してください")
    if not (1024 <= port <= 65535 and 1024 <= inner_port <= 65535) or port == inner_port:
        raise Failure("executor-port", "異なる待受ポートを1024〜65535で指定してください")
    if len(token_sha256) != 64 or any(c not in "0123456789abcdef" for c in token_sha256):
        raise Failure("executor-auth", "接続トークンそのものではなくSHA-256を指定してください")
    if owned_process(root):
        raise Failure("executor-busy", "Mac作業エージェントを停止してから設定してください")
    directory = state_dir(root)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    service = key_service(root) + "-executor"
    try:
        from .credentials import get_password
        private = get_password(service, "tls-private-key")
        cert_path = directory / "server-cert.pem"
        if private is None:
            if cert_path.exists():
                raise Failure("executor-identity", "証明書に対応するOS認証ストアの鍵がありません")
            key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
            now = datetime.now(timezone.utc)
            subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, SERVER_NAME)])
            certificate = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject)
                .public_key(key.public_key()).serial_number(x509.random_serial_number())
                .not_valid_before(now - timedelta(minutes=5)).not_valid_after(now + timedelta(days=3650))
                .add_extension(x509.SubjectAlternativeName([x509.DNSName(SERVER_NAME)]), critical=False)
                .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
                .add_extension(x509.KeyUsage(digital_signature=True, content_commitment=False,
                    key_encipherment=True, data_encipherment=False, key_agreement=False,
                    key_cert_sign=True, crl_sign=True, encipher_only=False, decipher_only=False), critical=True)
                .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
                .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(key.public_key()), critical=False)
                .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
                .sign(key, hashes.SHA256()))
            private = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                        serialization.NoEncryption()).decode()
            keyring.set_password(service, "tls-private-key", private)
            cert_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
        elif not cert_path.is_file():
            raise Failure("executor-identity", "既存の鍵に対応する証明書がありません。自動で作り直しません")
    except Failure:
        raise
    except Exception:
        raise Failure("executor-secret-store", "TLS鍵をOS認証ストアへ保存できませんでした") from None
    certificate = x509.load_pem_x509_certificate(cert_path.read_bytes())
    server_name = certificate.extensions.get_extension_for_class(x509.SubjectAlternativeName).value.get_values_for_type(x509.DNSName)[0]
    config = {"schema": 1, "host": bind, "port": port, "inner_port": inner_port,
              "token_sha256": token_sha256, "server_name": server_name}
    write_json(directory / "config.json", config)
    return public_profile(root)


def public_profile(root):
    config = read_json(state_dir(root) / "config.json")
    return {"schema": 1, "host": config["host"], "port": config["port"],
            "server_name": config["server_name"], "server_cert": (state_dir(root) / "server-cert.pem").read_text(),
            "token_service": "disport-exec-server-peer", "token_user": "peer"}


def owned_process(root):
    receipt = state_dir(root) / "process.json"
    if not receipt.is_file():
        return None
    data = read_json(receipt)
    try:
        process = psutil.Process(data["pid"])
        if (abs(process.create_time() - data["created"]) > .01 or
                process.cmdline() != data["argv"]):
            raise Failure("executor-owner", "記録したMac作業エージェントとプロセスが一致しません")
        return process
    except psutil.NoSuchProcess:
        return None


def status(root):
    configured = (state_dir(root) / "config.json").is_file()
    process = owned_process(root)
    return {"configured": configured, "running": process is not None,
            "pid": process.pid if process else None, "runtime_prepared": _runtime_ready(root),
            "autostart": False, "execution_location": "this-mac", "tls": True}


def _runtime_ready(root):
    try:
        native_binary(root)
        return True
    except Failure:
        return False


def start(root):
    root = Path(root).resolve()
    if sys.platform != "darwin":
        raise Failure("executor-platform", "この作業エージェントはMac上で起動してください")
    native_binary(root)
    config = read_json(state_dir(root) / "config.json")
    with FileLock(state_dir(root) / "start.lock", timeout=2):
        current = owned_process(root)
        if current:
            return status(root)
        with socket.socket() as check:
            check.bind((config["host"], config["port"]))
        argv = [sys.executable, "-m", "disport", "agent", "serve-executor"]
        child = subprocess.Popen(argv, cwd=root, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        process = psutil.Process(child.pid)
        write_json(state_dir(root) / "process.json", {"pid": child.pid, "created": process.create_time(),
                                                    "argv": process.cmdline()})
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if child.poll() is not None:
                raise Failure("executor-start", "Mac作業エージェントが起動に失敗しました")
            try:
                with socket.create_connection((config["host"], config["port"]), timeout=.2):
                    return status(root)
            except OSError:
                time.sleep(.1)
        stop(root)
        raise Failure("executor-start", "Mac作業エージェントの待受を確認できませんでした")


def stop(root):
    process = owned_process(root)
    if process:
        descendants = process.children(recursive=True)
        process.terminate()
        try:
            process.wait(timeout=10)
        except psutil.TimeoutExpired:
            for child in reversed(descendants):
                try: child.terminate()
                except psutil.NoSuchProcess: pass
            process.kill()
            process.wait(timeout=5)
    (state_dir(root) / "process.json").unlink(missing_ok=True)
    return {"running": False, "sharing_stopped": False}


def tls_context(root):
    service = key_service(root) + "-executor"
    from .credentials import get_password
    private = get_password(service, "tls-private-key")
    if not private:
        raise Failure("executor-secret-store", "TLS鍵をOS認証ストアから取得できませんでした")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    # SSLContext requires a pathname. Use a private OS temp file only while loading.
    with tempfile.TemporaryDirectory(prefix="disport-tls-") as temp:
        path = Path(temp) / "key.pem"
        descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(descriptor, "w") as stream:
            stream.write(private)
        context.load_cert_chain(state_dir(root) / "server-cert.pem", path)
    return context


def native_command(root):
    return [str(native_binary(root)), "--listen", "stdio"]


async def run_tls_proxy(config, context, stopping, root=None):
    """WebSocket/JSON-lines framing only; the official executor owns all tools."""
    from websockets.asyncio.server import serve as websocket_server
    logger = logging.getLogger("disport.executor.transport")
    logger.addHandler(logging.NullHandler())
    logger.propagate = False
    active = set()
    def authenticate(connection, request):
        try:
            header = request.headers.get("Authorization", "")
            valid = (header.startswith("Bearer ") and
                hmac.compare_digest(hashlib.sha256(header[7:].encode()).hexdigest(),
                                    config["token_sha256"]))
        except Exception:
            valid = False
        if not valid:
            return connection.respond(HTTPStatus.UNAUTHORIZED, "Authentication required\n")
        return None
    async def connected(websocket):
        task = asyncio.current_task()
        active.add(task)
        native = None
        pumps = []
        try:
            native = await asyncio.create_subprocess_exec(*native_command(root),
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL, cwd=Path.home(), limit=16 * 1024 * 1024)
            async def receive():
                async for frame in websocket:
                    # Normalize JSON whitespace to one line without interpreting methods.
                    value = json.loads(frame)
                    native.stdin.write(json.dumps(value, separators=(",", ":")).encode() + b"\n")
                    await native.stdin.drain()
            async def send():
                while line := await native.stdout.readline():
                    await websocket.send(line.decode().rstrip("\r\n"))
            pumps = [asyncio.create_task(receive()), asyncio.create_task(send())]
            await asyncio.wait(pumps, return_when=asyncio.FIRST_COMPLETED)
        except (OSError, ValueError, asyncio.TimeoutError, ConnectionError):
            pass
        finally:
            for pump in pumps: pump.cancel()
            if pumps: await asyncio.gather(*pumps, return_exceptions=True)
            if native:
                # Stdio EOF is the native executor's lifetime boundary, including
                # abrupt parent death when the OS closes this private pipe.
                native.stdin.close()
                try: await asyncio.wait_for(native.wait(), timeout=5)
                except asyncio.TimeoutError:
                    native.terminate()
                    try: await asyncio.wait_for(native.wait(), timeout=3)
                    except asyncio.TimeoutError:
                        native.kill()
                        await native.wait()
            await websocket.close()
            active.discard(task)
    server = await websocket_server(connected, config["host"], config["port"], ssl=context,
        process_request=authenticate, max_size=16 * 1024 * 1024, close_timeout=2,
        logger=logger, ssl_handshake_timeout=5)
    try:
        async with server:
            await stopping.wait()
    finally:
        for task in list(active): task.cancel()
        if active: await asyncio.gather(*active, return_exceptions=True)


def serve(root):
    config = read_json(state_dir(root) / "config.json")
    validate_bind(config["host"])
    context = tls_context(root)
    native_binary(root)
    with FileLock(state_dir(root) / "serve.lock", timeout=0):
        async def run():
            stopping = asyncio.Event()
            loop = asyncio.get_running_loop()
            for sig in (signal.SIGTERM, signal.SIGINT):
                loop.add_signal_handler(sig, stopping.set)
            await run_tls_proxy(config, context, stopping, root)
        asyncio.run(run())
    return 0
