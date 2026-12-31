import { CopilotKitCoreReact } from "@copilotkit/react-core/v2/context";
import { type Input, type Message, type Mode, Failure, httpFailure, input, modeHeader } from "./contract";
import { checkedStream, failedStream } from "./stream";

export function manage(path: string, method: "DELETE"): Promise<void>;
export function manage<T>(path: string, method?: "GET" | "POST" | "PUT", body?: unknown): Promise<T>;
export async function manage(path: string, method = "GET", body?: unknown): Promise<unknown> {
  const response = await fetch("/api/awi/" + path, {
    method, credentials: "omit", cache: "no-store", redirect: "error",
    headers: { "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (!response.ok) throw await httpFailure(response);
  return response.status === 204 ? undefined : response.json();
}

export async function converse(
  run: Input, signal: AbortSignal, update: (text: string) => void, mode: Mode = "mock",
): Promise<Message> {
  // Register a fresh REST proxy for this turn. The endpoint and SSE mode
  // are fixed, so no /info probes, /connect replay or automatic recovery.
  const core = new CopilotKitCoreReact({
    runtimeUrl: "/api/copilotkit", runtimeTransport: "rest", credentials: "omit",
    deferInitialConnection: true, defaultWebMCPTools: false, deferWebMCP: true, debug: false,
  });
  const { agent, unregister } = core.registerProxiedAgent({ agentId: "awi", runtimeAgentId: "awi" });
  agent.adoptRuntimeMode("sse", undefined);
  const stop = new AbortController();
  agent.fetch = async (url, init) => {
    if (url !== "/api/copilotkit/agent/awi/run") throw new Failure("INVALID_REQUEST");
    const response = await fetch(url, {
      method: "POST", credentials: "omit", cache: "no-store", redirect: "error",
      signal: AbortSignal.any([signal, stop.signal]),
      headers: { "Content-Type": "application/json", Accept: "text/event-stream", [modeHeader]: mode },
      body: JSON.stringify(input.parse(JSON.parse(String(init.body)))),
    });
    if (response.status === 412) {
      await response.body?.cancel().catch(() => {});
      return failedStream("MODE_CHANGED");
    }
    if (!response.ok) return failedStream((await httpFailure(response)).code);
    return checkedStream(response, run, () => stop.abort(), signal);
  };
  try {
    return await new Promise<Message>((resolve, reject) => {
      let content = "";
      let id = "";
      let finished = false;
      const subscription = agent.run(run).subscribe({
        next(e) {
          if (e.type === "TEXT_MESSAGE_START" && "messageId" in e) id = String(e.messageId);
          if (e.type === "TEXT_MESSAGE_CONTENT" && "delta" in e) update(content += e.delta);
          if (e.type === "RUN_ERROR" && "code" in e) reject(new Failure(String(e.code)));
          if (e.type === "RUN_FINISHED") finished = true;
        },
        error() { reject(new Failure("DISCONNECTED")); },
        complete() {
          if (finished && id && content) resolve({ id, role: "assistant", content });
          else reject(new Failure("DISCONNECTED"));
        },
      });
      const cancel = () => {
        subscription.unsubscribe();
        reject(new Failure("CANCELLED"));
      };
      signal.addEventListener("abort", cancel, { once: true });
      subscription.add(() => signal.removeEventListener("abort", cancel));
      if (signal.aborted) cancel();
    });
  } finally {
    unregister();
  }
}
