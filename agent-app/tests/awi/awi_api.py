"""AWI-v1 contract through ASGI, real create_agent and in-process storage doubles."""

import asyncio
import json
import socket
from collections import defaultdict
from contextlib import nullcontext
from copy import deepcopy
from itertools import count
from threading import Event

import pytest
from fastapi.testclient import TestClient
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.store.memory import InMemoryStore

from lam.agent.context import MAX_BYTES, project
from lam.agent.model import Frame, synthetic
from lam.api.app import create_app
from lam.memory.long_term import Facts, NAMESPACE
from lam.memory.short_term import DIRECTORY, Threads

# Frozen DESIGN V0.2.1, AWI-v1. Both cases start with an empty t1.
SUCCESS_REQUEST = {"threadId":"t1","runId":"r1","state":{},"messages":[{"id":"u1","role":"user","content":"问好"}],"tools":[],"context":[],"forwardedProps":{}}

SUCCESS_EVENTS = [
  {"type":"RUN_STARTED","threadId":"t1","runId":"r1"},
  {"type":"TEXT_MESSAGE_START","messageId":"a1","role":"assistant"},
  {"type":"TEXT_MESSAGE_CONTENT","messageId":"a1","delta":"你"},
  {"type":"TEXT_MESSAGE_CONTENT","messageId":"a1","delta":"好"},
  {"type":"TEXT_MESSAGE_END","messageId":"a1"},
  {"type":"RUN_FINISHED","threadId":"t1","runId":"r1"}
]

TIMEOUT_REQUEST = {"threadId":"t1","runId":"r2","state":{},"messages":[{"id":"u2","role":"user","content":"问好"}],"tools":[],"context":[],"forwardedProps":{}}

TIMEOUT_EVENTS = [
  {"type":"RUN_STARTED","threadId":"t1","runId":"r2"},
  {"type":"TEXT_MESSAGE_START","messageId":"a2","role":"assistant"},
  {"type":"TEXT_MESSAGE_CONTENT","messageId":"a2","delta":"你"},
  {"type":"RUN_ERROR","code":"TIMEOUT","message":"响应超时"}
]


class Hashes:
    """Small Redis hash double, including binary responses."""

    def __init__(self):
        self.data = defaultdict(dict)

    def ping(self):
        return True

    def hsetnx(self, name, key, value):
        if self.hexists(name, key):
            return False
        self.hset(name, {key: value})
        return True

    def hset(self, name, mapping):
        self.data[name].update({k: v.encode() for k, v in mapping.items()})

    def hkeys(self, name):
        return [k.encode() for k in self.data[name]]

    def hexists(self, name, key):
        return key in self.data[name]

    def hget(self, name, key):
        return self.data[name].get(key)

    def hmget(self, name, fields):
        return [self.hget(name, k) for k in fields]

    def hdel(self, name, key):
        del self.data[name][key]

    def delete(self, name):
        self.data.pop(name, None)

    def pipeline(self, transaction):
        assert transaction
        return nullcontext(self)

    def execute(self):
        pass


class Backend:
    def __init__(self):
        self.redis = Hashes()
        self.redis.hsetnx(DIRECTORY, "t1", "1")
        self.saver = InMemorySaver()
        self.store = InMemoryStore()
        self.threads = Threads(self.redis, self.saver)
        self.facts = Facts(lambda: nullcontext(self.store))
        self.calls = []
        self.source = synthetic

    def invoke(self, wire, mid, stop):
        self.calls.append(wire)
        yield from self.source(wire, mid, stop)

    def app(self, start=1):
        ids = count(start)
        return create_app(resources=lambda: nullcontext((self.threads, self.facts)),
                          source=self.invoke, new_id=lambda: f"a{next(ids)}")


@pytest.fixture
def backend():
    return Backend()


@pytest.fixture
def client(backend):
    with TestClient(backend.app()) as c:
        yield c


def chat(n, content="问好", thread_id="t1", key=None):
    body = deepcopy(SUCCESS_REQUEST)
    body.update(threadId=thread_id, runId=f"r{n}")
    body["messages"][0].update(id=f"u{n}", content=content)
    if key:
        body["forwardedProps"]["memoryKey"] = key
    return body


def events(response):
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.content.endswith(b"\n\n")
    frames = response.content.decode().split("\n\n")[:-1]
    assert all(f.startswith("data: ") and "\n" not in f for f in frames)
    return [json.loads(f[6:]) for f in frames]


def send(client, body):
    return events(client.post("/v1/chat", json=body))


