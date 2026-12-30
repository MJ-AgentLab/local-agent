"""End-to-end C1 checks against the actual locked Agent, never a network."""
import json
import socket
from datetime import datetime

import pytest

from lam import fixtures
from lam import __main__ as cli
from lam.contract import (
    CATEGORIES, Failure, check_answer, check_models, check_raw, check_request,
    check_status, expected_request, load_object,
)
from lam.runner import Session


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    attempts = []

    def blocked(*args, **kwargs):
        attempts.append(True)
        raise AssertionError("network forbidden")

    for func in ("connect", "connect_ex", "sendto"):
        monkeypatch.setattr(socket.socket, func, blocked)
    monkeypatch.setattr(socket, "getaddrinfo", blocked)
    monkeypatch.delenv("LAM_CONFIG_REF", raising=False)
    yield
    assert not attempts


# Expected phase, count and code are independent of production scenario dispatch.
CASES = [
    ("preflight", 0, 10, "config"),
    ("preflight", 0, 11, "invalid_request empty_messages"),
    ("preflight", 0, 12, "unauthorized"),
    ("preflight", 0, 14, "no_forward"),
    ("preflight", 0, 21, "binding_mismatch"),
    ("health", 1, 13, "not_ready"),
    ("health", 1, 14, "unavailable"),
    ("health", 1, 15, "timeout"),
    ("models", 1, 12, "lost_trust"),
    ("models", 2, 15, "models_timeout"),
    ("models", 2, 17, "empty_models"),
    ("models", 2, 18, "model_mismatch"),
    ("inference", 2, 11, "wire_drift"),
    ("inference", 2, 15, "total_timeout"),
    ("inference", 3, 11, "bad_request unprocessable"),
    ("inference", 3, 12, "unauthenticated forbidden"),
    ("inference", 3, 14, "disconnected"),
    ("inference", 3, 15, "inference_timeout"),
    ("inference", 3, 16, "service_error redirect rate_limit"),
    ("inference", 3, 17, "invalid_response missing_model null_content reasoning_only "
                         "no_usage bool_tokens zero_tokens bad_finish tool_call agent_missing agent_tool"),
    ("inference", 3, 18, "wrong_model"),
    ("inference", 3, 19, "output_mismatch agent_wrong"),
    ("inference", 3, 20, "output_limit over_limit"),
    ("inference", 3, 22, "execution_error"),
    (None, 3, 0, "success at_limit cleanup_failure"),
]


@pytest.mark.parametrize("scenario,phase,count,code", [
    (name, stage, calls, expected)
    for stage, calls, expected, names in CASES for name in names.split()
])
def test_scenario(scenario, phase, count, code):
    report = cli.run(scenario=scenario)
    case, = report["cases"]
    assert report["exit_code"] == (22 if scenario == "cleanup_failure" else code)
    assert (case["failed_step"], case["exit_code"], case["category"]) == (
        phase, code, CATEGORIES[code])
    assert [s["calls"] for s in case["steps"]] == [int(i < count) for i in range(3)]
    assert all(s["elapsed_ms"] >= 0 for s in case["steps"])
    assert all(s["http_status"] is None for s in case["steps"][count:])
    if phase:
        assert case["assertions"][phase] == "fail"
    else:
        assert set(case["assertions"].values()) == {"pass"}
        assert case["answer_summary"] == "GREEN-BLUE-RED"
        assert case["completion_tokens"] == (128 if scenario == "at_limit" else 6)
    if scenario.startswith("agent_"):
        assert case["assertions"]["raw"] == "pass"
        assert case["assertions"]["agent"] == "fail"
    if code == 15:
        assert report["elapsed_ms"] >= {
            "timeout": 5000, "models_timeout": 10000,
            "inference_timeout": 60000, "total_timeout": 75000,
        }[scenario]


