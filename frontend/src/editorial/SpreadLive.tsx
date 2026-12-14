/**
 * 首页和对话共用一份草稿及输入框。聊天记录只展示宿主返回的消息，
 * 发送失败时保留草稿，后台刷新只在用户仍在读末尾时跟随新消息。
 */
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type FormEvent, type ReactElement } from "react";
import type { PanelClient, PanelState } from "../client";
import type { ChatFeed } from "../model/admin";
import type { AgentView } from "../model/agent";
import type { AttentionItem } from "../model/attention";
import { blocked } from "../model/controls";
import { routeHref } from "../model/routes";
import { chatTimeline, type ChatFilter } from "../model/chat-timeline";
import { ChatStream } from "./ChatStream";
import { useDaylight } from "./daylight";
import { Landscape } from "./Landscape";
import { PanelIcon } from "./PanelIcon";
import type { SubjectSummary } from "./spreads";

export interface SpreadLiveProps {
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
  onNudge: (dx: number, dy: number, roll: number) => void;
}

/** 首页从快照读取状态，对话按时间合并输入、文字回复与操作回执。 */
export function SpreadLive({
  client, state, active, isChat, reduceMotion, displayName, agent, attention, subjectInfos, subjectIndex,
  drafts, noteCount, senseStats, usageText, onSwitchSubject, onNudge,
}: SpreadLiveProps): ReactElement {
  const [chatFeed, setChatFeed] = useState<ChatFeed | null>(null);
  const draftKey = client.subjectId ?? "";
  const [draft, setDraft] = useState(() => drafts.get(draftKey) ?? "");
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
  const light = useDaylight(active && !isChat);
  const longName = Array.from(displayName).length > 4;
  const reason = !state.snapshot && !state.error ? agent.headline : blocked(state);
  const toReview = attention.filter((item) => item.needsUser);
  const traceCount = state.snapshot?.recent_actions.length;
  const statusLink = agent.focus === "attention" && toReview[0] ? routeHref(toReview[0].route) : "#/reviews";

  const loadChat = useCallback(async (manual = false): Promise<void> => {
    // 发送回执触发的读取可能赶在轮询之前完成，旧响应不能覆盖新消息。
    const version = ++request.current;
    if (manual) setRefreshing(true);
    try {
      const feed = await client.chatFeed(40);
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
    }, 3000);
    return () => {
      window.clearInterval(timer);
      request.current++;
    };
  }, [active, loadChat, state.online]);

  const [filter, setFilter] = useState<ChatFilter>("calm");
  const rows = useMemo(() => chatTimeline(chatFeed, filter), [chatFeed, filter]);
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
      ], { duration: 410, easing: "cubic-bezier(.2,.85,.24,1)" });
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
  }, [isChat, lastItem, filter]);

  const jumpToLatest = (): void => {
    const node = scroll.current;
    if (!node) return;
    // 长对话跨越多屏时跳过中间历史，只给最后一条消息一个短暂的到达反馈。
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
      await client.sendChat(text);
      // 如果等回执时已经开始下一句话，不能把新输入一并清除。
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

  const status = (
    <>
      <span className="agent-state" data-state={agent.state}><i />{agent.headline}</span>
      {agent.detail && <span className="status-detail">{agent.detail}</span>}
    </>
  );

  return (
    <section className="spread spread-live" data-chat={isChat} data-period={isChat ? undefined : light.period}
      data-season={light.season} data-index="0" inert={!active} aria-label={isChat ? "对话" : "首页"}>
      {!isChat && <Landscape season={light.season} night={light.period === "night"} />}
      <div className="live-content">
        {!isChat ? (
          <div className="hero-stage">
            <div className="sunrise">
              <div className="sun-disc" style={{ translate: `${light.x}% ${light.y}%` }} aria-hidden="true" />
              <div className="cat-anchor" id="slotCat0" />
              <svg className="glints" style={{ translate: `${light.x * 0.6}% 0` }}
                viewBox="0 0 300 180" fill="currentColor" aria-hidden="true">
                <path d="M38 50Q39 66 51 67Q39 68 38 83Q37 68 25 67Q37 66 38 50Z" />
                <path d="M263 93Q265 110 278 111Q265 113 263 129Q261 113 248 111Q261 110 263 93Z" />
                <path d="M282 75Q283 84 290 85Q283 86 282 95Q281 86 274 85Q281 84 282 75Z" />
              </svg>
            </div>
            <h1 className={longName ? "cover-name long-name" : "cover-name"} key={displayName}>{light.greeting}，我是<span title={displayName}>{displayName}</span><i /></h1>
            {agent.focus ? (
              <a className="status-ribbon" href={statusLink}>
                {status}<PanelIcon name="next" size={14} />
              </a>
            ) : <div className="status-ribbon">{status}</div>}
          </div>
        ) : (
          <div className="agent-layer">
            <div className="agent-header">
              <div className="cat-anchor" id="dockCatSlot" />
              <div className="dock-status">
                <h1 title={displayName}>{displayName}</h1>
                <div className="status-ribbon">{status}</div>
              </div>
            </div>
            <div className="chat-toolbar">
              <a className="back-link" href="#/home" aria-label="返回首页" title="返回首页 (Esc)">
                <PanelIcon name="back" size={15} />首页
              </a>
              <div className="chat-filters" role="group" aria-label="刺激筛选">
                {([["calm", "三层降噪"], ["dialogue", "仅对话"], ["all", "全部刺激"]] as const).map(([id, label]) => (
                  <button type="button" key={id} aria-pressed={filter === id} onClick={() => {
                    follow.current = true;
                    setAwayFromEnd(false);
                    setFilter(id);
                  }}>{label}</button>
                ))}
              </div>
              <button type="button" className="icon-btn" aria-label="刷新消息" title="刷新消息" disabled={!state.online || refreshing}
                onClick={() => void loadChat(true)}><PanelIcon name="refresh" /></button>
            </div>
            <div className="agent-scroll" ref={scroll} data-inner-scroll="true"
              onScroll={(event) => {
                const el = event.currentTarget;
                follow.current = el.scrollHeight - el.clientHeight - el.scrollTop < 54;
                setAwayFromEnd(!follow.current);
              }}>
              <div className="stream" role="log" aria-label="近期消息">
                {rows.length === 0 ? (
                  <div className="empty-whisper">{readError || !state.online ? "暂无对话记录" : chatFeed ? `还没有消息，和${displayName}打个招呼吧。` : "正在读取对话记录…"}</div>
                ) : (
                  <ChatStream key={filter} rows={rows} displayName={displayName} expanded={filter === "all"} onNudge={onNudge} />
                )}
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
            {!isChat && (
              <a href="#/chat" className="history-link"><PanelIcon name="history" size={17} />对话记录</a>
            )}
            {subjectInfos.length > 1 && (
              <label className="subject-picker">
                <span>{displayName}</span><PanelIcon name="switch" size={16} />
                <select aria-label="切换主体" value={subjectIndex} onChange={(event) => onSwitchSubject(Number(event.target.value))}>
                  {subjectInfos.map((item, index) => (
                    <option value={index} key={item.subjectId}>{item.name}{item.phase === "paused" ? " · 已暂停" : ""}</option>
                  ))}
                </select>
              </label>
            )}
            <small className="compose-hint">{sending ? "正在发送…" : "Shift + Enter 换行"}</small>
            <button type="submit" className="send-btn" disabled={!!reason || sending || !draft.trim()}
              aria-label="发送" aria-busy={sending} title={reason ?? "发送 (Enter)"}>
              <PanelIcon name={sending ? "refresh" : "up"} size={22} />
            </button>
          </div>
        </form>
        {!isChat && (
          <div className="quick-links">
            <a href={toReview.length ? "#/attention" : "#/reviews"}><PanelIcon name="trace" />
              {toReview.length ? `${toReview.length} 项待核对` : traceCount ? `${traceCount} 条轨迹` : "行动轨迹"}</a>
            <a href="#/memory"><PanelIcon name="memory" />{noteCount ? `${noteCount} 篇日记` : "记忆手账"}</a>
            <a href="#/devices"><PanelIcon name="senses" />{state.snapshot && senseStats ? senseStats : "感官设备"}</a>
            <a href="#/model-usage"><PanelIcon name="usage" />{usageText || "模型用量"}</a>
          </div>
        )}
      </div>
    </section>
  );
}
