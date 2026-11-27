import uuid
from types import SimpleNamespace
import pytest
from disport.backend import Failure
from disport import discovery
from disport.standalone import StandaloneBackend, write_json
from disport.protocol.identity import qt_bytes, save_settings

PEER = "93a85c35-a193-962d-6913-66ef6612f243"

@pytest.fixture
def backend(tmp_path, monkeypatch):
    from configparser import ConfigParser
    b = StandaloneBackend(project_root=tmp_path, platform="win32")
    b.store.update(lambda d: d["targets"].update(imac="192.0.2.10:53989"))
    settings = ConfigParser(interpolation=None); settings.optionxform = str
    settings["hosts"] = {"size":"1", "1\\uuid":PEER, "1\\srvcert":qt_bytes(b"old pinned certificate"),
        "1\\localaddress":"192.0.2.10", "1\\localport":"53989", "1\\hostname":"iMac.local"}
    save_settings(b._viewer_settings(), settings)
    monkeypatch.setattr(discovery, "Identity", lambda p: object())
    return b


def test_address_change_keeps_identity_and_cached_next_connect(backend, monkeypatch):
    calls=[]
    def verify(address, port, peer, identity, cancel=None):
        calls.append(address)
        assert peer["id"] == PEER and peer["certificate"] == b"old pinned certificate"
        return address == "192.0.2.20"
    monkeypatch.setattr(discovery, "verify", verify)
    monkeypatch.setattr(discovery, "browse", lambda **kw: [("192.0.2.20",53989)])
    address, proof=discovery.resolve(backend,"imac")
    assert address=="192.0.2.20:53989" and proof["identity_verified"]
    calls.clear()
    monkeypatch.setattr(discovery, "browse", lambda **kw: pytest.fail("valid cached peer must not browse"))
    assert discovery.resolve(backend,"imac")[0]==address
    assert calls==["192.0.2.20"]


def test_discovered_but_untrusted_host_is_never_cached(backend, monkeypatch):
    monkeypatch.setattr(discovery,"verify",lambda *a,**kw:False)
    monkeypatch.setattr(discovery,"browse",lambda **kw:[("192.0.2.99",53989)])
    with pytest.raises(Failure,match="承認済み端末"):
        discovery.resolve(backend,"imac")
    assert not (backend.store.directory/'paired-endpoints.json').exists()


def test_uuid_selects_same_peer_without_ip_alias(backend,monkeypatch):
    monkeypatch.setattr(discovery,"browse",lambda **kw:[])
    monkeypatch.setattr(discovery,"verify",lambda address,*a,**kw:address=="192.0.2.10")
    assert discovery.resolve(backend,PEER)[1]["peer_id"]==PEER


def test_changed_pinned_identity_does_not_get_silently_accepted(backend,monkeypatch):
    write_json(backend.store.directory/'paired-endpoints.json',{'schema':1,'bindings':{'imac':{
        'configured':'192.0.2.10:53989','id':PEER,'certificate_sha256':'different','endpoint':'192.0.2.10:53989'}}})
    with pytest.raises(Failure) as err:discovery.resolve(backend,'imac')
    assert err.value.code=='peer-identity-changed'


def test_verify_requires_pairing_and_uuid_not_just_valid_tls(monkeypatch):
    peer={'id':PEER,'certificate':b'pinned'}
    response={'uuid':str(uuid.uuid4()),'pair':'1'}
    class Transport:
        def __init__(self,*a,**kw):pass
        def open_https(self,command,timeout):
            assert self.server_cert_pem==b'pinned'
            return '<root status_code="200"><uniqueid>'+response['uuid']+'</uniqueid><PairStatus>'+response['pair']+'</PairStatus></root>'
        verify_response_status=staticmethod(discovery.NvHTTP.verify_response_status)
        get_xml_string=staticmethod(discovery.NvHTTP.get_xml_string)
    monkeypatch.setattr(discovery,'NvHTTP',Transport)
    assert not discovery.verify('192.0.2.1',53989,peer,object())
    response['uuid']=PEER;response['pair']='0'
    assert not discovery.verify('192.0.2.1',53989,peer,object())
    response['pair']='1'
    assert discovery.verify('192.0.2.1',53989,peer,object())


def test_unknown_uuid_never_falls_back_to_dns(backend):
    with pytest.raises(Failure) as error:
        discovery.resolve(backend,str(uuid.uuid4()))
    assert error.value.code == 'peer-not-paired'


def test_removed_paired_host_keeps_binding_from_falling_back_to_ip(backend):
    write_json(backend.store.directory/'paired-endpoints.json',{'schema':1,'bindings':{'imac':{
        'configured':'192.0.2.10:53989','id':str(uuid.uuid4()),'certificate_sha256':'old','endpoint':'192.0.2.10:53989'}}})
    with pytest.raises(Failure) as error:discovery.resolve(backend,'imac')
    assert error.value.code == 'peer-not-paired'


@pytest.mark.skipif(__import__('sys').platform != 'win32', reason='Windows DNS-SD ABI')
def test_windows_dns_sd_cancels_before_callback_is_released(monkeypatch):
    from disport import windows_discovery as native
    import ctypes
    class Function:
        def __init__(self,fn):self.fn=fn
        def __call__(self,*args):return self.fn(*args)
    class Api:
        def __init__(self):
            self.freed=0;self.cancelled=False
            self.DnsServiceBrowse=Function(self.start)
            self.DnsServiceBrowseCancel=Function(self.cancel)
            self.DnsRecordListFree=Function(self.free)
        def start(self,request,token):
            self.cb=request._obj.callback
            self.record=native.Record();self.record.kind=33
            self.record.data.srv.target='imac.local';self.record.data.srv.port=53989
            self.cb(0,None,ctypes.pointer(self.record))
            return 9506
        def cancel(self,token):
            self.cancelled=True;self.cb(1223,None,None);return 0
        def free(self,record,mode):self.freed+=1
    api=Api();monkeypatch.setattr(native.C,'WinDLL',lambda name:api)
    assert native.browse(timeout=0)==[('imac.local',53989)]
    assert api.cancelled and api.freed==1 and not native._pending_requests
    assert native.Record.data.offset == (32 if ctypes.sizeof(ctypes.c_void_p)==8 else 24)
