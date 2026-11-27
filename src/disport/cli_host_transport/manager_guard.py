"""macOS: own the per-call Distant manager even if its terminal client dies."""
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading


def main():
    parent = int(sys.argv[1])
    binary, runtime_arg = sys.argv[2:4]
    runtime = Path(runtime_arg)
    stopped = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stopped.set())
    signal.signal(signal.SIGINT, lambda *_: stopped.set())
    manager = subprocess.Popen([binary, '--log-level', 'off', 'manager', 'listen',
        '--access', 'owner', '--unix-socket', str(runtime / 'manager.sock')],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        while os.getppid() == parent and manager.poll() is None and not stopped.wait(.25):
            pass
    finally:
        if manager.poll() is None:
            manager.terminate()
        try:
            manager.wait(timeout=5)
        except subprocess.TimeoutExpired:
            manager.kill(); manager.wait()
        # Only known files in this private, per-call runtime directory.
        for filename in ('manager.sock', 'cache.toml'):
            (runtime / filename).unlink(missing_ok=True)
        try: runtime.rmdir()
        except OSError: pass


if __name__ == '__main__':
    main()
