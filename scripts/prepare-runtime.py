"""Prepare OSS components under this prototype, without installing desktop apps."""
import argparse
import hashlib
import json
import pathlib
import shutil
import stat
import sys
import urllib.request
import zipfile

ROOT = pathlib.Path(__file__).resolve().parents[1]
VIEWER_URL = "https://github.com/moonlight-stream/moonlight-qt/releases/download/v6.2.0/MoonlightPortable-x64-6.2.0.zip"
VIEWER_SHA256 = "6f91d268b41ed5ca8066d9d7578dc403b8db190991ff48f00b1700465f8f7ebf"
HOST_SHA256 = "747e84142132728a28c683fab71573a09b6bf89002c4fe9acfbc4874b5a36d8b"


def digest(path):
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def prepare(host_tree):
    if sys.platform != "win32":
        raise RuntimeError("This entry prepares Windows x64 only")
    root = ROOT / ".local/runtime"
    if (root / "manifest.json").exists():
        raise RuntimeError("Inspect the existing manifest; do not overwrite prepared runtimes")
    host_tree = host_tree.resolve()
    host = host_tree / "host/deskport-host.exe"
    if not host.is_file() or digest(host) != HOST_SHA256:
        raise RuntimeError("Compatibility host does not match the previously verified imac.10 component")
    cache = root / "downloads"
    cache.mkdir(parents=True, exist_ok=True)
    archive = cache / "MoonlightPortable-x64-6.2.0.zip"
    if not archive.exists():
        with urllib.request.urlopen(VIEWER_URL, timeout=60) as response, archive.open("xb") as out:
            total = 0
            while chunk := response.read(1024 * 1024):
                total += len(chunk)
                if total > 100 * 1024 * 1024:
                    raise RuntimeError("Viewer download exceeds the limit")
                out.write(chunk)
    if digest(archive) != VIEWER_SHA256:
        raise RuntimeError("Viewer SHA256 mismatch; nothing will be executed")
    viewer_root = root / "windows/viewer"
    viewer_root.mkdir(parents=True, exist_ok=False)
    with zipfile.ZipFile(archive) as z:
        if sum(item.file_size for item in z.infolist()) > 512 * 1024 * 1024:
            raise RuntimeError("Viewer archive exceeds expansion limit")
        for item in z.infolist():
            path = pathlib.PurePosixPath(item.filename)
            if path.is_absolute() or ".." in path.parts or "\\" in item.filename or ":" in item.filename or stat.S_ISLNK(item.external_attr >> 16):
                raise RuntimeError("Unsafe viewer archive entry")
        z.extractall(viewer_root)
    viewer = viewer_root / "Moonlight.exe"
    if not viewer.is_file():
        raise RuntimeError("Portable viewer executable missing")
    host_root = root / "windows/host"
    host_root.mkdir(parents=True, exist_ok=False)
    shutil.copy2(host, host_root / host.name)
    shutil.copytree(host.parent / "assets", host_root / "assets")
    shutil.copytree(host_tree / "licenses", host_root / "licenses")
    manifest = {"schema": 1, "platform": "win32",
        "viewer": {"provider": "Moonlight/SDL", "version": "6.2.0", "path": viewer.relative_to(root).as_posix(),
                   "sha256": digest(viewer), "archive_sha256": VIEWER_SHA256, "source": VIEWER_URL},
        "host": {"provider": "Sunshine compatibility component", "version": "imac.10-host",
                 "path": (host_root / host.name).relative_to(root).as_posix(), "sha256": HOST_SHA256,
                 "source": "https://github.com/snchngny/deskport/releases/tag/v2.9.0-imac.10"},
        "installed_deskport_required": False, "gui_client_copied": False,
        "note": "Only the already built, licensed Sunshine host component is reused. No GUI client, settings or credentials copied."}
    (root / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    print(json.dumps({"status": "prepared", "components": ["Sunshine host", "Moonlight/SDL viewer"],
                      "installed_deskport_required": False}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--compat-host-tree", type=pathlib.Path, required=True)
    prepare(parser.parse_args().compat_host_tree)
