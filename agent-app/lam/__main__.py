"""Offline mock or explicitly gated Dev over a Windows supervisor pipe."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import sys
from datetime import datetime, timezone
from uuid import uuid4

from . import dev
from .contract import CATEGORIES, MODEL, Failure, require
from .fixtures import SCENARIOS
from .runner import LIMITS, Session

ROOT = Path(__file__).resolve().parents[1]
LOCK = "aa5c8550e6b76586112099cb671f86515983e4e751e91780ecabe7ca210ce466"
U3 = "cf1636c28a59d7a684601b4d0c25a0901fb2a13fd3f99e765b50abe6e66756a2"
VERSION = "v0.2.1"
RELEASE = ("release_id", "image_id", "archive_sha256", "instance_id", "deployment_ref")


def digest(path):
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def null_reasons(report):
    reasons = {}

    def visit(value, path):
        if isinstance(value, dict):
            for key, item in value.items():
                visit(item, f"{path}.{key}")
        elif isinstance(value, list):
            for i, item in enumerate(value):
                visit(item, f"{path}[{i}]")
        elif value is None:
            field = path.split(".")[-1]
            if field in RELEASE:
                reason = "not a release"
            elif field == "calls":
                reason = "grant issued, client report absent, delivery unconfirmed"
            elif field == "failed_step":
                reason = "no case failure"
            elif field == "source_sha":
                reason = "LAM_SOURCE_SHA absent or invalid"
            elif field in ("lock_sha256", "contract_u3_sha256"):
                reason = "binding file unavailable"
            elif field in ("config_version", "scs_ref"):
                reason = "no trusted configuration or service confirmation"
            else:
                reason = "not reached or no valid value received"
            reasons[path] = reason

    visit(report, "$")
    return reasons


def new_report(mode):
    started = datetime.now(timezone.utc).isoformat()
    checks = dict.fromkeys(("preflight", "health", "models", "wire", "raw", "agent",
                            "inference"), "skipped")
    case = dict(id="LAM-U3-01", version=VERSION, assertions=checks, actual_model=None,
                finish_reason=None, completion_tokens=None, answer_summary=None,
                steps=[dict(name=k, http_status=None, elapsed_ms=0, calls=0) for k in LIMITS])
    source = os.getenv("LAM_SOURCE_SHA", "")
    lock = digest(ROOT / "uv.lock")
    contract = digest(ROOT / "quality" / f"U3-{VERSION}.md")
    mock = mode == "mock"
    return dict(
        schema="lam-report/1", run_id=str(uuid4()), mode=mode, started_at=started,
        environment=f"{sys.platform}/{platform.machine()}/CPython-{platform.python_version()}",
        source_sha=source if re.fullmatch("[0-9a-fA-F]{64}", source) else None,
        lock_sha256=lock, contract_version="C1", u3_version=VERSION,
        contract_u3_sha256=contract, config_version="mock/1" if mock else None,
        scs_ref="synthetic/C1" if mock else None, expected_model=MODEL,
        cleanup="not_applicable", cases=[case], **dict.fromkeys(RELEASE),
    )


def isolate_sdk():
    # Remove inherited SDK defaults before importing LangChain in this CLI process.
    for key in list(os.environ):
        if key.upper().startswith(("OPENAI_", "AZURE_OPENAI_", "LANGSMITH_", "LANGCHAIN_",
                                   "LANGGRAPH_", "OTEL_", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")):
            del os.environ[key]
    os.environ["LANGSMITH_TRACING"] = "false"


def run(mode="mock", scenario="success", *, local=False, forward=False):
    isolate_sdk()
    report = new_report(mode)
    case = report["cases"][0]
    checks = case["assertions"]
    session = Session(case, scenario if mode == "mock" else "success")
    code = 0
    try:
        bound = (report["lock_sha256"], report["contract_u3_sha256"]) == (LOCK, U3)
        if local or forward:
            require(mode == "dev" and scenario == "success" and local != forward, 11)
            version = dev.FORWARD if forward else dev.VERSION
            with dev.watchdog(session):
                cfg = dev.configuration(report["source_sha"] or "", ROOT / "source.sha256", version)
                report.update(config_version=version, scs_ref=dev.SCS if forward else "synthetic/C1")
                session.run(mode, True, bound, local_config=cfg)
        else:
            configured = mode == "dev" and bool(os.getenv("LAM_CONFIG_REF", "").strip())
            session.run(mode, configured, bound)
    except dev.Deadline:
        code = 15
    except Failure as exc:
        code = exc.code
    except Exception:
        code = 22
    finally:
        try:
            session.close()
            if session.client is not None:
                report["cleanup"] = "ok"
        except Exception:
            report["cleanup"] = "failed"

    if code:
        checks[session.stage] = "fail"
        if session.stage == "inference":
            if code == 11 and checks["wire"] != "pass":
                checks["wire"] = "fail"
            elif code in (17, 18, 19, 20):
                checks["agent" if checks["raw"] == "pass" else "raw"] = "fail"
            if code == 19:
                case["answer_summary"] = "mismatch"
    case.update(failed_step=session.stage if code else None, category=CATEGORIES[code],
                exit_code=code)
    report.update(elapsed_ms=int((session.now() - session.started) * 1000),
                  exit_code=22 if report["cleanup"] == "failed" else code)
    report["null_reasons"] = null_reasons(report)
    return report


def publish(partial, path):
    if os.name == "nt":
        partial.rename(path)  # Windows rename refuses an existing destination.
        return
    # Desktop bind mounts may not support renameat2(RENAME_NOREPLACE).
    # Reserve the name exclusively. Replace only our own empty reservation,
    # moving the complete report in one step with nothing left to unlink.
    identity = None
    try:
        with path.open("xb") as reservation:
            identity = os.fstat(reservation.fileno())
        if not os.path.samestat(identity, path.lstat()):
            raise FileExistsError("report reservation changed")
        partial.replace(path)
    except OSError:
        if identity is not None and os.path.samestat(identity, path.lstat()):
            path.unlink()
        raise


def save(report, path):
    case = report["cases"][0]
    code = report["exit_code"]
    # Publish only a fully written and synced file. Neither operation replaces
    # an earlier report if concurrent runs select the same destination.
    partial = path.with_name(f".lam-{uuid4().hex}.partial") if path.name else None
    created = False
    try:
        if not partial:
            raise ValueError("missing report filename")
        payload = json.dumps(report, ensure_ascii=False, allow_nan=False, indent=2)
        with partial.open("x", encoding="utf-8", newline="\n") as output:
            created = True
            output.write(payload + "\n")
            output.flush()
            os.fsync(output.fileno())
        publish(partial, path)
        created = False
    except (OSError, ValueError):
        code = 22
    finally:
        if created:
            try:
                partial.unlink()
            except OSError:
                code = 22
                print(f"run_id={report['run_id']} partial_cleanup=failed", file=sys.stderr)
    if code:
        print(f"run_id={report['run_id']} exit={code} case={case['exit_code']} "
              f"category={case['category']} cleanup={report['cleanup']}", file=sys.stderr)
    return code


def main():
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--mode", choices=("mock", "dev"), default="mock")
    parser.add_argument("--scenario", choices=SCENARIOS, default="success")
    transport = parser.add_mutually_exclusive_group()
    transport.add_argument("--forward", action="store_true", help="controlled supervisor pipe only")
    transport.add_argument("--local", action="store_true", help="synthetic Dev launcher pipe only")
    parser.add_argument("--report", required=True, type=Path)
    args = parser.parse_args()
    report = run(args.mode, args.scenario, local=args.local, forward=args.forward)
    if (args.local or args.forward) and args.mode == "dev" and args.report == Path("-"):
        # The Windows parent is the sole publisher. The pipe is not a durable report.
        try:
            print(json.dumps({"result": report}, allow_nan=False), flush=True)
            return report["exit_code"]
        except (OSError, ValueError):
            return 22
    return save(report, args.report)


if __name__ == "__main__":
    sys.exit(main())
