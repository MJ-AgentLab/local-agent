"""Pure C1 checks, shared by transport and Agent verdicts."""
import json

MODEL = "nemotron-3-super"
PROMPT = (
    "Reverse the order of these three labels: RED, BLUE, GREEN. Reply only with the "
    "reversed labels in uppercase, joined by a single hyphen, without spaces or "
    "punctuation other than the hyphens."
)
ANSWER = "GREEN-BLUE-RED"
LIMIT = 128
CATEGORIES = {
    0: "pass", 10: "config", 11: "invalid_request", 12: "unauthorized",
    13: "not_ready", 14: "unavailable", 15: "timeout", 16: "service_error",
    17: "invalid_response", 18: "model_mismatch", 19: "output_mismatch",
    20: "output_limit", 21: "binding_mismatch", 22: "execution_error",
}


class Failure(Exception):
    def __init__(self, code):
        self.code = code
        super().__init__(CATEGORIES[code])


def require(condition, code=17):
    if not condition:
        raise Failure(code)


def load_object(data, code=17):
    def unique(pairs):
        require(len(dict(pairs)) == len(pairs), code)
        return dict(pairs)

    def invalid(_):
        raise Failure(code)

    try:
        value = json.loads(data.decode("utf-8"), parse_constant=invalid,
                           object_pairs_hook=unique)
    except (ValueError, RecursionError):
        raise Failure(code) from None
    require(isinstance(value, dict), code)
    return value


def expected_request():
    return dict(model=MODEL, messages=[dict(role="user", content=PROMPT)],
                stream=False, temperature=0, max_tokens=LIMIT,
                chat_template_kwargs={"enable_thinking": False})


def check_request(body):
    require(body == expected_request(), 11)
    # Python equates False, 0 and 0.0. C1 distinguishes JSON types.
    require(body["stream"] is False and type(body["temperature"]) in (int, float)
            and type(body["max_tokens"]) is int
            and body["chat_template_kwargs"]["enable_thinking"] is False, 11)


def check_status(step, status):
    if status == 200:
        return
    if status in (400, 422):
        raise Failure(11)
    if status in (401, 403):
        raise Failure(12)
    raise Failure(13 if step == "health" and status == 503 else 16)


def nonempty(value):
    return isinstance(value, str) and bool(value.strip())


def check_models(body):
    data = body.get("data")
    require("error" not in body and isinstance(data, list) and data)
    require(all(isinstance(item, dict) and nonempty(item.get("id")) for item in data))
    require(any(item["id"] == MODEL for item in data), 18)


def check_answer(content):
    require(isinstance(content, str))
    text = content.strip(" \t\r\n")
    require(text)
    require(text == ANSWER, 19)
    return text


def check_raw(body, case, *, allow_unknown_usage=False):
    require("error" not in body)
    model = body.get("model")
    require(nonempty(model))
    case["actual_model"] = model if model == MODEL else "other"
    require(model == MODEL, 18)
    choices = body.get("choices")
    require(isinstance(choices, list) and len(choices) == 1 and isinstance(choices[0], dict))
    choice = choices[0]
    reason = choice.get("finish_reason")
    usage = body.get("usage")
    count = usage.get("completion_tokens") if isinstance(usage, dict) else None
    if reason in ("stop", "length"):
        case["finish_reason"] = reason
    if type(count) is int:
        case["completion_tokens"] = count
    require(reason != "length" and not (type(count) is int and count > LIMIT), 20)
    unknown = allow_unknown_usage and (
        "usage" not in body or isinstance(usage, dict) and "completion_tokens" not in usage
    )
    require(reason == "stop" and (unknown or type(count) is int and count >= 1))
    msg = choice.get("message")
    require(isinstance(msg, dict) and msg.get("role") == "assistant")
    require(msg.get("tool_calls") in (None, []) and not msg.get("function_call"))
    case["answer_summary"] = check_answer(msg.get("content"))
