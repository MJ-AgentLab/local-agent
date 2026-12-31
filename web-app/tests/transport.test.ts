import assert from "node:assert/strict";
import { test } from "node:test";
import { POST } from "../src/app/api/copilotkit/[[...path]]/route";
import { GET, PUT, DELETE, POST as create } from "../src/app/api/awi/[...path]/route";
import { converse } from "../src/runtime/client";
import { input } from "../src/runtime/contract";
import fixture from "./awi-v1.json" with { type: "json" };

const [success, answer, timeout, partial] = fixture;
const good = input.parse(success);
const bad = input.parse(timeout);
const events = answer as unknown[];
const delta = (text: string) => ({ type: "TEXT_MESSAGE_CONTENT", messageId: "a1", delta: text });
const truncated = { type: "RUN_ERROR", code: "TRUNCATED", message: "回复因长度限制截断" };
const origin = "http://localhost:3000";
const run = "/api/copilotkit/agent/awi/run";
const service = "http://agent:8000/v1/";
const headers = { host: "localhost:3000", origin, "content-type": "application/json" };

function request(path: string, body?: unknown, method = "POST", extra = {}) {
  return new Request(origin + path, { method, headers: { ...headers, ...extra }, body: JSON.stringify(body) });
}

const encode = (items: readonly unknown[]) => new TextEncoder().encode(
  items.map(e => "data: " + JSON.stringify(e) + "\n\n").join(""));
function sse(body: BodyInit) {
  return new Response(body, { headers: { "Content-Type": "text/event-stream" } });
}

function bridge(expected: unknown, reply: Response) {
  const calls: string[] = [];
  globalThis.fetch = async (url, init) => {
    calls.push(String(url));
    if (url === run) {
      return POST(new Request(origin + run, { ...init, headers: { ...headers, authorization: "test", cookie: "test" } }));
    }
    assert.equal(url, service + "chat");
    assert.equal(init?.method, "POST");
    assert.equal(init.redirect, "error");
    assert.equal(new Headers(init.headers).has("authorization"), false);
    assert.equal(new Headers(init.headers).has("cookie"), false);
    assert.deepEqual(JSON.parse(String(init.body)), expected);
    return reply;
  };
  return calls;
}

test("React proxy → Runtime → awi HttpAgent forwards UTF-8 deltas before completion", { timeout: 5000 }, async () => {
  let source!: ReadableStreamDefaultController<Uint8Array>;
  const calls = bridge(success, sse(new ReadableStream({ start(c) { source = c; } })));
  const first = Promise.withResolvers<void>();
  const second = Promise.withResolvers<void>();
  const seen: string[] = [];
  const pending = converse(good, new AbortController().signal, value => {
    seen.push(value);
    if (seen.length === 1) first.resolve();
    if (seen.length === 2) second.resolve();
  });
  const bytes = encode(events.slice(0, 3));
  for (const byte of bytes) source.enqueue(Uint8Array.of(byte));
  await first.promise;
  assert.deepEqual(seen, ["你"]);
  source.enqueue(encode(events.slice(3, 4)));
  await second.promise;
  assert.deepEqual(seen, ["你", "你好"]);
  source.enqueue(encode(events.slice(4)));
  source.close();
  assert.deepEqual(await pending, { id: "a1", role: "assistant", content: "你好" });
  assert.deepEqual(calls, [run, service + "chat"]);
});

test("a long reply keeps whitespace verbatim across both SDKs without an aggregate frame limit", async () => {
  const block = "a".repeat(64 * 1024);
  const parts = ["\n", " \t", "首行\r\n", ...Array(161).fill(block), "\n末行", "  ", "\n", "\n"];
  const wire = encode([...events.slice(0, 2), ...parts.map(delta), ...events.slice(-2)]);
  const calls = bridge(good, sse(wire));
  let updates = 0;
  const result = await converse(good, new AbortController().signal, () => { updates++; });
  assert.equal(updates, parts.length);
  assert.ok(result.content.length > 10 * 1024 * 1024 && result.content === parts.join(""));
  assert.deepEqual(calls, [run, service + "chat"]);
});

