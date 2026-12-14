/**
 * 配置中心、存储维护与系统健康：
 * 可视化编辑人设、模型（含代理/多模态/推理强度）、13 个内置插件与存储保留策略并无损写回 purrcept.toml，
 * 同时提供存储体积监控、一键清理与核心运行健康状态。
 */
import { useEffect, useState, type FormEvent, type ReactElement } from "react";
import { Button, Feedback, Field, Switch } from "@purrcept/cel";
import type { ConfigAlert } from "../App";
import { CAT_VARIANTS, type MascotVariant } from "../cat3d/engine";
import type { PanelClient, PanelState } from "../client";
import { jsonObject } from "../contracts";
import {
  DEFAULT_CONFIG_STORAGE,
  type ConfigGeneral,
  type ConfigModelItem,
  type ConfigPluginItem,
  type ConfigStorage,
  type ConfigSubject,
  type ConfigView,
  type ContentSupport,
  type MaintenanceReport,
  type PluginCatalogItem,
  type StorageStats,
} from "../model/admin";
import { targetReason } from "../model/controls";
import type { Route } from "../model/routes";
import { mark } from "../semantics";
import { duration, EmptyNote, FilterPill, formatBytes, PageHeading, Section, StateMark, TechDetails } from "../ui/common";

type SettingsTab = "persona" | "models" | "storage" | "raw";

const COMPONENT_LABELS: Readonly<Record<string, string>> = {
  startup: "启动引导",
  storage: "本地数据库",
  input_handoff: "输入调度",
  maintenance: "后台维护",
  foreground: "主脑循环",
  background: "后台记忆整理",
};

const STORAGE_FIELDS: readonly {
  readonly key: keyof ConfigStorage;
  readonly label: string;
  readonly description: string;
  readonly min: number;
}[] = [
  { key: "history_retention_days", label: "历史记录保留天数（history_retention_days）", description: "超过该天数的已完结对话、行动与控制记录会被定期清理（天）。", min: 1 },
  { key: "evidence_ttl_hours", label: "临时证据保留时长（evidence_ttl_hours）", description: "未被笔记或人工审查引用的证据快照保留小时数。", min: 1 },
  { key: "evidence_max_mb", label: "证据表体积上限（evidence_max_mb）", description: "证据表超出该 MB 预算时按时间优先清理最旧记录。", min: 1 },
  { key: "media_retention_days", label: "外置图片保留天数（media_retention_days）", description: "未固定的历史图片附件在磁盘保留天数（表情包、手机头像等受保护）。", min: 1 },
  { key: "audio_retention_days", label: "临时音频保留天数（audio_retention_days）", description: "未固定的语音/收音媒体在磁盘保留天数。", min: 1 },
  { key: "media_max_mb", label: "外置媒体总上限（media_max_mb）", description: "外置媒体目录超过该 MB 预算时自动按 LRU 淘汰最旧未固定文件。", min: 1 },
  { key: "debug_trace_max_count", label: "调试追踪最大条数（debug_trace_max_count）", description: "压缩调试环形缓冲最多保留的近期模型请求条数（0 表示不留存）。", min: 0 },
  { key: "debug_trace_max_mb", label: "调试追踪体积上限（debug_trace_max_mb）", description: "压缩调试缓冲占用数据库空间上限（MB，0 表示不留存）。", min: 0 },
  { key: "debug_trace_ttl_hours", label: "调试追踪保留时长（debug_trace_ttl_hours）", description: "单条压缩调试追踪的最长保留小时数。", min: 1 },
  { key: "maintenance_interval_minutes", label: "自动清理周期（maintenance_interval_minutes）", description: "后台每隔多少分钟执行一次低开销过期清理与增量空间回收。", min: 1 },
];

const CONTENT_LABELS: Readonly<Record<ContentSupport, string>> = {
  text: "文本（text）",
  image: "图片（image）",
  audio: "音频（audio）",
};

const STANDARD_EFFORTS = ["", "low", "medium", "high"] as const;

