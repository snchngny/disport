"""Assemble independent OSS components on Intel Big Sur; no GUI app install."""
import argparse
import hashlib
import json
import pathlib
import platform
import plistlib
import shutil
import subprocess
import sys
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parents[1]
URL = "https://github.com/moonlight-stream/moonlight-qt/releases/download/v6.1.0/Moonlight-6.1.0.dmg"
SHA256 = "d494740eead8ad4e620cdc8feedb56083bc29cabbbeef34cb82585fd87725fa2"
# Hash recorded by Homebrew/homebrew-cask commit b3aa32a45349e4e62e4ba3a33a98d380d50e9152.


def digest(path):
    result = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            result.update(block)
    return result.hexdigest()


def run(args):
    return subprocess.run(args, check=True, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, timeout=120)


def prepare(source):
    if sys.platform != "darwin" or platform.machine() != "x86_64":
        raise RuntimeError("This recipe targets the Intel iMac")
    source = source.resolve()
    if source.name != "Sunshine.app" or not (source / "Contents/MacOS/Sunshine").is_file():
        raise RuntimeError("Supply only the already verified Sunshine compatibility component bundle")
    root = ROOT / ".local/runtime"
    if (root / "manifest.json").exists():
        raise RuntimeError("Inspect the existing manifest; do not overwrite prepared components")
    run(["/usr/bin/codesign", "--verify", "--deep", "--strict", str(source)])
    cache = root / "downloads"
    cache.mkdir(parents=True, exist_ok=True)
    archive = cache / "Moonlight-6.1.0.dmg"
    if not archive.exists():
        with urllib.request.urlopen(URL, timeout=60) as response, archive.open("xb") as out:
            total = 0
            while block := response.read(1024 * 1024):
                total += len(block)
                if total > 100 * 1024 * 1024:
                    raise RuntimeError("Viewer download exceeds the limit")
                out.write(block)
    if digest(archive) != SHA256:
        raise RuntimeError("Viewer disk image SHA256 mismatch")
    host = root / "macos/host/Sunshine.app"
    host.parent.mkdir(parents=True, exist_ok=True)
    if host.exists():
        raise RuntimeError("Prepared host bundle exists; inspect saved state")
    run(["/usr/bin/ditto", str(source), str(host)])
    run(["/usr/bin/codesign", "--verify", "--deep", "--strict", str(host)])
    mount = root / "mount-moonlight"
    mount.mkdir()
    attached = False
    try:
        run(["/usr/bin/hdiutil", "attach", "-readonly", "-nobrowse", "-mountpoint", str(mount), str(archive)])
        attached = True
        source_viewer = mount / "Moonlight.app"
        info = plistlib.loads((source_viewer / "Contents/Info.plist").read_bytes())
        if info.get("CFBundleIdentifier") != "com.moonlight-stream.Moonlight":
            raise RuntimeError("Unexpected viewer bundle identity")
        minimum = tuple(map(int, info["LSMinimumSystemVersion"].split('.')))
        if minimum > (11, 7, 11):
            raise RuntimeError("Viewer does not support this Big Sur target")
        viewer = root / "macos/viewer/Moonlight.app"
        viewer.parent.mkdir(parents=True, exist_ok=True)
        run(["/usr/bin/ditto", str(source_viewer), str(viewer)])
        run(["/usr/bin/codesign", "--verify", "--deep", "--strict", str(viewer)])
        # Assess the official viewer; do not remove quarantine or bypass Gatekeeper.
        run(["/usr/sbin/spctl", "--assess", "--type", "execute", str(viewer)])
    finally:
        if attached:
            run(["/usr/bin/hdiutil", "detach", str(mount)])
    host_binary = host / "Contents/MacOS/Sunshine"
    viewer_binary = viewer / "Contents/MacOS/Moonlight"
    manifest = {"schema": 1, "platform": "darwin",
        "host": {"provider": "Sunshine compatibility component", "version": "imac.10-host",
                 "path": host_binary.relative_to(root).as_posix(), "sha256": digest(host_binary),
                 "source": "https://github.com/snchngny/deskport/releases/tag/v2.9.0-imac.10"},
        "viewer": {"provider": "Moonlight/SDL", "version": "6.1.0", "path": viewer_binary.relative_to(root).as_posix(),
                   "sha256": digest(viewer_binary), "archive_sha256": SHA256, "source": URL},
        "installed_deskport_required": False, "gui_client_copied": False,
        "host_signature_preserved": True, "viewer_gatekeeper_verified": True}
    (root / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    print(json.dumps({"status": "prepared", "installed_deskport_required": False,
                      "host_signature_preserved": True, "viewer_gatekeeper_verified": True}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--host-bundle", type=pathlib.Path, required=True)
    prepare(parser.parse_args().host_bundle)
