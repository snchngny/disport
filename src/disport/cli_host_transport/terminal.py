"""Byte-transparent terminal adapter for Distant's existing JSON-lines API."""
from contextlib import contextmanager
import json
import os
import shutil
import subprocess
import sys
import threading


@contextmanager
def raw_terminal():
    if os.name == 'nt':
        import ctypes
        from ctypes import wintypes
        api = ctypes.windll.kernel32
        api.GetStdHandle.restype = wintypes.HANDLE
        api.GetConsoleMode.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
        api.SetConsoleMode.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        handles = [(api.GetStdHandle(-10), True), (api.GetStdHandle(-11), False)]
        saved = []
        for handle, is_input in handles:
            mode = wintypes.DWORD()
            if api.GetConsoleMode(handle, ctypes.byref(mode)):
                saved.append((handle, mode.value))
                value = ((mode.value & ~(1 | 2 | 4)) | 0x200) if is_input else mode.value | 4
                if not api.SetConsoleMode(handle, value): raise ctypes.WinError()
        try:
            yield
        finally:
            for handle, mode in saved: api.SetConsoleMode(handle, mode)
    else:
        import termios
        import tty
        fd = sys.stdin.fileno()
        saved = termios.tcgetattr(fd)
        tty.setraw(fd)
        try:
            yield
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, saved)


def attach(binary, network, cache, connection, command):
    api = subprocess.Popen([str(binary), '--log-level', 'off', 'api', *network,
        '--cache', str(cache), '--connection', str(connection)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    lock = threading.Lock()
    stopped = threading.Event()
    spawned = threading.Event()
    process_id = None
    counter = 0

    def send(payload):
        nonlocal counter
        with lock:
            counter += 1
            api.stdin.write((json.dumps({'id': str(counter), 'payload': payload}) + '\n').encode())
            api.stdin.flush()

    def size():
        cols, rows = shutil.get_terminal_size((100, 30))
        return {'rows': rows, 'cols': cols, 'pixel_width': 0, 'pixel_height': 0}

    def input_worker():
        spawned.wait()
        try:
            while not stopped.is_set():
                data = os.read(sys.stdin.fileno(), 1024)
                if not data: break
                send({'type': 'proc_stdin', 'id': process_id, 'data': list(data)})
        except (OSError, ValueError):
            pass

    def resize_worker():
        spawned.wait()
        previous = size()
        try:
            while not stopped.wait(.2):
                current = size()
                if current != previous:
                    send({'type': 'proc_resize_pty', 'id': process_id, 'size': current})
                    previous = current
        except (OSError, ValueError):
            pass

    try:
        # `distant api` authenticates to its private local manager before it
        # accepts protocol envelopes. This is separate from server auth.
        while True:
            event = json.loads(api.stdout.readline(1024 * 1024))
            if event['type'] == 'auth_initialization' and event['methods'] == ['none']:
                api.stdin.write(b'{"type":"auth_initialization_response","methods":["none"]}\n')
                api.stdin.flush()
            elif event['type'] == 'auth_finished':
                break
            elif event['type'] != 'auth_start_method':
                raise RuntimeError('Unexpected local manager authentication')
        with raw_terminal():
            send({'type': 'proc_spawn', 'cmd': command, 'pty': size(),
                'environment': {'TERM': 'xterm-256color'}})
            threading.Thread(target=input_worker, daemon=True).start()
            threading.Thread(target=resize_worker, daemon=True).start()
            while True:
                line = api.stdout.readline(1024 * 1024)
                if not line: return 1
                event = json.loads(line)['payload']
                kind = event['type']
                if kind == 'proc_spawned':
                    process_id = event['id']; spawned.set()
                elif kind in ('proc_stdout', 'proc_stderr'):
                    os.write(sys.stdout.fileno(), bytes(event['data']))
                elif kind == 'proc_done':
                    return 0 if event['success'] else event.get('code', 1)
                elif kind == 'error':
                    return 1
    finally:
        stopped.set()
        if process_id is not None and api.poll() is None:
            try: send({'type': 'proc_kill', 'id': process_id})
            except (OSError, ValueError): pass
        if api.poll() is None: api.terminate()
        api.wait(timeout=10)
