/**
 * 页面路由：hash 形式的深链，浏览器前进/后退即页面层级的返回。
 * 涵盖真后台工作台（对话、记忆、配置与人设、设备与调音）以及行动审查与记录。
 */
export type Page =
  | "home"
  | "chat"
  | "memory"
  | "devices"
  | "activities"
  | "timeline"
  | "reviews"
  | "attention"
  | "model-usage"
  | "system";

export interface Route {
  page: Page;
  id: string | null;
}

export interface PageMeta {
  readonly id: Page;
  readonly label: string;
  readonly description: string;
}

export const PAGES: readonly PageMeta[] = [
  { id: "home", label: "首页", description: "运行概览与快捷入口" },
  { id: "chat", label: "对话", description: "直接在网页与她聊天调试" },
  { id: "reviews", label: "审查", description: "行为审查：查看当轮输入与行动并留下评价" },
  { id: "memory", label: "记忆", description: "浏览与编辑随笔、长期记忆与技能" },
  { id: "devices", label: "设备", description: "连接、声线调音室与身体表演" },
  { id: "timeline", label: "记录", description: "近期行动、控制回执与持续活动" },
  { id: "activities", label: "活动", description: "持续进行的目标" },
  { id: "attention", label: "待处理", description: "需要你留意或核对的事项" },
  { id: "model-usage", label: "用量", description: "模型调用、延迟趋势与 Token 统计" },
  { id: "system", label: "设置", description: "人设、模型、插件配置与存储健康" },
];

export function parseRoute(hash: string): Route {
  const [page, ...rest] = hash.replace(/^#\/?/, "").split("/");
  const known = PAGES.find((item) => item.id === page);
  if (known === undefined) return { page: "home", id: null };
  const raw = rest.join("/");
  if (raw === "") return { page: known.id, id: null };
  try {
    return { page: known.id, id: decodeURIComponent(raw) };
  } catch (error: unknown) {
    if (!(error instanceof URIError)) throw error;
    return { page: known.id, id: null };
  }
}

export function routeHref(route: Route): string {
  return route.id === null ? `#/${route.page}` : `#/${route.page}/${encodeURIComponent(route.id)}`;
}
