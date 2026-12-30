"""One separately approved Windows Dev POST to the LAG gateway."""
import argparse
from copy import deepcopy
import ctypes
from datetime import datetime, timezone
import os
from pathlib import Path
import stat
import sys
from threading import Event, Thread

import httpx

from . import __main__ as cli
from .contract import CATEGORIES, Failure, check_request, expected_request, require
from .forward import digest, operator, read_bound, timestamp
from .lan_transport import Gateway
from .runner import LIMITS, Session
from .snapshot import source_id

VERSION = "lan/1"
BINDINGS = ("source_sha", "lock_sha256", "contract_u3_sha256")
FIELDS = {"version", "operator", "start", "end", "calls", "report", *BINDINGS}


def local_path(path):
    require(path.is_absolute() and len(path.drive) == 2 and path.name and ".." not in path.parts
            and ":" not in str(path)[2:] and not path.is_reserved(), 10)
    require(ctypes.windll.kernel32.GetDriveTypeW(path.anchor) == 3, 12)
    try:
        for folder in reversed(path.parents):
            require(not folder.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT, 12)
    except OSError:
        raise Failure(10) from None


def platform_check():
    require(sys.platform == "win32" and sys.maxsize > 2**32, 12)


class Permit:
    def __init__(self, path, approval, destination, report):
        platform_check()
        local_path(destination)
        require(not os.path.lexists(destination), 22)
        require(path is not None and digest(approval), 12)
        local_path(path)
        data = read_bound(path, approval, 12)
        require(data.keys() == FIELDS and data["version"] == VERSION, 10)
        require(type(data["calls"]) is int and data["calls"] == 1, 12)
        require(data["report"] == str(destination), 12)
        require(data["operator"] == operator(), 12)
        self.start, self.end = timestamp(data["start"]), timestamp(data["end"])
        require(0 < (self.end - self.start).total_seconds() <= 600, 12)
        self.destination, self.path, self.approval = destination, path, approval
        report["source_sha"] = source_id()
        require(report["lock_sha256"] == cli.LOCK and report["contract_u3_sha256"] == cli.U3, 21)
        require(all(report[k] == data[k] for k in BINDINGS), 21)
        self.source = report["source_sha"]
        self.check(75)
        # Same permit, even copied elsewhere, still binds the same absolute output.
        marker = destination.with_name(f".lam-{approval}.used")
        try:
            with marker.open("xb"):
                pass
        except OSError:
            raise Failure(12) from None

    def check(self, reserve=0):
        require(cli.digest(self.path) == self.approval, 12)
        require(not os.path.lexists(self.destination), 22)
        require(source_id() == self.source, 21)
        now = datetime.now(timezone.utc)
        require(self.start <= now < self.end and (self.end - now).total_seconds() >= reserve, 12)


class LanSession(Session):
    allow_unknown_usage = True

    def __init__(self, report):
        super().__init__(report["cases"][0], "success")
        self.report = report
        self.prepared = Event()
        self.cancelled = Event()
        self.code = 0

    def guard(self):
        require(not self.cancelled.is_set(), 15)
        super().guard()

    def execute(self, path, approval, destination):
        try:
            self.permit = Permit(path, approval, destination, self.report)
            self.guard()
            self.body = expected_request()
            check_request(self.body)
            self.local = Gateway(self, self.report)
            self.origin = self.local.origin
            self.client = httpx.Client(transport=self.local, trust_env=False, follow_redirects=False)
            self.guard()
            self.case["assertions"]["preflight"] = "pass"
            self.stage = "inference"
            self.step = self.case["steps"][2]
            self.inference_start = self.now()
            self.deadline = min(self.deadline, self.inference_start + LIMITS[self.stage])
            self.prepared.set()
            self.perform()
            self.guard()
            self.case["assertions"][self.stage] = "pass"
        except BaseException as exc:
            failure = self.failure or exc
            self.code = failure.code if isinstance(failure, Failure) else 22
        finally:
            self.prepared.set()

    def supervise(self, *args):
        # The main thread enforces wall time independently of SDK and socket timeouts.
        worker = Thread(target=self.execute, args=args, daemon=True)
        worker.start()
        self.prepared.wait(max(0, self.started + 75 - self.now()))
        worker.join(max(0, self.deadline - self.now()))
        expired = worker.is_alive() or self.now() >= self.deadline
        if expired:
            self.cancelled.set()
        try:
            self.close()
            if self.client is not None:
                self.report["cleanup"] = "ok"
        except Exception:
            self.report["cleanup"] = "failed"
        # Cancelling the worker bars all later sends. Do not wait for SDK teardown.
        return self.verdict(15 if expired else self.code)

    def verdict(self, code):
        report = deepcopy(self.report)
        case = report["cases"][0]
        checks = case["assertions"]
        if self.stage == "inference":
            case["steps"][2]["elapsed_ms"] = int((self.now() - self.inference_start) * 1000)
        if code:
            checks[self.stage] = "fail"
            if code == 11 and self.stage == "inference":
                checks["wire"] = "fail"
            if code in (17, 18, 19, 20):
                checks["agent" if checks["raw"] == "pass" else "raw"] = "fail"
            if code == 19:
                case["answer_summary"] = "mismatch"
        case.update(exit_code=code, failed_step=self.stage if code else None, category=CATEGORIES[code])
        report.update(elapsed_ms=int((self.now() - self.started) * 1000),
                      exit_code=22 if report["cleanup"] == "failed" else code)
        report["null_reasons"] = cli.null_reasons(report)
        for index in (0, 1):
            report["null_reasons"][f"$.cases[0].steps[{index}].http_status"] = "LAN POST only"
        if checks["raw"] == "pass" and case["completion_tokens"] is None:
            report["null_reasons"]["$.cases[0].completion_tokens"] = "gateway usage unknown"
        return report


def run(permit, approval, destination):
    cli.isolate_sdk()
    os.environ.pop("SSLKEYLOGFILE", None)
    report = cli.new_report("dev")
    report.update(source_sha=None, config_version=VERSION, scs_ref="DCP/LAG-9/52b5044d",
                  approval_sha256=approval if digest(approval) else None, request_id=None)
    return LanSession(report).supervise(permit, approval, destination)


def main():
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--permit", type=Path)
    parser.add_argument("--approval-sha256")
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args()
    try:
        platform_check()
        local_path(args.report)
        require(not os.path.lexists(args.report), 22)
    except Failure as exc:
        print(f"LAN preflight exit={exc.code}", file=sys.stderr)
        return exc.code
    report = run(args.permit, args.approval_sha256, args.report)
    result = cli.save(report, args.report)
    if report["cases"][0]["exit_code"] == 15:
        sys.stderr.flush()
        os._exit(result)  # Do not let SDK shutdown hooks extend the deadline.
    return result


if __name__ == "__main__":
    sys.exit(main())
