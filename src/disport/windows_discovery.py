"""Use Windows DNS-SD resolver; no inbound Python listener is opened."""
import ctypes as C
import ipaddress
from ctypes import wintypes as W

_pending_requests = []

class Srv(C.Structure):
    _fields_ = [("target", W.LPWSTR), ("priority",W.WORD), ("weight",W.WORD), ("port",W.WORD), ("pad",W.WORD)]
class Data(C.Union):
    _fields_ = [("ptr",W.LPWSTR),("srv",Srv),("ipv4",C.c_ubyte*4),("ipv6",C.c_ubyte*16),("padding",C.c_byte*64)]
class Record(C.Structure):
    pass
Record._fields_ = [("next",C.POINTER(Record)),("name",W.LPWSTR),("kind",W.WORD),
    ("length",W.WORD),("flags",W.DWORD),("ttl",W.DWORD),("reserved",W.DWORD),("data",Data)]



def browse(timeout=1.5, cancel=None):
    import threading
    import time
    dns = C.WinDLL("dnsapi")
    callback_type=C.WINFUNCTYPE(None,W.DWORD,C.c_void_p,C.POINTER(Record))
    class Request(C.Structure):
        _fields_=[("version",W.ULONG),("interface",W.ULONG),("name",W.LPCWSTR),
                  ("callback",callback_type),("context",C.c_void_p)]
    class Cancel(C.Structure):
        _fields_=[("reserved",C.c_void_p)]
    dns.DnsServiceBrowse.argtypes=[C.POINTER(Request),C.POINTER(Cancel)]
    dns.DnsServiceBrowse.restype=W.LONG
    dns.DnsServiceBrowseCancel.argtypes=[C.POINTER(Cancel)]
    dns.DnsServiceBrowseCancel.restype=W.LONG
    dns.DnsRecordListFree.argtypes=[C.POINTER(Record),C.c_int]
    _pending_requests[:] = [item for item in _pending_requests if not item[3].is_set()]
    if len(_pending_requests) >= 8:
        return []
    result=set();addresses={};lock=threading.Lock();finished=threading.Event()
    @callback_type
    def received(status, context, records):
        try:
            if status == 1223:  # ERROR_CANCELLED: required final callback
                finished.set()
                return
            cursor=records
            for _ in range(64):
                if not cursor:break
                item=cursor.contents
                if item.kind==33 and item.data.srv.target:
                    host=str(item.data.srv.target).rstrip(".");port=item.data.srv.port
                    if 6<=port<=65535 and host.lower().endswith(".local"):
                        with lock:
                            if len(result)<16:result.add((host,port))
                if item.kind in (1,28) and item.name:
                    raw=bytes(item.data.ipv4 if item.kind==1 else item.data.ipv6)
                    ip=ipaddress.ip_address(raw)
                    if not (ip.is_loopback or ip.is_multicast or ip.is_unspecified or (ip.version==6 and ip.is_link_local)):
                        with lock:
                            if len(addresses)<64:
                                addresses.setdefault(str(item.name).lower().rstrip("."),set()).add(str(ip))
                cursor=item.next
        finally:
            if records:dns.DnsRecordListFree(records,1)
    request=Request(1,0,"_nvstream._tcp.local",received,None);token=Cancel()
    status=dns.DnsServiceBrowse(C.byref(request),C.byref(token))
    if status not in (0,9506):
        return []
    try:
        deadline=time.monotonic()+timeout
        while time.monotonic()<deadline:
            if cancel and cancel.wait(.05):break
            if not cancel:time.sleep(.05)
    finally:
        dns.DnsServiceBrowseCancel(C.byref(token))
        if not finished.wait(2):
            # Never release a ctypes callback while Windows may still invoke it.
            _pending_requests.append((received,request,token,finished))
    with lock:
        located=[]
        for host,port in sorted(result):
            ips=addresses.get(host.lower(),())
            located.extend((ip,port) for ip in sorted(ips))
            if not ips:located.append((host,port))
        return located[:16]
