"""SAG adapter tests. In-memory HTTP/1.1 octets only, no TLS or network I/O."""

import asyncio
import hashlib
import io
import json
import socket
import ssl
from contextlib import nullcontext
from itertools import count
from pathlib import Path
from threading import Event
from time import monotonic
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from awi_api import Backend, SUCCESS_EVENTS, SUCCESS_REQUEST, chat, events, history, request_asgi, send
from lam.agent import live
from lam.agent.context import MAX_BYTES, project, serialize
from lam.api.app import create_app
from lam.api.chat import prepare

RID = "10000000-0000-4000-8000-000000000001"
MODEL = "different-configured-model"
URL = "https://gateway.invalid:8443" + live.PATH
LIVE = {"X-AWI-Mode": "live"}
PEM = "-----BEGIN CERTIFICATE-----\nAQID\n-----END CERTIFICATE-----"
DONE = b"data: [DONE]\n\n"


def frame(content=None, *, finish="stop", **changes):
    choice = {"index": 0, "delta": {} if content is None else {"content": content},
              "finish_reason": finish if content is None else None}
    data = {"id": "chatcmpl-" + RID, "object": "chat.completion.chunk",
            "model": MODEL, "created": 1800000000, "choices": [choice]}
    return b"data: " + serialize({**data, **changes}) + b"\n\n"


def response(*blocks, status=200, request_id=RID, end=b"0\r\n\r\n", extra=b""):
    headers = (f"HTTP/1.1 {status} Test\r\nX-Request-Id: {request_id}\r\n"
               "Content-Type: text/event-stream; charset=utf-8\r\nCache-Control: no-store\r\n"
               "Transfer-Encoding: chunked\r\nConnection: close\r\n").encode()
    return headers + extra + b"\r\n" + b"".join(
        f"{len(b):x}\r\n".encode() + b + b"\r\n" for b in blocks) + end


class Transport:
    """Supply the standard library response parser with a synthetic socket."""

    def __init__(self):
        self.posts = []
        self.timeouts = []
        self.reply = response(frame("你"), frame("好"), frame() + DONE)
        self.closed = Event()
        self.shutdown_seen = Event()
        self.connect_error = None
        self.sock = self

    def __call__(self, host, port, *, context, timeout):
        assert host == "gateway.invalid" and port == 8443 and 0 < timeout <= 5
        assert context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED
        assert not context.hostname_checks_common_name
        assert context.verify_flags & ssl.VERIFY_X509_PARTIAL_CHAIN
        return self

    def connect(self):
        if self.connect_error:
            raise self.connect_error

    def settimeout(self, seconds):
        self.timeouts.append(seconds)

    def request(self, method, path, *, body, headers):
        assert (method, path) == ("POST", live.PATH)
        assert json.loads(body).keys() == {"model", "messages", "stream"}
        assert json.loads(body)["stream"] is True
        assert "x-awi-mode" not in {name.lower() for name in headers}
        assert headers.get("Authorization", "").startswith("Bearer ")
        assert headers["Accept"] == "text/event-stream"
        self.posts.append(body)

    def makefile(self, mode):
        return io.BytesIO(self.reply)

    def getresponse(self):
        assert self.timeouts[-1] is None
        result = self.response_class(self, method="POST")
        result.begin()
        return result

    def shutdown(self, how):
        assert how == socket.SHUT_RDWR
        self.shutdown_seen.set()

    def close(self):
        self.closed.set()


@pytest.fixture
def transport(monkeypatch):
    def no_network(*args, **kwargs):
        pytest.fail("Unexpected network access")

    def mock_config(path, *args, **kwargs):
        if path.as_posix() == "/run/awi/ca.pem":
            return PEM
        if path.as_posix() == "/run/secrets/awi_api_key":
            return "Z" * 43 + "\n"
        raise AssertionError("Unexpected configuration read")

    monkeypatch.setattr(socket, "getaddrinfo", no_network)
    monkeypatch.setenv("AWI_MODE", "live")
    monkeypatch.setenv("AWI_API_URL", URL)
    monkeypatch.setenv("AWI_MODEL", MODEL)
    def load_leaf(context, *, cadata):
        assert context.cert_store_stats()["x509"] == 0
        assert cadata == bytes([1, 2, 3])

    monkeypatch.setattr(live, "Path", lambda name: SimpleNamespace(
        read_text=lambda *_: mock_config(Path(name))))
    monkeypatch.setattr(ssl.SSLContext, "load_verify_locations", load_leaf)
    instance = Transport()
    monkeypatch.setattr(live, "HTTPSConnection", instance)
    return instance


