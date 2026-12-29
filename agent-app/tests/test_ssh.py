"""No OpenSSH, real configuration or live TCP table access."""
import base64
import hashlib
import os
from pathlib import Path, PureWindowsPath
import struct
import subprocess
from types import SimpleNamespace

import pytest

from lam import ssh
from lam.contract import Failure

BLOB = b"\0\0\0\x0bssh-ed25519\0\0\0\x20" + b"\0" * 32
PUBLIC = b"ssh-ed25519 " + base64.b64encode(BLOB) + b" fixture\n"
MATCH = b"256 SHA256:" + base64.b64encode(hashlib.sha256(BLOB).digest()).rstrip(b"=") + b" fake\n"
TRUST = b"synthetic trust fixture\n"
PORT, PID = 43123, 8765
OWN = [("127.0.0.1", PID)]
CFG = dict(host="192.168.60.10", user="dev_user", ssh_port=22, local_port=PORT,
           identity_file=r"C:\Synthetic Files\key.pub", public_file_sha256=hashlib.sha256(PUBLIC).hexdigest(),
           known_hosts=r"C:\Synthetic Files\hosts",
           known_hosts_sha256=hashlib.sha256(TRUST).hexdigest())


def fails(code, operation, *args):
    with pytest.raises(Failure) as exc:
        operation(*args)
    assert exc.value.code == code


class Child:
    pid = PID
    status = None
    stops = 0
    now = 0
    stamp = (1, 2, PUBLIC)

    def __init__(self):
        self.launches = []
        self.rows = []
        self.on_start = OWN

    def launch(self, args, **opts):
        self.launches.append((args, opts))
        self.rows = self.on_start
        return self

    def poll(self):
        return self.status

    def terminate(self):
        self.stops += 1
        self.status = 1
        self.rows = [row for row in self.rows if row[1] != self.pid]

    def wait(self, timeout):
        assert timeout == 2 and self.status is not None

    def sleep(self, seconds):
        self.now += seconds


@pytest.fixture(autouse=True)
def child(monkeypatch):
    fake = Child()
    monkeypatch.setattr(ssh, "_agent_listing", lambda: MATCH)
    monkeypatch.setattr(ssh, "subprocess", SimpleNamespace(
        CREATE_NO_WINDOW=0x08000000, DEVNULL=subprocess.DEVNULL,
        SubprocessError=subprocess.SubprocessError, Popen=fake.launch))
    monkeypatch.setattr(ssh, "listeners", lambda port: fake.rows)
    monkeypatch.setattr(ssh, "_system_directory", lambda: PureWindowsPath("C:/Windows/System32"))
    monkeypatch.setattr(ssh, "monotonic", lambda: fake.now)
    monkeypatch.setattr(ssh, "sleep", fake.sleep)
    return fake


@pytest.fixture
def tunnel(child, monkeypatch):
    monkeypatch.setattr(ssh, "os", SimpleNamespace(name="nt", environ={"ProgramData": "C:/ProgramData"}))
    monkeypatch.setattr(ssh, "_trust", lambda *a, **kw: child.stamp)
    return ssh.Tunnel(CFG)


def test_single_connection(tunnel, child):
    assert tunnel.port == PORT and not child.launches
    fails(14, tunnel.verify)
    tunnel.start()
    tunnel.verify()
    fails(12, tunnel.start)
    (args, opts), = child.launches
    assert args[0] == r"C:\Windows\System32\OpenSSH\ssh.exe"
    assert args[args.index("-F") + 1] == "none"
    assert args[-1] == CFG["host"]
    assert args[args.index("-l") + 1] == CFG["user"]
    assert args[args.index("-p") + 1] == "22"
    assert args.count("-L") == 1 and args[args.index("-L") + 1] == f"127.0.0.1:{PORT}:127.0.0.1:8000"
    assert {"-N", "-T", "-n", "-4", "-q"} <= set(args)
    assert not {"-J", "-R", "-D", "-w", "-f", "-g", "-A"} & set(args)
    options = [args[i+1] for i, item in enumerate(args) if item == "-o"]
    assert len(options) == len({item.split("=")[0] for item in options})
    assert {
        "BatchMode=yes", "PubkeyAcceptedAlgorithms=ssh-ed25519", "IdentitiesOnly=yes", "IdentityAgent=SSH_AUTH_SOCK", "CertificateFile=none",
        'IdentityFile="C:/Synthetic Files/key.pub"', 'UserKnownHostsFile="C:/Synthetic Files/hosts"',
        "StrictHostKeyChecking=yes", "UpdateHostKeys=no", "GlobalKnownHostsFile=none",
        "ProxyCommand=none", "ProxyJump=none", "PreferredAuthentications=publickey",
        "ControlMaster=no", "ControlPath=none", "ConnectionAttempts=1",
        "ForwardAgent=no", "ExitOnForwardFailure=yes", "GatewayPorts=no",
    } <= set(options)
    assert opts["shell"] is False and opts["close_fds"] is True
    assert opts["stdin"] == opts["stdout"] == opts["stderr"] == subprocess.DEVNULL
    assert set(opts["env"]) == {"SystemRoot", "WINDIR", "PATH", "SSH_ASKPASS_REQUIRE", "ProgramData", "SSH_AUTH_SOCK"}
    assert opts["env"]["SSH_AUTH_SOCK"] == ssh.AGENT_PIPE
    tunnel.close()
    tunnel.close()
    fails(14, tunnel.verify)
    assert child.stops == 1


