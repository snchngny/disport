from textual.widgets import Input, OptionList, Select, Static
import pytest

from disport.backend import Backend, Store
from disport.tui import DisportApp, Form, HOME, MENU, PermissionScreen
from test_backend import FakeRunner


def make_backend(tmp_path, monkeypatch):
    monkeypatch.delenv("DESKPORT_RUNTIME", raising=False)
    exe = tmp_path / "DeskPort.exe"
    exe.write_bytes(b"fixture")
    backend = Backend(Store(tmp_path / "state"), FakeRunner(), platform="win32")
    backend.project_root = tmp_path
    backend.configure_runtime(str(exe))
    return backend


async def choose(app, pilot, action):
    if app.section != "home":
        await pilot.press("escape")
        await pilot.pause()
    menu = app.query_one("#menu", OptionList)
    section, index = MENU[action]
    if section == "shortcut":
        await pilot.press(index)
        await pilot.pause()
        return
    if section == "home":
        menu.highlighted = index
    else:
        menu.highlighted = [key for key, _ in HOME].index(section)
        menu.focus()
        await pilot.press("enter")
        await pilot.pause()
        menu = app.query_one("#menu", OptionList)
        menu.highlighted = index + 1  # submenu row zero returns to the home menu
    menu.focus()
    await pilot.press("enter")
    await pilot.pause()


async def test_workspace_menu_preserves_mac_folder_and_dispatches_once(tmp_path, monkeypatch):
    from disport.standalone import StandaloneBackend, write_json
    from disport.workspace import profile_path
    backend = StandaloneBackend(project_root=tmp_path, platform="darwin")
    write_json(profile_path(tmp_path, "windows"), {})
    calls = []
    async with DisportApp(backend).run_test(size=(110, 45)) as pilot:
        app = pilot.app
        await app.workers.wait_for_complete()
        monkeypatch.setattr(app, "dispatch", lambda argv: calls.append(argv))
        await choose(app, pilot, "workspace-open")
        assert app.screen.query_one("#field-0", Select).value == "windows"
        app.screen.query_one("#field-1", Input).value = "/Users/example/日本語 folder"
        await pilot.click("#submit")
        assert calls == [["workspace", "open", "--profile", "windows", "--cwd", "/Users/example/日本語 folder"]]


async def test_tui_status_uses_backend_and_remains_responsive(tmp_path, monkeypatch):
    backend = make_backend(tmp_path, monkeypatch)
    async with DisportApp(backend).run_test(size=(110, 35)) as pilot:
        app = pilot.app
        await app.workers.wait_for_complete()
        await choose(app, pilot, "status")
        await app.workers.wait_for_complete()
        assert backend.runner.calls[-1][1:] == ["status", "--json"]
        assert not app.busy
        assert "status" in str(app.query_one("#command", Static).render())
        app.save_screenshot(filename="tui.svg", path=str(tmp_path))


async def test_permissions_selection_opens_only_requested_settings(tmp_path, monkeypatch):
    backend = make_backend(tmp_path, monkeypatch)
    backend.platform = "darwin"
    async with DisportApp(backend).run_test(size=(110, 35)) as pilot:
        app = pilot.app
        await app.workers.wait_for_complete()
        await choose(app, pilot, "permissions")
        assert isinstance(app.screen, PermissionScreen)
        await pilot.click("#permission-input")
        await app.workers.wait_for_complete()
        assert backend.runner.calls[-1][0] == "/usr/bin/open"
        assert backend.runner.calls[-1][1].endswith("Privacy_Accessibility")


async def test_profile_validation_error_does_not_exit_ui(tmp_path, monkeypatch):
    backend = make_backend(tmp_path, monkeypatch)
    async with DisportApp(backend).run_test(size=(110, 45)) as pilot:
        app = pilot.app
        await app.workers.wait_for_complete()
        await choose(app, pilot, "profile-add")
        app.screen.query_one("#field-2", Input).value = "not-an-integer"
        await pilot.click("#submit")
        await app.workers.wait_for_complete()
        assert not app.busy
        assert backend.store.load()["profiles"] == {}
        assert app.query_one("#menu", OptionList)


async def test_connect_uses_saved_choices_and_resident_guard(tmp_path, monkeypatch):
    backend = make_backend(tmp_path, monkeypatch)
    backend.store.update(lambda data: data["targets"].update(imac="192.0.2.10"))
    async with DisportApp(backend).run_test(size=(110, 45)) as pilot:
        app = pilot.app
        await app.workers.wait_for_complete()
        await choose(app, pilot, "connect")
        assert isinstance(app.screen.query_one("#field-0"), Select)
        assert app.screen.query_one("#field-0", Select).value == "imac"
        await pilot.click("#submit")
        await app.workers.wait_for_complete()
        assert backend.viewer is None
        assert not app.busy


async def test_quit_does_not_disconnect_previous_cli_session(tmp_path, monkeypatch):
    backend = make_backend(tmp_path, monkeypatch)
    def forbidden():
        raise AssertionError("A new TUI must not disconnect an earlier CLI's viewer on exit")
    monkeypatch.setattr(backend, "stop_viewer", forbidden)
    async with DisportApp(backend).run_test(size=(110, 45)) as pilot:
        await pilot.app.workers.wait_for_complete()
        await pilot.press("q")


