"""Offline launcher gates. Docker and the Windows listener must not start here."""
import json
from types import SimpleNamespace

import pytest

from lam import local, loopback


@pytest.mark.parametrize("change", [
    None, {"host": "127.0.0.1"}, {"host": "localhost"}, {"host": "host.docker.internal."},
    {"port": 0}, {"port": 65535}, {"version": "other"}, {"proxy": True},
])
def test_reject_before_docker(change, tmp_path, monkeypatch):
    unexpected = []
    monkeypatch.setattr(local, "docker", lambda *args: unexpected.append(args))
    config = tmp_path / "test.json"
    if change:
        config.write_text(json.dumps({**local.TEMPLATE, **change}))
    report = local.run(config, "sha256:" + "c" * 64, tmp_path)
    assert not unexpected and report["exit_code"] == 10
    assert [x["calls"] for x in report["cases"][0]["steps"]] == [0, 0, 0]


@pytest.mark.parametrize("rows,code", [
    ([], 14), ([("127.0.0.1", -1)], 12), ([("0.0.0.0", 1)], 12),
    ([("127.0.0.1", 1), ("127.0.0.1", 2)], 12), ([("127.0.0.1", 1)], 0),
])
def test_owner(rows, code, monkeypatch):
    monkeypatch.setattr(loopback, "listeners", lambda port: rows)
    monkeypatch.setattr(loopback, "os", SimpleNamespace(getpid=lambda: 1))
    assert loopback.Endpoint.ownership(SimpleNamespace(port=45678)) == code


def test_grant_once():
    server = SimpleNamespace(granted=[], received=[], accepted=0, ownership=lambda: 0)
    assert loopback.Endpoint.grant(server, "models") == 12
    assert loopback.Endpoint.grant(server, "health") == 0
    assert loopback.Endpoint.grant(server, "health") == 12
    assert loopback.Endpoint.grant(server, "models") == 12
    server.received.append("health")
    server.accepted = 1
    server.ownership = lambda: 12
    assert loopback.Endpoint.grant(server, "models") == 12
    assert server.granted == ["health"]

@pytest.mark.parametrize("confirmed,issued,expected,stage", [
    (0, 0, [0, 0, 0], "preflight"),
    (0, 1, [None, 0, 0], "health"),
    (1, 1, [1, 0, 0], "health"),
    (1, 2, [1, None, 0], "models"),
    (3, 3, [1, 1, 1], "inference"),
])
def test_lost_client_report(confirmed, issued, expected, stage):
    session = local.Run(local.cli.new_report("dev"))
    session.proc = object()
    session.server = SimpleNamespace(granted=list(local.STEPS[:issued]),
                                     received=list(local.STEPS[:confirmed]))
    session.record_failure(22, 4500)
    r = session.report
    case, = r["cases"]
    assert r["evidence_status"] == "incomplete_client_report"
    assert r["exit_code"] == 22 and case["failed_step"] == stage
    assert [step["calls"] for step in case["steps"]] == expected
    reasons = local.cli.null_reasons(r)
    for i, count in enumerate(expected):
        assert (f"$.cases[0].steps[{i}].calls" in reasons) == (count is None)


def test_late_supervisor_failure_keeps_first_error():
    session = local.Run(local.cli.new_report("dev"))
    session.completed = True
    case = session.report["cases"][0]
    case.update(exit_code=16, failed_step="models")
    session.record_failure(22, 300)
    assert case["exit_code"] == 16 and case["failed_step"] == "models"
    assert session.report["exit_code"] == 22


def test_foreign_container_never_stopped(monkeypatch, tmp_path):
    session = local.Run(local.cli.new_report("dev"))
    session.folder = tmp_path
    (tmp_path / "cid").write_text("b" * 64)
    session.proc = SimpleNamespace(poll=lambda: 0, wait=lambda timeout: 0,
                                   stdin=SimpleNamespace(close=lambda: None),
                                   stdout=SimpleNamespace(close=lambda: None))
    commands = []
    monkeypatch.setattr(local, "docker", lambda *args: commands.append(args[0]) or "a" * 64)
    session.close()
    assert commands == ["ps"] and session.report["cleanup"] == "failed"
    assert session.report["cleanup_ref"] == tmp_path.name
    assert (tmp_path / "cid").read_text() == "b" * 64


def test_pipe_cleanup_exception_still_checks_owned_container(monkeypatch, tmp_path):
    session = local.Run(local.cli.new_report("dev"))
    session.folder = tmp_path
    (tmp_path / "cid").write_text("a" * 64)
    events = []

    def broken():
        raise BrokenPipeError()

    def docker(cmd, *args):
        events.append(cmd)
        return "a" * 64 if events == ["stdout", "ps"] else ""

    monkeypatch.setattr(local, "docker", docker)
    session.proc = SimpleNamespace(poll=lambda: 0, wait=lambda timeout: 0,
                                   stdin=SimpleNamespace(close=broken),
                                   stdout=SimpleNamespace(close=lambda: events.append("stdout")))
    session.close()
    assert events == ["stdout", "ps", "stop", "ps"]
    assert session.report["cleanup"] == "failed"


def test_late_receipt_included_before_fallback(monkeypatch, tmp_path):
    def execute(self, parent):
        self.proc = object()
        self.last_step = "models"
        seen = ["health"]
        self.server = SimpleNamespace(granted=["health", "models"], received=seen,
                                      accepted=2, release=lambda: seen.append("models"))
        raise EOFError()

    monkeypatch.setattr(local, "configure", lambda *args: None)
    monkeypatch.setattr(local.Run, "execute", execute)
    monkeypatch.setattr(local.Run, "close_client", lambda self: None)
    result = local.run(None, None, tmp_path)
    assert result["exit_code"] == 22
    assert result["local_transport"]["received"] == ["health", "models"]
    assert [s["calls"] for s in result["cases"][0]["steps"]] == [1, 1, 0]
