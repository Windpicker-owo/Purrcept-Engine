/** 视图模型的纯函数边界：状态推导、待处理、路由、时间线与真后台数据契约校验。 */
import { describe, expect, it } from "vitest";
import type { Entry } from "../src/client";
import type { Action, Device, Snapshot } from "../src/contracts";
import { parseChatFeed, parseConfigView, parseNotebooksOverview, parseStorageCleanResult, parseStorageStats } from "../src/model/admin";
import { parseInlineMarkdown, parseNotebookMarkdown } from "../src/model/markdown";
import { agentView } from "../src/model/agent";
import { attentionItems } from "../src/model/attention";
import { chatTimeline, stimulusPreview } from "../src/model/chat-timeline";
import { deviceSummary } from "../src/model/devices";
import { summarizePath } from "../src/model/home-path";
import { capabilityName } from "../src/model/names";
import { parseRoute, routeHref } from "../src/model/routes";
import { timelineItems } from "../src/model/timeline";
import { host, paused, request } from "./fixtures";

function action(state: string, calls: [string, string][], id = "action-1", created = 10): Action {
  return {
    action_id: id,
    state,
    created_at: created,
    finished_at: null,
    error: null,
    calls: calls.map(([path, callState], index) => ({
      call_id: `${id}-call-${index}`,
      path,
      state: callState,
      started_at: created,
      finished_at: null,
      error_type: null,
      error: null,
      result: null,
      media_count: 0,
    })),
  };
}
function device(kind: string, state: Device["state"]): Device {
  return { instance_id: kind, kind, revision: "1", state, controls: [], has_preview: false };
}
function entry(patch: Partial<Entry> = {}): Entry {
  return {
    request: request(),
    title: "连接电脑",
    result: null,
    sending: false,
    unresolved: false,
    rejected: false,
    unavailable: false,
    error: null,
    ...patch,
  };
}

describe("首页行动摘要", () => {
  it("后段未知优先保留，同名调用不合并且原始顺序不变", () => {
    const value = action("failed", [
      ["me.qq.send", "confirmed"],
      ["me.qq.send", "confirmed"],
      ["me.qq.send", "confirmed"],
      ["me.qq.send", "confirmed"],
      ["me.qq.send", "unknown"],
      ["me.qq.send", "started"],
    ]);
    const summary = summarizePath(value);
    expect(summary.visible.map((call) => call.call_id)).toEqual([
      "action-1-call-0",
      "action-1-call-1",
      "action-1-call-4",
      "action-1-call-5",
    ]);
    expect(summary).toMatchObject({ omitted: 2, hiddenAttention: 0 });
  });
  it("超过预算的异常明确计数，空行动没有虚构路径", () => {
    const value = action("failed", Array.from({ length: 6 }, () => ["me.qq.send", "unknown"]));
    expect(summarizePath(value)).toMatchObject({ omitted: 2, hiddenAttention: 2 });
    expect(summarizePath(action("completed", []))).toEqual({ visible: [], omitted: 0, hiddenAttention: 0 });
  });
});

