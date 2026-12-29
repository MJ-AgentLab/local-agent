"""One approved Windows OpenSSH session. Never invoked by mock or local Dev."""
import argparse
import ctypes
from datetime import datetime, timezone
import hashlib
import os
from pathlib import Path
import re
import secrets
import sys
from threading import Timer

from . import __main__ as cli, dev, local
from .contract import CATEGORIES, MODEL, Failure, load_object, require
from .loopback import STEPS
from .runner import LIMITS
from .ssh import Tunnel, _file

TEMPLATE = cli.ROOT / "dev.ssh.json"
SERVICE = dict(model=MODEL, revision="4f0cf9daaeb7a4d5e23f80a00e7ed15f0e03caf6",
               runtime="vLLM 0.17.1+bd67d66a linux/arm64", contract=dev.SCS,
               max_tokens=128, enable_thinking=False)
FIELDS = {"version", "operator", "start", "end", "source_sha", "image_id", "config_sha256",
          "proof_sha256", "service", "confirmation_sha256", "ssh"}


def operator():
    # NameSamCompatible on the current Windows security token, not USERNAME.
    size = ctypes.c_ulong(512)
    value = ctypes.create_unicode_buffer(size.value)
    require(ctypes.windll.secur32.GetUserNameExW(2, value, ctypes.byref(size)), 12)
    return value.value


def timestamp(value):
    try:
        require(isinstance(value, str) and len(value) == 20, 10)
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        raise Failure(10) from None


def digest(value):
    return isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value)


def read_bound(path, expected, code):
    require(path is not None and digest(expected), code)
    try:
        require(path.is_absolute() and len(path.drive) == 2 and not path.is_symlink(), code)
        require(_file(str(path))[2] <= 32768, code)
        raw = path.read_bytes()
    except OSError:
        raise Failure(code) from None
    require(hashlib.sha256(raw).hexdigest() == expected, code)
    return load_object(raw, code)


def check_proof(proof, report):
    """Require a separately accepted, same-build Windows loopback run."""
    for key in ("source_sha", "image_id", "lock_sha256", "contract_u3_sha256"):
        require(proof.get(key) == report[key], 12)
    require(proof.get("mode") == "dev" and proof.get("config_version") == dev.VERSION
            and proof.get("config_sha256") == cli.digest(cli.ROOT / "dev.local.json")
            and proof.get("scs_ref") == "synthetic/C1" and proof.get("cleanup") == "ok"
            and proof.get("exit_code") == 0 and "evidence_status" not in proof, 12)
    require(proof.get("local_transport") == dict(grants=list(STEPS), received=list(STEPS),
                                                 connections=3), 12)


class Approval:
    def __init__(self, path, approval_sha, proof, report):
        # approval_sha comes from the Owner's separate authorization record.
        data = read_bound(path, approval_sha, 12)
        require(data.keys() == FIELDS and data["version"] == dev.FORWARD, 10)
        require(data["operator"] == operator(), 12)
        for key in ("source_sha", "image_id", "config_sha256"):
            require(data[key] == report[key], 21)
        require(data["service"] == SERVICE and data["service"]["enable_thinking"] is False
                and type(data["service"]["max_tokens"]) is int
                and digest(data["confirmation_sha256"]), 12)
        self.start, self.end = timestamp(data["start"]), timestamp(data["end"])
        require(0 < (self.end - self.start).total_seconds() <= 600, 12)
        self.path, self.sha = path, approval_sha
        self.check(110)
        check_proof(read_bound(proof, data["proof_sha256"], 12), report)
        self.settings = data["ssh"]
        require(isinstance(self.settings, dict) and self.settings.get("user") != "root", 10)
        self.receipt = dict(approval_sha256=approval_sha, proof_sha256=data["proof_sha256"],
                            confirmation_sha256=data["confirmation_sha256"])

    def check(self, reserve):
        require(cli.digest(self.path) == self.sha, 12)
        now = datetime.now(timezone.utc)
        remaining = (self.end - now).total_seconds()
        require(self.start <= now and remaining >= reserve, 12)
        return remaining

    def consume(self):
        self.check(110)
        # A failed start consumes this authorization too. No automatic replay.
        try:
            with self.path.with_name(f".lam-{self.sha}.used").open("xb"):
                pass
        except OSError:
            raise Failure(12) from None


