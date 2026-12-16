/**
 * 把输入框上沿当作地平线。时段跟随本地时钟，明暗配色与动效偏好交给工作区样式。
 * 景物随表单移动，不参与页面布局，也不读取对话内容。
 */
import { memo } from "react";
import type { DayPeriod } from "./daylight";

// 横坐标与离地高度均为百分比。高处只在两端留几粒微光，给中央的状态和提示留白。
const motes = [
  [1, 46, 1], [3, 12, 1.4], [5, 85, .8], [7, 32, .9], [10, 58, 1.3],
  [12, 9, .9], [15, 23, 1], [21, 7, 1.2], [26, 14, .8], [34, 5, 1],
  [46, 11, .9], [54, 4, .7], [63, 12, 1.2], [71, 6, .9], [77, 16, 1],
  [82, 9, .8], [86, 26, 1.3], [89, 63, .9], [94, 13, 1], [97, 42, 1.2], [99, 76, .8],
] as const;

/** 将全页的天色延伸至输入框边缘。 */
export const ComposerSky = memo(function ComposerSky({ period }: { period: DayPeriod }) {
  const mist = period === "dawn" || period === "morning";
  const breeze = period === "noon" || period === "afternoon";

  return (
    <div className="composer-sky" aria-hidden="true">
      <svg className="sky-motes" fill="currentColor">
        {motes.map(([x, height, radius], index) => (
          <circle key={x} cx={`${x}%`} cy={`${100 - height}%`} r={radius}
            style={{ animationDelay: `-${index * 2.3}s`, animationDuration: `${7 + index % 5}s` }} />
        ))}
      </svg>
      <svg className="sky-horizon" viewBox="0 0 560 5" preserveAspectRatio="none" fill="currentColor">
        <path d="M0 5Q18 1 52 3T137 4Q88 5 0 5M206 5Q247 2 283 5M366 5Q423 4 447 2T506 3Q538 2 560 5Z" />
      </svg>
      <svg className="sky-scene" viewBox="0 0 140 64" fill="currentColor">
        {mist && <>
          <circle cx="103" cy={period === "dawn" ? 51 : 39} r="10" fill="var(--sky-sun)" />
          <g className="sky-mist">
            <path d="M9 61Q44 54 81 59T133 59Q95 64 9 61M45 54Q61 49 82 52T112 54Q86 57 45 54" />
            <path d="M69 48Q92 43 109 46T137 47Q113 51 69 48" opacity=".8" />
          </g>
        </>}
        {breeze && <>
          <g className="sky-grass">
            <path d="M104 64Q100 50 79 47Q97 45 104 61Q104 40 91 29Q107 36 105 58Q110 42 123 39Q109 49 106 64Z" />
            <path d="M81 64Q79 54 65 52Q80 51 82 62Q85 53 91 53L83 64M116 64Q123 52 134 55Q124 56 119 64" opacity=".65" />
          </g>
          <g className="sky-leaf">
            <path d="M62 45Q65 36 76 38Q71 45 62 45" />
            <path d="M19 58Q39 57 58 47Q44 57 19 58M40 47Q49 46 56 43Q51 47 40 47" opacity=".55" />
          </g>
        </>}
        {period === "dusk" && <>
          <path d="M82 59a14 14 0 0 1 28 0ZM83 61h26v2H83Z" fill="var(--sky-sun)" />
          <path className="sky-reflection" d="M22 58h38l-14 1H22ZM62 55h28v1H62ZM103 52h27l-27 1ZM41 62h32v1H41Z" />
          <path className="sky-birds" d="M91 30q5-1 8 2q3-5 9-5q-5 2-9 8q-3-4-8-5M113 22q4-1 6 1q2-3 6-3l-6 6Z" />
        </>}
        {period === "night" && <>
          <path d="M109 25a10 10 0 1 0 10 13A11 11 0 0 1 109 25Z" />
          <path className="sky-stars" d="M77 35q0 5 4 5q-4 0-4 5q0-5-4-5q4 0 4-5M126 11l1 3 3 1-3 1-1 3-1-3-3-1 3-1Z" />
          <path className="sky-reflection" d="M94 55h23l-12 1ZM104 58h25l-13 1ZM78 61h36l-15 1Z" />
        </>}
      </svg>
    </div>
  );
});
