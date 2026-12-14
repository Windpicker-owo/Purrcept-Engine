import { describe, expect, it } from "vitest";
import { CAT_VARIANTS, VolumetricCatEngine, normalizeVariant } from "../src/cat3d/engine";
import { parseChatFeed, parseConfigView } from "../src/model/admin";

describe("3D 猫头变体与后端持久化字段", () => {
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

  it("parseChatFeed 与 parseConfigView 正确解析 mascot_variant 并向后兼容缺省字段", () => {
    const feed = parseChatFeed({
      console_enabled: true, character_name: "杰瑞喵", mascot_variant: "ahoge",
      foreground_busy: false, can_process: true, inputs: [], actions: [],
    });
    expect(feed.mascot_variant).toBe("ahoge");
    const cfg = parseConfigView({
      available: true, config_path: "purrcept.toml", config_name: "purrcept.toml", revision: "rev1",
      validation_error: null, placeholder_warnings: [],
      general: { data_dir: ".", console: true, web_enabled: true, web_port: 8765, log_level: "INFO" },
      subject: { foreground: "main", attention: "", proactive_thinking: true, proactive_idle_seconds: 600, character: { name: "杰瑞喵", one_line: "", persona: "", relationship: "", speech_style: "", notes: "", mascot_variant: "lynx" } },
      storage: {}, models: [], plugins: [], plugin_catalog: [], raw_toml: "",
    });
    expect(cfg.available && cfg.subject.character.mascot_variant).toBe("lynx");
  });
});
