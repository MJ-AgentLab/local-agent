"""No Docker, resolver or real sockets. Exercise the complete SDK over in-memory HTTP."""
from io import BytesIO
import json
from pathlib import Path
import socket
from types import SimpleNamespace

import pytest

from lam import __main__ as cli
from lam import contract, dev, fixtures, runner

SOURCE = "a" * 64
TOKEN = "c" * 32
PORT = 32123
CFG = dict(version="local/1", host="host.docker.internal", port=PORT, token=TOKEN, source=SOURCE)
GRANT = dict(code=0, token=TOKEN, port=PORT)


def pipe(*rows):
    return BytesIO(b"".join(r if isinstance(r, bytes) else json.dumps(r).encode() + b"\n"
                            for r in rows))


@pytest.fixture
def host(monkeypatch):
    h = SimpleNamespace(ips=["192.168.65.1"], queries=[], connections=[], written=[],
                        alarms=[], closed=[], fault=None, blocked=[])
    h.stdin = SimpleNamespace(buffer=pipe(CFG, GRANT, GRANT, GRANT))
    monkeypatch.setattr(dev, "sys", SimpleNamespace(platform="linux", stdin=h.stdin))
    monkeypatch.setattr(dev, "signal", SimpleNamespace(
        ITIMER_REAL=0, SIGALRM=14, getitimer=lambda _: (0, 0),
        signal=lambda *_: None, setitimer=lambda _, seconds: h.alarms.append(seconds)))
    monkeypatch.setenv("LAM_SOURCE_SHA", SOURCE)
    read_text = Path.read_text

    def read_snapshot(path, *args, **kwargs):
        if path == cli.ROOT / "source.sha256":
            return SOURCE + "\n"
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_snapshot)

    def blocked(*args, **kwargs):
        h.blocked.append(True)
        raise AssertionError("network forbidden")

    monkeypatch.setattr(socket, "getaddrinfo", blocked)
    for operation in ("connect", "connect_ex", "sendto"):
        monkeypatch.setattr(socket.socket, operation, blocked)

    def resolve(*args):
        h.queries.append(args)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, PORT)) for ip in h.ips]

    class MemorySocket:
        def __init__(self, *_):
            self.data = bytearray()

        def settimeout(self, value):
            assert value > 0

        def connect(self, target):
            self.index = len(h.connections)
            h.connections.append(target)
            h.written.append(self.data)
            if h.fault == "connect":
                raise ConnectionRefusedError()

        def sendall(self, chunk):
            self.data.extend(chunk)

        def makefile(self, *_):
            if h.fault == "alarm" and self.index == 2:
                dev.expire()
            if h.fault == "hangup":
                return BytesIO()
            stage = tuple(fixtures.PATHS)[self.index]
            res = fixtures.response(stage, h.fault)
            marker = "wrong" if h.fault == "spoof" else TOKEN
            size = dev.MAX_BODY + 1 if h.fault == "huge" else len(res.content)
            header = (f"HTTP/1.1 {res.status_code} Synthetic\r\nX-LAM-Local: {marker}\r\n"
                      f"Content-Type: application/json\r\nContent-Length: {size}\r\n"
                      "Connection: close\r\n\r\n")
            return BytesIO(header.encode() + res.content)

        def close(self):
            h.closed.append(self.index)

    monkeypatch.setattr(dev, "socket", SimpleNamespace(
        AF_INET=socket.AF_INET, SOCK_STREAM=socket.SOCK_STREAM, getaddrinfo=resolve,
        socket=MemorySocket))
    yield h
    assert not h.blocked


def check(host, code=0, count=3):
    report = cli.run("dev", local=True)
    case, = report["cases"]
    assert report["exit_code"] == case["exit_code"] == code, report
    assert case["category"] == contract.CATEGORIES[code]
    assert [s["calls"] for s in case["steps"]] == [int(i < count) for i in range(3)]
    assert len(host.connections) == count
    assert host.closed == list(range(count))
    assert TOKEN not in json.dumps(report)
    assert host.alarms[-1] == 0
    return report


def test_dev_agent_wire(host, capsys):
    report = check(host)
    assert report["source_sha"] == SOURCE
    assert report["config_version"] == "local/1" and report["scs_ref"] == "synthetic/C1"
    assert set(report["cases"][0]["assertions"].values()) == {"pass"}
    assert report["cases"][0]["answer_summary"] == "GREEN-BLUE-RED"
    assert host.queries == [(dev.HOST, PORT, socket.AF_INET, socket.SOCK_STREAM)]
    assert host.connections == [(host.ips[0], PORT)] * 3
    assert capsys.readouterr().out == ''.join('{"step":"' + s + '"}\n' for s in fixtures.PATHS)
    for n, data in enumerate(host.written):
        headers, payload = data.split(b"\r\n\r\n")
        first, *lines = headers.decode().split("\r\n")
        path = list(fixtures.PATHS.values())[n]
        assert first == ("POST" if n == 2 else "GET") + f" {path} HTTP/1.1"
        assert len(lines) == 5
        assert dict(line.split(": ", 1) for line in lines) == {
            "Host": f"{dev.HOST}:{PORT}", "Content-Length": str(len(payload)),
            "Content-Type": "application/json", "Connection": "close", "X-LAM-Local": TOKEN}
        if n == 2:
            contract.check_request(json.loads(payload))
        else:
            assert not payload


