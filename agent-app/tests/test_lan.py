"""Offline LAN checks. Never open a real handoff, invoke DPAPI or use a network."""
from datetime import datetime, timedelta, timezone
import hashlib
from io import BytesIO
import json
import socket
import ssl
import sys
from types import SimpleNamespace

import pytest

from lam import contract, fixtures, lan, lan_transport as wire, runner

HOST, CLIENT = "192.168.101.8", "192.168.101.9"
CERT = b"synthetic leaf"
PIN = hashlib.sha256(CERT).digest().hex(":").upper()
RID = "12345678-1234-4abc-bdef-123456789abc"
INFO = {"subjectAltName": (("IP Address", HOST),),
        "notBefore": "Jan  1 00:00:00 2020 GMT", "notAfter": "Jan  1 00:00:00 2099 GMT"}


def stamp(seconds):
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.fixture
def lab(tmp_path, monkeypatch):
    lab = SimpleNamespace(path=tmp_path / "permit.json", report=tmp_path / "report.json",
                          events=[], writes=[], blocked=[], rid=RID, fault="", leaf=CERT,
                          info=INFO, cfg=dict(host=HOST, client=CLIENT, port=8443, pin=PIN))
    lab.approval = dict(version="lan/1", operator="synthetic", start=stamp(-10), end=stamp(180),
                        calls=1, report=str(lab.report), source_sha="a"*64,
                        lock_sha256=lan.cli.LOCK, contract_u3_sha256=lan.cli.U3)

    def deny(*args, **kw):
        lab.blocked.append(True)
        raise AssertionError("unexpected socket")

    # Suppress urllib3's import-time IPv6 loopback capability check.
    monkeypatch.setattr(socket, "has_ipv6", False)
    monkeypatch.setattr(socket, "getaddrinfo", deny)
    for name in ("connect", "connect_ex", "sendto", "bind"):
        monkeypatch.setattr(socket.socket, name, deny)

    def handoff():
        lab.events.append("handoff")
        return tmp_path

    def read(path):
        assert path.parent == tmp_path
        if path.name == "public.json":
            return json.dumps(lab.cfg).encode()
        assert path.name == "owner.dpapi"
        return b"cipher"

    def unlock(cipher):
        assert cipher == b"cipher"
        lab.events.append("unlock")
        lab.key = bytearray(b"z" * (42 if lab.fault == "invalid_key" else 43))
        return lab.key

    class Link:
        def __init__(self, family, kind):
            assert family == socket.AF_INET and kind == socket.SOCK_STREAM

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def settimeout(self, seconds):
            # Subtracting two monotonic timestamps can add a fraction of a nanosecond.
            assert 0 < seconds and round(seconds, 9) <= 60

        def bind(self, addr):
            assert addr == (CLIENT, 0)
            lab.events.append("bind")

        def getsockname(self):
            return (HOST if lab.fault == "source" else CLIENT, 32123)

        def connect(self, addr):
            assert addr == (HOST, 8443)
            lab.events.append("connect")
            if lab.fault == "timeout":
                raise TimeoutError()

        def do_handshake(self):
            lab.events.append("handshake")
            if lab.fault == "untrusted":
                raise ssl.SSLCertVerificationError()

        def getpeercert(self, binary=False):
            return lab.leaf if binary else lab.info

        def sendall(self, data):
            lab.writes.append(bytes(data))
            if lab.fault == "lost":
                raise ConnectionError()

        def makefile(self, *_):
            res = fixtures.response("inference", lab.fault)
            body = res.content
            if lab.fault == "unknown":
                document = res.json()
                document["usage"] = {"prompt_tokens": 5}
                body = json.dumps(document).encode()
            header = (f"HTTP/1.1 {res.status_code} Test\r\nContent-Length: {len(body)}\r\n"
                      f"X-Request-Id: {lab.rid}\r\nContent-Type: application/json\r\n"
                      "Connection: close\r\n\r\n")
            return BytesIO(header.encode() + body)

    def wrap(sock, server_hostname, do_handshake_on_connect):
        assert server_hostname == HOST and not do_handshake_on_connect
        return sock

    def context(path, host, pin):
        assert path == tmp_path / "tls.crt" and host == HOST and pin == bytes.fromhex(PIN.replace(":", ""))
        return SimpleNamespace(wrap_socket=wrap)

    monkeypatch.setattr(wire, "handoff", handoff)
    monkeypatch.setattr(wire, "read_local", read)
    monkeypatch.setattr(wire, "project_tls", context)
    monkeypatch.setattr(wire, "unprotect", unlock)
    monkeypatch.setattr(wire, "socket", SimpleNamespace(
        AF_INET=socket.AF_INET, SOCK_STREAM=socket.SOCK_STREAM, socket=Link))
    monkeypatch.setattr(lan, "operator", lambda: "synthetic")
    monkeypatch.setattr(lan, "source_id", lambda: "a"*64)
    if sys.platform != "win32":
        monkeypatch.setattr(lan, "platform_check", lambda: None)
        monkeypatch.setattr(lan, "local_path", lambda _: None)

        def read_permit(path, sha, code):
            assert path == lab.path or path.parent == tmp_path
            contract.require(lan.cli.digest(path) == sha, code)
            return json.loads(path.read_bytes())

        monkeypatch.setattr(lan, "read_bound", read_permit)
    yield lab
    assert not lab.blocked


