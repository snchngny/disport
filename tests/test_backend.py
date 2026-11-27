import json
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from disport.backend import Backend, Failure, Runner, Store, validate_profile, valid_host
from disport.cli import parse, perform


class FakeRunner:
    def __init__(self, reply=None):
        self.reply = reply or {"version": 1, "ok": True, "data": {"running": True, "ready": True}}
        self.calls = []

    def run(self, argv, timeout=70, cancel=None):
        self.calls.append(argv)
        return (0 if self.reply["ok"] else 1), json.dumps(self.reply).encode()


@pytest.fixture
def backend(tmp_path, monkeypatch):
    monkeypatch.delenv("DESKPORT_RUNTIME", raising=False)
    binary = tmp_path / "日本語 space" / "DeskPort.exe"
    binary.parent.mkdir()
    binary.write_bytes(b"test fixture; never execute")
    instance = Backend(Store(tmp_path / "state"), FakeRunner(), platform="win32")
    instance.configure_runtime(str(binary))
    return instance


def test_native_argv_and_json(backend):
    assert perform(backend, parse(["devices", "list", "--json"]))["ok"]
    assert backend.runner.calls[-1][1:] == ["devices", "list", "--json"]


def test_native_failure_does_not_echo_secrets(backend):
    backend.runner.reply = {"version": 1, "ok": False, "code": "unavailable", "error": "secret-token"}
    result = perform(backend, parse(["status"]))
    assert result["code"] == "unavailable"
    assert "secret-token" not in json.dumps(result)
    assert "secret-token" not in (backend.store.directory / "events.jsonl").read_text()


@pytest.mark.parametrize("reply", [{"ok": True}, {"version": 1, "ok": True, "data": []}, {"version": 1, "ok": "true"}])
def test_invalid_native_schema_rejected(backend, reply):
    backend.runner.reply = reply
    with pytest.raises(Failure, match="応答|形式"):
        backend.native(["status"])


def test_profiles_and_plan_keep_argv_boundaries(backend):
    perform(backend, parse(["targets", "add", "imac", "192.0.2.10"]))
    perform(backend, parse(["profiles", "add", "lan4k", "--resolution", "3840x2160", "--fps", "30",
                            "--bitrate", "35000", "--codec", "H.264", "--no-pacing"]))
    plan = backend.connect_plan("imac", "lan4k")
    assert plan["transport"] == "native-session-control-v1"
    assert plan["options"]["pacing"] is False
    assert plan["options"]["resolution"] == "3840x2160"
    assert plan["requires_idle_runtime"] is False
    assert not backend.viewer



@pytest.mark.parametrize("value", ["-help", "host;touch", "host$(secret)", "https://host", "host\nother", "a b"])
def test_reject_host_injection(value):
    with pytest.raises(Failure):
        valid_host(value)


@pytest.mark.parametrize("value,expected", [("192.0.2.10:49089", "192.0.2.10:49089"),
    ("receiver.local:49089", "receiver.local:49089"), ("[2001:db8::1]:49089", "[2001:db8::1]:49089"),
    ("2001:db8::1", "[2001:db8::1]")])
def test_native_host_port_and_ipv6(value, expected):
    assert valid_host(value) == expected


@pytest.mark.parametrize("value", ["receiver:0", "receiver:65536", "receiver:abc", "user@receiver:10", "[::1]:99999"])
def test_bad_ports_and_userinfo_rejected(value):
    with pytest.raises(Failure):
        valid_host(value)


@pytest.mark.parametrize("values", [{"fps": 0}, {"fps": True}, {"resolution": "0x2160"},
    {"bitrate": 9999999}, {"codec": "bad"}, {"command": "evil"}, {"pacing": "false"}])
def test_reject_invalid_profiles(values):
    with pytest.raises(Failure):
        validate_profile(values)


@pytest.mark.parametrize("argv", [["devices", "approve"], ["devices", "list", "extra"],
    ["config", "set", "name"], ["config", "get", "name"], ["profiles", "add", "x", "--fps", "bad"]])
def test_bad_form_arguments_raise_error_not_exit(argv):
    with pytest.raises(Failure):
        parse(argv)


def test_busy_gui_never_claims_connect_success(backend):
    with pytest.raises(Failure) as caught:
        backend.start_viewer("192.0.2.10")
    assert caught.value.code == "runtime-upgrade-required"
    assert backend.viewer is None