def application(backend):
    ids = count(1)
    return create_app(resources=lambda: nullcontext((backend.threads, backend.facts)),
                      new_id=lambda: f"a{next(ids)}")


@pytest.fixture
def client(transport):
    with TestClient(application(Backend())) as c:
        yield c


def send_live(client, body):
    return events(client.post("/v1/chat", json=body, headers=LIVE))


@pytest.mark.parametrize("mode", ["live", "mock"])
def test_mode_precondition_before_reservation(transport, mode):
    backend = Backend()
    # The injected mock stays mock even though the fixture sets AWI_MODE=live.
    app = application(backend) if mode == "live" else backend.app()
    other = "mock" if mode == "live" else "live"
    cases = [(other,), ("",), ("invalid",), (mode.upper(),), (mode, mode),
             (mode, other), (mode + "," + other,)]
    if mode == "live":
        cases.append(())
    with TestClient(app) as c:
        with patch.object(backend.threads, "reserve", wraps=backend.threads.reserve) as reserve:
            for values in cases:
                headers = [("X-AWI-Mode", value) for value in values]
                rejected = c.post("/v1/chat", json=SUCCESS_REQUEST, headers=headers)
                assert rejected.status_code == 412
                assert rejected.json() == {"code": "MODE_CHANGED",
                                           "message": "对话模式已变更，请刷新页面后再发送"}
            reserve.assert_not_called()
        assert not transport.posts and not backend.calls and history(c) == []
        assert c.get("/v1/threads", headers={"X-AWI-Mode": other}).status_code == 200
        accepted = c.post("/v1/chat", json=SUCCESS_REQUEST, headers={"X-AWI-Mode": mode})
        assert events(accepted) == SUCCESS_EVENTS
        assert len(transport.posts) == int(mode == "live")
        assert len(backend.calls) == int(mode == "mock")


def record(capsys):
    output = capsys.readouterr()
    assert not output.err
    assert "Z" * 43 not in output.out and "internal" not in output.out
    assert MODEL not in output.out and "gateway.invalid" not in output.out
    row = json.loads(output.out)
    assert row["event"] == "awi_live" and row["message_id"] == "a1"
    return row


def test_configured_stream(client, transport, capsys):
    first = frame("你").replace(b',"model"', b',\ndata: "model"').replace(b"\n", b"\r\n")
    i = first.index("你".encode()) + 1
    transport.reply = response(first[:i], first[i:-1], first[-1:] + frame("好"), frame() + DONE)
    assert send_live(client, SUCCESS_REQUEST) == SUCCESS_EVENTS
    assert history(client)[1]["content"] == "你好"
    wire, = transport.posts
    assert json.loads(wire) == {"model": MODEL, "stream": True,
                               "messages": [{"role": "user", "content": "问好"}]}
    assert transport.timeouts == [10, None]
    row = record(capsys)
    assert row["result"] == "OK" and row["request_id"] == RID
    assert row["tls_verified"] and row["model_verified"]
    assert row["posts"] == 1 and row["http_status"] == 200
    assert row["content_sha256"] == hashlib.sha256("你好".encode()).hexdigest()
    assert 0 < row["first_ms"] <= row["stop_ms"] <= row["done_ms"] <= row["eof_ms"]
    assert [row[k + "_seq"] for k in ("first", "stop", "done", "eof")] == [1, 3, 4, 5]
    assert transport.closed.is_set()