def test_signed_examples_and_final_wire(monkeypatch):
    text = (cli.ROOT / "quality" / "U3-v0.2.1.md").read_text(encoding="utf-8")
    request, models, response = [json.loads(part.split("```")[0])
                                 for part in text.split("```json")[1:]]
    assert fixtures.response("models", "success").json() == models
    assert fixtures.response("inference", "success").json() == response
    assert expected_request() == request
    seen = []
    send = Session.exchange

    def capture(self, req):
        seen.append((req.method, str(req.url), req.content))
        return send(self, req)

    monkeypatch.setattr(Session, "exchange", capture)
    for key in ("LANGSMITH_TRACING", "LANGCHAIN_TRACING_V2", "OPENAI_BASE_URL",
                "OPENAI_PROXY", "HTTPS_PROXY", "LANGSMITH_ENDPOINT"):
        monkeypatch.setenv(key, "true" if "TRACING" in key else "https://forbidden.invalid")
    result = cli.run()
    assert result["exit_code"] == 0
    assert [(m, u) for m, u, _ in seen] == [
        ("GET", "https://lam.invalid/health"),
        ("GET", "https://lam.invalid/v1/models"),
        ("POST", "https://lam.invalid/v1/chat/completions"),
    ]
    assert json.loads(seen[-1][2]) == request


def test_report(monkeypatch):
    monkeypatch.setenv("LAM_SOURCE_SHA", "a" * 64)
    result = cli.run()
    assert result["schema"] == "lam-report/1" and result["run_id"]
    assert datetime.fromisoformat(result["started_at"]).utcoffset() is not None
    assert result["lock_sha256"] == cli.LOCK and result["contract_u3_sha256"] == cli.U3
    assert result["source_sha"] == "a" * 64 and result["cleanup"] == "ok"
    assert set(result["null_reasons"]) == {
        "$.release_id", "$.image_id", "$.archive_sha256", "$.instance_id",
        "$.deployment_ref", "$.cases[0].failed_step",
    }
    assert all(result["null_reasons"].values())
    assert "synthetic" not in json.dumps(result["cases"])


def test_dev_never_sends(monkeypatch):
    for ref, code in [("", 10), ("synthetic-ref", 12)]:
        monkeypatch.setenv("LAM_CONFIG_REF", ref)
        report = cli.run("dev")
        assert report["exit_code"] == code and report["mode"] == "dev"
        assert all(s["calls"] == 0 for s in report["cases"][0]["steps"])
        assert ref == "" or ref not in json.dumps(report)


@pytest.mark.parametrize("file", ["uv.lock", "U3-v0.2.1.md"])
def test_actual_binding_drift(monkeypatch, file):
    digest = cli.digest
    monkeypatch.setattr(cli, "digest", lambda path: "0" * 64 if path.name == file else digest(path))
    report = cli.run()
    assert report["exit_code"] == 21
    assert all(s["calls"] == 0 for s in report["cases"][0]["steps"])


def test_repeated_post_is_blocked_before_delivery(monkeypatch):
    send = Session.exchange
    delivered = []
    respond = fixtures.response

    def duplicate(self, request):
        response = send(self, request)
        if request.method == "POST":
            send(self, request)
        return response

    def record(step, scenario):
        delivered.append(step)
        return respond(step, scenario)

    monkeypatch.setattr(Session, "exchange", duplicate)
    monkeypatch.setattr(fixtures, "response", record)
    report = cli.run()
    assert report["exit_code"] == 11
    assert delivered == ["health", "models", "inference"]


def test_slow_response_cannot_be_accepted(monkeypatch):
    from lam import runner

    clock = [0]
    respond = fixtures.response

    def slow(step, scenario):
        clock[0] += 5
        return respond(step, scenario)

    monkeypatch.setattr(runner, "monotonic", lambda: clock[0])
    monkeypatch.setattr(fixtures, "response", slow)
    report = cli.run()
    case, = report["cases"]
    assert report["exit_code"] == 15 and case["failed_step"] == "health"
    assert case["steps"][0]["http_status"] == 200
    assert [s["calls"] for s in case["steps"]] == [1, 0, 0]