@pytest.mark.parametrize("edit,code", [
    ({"port": True}, 10), ({"port": 1023}, 10), ({"port": 65536}, 10),
    ({"host": "127.0.0.1"}, 10), ({"host": "other.invalid"}, 10),
    ({"token": TOKEN.upper()}, 10), ({"token": 12}, 10), ({"x": 1}, 10),
    ({"version": "local/2"}, 10), ({"source": "b" * 64}, 21),
])
def test_invalid_config_no_dns(host, edit, code):
    host.stdin.buffer = pipe(CFG | edit)
    check(host, code, 0)
    assert not host.queries


@pytest.mark.parametrize("line", [b"", b"{}\n", b'{"code":0,"code":0}\n', b"x" * 1025])
def test_invalid_line(host, line):
    host.stdin.buffer = pipe(line)
    check(host, 10, 0)
    assert not host.queries


@pytest.mark.parametrize("edit,code", [
    ({"code": c}, c) for c in (10, 12, 14, 15, 22)
] + [({"code": False}, 12), ({"code": 1}, 12), ({"extra": 0}, 12),
     ({"port": PORT + 1}, 10), ({"port": float(PORT)}, 10), ({"token": ""}, 12)])
def test_denied_before_first_lookup(host, edit, code):
    host.stdin.buffer = pipe(CFG, GRANT | edit)
    report = check(host, code, 0)
    assert report["config_version"] == dev.VERSION and report["scs_ref"] == "synthetic/C1"
    assert not host.queries


@pytest.mark.parametrize("previous", [1, 2])
def test_ownership_lost(host, previous):
    host.stdin.buffer = pipe(CFG, *([GRANT] * previous), GRANT | {"token": "0" * 32})
    check(host, 12, previous)
    assert len(host.queries) == 1


@pytest.mark.parametrize("ips", [[], ["127.0.0.1"], ["169.254.1.1"], ["192.0.2.1"],
                                 ["10.0.0.2", "172.16.1.2"]])
def test_untrusted_dns(host, ips):
    host.ips = ips
    check(host, 12, 0)


@pytest.mark.parametrize("fault,code,count", [
    ("spoof", 12, 1), ("redirect", 16, 3), ("missing_model", 17, 3),
    ("huge", 17, 1), ("connect", 14, 1), ("hangup", 14, 1), ("alarm", 15, 3),
    ("output_limit", 20, 3), ("wrong_model", 18, 3), ("output_mismatch", 19, 3),
])
def test_first_error_and_alarm_through_sdk(host, fault, code, count):
    host.fault = fault
    check(host, code, count)


def test_total_deadline_includes_preparation(host, monkeypatch):
    clock = [0]
    monkeypatch.setattr(runner, "monotonic", lambda: clock[0])
    configure = dev.configuration

    def delayed(*args):
        clock[0] = 73
        return configure(*args)

    monkeypatch.setattr(dev, "configuration", delayed)
    check(host)
    assert host.alarms == [75, 2, 2, 2, 2, 2, 2, 0]


def test_reject_without_explicit_dev(host, monkeypatch):
    assert cli.run("mock", local=True)["exit_code"] == 11
    assert cli.run("dev", "redirect", local=True)["exit_code"] == 11
    monkeypatch.setattr(dev.sys, "platform", "win32")
    assert cli.run("dev", local=True)["exit_code"] == 12
    assert not host.queries and not host.connections


@pytest.mark.parametrize("binding", ["lock", "u3", "source"])
def test_drift_stops_before_grant(host, monkeypatch, binding, capsys):
    if binding == "source":
        monkeypatch.setenv("LAM_SOURCE_SHA", "b" * 64)
    else:
        monkeypatch.setattr(cli, binding.upper(), "0" * 64)
    check(host, 21, 0)
    assert not host.queries and capsys.readouterr().out == ""


def test_local_wire_rejected_before_third_grant(host, monkeypatch, capsys):
    build = runner.build_agent

    def drift(client, body, scenario, origin):
        return build(client, body, "wire_drift", origin)

    monkeypatch.setattr(runner, "build_agent", drift)
    report = check(host, 11, 2)
    assert report["cases"][0]["assertions"]["wire"] == "fail"
    assert capsys.readouterr().out.splitlines() == ['{"step":"health"}', '{"step":"models"}']


def test_second_verdict_required(host, monkeypatch):
    validate = runner.check_agent
    monkeypatch.setattr(runner, "check_agent", lambda result, _: validate(result, "agent_wrong"))
    report = check(host, 19, 3)
    checks = report["cases"][0]["assertions"]
    assert checks["raw"] == "pass" and checks["agent"] == "fail"



def test_forward_wire_uses_no_synthetic_header(host):
    host.stdin.buffer = pipe(dict(CFG, version=dev.FORWARD), GRANT, GRANT, GRANT)
    report = cli.run("dev", forward=True)
    assert report["exit_code"] == 0
    assert report["config_version"] == dev.FORWARD and report["scs_ref"] == dev.SCS
    assert len(host.connections) == 3 and len(host.queries) == 1
    for raw in host.written:
        assert b"X-LAM-Local" not in raw and b"Authorization" not in raw
        assert TOKEN.encode() not in raw


def test_forward_refuses_synthetic_config(host):
    assert cli.run("dev", forward=True)["exit_code"] == 10
    assert not host.queries and not host.connections
