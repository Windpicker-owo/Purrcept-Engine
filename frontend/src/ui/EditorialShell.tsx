/**
     * Purrcept Editorial Host 外壳（16-editorial-dense 定案落地）：
     * - 左侧 Codex 风格极淡主副刻度导轨（6 域导航，无损承载全部 10 条历史路由）；
     * - 01 迎客海报封面：大尺寸 3D 活猫头（6 变体＋按需 rAF 休眠）＋思源粗黑切口叠压大名＋实时脉搏＋仅多主体右侧单向切换箭头；
     * - 02–06 杂志对页工作台：每页配固定视角锥与专属神态猫头，06 设置右侧常驻 LIVE MIRROR 实时试妆镜。
     */
    import { useEffect, useMemo, useState, type FormEvent, type ReactElement, type ReactNode } from "react";
    import type { PanelClient, PanelState } from "../client";
    import { CAT_VARIANTS, type CatMood, type HostPose, type MascotVariant } from "../cat3d/engine";
    import { CatHead } from "../cat3d/CatHead";
    import type { AgentView } from "../model/agent";
    import type { AttentionItem } from "../model/attention";
    import { routeHref, type Page, type Route } from "../model/routes";

    export interface SubjectSummary {
      readonly subjectId: string;
      readonly name: string;
      readonly mascotVariant: MascotVariant;
      readonly phase: string;
    }

    export type DomainId = "live" | "trace" | "memory" | "senses" | "usage" | "settings";

    export interface DomainMeta {
      readonly id: DomainId;
      readonly num: string;
      readonly label: string;
      readonly defaultPage: Page;
      readonly pages: readonly Page[];
      readonly subtitle: string;
      readonly pose: HostPose;
    }

    export const DOMAINS: readonly DomainMeta[] = [
      {
        id: "live",
        num: "01",
        label: "迎客",
        defaultPage: "home",
        pages: ["home", "chat"],
        subtitle: "海报级房主迎客与三层降噪实时对话",
        pose: { yaw: 0, pitch: 0.02, roll: 0, gazeX: 0, gazeY: 0, eyeKey: "calm", blush: 0, pointerScale: 0.85 },
      },
      {
        id: "trace",
        num: "02",
        label: "轨迹",
        defaultPage: "reviews",
        pages: ["reviews", "timeline", "activities", "attention"],
        subtitle: "眯眼核对每步真实回执、行动链、后台活动与人工行为审查",
        pose: { yaw: 0.44, pitch: 0.04, roll: 0.08, gazeX: 0.42, gazeY: 0.06, eyeKey: "inspect", blush: 0, earL: 0.42, earR: 0.08, pointerScale: 0.2 },
      },
      {
        id: "memory",
        num: "03",
        label: "日记",
        defaultPage: "memory",
        pages: ["memory"],
        subtitle: "亲笔随笔、后台整理记忆与可执行技能",
        pose: { yaw: -0.44, pitch: 0.16, roll: -0.14, gazeX: -0.42, gazeY: 0.18, eyeKey: "shy", blush: 0.95, earL: -0.25, earR: -0.16, earBack: 0.48, earSplay: 0.52, pointerScale: 0.18 },
      },
      {
        id: "senses",
        num: "04",
        label: "感官",
        defaultPage: "devices",
        pages: ["devices"],
        subtitle: "通讯通道、宿主机、声线调音室、Live2D 与手机伴侣",
        pose: { yaw: 0, pitch: -0.02, roll: 0.02, gazeX: 0, gazeY: 0, eyeKey: "curious", blush: 0, earL: 0.5, earR: 0.55, pointerScale: 0.34 },
      },
      {
        id: "usage",
        num: "05",
        label: "用量",
        defaultPage: "model-usage",
        pages: ["model-usage"],
        subtitle: "模型调用次数、Prompt 缓存命中、延迟与消耗明细",
        pose: { yaw: 0.34, pitch: -0.12, roll: -0.06, gazeX: 0.34, gazeY: -0.14, eyeKey: "happy", blush: 0.3, earL: 0.6, earR: 0.6, pointerScale: 0.2 },
      },
      {
        id: "settings",
        num: "06",
        label: "设置",
        defaultPage: "system",
        pages: ["system"],
        subtitle: "角色身份、3D 猫头变体、模型分工、插件与存储健康",
        pose: { yaw: -0.22, pitch: -0.04, roll: 0.12, gazeX: -0.2, gazeY: -0.02, eyeKey: "calm", blush: 0.18, earL: 0.4, earR: 0.2, pointerScale: 0.28 },
      },
    ];

    const TRACE_SUBTABS: readonly { page: Page; label: string }[] = [
      { page: "reviews", label: "行为审查" },
      { page: "timeline", label: "行动记录" },
      { page: "activities", label: "后台活动" },
      { page: "attention", label: "待处理" },
    ];

    export function domainForPage(page: Page): DomainMeta {
      return DOMAINS.find((d) => d.pages.includes(page)) ?? DOMAINS[0]!;
    }

    export function agentStateToCatMood(agent: AgentView, snapshot: PanelState["snapshot"]): CatMood {
      if (snapshot?.phase === "paused") return "resting";
      switch (agent.state) {
        case "acting":
          return "loading";
        case "reasoning":
          return "thinking";
        case "perceiving":
          return "listening";
        case "completed":
          return "done";
        case "paused":
          return "resting";
        default:
          return "idle";
      }
    }

    export interface EditorialWelcomeProps {
      client: PanelClient;
      state: PanelState;
      agent: AgentView;
      attention: readonly AttentionItem[];
      botName: string;
      mascotVariant: MascotVariant;
      subjectInfos: readonly SubjectSummary[];
      reduceMotion: boolean;
      onSleepChange: (sleeping: boolean) => void;
      onSwitchSubject: (subjectId: string) => void;
      go: (route: Route) => void;
    }

    export function EditorialWelcome({
      client,
      state,
      agent,
      attention,
      botName,
      mascotVariant,
      subjectInfos,
      reduceMotion,
      onSleepChange,
      onSwitchSubject,
      go,
    }: EditorialWelcomeProps): ReactElement {
      const [draft, setDraft] = useState("");
      const [sending, setSending] = useState(false);
      const [sendError, setSendError] = useState<string | null>(null);
      const [arrowHovered, setArrowHovered] = useState(false);
      const [spinSignal, setSpinSignal] = useState(0);

      const displayName = botName.trim() || client.subjectId || "Purrcept";
      const mood = agentStateToCatMood(agent, state.snapshot);

      const multiSubject = subjectInfos.length > 1;
      const currentIdx = useMemo(() => {
        const idx = subjectInfos.findIndex((s) => s.subjectId === client.subjectId);
        return idx >= 0 ? idx : 0;
      }, [subjectInfos, client.subjectId]);
      const nextSubject = multiSubject ? subjectInfos[(currentIdx + 1) % subjectInfos.length] : undefined;

      const recentActionsCount = state.snapshot?.recent_actions.length ?? 0;
      const devices = state.snapshot?.devices ?? [];
      const activeDevicesCount = devices.filter((d) => d.state.state === "running" || d.state.state === "ready" || d.state.state === "listening" || d.state.state === "online").length;
      const activeActivities = (state.snapshot?.activities ?? []).filter((a) => a.state === "running" || a.state === "paused").length;

      const handleQuickSend = async (e: FormEvent): Promise<void> => {
        e.preventDefault();
        const text = draft.trim();
        if (!text || sending) return;
        setSending(true);
        setSendError(null);
        try {
          await client.sendChat(text);
          setDraft("");
          go({ page: "chat", id: null });
        } catch (err) {
          setSendError(err instanceof Error ? err.message : String(err));
        } finally {
          setSending(false);
        }
      };

      const triggerNextSubject = (): void => {
        if (!nextSubject) return;
        setSpinSignal((n) => n + 1);
        window.setTimeout(() => onSwitchSubject(nextSubject.subjectId), reduceMotion ? 0 : 180);
      };

      return (
        <section className="ed-welcome" aria-label="迎客封面">
          {multiSubject && nextSubject ? (
            <button
              type="button"
              className={`ed-subject-arrow ${arrowHovered ? "is-hovered" : ""}`}
              aria-label={`切换到主体 ${nextSubject.name}`}
              onMouseEnter={() => setArrowHovered(true)}
              onMouseLeave={() => setArrowHovered(false)}
              onFocus={() => setArrowHovered(true)}
              onBlur={() => setArrowHovered(false)}
              onClick={triggerNextSubject}
            >
              <span className="ed-subject-arrow-hint">
                <span>{nextSubject.name}</span>
                <i className={`ed-sub-dot ${nextSubject.phase === "paused" ? "resting" : ""}`} aria-hidden="true" />
              </span>
              <svg viewBox="0 0 24 44" width="22" height="40" fill="none" stroke="currentColor" strokeWidth={1.65} strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
                <path d="M8 6 18 22 8 38" />
              </svg>
            </button>
          ) : null}

          <div className="ed-welcome-inner">
            <div className="ed-hero-stack">
              <div className="ed-hero-cat">
                <CatHead
                  variant={mascotVariant}
                  mood={mood}
                  pose={DOMAINS[0]!.pose}
                  size={220}
                  cutoutWidth={20}
                  cutoutColor="var(--ed-ground)"
                  reduceMotion={reduceMotion}
                  spinSignal={spinSignal}
                  gazeOverride={arrowHovered ? { x: 0.78, y: 0.04 } : null}
                  onSleepChange={onSleepChange}
                  ariaLabel={`${displayName} 3D 活猫头：按住可拖转，点击可互动`}
                />
              </div>
              <h1 className="ed-cover-name">{displayName}</h1>
            </div>

            <div className="ed-status-ribbon">
              <span className={`ed-status-badge ${agent.state === "acting" || agent.state === "reasoning" || agent.state === "perceiving" ? "is-live" : ""}`}>
                <i className="ed-badge-dot" aria-hidden="true" />
                <span>{agent.headline}</span>
              </span>
              <span className="ed-status-sep" aria-hidden="true">·</span>
              <span className="ed-status-sub">{agent.detail}</span>
            </div>

            <form className="ed-composer" onSubmit={(e) => void handleQuickSend(e)}>
              <input
                type="text"
                className="ed-composer-input"
                value={draft}
                disabled={sending || !state.online}
                onChange={(e) => setDraft(e.target.value)}
                placeholder={state.online ? `在 WebUI 直接跟 ${displayName} 聊…` : "本机服务连接中，仍可先逛记忆、设备或设置…"}
                aria-label={`向 ${displayName} 发送消息`}
              />
              <button type="submit" className="ed-composer-send" disabled={sending || !draft.trim() || !state.online} aria-label="发送">
                <svg viewBox="0 0 20 20" width="16" height="16" fill="none" stroke="currentColor" strokeWidth={2.1} strokeLinecap="round" strokeLinejoin="round">
                  <path d="M10 15.5V4.5M5.5 9 10 4.5 14.5 9" />
                </svg>
              </button>
            </form>
            {sendError ? <p className="ed-send-error" role="alert">{sendError}</p> : null}

            {multiSubject ? (
              <div className="ed-subject-dots" aria-label="多主体快捷指示">
                {subjectInfos.map((sub, idx) => (
                  <button
                    key={sub.subjectId}
                    type="button"
                    className={`ed-dot-btn ${idx === currentIdx ? "active" : ""}`}
                    title={`${sub.name}（${sub.subjectId}）`}
                    aria-label={`切换到 ${sub.name}`}
                    onClick={() => {
                      if (sub.subjectId !== client.subjectId) onSwitchSubject(sub.subjectId);
                    }}
                  />
                ))}
              </div>
            ) : null}

            <div className="ed-pulse-strip">
              <button type="button" className="ed-pulse-chip" onClick={() => go({ page: attention.length > 0 ? "attention" : "reviews", id: null })}>
                <i className="ed-p-dot orange" aria-hidden="true" />
                <span>{attention.length > 0 ? `${attention.length} 项待处理` : `${recentActionsCount} 条近期轨迹`}</span>
              </button>
              <button type="button" className="ed-pulse-chip" onClick={() => go({ page: "memory", id: null })}>
                <i className="ed-p-dot blush" aria-hidden="true" />
                <span>手账与记忆</span>
              </button>
              <button type="button" className="ed-pulse-chip" onClick={() => go({ page: "devices", id: null })}>
                <i className="ed-p-dot green" aria-hidden="true" />
                <span>{devices.length > 0 ? `${activeDevicesCount}/${devices.length} 感官就绪` : "感官与调音室"}</span>
              </button>
              <button type="button" className="ed-pulse-chip" onClick={() => go({ page: "model-usage", id: null })}>
                <i className="ed-p-dot blue" aria-hidden="true" />
                <span>{activeActivities > 0 ? `${activeActivities} 项后台活动` : "模型用量"}</span>
              </button>
            </div>

            <div className="ed-welcome-actions">
              <button type="button" className="ed-pill-primary" onClick={() => go({ page: "chat", id: null })}>
                <span>展开对话流</span>
                <span aria-hidden="true">→</span>
              </button>
              <button type="button" className="ed-pill-ghost" onClick={() => go({ page: "reviews", id: null })}>
                <span>进入 02 轨迹</span>
              </button>
            </div>
          </div>
        </section>
      );
    }

    export interface EditorialShellProps {
      route: Route;
      go: (route: Route) => void;
      state: PanelState;
      agent: AgentView;
      attention: readonly AttentionItem[];
      botName: string;
      mascotVariant: MascotVariant;
      subjectInfos: readonly SubjectSummary[];
      currentSubjectId: string | null;
      dark: boolean;
      onToggleDark: () => void;
      reduceMotion: boolean;
      onToggleReduceMotion: () => void;
      rafSleeping: boolean;
      onSleepChange: (sleeping: boolean) => void;
      onSwitchSubject: (subjectId: string) => void;
      onRefresh: () => void;
      banner: ReactNode;
      children: ReactNode;
      inspector: ReactNode;
    }

    export function EditorialShell({
      route,
      go,
      state,
      agent,
      attention,
      botName,
      mascotVariant,
      subjectInfos,
      currentSubjectId,
      dark,
      onToggleDark,
      reduceMotion,
      onToggleReduceMotion,
      rafSleeping,
      onSleepChange,
      onSwitchSubject,
      onRefresh,
      banner,
      children,
      inspector,
    }: EditorialShellProps): ReactElement {
      const [cmdOpen, setCmdOpen] = useState(false);
      const [cmdQuery, setCmdQuery] = useState("");
      const domain = domainForPage(route.page);
      const displayName = botName.trim() || currentSubjectId || "Purrcept";
      const mood = agentStateToCatMood(agent, state.snapshot);
      const variantMeta = CAT_VARIANTS.find((v) => v.id === mascotVariant) ?? CAT_VARIANTS[0]!;

      useEffect(() => {
        const onKey = (e: KeyboardEvent): void => {
          if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {
            e.preventDefault();
            setCmdOpen((v) => !v);
            setCmdQuery("");
            return;
          }
          if (e.key === "Escape" && cmdOpen) {
            setCmdOpen(false);
            return;
          }
          if (document.activeElement && ["INPUT", "TEXTAREA", "SELECT"].includes(document.activeElement.tagName)) return;
          if (e.key >= "1" && e.key <= "6" && !e.ctrlKey && !e.metaKey && !e.altKey) {
            const target = DOMAINS[Number(e.key) - 1];
            if (target) go({ page: target.defaultPage, id: null });
          }
        };
        window.addEventListener("keydown", onKey);
        return () => window.removeEventListener("keydown", onKey);
      }, [cmdOpen, go]);

      const commands = useMemo(() => {
        const items: { label: string; hint: string; run: () => void }[] = DOMAINS.map((d) => ({
          label: `${d.num} ${d.label}`,
          hint: d.subtitle,
          run: () => go({ page: d.defaultPage, id: null }),
        }));
        items.push({ label: "01 迎客 · 对话流", hint: "#/chat", run: () => go({ page: "chat", id: null }) });
        items.push({ label: "02 轨迹 · 行动记录", hint: "#/timeline", run: () => go({ page: "timeline", id: null }) });
        items.push({ label: "02 轨迹 · 后台活动", hint: "#/activities", run: () => go({ page: "activities", id: null }) });
        items.push({ label: "02 轨迹 · 待处理事项", hint: "#/attention", run: () => go({ page: "attention", id: null }) });
        items.push({ label: dark ? "切换为暖纸浅色" : "切换为深炭夜色", hint: "Theme", run: onToggleDark });
        if (subjectInfos.length > 1) {
          subjectInfos.forEach((s) => {
            if (s.subjectId !== currentSubjectId) {
              items.push({ label: `切换主体 · ${s.name}`, hint: s.subjectId, run: () => onSwitchSubject(s.subjectId) });
            }
          });
        }
        const q = cmdQuery.trim().toLowerCase();
        return q ? items.filter((item) => item.label.toLowerCase().includes(q) || item.hint.toLowerCase().includes(q)) : items;
      }, [cmdQuery, currentSubjectId, dark, go, onSwitchSubject, onToggleDark, subjectInfos]);

      const isWelcome = route.page === "home";
      const isSettings = route.page === "system";
      const isTraceDomain = domain.id === "trace";
      const isChat = route.page === "chat";

      return (
        <div className={`ed-shell ${dark ? "ed-night" : ""} ${reduceMotion ? "ed-reduce-motion" : ""}`} data-domain={domain.id} data-page={route.page}>
          <button type="button" className="skip-link pc-focusable" onClick={() => document.getElementById("main")?.focus()}>
            跳到主要内容
          </button>

          {/* Ultra-minimal top corner chrome */}
          <header className="ed-chrome">
            <div className="ed-chrome-left">
              <button type="button" className="ed-brand-btn" onClick={() => go({ page: "home", id: null })} title="回到 01 迎客封面">
                <span className="ed-brand-dot" aria-hidden="true" />
                <span className="ed-brand-word">PURRCEPT</span>
              </button>
              <span className="ed-page-whisper">
                {domain.num} / {domain.label}
              </span>
              {!isWelcome && displayName ? <span className="ed-subject-whisper">{displayName}</span> : null}
            </div>

            <div className="ed-chrome-right">
              {!state.online ? (
                <button type="button" className="ed-status-pill is-warn" onClick={onRefresh}>
                  连接重试
                </button>
              ) : (
                <span className={`ed-loop-pill ${rafSleeping ? "is-sleep" : ""}`} title="3D 猫头按需 rAF 驱动状态">
                  {rafSleeping ? "SLEEP · 0Hz" : "LIVE · 60Hz"}
                </span>
              )}
              <button type="button" className="ed-cmd-btn" onClick={() => { setCmdOpen(true); setCmdQuery(""); }} title="快速跳转 (Ctrl+K)">
                <kbd>⌘K</kbd>
              </button>
              <button
                type="button"
                className={`ed-icon-btn ${reduceMotion ? "is-on" : ""}`}
                aria-label="减少动态"
                aria-pressed={reduceMotion}
                title="减少动态"
                onClick={onToggleReduceMotion}
              >
                <svg viewBox="0 0 20 20" width="16" height="16" fill="none" stroke="currentColor" strokeWidth={1.7} strokeLinecap="round">
                  <circle cx="10" cy="10" r="6.5" />
                  <path d="M7.5 10h5" />
                </svg>
              </button>
              <button type="button" className="ed-icon-btn" aria-label="切换明暗" title="切换明暗" onClick={onToggleDark}>
                <svg viewBox="0 0 20 20" width="16" height="16" fill="none" stroke="currentColor" strokeWidth={1.7}>
                  <circle cx="10" cy="10" r="6.8" />
                  <path d="M10 3.2a6.8 6.8 0 0 1 0 13.6Z" fill="currentColor" />
                </svg>
              </button>
            </div>
          </header>

          {/* Codex-inspired faint left tick rail */}
          <nav className="ed-tick-rail" aria-label="空间导航刻度">
            <div className="ed-tick-inner">
              {DOMAINS.map((item, idx) => {
                const active = item.id === domain.id;
                const showDot = item.id === "trace" && attention.length > 0;
                return (
                  <div key={item.id} className="ed-tick-group">
                    <a
                      href={routeHref({ page: item.defaultPage, id: null })}
                      className={`ed-tick-major ${active ? "active" : ""}`}
                      aria-current={active ? "page" : undefined}
                      title={`${item.num} ${item.label} · ${item.subtitle}`}
                    >
                      <span className="ed-tick-bar" aria-hidden="true" />
                      {showDot ? <span className="ed-tick-alert" aria-label={`${attention.length} 项待处理`} /> : null}
                      <span className="ed-tick-tip">
                        <span className="ed-tick-num">{item.num}</span>
                        <span>{item.label}</span>
                      </span>
                    </a>
                    {idx < DOMAINS.length - 1 ? (
                      <div className="ed-tick-minors" aria-hidden="true">
                        <span /><span /><span />
                      </div>
                    ) : null}
                  </div>
                );
              })}
            </div>
          </nav>

          {/* Main Editorial Workspace */}
          <div className="ed-body">
            {banner ? <div className="ed-banner-wrap">{banner}</div> : null}

            <main id="main" className={`ed-main ${isWelcome ? "is-welcome" : "is-spread"}`} tabIndex={-1}>
              {!isWelcome ? (
                <div className="ed-spread-header">
                  <div className="ed-spread-host">
                    {!isSettings ? (
                      <CatHead
                        variant={mascotVariant}
                        mood={mood}
                        pose={domain.pose}
                        size={96}
                        cutoutWidth={10}
                        cutoutColor="var(--ed-ground)"
                        reduceMotion={reduceMotion}
                        onSleepChange={onSleepChange}
                        ariaLabel={`${domain.label}房主猫头`}
                      />
                    ) : null}
                    <div className="ed-spread-titles">
                      <div className="ed-spread-kicker">
                        <span className="ed-spread-num">{domain.num}</span>
                        <span>{isChat ? "对话流" : domain.label}</span>
                      </div>
                      <h1 className="ed-spread-word">{isChat ? `${displayName} · 现场对话` : domain.label}</h1>
                      <p className="ed-spread-sub">{isChat ? `${agent.headline} · ${agent.detail}` : domain.subtitle}</p>
                    </div>
                  </div>

                  {isTraceDomain ? (
                    <div className="ed-subtabs" role="tablist" aria-label="轨迹子视图">
                      {TRACE_SUBTABS.map((t) => (
                        <a
                          key={t.page}
                          href={routeHref({ page: t.page, id: null })}
                          className={`ed-seg-chip ${route.page === t.page ? "active" : ""}`}
                        >
                          {t.label}
                          {t.page === "attention" && attention.length > 0 ? <em className="ed-chip-badge">{attention.length}</em> : null}
                        </a>
                      ))}
                    </div>
                  ) : isChat ? (
                    <div className="ed-subtabs">
                      <button type="button" className="ed-seg-chip" onClick={() => go({ page: "home", id: null })}>
                        ← 回到 01 迎客封面
                      </button>
                    </div>
                  ) : null}
                </div>
              ) : null}

              <div className={`ed-content-layout ${isSettings ? "has-mirror" : ""}`}>
                <div className="ed-workspace-card">{children}</div>

                {isSettings ? (
                  <aside className="ed-live-mirror" aria-label="实时试妆镜">
                    <div className="ed-mirror-kicker">LIVE MIRROR</div>
                    <div className="ed-mirror-stage">
                      <CatHead
                        variant={mascotVariant}
                        mood={mood}
                        pose={domain.pose}
                        size={168}
                        cutoutWidth={14}
                        cutoutColor="var(--ed-paper)"
                        reduceMotion={reduceMotion}
                        onSleepChange={onSleepChange}
                        ariaLabel="设置页实时试妆 3D 猫头"
                      />
                      <div className="ed-mirror-name">{displayName}</div>
                      <div className="ed-mirror-meta">{variantMeta.name} · 思源粗黑 (900)</div>
                    </div>
                    <div className="ed-mirror-pills">
                      <div className="ed-mirror-pill">
                        <span>猫头形象</span>
                        <strong>{variantMeta.name}</strong>
                      </div>
                      <div className="ed-mirror-pill">
                        <span>多主体数</span>
                        <strong>{Math.max(1, subjectInfos.length)} 个主体</strong>
                      </div>
                      <div className="ed-mirror-pill">
                        <span>运行态</span>
                        <strong>{agent.headline}</strong>
                      </div>
                      <div className="ed-mirror-pill">
                        <span>动效调度</span>
                        <strong>{rafSleeping ? "静止休眠" : "按需 60Hz"}</strong>
                      </div>
                    </div>
                    <button type="button" className="ed-mirror-back" onClick={() => go({ page: "home", id: null })}>
                      回到 01 迎客封面 ↑
                    </button>
                  </aside>
                ) : null}
              </div>
            </main>
            {inspector}
          </div>

          {/* Mobile bottom quick nav */}
          <nav className="ed-mobile-bar" aria-label="移动端导航">
            {DOMAINS.map((item) => {
              const active = item.id === domain.id;
              return (
                <a key={item.id} href={routeHref({ page: item.defaultPage, id: null })} className={`ed-mobile-item ${active ? "active" : ""}`}>
                  <span>{item.label}</span>
                </a>
              );
            })}
          </nav>

          {/* Command Palette */}
          {cmdOpen ? (
            <div className="ed-cmd-backdrop" onClick={(e) => { if (e.target === e.currentTarget) setCmdOpen(false); }}>
              <div className="ed-cmd-dialog" role="dialog" aria-modal="true" aria-label="快速跳转">
                <div className="ed-cmd-input-row">
                  <input
                    type="text"
                    autoFocus
                    value={cmdQuery}
                    onChange={(e) => setCmdQuery(e.target.value)}
                    onKeyDown={(e) => {
                      if (e.key === "Enter" && commands[0]) {
                        e.preventDefault();
                        setCmdOpen(false);
                        commands[0].run();
                      }
                    }}
                    placeholder="输入房间名、主题或主体名…"
                  />
                  <kbd>Esc</kbd>
                </div>
                <div className="ed-cmd-list">
                  {commands.map((cmd, idx) => (
                    <button
                      key={`${cmd.label}-${idx}`}
                      type="button"
                      className={`ed-cmd-row ${idx === 0 ? "active" : ""}`}
                      onClick={() => {
                        setCmdOpen(false);
                        cmd.run();
                      }}
                    >
                      <span>{cmd.label}</span>
                      <span className="ed-cmd-hint">{cmd.hint}</span>
                    </button>
                  ))}
                </div>
              </div>
            </div>
          ) : null}
        </div>
      );
    }
    