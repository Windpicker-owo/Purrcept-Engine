/**
     * Purrcept 3D 像素粒子星流 VFX 引擎与双级 HDR 渲染器（TypeScript strict · 零外部依赖）
     * - 亚帧连续发射 3D 螺旋像素微粒（双色高光切面 + 3×3 像素十字星 + 尾端闪烁弥散）
     * - 可配置极纤细星轨气丝内芯（方案 B 默认开启；`withFilament: false` 一键切换纯粒子方案 A）
     * - 全状态统一 3D 像素粒子语言：干活双螺旋星流 / 琢磨 5×7 像素菱晶＋星环 / 竖耳听 6 列像素频谱柱 / 打盹像素 Z / 交互像素星花与点阵扩散环
     * - 半分辨率离屏 Canvas 双级 HDR Bloom（零雾玻璃，高光自然溢散，60fps 零 GC 抖动）
     */

    import type { CatMood, MascotPalette, PaletteMeta } from "./engine";

    export interface PixelVfxConfig {
      /** 是否在粒子星流中心嵌入 1.6px 极细星轨气丝芯（true = 方案 B 默认，false = 纯粒子方案 A）。 */
      withFilament: boolean;
      /** 粒子发射密度倍率（0.72 轻盈疏星 / 1.0 标准星流 / 1.38 炽密星河）。 */
      density: number;
      /** 轨道粒子软上限，防止高刷或连点造成过载。 */
      maxOrbitParticles: number;
      /** 自由惯性星尘软上限。 */
      maxFreeDust: number;
      /** 是否启用双级离屏 HDR Bloom。 */
      hdrBloom: boolean;
    }

    export const DEFAULT_PIXEL_VFX_CONFIG: PixelVfxConfig = {
      withFilament: true,
      density: 1.0,
      maxOrbitParticles: 340,
      maxFreeDust: 88,
      hdrBloom: true,
    };

    type Mat3 = [number, number, number, number, number, number, number, number, number];

    export interface PixelOrbitParticle {
      mP: Mat3;
      dir: number;
      lam: number;
      vLam: number;
      rad: number;
      radDrift: number;
      tubeR: number;
      tubeExpand: number;
      helix: number;
      helixVel: number;
      liftY: number;
      yOffset: number;
      life: number;
      maxLife: number;
      size0: number;
      hueShift: number;
      isCore: boolean;
      star: boolean;
      seed: number;
      tint: "sleep" | null;
      x: number;
      y: number;
      z: number;
    }

    export interface PixelFreeDust {
      x: number;
      y: number;
      z: number;
      vx: number;
      vy: number;
      vz: number;
      life: number;
      max: number;
      size: number;
      uHue: number;
      hot: number;
      star: boolean;
      seed: number;
      tint: "sleep" | null;
    }

    export interface PixelEmitter {
      id: number;
      primary: boolean;
      dir: number;
      lam: number;
      prevLam: number;
      tailLam: number;
      vel: number;
      follow: number;
      cruiseBias: number;
      tilt: number;
      roll: number;
      mP: Mat3;
      rad: number;
      radVel: number;
      yOffset: number;
      life: number;
      emitDur: number;
      retiring: boolean;
      hueShift: number;
      hueVel: number;
      emitRem: number;
    }

    export interface PixelRing {
      tilt: number;
      roll: number;
      r0: number;
      r1: number;
      yOff: number;
      life: number;
      max: number;
    }

    interface QueuedWave {
      at: number;
      primary: boolean;
      dir: number;
      startLam: number;
      tilt: number;
      roll: number;
      rad: number;
      yOffset: number;
      emitDur: number;
    }

    export interface PixelVfxSnapshot {
      readonly time: number;
      readonly mood: CatMood;
      readonly reduceMotion: boolean;
      readonly config: PixelVfxConfig;
      readonly wThink: number;
      readonly wListen: number;
      readonly wRest: number;
      readonly emitters: readonly PixelEmitter[];
      readonly particles: readonly PixelOrbitParticle[];
      readonly freeDust: readonly PixelFreeDust[];
      readonly rings: readonly PixelRing[];
      readonly barPeaks: readonly number[];
    }

    const CX = 150;
    const CY = 150;
    const CAM_D = 500;

    const clamp = (v: number, a: number, b: number): number => Math.min(b, Math.max(a, v));
    const lerp = (a: number, b: number, t: number): number => a + (b - a) * t;
    const rand = (a: number, b: number): number => a + Math.random() * (b - a);
    const sign = (): number => (Math.random() < 0.5 ? 1 : -1);
    const wrapHue = (h: number): number => ((h % 360) + 360) % 360;
    const smoothstep = (t: number): number => {
      const c = clamp(t, 0, 1);
      return c * c * (3 - 2 * c);
    };

    function rotMat(yaw: number, pitch: number, roll: number): Mat3 {
      const cy = Math.cos(yaw), sy = Math.sin(yaw);
      const cp = Math.cos(pitch), sp = Math.sin(pitch);
      const cz = Math.cos(roll), sz = Math.sin(roll);
      return [
        cz * cy + sz * sp * sy, -sz * cp, cz * sy - sz * sp * cy,
        sz * cy - cz * sp * sy,  cz * cp, sz * sy + cz * sp * cy,
        -cp * sy,               -sp,      cp * cy,
      ];
    }

    function applyM(m: Mat3, x: number, y: number, z: number): [number, number, number] {
      return [
        m[0] * x + m[1] * y + m[2] * z,
        m[3] * x + m[4] * y + m[5] * z,
        m[6] * x + m[7] * y + m[8] * z,
      ];
    }

    function proj(x: number, y: number, z: number): [number, number, number] {
      const p = CAM_D / Math.max(120, CAM_D - z);
      return [CX + x * p, CY + y * p, p];
    }

    function orbitPos3D(
      mP: Mat3,
      lam: number,
      rad: number,
      offR: number,
      offB: number,
      yOffset = 0,
    ): [number, number, number] {
      const s = Math.sin(lam);
      const c = Math.cos(lam);
      const p = applyM(mP, s * (rad + offR), -c * rad * 0.22 + offB, c * (rad + offR));
      p[1] += yOffset;
      return p;
    }

    const PIXEL_Z: readonly [number, number][] = [
      [-1, -1.5], [0, -1.5], [1, -1.5],
      [0.5, -0.5], [-0.5, 0.5],
      [-1, 1.5], [0, 1.5], [1, 1.5],
    ];

    /**
     * 独立 3D 像素粒子星流物理状态机，挂在 VolumetricCatEngine 内部同步推进。
     */
    export class PixelVfxSystem {
      config: PixelVfxConfig = { ...DEFAULT_PIXEL_VFX_CONFIG };

      emitters: PixelEmitter[] = [];
      particles: PixelOrbitParticle[] = [];
      freeDust: PixelFreeDust[] = [];
      rings: PixelRing[] = [];
      barPeaks: number[] = [0.2, 0.2, 0.2, 0.2, 0.2, 0.2];

      private spawnQ: QueuedWave[] = [];
      private seeding = false;
      private coolUntil = 0;
      private seq = 1;
      private prevSpin = 0;
      private spinVel = 0;
      private ovSpin = 0;
      private mood: CatMood = "idle";
      private moodAt = 0;
      private time = 0;
      private reduceMotion = false;

      setConfig(patch: Partial<PixelVfxConfig>): void {
        this.config = { ...this.config, ...patch };
      }

      setReduceMotion(flag: boolean): void {
        this.reduceMotion = flag;
        if (flag) {
          this.spawnQ = [];
          this.emitters = [];
          this.particles = [];
          this.freeDust = [];
          this.rings = [];
          this.seeding = false;
        }
      }

      setMood(next: CatMood, now: number, immediate = false): void {
        const changed = this.mood !== next;
        this.mood = next;
        if (!changed && !immediate) return;
        this.moodAt = now;
        this.seeding = false;
        this.coolUntil = now;
        this.spawnQ = [];
        for (const e of this.emitters) e.retiring = true;
        if (!this.reduceMotion) {
          if (next === "humming") this.spawnBurst(18, 0.9);
          else if (next === "done") {
            this.spawnBurst(24, 1.05);
            this.spawnRing(0.26, -0.22, 64, 128);
          }
          if (immediate && (next === "loading" || next === "humming" || next === "thinking")) {
            const dtWarm = 1 / 60;
            const steps = 42;
            let simT = now - steps * dtWarm;
            this.moodAt = simT;
            this.coolUntil = simT;
            for (let i = 0; i < steps; i++) {
              simT += dtWarm;
              this.step(dtWarm, simT, next, 0, false, 0, false);
            }
            this.time = now;
          }
        }
      }

      spawnRing(tilt: number, roll: number, r0 = 64, r1 = 124, yOff = 0): void {
        if (this.reduceMotion) return;
        if (this.rings.length >= 4) this.rings.shift();
        this.rings.push({ tilt, roll, r0, r1, yOff, life: 0, max: 0.58 });
      }

      spawnBurst(count = 20, power = 1.0): void {
        if (this.reduceMotion) return;
        for (let i = 0; i < count; i++) {
          if (this.freeDust.length >= this.config.maxFreeDust) break;
          const a = (i / count) * Math.PI * 2 + rand(-0.22, 0.22);
          const rad = rand(52, 72);
          const spd = rand(82, 168) * power;
          this.freeDust.push({
            x: Math.cos(a) * rad,
            y: Math.sin(a) * rad,
            z: rand(-26, 44),
            vx: Math.cos(a) * spd,
            vy: Math.sin(a) * spd - rand(12, 34),
            vz: rand(-22, 26),
            life: 0,
            max: rand(0.54, 1.02),
            size: rand(2.2, 4.3),
            uHue: rand(0, 0.72),
            hot: i % 3 === 0 ? 1.0 : 0.55,
            star: i % 5 === 0,
            seed: rand(0, 100),
            tint: null,
          });
        }
      }

      /** 即时触发螺旋像素星流涌动（用于点击、转身、切色环预览、眩晕等）。 */
      triggerSurge(count = 2, dirPref = 0, yOffset = 0, radOverride?: number): void {
        if (this.reduceMotion) return;
        const dir = dirPref !== 0 ? Math.sign(dirPref) : sign();
        const baseTilt = rand(0.24, 0.46);
        const baseRoll = rand(-0.52, 0.52);
        const startLam = this.prevSpin + rand(-0.4, 0.4);
        this.seeding = true;
        this.spawnEmitter({
          at: this.time,
          primary: true,
          dir,
          startLam,
          tilt: baseTilt,
          roll: baseRoll,
          rad: radOverride ?? 95,
          yOffset,
          emitDur: rand(1.45, 1.95),
        });
        if (count >= 2) {
          this.spawnQ.push({
            at: this.time + rand(0.14, 0.24),
            primary: false,
            dir: -dir,
            startLam: startLam + 2.7,
            tilt: -baseTilt * 0.85,
            roll: baseRoll + rand(0.75, 1.1) * sign(),
            rad: (radOverride ?? 95) + 8,
            yOffset,
            emitDur: rand(1.2, 1.65),
          });
        }
      }

      private queueWave(count: number, dir: number, startLam: number): void {
        const baseTilt = rand(0.24, 0.48);
        const baseRoll = rand(-0.56, 0.56);
        this.spawnQ.push({
          at: this.time,
          primary: true,
          dir,
          startLam,
          tilt: baseTilt,
          roll: baseRoll,
          rad: 95,
          yOffset: 0,
          emitDur: rand(2.1, 2.8),
        });
        if (count >= 2) {
          this.spawnQ.push({
            at: this.time + rand(0.18, 0.30),
            primary: false,
            dir: -dir,
            startLam: startLam + 2.75,
            tilt: -baseTilt * 0.85,
            roll: baseRoll + rand(0.75, 1.15) * sign(),
            rad: 103,
            yOffset: 0,
            emitDur: rand(1.7, 2.3),
          });
        }
      }

      private spawnEmitter(it: QueuedWave): void {
        while (this.emitters.length >= 4) {
          this.emitters.shift();
        }
        const initSpeed = Math.max(2.2, Math.abs(this.spinVel) * (it.primary ? 0.88 : 0.76));
        this.emitters.push({
          id: this.seq++,
          primary: it.primary,
          dir: it.dir,
          lam: it.startLam,
          prevLam: it.startLam,
          tailLam: it.startLam,
          vel: initSpeed + (it.primary ? rand(0.75, 1.05) : rand(0.90, 1.20)),
          follow: it.primary ? 0.90 : 0.78,
          cruiseBias: it.primary ? rand(0.75, 1.05) : rand(0.95, 1.25),
          tilt: it.tilt,
          roll: it.roll,
          mP: rotMat(0, it.tilt, it.roll),
          rad: it.rad,
          radVel: it.primary ? 1.5 : 2.0,
          yOffset: it.yOffset,
          life: 0,
          emitDur: it.emitDur,
          retiring: false,
          hueShift: it.primary ? rand(-8, 8) : rand(16, 30) * sign(),
          hueVel: rand(8, 15) * sign(),
          emitRem: 0,
        });
      }

      isActive(): boolean {
        return (
          this.emitters.length > 0 ||
          this.particles.length > 0 ||
          this.freeDust.length > 0 ||
          this.rings.length > 0 ||
          this.spawnQ.length > 0
        );
      }

      step(
        dt: number,
        now: number,
        mood: CatMood,
        turnAngle: number,
        dragActive: boolean,
        yawX: number,
        dizzyActive: boolean,
      ): void {
        this.time = now;
        if (this.mood !== mood) this.setMood(mood, now);
        if (this.reduceMotion) return;

        const t = now;
        const dtMood = Math.max(0, t - this.moodAt);
        const sustain = mood === "loading" || mood === "humming";

        if (sustain) {
          const cruise = mood === "loading" ? 2.65 : 1.55;
          const k2 = (u: number): number => {
            const c = clamp(u, 0, 1);
            return c < 0.5 ? 4 * c * c * c : 1 - Math.pow(-2 * c + 2, 3) / 2;
          };
          const omega =
            dtMood < 0.45
              ? 6.4 * k2(dtMood / 0.45)
              : dtMood < 1.2
                ? 6.4 + (cruise - 6.4) * k2((dtMood - 0.45) / 0.75)
                : cruise + 0.34 * Math.sin(dtMood * 0.7);
          this.ovSpin += omega * dt;
        }

        const totalSpin = turnAngle + (dragActive ? yawX * 2.2 : 0) + (sustain ? this.ovSpin : 0);
        let dSpin = totalSpin - this.prevSpin;
        if (!Number.isFinite(dSpin) || Math.abs(dSpin) > 1.5) dSpin = 0;
        this.prevSpin = totalSpin;
        this.spinVel = dt > 0 ? dSpin / dt : 0;

        const absV = Math.abs(this.spinVel);

        if (dizzyActive && this.emitters.length === 0 && this.spawnQ.length === 0) {
          this.triggerSurge(1, 1, -60, 72);
        }

        if (absV >= 3.8 && !this.seeding && this.spawnQ.length === 0) {
          this.seeding = true;
          this.queueWave(2, Math.sign(this.spinVel) || 1, totalSpin);
        }

        if (sustain) {
          if (this.seeding && this.spawnQ.length === 0 && this.emitters.length === 0 && this.particles.length < 18) {
            this.seeding = false;
            this.coolUntil = t + (mood === "loading" ? rand(0.42, 0.75) : rand(0.85, 1.3));
          }
          if (!this.seeding && t >= this.coolUntil) {
            this.seeding = true;
            this.queueWave(mood === "loading" ? 2 : 1, sign(), totalSpin);
          }
        } else if (mood === "thinking") {
          if (this.seeding && this.spawnQ.length === 0 && this.emitters.length === 0 && this.particles.length < 10) {
            this.seeding = false;
            this.coolUntil = t + rand(0.9, 1.5);
          }
          if (!this.seeding && t >= this.coolUntil) {
            this.seeding = true;
            this.queueWave(1, 1, t * 1.45);
          }
        } else if (this.seeding && this.spawnQ.length === 0 && this.emitters.length === 0) {
          this.seeding = false;
        }

        while (this.spawnQ.length > 0 && t >= this.spawnQ[0]!.at) {
          this.spawnEmitter(this.spawnQ.shift()!);
        }

        const activeSpin = absV >= 0.9 || sustain || mood === "thinking" || dizzyActive;
        const dens = clamp(this.config.density, 0.4, 2.0);
        const nextEmitters: PixelEmitter[] = [];

        for (let idx = 0; idx < this.emitters.length; idx++) {
          const e = this.emitters[idx]!;
          e.life += dt;
          if ((!activeSpin && e.life > 0.55) || e.life >= e.emitDur) e.retiring = true;

          const targetV = e.retiring
                ? 0
                : mood === "thinking"
                  ? 1.8
                  : Math.abs(this.spinVel) * e.follow + e.cruiseBias;
              e.vel += (targetV - e.vel) * (1 - Math.exp(-(e.retiring ? 8.5 : 5.8) * dt));
              e.prevLam = e.lam;
              e.lam += e.dir * e.vel * dt;
              e.rad = Math.min(165, e.rad + (e.retiring ? e.radVel * 1.2 : e.radVel) * dt);

              let curArc = (e.lam - e.tailLam) * e.dir;
              if (e.retiring) {
                // 退役时尾部严格快于头部收拢，确保 0.45s 内必归零回收，杜绝永生僵尸发射器
                const nextArc = Math.max(0, curArc - Math.max(2.6, curArc * 6.5) * dt);
                e.tailLam = e.lam - e.dir * nextArc;
                curArc = nextArc;
              } else {
                const desiredArc = (e.primary ? 1.18 : 0.86) * clamp(e.vel / 2.8, 0.8, 1.35);
                const targetTail = e.lam - e.dir * desiredArc;
                e.tailLam += (targetTail - e.tailLam) * (1 - Math.exp(-4.2 * dt));
                curArc = (e.lam - e.tailLam) * e.dir;
                if (curArc < 0) {
                  e.tailLam = e.lam;
                  curArc = 0;
                }
              }

          if (!e.retiring && this.particles.length < this.config.maxOrbitParticles) {
            const dArc = Math.abs(e.lam - e.prevLam);
            const ratePerRad = (e.primary ? 58 : 30) * dens * (mood === "thinking" ? 0.55 : 1.0);
            const exactCount = dArc * ratePerRad + e.emitRem;
            const count = Math.floor(exactCount);
            e.emitRem = exactCount - count;
            const hShift = e.hueShift + e.hueVel * e.life * 0.25;

            for (let k = 0; k < count; k++) {
              if (this.particles.length >= this.config.maxOrbitParticles) break;
              const frac = (k + Math.random()) / Math.max(1, count);
              const sLam = lerp(e.prevLam, e.lam, frac);
              const isCore = Math.random() < 0.66;
              const tubeR0 = isCore
                ? Math.pow(Math.random(), 2.0) * (e.primary ? 2.4 : 1.7)
                : rand(2.0, e.primary ? 5.6 : 3.8);
              const maxLife = isCore ? rand(0.54, 0.88) : rand(0.66, 1.18);
              const pos0 = orbitPos3D(e.mP, sLam, e.rad, 0, 0, e.yOffset);

              this.particles.push({
                mP: e.mP,
                dir: e.dir,
                lam: sLam,
                vLam: e.vel * (isCore ? rand(0.36, 0.54) : rand(0.20, 0.40)),
                rad: e.rad + rand(-1.0, 1.0),
                radDrift: isCore ? rand(1.5, 6.5) : rand(6.5, 16.5),
                tubeR: tubeR0,
                tubeExpand: isCore ? rand(2.2, 6.2) : rand(7.0, 14.5),
                helix: rand(0, Math.PI * 2),
                helixVel: rand(2.4, 5.0) * sign(),
                liftY: isCore ? rand(-3, 3) : rand(-11, 5),
                yOffset: e.yOffset,
                life: (1 - frac) * dt,
                maxLife,
                size0: e.primary
                  ? isCore
                    ? rand(2.9, 4.9)
                    : rand(1.8, 3.3)
                  : isCore
                    ? rand(2.2, 3.8)
                    : rand(1.5, 2.6),
                hueShift: hShift + rand(-8, 8),
                isCore,
                star: !isCore && Math.random() < 0.14,
                seed: rand(0, 100),
                tint: null,
                x: pos0[0],
                y: pos0[1],
                z: pos0[2],
              });
            }
          }

          if (!e.retiring || (curArc > 0.04 && e.life < e.emitDur + 0.95)) nextEmitters.push(e);
        }
        this.emitters = nextEmitters;

        const nextP: PixelOrbitParticle[] = [];
        for (let i = 0; i < this.particles.length; i++) {
          const p = this.particles[i]!;
          p.life += dt;
          if (p.life >= p.maxLife) continue;
          const u = p.life / p.maxLife;
          const drag = Math.pow(1 - u * 0.55, 1.2);
          p.lam += p.dir * p.vLam * drag * dt;
          p.rad = Math.min(195, p.rad + p.radDrift * (0.35 + u * 1.1) * dt);
          p.tubeR += p.tubeExpand * (0.25 + u * 1.2) * dt;
          p.helix += p.helixVel * dt;

          const offR = Math.cos(p.helix) * p.tubeR;
          const offB = Math.sin(p.helix) * p.tubeR + p.liftY * u * u;
          const pos = orbitPos3D(p.mP, p.lam, p.rad, offR, offB, p.yOffset);
          p.x = pos[0];
          p.y = pos[1];
          p.z = pos[2];
          nextP.push(p);
        }
        this.particles = nextP;

        if (mood === "thinking" && this.freeDust.length < 28 && Math.random() < dt * 11 * dens) {
          const a = rand(0, Math.PI * 2);
          const r = rand(4, 18);
          this.freeDust.push({
            x: 82 + Math.cos(a) * r,
            y: -48 + Math.sin(a) * r * 0.5,
            z: 24 + Math.sin(a) * r * 0.6,
            vx: Math.cos(a) * rand(4, 14),
            vy: -rand(16, 36),
            vz: rand(-6, 6),
            life: 0,
            max: rand(0.7, 1.35),
            size: rand(1.6, 3.2),
            uHue: rand(0, 0.55),
            hot: 0.85,
            star: Math.random() < 0.22,
            seed: rand(0, 100),
            tint: null,
          });
        }

        if (mood === "humming" && this.freeDust.length < 20 && Math.random() < dt * 8 * dens) {
          const a = rand(0, Math.PI * 2);
          const r = rand(72, 104);
          this.freeDust.push({
            x: Math.cos(a) * r,
            y: Math.sin(a) * r * 0.65,
            z: rand(-20, 42),
            vx: rand(-6, 6),
            vy: -rand(12, 26),
            vz: rand(-5, 5),
            life: 0,
            max: rand(0.9, 1.5),
            size: rand(1.6, 3.0),
            uHue: rand(0, 0.8),
            hot: 0.72,
            star: Math.random() < 0.25,
            seed: rand(0, 100),
            tint: null,
          });
        }

        if (mood === "listening") {
          const env = 0.45 + 0.28 * Math.sin(t * 2.1) * Math.sin(t * 3.4) + 0.27 * Math.sin(t * 1.3 + 1.7);
          for (let i = 0; i < 6; i++) {
            const side = i < 3 ? -1 : 1;
            const col = i % 3;
            const w = clamp(
              env * (0.55 + 0.45 * Math.sin(t * 7.2 - col * 1.1 + (side > 0 ? 0.6 : 0))),
              0.12,
              1,
            );
            const curPeak = this.barPeaks[i] ?? 0.2;
            this.barPeaks[i] = w >= curPeak ? w : Math.max(w, curPeak - dt * 0.85);
            if (w > 0.65 && Math.random() < dt * 4.5 && this.freeDust.length < 36) {
              const x = side * (88 + col * 11.5);
              const z = 18 - col * 10;
              const topY = 24 - (1 + Math.round(w * (8 - col))) * 5.6;
              this.freeDust.push({
                x: x + rand(-2, 2),
                y: topY,
                z,
                vx: side * rand(4, 12),
                vy: -rand(16, 32),
                vz: rand(-4, 4),
                life: 0,
                max: rand(0.45, 0.85),
                size: rand(1.9, 3.2),
                uHue: col * 0.3,
                hot: 0.85,
                star: false,
                seed: rand(0, 100),
                tint: null,
              });
            }
          }
        }

        const damp = Math.pow(0.955, dt * 60);
        const nextDust: PixelFreeDust[] = [];
        for (let i = 0; i < this.freeDust.length; i++) {
          const p = this.freeDust[i]!;
          p.life += dt;
          if (p.life >= p.max) continue;
          p.x += p.vx * dt;
          p.y += p.vy * dt;
          p.z += p.vz * dt;
          p.vx *= damp;
          p.vy *= damp;
          p.vz *= damp;
          nextDust.push(p);
        }
        this.freeDust = nextDust;

        const nextRings: PixelRing[] = [];
        for (let i = 0; i < this.rings.length; i++) {
          const r = this.rings[i]!;
          r.life += dt;
          if (r.life < r.max) nextRings.push(r);
        }
        this.rings = nextRings;
      }

      snapshot(wThink: number, wListen: number, wRest: number): PixelVfxSnapshot {
        return {
          time: this.time,
          mood: this.mood,
          reduceMotion: this.reduceMotion,
          config: this.config,
          wThink,
          wListen,
          wRest,
          emitters: this.emitters,
          particles: this.particles,
          freeDust: this.freeDust,
          rings: this.rings,
          barPeaks: this.barPeaks,
        };
      }
    }

    /* ==================== 双级 HDR 3D 像素粒子渲染管线 ==================== */

    interface HslColor {
      h: number;
      s: number;
      l: number;
    }

    const BLOOM_HEX: Record<MascotPalette, { dark: string; light: string }> = {
      cobalt: { dark: "#4cd6ff", light: "#2563eb" },
      dusk: { dark: "#be84ff", light: "#7c3aed" },
      coral: { dark: "#ffa44e", light: "#ea580c" },
      glacial: { dark: "#4cf8d4", light: "#0d9488" },
      ember: { dark: "#ff8a42", light: "#ea580c" },
    };

    function palHSL(pal: PaletteMeta, u: number, dark: boolean, hueShift = 0, tint?: "sleep" | null): HslColor {
      const tu = clamp(u, 0, 1);
      if (tint === "sleep") {
        return {
          h: lerp(212, 246, tu),
          s: dark ? 56 : 54,
          l: dark ? lerp(76, 52, tu) : lerp(46, 36, tu),
        };
      }
      if (pal.emberMode && tu > 0.34) {
        const k = (tu - 0.34) / 0.66;
        return {
          h: dark ? 36 : 222,
          s: dark ? 16 : 12,
          l: dark ? lerp(78, 38, k) : lerp(28, 48, k),
        };
      }
      const h = wrapHue(lerp(pal.h0, pal.h1, tu) + hueShift);
      const s = dark ? Math.min(94, pal.satDark + 6) : Math.min(92, pal.satLight + 6);
      const baseL = dark ? pal.litDark : pal.litLight;
      const lCurve =
        tu < 0.2
          ? lerp(baseL + 16, baseL + 3, tu / 0.2)
          : lerp(baseL + 3, baseL - 16, (tu - 0.2) / 0.8);
      return { h, s, l: clamp(lCurve, 12, 96) };
    }

    function drawPixelGrain(
      ctx: CanvasRenderingContext2D,
      sx: number,
      sy: number,
      sz: number,
      colMain: string,
      colHi: string | null,
      alpha: number,
      isStar: boolean,
    ): void {
      if (alpha <= 0.02 || sz < 0.55) return;
      ctx.globalAlpha = clamp(alpha, 0, 1);
      if (isStar && sz >= 1.6) {
        const u = Math.max(1.0, sz * 0.56);
        ctx.fillStyle = colMain;
        ctx.fillRect(sx - u * 1.5, sy - u * 0.5, u * 3.0, u);
        ctx.fillRect(sx - u * 0.5, sy - u * 1.5, u, u * 3.0);
        if (colHi) {
          ctx.fillStyle = colHi;
          ctx.fillRect(sx - u * 0.5, sy - u * 0.5, u, u);
        }
        return;
      }
      const half = sz * 0.5;
      ctx.fillStyle = colMain;
      ctx.fillRect(sx - half, sy - half, sz, sz);
      if (colHi && sz >= 2.6) {
        const hiSz = sz * 0.46;
        ctx.fillStyle = colHi;
        ctx.fillRect(sx - half, sy - half, hiSz, hiSz);
      }
    }

    function drawFilamentCore(
      ctx: CanvasRenderingContext2D,
      e: PixelEmitter,
      pal: PaletteMeta,
      dark: boolean,
      isBack: boolean,
      isBloomPass: boolean,
    ): void {
      const arc = (e.lam - e.tailLam) * e.dir;
      if (arc < 0.05) return;
      const N = 40;
      const endFade = smoothstep(arc / 0.35);
      const hShift = e.hueShift + e.hueVel * e.life * 0.25;
      ctx.save();
      ctx.lineCap = "round";
      let prev: { sx: number; sy: number; z: number } | null = null;
      for (let i = 0; i <= N; i++) {
        const u = i / N;
        const lam = e.lam - e.dir * arc * u;
        const p3 = orbitPos3D(e.mP, lam, e.rad, 0, 0, e.yOffset);
        const [sx, sy, sc] = proj(p3[0], p3[1], p3[2]);
        if (prev) {
          const zMid = (prev.z + p3[2]) * 0.5;
          const inL = isBack ? zMid < -4 : zMid >= -4;
          if (inL) {
            const taper = smoothstep(u / 0.14) * Math.pow(1 - u, 1.45) * endFade;
            const c = palHSL(pal, u, dark, hShift);
            const w =
              (isBloomPass
                ? e.primary
                  ? 4.2
                  : 2.8
                : e.primary
                  ? dark
                    ? 2.0
                    : 2.2
                  : dark
                    ? 1.35
                    : 1.5) *
              taper *
              sc;
            if (w > 0.25) {
              const al = isBloomPass
                ? taper * (dark ? 0.58 : 0.34) * (isBack ? 0.35 : 1.0)
                : taper * (dark ? 0.78 : 0.78) * (isBack ? 0.42 : 1.0);
              ctx.strokeStyle = isBloomPass
                ? `hsla(${c.h.toFixed(0)} 95% ${dark ? 78 : 52}% / ${al.toFixed(3)})`
                : `hsla(${c.h.toFixed(0)} ${(dark ? Math.max(20, c.s - (1 - u) * 35) : Math.min(96, c.s + 6)).toFixed(0)}% ${(dark ? lerp(94, 58, u) : lerp(44, 34, u)).toFixed(0)}% / ${al.toFixed(3)})`;
              ctx.lineWidth = w;
              ctx.beginPath();
              ctx.moveTo(prev.sx, prev.sy);
              ctx.lineTo(sx, sy);
              ctx.stroke();
            }
          }
        }
        prev = { sx, sy, z: p3[2] };
      }
      ctx.restore();
    }

    function drawEmitterHead(
      ctx: CanvasRenderingContext2D,
      e: PixelEmitter,
      pal: PaletteMeta,
      dark: boolean,
      isBack: boolean,
      t: number,
      isBloomPass: boolean,
    ): void {
      if (e.retiring) return;
      const p3 = orbitPos3D(e.mP, e.lam, e.rad, 0, 0, e.yOffset);
      if ((isBack && p3[2] >= -4) || (!isBack && p3[2] < -4)) return;
      const [sx, sy, sc] = proj(p3[0], p3[1], p3[2]);
      const fade = smoothstep(e.life / 0.18) * smoothstep((e.emitDur - e.life) / 0.22);
      if (fade <= 0.05) return;
      const c0 = palHSL(pal, 0, dark, e.hueShift);
      if (isBloomPass) {
        ctx.fillStyle = dark
          ? `hsla(${c0.h.toFixed(0)} 95% 86% / ${(0.88 * fade * (isBack ? 0.35 : 1)).toFixed(3)})`
          : `hsla(${c0.h.toFixed(0)} 88% 58% / ${(0.42 * fade).toFixed(3)})`;
        const sz = (e.primary ? 13 : 9) * sc * fade;
        ctx.fillRect(sx - sz * 0.5, sy - sz * 0.5, sz, sz);
        return;
      }
      const sz = (e.primary ? 5.6 : 4.0) * sc * fade * (1 + 0.12 * Math.sin(t * 14 + e.id));
      const mainC = dark ? "#ffffff" : `hsl(${c0.h.toFixed(0)} 90% 42%)`;
      const hiC = dark ? `hsl(${c0.h.toFixed(0)} 95% 86%)` : "#ffffff";
      drawPixelGrain(ctx, sx, sy, sz, mainC, hiC, (isBack ? 0.55 : 0.98) * fade, true);
    }

    function drawThinkingPixelGem(
      ctx: CanvasRenderingContext2D,
      t: number,
      weight: number,
      pal: PaletteMeta,
      dark: boolean,
      isBack: boolean,
      reduceMotion: boolean,
      isBloomPass: boolean,
    ): void {
      if (isBack || weight <= 0.04) return;
      const rm = reduceMotion ? 0 : 1;
      const cx = 82;
      const cy = -50 + Math.sin(t * 1.65 * rm) * 3.5;
      const cz = 26;
      const [sx, sy, sc] = proj(cx, cy, cz);
      const c0 = palHSL(pal, 0.16, dark, 0);
      if (isBloomPass) {
        ctx.fillStyle = `hsla(${c0.h.toFixed(0)} 95% ${dark ? 78 : 56}% / ${(weight * (dark ? 0.62 : 0.30)).toFixed(3)})`;
        const sz = 20 * sc * weight;
        ctx.fillRect(sx - sz * 0.5, sy - sz * 0.5, sz, sz);
        return;
      }

      for (let i = 0; i < 8; i++) {
        const a = t * 1.2 * rm + (i / 8) * Math.PI * 2;
        const ox = Math.cos(a) * 16 * sc;
        const oy = Math.sin(a) * 6.5 * sc;
        const rx = ox * Math.cos(-0.35) - oy * Math.sin(-0.35);
        const ry = ox * Math.sin(-0.35) + oy * Math.cos(-0.35);
        const front = Math.sin(a) >= 0;
        const sz = (front ? 2.4 : 1.5) * sc * weight;
        const c = palHSL(pal, (i % 4) * 0.25, dark, 0);
        drawPixelGrain(
          ctx,
          sx + rx,
          sy + ry,
          sz,
          `hsl(${c.h.toFixed(0)} ${c.s.toFixed(0)}% ${dark ? (front ? 86 : 56) : front ? 44 : 60}%)`,
          null,
          (front ? 0.9 : 0.45) * weight,
          false,
        );
      }

      const u = 2.6 * sc * weight;
      const rows: readonly [number, number, number, number][] = [
        [0, -2, 1, 24],
        [-1, -1, 3, 14],
        [-2, 0, 5, 4],
        [-1, 1, 3, -8],
        [0, 2, 1, -18],
      ];
      ctx.globalAlpha = 0.96 * weight;
      for (let r = 0; r < rows.length; r++) {
        const [gx, gy, count, lOff] = rows[r]!;
        for (let k = 0; k < count; k++) {
          const px = sx + (gx + k) * u - u * 0.5;
          const py = sy + gy * u - u * 0.5;
          const shade = lOff + (k === 0 ? 10 : k === count - 1 ? -10 : 0);
          ctx.fillStyle = `hsl(${wrapHue(c0.h + shade * 0.25).toFixed(0)} ${clamp(c0.s - (shade > 15 ? 25 : 0), 15, 98).toFixed(0)}% ${clamp(c0.l + shade, 16, 98).toFixed(0)}%)`;
          ctx.fillRect(px, py, u + 0.3, u + 0.3);
        }
      }
      ctx.globalAlpha = 1;
    }

    function drawListeningPixelBars(
      ctx: CanvasRenderingContext2D,
      snap: PixelVfxSnapshot,
      pal: PaletteMeta,
      dark: boolean,
      isBack: boolean,
      isBloomPass: boolean,
    ): void {
      const weight = snap.wListen;
      if (isBack || weight <= 0.04) return;
      const t = snap.time;
      const env = snap.reduceMotion
        ? 0.62
        : 0.45 + 0.28 * Math.sin(t * 2.1) * Math.sin(t * 3.4) + 0.27 * Math.sin(t * 1.3 + 1.7);
      for (let idx = 0; idx < 6; idx++) {
        const side = idx < 3 ? -1 : 1;
        const col = idx % 3;
        const w = snap.reduceMotion
          ? 0.55 - col * 0.1
          : clamp(env * (0.55 + 0.45 * Math.sin(t * 7.2 - col * 1.1 + (side > 0 ? 0.6 : 0))), 0.14, 1);
        const maxCells = 8 - col;
        const litCells = Math.max(1, Math.round(w * maxCells * weight));
        const peakCell = Math.min(maxCells, Math.round((snap.barPeaks[idx] ?? w) * maxCells * weight));
        const x = side * (88 + col * 11.5);
        const z = 18 - col * 10;
        const cellStep = 5.6;
        const baseY = 24;

        for (let cIdx = 0; cIdx < litCells; cIdx++) {
          const u = cIdx / Math.max(1, maxCells - 1);
          const [sx, sy, sc] = proj(x, baseY - cIdx * cellStep, z);
          const colHSL = palHSL(pal, 1 - u, dark, col * 8);
          const sz = 4.1 * sc;
          if (isBloomPass) {
            if (u > 0.45) {
              ctx.fillStyle = `hsla(${colHSL.h.toFixed(0)} 95% ${dark ? 78 : 54}% / ${(weight * (dark ? 0.65 : 0.28)).toFixed(3)})`;
              ctx.fillRect(sx - sz, sy - sz, sz * 2, sz * 2);
            }
          } else {
            const isTop = cIdx === litCells - 1;
            const mainC = `hsl(${colHSL.h.toFixed(0)} ${(isTop && dark ? 35 : colHSL.s).toFixed(0)}% ${(isTop ? (dark ? 94 : 40) : colHSL.l).toFixed(0)}%)`;
            const hiC = dark ? "#ffffff" : `hsl(${colHSL.h.toFixed(0)} 90% 76%)`;
            drawPixelGrain(ctx, sx, sy, sz, mainC, hiC, 0.94 * weight, false);
          }
        }
        if (!isBloomPass && peakCell > litCells) {
          const [sx, sy, sc] = proj(x, baseY - peakCell * cellStep, z);
          const colHSL = palHSL(pal, 0, dark, col * 8);
          drawPixelGrain(
            ctx,
            sx,
            sy,
            3.8 * sc,
            dark ? "#ffffff" : `hsl(${colHSL.h.toFixed(0)} 90% 42%)`,
            null,
            0.9 * weight,
            false,
          );
        }
      }
      ctx.globalAlpha = 1;
    }

    function drawRestingPixelZ(
      ctx: CanvasRenderingContext2D,
      snap: PixelVfxSnapshot,
      pal: PaletteMeta,
      dark: boolean,
      isBack: boolean,
      isBloomPass: boolean,
    ): void {
      const wRest = snap.wRest;
      if (isBack || wRest <= 0.05) return;
      const t = snap.time;
      const rm = snap.reduceMotion ? 0 : 1;
      for (let k = 0; k < 2; k++) {
        const u = snap.reduceMotion ? 0.35 + k * 0.32 : (t * 0.2 + k * 0.5) % 1;
        const cx = 62 + u * 36 + Math.sin(u * 4.5) * 5;
        const cy = -24 - u * 64;
        const cz = 22 - u * 14;
        const scMul = 0.65 + u * 0.38;
        const op = smoothstep(u / 0.18) * smoothstep((1 - u) / 0.26) * 0.9 * wRest;
        const m = rotMat(-0.28 + Math.sin(t * 0.8 + k) * 0.14 * rm, 0.2, -0.08);
        for (let i = 0; i < PIXEL_Z.length; i++) {
          const pt = PIXEL_Z[i]!;
          const [wx, wy, wz] = applyM(m, pt[0] * 4.4 * scMul, pt[1] * 4.4 * scMul, 0);
          const [sx, sy, sc] = proj(cx + wx, cy + wy, cz + wz);
          const c = palHSL(pal, i / (PIXEL_Z.length - 1), dark, 0, "sleep");
          const sz = 3.2 * scMul * sc;
          if (isBloomPass) {
            ctx.fillStyle = `hsla(${c.h.toFixed(0)} 70% ${dark ? 78 : 54}% / ${(op * (dark ? 0.55 : 0.24)).toFixed(3)})`;
            ctx.fillRect(sx - sz, sy - sz, sz * 2, sz * 2);
          } else {
            drawPixelGrain(
              ctx,
              sx,
              sy,
              sz,
              `hsl(${c.h.toFixed(0)} ${c.s.toFixed(0)}% ${c.l.toFixed(0)}%)`,
              dark ? "#e8f2ff" : null,
              op,
              false,
            );
          }
        }
      }
      ctx.globalAlpha = 1;
    }

    function drawPixelRing(
      ctx: CanvasRenderingContext2D,
      r: PixelRing,
      color: string,
      dark: boolean,
      isBack: boolean,
    ): void {
      const u = clamp(r.life / r.max, 0, 1);
      const ease = 1 - Math.pow(1 - u, 3);
      const rad = lerp(r.r0, r.r1, ease);
      const alpha = (1 - u) * smoothstep(u / 0.14) * (isBack ? 0.22 : dark ? 0.72 : 0.56);
      if (alpha <= 0.02) return;
      const m = rotMat(0, r.tilt, r.roll);
      ctx.save();
      ctx.fillStyle = color;
      ctx.globalAlpha = alpha;
      const N = 36;
      for (let i = 0; i < N; i++) {
        const a = (i / N) * Math.PI * 2;
        const p = applyM(m, Math.cos(a) * rad, 0, Math.sin(a) * rad);
        p[1] += r.yOff;
        if ((isBack && p[2] >= -4) || (!isBack && p[2] < -4)) continue;
        const [sx, sy, sc] = proj(p[0], p[1], p[2]);
        const sz = lerp(2.8, 1.1, ease) * sc;
        ctx.fillRect(sx - sz * 0.5, sy - sz * 0.5, sz, sz);
      }
      ctx.restore();
    }

    /** 柔和零滤镜径向光晕（不使用 ctx.filter 与离屏 blur 贴图，避免 Windows D3D11/Chromium 合成器闪屏）。 */
        function drawSoftHalo(
          ctx: CanvasRenderingContext2D,
          sx: number,
          sy: number,
          radius: number,
          h: number,
          s: number,
          l: number,
          alpha: number,
        ): void {
          if (radius < 1.2 || alpha <= 0.008) return;
          const g = ctx.createRadialGradient(sx, sy, 0, sx, sy, radius);
          const hh = wrapHue(h).toFixed(0);
          const ss = clamp(s, 0, 100).toFixed(0);
          const ll = clamp(l, 0, 100).toFixed(0);
          g.addColorStop(0, `hsla(${hh} ${ss}% ${ll}% / ${clamp(alpha, 0, 1).toFixed(3)})`);
          g.addColorStop(0.42, `hsla(${hh} ${ss}% ${ll}% / ${clamp(alpha * 0.36, 0, 1).toFixed(3)})`);
          g.addColorStop(1, `hsla(${hh} ${ss}% ${ll}% / 0)`);
          ctx.fillStyle = g;
          ctx.beginPath();
          ctx.arc(sx, sy, radius, 0, Math.PI * 2);
          ctx.fill();
        }

        /** 判断当前帧是否存在需要绘制的像素粒子或状态指示物（空帧直接隐藏画布避免无谓重绘）。 */
        export function pixelVfxHasContent(snap: PixelVfxSnapshot, isBack?: boolean): boolean {
          if (snap.reduceMotion && snap.wThink <= 0.04 && snap.wListen <= 0.04 && snap.wRest <= 0.05) {
            return false;
          }
          if (isBack === true) {
            return (
              snap.emitters.length > 0 ||
              snap.particles.some((p) => p.z < -4) ||
              snap.freeDust.some((p) => p.z < -4) ||
              snap.rings.length > 0
            );
          }
          return (
            snap.emitters.length > 0 ||
            snap.particles.length > 0 ||
            snap.freeDust.length > 0 ||
            snap.rings.length > 0 ||
            snap.wThink > 0.04 ||
            snap.wListen > 0.04 ||
            snap.wRest > 0.05
          );
        }

        /**
         * 将单层（isBack=true 背面层 / false 前景层）的 3D 像素粒子星流与原生径向 HDR 光晕渲染至对齐 viewBox(0..300) 的 Canvas。
         * 全程零 ctx.filter / 零离屏 blur 贴图，在 Windows Chromium D3D11 合成器上无纹理闪烁。
         * 返回 true 表示本层本帧绘制了可见内容，false 表示为空。
         */
        export function renderPixelVfxLayer(
          ctx: CanvasRenderingContext2D,
          widthPx: number,
          heightPx: number,
          snap: PixelVfxSnapshot,
          pal: PaletteMeta,
          dark: boolean,
          isBack: boolean,
          tx: number,
          ty: number,
          _bloomCanvas?: HTMLCanvasElement | null,
        ): boolean {
          ctx.setTransform(1, 0, 0, 1, 0, 0);
          ctx.clearRect(0, 0, widthPx, heightPx);
          if (widthPx <= 0 || heightPx <= 0) return false;
          if (!pixelVfxHasContent(snap, isBack)) return false;

          const scale = widthPx / 300;
          const t = snap.time;
          const bloomHex = (BLOOM_HEX[pal.id] ?? BLOOM_HEX.cobalt)[dark ? "dark" : "light"];
          const withFilament = snap.config.withFilament;

          const layerP = snap.particles
            .filter((p) => (isBack ? p.z < -4 : p.z >= -4))
            .sort((a, b) => a.z - b.z);
          const layerDust = snap.freeDust
            .filter((p) => (isBack ? p.z < -4 : p.z >= -4))
            .sort((a, b) => a.z - b.z);

          ctx.setTransform(scale, 0, 0, scale, tx * scale, ty * scale);

          // PASS 1：原生零滤镜 HDR 径向溢光（暗色 lighter 叠加自然通透，浅色 source-over 柔和衬托）
          if (snap.config.hdrBloom) {
            ctx.save();
            ctx.globalCompositeOperation = dark ? "lighter" : "source-over";
            const backMul = isBack ? 0.36 : 1.0;

            if (withFilament) {
              for (let i = 0; i < snap.emitters.length; i++) {
                drawFilamentCore(ctx, snap.emitters[i]!, pal, dark, isBack, true);
              }
            }
            // 发射头双级径向核辉（广域柔和晕 + 紧致白热心）
            for (let i = 0; i < snap.emitters.length; i++) {
              const e = snap.emitters[i]!;
              if (e.retiring) continue;
              const p3 = orbitPos3D(e.mP, e.lam, e.rad, 0, 0, e.yOffset);
              if ((isBack && p3[2] >= -4) || (!isBack && p3[2] < -4)) continue;
              const fade = smoothstep(e.life / 0.18) * smoothstep((e.emitDur - e.life) / 0.22);
              if (fade <= 0.05) continue;
              const [sx, sy, sc] = proj(p3[0], p3[1], p3[2]);
              const c0 = palHSL(pal, 0, dark, e.hueShift);
              drawSoftHalo(
                ctx,
                sx,
                sy,
                (e.primary ? 24 : 16) * sc * fade,
                c0.h,
                95,
                dark ? 78 : 56,
                (dark ? 0.44 : 0.20) * fade * backMul,
              );
              drawSoftHalo(
                ctx,
                sx,
                sy,
                (e.primary ? 10 : 7) * sc * fade,
                c0.h,
                dark ? 55 : 90,
                dark ? 95 : 54,
                (dark ? 0.56 : 0.24) * fade * backMul,
              );
            }

            // 高能轨道核心粒软晕（按步进抽样避免叠加过曝，保持丝滑星河光带感）
            const stride = layerP.length > 90 ? 2 : 1;
            for (let i = 0; i < layerP.length; i += stride) {
              const p = layerP[i]!;
              const u = p.life / p.maxLife;
              const energy = Math.pow(1 - u, 1.5) * (p.isCore ? 1.0 : 0.45);
              if (energy < 0.18) continue;
              const [sx, sy, sc] = proj(p.x, p.y, p.z);
              const c = palHSL(pal, u, dark, p.hueShift, p.tint);
              const rHalo = p.size0 * sc * lerp(3.4, 1.6, u);
              drawSoftHalo(
                ctx,
                sx,
                sy,
                rHalo,
                c.h,
                Math.min(100, c.s + 10),
                dark ? lerp(84, 58, u) : lerp(58, 46, u),
                energy * (dark ? 0.22 : 0.10) * backMul * stride,
              );
            }

            for (let i = 0; i < layerDust.length; i++) {
              const p = layerDust[i]!;
              const u = p.life / p.max;
              const a = (u < 0.15 ? u / 0.15 : Math.pow(1 - (u - 0.15) / 0.85, 1.3)) * p.hot;
              if (a < 0.14) continue;
              const [sx, sy, sc] = proj(p.x, p.y, p.z);
              const c = palHSL(pal, p.uHue, dark, 0, p.tint);
              drawSoftHalo(
                ctx,
                sx,
                sy,
                p.size * sc * 3.1,
                c.h,
                94,
                dark ? 78 : 54,
                a * (dark ? 0.28 : 0.12) * backMul,
              );
            }

            if (!isBack && snap.wThink > 0.04) {
              const rm = snap.reduceMotion ? 0 : 1;
              const [sx, sy, sc] = proj(82, -50 + Math.sin(t * 1.65 * rm) * 3.5, 26);
              const c0 = palHSL(pal, 0.16, dark, 0);
              drawSoftHalo(ctx, sx, sy, 22 * sc * snap.wThink, c0.h, 92, dark ? 76 : 54, (dark ? 0.36 : 0.16) * snap.wThink);
            }

            if (!isBack && snap.wListen > 0.04) {
              const env = snap.reduceMotion
                ? 0.62
                : 0.45 + 0.28 * Math.sin(t * 2.1) * Math.sin(t * 3.4) + 0.27 * Math.sin(t * 1.3 + 1.7);
              for (let idx = 0; idx < 6; idx++) {
                const side = idx < 3 ? -1 : 1;
                const col = idx % 3;
                const w = snap.reduceMotion
                  ? 0.55 - col * 0.1
                  : clamp(env * (0.55 + 0.45 * Math.sin(t * 7.2 - col * 1.1 + (side > 0 ? 0.6 : 0))), 0.14, 1);
                const maxCells = 8 - col;
                const topIdx = Math.max(0, Math.round(w * maxCells * snap.wListen) - 1);
                const [sx, sy, sc] = proj(side * (88 + col * 11.5), 24 - topIdx * 5.6, 18 - col * 10);
                const colHSL = palHSL(pal, 0.15, dark, col * 8);
                drawSoftHalo(ctx, sx, sy, 13 * sc, colHSL.h, 94, dark ? 78 : 54, (dark ? 0.30 : 0.13) * snap.wListen);
              }
            }

            ctx.restore();
          }

          // PASS 2：锐利实心 3D 像素粒子主几何（0 模糊、颗粒分明！）
          for (let i = 0; i < snap.rings.length; i++) {
            drawPixelRing(ctx, snap.rings[i]!, bloomHex, dark, isBack);
          }
          if (withFilament) {
            for (let i = 0; i < snap.emitters.length; i++) {
              drawFilamentCore(ctx, snap.emitters[i]!, pal, dark, isBack, false);
            }
          }

          for (let i = 0; i < layerP.length; i++) {
            const p = layerP[i]!;
            const u = p.life / p.maxLife;
            const fadeIn = smoothstep(u / 0.08);
            const twinkle = u > 0.48 ? 0.72 + 0.28 * Math.sin(t * 17 + p.seed) : 1.0;
            const fadeOut = Math.pow(clamp(1 - u, 0, 1), p.isCore ? 1.15 : 1.35);
            const alpha = fadeIn * fadeOut * twinkle * (isBack ? (dark ? 0.56 : 0.52) : 0.98);
            if (alpha <= 0.03) continue;

            const [sx, sy, sc] = proj(p.x, p.y, p.z);
            const sz = p.size0 * sc * (dark ? 1.0 : 1.14) * lerp(1.10, 0.38, Math.pow(u, 0.88));
            const c = palHSL(pal, u, dark, p.hueShift, p.tint);
            const hot = clamp(1 - u / 0.24, 0, 1) * (p.isCore ? 1.0 : 0.45);
            const sat =
              (dark ? c.s : Math.min(96, c.s + 10)) *
              (isBack ? 0.76 : 1.0) *
              (1 - hot * (dark ? 0.65 : 0.05));
            const baseL = isBack
              ? dark
                ? lerp(c.l, 22, 0.52)
                : lerp(c.l, 70, 0.38)
              : dark
                ? c.l
                : clamp(c.l - 5, 28, 52);
            const lit = dark ? lerp(baseL, 98, hot * 0.85) : lerp(baseL, 36, hot * 0.40);

            const mainC = `hsl(${c.h.toFixed(0)} ${sat.toFixed(0)}% ${lit.toFixed(0)}%)`;
            const hiC =
              !isBack && p.isCore
                ? dark
                  ? "#ffffff"
                  : `hsl(${wrapHue(c.h - 14).toFixed(0)} 92% 76%)`
                : null;
            drawPixelGrain(ctx, sx, sy, sz, mainC, hiC, alpha, p.star);
          }

          for (let i = 0; i < snap.emitters.length; i++) {
            drawEmitterHead(ctx, snap.emitters[i]!, pal, dark, isBack, t, false);
          }
          drawThinkingPixelGem(ctx, t, snap.wThink, pal, dark, isBack, snap.reduceMotion, false);
          drawListeningPixelBars(ctx, snap, pal, dark, isBack, false);
          drawRestingPixelZ(ctx, snap, pal, dark, isBack, false);

          for (let i = 0; i < layerDust.length; i++) {
            const p = layerDust[i]!;
            const u = p.life / p.max;
            const tw = 0.78 + 0.22 * Math.sin(t * 16 + p.seed);
            const a =
              (u < 0.12 ? u / 0.12 : Math.pow(1 - (u - 0.12) / 0.88, 1.35)) *
              tw *
              (isBack ? 0.48 : 0.96);
            const [sx, sy, sc] = proj(p.x, p.y, p.z);
            const sz = p.size * sc * (dark ? 1.0 : 1.12) * lerp(1.05, 0.32, u);
            const c = palHSL(pal, p.uHue, dark, 0, p.tint);
            const mainC = dark
              ? `hsl(${c.h.toFixed(0)} ${(c.s * (1 - p.hot * 0.55)).toFixed(0)}% ${lerp(c.l, 98, p.hot * 0.72).toFixed(0)}%)`
              : `hsl(${c.h.toFixed(0)} ${Math.min(96, c.s + 8).toFixed(0)}% ${clamp(c.l - 6, 24, 52).toFixed(0)}%)`;
            const hiC = dark ? "#ffffff" : `hsl(${c.h.toFixed(0)} 90% 78%)`;
            drawPixelGrain(ctx, sx, sy, sz, mainC, hiC, a, p.star);
          }

          ctx.globalAlpha = 1;
          return true;
        }

    /* ==================== 零 Canvas 纯矢量 SVG 节点池渲染器（彻底免疫 GPU Canvas2D 闪屏） ==================== */

    const SVG_NS = "http://www.w3.org/2000/svg";

    export interface PixelVfxSvgTarget {
      readonly root: SVGGElement;
      readonly haloGroup: SVGGElement;
      readonly lineGroup: SVGGElement;
      readonly rectGroup: SVGGElement;
      readonly gradPrefix: string;
      readonly defs: SVGDefsElement;
    }

    interface PoolState {
      halos: SVGCircleElement[];
      lines: SVGPathElement[];
      rects: SVGRectElement[];
      gradKey: string;
      lastActive: boolean;
    }

    const SVG_POOLS = new WeakMap<SVGGElement, PoolState>();

    function getPool(root: SVGGElement): PoolState {
      let st = SVG_POOLS.get(root);
      if (!st) {
        st = { halos: [], lines: [], rects: [], gradKey: "", lastActive: false };
        SVG_POOLS.set(root, st);
      }
      return st;
    }

    function setGradStops(
      defs: SVGDefsElement,
      id: string,
      stops: readonly [string, string, string][],
    ): void {
      let grad = defs.querySelector(`#${id}`) as SVGRadialGradientElement | null;
      if (!grad) {
        grad = document.createElementNS(SVG_NS, "radialGradient");
        grad.setAttribute("id", id);
        defs.appendChild(grad);
      }
      while (grad.childNodes.length > stops.length) {
        grad.removeChild(grad.lastChild!);
      }
      for (let i = 0; i < stops.length; i++) {
        const [offset, color, opacity] = stops[i]!;
        let st = grad.childNodes[i] as SVGStopElement | undefined;
        if (!st) {
          st = document.createElementNS(SVG_NS, "stop");
          grad.appendChild(st);
        }
        st.setAttribute("offset", offset);
        st.setAttribute("stop-color", color);
        st.setAttribute("stop-opacity", opacity);
      }
    }

    function syncPaletteGradients(
      defs: SVGDefsElement,
      prefix: string,
      pal: PaletteMeta,
      dark: boolean,
      pool: PoolState,
    ): void {
      const key = `${pal.id}:${dark ? 1 : 0}`;
      if (pool.gradKey === key) return;
      pool.gradKey = key;

      const c0 = palHSL(pal, 0.08, dark, 0);
      const c1 = palHSL(pal, 0.45, dark, 0);
      const c2 = palHSL(pal, 0.85, dark, 0);
      const cs = palHSL(pal, 0.35, dark, 0, "sleep");

      const mk = (c: HslColor, lBoost: number): string =>
        `hsl(${c.h.toFixed(0)} ${Math.min(100, c.s + 10).toFixed(0)}% ${clamp(dark ? c.l + lBoost : c.l + 4, 18, 96).toFixed(0)}%)`;

      const hotCore = dark ? "#ffffff" : mk(c0, 0);
      const headCol = mk(c0, 12);
      const midCol = mk(c1, 10);
      const tailCol = mk(c2, 6);
      const sleepCol = mk(cs, 8);

      setGradStops(defs, `${prefix}-hot`, [
        ["0%", hotCore, "1"],
        ["34%", headCol, dark ? "0.62" : "0.48"],
        ["100%", headCol, "0"],
      ]);
      setGradStops(defs, `${prefix}-g0`, [
        ["0%", headCol, "1"],
        ["42%", headCol, "0.38"],
        ["100%", headCol, "0"],
      ]);
      setGradStops(defs, `${prefix}-g1`, [
        ["0%", midCol, "1"],
        ["42%", midCol, "0.36"],
        ["100%", midCol, "0"],
      ]);
      setGradStops(defs, `${prefix}-g2`, [
        ["0%", tailCol, "1"],
        ["42%", tailCol, "0.34"],
        ["100%", tailCol, "0"],
      ]);
      setGradStops(defs, `${prefix}-gs`, [
        ["0%", sleepCol, "1"],
        ["45%", sleepCol, "0.35"],
        ["100%", sleepCol, "0"],
      ]);
    }

    /**
     * 零 Canvas / 零滤镜纯 SVG 节点池渲染器：与 viewBox="0 0 300 300" 猫头同源合成，
     * 彻底绕开 Windows Chromium GPU Canvas2D 在 50 系显卡上的透明层脏纹理闪屏问题。
     */
    export function renderPixelVfxSvg(
      target: PixelVfxSvgTarget,
      snap: PixelVfxSnapshot,
      pal: PaletteMeta,
      dark: boolean,
      isBack: boolean,
      tx: number,
      ty: number,
    ): boolean {
      const pool = getPool(target.root);
      const active = pixelVfxHasContent(snap, isBack);
      if (!active) {
        if (pool.lastActive) {
          target.root.style.display = "none";
          pool.lastActive = false;
        }
        return false;
      }

      if (!pool.lastActive) {
        target.root.style.display = "";
        pool.lastActive = true;
      }
      target.root.setAttribute("transform", `translate(${tx.toFixed(2)} ${ty.toFixed(2)})`);
      syncPaletteGradients(target.defs, target.gradPrefix, pal, dark, pool);

      const t = snap.time;
      const bloomHex = (BLOOM_HEX[pal.id] ?? BLOOM_HEX.cobalt)[dark ? "dark" : "light"];
      const withFilament = snap.config.withFilament;
      const pfx = target.gradPrefix;

      let haloIdx = 0;
      let lineIdx = 0;
      let rectIdx = 0;

      const pushHalo = (cx: number, cy: number, r: number, gradKind: "hot" | "g0" | "g1" | "g2" | "gs", op: number): void => {
      if (!Number.isFinite(cx) || !Number.isFinite(cy) || !Number.isFinite(r)) return;
          if (cx < -90 || cx > 390 || cy < -90 || cy > 390) return;
          const safeR = Math.min(36, r);
          if (safeR < 1.2 || op <= 0.012 || haloIdx >= 96) return;
          let el = pool.halos[haloIdx];
          if (!el) {
            el = document.createElementNS(SVG_NS, "circle");
            target.haloGroup.appendChild(el);
            pool.halos.push(el);
          }
          el.setAttribute("cx", cx.toFixed(1));
          el.setAttribute("cy", cy.toFixed(1));
          el.setAttribute("r", safeR.toFixed(1));
        el.setAttribute("fill", `url(#${pfx}-${gradKind})`);
        el.setAttribute("opacity", clamp(op, 0, 1).toFixed(3));
        el.style.display = "";
        haloIdx++;
      };

      const pushLine = (d: string, stroke: string, width: number, op: number): void => {
      if (!Number.isFinite(width)) return;
          const safeW = Math.min(12, width);
          if (safeW < 0.25 || op <= 0.015 || lineIdx >= 96) return;
          let el = pool.lines[lineIdx];
          if (!el) {
            el = document.createElementNS(SVG_NS, "path");
            el.setAttribute("fill", "none");
            el.setAttribute("stroke-linecap", "round");
            target.lineGroup.appendChild(el);
            pool.lines.push(el);
          }
          el.setAttribute("d", d);
          el.setAttribute("stroke", stroke);
          el.setAttribute("stroke-width", safeW.toFixed(2));
        el.setAttribute("opacity", clamp(op, 0, 1).toFixed(3));
        el.style.display = "";
        lineIdx++;
      };

      const pushRect = (x: number, y: number, w: number, h: number, fill: string, op: number): void => {
      if (!Number.isFinite(x) || !Number.isFinite(y) || !Number.isFinite(w) || !Number.isFinite(h)) return;
          if (x < -90 || x > 390 || y < -90 || y > 390) return;
          const safeW = Math.min(18, w);
          const safeH = Math.min(18, h);
          if (safeW < 0.5 || safeH < 0.5 || op <= 0.02 || rectIdx >= 520) return;
          let el = pool.rects[rectIdx];
          if (!el) {
            el = document.createElementNS(SVG_NS, "rect");
            target.rectGroup.appendChild(el);
            pool.rects.push(el);
          }
          el.setAttribute("x", x.toFixed(1));
          el.setAttribute("y", y.toFixed(1));
          el.setAttribute("width", safeW.toFixed(1));
          el.setAttribute("height", safeH.toFixed(1));
        el.setAttribute("fill", fill);
        el.setAttribute("opacity", clamp(op, 0, 1).toFixed(3));
        el.style.display = "";
        rectIdx++;
      };

      const pushGrain = (
        sx: number,
        sy: number,
        sz: number,
        colMain: string,
        colHi: string | null,
        alpha: number,
        isStar: boolean,
      ): void => {
        if (alpha <= 0.02 || sz < 0.55) return;
        if (isStar && sz >= 1.6) {
          const u = Math.max(1.0, sz * 0.56);
          pushRect(sx - u * 1.5, sy - u * 0.5, u * 3.0, u, colMain, alpha);
          pushRect(sx - u * 0.5, sy - u * 1.5, u, u * 3.0, colMain, alpha);
          if (colHi) pushRect(sx - u * 0.5, sy - u * 0.5, u, u, colHi, alpha);
          return;
        }
        const half = sz * 0.5;
        pushRect(sx - half, sy - half, sz, sz, colMain, alpha);
        if (colHi && sz >= 2.6) {
          const hiSz = sz * 0.46;
          pushRect(sx - half, sy - half, hiSz, hiSz, colHi, alpha);
        }
      };

      const layerP = snap.particles
        .filter((p) => (isBack ? p.z < -4 : p.z >= -4))
        .sort((a, b) => a.z - b.z);
      const layerDust = snap.freeDust
        .filter((p) => (isBack ? p.z < -4 : p.z >= -4))
        .sort((a, b) => a.z - b.z);

      const gradForU = (u: number, tint?: "sleep" | null): "g0" | "g1" | "g2" | "gs" => {
        if (tint === "sleep") return "gs";
        if (u < 0.32) return "g0";
        if (u < 0.68) return "g1";
        return "g2";
      };

      // PASS 1：纯 SVG 径向渐变柔和溢光（无 filter / 无 Canvas）
      if (snap.config.hdrBloom) {
        const backMul = isBack ? 0.38 : 1.0;

        for (let i = 0; i < snap.emitters.length; i++) {
          const e = snap.emitters[i]!;
          if (e.retiring) continue;
          const p3 = orbitPos3D(e.mP, e.lam, e.rad, 0, 0, e.yOffset);
          if ((isBack && p3[2] >= -4) || (!isBack && p3[2] < -4)) continue;
          const fade = smoothstep(e.life / 0.18) * smoothstep((e.emitDur - e.life) / 0.22);
          if (fade <= 0.05) continue;
          const [sx, sy, sc] = proj(p3[0], p3[1], p3[2]);
          pushHalo(sx, sy, (e.primary ? 24 : 16) * sc * fade, "g0", (dark ? 0.46 : 0.22) * fade * backMul);
          pushHalo(sx, sy, (e.primary ? 10 : 7) * sc * fade, "hot", (dark ? 0.68 : 0.28) * fade * backMul);
        }

        const stride = layerP.length > 80 ? 3 : layerP.length > 40 ? 2 : 1;
        for (let i = 0; i < layerP.length; i += stride) {
          const p = layerP[i]!;
          const u = p.life / p.maxLife;
          const energy = Math.pow(1 - u, 1.45) * (p.isCore ? 1.0 : 0.42);
          if (energy < 0.2) continue;
          const [sx, sy, sc] = proj(p.x, p.y, p.z);
          const rHalo = p.size0 * sc * lerp(3.4, 1.6, u);
          pushHalo(sx, sy, rHalo, gradForU(u, p.tint), energy * (dark ? 0.26 : 0.12) * backMul * Math.min(1.6, stride * 0.72));
        }

        for (let i = 0; i < layerDust.length; i++) {
          const p = layerDust[i]!;
          const u = p.life / p.max;
          const a = (u < 0.15 ? u / 0.15 : Math.pow(1 - (u - 0.15) / 0.85, 1.3)) * p.hot;
          if (a < 0.16) continue;
          const [sx, sy, sc] = proj(p.x, p.y, p.z);
          pushHalo(sx, sy, p.size * sc * 3.0, gradForU(p.uHue, p.tint), a * (dark ? 0.30 : 0.13) * backMul);
        }

        if (!isBack && snap.wThink > 0.04) {
          const rm = snap.reduceMotion ? 0 : 1;
          const [sx, sy, sc] = proj(82, -50 + Math.sin(t * 1.65 * rm) * 3.5, 26);
          pushHalo(sx, sy, 22 * sc * snap.wThink, "g0", (dark ? 0.42 : 0.18) * snap.wThink);
          pushHalo(sx, sy, 10 * sc * snap.wThink, "hot", (dark ? 0.48 : 0.18) * snap.wThink);
        }

        if (!isBack && snap.wListen > 0.04) {
          const env = snap.reduceMotion
            ? 0.62
            : 0.45 + 0.28 * Math.sin(t * 2.1) * Math.sin(t * 3.4) + 0.27 * Math.sin(t * 1.3 + 1.7);
          for (let idx = 0; idx < 6; idx++) {
            const side = idx < 3 ? -1 : 1;
            const col = idx % 3;
            const w = snap.reduceMotion
              ? 0.55 - col * 0.1
              : clamp(env * (0.55 + 0.45 * Math.sin(t * 7.2 - col * 1.1 + (side > 0 ? 0.6 : 0))), 0.14, 1);
            const maxCells = 8 - col;
            const topIdx = Math.max(0, Math.round(w * maxCells * snap.wListen) - 1);
            const [sx, sy, sc] = proj(side * (88 + col * 11.5), 24 - topIdx * 5.6, 18 - col * 10);
            pushHalo(sx, sy, 13 * sc, col === 0 ? "g0" : "g1", (dark ? 0.34 : 0.14) * snap.wListen);
          }
        }
      }

      // PASS 2A：纤细气丝芯（方案 B，分段聚合为平滑折线 path）
      if (withFilament) {
        for (let ei = 0; ei < snap.emitters.length; ei++) {
          const e = snap.emitters[ei]!;
          const arc = (e.lam - e.tailLam) * e.dir;
          if (arc < 0.05) continue;
          const N = 16;
          const endFade = smoothstep(arc / 0.35);
          const hShift = e.hueShift + e.hueVel * e.life * 0.25;
          let prev: { sx: number; sy: number; z: number } | null = null;
          for (let i = 0; i <= N; i++) {
            const u = i / N;
            const lam = e.lam - e.dir * arc * u;
            const p3 = orbitPos3D(e.mP, lam, e.rad, 0, 0, e.yOffset);
            const [sx, sy, sc] = proj(p3[0], p3[1], p3[2]);
            if (prev) {
              const zMid = (prev.z + p3[2]) * 0.5;
              const inL = isBack ? zMid < -4 : zMid >= -4;
              if (inL && prev.sx > -90 && prev.sx < 390 && sx > -90 && sx < 390 && prev.sy > -90 && prev.sy < 390 && sy > -90 && sy < 390) {
                    const taper = smoothstep(u / 0.14) * Math.pow(1 - u, 1.45) * endFade;
                    const c = palHSL(pal, u, dark, hShift);
                    const w = (e.primary ? (dark ? 2.0 : 2.2) : dark ? 1.35 : 1.5) * taper * sc;
                const al = taper * 0.78 * (isBack ? 0.42 : 1.0);
                if (w > 0.28 && al > 0.03) {
                  const stroke = `hsl(${c.h.toFixed(0)} ${(dark ? Math.max(20, c.s - (1 - u) * 35) : Math.min(96, c.s + 6)).toFixed(0)}% ${(dark ? lerp(94, 58, u) : lerp(44, 34, u)).toFixed(0)}%)`;
                  const dStr = `M${prev.sx.toFixed(1)} ${prev.sy.toFixed(1)}L${sx.toFixed(1)} ${sy.toFixed(1)}`;
                  if (snap.config.hdrBloom && u < 0.65) {
                    pushLine(dStr, `hsl(${c.h.toFixed(0)} 95% ${dark ? 78 : 54}%)`, w * 2.1, al * (dark ? 0.32 : 0.16));
                  }
                  pushLine(dStr, stroke, w, al);
                }
              }
            }
            prev = { sx, sy, z: p3[2] };
          }
        }
      }

      // PASS 2B：像素扩散环
      for (let ri = 0; ri < snap.rings.length; ri++) {
        const r = snap.rings[ri]!;
        const u = clamp(r.life / r.max, 0, 1);
        const ease = 1 - Math.pow(1 - u, 3);
        const rad = lerp(r.r0, r.r1, ease);
        const alpha = (1 - u) * smoothstep(u / 0.14) * (isBack ? 0.22 : dark ? 0.72 : 0.56);
        if (alpha <= 0.02) continue;
        const m = rotMat(0, r.tilt, r.roll);
        const N = 36;
        for (let i = 0; i < N; i++) {
          const a = (i / N) * Math.PI * 2;
          const p = applyM(m, Math.cos(a) * rad, 0, Math.sin(a) * rad);
          p[1] += r.yOff;
          if ((isBack && p[2] >= -4) || (!isBack && p[2] < -4)) continue;
          const [sx, sy, sc] = proj(p[0], p[1], p[2]);
          const sz = lerp(2.8, 1.1, ease) * sc;
          pushRect(sx - sz * 0.5, sy - sz * 0.5, sz, sz, bloomHex, alpha);
        }
      }

      // PASS 2C：3D 螺旋轨道像素微粒
      for (let i = 0; i < layerP.length; i++) {
        const p = layerP[i]!;
        const u = p.life / p.maxLife;
        const fadeIn = smoothstep(u / 0.08);
        const twinkle = u > 0.48 ? 0.72 + 0.28 * Math.sin(t * 17 + p.seed) : 1.0;
        const fadeOut = Math.pow(clamp(1 - u, 0, 1), p.isCore ? 1.15 : 1.35);
        const alpha = fadeIn * fadeOut * twinkle * (isBack ? (dark ? 0.56 : 0.52) : 0.98);
        if (alpha <= 0.03) continue;

        const [sx, sy, sc] = proj(p.x, p.y, p.z);
        const sz = p.size0 * sc * (dark ? 1.0 : 1.14) * lerp(1.10, 0.38, Math.pow(u, 0.88));
        const c = palHSL(pal, u, dark, p.hueShift, p.tint);
        const hot = clamp(1 - u / 0.24, 0, 1) * (p.isCore ? 1.0 : 0.45);
        const sat =
          (dark ? c.s : Math.min(96, c.s + 10)) *
          (isBack ? 0.76 : 1.0) *
          (1 - hot * (dark ? 0.65 : 0.05));
        const baseL = isBack
          ? dark
            ? lerp(c.l, 22, 0.52)
            : lerp(c.l, 70, 0.38)
          : dark
            ? c.l
            : clamp(c.l - 5, 28, 52);
        const lit = dark ? lerp(baseL, 98, hot * 0.85) : lerp(baseL, 36, hot * 0.40);

        const mainC = `hsl(${c.h.toFixed(0)} ${sat.toFixed(0)}% ${lit.toFixed(0)}%)`;
        const hiC =
          !isBack && p.isCore
            ? dark
              ? "#ffffff"
              : `hsl(${wrapHue(c.h - 14).toFixed(0)} 92% 76%)`
            : null;
        pushGrain(sx, sy, sz, mainC, hiC, alpha, p.star);
      }

      // PASS 2D：领航十字星头
      for (let i = 0; i < snap.emitters.length; i++) {
        const e = snap.emitters[i]!;
        if (e.retiring) continue;
        const p3 = orbitPos3D(e.mP, e.lam, e.rad, 0, 0, e.yOffset);
        if ((isBack && p3[2] >= -4) || (!isBack && p3[2] < -4)) continue;
        const fade = smoothstep(e.life / 0.18) * smoothstep((e.emitDur - e.life) / 0.22);
        if (fade <= 0.05) continue;
        const [sx, sy, sc] = proj(p3[0], p3[1], p3[2]);
        const c0 = palHSL(pal, 0, dark, e.hueShift);
        const sz = (e.primary ? 5.6 : 4.0) * sc * fade * (1 + 0.12 * Math.sin(t * 14 + e.id));
        const mainC = dark ? "#ffffff" : `hsl(${c0.h.toFixed(0)} 90% 42%)`;
        const hiC = dark ? `hsl(${c0.h.toFixed(0)} 95% 86%)` : "#ffffff";
        pushGrain(sx, sy, sz, mainC, hiC, (isBack ? 0.55 : 0.98) * fade, true);
      }

      // PASS 2E：琢磨 5×7 像素菱晶＋绕转微星环
      if (!isBack && snap.wThink > 0.04) {
        const weight = snap.wThink;
        const rm = snap.reduceMotion ? 0 : 1;
        const [sx, sy, sc] = proj(82, -50 + Math.sin(t * 1.65 * rm) * 3.5, 26);
        const c0 = palHSL(pal, 0.16, dark, 0);
        for (let i = 0; i < 8; i++) {
          const a = t * 1.2 * rm + (i / 8) * Math.PI * 2;
          const ox = Math.cos(a) * 16 * sc;
          const oy = Math.sin(a) * 6.5 * sc;
          const rx = ox * Math.cos(-0.35) - oy * Math.sin(-0.35);
          const ry = ox * Math.sin(-0.35) + oy * Math.cos(-0.35);
          const front = Math.sin(a) >= 0;
          const sz = (front ? 2.4 : 1.5) * sc * weight;
          const c = palHSL(pal, (i % 4) * 0.25, dark, 0);
          pushGrain(
            sx + rx,
            sy + ry,
            sz,
            `hsl(${c.h.toFixed(0)} ${c.s.toFixed(0)}% ${dark ? (front ? 86 : 56) : front ? 44 : 60}%)`,
            null,
            (front ? 0.9 : 0.45) * weight,
            false,
          );
        }
        const u = 2.6 * sc * weight;
        const rows: readonly [number, number, number, number][] = [
          [0, -2, 1, 24],
          [-1, -1, 3, 14],
          [-2, 0, 5, 4],
          [-1, 1, 3, -8],
          [0, 2, 1, -18],
        ];
        for (let r = 0; r < rows.length; r++) {
          const [gx, gy, count, lOff] = rows[r]!;
          for (let k = 0; k < count; k++) {
            const px = sx + (gx + k) * u - u * 0.5;
            const py = sy + gy * u - u * 0.5;
            const shade = lOff + (k === 0 ? 10 : k === count - 1 ? -10 : 0);
            const fill = `hsl(${wrapHue(c0.h + shade * 0.25).toFixed(0)} ${clamp(c0.s - (shade > 15 ? 25 : 0), 15, 98).toFixed(0)}% ${clamp(c0.l + shade, 16, 98).toFixed(0)}%)`;
            pushRect(px, py, u + 0.3, u + 0.3, fill, 0.96 * weight);
          }
        }
      }

      // PASS 2F：竖耳听 6 列 3D 像素频谱柱＋峰值悬停帽
      if (!isBack && snap.wListen > 0.04) {
        const weight = snap.wListen;
        const env = snap.reduceMotion
          ? 0.62
          : 0.45 + 0.28 * Math.sin(t * 2.1) * Math.sin(t * 3.4) + 0.27 * Math.sin(t * 1.3 + 1.7);
        for (let idx = 0; idx < 6; idx++) {
          const side = idx < 3 ? -1 : 1;
          const col = idx % 3;
          const w = snap.reduceMotion
            ? 0.55 - col * 0.1
            : clamp(env * (0.55 + 0.45 * Math.sin(t * 7.2 - col * 1.1 + (side > 0 ? 0.6 : 0))), 0.14, 1);
          const maxCells = 8 - col;
          const litCells = Math.max(1, Math.round(w * maxCells * weight));
          const peakCell = Math.min(maxCells, Math.round((snap.barPeaks[idx] ?? w) * maxCells * weight));
          const x = side * (88 + col * 11.5);
          const z = 18 - col * 10;
          const cellStep = 5.6;
          const baseY = 24;
          for (let cIdx = 0; cIdx < litCells; cIdx++) {
            const u = cIdx / Math.max(1, maxCells - 1);
            const [sx, sy, sc] = proj(x, baseY - cIdx * cellStep, z);
            const colHSL = palHSL(pal, 1 - u, dark, col * 8);
            const sz = 4.1 * sc;
            const isTop = cIdx === litCells - 1;
            const mainC = `hsl(${colHSL.h.toFixed(0)} ${(isTop && dark ? 35 : colHSL.s).toFixed(0)}% ${(isTop ? (dark ? 94 : 40) : colHSL.l).toFixed(0)}%)`;
            const hiC = dark ? "#ffffff" : `hsl(${colHSL.h.toFixed(0)} 90% 76%)`;
            pushGrain(sx, sy, sz, mainC, hiC, 0.94 * weight, false);
          }
          if (peakCell > litCells) {
            const [sx, sy, sc] = proj(x, baseY - peakCell * cellStep, z);
            const colHSL = palHSL(pal, 0, dark, col * 8);
            pushGrain(
              sx,
              sy,
              3.8 * sc,
              dark ? "#ffffff" : `hsl(${colHSL.h.toFixed(0)} 90% 42%)`,
              null,
              0.9 * weight,
              false,
            );
          }
        }
      }

      // PASS 2G：休息像素 Zzz
      if (!isBack && snap.wRest > 0.05) {
        const wRest = snap.wRest;
        const rm = snap.reduceMotion ? 0 : 1;
        for (let k = 0; k < 2; k++) {
          const u = snap.reduceMotion ? 0.35 + k * 0.32 : (t * 0.2 + k * 0.5) % 1;
          const cx = 62 + u * 36 + Math.sin(u * 4.5) * 5;
          const cy = -24 - u * 64;
          const cz = 22 - u * 14;
          const scMul = 0.65 + u * 0.38;
          const op = smoothstep(u / 0.18) * smoothstep((1 - u) / 0.26) * 0.9 * wRest;
          const m = rotMat(-0.28 + Math.sin(t * 0.8 + k) * 0.14 * rm, 0.2, -0.08);
          for (let i = 0; i < PIXEL_Z.length; i++) {
            const pt = PIXEL_Z[i]!;
            const [wx, wy, wz] = applyM(m, pt[0] * 4.4 * scMul, pt[1] * 4.4 * scMul, 0);
            const [sx, sy, sc] = proj(cx + wx, cy + wy, cz + wz);
            const c = palHSL(pal, i / (PIXEL_Z.length - 1), dark, 0, "sleep");
            const sz = 3.2 * scMul * sc;
            pushGrain(
              sx,
              sy,
              sz,
              `hsl(${c.h.toFixed(0)} ${c.s.toFixed(0)}% ${c.l.toFixed(0)}%)`,
              dark ? "#e8f2ff" : null,
              op,
              false,
            );
          }
        }
      }

      // PASS 2H：自由爆发像素微粒
      for (let i = 0; i < layerDust.length; i++) {
        const p = layerDust[i]!;
        const u = p.life / p.max;
        const tw = 0.78 + 0.22 * Math.sin(t * 16 + p.seed);
        const a =
          (u < 0.12 ? u / 0.12 : Math.pow(1 - (u - 0.12) / 0.88, 1.35)) *
          tw *
          (isBack ? 0.48 : 0.96);
        const [sx, sy, sc] = proj(p.x, p.y, p.z);
        const sz = p.size * sc * (dark ? 1.0 : 1.12) * lerp(1.05, 0.32, u);
        const c = palHSL(pal, p.uHue, dark, 0, p.tint);
        const mainC = dark
          ? `hsl(${c.h.toFixed(0)} ${(c.s * (1 - p.hot * 0.55)).toFixed(0)}% ${lerp(c.l, 98, p.hot * 0.72).toFixed(0)}%)`
          : `hsl(${c.h.toFixed(0)} ${Math.min(96, c.s + 8).toFixed(0)}% ${clamp(c.l - 6, 24, 52).toFixed(0)}%)`;
        const hiC = dark ? "#ffffff" : `hsl(${c.h.toFixed(0)} 90% 78%)`;
        pushGrain(sx, sy, sz, mainC, hiC, a, p.star);
      }

      for (let i = haloIdx; i < pool.halos.length; i++) pool.halos[i]!.style.display = "none";
      for (let i = lineIdx; i < pool.lines.length; i++) pool.lines[i]!.style.display = "none";
      for (let i = rectIdx; i < pool.rects.length; i++) pool.rects[i]!.style.display = "none";
      return true;
    }
    
    