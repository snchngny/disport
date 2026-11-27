from pathlib import Path
import shlex
import sys

import pytest

from disport import workspace
from disport.backend import Failure
from disport.standalone import write_json


def profile():
    return {"host": "192.0.2.20", "port": 18971, "server_cert": "-----BEGIN CERTIFICATE-----fixture",
            "python": "C:/Python/python.exe", "root": "C:/windows-cli-host",
            "workspace_python": "C:/DeskPort/python.exe", "workspace_script": "C:/windows-cli-host/workspace_session.py",
            "executor_profile": "C:/private/imac.json", "credential_service": "test", "credential_user": "windows"}


def test_launcher_preserves_selected_folder_and_shell_metacharacters(tmp_path):
    directory = tmp_path / "日本語 folder '; echo should-not-run"
    directory.mkdir()
    lines = workspace.launcher_text(tmp_path, "windows", directory).splitlines()
    assert shlex.split(lines[2]) == ["cd", str(directory), "||", "exit", "1"]
    command = shlex.split(lines[3])
    assert command[-2:] == ["--cwd", str(directory)]
    assert command[:4] == [str(tmp_path / ".venv/bin/python"), "-m", "disport", "workspace"]


def test_never_falls_back_to_local_windows_shell(tmp_path, monkeypatch):
    monkeypatch.setattr(workspace.sys, "platform", "win32")
    with pytest.raises(Failure) as error:
        workspace.run(tmp_path, "windows", tmp_path)
    assert error.value.code == "workspace-platform"


def test_profile_rejects_plaintext_credentials(tmp_path):
    data = profile()
    data["key"] = "not-a-real-secret"
    write_json(workspace.profile_path(tmp_path, "windows"), data)
    with pytest.raises(Failure):
        workspace.load_profile(tmp_path, "windows")


def test_native_codex_not_shadowed_and_shell_setup_idempotent(tmp_path, monkeypatch):
    root = tmp_path / "project"
    root.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    write_json(workspace.profile_path(root, "windows"), profile())
    monkeypatch.setattr(workspace.sys, "platform", "darwin")
    monkeypatch.setattr(workspace.shutil, "which", lambda _: "/usr/local/bin/codex")
    one = workspace.install_shell(root, home=home)
    two = workspace.install_shell(root, home=home)
    assert one["commands_installed"] == ["disport-codex"]
    assert not (home / ".local/bin/codex").exists()
    assert (home / ".zshrc").read_text().count("# >>> disport PATH >>>") == 1


def test_open_terminal_requires_host_and_no_automation_permissions(tmp_path, monkeypatch):
    monkeypatch.setattr(workspace.sys, "platform", "darwin")
    monkeypatch.setattr(workspace, "health", lambda *args: {"reachable": True})
    monkeypatch.setattr(workspace.executor, "start", lambda *args: {"running": True})
    calls = []
    monkeypatch.setattr(workspace.subprocess, "run", lambda argv, **kwargs: calls.append(argv))
    data = workspace.open_terminal(tmp_path, "windows", tmp_path)
    assert data["terminal_opened"]
    assert calls[0][:3] == ["/usr/bin/open", "-a", "Terminal"]
    assert "osascript" not in calls[0]


def test_missing_directory_never_opens_home_instead(tmp_path):
    with pytest.raises(Failure) as error:
        workspace.directory_path(tmp_path / "missing")
    assert error.value.code == "workspace-directory"
