"""LangChain streaming adapter. Only server-side configuration selects a source."""

import json
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from threading import Event
from time import monotonic

from langchain_core.language_models.chat_models import BaseChatModel, generate_from_stream
from langchain_core.messages import AIMessageChunk
from langchain_core.outputs import ChatGenerationChunk
from pydantic import Field

from .context import MAX_TOKENS, MODEL, project


class InvalidEvent(Exception):
    pass


class Disconnected(Exception):
    pass


class Truncated(Exception):
    """Only a verified length terminal followed by DONE and clean EOF."""


@dataclass(frozen=True)
class Frame:
    message_id: str
    delta: str | None  # None is the single explicit stop signal.
    model: str = MODEL


Source = Callable[[bytes, str, Event], Iterator[Frame]]


def synthetic(wire: bytes, message_id: str, stop: Event) -> Iterator[Frame]:
    body = json.loads(wire)
    messages = body["messages"]
    if "fact" in body:
        # Demonstrate selection without copying the stored value into history.
        yield Frame(message_id, "已读取事实：")
        second = body["fact"]["key"]
    elif len(messages) >= 3 and messages[-1]["content"] != "问好":
        yield Frame(message_id, "上一轮提问：")
        second = messages[-3]["content"][:24]
    else:
        yield Frame(message_id, "你")
        second = "好"
    if not stop.wait(0.08):
        yield Frame(message_id, second)
    if not stop.wait(0.08):
        yield Frame(message_id, None)


def transcript(messages) -> list[dict]:
    roles = {"human": "user", "ai": "assistant"}
    return [{"id": m.id, "role": roles[m.type], "content": m.content} for m in messages]


class StreamingModel(BaseChatModel):
    message_id: str
    live_model: str | None = None
    wire: bytes = Field(exclude=True, repr=False)
    fact: dict | None = Field(exclude=True, repr=False)
    source: Source = Field(exclude=True, repr=False)
    cancelled: Event = Field(exclude=True, repr=False)
    delivered: Event | None = Field(default=None, exclude=True, repr=False)
    deadline: float | None

    @property
    def _llm_type(self):
        return "awi-gateway" if self.live_model is not None else MODEL

    def check(self):
        if self.deadline is not None and monotonic() >= self.deadline:
            raise TimeoutError
        if self.cancelled.is_set():
            raise Disconnected

    def _stream(self, messages, **kwargs):
        yield from self._chunks(messages, self.delivered)

    def _chunks(self, messages, delivered):
        self.check()
        wire = project(transcript(messages), self.fact, self.live_model)
        if wire != self.wire:
            raise InvalidEvent
        ended = False
        visible = False
        used = 0
        try:
            for frame in self.source(wire, self.message_id, self.cancelled):
                self.check()
                if (ended or not isinstance(frame, Frame) or frame.model != (self.live_model or MODEL)
                        or frame.message_id != self.message_id):
                    raise InvalidEvent
                if frame.delta is None:
                    if not visible:
                        raise InvalidEvent
                    ended = True
                    continue
                if not isinstance(frame.delta, str) or not frame.delta:
                    raise InvalidEvent
                visible |= bool(frame.delta.strip())
                if self.live_model is None:
                    used += len(frame.delta.encode("utf-8"))
                    if used > MAX_TOKENS:
                        raise InvalidEvent
                yield ChatGenerationChunk(message=AIMessageChunk(
                    id=self.message_id, content=frame.delta))
                if delivered is not None:
                    # A fast consumer can acknowledge before the callback returns.
                    # Clear only after waiting, before reading another frame.
                    delivered.wait()
                    delivered.clear()
                    self.check()
        except Truncated:
            raise Truncated from None
        except TimeoutError:
            raise TimeoutError from None
        except (InvalidEvent, UnicodeEncodeError):
            raise InvalidEvent from None
        except Exception:
            raise Disconnected from None
        self.check()
        if not ended:
            raise Disconnected
        yield ChatGenerationChunk(message=AIMessageChunk(
            id=self.message_id, content="", chunk_position="last"))

    def _generate(self, messages, **kwargs):
        # Non-streaming calls have no graph token callback to acknowledge.
        return generate_from_stream(self._chunks(messages, None))
