/**
     * 3D 活猫头 React 组件（按需 rAF 自动休眠、6 款同源变体、拖拽与点击互动）
     */
    import { useEffect, useImperativeHandle, useRef, type PointerEvent as ReactPointerEvent, type ReactElement, type Ref } from "react";
    import { VolumetricCatEngine, type CatMood, type CatRenderFrame, type HostPose, type MascotVariant } from "./engine";

    /** 页面只触发表情反馈，姿态与动画帧仍由同一个猫头实例维护。 */
    export interface CatReactions {
      /** 轻推头部和耳朵，响应列表与筛选操作。 */
      nudge: (dx: number, dy: number, roll: number) => void;
      /** 沿主体切换方向转身，保存成功时默认向右。 */
      spin: (direction?: number) => void;
    }

    export interface CatHeadProps {
      ref?: Ref<CatReactions>;
      variant: MascotVariant;
      mood: CatMood;
      pose?: HostPose | null;
      size?: number | "100%";
      cutoutWidth?: number;
      cutoutColor?: string;
      interactive?: boolean;
      trackPointer?: boolean;
      reduceMotion?: boolean;
      spinSignal?: number;
      gazeOverride?: { x: number; y: number } | null;
      onSleepChange?: (sleeping: boolean) => void;
      className?: string;
      ariaLabel?: string;
    }

    /** 保持同一份投影与拖拽状态，在姿态变化或用户互动时唤醒渲染。 */
    export function CatHead({
      ref,
      variant, mood, pose = null, size = 180, cutoutWidth = 0, cutoutColor = "var(--ed-ground)",
      interactive = true, trackPointer = true, reduceMotion = false, spinSignal = 0,
      gazeOverride = null, onSleepChange, className = "", ariaLabel = "Purrcept 3D 活猫头",
    }: CatHeadProps): ReactElement {
      const engineRef = useRef<VolumetricCatEngine | null>(null);
      if (engineRef.current === null) {
        const e = new VolumetricCatEngine();
        e.setVariant(variant); e.setMood(mood, true); if (pose) e.setHostPose(pose); e.step(0.5);
        engineRef.current = e;
      }

      const wrapRef = useRef<HTMLDivElement>(null);
      const rootGRef = useRef<SVGGElement>(null);
      const cutoutRef = useRef<SVGPathElement>(null);
      const bodyRef = useRef<SVGPathElement>(null);
      const eye0Ref = useRef<SVGPathElement>(null);
      const eye1Ref = useRef<SVGPathElement>(null);
      const blush0Ref = useRef<SVGEllipseElement>(null);
      const blush1Ref = useRef<SVGEllipseElement>(null);
      const dotRefs = useRef<(SVGCircleElement | null)[]>([]);
      const ribBackRefs = useRef<(SVGPathElement | null)[]>([]);
      const ribFrontRefs = useRef<(SVGPathElement | null)[]>([]);
      const dragRef = useRef({ active: false, moved: false, x: 0, y: 0, yaw: 0, pitch: 0 });
      const wakeRef = useRef<() => void>(() => {});
      const cutoutWidthRef = useRef(cutoutWidth);
      cutoutWidthRef.current = cutoutWidth;

      useImperativeHandle(ref, () => ({
        nudge(dx, dy, roll) {
          engineRef.current!.nudge(dx, dy, Math.abs(roll) + 1.2);
          wakeRef.current();
        },
        spin(direction = 1) {
          engineRef.current!.triggerSpin(direction);
          wakeRef.current();
        },
      }), []);

      const paintFrame = (frame: CatRenderFrame): void => {
        if (rootGRef.current) rootGRef.current.setAttribute("transform", `translate(${frame.tx.toFixed(2)} ${frame.ty.toFixed(2)})`);
        if (cutoutRef.current) {
          cutoutRef.current.setAttribute("d", frame.silPath);
          cutoutRef.current.setAttribute("stroke-width", frame.cutoutWidth.toFixed(1));
          cutoutRef.current.style.display = frame.cutoutWidth > 0.5 ? "" : "none";
        }
        if (bodyRef.current) bodyRef.current.setAttribute("d", frame.silPath);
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
          if (rb) { if (!rib?.back) rb.style.display = "none"; else { rb.style.display = ""; rb.setAttribute("d", rib.back); rb.setAttribute("opacity", (rib.opacity * 0.72).toFixed(3)); } }
          if (rf) { if (!rib?.front) rf.style.display = "none"; else { rf.style.display = ""; rf.setAttribute("d", rib.front); rf.setAttribute("opacity", rib.opacity.toFixed(3)); } }
        }
      };

      useEffect(() => {
        const engine = engineRef.current!;
        let rafId: number | null = null, lastTs = performance.now(), lastWake = performance.now(), sleeping = false;
        let blinkTimer = 0;
        const setSleeping = (next: boolean): void => { if (sleeping !== next) { sleeping = next; onSleepChange?.(next); } };
        const tick = (now: number): void => {
          rafId = null;
          const dt = Math.min((now - lastTs) / 1000, 0.06); lastTs = now;
          engine.step(dt);
          paintFrame(engine.computeFrame(cutoutWidthRef.current));
          if (!engine.reduceMotion && (engine.isActive() || now - lastWake < 1450)) rafId = window.requestAnimationFrame(tick);
          else {
            setSleeping(true);
            // 空闲时只安排下一次眨眼，停留在后台或减少动态时不再唤醒。
            if (!engine.reduceMotion && !document.hidden) {
              blinkTimer = window.setTimeout(() => {
                if (document.hidden || engine.reduceMotion) return;
                engine.blinkOnce();
                wake();
              }, 3200 + 1400 * Math.sin(engine.time) ** 2);
            }
          }
        };
        const wake = (): void => {
          window.clearTimeout(blinkTimer);
          lastWake = performance.now(); setSleeping(false);
          if (rafId === null) { lastTs = performance.now(); rafId = window.requestAnimationFrame(tick); }
        };
        wakeRef.current = wake;
        paintFrame(engine.computeFrame(cutoutWidthRef.current));
        wake();
        document.addEventListener("visibilitychange", wake);
        return () => {
          window.clearTimeout(blinkTimer);
          document.removeEventListener("visibilitychange", wake);
          if (rafId !== null) window.cancelAnimationFrame(rafId);
        };
      }, [onSleepChange]);

      useEffect(() => { const e = engineRef.current!; e.setVariant(variant); e.nudge(0.28, -0.12, 1.8); wakeRef.current(); }, [variant]);
      useEffect(() => {
        const engine = engineRef.current!;
        engine.setReduceMotion(reduceMotion);
        if (reduceMotion) engine.setPointer(0, 0, false);
        engine.setMood(mood, reduceMotion);
        engine.setHostPose(pose);
        wakeRef.current();
      }, [mood, pose, reduceMotion]);
      useEffect(() => { if (spinSignal > 0) { engineRef.current!.triggerSpin(1, 1); wakeRef.current(); } }, [spinSignal]);
      useEffect(() => {
        const e = engineRef.current!;
        if (gazeOverride) e.setPointer(gazeOverride.x, gazeOverride.y, true);
        else e.setPointer(0, 0, false);
        wakeRef.current();
      }, [gazeOverride]);

      useEffect(() => {
        if (!trackPointer || reduceMotion) return;
        const onMove = (e: PointerEvent): void => {
          if (dragRef.current.active || gazeOverride) return;
          const box = wrapRef.current?.getBoundingClientRect();
          if (!box) return;
          const nx = Math.max(-1, Math.min(1, (e.clientX - (box.left + box.width / 2)) / 380));
          const ny = Math.max(-1, Math.min(1, (e.clientY - (box.top + box.height / 2)) / 340));
          engineRef.current!.setPointer(nx * 0.72, ny * 0.58, true);
          wakeRef.current();
        };
        const reset = (): void => {
          if (gazeOverride) return;
          engineRef.current!.setPointer(0, 0, false);
          wakeRef.current();
        };
        window.addEventListener("pointermove", onMove, { passive: true });
        document.addEventListener("pointerleave", reset);
        return () => {
          window.removeEventListener("pointermove", onMove);
          document.removeEventListener("pointerleave", reset);
        };
      }, [trackPointer, reduceMotion, gazeOverride]);

      const onPointerDown = (e: ReactPointerEvent<HTMLDivElement>): void => {
        if (!interactive) return;
        const eng = engineRef.current!;
        dragRef.current = { active: true, moved: false, x: e.clientX, y: e.clientY, yaw: eng.yaw.x, pitch: eng.pitch.x };
        e.currentTarget.setPointerCapture?.(e.pointerId); wakeRef.current();
      };
      const onPointerMove = (e: ReactPointerEvent<HTMLDivElement>): void => {
        const d = dragRef.current;
        if (!d.active) return;
        const dx = e.clientX - d.x, dy = e.clientY - d.y;
        if (Math.hypot(dx, dy) > 4) { d.moved = true; engineRef.current!.setDrag(true, d.yaw + dx * 0.015, d.pitch + dy * 0.012); wakeRef.current(); }
      };
      const endDrag = (): void => {
        const d = dragRef.current;
        if (!d.active) return;
        if (!d.moved) engineRef.current!.poke();
        d.active = false; engineRef.current!.setDrag(false, 0, 0); wakeRef.current();
      };

      return (
        <div
          ref={wrapRef}
          className={`ed-cat-wrap ${interactive ? "is-interactive" : ""} ${className}`}
          style={{ width: size, height: size }}
          role={interactive ? "button" : "img"}
          tabIndex={interactive ? 0 : undefined}
          aria-label={ariaLabel}
          onPointerDown={onPointerDown}
          onPointerMove={onPointerMove}
          onPointerUp={endDrag}
          onPointerCancel={endDrag}
          onKeyDown={(e) => { if (interactive && (e.key === "Enter" || e.key === " ")) { e.preventDefault(); engineRef.current!.poke(); wakeRef.current(); } }}
        >
          <svg className="ed-cat-svg" viewBox="0 0 300 300" aria-hidden="true">
            <g ref={rootGRef}>
              <path ref={(el) => { ribBackRefs.current[0] = el; }} fill="var(--ed-accent)" style={{ display: "none" }} />
              <path ref={(el) => { ribBackRefs.current[1] = el; }} fill="var(--ed-cat-fill)" style={{ display: "none" }} />
              <path ref={cutoutRef} fill={cutoutColor} stroke={cutoutColor} strokeLinejoin="round" strokeLinecap="round" style={{ display: "none" }} />
              <path ref={bodyRef} fill="var(--ed-cat-fill)" />
              <ellipse ref={blush0Ref} rx="12.5" ry="6.2" fill="var(--ed-blush)" style={{ display: "none" }} />
              <ellipse ref={blush1Ref} rx="12.5" ry="6.2" fill="var(--ed-blush)" style={{ display: "none" }} />
              <path ref={eye0Ref} fill="var(--ed-cat-eye)" />
              <path ref={eye1Ref} fill="var(--ed-cat-eye)" />
              <path ref={(el) => { ribFrontRefs.current[0] = el; }} fill="var(--ed-accent)" style={{ display: "none" }} />
              <path ref={(el) => { ribFrontRefs.current[1] = el; }} fill="var(--ed-cat-fill)" style={{ display: "none" }} />
              {[0, 1, 2].map((i) => <circle key={i} ref={(el) => { dotRefs.current[i] = el; }} fill="var(--ed-accent)" style={{ display: "none" }} />)}
            </g>
          </svg>
        </div>
      );
    }
