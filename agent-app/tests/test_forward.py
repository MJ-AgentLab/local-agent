"""Authorization and path controls with no process launch or network."""
import hashlib
import json
from datetime import datetime, timedelta, timezone

import pytest

from lam import dev, forward, local
from lam.contract import Failure

H = "a" * 64


def encode(path, data):
    raw = json.dumps(data).encode()
    path.write_bytes(raw)
    return hashlib.sha256(raw).hexdigest()


@pytest.fixture
def inputs(monkeypatch, tmp_path):
    monkeypatch.setattr(forward, "operator", lambda: "operator")
    monkeypatch.setattr(forward, "_file", lambda path: (0, 0, 100, 0))
    monkeypatch.setattr(forward, "Tunnel", lambda *_: pytest.fail("unexpected launch"))
    if local.os.name != "nt":
        pytest.skip("Windows path checks")
    report = dict(source_sha=H, image_id="sha256:" + H, lock_sha256=local.cli.LOCK,
                  contract_u3_sha256=local.cli.U3)
    proof = dict(**report, mode="dev", scs_ref="synthetic/C1", config_version=dev.VERSION,
                 config_sha256=local.cli.digest(local.cli.ROOT / "dev.local.json"),
                 cleanup="ok", exit_code=0, local_transport=dict(
                     grants=list(local.STEPS), received=list(local.STEPS), connections=3))
    report["config_sha256"] = local.cli.digest(forward.TEMPLATE)
    evidence = tmp_path / "path.json"
    now = datetime.now(timezone.utc)
    start = now - timedelta(seconds=10)
    end = now + timedelta(minutes=5)
    data = dict(version=dev.FORWARD, source_sha=H, image_id=report["image_id"],
                config_sha256=report["config_sha256"], proof_sha256=encode(evidence, proof),
                confirmation_sha256=H, service=forward.SERVICE.copy(), operator="operator",
                start=start.strftime("%Y-%m-%dT%H:%M:%SZ"), end=end.strftime("%Y-%m-%dT%H:%M:%SZ"),
                ssh={})
    return tmp_path / "permit.json", evidence, data, report


@pytest.mark.parametrize("field,value,code", [
    ("operator", "other", 12), ("start", "2000-01-01T00:00:00Z", 12),
    ("end", "2099-01-01T00:00:00Z", 12), ("start", "", 10),
    ("source_sha", "", 21), ("image_id", "latest", 21), ("config_sha256", "", 21),
    ("version", "local/1", 10), ("proof_sha256", "f" * 64, 12),
    ("confirmation_sha256", "", 12), ("service", {}, 12), ("unexpected", 1, 10),
])
def test_refuse(inputs, field, value, code):
    path, proof, data, report = inputs
    data[field] = value
    with pytest.raises(Failure) as exc:
        forward.Approval(path, encode(path, data), proof, report)
    assert exc.value.code == code


@pytest.mark.parametrize("field,value", [
    ("revision", "other"), ("model", "other"), ("runtime", "other"),
    ("contract", "other"), ("max_tokens", 512), ("enable_thinking", 0),
])
def test_service_confirmation(inputs, field, value):
    path, proof, data, report = inputs
    data["service"][field] = value
    with pytest.raises(Failure) as exc:
        forward.Approval(path, encode(path, data), proof, report)
    assert exc.value.code == 12


def test_changed_proof_and_approval(inputs):
    path, proof, data, report = inputs
    sha = encode(path, data)
    approved = forward.Approval(path, sha, proof, report)
    proof.write_text("{}")
    with pytest.raises(Failure):
        forward.Approval(path, sha, proof, report)
    path.write_text("{}")
    with pytest.raises(Failure):
        approved.check(10)


def test_single_use(inputs):
    path, proof, data, report = inputs
    sha = encode(path, data)
    forward.Approval(path, sha, proof, report).consume()
    with pytest.raises(Failure) as exc:
        forward.Approval(path, sha, proof, report).consume()
    assert exc.value.code == 12


def test_forward_interruption_remains_unknown():
    session = forward.ForwardRun(local.cli.new_report("dev"), H, None)
    session.proc = object()
    session.server = type("Stub", (), dict(granted=["health"], received=[]))()
    session.record_failure(22, 200)
    assert [s["calls"] for s in session.report["cases"][0]["steps"]] == [None, 0, 0]


@pytest.mark.parametrize("expired,failed", [(False, False), (True, False), (False, True)])
def test_revoke_before_docker(inputs, monkeypatch, expired, failed):
    from types import SimpleNamespace
    path, proof, data, report = inputs
    approval = forward.Approval(path, encode(path, data), proof, report)
    events = []

    def close():
        events.append("release")
        if failed:
            raise Failure(22)

    def timer(delay, function):
        assert 0 < delay <= 94
        return SimpleNamespace(start=function if expired else lambda: None, ident=None,
                               cancel=lambda: events.append("cancel"))

    monkeypatch.setattr(forward, "Timer", timer)
    monkeypatch.setattr(forward, "Tunnel", lambda settings: SimpleNamespace(
        port=30000, start=lambda: None, close=close,
        recovery=lambda: {"pid": 777, "creation_filetime": "111", "listener": "owned"}))
    session = forward.ForwardRun(dict(cleanup="ok", exit_code=0), approval.sha, proof)
    session.approval = approval
    session.start_endpoint()
    session.close_client = lambda: events.append("docker")
    session.close()
    assert events.index("release") < events.index("docker")
    assert session.report["exit_code"] == (22 if failed else 15 if expired else 0)
    if failed:
        assert session.report["forward_cleanup"]["creation_filetime"] == "111"
        assert session.report["cleanup"] == "failed"
