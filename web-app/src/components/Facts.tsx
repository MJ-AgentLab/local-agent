import { useState } from "react";
import { bytes, fact, key } from "../runtime/contract";
import { manage } from "../runtime/client";
import { Icon } from "./Icon";

type Props = {
  busy: boolean;
  selected?: string;
  select: (name?: string) => void;
  perform: (task: () => Promise<void>) => void;
  close: () => void;
};

export default function Facts({ busy, selected, select, perform, close }: Props) {
  const [name, setName] = useState("language");
  const [value, setValue] = useState("");
  const [saved, setSaved] = useState(false);
  const [note, setNote] = useState("");
  const validKey = key.safeParse(name).success;
  const path = "memories/" + name;
  function reset() {
    setSaved(false);
    select();
    setNote("");
  }
  function change(action: "GET" | "PUT" | "DELETE") {
    if (!validKey || (action === "DELETE" && !window.confirm("删除这条长期事实？历史对话会保留。"))) return;
    perform(async () => {
      reset();
      if (action === "DELETE") {
        await manage(path, "DELETE");
        setValue("");
        setNote("已删除，历史对话不变");
      } else {
        if (action === "GET") setValue("");
        const item = await manage<{ value: string }>(path, action, action === "PUT" ? { value } : undefined);
        setValue(item.value);
        setSaved(true);
        setNote(action === "PUT" ? "已保存到本机" : "已读取");
      }
    });
  }
  return <>
    <div className="row"><h2><Icon name="book" />长期事实</h2>
      <button className="icon narrow" onClick={close} aria-label="收起长期事实"><Icon name="close" /></button>
    </div>
    <p className="hint">只保存你明确写下的内容。不同会话可用同一个键读取。</p>
    <fieldset disabled={busy}>
      <label htmlFor="key">事实键</label>
      <div className="key">
        <input id="key" value={name} spellCheck={false} autoComplete="off" onChange={e => {
          reset(); setName(e.target.value); setValue("");
        }} />
        <button className="outline" onClick={() => change("GET")} disabled={!validKey}>读取</button>
      </div>
      {!validKey && <small className="warning">请输入 1–32 位小写字母、数字或下划线</small>}
      <div className="row"><label htmlFor="value">内容</label>
        <small className={bytes(value) > 512 ? "warning" : ""}>{bytes(value)} / 512 字节</small>
      </div>
      <textarea id="value" rows={4} placeholder="例如：中文" value={value} onChange={e => {
        reset(); setValue(e.target.value);
      }} />
      <div className="row">
        <button className="outline" onClick={() => change("PUT")}
          disabled={!validKey || !fact.safeParse({ value }).success || saved}>保存事实</button>
        <button className="danger" onClick={() => change("DELETE")} disabled={!saved}>删除</button>
      </div>
      <p role="status" className="note">{note}</p>
      <label className="check"><input type="checkbox" checked={selected === name} disabled={!saved}
        onChange={e => select(e.target.checked ? name : undefined)} />下次发送时引用</label>
      <p className="hint">保存或读取后可勾选，只对下一条消息生效。</p>
    </fieldset>
  </>;
}
