/**
     * 产品外壳（Editorial Host 16-editorial-dense 定案）：
     * - 6 域极简刻度导轨＋海报级迎客封面＋杂志对页工作台＋06 设置右侧 LIVE MIRROR；
     * - 100% 保留全部 10 条历史 hash 路由与真实后端 API 读写能力；
     * - 角色名与 6 款猫头形象变体均由后端 purrcept.toml /api/config 与 /api/subjects 持久化同步。
     */
    import { useCallback, useEffect, useState, useSyncExternalStore, type ReactElement } from "react";
    import { breakpoints, Button, CelProvider, Feedback, Sheet } from "@purrcept/cel";
    import type { PanelClient, PanelState } from "./client";
    import { isSnapshotDelayed } from "./client";
    import { normalizeVariant, type MascotVariant } from "./cat3d/engine";
    import { agentView, type AgentView } from "./model/agent";
    import { attentionItems } from "./model/attention";
    import { createReviewWorkspace } from "./model/review-workspace";
    import { PAGES, parseRoute, routeHref, type Page, type Route } from "./model/routes";
    import { controlId } from "./model/timeline";
    import { Activities } from "./pages/Activities";
    import { Attention } from "./pages/Attention";
    import { Chat } from "./pages/Chat";
    import { DeviceDetail, Devices } from "./pages/Devices";
    import { Memory } from "./pages/Memory";
    import { ModelUsagePage } from "./pages/ModelUsage";
    import { Reviews } from "./pages/Reviews";
    import { System } from "./pages/System";
    import { Timeline } from "./pages/Timeline";
    import { activityReason, mark } from "./semantics";
    import { duration, StateMark, TechDetails, Unavailable } from "./ui/common";
    import { ActionDetail, ControlDetail } from "./ui/details";
    import { EditorialShell, EditorialWelcome, type SubjectSummary } from "./ui/EditorialShell";
    import { useMediaQuery } from "./ui/Navigation";

    export type { SubjectSummary } from "./ui/EditorialShell";

    function useRoute(): [Route, (route: Route) => void] {
      const [route, setRoute] = useState(() => parseRoute(window.location.hash));
      useEffect(() => {
        const changed = (): void => setRoute(parseRoute(window.location.hash));
        window.addEventListener("hashchange", changed);
        return () => window.removeEventListener("hashchange", changed);
      }, []);
      const go = useCallback((next: Route): void => {
        window.location.hash = routeHref(next);
      }, []);
      return [route, go];
    }

    function Selection({
      route,
      state,
      client,
      go,
    }: {
      route: Route;
      state: PanelState;
      client: PanelClient;
      go: (route: Route) => void;
    }): ReactElement | null {
      const s = state.snapshot;
      const id = route.id;
      if (id === null) return null;
      if (route.page === "timeline") {
        const entry = state.entries.find((item) => controlId(item) === id);
        if (entry) return <ControlDetail entry={entry} client={client} state={state} open={(actionId) => go({ page: "timeline", id: actionId })} />;
        const action =
          s?.recent_actions.find((item) => item.action_id === id) ??
          state.entries.find((item) => item.result?.action?.action_id === id)?.result?.action ??
          undefined;
        return action ? (
          <>
            <Button variant="secondary" onClick={() => go({ page: "reviews", id })}>
              审查刺激与行动
            </Button>
            <ActionDetail action={action} snapshot={s} />
          </>
        ) : (
          <Unavailable>这条记录已经不在最近的列表中。</Unavailable>
        );
      }
      if (route.page === "devices") {
        if (id === "studio" || id === "live2d") return null;
        const device = s?.devices.find((item) => item.instance_id === id);
        if (!device) return <Unavailable>这个设备当前没有启用。</Unavailable>;
        return <DeviceDetail client={client} state={state} device={device} />;
      }
      if (route.page === "activities") {
        const activity = s?.activities.find((item) => item.activity_id === id);
        if (!activity) return <Unavailable>这项活动已经不在列表中。</Unavailable>;
        const resume = activityReason(activity, "resume");
        return (
          <div className="detail">
            <h2>{activity.goal}</h2>
            <StateMark {...mark(activity.state)} />
            <p>还剩 {duration(activity.remaining_seconds)}</p>
            {resume !== undefined && activity.state === "paused" ? <p className="muted">{resume}</p> : null}
            <TechDetails
              items={[
                ["活动 ID", activity.activity_id],
                ["类型", activity.definition],
                ["状态", activity.state],
                ["最近命令", activity.last_command?.command],
                ["命令状态", activity.last_command?.status],
              ]}
            />
          </div>
        );
      }
      return null;
    }

    export interface ConfigAlert {
      readonly validationError: string | null;
      readonly placeholderWarnings: readonly string[];
    }

    const OFFLINE_CAPABLE_PAGES: readonly Page[] = ["home", "system", "memory", "devices", "model-usage"];

    export function App({
      client,
      subjects = [],
      subjectInfos = [],
    }: {
      client: PanelClient;
      subjects?: readonly string[];
      subjectInfos?: readonly SubjectSummary[];
    }): ReactElement {
      const state = useSyncExternalStore(client.subscribe, client.getState);
      const [route, go] = useRoute();
      const narrow = useMediaQuery(breakpoints.inspector);
      const [reviewWorkspace] = useState(createReviewWorkspace);

      const normalizedInfos: readonly SubjectSummary[] =
        subjectInfos.length > 0
          ? subjectInfos
          : subjects.map((id) => ({ subjectId: id, name: id, mascotVariant: "classic", phase: "running" }));
      const currentInfo = normalizedInfos.find((s) => s.subjectId === client.subjectId);

      const [botName, setBotName] = useState(currentInfo?.name && currentInfo.name !== currentInfo.subjectId ? currentInfo.name : "");
      const [mascotVariant, setMascotVariant] = useState<MascotVariant>(currentInfo?.mascotVariant ?? "classic");
      const [configAlert, setConfigAlert] = useState<ConfigAlert | null>(null);
      const [rafSleeping, setRafSleeping] = useState(false);
      const [dark, setDark] = useState<boolean>(() => {
        try { return window.localStorage.getItem("purrcept.ui.dark") === "1"; } catch { return false; }
      });
      const [reduceMotion, setReduceMotion] = useState<boolean>(() => {
        try { return window.matchMedia("(prefers-reduced-motion: reduce)").matches; } catch { return false; }
      });

      useEffect(() => { document.body.classList.toggle("ed-night-body", dark); return () => document.body.classList.remove("ed-night-body"); }, [dark]);

      const toggleDark = useCallback((): void => {
        setDark((prev) => {
          const next = !prev;
          try { window.localStorage.setItem("purrcept.ui.dark", next ? "1" : "0"); } catch {}
          return next;
        });
      }, []);

      const toggleReduceMotion = useCallback((): void => {
        setReduceMotion((prev) => !prev);
      }, []);

      const switchSubject = useCallback((subjectId: string): void => {
        const url = new URL(window.location.href);
        url.searchParams.set("subject", subjectId);
        url.hash = routeHref({ page: "home", id: null });
        window.location.assign(url);
      }, []);

      useEffect(() => {
        void client.refresh();
        const interval = window.setInterval(() => {
          if (document.visibilityState === "visible") void client.refresh();
        }, 2000);
        const visible = (): void => {
          if (document.visibilityState === "visible") void client.refresh();
        };
        document.addEventListener("visibilitychange", visible);
        return () => {
          window.clearInterval(interval);
          document.removeEventListener("visibilitychange", visible);
        };
      }, [client]);

      useEffect(() => {
        let active = true;
        const syncPersona = async (): Promise<void> => {
          try {
            const cfg = await client.loadConfig();
            if (!active) return;
            if (cfg.available) {
              if (cfg.validation_error || cfg.placeholder_warnings.length > 0) {
                setConfigAlert({ validationError: cfg.validation_error, placeholderWarnings: cfg.placeholder_warnings });
              } else {
                setConfigAlert(null);
              }
              setMascotVariant(normalizeVariant(cfg.subject.character.mascot_variant));
              if (cfg.subject.character.name.trim()) {
                setBotName(cfg.subject.character.name.trim());
                return;
              }
            }
          } catch {
            // 离线或最小测试替身未挂载 /api/config 时继续尝试 /api/chat
          }
          if (!state.online) return;
          try {
            const feed = await client.chatFeed(1);
            if (!active) return;
            setMascotVariant(normalizeVariant(feed.mascot_variant));
            const candidate = feed.character_name.trim();
            if (candidate && candidate !== "主体") setBotName(candidate);
          } catch {
            // 优雅回退
          }
        };
        void syncPersona();
        return () => { active = false; };
      }, [client, state.online, state.snapshot?.instance_id]);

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

      const current = PAGES.find((item) => item.id === route.page);
      const isDeviceStudioSubroute = route.page === "devices" && (route.id === "studio" || route.id === "live2d");
      const inspectable = ["timeline", "devices", "activities"].includes(route.page) && !isDeviceStudioSubroute;
      const hasSelection = route.id !== null && inspectable;
      const closeInspector = (): void => go({ page: route.page, id: null });

      const renderPage = (): ReactElement => {
        if (state.snapshot === null && !OFFLINE_CAPABLE_PAGES.includes(route.page)) {
          return (
            <section className="ed-offline-wait">
              <h2>{current?.label}</h2>
              <p className="page-intro">正在等待本机服务完成启动。你也可以先前往「设置」检查配置或「日记」浏览手账。</p>
            </section>
          );
        }
        switch (route.page) {
          case "home":
            return (
              <EditorialWelcome
                client={client}
                state={state}
                agent={agent}
                attention={attention}
                botName={botName}
                mascotVariant={mascotVariant}
                subjectInfos={normalizedInfos}
                reduceMotion={reduceMotion}
                onSleepChange={setRafSleeping}
                onSwitchSubject={switchSubject}
                go={go}
              />
            );
          case "chat":
            return <Chat client={client} state={state} botName={botName} onBotNameChange={setBotName} go={go} />;
          case "memory":
            return <Memory client={client} selected={route.id} botName={botName} go={go} />;
          case "attention":
            return <Attention items={attention} go={go} />;
          case "timeline":
            return <Timeline state={state} selected={route.id} go={go} />;
          case "reviews":
            return <Reviews client={client} state={state} selected={route.id} go={go} workspace={reviewWorkspace} />;
          case "devices":
            return <Devices client={client} state={state} selected={route.id} go={go} />;
          case "activities":
            return <Activities client={client} state={state} selected={route.id} go={go} />;
          case "model-usage":
            return <ModelUsagePage client={client} botName={botName} go={go} />;
          case "system":
            return (
              <System
                state={state}
                client={client}
                onBotNameChange={setBotName}
                onMascotVariantChange={setMascotVariant}
                onConfigAlertChange={setConfigAlert}
                go={go}
              />
            );
        }
      };

      const banner = (
        <>
          {!state.online && !connecting ? (
            <Feedback
              state="warning"
              scope="system"
              urgency="passive"
              persistence="until-resolved"
              title={snapshotDelayed ? "本机服务可连接，状态更新延迟" : state.snapshot ? "与本机服务的连接中断" : "正在等待本机服务"}
            >
              {snapshotDelayed
                ? "正在重试读取状态；取得最新状态前控制操作暂停。"
                : state.snapshot
                  ? "页面显示的是断开前的状态，控制操作已暂停。"
                  : "正在初始化或等待 Engine 响应；你仍可在「设置」中检查与保存配置文件。"}
              {state.error ? ` ${state.error}` : ""}
            </Feedback>
          ) : null}
          {configAlert && route.page !== "system" ? (
            <Feedback state="warning" scope="region" urgency="passive" persistence="until-resolved" title="配置需要检查">
              {configAlert.validationError ?? `发现 ${configAlert.placeholderWarnings.length} 项占位配置，可前往「设置」完善。`}
            </Feedback>
          ) : null}
          {state.storageError ? (
            <Feedback state="warning" scope="region" urgency="passive" persistence="retained" title="操作记录没有保存到浏览器">
              {state.storageError}
            </Feedback>
          ) : null}
          {state.controlError ? (
            <Feedback state="warning" scope="region" urgency="passive" persistence="until-resolved" title="操作等待名额已满">
              {state.controlError}
            </Feedback>
          ) : null}
        </>
      );

      const inspector = !narrow ? (
        hasSelection ? (
          <aside className="ed-inspector" aria-label="详情">
            <div className="ed-inspector-head">
              <span className="eyebrow">详情</span>
              <Button variant="ghost" onClick={closeInspector}>关闭</Button>
            </div>
            <div key={route.id} className="pc-enter">
              <Selection route={route} state={state} client={client} go={go} />
            </div>
          </aside>
        ) : null
      ) : (
        <Sheet open={hasSelection} onOpenChange={(open) => { if (!open) closeInspector(); }} title={current?.label ?? "详情"} description="详情">
          <Selection route={route} state={state} client={client} go={go} />
        </Sheet>
      );

      return (
        <CelProvider>
          <EditorialShell
            route={route}
            go={go}
            state={state}
            agent={agent}
            attention={attention}
            botName={botName}
            mascotVariant={mascotVariant}
            subjectInfos={normalizedInfos}
            currentSubjectId={client.subjectId}
            dark={dark}
            onToggleDark={toggleDark}
            reduceMotion={reduceMotion}
            onToggleReduceMotion={toggleReduceMotion}
            rafSleeping={rafSleeping}
            onSleepChange={setRafSleeping}
            onSwitchSubject={switchSubject}
            onRefresh={() => void client.refresh()}
            banner={banner}
            inspector={inspector}
          >
            {renderPage()}
          </EditorialShell>
        </CelProvider>
      );
    }
    