test("length delivers every delta then exactly TRUNCATED, without END, FINISHED or retries", async () => {
  const parts = ["\n", "  第一行\n", "\t第二行  ", "\n"];
  const list = [...events.slice(0, 2), ...parts.map(delta), truncated];
  bridge(good, sse(encode(list)));
  const raw = await (await POST(request(run, good))).text();
  assert.deepEqual(raw.split("\n\n").slice(0, -1).map(line => JSON.parse(line.slice(6))), list);
  const calls = bridge(good, sse(encode(list)));
  const seen: string[] = [];
  await assert.rejects(converse(good, new AbortController().signal, text => seen.push(text)),
    { code: truncated.code, message: truncated.message });
  assert.deepEqual(seen, parts.map((_, i) => parts.slice(0, i + 1).join("")));
  assert.deepEqual(calls, [run, service + "chat"]);
});

test("a connection lost after the length frame but before EOF is not truncation", async () => {
  let sent = false;
  const calls = bridge(good, sse(new ReadableStream({
    pull(controller) {
      if (sent) return controller.error(new Error("socket closed"));
      controller.enqueue(encode([...events.slice(0, 4), truncated]));
      sent = true;
    },
  }, { highWaterMark: 0 })));
  let visible = "";
  await assert.rejects(converse(good, new AbortController().signal, text => { visible = text; }),
    { code: "DISCONNECTED" });
  assert.equal(visible, "你好");
  assert.deepEqual(calls, [run, service + "chat"]);
});

test("an unterminated oversized record is rejected without waiting for EOF", async () => {
  let cancelled = false;
  bridge(good, sse(new ReadableStream({
    start(c) { c.enqueue(new Uint8Array(10 * 1024 * 1024 + 1).fill(97)); },
    cancel() { cancelled = true; },
  })));
  await assert.rejects(converse(good, new AbortController().signal, () => {}), { code: "INVALID_EVENT" });
  assert.equal(cancelled, true);
});

test("TIMEOUT leaves only a transient delta, next request starts clean and selects one fact", async () => {
  const calls = bridge(timeout, sse(encode(partial as unknown[])));
  const seen: string[] = [];
  await assert.rejects(converse(bad, new AbortController().signal, text => seen.push(text)), { code: "TIMEOUT" });
  assert.deepEqual(seen, ["你"]);
  assert.equal(calls.length, 2);
  const next = { ...good, forwardedProps: { memoryKey: "language" } };
  const after = bridge(next, sse(encode(events)));
  assert.equal((await converse(next, new AbortController().signal, () => {})).content, "你好");
  assert.equal(after.length, 2);
});

for (const [name, list, code] of [
  ["missing terminal", events.slice(0, -1), "DISCONNECTED"],
  ["blank success", [...events.slice(0, 2), delta("\n"), delta("\t "), ...events.slice(-2)], "INVALID_EVENT"],
  ["blank truncation", [...events.slice(0, 2), delta(" \n"), truncated], "INVALID_EVENT"],
  ["truncated without content", [...events.slice(0, 2), truncated], "INVALID_EVENT"],
  ["truncated after END", [...events.slice(0, -1), truncated], "INVALID_EVENT"],
  ["another terminal after truncation", [...events.slice(0, 3), truncated, events.at(-1)], "INVALID_EVENT"],
  ["wrong truncation reason", [...events.slice(0, 3), { ...truncated, message: "EOF" }], "INVALID_EVENT"],
  ["wrong id", events.with(3, { type: "TEXT_MESSAGE_CONTENT", messageId: "x", delta: "好" }), "INVALID_EVENT"],
  ["wrong run", events.with(5, { type: "RUN_FINISHED", runId: "x", threadId: "t1" }), "INVALID_EVENT"],
  ["out of order", events.toReversed(), "INVALID_EVENT"],
  ["double finish", [...events, events.at(-1)], "INVALID_EVENT"],
  ["finish after failure", [...events.slice(0, -1), (partial as unknown[]).at(-1), events.at(-1)], "INVALID_EVENT"],
  ["failed persistence", events.with(5, { type: "RUN_ERROR", code: "STORE_ERROR", message: "private" }), "STORE_ERROR"],
] as const) {
  test(name, async () => {
    const calls = bridge(success, sse(encode(list)));
    await assert.rejects(converse(good, new AbortController().signal, () => {}), { code });
    assert.equal(calls.length, 2);
  });
}