def test_projection_and_no_secret_in_graph(transport, capsys):
    backend = Backend()
    request = chat(1, '引号"和换行\n', key="language")
    transport.reply = response(frame(" 中" * 50 + " "), frame() + DONE)
    with TestClient(application(backend)) as c:
        c.put("/v1/memories/language", json={"value": "私有事实"})
        assert send_live(c, request)[-1]["type"] == "RUN_FINISHED"
        assert history(c)[1]["content"] == " 中" * 50 + " "
        assert history(c)[0] == request["messages"][0]
    payload = json.loads(transport.posts[0])
    assert payload.keys() == {"model", "messages", "stream"}
    user, = payload["messages"]
    assert user["role"] == "user"
    assert json.loads(user["content"]) == {
        "memory": {"key": "language", "value": "私有事实"}, "text": '引号"和换行\n'}
    snapshots = list(backend.saver.list({"configurable": {"thread_id": "t1"}}))
    assert snapshots
    assert all(s not in str(snapshots) for s in ("Z" * 43, "私有事实", "Authorization"))
    assert record(capsys)["result"] == "OK"


@pytest.mark.parametrize("size", [16_383, 16_384, 16_385])
def test_actual_gateway_budget(client, transport, size):
    prefix = '中"\n'
    base = len(project(chat(1, prefix)["messages"], None, MODEL))
    n, suffix = divmod(size - base, 3)
    body = chat(1, prefix + "字" * n + "a" * suffix)
    if size > MAX_BYTES:
        assert client.post("/v1/chat", json=body, headers=LIVE).status_code == 413
        assert not transport.posts
        assert history(client) == []
    else:
        assert send_live(client, body)[-1]["type"] == "RUN_FINISHED"
        assert len(transport.posts) == 1 and len(transport.posts[0]) == size


@pytest.mark.parametrize("same_block", [False, True])
def test_complete_length_preserves_body_but_never_commits(client, transport, capsys, same_block):
    pieces = [" \n", "第一行", "\r\n", "第二行\t", " \n\n"]
    blocks = [*(frame(part) for part in pieces), frame(finish="length"), DONE]
    transport.reply = response(b"".join(blocks)) if same_block else response(*blocks)
    result = send_live(client, SUCCESS_REQUEST)
    assert result == SUCCESS_EVENTS[:2] + [
        {"type": "TEXT_MESSAGE_CONTENT", "messageId": "a1", "delta": part} for part in pieces
    ] + [{"type": "RUN_ERROR", "code": "TRUNCATED", "message": "回复因长度限制截断"}]
    assert history(client) == []
    assert client.post("/v1/chat", json=SUCCESS_REQUEST, headers=LIVE).status_code == 409
    assert len(transport.posts) == 1
    row = record(capsys)
    assert row["result"] == "TRUNCATED" and row["stop_seq"] is None
    assert row["length_seq"] < row["done_seq"] < row["eof_seq"]
    assert row["content_sha256"] == hashlib.sha256("".join(pieces).encode()).hexdigest()


