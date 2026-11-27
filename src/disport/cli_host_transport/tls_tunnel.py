"""Local TLS adapter for the existing Distant client; authenticate before forwarding."""
import hashlib
import socket
import ssl
import threading


class Tunnel:
    def __init__(self, profile):
        self.profile = profile
        self.context = ssl.create_default_context(cadata=profile['server_cert'])
        self.context.minimum_version = ssl.TLSVersion.TLSv1_2
        self.pin = hashlib.sha256(ssl.PEM_cert_to_DER_cert(profile['server_cert'])).digest()
        self.listener = socket.create_server(('127.0.0.1', 0))
        self.listener.settimeout(.2)
        self.port = self.listener.getsockname()[1]
        self.stopped = threading.Event()
        self.sockets = set()
        self.lock = threading.Lock()
        self.thread = threading.Thread(target=self.accept, daemon=True)
        self.thread.start()

    def accept(self):
        while not self.stopped.is_set():
            try:
                local, _ = self.listener.accept()
            except (TimeoutError, OSError):
                continue
            with self.lock: self.sockets.add(local)
            threading.Thread(target=self.connection, args=(local,), daemon=True).start()

    def connection(self, local):
        remote = None
        def pump(source, target):
            try:
                while not self.stopped.is_set():
                    data = source.recv(65536)
                    if not data: break
                    target.sendall(data)
            except OSError:
                pass
            finally:
                for stream in (source, target):
                    try: stream.shutdown(socket.SHUT_RDWR)
                    except OSError: pass
        try:
            plain = socket.create_connection((self.profile['host'], int(self.profile['port'])), timeout=5)
            remote = self.context.wrap_socket(plain, server_hostname=tls_server_name(self.profile))
            if hashlib.sha256(remote.getpeercert(binary_form=True)).digest() != self.pin:
                raise ssl.SSLError('Pinned server certificate mismatch')
            remote.settimeout(None)
            with self.lock: self.sockets.add(remote)
            # Nothing from Distant, including its auth key, is sent before TLS identity verification.
            writer = threading.Thread(target=pump, args=(local, remote), daemon=True)
            writer.start()
            pump(remote, local)
            writer.join(timeout=2)
        except (OSError, ValueError):
            pass
        finally:
            for stream in (local, remote):
                if stream is not None:
                    stream.close()
                    with self.lock: self.sockets.discard(stream)

    def close(self):
        self.stopped.set()
        self.listener.close()
        with self.lock:
            for stream in self.sockets:
                try: stream.shutdown(socket.SHUT_RDWR)
                except OSError: pass
                stream.close()
        self.thread.join(timeout=2)


def tls_server_name(profile):
    """Keep the original Windows host name unless a peer profile overrides it."""
    return profile.get('server_name', 'windows-cli-host')
