import type { Metadata } from "next";
import "./style.css";

export const metadata: Metadata = {
  title: "Local Agent · 对话与记忆",
  description: "在本机管理对话与长期事实",
};

export default function Layout({ children }: { children: React.ReactNode }) {
  return <html lang="zh-CN"><body>{children}</body></html>;
}