describe("agentView", () => {
  it("主体丧失派发资格时禁止把空闲会话显示为安静待命", () => {
    const base = host();
    const failed = { ...base, health: { ...base.health, can_process: false } };
    expect(agentView(failed, true, [])).toMatchObject({ state: "failed", headline: "主体已停止处理" });
    const partial = {
      ...base,
      health: {
        ...base.health,
        components: [
          {
            component: "memory",
            state: "failed",
            failed_at: 1,
            error_id: "fault",
            error_code: "component_failed",
            error_type: "LookupError",
            can_process: false,
          },
        ],
      },
    };
    expect(agentView(partial, true, []).headline).toBe("部分后台工作已暂停");
  });
  it("断线时不把旧快照当作当前状态", () => {
    expect(agentView(host(), false, []).state).toBe("warning");
    expect(agentView(null, false, []).headline).toContain("还没有连上");
  });
  it("存储不可用优先于一切运行状态", () => {
    const s: Snapshot = {
      ...host(),
      authority_available: false,
      recent_actions: [action("running", [["me.qq.send", "started"]])],
    };
    expect(agentView(s, true, []).state).toBe("failed");
  });
  it("在途行动显示涉及的对象并把视线交给行动路径", () => {
    const s: Snapshot = {
      ...host(),
      recent_actions: [
        action("running", [
          ["me.qq.send_message", "confirmed"],
          ["me.notebook.write", "started"],
        ]),
      ],
    };
    const view = agentView(s, true, []);
    expect(view).toMatchObject({ state: "acting", headline: "正在使用QQ、笔记", focus: "path" });
    expect(view.detail).toContain("1 项已完成");
  });
  it("前台忙碌是思考，积压输入是感知，空闲时不伪造活动", () => {
    const base = host();
    expect(agentView({ ...base, foreground: { ...base.foreground!, busy: true } }, true, []).state).toBe("reasoning");
    expect(agentView({ ...base, pending_inputs: [{ stage: "attention", count: 2, logical_bytes: 10 }] }, true, []).state).toBe(
      "perceiving",
    );
    expect(agentView({ ...base, pending_inputs: [{ stage: "submitted", count: 2, logical_bytes: 10 }] }, true, []).state).toBe("idle");
    expect(agentView(base, true, []).state).toBe("idle");
  });
  it("只有需要用户本人处理的事项才进入等你确认", () => {
    const s: Snapshot = { ...host(), activities: [{ ...paused, needs_reconciliation: true }] };
    expect(agentView(s, true, attentionItems(s, [])).state).toBe("idle");
    const unknown: Snapshot = { ...host(), recent_actions: [action("completed", [["me.qq.send", "unknown"]])] };
    expect(agentView(unknown, true, attentionItems(unknown, [])).state).toBe("waiting-user");
  });
  it("缺少前台会话时如实提示而不是显示空闲", () => {
    expect(agentView({ ...host(), foreground: null }, true, []).headline).toBe("主体状态未提供");
  });
});

describe("attentionItems", () => {
  it("组件故障进入可导航的待处理事项，不只留在空闲状态文案中", () => {
    const s = host();
    s.health.components = [
      {
        component: "memory",
        state: "failed",
        failed_at: 1,
        error_id: "fault",
        error_code: "component_failed",
        error_type: "LookupError",
        can_process: false,
      },
    ];
    expect(attentionItems(s, []).find((item) => item.id === "component-health")).toMatchObject({
      title: "部分后台工作已暂停",
      route: { page: "system", id: null },
      needsUser: true,
    });
  });
  it("汇总存储、设备、未知结果、活动与容量", () => {
    const s: Snapshot = {
      ...host(),
      authority_available: false,
      devices: [device("qq", { state: "exhausted" }), device("audio", { state: "stopped" })],
      recent_actions: [
        action("completed", [
          ["me.qq.send", "unknown"],
          ["me.qq.send", "confirmed"],
        ]),
      ],
      activities: [{ ...paused, state: "budget_exhausted" }],
      pending_inputs: [{ stage: "attention", count: 8, logical_bytes: 10 }],
    };
    const ids = attentionItems(s, []).map((item) => item.id);
    expect(ids).toEqual(["storage", "device:qq", "action:action-1", "activity:activity-1:budget", "capacity"]);
    expect(attentionItems(s, []).find((item) => item.id === "action:action-1")?.impact).toContain("不会自动重做");
  });
  it("只收录当前宿主实例的未决控制", () => {
    const current = entry({ unresolved: true, error: "网络中断" });
    const old = entry({ unresolved: true, request: { ...request(), request_id: "old", instance_id: "host-0" } });
    expect(attentionItems(host(), [current, old]).map((item) => item.id)).toEqual(["control:request-1"]);
    expect(attentionItems(host(), [entry({ unresolved: true, sending: true })])).toEqual([]);
  });
  it("没有快照时不推导任何事项", () => {
    expect(attentionItems(null, [entry({ rejected: true })])).toEqual([]);
  });
});