def test_redaction_and_missing_source(monkeypatch):
    monkeypatch.delenv("LAM_SOURCE_SHA", raising=False)
    report = cli.run(scenario="reasoning_only")
    assert report["source_sha"] is None and report["null_reasons"]["$.source_sha"]
    assert report["cases"][0]["answer_summary"] is None
    text = json.dumps(report)
    assert all(value not in text for value in ("reasoning", "lam.invalid", "Authorization"))


@pytest.mark.parametrize("name,status", [
    ("not_ready", 503), ("redirect", 301), ("rate_limit", 429),
    ("bad_request", 400), ("forbidden", 403), ("service_error", 500),
])
def test_http_evidence(name, status):
    case, = cli.run(scenario=name)["cases"]
    sent = [step["http_status"] for step in case["steps"] if step["calls"]]
    assert sent == ([503] if status == 503 else [200, 200, status])


def test_cleanup_and_save_preserve_case(monkeypatch, capsys):
    def fail(*args, **kwargs):
        raise OSError("sensitive")

    monkeypatch.setattr(Session, "close", fail)
    report = cli.run(scenario="not_ready")
    assert report["exit_code"] == 22 and report["cleanup"] == "failed"
    monkeypatch.setattr(cli.Path, "open", fail)
    assert cli.save(report, cli.Path("unused")) == 22
    assert report["cases"][0]["exit_code"] == 13
    err = capsys.readouterr().err
    assert report["run_id"] in err and "not_ready" in err and "sensitive" not in err


def rejects(code, function, *args):
    with pytest.raises(Failure) as error:
        function(*args)
    assert error.value.code == code


@pytest.mark.parametrize("change", [
    {"stream": 0}, {"temperature": False}, {"max_tokens": 128.0}, {"messages": []},
    {"tools": []}, {"chat_template_kwargs": {"enable_thinking": 0}},
    {"max_completion_tokens": 128}, {"model": "other"}, {"stream": True},
])
def test_strict_request(change):
    rejects(11, check_request, expected_request() | change)


@pytest.mark.parametrize("data", [b"null", b"[]", b"NaN", b'{"x":NaN}', b"\xff",
                                  b'data: {}', b'{"model":"a","model":"b"}'])
def test_strict_json(data):
    rejects(17, load_object, data)


@pytest.mark.parametrize("invalid", [None, [], {"id": ""}, {"id": 1}, {}])
def test_all_ids_required(invalid):
    rejects(17, check_models, {"data": [{"id": "nemotron-3-super"}, invalid]})


@pytest.mark.parametrize("bad", [
    None, [], "", " ", "green-blue-red", "GREEN- BLUE-RED", "GREEN-BLUE-RED.",
    "\u00a0GREEN-BLUE-RED", "```GREEN-BLUE-RED```", "Answer: GREEN-BLUE-RED",
])
def test_only_ascii_edge_whitespace(bad):
    assert check_answer("\t\r GREEN-BLUE-RED \n") == "GREEN-BLUE-RED"
    rejects(17 if bad in (None, [], "", " ") else 19, check_answer, bad)


def test_first_failure_and_types():
    body = fixtures.response("inference", "success").json()
    rejects(18, check_raw, {"model": "other", "choices": []}, {})
    for value in (None, "", 1, False, []):
        rejects(17, check_raw, body | {"model": value}, {})
    rejects(17, check_raw, body | {"error": {}}, {})
    rejects(17, check_raw, body | {"choices": body["choices"] * 2}, {})
    body["usage"]["completion_tokens"] = 1.0
    rejects(17, check_raw, body, {})
    body["usage"]["completion_tokens"] = 1
    check_raw(body, {})
    choice = body["choices"][0]
    choice["message"]["role"] = "user"
    rejects(17, check_raw, body, {})
    choice["message"]["content"] = None
    choice["finish_reason"] = "length"
    rejects(20, check_raw, body, {})
    rejects(16, check_status, "models", 503)
    rejects(16, check_status, "health", 204)
