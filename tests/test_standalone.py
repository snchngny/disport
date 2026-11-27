import hashlib
import json
import subprocess
import sys
import threading
from types import SimpleNamespace

import psutil
import pytest

from disport.backend import Failure, Store
from disport.cli import parse, perform
from disport.standalone import StandaloneBackend, HostAdmin, write_json


@pytest.fixture
def standalone(tmp_path):
    runtime = tmp_path / ".local/runtime"
    runtime.mkdir(parents=True)
    host, viewer = runtime / "deskport-host.exe", runtime / "Moonlight.exe"
    host.write_bytes(b"synthetic host fixture")
    viewer.write_bytes(b"synthetic viewer fixture")
    manifest = {"schema": 1, "platform": "win32"}
    for name, path in [("host", host), ("viewer", viewer)]:
        manifest[name] = {"path": path.name, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
    write_json(runtime / "manifest.json", manifest)
    return StandaloneBackend(project_root=tmp_path, platform="win32")


def test_no_installed_deskport_dependency(standalone, monkeypatch):
    monkeypatch.setenv("DESKPORT_RUNTIME", "/not-installed/DeskPort.exe")
    assert standalone.runtime().name == "Moonlight.exe"
    result = standalone.doctor()
    assert result["installed_deskport_required"] is False
    assert result["components"]["host"]["available"] is True
    assert result["host"]["running"] is False
    assert not (standalone.project_root / ".local/config.json").exists()


def test_installed_gui_cannot_be_selected(standalone):
    with pytest.raises(Failure) as error:
        standalone.configure_runtime("/Applications/DeskPort.app")
    assert error.value.code == "unsupported"


def test_runtime_hash_tampering_is_rejected(standalone):
    standalone.runtime().write_bytes(b"changed")
    with pytest.raises(Failure) as error:
        standalone.runtime()
    assert error.value.code == "runtime-hash-mismatch"


def test_manifest_path_escape_rejected(standalone):
    path = standalone.project_root / ".local/runtime/manifest.json"
    data = json.loads(path.read_text())
    data["viewer"]["path"] = "../../Moonlight.exe"
    write_json(path, data)
    with pytest.raises(Failure) as error:
        standalone.runtime()
    assert error.value.code == "invalid-runtime"


def test_portable_state_is_private_and_different_from_gui(standalone):
    directory = standalone._viewer_directory()
    assert directory == standalone.project_root / ".local/standalone/moonlight"
    assert (directory / "portable.dat").is_file()
    assert not (standalone.project_root / "Moonlight Game Streaming Project").exists()


def test_standard_moonlight_plan_preserves_boundaries(standalone):
    standalone.store.update(lambda d: d["targets"].update(imac="192.0.2.10:53989"))
    standalone.store.update(lambda d: d["profiles"].update(lan4k={"resolution": "3840x2160", "fps": 30,
        "bitrate": 35000, "codec": "H.264", "decoder": "hardware", "window": "windowed", "pacing": False}))
    before = standalone.store.path.read_bytes()
    plan = standalone.connect_plan("imac", "lan4k")
    assert plan["argv"][1:4] == ["stream", "192.0.2.10:53989", "Desktop"]
    assert "--no-quit-after" in plan["argv"]
    assert "--absolute-mouse" in plan["argv"]
    assert "--no-frame-pacing" in plan["argv"]
    assert "--no-host-autostart" not in plan["argv"]
    assert plan["connection"] == "not_verified"
    assert standalone.store.path.read_bytes() == before


@pytest.mark.parametrize("settings", [{"name": "x\nport=1", "port": 53989}, {"name": "x", "port": True},
    {"name": "x", "port": 65535}, {"name": "x", "port": 0}, {"port": 53989}, {"name": "x", "port": 53989, "unknown": 1}])
def test_corrupt_host_settings_never_become_config_injection(standalone, settings):
    write_json(standalone.store.directory / "host-settings.json", settings)
    with pytest.raises(Failure) as error:
        standalone.host_settings()
    assert error.value.code == "invalid-state"


def test_private_config_change_does_not_touch_legacy_store(standalone):
    assert standalone.native(["config", "set", "name", "CLI host"])["name"] == "CLI host"
    assert standalone.native(["config", "set", "port", "54089"])["port"] == 54089
    assert not (standalone.project_root / ".local/config.json").exists()


def test_cancelled_connect_does_not_start_process(standalone, monkeypatch):
    cancel = threading.Event(); cancel.set()
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("must not spawn"))
    with pytest.raises(Failure) as error:
        standalone.start_viewer("192.0.2.10:53989", cancel=cancel)
    assert error.value.code == "cancelled"


