/**
     * Purrcept 3D Volumetric Minimal Cat Head Engine (TypeScript strict)
     * Exact projected 3D ellipsoid + tapered 3D ear capsules blended via C2 cubic smooth-min SDF.
     * 6 parametric variants sharing the same minimal pure-fill family: classic, fold, ahoge, round, flop, lynx.
     */

    export type MascotVariant = "classic" | "fold" | "ahoge" | "round" | "flop" | "lynx";

    export type CatMood =
      | "idle"
      | "thinking"
      | "humming"
      | "loading"
      | "listening"
      | "done"
      | "resting";

    export type EyeKey = "calm" | "focused" | "happy" | "sleep" | "curious" | "inspect" | "shy" | "pensive";

    export interface VariantMeta {
      readonly id: MascotVariant;
      readonly name: string;
      readonly note: string;
    }

    export const CAT_VARIANTS: readonly VariantMeta[] = [
      { id: "classic", name: "经典立耳", note: "原定案圆角立耳 · 平衡灵动" },
      { id: "fold", name: "软乎折耳", note: "贴头圆润双折耳 · 团子感" },
      { id: "ahoge", name: "呆毛小耳", note: "俏皮立耳配头顶斜挑呆毛" },
      { id: "round", name: "团子圆耳", note: "兔狲风短厚圆耳 · 软萌饱满" },
      { id: "flop", name: "一立一折", note: "左立右折不对称 · 古灵精怪" },
      { id: "lynx", name: "蓬蓬大耳", note: "高挑大耳带微绒簇毛与软颊毛" },
    ];

    export function normalizeVariant(value: unknown): MascotVariant {
      if (typeof value === "string" && CAT_VARIANTS.some((v) => v.id === value)) {
        return value as MascotVariant;
      }
      return "classic";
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

    interface Spring { x: number; v: number; t: number; }
    interface EarCapsule { a: [number, number, number]; ra: number; b: [number, number, number]; rb: number; k?: number; }
    interface CatModel { headCenter: [number, number, number]; headRadii: [number, number, number]; ears: EarCapsule[]; blendK: number; eyeScale: [number, number]; }
    export interface EyeFrame { path: string; visible: boolean; opacity: number; x: number; y: number; mat: [number, number, number, number]; }
    export interface BlushFrame { visible: boolean; opacity: number; x: number; y: number; mat: [number, number, number, number]; }
    export interface ThinkDotFrame { x: number; y: number; r: number; opacity: number; }
    export interface RibbonFrame { front: string; back: string; opacity: number; }
    export interface CatRenderFrame {
      tx: number; ty: number; silPath: string;
      eyes: [EyeFrame, EyeFrame]; blushes: BlushFrame[];
      thinkDots: ThinkDotFrame[]; ribbons: RibbonFrame[]; cutoutWidth: number;
    }

    const CX = 150, CY = 150, STEP_DT = 1 / 120, N_RING = 128, N_EYE = 24;
    const clamp = (v: number, a: number, b: number): number => Math.min(b, Math.max(a, v));
    const lerp = (a: number, b: number, t: number): number => a + (b - a) * t;
    const smoothstep = (t: number): number => { const c = clamp(t, 0, 1); return c * c * (3 - 2 * c); };
    const makeSpring = (val: number): Spring => ({ x: val, v: 0, t: val });
    function stepSpring(s: Spring, omega: number, zeta: number, dt: number): void {
      const f = -2 * zeta * omega * s.v - omega * omega * (s.x - s.t);
      s.v += f * dt; s.x += s.v * dt;
      if (!Number.isFinite(s.x) || !Number.isFinite(s.v)) { s.x = s.t; s.v = 0; }
    }
    type Mat3 = [number, number, number, number, number, number, number, number, number];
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
      return [m[0] * x + m[1] * y + m[2] * z, m[3] * x + m[4] * y + m[5] * z, m[6] * x + m[7] * y + m[8] * z];
    }

    const RAY_COS = new Float64Array(N_RING);
    const RAY_SIN = new Float64Array(N_RING);
    for (let i = 0; i < N_RING; i++) {
      const a = (i / N_RING) * Math.PI * 2;
      RAY_COS[i] = Math.cos(a); RAY_SIN[i] = Math.sin(a);
    }

    function sminCubic(a: number, b: number, k: number): number {
      const h = Math.max(k - Math.abs(a - b), 0) / k;
      return Math.min(a, b) - h * h * h * k * (1 / 6);
    }
    function sdTaperedCapsule(px: number, py: number, ax: number, ay: number, ra: number, bx: number, by: number, rb: number): number {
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

    function buildCatModel(earLPerk: number, earRPerk: number, earBack: number, earSplay: number, variantId: MascotVariant): CatModel {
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
            { a: [-2, -35, 3], ra: 11.0, b: [7 + sway * 0.5, -59, 6], rb: 7.4, k: 8.2 },
            { a: [7 + sway * 0.5, -58, 6], ra: 7.0, b: [20 + sway, -74 - (earLPerk + earRPerk) * 2.4, 8], rb: 4.0, k: 6.0 },
          ],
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

    function computeSilhouette(model: CatModel, m: Mat3, squashX: number, squashY: number): [number, number][] {
      const camD = 500, hc = model.headCenter, hr = model.headRadii;
      const hcx0 = m[0] * hc[0] + m[1] * hc[1] + m[2] * hc[2];
      const hcy0 = m[3] * hc[0] + m[4] * hc[1] + m[5] * hc[2];
      const hcz0 = m[6] * hc[0] + m[7] * hc[1] + m[8] * hc[2];
      const hPersp = camD / (camD - hcz0), hcx = hcx0 * hPersp * squashX, hcy = hcy0 * hPersp * squashY;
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
        const pa = camD / (camD - az0);
        const bx0 = m[0] * ear.b[0] + m[1] * ear.b[1] + m[2] * ear.b[2];
        const by0 = m[3] * ear.b[0] + m[4] * ear.b[1] + m[5] * ear.b[2];
        const bz0 = m[6] * ear.b[0] + m[7] * ear.b[1] + m[8] * ear.b[2];
        const pb = camD / (camD - bz0);
        return { ax: ax0 * pa * squashX, ay: ay0 * pa * squashY, ra: ear.ra * pa * sAvg, bx: bx0 * pb * squashX, by: by0 * pb * squashY, rb: ear.rb * pb * sAvg, k: (ear.k ?? model.blendK) * sAvg };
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

    type EyePoly = [number, number][];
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
      shy: [makeSquintEye(8.8, 7.4, -1.3), makeSquintEye(8.8, 7.4, 1.3)],
      pensive: [makeSquintEye(9.8, 5.7, -1.3), makeSquintEye(9.8, 7.2, 0.65)],
    };
    const MOOD_EYE: Record<CatMood, EyeKey> = {
      idle: "calm", thinking: "focused", humming: "happy", loading: "focused",
      listening: "curious", done: "happy", resting: "sleep",
    };

    interface OrbitSample { x: number; y: number; z: number; scale: number; }
    function buildSplitRibbon(samples: readonly OrbitSample[], maxHalfW: number): { front: string; back: string } {
      const n = samples.length;
      if (n < 2) return { front: "", back: "" };
      const leftPts: [number, number][] = [], rightPts: [number, number][] = [];
      for (let i = 0; i < n; i++) {
        const p = samples[i]!, prev = samples[Math.max(0, i - 1)]!, next = samples[Math.min(n - 1, i + 1)]!;
        const tx = next.x - prev.x, ty = next.y - prev.y, len = Math.hypot(tx, ty) || 1;
        const nx = -ty / len, ny = tx / len, w = maxHalfW * Math.sin((i / (n - 1)) * Math.PI) * p.scale;
        leftPts.push([p.x + nx * w, p.y + ny * w]); rightPts.push([p.x - nx * w, p.y - ny * w]);
      }
      const toPath = (indices: number[]): string => {
        if (indices.length < 2) return "";
        let d = `M${leftPts[indices[0]!]![0].toFixed(1)} ${leftPts[indices[0]!]![1].toFixed(1)}`;
        for (let k = 1; k < indices.length; k++) d += `L${leftPts[indices[k]!]![0].toFixed(1)} ${leftPts[indices[k]!]![1].toFixed(1)}`;
        for (let k = indices.length - 1; k >= 0; k--) d += `L${rightPts[indices[k]!]![0].toFixed(1)} ${rightPts[indices[k]!]![1].toFixed(1)}`;
        return d + "Z";
      };
      const frontIdx: number[] = [], backIdx: number[] = [];
      for (let i = 0; i < n; i++) { if (samples[i]!.z >= 0) frontIdx.push(i); else backIdx.push(i); }
      return { front: toPath(frontIdx), back: toPath(backIdx) };
    }

    export class VolumetricCatEngine {
      mood: CatMood = "idle";
      variant: MascotVariant = "classic";
      hostPose: HostPose | null = null;
      reduceMotion = false;
      time = 0;
      yaw = makeSpring(0); pitch = makeSpring(0); roll = makeSpring(0);
      tx = makeSpring(0); ty = makeSpring(0); squash = makeSpring(1);
      gazeX = makeSpring(0); gazeY = makeSpring(0); blink = makeSpring(1);
      eyeMorph = makeSpring(1); earL = makeSpring(0); earR = makeSpring(0);
      earBack = makeSpring(0); earSplay = makeSpring(0); spinTurn = makeSpring(0);
      blush = makeSpring(0); wLoad = makeSpring(0); wThink = makeSpring(0);
      orbitAngle = 0.4;
      private eyeFromPts: [EyePoly, EyePoly] = EYE_SHAPES.calm;
      private eyeToKey: EyeKey = "calm";
      private pointer = { active: false, x: 0, y: 0, sx: 0, sy: 0 };
      private drag = { active: false, yaw: 0, pitch: 0 };
      private nextBlinkAt = 2.8;
      private blinkPhase = -1;

      setVariant(next: MascotVariant): void { this.variant = normalizeVariant(next); }
      setReduceMotion(flag: boolean): void { this.reduceMotion = flag; if (flag) { this.spinTurn.x = this.spinTurn.t = this.spinTurn.v = 0; } }
      setHostPose(pose: HostPose | null): void { this.hostPose = pose; this.transitionEyes(pose?.eyeKey ?? MOOD_EYE[this.mood]); }
      setMood(next: CatMood, immediate = false): void {
        const changed = this.mood !== next;
        this.mood = next;
        this.transitionEyes(this.hostPose?.eyeKey && next === "idle" ? this.hostPose.eyeKey : MOOD_EYE[next], immediate);
        this.wLoad.t = next === "loading" ? 1 : 0;
        this.wThink.t = next === "thinking" ? 1 : 0;
        if (changed && !immediate && !this.reduceMotion) {
          if (next === "done") this.triggerSpin(1, 1);
          else if (next === "thinking") this.nudge(0.24, -0.14, 1.8);
          else if (next === "listening") this.nudge(0, -0.16, 2.4);
        }
        if (immediate) { this.wLoad.x = this.wLoad.t; this.wLoad.v = 0; this.wThink.x = this.wThink.t; this.wThink.v = 0; }
      }
      setPointer(nx: number, ny: number, active: boolean): void { this.pointer.active = active; this.pointer.x = clamp(nx, -1, 1); this.pointer.y = clamp(ny, -1, 1); }
      setDrag(active: boolean, yawRad: number, pitchRad: number): void {
        this.drag.active = active;
        if (active) { this.drag.yaw = clamp(yawRad, -Math.PI, Math.PI); this.drag.pitch = clamp(pitchRad, -0.75, 0.75); }
      }
      nudge(dyaw = 0, dpitch = 0, earKick = 2.0): void { if (this.reduceMotion) return; this.yaw.v += dyaw; this.pitch.v += dpitch; this.earL.v += earKick; this.earR.v += earKick * 0.85; }
      triggerSpin(dir = 1, turns = 1): void {
        if (this.reduceMotion) return;
        const delta = Math.PI * 2 * turns * (dir >= 0 ? 1 : -1);
        this.spinTurn.t = Math.round(this.spinTurn.t / (Math.PI * 2)) * (Math.PI * 2) + delta;
        this.squash.v += 1.9; this.ty.v -= 22; this.earBack.v += 2.2;
      }
      poke(): void { this.triggerSpin(1, 1); }
      /** 休眠后沿用运动中的眨眼曲线，无需持续计算空闲帧。 */
      blinkOnce(): void {
        if (!this.reduceMotion && this.eyeToKey !== "sleep" && this.eyeToKey !== "happy") {
          this.blinkPhase = 0;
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
        this.eyeFromPts = this.currentEyePolys(); this.eyeToKey = nextKey;
        if (immediate || this.reduceMotion) { this.eyeMorph.x = this.eyeMorph.t = 1; this.eyeMorph.v = 0; }
        else { this.eyeMorph.x = 0; this.eyeMorph.v = 0; this.eyeMorph.t = 1; }
      }
      isActive(): boolean {
        if (this.mood === "loading" || this.mood === "thinking" || this.drag.active) return true;
        const springs = [this.yaw, this.pitch, this.roll, this.tx, this.ty, this.squash, this.gazeX, this.gazeY, this.blink, this.eyeMorph, this.earL, this.earR, this.earBack, this.earSplay, this.spinTurn, this.blush, this.wLoad, this.wThink];
        return springs.some((s) => Math.abs(s.x - s.t) > 0.008 || Math.abs(s.v) > 0.015);
      }
      step(dtTotal: number): void {
        const dtClamped = Math.min(dtTotal, 0.06), steps = Math.max(1, Math.ceil(dtClamped / STEP_DT)), dt = dtClamped / steps;
        for (let s = 0; s < steps; s++) {
          this.time += dt;
          const pLerp = 1 - Math.exp(-10 * dt);
          this.pointer.sx += ((this.pointer.active ? this.pointer.x : 0) - this.pointer.sx) * pLerp;
          this.pointer.sy += ((this.pointer.active ? this.pointer.y : 0) - this.pointer.sy) * pLerp;
          if (this.mood === "loading") this.orbitAngle += 3.9 * dt;
          if (!this.reduceMotion && this.mood !== "resting" && this.eyeToKey !== "happy" && this.eyeToKey !== "sleep") {
            if (this.blinkPhase >= 0) {
              this.blinkPhase += dt * 7.8;
              if (this.blinkPhase >= 1) { this.blinkPhase = -1; this.blink.t = 1; this.nextBlinkAt = this.time + 3.2 + ((this.time * 1.73) % 2.6); }
              else this.blink.t = 1 - Math.sin(this.blinkPhase * Math.PI) * 0.94;
            } else if (this.time >= this.nextBlinkAt) this.blinkPhase = 0;
          } else { this.blinkPhase = -1; this.blink.t = 1; }

          const hp = this.hostPose;
          let tYaw = 0, tPitch = 0, tRoll = 0, tTy = 0, tGazeX = 0, tGazeY = 0;
          let tEarL = 0, tEarR = 0, tEarBack = 0, tEarSplay = 0, tBlush = hp?.blush ?? 0;
          if (this.drag.active) { tYaw = this.drag.yaw; tPitch = this.drag.pitch; tGazeX = clamp(this.drag.yaw * 0.3, -0.4, 0.4); }
          else if (this.mood === "resting") { tYaw = 0.08; tPitch = 0.22; tRoll = 0.08; tTy = 6; tEarBack = 0.42; tEarSplay = 0.42; tBlush = 0.16; }
          else if (this.mood === "thinking") { tYaw = -0.22; tPitch = -0.1; tRoll = -0.14; tGazeX = -0.24; tGazeY = -0.24; tEarL = 0.3; tEarR = -0.1; }
          else if (this.mood === "loading") { tYaw = Math.sin(this.time * 2.1) * 0.22; tPitch = -0.04; tRoll = Math.sin(this.time * 2.1) * 0.08; tEarL = 0.36; tEarR = 0.36; }
          else if (this.mood === "listening") { tYaw = this.pointer.sx * 0.32; tPitch = 0.12 + this.pointer.sy * 0.14; tGazeX = this.pointer.sx * 0.32; tGazeY = 0.22; tEarL = 0.65; tEarR = 0.65; }
          else {
            const ps = hp?.pointerScale ?? 0.52;
            tYaw = (hp?.yaw ?? 0) + this.pointer.sx * 0.44 * ps;
            tPitch = (hp?.pitch ?? 0) + this.pointer.sy * 0.26 * ps;
            tRoll = (hp?.roll ?? 0) + this.pointer.sx * 0.08 * ps;
            tGazeX = (hp?.gazeX ?? 0) + this.pointer.sx * 0.42 * ps;
            tGazeY = (hp?.gazeY ?? 0) + this.pointer.sy * 0.32 * ps;
            // 耳朵先于头部偏向关注点，页面保留各自的耳位基线。
            tEarL = (hp?.earL ?? 0.12) - (this.pointer.sx * 0.28 + this.pointer.sy * 0.2) * ps;
            tEarR = (hp?.earR ?? 0.12) + (this.pointer.sx * 0.28 - this.pointer.sy * 0.2) * ps;
            tEarBack = hp?.earBack ?? 0;
            tEarSplay = hp?.earSplay ?? 0;
          }
          this.yaw.t = tYaw; this.pitch.t = tPitch; this.roll.t = tRoll; this.ty.t = tTy; this.squash.t = 1;
          this.gazeX.t = clamp(tGazeX, -0.65, 0.65); this.gazeY.t = clamp(tGazeY, -0.55, 0.55);
          this.earL.t = tEarL; this.earR.t = tEarR; this.earBack.t = tEarBack; this.earSplay.t = tEarSplay; this.blush.t = tBlush;
          if (this.reduceMotion) {
            for (const sp of [this.yaw, this.pitch, this.roll, this.tx, this.ty, this.squash, this.gazeX, this.gazeY, this.blink, this.eyeMorph, this.earL, this.earR, this.earBack, this.earSplay, this.spinTurn, this.blush, this.wLoad, this.wThink]) {
              sp.x = sp.t; sp.v = 0;
            }
          } else {
            stepSpring(this.yaw, 9.2, 0.8, dt); stepSpring(this.pitch, 9.2, 0.82, dt); stepSpring(this.roll, 8.8, 0.84, dt);
            stepSpring(this.tx, 10.0, 0.88, dt); stepSpring(this.ty, 10.0, 0.86, dt); stepSpring(this.squash, 12.0, 0.78, dt);
            stepSpring(this.gazeX, 13.0, 0.9, dt); stepSpring(this.gazeY, 13.0, 0.9, dt); stepSpring(this.blink, 28.0, 0.96, dt);
            stepSpring(this.eyeMorph, 14.0, 0.92, dt); stepSpring(this.earL, 12.0, 0.76, dt); stepSpring(this.earR, 12.0, 0.76, dt);
            stepSpring(this.earBack, 10.5, 0.86, dt); stepSpring(this.earSplay, 10.5, 0.86, dt); stepSpring(this.spinTurn, 7.6, 0.88, dt);
            stepSpring(this.blush, 8.5, 0.94, dt); stepSpring(this.wLoad, 10.5, 0.94, dt); stepSpring(this.wThink, 10.5, 0.94, dt);
          }
        }
      }
      computeFrame(cutoutWidth = 0): CatRenderFrame {
        const totalYaw = this.yaw.x + this.spinTurn.x, pitch = this.pitch.x, roll = this.roll.x;
        const sq = clamp(this.squash.x, 0.82, 1.2), squashY = sq, squashX = 1 / Math.sqrt(sq);
        const m = rotMatrix(totalYaw, pitch, roll);
        const model = buildCatModel(this.earL.x, this.earR.x, this.earBack.x, this.earSplay.x, this.variant);
        const silPath = closedCatmullPath(computeSilhouette(model, m, squashX, squashY));
        const eyePolys = this.currentEyePolys(), baseLon = 0.42, baseLat = 0.09;
        const gLon = clamp(this.gazeX.x, -0.65, 0.65) * 0.46, gLat = clamp(this.gazeY.x, -0.55, 0.55) * 0.36;
        const Rx = 58 * squashX, Ry = 50 * squashY, Rz = 56, camD = 500, [esx, esy] = model.eyeScale;
        const eyes = [0, 1].map((side) => {
          const sign = side === 0 ? -1 : 1, lon = sign * baseLon + gLon, lat = baseLat + gLat;
          const clat = Math.cos(lat), slat = Math.sin(lat), clon = Math.cos(lon), slon = Math.sin(lon);
          const ux = clat * slon, uy = slat, uz = clat * clon;
          const pR = applyMat(m, ux * Rx, 8 + uy * Ry, uz * Rz), nR = applyMat(m, ux, uy, uz);
          const uR = applyMat(m, clon, 0, -slon), vR = applyMat(m, -slat * slon, clat, -slat * clon);
          const persp = camD / (camD - pR[2]), facing = nR[2], lid = clamp(this.blink.x, 0.05, 1.15);
          return { path: closedCatmullPath(eyePolys[side]!), visible: facing > 0.03, opacity: smoothstep((facing - 0.03) / 0.22), x: CX + pR[0] * persp, y: CY + pR[1] * persp, mat: [uR[0] * persp * squashX * esx, uR[1] * persp * squashY * esx, vR[0] * persp * lid * squashX * esy, vR[1] * persp * lid * squashY * esy] as [number, number, number, number] };
        }) as [EyeFrame, EyeFrame];
        const blushAmt = clamp(this.blush.x, 0, 1);
        const blushes: BlushFrame[] = blushAmt > 0.01 ? [0, 1].map((side) => {
          // 腮红随面颊投影，低头读日记时也给眼睛留出独立的轮廓。
          const sign = side === 0 ? -1 : 1, lon = sign * 0.55 + gLon * 0.25, lat = 0.46 + gLat * 0.35;
          const clat = Math.cos(lat), slat = Math.sin(lat), clon = Math.cos(lon), slon = Math.sin(lon);
          const ux = clat * slon, uy = slat, uz = clat * clon;
          const pR = applyMat(m, ux * Rx, 8 + uy * Ry, uz * Rz), nR = applyMat(m, ux, uy, uz);
          const uR = applyMat(m, clon, 0, -slon), vR = applyMat(m, -slat * slon, clat, -slat * clon);
          const persp = camD / (camD - pR[2]), facing = nR[2];
          return { visible: facing > 0.05, opacity: smoothstep((facing - 0.05) / 0.25) * blushAmt * 0.72, x: CX + pR[0] * persp, y: CY + pR[1] * persp, mat: [uR[0] * persp * squashX, uR[1] * persp * squashY, vR[0] * persp * squashX, vR[1] * persp * squashY] };
        }) : [];
        const wThink = clamp(this.wThink.x, 0, 1), thinkDots: ThinkDotFrame[] = [];
        if (wThink > 0.01) {
          const s = smoothstep(wThink);
          for (let i = 0; i < 3; i++) {
            const phase = this.time * 3.1 - i * 0.72, bounce = this.reduceMotion ? 0 : Math.max(0, Math.sin(phase)) * 6.5;
            thinkDots.push({ x: CX + 44 + i * 18, y: CY - 64 - i * 9 - bounce, r: (3.4 + i * 1.1) * s, opacity: s * (0.55 + 0.45 * (this.reduceMotion ? 1 : 0.5 + 0.5 * Math.sin(phase))) });
          }
        }
        const wLoad = clamp(this.wLoad.x, 0, 1), ribbons: RibbonFrame[] = [];
        if (wLoad > 0.02) {
          const planeTilt = 0.34, planeRoll = -0.32 + roll * 0.4, orbitRad = 94;
          const projectOrbit = (theta: number, radOff: number, rollOff: number): OrbitSample => {
            const r = orbitRad + radOff, x0 = r * Math.sin(theta), y0 = -r * Math.cos(theta) * Math.sin(planeTilt), z0 = Math.cos(theta) * Math.cos(planeTilt);
            const cr = Math.cos(planeRoll + rollOff), sr = Math.sin(planeRoll + rollOff);
            const persp = camD / (camD - z0 * r * 0.6);
            return { x: CX + (x0 * cr - y0 * sr) * persp, y: CY + (x0 * sr + y0 * cr) * persp, z: z0, scale: (0.76 + 0.3 * clamp((z0 + 1) * 0.5, 0, 1)) * persp };
          };
          for (let i = 0; i < 2; i++) {
            const baseAng = this.orbitAngle + i * Math.PI, arcSpan = wLoad * (i === 0 ? 2.1 : 1.5), samples: OrbitSample[] = [];
            for (let s = 0; s < 22; s++) samples.push(projectOrbit(baseAng - arcSpan * (1 - s / 21), i === 0 ? 0 : -4, i === 0 ? 0 : 0.18));
            const split = buildSplitRibbon(samples, 5.2 * (0.45 + 0.55 * wLoad));
            ribbons.push({ front: split.front, back: split.back, opacity: clamp(wLoad * 1.1, 0, 1) * (i === 0 ? 1 : 0.8) });
          }
        }
        return { tx: this.tx.x, ty: this.ty.x, silPath, eyes, blushes, thinkDots, ribbons, cutoutWidth };
      }
    }
