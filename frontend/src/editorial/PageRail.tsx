/**
 * 侧边刻度沿用六页路由。悬停只预览，点击与按住纵向拖动才导航。
 * 每页占一块连续命中区，内侧的小刻度只参与波形，不独立抢焦点。
 */
import { useRef, useState, type PointerEvent, type ReactElement } from "react";
import { routeHref } from "../model/routes";
import { PanelIcon } from "./PanelIcon";
import { SPREADS } from "./spreads";

const INTERVALS = 4;
const TICKS = (SPREADS.length - 1) * INTERVALS + 1;

interface PageRailProps {
  index: number;
  summaries: string[];
  attention: number;
}

/** 用鼠标到每条刻度的距离驱动局部起伏，停留时显示当前指向的页面摘要。 */
export function PageRail({ index, summaries, attention }: PageRailProps): ReactElement {
  const [pointer, setPointer] = useState<number | null>(null);
  const [focus, setFocus] = useState<number | null>(null);
  const drag = useRef<{ start: number; last: number; moved: boolean } | null>(null);
  const suppressClick = useRef(false);
  const center = pointer ?? (focus === null ? null : focus * INTERVALS);
  const preview = center === null ? null : Math.round(center / INTERVALS);
  const selected = preview === null ? undefined : SPREADS[preview];

  const point = (event: PointerEvent<HTMLElement>): void => {
    const bounds = event.currentTarget.getBoundingClientRect();
    const row = (event.clientY - bounds.top) / bounds.height * SPREADS.length - 0.5;
    // 波峰在刻度之间平滑移动，只在映射到整页时取整，保持预览和链接命中区一致。
    const position = Math.min(TICKS - 1, Math.max(0, row * INTERVALS));
    setPointer(position);
    const scrub = drag.current;
    if (!scrub || (!scrub.moved && Math.abs(event.clientY - scrub.start) < 4)) return;
    scrub.moved = true;
    const target = Math.round(position / INTERVALS);
    if (target !== scrub.last) {
      scrub.last = target;
      window.location.hash = routeHref({ page: SPREADS[target]!.defaultPage, id: null });
    }
  };

  return (
    <nav className="page-rail" aria-label="主导航"
      onPointerDown={(event) => {
        if (event.button !== 0 || !event.isPrimary) return;
        suppressClick.current = false;
        drag.current = { start: event.clientY, last: index, moved: false };
        // 由链接捕获指针，短按仍是原生链接点击，拖出窄轨也能连续选页。
        (event.target as Element).closest("a")?.setPointerCapture(event.pointerId);
        point(event);
      }}
      onPointerMove={point}
      onPointerLeave={() => { if (!drag.current) setPointer(null); }}
      onPointerUp={(event) => {
        suppressClick.current = !!drag.current?.moved;
        drag.current = null;
        if (event.pointerType !== "mouse") setPointer(null);
      }}
      onPointerCancel={() => { drag.current = null; setPointer(null); }}
      onClickCapture={(event) => {
        if (suppressClick.current && event.detail > 0) event.preventDefault();
        suppressClick.current = false;
      }}
      onKeyDown={(event) => {
        if (event.key !== "ArrowUp" && event.key !== "ArrowDown") return;
        event.preventDefault();
        setPointer(null);
        const next = (focus ?? index) + (event.key === "ArrowUp" ? -1 : 1);
        event.currentTarget.querySelectorAll("a")[next]?.focus();
      }}>
      <div className="rail-wave" aria-hidden="true">
        {Array.from({ length: TICKS }, (_, tick) => {
          const distance = Math.abs(tick - (center ?? index * INTERVALS));
          const major = tick % INTERVALS === 0;
          const crest = Math.max(0, 1 - distance / 4);
          const width = (major ? 9 : 6) + crest ** 1.35 * (center === null ? 9 : 20);
          const opacity = (major ? 0.36 : 0.19) + crest ** 3 * 0.78;
          return <i key={tick} style={{ transform: `scaleX(${width / 30})`, opacity }} />;
        })}
      </div>
      {SPREADS.map((spread, idx) => (
        <a key={spread.id} href={routeHref({ page: spread.defaultPage, id: null })}
          draggable={false} aria-label={spread.label} aria-current={index === idx ? "page" : undefined}
          onFocus={(event) => { if (event.currentTarget.matches(":focus-visible")) setFocus(idx); }}
          onBlur={() => setFocus(null)}>
          {idx === 1 && attention > 0 && <span className="rail-alert" aria-hidden="true" />}
        </a>
      ))}
      {selected && (
        <div className="rail-preview" aria-hidden="true" style={{ top: `${(selected.index + 0.5) / SPREADS.length * 100}%` }}>
          <div key={selected.id}>
            <strong><PanelIcon name={selected.id} size={16} />{selected.label}</strong>
            <span>{summaries[selected.index]}</span>
          </div>
        </div>
      )}
    </nav>
  );
}
