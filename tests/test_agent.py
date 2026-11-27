from pathlib import Path
import subprocess
import sys

import pytest

from disport import agent
from disport.backend import Failure
from disport.cli import parse


@pytest.mark.parametrize("host", ["0.0.0.0", "8.8.8.8", "169.254.1.2", "224.0.0.1", "host.local", "::1"])
def test_reject_unbounded_bind(host):
    with pytest.raises(Failure, match="IPv4"):
        agent.validate_bind(host)


@pytest.mark.parametrize("host", ["127.0.0.1", "10.23.45.67", "10.1.2.3", "172.16.1.2"])
def test_private_bind(host):
    assert agent.validate_bind(host) == host


def test_secret_not_recreated_and_never_plaintext(tmp_path, monkeypatch):
    values = {}
    monkeypatch.setattr(agent.keyring, "get_password", lambda a, b: values.get((a, b)))
    monkeypatch.setattr(agent.keyring, "set_password", lambda a, b, c: values.update({(a, b): c}))
    with pytest.raises(Failure) as error:
        agent.secret(tmp_path)
    assert error.value.code == "agent-not-configured"
    key = agent.secret(tmp_path, create=True)
    assert len(key) == 32
    assert agent.secret(tmp_path, create=True) == key
    assert list(tmp_path.iterdir()) == []


def test_keyring_failure_is_closed(tmp_path, monkeypatch):
    def bad(*args):
        raise RuntimeError("sensitive provider details")
    monkeypatch.setattr(agent.keyring, "get_password", bad)
    with pytest.raises(Failure) as error:
        agent.secret(tmp_path, True)
    assert "sensitive" not in str(error.value)
    assert list(tmp_path.iterdir()) == []


def test_foreground_owner_cleanup_and_no_key_in_argv(tmp_path, monkeypatch):
    executable = tmp_path / "native"
    monkeypatch.setattr(agent, "binary", lambda *args: executable)
    monkeypatch.setattr(agent, "secret", lambda *args: b"a" * 32)
    class Stdin:
        def write(self, value):
            assert value == b"a" * 32
        def close(self):
            pass
    class Child:
        stdin = Stdin()
        stopped = False
        def wait(self, timeout=None):
            if timeout is None:
                raise KeyboardInterrupt()
            assert self.stopped
            return 0
        def poll(self):
            return None if not self.stopped else 0
        def terminate(self):
            self.stopped = True
    child = Child()
    def start(argv, **kwargs):
        assert b"a" * 32 not in argv
        assert "--daemon" not in argv
        assert kwargs["stdout"] == subprocess.DEVNULL
        assert kwargs["stderr"] == subprocess.DEVNULL
        assert kwargs["stdin"] == subprocess.PIPE
        return child
    assert agent.serve(tmp_path, "win32", "127.0.0.1", 54020, str(tmp_path), start) == 130
    assert child.stopped


def test_bad_runtime_hash_not_executed(tmp_path, monkeypatch):
    name = agent.ARTIFACTS["win32"][0]
    executable = tmp_path / ".local/runtime/agent" / name
    executable.parent.mkdir(parents=True)
    executable.write_bytes(b"changed")
    monkeypatch.setattr(agent.platform, "machine", lambda: "AMD64")
    with pytest.raises(Failure) as error:
        agent.binary(tmp_path, "win32")
    assert error.value.code == "agent-runtime-mismatch"


def test_cli_serve_requires_bind_and_directory():
    with pytest.raises(Failure):
        parse(["agent", "serve"])
    args = parse(["agent", "serve", "--bind", "10.23.45.67", "--directory", "/tmp"])
    assert args.port == 54020


def test_disconnect_menu_command_is_accepted():
    assert parse(["disconnect"]).command == "disconnect"


def test_real_cleanup_does_not_stop_unrelated_process():
    import psutil
    unrelated = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    code = ("import subprocess,sys,time; "
            "p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)']); "
            "print(p.pid,flush=True); time.sleep(60)")
    parent = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE)
    try:
        child_pid = int(parent.stdout.readline().strip())
        child = psutil.Process(child_pid)
        agent.stop_owned(parent)
        assert parent.poll() is not None
        assert not child.is_running()
        assert unrelated.poll() is None
    finally:
        for process in (parent, unrelated):
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=5)
