import { z } from "zod";
import { type Mode, description, empty, fact, httpFailure, id, key, message, modeHeader, thread } from "./contract";

const json = { "Content-Type": "application/json", "Cache-Control": "no-store" };
// Validate the strict shape and nonblank Unicode text before the fact byte limit.
const factText = fact.extend({ value: message.shape.content });
export const agentBase = "http://agent:8000";
export function failure(status: number, code: string) {
  return Response.json({ code, message: description(code) }, { status, headers: json });
}

export function guard(request: Request) {
  const host = request.headers.get("host");
  const origin = request.headers.get("origin");
  const site = request.headers.get("sec-fetch-site");
  if ((host !== "localhost:3000" && host !== "127.0.0.1:3000") ||
      (site && site !== "same-origin" && site !== "none") ||
      ((origin !== null || request.method !== "GET") && origin !== "http://" + host)) {
    return failure(403, "INVALID_REQUEST");
  }
  if (new URL(request.url).search) return failure(400, "INVALID_REQUEST");
  if (process.env.AWI_AGENT_URL !== agentBase) return failure(503, "UNAVAILABLE");
}

export async function bodyOf(request: Request) {
  if (!/^application\/json(?:\s*;\s*charset=utf-8)?$/i.test(request.headers.get("content-type") ?? "")) {
    return null;
  }
  try {
    const bytes = await request.arrayBuffer();
    return JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(bytes));
  } catch {
    return null;
  }
}

export function upstream(path: string, method: string, signal: AbortSignal, body?: unknown, mode?: Mode) {
  const headers = new Headers(json);
  headers.set("Accept", path === "chat" ? "text/event-stream" : "application/json");
  if (path === "chat" && mode) headers.set(modeHeader, mode);
  return fetch(agentBase + "/v1/" + path, {
    method, signal, headers,
    cache: "no-store", credentials: "omit", redirect: "error",
    body: body === undefined ? undefined : JSON.stringify(body),
  });
}

export async function problem(response: Response) {
  const status = [400, 404, 409, 413, 503].includes(response.status) ? response.status : 503;
  return failure(status, (await httpFailure(response)).code);
}

function operation(method: string, path: string) {
  const [resource, name, extra] = path.split("/");
  if (extra !== undefined) return;
  if (resource === "threads") {
    if (name === undefined) {
      if (method === "GET") return { result: z.object({ threads: z.array(thread) }).strict() };
      if (method === "POST") return { body: empty, result: thread, status: 201 };
    } else if (id.safeParse(name).success) {
      if (method === "GET") return { result: thread.extend({ messages: z.array(message) }).refine(t => t.threadId === name) };
      if (method === "DELETE") return { status: 204 };
    }
  }
  if (resource === "memories" && key.safeParse(name).success) {
    const result = fact.extend({ key: z.literal(name) });
    if (method === "PUT") return { body: factText, result };
    if (method === "GET") return { result };
    if (method === "DELETE") return { status: 204 };
  }
}

export async function manage(request: Request) {
  const error = guard(request);
  if (error) return error;
  const pathname = new URL(request.url).pathname;
  if (!pathname.startsWith("/api/awi/")) return failure(404, "NOT_FOUND");
  const path = pathname.slice("/api/awi/".length);
  const op = operation(request.method, path);
  if (!op) return failure(404, "NOT_FOUND");
  const body = op.body?.safeParse(await bodyOf(request));
  if (body && !body.success) return failure(400, "INVALID_REQUEST");
  if (op.body === factText && !fact.safeParse(body?.data).success) return failure(413, "TOO_LARGE");
  try {
    // Next can wrap a bodyless DELETE in a zero-byte stream.
    if (!op.body && request.body && (await request.arrayBuffer()).byteLength) {
      return failure(400, "INVALID_REQUEST");
    }
    const response = await upstream(path, request.method, request.signal, body?.data);
    if (!response.ok) return problem(response);
    if (response.status !== (op.status ?? 200)) return failure(503, "UNAVAILABLE");
    if (!op.result) return new Response(null, { status: 204, headers: json });
    const result = op.result.parse(await response.json());
    return Response.json(result, { status: response.status, headers: json });
  } catch {
    return failure(503, "UNAVAILABLE");
  }
}
