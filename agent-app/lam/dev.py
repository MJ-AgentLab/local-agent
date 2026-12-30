"""Explicit Linux Dev pipe. Accept only the selected Windows supervisor's pipe format."""
import http.client
import ipaddress
import json
import re
import signal
import socket
import sys
import threading
from contextlib import contextmanager

import httpx

from .contract import Failure, check_status, load_object, require

HOST = "host.docker.internal"
VERSION = "local/1"
FORWARD = "ssh/2"
SCS = "94b574102861e1b95feb415857682e5ccd58fde66e1038a25af9f37c27797773"
PRIVATE = tuple(map(ipaddress.ip_network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")))
MAX_BODY = 1024 * 1024


class Deadline(BaseException):
    """Cross SDK handlers that catch Exception and wrap transport errors."""


def expire(*_):
    raise Deadline()


def arm(session):
    remaining = session.deadline - session.now()
    require(remaining > 0, 15)
    signal.setitimer(signal.ITIMER_REAL, remaining)


@contextmanager
def watchdog(session):
    require(sys.platform == "linux" and threading.current_thread() is threading.main_thread(), 12)
    require(signal.getitimer(signal.ITIMER_REAL) == (0, 0), 12)
    previous = signal.signal(signal.SIGALRM, expire)
    try:
        arm(session)
        yield
        session.guard()
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def receive(code):
    try:
        line = sys.stdin.buffer.readline(1025)
    except (OSError, ValueError):
        raise Failure(code) from None
    require(len(line) <= 1024 and line.endswith(b"\n"), code)
    return load_object(line, code)


def configuration(source, path, version=VERSION):
    cfg = receive(10)
    require(cfg.keys() == {"version", "host", "port", "token", "source"}, 10)
    require(cfg["version"] == version and cfg["host"] == HOST, 10)
    require(type(cfg["port"]) is int and 1024 <= cfg["port"] <= 65535, 10)
    require(isinstance(cfg["token"], str) and re.fullmatch("[0-9a-f]{32}", cfg["token"]), 10)
    require(isinstance(cfg["source"], str) and re.fullmatch("[0-9a-f]{64}", cfg["source"]), 10)
    require(re.fullmatch("[0-9a-f]{64}", source), 10)
    try:
        baked = path.read_text(encoding="ascii").strip()
    except (OSError, UnicodeError):
        raise Failure(21) from None
    require(source == cfg["source"] == baked, 21)
    return cfg


def resolve(port):
    addresses = socket.getaddrinfo(HOST, port, socket.AF_INET, socket.SOCK_STREAM)
    ips = {entry[4][0] for entry in addresses}
    require(len(ips) == 1, 12)
    address = ipaddress.IPv4Address(ips.pop())
    require(any(address in network for network in PRIVATE), 12)
    return str(address)


class LocalTransport(httpx.BaseTransport):
    def __init__(self, session, cfg):
        self.session = session
        self.synthetic = cfg["version"] == VERSION
        self.port = cfg["port"]
        self.token = cfg["token"]
        self.ip = None
        self.origin = f"http://{HOST}:{self.port}"
        self.cleanup_failed = False

    def handle_request(self, request):
        require(threading.current_thread() is threading.main_thread(), 12)
        request.read()
        return self.session.transport(request)

    def authorize(self):
        try:
            print(json.dumps({"step": self.session.stage}, separators=(",", ":")), flush=True)
        except (OSError, ValueError):
            raise Failure(12) from None
        reply = receive(12)
        require(reply.keys() == {"code", "token", "port"}, 12)
        require(type(reply["port"]) is int and reply["port"] == self.port, 10)
        require(reply["token"] == self.token, 12)
        code = reply["code"]
        require(type(code) is int and code in (0, 10, 12, 14, 15, 22), 12)
        require(code == 0, code)

    def send(self, request):
        session = self.session
        self.authorize()
        session.guard()
        try:
            if self.ip is None:
                self.ip = resolve(self.port)
            session.guard()
            return self.exchange(request)
        except TimeoutError:
            raise Failure(15) from None
        except (OSError, http.client.RemoteDisconnected, http.client.IncompleteRead):
            raise Failure(14) from None
        except http.client.HTTPException:
            raise Failure(17) from None

    def exchange(self, request):
        # Never mutate the SDK request. It retains its own response parsing flags.
        session = self.session
        conn = http.client.HTTPConnection(self.ip, self.port)
        conn.auto_open = False
        try:
            conn.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            session.guard()
            conn.sock.settimeout(max(0.001, session.deadline - session.now()))
            session.step["calls"] = 1
            conn.sock.connect((self.ip, self.port))
            conn.putrequest(request.method, request.url.path, skip_host=True, skip_accept_encoding=True)
            conn.putheader("Host", f"{HOST}:{self.port}")
            conn.putheader("Content-Type", "application/json")
            conn.putheader("Content-Length", str(len(request.content)))
            if self.synthetic:
                conn.putheader("X-LAM-Local", self.token)
            conn.putheader("Connection", "close")
            session.guard()
            conn.endheaders(request.content)
            with conn.getresponse() as reply:
                session.step["http_status"] = reply.status
                if self.synthetic:
                    require(reply.getheader("X-LAM-Local") == self.token, 12)
                check_status(session.stage, reply.status)
                size = reply.length
                require(size is None or 0 <= size <= MAX_BODY)
                data = reply.read(MAX_BODY + 1)
                require(len(data) <= MAX_BODY)
                require(size is None or len(data) == size, 14)
                return httpx.Response(reply.status, content=data,
                                      headers={"Content-Type": "application/json"})
        finally:
            try:
                conn.close()
            except OSError:
                self.cleanup_failed = True

    def close(self):
        require(not self.cleanup_failed, 22)
