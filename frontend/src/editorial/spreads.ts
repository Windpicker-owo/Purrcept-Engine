import type { CatMood, HostPose, MascotVariant } from "../cat3d/engine";
    import type { Snapshot } from "../contracts";
    import type { AgentView } from "../model/agent";
    import type { Page, Route } from "../model/routes";

    export interface SpreadDef {
      readonly index: number;
      readonly id: string;
      readonly num: string;
      readonly label: string;
      readonly cutout: number;
      readonly onPaper: boolean;
      readonly pose: HostPose;
      readonly defaultPage: Page;
    }

    export const SPREADS: readonly SpreadDef[] = [
      {
        index: 0,
        id: "live",
        num: "01",
        label: "迎客",
        cutout: 20,
        onPaper: false,
        defaultPage: "home",
        pose: { yaw: 0, pitch: 0.02, roll: 0, gazeX: 0, gazeY: 0, eyeKey: "calm", blush: 0, pointerScale: 0.88 },
      },
      {
        index: 1,
        id: "trace",
        num: "02",
        label: "轨迹",
        cutout: 20,
        onPaper: false,
        defaultPage: "reviews",
        pose: { yaw: 0.46, pitch: 0.05, roll: 0.09, gazeX: 0.44, gazeY: 0.08, eyeKey: "inspect", blush: 0, earL: 0.42, earR: 0.08, pointerScale: 0.22 },
      },
      {
        index: 2,
        id: "memory",
        num: "03",
        label: "日记",
        cutout: 20,
        onPaper: false,
        defaultPage: "memory",
        pose: { yaw: -0.46, pitch: 0.17, roll: -0.15, gazeX: -0.44, gazeY: 0.2, eyeKey: "shy", blush: 1.0, earL: -0.28, earR: -0.18, earBack: 0.5, earSplay: 0.56, pointerScale: 0.18 },
      },
      {
        index: 3,
        id: "senses",
        num: "04",
        label: "感官",
        cutout: 20,
        onPaper: false,
        defaultPage: "devices",
        pose: { yaw: 0, pitch: -0.02, roll: 0.02, gazeX: 0, gazeY: 0, eyeKey: "curious", blush: 0, earL: 0.52, earR: 0.58, pointerScale: 0.36 },
      },
      {
        index: 4,
        id: "usage",
        num: "05",
        label: "用量",
        cutout: 20,
        onPaper: false,
        defaultPage: "model-usage",
        pose: { yaw: 0.36, pitch: -0.14, roll: -0.07, gazeX: 0.36, gazeY: -0.15, eyeKey: "happy", blush: 0.3, earL: 0.65, earR: 0.65, pointerScale: 0.2 },
      },
      {
        index: 5,
        id: "settings",
        num: "06",
        label: "设置",
        cutout: 20,
        onPaper: true,
        defaultPage: "system",
        pose: { yaw: -0.22, pitch: -0.04, roll: 0.13, gazeX: -0.2, gazeY: -0.02, eyeKey: "calm", blush: 0.18, earL: 0.42, earR: 0.2, pointerScale: 0.28 },
      },
    ];

    export interface SubjectSummary {
      readonly subjectId: string;
      readonly name: string;
      readonly mascotVariant: MascotVariant;
      readonly phase: string;
    }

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

    export function formatCompact(n: number): string {
      if (!Number.isFinite(n)) return "0";
      const abs = Math.abs(n);
      if (abs >= 1_000_000) return `${(n / 1_000_000).toFixed(abs >= 10_000_000 ? 1 : 2)}M`;
      if (abs >= 1_000) return `${(n / 1_000).toFixed(abs >= 100_000 ? 0 : 1)}k`;
      return String(Math.round(n));
    }

    export function formatRate(rate: number | null): string {
      if (rate === null || !Number.isFinite(rate)) return "—";
      return `${(rate * 100).toFixed(1)}%`;
    }

    export function formatLatency(ms: number | null): string {
      if (ms === null || !Number.isFinite(ms)) return "—";
      if (ms >= 1000) return `${(ms / 1000).toFixed(2)}s`;
      return `${Math.round(ms)}ms`;
    }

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

    export function formatHHMM(ts: number | string | null | undefined): string {
      if (ts === null || ts === undefined) return "";
      const d = typeof ts === "number" ? new Date(ts > 1e12 ? ts : ts * 1000) : new Date(ts);
      if (Number.isNaN(d.getTime())) return typeof ts === "string" ? ts.slice(11, 16) : "";
      return `${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`;
    }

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

    export function formatCallParts(path: string): { ns: string; fn: string } {
      const idx = path.lastIndexOf(".");
      return idx >= 0 ? { ns: path.slice(0, idx + 1), fn: path.slice(idx + 1) } : { ns: "", fn: path };
    }
    