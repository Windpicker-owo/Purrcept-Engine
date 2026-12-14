/**
 * 首页的远山和水纹只随画幅伸缩。轮廓按固定曲线生成一次，
 * 让昼夜共用同一幅构图，消息轮询也不会触发重复绘制路径的计算。
 */
import { memo } from "react";
import type { daylightAt } from "./daylight";

const ridges = [
  "M0 122 C120 104 176 226 332 218 S530 306 740 268 S980 246 1104 209 S1322 93 1440 120",
  "M0 188 C154 170 240 307 484 284 S721 295 916 284 S1258 104 1440 174",
  "M0 158 C106 134 157 202 256 250 S460 265 604 319 S920 307 1088 266 S1302 218 1440 222",
];

// 各层控制点共用横坐标，纵坐标单调递增。等高线因而不会交叉，窄屏也可隔行取样。
function contour(t: number): string {
  return `M-10 ${178 + 225 * t}
    C124 ${159 + 225 * t} 220 ${293 + 60 * t} 418 ${302 + 90 * t}
    C628 ${312 + 120 * t} 681 ${275 + 145 * t} 848 ${307 + 85 * t}
    C1034 ${343 + 19 * t} 1078 ${312 + 72 * t} 1180 ${272 + 128 * t}
    C1282 ${232 + 184 * t} 1362 ${154 + 240 * t} 1450 ${151 + 248 * t}`;
}

const lines = Array.from({ length: 36 }, (_, index) => contour(index / 35));
const even = lines.filter((_, index) => index % 2 === 0).join(" ");
const odd = lines.filter((_, index) => index % 2 !== 0).join(" ");

// 稳定的构图让昼夜切换和轮询保持连续，避免随机生成的景物在翻页后跳动。
const flecks = [
  [30, 44], [94, 115], [120, 69], [58, 168], [275, 135], [327, 164], [232, 19], [383, 202],
  [1074, 184], [1112, 142], [1182, 81], [1227, 19], [1307, 124], [1355, 93], [1388, 37], [1420, 119],
] as const;

type LandscapeProps = { season: ReturnType<typeof daylightAt>["season"]; night: boolean };

/** 景物留在内容底层，鸟群与刻线均不接收点击。 */
export const Landscape = memo(function Landscape({ season, night }: LandscapeProps) {
  return (
    <svg className="landscape" viewBox="0 0 1440 360" preserveAspectRatio="none" aria-hidden="true">
      <defs>
        <linearGradient id="ridge-ink" x1="0" y1="0" x2="0" y2="1">
          <stop stopColor="currentColor" stopOpacity=".58" />
          <stop offset="1" stopColor="currentColor" stopOpacity=".04" />
        </linearGradient>
        <linearGradient id="near-ink" x1="0" y1="0" x2="0" y2="1">
          <stop stopColor="currentColor" stopOpacity=".02" />
          <stop offset="1" stopColor="currentColor" stopOpacity=".48" />
        </linearGradient>
        <path id="petal" d="M-6 0Q-5-5 1-3L6 0Q1 4-6 0" />
        <path id="leaf" d="M-9 2Q-5-6 3-3L9-2Q4 5-5 3L3-1Z" />
        <path id="star" d="M0 -5Q0 0 4 0Q0 0 0 5Q0 0 -4 0Q0 0 0 -5Z" />
        <path id="swift" d="M-15 -3Q-6 -4 0 1Q5 -5 16 -6Q5 -2 1 5Q-4 0 -15 -3" />
      </defs>
      <g fill="url(#ridge-ink)">
        {ridges.map((path, index) => <path key={path} d={`${path} V370 H0Z`} opacity={0.24 + index * 0.095} />)}
      </g>
      <path fill="url(#near-ink)" d={`${lines[0]}V366H0Z`} />
      <g fill="none" stroke="currentColor" opacity=".75" strokeWidth="1.2">
        <path d={even} />
        <path className="fine-lines" d={odd} />
      </g>
      {!night && (
        <g className="swifts" fill="var(--ink)">
          <g className="flock-left">
            <use href="#swift" transform="translate(172 92) rotate(-8) scale(.65)" />
            <use href="#swift" transform="translate(202 76) rotate(21) scale(.47)" />
            <use href="#swift" transform="translate(221 102) rotate(-15) scale(.38)" />
          </g>
          <g className="flock-right">
            <use href="#swift" transform="translate(1266 51) rotate(20) scale(.75)" />
            <use href="#swift" transform="translate(1306 66) rotate(-12) scale(.46)" />
          </g>
        </g>
      )}
      <g className="season-flecks">
        {flecks.map(([x, y], i) => (
          <g key={x} transform={`translate(${x} ${y}) scale(${0.65 + i % 3 * 0.19})`}>
            <g className={night ? "star-light" : "airborne"} style={{ animationDelay: `${-i * 1.7}s`, animationDuration: `${8 + i % 5 * 2}s` }}>
              {night ? <use href="#star" /> : null}
              {!night && season === "winter" && <circle r={i % 2 ? 2.5 : 1.7} />}
              {!night && season === "spring" && <use href="#petal" />}
              {!night && season === "autumn" && i % 2 === 0 && <use href="#leaf" />}
              {!night && season === "summer" && i % 3 === 0 && <path d="M-20 0Q0 -3 18 0Q2 1 -20 0" />}
            </g>
          </g>
        ))}
      </g>
    </svg>
  );
});
