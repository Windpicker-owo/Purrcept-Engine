/**
 * 首页与对话共用一份草稿和输入框。输入框沿用工作区的天色，中央留给猫头、姿态与状态。
 * 对话固定采用打磨后的三层降噪，保留自定义称呼、思考中态、出错提示与一键回看轨迹。
 */
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type FormEvent, type ReactElement } from "react";
import type { PanelClient, PanelState } from "../client";
import type { ChatFeed } from "../model/admin";
import type { AgentView } from "../model/agent";
import type { AttentionItem } from "../model/attention";
import { chatTimeline } from "../model/chat-timeline";
import { blocked } from "../model/controls";
import { routeHref } from "../model/routes";
import { ChatStream } from "./ChatStream";
import { ComposerSky } from "./ComposerSky";
import type { DayPeriod } from "./daylight";
import { PanelIcon } from "./PanelIcon";
import type { SubjectSummary } from "./spreads";

const SENDER_STORAGE_KEY = "purrcept-chat-sender-v1";

function readSender(key: string): string {
  try {
    return window.sessionStorage.getItem(key) ?? "";
  } catch {
    return "";
  }
}

export interface SpreadLiveProps {
  period: DayPeriod;
  client: PanelClient;
  state: PanelState;
  active: boolean;
  isChat: boolean;
  reduceMotion: boolean;
  displayName: string;
  drafts: Map<string, string>;
  agent: AgentView;
  attention: readonly AttentionItem[];
  subjectInfos: readonly SubjectSummary[];
  subjectIndex: number;
  noteCount: number | null;
  senseStats: string;
  usageText: string;
  onSwitchSubject: (index: number) => void;
  onArrowHover?: (hover: boolean) => void;
  onNudge: (dx: number, dy: number, roll: number) => void;
}

