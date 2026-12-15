/**
     * Purrcept 3D Volumetric Minimal Cat Head + In-Place Growing Interlocking Voxel Engine (TypeScript strict)
     * - Exact projected 3D ellipsoid + tapered 3D ear capsules blended via C2 cubic smooth-min SDF (6 variants)
     * - 100% Solid 3D Voxel Cubes ONLY — in-place world-lattice growth, multi-size irregular interlocking clusters,
     *   seamless continuous trajectory tapering into a crisp tip (zero scattered debris)
     * - 5 tasteful narrow-span analogous gradient palettes (persisted per character as `mascot_palette`)
     */

    export type MascotVariant = "classic" | "fold" | "ahoge" | "round" | "flop" | "lynx";

    export type MascotPalette = "cobalt" | "dusk" | "coral" | "glacial" | "ember";

    export type CatMood =
      | "idle"
      | "thinking"
      | "humming"
      | "loading"
      | "listening"
      | "done"
      | "resting";

    export type EyeKey =
      | "calm"
      | "focused"
      | "happy"
      | "sleep"
      | "curious"
      | "inspect"
      | "shy"
      | "pensive"
      | "dizzy";

    export interface VariantMeta {
      readonly id: MascotVariant;
      readonly name: string;
      readonly note: string;
    }

    export interface PaletteMeta {
      readonly id: MascotPalette;
      readonly name: string;
      readonly note: string;
      readonly swatch: string;
      readonly h0: number;
      readonly h1: number;
      readonly satLight: number;
      readonly satDark: number;
      readonly litLight: number;
      readonly litDark: number;
      readonly emberMode?: boolean;
    }

    export const CAT_VARIANTS: readonly VariantMeta[] = [
      { id: "classic", name: "经典立耳", note: "原定案圆角立耳 · 平衡灵动" },
      { id: "fold", name: "软乎折耳", note: "贴头圆润双折耳 · 团子感" },
      { id: "ahoge", name: "呆毛小耳", note: "俏皮立耳配头顶斜挑呆毛" },
      { id: "round", name: "团子圆耳", note: "兔狲风短厚圆耳 · 软萌饱满" },
      { id: "flop", name: "一立一折", note: "左立右折不对称 · 古灵精怪" },
      { id: "lynx", name: "蓬蓬大耳", note: "高挑大耳带微绒簇毛与软颊毛" },
    ];

    export const CAT_PALETTES: readonly PaletteMeta[] = [
      {
        id: "cobalt",
        name: "晴空钴蓝",
        note: "冰天蓝到钴靛紫 · 冷静通透",
        swatch: "linear-gradient(135deg,#62ccff,#3b82f6,#6366f1)",
        h0: 196,
        h1: 248,
        satLight: 76,
        satDark: 80,
        litLight: 54,
        litDark: 64,
      },
      {
        id: "dusk",
        name: "暮紫幽蓝",
        note: "星蓝到暮紫微玫 · 神秘灵动",
        swatch: "linear-gradient(135deg,#738bff,#9b6dff,#d466c4)",
        h0: 230,
        h1: 294,
        satLight: 72,
        satDark: 78,
        litLight: 56,
        litDark: 66,
      },
      {
        id: "coral",
        name: "珊瑚暖阳",
        note: "琥珀橙到珊瑚绯 · 温暖明快",
        swatch: "linear-gradient(135deg,#ffa060,#fa5d2e,#e64b75)",
        h0: 36,
        h1: -10,
        satLight: 82,
        satDark: 84,
        litLight: 55,
        litDark: 63,
      },
      {
        id: "glacial",
        name: "薄荷冰青",
        note: "薄荷绿到冰川青 · 清冽干净",
        swatch: "linear-gradient(135deg,#45d9b8,#2ec2dc,#4f9cf9)",
        h0: 162,
        h1: 214,
        satLight: 68,
        satDark: 74,
        litLight: 50,
        litDark: 62,
      },
      {
        id: "ember",
        name: "纸墨炽核",
        note: "炭墨灰带一点炽橙前沿 · 极简克制",
        swatch: "linear-gradient(135deg,#2a2d36,#7a7872,#fa5d2e)",
        h0: 14,
        h1: 30,
        satLight: 86,
        satDark: 88,
        litLight: 54,
        litDark: 63,
        emberMode: true,
      },
    ];

    const PALETTE_MAP: Record<MascotPalette, PaletteMeta> = {
      cobalt: CAT_PALETTES[0]!,
      dusk: CAT_PALETTES[1]!,
      coral: CAT_PALETTES[2]!,
      glacial: CAT_PALETTES[3]!,
      ember: CAT_PALETTES[4]!,
    };

    export function normalizeVariant(value: unknown): MascotVariant {
      if (typeof value === "string" && CAT_VARIANTS.some((v) => v.id === value)) {
        return value as MascotVariant;
      }
      return "classic";
    }

    export function normalizePalette(value: unknown): MascotPalette {
      if (typeof value === "string" && CAT_PALETTES.some((p) => p.id === value)) {
        return value as MascotPalette;
      }
      return "cobalt";
    }

    export interface HostPose {
      yaw?: number;
      pitch?: number;
      roll?: number;
      gazeX?: number;
      gazeY?: number;
      eyeKey?: EyeKey;
      blush?: number;
      earL?: number;
      earR?: number;
      earBack?: number;
      earSplay?: number;
      pointerScale?: number;
    }

    export interface EyeFrame {
      path: string;
      visible: boolean;
      opacity: number;
      x: number;
      y: number;
      mat: [number, number, number, number];
    }

    export interface BlushFrame {
      visible: boolean;
      opacity: number;
      x: number;
      y: number;
      mat: [number, number, number, number];
    }

    export interface ThinkDotFrame {
      x: number;
      y: number;
      r: number;
      opacity: number;
    }

    export interface RibbonFrame {
      front: string;
      back: string;
      opacity: number;
    }

    export interface VoxelCubeFrame {
      x: number;
      y: number;
      z: number;
      rx: number;
      ry: number;
      rz: number;
      size: number;
      u: number;
      drift: number;
      tint?: "sleep" | "rose" | null;
      lShift?: number;
      opacity: number;
    }

    export interface CatRenderFrame {
      tx: number;
      ty: number;
      silPath: string;
      eyes: [EyeFrame, EyeFrame];
      blushes: BlushFrame[];
      thinkDots: ThinkDotFrame[];
      ribbons: RibbonFrame[];
      backCubes: VoxelCubeFrame[];
      frontCubes: VoxelCubeFrame[];
      paletteId: MascotPalette;
      cutoutWidth: number;
    }

    interface Spring {
      x: number;
      v: number;
      t: number;
    }

    interface EarCapsule {
      a: [number, number, number];
      ra: number;
      b: [number, number, number];
      rb: number;
      k?: number;
    }

    interface CatModel {
      headCenter: [number, number, number];
      headRadii: [number, number, number];
      ears: EarCapsule[];
      tuft?: {
        root: [number, number, number];
        bend: [number, number, number];
        tip: [number, number, number];
      };
      blendK: number;
      eyeScale: [number, number];
    }

    interface SurgeRibbon {
      id: number;
      age: number;
      life: number;
      startAngle: number;
      speed: number;
      rad: number;
      tiltX: number;
      tiltZ: number;
      tailSlots: number;
      drift: number;
    }

    type Mat3 = [number, number, number, number, number, number, number, number, number];
    type EyePoly = [number, number][];

    const CX = 150;
    const CY = 150;
    const CAM_D = 500;
    const STEP_DT = 1 / 120;
    const N_RING = 128;
    const N_EYE = 24;

    const clamp = (v: number, a: number, b: number): number => Math.min(b, Math.max(a, v));
    const lerp = (a: number, b: number, t: number): number => a + (b - a) * t;
    const smoothstep = (t: number): number => {
      const c = clamp(t, 0, 1);
      return c * c * (3 - 2 * c);
    };
    const wrapHue = (h: number): number => ((h % 360) + 360) % 360;
    const rand = (a: number, b: number): number => a + Math.random() * (b - a);
    const makeSpring = (val: number): Spring => ({ x: val, v: 0, t: val });

    function hash01(seed: number): number {
      let x = (seed | 0) ^ 0x9e3779b9;
      x = Math.imul(x ^ (x >>> 16), 0x85ebca6b);
      x = Math.imul(x ^ (x >>> 13), 0xc2b2ae35);
      return ((x ^ (x >>> 16)) >>> 0) / 4294967296;
    }

    function easeGrowPop(t: number): number {
      const u = clamp(t, 0, 1);
      if (u <= 0) return 0;
      if (u >= 1) return 1;
      const c1 = 1.45;
      const c3 = c1 + 1;
      const m = u - 1;
      return 1 + c3 * m * m * m + c1 * m * m;
    }

    function stepSpring(s: Spring, omega: number, zeta: number, dt: number): void {
      const f = -2 * zeta * omega * s.v - omega * omega * (s.x - s.t);
      s.v += f * dt;
      s.x += s.v * dt;
      if (!Number.isFinite(s.x) || !Number.isFinite(s.v)) {
        s.x = s.t;
        s.v = 0;
      }
    }

    function rotMatrix(yaw: number, pitch: number, roll: number): Mat3 {
      const cy = Math.cos(yaw), sy = Math.sin(yaw);
      const cp = Math.cos(pitch), sp = Math.sin(pitch);
      const cz = Math.cos(roll), sz = Math.sin(roll);
      return [
        cz * cy + sz * sp * sy, -sz * cp, cz * sy - sz * sp * cy,
        sz * cy - cz * sp * sy,  cz * cp, sz * sy + cz * sp * cy,
        -cp * sy,               -sp,      cp * cy,
      ];
    }

    function applyMat(m: Mat3, x: number, y: number, z: number): [number, number, number] {
      return [
        m[0] * x + m[1] * y + m[2] * z,
        m[3] * x + m[4] * y + m[5] * z,
        m[6] * x + m[7] * y + m[8] * z,
      ];
    }

    /* ==================== SOLID 3D VOXEL CANVAS RENDERER ==================== */
    const CUBE_VERTS: readonly [number, number, number][] = [
      [-1, -1, -1], [1, -1, -1], [1, 1, -1], [-1, 1, -1],
      [-1, -1, 1], [1, -1, 1], [1, 1, 1], [-1, 1, 1],
    ];

    const CUBE_FACES: readonly { idx: [number, number, number, number]; n: [number, number, number] }[] = [
      { idx: [4, 5, 6, 7], n: [0, 0, 1] },
      { idx: [1, 0, 3, 2], n: [0, 0, -1] },
      { idx: [5, 1, 2, 6], n: [1, 0, 0] },
      { idx: [0, 4, 7, 3], n: [-1, 0, 0] },
      { idx: [0, 1, 5, 4], n: [0, -1, 0] },
      { idx: [7, 6, 2, 3], n: [0, 1, 0] },
    ];

    const LIGHT_DIR: [number, number, number] = (() => {
      const lx = -0.38, ly = -0.78, lz = 0.49;
      const len = Math.hypot(lx, ly, lz);
      return [lx / len, ly / len, lz / len];
    })();

    interface CubeShading {
      top: string;
      mid: string;
      dark: string;
      edge: string;
      seam: string;
    }

    function make3Tone(h: number, s: number, l: number, dark: boolean): CubeShading {
      const hTop = wrapHue(h - 7);
      const hDark = wrapHue(h + 10);
      const cl = clamp(l, 18, 84);
      return {
        top: `hsl(${hTop.toFixed(1)} ${Math.min(96, s + 4).toFixed(0)}% ${Math.min(92, cl + 15).toFixed(0)}%)`,
        mid: `hsl(${wrapHue(h).toFixed(1)} ${s.toFixed(0)}% ${cl.toFixed(0)}%)`,
        dark: `hsl(${hDark.toFixed(1)} ${Math.max(34, s - 6).toFixed(0)}% ${Math.max(14, cl - (dark ? 19 : 17)).toFixed(0)}%)`,
        edge: dark ? `hsla(${hTop.toFixed(0)} 75% 92% / 0.26)` : `hsla(${hTop.toFixed(0)} 40% 98% / 0.30)`,
        seam: dark ? `hsla(${hDark.toFixed(0)} 45% 12% / 0.34)` : `hsla(${hDark.toFixed(0)} 35% 16% / 0.22)`,
      };
    }

    function resolveSolidCubeColors(
      u: number,
      palette: PaletteMeta,
      dark: boolean,
      drift: number,
      tint: "sleep" | "rose" | null | undefined,
      lShift: number,
    ): CubeShading {
      const t = clamp(u, 0, 1);
      if (tint === "rose") {
        const h = lerp(346, 326, t);
        return make3Tone(h, dark ? 76 : 74, lerp(dark ? 70 : 62, dark ? 56 : 50, t) + lShift, dark);
      }
      if (tint === "sleep") {
        const h = lerp(212, 246, t);
        return make3Tone(h, dark ? 56 : 52, lerp(dark ? 68 : 58, dark ? 52 : 46, t) + lShift, dark);
      }
      if (palette.emberMode) {
        if (t < 0.34) {
          const k = t / 0.34;
          return make3Tone(lerp(22, 12, k), dark ? 86 : 84, lerp(dark ? 68 : 60, dark ? 56 : 50, k) + lShift, dark);
        }
        const k = (t - 0.34) / 0.66;
        if (dark) {
          const l = clamp(lerp(84, 52, k) + lShift, 22, 92);
          return {
            top: `hsl(40 16% ${Math.min(96, l + 12).toFixed(0)}%)`,
            mid: `hsl(40 12% ${l.toFixed(0)}%)`,
            dark: `hsl(35 10% ${Math.max(18, l - 16).toFixed(0)}%)`,
            edge: "hsla(40 20% 96% / 0.32)",
            seam: "rgba(10, 12, 16, 0.38)",
          };
        }
        const l = clamp(lerp(24, 50, k) + lShift, 14, 72);
        return {
          top: `hsl(225 10% ${Math.min(76, l + 16).toFixed(0)}%)`,
          mid: `hsl(225 11% ${l.toFixed(0)}%)`,
          dark: `hsl(225 14% ${Math.max(7, l - 14).toFixed(0)}%)`,
          edge: "hsla(225 12% 88% / 0.28)",
          seam: "rgba(12, 14, 18, 0.24)",
        };
      }
      const h = wrapHue(lerp(palette.h0, palette.h1, t) + drift);
      const s = dark ? palette.satDark : palette.satLight;
      const baseL = dark ? palette.litDark : palette.litLight;
      return make3Tone(h, s, lerp(baseL + 8, baseL - 7, t) + lShift, dark);
    }

    /** 将一批 3D 实心立方体按背面剔除＋三面明暗＋画家算法渲染至与 SVG viewBox(0..300) 对齐的 Canvas。 */
    export function renderSolidVoxelLayer(
      ctx: CanvasRenderingContext2D,
      widthPx: number,
      heightPx: number,
      cubes: readonly VoxelCubeFrame[],
      paletteId: MascotPalette,
      dark: boolean,
      subtleGlow: boolean,
      tx: number,
      ty: number,
    ): void {
      ctx.clearRect(0, 0, widthPx, heightPx);
      if (cubes.length === 0 || widthPx <= 0 || heightPx <= 0) return;

      const palette = PALETTE_MAP[paletteId] ?? PALETTE_MAP.cobalt;
      const sorted = cubes.slice().sort((a, b) => a.z - b.z || b.size - a.size);
      const scale = widthPx / 300;
      ctx.save();
      ctx.scale(scale, scale);
      ctx.translate(tx, ty);

      for (let idx = 0; idx < sorted.length; idx++) {
        const it = sorted[idx]!;
        const op = clamp(it.opacity, 0, 1);
        if (op <= 0.015 || it.size <= 0.25) continue;

        const col = resolveSolidCubeColors(it.u, palette, dark, it.drift, it.tint, it.lShift ?? 0);
        const m = rotMatrix(it.ry, it.rx, it.rz);
        const s = it.size;
        const pts2d: [number, number][] = new Array(8);
        for (let i = 0; i < 8; i++) {
          const c = CUBE_VERTS[i]!;
          const lx = c[0] * s, ly = c[1] * s, lz = c[2] * s;
          const rx = m[0] * lx + m[1] * ly + m[2] * lz + it.x;
          const ry = m[3] * lx + m[4] * ly + m[5] * lz + it.y;
          const rz = m[6] * lx + m[7] * ly + m[8] * lz + it.z;
          const p = CAM_D / (CAM_D - rz);
          pts2d[i] = [CX + rx * p, CY + ry * p];
        }

        ctx.save();
        ctx.globalAlpha = op;
        if (subtleGlow && it.u < 0.42 && s >= 4.2) {
          ctx.shadowColor = dark ? col.mid : "rgba(20, 22, 32, 0.13)";
          ctx.shadowBlur = dark ? 4.0 : 2.6;
          ctx.shadowOffsetY = dark ? 0 : 1.2;
        }

        for (let f = 0; f < 6; f++) {
          const face = CUBE_FACES[f]!;
          const nx = m[0] * face.n[0] + m[1] * face.n[1] + m[2] * face.n[2];
          const ny = m[3] * face.n[0] + m[4] * face.n[1] + m[5] * face.n[2];
          const nz = m[6] * face.n[0] + m[7] * face.n[1] + m[8] * face.n[2];
          if (nz <= 0.01) continue;

          const ndl = nx * LIGHT_DIR[0] + ny * LIGHT_DIR[1] + nz * LIGHT_DIR[2];
          const fill = ndl > 0.34 ? col.top : ndl > -0.14 ? col.mid : col.dark;
          const [a, b, c, d] = face.idx;
          const pa = pts2d[a]!, pb = pts2d[b]!, pc = pts2d[c]!, pd = pts2d[d]!;
          ctx.beginPath();
          ctx.moveTo(pa[0], pa[1]);
          ctx.lineTo(pb[0], pb[1]);
          ctx.lineTo(pc[0], pc[1]);
          ctx.lineTo(pd[0], pd[1]);
          ctx.closePath();
          ctx.fillStyle = fill;
          ctx.fill();

          ctx.shadowBlur = 0;
          ctx.shadowOffsetY = 0;
          ctx.strokeStyle = ndl > 0.25 ? col.edge : col.seam;
          ctx.lineWidth = 0.5;
          ctx.stroke();
        }
        ctx.restore();
      }

      ctx.restore();
    }

    /* ==================== CAT SILHOUETTE & EYES ==================== */
    const RAY_COS = new Float64Array(N_RING);
    const RAY_SIN = new Float64Array(N_RING);
    for (let i = 0; i < N_RING; i++) {
      const a = (i / N_RING) * Math.PI * 2;
      RAY_COS[i] = Math.cos(a);
      RAY_SIN[i] = Math.sin(a);
    }

    function sminCubic(a: number, b: number, k: number): number {
      const h = Math.max(k - Math.abs(a - b), 0) / k;
      return Math.min(a, b) - h * h * h * k * (1 / 6);
    }

    function sdTaperedCapsule(
      px: number, py: number, ax: number, ay: number, ra: number, bx: number, by: number, rb: number,
    ): number {
      const pax = px - ax, pay = py - ay, bax = bx - ax, bay = by - ay;
      const l2 = bax * bax + bay * bay;
      if (l2 < 1e-6) return Math.hypot(pax, pay) - Math.max(ra, rb);
      const l = Math.sqrt(l2), ux = bax / l, uy = bay / l;
      const x = Math.abs(-pax * uy + pay * ux), y = pax * ux + pay * uy;
      const b = (ra - rb) / l;
      if (Math.abs(b) >= 0.998) return Math.min(Math.hypot(pax, pay) - ra, Math.hypot(px - bx, py - by) - rb);
      const a = Math.sqrt(1 - b * b), k = -x * b + y * a;
      if (k < 0) return Math.hypot(x, y) - ra;
      if (k > a * l) return Math.hypot(x, y - l) - rb;
      return x * a + y * b - ra;
    }

    function buildCatModel(
      earLPerk: number, earRPerk: number, earBack: number, earSplay: number, variantId: MascotVariant,
    ): CatModel {
      const backZ = -earBack * 13, dropY = earBack * 7, splayX = earSplay * 6.0;
      if (variantId === "fold") {
        const lp = earLPerk * 2.8, rp = earRPerk * 2.8;
        return {
          headCenter: [0, 9, 0], headRadii: [63, 53.5, 57], blendK: 11.5, eyeScale: [1.04, 1.04],
          ears: [
            { a: [-26, -27, -1 + backZ * 0.3], ra: 19.5, b: [-44 - splayX * 0.5, -42 - lp + dropY * 0.5, 4 + backZ * 0.5], rb: 13.5, k: 11.5 },
            { a: [-43 - splayX * 0.45, -40 - lp + dropY * 0.5, 5 + backZ * 0.5], ra: 13.5, b: [-59 - splayX * 0.65, -21 - lp * 0.35 + dropY * 0.65, 13 + backZ * 0.4], rb: 9.4, k: 9.5 },
            { a: [26, -27, -1 + backZ * 0.3], ra: 19.5, b: [44 + splayX * 0.5, -42 - rp + dropY * 0.5, 4 + backZ * 0.5], rb: 13.5, k: 11.5 },
            { a: [43 + splayX * 0.45, -40 - rp + dropY * 0.5, 5 + backZ * 0.5], ra: 13.5, b: [59 + splayX * 0.65, -21 - rp * 0.35 + dropY * 0.65, 13 + backZ * 0.4], rb: 9.4, k: 9.5 },
          ],
        };
      }
      if (variantId === "ahoge") {
        const lTipX = -43 - splayX - earLPerk * 2.0, lTipY = -62 - earLPerk * 5.0 + dropY;
        const rTipX = 43 + splayX + earRPerk * 2.0, rTipY = -62 - earRPerk * 5.0 + dropY;
        const sway = (earRPerk - earLPerk) * 3.2;
        return {
          headCenter: [0, 8, 0], headRadii: [60.5, 51.5, 56], blendK: 11.8, eyeScale: [1.02, 1.04],
          ears: [
            { a: [-29, -23, -2 + backZ * 0.35], ra: 22.5, b: [lTipX, lTipY, -2 + backZ], rb: 8.5, k: 11.8 },
            { a: [29, -23, -2 + backZ * 0.35], ra: 22.5, b: [rTipX, rTipY, -2 + backZ], rb: 8.5, k: 11.8 },
          ],
          tuft: {
            root: [-2, -35, 3],
            bend: [4 + sway * 0.5, -63, 6],
            tip: [20 + sway, -74 - (earLPerk + earRPerk) * 2.4, 8],
          },
        };
      }
      if (variantId === "round") {
        const lp = earLPerk * 3.0, rp = earRPerk * 3.0;
        return {
          headCenter: [0, 9, 0], headRadii: [64, 52.5, 57], blendK: 11.8, eyeScale: [1.05, 1.05],
          ears: [
            { a: [-30, -25, -2 + backZ * 0.35], ra: 22.5, b: [-46 - splayX * 0.7, -51 - lp + dropY * 0.6, -1 + backZ * 0.7], rb: 16.5, k: 11.8 },
            { a: [30, -25, -2 + backZ * 0.35], ra: 22.5, b: [46 + splayX * 0.7, -51 - rp + dropY * 0.6, -1 + backZ * 0.7], rb: 16.5, k: 11.8 },
          ],
        };
      }
      if (variantId === "flop") {
        const lTipX = -43 - splayX - earLPerk * 2.2, lTipY = -67 - earLPerk * 5.8 + dropY;
        const rp = earRPerk * 2.8;
        return {
          headCenter: [0, 8, 0], headRadii: [61.5, 52, 56], blendK: 12.0, eyeScale: [1.02, 1.02],
          ears: [
            { a: [-29, -24, -2 + backZ * 0.35], ra: 24, b: [lTipX, lTipY, -2 + backZ], rb: 8.6, k: 12.2 },
            { a: [26, -27, -1 + backZ * 0.3], ra: 19.5, b: [44 + splayX * 0.5, -42 - rp + dropY * 0.5, 4 + backZ * 0.5], rb: 13.5, k: 11.5 },
            { a: [43 + splayX * 0.45, -40 - rp + dropY * 0.5, 5 + backZ * 0.5], ra: 13.5, b: [59 + splayX * 0.65, -21 - rp * 0.35 + dropY * 0.65, 13 + backZ * 0.4], rb: 9.4, k: 9.5 },
          ],
        };
      }
      if (variantId === "lynx") {
        const lTipX = -45 - splayX - earLPerk * 2.2, lTipY = -78 - earLPerk * 5.8 + dropY;
        const rTipX = 45 + splayX + earRPerk * 2.2, rTipY = -78 - earRPerk * 5.8 + dropY;
        return {
          headCenter: [0, 9, 0], headRadii: [60, 52, 55.5], blendK: 12.2, eyeScale: [0.97, 1.05],
          ears: [
            { a: [-28, -24, -2 + backZ * 0.35], ra: 24.5, b: [lTipX, lTipY, -2 + backZ], rb: 8.2, k: 12.2 },
            { a: [28, -24, -2 + backZ * 0.35], ra: 24.5, b: [rTipX, rTipY, -2 + backZ], rb: 8.2, k: 12.2 },
            { a: [lTipX, lTipY, -2 + backZ], ra: 6.2, b: [lTipX - 6.5, lTipY - 10, -2 + backZ], rb: 3.4, k: 5.5 },
            { a: [rTipX, rTipY, -2 + backZ], ra: 6.2, b: [rTipX + 6.5, rTipY - 10, -2 + backZ], rb: 3.4, k: 5.5 },
            { a: [-47, 13, 2], ra: 16.5, b: [-63, 18, 4], rb: 9.6, k: 11.5 },
            { a: [47, 13, 2], ra: 16.5, b: [63, 18, 4], rb: 9.6, k: 11.5 },
          ],
        };
      }
      const lTipX = -44 - splayX - earLPerk * 2.2, lTipY = -66 - earLPerk * 5.8 + dropY;
      const rTipX = 44 + splayX + earRPerk * 2.2, rTipY = -66 - earRPerk * 5.8 + dropY;
      return {
        headCenter: [0, 8, 0], headRadii: [61, 52, 56], blendK: 12.5, eyeScale: [1, 1],
        ears: [
          { a: [-29, -24, -2 + backZ * 0.35], ra: 24, b: [lTipX, lTipY, -2 + backZ], rb: 8.6 },
          { a: [29, -24, -2 + backZ * 0.35], ra: 24, b: [rTipX, rTipY, -2 + backZ], rb: 8.6 },
        ],
      };
    }

    /**
     * 斜挑的呆毛会让同一条径向射线多次穿过轮廓，二分搜索会在发梢和额头间跳变。
     * 单独投影发束的三个控制点，根部埋入头部，与脸保持同向绕行以便叠加填充。
     */
    function projectTuft(tuft: NonNullable<CatModel["tuft"]>, m: Mat3, squashX: number, squashY: number): string {
      function project(point: [number, number, number], radius: number) {
        const [x, y, z] = applyMat(m, ...point);
        const scale = CAM_D / (CAM_D - z);
        return { x: CX + x * scale * squashX, y: CY + y * scale * squashY, r: radius * scale };
      }
      const root = project(tuft.root, 11);
      const bend = project(tuft.bend, 7);
      const tip = project(tuft.tip, 4);
      const dx = tip.x - root.x, dy = tip.y - root.y;
      const length = Math.max(Math.hypot(dx, dy), 1e-6);
      const nx = dy / length, ny = -dx / length;
      const edge = (point: typeof root, side: number): string =>
        `${(point.x + side * nx * point.r).toFixed(2)} ${(point.y + side * ny * point.r).toFixed(2)}`;

      const radius = tip.r.toFixed(2);
      return `M${edge(root, 1)}Q${edge(bend, 1)} ${edge(tip, 1)}`
        + `A${radius} ${radius} 0 0 1 ${edge(tip, -1)}`
        + `Q${edge(bend, -1)} ${edge(root, -1)}Z`;
    }

    function computeSilhouette(model: CatModel, m: Mat3, squashX: number, squashY: number): [number, number][] {
      const hc = model.headCenter, hr = model.headRadii;
      const hcx0 = m[0] * hc[0] + m[1] * hc[1] + m[2] * hc[2];
      const hcy0 = m[3] * hc[0] + m[4] * hc[1] + m[5] * hc[2];
      const hcz0 = m[6] * hc[0] + m[7] * hc[1] + m[8] * hc[2];
      const hPersp = CAM_D / (CAM_D - hcz0), hcx = hcx0 * hPersp * squashX, hcy = hcy0 * hPersp * squashY;
      const invX = 1 / (hr[0] * hr[0]), invY = 1 / (hr[1] * hr[1]), invZ = 1 / (hr[2] * hr[2]);
      const m00 = m[0] * m[0] * invX + m[1] * m[1] * invY + m[2] * m[2] * invZ;
      const m01 = m[0] * m[3] * invX + m[1] * m[4] * invY + m[2] * m[5] * invZ;
      const m02 = m[0] * m[6] * invX + m[1] * m[7] * invY + m[2] * m[8] * invZ;
      const m11 = m[3] * m[3] * invX + m[4] * m[4] * invY + m[5] * m[5] * invZ;
      const m12 = m[3] * m[6] * invX + m[4] * m[7] * invY + m[5] * m[8] * invZ;
      const m22 = m[6] * m[6] * invX + m[7] * m[7] * invY + m[8] * m[8] * invZ;
      const sxInv = 1 / (hPersp * squashX), syInv = 1 / (hPersp * squashY);
      const q00 = (m00 - (m02 * m02) / m22) * sxInv * sxInv;
      const q01 = (m01 - (m02 * m12) / m22) * sxInv * syInv;
      const q11 = (m11 - (m12 * m12) / m22) * syInv * syInv;
      const sAvg = 0.5 * (squashX + squashY);
      const projEars = model.ears.map((ear) => {
        const ax0 = m[0] * ear.a[0] + m[1] * ear.a[1] + m[2] * ear.a[2];
        const ay0 = m[3] * ear.a[0] + m[4] * ear.a[1] + m[5] * ear.a[2];
        const az0 = m[6] * ear.a[0] + m[7] * ear.a[1] + m[8] * ear.a[2];
        const pa = CAM_D / (CAM_D - az0);
        const bx0 = m[0] * ear.b[0] + m[1] * ear.b[1] + m[2] * ear.b[2];
        const by0 = m[3] * ear.b[0] + m[4] * ear.b[1] + m[5] * ear.b[2];
        const bz0 = m[6] * ear.b[0] + m[7] * ear.b[1] + m[8] * ear.b[2];
        const pb = CAM_D / (CAM_D - bz0);
        return {
          ax: ax0 * pa * squashX, ay: ay0 * pa * squashY, ra: ear.ra * pa * sAvg,
          bx: bx0 * pb * squashX, by: by0 * pb * squashY, rb: ear.rb * pb * sAvg,
          k: (ear.k ?? model.blendK) * sAvg,
        };
      });
      function field(px: number, py: number): number {
        const lx = px - hcx, ly = py - hcy;
        const vx = q00 * lx + q01 * ly, vy = q01 * lx + q11 * ly;
        const sq = Math.sqrt(Math.max(lx * vx + ly * vy, 1e-12)), grad = Math.hypot(vx, vy) || 1e-6;
        let d = (sq * (sq - 1)) / grad;
        for (let e = 0; e < projEars.length; e++) {
          const er = projEars[e]!;
          d = sminCubic(d, sdTaperedCapsule(px, py, er.ax, er.ay, er.ra, er.bx, er.by, er.rb), er.k);
        }
        return d;
      }
      const pts: [number, number][] = new Array(N_RING);
      for (let i = 0; i < N_RING; i++) {
        const dx = RAY_COS[i]!, dy = RAY_SIN[i]!;
        let lo = 18.0, hi = 142.0;
        for (let it = 0; it < 14; it++) {
          const mid = 0.5 * (lo + hi);
          if (field(hcx + dx * mid, hcy + dy * mid) < 0) lo = mid; else hi = mid;
        }
        const r = 0.5 * (lo + hi);
        pts[i] = [CX + hcx + dx * r, CY + hcy + dy * r];
      }
      return pts;
    }

    function closedCatmullPath(pts: readonly [number, number][]): string {
      const n = pts.length;
      if (n === 0) return "";
      let d = `M${pts[0]![0].toFixed(2)} ${pts[0]![1].toFixed(2)}`;
      for (let i = 0; i < n; i++) {
        const p0 = pts[(i - 1 + n) % n]!, p1 = pts[i]!, p2 = pts[(i + 1) % n]!, p3 = pts[(i + 2) % n]!;
        d += `C${(p1[0] + (p2[0] - p0[0]) / 6).toFixed(2)} ${(p1[1] + (p2[1] - p0[1]) / 6).toFixed(2)} ${(p2[0] - (p3[0] - p1[0]) / 6).toFixed(2)} ${(p2[1] - (p3[1] - p1[1]) / 6).toFixed(2)} ${p2[0].toFixed(2)} ${p2[1].toFixed(2)}`;
      }
      return d + "Z";
    }

    function makeCapsuleEye(rx: number, ry: number, topPinch: number, botPinch: number): EyePoly {
      const pts: EyePoly = new Array(N_EYE);
      for (let i = 0; i < N_EYE; i++) {
        const a = (i / N_EYE) * Math.PI * 2, ca = Math.cos(a), sa = Math.sin(a);
        let x = (ca < 0 ? -1 : 1) * Math.pow(Math.abs(ca), 0.78) * rx;
        const y = (sa < 0 ? -1 : 1) * Math.pow(Math.abs(sa), 0.78) * ry;
        if (sa < 0) x *= 1 - topPinch * -sa;
        if (sa > 0) x *= 1 - botPinch * sa;
        pts[i] = [x, y];
      }
      return pts;
    }

    function makeHappyArcEye(halfW: number, archH: number, thick: number): EyePoly {
      const pts: EyePoly = new Array(N_EYE), half = N_EYE / 2;
      for (let i = 0; i < N_EYE; i++) {
        if (i < half) {
          const u = i / (half - 1), t = -1 + 2 * u, arch = -archH * Math.cos(t * Math.PI * 0.5), cap = Math.sin(u * Math.PI);
          pts[i] = [t * halfW, arch - thick * (0.35 + 0.65 * cap) + archH * 0.38];
        } else {
          const u = (i - half) / (half - 1), t = 1 - 2 * u, arch = -archH * Math.cos(t * Math.PI * 0.5), cap = Math.sin(u * Math.PI);
          pts[i] = [t * halfW * 0.92, arch + thick * (0.32 + 0.38 * cap) + archH * 0.38];
        }
      }
      return pts;
    }

    function makeSleepArcEye(halfW: number, dipH: number, thick: number): EyePoly {
      const pts: EyePoly = new Array(N_EYE), half = N_EYE / 2;
      for (let i = 0; i < N_EYE; i++) {
        if (i < half) {
          const u = i / (half - 1), t = -1 + 2 * u, arch = dipH * Math.cos(t * Math.PI * 0.5), cap = Math.sin(u * Math.PI);
          pts[i] = [t * halfW, arch - thick * (0.28 + 0.45 * cap)];
        } else {
          const u = (i - half) / (half - 1), t = 1 - 2 * u, arch = dipH * Math.cos(t * Math.PI * 0.5), cap = Math.sin(u * Math.PI);
          pts[i] = [t * halfW * 0.94, arch + thick * (0.26 + 0.36 * cap)];
        }
      }
      return pts;
    }

    function makeSquintEye(rx: number, ry: number, tiltSign: number): EyePoly {
      const pts: EyePoly = new Array(N_EYE);
      for (let i = 0; i < N_EYE; i++) {
        const a = (i / N_EYE) * Math.PI * 2, ca = Math.cos(a), sa = Math.sin(a);
        const x = (ca < 0 ? -1 : 1) * Math.pow(Math.abs(ca), 0.74) * rx;
        let y = (sa < 0 ? -1 : 1) * Math.pow(Math.abs(sa), 0.85) * ry;
        if (sa < 0) y += tiltSign * ca * 2.2;
        pts[i] = [x, y];
      }
      return pts;
    }

    const EYE_SHAPES: Record<EyeKey, [EyePoly, EyePoly]> = {
      calm: [makeCapsuleEye(8.4, 12.6, 0.04, 0.02), makeCapsuleEye(8.4, 12.6, 0.04, 0.02)],
      focused: [makeCapsuleEye(6.6, 13.8, 0.0, 0.0), makeCapsuleEye(6.6, 13.8, 0.0, 0.0)],
      happy: [makeHappyArcEye(11.6, 7.6, 4.4), makeHappyArcEye(11.6, 7.6, 4.4)],
      sleep: [makeSleepArcEye(10.8, 4.2, 3.6), makeSleepArcEye(10.8, 4.2, 3.6)],
      curious: [makeCapsuleEye(9.6, 13.8, 0.03, 0.02), makeCapsuleEye(9.6, 13.8, 0.03, 0.02)],
      inspect: [makeSquintEye(9.6, 8.2, 1), makeSquintEye(9.6, 8.2, -1)],
      shy: [makeSquintEye(9.2, 10.6, -0.58), makeSquintEye(9.2, 10.6, 0.58)],
      pensive: [makeSquintEye(9.8, 5.7, -1.3), makeSquintEye(9.8, 7.2, 0.65)],
      dizzy: [makeCapsuleEye(10.2, 5.8, 0.0, 0.0), makeCapsuleEye(7.0, 10.8, 0.0, 0.0)],
    };

    const MOOD_EYE: Record<CatMood, EyeKey> = {
      idle: "calm",
      thinking: "focused",
      humming: "happy",
      loading: "focused",
      listening: "curious",
      done: "happy",
      resting: "sleep",
    };

    const PIXEL_Z: readonly [number, number][] = [
      [-1, -1.5], [0, -1.5], [1, -1.5],
      [0.5, -0.5], [-0.5, 0.5],
      [-1, 1.5], [0, 1.5], [1, 1.5],
    ];

    interface OrbitEvalResult {
      pos: [number, number, number];
      n1: [number, number, number];
      n2: [number, number, number];
    }

    function makeOrbitEval(
      rad: number, tiltX: number, tiltZ: number, yWaveAmp = 0, yOffset = 0,
    ): (a: number) => OrbitEvalResult {
      const rm3 = rotMatrix(0, tiltX, tiltZ);
      const up = applyMat(rm3, 0, 1, 0);
      return (a: number): OrbitEvalResult => {
        const ca = Math.cos(a), sa = Math.sin(a);
        const pos = applyMat(rm3, ca * rad, yWaveAmp ? Math.sin(a * 2) * yWaveAmp : 0, sa * rad);
        pos[1] += yOffset;
        const radN = applyMat(rm3, ca, 0, sa);
        return { pos, n1: radN, n2: up };
      };
    }

    function emitGrowingInterlockStream(
      list: VoxelCubeFrame[],
      cfg: {
        streamId: number;
        headParam: number;
        slotStep: number;
        tailSlots: number;
        dir: number;
        evalPoint: (param: number) => OrbitEvalResult;
        latticeRot: [number, number, number];
        baseSize: number;
        tailMinSize: number;
        headClusterStrength: number;
        opacity: number;
        drift: number;
        tint?: "sleep" | "rose" | null;
      },
    ): void {
      const {
        streamId, headParam, slotStep, tailSlots, dir, evalPoint,
        latticeRot, baseSize, tailMinSize, headClusterStrength, opacity, drift, tint = null,
      } = cfg;
      if (opacity <= 0.02 || baseSize <= 0.3) return;

      const headSlotF = headParam / slotStep;
      const headK = dir > 0 ? Math.floor(headSlotF) : Math.ceil(headSlotF);
      const endK = headK - dir * tailSlots;
      const stepK = -dir;
      const [lrx, lry, lrz] = latticeRot;

      for (let k = headK; dir > 0 ? k >= endK : k <= endK; k += stepK) {
        const dist = (headSlotF - k) * dir;
        if (dist <= 0 || dist >= tailSlots) continue;
        const frac = dist / tailSlots;

        const growIn = easeGrowPop(dist / 3.8);
        const shrinkOut = frac > 0.84 ? smoothstep((1 - frac) / 0.16) : 1.0;
        const spineTaper = lerp(1.0, Math.max(tailMinSize, 2.75) / baseSize, Math.pow(frac, 0.78));

        const seedBase = streamId * 7919 + k * 104729;
        const rSize = hash01(seedBase + 1);
        const rOff1 = (hash01(seedBase + 2) - 0.5) * 2;
        const rOff2 = (hash01(seedBase + 3) - 0.5) * 2;
        const rLum = (hash01(seedBase + 4) - 0.5) * 2;

        const pt = evalPoint(k * slotStep);
        const [px, py, pz] = pt.pos;
        const [n1x, n1y, n1z] = pt.n1;
        const [n2x, n2y, n2z] = pt.n2;

        const coreMod = lerp(0.84, 1.18, rSize);
        const jitterAmp = baseSize * 0.30 * (1 - frac * 0.72) * headClusterStrength;
        const coreSize = baseSize * coreMod * spineTaper * growIn * (0.20 + 0.80 * shrinkOut);

        if (coreSize <= 0.35) continue;

        const cx = px + (n1x * rOff1 + n2x * rOff2) * jitterAmp;
        const cy = py + (n1y * rOff1 + n2y * rOff2) * jitterAmp;
        const cz = pz + (n1z * rOff1 + n2z * rOff2) * jitterAmp;

        list.push({
          x: cx, y: cy, z: cz,
          rx: lrx, ry: lry, rz: lrz,
          size: coreSize,
          u: clamp(frac + rLum * 0.04, 0, 1),
          drift,
          tint,
          lShift: rLum * 3.5,
          opacity: opacity * (frac > 0.84 ? lerp(1, 0.35, (frac - 0.84) / 0.16) : 1),
        });

        if (headClusterStrength > 0.05 && frac < 0.70) {
          const clusterEnvelope = smoothstep((0.70 - frac) / 0.42);
          const subCount = frac < 0.28 ? 3 : frac < 0.48 ? 2 : 1;

          for (let s = 0; s < subCount; s++) {
            const subSeed = seedBase + (s + 1) * 3571;
            const hPresence = hash01(subSeed + 11);
            if (hPresence > (0.76 - frac * 0.48) * headClusterStrength) continue;

            const subGrow = easeGrowPop((dist - (0.55 + s * 0.65)) / 3.0);
            if (subGrow <= 0.05) continue;

            const subEndFrac = 0.72 - s * 0.16;
            const subRetract = frac < subEndFrac ? smoothstep((subEndFrac - frac) / 0.22) : 0;
            if (subRetract <= 0.05) continue;

            const hAng = hash01(subSeed + 17) * Math.PI * 2;
            const hScale = lerp(0.46, 0.92, hash01(subSeed + 23));
            const hLum = (hash01(subSeed + 29) - 0.5) * 2;
            const subSize = coreSize * hScale * subGrow * subRetract * (0.65 + 0.35 * clusterEnvelope);
            if (subSize < 0.65) continue;

            const embedFactor = lerp(0.56, 0.86, hash01(subSeed + 31));
            const radialDist = (coreSize + subSize) * embedFactor * (0.72 + 0.28 * clusterEnvelope);
            const ca = Math.cos(hAng), sa = Math.sin(hAng);

            list.push({
              x: cx + (n1x * ca + n2x * sa) * radialDist,
              y: cy + (n1y * ca + n2y * sa) * radialDist,
              z: cz + (n1z * ca + n2z * sa) * radialDist,
              rx: lrx, ry: lry, rz: lrz,
              size: subSize,
              u: clamp(frac + (s - 0.8) * 0.05, 0, 1),
              drift,
              tint,
              lShift: (s === 0 ? 4.5 : -3.5) + hLum * 3.0,
              opacity,
            });
          }
        }
      }
    }

    export class VolumetricCatEngine {
      mood: CatMood = "idle";
      variant: MascotVariant = "classic";
      palette: MascotPalette = "cobalt";
      hostPose: HostPose | null = null;
      reduceMotion = false;
      time = 0;
      yaw = makeSpring(0);
      pitch = makeSpring(0);
      roll = makeSpring(0);
      tx = makeSpring(0);
      ty = makeSpring(0);
      squash = makeSpring(1);
      gazeX = makeSpring(0);
      gazeY = makeSpring(0);
      blink = makeSpring(1);
      winkL = makeSpring(1);
      winkR = makeSpring(1);
      eyeMorph = makeSpring(1);
      earL = makeSpring(0);
      earR = makeSpring(0);
      earBack = makeSpring(0);
      earSplay = makeSpring(0);
      spinTurn = makeSpring(0);
      blush = makeSpring(0);
      wLoad = makeSpring(0);
      wThink = makeSpring(0);
      wListen = makeSpring(0);
      wRest = makeSpring(0);
      wHum = makeSpring(0);
      orbitAngle = 0.72;

      private eyeFromPts: [EyePoly, EyePoly] = EYE_SHAPES.calm;
      private eyeToKey: EyeKey = "calm";
      private pointer = { active: false, x: 0, y: 0, sx: 0, sy: 0 };
      private drag = { active: false, yaw: 0, pitch: 0 };
      private nextBlinkAt = 2.8;
      private blinkPhase = -1;
      private doubleBlink = false;
      private winkUntil = 0;
      private winkSide = 1;
      private hopAt = -10;
      private dizzyAt = -10;
      private clickTimes: number[] = [];
      private surgeRibbons: SurgeRibbon[] = [];
      private surgeCounter = 1;

      setVariant(next: MascotVariant): void {
        this.variant = normalizeVariant(next);
      }

      setPalette(next: MascotPalette): void {
        this.palette = normalizePalette(next);
      }

      setReduceMotion(flag: boolean): void {
        this.reduceMotion = flag;
        if (flag) {
          this.spinTurn.x = this.spinTurn.t = this.spinTurn.v = 0;
          this.hopAt = -10;
          this.dizzyAt = -10;
          this.surgeRibbons = [];
        }
      }

      setHostPose(pose: HostPose | null): void {
        this.hostPose = pose;
        if (this.time - this.dizzyAt >= 2.6 || this.dizzyAt < 0) {
          this.transitionEyes(pose?.eyeKey ?? MOOD_EYE[this.mood]);
        }
      }

      setMood(next: CatMood, immediate = false): void {
        const changed = this.mood !== next;
        this.mood = next;
        this.transitionEyes(
          this.hostPose?.eyeKey && next === "idle" ? this.hostPose.eyeKey : MOOD_EYE[next],
          immediate,
        );
        this.wLoad.t = next === "loading" ? 1 : 0;
        this.wThink.t = next === "thinking" ? 1 : 0;
        this.wListen.t = next === "listening" ? 1 : 0;
        this.wRest.t = next === "resting" ? 1 : 0;
        this.wHum.t = next === "humming" ? 1 : 0;
        if (changed && !immediate && !this.reduceMotion) {
          if (next === "done") {
            this.triggerSpin(1, 1);
            this.triggerHop();
            this.spawnSurgeRibbons(2, 1);
          } else if (next === "thinking") {
            this.nudge(0.24, -0.14, 1.8);
          } else if (next === "listening") {
            this.nudge(0, -0.16, 2.4);
          }
        }
        if (immediate) {
          for (const sp of [this.wLoad, this.wThink, this.wListen, this.wRest, this.wHum]) {
            sp.x = sp.t;
            sp.v = 0;
          }
        }
      }

      setPointer(nx: number, ny: number, active: boolean): void {
        this.pointer.active = active;
        this.pointer.x = clamp(nx, -1, 1);
        this.pointer.y = clamp(ny, -1, 1);
      }

      setDrag(active: boolean, yawRad: number, pitchRad: number): void {
        this.drag.active = active;
        if (active) {
          this.drag.yaw = clamp(yawRad, -Math.PI, Math.PI);
          this.drag.pitch = clamp(pitchRad, -0.75, 0.75);
        }
      }

      nudge(dyaw = 0, dpitch = 0, earKick = 2.0): void {
        if (this.reduceMotion) return;
        this.yaw.v += dyaw;
        this.pitch.v += dpitch;
        this.earL.v += earKick;
        this.earR.v += earKick * 0.85;
      }

      triggerHop(): void {
        if (this.reduceMotion) return;
        this.hopAt = this.time;
        this.squash.v -= 2.2;
      }

      triggerSpin(dir = 1, turns = 1): void {
        if (this.reduceMotion) return;
        const delta = Math.PI * 2 * turns * (dir >= 0 ? 1 : -1);
        this.spinTurn.t = Math.round(this.spinTurn.t / (Math.PI * 2)) * (Math.PI * 2) + delta;
        this.squash.v += 1.9;
        this.ty.v -= 20;
        this.earBack.v += 2.2;
        this.spawnSurgeRibbons(2, dir >= 0 ? 1 : -1);
      }

      triggerDizzy(): void {
        if (this.reduceMotion) return;
        this.dizzyAt = this.time;
        const dir = Math.random() < 0.5 ? 1 : -1;
        const delta = Math.PI * 2 * 3 * dir;
        this.spinTurn.t = Math.round(this.spinTurn.t / (Math.PI * 2)) * (Math.PI * 2) + delta;
        this.transitionEyes("dizzy");
        this.spawnSurgeRibbons(2, dir);
      }

      /** 瞬发紧实原地生长嵌合体素丝带（用于点击互动、切角色、预览色环等）。 */
      spawnSurgeRibbons(count = 2, dirPref = 0): void {
        if (this.reduceMotion) return;
        for (let i = 0; i < count; i++) {
          if (this.surgeRibbons.length >= 4) this.surgeRibbons.shift();
          const dir = dirPref || (i % 2 === 0 ? 1 : -1);
          this.surgeRibbons.push({
            id: 500 + (this.surgeCounter++ % 8000),
            age: 0,
            life: rand(1.25, 1.65),
            startAngle: rand(0, Math.PI * 2),
            speed: dir * rand(3.4, 4.3),
            rad: rand(90, 102),
            tiltX: i % 2 === 0 ? rand(0.28, 0.5) : rand(-0.5, -0.28),
            tiltZ: i % 2 === 0 ? rand(0.2, 0.42) : rand(-0.42, -0.2),
            tailSlots: 40,
            drift: rand(-8, 8),
          });
        }
      }

      poke(): void {
        if (this.reduceMotion) return;
        const now = this.time;
        this.clickTimes.push(now);
        this.clickTimes = this.clickTimes.filter((ts) => now - ts < 1.35);
        if (this.clickTimes.length >= 5) {
          this.clickTimes = [];
          this.triggerDizzy();
          return;
        }
        this.triggerHop();
        this.nudge(rand(-0.34, 0.34), -0.16, rand(1.6, 2.4));
        if (Math.random() < 0.45) {
          this.winkSide = Math.random() < 0.5 ? 0 : 1;
          this.winkUntil = now + 0.3;
        }
        this.spawnSurgeRibbons(2);
      }

      /** 休眠后沿用运动中的眨眼曲线，无需持续计算空闲帧。 */
      blinkOnce(): void {
        if (!this.reduceMotion && this.eyeToKey !== "sleep" && this.eyeToKey !== "happy") {
          this.blinkPhase = 0;
          this.doubleBlink = Math.random() < 0.16;
        }
      }

      private currentEyePolys(): [EyePoly, EyePoly] {
        const t = smoothstep(this.eyeMorph.x), to = EYE_SHAPES[this.eyeToKey];
        if (t >= 0.999) return to;
        return [0, 1].map((side) => {
          const a = this.eyeFromPts[side]!, b = to[side]!, out: EyePoly = new Array(N_EYE);
          for (let i = 0; i < N_EYE; i++) out[i] = [lerp(a[i]![0], b[i]![0], t), lerp(a[i]![1], b[i]![1], t)];
          return out;
        }) as [EyePoly, EyePoly];
      }

      private transitionEyes(nextKey: EyeKey, immediate = false): void {
        if (this.eyeToKey === nextKey && !immediate) return;
        this.eyeFromPts = this.currentEyePolys();
        this.eyeToKey = nextKey;
        if (immediate || this.reduceMotion) {
          this.eyeMorph.x = this.eyeMorph.t = 1;
          this.eyeMorph.v = 0;
        } else {
          this.eyeMorph.x = 0;
          this.eyeMorph.v = 0;
          this.eyeMorph.t = 1;
        }
      }

      private evalHopOffset(): number {
        const t = this.time - this.hopAt;
        if (t < 0 || t > 0.95) return 0;
        const segs = [{ h: 24, d: 0.40 }, { h: 11, d: 0.28 }, { h: 4, d: 0.20 }];
        let acc = 0;
        for (const seg of segs) {
          if (t < acc + seg.d) {
            const u = (t - acc) / seg.d;
            return -4 * seg.h * u * (1 - u);
          }
          acc += seg.d;
        }
        return 0;
      }

      isActive(): boolean {
        if (
          this.mood === "loading" ||
          this.mood === "thinking" ||
          this.mood === "listening" ||
          this.mood === "resting" ||
          this.mood === "humming" ||
          this.drag.active ||
          this.surgeRibbons.length > 0 ||
          (this.time - this.hopAt >= 0 && this.time - this.hopAt < 0.98) ||
          (this.time - this.dizzyAt >= 0 && this.time - this.dizzyAt < 2.75) ||
          this.time < this.winkUntil + 0.2
        ) {
          return true;
        }
        const springs = [
          this.yaw, this.pitch, this.roll, this.tx, this.ty, this.squash,
          this.gazeX, this.gazeY, this.blink, this.winkL, this.winkR, this.eyeMorph,
          this.earL, this.earR, this.earBack, this.earSplay, this.spinTurn, this.blush,
          this.wLoad, this.wThink, this.wListen, this.wRest, this.wHum,
        ];
        return springs.some((s) => Math.abs(s.x - s.t) > 0.008 || Math.abs(s.v) > 0.015);
      }

      step(dtTotal: number): void {
        const dtClamped = Math.min(dtTotal, 0.06);
        const steps = Math.max(1, Math.ceil(dtClamped / STEP_DT));
        const dt = dtClamped / steps;
        for (let s = 0; s < steps; s++) {
          this.time += dt;
          const t = this.time;
          const rm = this.reduceMotion ? 0 : 1;

          const dizzyDt = t - this.dizzyAt;
          const isDizzy = dizzyDt >= 0 && dizzyDt < 2.6;
          if (dizzyDt >= 2.6 && dizzyDt < 2.72 && this.eyeToKey === "dizzy") {
            this.transitionEyes(this.hostPose?.eyeKey && this.mood === "idle" ? this.hostPose.eyeKey : MOOD_EYE[this.mood]);
          }

          const pLerp = 1 - Math.exp(-10 * dt);
          this.pointer.sx += ((this.pointer.active ? this.pointer.x : 0) - this.pointer.sx) * pLerp;
          this.pointer.sy += ((this.pointer.active ? this.pointer.y : 0) - this.pointer.sy) * pLerp;

          if (this.mood === "loading") this.orbitAngle += 2.15 * dt * rm;
          else if (this.mood === "thinking") this.orbitAngle += 1.45 * dt * rm;
          else if (this.mood === "humming") this.orbitAngle += 1.3 * dt * rm;

          if (!this.reduceMotion && !isDizzy && this.mood !== "resting" && this.eyeToKey !== "happy" && this.eyeToKey !== "sleep") {
            if (this.blinkPhase >= 0) {
              this.blinkPhase += dt;
              if (this.blinkPhase < 0.08) this.blink.t = 0.06;
              else if (this.blinkPhase < 0.19) this.blink.t = 1.04;
              else if (this.doubleBlink && this.blinkPhase < 0.28) this.blink.t = 0.06;
              else if (this.doubleBlink && this.blinkPhase < 0.38) this.blink.t = 1.0;
              else {
                this.blinkPhase = -1;
                this.blink.t = 1;
                this.nextBlinkAt = t + 3.1 + ((t * 1.73) % 2.6);
              }
            } else if (t >= this.nextBlinkAt) {
              this.blinkPhase = 0;
              this.doubleBlink = Math.random() < 0.16;
            }
          } else {
            this.blinkPhase = -1;
            this.blink.t = 1;
          }

          this.winkL.t = t < this.winkUntil && this.winkSide === 0 ? 0.06 : 1;
          this.winkR.t = t < this.winkUntil && this.winkSide === 1 ? 0.06 : 1;

          const hp = this.hostPose;
          let tYaw = 0, tPitch = 0, tRoll = 0, tTy = 0, tGazeX = 0, tGazeY = 0;
          let tEarL = 0, tEarR = 0, tEarBack = 0, tEarSplay = 0, tBlush = hp?.blush ?? 0;

          if (this.drag.active) {
            tYaw = this.drag.yaw;
            tPitch = this.drag.pitch;
            tGazeX = clamp(this.drag.yaw * 0.3, -0.4, 0.4);
          } else if (isDizzy) {
            const bi = Math.pow(clamp(1 - dizzyDt / 2.6, 0, 1), 1.1);
            tYaw = Math.sin(dizzyDt * 8.5) * 0.34 * bi;
            tPitch = Math.cos(dizzyDt * 7.2) * 0.18 * bi;
            tRoll = Math.sin(dizzyDt * 6.0) * 0.22 * bi;
            tGazeX = Math.cos(dizzyDt * 9.5) * 0.55 * bi;
            tGazeY = Math.sin(dizzyDt * 9.5) * 0.4 * bi;
            tEarSplay = 0.85 * bi;
            tEarBack = 0.5 * bi;
          } else if (this.mood === "resting") {
            tYaw = 0.08; tPitch = 0.22; tRoll = 0.08; tTy = 6; tEarBack = 0.42; tEarSplay = 0.42; tBlush = 0.16;
          } else if (this.mood === "thinking") {
            tYaw = -0.22 + Math.sin(t * 0.72) * 0.1 * rm;
            tPitch = -0.1;
            tRoll = -0.14;
            tGazeX = -0.24 + Math.sin(t * 0.85) * 0.16;
            tGazeY = -0.24;
            tEarL = 0.3; tEarR = -0.1;
          } else if (this.mood === "loading") {
            const beat = Math.sin(t * 4.6);
            tYaw = Math.sin(t * 1.35) * 0.18 * rm;
            tPitch = 0.06 + Math.max(0, beat) * 0.04 * rm;
            tRoll = Math.sin(t * 1.35) * 0.07 * rm;
            tTy = Math.max(0, beat) * 1.8 * rm;
            tEarL = 0.42; tEarR = 0.42;
          } else if (this.mood === "listening") {
            tYaw = this.pointer.sx * 0.32;
            tPitch = 0.10 + this.pointer.sy * 0.14;
            tGazeX = this.pointer.sx * 0.32;
            tGazeY = 0.20;
            tEarL = 0.68; tEarR = 0.68;
          } else {
            const ps = hp?.pointerScale ?? 0.52;
            tYaw = (hp?.yaw ?? 0) + this.pointer.sx * 0.44 * ps;
            tPitch = (hp?.pitch ?? 0) + this.pointer.sy * 0.26 * ps;
            tRoll = (hp?.roll ?? 0) + this.pointer.sx * 0.08 * ps;
            tGazeX = (hp?.gazeX ?? 0) + this.pointer.sx * 0.42 * ps;
            tGazeY = (hp?.gazeY ?? 0) + this.pointer.sy * 0.32 * ps;
            tEarL = (hp?.earL ?? 0.12) - (this.pointer.sx * 0.28 + this.pointer.sy * 0.2) * ps;
            tEarR = (hp?.earR ?? 0.12) + (this.pointer.sx * 0.28 - this.pointer.sy * 0.2) * ps;
            tEarBack = hp?.earBack ?? 0;
            tEarSplay = hp?.earSplay ?? 0;
          }

          tTy += this.evalHopOffset();

          this.yaw.t = tYaw; this.pitch.t = tPitch; this.roll.t = tRoll; this.ty.t = tTy; this.squash.t = 1;
          this.gazeX.t = clamp(tGazeX, -0.65, 0.65); this.gazeY.t = clamp(tGazeY, -0.55, 0.55);
          this.earL.t = tEarL; this.earR.t = tEarR; this.earBack.t = tEarBack; this.earSplay.t = tEarSplay; this.blush.t = tBlush;

          if (this.reduceMotion) {
            for (const sp of [
              this.yaw, this.pitch, this.roll, this.tx, this.ty, this.squash, this.gazeX, this.gazeY,
              this.blink, this.winkL, this.winkR, this.eyeMorph, this.earL, this.earR, this.earBack,
              this.earSplay, this.spinTurn, this.blush, this.wLoad, this.wThink, this.wListen, this.wRest, this.wHum,
            ]) {
              sp.x = sp.t;
              sp.v = 0;
            }
          } else {
            stepSpring(this.yaw, 9.2, 0.8, dt); stepSpring(this.pitch, 9.2, 0.82, dt); stepSpring(this.roll, 8.8, 0.84, dt);
            stepSpring(this.tx, 10.0, 0.88, dt); stepSpring(this.ty, 12.0, 0.82, dt); stepSpring(this.squash, 13.0, 0.76, dt);
            stepSpring(this.gazeX, 13.0, 0.9, dt); stepSpring(this.gazeY, 13.0, 0.9, dt);
            stepSpring(this.blink, 28.0, 0.96, dt); stepSpring(this.winkL, 26.0, 0.95, dt); stepSpring(this.winkR, 26.0, 0.95, dt);
            stepSpring(this.eyeMorph, 14.0, 0.92, dt); stepSpring(this.earL, 12.0, 0.76, dt); stepSpring(this.earR, 12.0, 0.76, dt);
            stepSpring(this.earBack, 10.5, 0.86, dt); stepSpring(this.earSplay, 10.5, 0.86, dt); stepSpring(this.spinTurn, 7.6, 0.88, dt);
            stepSpring(this.blush, 8.5, 0.94, dt);
            stepSpring(this.wLoad, 10.0, 0.94, dt); stepSpring(this.wThink, 10.0, 0.94, dt);
            stepSpring(this.wListen, 10.0, 0.94, dt); stepSpring(this.wRest, 8.0, 0.94, dt); stepSpring(this.wHum, 10.0, 0.94, dt);
          }

          for (let i = this.surgeRibbons.length - 1; i >= 0; i--) {
            const sr = this.surgeRibbons[i]!;
            sr.age += dt;
            if (sr.age >= sr.life) this.surgeRibbons.splice(i, 1);
          }
        }
      }

      private buildVoxels(): VoxelCubeFrame[] {
        const t = this.time;
        const rm = this.reduceMotion ? 0.15 : 1;
        const slowDrift = Math.sin(t * 0.45 * rm) * 10;
        const list: VoxelCubeFrame[] = [];

        // 1. Dizzy continuous interlocking halo overhead
        const dizzyDt = t - this.dizzyAt;
        if (dizzyDt >= 0 && dizzyDt < 2.6) {
          const fade = smoothstep(dizzyDt / 0.2) * smoothstep((2.6 - dizzyDt) / 0.45);
          emitGrowingInterlockStream(list, {
            streamId: 91,
            headParam: t * 5.2,
            slotStep: 0.085,
            tailSlots: 32,
            dir: 1,
            evalPoint: makeOrbitEval(68, 0.24, 0.05, 0, -64),
            latticeRot: [0.28, 0.45, 0.1],
            baseSize: 4.8 * fade,
            tailMinSize: 2.2 * fade,
            headClusterStrength: 0.85,
            opacity: fade,
            drift: slowDrift,
          });
        }

        // 2. Loading ("干活") — signature dual in-place growing interlocking voxel streams
        const wLoad = clamp(this.wLoad.x, 0, 1);
        if (wLoad > 0.03) {
          emitGrowingInterlockStream(list, {
            streamId: 41,
            headParam: this.orbitAngle * 1.0,
            slotStep: 0.056,
            tailSlots: Math.max(10, Math.round(48 * wLoad)),
            dir: 1,
            evalPoint: makeOrbitEval(94, 0.42, 0.28, 5, 0),
            latticeRot: [0.34, 0.52, 0.16],
            baseSize: 6.1 * (0.45 + 0.55 * wLoad),
            tailMinSize: 2.75 * wLoad,
            headClusterStrength: 1.08 * wLoad,
            opacity: wLoad,
            drift: slowDrift - 6,
          });
          emitGrowingInterlockStream(list, {
            streamId: 42,
            headParam: -this.orbitAngle * 0.88 + Math.PI * 1.92,
            slotStep: 0.060,
            tailSlots: Math.max(10, Math.round(44 * wLoad)),
            dir: -1,
            evalPoint: makeOrbitEval(88, -0.38, -0.34, 4, 0),
            latticeRot: [-0.28, -0.44, -0.18],
            baseSize: 5.5 * (0.45 + 0.55 * wLoad),
            tailMinSize: 2.65 * wLoad,
            headClusterStrength: 1.0 * wLoad,
            opacity: wLoad,
            drift: slowDrift + 7,
          });
        }

        // 3. Thinking ("琢磨") — growing stream periodically snapping into a 13-piece irregular solid voxel Rubik cluster
        const wThink = clamp(this.wThink.x, 0, 1);
        if (wThink > 0.03) {
          const cyc = (t * 0.20 * rm) % 1;
          let pack = 0;
          if (this.reduceMotion) pack = 1;
          else if (cyc > 0.34 && cyc < 0.74) {
            pack = Math.min(smoothstep((cyc - 0.34) / 0.13), smoothstep((0.74 - cyc) / 0.13));
          }
          if (pack < 0.94) {
            emitGrowingInterlockStream(list, {
              streamId: 21,
              headParam: this.orbitAngle * 1.02,
              slotStep: 0.062,
              tailSlots: Math.max(10, Math.round(38 * (1 - pack * 0.7))),
              dir: 1,
              evalPoint: makeOrbitEval(92, 0.36, 0.26),
              latticeRot: [0.38, 0.52, 0.14],
              baseSize: 5.3 * wThink * (1 - pack * 0.65),
              tailMinSize: 2.5 * wThink * (1 - pack * 0.65),
              headClusterStrength: 0.98 * (1 - pack),
              opacity: wThink * (1 - pack),
              drift: slowDrift,
            });
          }
          if (pack > 0.04) {
            const cubeRotY = t * 1.25 * rm;
            const cubeRotX = 0.44 + Math.sin(t * 0.85 * rm) * 0.2;
            const cm = rotMatrix(cubeRotY, cubeRotX, 0.16);
            const clusterCx = 82, clusterCy = -48, clusterCz = 32;
            const parts: readonly [number, number, number, number][] = [
              [-5.4, -5.4, -5.4, 5.7], [5.4, -5.4, -5.4, 5.5], [-5.4, 5.4, -5.4, 5.4], [5.4, 5.4, -5.4, 5.8],
              [-5.4, -5.4, 5.4, 5.6], [5.4, -5.4, 5.4, 6.0], [-5.4, 5.4, 5.4, 5.7], [5.4, 5.4, 5.4, 5.3],
              [9.8, -7.4, 5.0, 3.6], [-9.2, -4.2, 6.5, 3.4], [5.8, 9.4, 4.6, 3.3],
              [-6.2, -9.2, -2.4, 3.4], [2.2, 2.6, 9.8, 3.9],
            ];
            for (let i = 0; i < parts.length; i++) {
              const [bx, by, bz, bs] = parts[i]!;
              const g = easeGrowPop(clamp((pack - i * 0.035) / 0.45, 0, 1)) * wThink;
              if (g <= 0.02) continue;
              const [tx, ty, tz] = applyMat(cm, bx, by, bz);
              list.push({
                x: clusterCx + tx, y: clusterCy + ty, z: clusterCz + tz,
                rx: cubeRotX, ry: cubeRotY, rz: 0.16,
                size: bs * g,
                u: (i / (parts.length - 1)) * 0.85,
                drift: slowDrift,
                lShift: i % 3 === 0 ? 4 : i % 3 === 1 ? -3 : 0,
                opacity: wThink,
              });
            }
          }
        }

        // 4. Listening ("竖耳听") — seamlessly stacked growing voxel EQ columns flanking the ears
        const wListen = clamp(this.wListen.x, 0, 1);
        if (wListen > 0.04) {
          const sides = [-1, 1];
          for (let sIdx = 0; sIdx < 2; sIdx++) {
            const side = sides[sIdx]!;
            for (let col = 0; col < 3; col++) {
              const wave = this.reduceMotion
                ? 0.5
                : 0.5 + 0.5 * Math.sin(t * (4.1 + col * 1.05) + col * 1.35 + sIdx * 0.9);
              const hFloat = (1.6 + wave * 3.4) * wListen;
              const maxRow = Math.ceil(hFloat);
              const x = side * (86 + col * 11.0);
              const z = 16 - col * 9;
              for (let row = 0; row < maxRow; row++) {
                const g = easeGrowPop(clamp(hFloat - row, 0, 1));
                if (g <= 0.04) continue;
                const sMod = lerp(0.92, 1.08, hash01(sIdx * 311 + col * 53 + row * 17));
                list.push({
                  x, y: 24 - row * 9.0, z,
                  rx: 0.22, ry: side * -0.35, rz: 0,
                  size: 4.9 * sMod * g,
                  u: clamp(1 - row / 5.2, 0, 1),
                  drift: slowDrift + col * 5,
                  lShift: row % 2 === 0 ? 2.5 : -2.5,
                  opacity: wListen * (0.96 - col * 0.05),
                });
              }
            }
          }
        }

        // 5. Resting ("打盹") — serene solid voxel Z rising in cool slate-blue
        const wRest = clamp(this.wRest.x, 0, 1);
        if (wRest > 0.05) {
          for (let k = 0; k < 2; k++) {
            const u = this.reduceMotion ? 0.35 + k * 0.32 : (t * 0.20 + k * 0.5) % 1;
            const cx = 62 + u * 36 + Math.sin(u * 4.5) * 5;
            const cy = -24 - u * 64;
            const cz = 20 - u * 14;
            const sc = 0.65 + u * 0.38;
            const op = smoothstep(u / 0.18) * smoothstep((1 - u) / 0.26) * 0.88 * wRest;
            const m = rotMatrix(-0.28 + Math.sin(t * 0.8 + k) * 0.14 * rm, 0.2, -0.08);
            for (let i = 0; i < PIXEL_Z.length; i++) {
              const pt = PIXEL_Z[i]!;
              const [wx, wy, wz] = applyMat(m, pt[0] * 4.3 * sc, pt[1] * 4.3 * sc, 0);
              list.push({
                x: cx + wx, y: cy + wy, z: cz + wz,
                rx: 0.2, ry: -0.28, rz: -0.08,
                size: 2.4 * sc,
                u: i / (PIXEL_Z.length - 1),
                drift: 0,
                tint: "sleep",
                lShift: i % 2 === 0 ? 2 : -2,
                opacity: op,
              });
            }
          }
        }

        // 6. Humming ("开心") — cheerful flanking upward growing voxel waves
        const wHum = clamp(this.wHum.x, 0, 1);
        if (wHum > 0.04) {
          for (let sIdx = 0; sIdx < 2; sIdx++) {
            const side = sIdx === 0 ? -1 : 1;
            const evalWave = (p: number): OrbitEvalResult => {
              const u = ((p * 0.35) % 1 + 1) % 1;
              const env = Math.sin(u * Math.PI);
              return {
                pos: [side * (78 + env * 16), 40 - u * 90 + Math.sin(p * 2.1) * 6, Math.cos(p * 1.4) * 24 + 10],
                n1: [side, 0, 0],
                n2: [0, 0, 1],
              };
            };
            emitGrowingInterlockStream(list, {
              streamId: 61 + sIdx,
              headParam: t * 1.1 * rm + sIdx * 1.6,
              slotStep: 0.060,
              tailSlots: 28,
              dir: 1,
              evalPoint: evalWave,
              latticeRot: [0.28, side * -0.4, 0.1],
              baseSize: 4.8 * wHum,
              tailMinSize: 2.3 * wHum,
              headClusterStrength: 0.85 * wHum,
              opacity: wHum,
              drift: slowDrift + side * 6,
            });
          }
        }

        // 7. Interactive surge ribbons (triggered on poke, spin, subject switch, palette preview)
        for (let s = 0; s < this.surgeRibbons.length; s++) {
          const sr = this.surgeRibbons[s]!;
          const lifeU = sr.age / sr.life;
          const env = smoothstep(lifeU / 0.14) * smoothstep((1 - lifeU) / 0.34);
          if (env <= 0.03) continue;
          emitGrowingInterlockStream(list, {
            streamId: sr.id,
            headParam: sr.startAngle + sr.speed * sr.age,
            slotStep: 0.060,
            tailSlots: Math.max(12, Math.round(sr.tailSlots * (0.42 + 0.58 * env))),
            dir: Math.sign(sr.speed) || 1,
            evalPoint: makeOrbitEval(sr.rad + lifeU * 10, sr.tiltX, sr.tiltZ),
            latticeRot: [0.32, 0.48, 0.16],
            baseSize: 5.6 * env,
            tailMinSize: 2.5 * env,
            headClusterStrength: 1.02 * env,
            opacity: env,
            drift: slowDrift + sr.drift,
          });
        }

        return list;
      }

      computeFrame(cutoutWidth = 0): CatRenderFrame {
        const totalYaw = this.yaw.x + this.spinTurn.x, pitch = this.pitch.x, roll = this.roll.x;
        const sq = clamp(this.squash.x, 0.82, 1.2), squashY = sq, squashX = 1 / Math.sqrt(sq);
        const m = rotMatrix(totalYaw, pitch, roll);
        const model = buildCatModel(this.earL.x, this.earR.x, this.earBack.x, this.earSplay.x, this.variant);
        const head = closedCatmullPath(computeSilhouette(model, m, squashX, squashY));
        const silPath = model.tuft ? head + projectTuft(model.tuft, m, squashX, squashY) : head;

        const eyePolys = this.currentEyePolys();
        const baseLon = 0.42, baseLat = 0.09;
        const gLon = clamp(this.gazeX.x, -0.65, 0.65) * 0.46;
        const gLat = clamp(this.gazeY.x, -0.55, 0.55) * 0.36;
        const Rx = 58 * squashX, Ry = 50 * squashY, Rz = 56;
        const [esx, esy] = model.eyeScale;

        const eyes = [0, 1].map((side) => {
          const sign = side === 0 ? -1 : 1, lon = sign * baseLon + gLon, lat = baseLat + gLat;
          const clat = Math.cos(lat), slat = Math.sin(lat), clon = Math.cos(lon), slon = Math.sin(lon);
          const ux = clat * slon, uy = slat, uz = clat * clon;
          const pR = applyMat(m, ux * Rx, 8 + uy * Ry, uz * Rz);
          const nR = applyMat(m, ux, uy, uz);
          const uR = applyMat(m, clon, 0, -slon);
          const vR = applyMat(m, -slat * slon, clat, -slat * clon);
          const persp = CAM_D / (CAM_D - pR[2]), facing = nR[2];
          const winkSide = side === 0 ? this.winkL.x : this.winkR.x;
          const lid = clamp(this.blink.x * winkSide, 0.05, 1.15);
          return {
            path: closedCatmullPath(eyePolys[side]!),
            visible: facing > 0.03,
            opacity: smoothstep((facing - 0.03) / 0.22),
            x: CX + pR[0] * persp,
            y: CY + pR[1] * persp,
            mat: [
              uR[0] * persp * squashX * esx,
              uR[1] * persp * squashY * esx,
              vR[0] * persp * lid * squashX * esy,
              vR[1] * persp * lid * squashY * esy,
            ] as [number, number, number, number],
          };
        }) as [EyeFrame, EyeFrame];

        const blushAmt = clamp(this.blush.x, 0, 1);
        const blushes: BlushFrame[] = blushAmt > 0.01
          ? [0, 1].map((side) => {
              const sign = side === 0 ? -1 : 1, lon = sign * 0.55 + gLon * 0.25, lat = 0.46 + gLat * 0.35;
              const clat = Math.cos(lat), slat = Math.sin(lat), clon = Math.cos(lon), slon = Math.sin(lon);
              const ux = clat * slon, uy = slat, uz = clat * clon;
              const pR = applyMat(m, ux * Rx, 8 + uy * Ry, uz * Rz);
              const nR = applyMat(m, ux, uy, uz);
              const uR = applyMat(m, clon, 0, -slon);
              const vR = applyMat(m, -slat * slon, clat, -slat * clon);
              const persp = CAM_D / (CAM_D - pR[2]), facing = nR[2];
              return {
                visible: facing > 0.05,
                opacity: smoothstep((facing - 0.05) / 0.25) * blushAmt * 0.72,
                x: CX + pR[0] * persp,
                y: CY + pR[1] * persp,
                mat: [
                  uR[0] * persp * squashX,
                  uR[1] * persp * squashY,
                  vR[0] * persp * squashX,
                  vR[1] * persp * squashY,
                ] as [number, number, number, number],
              };
            })
          : [];

        const allCubes = this.buildVoxels();
        const backCubes: VoxelCubeFrame[] = [];
        const frontCubes: VoxelCubeFrame[] = [];
        for (let i = 0; i < allCubes.length; i++) {
          const c = allCubes[i]!;
          if (c.z < -6) backCubes.push(c);
          else frontCubes.push(c);
        }

        return {
          tx: this.tx.x,
          ty: this.ty.x,
          silPath,
          eyes,
          blushes,
          thinkDots: [],
          ribbons: [],
          backCubes,
          frontCubes,
          paletteId: this.palette,
          cutoutWidth,
        };
      }
    }
