"""Redis directory, replay protection and committed LangGraph branches."""

from dataclasses import dataclass
from uuid import uuid4

from langgraph.checkpoint.base import BaseCheckpointSaver, empty_checkpoint
from langgraph.checkpoint.redis import RedisSaver
from redis import Redis
from redis.backoff import NoBackoff
from redis.retry import Retry
from redisvl.query import FilterQuery
from redisvl.query.filter import Tag

from ..agent.model import transcript

DIRECTORY = "awi:threads"
# Neither omitted nor all zeros: RedisSaver interprets both as "latest".
# LangGraph generates v6 checkpoint IDs, so this address is always empty.
EMPTY_BRANCH = "00000000-0000-0000-0000-000000000001"


class Missing(Exception):
    pass


class Duplicate(Exception):
    pass


def config(thread_id: str, checkpoint_id: str):
    return {"configurable": {"thread_id": thread_id, "checkpoint_ns": "",
                             "checkpoint_id": checkpoint_id}}


def connect_redis(password: str):
    return Redis(host="redis", port=6379, username="default", password=password,
                 socket_connect_timeout=5, socket_timeout=5, retry=Retry(NoBackoff(), 0))


def init_saver(client: Redis) -> RedisSaver:
    saver = RedisSaver(redis_client=client)
    saver.setup()
    # Exercise both direct JSON lookup and the thread-specific search index.
    probe = "probe" + uuid4().hex
    checkpoint = empty_checkpoint()
    try:
        saved = saver.put(config(probe, ""), checkpoint, {"step": -1, "source": "input"}, {})
        if (saver.get(saved)["id"] != checkpoint["id"]
                or next(saver.list(saved, limit=1)).checkpoint["id"] != checkpoint["id"]):
            raise RuntimeError
    finally:
        saver.delete_thread(probe)
    return saver


@dataclass
class Threads:
    client: Redis
    saver: BaseCheckpointSaver

    def create(self) -> str:
        thread_id = uuid4().hex
        if not self.client.hsetnx(DIRECTORY, thread_id, "1"):
            raise Duplicate
        return thread_id

    def ids(self):
        return sorted(key.decode() for key in self.client.hkeys(DIRECTORY))

    def _key(self, thread_id):
        if not self.client.hexists(DIRECTORY, thread_id):
            raise Missing
        return "awi:thread:" + thread_id

    def delete(self, thread_id):
        key = self._key(thread_id)
        self.saver.delete_thread(thread_id)
        if isinstance(self.saver, RedisSaver):
            # RedisSaver 0.7.0 caps each delete search at 10,000 results.
            # Retain the directory and refuse 204 if either index has leftovers.
            for index in (self.saver.checkpoints_index, self.saver.checkpoint_writes_index):
                query = FilterQuery(filter_expression=Tag("thread_id") == thread_id,
                                    return_fields=["thread_id"], num_results=1)
                if index.search(query).docs:
                    raise RuntimeError
        with self.client.pipeline(transaction=True) as pipe:
            pipe.delete(key)
            pipe.hdel(DIRECTORY, thread_id)
            pipe.execute()

    def read(self, thread_id):
        head = self.client.hget(self._key(thread_id), "head")
        if head is None:
            return EMPTY_BRANCH, []
        checkpoint_id = head.decode()
        return checkpoint_id, self.messages(thread_id, checkpoint_id)

    def messages(self, thread_id, checkpoint_id):
        checkpoint = self.saver.get(config(thread_id, checkpoint_id))
        if not checkpoint or checkpoint["id"] != checkpoint_id:
            raise RuntimeError
        return transcript(checkpoint["channel_values"]["messages"])

    def ensure_unused(self, thread_id, run_id, user_id, assistant_id):
        key = self._key(thread_id)
        fields = ["run:" + run_id, "msg:" + user_id, "msg:" + assistant_id]
        if user_id == assistant_id or any(self.client.hmget(key, fields)):
            raise Duplicate
        return fields

    def reserve(self, thread_id, fields):
        # One admission lock spans the duplicate check, preflight and execution.
        self.client.hset(self._key(thread_id), mapping=dict.fromkeys(fields, "reserved"))

    def commit(self, thread_id, run_id, checkpoint_id):
        # A single HSET atomically publishes both the cursor and the completed run.
        self.client.hset(self._key(thread_id), mapping={
            "head": checkpoint_id, "run:" + run_id: checkpoint_id})

    def publication(self, thread_id, run_id):
        """Read the two HSET fields together, then follow only the published cursor."""
        head, run = self.client.hmget(self._key(thread_id), ["head", "run:" + run_id])
        if run is None:
            raise RuntimeError
        if head is None:
            return EMPTY_BRANCH, run.decode(), []
        checkpoint_id = head.decode()
        return checkpoint_id, run.decode(), self.messages(thread_id, checkpoint_id)
