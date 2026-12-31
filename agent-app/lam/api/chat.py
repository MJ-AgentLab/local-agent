"""Strict AWI-v1 admission and request-scoped AG-UI streaming."""

import re
from contextlib import closing
from threading import Lock
from time import monotonic

import anyio
from ag_ui import core
from ag_ui.encoder import EventEncoder
from langsmith import tracing_context
from starlette.responses import StreamingResponse

from ..agent.context import project
from ..agent.graph import Turn
from ..agent.live import Gateway
from ..agent.model import Disconnected, InvalidEvent, Truncated

ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
KEY = re.compile(r"[a-z0-9_]{1,32}")
INFERENCE_SECONDS = 60
FIELDS = {"threadId", "runId", "state", "messages", "tools", "context", "forwardedProps"}


class InvalidInput(Exception):
    pass


def require(condition):
    if not condition:
        raise InvalidInput


def text(value):
    require(isinstance(value, str) and value.strip() and "\x00" not in value)
    try:
        return value.encode("utf-8")
    except UnicodeEncodeError:
        raise InvalidInput from None


def validate(body):
    require(body.keys() == FIELDS and body["state"] == {} and body["context"] == []
            and body["tools"] == [])
    for name in ("threadId", "runId"):
        require(isinstance(body[name], str) and ID.fullmatch(body[name]))
    props = body["forwardedProps"]
    require(isinstance(props, dict) and props.keys() <= {"memoryKey"})
    if props:
        require(isinstance(props["memoryKey"], str) and KEY.fullmatch(props["memoryKey"]))
    require(isinstance(body["messages"], list) and body["messages"])
    for m in body["messages"]:
        require(isinstance(m, dict) and m.keys() == {"id", "role", "content"}
                and m["role"] in ("user", "assistant") and isinstance(m["id"], str)
                and ID.fullmatch(m["id"]))
        text(m["content"])
    require(body["messages"][-1]["role"] == "user")
    try:
        return core.RunAgentInput.model_validate(body, strict=True)
    except ValueError:
        raise InvalidInput from None


def prepare(body, threads, facts, source, assistant_id, deadline):
    request = validate(body)
    user = body["messages"][-1]
    fields = threads.ensure_unused(request.thread_id, request.run_id, user["id"], assistant_id)
    branch, history = threads.read(request.thread_id)
    prefix = body["messages"][:-1]
    require(not prefix or prefix == history)
    key = request.forwarded_props.get("memoryKey")
    fact = facts.get(key) if key else None
    messages = history + [user]
    live = isinstance(source, Gateway)
    wire = project(messages, fact, source.model if live else None)
    if monotonic() >= deadline:
        raise TimeoutError
    # Admission stays bounded. Only the mock carries a deadline into its stream.
    turn = Turn(threads, request.thread_id, request.run_id, assistant_id, branch,
                messages, fact, wire, source, None if live else deadline)
    threads.reserve(request.thread_id, fields)
    return turn


def events(turn, model_deadline):
    ids = {"thread_id": turn.thread_id, "run_id": turn.run_id}
    yield core.RunStartedEvent(**ids)
    yield core.TextMessageStartEvent(message_id=turn.assistant_id, role="assistant")
    try:
        with closing(turn.stream(model_deadline)) as deltas:
            for delta in deltas:
                yield core.TextMessageContentEvent(message_id=turn.assistant_id, delta=delta)
    except Truncated:
        yield core.RunErrorEvent(code="TRUNCATED", message="回复因长度限制截断")
    except TimeoutError:
        yield core.RunErrorEvent(code="TIMEOUT", message="响应超时")
    except InvalidEvent:
        yield core.RunErrorEvent(code="INVALID_EVENT", message="响应格式错误")
    except Disconnected:
        yield core.RunErrorEvent(code="DISCONNECTED", message="响应中断")
    except Exception:
        yield core.RunErrorEvent(code="STORE_ERROR", message="会话保存失败")
    else:
        yield core.TextMessageEndEvent(message_id=turn.assistant_id)
        yield core.RunFinishedEvent(**ids)


def remaining(deadline):
    return None if deadline is None else max(0, deadline - monotonic())


class ChatStream(StreamingResponse):
    """Join the synchronous graph before returning control to the admission lock."""

    def __init__(self, turn):
        self.turn = turn
        self.model_deadline = (None if turn.deadline is None else
                               min(turn.deadline, monotonic() + INFERENCE_SECONDS))
        self.events = events(turn, self.model_deadline)
        self._iteration = Lock()
        encoder = EventEncoder()
        stream = map(encoder.encode, iter(self._next_event, None))
        super().__init__(stream, media_type=encoder.get_content_type(),
                         headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})

    def _next_event(self):
        with self._iteration:
            return next(self.events, None)

    def _close(self):
        # Direct ASGI task cancellation can leave next() running in a worker.
        # Interrupt the socket first, then join that iteration before closing.
        with self._iteration:
            self.events.close()

    async def __call__(self, scope, receive, send):
        async def watch():
            with anyio.move_on_after(remaining(self.model_deadline)) as timeout:
                await self.listen_for_disconnect(receive)
            self.turn.cancelled.set()
            if not timeout.cancel_called:
                group.cancel_scope.cancel()

        with tracing_context(enabled=False):
            async with anyio.create_task_group() as group:
                group.start_soon(watch)
                try:
                    with anyio.move_on_after(remaining(self.turn.deadline)):
                        await self.stream_response(send)
                except OSError:
                    pass  # No writable connection remains.
                finally:
                    self.turn.cancelled.set()
                    with anyio.CancelScope(shield=True):
                        await anyio.to_thread.run_sync(self._close)
                    group.cancel_scope.cancel()
