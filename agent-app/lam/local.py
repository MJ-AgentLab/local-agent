"""Windows Dev supervisor for one synthetic, local-only Docker Desktop run."""
import argparse
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import tempfile
from threading import Timer
from time import monotonic

from . import __main__ as cli
from .contract import CATEGORIES, Failure, load_object, require
from .loopback import Endpoint, HOST, STEPS
from .snapshot import source_id

DOCKER = ["docker", "--context", "desktop-linux"]
ENGINE = "npipe:////./pipe/dockerDesktopLinuxEngine"
TEMPLATE = {"version": "local/1", "host": HOST, "port": "auto"}


def docker(*args):
    return subprocess.check_output([*DOCKER, *args], stderr=subprocess.DEVNULL,
                                   text=True, timeout=8).strip()


def configure(config, image, report):
    require(os.name == "nt" and config is not None, 10)
    try:
        template = config.read_bytes()
    except OSError:
        raise Failure(10) from None
    require(len(template) <= 1024 and load_object(template, 10) == TEMPLATE, 10)
    require(template == (cli.ROOT / "dev.local.json").read_bytes(), 10)
    report.update(config_version=TEMPLATE["version"],
                  config_sha256=hashlib.sha256(template).hexdigest(), scs_ref="synthetic/C1")
    check_image(image, report)


def check_image(image, report):
    require(image and re.fullmatch("sha256:[0-9a-f]{64}", image), 10)
    require(report["lock_sha256"] == cli.LOCK and report["contract_u3_sha256"] == cli.U3, 21)
    require(docker("context", "inspect", "desktop-linux", "--format",
                   "{{.Endpoints.docker.Host}}") == ENGINE, 12)
    label = docker("image", "inspect", image, "--format",
                   '{{.Id}} {{.Os}}/{{.Architecture}} {{.Config.User}} {{index .Config.Labels "org.local-agent.source"}}')
    require(label == f"{image} linux/amd64 10001:10001 {report['source_sha']}", 21)
    report["image_id"] = image


def send(proc, **fields):
    proc.stdin.write(json.dumps(fields, separators=(",", ":")) + "\n")
    proc.stdin.flush()


