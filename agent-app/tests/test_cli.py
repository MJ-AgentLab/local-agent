"""Exercise the Python process boundary, persisted evidence and no-clobber rule."""
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest


def invoke(path, *args):
    return subprocess.run(
        [sys.executable, "-B", "-m", "lam", "--report", str(path), *args],
        cwd=Path(__file__).resolve().parents[1], timeout=95,
        env={**os.environ, "LAM_CONFIG_REF": "", "OPENAI_API_KEY": "offline-test-canary",
             "LANGSMITH_TRACING": "true", "LANGSMITH_ENDPOINT": "https://trace.invalid"},
        capture_output=True, text=True,
    )


@pytest.mark.parametrize("args,process_code,case_code,calls", [
    (["--scenario", "success"], 0, 0, [1, 1, 1]),
    (["--scenario", "wire_drift"], 11, 11, [1, 1, 0]),
    (["--scenario", "missing_model"], 17, 17, [1, 1, 1]),
    (["--scenario", "cleanup_failure"], 22, 0, [1, 1, 1]),
    (["--mode", "dev"], 10, 10, [0, 0, 0]),
])
def test_cli(tmp_path, args, process_code, case_code, calls):
    path = tmp_path / "run.json"
    result = invoke(path, *args)
    assert result.returncode == process_code, result.stderr
    raw = path.read_text(encoding="utf-8")
    assert "offline-test-canary" not in raw + result.stderr + result.stdout
    report = json.loads(raw)
    case, = report["cases"]
    assert report["mode"] == ("dev" if "--mode" in args else "mock")
    assert report["exit_code"] == process_code and case["exit_code"] == case_code
    assert [step["calls"] for step in case["steps"]] == calls
    if process_code:
        assert report["run_id"] in result.stderr
    if not case_code:
        assert case["answer_summary"] == "GREEN-BLUE-RED"


def test_report_collision_preserves_history(tmp_path):
    path = tmp_path / "prior.json"
    path.write_bytes(b"prior")
    result = invoke(path, "--scenario", "config")
    assert result.returncode == 22
    assert "run_id=" in result.stderr and "category=config" in result.stderr
    assert path.read_bytes() == b"prior"


def test_failed_sync_never_publishes_success(tmp_path, monkeypatch, capsys):
    from lam import __main__ as cli

    def fail(fd):
        raise OSError("sync failure")

    report = cli.run()
    assert report["exit_code"] == 0
    monkeypatch.setattr(os, "fsync", fail)
    assert cli.save(report, tmp_path / "run.json") == 22
    assert not list(tmp_path.iterdir())
    assert report["run_id"] in capsys.readouterr().err


@pytest.mark.parametrize("scenario,wire,sent", [
    ("bad_request", "pass", 1),
    ("unprocessable", "pass", 1),
    ("wire_drift", "fail", 0),
])
def test_http_rejection_is_not_wire_drift(scenario, wire, sent):
    from lam import __main__ as cli

    case, = cli.run(scenario=scenario)["cases"]
    assert case["exit_code"] == 11
    assert case["assertions"]["wire"] == wire
    assert case["steps"][2]["calls"] == sent


def test_posix_publish_has_no_post_success_cleanup(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from lam import __main__ as cli

    report = cli.run()
    monkeypatch.setattr(cli, "os", SimpleNamespace(
        name="posix", fsync=os.fsync, fstat=os.fstat, path=os.path, link=os.link))
    with monkeypatch.context() as patch:
        def fail_unlink(*args):
            raise OSError("cleanup failed")

        patch.setattr(Path, "unlink", fail_unlink)
        target = tmp_path / "report.json"
        assert cli.save(report, target) == 0
        assert list(tmp_path.iterdir()) == [target]
        assert json.loads(target.read_text(encoding="utf-8")) == report
    prior = target.read_bytes()
    assert cli.save(report, target) == 22
    assert target.read_bytes() == prior
    with monkeypatch.context() as patch:
        def fail_replace(*args):
            raise OSError("publish failed")

        patch.setattr(Path, "replace", fail_replace)
        assert cli.save(report, tmp_path / "other.json") == 22
        assert list(tmp_path.iterdir()) == [target]
