import { HttpAgent } from "@ag-ui/client";
import { CopilotRuntime, createCopilotRuntimeHandler, type AgentRunner } from "@copilotkit/runtime/v2";
import { input, modeHeader } from "./contract";
import { agentBase, bodyOf, failure, guard, problem, upstream } from "./server";
import { checkedStream, failedStream, streamHeaders } from "./stream";

// The Agent owns admission and history. No in-memory runner, replay, tools or reconnect.
const runner: AgentRunner = {
  run({ agent, input: run }) {
    return agent.run(input.parse(run));
  },
  connect(): never { throw new Error("Replay disabled"); },
  async isRunning() { return false; },
  async stop() { return false; },
};

export async function chat(request: Request) {
  const error = guard(request);
  if (error) return error;
  const path = new URL(request.url).pathname;
  if (path !== "/api/copilotkit/agent/awi/run" || request.method !== "POST") return failure(404, "NOT_FOUND");
  // A legacy tab can only request mock. Headers.get joins duplicates with
  // commas, so exact matching also rejects repeated or conflicting values.
  const mode = request.headers.get(modeHeader) ?? "mock";
  if ((mode !== "mock" && mode !== "live") || mode !== (process.env.AWI_MODE ?? "mock")) {
    return failure(412, "MODE_CHANGED");
  }
  const result = input.safeParse(await bodyOf(request));
  if (!result.success) return failure(400, "INVALID_REQUEST");

  const controller = new AbortController();
  const abort = () => controller.abort();
  const signal = AbortSignal.any([request.signal, controller.signal]);
  const downstream = new AbortController();
  const closed = AbortSignal.any([request.signal, downstream.signal]);
  // RxJS does not await the Runtime's SSE writes. With keepalives disabled
  // each checked event produces one chunk, so allow one per downstream read.
  let demand = Promise.withResolvers<void>();
  async function waitForRead() {
    await demand.promise;
    demand = Promise.withResolvers<void>();
  }
  // Runtime opens SSE before HttpAgent receives headers. Keep pre-stream
  // admission failures as the original HTTP status and a safe JSON error.
  const ready = Promise.withResolvers<Response | undefined>();
  if (signal.aborted) return failure(503, "UNAVAILABLE");
  signal.addEventListener("abort", () => ready.resolve(failure(503, "UNAVAILABLE")), { once: true });
  const agent = new HttpAgent({
    agentId: "awi", url: agentBase + "/v1/chat",
    async fetch(_url, init) {
      try {
        const run = input.parse(JSON.parse(String(init.body)));
        const response = await upstream("chat", "POST", signal, run, mode);
        if (response.status === 412) {
          ready.resolve(failure(412, "MODE_CHANGED"));
          await response.body?.cancel().catch(() => {});
          return failedStream("MODE_CHANGED");
        }
        if (!response.ok) {
          ready.resolve(await problem(response));
          return failedStream("UNAVAILABLE");
        }
        ready.resolve(undefined);
        return checkedStream(response, run, abort, closed, waitForRead);
      } catch {
        ready.resolve(failure(503, "UNAVAILABLE"));
        return failedStream("UNAVAILABLE");
      }
    },
  });
  const runtime = new CopilotRuntime({
    agents: { awi: agent }, runner, debug: false, exposeDebugEvents: false,
    openGenerativeUI: false, generativeUI: false,
    forwardHeaders: { denyPrefixes: ["authorization", "x-"] },
    sseKeepAliveIntervalSeconds: 0,
  });
  const handle = createCopilotRuntimeHandler({ runtime, basePath: "/api/copilotkit", cors: false });
  const response = await handle(new Request("http://localhost:3000" + path, {
    method: "POST", signal: closed,
    headers: { "Content-Type": "application/json", Accept: "text/event-stream" },
    body: JSON.stringify(result.data),
  }));
  if (response.status !== 200 || !response.body) {
    abort();
    return failure(503, "UNAVAILABLE");
  }
  const denied = await ready.promise;
  if (denied) {
    downstream.abort();
    await response.body.cancel(new DOMException("Closed", "AbortError")).catch(() => {});
    return denied;
  }
  const reader = response.body.getReader();
  function disconnect() {
    downstream.abort();
    abort();
    demand.resolve();
    request.signal.removeEventListener("abort", disconnect);
    return reader.cancel(new DOMException("Closed", "AbortError")).catch(() => {});
  }
  request.signal.addEventListener("abort", disconnect, { once: true });
  if (request.signal.aborted) void disconnect();
  return new Response(new ReadableStream({
    async pull(out) {
      demand.resolve();
      try {
        const { value, done } = await reader.read();
        if (done) {
          request.signal.removeEventListener("abort", disconnect);
          out.close();
        } else out.enqueue(value);
      } catch (error) {
        void disconnect();
        throw error;
      }
    },
    cancel: disconnect,
  }, { highWaterMark: 0 }), { headers: streamHeaders });
}
