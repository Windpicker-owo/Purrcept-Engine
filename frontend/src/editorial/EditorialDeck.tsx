/**
 * 六个工作区共用导航、命令面板和一只持续互动的猫。当前页只取自 URL，
 * 页面自己管理滚动和草稿。切换主体时只重建数据区，保留猫和全局偏好。
 */
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type ReactElement } from "react";
import { CatHead, type CatReactions } from "../cat3d/CatHead";
import type { HostPose, MascotPalette, MascotVariant } from "../cat3d/engine";
import type { PanelClient, PanelState } from "../client";
import type { AgentView } from "../model/agent";
import type { AttentionItem } from "../model/attention";
import { PAGES, routeHref, type Page, type Route } from "../model/routes";
import { PanelIcon, type PanelIconName } from "./PanelIcon";
import { PageRail } from "./PageRail";
import { useDaylight } from "./daylight";
import { Landscape } from "./Landscape";
import { SpreadLive } from "./SpreadLive";
import { SpreadMemory } from "./SpreadMemory";
import { SpreadSenses } from "./SpreadSenses";
import { SpreadSettings } from "./SpreadSettings";
import { SpreadTrace } from "./SpreadTrace";
import { SpreadUsage } from "./SpreadUsage";
import { SPREADS, agentStateToCatMood, routeToSpreadIndex, type SubjectSummary } from "./spreads";

export interface EditorialDeckProps {
  client: PanelClient;
  state: PanelState;
  agent: AgentView;
  attention: readonly AttentionItem[];
  route: Route;
  botName: string;
  mascotVariant: MascotVariant;
  mascotPalette: MascotPalette;
  subjectInfos: readonly SubjectSummary[];
  currentSubjectId: string | null;
  dark: boolean;
  reduceMotion: boolean;
  alertBanner: string | null;
  onBotNamePreview: (name: string) => void;
  onVariantPreview: (variant: MascotVariant) => void;
  onPalettePreview: (palette: MascotPalette) => void;
  onSwitchSubject: (subjectId: string) => void;
  onToggleDark: () => void;
  onToggleReduceMotion: () => void;
  onRefresh: () => void;
}

function BrandMark(): ReactElement {
  return (
    <svg viewBox="0 0 32 32" aria-hidden="true" focusable="false">
      <path fill="currentColor" d="M5 15V5l8 5a22 22 0 0 1 6 0l8-5v10c2 3 2 7-1 10-5 5-15 5-20 0-3-3-3-7-1-10Z" />
      <path className="brand-eyes" d="M11 16v4m10-4v4" fill="none" strokeWidth="2.5" strokeLinecap="round" />
    </svg>
  );
}

function useMediaQuery(query: string): boolean {
  const [matches, setMatches] = useState(() => window.matchMedia(query).matches);
  useEffect(() => {
    const media = window.matchMedia(query);
    const changed = (): void => setMatches(media.matches);
    changed();
    media.addEventListener("change", changed);
    return () => media.removeEventListener("change", changed);
  }, [query]);
  return matches;
}

function navigate(page: Page): void {
  window.location.hash = routeHref({ page, id: null });
}