describe("voice device facts", () => {
  it("收音处理失败不能显示成回应，原声不可用时给出文字模式入口", () => {
    const lines = deviceSummary(
      device("voice_input", {
        mode: "audio",
        device: 5,
        devices: [{ index: 5, name: "测试麦克风" }],
        audio_ready: false,
        latest_input: { processing_stage: "failed" },
      }),
    );
    expect(lines).toContain("收音设备：测试麦克风");
    expect(lines).toContain("最近一句处理失败，不能视为已经回应");
    expect(lines).toContain("直接听原声尚未就绪，请选择“识别成文字”");
  });
  it("语音准备不等于已播放，输入处理完成不等于已发声", () => {
    expect(deviceSummary(device("audio", { active: { stage: "synthesizing", started: false } }))).toContain("正在准备语音，尚未开始播放");
    expect(deviceSummary(device("audio", { active: { started: true } }))).toContain("播放器已开始输出");
    expect(deviceSummary(device("voice_input", { latest_input: { processing_stage: "processed" } }))).toContain(
      "最近一句已处理；是否发声以语音输出状态为准",
    );
  });
});

describe("routes and admin contracts", () => {
  it("按每条刺激的唤醒信号降噪，全部展开也不展示其他目的地的外发正文", () => {
    const stamp = "2026-11-15T00:00:00Z";
    const input = {
      adapter_id: "garden", conversation_id: "room", event_kind: "soil",
      text: "读数", received_at: stamp, occurred_at: stamp, stage: "processed", minimum_wake: false,
    };
    const reply = { state: "confirmed", channel: "console", path: "me.console.output", text: "收到", truncated: false };
    const feed = parseChatFeed({
      character_name: "小咕", foreground_busy: false, can_process: true, console_enabled: true,
      inputs: [
        { ...input, input_id: "a", stage: "foreground", reason: "trusted.batch_wake" },
        { ...input, input_id: "b", adapter_id: "mic", event_kind: "speech_started", minimum_wake: true },
        { ...input, input_id: "c", disposition: "observe", minimum_wake: true },
        { ...input, input_id: "d", disposition: "wake" },
        { ...input, input_id: "e", minimum_wake: true },
        { ...input, input_id: "f", adapter_id: "console", conversation_id: "web-admin" },
      ],
      actions: [{
        ...action("completed", [["me.qq.send", "confirmed"]], "one", Date.parse(stamp) / 1000 + 1),
        replies: [
          { ...reply, call_id: "web" },
          { ...reply, call_id: "attempt", state: "unknown" },
          { ...reply, call_id: "out", path: "me.qq.send", channel: "qq", text: "外发" },
          { ...reply, call_id: "voice", path: "me.microphone.speak", channel: "voice", text: "语音" },
        ],
      }],
    });
    expect(feed.actions[0]!.replies.map((item) => item.call_id)).toEqual(["web"]);
    const calm = chatTimeline(feed, "calm");
    expect(calm.map((row) => row.kind)).toEqual(["ambient", "notice", "user", "action"]);
    expect(calm[0]).toMatchObject({ count: 3, groups: [{ source: "room" }, { channel: "收音" }] });
    expect(calm[1]).toMatchObject({ group: { items: [{ input_id: "d" }, { input_id: "e" }] } });
    expect(calm[3]).toMatchObject({ action: { calls: [] } });
    expect(chatTimeline(feed, "dialogue").map((row) => row.kind)).toEqual(["user", "action"]);
    expect(chatTimeline(feed, "all")).toHaveLength(7);
    expect(stimulusPreview({ ...feed.inputs[0]!, event_kind: "clock.alarm.fired", text: '{"message":"喝水"}' })).toBe("喝水");
  });

  it("解析与生成可往返的深链（含对话、记忆与调音室子路由）", () => {
    const route = { page: "devices" as const, id: "qq:main/1" };
    expect(parseRoute(routeHref(route))).toEqual(route);
    expect(parseRoute("#/chat")).toEqual({ page: "chat", id: null });
    expect(parseRoute("#/memory/journal%2F2026-11-15.md")).toEqual({ page: "memory", id: "journal/2026-11-15.md" });
    expect(parseRoute("#/devices/studio")).toEqual({ page: "devices", id: "studio" });
    expect(parseRoute("")).toEqual({ page: "home", id: null });
    expect(parseRoute("#/unknown/x")).toEqual({ page: "home", id: null });
    expect(parseRoute("#/timeline/%E0%A4%A")).toEqual({ page: "timeline", id: null });
  });
  it("校验对话流水、配置视图与笔记本概览契约", () => {
    const feed = parseChatFeed({
      console_enabled: true,
      character_name: "杰瑞喵",
      foreground_busy: false,
      can_process: true,
      inputs: [
        {
          input_id: "i1",
          adapter_id: "console",
          conversation_id: "web-admin",
          display_name: "拾风",
          text: "你好",
          occurred_at: "2026-11-15T00:00:00Z",
          received_at: "2026-11-15T00:00:00Z",
          stage: "processed",
          reason: null,
          turn_id: "t1",
        },
      ],
      actions: [],
    });
    expect(feed.character_name).toBe("杰瑞喵");
    expect(parseConfigView({ available: false, message: "嵌入模式" }).available).toBe(false);
    const fullCfg = parseConfigView({
      available: true,
      schema_version: 2,
      config_name: "purrcept.toml",
      revision: "rev-1",
      validation_error: null,
      placeholder_warnings: ["models.main.model 仍为模板占位值"],
      general: { data_dir: ".purrcept-engine", console: true, web_enabled: true, web_port: 8765, log_level: "INFO" },
      subject: {
        foreground: "main",
        attention: "fast",
        proactive_thinking: false,
        proactive_idle_seconds: 300,
        character: { name: "小咕", one_line: "", persona: "", relationship: "", speech_style: "", notes: "" },
      },
      storage: {
        history_retention_days: 30,
        evidence_ttl_hours: 12,
        evidence_max_mb: 16,
        media_retention_days: 7,
        audio_retention_days: 2,
        media_max_mb: 256,
        debug_trace_max_count: 50,
        debug_trace_max_mb: 16,
        debug_trace_ttl_hours: 24,
        maintenance_interval_minutes: 10,
      },
      models: [
        {
          name: "main",
          kind: "generation",
          model: "openai/gpt-4.1",
          api_base: "https://api.openai.com/v1",
          proxy: "http://127.0.0.1:7890",
          api_key_hint: "环境变量：${OPENAI_API_KEY}",
          env_expr: "${OPENAI_API_KEY}",
          has_api_key: true,
          supports_contents: ["text", "image", "audio"],
          context_window: 128000,
          max_output_tokens: 4096,
          input_limit: null,
          reasoning_effort: "medium",
        },
        {
          name: "fast",
          kind: "decision",
          model: "openrouter/typesafe/jev-1.13",
          api_base: "",
          proxy: "",
          api_key_hint: "已设置",
          env_expr: null,
          has_api_key: true,
          supports_contents: ["text", "image", "audio"],
          context_window: 64000,
          max_output_tokens: 4096,
          input_limit: 12000,
          reasoning_effort: "",
        },
      ],
      plugins: [],
      plugin_catalog: [
        {
          name: "notebook",
          title: "随身笔记",
          capability_prefix: "me.notebook.*",
          extra: null,
          summary: "Markdown 手账",
          key_fields: [["notebook_dir", "笔记根目录"]],
          default_config: { notebook_dir: "notes" },
          snippet: "[[plugins]]",
        },
      ],
      raw_toml: "schema_version = 2\n",
    });
    expect(fullCfg.available).toBe(true);
    if (fullCfg.available) {
      expect(fullCfg.placeholder_warnings).toHaveLength(1);
      expect(fullCfg.storage.history_retention_days).toBe(30);
      expect(fullCfg.models[0]?.proxy).toBe("http://127.0.0.1:7890");
      expect(fullCfg.models[0]?.reasoning_effort).toBe("medium");
      expect(fullCfg.models[1]?.supports_contents).toEqual(["text", "image"]);
      expect(fullCfg.plugin_catalog[0]?.key_fields).toEqual([["notebook_dir", "笔记根目录"]]);
    }
    const nb = parseNotebooksOverview({
      available: true,
      instances: [{ instance_id: "notebook", root_dir: "notes", exists: true, total_files: 250, truncated: true, files: [] }],
    });
    expect(nb.instances[0]?.truncated).toBe(true);
    expect(nb.instances[0]?.total_files).toBe(250);

    const stats = parseStorageStats({
      db_bytes: 2048,
      wal_bytes: 512,
      logical_db_bytes: 2048,
      freelist_pages: 4,
      freelist_bytes: 16384,
      media_disk_bytes: 4096,
      media_count: 3,
      pinned_media_count: 1,
      debug_trace_bytes: 256,
      journal_mode: "wal",
      auto_vacuum: 2,
      table_counts: { inputs: 10 },
      top_tables: [{ name: "inputs", bytes: 1024 }],
    });
    expect(stats.media_count).toBe(3);
    const cleaned = parseStorageCleanResult({
      report: {
        ran_at: 100,
        deleted_evidence_items: 2,
        deleted_evidence_slices: 1,
        deleted_debug_traces: 3,
        deleted_debug_trace_bytes: 120,
        deleted_media_files: 1,
        deleted_media_bytes: 1024,
        deleted_history_rows: 5,
        incremental_vacuum_pages: 4,
        freelist_pages_before: 4,
        freelist_pages_after: 0,
        db_bytes_after: 1024,
        wal_bytes_after: 0,
        media_disk_bytes_after: 3072,
      },
      stats,
    });
    expect(cleaned.report.deleted_history_rows).toBe(5);
  });

  it("安全解析手账 Markdown 的表格与行内样式，拒绝不安全链接协议", () => {
    const md = [
      "---",
      "name: 测试卡",
      "---",
      "# 标题",
      "| 项目 | 状态 |",
      "| --- | --- |",
      "| **核心** | `正常` |",
      "",
      "支持 *斜体*、**加粗**、`snake_case_var`、[安全链接](https://example.com) 与 [恶意](javascript:alert(1))。",
    ].join("\n");
    const parsed = parseNotebookMarkdown(md);
    expect(parsed.meta).toEqual([["name", "测试卡"]]);
    expect(parsed.blocks.some((b) => b.kind === "table" && b.headers.length === 2 && b.rows.length === 1)).toBe(true);
    const inline = parseInlineMarkdown("测试 **粗体** *斜体* `code` snake_case [官网](https://example.com) [坏](javascript:alert(1))");
    expect(inline.some((n) => n.kind === "bold")).toBe(true);
    expect(inline.some((n) => n.kind === "italic")).toBe(true);
    expect(inline.some((n) => n.kind === "code" && n.text === "code")).toBe(true);
    expect(inline.some((n) => n.kind === "link" && n.href === "https://example.com" && n.external)).toBe(true);
    expect(inline.some((n) => n.kind === "link" && n.href.includes("javascript"))).toBe(false);
  });
});

describe("names and timeline", () => {
  it("能力路径优先按已装配实例命名，未知命名空间保持原文", () => {
    const s: Snapshot = { ...host(), devices: [{ ...device("qq", {}), instance_id: "friends" }] };
    expect(capabilityName("me.friends.send", s)).toBe("QQ");
    expect(capabilityName("me.browser.open", s)).toBe("浏览器");
    expect(capabilityName("me.custom_tool.run", s)).toBe("custom_tool");
  });
  it("合并行动与控制并按时间倒序，未受理的控制排在最前", () => {
    const s: Snapshot = {
      ...host(),
      recent_actions: [action("completed", [], "a2", 20), action("completed", [["me.qq.send", "unknown"]], "a1", 10)],
    };
    const items = timelineItems(s, [entry()], "all");
    expect(items.map((item) => item.id)).toEqual(["control:request-1", "a2", "a1"]);
    expect(timelineItems(s, [entry()], "check").map((item) => item.id)).toEqual(["a1"]);
    expect(timelineItems(s, [entry()], "controls")).toHaveLength(1);
    expect(items[1]?.title).toBe("一次没有外部操作的行动");
  });
});