@pytest.mark.parametrize("change", [
    {"host": h} for h in ("localhost", "127.0.0.1", "169.254.2.3", "172.32.0.1",
                          "192.0.2.1", "::1", "-F", "10.0.0.1\n", 123)
] + [{"user": s} for s in ("", "-oX", "user@host", "x\n", "a b", "a&b")] + [
    {"ssh_port": True}, {"local_port": 3}, {"ssh_port": 65536}, {"local_port": 3000.0},
    {"known_hosts_sha256": "A"*64}, {"proxy": "x"}, {"identity_file": CFG["known_hosts"]},
] + [{"known_hosts": path} for path in (
    r"relative", r"C:relative", r"\\server\share\file", r"\\?\C:\file", r"C:\file:stream",
    r"C:\a\..\b", r"C:\nul.txt", r"C:\a.", "C:/x%h", "C:/x$HOME", 'C:/x" -oBad',
    "C:/x\n", "C://extra", "C:/", None,
)])
def test_bad_input_cannot_spawn(change, child):
    fails(10, ssh.Tunnel, CFG | change)
    assert not child.launches


def test_missing_input_or_wrong_shape(child):
    for value in (None, {}, [], {k: v for k, v in CFG.items() if k != "ssh_port"}):
        fails(10, ssh.Tunnel, value)
    assert not child.launches


@pytest.mark.parametrize("rows", [OWN, [("0.0.0.0", 3)], [("::", 4)]])
def test_busy_before_start(tunnel, child, rows):
    child.rows = rows
    fails(12, tunnel.start)
    tunnel.close()
    assert not child.launches and not child.stops


def test_change_before_start_and_unknown_table(tunnel, child, monkeypatch):
    child.stamp = (2, 3, PUBLIC)
    fails(12, tunnel.start)

    def unknown(_):
        raise PermissionError("synthetic")

    monkeypatch.setattr(ssh, "listeners", unknown)
    fails(12, ssh.Tunnel(CFG).start)
    assert not child.launches


@pytest.mark.parametrize("rows,code", [
    ([], 14), ([("0.0.0.0", PID)], 12), ([("127.0.0.1", 1)], 12),
    (OWN + OWN, 12), (OWN + [("::", 3)], 12),
])
def test_changed_listener(tunnel, child, rows, code):
    tunnel.start()
    child.rows = rows
    fails(code, tunnel.verify)
    tunnel.close()
    assert child.rows == [row for row in rows if row[1] != PID]


def test_startup_race_never_kills_other_owner(tunnel, child):
    child.on_start = [("127.0.0.1", 6543)]
    fails(12, tunnel.start)
    assert child.stops == 1 and child.rows == child.on_start


def test_dead_child_not_terminated(tunnel, child):
    tunnel.start()
    child.status = 255
    child.rows = []
    fails(14, tunnel.verify)
    tunnel.close()
    assert child.stops == 0


def test_deadline_once(tunnel, child):
    child.on_start = []
    fails(15, tunnel.start)
    assert child.now == 10 and child.stops == 1 and len(child.launches) == 1


def test_wait_for_listener(tunnel, child, monkeypatch):
    child.on_start = []
    checks = iter([[], [], [], OWN])
    monkeypatch.setattr(ssh, "listeners", lambda _: next(checks, child.rows))
    tunnel.start()
    assert child.now == pytest.approx(0.1)
    tunnel.close()


def test_live_file_change(tunnel, child):
    tunnel.start()
    child.stamp = (1, 9, PUBLIC)
    fails(12, tunnel.verify)
    tunnel.close()


