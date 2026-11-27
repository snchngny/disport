import configparser
import json
import threading
from pathlib import Path

import pytest

from disport.backend import Failure
from disport.protocol.identity import Identity, pem_value, qt_bytes, read_settings
from disport.protocol.http_client import NvHTTP
from disport.standalone import StandaloneBackend, HostAdmin


def test_native_qsettings_identity_roundtrip(tmp_path):
    path = tmp_path / "Moonlight.ini"
    first = Identity(path)
    before = path.read_bytes()
    second = Identity(path)
    assert first.cert_pem == second.cert_pem
    assert first.key_pem == second.key_pem
    assert pem_value(qt_bytes(first.cert_pem)) == first.cert_pem
    assert first.certificate.serial_number > 0
    assert path.read_bytes() == before


def test_partial_identity_is_never_regenerated(tmp_path):
    path = tmp_path / "Moonlight.ini"
    path.write_text("[General]\nuniqueid=synthetic-id\n")
    before = path.read_bytes()
    with pytest.raises(ValueError):
        Identity(path)
    assert path.read_bytes() == before


def test_existing_pin_cannot_be_replaced():
    http = NvHTTP("127.0.0.1", None, 53989)
    http.server_cert_pem = b"known public certificate fixture"
    with pytest.raises(ValueError):
        http.server_cert_pem = b"different public certificate fixture"
    assert http.server_cert_pem == b"known public certificate fixture"


def test_https_without_pin_cannot_send_a_request(monkeypatch):
    monkeypatch.setattr("http.client.HTTPSConnection", lambda *a, **k: pytest.fail("must not connect"))
    with pytest.raises(ValueError):
        NvHTTP("127.0.0.1", None, 53989).open_https("pair")


@pytest.mark.parametrize("content", [b"<!DOCTYPE root><root/>", b"<!ENTITY a 'b'><root/>", b"x" * (1024 * 1024 + 1)])
def test_untrusted_xml_and_oversize_responses_close_connection(monkeypatch, content):
    calls = []
    class Connection:
        def request(self, *args):pass
        def getresponse(self):return self
        status = 200
        def read(self, maximum):return content
        def close(self):calls.append("closed")
    monkeypatch.setattr("http.client.HTTPConnection", lambda *a, **k: Connection())
    with pytest.raises(ValueError):
        NvHTTP("127.0.0.1", None, 53989).open_http("serverinfo")
    assert calls == ["closed"]


def test_certificate_mismatch_never_sends_pairing_payload_and_removes_temp_key(tmp_path, monkeypatch):
    identity = Identity(tmp_path / "Moonlight.ini")
    temporary_paths = []
    class Context:
        check_hostname = True
        def load_cert_chain(self, cert, key):temporary_paths.extend([Path(cert), Path(key)])
    class Connection:
        sock = None
        def connect(self):self.sock = self
        def getpeercert(self, binary_form):return b"attacker certificate"
        def request(self, *args):pytest.fail("must not send before exact pin verification")
        def close(self):self.sock = None
    monkeypatch.setattr("ssl.create_default_context", lambda *a, **k: Context())
    monkeypatch.setattr("http.client.HTTPSConnection", lambda *a, **k: Connection())
    http = NvHTTP("127.0.0.1", identity, 53989)
    http.server_cert_pem = identity.cert_pem
    with pytest.raises(ValueError):http.open_https("pair", "phrase=pairchallenge")
    assert temporary_paths and all(not p.exists() for p in temporary_paths)


def test_cancelled_pair_does_not_create_identity_or_spawn_gui(tmp_path, monkeypatch):
    b = StandaloneBackend(project_root=tmp_path)
    event = threading.Event();event.set()
    monkeypatch.setattr("subprocess.Popen", lambda *a, **k: pytest.fail("must not spawn"))
    with pytest.raises(Failure) as error:b.pair("192.0.2.10:53989", "2468", event)
    assert error.value.code == "cancelled"
    assert not (tmp_path / ".local/standalone").exists()


@pytest.mark.parametrize(("platform", "organization"), [
    ("win32", "Moonlight Game Streaming Project"), ("darwin", "moonlight-stream.com")])
def test_gui_free_protocol_pair_saves_only_own_viewer_settings(tmp_path, monkeypatch, platform, organization):
    b = StandaloneBackend(project_root=tmp_path, platform=platform)
    monkeypatch.setattr("subprocess.Popen", lambda *a, **k: pytest.fail("pairing must not launch a GUI"))
    info = '<root status_code="200"><uniqueid>11111111-2222-3333-4444-555555555555</uniqueid><appversion>7.1.0</appversion></root>'
    monkeypatch.setattr(NvHTTP, "open_http", lambda *a, **k: info)
    monkeypatch.setattr("disport.protocol.pairing.pair", lambda http, identity, *a, **k: identity.cert_pem)
    result = b.pair("192.0.2.10:53989", "2468")
    assert result["paired"] and result["gui_used"] is False
    path = b.store.directory / "moonlight" / organization / "Moonlight.ini"
    parser = read_settings(path)
    assert parser["hosts"]["1\\manualport"] == "53989"
    assert parser["hosts"]["1\\manualaddress"] == "192.0.2.10"
    assert "2468" not in path.read_text()
    assert not (tmp_path / ".local/config.json").exists()
