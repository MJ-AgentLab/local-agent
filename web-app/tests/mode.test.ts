import assert from "node:assert/strict";
import { test } from "node:test";
import { JSDOM } from "jsdom";
import { POST } from "../src/app/api/copilotkit/[[...path]]/route";
import { GET } from "../src/app/api/awi/[...path]/route";
import fixture from "./awi-v1.json" with { type: "json" };

const [input, events] = fixture;
const origin = "http://localhost:3000";
const route = "/api/copilotkit/agent/awi/run";
const changed = { code: "MODE_CHANGED", message: "对话模式已变更，请刷新页面后再发送" };
const service = "http://agent:8000/v1/";

function request(...values: string[]) {
  const headers = new Headers({ host: "localhost:3000", origin, "content-type": "application/json" });
  for (const value of values) headers.append("X-AWI-Mode", value);
  return new Request(origin + route, { method: "POST", headers, body: JSON.stringify(input) });
}

test("legacy missing header means mock only; reject mismatches, invalid and duplicate modes before Agent", async () => {
  let calls = 0;
  globalThis.fetch = async () => { calls++; throw new Error("unexpected Agent call"); };
  for (const [web, values] of [
    ["live", []], ["live", ["mock"]], ["mock", ["live"]], ["mock", [""]],
    ["live", ["LIVE"]], ["live", ["live", "live"]], ["mock", ["mock", "live"]],
  ] as const) {
    process.env.AWI_MODE = web;
    const response = await POST(request(...values));
    assert.equal(response.status, 412);
    assert.deepEqual(await response.json(), changed);
  }
  assert.equal(calls, 0);
});

test("matching modes and legacy mock preserve the AG-UI request and stream", async () => {
  const stream = (events as unknown[]).map(e => "data: " + JSON.stringify(e) + "\n\n").join("");
  for (const mode of [undefined, "mock", "live"]) {
    if (mode) process.env.AWI_MODE = mode;
    else delete process.env.AWI_MODE;
    let calls = 0;
    globalThis.fetch = async (url, init) => {
      calls++;
      assert.equal(url, service + "chat");
      assert.equal(new Headers(init?.headers).get("X-AWI-Mode"), mode ?? "mock");
      assert.deepEqual(JSON.parse(String(init?.body)), input);
      return new Response(stream, { headers: { "Content-Type": "text/event-stream" } });
    };
    const response = await POST(mode ? request(mode) : request());
    assert.equal(response.status, 200);
    const frames = (await response.text()).trimEnd().split("\n\n");
    assert.deepEqual(frames.map(frame => {
      assert.match(frame, /^data: [^\r\n]+$/);
      return JSON.parse(frame.slice(6));
    }), events);
    assert.equal(calls, 1);
  }
});

test("management ignores and does not forward the mode header", async () => {
  process.env.AWI_MODE = "live";
  globalThis.fetch = async (url, init) => {
    assert.equal(url, service + "threads");
    assert.equal(new Headers(init?.headers).has("X-AWI-Mode"), false);
    return Response.json({ threads: [] });
  };
  const response = await GET(new Request(origin + "/api/awi/threads", {
    headers: { host: "localhost:3000", "X-AWI-Mode": "mock" },
  }));
  assert.equal(response.status, 200);
});

test("stale pages in both directions and Agent 412 prompt refresh without replay", async () => {
  const { window } = new JSDOM('<div id="root"></div>', { url: origin });
  const { document } = window;
  Object.assign(globalThis, { window, document, HTMLElement: window.HTMLElement, IS_REACT_ACT_ENVIRONMENT: true });
  const { act } = await import("react");
  const { createRoot } = await import("react-dom/client");
  const { default: Page } = await import("../src/app/page");
  for (const [seen, web] of [["mock", "live"], ["live", "mock"], ["live", "live"]]) {
    const root = createRoot(document.querySelector("#root")!);
    const calls: string[] = [];
    let status = 0;
    globalThis.fetch = async (url, init) => {
      const headers = new Headers(init?.headers);
      if (url === "/api/awi/threads" && init?.method === "GET") {
        return Response.json({ threads: [{ threadId: "t1" }] });
      }
      if (url === "/api/awi/threads/t1" && init?.method === "GET") {
        return Response.json({ threadId: "t1", messages: [] });
      }
      if (url === route) {
        calls.push("browser:" + headers.get("X-AWI-Mode"));
        headers.set("host", "localhost:3000");
        headers.set("origin", origin);
        const response = await POST(new Request(origin + route, { ...init, headers }));
        status = response.status;
        assert.deepEqual(await response.clone().json(), changed);
        return response;
      }
      if (url === service + "chat") {
        calls.push("agent:" + headers.get("X-AWI-Mode"));
        return Response.json({ message: "private" }, { status: 412 });
      }
      calls.push("unexpected");
      throw new Error("unexpected fetch");
    };
    try {
      process.env.AWI_MODE = seen;
      const page = Page();
      process.env.AWI_MODE = web;
      await act(async () => root.render(page));
      const editor = document.querySelector<HTMLTextAreaElement>('textarea[aria-label="消息"]')!;
      const send = document.querySelector<HTMLButtonElement>(".send")!;
      await act(async () => {
        Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, "value")!.set!.call(editor, "问好");
        editor.dispatchEvent(new window.Event("input", { bubbles: true }));
      });
      await act(async () => send.click());
      assert.equal(status, 412);
      assert.equal(document.querySelector('[role="alert"]')?.textContent, changed.message);
      assert.equal(editor.value, "问好");
      assert.equal(send.disabled, true);
      await act(async () => send.click());
      assert.deepEqual(calls, seen === web ? ["browser:live", "agent:live"] : ["browser:" + seen]);
    } finally {
      await act(async () => root.unmount());
    }
  }
  window.close();
});