def run(lab, code, calls=0, *, approval=None):
    lab.path.write_text(json.dumps(lab.approval), encoding="utf-8")
    report = lan.run(lab.path, approval or lan.cli.digest(lab.path), lab.report)
    case, = report["cases"]
    assert report["exit_code"] == case["exit_code"] == code, report
    assert [s["calls"] for s in case["steps"]] == [0, 0, calls]
    assert len(lab.writes) == calls
    for value in (CLIENT, HOST, PIN, "z"*43, "cipher", "Authorization"):
        assert value not in json.dumps(report)
    if hasattr(lab, "key"):
        assert not any(lab.key)
    return report


def test_timeout_rounding_at_windows_tick(lab, monkeypatch):
    # On the same GetTickCount64 tick, (93.812 + 60) - 93.812 exceeds 60 by 2 ulps.
    monkeypatch.setattr(runner, "monotonic", lambda: 93.812)
    lab.fault = "service_error"
    run(lab, 16, 1)


def test_one_post_and_replay(lab):
    result = run(lab, 0, 1)
    assert lab.events == ["handoff", "bind", "connect", "handshake", "unlock"]
    assert result["request_id"] == RID and result["cleanup"] == "ok"
    checks = result["cases"][0]["assertions"]
    assert checks["health"] == checks["models"] == "skipped"
    assert checks["raw"] == checks["agent"] == checks["wire"] == "pass"
    headers, body = lab.writes[0].split(b"\r\n\r\n")
    assert headers.startswith(b"POST /v1/chat/completions HTTP/1.1\r\n")
    assert headers.lower().count(b"authorization:") == 1
    assert headers.endswith(b"Authorization: Bearer " + b"z"*43)
    assert b"synthetic" not in headers and len(body) <= 16384
    contract.check_request(json.loads(body))
    lab.path = lab.path.with_name("copy.json")
    lab.writes.clear()
    run(lab, 12)
    assert lab.events.count("handoff") == 1


@pytest.mark.parametrize("field,value,code", [
    ("operator", "other", 12), ("end", stamp(-1), 12), ("calls", True, 12),
    ("calls", 2, 12), ("version", "other", 10), ("report", "another", 12),
    ("source_sha", "0"*64, 21), ("lock_sha256", "0"*64, 21),
    ("contract_u3_sha256", "0"*64, 21), ("extra", "bad", 10),
])
def test_no_handoff_without_permit(lab, field, value, code):
    lab.approval[field] = value
    run(lab, code)
    assert lab.events == []


def test_wrong_permit_digest(lab):
    run(lab, 12, approval="0"*64)
    assert not lab.events


@pytest.mark.parametrize("edit,code", [
    ({"host": "localhost"}, 10), ({"host": "127.0.0.1"}, 10), ({"client": HOST}, 10),
    ({"client": "192.0.2.1"}, 10), ({"port": 443}, 10), ({"port": 8443.0}, 10),
    ({"pin": PIN.lower()}, 12), ({"pin": "00"}, 12),
])
def test_bad_binding(lab, edit, code):
    lab.cfg.update(edit)
    run(lab, code)
    assert lab.events == ["handoff"]


@pytest.mark.parametrize("fault,code", [
    ("source", 12), ("untrusted", 12), ("wrong_peer", 12), ("invalid_key", 12),
    ("expired", 12), ("wrong_san", 12), ("timeout", 15),
])
def test_fail_before_send(lab, fault, code):
    lab.fault = fault
    if fault == "wrong_peer":
        lab.leaf = b"replacement"
    if fault == "expired":
        lab.info = INFO | {"notAfter": INFO["notBefore"]}
    if fault == "wrong_san":
        lab.info = INFO | {"subjectAltName": (("DNS", HOST),)}
    run(lab, code)
    assert ("unlock" in lab.events) == (fault == "invalid_key")


@pytest.mark.parametrize("fault,code", [
    ("unauthenticated", 12), ("forbidden", 12), ("rate_limit", 16), ("redirect", 16),
    ("service_error", 16), ("missing_model", 17), ("wrong_model", 18),
    ("null_content", 17), ("tool_call", 17), ("bool_tokens", 17), ("zero_tokens", 17),
    ("over_limit", 20), ("output_mismatch", 19), ("output_limit", 20),
    ("no_usage", 0), ("unknown", 0), ("at_limit", 0), ("lost", 14),
])
def test_gateway_results(lab, fault, code):
    lab.fault = fault
    report = run(lab, code, 1)
    assert report["request_id"] == (None if fault == "lost" else RID)
    if fault in ("no_usage", "unknown"):
        assert report["cases"][0]["completion_tokens"] is None
        assert "unknown" in report["null_reasons"]["$.cases[0].completion_tokens"]


def test_header_redaction(lab):
    lab.rid = "z"*43
    assert run(lab, 17, 1)["request_id"] is None


def test_agent_verdict(lab, monkeypatch):
    original = runner.check_agent
    monkeypatch.setattr(runner, "check_agent", lambda result, _: original(result, "agent_wrong"))
    report = run(lab, 19, 1)
    checks = report["cases"][0]["assertions"]
    assert checks["raw"] == "pass" and checks["agent"] == "fail"
