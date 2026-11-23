/** 产品静态入口只装配页面观察者；没有设备启动或模型调用的生命周期。 */
import { createRoot } from "react-dom/client";
import { App } from "./App";
import { PanelClient } from "./client";
import "./styles.css";

const element = document.getElementById("root");
if (element === null) throw new Error("面板入口缺失。");
// 浏览器可拒绝 sessionStorage 的 getter；让客户端边界显示保存故障，不能因此白屏。
const storage = {
  getItem: (key: string): string | null => window.sessionStorage.getItem(key),
  setItem: (key: string, value: string): void => window.sessionStorage.setItem(key, value),
};
const root = createRoot(element);

async function openPanel(): Promise<void> {
  try {
    const response = await fetch("/api/subjects", { cache: "no-store", signal: AbortSignal.timeout(8000) });
    let subjects: string[] = [];
    let selected: string | null = null;
    if (response.status !== 404) {
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const data = await response.json();
      subjects = data.subjects.map((item: { subject_id: string }) => item.subject_id);
      const requested = new URLSearchParams(window.location.search).get("subject");
      if (data.manifest || subjects.length > 1 || data.default !== "default") {
        selected = requested && subjects.includes(requested) ? requested : data.default;
      }
    }
    const client = new PanelClient((path, init) => fetch(path, init), storage, () => crypto.randomUUID(), selected);
    root.render(<App client={client} subjects={subjects} />);
  } catch (error) {
    root.render(<main><p role="alert">主体列表读取失败：{String(error)}</p><button onClick={openPanel}>重试</button></main>);
  }
}

void openPanel();
