import {
      useCallback,
      useEffect,
      useMemo,
      useRef,
      useState,
      type FormEvent,
      type PointerEvent as ReactPointerEvent,
      type ReactElement,
    } from "react";
    import {
      VolumetricCatEngine,
      type CatRenderFrame,
      type HostPose,
      type MascotVariant,
    } from "../cat3d/engine";
    import type { PanelClient, PanelState } from "../client";
    import type { ChatFeed } from "../model/admin";
    import type { AgentView } from "../model/agent";
    import type { AttentionItem } from "../model/attention";
    import { routeHref, type Route } from "../model/routes";
    import { SpreadLive } from "./SpreadLive";
    import { SpreadMemory } from "./SpreadMemory";
    import { SpreadSenses } from "./SpreadSenses";
    import { SpreadSettings } from "./SpreadSettings";
    import { SpreadTrace, type TraceSummaryCounts } from "./SpreadTrace";
    import { SpreadUsage } from "./SpreadUsage";
    import {
      SPREADS,
      agentStateToCatMood,
      routeToSpreadIndex,
      type SubjectSummary,
    } from "./spreads";

    interface Spring { x: number; v: number; t: number; }
    const mkSpring = (val = 0): Spring => ({ x: val, v: 0, t: val });
    const stepSpring = (s: Spring, dt: number, st: number, damp: number): void => {
      const a = (s.t - s.x) * st - s.v * damp;
      s.v += a * dt;
      s.x += s.v * dt;
    };
    const springBusy = (s: Spring, eps = 0.25): boolean => Math.abs(s.x - s.t) > eps || Math.abs(s.v) > eps * 1.5;
    const clamp01 = (v: number): number => (v < 0 ? 0 : v > 1 ? 1 : v);

    const CAT_BASE = 220;
    const DOCK_NAME_SCALE = 0.25;

    export interface EditorialDeckProps {
      client: PanelClient;
      state: PanelState;
      agent: AgentView;
      attention: readonly AttentionItem[];
      route: Route;
      botName: string;
      mascotVariant: MascotVariant;
      subjectInfos: readonly SubjectSummary[];
      currentSubjectId: string | null;
      dark: boolean;
      reduceMotion: boolean;
      alertBanner: string | null;
      onBotNamePreview: (name: string) => void;
      onVariantPreview: (variant: MascotVariant) => void;
      onSwitchSubject: (subjectId: string) => void;
      onToggleDark: () => void;
      onToggleReduceMotion: () => void;
      onRefresh: () => void;
    }

    interface LiquidBurst { id: number; text: string; x0: number; y0: number; x1: number; y1: number; }

    export function EditorialDeck({
      client, state, agent, attention, route, botName, mascotVariant, subjectInfos, currentSubjectId,
      dark, reduceMotion, alertBanner, onBotNamePreview, onVariantPreview, onSwitchSubject,
      onToggleDark, onToggleReduceMotion, onRefresh,
    }: EditorialDeckProps): ReactElement {
      const [pageIndex, setPageIndex] = useState<number>(() => routeToSpreadIndex(route));
      const [liveMode, setLiveMode] = useState<"stage" | "agent">(() => (route.page === "chat" ? "agent" : "stage"));
      const [rafSleeping, setRafSleeping] = useState(false);
      const [cmdOpen, setCmdOpen] = useState(false);
      const [cmdQuery, setCmdQuery] = useState("");
      const [switching, setSwitching] = useState(false);

      const [chatFeed, setChatFeed] = useState<ChatFeed | null>(null);
      const [draft, setDraft] = useState("");
      const [sending, setSending] = useState(false);
      const [sendErr, setSendErr] = useState<string | null>(null);
      const [burst, setBurst] = useState<LiquidBurst | null>(null);

      const [traceCounts, setTraceCounts] = useState<TraceSummaryCounts>({ total: 0, issues: 0, attention: 0 });
      const [noteCount, setNoteCount] = useState<number>(0);
      const [senseStats, setSenseStats] = useState<string>("感官就绪");
      const [usageHitText, setUsageHitText] = useState<string>("模型用量");

      const displayName = botName.trim() || currentSubjectId || "Purrcept";
      const multiSubject = subjectInfos.length > 1;
      const currentSubIdx = useMemo(() => {
        const idx = subjectInfos.findIndex((s) => s.subjectId === currentSubjectId);
        return idx >= 0 ? idx : 0;
      }, [subjectInfos, currentSubjectId]);
      const nextSubject = multiSubject ? subjectInfos[(currentSubIdx + 1) % subjectInfos.length] : undefined;

      useEffect(() => {
        const targetIdx = routeToSpreadIndex(route);
        setPageIndex(targetIdx);
        if (route.page === "chat") setLiveMode("agent");
        else if (route.page === "home") setLiveMode("stage");
      }, [route]);

      const deckRef = useRef<HTMLDivElement>(null);
      const livingNameRef = useRef<HTMLDivElement>(null);
      const livingCatRef = useRef<HTMLDivElement>(null);
      const flyingCompRef = useRef<HTMLDivElement>(null);
      const sendBtnRef = useRef<HTMLButtonElement>(null);
      const tickInnerRef = useRef<HTMLDivElement>(null);
      const railScrubRef = useRef(false);
      const wheelLockUntilRef = useRef(0);

      const engineRef = useRef<VolumetricCatEngine | null>(null);
      if (engineRef.current === null) {
        const e = new VolumetricCatEngine();
        e.setVariant(mascotVariant);
        e.setMood("idle", true);
        e.setHostPose(SPREADS[0]!.pose);
        e.step(0.5);
        engineRef.current = e;
      }
      const catRootGRef = useRef<SVGGElement>(null);
      const catCutoutRef = useRef<SVGPathElement>(null);
      const catBodyRef = useRef<SVGPathElement>(null);
      const eye0Ref = useRef<SVGPathElement>(null);
      const eye1Ref = useRef<SVGPathElement>(null);
      const blush0Ref = useRef<SVGEllipseElement>(null);
      const blush1Ref = useRef<SVGEllipseElement>(null);
      const dotRefs = useRef<(SVGCircleElement | null)[]>([]);
      const ribBackRefs = useRef<(SVGPathElement | null)[]>([]);
      const ribFrontRefs = useRef<(SVGPathElement | null)[]>([]);
      const dragRef = useRef({ active: false, moved: false, x: 0, y: 0, yaw: 0, pitch: 0 });

      const spRef = useRef({
        deckY: mkSpring(0), morph: mkSpring(0),
        catX: mkSpring(720), catY: mkSpring(260), catS: mkSpring(1), catCut: mkSpring(20),
        nameX: mkSpring(720), nameY: mkSpring(420), nameS: mkSpring(1), nameSlideX: mkSpring(0),
        compX: mkSpring(440), compY: mkSpring(520), compW: mkSpring(560),
        geomInit: false, pageIndex: 0, liveMode: "stage" as "stage" | "agent", reduceMotion: false,
      });
      spRef.current.pageIndex = pageIndex;
      spRef.current.liveMode = liveMode;
      spRef.current.reduceMotion = reduceMotion;

      const wakeRef = useRef<() => void>(() => {});
      const pageIndexRef = useRef(pageIndex);
      pageIndexRef.current = pageIndex;
      const liveModeRef = useRef(liveMode);
      liveModeRef.current = liveMode;

      const measureTargets = useCallback((immediate = false): void => {
        const sp = spRef.current;
        const vh = window.innerHeight || 900;
        const idx = sp.pageIndex;
        const mode = sp.liveMode;
        sp.deckY.t = idx * vh;
        sp.morph.t = mode === "agent" ? 1 : 0;

        const rectAt = (id: string, spreadIdx: number) => {
          const el = document.getElementById(id);
          if (!el) return null;
          const r = el.getBoundingClientRect();
          const shiftY = sp.deckY.x - spreadIdx * vh;
          return { left: r.left, top: r.top + shiftY, width: r.width, height: r.height, cx: r.left + r.width / 2, cy: r.top + shiftY + r.height / 2 };
        };

        const catDest = rectAt(idx === 0 && mode === "agent" ? "dockCatSlot" : `slotCat${idx}`, idx);
        if (catDest && catDest.width > 10) {
          sp.catX.t = catDest.cx;
          sp.catY.t = catDest.cy;
          sp.catS.t = catDest.width / CAT_BASE;
        }

        const def = SPREADS[idx] ?? SPREADS[0]!;
        sp.catCut.t = idx === 0 && mode === "agent" ? 17 : def.cutout;
        if (catCutoutRef.current) {
          catCutoutRef.current.setAttribute("stroke", def.onPaper ? "var(--paper)" : "var(--ground)");
        }

        const sn = rectAt("stageNameSlot", 0);
        const dn = rectAt("dockNameSlot", 0);
        const sc = rectAt("stageComposerSlot", 0);
        const ac = rectAt("agentComposerSlot", 0);
        if (sn && dn && sn.width > 0) {
          const tn = mode === "agent" ? { cx: dn.cx, cy: dn.cy, scale: DOCK_NAME_SCALE } : { cx: sn.cx, cy: sn.cy, scale: 1.0 };
          sp.nameX.t = tn.cx; sp.nameY.t = tn.cy; sp.nameS.t = tn.scale;
        }
        if (sc && ac && sc.width > 0) {
          const tc = mode === "agent" ? { left: ac.left, top: ac.top + 10, width: ac.width } : { left: sc.left, top: sc.top, width: sc.width };
          sp.compX.t = tc.left; sp.compY.t = tc.top; sp.compW.t = tc.width;
        }

        if (immediate || !sp.geomInit || sp.reduceMotion) {
          for (const k of ["deckY", "morph", "catX", "catY", "catS", "catCut", "nameX", "nameY", "nameS", "compX", "compY", "compW"] as const) {
            sp[k].x = sp[k].t; sp[k].v = 0;
          }
          sp.geomInit = true;
        }
        wakeRef.current();
      }, []);

      useEffect(() => {
        const b = document.body;
        b.classList.add("font-notosans");
        b.dataset.page = String(pageIndex);
        b.classList.toggle("mode-stage", liveMode === "stage");
        b.classList.toggle("mode-agent", liveMode === "agent");
        b.classList.toggle("night", dark);
        b.classList.toggle("reduce-motion", reduceMotion);
        b.classList.toggle("single-subject", !multiSubject);
        b.classList.toggle("switching-subject", switching);
        return () => {
          b.classList.remove("mode-stage", "mode-agent", "night", "reduce-motion", "single-subject", "switching-subject");
        };
      }, [dark, liveMode, multiSubject, pageIndex, reduceMotion, switching]);

      const goToSpread = useCallback((nextIdx: number, subMode?: "stage" | "agent"): void => {
        const clamped = Math.max(0, Math.min(SPREADS.length - 1, nextIdx));
        const prevIdx = pageIndexRef.current;
        const prevCx = spRef.current.catX.x;
        setPageIndex(clamped);
        if (clamped === 0 && subMode) setLiveMode(subMode);

        const spDef = SPREADS[clamped] ?? SPREADS[0]!;
        const nextPage = clamped === 0 && (subMode ?? liveModeRef.current) === "agent" ? "chat" : spDef.defaultPage;
        try { window.history.replaceState(null, "", routeHref({ page: nextPage, id: null })); } catch {}

        const eng = engineRef.current;
        if (eng) {
          if (clamped === 0 && eng.mood !== "idle") eng.setHostPose(null);
          else eng.setHostPose(spDef.pose);
          if (prevIdx !== clamped && !spRef.current.reduceMotion) {
            const dxSign = Math.sign(spRef.current.catX.t - prevCx) || (clamped > prevIdx ? 1 : -1);
            const dyDir = clamped > prevIdx ? 1 : -1;
            spRef.current.catX.v += dxSign * 155;
            spRef.current.catY.v += dyDir * 85;
            eng.nudge(dxSign * 0.36, dyDir * 0.18, 2.8);
          }
        }
        window.requestAnimationFrame(() => measureTargets(false));
      }, [measureTargets]);

      useEffect(() => {
        const id = window.requestAnimationFrame(() => measureTargets(!spRef.current.geomInit));
        const onResize = (): void => measureTargets(true);
        window.addEventListener("resize", onResize);
        return () => { window.cancelAnimationFrame(id); window.removeEventListener("resize", onResize); };
      }, [liveMode, measureTargets, pageIndex]);

      const mood = agentStateToCatMood(agent, state.snapshot);
      useEffect(() => {
        const eng = engineRef.current;
        if (!eng) return;
        eng.setVariant(mascotVariant);
        eng.setReduceMotion(reduceMotion);
        eng.setMood(mood, false);
        const spDef = SPREADS[pageIndex] ?? SPREADS[0]!;
        if (pageIndex === 0 && mood !== "idle") eng.setHostPose(null);
        else eng.setHostPose(spDef.pose);
        wakeRef.current();
      }, [mascotVariant, mood, pageIndex, reduceMotion]);

      const triggerSubjectSwitch = useCallback((targetId: string, dir: 1 | -1 = 1): void => {
        if (!targetId || targetId === currentSubjectId) return;
        setSwitching(true);
        const eng = engineRef.current;
        if (eng && !reduceMotion) {
          eng.triggerSpin(dir, 1);
          eng.nudge(dir * 0.45, -0.12, 2.6);
        }
        if (!reduceMotion) {
          spRef.current.nameSlideX.x = dir * 44;
          spRef.current.nameSlideX.v = -dir * 260;
          spRef.current.nameSlideX.t = 0;
        }
        onSwitchSubject(targetId);
        wakeRef.current();
        window.setTimeout(() => setSwitching(false), reduceMotion ? 0 : 280);
      }, [currentSubjectId, onSwitchSubject, reduceMotion]);

      const paintCat = useCallback((frame: CatRenderFrame, cutW: number): void => {
        if (catRootGRef.current) catRootGRef.current.setAttribute("transform", `translate(${frame.tx.toFixed(2)} ${frame.ty.toFixed(2)})`);
        if (catCutoutRef.current) {
          catCutoutRef.current.setAttribute("d", frame.silPath);
          catCutoutRef.current.setAttribute("stroke-width", cutW.toFixed(1));
          catCutoutRef.current.style.display = cutW > 0.5 ? "" : "none";
        }
        if (catBodyRef.current) catBodyRef.current.setAttribute("d", frame.silPath);
        const eyeNodes = [eye0Ref.current, eye1Ref.current];
        frame.eyes.forEach((eye, i) => {
          const el = eyeNodes[i];
          if (!el) return;
          if (!eye.visible || eye.opacity < 0.01) { el.style.display = "none"; return; }
          el.style.display = ""; el.setAttribute("d", eye.path); el.setAttribute("opacity", eye.opacity.toFixed(3));
          const [a, b, c, d] = eye.mat;
          el.setAttribute("transform", `matrix(${a.toFixed(4)} ${b.toFixed(4)} ${c.toFixed(4)} ${d.toFixed(4)} ${eye.x.toFixed(2)} ${eye.y.toFixed(2)})`);
        });
        const blushNodes = [blush0Ref.current, blush1Ref.current];
        blushNodes.forEach((el, i) => {
          if (!el) return;
          const bl = frame.blushes[i];
          if (!bl || !bl.visible || bl.opacity < 0.01) { el.style.display = "none"; return; }
          el.style.display = ""; el.setAttribute("opacity", bl.opacity.toFixed(3));
          const [a, b, c, d] = bl.mat;
          el.setAttribute("transform", `matrix(${a.toFixed(4)} ${b.toFixed(4)} ${c.toFixed(4)} ${d.toFixed(4)} ${bl.x.toFixed(2)} ${bl.y.toFixed(2)})`);
        });
        for (let i = 0; i < 3; i++) {
          const el = dotRefs.current[i], dot = frame.thinkDots[i];
          if (!el) continue;
          if (!dot) el.style.display = "none";
          else { el.style.display = ""; el.setAttribute("cx", dot.x.toFixed(1)); el.setAttribute("cy", dot.y.toFixed(1)); el.setAttribute("r", dot.r.toFixed(2)); el.setAttribute("opacity", dot.opacity.toFixed(3)); }
        }
        for (let i = 0; i < 2; i++) {
          const rb = ribBackRefs.current[i], rf = ribFrontRefs.current[i], rib = frame.ribbons[i];
          if (rb) { if (!rib || !rib.back) rb.style.display = "none"; else { rb.style.display = ""; rb.setAttribute("d", rib.back); rb.setAttribute("opacity", rib.opacity.toFixed(3)); } }
          if (rf) { if (!rib || !rib.front) rf.style.display = "none"; else { rf.style.display = ""; rf.setAttribute("d", rib.front); rf.setAttribute("opacity", rib.opacity.toFixed(3)); } }
        }
      }, []);

      useEffect(() => {
        let rafId = 0, running = false, lastT = performance.now(), quietSince = 0, lastSleepUi = false;

        const applyLayout = (): void => {
          const sp = spRef.current;
          const vh = window.innerHeight || 900;
          const deckY = sp.deckY.x;
          if (deckRef.current) deckRef.current.style.transform = `translate3d(0, ${(-deckY).toFixed(2)}px, 0)`;
          if (livingCatRef.current) {
            const half = CAT_BASE / 2;
            livingCatRef.current.style.transform = `translate3d(${(sp.catX.x - half).toFixed(2)}px, ${(sp.catY.x - half).toFixed(2)}px, 0) scale(${sp.catS.x.toFixed(4)})`;
          }
          const m = clamp01(sp.morph.x);
          const slide0 = -deckY;
          const vis0 = clamp01(1 - Math.abs(deckY) / (vh * 0.45));
          if (livingNameRef.current) {
            livingNameRef.current.style.transform = `translate3d(${(sp.nameX.x + sp.nameSlideX.x).toFixed(2)}px, ${(sp.nameY.x + slide0).toFixed(2)}px, 0) translate(-50%, -50%) scale(${sp.nameS.x.toFixed(4)})`;
            livingNameRef.current.style.opacity = vis0.toFixed(3);
            livingNameRef.current.style.pointerEvents = vis0 > 0.2 ? "auto" : "none";
          }
          if (flyingCompRef.current) {
            flyingCompRef.current.style.transform = `translate3d(${sp.compX.x.toFixed(2)}px, ${(sp.compY.x + slide0).toFixed(2)}px, 0)`;
            flyingCompRef.current.style.width = `${Math.max(260, sp.compW.x).toFixed(1)}px`;
            flyingCompRef.current.style.opacity = vis0.toFixed(3);
            flyingCompRef.current.style.pointerEvents = vis0 > 0.2 ? "auto" : "none";
          }
          const hs = document.getElementById("heroStage");
          const al = document.getElementById("agentLayer");
          const tv = document.getElementById("topVeil");
          const ds = document.getElementById("agentDockStage");
          if (hs) { hs.style.opacity = (1 - m).toFixed(3); hs.style.pointerEvents = m < 0.5 ? "auto" : "none"; }
          if (al) { al.style.opacity = m.toFixed(3); al.style.pointerEvents = m >= 0.5 ? "auto" : "none"; }
          if (tv) tv.style.opacity = m.toFixed(3);
          if (ds) ds.style.opacity = m.toFixed(3);
        };

        const tick = (now: number): void => {
          const dt = Math.min(0.05, Math.max(0.001, (now - lastT) / 1000));
          lastT = now;
          const sp = spRef.current;
          const eng = engineRef.current;
          if (sp.reduceMotion) {
            for (const k of ["deckY", "morph", "catX", "catY", "catS", "catCut", "nameX", "nameY", "nameS", "nameSlideX", "compX", "compY", "compW"] as const) {
              sp[k].x = sp[k].t; sp[k].v = 0;
            }
          } else {
            stepSpring(sp.deckY, dt, 195, 27); stepSpring(sp.morph, dt, 220, 28);
            stepSpring(sp.catX, dt, 165, 24); stepSpring(sp.catY, dt, 155, 23);
            stepSpring(sp.catS, dt, 175, 25); stepSpring(sp.catCut, dt, 190, 26);
            stepSpring(sp.nameX, dt, 210, 27); stepSpring(sp.nameY, dt, 210, 27);
            stepSpring(sp.nameS, dt, 210, 27); stepSpring(sp.nameSlideX, dt, 260, 28);
            stepSpring(sp.compX, dt, 220, 28); stepSpring(sp.compY, dt, 220, 28); stepSpring(sp.compW, dt, 220, 28);
          }
          applyLayout();
          if (eng) { eng.step(dt); paintCat(eng.computeFrame(sp.catCut.x), sp.catCut.x); }

          const anyBusy =
            Boolean(eng?.isActive()) || springBusy(sp.deckY, 0.35) || springBusy(sp.morph, 0.004) ||
            springBusy(sp.catX, 0.35) || springBusy(sp.catY, 0.35) || springBusy(sp.catS, 0.004) ||
            springBusy(sp.nameX, 0.35) || springBusy(sp.nameY, 0.35) || springBusy(sp.nameSlideX, 0.35) ||
            springBusy(sp.compX, 0.35) || springBusy(sp.compY, 0.35);

          if (anyBusy) {
            quietSince = 0;
            if (lastSleepUi) { lastSleepUi = false; setRafSleeping(false); }
            rafId = window.requestAnimationFrame(tick);
          } else {
            if (quietSince === 0) quietSince = now;
            if (now - quietSince > 1500) {
              running = false;
              if (!lastSleepUi) { lastSleepUi = true; setRafSleeping(true); }
            } else {
              rafId = window.requestAnimationFrame(tick);
            }
          }
        };

        const wake = (): void => {
          quietSince = 0;
          if (lastSleepUi) { lastSleepUi = false; setRafSleeping(false); }
          if (!running) { running = true; lastT = performance.now(); rafId = window.requestAnimationFrame(tick); }
        };
        wakeRef.current = wake;
        wake();

        const onPMove = (e: PointerEvent): void => {
          const eng = engineRef.current;
          if (!eng || dragRef.current.active || spRef.current.reduceMotion) return;
          eng.setPointer((e.clientX - spRef.current.catX.x) / (window.innerWidth * 0.45), (e.clientY - spRef.current.catY.x) / (window.innerHeight * 0.45), true);
          wake();
        };
        const onPLeave = (): void => { engineRef.current?.setPointer(0, 0, false); wake(); };
        window.addEventListener("pointermove", onPMove, { passive: true });
        window.addEventListener("pointerleave", onPLeave);
        return () => { window.cancelAnimationFrame(rafId); window.removeEventListener("pointermove", onPMove); window.removeEventListener("pointerleave", onPLeave); };
      }, [paintCat]);

      useEffect(() => {
        const onWheel = (e: WheelEvent): void => {
          if (cmdOpen) return;
          const target = e.target as HTMLElement | null;
          const inner = target?.closest?.('[data-inner-scroll="true"]') as HTMLElement | null;
          if (inner && inner.scrollHeight > inner.clientHeight + 2) {
            const atTop = inner.scrollTop <= 1;
            const atBottom = inner.scrollTop + inner.clientHeight >= inner.scrollHeight - 2;
            if ((e.deltaY < 0 && !atTop) || (e.deltaY > 0 && !atBottom)) return;
          }
          if (Math.abs(e.deltaY) < 16) return;
          const now = performance.now();
          if (now < wheelLockUntilRef.current) return;
          wheelLockUntilRef.current = now + 420;
          const next = Math.max(0, Math.min(SPREADS.length - 1, pageIndexRef.current + (e.deltaY > 0 ? 1 : -1)));
          if (next !== pageIndexRef.current) { e.preventDefault(); goToSpread(next); }
        };

        const onKeyDown = (e: KeyboardEvent): void => {
          if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") {
            e.preventDefault(); setCmdOpen((o) => !o); setCmdQuery(""); return;
          }
          if (e.key === "Escape") {
            if (cmdOpen) { setCmdOpen(false); return; }
            if (pageIndexRef.current === 0 && liveModeRef.current === "agent") {
              setLiveMode("stage"); window.requestAnimationFrame(() => measureTargets(false));
            }
            return;
          }
          if (cmdOpen) return;
          const tag = (e.target as HTMLElement | null)?.tagName ?? "";
          if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return;
          if (e.key === "PageDown" || (e.key === "ArrowDown" && !e.shiftKey)) {
            if (pageIndexRef.current < SPREADS.length - 1) { e.preventDefault(); goToSpread(pageIndexRef.current + 1); }
          } else if (e.key === "PageUp" || (e.key === "ArrowUp" && !e.shiftKey)) {
            if (pageIndexRef.current > 0) { e.preventDefault(); goToSpread(pageIndexRef.current - 1); }
          } else if (e.key === "Home") {
            goToSpread(0, "stage");
          } else if (pageIndexRef.current === 0 && liveModeRef.current === "stage" && subjectInfos.length > 1 && (e.key === "ArrowRight" || e.key === "ArrowLeft")) {
            e.preventDefault();
            const dir: 1 | -1 = e.key === "ArrowRight" ? 1 : -1;
            const target = subjectInfos[(currentSubIdx + dir + subjectInfos.length) % subjectInfos.length];
            if (target) triggerSubjectSwitch(target.subjectId, dir);
          }
        };

        window.addEventListener("wheel", onWheel, { passive: false });
        window.addEventListener("keydown", onKeyDown);
        return () => { window.removeEventListener("wheel", onWheel); window.removeEventListener("keydown", onKeyDown); };
      }, [cmdOpen, currentSubIdx, goToSpread, measureTargets, subjectInfos, triggerSubjectSwitch]);

      const loadChat = useCallback(async (): Promise<void> => {
        if (!state.online) return;
        try { setChatFeed(await client.chatFeed(40)); } catch {}
      }, [client, state.online]);

      useEffect(() => {
        void loadChat();
        if (pageIndex !== 0) return;
        const t = window.setInterval(() => { if (document.visibilityState === "visible") void loadChat(); }, 3000);
        return () => window.clearInterval(t);
      }, [loadChat, pageIndex]);

      const handleSendChat = async (e: FormEvent): Promise<void> => {
        e.preventDefault();
        const text = draft.trim();
        if (!text || sending) return;
        setSending(true); setSendErr(null);

        if (!reduceMotion && sendBtnRef.current) {
          const r = sendBtnRef.current.getBoundingClientRect();
          const sEl = document.getElementById("agentScroll");
          const sRect = sEl?.getBoundingClientRect();
          const id = Date.now();
          setBurst({
            id, text, x0: r.left + r.width / 2, y0: r.top + r.height / 2,
            x1: sRect ? sRect.right - 140 : window.innerWidth * 0.65,
            y1: sRect ? Math.min(sRect.bottom - 60, window.innerHeight * 0.68) : window.innerHeight * 0.65,
          });
          window.setTimeout(() => setBurst((cur) => (cur?.id === id ? null : cur)), 440);
        }
        if (liveMode !== "agent") { setLiveMode("agent"); window.requestAnimationFrame(() => measureTargets(false)); }
        engineRef.current?.nudge(0, -0.18, 2.2);
        wakeRef.current();
        try {
          await client.sendChat(text);
          setDraft("");
          await loadChat();
          window.setTimeout(() => {
            const sEl = document.getElementById("agentScroll");
            if (sEl) sEl.scrollTop = sEl.scrollHeight;
          }, 60);
        } catch (err) {
          setSendErr(err instanceof Error ? err.message : String(err));
        } finally {
          setSending(false);
        }
      };

      const onCatDown = (e: ReactPointerEvent<HTMLDivElement>): void => {
        e.currentTarget.setPointerCapture?.(e.pointerId);
        const eng = engineRef.current;
        dragRef.current = { active: true, moved: false, x: e.clientX, y: e.clientY, yaw: eng?.yaw.x ?? 0, pitch: eng?.pitch.x ?? 0 };
        wakeRef.current();
      };
      const onCatMove = (e: ReactPointerEvent<HTMLDivElement>): void => {
        const d = dragRef.current;
        if (!d.active) return;
        const dx = e.clientX - d.x, dy = e.clientY - d.y;
        if (Math.hypot(dx, dy) > 4) d.moved = true;
        engineRef.current?.setDrag(true, d.yaw + dx * 0.012, d.pitch + dy * 0.008);
        wakeRef.current();
      };
      const onCatUp = (): void => {
        const d = dragRef.current;
        if (!d.active) return;
        d.active = false;
        const eng = engineRef.current;
        if (eng) { eng.setDrag(false, 0, 0); if (!d.moved) eng.poke(); }
        wakeRef.current();
      };

      const scrubRailToY = (clientY: number): void => {
        const el = tickInnerRef.current;
        if (!el) return;
        const r = el.getBoundingClientRect();
        const idx = Math.round(clamp01((clientY - r.top) / Math.max(1, r.height)) * (SPREADS.length - 1));
        if (idx !== pageIndexRef.current) goToSpread(idx);
      };

      const handleNudge = useCallback((dx: number, dy: number, roll: number): void => {
        engineRef.current?.nudge(dx, dy, Math.abs(roll) + 1.2);
        wakeRef.current();
      }, []);
      const handleCheer = useCallback((): void => {
        engineRef.current?.triggerSpin(1, 1);
        wakeRef.current();
      }, []);
      const handleTourGuide = useCallback((yaw: number, pitch: number): void => {
        const eng = engineRef.current;
        if (!eng) return;
        const base = SPREADS[3]!.pose;
        const nextPose: HostPose = { ...base, yaw, pitch, gazeX: yaw * 0.85, gazeY: pitch * 0.8 };
        eng.setHostPose(nextPose);
        wakeRef.current();
      }, []);

      const cmdItems = useMemo(() => {
        const q = cmdQuery.trim().toLowerCase();
        const list: { label: string; hint: string; run: () => void }[] = [
          ...SPREADS.map((s) => ({ label: `${s.num} ${s.label}`, hint: `#/${s.defaultPage}`, run: () => goToSpread(s.index, s.index === 0 ? "stage" : undefined) })),
          { label: "01 现场对话流", hint: "Agent 态", run: () => goToSpread(0, "agent") },
          { label: dark ? "切换到日间暖纸主题" : "切换到暗色夜间主题", hint: "Theme", run: onToggleDark },
          { label: reduceMotion ? "恢复物理弹簧动效" : "开启减少动态模式", hint: "Motion", run: onToggleReduceMotion },
        ];
        if (multiSubject) {
          subjectInfos.forEach((sub, idx) => {
            if (sub.subjectId !== currentSubjectId) {
              list.push({ label: `切换主体 · ${sub.name}`, hint: sub.subjectId, run: () => triggerSubjectSwitch(sub.subjectId, idx > currentSubIdx ? 1 : -1) });
            }
          });
        }
        return q ? list.filter((it) => it.label.toLowerCase().includes(q) || it.hint.toLowerCase().includes(q)) : list;
      }, [cmdQuery, currentSubIdx, currentSubjectId, dark, goToSpread, multiSubject, onToggleDark, onToggleReduceMotion, reduceMotion, subjectInfos, triggerSubjectSwitch]);

      const activeSpread = SPREADS[pageIndex] ?? SPREADS[0]!;

      return (
        <div className={`ed-root ${multiSubject ? "" : "single-subject"} ${liveMode === "agent" ? "mode-agent" : "mode-stage"}`} data-page={pageIndex}>
          <div className="chrome-tl">
            <button type="button" className="brand-btn" title="回到 01 迎客封面" onClick={() => goToSpread(0, "stage")}>
              <span className="brand-dot" aria-hidden="true" />
              <span className="brand-word">PURRCEPT</span>
            </button>
            <span className="page-whisper mono">{activeSpread.num} / {activeSpread.label}</span>
            {multiSubject && pageIndex > 0 ? <span className="subject-whisper">{displayName}</span> : null}
          </div>

          <div className="chrome-tr">
            {!state.online ? (
              <button type="button" className="loop-pill mono is-warn" onClick={onRefresh}>重连宿主</button>
            ) : (
              <span className="loop-pill mono" title="3D 猫头按需 rAF 驱动状态">{rafSleeping ? "IDLE · SLEEP" : "LIVE · 60Hz"}</span>
            )}
            <button type="button" className="cmd-pill" title="快速跳转 (Ctrl+K)" onClick={() => { setCmdOpen(true); setCmdQuery(""); }}><kbd>⌘K</kbd></button>
            <button type="button" className="icon-btn" title="减少动态" aria-pressed={reduceMotion} aria-label="减少动态" onClick={onToggleReduceMotion}>
              <svg viewBox="0 0 20 20" width={16} height={16} fill="none" stroke="currentColor" strokeWidth={1.7} strokeLinecap="round"><circle cx={10} cy={10} r={6.5} /><path d="M7.5 10h5" /></svg>
            </button>
            <button type="button" className="icon-btn" title="切换明暗" aria-label="切换明暗" onClick={onToggleDark}>
              <svg viewBox="0 0 20 20" width={16} height={16} fill="none" stroke="currentColor" strokeWidth={1.7}><circle cx={10} cy={10} r={6.8} /><path d="M10 3.2a6.8 6.8 0 0 1 0 13.6Z" fill="currentColor" /></svg>
            </button>
          </div>

          {alertBanner ? (
            <div className="ed-alert-float" role="alert">
              <strong>注意</strong>
              <span>{alertBanner}</span>
              <button type="button" className="ed-alert-btn" onClick={onRefresh}>立即重试</button>
            </div>
          ) : null}

          <nav
            className="tick-rail"
            aria-label="空间翻页刻度"
            onPointerDown={(e) => { if ((e.target as HTMLElement).closest(".tick-major")) return; railScrubRef.current = true; e.currentTarget.setPointerCapture?.(e.pointerId); scrubRailToY(e.clientY); }}
            onPointerMove={(e) => { if (railScrubRef.current) scrubRailToY(e.clientY); }}
            onPointerUp={() => { railScrubRef.current = false; }}
            onPointerCancel={() => { railScrubRef.current = false; }}
          >
            <div className="tick-rail-inner" ref={tickInnerRef}>
              {SPREADS.map((sp, idx) => (
                <div key={sp.id} style={{ display: "contents" }}>
                  <button type="button" className={`tick-major ${pageIndex === idx ? "active" : ""}`} aria-label={`${sp.num} ${sp.label}`} aria-current={pageIndex === idx ? "page" : undefined} onClick={() => goToSpread(idx)}>
                    <span className="tick-dash" aria-hidden="true" />
                    <span className="tick-label"><span className="mono">{sp.num}</span> {sp.label}</span>
                  </button>
                  {idx < SPREADS.length - 1 ? (<><span className="tick-minor" aria-hidden="true" /><span className="tick-minor" aria-hidden="true" /><span className="tick-minor" aria-hidden="true" /></>) : null}
                </div>
              ))}
            </div>
          </nav>

          <div className="spatial-viewport">
            <div className="spatial-deck" ref={deckRef}>
              <SpreadLive
                displayName={displayName} agent={agent} liveMode={liveMode} multiSubject={multiSubject}
                subjectInfos={subjectInfos} currentSubjectId={currentSubjectId} currentSubIdx={currentSubIdx}
                nextSubject={nextSubject} chatFeed={chatFeed} sendErr={sendErr} traceCounts={traceCounts}
                noteCount={noteCount} senseStats={senseStats} usageHitText={usageHitText}
                onArrowHover={(h) => { engineRef.current?.setPointer(h ? 0.95 : 0, h ? 0.05 : 0, h); wakeRef.current(); }}
                onSwitchSubject={triggerSubjectSwitch} onGotoSpread={goToSpread}
                onRefreshChat={() => void loadChat()} onNudge={handleNudge}
              />
              <SpreadTrace client={client} state={state} attention={attention} active={pageIndex === 1} initialActionId={route.page === "reviews" || route.page === "timeline" ? route.id : null} onNudge={handleNudge} onCheer={handleCheer} onCountsChange={setTraceCounts} />
              <SpreadMemory client={client} active={pageIndex === 2} onNudge={handleNudge} onCheer={handleCheer} onCountChange={setNoteCount} />
              <SpreadSenses client={client} state={state} active={pageIndex === 3} initialSelected={route.page === "devices" ? route.id : null} onTourGuide={handleTourGuide} onSenseStatsChange={setSenseStats} />
              <SpreadUsage client={client} state={state} active={pageIndex === 4} onNudge={handleNudge} onHitRateChange={setUsageHitText} />
              <SpreadSettings client={client} state={state} active={pageIndex === 5} botName={displayName} mascotVariant={mascotVariant} subjectCount={subjectInfos.length} onBotNamePreview={onBotNamePreview} onVariantPreview={onVariantPreview} onGotoSpread={(idx) => goToSpread(idx, idx === 0 ? "stage" : undefined)} />
            </div>
          </div>

          {burst ? (
            <div className="launch-layer" aria-hidden="true" style={{ position: "fixed", inset: 0, pointerEvents: "none", zIndex: 65 }}>
              <div style={{ position: "fixed", left: burst.x0, top: burst.y0, transform: `translate(-50%, -50%) translate3d(${burst.x1 - burst.x0}px, ${burst.y1 - burst.y0}px, 0) scale(0.96)`, transition: "transform 420ms cubic-bezier(0.22, 1, 0.36, 1), opacity 420ms ease", background: "var(--ink)", color: "var(--paper)", padding: "8px 14px", borderRadius: 999, fontSize: 13, maxWidth: 260, whiteSpace: "nowrap", overflow: "hidden", textOverflow: "ellipsis", boxShadow: "var(--shadow-lg)" }}>{burst.text}</div>
            </div>
          ) : null}

          <div className="living-name" ref={livingNameRef} aria-label={displayName}><h1 className="cover-name">{displayName}</h1></div>

          <div className="living-cat" ref={livingCatRef} role="button" tabIndex={0} aria-label={`${displayName} 3D 活猫头：房主向导，按住可拖转，点击可互动`} onPointerDown={onCatDown} onPointerMove={onCatMove} onPointerUp={onCatUp} onPointerCancel={onCatUp} onKeyDown={(e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); engineRef.current?.poke(); wakeRef.current(); } }}>
            <svg viewBox="0 0 300 300" width={CAT_BASE} height={CAT_BASE} aria-hidden="true">
              <g ref={catRootGRef}>
                <path ref={(el) => { ribBackRefs.current[0] = el; }} fill="var(--accent)" style={{ display: "none" }} />
                <path ref={(el) => { ribBackRefs.current[1] = el; }} fill="var(--accent)" style={{ display: "none" }} />
                <path ref={catCutoutRef} fill="none" stroke="var(--ground)" strokeLinejoin="round" strokeLinecap="round" />
                <path ref={catBodyRef} fill="var(--cat-flat)" />
                <ellipse ref={blush0Ref} rx={12.5} ry={6.5} fill="var(--cat-blush)" style={{ display: "none" }} />
                <ellipse ref={blush1Ref} rx={12.5} ry={6.5} fill="var(--cat-blush)" style={{ display: "none" }} />
                <path ref={eye0Ref} fill="var(--cat-eye)" />
                <path ref={eye1Ref} fill="var(--cat-eye)" />
                <circle ref={(el) => { dotRefs.current[0] = el; }} fill="var(--accent)" style={{ display: "none" }} />
                <circle ref={(el) => { dotRefs.current[1] = el; }} fill="var(--accent)" style={{ display: "none" }} />
                <circle ref={(el) => { dotRefs.current[2] = el; }} fill="var(--accent)" style={{ display: "none" }} />
                <path ref={(el) => { ribFrontRefs.current[0] = el; }} fill="var(--accent)" style={{ display: "none" }} />
                <path ref={(el) => { ribFrontRefs.current[1] = el; }} fill="var(--accent)" style={{ display: "none" }} />
              </g>
            </svg>
          </div>

          <div className="flying-composer" ref={flyingCompRef}>
            <form className="composer-shell" onSubmit={(e) => void handleSendChat(e)} autoComplete="off">
              <input type="text" value={draft} onChange={(e) => setDraft(e.target.value)} placeholder={state.online ? `在 WebUI 直接跟 ${displayName} 聊（往下滚轮逛下一间屋）…` : "本机服务连接中，仍可先逛日记或设置…"} aria-label={`向 ${displayName} 发送消息`} />
              <button ref={sendBtnRef} type="submit" className="send-btn" disabled={sending || !draft.trim() || !state.online} aria-label="发送">
                <svg viewBox="0 0 20 20" width={16} height={16} fill="none" stroke="currentColor" strokeWidth={2.1} strokeLinecap="round" strokeLinejoin="round"><path d="M10 15.5V4.5M5.5 9 10 4.5 14.5 9" /></svg>
              </button>
            </form>
          </div>

          {cmdOpen ? (
            <div className="cmd-backdrop" onClick={(e) => { if (e.target === e.currentTarget) setCmdOpen(false); }}>
              <div className="cmd-dialog" role="dialog" aria-modal="true" aria-label="快速跳转">
                <div className="cmd-input-row">
                  <svg viewBox="0 0 20 20" width={16} height={16} fill="none" stroke="currentColor" strokeWidth={1.8}><circle cx={9} cy={9} r={5.5} /><path d="M13.5 13.5 17 17" strokeLinecap="round" /></svg>
                  <input type="text" autoFocus value={cmdQuery} onChange={(e) => setCmdQuery(e.target.value)} placeholder="输入房间名、主体名或动作（如 轨迹、日记、感官、暗色）…" autoComplete="off" />
                  <kbd>Esc</kbd>
                </div>
                <div className="cmd-list">
                  {cmdItems.map((it, idx) => (
                    <button key={`${it.label}-${idx}`} type="button" className="cmd-item" onClick={() => { it.run(); setCmdOpen(false); }}>
                      <span>{it.label}</span>
                      <span className="mono" style={{ opacity: 0.55, fontSize: 11 }}>{it.hint}</span>
                    </button>
                  ))}
                </div>
              </div>
            </div>
          ) : null}
        </div>
      );
    }
    