/** 首页从快照读取状态，对话按时间合并输入、文字回复与操作回执。 */
export function SpreadLive({
  client, state, active, isChat, reduceMotion, displayName, agent, attention, subjectInfos, subjectIndex,
  drafts, period, noteCount, senseStats, usageText, onSwitchSubject, onArrowHover, onNudge,
}: SpreadLiveProps): ReactElement {
  const [chatFeed, setChatFeed] = useState<ChatFeed | null>(null);
  const draftKey = client.subjectId ?? "";
  const senderKey = client.storageKey(SENDER_STORAGE_KEY);
  const [draft, setDraft] = useState(() => drafts.get(draftKey) ?? "");
  const [senderName, setSenderName] = useState(() => readSender(senderKey));
  const [editingSender, setEditingSender] = useState(false);
  const [sending, setSending] = useState(false);
  const [sendError, setSendError] = useState<string | null>(null);
  const [readError, setReadError] = useState<string | null>(null);
  const [refreshing, setRefreshing] = useState(false);
  const [awayFromEnd, setAwayFromEnd] = useState(false);
  const request = useRef(0);
  const scroll = useRef<HTMLDivElement>(null);
  const follow = useRef(true);
  const composer = useRef<HTMLFormElement>(null);
  const textarea = useRef<HTMLTextAreaElement>(null);
  const lastPosition = useRef<DOMRect | null>(null);
  const longName = Array.from(displayName).length > 4;
  const reason = !state.snapshot && !state.error ? agent.headline : blocked(state);
  const toReview = attention.filter((item) => item.needsUser);
  const traceCount = state.snapshot?.recent_actions.length;
  const statusLink = agent.focus === "attention" && toReview[0] ? routeHref(toReview[0].route) : "#/reviews";
  const busy = chatFeed?.foreground_busy ?? state.snapshot?.foreground?.busy ?? false;
  const activeSender = senderName.trim() || "伙伴";

  const updateSender = (val: string): void => {
    setSenderName(val);
    try {
      window.sessionStorage.setItem(senderKey, val);
    } catch {
      // 忽略隐私模式存储限制
    }
  };

  const loadChat = useCallback(async (manual = false): Promise<void> => {
    // 发送回执触发的读取可能赶在轮询之前完成，旧响应不能覆盖新消息。
    const version = ++request.current;
    if (manual) setRefreshing(true);
    try {
      const feed = await client.chatFeed(50);
      if (version !== request.current) return;
      setChatFeed(feed);
      setReadError(null);
    } catch (error) {
      if (version === request.current) setReadError(error instanceof Error ? error.message : String(error));
    } finally {
      if (version === request.current) setRefreshing(false);
    }
  }, [client]);

  useEffect(() => {
    if (!active || !state.online) return;
    void loadChat();
    const timer = window.setInterval(() => {
      if (document.visibilityState === "visible") void loadChat();
    }, 2400);
    return () => {
      window.clearInterval(timer);
      request.current++;
    };
  }, [active, loadChat, state.online]);

  // 固定使用三层降噪视图，避免冗余模式割裂体验。
  const rows = useMemo(() => chatTimeline(chatFeed, "calm"), [chatFeed]);
  const tail = rows.at(-1);
  const lastItem = tail && `${tail.kind}-${tail.id}-${tail.time}`;

  useLayoutEffect(() => {
    const form = composer.current;
    if (!form || !active) {
      lastPosition.current = null;
      return;
    }
    // 只在首页与对话之间移动同一个表单，输入法焦点、选区和草稿都留在原处。
    const previous = lastPosition.current;
    const next = form.getBoundingClientRect();
    if (previous && next.width && !reduceMotion) {
      const dx = previous.left + previous.width / 2 - next.left - next.width / 2;
      form.animate([
        { transform: `translate(${dx}px, ${previous.top - next.top}px) scaleX(${previous.width / next.width})` },
        { transform: "none" },
      ], { duration: 400, easing: "cubic-bezier(.2,.85,.24,1)" });
    }
    lastPosition.current = next;
    const remember = (): void => {
      if (!form.getAnimations().length) lastPosition.current = form.getBoundingClientRect();
    };
    const observer = new ResizeObserver(remember);
    observer.observe(form);
    window.addEventListener("resize", remember);
    if (isChat) {
      follow.current = true;
      setAwayFromEnd(false);
    }
    return () => {
      observer.disconnect();
      window.removeEventListener("resize", remember);
      form.getAnimations().forEach((animation) => animation.cancel());
    };
  }, [active, isChat, reduceMotion]);

  useLayoutEffect(() => {
    const node = scroll.current;
    if (!node || !isChat) return;
    const followLatest = (): void => {
      if (follow.current) node.scrollTop = node.scrollHeight;
    };
    followLatest();
    const observer = new ResizeObserver(followLatest);
    observer.observe(node);
    return () => observer.disconnect();
  }, [isChat, lastItem, busy]);

  const jumpToLatest = (): void => {
    const node = scroll.current;
    if (!node) return;
    const distance = node.scrollHeight - node.clientHeight - node.scrollTop;
    const far = distance > node.clientHeight * 1.5;
    follow.current = true;
    node.scrollTo({ top: node.scrollHeight, behavior: reduceMotion || far ? "instant" : "smooth" });
    if (far && !reduceMotion) {
      node.querySelector(".stream > :last-child")?.animate(
        [{ opacity: 0.55, transform: "translateY(10px)" }, { opacity: 1, transform: "none" }],
        { duration: 260, easing: "cubic-bezier(.22,1,.36,1)" },
      );
    }
  };

  const applyStarter = (text: string): void => {
    setDraft(text);
    drafts.set(draftKey, text);
    textarea.current?.focus();
  };

  const send = async (event: FormEvent): Promise<void> => {
    event.preventDefault();
    const text = draft.trim();
    if (!text || sending || reason) return;
    setSending(true);
    setSendError(null);
    if (!isChat) window.location.hash = "#/chat";
    textarea.current?.focus({ preventScroll: true });
    onNudge(0, -0.25, 0.95);
    try {
      await client.sendChat(text, activeSender);
      if (drafts.get(draftKey) === draft) drafts.delete(draftKey);
      setDraft((current) => current === draft ? "" : current);
      follow.current = true;
      await loadChat();
    } catch (error) {
      setSendError(error instanceof Error ? error.message : String(error));
    } finally {
      setSending(false);
    }
  };

  const starters = [
    { label: "打个招呼", text: `嗨${displayName}，刚在忙啥呢？` },
    { label: "记条随笔", text: "帮我在今日手账里记一条刚刚聊到的事情" },
    { label: "翻翻记忆", text: "翻翻你的笔记本，最近记了哪些新东西？" },
  ];

  const status = (
    <>
      <span className="agent-state" data-state={agent.state}><i />{agent.headline}</span>
      {agent.detail && <span className="status-detail">{agent.detail}</span>}
    </>
  );

  const multiSubject = subjectInfos.length > 1;
  const nextSubIdx = multiSubject ? (subjectIndex + 1 + subjectInfos.length) % subjectInfos.length : -1;
  const nextSubject = nextSubIdx >= 0 ? subjectInfos[nextSubIdx] : undefined;

  return (
    <section className="spread spread-live poster-live" data-chat={isChat}
      data-index="0" inert={!active} aria-label={isChat ? "对话" : "首页"}>
      {multiSubject && !isChat && nextSubject ? (
        <button
          type="button"
          className="subject-chevron next"
          aria-label={`切换到 ${nextSubject.name}`}
          onPointerEnter={() => onArrowHover?.(true)}
          onPointerLeave={() => onArrowHover?.(false)}
          onFocus={() => onArrowHover?.(true)}
          onBlur={() => onArrowHover?.(false)}
          onClick={() => onSwitchSubject(nextSubIdx)}
        >
          <span className="sub-chev-hint">
            <span>{nextSubject.name}</span>
            <i className={`sub-dot${nextSubject.phase === "paused" ? " resting" : ""}`} />
          </span>
          <svg viewBox="0 0 24 44" width="22" height="40" fill="none" stroke="currentColor" strokeWidth={1.65} strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
            <path d="M8 6 18 22 8 38" />
          </svg>
        </button>
      ) : null}
      <div className="live-content">
        {!isChat ? (
          <div className="hero-stage">
            <div className="hero-cat-stage">
              <div className="cat-anchor" id="slotCat0" />
            </div>
            <h1 className={longName ? "cover-name long-name" : "cover-name"} key={displayName}>
              <a className="cover-name-toggle" href="#/chat" title={`点击进入 ${displayName} 的对话流`}>
                <span>{displayName}</span>
              </a>
            </h1>
            {agent.focus ? (
              <a className="status-ribbon" href={statusLink}>
                {status}<PanelIcon name="next" size={14} />
              </a>
            ) : <div className="status-ribbon">{status}</div>}
          </div>
        ) : (
          <div className="agent-layer">
            <div className="agent-dock-header">
              <div className="cat-anchor" id="dockCatSlot" />
              <h1 className="dock-name">
                <a className="dock-name-toggle" href="#/home" title="点击返回首页 (Esc)">{displayName}</a>
              </h1>
              <div className="dock-status-pill" data-state={agent.state}>
                <i className="dock-dot" />
                <span className="dock-word">{agent.headline}</span>
                {agent.detail ? <><span className="dock-sep">·</span><span className="dock-line">{agent.detail}</span></> : null}
              </div>
            </div>
            <div className="agent-head-strip">
              <span className="strip-hint">点击名字返回首页 · 滚轮移出对话区可翻页</span>
              <div className="chat-toolbar-right">
                {editingSender ? (
                  <label className="sender-inline-edit">
                    <span>称呼</span>
                    <input
                      type="text"
                      value={senderName}
                      maxLength={32}
                      placeholder="伙伴"
                      autoFocus
                      onChange={(e) => updateSender(e.target.value)}
                      onBlur={() => setEditingSender(false)}
                      onKeyDown={(e) => { if (e.key === "Enter" || e.key === "Escape") setEditingSender(false); }}
                    />
                  </label>
                ) : (
                  <button type="button" className="mini-chip" onClick={() => setEditingSender(true)} title="修改你在此对话中的发送称呼">
                    <PanelIcon name="user" size={13} />
                    <span>{activeSender}</span>
                  </button>
                )}
                <a className="mini-chip" href="#/memory" title="翻阅手账">
                  <PanelIcon name="memory" size={13} />
                  <span>手账</span>
                </a>
                <button type="button" className="mini-chip" aria-label="刷新消息" title="刷新消息" disabled={!state.online || refreshing}
                  onClick={() => void loadChat(true)}><PanelIcon name="refresh" size={13} /><span>刷新</span></button>
              </div>
            </div>
            <div className="agent-scroll" ref={scroll} data-inner-scroll="true"
              onScroll={(event) => {
                const el = event.currentTarget;
                follow.current = el.scrollHeight - el.clientHeight - el.scrollTop < 54;
                setAwayFromEnd(!follow.current);
              }}>
              <div className="stream" role="log" aria-label="近期消息">
                {rows.length === 0 ? (
                  <div className="chat-empty-stage">
                    <div className="empty-whisper">
                      {readError || !state.online ? "暂无对话记录" : chatFeed ? `还没有消息，和${displayName}打个招呼吧。` : "正在读取对话记录…"}
                    </div>
                    {chatFeed && state.online ? (
                      <div className="chat-starters">
                        {starters.map((s) => (
                          <button key={s.label} type="button" className="starter-chip" onClick={() => applyStarter(s.text)}>
                            <strong>{s.label}</strong>
                            <span>{s.text}</span>
                          </button>
                        ))}
                      </div>
                    ) : null}
                  </div>
                ) : (
                  <ChatStream rows={rows} displayName={displayName} snapshot={state.snapshot} onNudge={onNudge} />
                )}
                {busy ? (
                  <div className="chat-thinking-strip" role="status" aria-live="polite">
                    <span className="thinking-dot" aria-hidden="true" />
                    <span>{displayName} 正在思考与组织回复…</span>
                  </div>
                ) : null}
              </div>
            </div>
            {awayFromEnd && (
              <button type="button" className="scroll-end" aria-label="回到最新消息"
                onClick={jumpToLatest}>
                <PanelIcon name="up" />
              </button>
            )}
          </div>
        )}

        {chatFeed?.console_enabled === false && (
          <a href="#/system" className="channel-note">网页文字回复已关闭，前往设置<PanelIcon name="next" size={14} /></a>
        )}
        {isChat && readError && <div className="inline-error" role="alert">对话刷新失败，{readError}</div>}
        {sendError && <div className="inline-error" role="alert">{sendError}</div>}
        <form className="composer-shell" ref={composer} onSubmit={(event) => void send(event)} autoComplete="off">
          <ComposerSky period={period} />
          <textarea ref={textarea} aria-label={`向${displayName}发送消息`} rows={1} value={draft} maxLength={8000}
            placeholder={reason || (longName ? "输入消息…" : `给${displayName}发消息…`)}
            onChange={(event) => {
              setDraft(event.target.value);
              drafts.set(draftKey, event.target.value);
              setSendError(null);
            }}
            onKeyDown={(event) => {
              if (event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing && event.keyCode !== 229) {
                event.preventDefault();
                event.currentTarget.form?.requestSubmit();
              }
            }} />
          <div className="composer-tools">
            {subjectInfos.length > 1 && isChat && (
              <label className="subject-picker">
                <span>{displayName}</span><PanelIcon name="switch" size={14} />
                <select aria-label="切换主体" value={subjectIndex} onChange={(event) => onSwitchSubject(Number(event.target.value))}>
                  {subjectInfos.map((item, index) => (
                    <option value={index} key={item.subjectId}>{item.name}{item.phase === "paused" ? " · 已暂停" : ""}</option>
                  ))}
                </select>
              </label>
            )}
            <button type="submit" className="send-btn" disabled={!!reason || sending || !draft.trim()}
              aria-label="发送" aria-busy={sending} title={reason ?? "发送 (Enter)"}>
              <PanelIcon name={sending ? "refresh" : "up"} size={18} />
            </button>
          </div>
        </form>
        {!isChat && (
          <div className="stage-footer-bar">
            {multiSubject ? (
              <div className="subject-dots" role="tablist" aria-label="多主体切换">
                {subjectInfos.map((item, index) => (
                  <button
                    key={item.subjectId}
                    type="button"
                    role="tab"
                    aria-selected={index === subjectIndex}
                    className={`subject-dot${index === subjectIndex ? " active" : ""}`}
                    title={item.name}
                    aria-label={`切换到 ${item.name}`}
                    onClick={() => onSwitchSubject(index)}
                  />
                ))}
              </div>
            ) : null}
            <div className="home-pulse-strip">
              <a className="pulse-chip" href={toReview.length ? "#/attention" : "#/reviews"}>
                <i className="p-dot orange" />
                <span>{toReview.length ? `${toReview.length} 项待核对` : traceCount ? `${traceCount} 条轨迹` : "行动轨迹"}</span>
              </a>
              <a className="pulse-chip" href="#/memory">
                <i className="p-dot blush" />
                <span>{noteCount ? `${noteCount} 篇手账` : "记忆手账"}</span>
              </a>
              <a className="pulse-chip" href="#/devices">
                <i className="p-dot green" />
                <span>{state.snapshot && senseStats ? senseStats : "感官设备"}</span>
              </a>
              <a className="pulse-chip" href="#/model-usage">
                <i className="p-dot blue" />
                <span>{usageText || "模型用量"}</span>
              </a>
            </div>
            <div className="stage-bottom-row">
              <a href="#/reviews" className="scroll-cue-btn">
                <span>滚轮进入 02 轨迹</span>
                <span aria-hidden="true">↓</span>
              </a>
            </div>
          </div>
        )}
      </div>
    </section>
  );
}