def test_close_requires_release_evidence(tunnel, child, monkeypatch):
    tunnel.start()
    monkeypatch.setattr(ssh, "listeners", lambda _: OWN)
    fails(22, tunnel.close)
    assert child.stops == 1


def test_startup_and_cleanup_faults_preserve_both_codes(tunnel, child, monkeypatch):
    child.on_start = [("0.0.0.0", PID)]

    def fail():
        raise PermissionError("synthetic")

    with monkeypatch.context() as patch:
        patch.setattr(child, "terminate", fail)
        with pytest.raises(Failure) as exc:
            tunnel.start()
        assert exc.value.code == 12 and exc.value.__cause__.code == 22
    fails(22, tunnel.close)
    assert child.stops == 1 and not child.rows


def test_pid_exits_while_reading_table(tunnel, child, monkeypatch):
    tunnel.start()

    def exited(_):
        child.status = 255
        return OWN

    with monkeypatch.context() as patch:
        patch.setattr(ssh, "listeners", exited)
        fails(14, tunnel.verify)
    child.rows = []
    tunnel.close()
    assert child.stops == 0


def test_spawn_error_is_single_attempt(tunnel, child, monkeypatch):
    def missing(_):
        raise FileNotFoundError("synthetic")

    monkeypatch.setattr(ssh, "_launch", missing)
    fails(10, tunnel.start)
    fails(12, tunnel.start)
    tunnel.close()
    assert not child.stops


def test_table_layout():
    v4 = struct.pack("<II4sH2x8xI", 1, 2, b"\x7f\0\0\1", ssh.socket.htons(PORT), PID)
    v6 = struct.pack("<I16s4xH26x4xI", 1, bytes(15) + b"\1", ssh.socket.htons(PORT), 3)
    assert ssh._decode_table(v4, False, PORT) == OWN
    assert ssh._decode_table(v6, True, PORT) == [("::1", 3)]
    assert ssh._decode_table(v4, False, PORT + 1) == []
    fails(12, ssh._decode_table, v6[:-1], True, PORT)


@pytest.mark.skipif(os.name != "nt", reason="Windows fixed drive and file identity")
def test_synthetic_files_only(tmp_path, child, monkeypatch):
    key, trust = tmp_path / "synthetic key.pub", tmp_path / "synthetic trust"
    key.write_bytes(PUBLIC)
    trust.write_bytes(TRUST)
    cfg = CFG | {"identity_file": str(key), "known_hosts": str(trust)}
    original = Path.open

    def guarded(path, *args, **kwargs):
        assert path in (key, trust)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", guarded)
    fails(12, ssh.Tunnel, cfg | {"known_hosts_sha256": "0"*64})
    fails(12, ssh.Tunnel, cfg | {"public_file_sha256": "0"*64})
    item = ssh.Tunnel(cfg)
    assert not child.launches
    item.start()
    trust.write_bytes(b"changed")
    fails(12, item.verify)
    item.close()
    trust.unlink()
    fails(10, ssh.Tunnel, cfg)


@pytest.mark.parametrize("value", [b"", b"not a key", PUBLIC + PUBLIC, PUBLIC + b"more", b"ssh-ed25519 $bad",
                                    b"ssh-rsa " + base64.b64encode(BLOB), b"-----BEGIN PRIVATE KEY-----"])
def test_not_a_single_plain_public_key(value):
    fails(12, ssh._agent_matches, value)


@pytest.mark.parametrize("listing", [b"", b"256 SHA256:other comment", MATCH + MATCH,
                                      b"256 SHA256:other " + MATCH])
def test_agent_requires_unique_match(tunnel, child, monkeypatch, listing):
    monkeypatch.setattr(ssh, "_agent_listing", lambda: listing)
    fails(12, tunnel.start)
    assert not child.launches


def test_agent_removed_during_run(tunnel, child, monkeypatch):
    monkeypatch.setattr(ssh, "_agent_listing", lambda: MATCH + b"256 SHA256:other unrelated")
    tunnel.start()
    monkeypatch.setattr(ssh, "_agent_listing", lambda: b"256 SHA256:other unrelated")
    fails(12, tunnel.verify)
    tunnel.close()
    assert len(child.launches) == child.stops == 1


@pytest.mark.parametrize("change", [
    {"identity_file": r"C:\\Synthetic Files\\key"}, {"public_file_sha256": "other"},
    {"agent": "custom"}, {"identity_file": "C:/Synthetic Files/id.pem"},
])
def test_no_private_identity_or_custom_agent(change, child):
    fails(10, ssh.Tunnel, CFG | change)
    assert not child.launches