def test_cancel_during_preflight_does_not_spawn(backend):
    cancel = threading.Event()
    cancel.set()
    backend.runner.reply = {"version": 1, "ok": False, "code": "unavailable"}
    with pytest.raises(Failure) as caught:
        backend.start_viewer("192.0.2.10", cancel=cancel)
    assert caught.value.code == "cancelled"
    assert backend.viewer is None


def test_no_legacy_fallback_or_process_termination(backend, monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("legacy process launch forbidden")
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    with pytest.raises(Failure) as error:
        backend.start_viewer("192.0.2.10")
    assert error.value.code == "runtime-upgrade-required"
    assert backend.stop_viewer()["viewer"] == "not_owned"


def test_permissions_mac_uses_os_settings_not_auto_grant(backend):
    backend.platform = "darwin"
    result = backend.open_permission("screen")
    assert result["granted"] == "not_verified"
    assert backend.runner.calls[-1] == ["/usr/bin/open",
        "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture"]
    assert not backend.permission_info()["can_auto_grant"]


def test_permission_wrong_platform_refused(backend):
    with pytest.raises(Failure):
        backend.open_permission("screen")


def test_mac_app_runtime_resolution(tmp_path, monkeypatch):
    monkeypatch.delenv("DESKPORT_RUNTIME", raising=False)
    bundle = tmp_path / "DeskPort.app"
    exe = bundle / "Contents/MacOS/DeskPort"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"fixture")
    instance = Backend(Store(tmp_path / "state"), FakeRunner(), platform="darwin")
    instance.configure_runtime(str(bundle))
    assert instance.runtime() == exe.resolve()


def test_invalid_config_not_silently_overwritten(backend):
    backend.store.path.write_text('{"schema":999}', encoding="utf-8")
    with pytest.raises(Failure):
        backend.store.load()
    assert "999" in backend.store.path.read_text()


def test_runner_success_failure_and_large_stderr():
    code, output = Runner().run([sys.executable, "-c", "import sys;sys.stderr.write('x'*2000000);print('ok');sys.exit(7)"])
    assert code == 7
    assert output.strip() == b"ok"


@pytest.mark.parametrize("mode", ["timeout", "cancel", "overflow"])
def test_runner_reaps_child_and_leaves_unrelated_running(monkeypatch, mode):
    real_popen = subprocess.Popen
    unrelated = real_popen([sys.executable, "-c", "import time;time.sleep(20)"])
    owned = []
    def capture(*args, **kwargs):
        child = real_popen(*args, **kwargs)
        owned.append(child)
        return child
    monkeypatch.setattr(subprocess, "Popen", capture)
    cancel = threading.Event()
    if mode == "cancel":
        cancel.set()
    script = "import time;time.sleep(20)"
    if mode == "overflow":
        script = "import sys;sys.stdout.write('x'*2000000);sys.stdout.flush()"
    try:
        with pytest.raises(Failure) as caught:
            Runner().run([sys.executable, "-c", script], timeout=.2 if mode == "timeout" else 5, cancel=cancel)
        assert caught.value.code == {"timeout": "timeout", "cancel": "cancelled", "overflow": "output-limit"}[mode]
        assert owned[0].poll() is not None
        assert unrelated.poll() is None
    finally:
        unrelated.terminate()
        unrelated.wait()


def test_runner_launch_failure():
    with pytest.raises(Failure) as caught:
        Runner().run(["no-such-deskport-executable-278527852"])
    assert caught.value.code == "launch-failed"


def test_two_stores_do_not_lose_parallel_settings(tmp_path):
    stores = [Store(tmp_path), Store(tmp_path)]
    def save(index):
        stores[index % 2].update(lambda data: data["targets"].update({f"pc{index}": f"192.0.2.{index + 1}"}))
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(save, range(12)))
    assert len(stores[0].load()["targets"]) == 12