def history(client, tid="t1"):
    response = client.get("/v1/threads/" + tid)
    assert response.status_code == 200, response.text
    assert response.json()["threadId"] == tid
    return response.json()["messages"]


def timeout(wire, mid, stop):
    yield Frame(mid, "你")
    raise TimeoutError("internal details")


def test_success(client, backend):
    assert send(client, SUCCESS_REQUEST) == SUCCESS_EVENTS
    assert history(client) == SUCCESS_REQUEST["messages"] + [
        {"id": "a1", "role": "assistant", "content": "你好"}]
    assert len(backend.calls) == 1


def test_no_external_model_or_tracing(client, backend, monkeypatch):
    attempts = []

    def blocked(*args, **kwargs):
        attempts.append(True)
        raise AssertionError("Network disabled")

    monkeypatch.setattr(socket, "getaddrinfo", blocked)
    for name in ("connect", "connect_ex", "sendto"):
        monkeypatch.setattr(socket.socket, name, blocked)
    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    monkeypatch.setenv("LANGSMITH_ENDPOINT", "https://trace.invalid")
    assert send(client, SUCCESS_REQUEST) == SUCCESS_EVENTS
    assert not attempts
    assert len(backend.calls) == 1


def test_timeout_then_fresh_branch(backend):
    backend.source = timeout
    with TestClient(backend.app(start=2)) as c:
        assert send(c, TIMEOUT_REQUEST) == TIMEOUT_EVENTS
        assert history(c) == []
        assert c.post("/v1/chat", json=TIMEOUT_REQUEST).status_code == 409
        assert len(backend.calls) == 1
        backend.source = synthetic
        assert send(c, chat(3, "fresh"))[-1]["type"] == "RUN_FINISHED"
        assert [m["id"] for m in history(c)] == ["u3", "a4"]
        assert json.loads(backend.calls[-1])["messages"] == [{"role": "user", "content": "fresh"}]


@pytest.mark.parametrize(("frames", "code"), [
    ([Frame("a1", "你")], "DISCONNECTED"),
    ([], "DISCONNECTED"),
    ([Frame("a1", None)], "INVALID_EVENT"),
    ([Frame("wrong", "你")], "INVALID_EVENT"),
    ([Frame("a1", "字", model="wrong")], "INVALID_EVENT"),
    ([Frame("a1", "你"), Frame("a1", None), Frame("a1", None)], "INVALID_EVENT"),
    ([Frame("a1", "你"), Frame("a1", None), Frame("a1", "好")], "INVALID_EVENT"),
    ([Frame("a1", "你"), Frame("a2", None)], "INVALID_EVENT"),
    ([Frame("a1", "x" * 129)], "INVALID_EVENT"),
])
def test_bad_stream(client, backend, frames, code):
    backend.source = lambda *_: iter(frames)
    result = send(client, SUCCESS_REQUEST)
    assert result[-1]["code"] == code
    assert [e["type"] for e in result if e["type"].startswith("RUN_")] == [
        "RUN_STARTED", "RUN_ERROR"]
    assert history(client) == []
    assert len(backend.calls) == 1


def test_abort_after_persistence_failure(client, backend, monkeypatch):
    assert send(client, SUCCESS_REQUEST) == SUCCESS_EVENTS
    original = history(client)

    def fail(*args):
        raise RuntimeError("internal details")

    with monkeypatch.context() as patch:
        patch.setattr(backend.threads, "commit", fail)
        result = send(client, chat(2, "do not persist"))
        assert result[-1]["code"] == "STORE_ERROR"
        assert "internal details" not in str(result)
    assert history(client) == original
    assert send(client, chat(3))[-1]["type"] == "RUN_FINISHED"
    assert [m["id"] for m in history(client)] == ["u1", "a1", "u3", "a3"]
    assert b"do not persist" not in backend.calls[-1]


