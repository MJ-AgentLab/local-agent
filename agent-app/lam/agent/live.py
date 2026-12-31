"""One direct HTTPS POST to the configured SAG gateway, with strict SSE completion."""

import hashlib
import json
import os
import re
import socket
import ssl
from contextlib import closing, suppress
from http.client import HTTPResponse, HTTPSConnection, IncompleteRead
from pathlib import Path
from threading import Event
from time import time_ns
from urllib.parse import urlsplit

from .context import MAX_BYTES
from .model import Disconnected, Frame, InvalidEvent, Truncated

PATH = "/v1/chat/completions"
MAX_FRAME_BYTES = 256 * 1024  # One pending SSE event, including line delimiters.
REQUEST_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
SSE = re.compile(r'text/event-stream(?:\s*;\s*charset\s*=\s*(?:utf-8|"utf-8"))?', re.I)


def _key():
    value = Path("/run/secrets/awi_api_key").read_text("ascii").rstrip("\r\n")
    if not re.fullmatch(r"[A-Za-z0-9_-]{43}", value):
        raise ValueError
    return value


def configured_gateway():
    mode = os.environ.get("AWI_MODE", "mock")
    if mode == "mock":
        return None
    try:
        url = os.environ["AWI_API_URL"]
        model = os.environ["AWI_MODEL"]
        if (mode != "live" or not model.strip() or model != model.strip()
                or not re.fullmatch(r"https://[A-Za-z0-9.-]+(?::[0-9]+)?" + PATH, url)):
            raise ValueError
        target = urlsplit(url)
        if not target.hostname or target.port in (0, 8000):
            raise ValueError
        _key()  # Fail at startup. Never carry credentials into the LangChain graph.
        pem = Path("/run/awi/ca.pem").read_text("ascii").strip()
        if pem.count("-----BEGIN CERTIFICATE-----") != 1:
            raise ValueError
        der = ssl.PEM_cert_to_DER_cert(pem)
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        tls.hostname_checks_common_name = False
        tls.minimum_version = ssl.TLSVersion.TLSv1_2
        tls.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
        tls.load_verify_locations(cadata=der)
        return Gateway(target.hostname, target.port or 443, model, tls)
    except Exception:
        raise RuntimeError("Invalid AWI live configuration") from None


class Cancellation(Event):
    """Interrupt upstream reads and any pending downstream delivery."""

    def __init__(self):
        super().__init__()
        self.active_socket = None
        self.delivered = Event()

    def set(self):
        super().set()
        sock = self.active_socket
        self.delivered.set()
        if sock is not None:
            with suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)

    def check(self):
        if self.is_set():
            raise Disconnected


class GatewayResponse(HTTPResponse):
    def _read_and_discard_trailer(self):
        # http.client normally accepts a socket EOF inside the zero-chunk trailer.
        # SAG sends no trailers. Require complete HTTP framing before committing.
        if self.fp.readline(3) != b"\r\n":
            raise IncompleteRead(b"")


def _require(condition):
    if not condition:
        raise InvalidEvent


def _unique(pairs):
    value = dict(pairs)
    _require(len(value) == len(pairs))
    return value


def _chunk(data, request_id, model, created):
    try:
        frame = json.loads(data, object_pairs_hook=_unique)
        _require(frame.keys() == {"id", "object", "model", "created", "choices"}
                 and frame["id"] == "chatcmpl-" + request_id
                 and frame["object"] == "chat.completion.chunk"
                 and frame["model"] == model
                 and type(frame["created"]) is int and 0 <= frame["created"] < 2**53
                 and (created is None or created == frame["created"])
                 and isinstance(frame["choices"], list) and len(frame["choices"]) == 1)
        choice = frame["choices"][0]
        _require(choice.keys() == {"index", "delta", "finish_reason"}
                 and type(choice["index"]) is int and choice["index"] == 0)
        delta = choice["delta"]
        if choice["finish_reason"] in ("stop", "length"):
            _require(delta == {})
            return frame["created"], None, choice["finish_reason"]
        _require(choice["finish_reason"] is None and delta.keys() == {"content"}
                 and isinstance(delta["content"], str) and delta["content"])
        delta["content"].encode("utf-8", errors="strict")
        return frame["created"], delta["content"], None
    except (AttributeError, TypeError, ValueError, RecursionError):
        raise InvalidEvent from None


def _events(response, stop):
    size = 0
    partial = bytearray()
    lines = []
    while True:
        stop.check()
        block = response.read1(8192)
        received = time_ns() // 1_000_000
        stop.check()
        if not block:
            if response.length or partial or lines:
                raise Disconnected
            yield None, received
            return
        parts = block.split(b"\n")
        for part in parts[:-1]:
            size += len(partial) + len(part) + 1
            _require(size <= MAX_FRAME_BYTES)
            partial.extend(part)
            raw = bytes(partial).removesuffix(b"\r")
            partial.clear()
            _require(b"\r" not in raw)
            if not raw:
                _require(lines)
                try:
                    data = b"\n".join(lines).decode("utf-8", errors="strict")
                except UnicodeError:
                    raise InvalidEvent from None
                lines.clear()
                size = 0
                yield data, received
            else:
                _require(raw.startswith(b"data:"))
                lines.append(raw[5:].removeprefix(b" "))
        partial.extend(parts[-1])
        _require(size + len(partial) <= MAX_FRAME_BYTES)


