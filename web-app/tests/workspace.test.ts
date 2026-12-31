import assert from "node:assert/strict";
import { test } from "node:test";
import { JSDOM } from "jsdom";
import type { Input } from "../src/runtime/contract";

test("page streams one turn, switches sessions, selects facts and reconciles interrupted runs", async t => {
  const { window } = new JSDOM('<div id="root"></div>', { url: "http://localhost:3000" });
  const { document } = window;
  Object.assign(globalThis, {
    window, document, HTMLElement: window.HTMLElement, IS_REACT_ACT_ENVIRONMENT: true,
  });
  window.confirm = () => true;
  const { act, createElement } = await import("react");
  const { createRoot } = await import("react-dom/client");
  const { default: Page } = await import("../src/app/page");
  const { POST } = await import("../src/app/api/copilotkit/[[...path]]/route");
  const root = createRoot(document.querySelector("#root")!);
  const calls: string[] = [];
  const prompts: Input[] = [];
  let source!: ReadableStreamDefaultController<Uint8Array>;
  let upstream: AbortSignal | null | undefined;
  let counter = 0;
  let historyReply: () => Response;
  const origin = "http://localhost:3000";
  const saved = { key: "language", value: "中文" };
  globalThis.fetch = async (url, init) => {
    const path = String(url);
    const method = init?.method;
    const key = method + " " + path;
    calls.push(key);
    if (path === "/api/copilotkit/agent/awi/run") return POST(new Request(origin + path, {
      ...init, headers: { host: "localhost:3000", origin, "content-type": "application/json" },
    }));
    if (path === "http://agent:8000/v1/chat") {
      upstream = init?.signal;
      prompts.push(JSON.parse(String(init?.body)));
      return new Response(new ReadableStream({ start(c) { source = c; } }), {
        headers: { "Content-Type": "text/event-stream" },
      });
    }
    if (key === "GET /api/awi/threads") return Response.json({ threads: [] });
    if (key === "POST /api/awi/threads") return Response.json({ threadId: "t" + ++counter }, { status: 201 });
    if (key === "GET /api/awi/threads/t1") return Response.json({ threadId: "t1", messages: [
      prompts[0].messages[0], { role: "assistant", id: "a1", content: "你好" },
    ] });
    if (key === "GET /api/awi/threads/t2") return Response.json({ threadId: "t2", messages: [] });
    if (key === "GET /api/awi/threads/t" + counter) return historyReply();
    if (key === "PUT /api/awi/memories/language") {
      assert.equal(init?.body, JSON.stringify({ value: "中文" }));
      return Response.json(saved);
    }
    if (key === "GET /api/awi/memories/language") return Response.json(saved);
    if (method === "DELETE") return new Response(null, { status: 204 });
    throw new Error("Unexpected request");
  };
  const get = (selector: string) => {
    const item = document.querySelector<HTMLElement>(selector);
    assert.ok(item, selector);
    return item;
  };
  const click = async (selector: string) => act(async () => { get(selector).click(); });
  const fill = async (selector: string, value: string) => act(async () => {
    const element = get(selector);
    Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, "value")!.set!.call(element, value);
    element.dispatchEvent(new window.Event("input", { bubbles: true }));
  });
  const emit = async (event: object, end = false) => act(async () => {
    source.enqueue(new TextEncoder().encode("data: " + JSON.stringify(event) + "\n\n"));
    if (end) source.close();
  });
  const prompt = 'textarea[aria-label="消息"]';
  try {
    await act(async () => root.render(createElement(Page)));
    assert.deepEqual(calls, ["GET /api/awi/threads"]);
    await fill("#value", "中文");
    await click(".facts .row .outline");
    await click(".key .outline");
    await click(".check input");
    await fill(prompt, "问好");
    await act(async () => { get(".send").click(); get(".send").click(); });
    assert.equal(prompts.length, 1);
    const { threadId, runId } = prompts[0];
    assert.deepEqual(prompts[0].forwardedProps, { memoryKey: "language" });
    assert.equal((get(".primary") as HTMLButtonElement).disabled, true);
    await emit({ type: "RUN_STARTED", threadId, runId });
    await emit({ type: "TEXT_MESSAGE_START", messageId: "a1", role: "assistant" });
    await emit({ type: "TEXT_MESSAGE_CONTENT", messageId: "a1", delta: "你" });
    assert.equal(get(".assistant").textContent, "你");
    await emit({ type: "TEXT_MESSAGE_CONTENT", messageId: "a1", delta: "好" });
    assert.equal(get(".assistant").textContent, "你好");
    assert.ok(get(".cursor"));
    await emit({ type: "TEXT_MESSAGE_END", messageId: "a1" });
    await emit({ type: "RUN_FINISHED", threadId, runId }, true);
    assert.equal(document.querySelector(".cursor"), null);
    await click(".primary");
    assert.equal(document.querySelector("article"), null);
    await fill(prompt, "新问题");
    await click(".send");
    assert.equal(prompts[1].threadId, "t2");
    assert.notEqual(prompts[1].runId, runId);
    assert.deepEqual(prompts[1].forwardedProps, {});
    assert.equal(prompts[1].messages.length, 1);
    await emit({ type: "RUN_STARTED", threadId: "t2", runId: prompts[1].runId });
    await emit({ type: "RUN_ERROR", code: "TIMEOUT", message: "test" }, true);
    assert.equal(calls.at(-1), "GET /api/awi/threads/t2");
    assert.match(get('[role="alert"]').textContent!, /超时/);
    assert.ok(get(".warning"));
    await click("nav button:last-child");
    assert.equal(get(".assistant").textContent, "你好");
    await click(".facts .danger");
    await click("header .danger");
    assert.ok(calls.includes("DELETE /api/awi/memories/language"));
    assert.ok(calls.includes("DELETE /api/awi/threads/t1"));
    assert.equal(get("h1").textContent, "会话 t3");
    assert.equal(prompts.length, 2);
    for (const [code, outcome] of [
      ["STORE_ERROR", "saved"], ["STORE_ERROR", "absent"], ["STORE_ERROR", "busy"],
      ["TIMEOUT", "saved"], ["UNAVAILABLE", "saved"], ["DISCONNECTED", "saved"],
    ]) {
      await t.test(code + " / " + outcome, async () => {
        await click(".primary");
        const before = calls.length;
        const count = prompts.length;
        await fill(prompt, "检查保存状态");
        await click(".send");
        const { threadId, runId, messages } = prompts.at(-1)!;
        const read = "GET /api/awi/threads/" + threadId;
        const committed = () => Response.json({ threadId, messages: [
          messages[0], { role: "assistant", id: "complete", content: "权威历史中的完整回复" },
        ] });
        historyReply = outcome === "busy" ? () => Response.json({ code: "BUSY" }, { status: 409 })
          : outcome === "absent" ? () => Response.json({ threadId, messages: [] }) : committed;
        await emit({ type: "RUN_STARTED", threadId, runId });
        await emit({ type: "TEXT_MESSAGE_START", messageId: "temp", role: "assistant" });
        await emit({ type: "TEXT_MESSAGE_CONTENT", messageId: "temp", delta: "临时片段" });
        if (code === "DISCONNECTED") await emit({ type: "TEXT_MESSAGE_END", messageId: "temp" }, true);
        else await emit({ type: "RUN_ERROR", code, message: "test" }, true);
        assert.deepEqual(calls.slice(before), [
          "POST /api/copilotkit/agent/awi/run", "POST http://agent:8000/v1/chat", read,
        ]);
        if (outcome === "busy") {
          assert.match(get(".warning").textContent!, /待核对/);
          assert.ok((get(prompt) as HTMLTextAreaElement).disabled);
          await click(".primary");
          await click(".send");
          assert.equal(calls.length, before + 3);
          historyReply = () => Response.json({ threadId, messages });
          await click(".alert button");
          assert.ok((get(prompt) as HTMLTextAreaElement).disabled);
          assert.doesNotMatch(get(".alert").textContent!, /已从历史恢复/);
          historyReply = committed;
          await click(".alert button");
          assert.deepEqual(calls.slice(before + 3), [read, read]);
        }
        assert.equal(prompts.length, count + 1);
        assert.equal((get(prompt) as HTMLTextAreaElement).disabled, false);
        if (outcome === "absent") {
          assert.match(get(".alert").textContent!, /历史中没有本轮/);
          assert.match(get(".warning").textContent!, /未完成/);
        } else {
          assert.match(get(".alert").textContent!, /已从历史恢复/);
          assert.equal(get(".assistant").textContent, "权威历史中的完整回复");
          assert.equal(document.querySelector(".warning"), null);
          assert.equal(document.querySelectorAll("article").length, 2);
        }
      });
    }
    async function start(question: string, id: string, text: string) {
      await fill(prompt, question);
      await click(".send");
      const run = prompts.at(-1)!;
      await emit({ type: "RUN_STARTED", threadId: run.threadId, runId: run.runId });
      await emit({ type: "TEXT_MESSAGE_START", messageId: id, role: "assistant" });
      await emit({ type: "TEXT_MESSAGE_CONTENT", messageId: id, delta: text });
      return run;
    }
    async function finish(id: string) {
      const { threadId, runId } = prompts.at(-1)!;
      await emit({ type: "TEXT_MESSAGE_END", messageId: id });
      await emit({ type: "RUN_FINISHED", threadId, runId }, true);
    }
    for (const prior of [false, true]) {
      await t.test("TRUNCATED / " + (prior ? "continue prior pair" : "empty history"), async () => {
        await click(".primary");
        const history: unknown[] = [];
        const previous = "\n上次完整回答  \n";
        if (prior) {
          const first = await start("第一问", "first", previous);
          await finish("first");
          history.push(first.messages[0], { id: "first", role: "assistant", content: previous });
        }
        const before = calls.length;
        const temp = "\n  临时正文\t \n\n";
        const { threadId, runId, messages } = await start("长问题", "temp", temp);
        const read = "GET /api/awi/threads/" + threadId;
        const saved = () => Response.json({ threadId, messages: history });
        historyReply = prior ? () => Response.json({ code: "BUSY" }, { status: 409 }) : saved;
        await emit({ type: "RUN_ERROR", code: "TRUNCATED", message: "回复因长度限制截断" }, true);
        assert.deepEqual(calls.slice(before), [
          "POST /api/copilotkit/agent/awi/run", "POST http://agent:8000/v1/chat", read,
        ]);
        if (prior) {
          assert.ok((get(prompt) as HTMLTextAreaElement).disabled);
          assert.match(get(".warning").textContent!, /回复因长度限制截断.*待核对/);
          historyReply = saved;
          await click(".alert button");
          assert.deepEqual(calls.slice(before + 3), [read]);
        }
        assert.equal((get(prompt) as HTMLTextAreaElement).disabled, false);
        assert.match(get(".alert").textContent!, /回复因长度限制截断。本轮未保存/);
        assert.match(get(".alert").textContent!, prior ? /下一轮将从上次完整对话继续/ : /下一轮将从空历史开始/);
        assert.equal(document.querySelector(".cursor"), null);
        const range = document.createRange();
        range.selectNodeContents(get(".assistant:last-of-type div"));
        assert.equal(range.toString(), temp);
        const next = await start("手动追问", "next", "下一条完整回答");
        assert.equal(next.threadId, threadId);
        assert.notEqual(next.runId, runId);
        assert.equal(next.messages.length, 1);
        assert.notEqual(next.messages[0].id, messages[0].id);
        assert.equal(next.messages[0].role, "user");
        assert.equal(next.messages[0].content, "手动追问");
        assert.deepEqual(next.forwardedProps, {});
        await finish("next");
        assert.deepEqual(Array.from(document.querySelectorAll("article div"), el => el.textContent),
          [...(prior ? ["第一问", previous] : []), "手动追问", "下一条完整回答"]);
      });
    }
    await t.test("pagehide aborts a pending read and makes no background request", async () => {
      await click(".primary");
      const { threadId } = await start("关闭页面", "leaving", "未完成");
      const before = calls.length;
      assert.equal(upstream?.aborted, false);
      await act(async () => { window.dispatchEvent(new window.Event("pagehide")); });
      assert.equal(upstream?.aborted, true);
      assert.equal(calls.length, before);
      await act(async () => { window.dispatchEvent(new window.Event("pageshow")); });
      assert.ok((get(prompt) as HTMLTextAreaElement).disabled);
      historyReply = () => Response.json({ threadId, messages: [] });
      await click(".alert button");
      assert.deepEqual(calls.slice(before), ["GET /api/awi/threads/" + threadId]);
      assert.equal((get(prompt) as HTMLTextAreaElement).disabled, false);
    });
    assert.ok(calls.every(call => call.includes(" /api/") || call === "POST http://agent:8000/v1/chat"));
  } finally {
    await act(async () => root.unmount());
    window.close();
  }
});