/** 原生滚动优先，只有向外滚过当前上下文的边界时才翻一页。 */
function useWheelNavigation(index: number, livePage: "home" | "chat", dialogOpen: boolean): void {
  const gesture = useRef({ until: 0, last: 0, delta: 0, scrolling: false });

  useEffect(() => {
    if (dialogOpen) return;
    const onWheel = (event: WheelEvent): void => {
      if (event.defaultPrevented || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
      if (Math.abs(event.deltaY) <= Math.abs(event.deltaX) || !(event.target instanceof Element)) return;
      if (event.target.closest("dialog, select, input, textarea, [contenteditable]")) return;

      const now = performance.now();
      const wheel = gesture.current;
      const delta = event.deltaY * (event.deltaMode === 1 ? 16 : event.deltaMode === 2 ? window.innerHeight : 1);
      const fresh = now - wheel.last > 140 || Math.sign(delta) !== Math.sign(wheel.delta);
      wheel.last = now;
      if (fresh) {
        wheel.scrolling = false;
        wheel.delta = 0;
      }
      wheel.delta += delta;

      // 触控板的惯性尾帧不能翻第二页，也不能滚动刚出现的页面。
      if (now < wheel.until) {
        event.preventDefault();
        if (!fresh) wheel.until = Math.max(wheel.until, now + 140);
        return;
      }
      // 鼠标位于任意页面内可滚动容器（聊天流、列表、阅读器、表单等）中时，滚轮只归容器自身，移出后再触发整页翻页。
      for (let node: Element | null = event.target; node; node = node.parentElement) {
        if (node.hasAttribute("data-inner-scroll")) return;
        if (node.classList.contains("spread")) {
          const max = node.scrollHeight - node.clientHeight;
          if (max >= 2 && (delta > 0 ? node.scrollTop < max - 1 : node.scrollTop > 1)) {
            wheel.scrolling = true;
            return;
          }
          break;
        }
        const overflowY = getComputedStyle(node).overflowY;
        if ((overflowY === "auto" || overflowY === "scroll") && node.scrollHeight - node.clientHeight >= 2) {
          return;
        }
      }
      // 一次手势滚到正文末尾就停住，下一次明确的滚动才交给导航。
      if (wheel.scrolling || Math.abs(wheel.delta) < 18) return;
      const next = SPREADS[index + Math.sign(delta)];
      if (!next) return;
      event.preventDefault();
      wheel.until = now + 440;
      navigate(next.index === 0 ? livePage : next.defaultPage);
    };
    window.addEventListener("wheel", onWheel, { passive: false });
    return () => window.removeEventListener("wheel", onWheel);
  }, [index, livePage, dialogOpen]);
}

/** 切页时从猫正在显示的位置出发，换行、滚动和窗口变化则直接校正落点。 */
function useCatPlacement(slotId: string, reduceMotion: boolean, subjectId: string | null) {
  const catRef = useRef<HTMLDivElement>(null);

  useLayoutEffect(() => {
    const cat = catRef.current;
    const anchor = document.getElementById(slotId);
    const spread = anchor?.closest(".spread");
    if (!cat || !anchor || !spread) return;

    const previous = cat.getBoundingClientRect();
    cat.getAnimations().forEach((animation) => animation.cancel());

    const place = (): void => {
      const slot = anchor.getBoundingClientRect();
      // 插槽和所在页有同一段纵向位移，取相对坐标即可得到翻页结束时的落点。
      const origin = spread.getBoundingClientRect();
      // 让投影按目标尺寸直接栅格化，避免小头像长期缩放导致眼睛和耳缘模糊。
      cat.style.width = cat.style.height = `${slot.width}px`;
      cat.style.transform = `translate(${slot.left - origin.left}px, ${slot.top - origin.top}px)`;
    };
    place();
    if (previous.width && !reduceMotion) {
      const origin = cat.parentElement!.getBoundingClientRect();
      const scale = previous.width / cat.getBoundingClientRect().width;
      const start = `translate(${previous.left - origin.left}px, ${previous.top - origin.top}px) scale(${scale})`;
      cat.animate([{ transform: start }, { transform: cat.style.transform }], {
        duration: 510, easing: "cubic-bezier(.22,.9,.24,1)",
      });
    }

    // 文字换行时插槽本身可能不变，父容器也必须参与测量。
    const observer = new ResizeObserver(place);
    for (let node: HTMLElement | null = anchor; node && node !== document.body; node = node.parentElement) {
      observer.observe(node);
    }
    spread.addEventListener("scroll", place, { passive: true });
    window.addEventListener("resize", place);
    return () => {
      observer.disconnect();
      spread.removeEventListener("scroll", place);
      window.removeEventListener("resize", place);
    };
  }, [slotId, reduceMotion, subjectId]);
  return catRef;
}

interface Command {
  icon: PanelIconName;
  label: string;
  hint: string;
  keywords?: string;
  run: () => void;
}

/** 保持各页的表情特征，用版面和当前操作决定眼神偏向。设备状态由感官页单独接管。 */
function usePagePose(index: number, chat: boolean): HostPose {
  const compact = useMediaQuery("(max-width: 820px)");
  const diaryHeader = useMediaQuery("(max-width: 900px)");
  const [target, setTarget] = useState<Element | null>(null);
  useLayoutEffect(() => {
    setTarget(null);
    if (index === 3) return;
    const guide = (event: Event): void => {
      const from = event.target instanceof Element ? event.target : null;
      const next = from?.closest(".composer-shell, .trace-item, .trace-workbench, .mem-item, .mem-reader, .bar-col, .usage-table-card, .s-group");
      setTarget(next ?? null);
    };
    const clear = (): void => setTarget(null);
    document.addEventListener("pointerover", guide);
    document.addEventListener("focusin", guide);
    document.addEventListener("pointerleave", clear);
    return () => {
      document.removeEventListener("pointerover", guide);
      document.removeEventListener("focusin", guide);
      document.removeEventListener("pointerleave", clear);
    };
  }, [index, chat]);

  return useMemo(() => {
    const base = SPREADS[index]!.pose;
    // 窄屏的猫位于内容上方，仍向原来的左右栏看会指向屏幕外。
    const above = index === 2 ? diaryHeader : compact;
    let pose = base;
    if (index === 0 && chat) {
      pose = { ...base, pitch: 0.13, gazeY: 0.21, eyeKey: "curious", earL: 0.55, earR: 0.55, pointerScale: 0.33 };
    } else if (index !== 0 && above) {
      pose = { ...base, yaw: 0.14, pitch: 0.15, gazeX: 0.14, gazeY: 0.19 };
    }
    if (!target?.isConnected || target.closest("[inert]")) return pose;
    if (index === 0) return { ...pose, pitch: 0.16, gazeY: 0.27, eyeKey: "curious", earL: 0.85, earR: 0.9, pointerScale: 0.12 };

    const anchor = document.getElementById(`slotCat${index}`);
    if (!anchor) return pose;
    const head = anchor.getBoundingClientRect();
    const box = target.getBoundingClientRect();
    const yaw = Math.tanh((box.left + box.width / 2 - head.left - head.width / 2) / 300) * 0.36;
    const pitch = Math.tanh((box.top + box.height / 2 - head.top - head.height / 2) / 250) * 0.17;
    return {
      ...pose, yaw, pitch, gazeX: yaw, gazeY: pitch, pointerScale: 0.1,
      eyeKey: index === 4 ? "focused" : pose.eyeKey,
      blush: index === 2 ? 1 : pose.blush,
    };
  }, [index, chat, target, compact, diaryHeader]);
}

/** 使用原生模态对话框隔离焦点，搜索结果与键盘选择共享同一份顺序。 */
function CommandPalette({ commands, onClose }: { commands: Command[]; onClose: () => void }): ReactElement {
  const dialog = useRef<HTMLDialogElement>(null);
  const [query, setQuery] = useState("");
  const [index, setIndex] = useState(0);
  const matches = commands.filter(({ label, hint, keywords }) =>
    `${label} ${hint} ${keywords ?? ""}`.toLowerCase().includes(query.trim().toLowerCase()));
  const selected = Math.min(index, matches.length - 1);

  useLayoutEffect(() => {
    const element = dialog.current!;
    element.showModal();
    return () => element.close();
  }, []);
  useLayoutEffect(() => {
    dialog.current?.querySelector('[aria-selected="true"]')?.scrollIntoView({ block: "nearest" });
  }, [selected, query]);

  const choose = (command: Command): void => {
    dialog.current?.close();
    command.run();
  };

  return (
    <dialog className="cmd-dialog" ref={dialog} onClose={onClose} aria-label="快速跳转"
      onClick={(event) => { if (event.target === event.currentTarget) dialog.current?.close(); }}>
      <div className="cmd-input-row">
        <PanelIcon name="search" size={21} />
        <input autoFocus type="search" role="combobox" aria-label="搜索页面、主体或操作"
          aria-expanded="true" aria-controls="command-list" aria-activedescendant={selected >= 0 ? `cmd-${selected}` : undefined}
          value={query} onChange={(event) => { setQuery(event.target.value); setIndex(0); }}
          placeholder="搜索页面、主体或操作" autoComplete="off"
          onKeyDown={(event) => {
            if (event.nativeEvent.isComposing) return;
            if (event.key === "Escape") {
              event.preventDefault();
              dialog.current?.close();
              return;
            }
            if (!matches.length) return;
            if (event.key === "ArrowDown" || event.key === "ArrowUp") {
              event.preventDefault();
              setIndex((selected + (event.key === "ArrowDown" ? 1 : -1) + matches.length) % matches.length);
            } else if (event.key === "Enter" && matches[selected]) {
              event.preventDefault();
              choose(matches[selected]);
            }
          }} />
        <button type="button" aria-label="关闭" onClick={() => dialog.current?.close()}><kbd>Esc</kbd></button>
      </div>
      <div id="command-list" className="cmd-list" role="listbox" aria-label="匹配的操作">
        {matches.length === 0 && <p className="empty-whisper" role="status">没有匹配的页面或操作</p>}
        {matches.map((item, idx) => (
          <button key={`${item.label}-${item.hint}`} id={`cmd-${idx}`} type="button" className="cmd-item" role="option"
            aria-selected={selected === idx} tabIndex={-1} onClick={() => choose(item)}>
            <PanelIcon name={item.icon} />
            <span>{item.label}</span>
            {idx === selected ? <PanelIcon name="enter" /> : <small>{item.hint}</small>}
          </button>
        ))}
      </div>
    </dialog>
  );
}

/** 按当前主体挂载工作区，跨页保留编辑状态和猫的互动反馈。 */
export function EditorialDeck({
  client, state, agent, attention, route, botName, mascotVariant, mascotPalette, subjectInfos, currentSubjectId,
  dark, reduceMotion, alertBanner, onBotNamePreview, onVariantPreview, onPalettePreview, onSwitchSubject,
  onToggleDark, onToggleReduceMotion, onRefresh,
}: EditorialDeckProps): ReactElement {
  const pageIndex = routeToSpreadIndex(route);
  const { period } = useDaylight();
  const isChat = route.page === "chat";
  const [cmdOpen, setCmdOpen] = useState(false);
  // 离开时保留对话内容，避免退出动画和滚轮翻回时意外变成封面。
  const [lastLive, setLastLive] = useState<"home" | "chat">("home");
  const livePage = route.page === "home" || route.page === "chat" ? route.page : lastLive;
  useEffect(() => { setLastLive(livePage); }, [livePage]);
  useWheelNavigation(pageIndex, livePage, cmdOpen);
  // 切换主体时旧页面卸载，聊天草稿仍按主体保留到本标签页关闭。
  const [drafts] = useState(() => new Map<string, string>());
  const [noteCount, setNoteCount] = useState<number | null>(null);
  const [senseStats, setSenseStats] = useState("");
  const [usageText, setUsageText] = useState("");
  const [tourPose, setTourPose] = useState<HostPose | null>(null);
  const [arrowPeek, setArrowPeek] = useState(false);
  const displayName = botName.trim() || (currentSubjectId !== "default" && currentSubjectId) || "Purrcept";
  const multiSubject = subjectInfos.length > 1;
  const subjectIndex = subjectInfos.findIndex((subject) => subject.subjectId === currentSubjectId);
  const cat = useRef<CatReactions>(null);
  const placement = useCatPlacement(isChat ? "dockCatSlot" : `slotCat${pageIndex}`, reduceMotion, currentSubjectId);
  // 首页和对话表达运行状态，工作区保留自身神态，后台推理不会抢走视线。
  const mood = pageIndex === 0 ? agentStateToCatMood(agent, state.snapshot) : "idle";
  let pose: HostPose | null = usePagePose(pageIndex, isChat);
  if (pageIndex === 3 && tourPose) pose = tourPose;
  if (pageIndex === 0 && mood !== "idle") pose = null;
  const nudge = useCallback((dx: number, dy: number, roll: number) => cat.current?.nudge(dx, dy, roll), []);
  const cheer = useCallback(() => cat.current?.spin(), []);

  useLayoutEffect(() => {
    document.body.classList.toggle("night", dark);
    document.body.classList.toggle("reduce-motion", reduceMotion);
  }, [dark, reduceMotion]);

  const switchSubject = useCallback((index: number): void => {
    const target = subjectInfos[index];
    if (!target || index === subjectIndex) return;
    setArrowPeek(false);
    cat.current?.spin(index > subjectIndex ? 1 : -1);
    setNoteCount(null);
    setSenseStats("");
    setUsageText("");
    setTourPose(null);
    onSwitchSubject(target.subjectId);
  }, [onSwitchSubject, subjectIndex, subjectInfos]);

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent): void => {
      if (event.isComposing || event.defaultPrevented) return;
      if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "k") {
        event.preventDefault();
        setCmdOpen((open) => !open);
        return;
      }
      if (cmdOpen || event.metaKey || event.ctrlKey || event.altKey) return;
      if (event.key === "Escape" && isChat) {
        navigate("home");
        return;
      }
      // 长内容和表单沿用浏览器的滚动、光标与选择行为，不在滚动边界强制换页。
      const target = event.target as HTMLElement;
      if (target.closest("textarea,input,select,[contenteditable],[data-inner-scroll]")) return;
      const spread = document.querySelector(".spread:not([inert])");
      if (spread && spread.scrollHeight > spread.clientHeight + 1) return;
      if (event.key === "PageUp" || event.key === "PageDown") {
        const next = SPREADS[pageIndex + (event.key === "PageDown" ? 1 : -1)];
        if (next) { event.preventDefault(); navigate(next.defaultPage); }
      } else if (event.key === "Home") {
        navigate("home");
      } else if (multiSubject && pageIndex === 0 && !isChat && ["ArrowLeft", "ArrowRight"].includes(event.key)) {
        event.preventDefault();
        switchSubject((subjectIndex + (event.key === "ArrowRight" ? 1 : -1) + subjectInfos.length) % subjectInfos.length);
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [cmdOpen, isChat, multiSubject, pageIndex, subjectIndex, subjectInfos.length, switchSubject]);

  const themeLabel = dark ? "切换到浅色模式" : "切换到深色模式";
  const motionLabel = reduceMotion ? "恢复动态效果" : "减少动态效果";
  const commands: Command[] = [
    ...SPREADS.map((spread) => {
      const page = PAGES.find((item) => item.id === spread.defaultPage);
      return {
        icon: spread.id, label: spread.label, hint: spread.defaultPage,
        keywords: page && `${page.label} ${page.description}`,
        run: () => navigate(spread.defaultPage),
      };
    }),
    { icon: "chat", label: "对话记录", hint: "chat", keywords: "聊天 消息", run: () => navigate("chat") },
    { icon: "trace", label: "待处理事项", hint: "attention", run: () => navigate("attention") },
    { icon: dark ? "sun" : "moon", label: themeLabel, hint: dark ? "日间" : "夜间 · 暗色", run: onToggleDark },
    { icon: "motion", label: motionLabel, hint: "动效", run: onToggleReduceMotion },
  ];
  subjectInfos.forEach((subject, index) => {
    if (index !== subjectIndex) {
      commands.push({ icon: "switch", label: `切换到 ${subject.name}`, hint: subject.subjectId, run: () => switchSubject(index) });
    }
  });

  return (
    <div className="ed-root" data-page={pageIndex} data-period={period}>
      <Landscape period={period} interactive={pageIndex === 0 && !reduceMotion} />
      <PageRail index={pageIndex} attention={attention.filter((item) => item.needsUser).length}
        summaries={[
          `${displayName} · ${agent.headline}`,
          attention.length ? `${attention.length} 项待处理` : "行动记录与审查",
          noteCount ? `${noteCount} 篇笔记与记忆` : "随笔、记忆与技能",
          senseStats || "设备与调音",
          usageText || "模型与调用明细",
          "角色、模型与插件",
        ]} />
      <header className="panel-header">
        <div className="brand-area">
          <a className="brand" href="#/home" aria-label="Purrcept 首页"><BrandMark /><span>Purrcept</span></a>
          {multiSubject && pageIndex !== 0 && (
            <button type="button" className="subject-picker" title={displayName} onClick={() => setCmdOpen(true)}>
              <span>{displayName}</span><PanelIcon name="switch" size={16} />
            </button>
          )}
        </div>
        <div className="panel-tools">
          <button type="button" className="cmd-open" title="快速跳转" aria-label="快速跳转"
            aria-keyshortcuts="Control+k Meta+k" onClick={() => setCmdOpen(true)}>
            <PanelIcon name="search" size={19} />
            <kbd>{/Mac|iPhone|iPad/.test(navigator.platform) ? "⌘ K" : "Ctrl K"}</kbd>
          </button>
          <button type="button" className="icon-btn" title={motionLabel} aria-label="减少动态" aria-pressed={reduceMotion} onClick={onToggleReduceMotion}>
            <PanelIcon name={reduceMotion ? "pause" : "motion"} size={20} />
          </button>
          <button type="button" className="icon-btn theme-btn" title={themeLabel} aria-label="切换明暗" aria-pressed={dark} onClick={onToggleDark}>
            <PanelIcon key={themeLabel} name={dark ? "sun" : "moon"} size={20} />
          </button>
        </div>
      </header>

      {alertBanner && (
        <div className="ed-alert" role="alert">
          <span>{alertBanner}</span>
          <button type="button" onClick={onRefresh}>立即重试</button>
        </div>
      )}

      <main className="spatial-viewport">
        <div className="spatial-deck" key={currentSubjectId} style={{ transform: `translateY(${-pageIndex * 100}%)` }}>
          <SpreadLive period={period}
            client={client} state={state} active={pageIndex === 0} isChat={livePage === "chat"} reduceMotion={reduceMotion}
            displayName={displayName} agent={agent} attention={attention} subjectInfos={subjectInfos}
            subjectIndex={subjectIndex} onSwitchSubject={switchSubject} onArrowHover={setArrowPeek}
            drafts={drafts} noteCount={noteCount} senseStats={senseStats} usageText={usageText} onNudge={nudge}
          />
          <SpreadTrace client={client} state={state} attention={attention} active={pageIndex === 1} route={route}
            onNudge={nudge} onCheer={cheer} />
          <SpreadMemory client={client} active={pageIndex === 2} onNudge={nudge} onCheer={cheer} onCountChange={setNoteCount} />
          <SpreadSenses client={client} state={state} active={pageIndex === 3} initialSelected={route.page === "devices" ? route.id : null}
            onTourGuide={setTourPose} onSenseStatsChange={setSenseStats} />
          <SpreadUsage client={client} state={state} active={pageIndex === 4} onNudge={nudge} onHitRateChange={setUsageText} />
          <SpreadSettings client={client} state={state} active={pageIndex === 5} botName={displayName}
            mascotVariant={mascotVariant} mascotPalette={mascotPalette} subjectCount={subjectInfos.length} onBotNamePreview={onBotNamePreview}
            onVariantPreview={onVariantPreview} onPalettePreview={onPalettePreview} onGotoSpread={(idx) => navigate(SPREADS[idx]!.defaultPage)} />
        </div>
        <div className="cat-plane">
          <div className="living-cat" ref={placement} data-expression={pose?.eyeKey ?? mood}>
            <CatHead ref={cat} variant={mascotVariant} palette={mascotPalette} dark={dark} mood={mood} size="100%" reduceMotion={reduceMotion}
              cutoutWidth={isChat ? 10 : pageIndex === 5 ? 0 : 15}
              cutoutColor="var(--ground)"
              gazeOverride={arrowPeek && pageIndex === 0 && !isChat ? { x: 0.88, y: -0.06 } : null}
              pose={pose}
              ariaLabel={`${displayName}，点击互动，拖动转头`} />
          </div>
        </div>
      </main>
      {cmdOpen && <CommandPalette commands={commands} onClose={() => setCmdOpen(false)} />}
    </div>
  );
}
