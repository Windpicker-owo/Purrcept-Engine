/**
 * 工作区共用一幅固定在纸面底层的风景。山线随画幅伸缩，天空中的小景保持原有比例。
 * 外壳提供时段和交互开关。样式负责环境的自然运动，指针只改变景物偏移和附近的水纹。
 */
import { memo, useEffect, useRef } from "react";
import type { DayPeriod } from "./daylight";

const ridges = [
  "M0 122 C120 104 176 226 332 218 S530 306 740 268 S980 246 1104 209 S1322 93 1440 120",
  "M0 188 C154 170 240 307 484 284 S721 295 916 284 S1258 104 1440 174",
  "M0 158 C106 134 157 202 256 250 S460 265 604 319 S920 307 1088 266 S1302 218 1440 222",
];

// 按相同参数采样各条贝塞尔曲线。每列的横坐标一致，互动时只需更新局部纵坐标。
function contour(t: number) {
  const controls = [
    [-10, 178 + 225 * t],
    [124, 159 + 225 * t], [220, 293 + 60 * t], [418, 302 + 90 * t],
    [628, 312 + 120 * t], [681, 275 + 145 * t], [848, 307 + 85 * t],
    [1034, 343 + 19 * t], [1078, 312 + 72 * t], [1180, 272 + 128 * t],
    [1282, 232 + 184 * t], [1362, 154 + 240 * t], [1450, 151 + 248 * t],
  ] as const;
  const points = [];
  for (let segment = 0; segment < controls.length - 1; segment += 3) {
    const a = controls[segment]!;
    const b = controls[segment + 1]!;
    const c = controls[segment + 2]!;
    const d = controls[segment + 3]!;
    for (let step = 0; step < 40; step++) {
      const u = step / 40;
      const v = 1 - u;
      const x = v ** 3 * a[0] + 3 * v * v * u * b[0] + 3 * v * u * u * c[0] + u ** 3 * d[0];
      const y = v ** 3 * a[1] + 3 * v * v * u * b[1] + 3 * v * u * u * c[1] + u ** 3 * d[1];
      points.push({ x: Math.round(x * 100) / 100, y: Math.round(y * 100) / 100 });
    }
  }
  points.push({ x: 1450, y: 151 + 248 * t });
  return points;
}

const lines = Array.from({ length: 12 }, (_, index) => {
  const points = contour(index / 11);
  return { points, rest: points.map(({ x, y }) => `${x},${y}`).join(" ") };
});

// 坐标按天空的宽高百分比分布，避开居中的头像和正文。固定相位使轮询时微光不会重排。
const flecks = [
  [5, 21], [17, 9], [29, 19], [12, 40], [21, 36], [9, 73], [24, 66], [15, 87],
  [8, 12], [26, 51], [16, 55], [35, 6], [42, 13], [58, 8], [66, 16], [73, 5],
  [79, 30], [87, 14], [94, 23], [83, 44], [76, 59], [90, 63], [95, 74], [81, 82],
  [84, 76], [69, 86], [26, 84], [7, 59], [11, 28], [91, 39], [97, 52], [78, 11],
] as const;

/** 指针事件只更新目标位置。整幅景物跟上鼠标且最后一处水纹平复后，停止申请动画帧。 */
function useLandscapeMotion(interactive: boolean) {
  const skyRef = useRef<SVGSVGElement>(null);
  const waterRef = useRef<SVGSVGElement>(null);

  useEffect(() => {
    const sky = skyRef.current;
    const water = waterRef.current;
    if (!interactive || !sky || !water) return;

    // 静态采样由所有实例共享，速度和偏移只属于本次交互。逐帧更新不经过 React 渲染。
    const paths = water.querySelectorAll("polyline");
    const waves = lines.map(({ points }, i) => ({
      path: paths[i]!,
      samples: points.map(({ x, y }) => ({ x, y, offset: 0, speed: 0 })),
    }));
    let pointer: { x: number; y: number } | null = null;
    let dx = 0;
    let dy = 0;
    let frame = 0;
    let lastTime = 0;
    let wasNearWater = false;

    const tick = (now: number): void => {
      // 限制单步时长，避免从后台恢复时弹簧积分越过稳定范围。
      const dt = Math.max(0, Math.min((now - lastTime) / 1000, .032));
      lastTime = now;
      const targetX = pointer ? (pointer.x / window.innerWidth - .5) * 22 : 0;
      const targetY = pointer ? (pointer.y / window.innerHeight - .5) * 14 : 0;
      const follow = 1 - Math.exp(-dt * 6);
      dx += (targetX - dx) * follow;
      dy += (targetY - dy) * follow;
      const moving = Math.abs(targetX - dx) + Math.abs(targetY - dy) > .02;
      if (!moving) {
        dx = targetX;
        dy = targetY;
      }

      // 用实际画幅把采样点映射到屏幕，保证宽屏和窄屏上的扰动半径相同。
      const box = water.getBoundingClientRect();
      const nearWater = pointer !== null && pointer.y > box.top + box.height * .35 - 100;
      let rippling = false;
      if (box.height && (wasNearWater || nearWater)) {
        const sx = box.width / 1440;
        const sy = box.height / 360;
        const damping = Math.exp(-12 * dt);
        for (const { path, samples } of waves) {
          for (let index = 0; index < samples.length; index++) {
            const point = samples[index]!;
            const x = pointer ? box.left + point.x * sx - pointer.x : Infinity;
            const y = pointer ? box.top + point.y * sy - pointer.y : Infinity;

            // 波峰两侧有更浅的波谷。指针离开后，每个采样点按各自的惯性回到原位。
            const near = Math.abs(x) < 150 && Math.abs(y) < 100;
            const target = near ? -6 * Math.exp(-((x / 66) ** 2 + (y / 42) ** 2)) * Math.cos(x / 28) : 0;
            if (target === point.offset && !point.speed) continue;
            point.speed = (point.speed + (target - point.offset) * 240 * dt) * damping;
            point.offset += point.speed * dt;
            if (Math.abs(point.offset - target) < .015 && Math.abs(point.speed) < .15) {
              point.offset = target;
              point.speed = 0;
            } else {
              rippling = true;
            }
            path.points.getItem(index).y = point.y + point.offset / sy;
          }
        }
      }

      // 悬停时水纹可以停止重绘，离开后仍需继续推进，直到最后一个采样点回到原位。
      wasNearWater = nearWater || rippling;
      // 夜间星光只改变明暗，位置跟随整片天空响应指针。
      sky.style.translate = `${dx}px ${dy}px`;
      water.style.translate = `${dx * .42}px ${dy * .42}px`;
      frame = moving || rippling ? requestAnimationFrame(tick) : 0;
    };

    const track = (event: Event): void => {
      if (event instanceof PointerEvent && event.pointerType === "touch") return;
      pointer = event.type === "pointermove" && event instanceof PointerEvent
        ? { x: event.clientX, y: event.clientY } : null;
      if (!frame) {
        lastTime = performance.now();
        frame = requestAnimationFrame(tick);
      }
    };
    window.addEventListener("pointermove", track, { passive: true });
    document.addEventListener("pointerleave", track);
    window.addEventListener("blur", track);
    window.addEventListener("resize", track);
    return () => {
      window.removeEventListener("pointermove", track);
      document.removeEventListener("pointerleave", track);
      window.removeEventListener("blur", track);
      window.removeEventListener("resize", track);
      cancelAnimationFrame(frame);
      sky.style.translate = water.style.translate = "";
      waves.forEach(({ path }, i) => path.setAttribute("points", lines[i]!.rest));
    };
  }, [interactive]);
  return { skyRef, waterRef };
}

