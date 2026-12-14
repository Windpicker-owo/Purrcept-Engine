/** 导航、首页快捷操作与命令面板共用的线性图标。 */
import type { ReactElement } from "react";

const paths = {
  live: "M3 10 12 3l9 7v9a2 2 0 0 1-2 2h-5v-7h-4v7H5a2 2 0 0 1-2-2Z",
  trace: "M3 12h4l3-9 4 18 3-9h4",
  memory: "M6 4h11a2 2 0 0 1 2 2v15H6a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2Zm-2 15a2 2 0 0 1 2-2h13M9 4v13",
  senses: "M3 10v4m4.5-8v12M12 3v18m4.5-13v8M21 10v4",
  usage: "M4 20V10m5 10V4m5 16v-6m5 6V7",
  settings: "M10 3 9 5.1l-2 .95L4.75 6 2.6 9.7 4 11.55v1.2L2.6 14.5l2.15 3.7L7 18l2 1 1 2h4l1-2 2-1 2.25.2 2.15-3.7-1.4-1.75v-1.2l1.4-1.85L19.25 6 17 6.05l-2-.95L14 3ZM15.3 12a3.3 3.3 0 1 1-6.6 0 3.3 3.3 0 1 1 6.6 0",
  search: "M17 10a7 7 0 1 1-14 0 7 7 0 0 1 14 0Zm-2 5 6 6",
  moon: "M21 13a9.1 9.1 0 1 1-10-10 7.4 7.4 0 0 0 10 10Z",
  sun: "M16.5 12a4.5 4.5 0 1 1-9 0 4.5 4.5 0 0 1 9 0ZM12 2v2m0 16v2M2 12h2m16 0h2M5 5l1.5 1.5m11 11L19 19M5 19l1.5-1.5m11-11L19 5",
  motion: "M2 7h6m-6 5h3m-3 5h6m13-5a6 6 0 1 1-12 0 6 6 0 1 1 12 0Z",
  pause: "M9 8v8m6-8v8m6-4a9 9 0 1 1-18 0 9 9 0 0 1 18 0Z",
  history: "M3.3 9A9 9 0 1 1 3 15M3 4v5h5m4-2v5l3 2",
  chat: "M21 11.5a9 9 0 0 1-9 9q-2 0-4-.9L3 21l1.3-4.8A9 9 0 1 1 21 11.5Z",
  refresh: "M20 10a8 8 0 1 0-.7 6M20 4v6h-6",
  up: "M12 20V4m-7 7 7-7 7 7",
  back: "M20 12H4m7-7-7 7 7 7",
  next: "m9 5 7 7-7 7",
  enter: "M20 5v10H4m5-5-5 5 5 5",
  phone: "M7 2h10a1.5 1.5 0 0 1 1.5 1.5v17A1.5 1.5 0 0 1 17 22H7a1.5 1.5 0 0 1-1.5-1.5v-17A1.5 1.5 0 0 1 7 2ZM10.5 18.5h3",
  computer: "M4 4h16a1.5 1.5 0 0 1 1.5 1.5v10A1.5 1.5 0 0 1 20 17H4a1.5 1.5 0 0 1-1.5-1.5v-10A1.5 1.5 0 0 1 4 4Zm8 13v4m-4 0h8",
  mic: "M8.5 5.5a3.5 3.5 0 0 1 7 0v5a3.5 3.5 0 1 1-7 0ZM5 10a7 7 0 1 0 14 0m-7 7v5m-3 0h6",
  face: "M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0ZM9 9v1m6-1v1m-6 4q3 4 6 0",
  switch: "m7 9 5-5 5 5M7 15l5 5 5-5",
  image: "M4 5h16a1.5 1.5 0 0 1 1.5 1.5v11A1.5 1.5 0 0 1 20 19H4a1.5 1.5 0 0 1-1.5-1.5v-11A1.5 1.5 0 0 1 4 5Zm4.5 4.5a1.5 1.5 0 1 0 0 .01M4 16l4.5-4.5L12 15l3.5-3.5L20 16",
  video: "M3.5 6.5h12a1.5 1.5 0 0 1 1.5 1.5v8a1.5 1.5 0 0 1-1.5 1.5h-12A1.5 1.5 0 0 1 2 16V8a1.5 1.5 0 0 1 1.5-1.5ZM17 10.5l5-3v9l-5-3",
  clock: "M12 21a9 9 0 1 0 0-18 9 9 0 0 0 0 18Zm0-13v4l3 2",
  globe: "M12 21a9 9 0 1 0 0-18 9 9 0 0 0 0 18ZM3.5 12h17M12 3a13.5 13.5 0 0 1 0 18M12 3a13.5 13.5 0 0 0 0 18",
  terminal: "M4 6h16a1.5 1.5 0 0 1 1.5 1.5v9A1.5 1.5 0 0 1 20 18H4a1.5 1.5 0 0 1-1.5-1.5v-9A1.5 1.5 0 0 1 4 6Zm3.5 4 3 2.5-3 2.5m5.5 0h4",
  sliders: "M4 7h10m4 0h2M4 12h4m4 0h8M4 17h12m4 0h0M14 5v4M8 10v4m8 1v4",
  spark: "M12 3l1.8 5.4L19 10l-5.2 1.6L12 17l-1.8-5.4L5 10l5.2-1.6Z",
  code: "m8 8-4 4 4 4m8-8 4 4-4 4m-5-10-2 12",
  user: "M12 11a4 4 0 1 0 0-8 4 4 0 0 0 0 8Zm-7 9a7 7 0 0 1 14 0",
  ext: "M14 5h5v5m0-5-8 8m-2-6H6a2 2 0 0 0-2 2v9a2 2 0 0 0 2 2h9a2 2 0 0 0 2-2v-3",
};

export type PanelIconName = keyof typeof paths;

/** 图标使用所在控件的无障碍名称与文本颜色。 */
export function PanelIcon({ name, size = 18 }: { name: PanelIconName; size?: number }): ReactElement {
  return (
    <svg width={size} height={size} viewBox="0 0 24 24" fill="none" stroke="currentColor"
      strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d={paths[name]} />
    </svg>
  );
}
