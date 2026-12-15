/**
     * 3D 活猫头 React 组件（按需 rAF 自动休眠、6 款同源猫耳变体、5 套原地生长嵌合体素色环、拖拽与点击互动）
     */
    import {
      useEffect,
      useImperativeHandle,
      useRef,
      type PointerEvent as ReactPointerEvent,
      type ReactElement,
      type Ref,
    } from "react";
    import {
      VolumetricCatEngine,
      renderSolidVoxelLayer,
      type CatMood,
      type CatRenderFrame,
      type HostPose,
      type MascotPalette,
      type MascotVariant,
    } from "./engine";

    /** 页面只触发表情反馈，姿态与动画帧仍由同一个猫头实例维护。 */
    export interface CatReactions {
      /** 轻推头部和耳朵，响应列表与筛选操作。 */
      nudge: (dx: number, dy: number, roll: number) => void;
      /** 沿主体切换方向转身，保存成功时默认向右。 */
      spin: (direction?: number) => void;
      /** 瞬发两道绕头生长的嵌合体素丝带（用于切换色环预览等）。 */
      surge?: (count?: number) => void;
    }

    export interface CatHeadProps {
      ref?: Ref<CatReactions>;
      variant: MascotVariant;
      palette?: MascotPalette;
      dark?: boolean;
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

    /** 保持同一份投影与拖拽状态，在姿态变化或用户互动时唤醒渲染；双层 Canvas 夹住猫头 SVG 实现真实前后遮挡。 */
    export function CatHead({
      ref,
      variant,
      palette = "cobalt",
      dark,
      mood,
      pose = null,
      size = 180,
      cutoutWidth = 0,
      cutoutColor = "var(--ground)",
      interactive = true,
      trackPointer = true,
      reduceMotion = false,
      spinSignal = 0,
      gazeOverride = null,
      onSleepChange,
      className = "",
      ariaLabel = "Purrcept 3D 活猫头",
    }: CatHeadProps): ReactElement {
      const engineRef = useRef<VolumetricCatEngine | null>(null);
      if (engineRef.current === null) {
        const e = new VolumetricCatEngine();
        e.setVariant(variant);
        e.setPalette(palette);
        e.setMood(mood, true);
        if (pose) e.setHostPose(pose);
        e.step(0.5);
        engineRef.current = e;
      }

      const wrapRef = useRef<HTMLDivElement>(null);
      const backCanvasRef = useRef<HTMLCanvasElement>(null);
      const frontCanvasRef = useRef<HTMLCanvasElement>(null);
      const rootGRef = useRef<SVGGElement>(null);
      const cutoutRef = useRef<SVGPathElement>(null);
      const bodyRef = useRef<SVGPathElement>(null);
      const eye0Ref = useRef<SVGPathElement>(null);
      const eye1Ref = useRef<SVGPathElement>(null);
      const blush0Ref = useRef<SVGEllipseElement>(null);
      const blush1Ref = useRef<SVGEllipseElement>(null);
      const dragRef = useRef({ active: false, moved: false, x: 0, y: 0, yaw: 0, pitch: 0 });
      const wakeRef = useRef<() => void>(() => {});
      const cutoutWidthRef = useRef(cutoutWidth);
      cutoutWidthRef.current = cutoutWidth;
      const darkRef = useRef<boolean | undefined>(dark);
      darkRef.current = dark;
      const mountedVariantRef = useRef(false);
      const mountedPaletteRef = useRef(false);

      useImperativeHandle(
        ref,
        () => ({
          nudge(dx, dy, roll) {
            engineRef.current!.nudge(dx, dy, Math.abs(roll) + 1.2);
            wakeRef.current();
          },
          spin(direction = 1) {
            engineRef.current!.triggerSpin(direction);
            wakeRef.current();
          },
          surge(count = 2) {
            engineRef.current!.spawnSurgeRibbons(count);
            wakeRef.current();
          },
        }),
        [],
      );

      const syncCanvasBuffer = (canvas: HTMLCanvasElement | null): CanvasRenderingContext2D | null => {
        if (!canvas) return null;
        const dpr = Math.min(window.devicePixelRatio || 1, 2);
        const cssW = canvas.clientWidth || (wrapRef.current ? wrapRef.current.clientWidth * 2 : 360);
        const px = Math.max(180, Math.min(960, Math.round(cssW * dpr)));
        if (canvas.width !== px || canvas.height !== px) {
          canvas.width = px;
          canvas.height = px;
        }
        return canvas.getContext("2d");
      };

      const paintFrame = (frame: CatRenderFrame): void => {
        const transform = `translate(${frame.tx.toFixed(2)} ${frame.ty.toFixed(2)})`;
        rootGRef.current?.setAttribute("transform", transform);
        if (cutoutRef.current) {
          cutoutRef.current.setAttribute("transform", transform);
          cutoutRef.current.setAttribute("d", frame.silPath);
          cutoutRef.current.setAttribute("stroke-width", frame.cutoutWidth.toFixed(1));
          cutoutRef.current.style.display = frame.cutoutWidth > 0.5 ? "" : "none";
        }
        if (bodyRef.current) bodyRef.current.setAttribute("d", frame.silPath);

        const eyeNodes = [eye0Ref.current, eye1Ref.current];
        frame.eyes.forEach((eye, i) => {
          const el = eyeNodes[i];
          if (!el) return;
          if (!eye.visible || eye.opacity < 0.01) {
            el.style.display = "none";
            return;
          }
          el.style.display = "";
          el.setAttribute("d", eye.path);
          el.setAttribute("opacity", eye.opacity.toFixed(3));
          const [a, b, c, d] = eye.mat;
          el.setAttribute(
            "transform",
            `matrix(${a.toFixed(4)} ${b.toFixed(4)} ${c.toFixed(4)} ${d.toFixed(4)} ${eye.x.toFixed(2)} ${eye.y.toFixed(2)})`,
          );
        });

        const blushNodes = [blush0Ref.current, blush1Ref.current];
        blushNodes.forEach((el, i) => {
          if (!el) return;
          const bl = frame.blushes[i];
          if (!bl || !bl.visible || bl.opacity < 0.01) {
            el.style.display = "none";
            return;
          }
          el.style.display = "";
          el.setAttribute("opacity", bl.opacity.toFixed(3));
          const [a, b, c, d] = bl.mat;
          el.setAttribute(
            "transform",
            `matrix(${a.toFixed(4)} ${b.toFixed(4)} ${c.toFixed(4)} ${d.toFixed(4)} ${bl.x.toFixed(2)} ${bl.y.toFixed(2)})`,
          );
        });

        const isDark = darkRef.current ?? document.body.classList.contains("night");
        const bCtx = syncCanvasBuffer(backCanvasRef.current);
        if (bCtx && backCanvasRef.current) {
          renderSolidVoxelLayer(
            bCtx,
            backCanvasRef.current.width,
            backCanvasRef.current.height,
            frame.backCubes,
            frame.paletteId,
            isDark,
            true,
            frame.tx,
            frame.ty,
          );
        }
        const fCtx = syncCanvasBuffer(frontCanvasRef.current);
        if (fCtx && frontCanvasRef.current) {
          renderSolidVoxelLayer(
            fCtx,
            frontCanvasRef.current.width,
            frontCanvasRef.current.height,
            frame.frontCubes,
            frame.paletteId,
            isDark,
            true,
            frame.tx,
            frame.ty,
          );
        }
      };

      useEffect(() => {
        const engine = engineRef.current!;
        let rafId: number | null = null;
        let lastTs = performance.now();
        let lastWake = performance.now();
        let sleeping = false;
        let blinkTimer = 0;

        const setSleeping = (next: boolean): void => {
          if (sleeping !== next) {
            sleeping = next;
            onSleepChange?.(next);
          }
        };

        const tick = (now: number): void => {
          rafId = null;
          const dt = Math.min((now - lastTs) / 1000, 0.06);
          lastTs = now;
          engine.step(dt);
          paintFrame(engine.computeFrame(cutoutWidthRef.current));
          if (!engine.reduceMotion && (engine.isActive() || now - lastWake < 1450)) {
            rafId = window.requestAnimationFrame(tick);
          } else {
            setSleeping(true);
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
          lastWake = performance.now();
          setSleeping(false);
          if (rafId === null) {
            lastTs = performance.now();
            rafId = window.requestAnimationFrame(tick);
          }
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

      useEffect(() => {
        const e = engineRef.current!;
        e.setVariant(variant);
        if (mountedVariantRef.current) e.nudge(0.28, -0.12, 1.8);
        mountedVariantRef.current = true;
        wakeRef.current();
      }, [variant]);

      useEffect(() => {
        const e = engineRef.current!;
        e.setPalette(palette);
        if (mountedPaletteRef.current && !e.reduceMotion) {
          e.spawnSurgeRibbons(2);
        }
        mountedPaletteRef.current = true;
        paintFrame(e.computeFrame(cutoutWidthRef.current));
        wakeRef.current();
      }, [palette]);

      useEffect(() => {
        paintFrame(engineRef.current!.computeFrame(cutoutWidthRef.current));
        wakeRef.current();
      }, [dark]);

      useEffect(() => {
        paintFrame(engineRef.current!.computeFrame(cutoutWidth));
        wakeRef.current();
      }, [cutoutWidth]);

      useEffect(() => {
        const engine = engineRef.current!;
        engine.setReduceMotion(reduceMotion);
        if (reduceMotion) engine.setPointer(0, 0, false);
        engine.setMood(mood, reduceMotion);
        engine.setHostPose(pose);
        wakeRef.current();
      }, [mood, pose, reduceMotion]);

      useEffect(() => {
        if (spinSignal > 0) {
          engineRef.current!.triggerSpin(1, 1);
          wakeRef.current();
        }
      }, [spinSignal]);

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
        e.currentTarget.setPointerCapture?.(e.pointerId);
        wakeRef.current();
      };

      const onPointerMove = (e: ReactPointerEvent<HTMLDivElement>): void => {
        const d = dragRef.current;
        if (!d.active) return;
        const dx = e.clientX - d.x, dy = e.clientY - d.y;
        if (Math.hypot(dx, dy) > 4) {
          d.moved = true;
          engineRef.current!.setDrag(true, d.yaw + dx * 0.015, d.pitch + dy * 0.012);
          wakeRef.current();
        }
      };

      const endDrag = (): void => {
        const d = dragRef.current;
        if (!d.active) return;
        if (!d.moved) engineRef.current!.poke();
        d.active = false;
        engineRef.current!.setDrag(false, 0, 0);
        wakeRef.current();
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
          onKeyDown={(e) => {
            if (interactive && (e.key === "Enter" || e.key === " ")) {
              e.preventDefault();
              engineRef.current!.poke();
              wakeRef.current();
            }
          }}
        >
          {/* 底色描边只隔开页面文字。背面的体素仅由猫头实体遮挡。 */}
          <svg className="ed-cat-svg ed-cat-cutout" viewBox="0 0 300 300" aria-hidden="true">
            <path ref={cutoutRef} fill={cutoutColor} stroke={cutoutColor} strokeLinejoin="round" strokeLinecap="round" style={{ display: "none" }} />
          </svg>
          <canvas ref={backCanvasRef} className="ed-cat-fx ed-cat-fx-back" aria-hidden="true" />
          <svg className="ed-cat-svg" viewBox="0 0 300 300" aria-hidden="true">
            <g ref={rootGRef}>
              <path ref={bodyRef} fill="var(--ed-cat-fill)" />
              <ellipse ref={blush0Ref} rx="12.5" ry="6.2" fill="var(--ed-blush)" style={{ display: "none" }} />
              <ellipse ref={blush1Ref} rx="12.5" ry="6.2" fill="var(--ed-blush)" style={{ display: "none" }} />
              <path ref={eye0Ref} fill="var(--ed-cat-eye)" />
              <path ref={eye1Ref} fill="var(--ed-cat-eye)" />
            </g>
          </svg>
          <canvas ref={frontCanvasRef} className="ed-cat-fx ed-cat-fx-front" aria-hidden="true" />
        </div>
      );
    }
