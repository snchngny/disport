"""Read/write only this CLI's portable Moonlight QSettings identity."""
import configparser
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import secrets
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID


def read_settings(path):
    parser = configparser.ConfigParser(interpolation=None)
    parser.optionxform = str
    if path.exists():
        if path.stat().st_size > 4 * 1024 * 1024:
            raise ValueError("Portable settings too large")
        parser.read(path, encoding="utf-8-sig")
    return parser


def qt_bytes(data):
    return '"@ByteArray(' + data.decode("ascii").replace("\\", "\\\\").replace("\r", "\\r").replace("\n", "\\n") + ')"'


def pem_value(value):
    if value.startswith('"') and value.endswith('"'):
        value = value[1:-1]
    if not value.startswith("@ByteArray(") or not value.endswith(")"):
        raise ValueError("Expected portable QSettings PEM bytes")
    value = value[11:-1].replace("\\n", "\n").replace("\\r", "\r")
    if "\\" in value:
        raise ValueError("Unexpected escape in PEM data")
    return value.encode("ascii")


def save_settings(path, parser):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_name(path.name + ".tmp-" + secrets.token_hex(8))
    try:
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            parser.write(stream, space_around_delimiters=False)
        os.replace(temporary, path)
        os.chmod(path, 0o600)
    finally:
        temporary.unlink(missing_ok=True)


class Identity:
    def __init__(self, settings_file):
        self.settings_file = Path(settings_file)
        parser = read_settings(self.settings_file)
        if "General" not in parser:
            parser["General"] = {}
        section = parser["General"]
        present = [key in section for key in ["certificate", "key", "uniqueid"]]
        if any(present) and not all(present):
            raise ValueError("Incomplete identity; never silently regenerate")
        if not any(present):
            private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
            now = datetime.now(timezone.utc)
            name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "NVIDIA GameStream Client")])
            certificate = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
                .public_key(private_key.public_key()).serial_number(x509.random_serial_number())
                .not_valid_before(now - timedelta(days=1)).not_valid_after(now + timedelta(days=3650))
                .sign(private_key, hashes.SHA256()))
            section["certificate"] = qt_bytes(certificate.public_bytes(serialization.Encoding.PEM))
            section["key"] = qt_bytes(private_key.private_bytes(serialization.Encoding.PEM,
                serialization.PrivateFormat.TraditionalOpenSSL, serialization.NoEncryption()))
            section["uniqueid"] = secrets.token_hex(8)
            save_settings(self.settings_file, parser)
        self.cert_pem = pem_value(section["certificate"])
        self.key_pem = pem_value(section["key"])
        self.private_key = serialization.load_pem_private_key(self.key_pem, password=None)
        self.certificate = x509.load_pem_x509_certificate(self.cert_pem)
        if not isinstance(self.private_key, rsa.RSAPrivateKey) or self.private_key.public_key().public_numbers() != self.certificate.public_key().public_numbers():
            raise ValueError("Identity key and certificate do not match")

    def cert_signature(self):
        return self.certificate.signature
