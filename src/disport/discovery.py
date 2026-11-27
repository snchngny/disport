"""Find paired hosts without treating a LAN advertisement as authentication."""
import concurrent.futures
import hashlib
from http.client import HTTPException
import ipaddress
import threading
import sys
import time
import urllib.parse
import uuid
from xml.etree import ElementTree

from .backend import Failure
from .protocol.http_client import NvHTTP
from .protocol.identity import Identity, pem_value, read_settings


def endpoint(address, port):
    return ("[" + address + "]" if ":" in address else address) + ":" + str(port)


def split_endpoint(value):
    parsed = urllib.parse.urlsplit("//" + value)
    return parsed.hostname, parsed.port or 53989


def paired_hosts(settings):
    hosts = settings["hosts"] if "hosts" in settings else {}
    result = []
    count = int(hosts.get("size", "0"))
    if not 0 <= count <= 1000:
        raise Failure("invalid-state", "保存端末数が不正です")
    for index in range(1, count + 1):
        prefix = str(index) + "\\"
        raw_id, cert = hosts.get(prefix + "uuid"), hosts.get(prefix + "srvcert")
        if not raw_id or not cert:
            continue
        try:
            peer_id = str(uuid.UUID(raw_id))
            certificate = pem_value(cert)
        except ValueError:
            raise Failure("invalid-state", "保存した端末の識別情報が不正です") from None
        addresses = []
        for kind in ("manual", "local", "ipv6"):
            address = hosts.get(prefix + kind + "address", "")
            port = int(hosts.get(prefix + kind + "port", "0"))
            if address and 1 <= port <= 65535:
                addresses.append((address, port))
        result.append({"id": peer_id, "certificate": certificate,
                       "addresses": addresses, "name": hosts.get(prefix + "hostname", "")})
    return result


def browse(timeout=1.5, cancel=None):
    if sys.platform == "win32":
        from .windows_discovery import browse as native_browse
        return native_browse(timeout, cancel)
    from zeroconf import IPVersion, ServiceBrowser, ServiceListener, Zeroconf
    found = set()
    lock = threading.Lock()

    class Listener(ServiceListener):
        def add_service(self, zc, kind, name):
            with lock:
                if len(found) >= 16:
                    return
            info = zc.get_service_info(kind, name, timeout=200)
            if info:
                for address in info.parsed_scoped_addresses(IPVersion.All):
                    try:
                        ip = ipaddress.ip_address(address.split("%", 1)[0])
                        if ip.is_loopback or ip.is_multicast or ip.is_unspecified:
                            continue
                    except ValueError:
                        continue
                    with lock:
                        if len(found) < 16:
                            found.add((address, info.port))
        def update_service(self, zc, kind, name):
            self.add_service(zc, kind, name)
        def remove_service(self, zc, kind, name):
            pass

    with Zeroconf() as zc:
        browser = ServiceBrowser(zc, "_nvstream._tcp.local.", Listener())
        try:
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                if cancel and cancel.wait(.05):
                    break
                if not cancel:
                    time.sleep(.05)
        finally:
            browser.cancel()
    return sorted(found)


def verify(address, port, peer, identity, cancel=None):
    if not 6 <= port <= 65535:
        return False
    try:
        http = NvHTTP(address, identity, port, cancel=cancel)
        http.server_cert_pem = peer["certificate"]
        info = http.open_https("serverinfo", timeout=5)
        http.verify_response_status(info)
        return (str(uuid.UUID(http.get_xml_string(info, "uniqueid"))) == peer["id"]
                and http.get_xml_string(info, "PairStatus") == "1")
    except (OSError, ValueError, TypeError, HTTPException, ElementTree.ParseError):
        return False


def resolve(backend, target, cancel=None):
    # A dry-run plan stays offline. Resolve only when actually starting a viewer.
    from .standalone import read_json, write_json
    settings_file = backend._viewer_settings()
    settings = read_settings(settings_file)
    hosts = paired_hosts(settings)
    configured = backend.target(target)
    cache_file = backend.store.directory / "paired-endpoints.json"
    cache = read_json(cache_file) if cache_file.exists() else {"schema": 1, "bindings": {}}
    if cache.get("schema") != 1 or not isinstance(cache.get("bindings"), dict):
        raise Failure("invalid-state", "端末探索の保存情報が不正です")
    binding = cache["bindings"].get(target)
    if binding is not None and not isinstance(binding, dict):
        raise Failure("invalid-state", "端末探索の保存情報が不正です")
    peer_id = None
    bound = bool(binding and binding.get("configured") == configured)
    if bound:
        matches = [peer for peer in hosts if peer["id"] == binding.get("id")]
    else:
        try:
            peer_id = str(uuid.UUID(target))
        except ValueError:
            peer_id = None
        address = split_endpoint(configured)
        matches = [peer for peer in hosts if peer["id"] == peer_id or address in peer["addresses"]]
    if not matches:
        if bound or peer_id:
            raise Failure("peer-not-paired", "登録した端末のペアリング情報がありません。接続を停止しました")
        # Explicit addresses can still be used for the normal pairing workflow.
        return configured, {"identity_verified": False, "discovered": False}
    if len(matches) != 1:
        raise Failure("ambiguous-peer", "端末を一意に確認できません。保存した端末IDを指定してください")
    peer = matches[0]
    fingerprint = hashlib.sha256(peer["certificate"]).hexdigest()
    if binding and binding.get("configured") == configured and binding.get("certificate_sha256") != fingerprint:
        raise Failure("peer-identity-changed", "保存済み端末の証明書が変わっています。接続を停止しました")
    identity = Identity(settings_file)
    preferred = binding.get("endpoint") if bound else configured
    first = (peer["addresses"][0] if peer_id and peer["addresses"] else split_endpoint(preferred))
    selected = first if verify(*first, peer, identity, cancel) else None
    if not selected:
        if cancel and cancel.is_set():
            raise Failure("cancelled", "接続を取り消しました")
        candidates = list(peer["addresses"])
        # A .local name from another stored host is only a locator hint: the
        # expected private-host certificate and UUID still must match exactly.
        port = split_endpoint(configured)[1]
        candidates += [(item["name"], port) for item in hosts if item["name"].lower().endswith(".local")]
        candidates += browse(cancel=cancel)
        candidates = list(dict.fromkeys(item for item in candidates if item != first))[:16]
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            checks = list(pool.map(lambda item: verify(*item, peer, identity, cancel), candidates))
        selected = next((item for item, good in zip(candidates, checks) if good), None)
    if cancel and cancel.is_set():
        raise Failure("cancelled", "接続を取り消しました")
    if not selected:
        write_json(backend.store.directory / "last-discovery.json", {
            "status": "unreachable_or_untrusted", "peer_id": peer["id"], "configured": configured})
        raise Failure("peer-offline", "承認済み端末が見つかりません。共有ホストとLAN接続を確認してください")
    resolved = endpoint(*selected)
    cache["bindings"][target] = {"configured": configured, "id": peer["id"],
        "certificate_sha256": fingerprint, "endpoint": resolved}
    write_json(cache_file, cache)
    write_json(backend.store.directory / "last-discovery.json", {
        "status": "identity_verified", "peer_id": peer["id"], "configured": configured,
        "resolved": resolved, "media_verified": False})
    return resolved, {"identity_verified": True, "peer_id": peer["id"], "discovered": resolved != configured}
