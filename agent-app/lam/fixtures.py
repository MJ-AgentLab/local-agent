"""Synthetic inputs only. Each negative scenario changes one condition."""
import httpx

from .contract import CATEGORIES, MODEL, expected_request

ORIGIN = "https://lam.invalid"
PATHS = {"health": "/health", "models": "/v1/models", "inference": "/v1/chat/completions"}
STATUS = {
    "bad_request": 400, "unprocessable": 422, "unauthenticated": 401,
    "forbidden": 403, "service_error": 500, "rate_limit": 429, "redirect": 301,
}
SCENARIOS = (
    "success", *list(CATEGORIES.values())[1:], *[s for s in STATUS if s != "service_error"],
    "empty_messages", "wire_drift", "lost_trust", "no_forward", "disconnected",
    "models_timeout", "inference_timeout", "total_timeout", "empty_models",
    "missing_model", "wrong_model", "null_content", "reasoning_only", "no_usage",
    "bool_tokens", "zero_tokens", "bad_finish", "tool_call", "over_limit",
    "at_limit", "agent_missing", "agent_wrong", "agent_tool", "cleanup_failure",
)


def local_request(scenario):
    body = expected_request()
    if scenario == "invalid_request":
        body["stream"] = True
    if scenario == "empty_messages":
        body["messages"] = []
    return body


def response(step, scenario):
    if step == "health":
        if scenario == "unavailable":
            raise httpx.ConnectError("mock")
        return httpx.Response(503 if scenario == "not_ready" else 200)
    if step == "models":
        model = "other" if scenario == "model_mismatch" else MODEL
        data = [] if scenario == "empty_models" else [{"id": model, "object": "model"}]
        return httpx.Response(200, json={"object": "list", "data": data})

    if scenario == "disconnected":
        raise httpx.ReadError("mock")
    if scenario == "execution_error":
        raise RuntimeError("mock")
    if scenario in STATUS:
        return httpx.Response(STATUS[scenario], headers={"Location": ORIGIN + "/other"})

    message = dict(role="assistant", content=" GREEN-BLUE-RED\n")
    choice = dict(index=0, finish_reason="stop", message=message)
    usage = dict(prompt_tokens=50, completion_tokens=6, total_tokens=56)
    body = dict(id="chatcmpl-lam-mock", object="chat.completion", created=1,
                model=MODEL, choices=[choice], usage=usage)
    if scenario == "invalid_response":
        body["choices"] = []
    elif scenario == "missing_model":
        del body["model"]
    elif scenario == "wrong_model":
        body["model"] = "other"
    elif scenario == "null_content":
        message["content"] = None
    elif scenario == "reasoning_only":
        del message["content"]
        message["reasoning"] = "mock"
    elif scenario == "no_usage":
        del body["usage"]
    elif scenario in ("bool_tokens", "zero_tokens", "over_limit", "at_limit"):
        usage["completion_tokens"] = {
            "bool_tokens": True, "zero_tokens": 0, "over_limit": 129, "at_limit": 128
        }[scenario]
    elif scenario == "output_limit":
        choice["finish_reason"] = "length"
    elif scenario == "bad_finish":
        choice["finish_reason"] = "other"
    elif scenario == "tool_call":
        message["tool_calls"] = [{"id": "mock"}]
    elif scenario == "output_mismatch":
        message["content"] = "RED-BLUE-GREEN"
    return httpx.Response(200, json=body)