class Run:
    transport = "--local"

    def configure(self, config, image):
        configure(config, image, self.report)

    def start_endpoint(self):
        self.server = Endpoint()
        self.server.worker.start()

    def verify_success(self, calls):
        require(self.server.received == list(STEPS) and self.server.accepted == 3, 22)

    def observation(self):
        return {"local_transport": dict(grants=self.server.granted,
                                        received=self.server.received,
                                        connections=self.server.accepted)}

    def __init__(self, report):
        self.report = report
        self.name = "lam-dev-" + secrets.token_hex(12)
        self.folder = self.server = self.proc = None
        self.timed_out = False
        self.container_absent = False
        self.last_step = None
        self.denied = 0
        self.completed = False

    def exchange(self):
        """Carry grants and the child verdict over private process pipes."""
        server, proc = self.server, self.proc
        send(proc, version=self.report["config_version"], host=HOST, port=server.port,
             token=server.token, source=self.report["source_sha"])
        for line in proc.stdout:
            require(not self.completed, 22)
            request = load_object(line.encode(), 22)
            if set(request) == {"result"}:
                self.accept(request["result"])
                continue
            require(not self.denied and set(request) == {"step"} and request["step"] in STEPS, 12)
            self.last_step = request["step"]
            self.denied = server.grant(self.last_step)
            send(proc, code=self.denied, token=server.token, port=server.port)
        return proc.wait(timeout=8)

    def accept(self, result):
        report = self.report
        require(result["schema"] == "lam-report/1" and result["mode"] == "dev", 22)
        for key in ("source_sha", "lock_sha256", "contract_u3_sha256", "config_version", "scs_ref"):
            require(result[key] == report[key], 21)
        case, = result["cases"]
        calls = {item["name"]: item["calls"] for item in case["steps"]}
        require(tuple(calls) == STEPS and len(case["steps"]) == 3, 22)
        for step, count in calls.items():
            require(type(count) is int and int(step in self.server.received)
                    <= count <= int(step in self.server.granted), 22)
        if self.denied:
            require(case["exit_code"] == self.denied, 22)
        if result["exit_code"] == 0:
            self.verify_success(calls)
            require(case["exit_code"] == 0 and result["cleanup"] == "ok", 22)
        result.update(image_id=report["image_id"], config_sha256=report["config_sha256"])
        self.report = result
        self.completed = True

    def record_failure(self, failure, elapsed):
        report = self.report
        if self.completed:
            # Preserve a valid case even if the Docker process later fails.
            report.update(exit_code=failure, supervisor_error=CATEGORIES[failure])
            return
        case = report["cases"][0]
        stage = "preflight"
        if self.proc is not None:
            # Never infer a clean preflight or a successful case from a lost pipe.
            report["evidence_status"] = "incomplete_client_report"
            received, granted = self.server.received, self.server.granted
            stage = self.last_step or (granted[-1] if granted else "preflight")
            for step in case["steps"]:
                if step["name"] in received:
                    step["calls"] = 1
                elif step["name"] in granted:
                    step["calls"] = None
        case_code = self.denied or failure
        case["assertions"][stage] = "fail"
        case.update(exit_code=case_code, failed_step=stage, category=CATEGORIES[case_code])
        report.update(exit_code=failure, elapsed_ms=elapsed)

    def expire(self):
        if self.proc.poll() is None:
            self.timed_out = True
            self.proc.kill()

    def execute(self, parent):
        report = self.report
        self.folder = Path(tempfile.mkdtemp(prefix="lam-", dir=parent))
        self.start_endpoint()
        command = [
            *DOCKER, "run", "--rm", "--pull=never", "-i", "--name", self.name,
            "--network=bridge", "--read-only", "--cap-drop=ALL",
            "--security-opt=no-new-privileges:true",
            "--cidfile", str(self.folder / "cid"),
            "--env", "LAM_SOURCE_SHA=" + report["source_sha"], report["image_id"],
            "--mode", "dev", self.transport, "--report", "-",
        ]
        self.proc = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL, text=True, encoding="utf-8")
        # Independent backstop for Docker startup / shutdown. U3 timers run inside the client.
        timer = Timer(90, self.expire)
        timer.start()
        try:
            code = self.exchange()
        finally:
            timer.cancel()
            timer.join()
        require(not self.timed_out, 15)
        require(self.completed and code == self.report["exit_code"], 22)

    def close_client(self):
        if self.proc is None:
            return
        # Pipe closure may flush to a dead peer. Always check the owned container.
        with ExitStack() as stack:
            stack.callback(self.close_container)
            stack.callback(self.proc.stdout.close)
            stack.callback(self.proc.stdin.close)
            self.expire()
            self.proc.wait(timeout=5)

    def close_container(self):
        match = f"name=^/{self.name}$"
        cid = docker("ps", "-a", "--no-trunc", "--filter", match, "--format", "{{.ID}}")
        if cid:
            require(re.fullmatch("[a-f0-9]{64}", cid), 22)
            require(cid == (self.folder / "cid").read_text(encoding="ascii").strip(), 22)
            docker("stop", "--time", "1", cid)
            require(not docker("ps", "-a", "--filter", match, "--format", "{{.ID}}"), 22)

        self.container_absent = True

    def releases(self):
        return self.close_client, self.server.release if self.server else None

    def close(self):
        ok = self.report["cleanup"] != "failed"
        for release in (*self.releases(), self.remove_output if self.folder else None):
            if release:
                try:
                    release()
                except Exception:
                    ok = False
        if self.server:
            self.report.update(self.observation())
        if not ok:
            self.report.update(exit_code=22, cleanup="failed")
        elif self.folder:
            self.report["cleanup"] = "ok"

    def remove_output(self):
        if self.proc is not None and not self.container_absent:
            # Keep only the local ownership evidence for a supervised recovery.
            self.report["cleanup_ref"] = self.folder.name
            raise RuntimeError("container release unconfirmed")
        (self.folder / "cid").unlink(missing_ok=True)
        self.folder.rmdir()


def run(config, image, parent, session_type=Run):
    started = monotonic()
    report = cli.new_report("dev")
    report["source_sha"] = None
    session = session_type(report)
    failure = 0
    try:
        report["source_sha"] = source_id()
        session.configure(config, image)
        session.execute(parent)
    except Failure as exc:
        failure = exc.code
    except Exception:
        failure = 15 if session.timed_out else 22
    finally:
        elapsed = int((monotonic() - started) * 1000)
        session.close()
        if failure:
            # The endpoint can confirm an in-flight request during shutdown.
            session.record_failure(failure, elapsed)
            if session.report["cleanup"] == "failed":
                session.report["exit_code"] = 22
    session.report["null_reasons"] = cli.null_reasons(session.report)
    return session.report


def main():
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--config", type=Path)
    parser.add_argument("--image")
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args()
    if os.path.lexists(args.report) or not args.report.parent.is_dir():
        print(f"run_id={cli.uuid4()} exit=22 report=unavailable", file=sys.stderr)
        return 22
    return cli.save(run(args.config, args.image, args.report.parent.resolve()), args.report)


if __name__ == "__main__":
    sys.exit(main())
