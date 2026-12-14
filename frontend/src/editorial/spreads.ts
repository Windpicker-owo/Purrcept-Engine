/** 六个工作区共享路由、猫的姿态和数据格式，交互状态由页面维护。 */
import type { CatMood, HostPose, MascotPalette, MascotVariant } from "../cat3d/engine";
import type { Snapshot } from "../contracts";
import type { AgentView } from "../model/agent";
import type { PanelIconName } from "./PanelIcon";
import type { Page, Route } from "../model/routes";

export interface SpreadDef {
  readonly index: number;
  readonly id: PanelIconName;
  readonly label: string;
  readonly pose: HostPose;
  readonly defaultPage: Page;
}

export const SPREADS: readonly SpreadDef[] = [
  {
    index: 0,
    id: "live",
    label: "首页",
    defaultPage: "home",
    pose: { yaw: 0, pitch: 0.02, roll: 0, gazeX: 0, gazeY: 0, eyeKey: "calm", blush: 0, pointerScale: 0.88 },
  },
  {
    index: 1,
    id: "trace",
    label: "轨迹",
    defaultPage: "reviews",
    pose: { yaw: 0.39, pitch: 0.12, roll: 0.09, gazeX: 0.35, gazeY: 0.12, eyeKey: "inspect", earL: 0.08, earR: 0.8, pointerScale: 0.22 },
  },
  {
    index: 2,
    id: "memory",
    label: "日记",
    defaultPage: "memory",
    pose: { yaw: -0.34, pitch: 0.14, roll: -0.1, gazeX: -0.32, gazeY: 0.16, eyeKey: "shy", blush: 1, earL: -0.22, earR: -0.14, earBack: 0.42, earSplay: 0.48, pointerScale: 0.18 },
  },
  {
    index: 3,
    id: "senses",
    label: "感官",
    defaultPage: "devices",
    pose: { yaw: 0, pitch: -0.02, roll: 0.02, gazeX: 0, gazeY: 0, eyeKey: "curious", blush: 0, earL: 0.52, earR: 0.58, pointerScale: 0.36 },
  },
  {
    index: 4,
    id: "usage",
    label: "用量",
    defaultPage: "model-usage",
    pose: { yaw: 0.27, pitch: -0.08, roll: -0.09, gazeX: 0.3, gazeY: -0.1, eyeKey: "happy", blush: 0.45, earL: 0.9, earR: 0.9, pointerScale: 0.18 },
  },
  {
    index: 5,
    id: "settings",
    label: "设置",
    defaultPage: "system",
    pose: { yaw: -0.28, pitch: 0.02, roll: 0.17, gazeX: -0.28, gazeY: 0, eyeKey: "calm", blush: 0.18, earL: 0.65, earR: 0.05, pointerScale: 0.28 },
  },
];

export interface SubjectSummary {
  readonly subjectId: string;
  readonly name: string;
  readonly mascotVariant: MascotVariant;
  readonly mascotPalette: MascotPalette;
  readonly phase: string;
}

/** 将已有的审查、时间线与待处理深链归入轨迹页。 */
export function routeToSpreadIndex(route: Route): number {
  switch (route.page) {
    case "home":
    case "chat":
      return 0;
    case "timeline":
    case "reviews":
    case "attention":
    case "activities":
      return 1;
    case "memory":
      return 2;
    case "devices":
      return 3;
    case "model-usage":
      return 4;
    case "system":
      return 5;
  }
}

/** 把快照映射为猫的动作，休息状态优先于前台任务。 */
export function agentStateToCatMood(agent: AgentView, snapshot: Snapshot | null): CatMood {
  if (snapshot?.devices.some((d) => d.kind === "bed" && (d.state.resting === true || d.state.state === "resting"))) {
    return "resting";
  }
  switch (agent.state) {
    case "acting":
      return "loading";
    case "reasoning":
      return "thinking";
    case "perceiving":
    case "waiting-external":
      return "listening";
    case "paused":
      return "resting";
    case "completed":
      return "done";
    default:
      return "idle";
  }
}

/** 将统计量缩写为千或百万单位。 */
export function formatCompact(n: number): string {
  if (!Number.isFinite(n)) return "0";
  const abs = Math.abs(n);
  if (abs >= 1_000_000) return `${(n / 1_000_000).toFixed(abs >= 10_000_000 ? 1 : 2)}M`;
  if (abs >= 1_000) return `${(n / 1_000).toFixed(abs >= 100_000 ? 0 : 1)}k`;
  return String(Math.round(n));
}

/** 将比率显示为百分比，未提供时保留空值语义。 */
export function formatRate(rate: number | null): string {
  if (rate === null || !Number.isFinite(rate)) return "—";
  return `${(rate * 100).toFixed(1)}%`;
}

/** 按延迟量级切换毫秒或秒。 */
export function formatLatency(ms: number | null): string {
  if (ms === null || !Number.isFinite(ms)) return "—";
  if (ms >= 1000) return `${(ms / 1000).toFixed(2)}s`;
  return `${Math.round(ms)}ms`;
}

/** 按二进制单位显示文件与存储大小。 */
export function formatBytes(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes <= 0) return "0 B";
  const units = ["B", "KB", "MB", "GB"];
  let v = bytes;
  let i = 0;
  while (v >= 1024 && i < units.length - 1) {
    v /= 1024;
    i++;
  }
  return `${v >= 100 || i === 0 ? v.toFixed(0) : v.toFixed(1)} ${units[i]}`;
}

/** 将宿主时间戳或时间串转换为本地时分。 */
export function formatHHMM(ts: number | string | null | undefined): string {
  if (ts === null || ts === undefined) return "";
  const d = typeof ts === "number" ? new Date(ts > 1e12 ? ts : ts * 1000) : new Date(ts);
  if (Number.isNaN(d.getTime())) return typeof ts === "string" ? ts.slice(11, 16) : "";
  return `${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`;
}

/** 将宿主时间戳或时间串转换为本地月日和时分。 */
export function formatDateTime(ts: number | string | null | undefined): string {
  if (ts === null || ts === undefined) return "—";
  const d = typeof ts === "number" ? new Date(ts > 1e12 ? ts : ts * 1000) : new Date(ts);
  if (Number.isNaN(d.getTime())) return String(ts);
  const mm = String(d.getMonth() + 1).padStart(2, "0");
  const dd = String(d.getDate()).padStart(2, "0");
  const hh = String(d.getHours()).padStart(2, "0");
  const mi = String(d.getMinutes()).padStart(2, "0");
  return `${mm}-${dd} ${hh}:${mi}`;
}

/** 拆分能力命名空间与函数名，供回执分别着色。 */
export function formatCallParts(path: string): { ns: string; fn: string } {
  const idx = path.lastIndexOf(".");
  return idx >= 0 ? { ns: path.slice(0, idx + 1), fn: path.slice(idx + 1) } : { ns: "", fn: path };
}