def test_process_identity_mismatch_never_terminates_process(standalone):
    process = psutil.Process()
    write_json(standalone.store.directory / "viewer-process.json", {
        "pid": process.pid, "created": process.create_time() - 1, "executable": process.exe()})
    with pytest.raises(Failure) as error:
        standalone.stop_viewer()
    assert error.value.code == "ownership-mismatch"
    assert process.is_running()


def test_unrelated_process_survives_owned_viewer_stop(standalone):
    unrelated = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    owned = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        standalone._save_process("viewer", owned)
        other = StandaloneBackend(project_root=standalone.project_root, platform="win32")
        assert other.stop_viewer()["viewer"] == "stopped"
        owned.wait(timeout=5)
        assert unrelated.poll() is None
        assert other.stop_viewer()["viewer"] == "not_owned"
    finally:
        for child in [unrelated, owned]:
            if child.poll() is None:
                child.terminate(); child.wait(timeout=5)


def test_pending_approval_uses_exact_id_and_pin_is_not_logged(standalone, monkeypatch):
    calls = []
    monkeypatch.setattr(standalone, "_admin", lambda: SimpleNamespace(request=lambda *a, **k: calls.append(a) or {"status": True}))
    standalone.approval_pin = "2468"
    result = perform(standalone, parse(["devices", "approve", "a" * 32]))
    assert result["ok"]
    assert calls[0][2]["pairing_id"] == "a" * 32
    assert calls[0][2]["pin"] == "2468"
    assert standalone.approval_pin is None
    assert "2468" not in json.dumps(result)
    assert "2468" not in (standalone.store.directory / "events.jsonl").read_text()


def test_unknown_request_id_is_rejected_before_admin(standalone, monkeypatch):
    monkeypatch.setattr(standalone, "_admin", lambda: pytest.fail("must not send"))
    with pytest.raises(Failure):
        standalone.native(["devices", "approve", "partial"])


def test_pair_pin_not_in_argv_plan_or_store(standalone, monkeypatch):
    seen = []
    monkeypatch.setattr(standalone, "pair", lambda target, pin, cancel: seen.append((target,pin)) or {"paired": True})
    standalone.pair_pin = "2468"
    result = perform(standalone, parse(["pair", "192.0.2.10:53989"]))
    assert seen == [("192.0.2.10:53989", "2468")]
    assert standalone.pair_pin is None
    assert "2468" not in json.dumps(result)
    assert "2468" not in (standalone.store.directory / "events.jsonl").read_text()


def test_diagnostic_does_not_create_admin_credentials(standalone, monkeypatch):
    monkeypatch.setattr(standalone, "_credential", lambda *a, **k: pytest.fail("must not create credentials"))
    assert standalone.doctor()["host"]["running"] is False


def test_admin_rejects_non_api_path(tmp_path):
    admin = HostAdmin(tmp_path / "not-read.pem", 53990, "synthetic-test-value")
    with pytest.raises(Failure) as error:
        admin.request("POST", "/outside")
    assert error.value.code == "invalid-argument"

def test_low_latency_profile_round_trip(standalone):
    result=perform(standalone,parse(['profiles','add','fast','--resolution','3840x2160','--fps','60','--no-vsync','--no-pacing']))
    assert result['ok']
    plan=standalone.connect_plan('192.0.2.10','fast')
    assert '--no-vsync' in plan['argv'] and '--no-frame-pacing' in plan['argv']
    assert plan['argv'][plan['argv'].index('--fps')+1]=='60'
