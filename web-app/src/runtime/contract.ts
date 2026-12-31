import { z } from "zod";

export const id = z.string().regex(/^[A-Za-z0-9_-]{1,64}$/);
export const key = z.string().regex(/^[a-z0-9_]{1,32}$/);
export const bytes = (text: string) => new TextEncoder().encode(text).length;
const text = z.string().refine(s => s.trim().length > 0 && s.isWellFormed());
export const fact = z.object({ value: text.refine(s => bytes(s) <= 512) }).strict();
export const thread = z.object({ threadId: id }).strict();
export const message = z.object({
  id, role: z.enum(["user", "assistant"]), content: text,
}).strict();
export type Message = z.infer<typeof message>;
export const empty = z.object({}).strict();
export const input = thread.extend({
  runId: id,
  state: empty,
  messages: z.tuple([message.extend({ role: z.literal("user") })]),
  tools: z.tuple([]),
  context: z.tuple([]),
  forwardedProps: z.object({ memoryKey: key.optional() }).strict(),
});
export type Input = z.infer<typeof input>;
export type Mode = "mock" | "live";
export const modeHeader = "X-AWI-Mode";

// Only expose known errors. Never surface stack traces or upstream response bodies.
const descriptions: Record<string, string> = {
  MODE_CHANGED: "对话模式已变更，请刷新页面后再发送",
  TRUNCATED: "回复因长度限制截断",
  INVALID_REQUEST: "请检查输入格式", NOT_FOUND: "会话或事实不存在",
  BUSY: "请求处理中，请稍后再试", CONFLICT: "本次请求已处理或发生冲突",
  TOO_LARGE: "内容超出限制，请缩短后再试", UNAVAILABLE: "本地服务暂不可用",
  TIMEOUT: "响应超时", STORE_ERROR: "保存失败", INVALID_EVENT: "响应格式或顺序异常",
  DISCONNECTED: "连接已中断", CANCELLED: "已停止生成",
};
export function description(code: string) {
  return Object.hasOwn(descriptions, code) ? descriptions[code] : "本次请求失败";
}

export class Failure extends Error {
  constructor(readonly code: string) {
    super(description(code));
  }
}

export async function httpFailure(response: Response) {
  const defaults: Record<number, string> = {
    400: "INVALID_REQUEST", 404: "NOT_FOUND", 409: "CONFLICT", 413: "TOO_LARGE",
  };
  const body = await response.json().catch(() => null);
  const code = response.status === 409 && body?.code === "BUSY"
    ? "BUSY" : defaults[response.status] ?? "UNAVAILABLE";
  return new Failure(code);
}