@pytest.mark.parametrize("reply", [
    response(frame("你"), frame(), DONE, end=b""),
    response(frame("你"), frame(), DONE, end=b"0\r\n"),
    response(frame("你"), frame()),
    response(frame("你"), DONE),
    response(frame("你"), frame(), frame(), DONE),
    response(frame("你"), frame(), DONE, DONE),
    response(frame("你"), frame(), DONE, frame("after")),
    response(frame("你"), frame(created=1), DONE),
    response(frame("你", model="wrong"), frame(), DONE),
    response(frame("你", id="chatcmpl-wrong"), frame(), DONE),
    response(frame("你"), frame(), DONE, request_id="unsafe"),
    response(frame("你"), frame(), DONE, extra=b"X-Request-Id: duplicate\r\n"),
    response(frame("你"), frame(), DONE, extra=b"Content-Encoding: gzip\r\n"),
    response(frame("你"), frame(), DONE, extra=b"Content-Type: application/json\r\n"),
    response(frame("你"), frame(finish="length")),
    response(frame("你"), frame(finish="length"), DONE, end=b""),
    response(frame("你"), frame(finish="length"), DONE, end=b"0\r\n"),
    response(frame("你") + frame(finish="length") + DONE + DONE),
    response(frame("你") + frame(finish="length") + DONE + b"data: extra"),
    response(frame("你") + frame(finish="length") + frame() + DONE),
    response(frame("你") + frame() + frame(finish="length") + DONE),
    response(frame("你"), frame(finish="length", model="wrong"), DONE),
    response(frame("你"), frame(finish="length", id="chatcmpl-wrong"), DONE),
    response(frame("你"), frame(finish="length", created=1), DONE),
    response(frame("你").replace(b'null', b'"length"'), DONE),
    response(frame("你"), frame(finish="other"), DONE),
    response(frame(" \n\t"), frame(finish="length"), DONE),
    response(frame("你"), frame().replace(b'"index":0', b'"index":false'), DONE),
    response(frame("你").replace(b'"delta":{', b'"delta":{"reasoning":"internal",'), frame(), DONE),
    response(frame("你").replace(b'"model":', b'"model":"bad","model":'), frame(), DONE),
    response(frame(" \t"), frame(), DONE),
    response(b"data: \xff\n\n"),
    response(b"x" * (live.MAX_FRAME_BYTES + 1)),
    response(frame("x" * live.MAX_FRAME_BYTES), frame(), DONE),
    response(b"data:  \n" * (live.MAX_FRAME_BYTES // 8 + 1) + b"\n"),
], ids=lambda data: hashlib.sha256(data).hexdigest()[:8])
def test_invalid_or_incomplete_stream(client, transport, capsys, reply):
    transport.reply = reply
    result = send_live(client, SUCCESS_REQUEST)
    assert result[-1]["type"] == "RUN_ERROR"
    assert result[-1]["code"] in {"INVALID_EVENT", "DISCONNECTED"}
    assert all(e["type"] != "RUN_FINISHED" for e in result)
    assert "internal" not in str(result)
    assert history(client) == []
    assert len(transport.posts) == 1 and transport.closed.is_set()
    row = record(capsys)
    assert row["result"] == result[-1]["code"]


@pytest.mark.parametrize("status", [302, 401, 403, 429, 502, 503, 504])
def test_no_retry_redirect_or_fallback(client, transport, capsys, status):
    transport.reply = response(b"internal", status=status, extra=b"Location: https://other.invalid\r\n")
    result = send_live(client, SUCCESS_REQUEST)
    assert result[-1]["type"] == "RUN_ERROR"
    assert history(client) == [] and len(transport.posts) == 1
    row = record(capsys)
    assert row["http_status"] == status and row["request_id"] == RID
    assert row["result"] == ("TIMEOUT" if status == 504 else "HTTP_ERROR")


def test_tls_rejection_before_post(client, transport, capsys):
    transport.connect_error = ssl.SSLCertVerificationError("internal")
    assert send_live(client, SUCCESS_REQUEST)[-1]["type"] == "RUN_ERROR"
    assert not transport.posts and history(client) == []
    row = record(capsys)
    assert row["result"] == "TLS_ERROR" and not row["tls_verified"] and row["posts"] == 0


@pytest.mark.parametrize(("name", "value"), [
    ("AWI_API_URL", "http://gateway.invalid:8443" + live.PATH),
    ("AWI_API_URL", URL + "?target=other"),
    ("AWI_API_URL", URL + "#fragment"),
    ("AWI_API_URL", "https://x@gateway.invalid:8443" + live.PATH),
    ("AWI_API_URL", "https://gateway.invalid:8000" + live.PATH),
    ("AWI_API_URL", "https://gateway.invalid/v1/models"),
    ("AWI_API_URL", None),
    ("AWI_MODEL", ""),
    ("AWI_MODE", "fallback"),
])
def test_invalid_live_configuration_fails_startup(transport, monkeypatch, name, value):
    if value is None:
        monkeypatch.delenv(name)
    else:
        monkeypatch.setenv(name, value)
    with pytest.raises(RuntimeError, match="Invalid AWI live configuration"):
        with TestClient(application(Backend())):
            pytest.fail("unexpected startup")
    assert not transport.posts


def test_missing_trust_or_secret_cannot_fall_back(transport):
    for failure in (patch.object(live, "_key", side_effect=FileNotFoundError("internal")),
                    patch.object(ssl.SSLContext, "load_verify_locations",
                                 side_effect=ssl.SSLError("internal"))):
        with failure, pytest.raises(RuntimeError, match="Invalid AWI live configuration") as exc:
            live.configured_gateway()
        assert "internal" not in str(exc.value)
    assert not transport.posts


def test_default_mock_ignores_live_settings(transport, monkeypatch, capsys):
    monkeypatch.delenv("AWI_MODE")
    with patch.object(live, "_key", side_effect=AssertionError) as read_key:
        with TestClient(application(Backend())) as c:
            assert send(c, SUCCESS_REQUEST) == SUCCESS_EVENTS
        read_key.assert_not_called()
    assert not transport.posts and not capsys.readouterr().out


@pytest.mark.parametrize("action", ["continue", "disconnect"])
def test_live_read_interrupt_and_first_delta(transport, capsys, action):
    backend = Backend()
    delivered = Event()
    received = []

    class WaitForClient(io.BytesIO):
        reads = 0

        def read1(self, size):
            self.reads += 1
            if self.reads == 2:
                gate = delivered if action == "continue" else transport.shutdown_seen
                if not gate.wait(3):
                    raise AssertionError("blocked model read")
            return super().read1(size)

    transport.reply = response(frame("你好"), frame() + DONE)
    transport.makefile = lambda _: WaitForClient(transport.reply)

    async def run():
        app = application(backend)
        lost = asyncio.Event()

        async def on_frame(event):
            received.append(event)
            if event["type"] == "TEXT_MESSAGE_CONTENT":
                assert not transport.closed.is_set()
                delivered.set()
                if action == "disconnect":
                    lost.set()

        async with app.router.lifespan_context(app):
            await asyncio.wait_for(request_asgi(
                app, "/v1/chat", SUCCESS_REQUEST, on_frame, lost,
                headers=[(b"x-awi-mode", b"live")]), timeout=5)
            assert transport.closed.is_set()
            state = await request_asgi(app, "/v1/threads/t1")
            assert state[0]["status"] == 200
            assert len(json.loads(state[1]["body"])["messages"]) == (2 if action == "continue" else 0)

    asyncio.run(run())
    assert delivered.is_set() and len(transport.posts) == 1
    row = record(capsys)
    if action == "continue":
        assert received[-1]["type"] == "RUN_FINISHED"
        assert row["result"] == "OK"
    else:
        assert transport.shutdown_seen.is_set()
        assert row["result"] == "DISCONNECTED"
        assert row["stop_ms"] is None and row["done_ms"] is None



@pytest.mark.parametrize("action", ["resume", "disconnect", "send_error", "cancel_task"])
def test_paused_delivery_bounds_upstream_reads(transport, capsys, action):
    parts = [f"{i}\n" for i in range(2048)]
    transport.reply = response(*(frame(part) for part in parts), frame(), DONE)
    reads = 0
    advanced = Event()

    class CountReads(io.BytesIO):
        def read1(self, size):
            nonlocal reads
            reads += 1
            if reads > 1:
                advanced.set()
            return super().read1(size)

    transport.makefile = lambda _: CountReads(transport.reply)
    seen = []

    async def run():
        app = application(Backend())
        paused, resume, lost = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def send(event):
            seen.append(event)
            if event["type"] == "TEXT_MESSAGE_CONTENT" and not paused.is_set():
                paused.set()
                await resume.wait()
                if action == "send_error":
                    raise OSError

        async with app.router.lifespan_context(app):
            task = asyncio.create_task(request_asgi(
                app, "/v1/chat", SUCCESS_REQUEST, send, lost, headers=[(b"x-awi-mode", b"live")]))
            try:
                await asyncio.wait_for(paused.wait(), 4)
                assert (await request_asgi(app, "/healthz"))[0]["status"] == 200
                assert (await request_asgi(app, "/v1/threads"))[0]["status"] == 409
                assert not await asyncio.to_thread(advanced.wait, 0.1)
                assert reads == 1 and not transport.closed.is_set()
                if action == "disconnect":
                    lost.set()
                elif action == "cancel_task":
                    task.cancel()
                else:
                    resume.set()
                with pytest.raises(asyncio.CancelledError) if action == "cancel_task" else nullcontext():
                    await asyncio.wait_for(task, 10)
            finally:
                lost.set()
                resume.set()
                if not task.done():
                    await task
            assert transport.closed.is_set() and len(transport.posts) == 1
            state = await request_asgi(app, "/v1/threads/t1")
            assert state[0]["status"] == 200
            messages = json.loads(state[1]["body"])["messages"]
            if action == "resume":
                assert reads == len(parts) + 2
                assert [e["delta"] for e in seen if "delta" in e] == parts
                assert seen[-2:] == SUCCESS_EVENTS[-2:]
                assert len(messages) == 2 and messages[-1]["content"] == "".join(parts)
            else:
                assert transport.shutdown_seen.is_set() and reads == 1
                assert len(seen) == 3 and messages == []

    asyncio.run(run())
    assert record(capsys)["result"] == ("OK" if action == "resume" else "DISCONNECTED")


def test_graph_close_interrupts_pending_delivery(transport):
    backend = Backend()
    turn = prepare(SUCCESS_REQUEST, backend.threads, backend.facts, live.configured_gateway(),
                   "a1", monotonic() + 10)

    def abandon():
        stream = turn.stream(None)
        assert next(stream) == "你"
        stream.close()  # GeneratorExit without an ASGI disconnect watcher.

    async def run():
        try:
            await asyncio.wait_for(asyncio.to_thread(abandon), 4)
            assert turn.cancelled.is_set() and transport.closed.is_set()
            assert backend.threads.read("t1")[1] == []
        finally:
            turn.cancelled.set()

    asyncio.run(run())


@pytest.mark.parametrize("chunked", [True, False])
def test_long_stream_and_next_projection(client, transport, monkeypatch, capsys, chunked):
    # Cross both old deadlines on a synthetic clock. Also let real ASGI timers
    # run past their scaled-down mock limits while the live stream is healthy.
    from time import sleep, time_ns

    elapsed = 0
    for module in ("lam.api.app", "lam.api.chat", "lam.agent.model", "lam.agent.graph"):
        monkeypatch.setattr(module + ".monotonic", lambda: monotonic() + elapsed)
    monkeypatch.setattr(live, "time_ns", lambda: time_ns() + elapsed * 1_000_000_000)
    monkeypatch.setattr("lam.api.chat.INFERENCE_SECONDS", 0.05)
    monkeypatch.setattr("lam.api.app.TOTAL_SECONDS", 0.3)

    class LongBody(io.BytesIO):
        def read1(self, size):
            nonlocal elapsed
            if self.tell() > 100_000 and not elapsed:
                sleep(0.4)
                elapsed = 125
            return super().read1(size)

    pieces = [" \n", *["正文" * 13_000] * 4, "\r\n \n"]
    whole = "".join(pieces)
    assert len(whole.encode()) > 256 * 1024
    body = b"".join(frame(piece) for piece in pieces) + frame() + DONE
    transport.reply = response(body)
    if not chunked:
        headers = transport.reply.split(b"\r\n\r\n", 1)[0]
        length = f"Content-Length: {len(body)}".encode()
        transport.reply = headers.replace(b"Transfer-Encoding: chunked", length) + b"\r\n\r\n" + body
    transport.makefile = lambda _: LongBody(transport.reply)

    result = send_live(client, SUCCESS_REQUEST)
    assert [item["delta"] for item in result if "delta" in item] == pieces
    assert result[-2:] == SUCCESS_EVENTS[-2:]
    assert history(client)[1]["content"] == whole
    row = record(capsys)
    assert row["eof_ms"] - row["first_ms"] > 120_000 and row["result"] == "OK"
    assert row["content_sha256"] == hashlib.sha256(whole.encode()).hexdigest()
    transport.reply = response(frame("新回复"), frame(), DONE)
    assert send_live(client, chat(2, "下一轮"))[-1]["type"] == "RUN_FINISHED"
    assert len(transport.posts) == 2
    assert json.loads(transport.posts[-1])["messages"] == [{"role": "user", "content": "下一轮"}]
    assert len(history(client)) == 4


def test_recovery_and_thread_isolation_after_truncation(client, transport):
    other = client.post("/v1/threads", json={}).json()["threadId"]
    assert send_live(client, chat(1, "A-original"))[-1]["type"] == "RUN_FINISHED"
    baseline = history(client)
    for n, end, code in [(2, DONE, "TRUNCATED"), (3, b"", "DISCONNECTED")]:
        transport.reply = response(frame("discard") + frame(finish="length") + end)
        assert send_live(client, chat(n, "uncommitted"))[-1]["code"] == code
        assert history(client) == baseline
        assert history(client, other) == []

    transport.reply = response(frame("B-incomplete"), frame(finish="length"), DONE)
    assert send_live(client, chat(1, "B-first", other))[-1]["code"] == "TRUNCATED"
    assert history(client, other) == []
    transport.reply = response(frame("ok"), frame(), DONE)
    assert send_live(client, chat(2, "B-new", other))[-1]["type"] == "RUN_FINISHED"
    assert json.loads(transport.posts[-1])["messages"] == [{"role": "user", "content": "B-new"}]
    assert send_live(client, chat(4, "A-new"))[-1]["type"] == "RUN_FINISHED"
    assert [m["content"] for m in json.loads(transport.posts[-1])["messages"]] == [
        "A-original", "你好", "A-new"]
    assert [m["content"] for m in history(client, other)] == ["B-new", "ok"]
    assert history(client)[:2] == baseline and len(history(client)) == 4
    assert len(transport.posts) == 6


@pytest.mark.parametrize("stage", ["headers", "idle_body"])
@pytest.mark.parametrize("cancel_task", [False, True])
def test_idle_cancel_and_health_during_cleanup(transport, stage, cancel_task):
    backend = Backend()
    blocked, release = Event(), Event()

    def stall(*args):
        blocked.set()
        if not transport.shutdown_seen.wait(4) or not release.wait(4):
            raise AssertionError("upstream was not cancelled and joined")
        raise OSError

    if stage == "headers":
        transport.getresponse = stall
    else:
        class IdleBody(io.BytesIO):
            read1 = stall

        transport.makefile = lambda _: IdleBody(transport.reply)

    async def run():
        app = application(backend)
        lost = asyncio.Event()

        async def status(path, expected, body=None):
            response = await request_asgi(app, path, body)
            assert response[0]["status"] == expected

        async with app.router.lifespan_context(app):
            task = asyncio.create_task(request_asgi(
                app, "/v1/chat", SUCCESS_REQUEST, disconnect=lost,
                headers=[(b"x-awi-mode", b"live")]))
            try:
                assert await asyncio.to_thread(blocked.wait, 3)
                with patch.object(backend.redis, "ping", return_value=True) as ping, \
                     patch.object(backend.facts, "open_store", wraps=backend.facts.open_store) as pg:
                    await status("/healthz", 200)
                    ping.assert_called_once()
                    pg.assert_called_once()
                with patch.object(backend.redis, "ping", return_value=False):
                    await status("/healthz", 503)
                with patch.object(backend.facts, "open_store", side_effect=OSError):
                    await status("/healthz", 503)
                await status("/v1/threads", 409)
                await status("/v1/chat", 409, SUCCESS_REQUEST)
                if cancel_task:
                    task.cancel()
                else:
                    lost.set()
                assert await asyncio.to_thread(transport.shutdown_seen.wait, 2)
                assert not task.done()
                await status("/healthz", 200)
                await status("/v1/threads", 409)
            finally:
                lost.set()
                release.set()
                with pytest.raises(asyncio.CancelledError) if cancel_task else nullcontext():
                    await asyncio.wait_for(task, timeout=4)
            assert transport.closed.is_set()
            assert transport.timeouts == [10, None]
            assert len(transport.posts) == 1
            read = await request_asgi(app, "/v1/threads/t1")
            assert read[0]["status"] == 200 and json.loads(read[1]["body"])["messages"] == []

    asyncio.run(run())
