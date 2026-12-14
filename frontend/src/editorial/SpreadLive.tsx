import { useMemo, type ReactElement } from "react";
    import type { ChatFeed } from "../model/admin";
    import type { AgentView } from "../model/agent";
    import { ActionNodeCard } from "./ActionNodeCard";
    import type { TraceSummaryCounts } from "./SpreadTrace";
    import { formatHHMM, type SubjectSummary } from "./spreads";

    export interface SpreadLiveProps {
      displayName: string;
      agent: AgentView;
      liveMode: "stage" | "agent";
      multiSubject: boolean;
      subjectInfos: readonly SubjectSummary[];
      currentSubjectId: string | null;
      currentSubIdx: number;
      nextSubject: SubjectSummary | undefined;
      chatFeed: ChatFeed | null;
      sendErr: string | null;
      traceCounts: TraceSummaryCounts;
      noteCount: number;
      senseStats: string;
      usageHitText: string;
      onArrowHover: (hover: boolean) => void;
      onSwitchSubject: (subjectId: string, dir: 1 | -1) => void;
      onGotoSpread: (idx: number, subMode?: "stage" | "agent") => void;
      onRefreshChat: () => void;
      onNudge: (dx: number, dy: number, roll: number) => void;
    }

    export function SpreadLive({
      displayName,
      agent,
      liveMode,
      multiSubject,
      subjectInfos,
      currentSubjectId,
      currentSubIdx,
      nextSubject,
      chatFeed,
      sendErr,
      traceCounts,
      noteCount,
      senseStats,
      usageHitText,
      onArrowHover,
      onSwitchSubject,
      onGotoSpread,
      onRefreshChat,
      onNudge,
    }: SpreadLiveProps): ReactElement {
      const statusAccent = agent.state === "acting" || agent.state === "reasoning" || agent.state === "perceiving";

      const chatTimeline = useMemo(() => {
        const rows: Array<
          | { kind: "input"; id: string; time: number; sender: string; text: string; isConsole: boolean }
          | { kind: "action"; id: string; time: number; action: NonNullable<ChatFeed["actions"][number]> }
        > = [];
        for (const inp of chatFeed?.inputs ?? []) {
          const t = Date.parse(inp.received_at || inp.occurred_at) || 0;
          rows.push({
            kind: "input",
            id: inp.input_id,
            time: t,
            sender: inp.display_name || inp.adapter_id,
            text: inp.text,
            isConsole: inp.adapter_id === "console",
          });
        }
        for (const act of chatFeed?.actions ?? []) {
          rows.push({ kind: "action", id: act.action_id, time: act.created_at * 1000, action: act });
        }
        rows.sort((a, b) => a.time - b.time);
        return rows;
      }, [chatFeed]);

      return (
        <section className="spread spread-live poster-live" data-index="0" aria-label="现场">
          <div className="top-veil" id="topVeil" aria-hidden="true" />

          <div className="agent-dock-stage" id="agentDockStage" aria-hidden={liveMode !== "agent"}>
            <div className="dock-cat-slot" id="dockCatSlot" />
            <div className="dock-name-slot" id="dockNameSlot" />
            <div className={`dock-status-pill ${statusAccent ? "accent" : ""}`}>
              <i className="live-dot" />
              <span className="dock-word">{agent.headline}</span>
              <span className="dock-sep">·</span>
              <span className="dock-line">{agent.detail}</span>
            </div>
          </div>

          {multiSubject && nextSubject ? (
            <button
              type="button"
              className="subject-chevron next"
              id="subjectSwitchNext"
              aria-label={`切换到主体 ${nextSubject.name}`}
              onMouseEnter={() => onArrowHover(true)}
              onMouseLeave={() => onArrowHover(false)}
              onClick={() => onSwitchSubject(nextSubject.subjectId, 1)}
            >
              <span className="sub-chev-hint">
                <span>{nextSubject.name}</span>
                <i className={`sub-dot ${nextSubject.phase === "paused" ? "resting" : ""}`} />
              </span>
              <svg viewBox="0 0 24 44" width={22} height={40} fill="none" stroke="currentColor" strokeWidth={1.65} strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
                <path d="M8 6 18 22 8 38" />
              </svg>
            </button>
          ) : null}

          <div className="hero-stage" id="heroStage">
            <div className="hero-inner">
              <div className="cover-slots" aria-hidden="true">
                <div className="stage-cat-slot" id="slotCat0" />
                <div className="stage-name-slot" id="stageNameSlot" />
              </div>

              <div className="status-ribbon">
                <span className={`status-badge ${statusAccent ? "accent" : ""}`}>
                  <i className="badge-dot" />
                  <span>{agent.headline}</span>
                </span>
                <span className="status-sep" aria-hidden="true">·</span>
                <span className="status-sub">{agent.detail}</span>
              </div>

              <div className="stage-composer-slot" id="stageComposerSlot" aria-hidden="true" />

              <div className="stage-footer-bar">
                {multiSubject ? (
                  <div className="subject-dots" aria-label="多主体切换指示">
                    {subjectInfos.map((sub, idx) => (
                      <button
                        key={sub.subjectId}
                        type="button"
                        className={`subject-dot ${sub.subjectId === currentSubjectId ? "active" : ""}`}
                        title={`${sub.name}（${sub.subjectId}）`}
                        aria-label={`切换到 ${sub.name}`}
                        onClick={() => onSwitchSubject(sub.subjectId, idx >= currentSubIdx ? 1 : -1)}
                      />
                    ))}
                  </div>
                ) : null}

                <div className="home-pulse-strip">
                  <button type="button" className="pulse-chip" onClick={() => onGotoSpread(1)}>
                    <i className="p-dot orange" />
                    <span>{traceCounts.attention > 0 ? `${traceCounts.attention} 项待核对` : `${traceCounts.total} 条近期轨迹`}</span>
                  </button>
                  <button type="button" className="pulse-chip" onClick={() => onGotoSpread(2)}>
                    <i className="p-dot blush" />
                    <span>{noteCount > 0 ? `${noteCount} 篇手账` : "记忆手账"}</span>
                  </button>
                  <button type="button" className="pulse-chip" onClick={() => onGotoSpread(3)}>
                    <i className="p-dot green" />
                    <span>{senseStats}</span>
                  </button>
                  <button type="button" className="pulse-chip" onClick={() => onGotoSpread(4)}>
                    <i className="p-dot blue" />
                    <span>{usageHitText}</span>
                  </button>
                </div>

                <div className="stage-bottom-row">
                  <button type="button" className="resume-pill" onClick={() => onGotoSpread(0, "agent")}>
                    <span>展开对话流</span>
                    <span className="mono">{chatTimeline.length}</span>
                    <span>→</span>
                  </button>
                  <button type="button" className="scroll-cue-btn" onClick={() => onGotoSpread(1)}>
                    <span>滚轮进入 02 轨迹</span>
                    <svg viewBox="0 0 16 16" width={13} height={13} fill="none" stroke="currentColor" strokeWidth={1.8} strokeLinecap="round">
                      <path d="M4 6.5 8 10.5 12 6.5" />
                    </svg>
                  </button>
                </div>
              </div>
            </div>
          </div>

          <div className="agent-layer" id="agentLayer">
            <div className="agent-scroll" id="agentScroll" data-inner-scroll="true">
              <div className="agent-head-strip">
                <div className="head-left-group">
                  <button type="button" className="ghost-mini-btn" onClick={() => onGotoSpread(0, "stage")}>
                    ← 封面
                  </button>
                  <span className="compare-pill">
                    <i className="cmp-dot" />
                    <span>三层降噪现场流</span>
                  </span>
                </div>
                <button type="button" className="mini-chip" onClick={onRefreshChat}>
                  刷新消息
                </button>
              </div>

              {sendErr ? <div className="inline-error" style={{ marginBottom: 10 }}>{sendErr}</div> : null}

              <div className="stream">
                {chatTimeline.length === 0 ? (
                  <div className="empty-whisper">
                    {chatFeed?.console_enabled === false
                      ? "当前主体未开启 Web 控制台对话通道，可在 06 设置启用。"
                      : `直接在下方输入框和 ${displayName} 说话吧～`}
                  </div>
                ) : (
                  chatTimeline.map((row) =>
                    row.kind === "input" ? (
                      row.isConsole ? (
                        <div key={`in-${row.id}`} className="msg-row user">
                          <div className="msg-bubble user">
                            <div>{row.text}</div>
                            <div className="msg-meta mono">{row.sender} · {formatHHMM(row.time)}</div>
                          </div>
                        </div>
                      ) : (
                        <div key={`in-${row.id}`} className="sense-strip">
                          <span className="sense-tag">{row.sender}</span>
                          <span className="sense-text">{row.text}</span>
                          <span className="sense-time mono">{formatHHMM(row.time)}</span>
                        </div>
                      )
                    ) : (
                      <div key={`act-${row.id}`} className="msg-row agent">
                        {row.action.replies.length > 0 ? (
                          <div className="msg-bubble agent">
                            {row.action.replies.map((rep) => (
                              <div key={rep.call_id}>{rep.text}</div>
                            ))}
                            <div className="msg-meta mono">{displayName} · {formatHHMM(row.time)}</div>
                          </div>
                        ) : null}
                        {row.action.calls.length > 0 ? (
                          <ActionNodeCard
                            data={{
                              actionId: row.action.action_id,
                              state: row.action.state,
                              dur: row.action.finished_at
                                ? `${Math.max(0, row.action.finished_at - row.action.created_at).toFixed(2)}s`
                                : "运行中",
                              error: row.action.error,
                              calls: row.action.calls.map((c) => ({
                                callId: c.call_id,
                                path: c.path,
                                state: c.state,
                                detail: c.error ?? undefined,
                              })),
                            }}
                            onInteract={() => onNudge(0.18, 0.05, 0.8)}
                          />
                        ) : null}
                      </div>
                    ),
                  )
                )}
              </div>
            </div>
            <div className="agent-composer-slot" id="agentComposerSlot" aria-hidden="true" />
          </div>
        </section>
      );
    }
    