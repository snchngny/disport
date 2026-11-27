import asyncio
import hashlib
import json
from pathlib import Path
import socket
import ssl
import sys

import pytest
from websockets.asyncio.client import connect
from websockets.exceptions import InvalidStatus

from disport import executor
from disport.backend import Failure


@pytest.fixture
def memory_store(monkeypatch):
    values = {}
    monkeypatch.setattr(executor.keyring, "get_password", lambda a, b: values.get((a, b)))
    monkeypatch.setattr(executor.keyring, "set_password", lambda a, b, c: values.update({(a, b): c}))
    return values


def test_tls_identity_retained_and_profile_never_contains_private_key(tmp_path, memory_store):
    digest = hashlib.sha256(b"test-token").hexdigest()
    first = executor.configure(tmp_path, "10.23.45.67", digest)
    second = executor.configure(tmp_path, "10.23.45.67", digest)
    assert first["server_cert"] == second["server_cert"]
    assert "PRIVATE KEY" not in json.dumps(first)
    assert "test-token" not in json.dumps(first)
    assert list((executor.state_dir(tmp_path)).glob("*key*")) == []
    assert executor.tls_context(tmp_path).minimum_version == ssl.TLSVersion.TLSv1_2


@pytest.mark.parametrize("digest", ["secret", "g" * 64, "" * 64])
def test_executor_rejects_plain_tokens_and_invalid_hashes(tmp_path, digest):
    with pytest.raises(Failure):
        executor.configure(tmp_path, "10.23.45.67", digest)


async def test_tls_auth_framing_and_executor_reaped_on_close(tmp_path, memory_store, monkeypatch):
    token = "private-test-token"
    executor.configure(tmp_path, "10.23.45.67", hashlib.sha256(token.encode()).hexdigest())
    context = executor.tls_context(tmp_path)
    profile = executor.public_profile(tmp_path)
    client_context = ssl.create_default_context(cadata=profile["server_cert"])
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    config = {"host": "127.0.0.1", "port": port, "token_sha256": hashlib.sha256(token.encode()).hexdigest()}
    script = ("import sys,json,os; "
              "[(print(json.dumps({'pid':os.getpid(),'message':json.loads(line)}),flush=True)) for line in sys.stdin]")
    monkeypatch.setattr(executor, "native_command", lambda _: [sys.executable, "-u", "-c", script])
    stopping = asyncio.Event()
    server = asyncio.create_task(executor.run_tls_proxy(config, context, stopping, tmp_path))
    try:
        # Wait for the local event-loop listener, without starting a native executor.
        for _ in range(100):
            try:
                reader, writer = await asyncio.open_connection("127.0.0.1", port)
                writer.close(); await writer.wait_closed()
                break
            except OSError:
                await asyncio.sleep(.01)
        uri = f"wss://127.0.0.1:{port}"
        with pytest.raises(InvalidStatus) as denied:
            async with connect(uri, ssl=client_context, server_hostname=executor.SERVER_NAME,
                               additional_headers={"Authorization": "Bearer wrong"}):
                pass
        assert denied.value.response.status_code == 401
        import psutil
        async with connect(uri, ssl=client_context, server_hostname=executor.SERVER_NAME,
                           additional_headers={"Authorization": "Bearer " + token}) as connection:
            request = {"id": 7, "method": "test", "params": {"path": "日本語 folder/a.txt"}}
            await connection.send(json.dumps(request, indent=2))
            result = json.loads(await connection.recv())
            child = psutil.Process(result["pid"])
            assert result["message"] == request
        for _ in range(100):
            if not child.is_running(): break
            await asyncio.sleep(.02)
        assert not child.is_running()
    finally:
        stopping.set()
        await asyncio.wait_for(server, timeout=10)


def test_other_pid_receipt_never_adopted(tmp_path):
    import psutil
    from disport.standalone import write_json
    process = psutil.Process()
    write_json(executor.state_dir(tmp_path) / "process.json",
               {"pid": process.pid, "created": process.create_time(), "argv": ["wrong-command"]})
    with pytest.raises(Failure) as error:
        executor.owned_process(tmp_path)
    assert error.value.code == "executor-owner"