test("busy stays HTTP 409 and does not leak the upstream message", async () => {
  const calls = bridge(success, Response.json({ code: "BUSY", message: "private" }, { status: 409 }));
  const response = await POST(request(run, success));
  assert.equal(response.status, 409);
  assert.deepEqual(await response.json(), { code: "BUSY", message: "请求处理中，请稍后再试" });
  assert.deepEqual(calls, [service + "chat"]);
});

test("pre-stream failures reach the client without disclosing details or retrying", async () => {
  for (const [status, code] of [
    [400, "INVALID_REQUEST"], [404, "NOT_FOUND"], [409, "BUSY"], [413, "TOO_LARGE"], [503, "UNAVAILABLE"],
  ] as const) {
    const calls = bridge(good, Response.json({ code, message: "private" }, { status }));
    await assert.rejects(converse(good, new AbortController().signal, () => {}), { code });
    assert.deepEqual(calls, [run, service + "chat"]);
  }
});

test("an already cancelled request cannot start a run", async () => {
  const calls = bridge(good, sse(encode(events)));
  const stopped = new Request(request(run, good), { signal: AbortSignal.abort() });
  assert.equal((await POST(stopped)).status, 503);
  assert.equal(calls.length, 0);
});

test("slow consumer controls upstream reads and disconnect releases an idle stream", async () => {
  let reads = 0;
  let cancelled = false;
  const controller = new AbortController();
  const frames = [...events.slice(0, 2), ...Array(200).fill(delta("正文")), ...events.slice(-2)];
  bridge(good, sse(new ReadableStream({
    pull(c) {
      c.enqueue(encode([frames[reads++]]));
      if (reads === frames.length) c.close();
    },
    cancel() { cancelled = true; },
  }, { highWaterMark: 0 })));
  const response = await POST(new Request(request(run, good), { signal: controller.signal }));
  const reader = response.body!.getReader();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(reads, 0);
  for (let i = 1; i <= 3; i++) {
    assert.equal((await reader.read()).done, false);
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(reads, i);
  }
  controller.abort();
  assert.equal((await reader.read()).done, true);
  assert.equal(cancelled, true);
  assert.equal(reads, 3);
});

test("cancelling an active response aborts the upstream", async () => {
  let signal: AbortSignal | undefined;
  globalThis.fetch = async (_, init) => {
    signal = init?.signal ?? undefined;
    return sse(new ReadableStream({ start(c) {
      c.enqueue(encode(events.slice(0, 3)));
      signal?.addEventListener("abort", () => c.error(new Error("closed")));
    } }));
  };
  const res = await POST(request(run, good));
  const reader = res.body!.getReader();
  await reader.read();
  await reader.cancel();
  assert.equal(signal?.aborted, true);
});

