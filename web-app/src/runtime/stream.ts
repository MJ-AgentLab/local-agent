import { z } from "zod";
import { type Input, description, Failure, id } from "./contract";

const run = z.object({ threadId: id, runId: id }).strict();
const part = z.object({ messageId: id }).strict();
const event = z.discriminatedUnion("type", [
  run.extend({ type: z.literal("RUN_STARTED") }),
  part.extend({ type: z.literal("TEXT_MESSAGE_START"), role: z.literal("assistant") }),
  part.extend({ type: z.literal("TEXT_MESSAGE_CONTENT"), delta: z.string().min(1).refine(s => s.isWellFormed()) }),
  part.extend({ type: z.literal("TEXT_MESSAGE_END") }),
  run.extend({ type: z.literal("RUN_FINISHED") }),
  z.object({ type: z.literal("RUN_ERROR"), code: id, message: z.string() }).strict(),
]);

type Event = z.infer<typeof event>;
const encoder = new TextEncoder();
function frame(value: Event) {
  return encoder.encode("data: " + JSON.stringify(value) + "\n\n");
}
function errorFrame(code: string) {
  return frame({ type: "RUN_ERROR", code, message: description(code) });
}
export const streamHeaders = {
  "Content-Type": "text/event-stream; charset=utf-8",
  "Cache-Control": "no-store, no-transform",
  "X-Accel-Buffering": "no",
};
export function failedStream(code: string) {
  return new Response(errorFrame(code), { headers: streamHeaders });
}

function invalid(): never {
  throw new Failure("INVALID_EVENT");
}

// Match the AG-UI JS parser's decoded-string budget, per record only. A
// transport chunk may contain many records, or split a UTF-8 character.
const maxRecord = 10 * 1024 * 1024;
async function* records(reader: ReadableStreamDefaultReader<Uint8Array>) {
  const decoder = new TextDecoder("utf-8", { fatal: true });
  let buffer = "";
  while (true) {
    const chunk = await reader.read().catch(() => { throw new Failure("DISCONNECTED"); });
    if (chunk.done) break;
    const from = Math.max(0, buffer.length - 1);
    buffer += decoder.decode(chunk.value, { stream: true });
    let pos = buffer.indexOf("\n\n", from);
    while (pos >= 0) {
      if (pos > maxRecord) invalid();
      const record = buffer.slice(0, pos);
      buffer = buffer.slice(pos + 2);
      if (!/^data: [^\r\n]+$/.test(record)) invalid();
      yield event.parse(JSON.parse(record.slice(6)));
      pos = buffer.indexOf("\n\n");
    }
    if (buffer.length > maxRecord + (buffer.endsWith("\n") ? 1 : 0)) invalid();
  }
  if (buffer || decoder.decode()) throw new Failure("DISCONNECTED");
}

// Check the wire before SDK parsing. Hold only the terminal until clean EOF:
// a second terminal or a lost connection cannot confirm success or truncation.
export function checkedStream(
  source: Response, input: Input, abort: () => void, signal: AbortSignal, demand?: () => Promise<void>,
) {
  if (!source.body || source.status !== 200 ||
      !/^text\/event-stream(?:\s*;\s*charset=utf-8)?$/i.test(source.headers.get("content-type") ?? "")) {
    abort();
    return failedStream("INVALID_EVENT");
  }
  const reader = source.body.getReader();
  const incoming = records(reader);
  let phase = "start";
  let messageId: string | undefined;
  let nonblank = false;
  function accept(e: Event) {
    if ("threadId" in e && (e.threadId !== input.threadId || e.runId !== input.runId)) invalid();
    if ("messageId" in e && messageId && e.messageId !== messageId) invalid();
    switch (e.type) {
      case "RUN_STARTED":
        if (phase !== "start") invalid();
        phase = "message";
        break;
      case "TEXT_MESSAGE_START":
        if (phase !== "message" || e.messageId === input.messages[0].id) invalid();
        messageId = e.messageId;
        phase = "content";
        break;
      case "TEXT_MESSAGE_CONTENT":
        if (phase !== "content" && phase !== "streaming") invalid();
        phase = "streaming";
        nonblank ||= !!e.delta.trim();
        break;
      case "TEXT_MESSAGE_END":
        if (phase !== "streaming" || !nonblank) invalid();
        phase = "end";
        break;
      case "RUN_FINISHED":
        if (phase !== "end") invalid();
        break;
      case "RUN_ERROR":
        if (e.code === "TRUNCATED" &&
            (phase !== "streaming" || !nonblank || e.message !== description(e.code))) invalid();
        break;
    }
  }
  let cancelled = false;
  let onAbort: () => void;
  function cancel() {
    if (cancelled) return;
    cancelled = true;
    signal.removeEventListener("abort", onAbort);
    abort();
    return reader.cancel().catch(() => {});
  }
  const stream = new ReadableStream<Uint8Array>({
    start(controller) {
      onAbort = () => { controller.close(); void cancel(); };
      if (signal.aborted) onAbort();
      else signal.addEventListener("abort", onAbort, { once: true });
    },
    async pull(controller) {
      if (demand) await demand();
      if (cancelled) return;
      try {
        const { value: e, done } = await incoming.next();
        if (done) throw new Failure("DISCONNECTED");
        if (cancelled) return;
        accept(e);
        if (e.type !== "RUN_FINISHED" && e.type !== "RUN_ERROR") {
          controller.enqueue(frame(e));
          return;
        }
        if (!(await incoming.next()).done) invalid();
        if (cancelled) return;
        controller.enqueue(e.type === "RUN_ERROR" ? errorFrame(e.code) : frame(e));
      } catch (error) {
        if (cancelled) return;
        abort();
        void reader.cancel().catch(() => {});
        controller.enqueue(errorFrame(error instanceof Failure ? error.code : "INVALID_EVENT"));
      }
      signal.removeEventListener("abort", onAbort);
      controller.close();
      reader.releaseLock();
    },
    cancel,
  }, { highWaterMark: 0 });
  return new Response(stream, { headers: streamHeaders });
}
