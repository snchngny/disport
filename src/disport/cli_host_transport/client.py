"""Terminal client: invoke Windows adapters through native Distant (no SSH)."""
import argparse
import json
import os
from pathlib import Path
import secrets
import shlex
import subprocess
import sys
import threading
import time

ROOT = Path(__file__).resolve().parent


def connect(binary, network, cache, profile, timeout=12):
    process = subprocess.Popen([str(binary), '--log-level', 'off', 'connect',
        *network, '--cache', str(cache), '--format', 'json',
        f"distant://{profile['host']}:{int(profile['port'])}"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        text=True, encoding='utf-8')
    timer = threading.Timer(timeout, process.kill)
    timer.start()
    try:
        connection = None
        initialization_count = 0
        method = None
        for line in process.stdout:
            event = json.loads(line)
            kind = event['type']
            answer = None
            if kind == 'auth_initialization':
                methods = ['none'] if initialization_count == 0 else ['static_key']
                initialization_count += 1
                if not all(m in event['methods'] for m in methods) or initialization_count > 2:
                    raise RuntimeError('Unsupported authentication')
                method = methods[0]
                answer = {'type': 'auth_initialization_response', 'methods': methods}
            elif kind == 'auth_start_method':
                method = event['method']
            elif kind == 'auth_challenge':
                if initialization_count != 2 or method != 'static_key' or len(event['questions']) != 1:
                    raise RuntimeError('Unexpected authentication challenge')
                answer = {'type': 'auth_challenge_response',
                    'answers': [profile['key']] * len(event['questions'])}
            elif kind == 'auth_verification':
                raise RuntimeError('Unexpected identity verification')
            elif kind == 'auth_error':
                raise RuntimeError('Authentication rejected')
            elif kind == 'connected':
                connection = event['id']
            if answer:
                process.stdin.write(json.dumps(answer) + '\n')
                process.stdin.flush()
        if process.wait() != 0 or connection is None:
            raise RuntimeError('Connection or authentication failed')
        return connection
    finally:
        timer.cancel()
        if process.poll() is None:
            process.kill()
        process.wait()
        process.stdin.close()
        process.stdout.close()


def invoke(profile, arguments, binary=None):
    from .tls_tunnel import Tunnel
    if arguments[:1] not in [[x] for x in ('new', 'attach', 'list', 'stop', 'capture', 'snapshot', 'job', 'jobs', 'fs', 'health')]:
        raise ValueError('Choose a managed host command or fs operation')
    binary = Path(binary or ROOT / '.local' / (
        'distant-x86_64-pc-windows-msvc.exe' if os.name == 'nt' else 'distant-x86_64-apple-darwin'))
    runtime = ROOT / '.local' / ('client-' + secrets.token_hex(6))
    runtime.mkdir(parents=True, mode=0o700)
    if os.name == 'nt':
        network = ['--windows-pipe', 'windows-cli-host-' + runtime.name]
    else:
        # macOS sockaddr_un paths must be short. tempfile uses a per-user directory.
        import tempfile
        runtime.rmdir()
        runtime = Path(tempfile.mkdtemp(prefix='wcli-'))
        network = ['--unix-socket', str(runtime / 'manager.sock')]
    manager_command = [str(binary), '--log-level', 'off', 'manager',
        'listen', '--access', 'owner', *network] if os.name == 'nt' else [
        sys.executable, str(ROOT / 'manager_guard.py'), str(os.getpid()), str(binary), str(runtime)]
    manager = None
    tunnel = None
    remote = None
    try:
        manager = subprocess.Popen(manager_command, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        tunnel = Tunnel(profile)
        endpoint = {**profile, 'host': '127.0.0.1', 'port': tunnel.port}
        time.sleep(.5)
        connection = connect(binary, network, runtime / 'cache.toml', endpoint)
        prefix = [str(binary), '--log-level', 'off']
        args = [*prefix, 'spawn', *network,
            '--cache', str(runtime / 'cache.toml'), '--connection', str(connection)]
        if arguments[:1] == ['exec']:
            raise ValueError('Use job for managed one-shot commands or new/attach for interactive CLI')
        elif arguments[:1] == ['fs']:
            args = [*prefix, 'fs', *arguments[1:2], *network,
                '--cache', str(runtime / 'cache.toml'), '--connection', str(connection),
                *arguments[2:]]
        else:
            # These are argv values; Distant's CLI performs its own command quoting.
            command = [profile['python'].replace('\\', '/'),
                (profile['root'] + '/host.py').replace('\\', '/'), *arguments]
        if arguments[:1] != ['fs']:
            quoted = shlex.join(command) if profile.get('platform') == 'posix' else subprocess.list2cmdline(command)
            if arguments[:1] == ['attach']:
                from .terminal import attach
                return attach(binary, network, runtime / 'cache.toml', connection, quoted)
            args += ['-c', quoted]
        remote = subprocess.Popen(args)
        return remote.wait()
    except KeyboardInterrupt:
        return 130
    finally:
        # Remote psmux session and Pueue jobs outlive this client/manager.
        if remote is not None and remote.poll() is None:
            remote.terminate(); remote.wait(timeout=10)
        if manager is not None:
            manager.terminate(); manager.wait(timeout=10)
        if tunnel is not None: tunnel.close()
        import shutil
        if runtime.exists(): shutil.rmtree(runtime)


def main():
    if os.name == 'nt':
        from host import contain_supervisor
        contain_supervisor()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--profile', type=Path, required=True)
    parser.add_argument('arguments', nargs=argparse.REMAINDER)
    args = parser.parse_args()
    if os.name != 'nt' and args.profile.stat().st_mode & 0o077:
        raise RuntimeError('Client profile must have mode 600')
    profile = json.loads(args.profile.read_text(encoding='utf-8'))
    return invoke(profile, args.arguments)


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (OSError, ValueError, KeyError, RuntimeError):
        print('Client failed; check host, private profile and connection', file=sys.stderr)
        sys.exit(1)
