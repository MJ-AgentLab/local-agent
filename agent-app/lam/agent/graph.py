"""Run a single tool-free graph from the last published checkpoint."""

from dataclasses import dataclass, field
from time import monotonic

from langchain.agents import create_agent
from langchain_core.messages import AIMessageChunk, HumanMessage

from ..memory.short_term import Threads, config
from .live import Cancellation, Gateway
from .model import Disconnected, InvalidEvent, Source, StreamingModel


@dataclass
class Turn:
    threads: Threads
    thread_id: str
    run_id: str
    assistant_id: str
    branch: str
    messages: list[dict]
    fact: dict | None
    wire: bytes
    source: Source | Gateway
    deadline: float | None
    cancelled: Cancellation = field(default_factory=Cancellation)

    def check(self):
        if self.deadline is not None and monotonic() >= self.deadline:
            raise TimeoutError
        if self.cancelled.is_set():
            raise Disconnected

    def stream(self, model_deadline):
        self.check()
        user = self.messages[-1]
        gateway = self.source if isinstance(self.source, Gateway) else None
        model = StreamingModel(
            message_id=self.assistant_id, fact=self.fact, wire=self.wire,
            source=gateway.stream if gateway else self.source,
            live_model=gateway.model if gateway else None,
            cancelled=self.cancelled, deadline=model_deadline,
            delivered=self.cancelled.delivered if gateway else None,
            cache=False,
        )
        agent = create_agent(model=model, tools=[], checkpointer=self.threads.saver)
        inputs = {"messages": [HumanMessage(id=user["id"], content=user["content"])]}
        chunks = agent.stream(inputs, config(self.thread_id, self.branch),
                              stream_mode=["messages", "checkpoints"], durability="sync")
        pieces = []
        ended = False
        checkpoint_id = None
        try:
            for kind, data in chunks:
                self.check()
                if kind == "checkpoints":
                    if not data["next"]:
                        checkpoint_id = data["config"]["configurable"]["checkpoint_id"]
                    continue
                chunk, _ = data
                if (not isinstance(chunk, AIMessageChunk) or chunk.id != self.assistant_id
                        or ended or not isinstance(chunk.content, str)):
                    raise InvalidEvent
                if chunk.content:
                    pieces.append(chunk.content)
                    yield chunk.content
                    # The next pull happens only after ASGI send has returned.
                    if gateway:
                        self.cancelled.delivered.set()
                ended = chunk.chunk_position == "last"
        except BaseException:
            # Also wake a paused producer on GeneratorExit before graph.close()
            # joins its worker thread.
            self.cancelled.set()
            raise
        finally:
            chunks.close()

        if not ended or not pieces:
            raise Disconnected
        if not checkpoint_id or checkpoint_id == self.branch:
            raise RuntimeError
        expected = self.messages + [{"id": self.assistant_id, "role": "assistant",
                                     "content": "".join(pieces)}]
        if self.threads.messages(self.thread_id, checkpoint_id) != expected:
            raise RuntimeError
        self.check()
        try:
            self.threads.commit(self.thread_id, self.run_id, checkpoint_id)
        except Exception:
            # A lost acknowledgement is ambiguous. Never retry the write or model.
            try:
                head, run, history = self.threads.publication(self.thread_id, self.run_id)
            except Exception:
                raise Disconnected from None
            if head == run == checkpoint_id and history == expected:
                return
            if head == self.branch and run == "reserved" and history == self.messages[:-1]:
                raise
            raise Disconnected from None
