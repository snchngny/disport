"""Install pinned upstream Distant binary; no startup/firewall/account changes."""
import argparse
import hashlib
import os
from pathlib import Path
import sys
import urllib.request

from disport.agent import ARTIFACTS, VERSION


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--platform", choices=ARTIFACTS, default=sys.platform)
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    name, expected = ARTIFACTS[args.platform]
    target = root / ".local/runtime/agent" / name
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if target.exists():
        if hashlib.sha256(target.read_bytes()).hexdigest() != expected:
            raise SystemExit("既存部品が不一致です。上書きしません")
        print("verified-existing")
        return
    request = urllib.request.Request(
        f"https://github.com/chipsenkbeil/distant/releases/download/v{VERSION}/{name}",
        headers={"User-Agent": "disport"})
    with urllib.request.urlopen(request, timeout=60) as response:
        data = response.read(64 * 1024 * 1024 + 1)
    if hashlib.sha256(data).hexdigest() != expected:
        raise SystemExit("SHA-256不一致です。配置しません")
    with target.open("xb") as stream:
        stream.write(data)
    if args.platform == "darwin" and os.name != "nt":
        target.chmod(0o700)
    print("installed-verified")


if __name__ == "__main__":
    main()