test("reject foreign origins, target changes, fake history, tools and unlisted routes without fetch", async () => {
  let called = false;
  globalThis.fetch = async () => { called = true; throw Error(); };
  assert.equal((await POST(request(run, good, "POST", { host: "other" }))).status, 403);
  assert.equal((await POST(request(run, good, "POST", { origin: "https://other" }))).status, 403);
  assert.equal((await POST(request(run + "?url=other", good))).status, 400);
  assert.equal((await POST(request(run.replace("awi","other"), good))).status, 404);
  for (const patch of [
    { messages: [{ role: "system", content: "x", id: "s" }, ...good.messages] },
    { forwardedProps: { url: "other" } }, { forwardedProps: { memoryKey: "UPPER" } },
    { context: ["x"] }, { tools: [{}] }, { state: { x: 1 } }, { threadId: "../" },
  ]) assert.equal((await POST(request(run, { ...good, ...patch }))).status, 400);
  assert.equal((await create(request("/api/awi/chat", good))).status, 404);
  assert.equal((await GET(request("/api/awi/threads/t1/extra", undefined, "GET"))).status, 404);
  const path = "/api/awi/memories/language";
  for (const body of [{ value: "x", namespace: "other" }, { value: 42 }, { value: " " }]) {
    assert.equal((await PUT(request(path, body, "PUT"))).status, 400);
  }
  process.env.AWI_AGENT_URL = "http://other";
  try {
    assert.equal((await POST(request(run, good))).status, 503);
  } finally { process.env.AWI_AGENT_URL = "http://agent:8000"; }
  assert.equal(called, false);
});

test("fact PUT accepts 512 UTF-8 bytes, rejects 513 with 413 and malformed data with 400", async () => {
  const path = "/api/awi/memories/language";
  const limit = "中".repeat(170) + "ab";
  const over = "中".repeat(171);
  assert.equal(Buffer.byteLength(limit), 512);
  assert.equal(Buffer.byteLength(over), 513);
  let calls = 0;
  globalThis.fetch = async (url, init) => {
    calls++;
    assert.equal(url, service + "memories/language");
    assert.equal(init?.body, JSON.stringify({ value: limit }));
    return Response.json({ key: "language", value: limit });
  };
  assert.equal((await PUT(request(path, { value: limit }, "PUT"))).status, 200);
  const excess = await PUT(request(path, { value: over }, "PUT"));
  assert.equal(excess.status, 413);
  assert.equal((await excess.json()).code, "TOO_LARGE");
  for (const body of [{ value: over, namespace: "other" }, { value: " ".repeat(513) }, { value: over + "\ud800" }]) {
    const invalid = await PUT(request(path, body, "PUT"));
    assert.equal(invalid.status, 400);
    assert.equal((await invalid.json()).code, "INVALID_REQUEST");
  }
  assert.equal(calls, 1);
});

test("only an empty DELETE stream may pass to the agent", async () => {
  let calls = 0;
  globalThis.fetch = async () => { calls++; return new Response(null, { status: 204 }); };
  const remove = (body: string) => DELETE(new Request(origin + "/api/awi/threads/t1", {
    headers, method: "DELETE", body,
  }));
  assert.equal((await remove("")).status, 204);
  assert.equal((await remove("{}")).status, 400);
  assert.equal(calls, 1);
});

test("management allowlist preserves paths, content and status without browser headers", async () => {
  const t = { threadId: "t1" };
  const value = "中".repeat(170) + "ab";
  const fact = { key: "language", value };
  for (const [route, method, path, body, status, result] of [
    [create, "POST", "threads", {}, 201, t],
    [GET, "GET", "threads", undefined, 200, { threads: [t] }],
    [GET, "GET", "threads/t1", undefined, 200, { ...t, messages: [] }],
    [PUT, "PUT", "memories/language", { value }, 200, fact],
    [GET, "GET", "memories/language", undefined, 200, fact],
    [DELETE, "DELETE", "memories/language", undefined, 204, undefined],
    [DELETE, "DELETE", "threads/t1", undefined, 204, undefined],
  ] as const) {
    globalThis.fetch = async (url, init) => {
      assert.equal(url, service + path);
      assert.equal(init?.method, method);
      assert.equal(init.body, JSON.stringify(body));
      assert.equal(new Headers(init.headers).has("authorization"), false);
      return result ? Response.json(result, { status }) : new Response(null, { status });
    };
    const response = await route(request("/api/awi/" + path, body, method, { authorization: "test" }));
    assert.equal(response.status, status);
    if (result) assert.deepEqual(await response.json(), result);
  }
});
