import { describe, expect, it } from "vitest";
    import {
      CAT_PALETTES,
      CAT_VARIANTS,
      VolumetricCatEngine,
      normalizePalette,
      normalizeVariant,
    } from "../src/cat3d/engine";
    import { parseChatFeed, parseConfigView } from "../src/model/admin";

    describe("3D 猫头变体、体素色环与后端持久化字段", () => {
      it("6 款变体均可稳定计算 3D 轮廓路径且非法值回退 classic", () => {
        expect(CAT_VARIANTS.map((v) => v.id)).toEqual(["classic", "fold", "ahoge", "round", "flop", "lynx"]);
        expect(normalizeVariant("flop")).toBe("flop");
        expect(normalizeVariant("unknown")).toBe("classic");
        expect(normalizeVariant(null)).toBe("classic");
        const paths = new Set<string>();
        for (const v of CAT_VARIANTS) {
          const eng = new VolumetricCatEngine();
          eng.setVariant(v.id);
          eng.setMood("idle", true);
          eng.step(0.2);
          const frame = eng.computeFrame(16);
          expect(frame.silPath.startsWith("M")).toBe(true);
          expect(frame.silPath.endsWith("Z")).toBe(true);
          expect(frame.eyes).toHaveLength(2);
          paths.add(frame.silPath);
        }
        expect(paths.size).toBe(6);
      });

      it("呆毛小耳连续转头时，发梢不会跳回额头", () => {
        const eng = new VolumetricCatEngine();
        eng.setVariant("ahoge");
        for (const axis of ["roll", "yaw", "pitch"] as const) {
          let previous: number[] | undefined;
          let maxDelta = 0;
          for (let step = -200; step <= 200; step++) {
            eng[axis].x = step * 0.002;
            const path = eng.computeFrame(0).silPath;
            const points = path.match(/-?\d+\.\d+/g)!.map(Number);
            if (previous) {
              for (let i = 0; i < points.length; i++) {
                maxDelta = Math.max(maxDelta, Math.abs(points[i]! - previous[i]!));
              }
            }
            previous = points;
          }
          expect(maxDelta, axis).toBeLessThan(1);
          eng[axis].x = 0;
        }
      });

      it("5 套色环可稳定校验且干活态持续生成前后遮挡的实心 3D 体素方块", () => {
        expect(CAT_PALETTES.map((p) => p.id)).toEqual(["cobalt", "dusk", "coral", "glacial", "ember"]);
        expect(normalizePalette("dusk")).toBe("dusk");
        expect(normalizePalette("rainbow-ktv")).toBe("cobalt");
        expect(normalizePalette(undefined)).toBe("cobalt");

        const eng = new VolumetricCatEngine();
        eng.setPalette("dusk");
        eng.setMood("loading", true);
        eng.step(0.8);
        const frame = eng.computeFrame(0);
        expect(frame.paletteId).toBe("dusk");
        expect(frame.backCubes.length + frame.frontCubes.length).toBeGreaterThan(20);
      });

      it("parseChatFeed 与 parseConfigView 正确解析 mascot_variant / mascot_palette 并向后兼容缺省字段", () => {
        const feed = parseChatFeed({
          console_enabled: true,
          character_name: "杰瑞喵",
          mascot_variant: "ahoge",
          mascot_palette: "coral",
          foreground_busy: false,
          can_process: true,
          inputs: [],
          actions: [],
        });
        expect(feed.mascot_variant).toBe("ahoge");
        expect(feed.mascot_palette).toBe("coral");

        const feedLegacy = parseChatFeed({
          console_enabled: true,
          character_name: "杰瑞喵",
          foreground_busy: false,
          can_process: true,
          inputs: [],
          actions: [],
        });
        expect(feedLegacy.mascot_palette).toBe("cobalt");

        const cfg = parseConfigView({
          available: true,
          config_path: "purrcept.toml",
          config_name: "purrcept.toml",
          revision: "rev1",
          validation_error: null,
          placeholder_warnings: [],
          general: { data_dir: ".", console: true, web_enabled: true, web_port: 8765, log_level: "INFO" },
          subject: {
            foreground: "main",
            attention: "",
            proactive_thinking: true,
            proactive_idle_seconds: 600,
            character: {
              name: "杰瑞喵",
              one_line: "",
              persona: "",
              relationship: "",
              speech_style: "",
              notes: "",
              mascot_variant: "lynx",
              mascot_palette: "glacial",
            },
          },
          storage: {},
          models: [],
          plugins: [],
          plugin_catalog: [],
          raw_toml: "",
        });
        expect(cfg.available && cfg.subject.character.mascot_variant).toBe("lynx");
        expect(cfg.available && cfg.subject.character.mascot_palette).toBe("glacial");
      });

          it("3D 像素粒子星流支持配置项切换，并在干活/互动/降噪模式下行为正确", () => {
            const eng = new VolumetricCatEngine();
            expect(eng.pixelVfx.config.withFilament).toBe(true);
            expect(eng.pixelVfx.config.density).toBe(1.0);

            eng.setPixelVfxConfig({ withFilament: false, density: 1.25 });
            expect(eng.pixelVfx.config.withFilament).toBe(false);
            expect(eng.pixelVfx.config.density).toBe(1.25);

            eng.setMood("idle", true);
            eng.poke();
            eng.step(0.18);
            const framePoke = eng.computeFrame(0);
            expect(framePoke.pixelVfx.freeDust.length).toBeGreaterThan(0);
            expect(framePoke.pixelVfx.emitters.length).toBeGreaterThan(0);
            expect(framePoke.pixelVfx.rings.length).toBeGreaterThan(0);

            eng.setReduceMotion(true);
            const frameRm = eng.computeFrame(0);
            expect(frameRm.pixelVfx.particles.length).toBe(0);
            expect(frameRm.pixelVfx.freeDust.length).toBe(0);
          });
    

          it("长时间挂机与反复切态后发射器正常回收、半径受控且切回 idle 可彻底休眠", () => {
            const eng = new VolumetricCatEngine();
            const moods = ["thinking", "loading", "idle", "listening", "thinking", "idle"] as const;
            for (let cycle = 0; cycle < 18; cycle++) {
              eng.setMood(moods[cycle % moods.length]!);
              for (let step = 0; step < 600; step++) {
                eng.step(0.05);
              }
              expect(eng.pixelVfx.emitters.length).toBeLessThanOrEqual(4);
              for (const e of eng.pixelVfx.emitters) {
                expect(e.rad).toBeLessThanOrEqual(165);
              }
              for (const p of eng.pixelVfx.particles) {
                expect(p.z).toBeLessThan(320);
              }
            }
            eng.setMood("idle");
            for (let step = 0; step < 120; step++) {
              eng.step(0.05);
            }
            expect(eng.pixelVfx.emitters.length).toBe(0);
            expect(eng.pixelVfx.particles.length).toBe(0);
            expect(eng.pixelVfx.isActive()).toBe(false);
          });
    
    });
