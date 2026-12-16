/** 工作区按浏览器本地时间选择天色与问候。只取本地时钟，不定位或请求天气。 */
import { useEffect, useState } from "react";

const PERIODS = [
  { hour: 20, name: "night", greeting: "晚上好" },
  { hour: 17, name: "dusk", greeting: "傍晚好" },
  { hour: 14, name: "afternoon", greeting: "下午好" },
  { hour: 11, name: "noon", greeting: "中午好" },
  { hour: 8, name: "morning", greeting: "上午好" },
  { hour: 5, name: "dawn", greeting: "早安" },
  { hour: 0, name: "night", greeting: "晚上好" },
] as const;

const SEASONS = ["spring", "summer", "autumn", "winter"] as const;

/** 以北半球气象季划分月份，日月各自沿弧线移动，避免时段切换导致位置跳跃。 */
export function daylightAt(now: Date) {
  const hour = now.getHours() + now.getMinutes() / 60;
  const period = PERIODS.find((entry) => hour >= entry.hour) ?? PERIODS[0];
  const season = SEASONS[Math.floor(((now.getMonth() + 10) % 12) / 3)]!;
  const progress = period.name === "night" ? ((hour + 4) % 24) / 9 : (hour - 5) / 15;
  return {
    period: period.name,
    greeting: period.greeting,
    season,
    x: (progress - 0.5) * 16,
    y: 2 - 9 * Math.sin(progress * Math.PI),
  };
}

export type DayPeriod = ReturnType<typeof daylightAt>["period"];

/** 全页背景与输入框共用整分钟更新的时钟，标签页从后台恢复时立刻校准。 */
export function useDaylight() {
  const [light, setLight] = useState(() => daylightAt(new Date()));
  useEffect(() => {
    let timer: number;
    const sync = (): void => {
      window.clearTimeout(timer);
      if (document.hidden) return;
      const now = new Date();
      setLight(daylightAt(now));
      timer = window.setTimeout(sync, 60000 - now.getTime() % 60000);
    };
    sync();
    document.addEventListener("visibilitychange", sync);
    return () => {
      window.clearTimeout(timer);
      document.removeEventListener("visibilitychange", sync);
    };
  }, []);
  return light;
}