def test_cli_reports_starting_not_connected(monkeypatch, capsys):
    import disport.cli as cli
    class FakeBackend:
        def execute(self, *args, **kwargs):
            return {"viewer": "requested", "connection": "starting"}
        store = SimpleNamespace(event=lambda *args: None)
    monkeypatch.setattr(cli, "Backend", FakeBackend)
    assert cli.main(["connect", "192.0.2.10", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["data"]["connection"] == "starting"


def test_startup_transport_read_is_rechecked_without_second_launch(backend, monkeypatch):
    answers = [Failure("unavailable", "not started"), Failure("transport", "starting"), {"running": True}]
    def read(*args, **kwargs):
        answer = answers.pop(0)
        if isinstance(answer, Failure):
            raise answer
        return answer
    starts = []
    def launch(*args, **kwargs):
        starts.append(args)
        return SimpleNamespace(wait=lambda: 0)
    monkeypatch.setattr(backend, "native", read)
    monkeypatch.setattr(subprocess, "Popen", launch)
    result = backend.start_host()
    assert result["status"]["running"]
    assert len(starts) == 1
    assert not answers


PEER_ID = "11111111-2222-3333-4444-555555555555"


def configure_sessions(backend, fail_open=None, close_code=None):
    calls = []
    def native(args, **kwargs):
        calls.append(args)
        if args == ["status"]:
            return {"viewerControlVersion": 1, "running": True}
        if args == ["devices", "list"]:
            return {"devices": [{"hostId": PEER_ID, "address": "192.0.2.10", "ready": True, "granted": True}]}
        if args[:2] == ["sessions", "open"]:
            if fail_open:
                raise Failure(fail_open, "fixture")
            return {"session": {"id": PEER_ID, "state": "starting"}}
        if args[:2] == ["sessions", "close"]:
            if close_code:
                raise Failure(close_code, "fixture")
            return {"session": {"id": PEER_ID, "state": "stopping"}}
        raise AssertionError(args)
    backend.native = native
    return calls


def test_managed_open_and_cross_invocation_close_are_owned(backend):
    calls = configure_sessions(backend)
    result = backend.start_viewer("192.0.2.10")
    assert result["connection"] == "starting"
    owner = json.loads(calls[-1][3])["owner"]
    assert owner not in json.dumps(result)
    assert backend.receipt_path.is_file()
    other = Backend(backend.store, backend.runner, platform="win32")
    other.native = backend.native
    assert other.stop_viewer()["viewer"] == "close_requested"
    assert calls[-1] == ["sessions", "close", PEER_ID, owner]
    assert not backend.receipt_path.exists()


@pytest.mark.parametrize("code,retained", [("timeout", True), ("transport", True), ("cancelled", True),
    ("protocol", True), ("not-approved", False), ("session-exists", False)])
def test_open_unknown_outcome_preserves_receipt_no_replay(backend, code, retained):
    calls = configure_sessions(backend, fail_open=code)
    with pytest.raises(Failure):
        backend.start_viewer(PEER_ID)
    assert backend.receipt_path.exists() is retained
    assert len([x for x in calls if x[:2] == ["sessions", "open"]]) == 1


def test_no_second_viewer_and_no_unowned_close(backend):
    calls = configure_sessions(backend, close_code="not-owned")
    backend.start_viewer(PEER_ID)
    with pytest.raises(Failure) as error:
        backend.start_viewer(PEER_ID)
    assert error.value.code == "viewer-busy"
    assert len([x for x in calls if x[:2] == ["sessions", "open"]]) == 1
    result = backend.stop_viewer()
    assert result["code"] == "not-owned"
    assert not backend.receipt_path.exists()


def test_unknown_target_never_reaches_open(backend):
    calls = configure_sessions(backend)
    with pytest.raises(Failure) as error:
        backend.start_viewer("192.0.2.99")
    assert error.value.code == "target-ambiguous"
    assert not backend.receipt_path.exists()
    assert not any(x[:2] == ["sessions", "open"] for x in calls)


def test_session_options_do_not_modify_saved_profile(backend):
    calls = configure_sessions(backend)
    backend.store.update(lambda data: data["profiles"].update(test={"fps": 30, "codec": "H.264"}))
    before = backend.store.path.read_bytes()
    backend.start_viewer(PEER_ID, "test")
    assert json.loads(calls[-1][3])["fps"] == 30
    assert backend.store.path.read_bytes() == before
    backend.stop_viewer()


def test_malformed_close_response_preserves_ownership(backend):
    configure_sessions(backend)
    backend.start_viewer(PEER_ID)
    backend.native = lambda *args, **kwargs: {}
    with pytest.raises(Failure) as error:
        backend.stop_viewer()
    assert error.value.code == "invalid-response"
    assert backend.receipt_path.exists()


def test_oversized_receipt_is_rejected_without_runtime_mutation(backend):
    backend.receipt_path.parent.mkdir(exist_ok=True)
    backend.receipt_path.write_text("x" * 4097)
    with pytest.raises(Failure) as error:
        backend.stop_viewer()
    assert error.value.code == "invalid-receipt"
    assert not backend.runner.calls