@pytest.mark.parametrize(("written", "failure", "fault", "outcome"), [
    (True, RuntimeError, None, "RUN_FINISHED"),
    (True, TimeoutError, None, "RUN_FINISHED"),
    (False, RuntimeError, None, "STORE_ERROR"),
    (False, TimeoutError, None, "TIMEOUT"),
    (True, RuntimeError, "unavailable", "DISCONNECTED"),
    (False, TimeoutError, "unavailable", "DISCONNECTED"),
    (True, TimeoutError, "wrong_run", "DISCONNECTED"),
    (False, TimeoutError, "missing_run", "DISCONNECTED"),
    (True, RuntimeError, "wrong_head", "DISCONNECTED"),
    (True, RuntimeError, "wrong_history", "DISCONNECTED"),
])
def test_commit_acknowledgement(client, backend, monkeypatch, written, failure, fault, outcome):
    original = backend.redis.hset
    attempted = []

    def publish(name, mapping):
        if "head" not in mapping:
            return original(name, mapping)
        attempted.append(mapping)
        if written:
            original(name, mapping)
        raise failure("internal details")

    def read_fields(name, fields):
        values = [backend.redis.hget(name, f) for f in fields]
        if attempted:
            if fault == "unavailable":
                raise TimeoutError("internal details")
            if fault == "wrong_run":
                values[fields.index("run:r1")] = b"reserved"
            if fault == "missing_run":
                values[fields.index("run:r1")] = None
            if fault == "wrong_head":
                values[fields.index("head")] = None
        return values

    get_messages = backend.threads.messages

    def read_messages(*args):
        records = get_messages(*args)
        return records[:-1] if attempted and fault == "wrong_history" else records

    with monkeypatch.context() as patch:
        patch.setattr(backend.redis, "hset", publish)
        patch.setattr(backend.redis, "hmget", read_fields)
        patch.setattr(backend.threads, "messages", read_messages)
        result = send(client, SUCCESS_REQUEST)
    assert len(attempted) == 1
    if outcome == "RUN_FINISHED":
        assert result == SUCCESS_EVENTS
    else:
        assert result[:-1] == SUCCESS_EVENTS[:4]
        assert result[-1]["type"] == "RUN_ERROR" and result[-1]["code"] == outcome
    assert "internal details" not in str(result)
    assert [m["id"] for m in history(client)] == (["u1", "a1"] if written else [])
    assert client.post("/v1/chat", json=SUCCESS_REQUEST).status_code == 409
    assert len(backend.calls) == 1


def test_history_validation_and_dedup(client, backend):
    send(client, SUCCESS_REQUEST)
    before = history(client)
    forged = chat(2)
    forged["messages"][:0] = deepcopy(before)
    forged["messages"][1]["content"] = "forged"
    for request, status in [
        (forged, 400),
        (dict(chat(2), runId="r1"), 409),
        (dict(chat(2), messages=SUCCESS_REQUEST["messages"]), 409),
        (dict(chat(2), messages=[dict(before[0], id="a1")]), 409),
        (chat(2, thread_id="missing"), 404),
    ]:
        assert client.post("/v1/chat", json=request).status_code == status
    assert len(backend.calls) == 1
    request = chat(2)
    request["messages"][:0] = before
    assert send(client, request)[-1]["type"] == "RUN_FINISHED"
    assert len(history(client)) == 4
    assert len(json.loads(backend.calls[-1])["messages"]) == 3
    assert client.post("/v1/chat", json=request).status_code == 409
    assert len(backend.calls) == 2


@pytest.mark.parametrize("change", [
    {"threadId": "非ASCII"}, {"runId": "a" * 65}, {"runId": None},
    {"state": {"data": 1}}, {"tools": [1]}, {"context": [{}]},
    {"forwardedProps": {"mode": "timeout"}}, {"forwardedProps": {"memoryKey": "A"}},
    {"forwardedProps": {"namespace": "other"}}, {"model": "custom"}, {"messages": []},
    {"messages": [{"id": "u", "role": "system", "content": "bad"}]},
    {"messages": [{"id": "u", "role": "user", "content": [], "name": "x"}]},
    {"messages": [{"id": "u", "role": "assistant", "content": "bad"}]},
    {"messages": [{"id": "u", "role": "user", "content": " \n"}]},
    {"messages": [{"id": "u", "role": "user", "content": "bad", "toolCalls": []}]},
])
def test_invalid_request(client, backend, change):
    response = client.post("/v1/chat", json={**SUCCESS_REQUEST, **change})
    assert response.status_code == 400
    assert set(response.json()) == {"code", "message"}
    assert backend.calls == []


def test_json_only(client):
    for raw in (b'{"a":1,"a":2}', b'{"value":"\\ud800"}', b"\xff", b"null", b"{"):
        reply = client.put("/v1/memories/x", content=raw,
                           headers={"content-type": "application/json"})
        assert reply.status_code == 400
    assert client.post("/v1/threads?mode=timeout", json={}).status_code == 400
    assert client.post("/v1/threads", content=b"{}").status_code == 400
    assert client.get("/v1/threads/bad.id").status_code == 400
    assert client.get("/v1/memories/UPPER").status_code == 400


