from __future__ import annotations

import hashlib
import io
from pathlib import Path
import zipfile

import pytest

from disport import updater


def project(root: Path, version="0.4.0", marker="old"):
    (root / "src" / "disport").mkdir(parents=True, exist_ok=True)
    (root / "pyproject.toml").write_text(f'[project]\nname = "disport"\nversion = "{version}"\n', encoding="utf-8")
    (root / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    (root / "src" / "disport" / "module.py").write_text(marker, encoding="utf-8")


def archive(version="0.5.0", marker="new", extras=None):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("disport-release/pyproject.toml", f'[project]\nname = "disport"\nversion = "{version}"\n')
        zf.writestr("disport-release/uv.lock", "version = 1\n")
        zf.writestr("disport-release/src/disport/module.py", marker)
        for name, data in (extras or {}).items():
            zf.writestr(f"disport-release/{name}", data)
    return out.getvalue()


def setup_release(monkeypatch, blob, version="0.5.0"):
    digest = hashlib.sha256(blob).hexdigest()
    release = {"version": version, "version_key": updater._version(version),
        "archive": {"browser_download_url": f"https://github.com/snchngny/disport/releases/download/v{version}/disport-{version}.zip"},
        "sums": {"browser_download_url": f"https://github.com/snchngny/disport/releases/download/v{version}/SHA256SUMS"},
        "digest": f"sha256:{digest}", "release_url": f"https://github.com/snchngny/disport/releases/tag/v{version}",
        "release_notes": "notes"}
    monkeypatch.setattr(updater, "_latest_release", lambda: release)
    sums = f"{digest}  disport-{version}.zip\n".encode()
    monkeypatch.setattr(updater, "_request", lambda url, limit: (blob if url.endswith(f"disport-{version}.zip") else sums, url))
    return release


def mock_uv(monkeypatch, codes=(0,)):
    monkeypatch.setattr(updater.shutil, "which", lambda name: "uv-fixed")
    calls = []
    def run(*args, **kwargs):
        calls.append(args[0])
        code = codes[min(len(calls) - 1, len(codes) - 1)]
        return type("Result", (), {"returncode": code})()
    monkeypatch.setattr(updater.subprocess, "run", run)
    return calls


def test_check_reports_update_metadata(tmp_path, monkeypatch):
    project(tmp_path)
    release = {"version": "0.4.1", "version_key": (0, 4, 1),
        "release_url": "https://github.com/snchngny/disport/releases/tag/v0.4.1", "release_notes": "notes"}
    monkeypatch.setattr(updater, "_latest_release", lambda: release)
    result = updater.check(tmp_path)
    assert result["update_available"] is True
    assert result["release_notes"] == "notes"
    assert result["git_managed"] is False and result["method"] == "uv-source"


def test_check_does_not_offer_downgrade(tmp_path, monkeypatch):
    project(tmp_path, "0.5.0")
    monkeypatch.setattr(updater, "_latest_release", lambda: {"version": "0.4.9", "version_key": (0, 4, 9),
        "release_url": "https://github.com/snchngny/disport/releases/tag/v0.4.9", "release_notes": ""})
    assert updater.check(tmp_path)["update_available"] is False


def test_apply_updates_and_preserves_local_and_venv(tmp_path, monkeypatch):
    project(tmp_path)
    local = tmp_path / ".local" / "config.json"
    local.parent.mkdir()
    local.write_bytes(b'{"token":"secret"}')
    before = hashlib.sha256(local.read_bytes()).hexdigest()
    venv = tmp_path / ".venv" / "marker"
    venv.parent.mkdir()
    venv.write_text("keep")
    setup_release(monkeypatch, archive())
    calls = mock_uv(monkeypatch)
    result = updater.apply(tmp_path, expected_version="0.5.0")
    assert result == {"updated": True, "previous_version": "0.4.0", "current_version": "0.5.0", "restart_required": True}
    assert calls[0] == ["uv-fixed", "sync", "--frozen", "--no-dev"]
    assert (tmp_path / "src/disport/module.py").read_text() == "new"
    assert hashlib.sha256(local.read_bytes()).hexdigest() == before
    assert venv.read_text() == "keep"
    assert list((tmp_path / ".local" / "updates").glob("transaction-*/backup/src/disport/module.py"))


def test_git_checkout_rejected_before_network(tmp_path, monkeypatch):
    project(tmp_path)
    (tmp_path / ".git").mkdir()
    monkeypatch.setattr(updater, "_latest_release", lambda: pytest.fail("must not contact GitHub"))
    with pytest.raises(updater.Failure) as failure:
        updater.apply(tmp_path)
    assert failure.value.code == "git-managed"


def test_failed_sync_rolls_back_source_and_old_uv_sync(tmp_path, monkeypatch):
    project(tmp_path)
    setup_release(monkeypatch, archive())
    calls = mock_uv(monkeypatch, (1, 0))
    with pytest.raises(updater.Failure) as failure:
        updater.apply(tmp_path)
    assert failure.value.code == "sync-failed"
    assert calls == [["uv-fixed", "sync", "--frozen", "--no-dev"]] * 2
    assert updater._project_version(tmp_path) == "0.4.0"
    assert (tmp_path / "src/disport/module.py").read_text() == "old"
    results = list((tmp_path / ".local" / "updates").glob("transaction-*/result.json"))
    assert len(results) == 1 and '"dependencies_restored": true' in results[0].read_text(encoding="utf-8")


def test_failed_old_dependency_sync_is_reported(tmp_path, monkeypatch):
    project(tmp_path)
    setup_release(monkeypatch, archive())
    mock_uv(monkeypatch, (1, 1))
    with pytest.raises(updater.Failure) as failure:
        updater.apply(tmp_path)
    assert failure.value.code == "rollback-incomplete"
    result = next((tmp_path / ".local" / "updates").glob("transaction-*/result.json"))
    assert '"dependencies_restored": false' in result.read_text(encoding="utf-8")


def test_failed_expected_version_does_not_download(tmp_path, monkeypatch):
    project(tmp_path)
    setup_release(monkeypatch, archive())
    monkeypatch.setattr(updater, "_request", lambda *a: pytest.fail("must not download"))
    with pytest.raises(updater.Failure) as failure:
        updater.apply(tmp_path, expected_version="0.5.1")
    assert failure.value.code == "release-changed"


def test_same_version_does_not_download_assets(tmp_path, monkeypatch):
    project(tmp_path, "0.5.0")
    setup_release(monkeypatch, archive(), "0.5.0")
    monkeypatch.setattr(updater, "_request", lambda *a: pytest.fail("must not download assets"))
    assert updater.apply(tmp_path)["updated"] is False


def test_metadata_invalid_fails_before_network(tmp_path, monkeypatch):
    (tmp_path / "pyproject.toml").write_text("bad", encoding="utf-8")
    monkeypatch.setattr(updater, "_latest_release", lambda: pytest.fail("must not contact GitHub"))
    with pytest.raises(updater.Failure) as failure:
        updater.check(tmp_path)
    assert failure.value.code == "invalid-installation"


def test_release_updates_launcher_allowlist(tmp_path, monkeypatch):
    project(tmp_path)
    (tmp_path / "disport.ps1").write_text("old launcher", encoding="utf-8")
    setup_release(monkeypatch, archive(extras={"disport.ps1": "new launcher"}))
    mock_uv(monkeypatch)
    updater.apply(tmp_path)
    assert (tmp_path / "disport.ps1").read_text() == "new launcher"


@pytest.mark.parametrize("unsafe", ["../outside", "C:/outside", "CON.txt", "trailing./file"])
def test_zip_rejects_malicious_path_forms(tmp_path, unsafe):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as zf:
        zf.writestr(unsafe, "bad")
    with pytest.raises(updater.Failure) as failure:
        updater._validated_tree(out.getvalue(), "0.5.0", tmp_path)
    assert failure.value.code == "unsafe-archive"


def test_zip_rejects_backslash_path(tmp_path):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as zf:
        zf.writestr("dir/file", "bad")
    payload = out.getvalue().replace(b"dir/file", b"dir\\file")
    with pytest.raises(updater.Failure) as failure:
        updater._validated_tree(payload, "0.5.0", tmp_path)
    assert failure.value.code == "unsafe-archive"


def test_noncanonical_download_url_rejected(tmp_path, monkeypatch):
    project(tmp_path)
    release = setup_release(monkeypatch, archive())
    release["archive"]["browser_download_url"] = "https://user@github.com:443/snchngny/disport/releases/download/v0.5.0/disport-0.5.0.zip"
    with pytest.raises(updater.Failure) as failure:
        updater.apply(tmp_path)
    assert failure.value.code == "unsafe-download"


def test_managed_symlink_rejected(tmp_path, monkeypatch):
    project(tmp_path)
    outside = tmp_path.parent / "outside-src"
    outside.mkdir()
    target = tmp_path / "src"
    import shutil
    shutil.rmtree(target)
    target.symlink_to(outside, target_is_directory=True)
    monkeypatch.setattr(updater, "_latest_release", lambda: pytest.fail("must not contact GitHub"))
    with pytest.raises(updater.Failure) as failure:
        updater.check(tmp_path)
    assert failure.value.code == "unsafe-installation"


def test_incomplete_recovery_manifest_does_not_remove_files(tmp_path):
    project(tmp_path)
    updates = tmp_path / ".local" / "updates"
    tx = updates / "transaction-malformed"
    (tx / "backup").mkdir(parents=True)
    (tx / "transaction.json").write_text('{"status":"applying","existed":{}}', encoding="utf-8")
    with pytest.raises(updater.Failure) as failure:
        updater._recover_pending(tmp_path, updates)
    assert failure.value.code == "recovery-required"
    assert updater._project_version(tmp_path) == "0.4.0"
    assert (tmp_path / "src/disport/module.py").read_text() == "old"
