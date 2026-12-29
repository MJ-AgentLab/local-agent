"""One synchronous Agent invocation with shared C1 wire and response checks."""
from concurrent.futures import Future
from threading import Thread
from time import monotonic

import httpx

from . import dev, fixtures
from .contract import (
    Failure, check_answer, check_models, check_raw, check_request, check_status,
    load_object, require,
)

LIMITS = {"health": 5, "models": 10, "inference": 60}


def build_agent(client, body, scenario, origin=fixtures.ORIGIN):
    from langchain.agents import create_agent
    from langchain_openai import ChatOpenAI

    extra = {key: body[key] for key in ("max_tokens", "chat_template_kwargs")}
    if scenario == "wire_drift":
        extra["max_completion_tokens"] = 128
    model = ChatOpenAI(
        model=body["model"], temperature=body["temperature"], extra_body=extra,
        api_key="synthetic", base_url=origin + "/v1", max_retries=0,
        streaming=False, disable_streaming=True, use_responses_api=False,
        timeout=LIMITS["inference"], http_client=client, http_socket_options=(),
        # Block construction of the SDK's default asynchronous client.
        async_client=object(),
    )
    return create_agent(model=model, tools=[])


def check_agent(result, scenario):
    from langchain_core.messages import AIMessage

    messages = result.get("messages") if isinstance(result, dict) else None
    require(messages and isinstance(messages[-1], AIMessage))
    last = messages[-1]
    if scenario == "agent_missing":
        last = last.model_copy(update={"content": ""})
    elif scenario == "agent_wrong":
        last = last.model_copy(update={"content": "RED-BLUE-GREEN"})
    elif scenario == "agent_tool":
        last = last.model_copy(update={"tool_calls": [{"id": "mock"}]})
    require(not (last.tool_calls or last.invalid_tool_calls or
                 last.additional_kwargs.get("tool_calls") or last.additional_kwargs.get("function_call")))
    check_answer(last.content)


class Session:
    allow_unknown_usage = False

    def __init__(self, case, scenario):
        self.case = case
        self.scenario = scenario
        self.started = monotonic()
        self.offset = 0
        self.deadline = self.started + 75
        self.stage = "preflight"
        self.failure = None
        self.client = None
        self.local = None
        self.origin = fixtures.ORIGIN

    def now(self):
        return monotonic() + self.offset

    def guard(self):
        require(self.now() < self.deadline, 15)
        require(self.scenario != "unauthorized", 12)
        require(self.scenario != "no_forward", 14)
        require(not (self.scenario == "lost_trust" and self.stage == "models"), 12)

    def transport(self, request):
        # Preserve the first verdict across SDK wrappers such as APIConnectionError.
        if self.failure:
            raise self.failure
        try:
            return self.exchange(request)
        except httpx.TimeoutException:
            self.failure = Failure(15)
        except httpx.TransportError:
            self.failure = Failure(14)
        except Failure as exc:
            self.failure = exc
        except Exception:
            self.failure = Failure(22)
        raise self.failure

    def exchange(self, request):
        name = self.stage
        post = name == "inference"
        require(not self.step["calls"], 11)
        require(request.method == ("POST" if post else "GET"), 11)
        require(str(request.url) == self.origin + fixtures.PATHS[name], 11)
        if post:
            check_request(load_object(request.content, 11))
            self.case["assertions"]["wire"] = "pass"
        else:
            require(not request.content, 11)
        self.guard()
        if self.local is not None:
            response = self.local.send(request)
        else:
            self.step["calls"] = 1
            if self.scenario == {"health": "timeout", "models": "models_timeout",
                                 "inference": "inference_timeout"}[name]:
                self.offset += LIMITS[name]
            self.guard()
            response = fixtures.response(name, self.scenario)
        self.step["http_status"] = response.status_code
        response.read()
        self.guard()
        check_status(name, response.status_code)
        if name == "models":
            check_models(load_object(response.content))
        if post:
            check_raw(load_object(response.content), self.case,
                      allow_unknown_usage=self.allow_unknown_usage)
            self.case["assertions"]["raw"] = "pass"
        return response

    def perform(self):
        self.guard()
        if self.stage != "inference":
            self.client.get(self.origin + fixtures.PATHS[self.stage],
                            timeout=LIMITS[self.stage])
        else:
            from langsmith import tracing_context

            with tracing_context(enabled=False):
                agent = build_agent(self.client, self.body, self.scenario, self.origin)
                result = agent.invoke({"messages": self.body["messages"]})
            require(self.case["assertions"]["raw"] == "pass", 22)
            check_agent(result, self.scenario)
            self.case["assertions"]["agent"] = "pass"
        require(self.step["calls"] == 1, 22)
        self.guard()

    def bounded_step(self, step):
        self.step = step
        self.stage = step["name"]
        start = self.now()
        self.deadline = min(self.started + 75, start + LIMITS[self.stage])
        done = Future()

        def worker():
            try:
                self.perform()
                done.set_result(None)
            except Exception as exc:
                done.set_exception(self.failure or exc)

        try:
            self.guard()
            if self.local is not None:
                dev.arm(self)
                try:
                    self.perform()
                except Exception as exc:
                    raise self.failure or exc
                self.deadline = self.started + 75
                dev.arm(self)
                return
            Thread(target=worker, daemon=True).start()
            done.result(timeout=max(0, self.deadline - self.now()))
            self.guard()
        except TimeoutError:
            raise Failure(15) from None
        finally:
            step["elapsed_ms"] = int((self.now() - start) * 1000)

    def run(self, mode, configured, bound, local_config=None):
        if local_config is not None:
            require(mode == "dev" and self.scenario == "success", 11)
            self.local = dev.LocalTransport(self, local_config)
            self.origin = self.local.origin
        elif mode != "mock":
            raise Failure(12 if configured else 10)
        require(self.scenario in fixtures.SCENARIOS, 11)
        require(self.scenario != "config", 10)
        self.guard()
        require(bound and self.scenario != "binding_mismatch", 21)
        self.body = fixtures.local_request(self.scenario)
        check_request(self.body)
        checks = self.case["assertions"]
        checks["preflight"] = "pass"
        transport = self.local if self.local is not None else httpx.MockTransport(self.transport)
        self.client = httpx.Client(transport=transport,
                                   follow_redirects=False, trust_env=False)
        for step in self.case["steps"]:
            if self.scenario == "total_timeout" and step["name"] == "inference":
                self.offset += 75
            self.bounded_step(step)
            checks[self.stage] = "pass"

    def close(self):
        if self.client is not None:
            self.client.close()
        if self.scenario == "cleanup_failure":
            raise RuntimeError("mock")
