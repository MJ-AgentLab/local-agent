"""A single Windows-owned, synthetic C1 endpoint. No forwarding or relay."""
from http.server import BaseHTTPRequestHandler
import os
from pathlib import Path
import secrets
import socket
import socketserver
import subprocess
from threading import Thread

from . import fixtures
from .contract import Failure, check_request, load_object, require

HOST = "host.docker.internal"
LOOPBACK = "127.0.0.1"
STEPS = tuple(fixtures.PATHS)


def listeners(port):
    """Query the local IPv4 TCP table numerically, independent of UI language."""
    tool = Path(os.environ["SystemRoot"]) / "System32" / "netstat.exe"
    data = subprocess.check_output([tool, "-ano", "-p", "tcp"], timeout=2,
                                   stderr=subprocess.DEVNULL)
    rows = (line.split() for line in data.decode("ascii", "ignore").splitlines())
    return [(row[1].rsplit(":", 1)[0], int(row[-1])) for row in rows
            if len(row) >= 5 and row[0] == "TCP" and row[1].endswith(f":{port}")
            and row[2] == "0.0.0.0:0"]


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        try:
            step = self.server.consume(self)
            self.reply(step)
        except (Failure, ValueError, OSError):
            self.close_connection = True

    do_POST = do_GET

    def reply(self, step):
        payload = b"{}" if step == "health" else fixtures.response(step, "success").content
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("X-LAM-Local", self.server.token)
        self.end_headers()
        self.wfile.write(payload)


class Endpoint(socketserver.TCPServer):
    allow_reuse_address = False

    def __init__(self):
        self.token = secrets.token_hex(16)
        self.granted = []
        self.received = []
        self.accepted = 0
        super().__init__((LOOPBACK, 0), Handler)
        self.port = self.server_address[1]
        self.worker = Thread(target=self.serve_forever, args=(0.05,), daemon=True)

    def server_bind(self):
        self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def get_request(self):
        conn, peer = super().get_request()
        conn.settimeout(2)
        self.accepted += 1
        return conn, peer

    def handle_error(self, request, client_address):
        # Never expose request bytes or a transport traceback.
        self.shutdown_request(request)

    def ownership(self):
        rows = listeners(self.port)
        if not rows:
            return 14
        return 0 if rows == [(LOOPBACK, os.getpid())] else 12

    def grant(self, step):
        index = len(self.granted)
        if (index >= len(STEPS) or step != STEPS[index] or self.received != self.granted
                or self.accepted != index):
            return 12
        try:
            code = self.ownership()
        except (OSError, ValueError, subprocess.SubprocessError):
            return 12
        if not code:
            self.granted.append(step)
        return code

    def consume(self, req):
        require(req.client_address[0] == LOOPBACK and len(self.granted) == len(self.received) + 1)
        step = self.granted[-1]
        require(req.headers.get_all("X-LAM-Local") == [self.token])
        require(req.headers.get_all("Host") == [f"{HOST}:{self.port}"])
        require("Authorization" not in req.headers and "Transfer-Encoding" not in req.headers)
        require(req.path == fixtures.PATHS[step])
        length = int(req.headers.get("Content-Length", "0"))
        if step == "inference":
            require(req.command == "POST" and 0 < length <= 4096)
            check_request(load_object(req.rfile.read(length)))
        else:
            require(req.command == "GET" and length == 0)
        self.received.append(step)
        return step

    def release(self):
        try:
            if self.worker.is_alive():
                self.shutdown()
                self.worker.join(timeout=2)
        finally:
            self.server_close()
        if self.worker.is_alive() or (LOOPBACK, os.getpid()) in listeners(self.port):
            raise RuntimeError("listener cleanup")
