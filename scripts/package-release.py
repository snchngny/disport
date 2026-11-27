"""Build a source-only Release ZIP from an explicit public-file allowlist."""
from pathlib import Path
import hashlib
import re
import zipfile

ROOT = Path(__file__).resolve().parents[1]
FILES = ("pyproject.toml", "uv.lock", "README.md", "LICENSE", "THIRD_PARTY_NOTICES.md",
         "disport", "disport.ps1", "disport.command", "start.cmd")


def build(root=ROOT):
    version = re.search(r'^version = "([0-9]+\.[0-9]+\.[0-9]+)"',
                        (root / "pyproject.toml").read_text(encoding="utf-8"), re.M).group(1)
    paths = [root / name for name in FILES]
    for directory in ("src", "scripts", "tests"):
        paths.extend(path for path in (root / directory).rglob("*.py")
                     if "__pycache__" not in path.parts)
    destination = root / "dist"
    destination.mkdir(exist_ok=True)
    archive = destination / f"disport-{version}.zip"
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as bundle:
        for path in sorted(paths):
            if path.is_symlink() or not path.is_file():
                raise RuntimeError("Public package source is missing or symbolic")
            name = path.relative_to(root).as_posix()
            entry = zipfile.ZipInfo(f"disport-{version}/{name}", date_time=(2026, 1, 1, 0, 0, 0))
            entry.compress_type = zipfile.ZIP_DEFLATED
            entry.create_system = 3
            entry.external_attr = (0o100755 if name in {"disport", "disport.command"} else 0o100644) << 16
            data = path.read_bytes().replace(b"\r\n", b"\n")
            if name.endswith(".cmd"):
                data = data.replace(b"\n", b"\r\n")
            bundle.writestr(entry, data)
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    (destination / "SHA256SUMS").write_text(f"{digest}  {archive.name}\n", encoding="ascii")
    return archive


if __name__ == "__main__":
    print(build().name)
