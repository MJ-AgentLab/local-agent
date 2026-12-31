"""Check the pinned sync adapters without opening sockets or reading secrets."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.checkpoint.base import empty_checkpoint
from langgraph.checkpoint.redis import RedisSaver
from langgraph.store.postgres import PostgresStore
from redis import Redis

from lam.memory.long_term import init_store, open_store
from lam.memory.short_term import EMPTY_BRANCH, Threads, config, connect_redis, init_saver


class Document(SimpleNamespace):
    def __getitem__(self, name):
        return getattr(self, name)


def test_real_redis_saver_codec_and_branch_selection():
    client = MagicMock(spec=Redis)
    client.zcard.return_value = 0
    checkpoints = MagicMock()
    writes = MagicMock()
    writes.search.return_value.docs = []
    saved = {}

    def load(records, *, keys, ttl):
        assert ttl is None
        record, = records
        saved[keys[0]] = record
        doc = Document(**record)
        setattr(doc, "$.checkpoint", record["checkpoint"])
        setattr(doc, "$.metadata", record["metadata"])
        checkpoints.search.return_value.docs = [doc]

    checkpoints.load.side_effect = load
    client.json.return_value.get.side_effect = saved.get
    with patch("langgraph.checkpoint.redis.SearchIndex.from_dict",
               side_effect=[checkpoints, writes]):
        saver = init_saver(client)
    assert isinstance(saver, RedisSaver)
    checkpoints.create.assert_called_once_with(overwrite=False)
    writes.create.assert_called_once_with(overwrite=False)
    assert checkpoints.search.called and writes.search.called
    cp = empty_checkpoint()
    cp["channel_values"]["messages"] = [
        HumanMessage(id="u1", content="问好"), AIMessage(id="a1", content="你好")]
    saver.put(config("t1", EMPTY_BRANCH), cp, {"source": "loop", "step": 1}, {})
    threads = Threads(client, saver)
    assert threads.messages("t1", cp["id"]) == [
        {"id": "u1", "role": "user", "content": "问好"},
        {"id": "a1", "role": "assistant", "content": "你好"}]
    assert saver.get(config("t1", EMPTY_BRANCH)) is None
    client.get.assert_not_called()  # No fetch of the implicit latest pointer.
    # The mock keeps returning a document even after the delete pipeline.
    # This must not be reported as a successful deletion.
    with pytest.raises(RuntimeError):
        threads.delete("t1")
    client.pipeline.return_value.__enter__.return_value.hdel.assert_not_called()


def test_adapter_endpoints():
    with connect_redis("synthetic") as client:
        options = client.connection_pool.connection_kwargs
        assert (options["host"], options["port"], options["username"]) == (
            "redis", 6379, "default")
        assert options["retry"].get_retries() == 0
    with patch("lam.memory.long_term.Connection.connect") as connect:
        with open_store("synthetic") as store:
            assert isinstance(store, PostgresStore)
            assert store.index_config is None
            assert store.ttl_config is None
        args = connect.call_args.kwargs
        assert (args["host"], args["port"], args["user"], args["dbname"]) == (
            "postgres", 5432, "admin", "awi")
        assert args["autocommit"] is True


@pytest.mark.parametrize("healthy", [True, False])
def test_postgres_setup_and_readback(healthy):
    store = MagicMock(spec=PostgresStore)
    store.get.return_value.value = {"value": "ok" if healthy else "wrong"}
    if healthy:
        init_store(store)
    else:
        with pytest.raises(RuntimeError):
            init_store(store)
    store.setup.assert_called_once()
    store.delete.assert_called_once_with(("awi", "probe"), "ready")
