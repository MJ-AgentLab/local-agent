"""Single-use LAG transport. The SDK never receives the Windows credential."""
import ctypes
import hashlib
import http.client
import ipaddress
from pathlib import Path
import re
import socket
import ssl
from time import time

import httpx

from .contract import Failure, check_status, load_object, require
from .dev import MAX_BODY, PRIVATE
from .ssh import _file

PORT = 8443
REQUEST_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")


def handoff():
    # CSIDL_LOCAL_APPDATA of the current Windows user, not a command-line override.
    folder = ctypes.create_unicode_buffer(260)
    require(ctypes.windll.shell32.SHGetFolderPathW(None, 28, None, 0, folder) == 0, 12)
    return Path(folder.value) / "DCP-LAG-9"


def read_local(path):
    try:
        require(path.is_absolute() and len(path.drive) == 2, 10)
        size = _file(str(path))[2]
        require(0 < size <= 65536, 10)
        with path.open("rb") as file:
            data = file.read(size + 1)
        require(len(data) == size, 12)
        return data
    except OSError:
        raise Failure(10) from None


class Blob(ctypes.Structure):
    _fields_ = [("size", ctypes.c_uint32), ("data", ctypes.c_void_p)]


def unprotect(cipher):
    """Use CurrentUser DPAPI without UI. Return a caller-owned mutable buffer."""
    buffer = ctypes.create_string_buffer(cipher)
    source = Blob(len(cipher), ctypes.addressof(buffer))
    target = Blob()
    try:
        require(ctypes.windll.crypt32.CryptUnprotectData(
            ctypes.byref(source), None, None, None, None, 1, ctypes.byref(target)), 12)
        require(target.size == 43 and target.data, 12)
        return bytearray((ctypes.c_ubyte * target.size).from_address(target.data))
    finally:
        if target.data:
            ctypes.memset(target.data, 0, target.size)
            require(not ctypes.windll.kernel32.LocalFree(ctypes.c_void_p(target.data)), 22)


def binding(config):
    require(type(config.get("port")) is int and config["port"] == PORT, 10)
    for key in ("host", "client"):
        value = config.get(key)
        require(isinstance(value, str), 10)
        try:
            addr = ipaddress.IPv4Address(value)
        except ValueError:
            raise Failure(10) from None
        require(str(addr) == value and any(addr in net for net in PRIVATE), 10)
    require(config["host"] != config["client"], 10)
    pin = config.get("pin")
    require(isinstance(pin, str) and re.fullmatch(r"(?:[0-9A-F]{2}:){31}[0-9A-F]{2}", pin), 12)
    return config["host"], config["client"], bytes.fromhex(pin.replace(":", ""))


def check_certificate(info, host):
    require(("IP Address", host) in info.get("subjectAltName", ()), 12)
    now = time()
    require(ssl.cert_time_to_seconds(info["notBefore"]) <= now <
            ssl.cert_time_to_seconds(info["notAfter"]), 12)


def project_tls(path, host, pin):
    pem = read_local(path).decode("ascii").strip()
    require(pem.count("-----BEGIN CERTIFICATE-----") == 1, 12)
    der = ssl.PEM_cert_to_DER_cert(pem)
    require(hashlib.sha256(der).digest() == pin, 12)
    # Decode the approved leaf before any connection (pinned CPython 3.12).
    check_certificate(ssl._ssl._test_decode_cert(str(path)), host)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.hostname_checks_common_name = False
    context.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
    context.load_verify_locations(cadata=der)
    return context


class Gateway(httpx.BaseTransport):
    def __init__(self, session, report):
        self.session = session
        self.report = report
        self.sock = None
        self.closed = False
        self.folder = handoff()
        cfg = load_object(read_local(self.folder / "public.json"), 10)
        self.host, self.client, self.pin = binding(cfg)
        self.origin = f"https://{self.host}:{PORT}"
        try:
            self.context = project_tls(self.folder / "tls.crt", self.host, self.pin)
        except (ValueError, KeyError, OSError, OverflowError):
            raise Failure(12) from None

    def handle_request(self, request):
        request.read()
        return self.session.transport(request)

    def guard(self):
        self.session.guard()
        require(not self.closed, 15)
        if self.sock is not None:
            self.sock.settimeout(max(0.001, self.session.deadline - self.session.now()))

    def send(self, request):
        require(self.session.stage == "inference" and len(request.content) <= 16384, 11)
        self.session.permit.check()
        self.guard()
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as raw:
                self.sock = raw
                raw.bind((self.client, 0))
                self.guard()
                raw.connect((self.host, PORT))
                require(raw.getsockname()[0] == self.client, 12)
                self.guard()
                with self.context.wrap_socket(raw, server_hostname=self.host,
                                              do_handshake_on_connect=False) as tls:
                    self.sock = tls
                    self.guard()
                    tls.do_handshake()
                    require(hashlib.sha256(tls.getpeercert(True)).digest() == self.pin, 12)
                    check_certificate(tls.getpeercert(), self.host)
                    self.guard()
                    self.post(tls, request.content)
                    return self.receive(tls)
        except TimeoutError:
            raise Failure(15) from None
        except (ssl.SSLError, ValueError, KeyError, OverflowError):
            raise Failure(12) from None
        except (OSError, http.client.IncompleteRead):
            raise Failure(14) from None
        except http.client.HTTPException:
            raise Failure(17) from None
        finally:
            self.sock = None

    def post(self, tls, body):
        # Build a fresh wire request; never forward SDK headers or proxy metadata.
        data = bytearray((
            f"POST /v1/chat/completions HTTP/1.1\r\nHost: {self.host}:{PORT}\r\n"
            f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n"
            "Connection: close\r\nAuthorization: Bearer "
        ).encode("ascii"))
        key = unprotect(read_local(self.folder / "owner.dpapi"))
        try:
            require(re.fullmatch(rb"[A-Za-z0-9_-]{43}", key), 12)
            data.extend(key)
            data.extend(b"\r\n\r\n")
            data.extend(body)
            self.session.permit.check()
            self.guard()
            self.session.step["calls"] = 1
            tls.sendall(data)
        finally:
            key[:] = bytes(len(key))
            data[:] = bytes(len(data))

    def receive(self, tls):
        self.guard()
        with http.client.HTTPResponse(tls, method="POST") as reply:
            reply.begin()
            self.session.step["http_status"] = reply.status
            identifier = reply.getheader("X-Request-Id", "")
            if REQUEST_ID.fullmatch(identifier):
                self.report["request_id"] = identifier
            check_status("inference", reply.status)
            require(self.report["request_id"] is not None)
            require(reply.headers.get_content_type() == "application/json")
            size = reply.length
            require(size is None or 0 <= size <= MAX_BODY)
            data = reply.read(MAX_BODY + 1)
            require(len(data) <= MAX_BODY)
            require(size is None or len(data) == size, 14)
            self.guard()
            return httpx.Response(200, content=data, headers={"Content-Type": "application/json"})

    def close(self):
        self.closed = True
        sock = self.sock
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            sock.close()