async def test_share_stop_requires_confirmation(tmp_path, monkeypatch):
    backend = make_backend(tmp_path, monkeypatch)
    async with DisportApp(backend).run_test(size=(110, 35)) as pilot:
        app = pilot.app
        await app.workers.wait_for_complete()
        count = len(backend.runner.calls)
        await choose(app, pilot, "share-stop")
        assert isinstance(app.screen, Form)
        assert len(backend.runner.calls) == count
        await pilot.click("#cancel")
        assert len(backend.runner.calls) == count


@pytest.mark.parametrize("size", [(80, 24), (120, 40)])
async def test_terminal_sizes_and_keyboard_navigation(tmp_path, monkeypatch, size):
    backend = make_backend(tmp_path, monkeypatch)
    async with DisportApp(backend).run_test(size=size) as pilot:
        app = pilot.app
        await app.workers.wait_for_complete()
        await pilot.press("down", "up", "enter")
        await app.workers.wait_for_complete()
        assert not app.busy
        assert app.query_one("#menu", OptionList).size.width >= 26

async def test_independent_tui_selects_existing_screen_from_choices(tmp_path, monkeypatch):
    from disport.standalone import StandaloneBackend
    backend=StandaloneBackend(project_root=tmp_path,platform='darwin')
    monkeypatch.setattr(backend,'displays',lambda:[{'id':'mac:42','name':'Built-in','width':5120,'height':2880,'primary':True}])
    async with DisportApp(backend).run_test(size=(110,45)) as pilot:
        app=pilot.app
        await app.workers.wait_for_complete()
        await choose(app,pilot,'display-select')
        assert app.screen.query_one('#field-0',Select).value=='mac:42'
        await pilot.click('#submit')
        await app.workers.wait_for_complete()
        assert backend.selected_display()['id']=='mac:42'
        assert not app.busy

async def test_registered_connection_keeps_existing_two_step_form(tmp_path, monkeypatch):
    from disport.standalone import StandaloneBackend
    backend = StandaloneBackend(project_root=tmp_path, platform='win32')
    backend.store.update(lambda data: (data['targets'].update(imac='192.0.2.10'), data['profiles'].update({'lan1080': {'resolution':'1920x1080','fps':30}, 'lan4k-fast': {'resolution':'3840x2160','fps':60,'vsync':False,'pacing':False}})))
    calls=[]
    monkeypatch.setattr(backend, 'start_viewer', lambda target, profile, cancel=None: calls.append((target,profile)) or {'viewer':'started'})
    async with DisportApp(backend).run_test(size=(110,45)) as pilot:
        app=pilot.app
        await app.workers.wait_for_complete()
        await pilot.press('enter')
        await pilot.pause()
        assert app.screen.query_one('#field-0', Select).value == 'imac'
        assert app.screen.query_one('#field-1', Select).value == 'lan1080'
        await pilot.press('enter')
        await app.workers.wait_for_complete()
        assert calls == [('imac','lan1080')]


async def test_home_has_six_prioritized_choices_and_escape_returns_from_submenu(tmp_path, monkeypatch):
    from disport.standalone import StandaloneBackend
    backend = StandaloneBackend(project_root=tmp_path, platform="darwin")
    async with DisportApp(backend).run_test(size=(100, 35)) as pilot:
        app = pilot.app
        await app.workers.wait_for_complete()
        menu = app.query_one("#menu", OptionList)
        assert menu.option_count == 6
        assert [action for action, _ in HOME] == ["connect", "share", "workspace", "targets", "settings", "updates"]
        await choose(app, pilot, "workspace-open")
        assert app.section == "workspace"
        assert app.screen.query_one("#field-1", Input)
        await pilot.press("escape")
        await pilot.press("escape")
        assert app.section == "home"


async def test_quick_actions_and_update_apply_confirmation(tmp_path, monkeypatch):
    backend = make_backend(tmp_path, monkeypatch)
    calls = []
    async with DisportApp(backend).run_test(size=(100, 35)) as pilot:
        app = pilot.app
        await app.workers.wait_for_complete()
        monkeypatch.setattr(app, "dispatch", lambda argv: calls.append(argv))
        await pilot.press("d")
        assert calls[-1] == ["disconnect"]
        await pilot.press("m")
        assert app.section == "workspace"
        await pilot.press("escape")
        await pilot.press("u")
        assert calls[-1] == ["update", "check"]
        app.update_preview = {"latest_version": "0.5.0", "release_notes": "release notes", "update_available": True}
        await choose(app, pilot, "update-apply")
        assert isinstance(app.screen, Form)
        assert "0.5.0" in str(app.screen.message)
        assert "release notes" in str(app.screen.message)
        await pilot.click("#submit")
        assert calls[-1] == ["update", "apply", "--expected-version", "0.5.0"]


async def test_submenu_back_row_restores_home(tmp_path, monkeypatch):
    backend = make_backend(tmp_path, monkeypatch)
    async with DisportApp(backend).run_test(size=(100, 35)) as pilot:
        app = pilot.app
        await app.workers.wait_for_complete()
        menu = app.query_one("#menu", OptionList)
        menu.highlighted = 1
        await pilot.press("enter")
        await pilot.pause()
        menu = app.query_one("#menu", OptionList)
        menu.highlighted = 0
        await pilot.press("enter")
        assert app.section == "home"
        assert menu.option_count == 6
