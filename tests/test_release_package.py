import importlib.util
from pathlib import Path
import zipfile


def test_release_keeps_posix_launchers_lf_and_excludes_private_data(tmp_path):
    spec = importlib.util.spec_from_file_location("package_release", Path(__file__).parents[1] / "scripts/package-release.py")
    package = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(package)
    for name in package.FILES:
        (tmp_path / name).write_bytes(b"example\r\n")
    (tmp_path / "pyproject.toml").write_text('[project]\nversion = "0.4.0"\n', encoding="utf-8")
    for name in ("src", "scripts", "tests", ".local"):
        (tmp_path / name).mkdir()
    (tmp_path / ".local/settings.json").write_text("private fixture", encoding="utf-8")
    (tmp_path / "src/example.py").write_bytes(b"# example\r\n")
    with zipfile.ZipFile(package.build(tmp_path)) as archive:
        assert archive.read("disport-0.4.0/disport") == b"example\n"
        assert archive.read("disport-0.4.0/disport.command") == b"example\n"
        assert archive.read("disport-0.4.0/start.cmd") == b"example\r\n"
        assert not any(".local" in name or ".venv" in name for name in archive.namelist())
