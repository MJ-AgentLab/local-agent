"""Project complete turns and measure the exact model request in UTF-8."""

import json

MAX_BYTES = 16_384
MAX_TOKENS = 128
MODEL = "awi-offline"


class OverBudget(Exception):
    pass


def serialize(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def project(messages: list[dict], fact: dict | None, model: str | None = None) -> bytes:
    """Keep the largest suffix of whole turns. Message ids stay on the server."""
    def visible(message):
        return {"role": message["role"], "content": message["content"]}

    current = visible(messages[-1])
    body = {"model": model if model is not None else MODEL, "stream": True}
    if model is None:
        body["max_tokens"] = MAX_TOKENS
    body["messages"] = [current]
    if fact is not None:
        if model is None:
            body["fact"] = fact  # Preserve the offline fixture.
        else:
            # Keep the data and the question in one user turn, outside graph state.
            current["content"] = serialize({"memory": fact, "text": current["content"]}).decode()
    remaining = MAX_BYTES - len(serialize(body))
    if remaining < 0:
        raise OverBudget

    start = len(messages) - 1
    while start >= 2:
        pair = messages[start - 2:start]
        # One comma per prepended element of the nonempty JSON array.
        cost = sum(len(serialize(visible(m))) + 1 for m in pair)
        if cost > remaining:
            break
        remaining -= cost
        start -= 2
    body["messages"] = [visible(m) for m in messages[start:-1]] + [current]
    wire = serialize(body)
    if len(wire) > MAX_BYTES:
        raise OverBudget
    return wire
