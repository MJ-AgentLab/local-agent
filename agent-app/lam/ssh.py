"""Single-use Windows OpenSSH forward. The caller owns authorization and lifetime."""
import base64
import ctypes
import hashlib
import ipaddress
import os
from pathlib import Path, PureWindowsPath
import re
import socket
import stat
import struct
import subprocess
from time import monotonic, sleep

from .contract import Failure, require

LOOPBACK = "127.0.0.1"
FIELDS = {"host", "user", "ssh_port", "local_port", "identity_file", "public_file_sha256",
          "known_hosts", "known_hosts_sha256"}
NETWORKS = tuple(map(ipaddress.ip_network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")))
AGENT_PIPE = r"\\.\pipe\openssh-ssh-agent"
OPTIONS = (
    "BatchMode=yes", "NumberOfPasswordPrompts=0", "PreferredAuthentications=publickey",
    "PubkeyAuthentication=yes", "PubkeyAcceptedAlgorithms=ssh-ed25519",
    "IdentitiesOnly=yes", "IdentityAgent=SSH_AUTH_SOCK",
    "CertificateFile=none", "PasswordAuthentication=no", "KbdInteractiveAuthentication=no",
    "StrictHostKeyChecking=yes", "GlobalKnownHostsFile=none", "UpdateHostKeys=no",
    "VerifyHostKeyDNS=no", "CheckHostIP=no", "ProxyCommand=none", "ProxyJump=none",
    "ForwardAgent=no", "ForwardX11=no", "ControlMaster=no", "ControlPath=none",
    "ControlPersist=no", "PermitLocalCommand=no", "EscapeChar=none", "GatewayPorts=no",
    "ConnectionAttempts=1", "ConnectTimeout=10", "ExitOnForwardFailure=yes",
)


def _path(value):
    # No UNC/device paths, streams, config tokens, quoting or environment expansion.
    require(isinstance(value, str) and re.fullmatch(r"[A-Za-z]:[\\/][A-Za-z0-9._ /\\-]+", value), 10)
    for part in re.split(r"[\\/]", value[3:]):
        require(part and part == part.strip() and not part.endswith(".")
                and not PureWindowsPath(part).is_reserved(), 10)
    return PureWindowsPath(value)


def _validate(settings):
    require(type(settings) is dict and settings.keys() == FIELDS, 10)
    for name in ("host", "user", "known_hosts_sha256", "public_file_sha256"):
        require(type(settings[name]) is str, 10)
    try:
        address = ipaddress.IPv4Address(settings["host"])
    except ValueError:
        raise Failure(10) from None
    require(str(address) == settings["host"] and any(address in n for n in NETWORKS), 10)
    require(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]{0,63}", settings["user"]), 10)
    for key, minimum in (("ssh_port", 1), ("local_port", 1024)):
        require(type(settings[key]) is int and minimum <= settings[key] <= 65535, 10)
    require(re.fullmatch("[0-9a-f]{64}", settings["known_hosts_sha256"]), 10)
    require(re.fullmatch("[0-9a-f]{64}", settings["public_file_sha256"]), 10)
    require(_path(settings["identity_file"]).suffix.lower() == ".pub", 10)
    require(_path(settings["identity_file"]) != _path(settings["known_hosts"]), 10)


def _file(value):
    path = Path(value)
    require(ctypes.windll.kernel32.GetDriveTypeW(path.anchor) == 3, 12)  # DRIVE_FIXED
    for item in (*reversed(path.parents), path):
        info = item.lstat()
        require(not info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT, 12)
    require(stat.S_ISREG(info.st_mode) and info.st_size > 0 and info.st_nlink == 1, 12)
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _trust(settings, *, initial=False):
    try:
        identity = _file(settings["identity_file"])
        hosts = _file(settings["known_hosts"])
        require(identity[:2] != hosts[:2] and hosts[2] <= 1024 * 1024, 12)
        require(identity[2] <= 16384 and _path(settings["identity_file"]).suffix.lower() == ".pub", 12)
        with Path(settings["identity_file"]).open("rb") as stream:
            info = os.fstat(stream.fileno())
            require((info.st_dev, info.st_ino) == identity[:2], 12)
            public = stream.read(identity[2] + 1)
        require(hashlib.sha256(public).hexdigest() == settings["public_file_sha256"], 12)
        with Path(settings["known_hosts"]).open("rb") as stream:
            info = os.fstat(stream.fileno())
            require((info.st_dev, info.st_ino) == hosts[:2], 12)
            digest = hashlib.sha256(stream.read(hosts[2] + 1)).hexdigest()
        require(digest == settings["known_hosts_sha256"], 12)
        return identity, hosts, public
    except FileNotFoundError:
        raise Failure(10 if initial else 12) from None
    except OSError:
        raise Failure(12) from None


def _system_directory():
    buffer = ctypes.create_unicode_buffer(32768)
    length = ctypes.windll.kernel32.GetSystemDirectoryW(buffer, len(buffer))
    require(0 < length < len(buffer) and Path(buffer.value).is_absolute(), 12)
    return Path(buffer.value)


def _decode_table(raw, ipv6, port):
    # MIB_TCP[6]ROW_OWNER_PID fields. Ports are network order, PIDs are native DWORDs.
    stride, port_offset, pid_offset = (56, 20, 52) if ipv6 else (24, 8, 20)
    count, = struct.unpack_from("<I", raw)
    require(4 + stride * count <= len(raw), 12)
    rows = []
    for start in range(4, 4 + stride * count, stride):
        if struct.unpack_from("!H", raw, start + port_offset)[0] != port:
            continue
        ip = (ipaddress.IPv6Address(raw[start:start + 16]) if ipv6 else
              ipaddress.IPv4Address(raw[start + 4:start + 8]))
        pid, = struct.unpack_from("<I", raw, start + pid_offset)
        rows.append((str(ip), pid))
    return rows


def listeners(port):
    """Both IP families, TCP_TABLE_OWNER_PID_LISTENER. Fail closed on table changes."""
    query = ctypes.WinDLL("iphlpapi.dll", winmode=0x800).GetExtendedTcpTable
    rows = []
    for family in (socket.AF_INET, socket.AF_INET6):
        size = ctypes.c_uint32()
        require(query(None, ctypes.byref(size), False, family, 3, 0) == 122, 12)
        require(4 <= size.value <= 16 * 1024 * 1024, 12)
        buf = ctypes.create_string_buffer(size.value)
        require(query(buf, ctypes.byref(size), False, family, 3, 0) == 0, 12)
        rows.extend(_decode_table(buf.raw, family == socket.AF_INET6, port))
    return rows


def _environment(system):
    # Win32 OpenSSH requires ProgramData even when -F none suppresses config files.
    program_data = os.environ.get("ProgramData", "")
    require(re.match(r"^[A-Za-z]:[\\/]", program_data), 10)
    return {"SystemRoot": str(system.parent), "WINDIR": str(system.parent),
            "ProgramData": program_data, "PATH": str(system),
            "SSH_ASKPASS_REQUIRE": "never", "SSH_AUTH_SOCK": AGENT_PIPE}


def _agent_listing():
    """Request local fingerprints only. Never enumerate or export key material."""
    system = _system_directory()
    try:
        result = subprocess.run(
            [str(system / "OpenSSH" / "ssh-add.exe"), "-l", "-E", "sha256"],
            cwd=system, env=_environment(system), shell=False, close_fds=True,
            creationflags=subprocess.CREATE_NO_WINDOW, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=2)
    except (OSError, subprocess.SubprocessError):
        raise Failure(12) from None
    require(result.returncode == 0, 12)
    return result.stdout


def _agent_matches(public):
    # A single plain public key. No certificate, private key, options or second line.
    lines = public.splitlines()
    require(len(lines) == 1 and b"\0" not in public, 12)
    fields = lines[0].split()
    require(len(fields) >= 2 and fields[0] == b"ssh-ed25519", 12)
    try:
        blob = base64.b64decode(fields[1], validate=True)
    except ValueError:
        raise Failure(12) from None
    prefix = b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20"
    require(blob.startswith(prefix) and len(blob) == len(prefix) + 32, 12)
    fingerprint = b"SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).rstrip(b"=")
    rows = (line.split() for line in _agent_listing().splitlines())
    require(sum(len(row) > 1 and row[1] == fingerprint for row in rows) == 1, 12)


def _launch(settings):
    system = _system_directory()
    exe = system / "OpenSSH" / "ssh.exe"
    args = [str(exe), "-F", "none", "-4", "-N", "-T", "-n", "-q"]
    for option in OPTIONS:
        args.extend(("-o", option))
    # An explicit IdentityFile option prevents discovery of default identities.
    for option, field in (("IdentityFile", "identity_file"), ("UserKnownHostsFile", "known_hosts")):
        args.extend(("-o", f'{option}="{PureWindowsPath(settings[field]).as_posix()}"'))
    args.extend(("-p", str(settings["ssh_port"]), "-l", settings["user"],
                 "-L", f'{LOOPBACK}:{settings["local_port"]}:{LOOPBACK}:8000', settings["host"]))
    env = _environment(system)
    return subprocess.Popen(args, shell=False, cwd=system, env=env, close_fds=True,
                            creationflags=subprocess.CREATE_NO_WINDOW, stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


class Tunnel:
    def __init__(self, settings):
        _validate(settings)
        require(os.name == "nt" and ctypes.sizeof(ctypes.c_void_p) == 8, 10)
        self._settings = settings.copy()
        self._stamp = _trust(self._settings, initial=True)
        self._process = None
        self._used = False
        self._ready = False
        self._cleanup_failed = False

    @property
    def port(self):
        return self._settings["local_port"]

    def _rows(self):
        try:
            return listeners(self.port)
        except (OSError, ValueError, struct.error, ctypes.ArgumentError):
            raise Failure(12) from None

    def _check(self):
        process = self._process
        require(process is not None, 14)
        try:
            require(process.poll() is None, 14)
            require(_trust(self._settings) == self._stamp, 12)
            rows = self._rows()
            require(process.poll() is None, 14)
        except OSError:
            raise Failure(12) from None
        if not rows:
            return False
        require(rows == [(LOOPBACK, process.pid)], 12)
        return True

    def start(self):
        require(not self._used, 12)
        self._used = True
        deadline = monotonic() + 10
        _agent_matches(self._stamp[2])
        require(_trust(self._settings) == self._stamp and not self._rows(), 12)
        require(monotonic() < deadline, 15)
        try:
            self._process = _launch(self._settings)
        except FileNotFoundError:
            raise Failure(10) from None
        except (OSError, subprocess.SubprocessError):
            raise Failure(14) from None
        try:
            while monotonic() < deadline:
                ready = self._check()
                remaining = deadline - monotonic()
                require(remaining > 0, 15)
                if ready:
                    self._ready = True
                    return
                sleep(min(0.05, remaining))
            raise Failure(15)
        except BaseException as first:
            # Release immediately and preserve the first verdict for the supervisor.
            try:
                self.close()
            except Failure as cleanup:
                raise first from cleanup
            raise

    def verify(self):
        require(self._ready, 14)
        _agent_matches(self._stamp[2])
        require(self._check(), 14)

    def recovery(self):
        """Diagnostics only. Never reacquire or signal a process by numeric PID."""
        child = self._process
        if child is None:
            return {"status": "release_error"}
        evidence = {"status": "release_unconfirmed", "pid": child.pid}
        try:
            times = (ctypes.c_uint64 * 4)()
            ok = ctypes.windll.kernel32.GetProcessTimes(
                ctypes.c_void_p(int(child._handle)),
                *(ctypes.byref(times, i * 8) for i in range(4)))
            if ok:
                evidence["creation_filetime"] = str(times[0])
        except (AttributeError, OSError, TypeError, ValueError):
            pass
        try:
            rows = self._rows()
            evidence["listener"] = ("owned" if any(pid == child.pid for _, pid in rows)
                                    else "other" if rows else "absent")
        except Exception:
            evidence["listener"] = "unknown"
        return evidence

    def close(self):
        self._ready = False
        process = self._process
        if process is None:
            require(not self._cleanup_failed, 22)
            return
        try:
            if process.poll() is None:
                process.terminate()  # Popen's original Windows handle, never a PID lookup.
            process.wait(timeout=2)
            require(process.poll() is not None, 22)
            require(all(pid != process.pid for _, pid in self._rows()), 22)
        except (Failure, OSError, subprocess.SubprocessError):
            self._cleanup_failed = True
            raise Failure(22) from None
        self._process = None
        # A later successful release must not erase an earlier cleanup failure.
        require(not self._cleanup_failed, 22)
