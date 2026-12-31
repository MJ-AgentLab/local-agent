"""Explicit key/value facts only. No vector index, TTL or connection pool."""

from contextlib import contextmanager

from langgraph.store.postgres import PostgresStore
from psycopg import Connection
from psycopg.rows import dict_row

from .short_term import Missing

NAMESPACE = ("awi", "local", "facts")


@contextmanager
def open_store(password: str):
    with Connection.connect(host="postgres", port=5432, dbname="awi", user="admin",
                            password=password, connect_timeout=5, autocommit=True,
                            options="-c statement_timeout=5000", prepare_threshold=0,
                            row_factory=dict_row) as conn:
        yield PostgresStore(conn, index=None)


def init_store(store: PostgresStore):
    store.setup()
    namespace = ("awi", "probe")
    try:
        store.put(namespace, "ready", {"value": "ok"})
        if store.get(namespace, "ready").value != {"value": "ok"}:
            raise RuntimeError
    finally:
        store.delete(namespace, "ready")


class Facts:
    def __init__(self, open_store):
        self.open_store = open_store

    def put(self, key, value):
        with self.open_store() as store:
            store.put(NAMESPACE, key, {"value": value})
        return {"key": key, "value": value}

    def get(self, key):
        with self.open_store() as store:
            item = store.get(NAMESPACE, key)
            if item is None:
                raise Missing
            return {"key": key, "value": item.value["value"]}

    def delete(self, key):
        with self.open_store() as store:
            if store.get(NAMESPACE, key) is None:
                raise Missing
            store.delete(NAMESPACE, key)