def test_fact_and_thread_isolation(client, backend):
    assert client.get("/healthz").status_code == 200
    new = client.post("/v1/threads", json={})
    assert new.status_code == 201
    tid = new.json()["threadId"]
    assert set(new.json()) == {"threadId"}
    assert client.get("/v1/threads").json() == {
        "threads": [{"threadId": t} for t in sorted(["t1", tid])]}
    send(client, chat(1, "marker-A"))
    send(client, chat(2, "recall"))
    assert "marker-A" in history(client)[-1]["content"]
    assert not backend.store.search(("awi",))
    path = "/v1/memories/language"
    fact = {"key": "language", "value": "中文"}
    assert client.put(path, json={"value": "中文"}).json() == fact
    assert client.get(path).json() == fact
    assert [item.namespace for item in backend.store.search(("awi",))] == [NAMESPACE]
    assert backend.store.get(NAMESPACE, "language").value == {"value": "中文"}
    send(client, chat(1, "独立", tid, "language"))
    selected = json.loads(backend.calls[-1])
    assert selected["fact"] == fact
    assert len(selected["messages"]) == 1
    assert b"marker-A" not in backend.calls[-1]
    assert "中文" not in str(history(client, tid))
    for snapshot in backend.saver.list({"configurable": {"thread_id": tid}}):
        assert "中文" not in str(snapshot)
    send(client, chat(2, "未选", tid))
    assert "fact" not in json.loads(backend.calls[-1])
    saved = history(client, tid)
    assert client.delete("/v1/threads/t1").status_code == 204
    assert not list(backend.saver.list({"configurable": {"thread_id": "t1"}}))
    assert "awi:thread:t1" not in backend.redis.data
    assert client.get("/v1/threads/t1").status_code == 404
    assert history(client, tid) == saved
    assert client.get(path).json() == fact
    assert client.delete(path).status_code == 204
    assert client.get(path).status_code == 404
    assert client.post("/v1/chat", json=chat(3, "x", tid, "language")).status_code == 404
    assert history(client, tid) == saved


def test_fact_bounds(client):
    path = "/v1/memories/" + "k" * 32
    assert client.put(path + "a", json={"value": "x"}).status_code == 400
    assert client.put(path, json={"value": "x", "namespace": "bad"}).status_code == 400
    assert client.put(path, json={"value": " "}).status_code == 400
    assert client.put(path, json={"value": "中" * 170 + "ab"}).status_code == 200
    assert client.put(path, json={"value": "中" * 171}).status_code == 413
    assert len(client.get(path).json()["value"].encode()) == 512


def chinese_payload(size):
    base = '"\\\n'
    required = size - len(project(chat(1, base)["messages"], None))
    n, extra = divmod(required, 3)
    return base + "中" * n + "x" * extra


@pytest.mark.parametrize("size", [16_383, 16_384, 16_385])
def test_exact_utf8_budget(client, backend, size):
    send(client, SUCCESS_REQUEST)
    before = history(client)
    payload = chinese_payload(size)
    result = client.post("/v1/chat", json=chat(2, payload))
    if size > MAX_BYTES:
        assert result.status_code == 413
        assert history(client) == before
        assert len(backend.calls) == 1
    else:
        assert events(result)[-1]["type"] == "RUN_FINISHED"
        assert len(backend.calls[-1]) == size
        assert json.loads(backend.calls[-1])["messages"] == [{"role": "user", "content": payload}]
        assert len(history(client)) == 4


def test_trim_oldest_complete_turn_and_keep_fact(client, backend):
    send(client, chat(1, "old" * 500))
    send(client, chat(2, "recent"))
    client.put("/v1/memories/k", json={"value": "fact"})
    assert send(client, chat(3, chinese_payload(16_000), key="k"))[-1]["type"] == "RUN_FINISHED"
    projected = json.loads(backend.calls[-1])
    assert projected["fact"] == {"key": "k", "value": "fact"}
    assert len(projected["messages"]) == 3
    assert projected["messages"][0]["content"] == "recent"
    assert len(history(client)) == 6
    reply = client.post("/v1/chat", json=chat(4, chinese_payload(MAX_BYTES), key="k"))
    assert reply.status_code == 413
    assert len(backend.calls) == 3


def test_fail_closed_without_configuration(monkeypatch):
    def missing(name):
        raise RuntimeError("internal details")

    monkeypatch.setattr("lam.api.app.secret", missing)
    with TestClient(create_app()) as c:
        for response in (c.get("/healthz"), c.post("/v1/chat", json=SUCCESS_REQUEST)):
            assert response.status_code == 503
            assert "internal details" not in response.text