export function System({
  state,
  client,
  onBotNameChange,
  onMascotVariantChange,
  onConfigAlertChange,
  go,
}: {
  state: PanelState;
  client: PanelClient;
  onBotNameChange?: (name: string) => void;
  onMascotVariantChange?: (variant: MascotVariant) => void;
  onConfigAlertChange?: (alert: ConfigAlert | null) => void;
  go: (route: Route) => void;
}): ReactElement {
  const [tab, setTab] = useState<SettingsTab>("persona");
  const [configView, setConfigView] = useState<ConfigView | null>(null);
  const [general, setGeneral] = useState<ConfigGeneral | null>(null);
  const [subject, setSubject] = useState<ConfigSubject | null>(null);
  const [storagePolicy, setStoragePolicy] = useState<ConfigStorage>({ ...DEFAULT_CONFIG_STORAGE });
  const [models, setModels] = useState<ConfigModelItem[]>([]);
  const [plugins, setPlugins] = useState<ConfigPluginItem[]>([]);
  const [pluginJsonDrafts, setPluginJsonDrafts] = useState<Record<number, string>>({});
  const [rawToml, setRawToml] = useState("");
  const [selectedCatalog, setSelectedCatalog] = useState("");
  const [saving, setSaving] = useState(false);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  const [storageStats, setStorageStats] = useState<StorageStats | null>(null);
  const [storageLoading, setStorageLoading] = useState(false);
  const [storageCleaning, setStorageCleaning] = useState(false);
  const [storageError, setStorageError] = useState<string | null>(null);
  const [lastCleanReport, setLastCleanReport] = useState<MaintenanceReport | null>(null);

  const hydrate = (res: ConfigView): void => {
    setConfigView(res);
    if (!res.available) {
      onConfigAlertChange?.(null);
      return;
    }
    setGeneral(structuredClone(res.general));
    setSubject(structuredClone(res.subject));
    setStoragePolicy(structuredClone(res.storage));
    setModels(structuredClone(res.models));
    setPlugins(structuredClone(res.plugins));
    const drafts: Record<number, string> = {};
    res.plugins.forEach((p, idx) => {
      drafts[idx] = JSON.stringify(p.config, null, 2);
    });
    setPluginJsonDrafts(drafts);
    setRawToml(res.raw_toml);
    onBotNameChange?.(res.subject.character.name.trim());
    onMascotVariantChange?.(res.subject.character.mascot_variant);
    if (res.validation_error || res.placeholder_warnings.length > 0) {
      onConfigAlertChange?.({
        validationError: res.validation_error,
        placeholderWarnings: res.placeholder_warnings,
      });
    } else {
      onConfigAlertChange?.(null);
    }
  };

  const load = async (): Promise<void> => {
    setLoading(true);
    try {
      const res = await client.loadConfig();
      hydrate(res);
      setError(null);
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : "读取 purrcept.toml 失败。");
    } finally {
      setLoading(false);
    }
  };

  const loadStorageStats = async (): Promise<void> => {
    setStorageLoading(true);
    try {
      const stats = await client.storageStats();
      setStorageStats(stats);
      setStorageError(null);
    } catch (err: unknown) {
      setStorageError(err instanceof Error ? err.message : "读取存储状态失败。");
    } finally {
      setStorageLoading(false);
    }
  };

  useEffect(() => {
    void load();
  }, [client]);

  useEffect(() => {
    if (state.online) {
      void loadStorageStats();
    }
  }, [client, state.online, state.snapshot?.instance_id]);

  const handleCleanStorage = async (): Promise<void> => {
    if (storageCleaning || !state.online) return;
    setStorageCleaning(true);
    setStorageError(null);
    try {
      const result = await client.cleanStorage();
      setStorageStats(result.stats);
      setLastCleanReport(result.report);
    } catch (err: unknown) {
      setStorageError(err instanceof Error ? err.message : "执行过期数据清理失败。");
    } finally {
      setStorageCleaning(false);
    }
  };

  const handleVisualSave = async (event?: FormEvent): Promise<void> => {
    event?.preventDefault();
    if (!configView || !configView.available || !general || !subject || saving) return;
    setSaving(true);
    setError(null);
    setNotice(null);
    try {
      const parsedPlugins: ConfigPluginItem[] = plugins.map((p, idx) => {
        const rawText = (pluginJsonDrafts[idx] ?? "{}").trim() || "{}";
        let parsedCfg: unknown;
        try {
          parsedCfg = JSON.parse(rawText);
        } catch {
          throw new Error(`插件 "${p.instance_id}" 的配置 JSON 语法有误，请检查括号与引号。`);
        }
        return {
          ...p,
          config: jsonObject(parsedCfg, `plugins.${p.instance_id}.config`),
        };
      });

      const res = await client.saveVisualConfig({
        mode: "visual",
        revision: configView.revision,
        general,
        subject,
        storage: storagePolicy,
        models: models.map((m) => ({
          name: m.name.trim(),
          kind: m.kind,
          model: m.model.trim(),
          api_base: m.api_base.trim(),
          proxy: m.proxy.trim(),
          api_key: m.clear_api_key ? "" : (m.new_api_key ?? "").trim(),
          keep_existing_key: !m.clear_api_key && !(m.new_api_key ?? "").trim(),
          supports_contents: m.kind === "decision"
            ? m.supports_contents.filter((c) => c === "text" || c === "image")
            : m.supports_contents,
          context_window: m.context_window,
          max_output_tokens: m.max_output_tokens,
          input_limit: m.kind === "decision" ? m.input_limit ?? 12000 : m.input_limit,
          reasoning_effort: m.kind === "generation" ? m.reasoning_effort.trim() : "",
        })),
        plugins: parsedPlugins,
      });
      hydrate(res);
      setNotice(
        `配置已校验并写回 ${res.available ? res.config_name : "purrcept.toml"}（已自动滚动备份至 config-backups/）。模型、人设、插件与存储策略改动将在下次重启 Engine 后生效。`,
      );
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : "保存配置失败。");
    } finally {
      setSaving(false);
    }
  };

  const handleRawSave = async (): Promise<void> => {
    if (!configView || !configView.available || saving) return;
    setSaving(true);
    setError(null);
    setNotice(null);
    try {
      const res = await client.saveRawConfig(configView.revision, rawToml);
      hydrate(res);
      setNotice("TOML 源码已校验通过并保存（未改动的 ******** 密钥已自动还原为原密钥）。重启 Engine 后生效。");
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : "保存 TOML 源码失败。");
    } finally {
      setSaving(false);
    }
  };

  const addModel = (): void => {
    const idx = models.length + 1;
    setModels([
      ...models,
      {
        name: `model_${idx}`,
        kind: "generation",
        model: "openai/gpt-4.1-mini",
        api_base: "",
        proxy: "",
        api_key_hint: "免密 / 未填写",
        env_expr: null,
        has_api_key: false,
        supports_contents: ["text"],
        context_window: 64000,
        max_output_tokens: 4096,
        input_limit: null,
        reasoning_effort: "",
        new_api_key: "",
      },
    ]);
  };

  const toggleModelContent = (idx: number, kind: ContentSupport): void => {
    if (kind === "text") return;
    const target = models[idx];
    if (!target) return;
    const has = target.supports_contents.includes(kind);
    const next = has
      ? target.supports_contents.filter((item) => item !== kind)
      : [...target.supports_contents, kind];
    const copy = [...models];
    copy[idx] = { ...target, supports_contents: next };
    setModels(copy);
  };

  const addPluginFromCatalog = (catalog: readonly PluginCatalogItem[]): void => {
    const chosen = catalog.find((c) => c.name === selectedCatalog) ?? catalog[0];
    if (!chosen) return;
    let instanceId = chosen.name;
    let suffix = 2;
    while (plugins.some((p) => p.instance_id === instanceId)) {
      instanceId = `${chosen.name}_${suffix++}`;
    }
    const nextIdx = plugins.length;
    const nextPlugin: ConfigPluginItem = {
      instance_id: instanceId,
      entry: chosen.name,
      enabled: true,
      config: structuredClone(chosen.default_config),
    };
    setPlugins([...plugins, nextPlugin]);
    setPluginJsonDrafts({
      ...pluginJsonDrafts,
      [nextIdx]: JSON.stringify(chosen.default_config, null, 2),
    });
  };

  const s = state.snapshot;
  const proactive = s?.proactive_thinking ?? null;
  const proactiveReason =
    targetReason(state, "subject", "set_proactive_thinking") ??
    (proactive === null ? "当前没有启用主脑。" : undefined);
  const failedComponents = s?.health.components.filter((item) => item.state === "failed") ?? [];
  const decisionModels = models.filter((m) => m.kind === "decision");
  const attentionPointsToNonDecision =
    Boolean(subject?.attention) && !decisionModels.some((m) => m.name === subject?.attention);
  const catalogByEntry = new Map<string, PluginCatalogItem>(
    configView?.available ? configView.plugin_catalog.map((item) => [item.name, item]) : [],
  );
  const selectedGuide =
    configView?.available
      ? catalogByEntry.get(selectedCatalog) ?? configView.plugin_catalog[0] ?? null
      : null;

  return (
    <>
      <PageHeading
        title="配置、人设与存储维护"
        aside={
          <div className="actions">
            <Button variant="secondary" loading={loading} onClick={() => void load()}>
              重新读取配置
            </Button>
            <Button variant="ghost" onClick={() => go({ page: "devices", id: "studio" })}>
              打开声线调音室
            </Button>
          </div>
        }
      >
        可视化修改人设六要素、模型接口、插件与存储保留策略并无损写回 purrcept.toml，同时监控磁盘空间与运行健康。
      </PageHeading>

      {configView?.available && configView.validation_error ? (
        <Feedback
          state="failed"
          scope="region"
          urgency="actionable"
          persistence="until-resolved"
          title="当前配置文件存在校验错误"
          actions={
            <Button variant="secondary" onClick={() => setTab("raw")}>
              查看 TOML 源码排查
            </Button>
          }
        >
          {configView.validation_error}
        </Feedback>
      ) : null}

      {configView?.available && configView.placeholder_warnings.length > 0 ? (
        <Feedback
          state="warning"
          scope="region"
          urgency="actionable"
          persistence="until-resolved"
          title={`检测到 ${configView.placeholder_warnings.length} 处模板占位值尚未填写`}
          actions={
            <Button variant="secondary" onClick={() => setTab("models")}>
              前往模型与插件填写
            </Button>
          }
        >
          <ul className="config-warning-list">
            {configView.placeholder_warnings.map((item, idx) => (
              <li key={idx}>{item}</li>
            ))}
          </ul>
        </Feedback>
      ) : null}

      {error ? (
        <Feedback state="failed" scope="region" urgency="passive" persistence="retained" title="配置校验或保存未通过">
          {error}
        </Feedback>
      ) : null}
      {notice ? (
        <Feedback state="completed" scope="region" urgency="passive" persistence="retained" onDismiss={() => setNotice(null)} title="保存成功">
          {notice}
        </Feedback>
      ) : null}

      <Section id="live-controls" title="即时生效开关（无需重启）">
        <div className="setting-row">
          <div>
            <h3>主动思考</h3>
            <p className="muted">
              没有新消息时，静置满 {proactive ? duration(proactive.idle_seconds) : "设定时长"} 后由主脑自主决定是否发起问候、写随笔或继续手头的事。
            </p>
          </div>
          <Switch
            label="主动思考"
            checked={proactive ? proactive.enabled : null}
            disabledReason={proactiveReason}
            onCheckedChange={(enabled) => {
              if (proactive) {
                void client.submit(
                  "subject",
                  "set_proactive_thinking",
                  proactive.revision,
                  { enabled },
                  enabled ? "开启主动思考" : "关闭主动思考",
                );
              }
            }}
          />
        </div>
      </Section>

      {configView && !configView.available ? (
        <Section id="config-unavailable" title="配置文件编辑">
          <EmptyNote icon="settings">{configView.message}</EmptyNote>
        </Section>
      ) : configView && configView.available && general && subject ? (
        <>
          <div className="timeline-tools">
            <fieldset className="toolbar">
              <legend className="visually-hidden">配置编辑分区</legend>
              {(
                [
                  ["persona", "人设与主脑"],
                  ["models", "模型与插件"],
                  ["storage", "存储策略"],
                  ["raw", "TOML 源码"],
                ] as const
              ).map(([key, label]) => (
                <FilterPill
                  key={key}
                  group="settings-tab"
                  value={key}
                  label={label}
                  checked={tab === key}
                  onChange={() => setTab(key)}
                />
              ))}
            </fieldset>
          </div>

          {tab === "persona" ? (
            <form className="settings-form" onSubmit={(e) => void handleVisualSave(e)}>
              <Section
                id="persona-editor"
                title={`角色身份卡片（[subject.character] · ${configView.config_name}）`}
                aside={
                  <Button type="submit" loading={saving}>
                    保存到 purrcept.toml
                  </Button>
                }
              >
                <div className="config-grid">
                  <Field label="角色名字（name）" description="设置陪伴角色的名字，首页、私聊与手账标题将自动同步显示">
                    {(control) => (
                      <input
                        {...control}
                        type="text"
                        value={subject.character.name}
                        onChange={(e) => { setSubject({ ...subject, character: { ...subject.character, name: e.target.value } }); onBotNameChange?.(e.target.value.trim()); }}
                      />
                    )}
                  </Field>
                  <Field label="一句话简介（one_line）" description="浓缩概括她是谁、住在怎样的环境里">
                    {(control) => (
                      <input
                        {...control}
                        type="text"
                        value={subject.character.one_line}
                        onChange={(e) => setSubject({ ...subject, character: { ...subject.character, one_line: e.target.value } })}
                      />
                    )}
                  </Field>
                </div>
                <div className="ed-variant-field">
                  <div className="ed-variant-field-head">
                    <span className="ed-variant-label">3D 猫头形象变体（mascot_variant）</span>
                    <span className="ed-variant-hint">写入 purrcept.toml，多主体切换与手机端 App 自动同步</span>
                  </div>
                  <div className="ed-variant-pills" role="radiogroup" aria-label="猫头形象变体">
                    {CAT_VARIANTS.map((v) => {
                      const active = subject.character.mascot_variant === v.id;
                      return (
                        <button
                          key={v.id}
                          type="button"
                          role="radio"
                          aria-checked={active}
                          className={`ed-seg-chip ${active ? "active" : ""}`}
                          title={v.note}
                          onClick={() => {
                            setSubject({ ...subject, character: { ...subject.character, mascot_variant: v.id } });
                            onMascotVariantChange?.(v.id);
                          }}
                        >
                          {v.name}
                        </button>
                      );
                    })}
                  </div>
                </div>
                <div className="config-grid">
                  <Field label="性格与行事习惯（persona）">
                    {(control) => (
                      <textarea
                        {...control}
                        rows={3}
                        value={subject.character.persona}
                        onChange={(e) => setSubject({ ...subject, character: { ...subject.character, persona: e.target.value } })}
                      />
                    )}
                  </Field>
                  <Field label="与你的关系（relationship）">
                    {(control) => (
                      <textarea
                        {...control}
                        rows={3}
                        value={subject.character.relationship}
                        onChange={(e) => setSubject({ ...subject, character: { ...subject.character, relationship: e.target.value } })}
                      />
                    )}
                  </Field>
                  <Field label="说话语气与口癖（speech_style）">
                    {(control) => (
                      <textarea
                        {...control}
                        rows={3}
                        value={subject.character.speech_style}
                        onChange={(e) => setSubject({ ...subject, character: { ...subject.character, speech_style: e.target.value } })}
                      />
                    )}
                  </Field>
                  <Field label="补充设定与注意事项（notes）">
                    {(control) => (
                      <textarea
                        {...control}
                        rows={3}
                        value={subject.character.notes}
                        onChange={(e) => setSubject({ ...subject, character: { ...subject.character, notes: e.target.value } })}
                      />
                    )}
                  </Field>
                </div>
              </Section>

              <Section id="routing-editor" title="主脑模型分工与基础选项">
                <div className="config-grid">
                  <Field label="主脑生成模型（foreground）" description="负责思考并编写行动代码的核心生成模型">
                    {(control) => (
                      <select {...control} value={subject.foreground} onChange={(e) => setSubject({ ...subject, foreground: e.target.value })}>
                        {models
                          .filter((m) => m.kind === "generation")
                          .map((m) => (
                            <option key={m.name} value={m.name}>
                              {m.name}（{m.model}）
                            </option>
                          ))}
                      </select>
                    )}
                  </Field>
                  <Field
                    label="快速判断模型（attention，可选）"
                    description="仅支持专用决策模型（kind = decision，如 JEV）；留空时所有消息直接唤醒主脑。"
                  >
                    {(control) => (
                      <select
                        {...control}
                        value={attentionPointsToNonDecision ? "" : subject.attention}
                        onChange={(e) => setSubject({ ...subject, attention: e.target.value })}
                      >
                        <option value="">不使用快速判断（全部直接唤醒主脑）</option>
                        {decisionModels.map((m) => (
                          <option key={m.name} value={m.name}>
                            {m.name}（{m.model}）
                          </option>
                        ))}
                      </select>
                    )}
                  </Field>
                  <Field label="日志输出级别（logging.level）">
                    {(control) => (
                      <select
                        {...control}
                        value={general.log_level}
                        onChange={(e) =>
                          setGeneral({
                            ...general,
                            log_level: e.target.value as ConfigGeneral["log_level"],
                          })
                        }
                      >
                        <option value="DEBUG">DEBUG（含详细调试堆栈）</option>
                        <option value="INFO">INFO（推荐：清晰显示生命周期动态）</option>
                        <option value="WARNING">WARNING（仅警告与错误）</option>
                        <option value="ERROR">ERROR（仅报错）</option>
                      </select>
                    )}
                  </Field>
                  <Field label="主动思考静置间隔（秒）">
                    {(control) => (
                      <input
                        {...control}
                        type="number"
                        min={10}
                        step={10}
                        value={subject.proactive_idle_seconds}
                        onChange={(e) => setSubject({ ...subject, proactive_idle_seconds: Math.max(1, Number(e.target.value) || 300) })}
                      />
                    )}
                  </Field>
                  {client.subjectId === null && (
                    <Field label="Web 管理后台端口（web.port）">
                      {(control) => (
                        <input
                          {...control}
                          type="number"
                          min={1}
                          max={65535}
                          value={general.web_port}
                          onChange={(e) => setGeneral({ ...general, web_port: Number(e.target.value) || 8765 })}
                        />
                      )}
                    </Field>
                  )}
                </div>

                {attentionPointsToNonDecision ? (
                  <Feedback
                    state="warning"
                    scope="object"
                    urgency="actionable"
                    persistence="until-resolved"
                    title="旧配置中的 attention 模型不再兼容"
                    actions={
                      <Button variant="secondary" onClick={() => setSubject({ ...subject, attention: "" })}>
                        改为直接唤醒主脑
                      </Button>
                    }
                  >
                    原配置指向非 decision 模型「{subject.attention}」。请改为专用决策模型，或清空后直接唤醒主脑。
                  </Feedback>
                ) : null}

                <div className="setting-row">
                  <div>
                    <h3>启用控制台与网页文字回复（console）</h3>
                    <p className="muted">开启后挂载 me.console.output，让主脑能直接在终端和本网页「对话」页发出文字回复。</p>
                  </div>
                  <Switch
                    label="启用控制台与网页文字回复"
                    checked={general.console}
                    onCheckedChange={(consoleVal) => setGeneral({ ...general, console: consoleVal })}
                  />
                </div>
                <div className="setting-row">
                  <div>
                    <h3>下次启动默认开启主动思考</h3>
                    <p className="muted">持久化写入 subject.proactive_thinking。</p>
                  </div>
                  <Switch
                    label="下次启动默认开启主动思考"
                    checked={subject.proactive_thinking}
                    onCheckedChange={(proactive_thinking) => setSubject({ ...subject, proactive_thinking })}
                  />
                </div>
                <div className="actions">
                  <Button type="submit" loading={saving}>
                    保存全部改动到 purrcept.toml
                  </Button>
                </div>
              </Section>
            </form>
          ) : tab === "models" ? (
            <form className="settings-form" onSubmit={(e) => void handleVisualSave(e)}>
              <Section
                id="models-editor"
                title="模型接口列表（[models.*]）"
                aside={
                  <div className="actions">
                    <Button variant="secondary" onClick={addModel}>
                      新增模型条目
                    </Button>
                    <Button type="submit" loading={saving}>
                      保存到 purrcept.toml
                    </Button>
                  </div>
                }
              >
                <p className="muted">
                  支持直接填写 <code>{"${OPENAI_API_KEY}"}</code> 环境变量引用；本机 Ollama / vLLM / LM Studio（127.0.0.1 或局域网地址）可留空免密。不填写新密钥时自动保留磁盘原密钥。
                </p>
                <div className="studio-stack">
                  {models.map((m, idx) => {
                    const allowedContents: readonly ContentSupport[] =
                      m.kind === "decision" ? ["text", "image"] : ["text", "image", "audio"];
                    const customEffort =
                      m.reasoning_effort !== "" && !(STANDARD_EFFORTS as readonly string[]).includes(m.reasoning_effort);
                    return (
                      <article key={idx} className="config-card">
                        <div className="object-header">
                          <h3>
                            模型 #{idx + 1}：{m.name}
                          </h3>
                          {models.length > 1 ? (
                            <Button
                              variant="ghost"
                              onClick={() => {
                                const removed = models[idx];
                                setModels(models.filter((_, i) => i !== idx));
                                if (removed && subject.attention === removed.name) {
                                  setSubject({ ...subject, attention: "" });
                                }
                              }}
                            >
                              移除此模型
                            </Button>
                          ) : null}
                        </div>
                        <div className="config-grid">
                          <Field label="配置别名（供 foreground / attention 引用）">
                            {(control) => (
                              <input
                                {...control}
                                type="text"
                                value={m.name}
                                onChange={(e) => {
                                  const copy = [...models];
                                  copy[idx] = { ...m, name: e.target.value };
                                  setModels(copy);
                                }}
                              />
                            )}
                          </Field>
                          <Field label="模型角色种类（kind）">
                            {(control) => (
                              <select
                                {...control}
                                value={m.kind}
                                onChange={(e) => {
                                  const nextKind = e.target.value === "decision" ? "decision" : "generation";
                                  const copy = [...models];
                                  copy[idx] = {
                                    ...m,
                                    kind: nextKind,
                                    supports_contents:
                                      nextKind === "decision"
                                        ? m.supports_contents.filter((c) => c === "text" || c === "image")
                                        : m.supports_contents,
                                    input_limit: nextKind === "decision" ? m.input_limit ?? 12000 : m.input_limit,
                                    reasoning_effort: nextKind === "decision" ? "" : m.reasoning_effort,
                                  };
                                  setModels(copy);
                                  if (nextKind === "generation" && subject.attention === m.name) {
                                    setSubject({ ...subject, attention: "" });
                                  }
                                }}
                              >
                                <option value="generation">generation（对话生成与行动）</option>
                                <option value="decision">decision（专用快速注意判断，如 JEV）</option>
                              </select>
                            )}
                          </Field>
                          <Field label="模型标识（provider/model）">
                            {(control) => (
                              <input
                                {...control}
                                type="text"
                                placeholder={
                                  m.kind === "decision"
                                    ? "openrouter/typesafe/jev-1.13"
                                    : "openai/gpt-4.1 或 openai/deepseek-chat"
                                }
                                value={m.model}
                                onChange={(e) => {
                                  const copy = [...models];
                                  copy[idx] = { ...m, model: e.target.value };
                                  setModels(copy);
                                }}
                              />
                            )}
                          </Field>
                          <Field label="API Base 地址" description="留空使用服务商默认地址，自建网关可填写完整 http(s):// 地址。">
                            {(control) => (
                              <input
                                {...control}
                                type="text"
                                placeholder="https://api.openai.com/v1 或 http://127.0.0.1:11434/v1"
                                value={m.api_base}
                                onChange={(e) => {
                                  const copy = [...models];
                                  copy[idx] = { ...m, api_base: e.target.value };
                                  setModels(copy);
                                }}
                              />
                            )}
                          </Field>
                          <Field label="HTTP(S) 代理（proxy，可选）" description="留空则直连服务商；请勿在地址中内嵌账号密码。">
                            {(control) => (
                              <input
                                {...control}
                                type="text"
                                placeholder="http://127.0.0.1:7890"
                                value={m.proxy}
                                onChange={(e) => {
                                  const copy = [...models];
                                  copy[idx] = { ...m, proxy: e.target.value };
                                  setModels(copy);
                                }}
                              />
                            )}
                          </Field>
                          <Field label={`API Key（当前：${m.api_key_hint}）`} description="同一服务商可留空沿用密钥；切换服务商时请填写对应密钥或环境变量。">
                            {(control) => (
                              <input
                                {...control}
                                type="password"
                                placeholder="留空保持原密钥不变，或输入新密钥 / ${ENV_VAR}"
                                value={m.new_api_key ?? ""}
                                onChange={(e) => {
                                  const copy = [...models];
                                  copy[idx] = { ...m, new_api_key: e.target.value, clear_api_key: false };
                                  setModels(copy);
                                }}
                              />
                            )}
                          </Field>
                          {m.kind === "generation" ? (
                            <>
                              <Field label="上下文窗口 / 最大输出 Token">
                                {(control) => (
                                  <div className="inline-pair">
                                    <input
                                      {...control}
                                      type="number"
                                      min={1024}
                                      value={m.context_window}
                                      onChange={(e) => {
                                        const copy = [...models];
                                        copy[idx] = { ...m, context_window: Number(e.target.value) || 64000 };
                                        setModels(copy);
                                      }}
                                    />
                                    <input
                                      type="number"
                                      aria-label="最大输出 Token"
                                      min={256}
                                      value={m.max_output_tokens}
                                      onChange={(e) => {
                                        const copy = [...models];
                                        copy[idx] = { ...m, max_output_tokens: Number(e.target.value) || 4096 };
                                        setModels(copy);
                                      }}
                                    />
                                  </div>
                                )}
                              </Field>
                              <Field label="单次输入上限（input_limit，可选）" description="留空表示不额外限制，自动按上下文窗口预算。">
                                {(control) => (
                                  <input
                                    {...control}
                                    type="number"
                                    min={512}
                                    placeholder="留空不限制"
                                    value={m.input_limit ?? ""}
                                    onChange={(e) => {
                                      const raw = e.target.value.trim();
                                      const nextLimit = raw === "" ? null : Math.max(1, Number(raw) || 1);
                                      const copy = [...models];
                                      copy[idx] = { ...m, input_limit: nextLimit };
                                      setModels(copy);
                                    }}
                                  />
                                )}
                              </Field>
                              <Field label="思考推理强度（reasoning_effort，可选）" description="仅部分推理模型支持，普通对话模型保持默认即可。">
                                {(control) => (
                                  <select
                                    {...control}
                                    value={m.reasoning_effort}
                                    onChange={(e) => {
                                      const copy = [...models];
                                      copy[idx] = { ...m, reasoning_effort: e.target.value };
                                      setModels(copy);
                                    }}
                                  >
                                    <option value="">默认（不显式指定）</option>
                                    <option value="low">low（轻量推理）</option>
                                    <option value="medium">medium（均衡推理）</option>
                                    <option value="high">high（深度推理）</option>
                                    {customEffort ? <option value={m.reasoning_effort}>{m.reasoning_effort}（原配置值）</option> : null}
                                  </select>
                                )}
                              </Field>
                            </>
                          ) : (
                            <Field label="输入上限 Token（input_limit）" description="快速判断模型的单次输入预算，推荐默认 12000。">
                              {(control) => (
                                <input
                                  {...control}
                                  type="number"
                                  min={512}
                                  value={m.input_limit ?? 12000}
                                  onChange={(e) => {
                                    const copy = [...models];
                                    copy[idx] = { ...m, input_limit: Math.max(1, Number(e.target.value) || 12000) };
                                    setModels(copy);
                                  }}
                                />
                              )}
                            </Field>
                          )}
                        </div>
                        <fieldset className="content-support-group">
                          <legend className="eyebrow">支持的输入模态（supports_contents）</legend>
                          <div className="checkbox-row">
                            {allowedContents.map((contentKind) => {
                              const checked = m.supports_contents.includes(contentKind);
                              return (
                                <label key={contentKind} className="checkbox-chip">
                                  <input
                                    type="checkbox"
                                    checked={checked}
                                    disabled={contentKind === "text"}
                                    onChange={() => toggleModelContent(idx, contentKind)}
                                  />
                                  <span>{CONTENT_LABELS[contentKind]}</span>
                                </label>
                              );
                            })}
                          </div>
                        </fieldset>
                      </article>
                    );
                  })}
                </div>
              </Section>

              <Section
                id="plugins-editor"
                title="插件装配表（[[plugins]]）"
                aside={
                  <Button type="submit" loading={saving}>
                    保存插件与模型配置
                  </Button>
                }
              >
                <div className="plugin-adder">
                  <Field label={`从 ${configView.plugin_catalog.length} 个内置插件模板一键添加`}>
                    {(control) => (
                      <select
                        {...control}
                        value={selectedCatalog || configView.plugin_catalog[0]?.name || ""}
                        onChange={(e) => setSelectedCatalog(e.target.value)}
                      >
                        {configView.plugin_catalog.map((cat) => (
                          <option key={cat.name} value={cat.name}>
                            {cat.title !== cat.name ? `${cat.name} · ${cat.title}` : cat.name} — {cat.summary}
                          </option>
                        ))}
                      </select>
                    )}
                  </Field>
                  <Button variant="secondary" onClick={() => addPluginFromCatalog(configView.plugin_catalog)}>
                    添加所选插件
                  </Button>
                </div>

                {selectedGuide ? (
                  <p className="muted plugin-catalog-hint">
                    <strong>{selectedGuide.title}</strong>
                    {selectedGuide.capability_prefix ? ` · 能力路径 ${selectedGuide.capability_prefix}` : ""}
                    {selectedGuide.extra ? ` · 额外依赖：${selectedGuide.extra}` : " · 无需额外依赖"}
                    {" — "}
                    {selectedGuide.summary}
                  </p>
                ) : null}

                {plugins.length === 0 ? (
                  <p className="muted">当前尚未声明任何插件，可从上方下拉框选择 notebook、clock、bed、qq 等插件一键插入默认模板。</p>
                ) : (
                  <div className="studio-stack">
                    {plugins.map((p, idx) => {
                      const guide = catalogByEntry.get(p.entry);
                      return (
                        <article key={`${p.entry}-${idx}`} className="config-card">
                          <div className="object-header">
                            <div>
                              <h3>
                                {p.instance_id} <span className="identity">（entry = "{p.entry}"）</span>
                              </h3>
                              {guide ? (
                                <p className="item-subtitle">
                                  {guide.title}
                                  {guide.capability_prefix ? ` · ${guide.capability_prefix}` : ""}
                                  {guide.extra ? ` · 依赖：${guide.extra}` : ""}
                                </p>
                              ) : null}
                            </div>
                            <div className="actions">
                              <Switch
                                label={`启用插件 ${p.instance_id}`}
                                checked={p.enabled}
                                onCheckedChange={(enabled) => {
                                  const copy = [...plugins];
                                  copy[idx] = { ...p, enabled };
                                  setPlugins(copy);
                                }}
                              />
                              <Button
                                variant="ghost"
                                onClick={() => {
                                  const nextPlugins = plugins.filter((_, i) => i !== idx);
                                  const nextDrafts: Record<number, string> = {};
                                  nextPlugins.forEach((item, newIdx) => {
                                    const origIdx = plugins.indexOf(item);
                                    nextDrafts[newIdx] = pluginJsonDrafts[origIdx] ?? JSON.stringify(item.config, null, 2);
                                  });
                                  setPlugins(nextPlugins);
                                  setPluginJsonDrafts(nextDrafts);
                                }}
                              >
                                删除
                              </Button>
                            </div>
                          </div>
                          {guide ? <p className="muted">{guide.summary}</p> : null}
                          <div className="config-grid">
                            <Field label="实例名称（instance_id）">
                              {(control) => (
                                <input
                                  {...control}
                                  type="text"
                                  value={p.instance_id}
                                  onChange={(e) => {
                                    const copy = [...plugins];
                                    copy[idx] = { ...p, instance_id: e.target.value };
                                    setPlugins(copy);
                                  }}
                                />
                              )}
                            </Field>
                            <Field label="插件入口（entry）">
                              {(control) => (
                                <input
                                  {...control}
                                  type="text"
                                  value={p.entry}
                                  onChange={(e) => {
                                    const copy = [...plugins];
                                    copy[idx] = { ...p, entry: e.target.value };
                                    setPlugins(copy);
                                  }}
                                />
                              )}
                            </Field>
                          </div>
                          {guide && guide.key_fields.length > 0 ? (
                            <details className="plugin-guide-box" open>
                              <summary className="pc-focusable">常用配置字段说明（{guide.key_fields.length} 项）</summary>
                              <dl className="plugin-guide-fields">
                                {guide.key_fields.map(([fieldName, desc]) => (
                                  <div key={fieldName}>
                                    <dt>
                                      <code>{fieldName}</code>
                                    </dt>
                                    <dd>{desc}</dd>
                                  </div>
                                ))}
                              </dl>
                              {Object.keys(guide.default_config).length > 0 ? (
                                <div className="actions">
                                  <Button
                                    variant="ghost"
                                    onClick={() =>
                                      setPluginJsonDrafts({
                                        ...pluginJsonDrafts,
                                        [idx]: JSON.stringify(guide.default_config, null, 2),
                                      })
                                    }
                                  >
                                    填入推荐默认参数
                                  </Button>
                                </div>
                              ) : null}
                            </details>
                          ) : null}
                          <Field
                            label="插件参数（config JSON）"
                            description="参考上方字段说明填写 JSON 对象；凭据支持 ${ENV_VAR} 引用环境变量。"
                          >
                            {(control) => (
                              <textarea
                                {...control}
                                className="code-editor"
                                rows={4}
                                value={pluginJsonDrafts[idx] ?? "{}"}
                                onChange={(e) => setPluginJsonDrafts({ ...pluginJsonDrafts, [idx]: e.target.value })}
                              />
                            )}
                          </Field>
                        </article>
                      );
                    })}
                  </div>
                )}
              </Section>
            </form>
          ) : tab === "storage" ? (
            <form className="settings-form" onSubmit={(e) => void handleVisualSave(e)}>
              <Section
                id="storage-policy-editor"
                title="自动留存与定期清理策略（[storage]）"
                aside={
                  <Button type="submit" loading={saving}>
                    保存存储策略
                  </Button>
                }
              >
                <p className="muted">
                  所有参数均采用天 / 小时 / MB 等直观单位，写入 <code>purrcept.toml</code> 的 <code>[storage]</code> 段落并在下次启动后作为自动维护策略生效。
                </p>
                <div className="config-grid">
                  {STORAGE_FIELDS.map((field) => (
                    <Field key={field.key} label={field.label} description={field.description}>
                      {(control) => (
                        <input
                          {...control}
                          type="number"
                          min={field.min}
                          value={storagePolicy[field.key]}
                          onChange={(e) => {
                            const parsed = Math.floor(Number(e.target.value));
                            setStoragePolicy({
                              ...storagePolicy,
                              [field.key]: Number.isFinite(parsed) ? Math.max(field.min, parsed) : field.min,
                            });
                          }}
                        />
                      )}
                    </Field>
                  ))}
                </div>
                <div className="actions">
                  <Button variant="secondary" onClick={() => setStoragePolicy({ ...DEFAULT_CONFIG_STORAGE })}>
                    恢复推荐默认值
                  </Button>
                  <Button type="submit" loading={saving}>
                    保存全部改动到 purrcept.toml
                  </Button>
                </div>
              </Section>
            </form>
          ) : (
            <Section
              id="raw-toml-editor"
              title={`TOML 源码直接编辑（${configView.config_name}）`}
              aside={
                <Button loading={saving} onClick={() => void handleRawSave()}>
                  校验并保存 TOML
                </Button>
              }
            >
              <p className="muted">
                明文 API Key 已在源码中自动掩码为 <code>********</code>；只要保持这串星号不改，保存时会自动填回磁盘上的真实密钥。你也可以直接改成新的密钥或 <code>{"${ENV_VAR}"}</code>。
              </p>
              <Field label="purrcept.toml 内容">
                {(control) => (
                  <textarea
                    {...control}
                    className="code-editor"
                    rows={22}
                    value={rawToml}
                    onChange={(e) => setRawToml(e.target.value)}
                  />
                )}
              </Field>
            </Section>
          )}
        </>
      ) : null}

      <Section
        id="storage-health"
        title="存储空间与一键清理"
        aside={
          <div className="actions">
            <Button
              variant="ghost"
              loading={storageLoading}
              disabledReason={!state.online ? "本机服务暂时不在线。" : undefined}
              onClick={() => void loadStorageStats()}
            >
              刷新占用
            </Button>
            <Button
              variant="secondary"
              loading={storageCleaning}
              disabledReason={!state.online ? "本机服务暂时不在线。" : undefined}
              onClick={() => void handleCleanStorage()}
            >
              立即清理过期数据
            </Button>
          </div>
        }
      >
        {storageError ? (
          <p className="muted">{storageError}</p>
        ) : !storageStats ? (
          <EmptyNote icon="settings">
            {state.online ? "正在读取数据库与外置媒体目录占用…" : "连接本机服务后可查看数据库与媒体体积。"}
          </EmptyNote>
        ) : (
          <>
            <div className="storage-kpi-grid">
              <div className="storage-kpi-card">
                <span className="eyebrow">主数据库文件</span>
                <strong>{formatBytes(storageStats.db_bytes)}</strong>
                <span className="item-subtitle">逻辑大小 {formatBytes(storageStats.logical_db_bytes)}</span>
              </div>
              <div className="storage-kpi-card">
                <span className="eyebrow">WAL 日志体积</span>
                <strong>{formatBytes(storageStats.wal_bytes)}</strong>
                <span className="item-subtitle">日志模式：{storageStats.journal_mode.toUpperCase()}</span>
              </div>
              <div className="storage-kpi-card">
                <span className="eyebrow">可回收空闲页</span>
                <strong>{formatBytes(storageStats.freelist_bytes)}</strong>
                <span className="item-subtitle">{storageStats.freelist_pages} 页空闲</span>
              </div>
              <div className="storage-kpi-card">
                <span className="eyebrow">外置媒体目录</span>
                <strong>{formatBytes(storageStats.media_disk_bytes)}</strong>
                <span className="item-subtitle">
                  共 {storageStats.media_count} 个文件（{storageStats.pinned_media_count} 个永久保护）
                </span>
              </div>
              <div className="storage-kpi-card">
                <span className="eyebrow">压缩调试缓冲</span>
                <strong>{formatBytes(storageStats.debug_trace_bytes)}</strong>
                <span className="item-subtitle">按保留策略自动循环淘汰</span>
              </div>
            </div>

            {lastCleanReport ? (
              <Feedback
                state="completed"
                scope="object"
                urgency="passive"
                persistence="transient"
                onDismiss={() => setLastCleanReport(null)}
                title="过期数据清理完成"
              >
                清理了 {lastCleanReport.deleted_history_rows} 条过期历史、{lastCleanReport.deleted_evidence_items} 条临时证据、
                {lastCleanReport.deleted_debug_traces} 条调试追踪、{lastCleanReport.deleted_media_files} 个媒体文件（释放{" "}
                {formatBytes(lastCleanReport.deleted_media_bytes)}），增量回收 {lastCleanReport.incremental_vacuum_pages} 页空间。
              </Feedback>
            ) : null}

            {storageStats.top_tables.length > 0 ? (
              <TechDetails
                items={storageStats.top_tables.map((t) => [
                  t.name,
                  t.bytes !== undefined ? formatBytes(t.bytes) : `${t.rows ?? 0} 行`,
                ])}
              />
            ) : null}
          </>
        )}
      </Section>

      <Section id="system-health" title="核心运行健康">
        {!s ? (
          <EmptyNote icon="settings">正在连接本机 Engine 获取运行状态…</EmptyNote>
        ) : (
          <>
            <div className="flat-list">
              <div className="flat-row">
                <span>引擎状态</span>
                <StateMark {...mark(s.phase)} />
              </div>
              <div className="flat-row">
                <span>本地数据库</span>
                <StateMark state={s.authority_available ? "completed" : "failed"} label={s.authority_available ? "正常读写" : "不可用"} />
              </div>
              <div className="flat-row">
                <span>消息与刺激处理状态</span>
                <StateMark state={s.health.can_process ? "completed" : "warning"} label={s.health.can_process ? "正常运行" : "已暂停"} />
              </div>
              {failedComponents.map((comp) => (
                <div key={comp.component} className="flat-row">
                  <span>异常模块：{COMPONENT_LABELS[comp.component] ?? comp.component}</span>
                  <StateMark state="failed" label={comp.error_type ?? "故障"} />
                </div>
              ))}
            </div>
            <TechDetails
              items={[
                ["实例 ID", s.instance_id],
                ["待归还资源", s.pending_resources],
                ["当前待处理消息数", s.pending_inputs.reduce((sum, item) => sum + item.count, 0)],
                ["队列条数上限", s.pending_limits.count],
              ]}
            />
          </>
        )}
      </Section>
    </>
  );
}
