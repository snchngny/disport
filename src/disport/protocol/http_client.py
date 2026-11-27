"""Bounded GameStream pairing transport with exact server certificate pinning.

Compared with moonlight-python's transport; do not inherit verify=False,
process-wide warning suppression or uncapped/unclosed requests sessions.
"""
import hmac
import http.client
import os
import ssl
import tempfile
import threading
import uuid
from xml.etree import ElementTree


class NvHTTP:
    def __init__(self, address, identity, http_port, https_port=None, cancel=None):
        self.address, self.identity = address, identity
        self.http_port, self.https_port = http_port, https_port or http_port - 5
        self._server_cert_pem = b""
        self.cancel = cancel

    @property
    def server_cert_pem(self):
        return self._server_cert_pem

    @server_cert_pem.setter
    def server_cert_pem(self, value):
        if self._server_cert_pem and not hmac.compare_digest(self._server_cert_pem, value):
            raise ValueError("Refuse replacement of a pinned server certificate")
        self._server_cert_pem = value

    def _get(self, secure, command, arguments=None, timeout=5):
        if command not in {"pair", "unpair", "serverinfo"}:
            raise ValueError("Unsupported pairing command")
        query = "uniqueid=0123456789ABCDEF&uuid=" + uuid.uuid4().hex
        if arguments:
            query += "&" + arguments
        temporary = None
        connection = None
        finished = threading.Event()
        try:
            if self.cancel and self.cancel.is_set():
                raise ValueError("Pairing cancelled")
            if secure:
                if not self.server_cert_pem:
                    raise ValueError("A paired server certificate is required")
                context = ssl.create_default_context(cadata=self.server_cert_pem.decode("ascii"))
                context.check_hostname = False
                temporary = tempfile.TemporaryDirectory(prefix="disport-tls-")
                os.chmod(temporary.name, 0o700)
                from pathlib import Path
                cert, key = Path(temporary.name) / "cert.pem", Path(temporary.name) / "key.pem"
                cert.write_bytes(self.identity.cert_pem)
                key.write_bytes(self.identity.key_pem)
                os.chmod(key, 0o600)
                context.load_cert_chain(cert, key)
                connection = http.client.HTTPSConnection(self.address, self.https_port, timeout=timeout, context=context)
                connection.connect()
                expected = ssl.PEM_cert_to_DER_cert(self.server_cert_pem.decode("ascii"))
                if not hmac.compare_digest(connection.sock.getpeercert(binary_form=True), expected):
                    raise ValueError("Server certificate mismatch")
            else:
                connection = http.client.HTTPConnection(self.address, self.http_port, timeout=timeout)
            if self.cancel:
                def interrupt():
                    while not finished.wait(.1):
                        if self.cancel.is_set():
                            import socket
                            try:
                                if connection.sock:
                                    connection.sock.shutdown(socket.SHUT_RDWR)
                            except OSError:
                                pass
                            return
                threading.Thread(target=interrupt, daemon=True).start()
            connection.request("GET", "/" + command + "?" + query)
            response = connection.getresponse()
            content = response.read(1024 * 1024 + 1)
            if response.status != 200 or len(content) > 1024 * 1024:
                raise ValueError("Pairing response rejected")
            if b"<!DOCTYPE" in content.upper() or b"<!ENTITY" in content.upper():
                raise ValueError("XML declarations are not accepted")
            return content.decode("utf-8")
        finally:
            finished.set()
            if connection:
                connection.close()
            if temporary:
                temporary.cleanup()

    def open_http(self, command, arguments=None, timeout=5):
        return self._get(False, command, arguments, timeout)

    def open_https(self, command, arguments=None, timeout=5):
        return self._get(True, command, arguments, timeout)

    @staticmethod
    def get_xml_string(text, tag):
        root = ElementTree.fromstring(text)
        value = root.find(".//" + tag)
        return None if value is None else value.text

    @staticmethod
    def get_xml_string_from_hex(text, tag):
        value = NvHTTP.get_xml_string(text, tag)
        return None if value is None else bytes.fromhex(value)

    @staticmethod
    def verify_response_status(text):
        root = ElementTree.fromstring(text)
        if root.get("status_code") != "200":
            raise ValueError("GameStream response was not successful")