async def request_asgi(app, path, body=None, on_frame=None, disconnect=None, *, headers=()):
    scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"},
             "method": "GET" if body is None else "POST", "path": path,
             "scheme": "http", "query_string": b"", "http_version": "1.1",
             "headers": [(b"content-type", b"application/json"), *headers]}
    incoming = [{"type": "http.request", "body": json.dumps(body).encode() if body else b""}]
    responses = []

    async def receive():
        if incoming:
            return incoming.pop()
        await (disconnect or asyncio.Event()).wait()
        return {"type": "http.disconnect"}

    async def write(message):
        responses.append(message)
        if on_frame and message.get("body"):
            await on_frame(json.loads(message["body"][6:]))

    await app(scope, receive, write)
    return responses


@pytest.mark.parametrize("disconnect", [False, True])
def test_live_delivery_and_cleanup(backend, disconnect):
    first, second, release, closed = Event(), Event(), Event(), Event()
    seen = []

    def source(wire, mid, stop):
        try:
            yield Frame(mid, "你")
            if disconnect:
                assert stop.wait(3)
                assert release.wait(3)
                return
            assert first.wait(3)
            yield Frame(mid, "好")
            assert second.wait(3)
            yield Frame(mid, None)
        finally:
            closed.set()

    backend.source = source

    async def run():
        app = backend.app()
        lost = asyncio.Event()

        async def busy():
            for path, body in [("/v1/threads", None), ("/v1/chat", TIMEOUT_REQUEST)]:
                response = await request_asgi(app, path, body)
                assert response[0]["status"] == 409
                assert json.loads(response[1]["body"]) == {
                    "code": "BUSY", "message": "请求处理中"}

        async def on_frame(e):
            seen.append(e)
            if e["type"] == "TEXT_MESSAGE_CONTENT":
                assert not closed.is_set()
                if e["delta"] == "你":
                    await busy()
                    first.set()
                    if disconnect:
                        lost.set()
                else:
                    second.set()

        async with app.router.lifespan_context(app):
            task = asyncio.create_task(request_asgi(
                app, "/v1/chat", SUCCESS_REQUEST, on_frame, lost))
            if disconnect:
                await asyncio.wait_for(lost.wait(), timeout=4)
                await asyncio.sleep(0.05)
                await busy()
                release.set()
            await asyncio.wait_for(task, timeout=5)
            assert closed.is_set()
            assert len(backend.calls) == 1
            assert seen == (SUCCESS_EVENTS[:3] if disconnect else SUCCESS_EVENTS)
            after = await request_asgi(app, "/v1/threads/t1")
            assert after[0]["status"] == 200
            assert len(json.loads(after[1]["body"])["messages"]) == (0 if disconnect else 2)

    asyncio.run(run())


def test_inference_deadline(client, backend, monkeypatch):
    stopped = Event()

    def slow(wire, mid, stop):
        yield Frame(mid, "你")
        if stop.wait(3):
            stopped.set()
        yield Frame(mid, "好")

    backend.source = slow
    monkeypatch.setattr("lam.api.chat.INFERENCE_SECONDS", 0.2)
    result = send(client, SUCCESS_REQUEST)
    assert result[-1]["code"] == "TIMEOUT"
    assert stopped.is_set()
    assert history(client) == []



def test_one_byte_over_with_history_trims_one_turn(client, backend):
    send(client, SUCCESS_REQUEST)
    before = history(client)
    probe = chat(2, "中")["messages"]
    turn_cost = len(project(before + probe, None)) - len(project(probe, None))
    body = chat(2, chinese_payload(MAX_BYTES + 1 - turn_cost))
    assert send(client, body)[-1]["type"] == "RUN_FINISHED"
    assert len(backend.calls[-1]) + turn_cost == 16_385
    assert len(json.loads(backend.calls[-1])["messages"]) == 1
    assert history(client)[:2] == before


def test_lost_terminal_is_reconciled_without_replay(backend):
    async def run():
        app = backend.app()
        lost = []

        async def fail_last(frame):
            if frame["type"] == "RUN_FINISHED":
                lost.append(frame)
                raise OSError

        async with app.router.lifespan_context(app):
            await request_asgi(app, "/v1/chat", SUCCESS_REQUEST, fail_last)
            assert lost == [SUCCESS_EVENTS[-1]]
            read = await request_asgi(app, "/v1/threads/t1")
            assert json.loads(read[1]["body"])["messages"][-1]["content"] == "你好"
            retry = await request_asgi(app, "/v1/chat", SUCCESS_REQUEST)
            assert retry[0]["status"] == 409
            assert len(backend.calls) == 1

    asyncio.run(run())