class Forward:
    def __init__(self, approval):
        self.approval = approval
        self.tunnel = Tunnel(approval.settings)
        self.port = self.tunnel.port
        self.token = secrets.token_hex(16)
        self.timer = None
        self.expired = False
        self.closed_at = None
        self.recovery = None
        self.granted = []
        self.received = []  # No independent observation of the remote HTTP server.

    def start(self):
        self.approval.consume()
        self.tunnel.start()
        # Guard the listener independently of Docker startup, pipe and cleanup latency.
        remaining = self.approval.check(90)
        self.timer = Timer(min(94, remaining - 5), self.expire)
        self.timer.start()

    def expire(self):
        self.expired = True
        try:
            self.tunnel.close()
            if self.closed_at is None:
                self.closed_at = datetime.now(timezone.utc)
        except Exception:
            self.recovery = self.tunnel.recovery()

    def grant(self, step):
        if len(self.granted) >= len(STEPS) or step != STEPS[len(self.granted)]:
            return 12
        try:
            self.tunnel.verify()
            self.approval.check(LIMITS[step] + 10)
            require(not self.expired, 15)
        except Failure as exc:
            return exc.code
        except Exception:
            return 12
        self.granted.append(step)
        return 0

    def release(self):
        if self.timer is not None:
            self.timer.cancel()
            if self.timer.ident is not None:
                self.timer.join()
        try:
            self.tunnel.close()
            if self.closed_at is None:
                self.closed_at = datetime.now(timezone.utc)
        except Exception:
            self.recovery = self.tunnel.recovery()
            raise
        if self.timer and self.closed_at >= self.approval.end and not self.recovery:
            self.recovery = {"status": "release_confirmed_late"}
        require(self.recovery is None, 22)


class ForwardRun(local.Run):
    transport = "--forward"

    def __init__(self, report, approval_sha, proof):
        super().__init__(report)
        self.approval_sha, self.proof = approval_sha, proof

    def configure(self, config, image):
        require(os.name == "nt" and config is not None, 10)
        require(digest(self.approval_sha) and self.proof, 12)
        template = load_object(TEMPLATE.read_bytes(), 10)
        require(template == dict(**SERVICE, version=dev.FORWARD, host=dev.HOST,
                                 authentication="windows-agent",
                                 target="127.0.0.1:8000", case="LAM-U3-01",
                                 calls=[1, 1, 1], seconds=75), 10)
        self.report.update(config_version=dev.FORWARD, config_sha256=cli.digest(TEMPLATE))
        local.check_image(image, self.report)
        self.approval = Approval(config, self.approval_sha, self.proof, self.report)
        self.report.update(scs_ref=dev.SCS, **self.approval.receipt)

    def start_endpoint(self):
        self.server = Forward(self.approval)
        self.server.start()

    def verify_success(self, calls):
        require(self.server.granted == list(STEPS) and list(calls.values()) == [1, 1, 1], 22)

    def releases(self):
        # Revoke access before waiting for any Docker shutdown or ownership checks.
        return self.server.release if self.server else None, self.close_client

    def observation(self):
        details = dict(forward_grants=self.server.granted, **self.approval.receipt)
        if self.server.recovery:
            details["forward_cleanup"] = self.server.recovery
        if self.server.expired:
            details["forward_deadline"] = "expired"
            if self.report.get("exit_code") == 0:
                self.report.update(exit_code=15, supervisor_error=CATEGORIES[15])
        return details


def main():
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--permit", type=Path)
    parser.add_argument("--approval-sha256")
    parser.add_argument("--proof", type=Path)
    parser.add_argument("--image")
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args()
    if os.path.lexists(args.report) or not args.report.parent.is_dir():
        print(f"run_id={cli.uuid4()} exit=22 report=unavailable", file=sys.stderr)
        return 22

    def session(report):
        return ForwardRun(report, args.approval_sha256, args.proof)

    result = local.run(args.permit, args.image, args.report.parent.resolve(), session)
    return cli.save(result, args.report)


if __name__ == "__main__":
    sys.exit(main())