def _content(response, model, stop, audit, digest):
    headers = response.headers
    types = headers.get_all("Content-Type", [])
    _require(len(types) == 1 and SSE.fullmatch(types[0]) and not headers.get_all("Content-Encoding"))
    _require(headers.get_all("Cache-Control") == ["no-store"] and audit["request_id"])
    lengths = headers.get_all("Content-Length", [])
    encodings = headers.get_all("Transfer-Encoding", [])
    _require((response.chunked and len(encodings) == 1 and not lengths)
             or (not encodings and len(lengths) == 1 and response.length is not None
                 and response.length > 0))

    created = None
    finish = None
    visible = False
    for seq, (data, received) in enumerate(_events(response, stop), 1):
        if data is None:
            audit.update(eof_ms=received, eof_seq=seq)
            if audit["done_seq"] is None:
                raise Disconnected
            return
        _require(audit["done_seq"] is None)
        if data == "[DONE]":
            _require(finish is not None)
            audit.update(done_ms=received, done_seq=seq)
            continue
        _require(finish is None)
        created, delta, finish = _chunk(data, audit["request_id"], model, created)
        if finish is not None:
            _require(visible)
            audit[finish + "_ms"] = received
            audit[finish + "_seq"] = seq
        else:
            if audit["first_seq"] is None:
                audit.update(first_ms=received, first_seq=seq)
            visible |= bool(delta.strip())
            digest.update(delta.encode("utf-8"))
            yield delta


class Gateway:
    def __init__(self, host, port, model, tls):
        self.host = host
        self.port = port
        self.model = model
        self.tls = tls

    def stream(self, wire, message_id, stop):
        # One bounded record per exchange. No request/response text, URL, headers,
        # caller key or raw exception can reach this record or a graph write.
        audit = dict(event="awi_live", message_id=message_id, request_id=None,
                     posts=0, http_status=None, tls_verified=False, model_verified=False,
                     first_ms=None, first_seq=None, stop_ms=None, stop_seq=None,
                     length_ms=None, length_seq=None,
                     done_ms=None, done_seq=None, eof_ms=None, eof_seq=None)
        digest = hashlib.sha256()
        outcome = "DISCONNECTED"
        try:
            _require(0 < len(wire) <= MAX_BYTES)
            outcome = "CONFIG_ERROR"
            key = _key()
            outcome = "DISCONNECTED"
            stop.check()
            with closing(HTTPSConnection(self.host, self.port, context=self.tls,
                                         timeout=5)) as conn:
                conn.response_class = GatewayResponse
                conn.connect()
                audit["tls_verified"] = True
                stop.active_socket = conn.sock
                conn.sock.settimeout(10)  # Bound only the upload, as on the gateway.
                headers = {"Content-Type": "application/json", "Accept": "text/event-stream",
                           "Authorization": "Bearer " + key, "Connection": "close"}
                stop.check()
                audit["posts"] = 1
                conn.request("POST", PATH, body=wire, headers=headers)
                # The gateway waits for visible content before sending headers.
                # Keep the socket interruptible even when HTTPConnection detaches it.
                conn.sock.settimeout(None)
                stop.check()
                with conn.getresponse() as response:
                    stop.check()
                    audit["http_status"] = response.status
                    ids = response.headers.get_all("X-Request-Id", [])
                    if len(ids) == 1 and REQUEST_ID.fullmatch(ids[0]):
                        audit["request_id"] = ids[0]
                    if response.status == 504:
                        raise TimeoutError
                    if response.status != 200:
                        outcome = "HTTP_ERROR"
                        raise Disconnected
                    for delta in _content(response, self.model, stop, audit, digest):
                        yield Frame(message_id, delta, self.model)
            stop.check()
            audit["model_verified"] = True
            if audit["length_seq"] is not None:
                raise Truncated
            outcome = "OK"
            yield Frame(message_id, None, self.model)
        except Truncated:
            outcome = "TRUNCATED"
            raise
        except InvalidEvent:
            outcome = "INVALID_EVENT"
            raise InvalidEvent from None
        except TimeoutError:
            outcome = "TIMEOUT"
            raise TimeoutError from None
        except ssl.SSLError:
            outcome = "TLS_ERROR"
            raise Disconnected from None
        except Exception:
            raise Disconnected from None
        finally:
            stop.active_socket = None
            audit.update(content_sha256=digest.hexdigest(), result=outcome)
            print(json.dumps(audit, separators=(",", ":")), flush=True)