/** 将同一时段的远景和近处微光放在导航与滚动内容之后。 */
export const Landscape = memo(function Landscape({ period, interactive }: { period: DayPeriod; interactive: boolean }) {
  const { skyRef, waterRef } = useLandscapeMotion(interactive);
  const mist = period === "dawn" || period === "morning";
  const breeze = period === "noon" || period === "afternoon";

  return (
    <div className="page-sky" aria-hidden="true">
      <svg ref={skyRef} className="open-sky" fill="currentColor">
        <defs>
          <path id="sky-star" d="M0 -6Q.5 -.5 5 0Q.5 .5 0 6Q-.5 .5 -5 0Q-.5 -.5 0 -6" />
          <path id="sky-blade" d="M-8 3Q-4-5 8-3Q3 4-8 3" />
          <path id="sky-cloud" d="M-112 8Q-63 6-44 1T-12 0Q3-6 25-4T60 1L108 4Q-12 3-32 8Z" />
          <path id="sky-swifts" d="M-34 8q9 0 13 4q4-7 13-8q-8 4-12 12q-5-5-14-8
            M-2-7q8-2 14 2q2-8 12-12q-7 7-10 16q-8-5-16-6M25 6q6 1 9 4q5-4 11-3q-6 1-11 7Z" />
        </defs>
        {flecks.map(([x, y], i) => (
          <g className="sky-fleck" key={`${x}-${y}`}
            style={{ animationDelay: `-${i * 3.7}s`, animationDuration: `${10 + i % 7}s` }}>
            {period === "night" && i % 5 === 1 ? (
              <use href="#sky-star" x={`${x}%`} y={`${y}%`} />
            ) : (
              <circle cx={`${x}%`} cy={`${y}%`} r={1 + i % 3 * .45} />
            )}
          </g>
        ))}
        {mist && <g className="morning-haze">
          <use href="#sky-cloud" x="13%" y="26%" />
          <use href="#sky-cloud" x="19%" y="29%" opacity=".52" />
          <use href="#sky-cloud" x="91%" y="50%" />
        </g>}
        {breeze && <g className="wind-leaves">
          <use href="#sky-blade" x="17%" y="33%" />
          <use href="#sky-blade" x="83%" y="23%" />
          <use href="#sky-blade" x="92%" y="61%" />
        </g>}
        {period === "dusk" && <g className="evening-flight">
          <use href="#sky-swifts" x="19%" y="32%" />
          <use href="#sky-cloud" x="85%" y="55%" opacity=".32" />
        </g>}
      </svg>
      <svg ref={waterRef} className="landscape" viewBox="0 0 1440 360" preserveAspectRatio="none" fill="currentColor">
        {ridges.map((path, index) => <path key={path} d={`${path} V370 H0Z`} opacity={.055 + index * .018} />)}
        <g className="water-lines" fill="none" stroke="currentColor" opacity=".26" strokeWidth="1.2">
          {lines.map(({ rest }, i) => (
            <polyline key={i} className={i % 2 ? "fine-lines" : undefined} points={rest} />
          ))}
        </g>
      </svg>
    </div>
  );
});
