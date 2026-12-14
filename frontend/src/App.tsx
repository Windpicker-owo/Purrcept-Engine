/** 连接当前主体、快照与页面路由。配置预览和显示偏好由外壳共享。 */
import { useCallback, useEffect, useState, useSyncExternalStore, type ReactElement } from "react";
    import { flushSync } from "react-dom";
    import { normalizePalette, normalizeVariant, type MascotPalette, type MascotVariant } from "./cat3d/engine";
    import { isSnapshotDelayed, PanelClient } from "./client";
    import { EditorialDeck } from "./editorial/EditorialDeck";
    import type { SubjectSummary } from "./editorial/spreads";
    import { agentView, type AgentView } from "./model/agent";
    import { attentionItems } from "./model/attention";
    import { parseRoute, routeHref, type Route } from "./model/routes";

    export type { SubjectSummary } from "./editorial/spreads";

    export interface ConfigAlert {
      readonly validationError: string | null;
      readonly placeholderWarnings: readonly string[];
    }

    function useRoute(): Route {
      const [route, setRoute] = useState(() => parseRoute(window.location.hash));
      useEffect(() => {
        const changed = (): void => setRoute(parseRoute(window.location.hash));
        // 历史记录同时改变主体查询参数和片段时，浏览器可能只触发 popstate。
        window.addEventListener("hashchange", changed);
        window.addEventListener("popstate", changed);
        return () => {
          window.removeEventListener("hashchange", changed);
          window.removeEventListener("popstate", changed);
        };
      }, []);
      return route;
    }

    /** 按主体切换客户端，维护可见页面所需的快照与角色信息。 */
    export function App({
      client: initialClient,
      subjects = [],
      subjectInfos = [],
      createClient,
    }: {
      client: PanelClient;
      subjects?: readonly string[];
      subjectInfos?: readonly SubjectSummary[];
      createClient?: (subjectId: string | null) => PanelClient;
    }): ReactElement {
      const [activeClient, setActiveClient] = useState<PanelClient>(initialClient);
      const state = useSyncExternalStore(activeClient.subscribe, activeClient.getState);
      const route = useRoute();

      const normalizedInfos: readonly SubjectSummary[] =
        subjectInfos.length > 0
          ? subjectInfos
          : subjects.map((id) => ({ subjectId: id, name: id, mascotVariant: "classic", mascotPalette: "cobalt", phase: "running" }));

      const currentSubjectId = activeClient.subjectId ?? normalizedInfos[0]?.subjectId ?? null;
      const currentInfo = normalizedInfos.find((s) => s.subjectId === currentSubjectId);

      const [botName, setBotName] = useState(
        currentInfo?.name && currentInfo.name !== currentInfo.subjectId ? currentInfo.name : "",
      );
      const [mascotVariant, setMascotVariant] = useState<MascotVariant>(currentInfo?.mascotVariant ?? "classic");
      const [mascotPalette, setMascotPalette] = useState<MascotPalette>(currentInfo?.mascotPalette ?? "cobalt");
      const [dark, setDark] = useState<boolean>(() => {
        try { return window.localStorage.getItem("purrcept.ui.dark") === "1"; } catch { return false; }
      });
      const [reduceMotion, setReduceMotion] = useState(() =>
        window.matchMedia("(prefers-reduced-motion: reduce)").matches);

      useEffect(() => {
        const query = window.matchMedia("(prefers-reduced-motion: reduce)");
        const syncMotion = (): void => setReduceMotion(query.matches);
        query.addEventListener("change", syncMotion);
        return () => query.removeEventListener("change", syncMotion);
      }, []);

      const toggleDark = useCallback((): void => {
        const next = !dark;
        try {
          window.localStorage.setItem("purrcept.ui.dark", next ? "1" : "0");
        } catch {
          // 隐私模式下仍允许本次会话切换配色。
        }

        if (reduceMotion || !document.startViewTransition) {
          setDark(next);
          return;
        }
        // 在浏览器采集新画面前同步提交配色，避免揭开动画中出现两套主题混色。
        document.startViewTransition(() => flushSync(() => setDark(next)));
      }, [dark, reduceMotion]);

      const toggleReduceMotion = useCallback((): void => { setReduceMotion((prev) => !prev); }, []);

      const switchSubject = useCallback((subjectId: string): void => {
        const info = normalizedInfos.find((s) => s.subjectId === subjectId);
        if (info) {
          setBotName(info.name && info.name !== info.subjectId ? info.name : info.subjectId);
          setMascotVariant(normalizeVariant(info.mascotVariant));
          setMascotPalette(normalizePalette(info.mascotPalette));
        }
        try {
          const url = new URL(window.location.href);
          url.searchParams.set("subject", subjectId);
          window.history.replaceState(null, "", url.toString());
        } catch {}
        if (createClient) {
          setActiveClient(createClient(subjectId));
        } else {
          const url = new URL(window.location.href);
          url.searchParams.set("subject", subjectId);
          url.hash = routeHref({ page: "home", id: null });
          window.location.assign(url);
        }
      }, [createClient, normalizedInfos]);

      useEffect(() => {
        if (!createClient || normalizedInfos.length < 2) return;
        // 前进和后退可能同时恢复旧的查询参数与页面，切换客户端后才能向该主体提交控制。
        const followHistory = (): void => {
          const requested = new URL(window.location.href).searchParams.get("subject") ?? initialClient.subjectId;
          if (requested && requested !== currentSubjectId && normalizedInfos.some((info) => info.subjectId === requested)) {
            switchSubject(requested);
          }
        };
        window.addEventListener("popstate", followHistory);
        return () => window.removeEventListener("popstate", followHistory);
      }, [createClient, currentSubjectId, initialClient, normalizedInfos, switchSubject]);

      useEffect(() => {
        void activeClient.refresh();
        const interval = window.setInterval(() => {
          if (document.visibilityState === "visible") void activeClient.refresh();
        }, 2000);
        const visible = (): void => { if (document.visibilityState === "visible") void activeClient.refresh(); };
        document.addEventListener("visibilitychange", visible);
        return () => { window.clearInterval(interval); document.removeEventListener("visibilitychange", visible); };
      }, [activeClient]);

      useEffect(() => {
        let active = true;
        const syncPersona = async (): Promise<void> => {
          try {
            const cfg = await activeClient.loadConfig();
            if (!active) return;
            if (cfg.available) {
              setMascotVariant(normalizeVariant(cfg.subject.character.mascot_variant));
              setMascotPalette(normalizePalette(cfg.subject.character.mascot_palette));
              if (cfg.subject.character.name.trim()) { setBotName(cfg.subject.character.name.trim()); return; }
            }
          } catch {}
          if (!state.online) return;
          try {
            const feed = await activeClient.chatFeed(1);
            if (!active) return;
            setMascotVariant(normalizeVariant(feed.mascot_variant));
            setMascotPalette(normalizePalette(feed.mascot_palette));
            const candidate = feed.character_name.trim();
            if (candidate && candidate !== "主体") setBotName(candidate);
          } catch {}
        };
        void syncPersona();
        return () => { active = false; };
      }, [activeClient, state.online, state.snapshot?.instance_id]);

      const attention = attentionItems(state.snapshot, state.entries);
      const connecting = state.snapshot === null && state.error === null;
      const currentAgent = agentView(state.snapshot, state.online || connecting, attention);
      const snapshotDelayed = isSnapshotDelayed(state);
      let agent: AgentView = currentAgent;
      if (snapshotDelayed) {
        agent = {
          state: state.observedHealth?.can_process ? "warning" : "failed",
          headline: state.observedHealth?.can_process ? "状态更新延迟" : "主体已停止处理",
          detail: "本机服务仍可响应，等待最新状态。",
          focus: null,
        };
      } else if (state.snapshot === null && state.startup) {
        const failed = state.startup.phase === "failed";
        agent = {
          state: failed ? "failed" : "waiting-external",
          headline: failed ? "启动失败" : "Engine 正在启动",
          detail: failed ? "请查看终端日志或前往「设置」检查配置。" : "配置与设备准备完成后即可接收新的工作。",
          focus: null,
        };
      }

      useEffect(() => {
        document.title = botName ? `${agent.headline} · ${botName} · Purrcept` : `${agent.headline} · Purrcept`;
      }, [agent.headline, botName]);

      const alertBanner =
        !state.online && !connecting
          ? snapshotDelayed
            ? `状态更新延迟${state.error ? `（${state.error}）` : ""}`
            : state.snapshot
              ? `与本机服务连接中断${state.error ? `：${state.error}` : ""}`
              : `正在等待本机服务${state.error ? `：${state.error}` : ""}`
          : null;

      return (
        <EditorialDeck
          client={activeClient} state={state} agent={agent} attention={attention} route={route}
          botName={botName} mascotVariant={mascotVariant} mascotPalette={mascotPalette} subjectInfos={normalizedInfos}
          currentSubjectId={currentSubjectId} dark={dark} reduceMotion={reduceMotion} alertBanner={alertBanner}
          onBotNamePreview={setBotName} onVariantPreview={setMascotVariant} onPalettePreview={setMascotPalette} onSwitchSubject={switchSubject}
          onToggleDark={toggleDark} onToggleReduceMotion={toggleReduceMotion} onRefresh={() => void activeClient.refresh()}
        />
      );
    }
