"use client";

import { useEffect, useRef, useState } from "react";
import { converse, manage } from "../runtime/client";
import { type Message, description, Failure } from "../runtime/contract";
import Facts from "./Facts";
import { Icon, Mark } from "./Icon";

type Thread = { threadId: string };
type Turn = { question: string; text: string; failed?: boolean };
type Pending = { threadId: string; message: Message; reason: string; truncated: boolean };

export default function Workspace({ live }: { live: boolean }) {
  const modeLabel = live ? "真实模型" : "离线模拟";
  const [threads, setThreads] = useState<Thread[]>([]);
  const [active, setActive] = useState("");
  const [history, setHistory] = useState<Message[]>([]);
  const [turn, setTurn] = useState<Turn>();
  const [draft, setDraft] = useState("");
  const [selected, select] = useState<string>();
  const [panel, setPanel] = useState<"threads" | "facts">();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [modeChanged, setModeChanged] = useState(false);
  const [pending, setPending] = useState<Pending>();
  const blocked = busy || !!pending;
  const lock = useRef(false);
  const started = useRef(false);
  const leftPage = useRef(false);
  const stream = useRef<AbortController | null>(null);
  const log = useRef<HTMLDivElement>(null);
  const editor = useRef<HTMLTextAreaElement>(null);

  async function perform(task: () => Promise<void>) {
    if (lock.current) return;
    lock.current = true;
    setBusy(true);
    setError("");
    try {
      await task();
    } catch (e) {
      setError(e instanceof Failure ? e.message : "无法连接本地服务，请检查服务状态");
    } finally {
      lock.current = false;
      setBusy(false);
    }
  }

  function show(id: string, messages: Message[]) {
    setActive(id);
    setHistory(messages);
    setTurn(undefined);
    setPanel(undefined);
    if (id !== active) {
      setDraft("");
      select(undefined);
    }
  }
  async function load(id: string) {
    const data = await manage<{ messages: Message[] }>("threads/" + id);
    show(id, data.messages);
  }
  // A commit may have succeeded before its acknowledgement was lost.
  // Never promote streamed text or replay the POST to resolve that ambiguity.
  async function reconcile({ threadId, message, reason, truncated }: Pending) {
    const saved = await manage<Thread & { messages: Message[] }>("threads/" + threadId);
    const messages = saved.messages;
    if (saved.threadId !== threadId || messages.length % 2 ||
        messages.some((m, i) => m.role !== (i % 2 ? "assistant" : "user") || !m.content.trim()) ||
        new Set(messages.map(m => m.id)).size !== messages.length) {
      throw new Failure("INVALID_EVENT");
    }
    const match = messages.find(m => m.id === message.id);
    if (match && (truncated || match.role !== "user" || match.content !== message.content)) {
      throw new Failure("INVALID_EVENT");
    }
    setHistory(messages);
    setPending(undefined);
    if (match) {
      setTurn(undefined);
      setError("响应中断，已从历史恢复本轮完整对话。");
    } else if (truncated) {
      setError(reason + "。本轮未保存，下一轮将从" +
        (messages.length ? "上次完整对话继续。" : "空历史开始。"));
    } else {
      setError(reason + "，已确认历史中没有本轮对话。");
    }
  }
  async function refresh() {
    const list = await manage<{ threads: Thread[] }>("threads");
    setThreads(list.threads);
    const id = list.threads.find(t => t.threadId === active)?.threadId ?? list.threads[0]?.threadId;
    if (id) await load(id);
    else show("", []);
  }
  async function create() {
    const thread = await manage<Thread>("threads", "POST", {});
    setThreads(list => [thread, ...list]);
    show(thread.threadId, []);
    return thread.threadId;
  }
  function remove() {
    if (!window.confirm("删除当前会话的全部消息？其他会话和长期事实会保留。")) return;
    void perform(async () => {
      await manage("threads/" + active, "DELETE");
      setThreads(list => list.filter(t => t.threadId !== active));
      show("", []);
      await create();
    });
  }

  useEffect(() => {
    if (!started.current) {
      started.current = true;
      void perform(refresh);
    }
    const escape = (e: KeyboardEvent) => { if (e.key === "Escape") setPanel(undefined); };
    const leave = () => { leftPage.current = true; stream.current?.abort(); };
    const resume = () => { leftPage.current = false; };
    resume();
    window.addEventListener("keydown", escape);
    window.addEventListener("pagehide", leave);
    window.addEventListener("pageshow", resume);
    return () => {
      leave();
      window.removeEventListener("keydown", escape);
      window.removeEventListener("pagehide", leave);
      window.removeEventListener("pageshow", resume);
    };
  }, []);
  useEffect(() => {
    if (log.current) log.current.scrollTop = log.current.scrollHeight;
  }, [history, turn]);

  function send() {
    if (!draft.trim() || blocked || modeChanged) return;
    void perform(async () => {
      const message = { id: crypto.randomUUID(), role: "user" as const, content: draft };
      const threadId = active || await create();
      if (leftPage.current) return;
      setDraft("");
      select(undefined);
      setTurn({ question: draft, text: "" });
      const controller = new AbortController();
      stream.current = controller;
      try {
        const response = await converse({
          threadId, runId: crypto.randomUUID(), messages: [message], state: {}, context: [], tools: [],
          forwardedProps: selected ? { memoryKey: selected } : {},
        }, controller.signal, text => setTurn({ question: draft, text }), live ? "live" : "mock");
        setHistory(list => [...list, message, response]);
        setTurn(undefined);
      } catch (e) {
        if (e instanceof Failure && e.code === "MODE_CHANGED") {
          setModeChanged(true);
          setDraft(draft);
          setTurn(undefined);
          return;
        }
        setTurn(last => last && { ...last, failed: true });
        const uncertain = ["DISCONNECTED", "CANCELLED", "INVALID_EVENT", "STORE_ERROR", "TIMEOUT", "UNAVAILABLE"];
        const truncated = e instanceof Failure && e.code === "TRUNCATED";
        if (e instanceof Failure && !truncated && !uncertain.includes(e.code)) throw e;
        const check = { threadId, message, truncated, reason: e instanceof Failure ? e.message : "响应中断" };
        setPending(check);
        if (!leftPage.current) await reconcile(check);
      } finally {
        stream.current = null;
      }
    });
  }

  return <main data-panel={panel}>
    {panel && <button aria-label="关闭侧栏" className="shade" onClick={() => setPanel(undefined)} />}
    <aside className="threads">
      <div className="row"><div className="brand"><Mark />Local Agent</div>
        <button className="icon mobile" onClick={() => setPanel(undefined)} aria-label="收起会话"><Icon name="close" /></button>
      </div>
      <button className="primary" disabled={blocked} onClick={() => perform(async () => { await create(); })}>
        <Icon name="add" />新建会话
      </button>
      <div className="row section"><h3>本机会话</h3>
        <button className="icon" disabled={blocked} onClick={() => perform(refresh)} aria-label="刷新会话"><Icon name="refresh" /></button>
      </div>
      <nav aria-label="本机会话">
        {!threads.length && <p className="hint">发送消息后，会话会显示在这里。</p>}
        {threads.map(({ threadId }) => <button key={threadId} disabled={blocked} title={threadId}
          aria-current={active === threadId} onClick={() => perform(() => load(threadId))}>
          <Icon name="talk" /><span>会话 {threadId}</span>
        </button>)}
      </nav>
      <div className="local"><i />{modeLabel}</div>
    </aside>

    <section className="chat">
      <header>
        <button className="icon mobile" aria-label="查看会话" onClick={() => setPanel("threads")}><Icon name="panel" /></button>
        <h1 title={active}>{active ? "会话 " + active : "新会话"}</h1>
        <small className="mobile">{modeLabel}</small>
        <button className="icon narrow" aria-label="管理长期事实" onClick={() => setPanel("facts")}><Icon name="book" /></button>
        <button className="icon danger" aria-label="删除当前会话" title="删除当前会话" disabled={!active || blocked} onClick={remove}><Icon name="trash" /></button>
      </header>
      <div className="log" ref={log} role="log" aria-label="对话记录">
        {!history.length && !turn && <div className="welcome">
          <Mark />
          <h2>今天想聊点什么？</h2>
          <p>{live ? "本轮消息、近期对话和你引用的事实会发送给局域网模型。"
            : "这里是本地模拟对话，试试让它记住一件小事。"}</p>
          <button className="outline" disabled={busy} onClick={() => {
            setDraft("请记住，我最喜欢的季节是秋天。"); editor.current?.focus();
          }}>试试会话记忆 <Icon name="arrow" /></button>
        </div>}
        <div className="column">
          {history.map(m => <Bubble key={m.id} role={m.role} text={m.content} />)}
          {turn && <>
            <Bubble role="user" text={turn.question} />
            <Bubble role="assistant" text={turn.text} pending={!turn.failed} />
            {turn.failed && <small className="warning">{pending
              ? (pending.truncated ? pending.reason + "。" : "") + "以上为临时内容，保存状态待核对。"
              : "本轮未完成，以上临时内容不会随下次消息发送。"}</small>}
          </>}
        </div>
      </div>
      <div className="column controls">
        {modeChanged && <div className="alert" role="alert">{description("MODE_CHANGED")}</div>}
        {(error || pending) && <div className="alert" role="alert">{error || "正在核对已保存的历史…"}
          {pending && <button disabled={busy} onClick={() => perform(() => reconcile(pending))}>核对历史</button>}
        </div>}
        <div className="composer">
          <textarea aria-label="消息" rows={2} disabled={blocked} placeholder="输入消息…"
            value={draft} ref={editor} onChange={e => setDraft(e.target.value)}
            onKeyDown={e => {
              if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing && e.keyCode !== 229) {
                e.preventDefault(); send();
              }
            }} />
          <div className="row">
            {selected ? <button className="tag" onClick={() => select(undefined)}>引用 {selected} <Icon name="close" /></button>
              : <small>Enter 发送 · Shift + Enter 换行</small>}
            {turn && !turn.failed
              ? <button className="send" aria-label="停止生成" onClick={() => stream.current?.abort()}><Icon name="stop" /></button>
              : <button className="send" aria-label="发送" onClick={send} disabled={!draft.trim() || blocked || modeChanged}><Icon name="send" /></button>}
          </div>
        </div>
      </div>
    </section>
    <aside className="facts">
      <Facts busy={blocked} selected={selected} select={select} perform={perform} close={() => setPanel(undefined)} />
    </aside>
  </main>;
}

function Bubble({ role, text, pending }: { role: Message["role"]; text: string; pending?: boolean }) {
  return <article className={role}>
    {role === "assistant" && <Mark />}
    <div>{text}{pending && <span className="cursor" aria-label="正在生成" />}</div>
  </article>;
}
