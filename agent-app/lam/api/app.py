"""Internal single-worker service. Default to the deterministic offline source."""

import json
from contextlib import ExitStack, asynccontextmanager, contextmanager
from pathlib import Path
from threading import Lock
from time import monotonic
from uuid import uuid4

import anyio
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect

from ..agent.context import OverBudget
from ..agent.live import Gateway, configured_gateway
from ..agent.model import synthetic
from ..memory.long_term import Facts, init_store, open_store
from ..memory.short_term import Duplicate, Missing, Threads, connect_redis, init_saver
from .chat import ID, KEY, ChatStream, InvalidInput, prepare, require, text

TOTAL_SECONDS = 75


def secret(name):
    value = (Path("/run/secrets") / name).read_text(encoding="utf-8").rstrip("\r\n")
    if not value.strip():
        raise RuntimeError
    return value


@contextmanager
def storage():
    redis_password = secret("redis_password")
    postgres_password = secret("postgres_password")
    with connect_redis(redis_password) as client:
        threads = Threads(client, init_saver(client))
        with open_store(postgres_password) as store:
            init_store(store)
        yield threads, Facts(lambda: open_store(postgres_password))


def error(status, code, message):
    return JSONResponse({"code": code, "message": message}, status_code=status)


def unavailable():
    return error(503, "UNAVAILABLE", "服务暂不可用")


class Admission:
    def __init__(self, app):
        self.app = app
        self.lock = Lock()

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        scope.setdefault("state", {})["deadline"] = monotonic() + TOTAL_SECONDS
        if not scope["app"].state.ready:
            return await unavailable()(scope, receive, send)
        # A long generation must not starve the read-only dependency probe.
        if scope["method"] == "GET" and scope["path"] == "/healthz":
            return await self.app(scope, receive, send)
        if not self.lock.acquire(blocking=False):
            return await error(409, "BUSY", "请求处理中")(scope, receive, send)
        try:
            await self.app(scope, receive, send)
        finally:
            self.lock.release()


def unique_object(items):
    obj = dict(items)
    require(len(obj) == len(items))
    return obj


async def read_body(request: Request):
    require(not request.query_params)
    raw = await request.body()
    if request.method not in ("PUT", "POST"):
        require(not raw)
        return None
    media = request.headers.get("content-type", "").lower().replace(" ", "")
    require(media in ("application/json", "application/json;charset=utf-8"))
    try:
        body = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object)
    except (ValueError, RecursionError):
        raise InvalidInput from None
    require(isinstance(body, dict))
    return body


def create_app(*, resources=storage, source=None, new_id=lambda: uuid4().hex):
    @asynccontextmanager
    async def lifespan(app):
        app.state.ready = False
        app.state.source = source if source is not None else (configured_gateway() or synthetic)
        with ExitStack() as stack:
            try:
                app.state.threads, app.state.facts = stack.enter_context(resources())
                app.state.ready = True
            except Exception:
                # Never expose connection details, even in a startup traceback.
                pass
            try:
                yield
            finally:
                app.state.ready = False

    api = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None,
                  redirect_slashes=False)
    api.state.ready = False
    api.add_middleware(Admission)

    async def dispatch(request, operation):
        try:
            with anyio.fail_after(max(0, request.state.deadline - monotonic())):
                data = await read_body(request)
                return await run_in_threadpool(operation, data)
        except InvalidInput:
            return error(400, "INVALID_INPUT", "请求格式错误")
        except Missing:
            return error(404, "NOT_FOUND", "未找到会话或事实")
        except Duplicate:
            return error(409, "DUPLICATE", "请求或消息已使用")
        except OverBudget:
            return error(413, "TOO_LARGE", "内容超出限制")
        except ClientDisconnect:
            raise
        except Exception:
            return unavailable()

    @api.get("/healthz")
    async def health(request: Request):
        def check(_):
            if not api.state.threads.client.ping():
                return unavailable()
            with api.state.facts.open_store() as store:
                store.get(("awi", "probe"), "ready")
            return {"status": "ok"}

        return await dispatch(request, check)

    @api.post("/v1/threads", status_code=201)
    async def create_thread(request: Request):
        def create(data):
            require(data == {})
            return {"threadId": api.state.threads.create()}

        return await dispatch(request, create)

    @api.get("/v1/threads")
    async def list_threads(request: Request):
        return await dispatch(request, lambda _: {
            "threads": [{"threadId": tid} for tid in api.state.threads.ids()]})

    @api.api_route("/v1/threads/{thread_id}", methods=["GET", "DELETE"])
    async def thread(request: Request, thread_id: str):
        def operate(_):
            require(ID.fullmatch(thread_id))
            if request.method == "DELETE":
                api.state.threads.delete(thread_id)
                return Response(status_code=204)
            _, messages = api.state.threads.read(thread_id)
            return {"threadId": thread_id, "messages": messages}

        return await dispatch(request, operate)

    @api.api_route("/v1/memories/{key}", methods=["GET", "PUT", "DELETE"])
    async def memory(request: Request, key: str):
        def operate(data):
            require(KEY.fullmatch(key))
            if request.method == "DELETE":
                api.state.facts.delete(key)
                return Response(status_code=204)
            if request.method == "GET":
                return api.state.facts.get(key)
            require(data.keys() == {"value"})
            if len(text(data["value"])) > 512:
                raise OverBudget
            return api.state.facts.put(key, data["value"])

        return await dispatch(request, operate)

    @api.post("/v1/chat")
    async def chat(request: Request):
        source = api.state.source
        expected = "live" if isinstance(source, Gateway) else "mock"
        modes = request.headers.getlist("x-awi-mode") or ["mock"]
        if modes != [expected]:
            return error(412, "MODE_CHANGED", "对话模式已变更，请刷新页面后再发送")

        def start(data):
            return ChatStream(prepare(data, api.state.threads, api.state.facts,
                                      source, new_id(), request.state.deadline))

        return await dispatch(request, start)

    return api


app = create_app()
