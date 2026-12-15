/**
     * Codex 风格极简设置页：一级列表严格一行一项，绝不堆砌多行文本框；
     * 长文本（简介/性格/说话习惯/补充设定）、模型细项与 TOML 源码均通过「编辑」进入独立二级子页修改。
     */
    import { useCallback, useEffect, useRef, useState, type ReactElement } from "react";
    import { CAT_PALETTES, CAT_VARIANTS, normalizePalette, normalizeVariant, type MascotPalette, type MascotVariant } from "../cat3d/engine";
    import type { PanelClient, PanelState } from "../client";
    import type {
      ConfigCharacter,
      ConfigGeneral,
      ConfigModelItem,
      ConfigPluginItem,
      ConfigStorage,
      ConfigSubject,
      ConfigView,
      StorageStats,
      VisualSavePayload,
    } from "../model/admin";
    import { DEFAULT_CONFIG_STORAGE } from "../model/admin";
    import { submitAndCheck, targetReason } from "../model/controls";
    import { PanelIcon } from "./PanelIcon";
    import { formatBytes } from "./spreads";

    type SectionTab = "all" | "persona" | "models" | "plugins" | "storage";

    type SubView =
      | null
      | { readonly kind: "schedule" }
      | {
          readonly kind: "persona-field";
          readonly field: "one_line" | "persona" | "speech_style";
          readonly title: string;
          readonly description: string;
          readonly draft: string;
        }
      | {
          readonly kind: "persona-extra";
          readonly relationship: string;
          readonly notes: string;
        }
      | {
          readonly kind: "model";
          readonly index: number;
          readonly draft: ConfigModelItem;
        }
      | {
          readonly kind: "raw";
          readonly draft: string;
        };

    function previewSnippet(text: string | undefined, fallback: string): string {
      const clean = (text ?? "").replace(/\s+/g, " ").trim();
      if (!clean) return fallback;
      return clean.length > 52 ? `${clean.slice(0, 52)}…` : clean;
    }

    /** 现代单行设置列表＋二级独立编辑子页。 */
    export function SpreadSettings({
      client,
      state,
      active,
      botName,
      mascotVariant,
      mascotPalette,
      subjectCount,
      onBotNamePreview,
      onVariantPreview,
      onPalettePreview,
      onGotoSpread,
      onConfigMetaChange,
    }: {
      client: PanelClient;
      state: PanelState;
      active: boolean;
      botName: string;
      mascotVariant: MascotVariant;
      mascotPalette: MascotPalette;
      subjectCount: number;
      onBotNamePreview: (name: string) => void;
      onVariantPreview: (variant: MascotVariant) => void;
      onPalettePreview: (palette: MascotPalette) => void;
      onGotoSpread: (index: number) => void;
      onConfigMetaChange?: (meta: { model: string; storageMB: number }) => void;
    }): ReactElement {
      const [sec, setSec] = useState<SectionTab>("all");
      const scheduleForm = useRef<HTMLFormElement>(null);
      const [subView, setSubView] = useState<SubView>(null);
      const [cfgView, setCfgView] = useState<ConfigView | null>(null);
      const [general, setGeneral] = useState<ConfigGeneral | null>(null);
      const [subject, setSubject] = useState<ConfigSubject | null>(null);
      const [storagePolicy, setStoragePolicy] = useState<ConfigStorage>(DEFAULT_CONFIG_STORAGE);
      const [models, setModels] = useState<ConfigModelItem[]>([]);
      const [plugins, setPlugins] = useState<ConfigPluginItem[]>([]);
      const [rawToml, setRawToml] = useState("");
      const [storageStats, setStorageStats] = useState<StorageStats | null>(null);
      const [loading, setLoading] = useState(false);
      const [saving, setSaving] = useState(false);
      const [dirty, setDirty] = useState(false);
      const [cleaning, setCleaning] = useState(false);
      const [toast, setToast] = useState<string | null>(null);
      const [error, setError] = useState<string | null>(null);

      const loadAll = useCallback(async (): Promise<void> => {
        setLoading(true);
        setError(null);
        let fgModel = "";
        try {
          const view = await client.loadConfig();
          setCfgView(view);
          if (view.available) {
            setGeneral(view.general);
            setSubject(view.subject);
            setStoragePolicy(view.storage);
            setModels(view.models);
            setPlugins(view.plugins);
            setRawToml(view.raw_toml);
            setDirty(false);
            fgModel = view.models.find((m) => m.name === view.subject.foreground)?.model ?? view.models[0]?.model ?? "未配置";
            onConfigMetaChange?.({ model: fgModel, storageMB: 0 });
          }
        } catch (err) {
          setError(err instanceof Error ? err.message : String(err));
        } finally {
          setLoading(false);
        }
        try {
          const st = await client.storageStats();
          setStorageStats(st);
          const totalBytes = st.db_bytes + st.wal_bytes + st.media_disk_bytes + st.debug_trace_bytes;
          onConfigMetaChange?.({ model: fgModel, storageMB: Math.round(totalBytes / (1024 * 1024)) });
        } catch {
          // storage stats optional when offline
        }
      }, [client, onConfigMetaChange]);

      useEffect(() => {
        if (active && !cfgView && !error && !loading) void loadAll();
      }, [active, cfgView, error, loadAll, loading]);

      const showToast = (msg: string): void => {
        setToast(msg);
        window.setTimeout(() => setToast((cur) => (cur === msg ? null : cur)), 3200);
      };

      const applySavedView = (saved: ConfigView): void => {
        setCfgView(saved);
        if (saved.available) {
          setGeneral(saved.general);
          setSubject(saved.subject);
          setStoragePolicy(saved.storage);
          setModels(saved.models);
          setPlugins(saved.plugins);
          setRawToml(saved.raw_toml);
          setDirty(false);
          onBotNamePreview(saved.subject.character.name.trim());
          onVariantPreview(normalizeVariant(saved.subject.character.mascot_variant));
          onPalettePreview(normalizePalette(saved.subject.character.mascot_palette));
        }
      };

      const persistVisual = async (
        nextGeneral: ConfigGeneral,
        nextSubject: ConfigSubject,
        nextModels: ConfigModelItem[],
        nextPlugins: ConfigPluginItem[],
      ): Promise<boolean> => {
        if (!cfgView?.available) return false;
        setSaving(true);
        setError(null);
        try {
          const payload: VisualSavePayload = {
            mode: "visual",
            revision: cfgView.revision,
            general: nextGeneral,
            subject: nextSubject,
            storage: storagePolicy,
            models: nextModels.map((m) => ({
              name: m.name,
              kind: m.kind,
              model: m.model,
              api_base: m.api_base,
              proxy: m.proxy,
              api_key: m.clear_api_key ? "" : (m.new_api_key ?? ""),
              keep_existing_key: !m.clear_api_key && !(m.new_api_key && m.new_api_key.length > 0),
              supports_contents: m.supports_contents,
              context_window: m.context_window,
              max_output_tokens: m.max_output_tokens,
              input_limit: m.input_limit,
              reasoning_effort: m.reasoning_effort,
            })),
            plugins: nextPlugins,
          };
          const saved = await client.saveVisualConfig(payload);
          applySavedView(saved);
          showToast("配置已保存");
          return true;
        } catch (err) {
          setError(err instanceof Error ? err.message : String(err));
          return false;
        } finally {
          setSaving(false);
        }
      };

      const handleSaveVisual = async (): Promise<void> => {
        if (!general || !subject) return;
        await persistVisual(general, subject, models, plugins);
      };

      const handleSaveSubView = async (): Promise<void> => {
        if (!subView || !cfgView?.available) return;
        if (subView.kind === "raw") {
          setSaving(true);
          setError(null);
          try {
            const saved = await client.saveRawConfig(cfgView.revision, subView.draft);
            applySavedView(saved);
            setSubView(null);
            showToast("TOML 已校验并保存");
          } catch (err) {
            setError(err instanceof Error ? err.message : String(err));
          } finally {
            setSaving(false);
          }
          return;
        }
        if (!general || !subject) return;

        if (subView.kind === "schedule") {
          const form = scheduleForm.current;
          if (!form?.reportValidity()) return;
          const data = new FormData(form);
          const value = (name: string): number => Number(data.get(name));
          if (["idleSeconds", "turnSeconds", "attemptSeconds", "requestSeconds"].some((key) => value(key) <= 0)) {
            setError("空闲间隔和各项时限必须大于 0。");
            return;
          }
          const nextSubject: ConfigSubject = {
            ...subject,
            attention_batch_seconds: value("batchSeconds"),
            attention_batch_size: value("batchSize"),
            observe_inbox_per_source_limit: value("observeLimit"),
            proactive_idle_seconds: value("idleSeconds"),
            foreground_turn: { max_requests: value("requests"), total_seconds: value("turnSeconds") },
            foreground_retry: {
              attempts: value("attempts"),
              attempt_seconds: value("attemptSeconds"),
              total_seconds: value("requestSeconds"),
            },
          };
          if (await persistVisual(general, nextSubject, models, plugins)) setSubView(null);
          return;
        }
        if (subView.kind === "persona-field") {
          const nextChar: ConfigCharacter = { ...subject.character, [subView.field]: subView.draft };
          const nextSubject: ConfigSubject = { ...subject, character: nextChar };
          const ok = await persistVisual(general, nextSubject, models, plugins);
          if (ok) setSubView(null);
          return;
        }
        if (subView.kind === "persona-extra") {
          const nextChar: ConfigCharacter = {
            ...subject.character,
            relationship: subView.relationship,
            notes: subView.notes,
          };
          const nextSubject: ConfigSubject = { ...subject, character: nextChar };
          const ok = await persistVisual(general, nextSubject, models, plugins);
          if (ok) setSubView(null);
          return;
        }
        if (subView.kind === "model") {
          const model = subView.draft;
          if (model.kind === "generation" && (!Number.isSafeInteger(model.context_window) ||
            !Number.isSafeInteger(model.max_output_tokens) || model.max_output_tokens <= 0 ||
            model.max_output_tokens >= model.context_window)) {
            setError("请输入正整数，最大输出必须小于上下文窗口。");
            return;
          }
          if (model.kind === "decision" && (!Number.isSafeInteger(model.input_limit) || (model.input_limit ?? 0) <= 0)) {
            setError("判断模型的输入上限必须是正整数。");
            return;
          }
          const nextModels = [...models];
          nextModels[subView.index] = subView.draft;
          const ok = await persistVisual(general, subject, nextModels, plugins);
          if (ok) setSubView(null);
        }
      };

      const handleToggleProactive = async (): Promise<void> => {
        const pt = state.snapshot?.proactive_thinking;
        if (!pt || !state.online) return;
        try {
          setError(null);
          const finished = await submitAndCheck(
            client,
            "subject",
            "set_proactive_thinking",
            pt.revision,
            { enabled: !pt.enabled },
            !pt.enabled ? "开启主动思考" : "暂停主动思考",
          );
          const message = pt.enabled ? "已暂停主动思考" : "已开启主动思考";
          showToast(finished ? message : "主动思考设置正在处理");
        } catch (err) {
          setError(err instanceof Error ? err.message : String(err));
        }
      };

      const handleCleanStorage = async (): Promise<void> => {
        if (!window.confirm("按当前保留策略清理过期记录与媒体？此操作无法撤销。")) return;
        setCleaning(true);
        setError(null);
        try {
          const res = await client.cleanStorage();
          setStorageStats(res.stats);
          showToast(`已清理 ${res.report.deleted_media_files} 项过期媒体与 ${res.report.deleted_evidence_items} 条证据`);
        } catch (err) {
          setError(err instanceof Error ? err.message : String(err));
        } finally {
          setCleaning(false);
        }
      };

      const variantMeta = CAT_VARIANTS.find((v) => v.id === mascotVariant) ?? CAT_VARIANTS[0]!;
      const paletteMeta = CAT_PALETTES.find((p) => p.id === mascotPalette) ?? CAT_PALETTES[0]!;
      const fgModelName = models.find((m) => m.name === subject?.foreground)?.model ?? models[0]?.model ?? "主脑未配置";
      const totalBytes = storageStats
        ? storageStats.db_bytes + storageStats.wal_bytes + storageStats.media_disk_bytes + storageStats.debug_trace_bytes
        : 0;
      const pt = state.snapshot?.proactive_thinking;
      const proactiveReason = targetReason(state, "subject", "set_proactive_thinking");
      const show = (tab: SectionTab): boolean => sec === "all" || sec === tab;

      return (
        <section inert={!active} className="spread poster-settings" data-index="5" aria-label="系统设置">
          <div className="poster-bg-num right-side" aria-hidden="true">06</div>
          <div className="spread-frame dense-spread">
            <div className="dense-settings-grid">
              <div className="settings-left-col dense-settings-left">
                {subView ? (
                  <div className="settings-subpage-shell">
                    <div className="settings-sub-topbar">
                      <button type="button" className="set-back-btn" disabled={saving} onClick={() => { setError(null); setSubView(null); }}>
                        <PanelIcon name="back" size={15} />
                        <span>返回</span>
                      </button>
                      <div className="settings-sub-actions">
                        <span className="save-toast" role="status">{toast ?? ""}</span>
                        <button type="button" className="ed-btn" disabled={saving} onClick={() => { setError(null); setSubView(null); }}>
                          取消
                        </button>
                        <button type="button" className="ed-btn primary" disabled={saving} onClick={() => void handleSaveSubView()}>
                          {saving ? "保存中…" : "保存"}
                        </button>
                      </div>
                    </div>

                    {error && <div className="inline-error" role="alert">{error}</div>}

                    <div className="settings-sub-scroll" data-inner-scroll="true">
                      <div className="settings-sub-inner">
                        {subView.kind === "schedule" ? (
                          <form ref={scheduleForm} className="schedule-form" onSubmit={(event) => {
                            event.preventDefault();
                            void handleSaveSubView();
                          }}>
                            <h3 className="set-sub-title">消息与轮次</h3>
                            <p className="set-sub-desc">保存后重启生效。普通消息从首条开始计时，满批提前提交。私聊和直接 @ 优先。</p>
                            {([
                              ["batchSeconds", "合批等待（秒）", subject?.attention_batch_seconds],
                              ["batchSize", "每批最多消息数", subject?.attention_batch_size],
                              ["observeLimit", "每个来源保留的观察消息数", subject?.observe_inbox_per_source_limit],
                              ["idleSeconds", "启用主动思考后的空闲间隔（秒）", subject?.proactive_idle_seconds],
                              ["requests", "每轮最多模型请求数", subject?.foreground_turn?.max_requests],
                              ["turnSeconds", "整轮时限（秒）", subject?.foreground_turn?.total_seconds],
                              ["attempts", "每次请求最多尝试次数", subject?.foreground_retry?.attempts],
                              ["attemptSeconds", "单次尝试时限（秒）", subject?.foreground_retry?.attempt_seconds],
                              ["requestSeconds", "含重试的请求时限（秒）", subject?.foreground_retry?.total_seconds],
                            ] as const).map(([name, label, value]) => (
                              <label className="set-sub-field" key={name}>
                                <span className="set-sub-label">{label}</span>
                                <input className="set-sub-input mono" type="number" name={name} required
                                  defaultValue={value} step={name.endsWith("Seconds") ? "any" : 1}
                                  min={name.endsWith("Seconds") ? 0 : 1} />
                              </label>
                            ))}
                          </form>
                        ) : subView.kind === "persona-field" ? (
                          <>
                            <h3 className="set-sub-title">{subView.title}</h3>
                            <p className="set-sub-desc">{subView.description}</p>
                            <textarea
                              className="set-sub-textarea"
                              aria-label={subView.title}
                              autoFocus
                              value={subView.draft}
                              onChange={(e) => setSubView({ ...subView, draft: e.target.value })}
                              placeholder={`输入${subView.title}…`}
                            />
                          </>
                        ) : subView.kind === "persona-extra" ? (
                          <>
                            <h3 className="set-sub-title">人际关系与补充设定</h3>
                            <p className="set-sub-desc">用于补充与用户的相处模式、个人偏好或其他背景细节。</p>
                            <div className="set-sub-field">
                              <label className="set-sub-label" htmlFor="ed-sub-rel">与用户的相处模式</label>
                              <textarea
                                id="ed-sub-rel"
                                className="set-sub-textarea compact"
                                value={subView.relationship}
                                onChange={(e) => setSubView({ ...subView, relationship: e.target.value })}
                              />
                            </div>
                            <div className="set-sub-field">
                              <label className="set-sub-label" htmlFor="ed-sub-notes">个人习惯与补充说明</label>
                              <textarea
                                id="ed-sub-notes"
                                className="set-sub-textarea compact"
                                value={subView.notes}
                                onChange={(e) => setSubView({ ...subView, notes: e.target.value })}
                              />
                            </div>
                          </>
                        ) : subView.kind === "model" ? (
                          <>
                            <h3 className="set-sub-title">模型配置 · {subView.draft.name}</h3>
                            <p className="set-sub-desc">
                              {subView.draft.kind === "generation" ? "生成与编排槽位" : "注意分流槽位"} ·{" "}
                              {subView.draft.has_api_key ? subView.draft.api_key_hint || "已配置 API Key" : "尚未配置 API Key"}
                            </p>
                            <div className="set-sub-field">
                              <label className="set-sub-label" htmlFor="ed-m-model">模型 ID</label>
                              <input
                                id="ed-m-model"
                                className="set-sub-input"
                                value={subView.draft.model}
                                onChange={(e) => setSubView({ ...subView, draft: { ...subView.draft, model: e.target.value } })}
                              />
                            </div>
                            <div className="set-sub-field">
                              <label className="set-sub-label" htmlFor="ed-m-base">API Base URL</label>
                              <input
                                id="ed-m-base"
                                className="set-sub-input mono"
                                value={subView.draft.api_base}
                                onChange={(e) => setSubView({ ...subView, draft: { ...subView.draft, api_base: e.target.value } })}
                                placeholder="https://api.openai.com/v1"
                              />
                            </div>
                            {subView.draft.kind === "generation" ? (
                              <>
                                <div className="set-sub-field">
                                  <label className="set-sub-label" htmlFor="ed-m-effort">思考强度 (reasoning_effort)</label>
                                  <input
                                    id="ed-m-effort"
                                    className="set-sub-input mono"
                                    value={subView.draft.reasoning_effort}
                                    onChange={(e) => setSubView({ ...subView, draft: { ...subView.draft, reasoning_effort: e.target.value } })}
                                    placeholder="留空按模型默认，如 low / medium / high"
                                  />
                                </div>
                                <div className="set-sub-field">
                                  <label className="set-sub-label" htmlFor="ed-m-ctx">上下文窗口（tokens）</label>
                                  <input
                                    id="ed-m-ctx"
                                    type="number"
                                    className="set-sub-input mono"
                                    value={subView.draft.context_window || ""}
                                    onChange={(e) => setSubView({ ...subView, draft: { ...subView.draft, context_window: Number(e.target.value) || 0 } })}
                                  />
                                </div>
                                <div className="set-sub-field">
                                  <label className="set-sub-label" htmlFor="ed-m-output">最大输出（tokens）</label>
                                  <input id="ed-m-output" type="number" min={1} className="set-sub-input mono"
                                    value={subView.draft.max_output_tokens || ""}
                                    onChange={(e) => setSubView({ ...subView, draft: { ...subView.draft, max_output_tokens: Number(e.target.value) } })} />
                                </div>
                              </>
                            ) : (
                              <div className="set-sub-field">
                                <label className="set-sub-label" htmlFor="ed-m-input">判断输入上限（tokens）</label>
                                <input id="ed-m-input" type="number" min={1} className="set-sub-input mono"
                                  value={subView.draft.input_limit || ""}
                                  onChange={(e) => setSubView({ ...subView, draft: { ...subView.draft, input_limit: Number(e.target.value) } })} />
                              </div>
                            )}
                          </>
                        ) : (
                          <>
                            <h3 className="set-sub-title">原始 TOML 配置 · {cfgView?.available ? cfgView.config_name : "purrcept.toml"}</h3>
                            <p className="set-sub-desc">保存前将由宿主做完整 TOML 结构与字段校验。</p>
                            <textarea
                              className="set-sub-textarea mono toml"
                              aria-label="TOML 源码"
                              spellCheck={false}
                              value={subView.draft}
                              onChange={(e) => setSubView({ ...subView, draft: e.target.value })}
                            />
                          </>
                        )}
                      </div>
                    </div>
                  </div>
                ) : (
                  <>
                    <div className="settings-top-bar">
                      <div className="settings-head">
                        <h2 className="poster-word sm-word">设置</h2>
                        <span className="save-toast" role="status">
                          {toast ?? (loading ? "读取配置中…" : dirty ? "有未保存更改" : "")}
                        </span>
                        {cfgView?.available && (
                          <button type="button" className="ed-btn primary" disabled={saving || !dirty} onClick={() => void handleSaveVisual()}>
                            {saving ? "保存中…" : "保存配置"}
                          </button>
                        )}
                      </div>
                      <div className="ws-filters">
                        {([
                          ["all", "全部"],
                          ["persona", "角色外观"],
                          ["models", "模型"],
                          ["plugins", "插件"],
                          ["storage", "存储与高级"],
                        ] as const).map(([id, label]) => (
                          <button
                            key={id}
                            type="button"
                            className={`seg-chip ${sec === id ? "active" : ""}`}
                            aria-pressed={sec === id}
                            onClick={() => setSec(id)}
                          >
                            {label}
                          </button>
                        ))}
                      </div>
                    </div>

                    {error && (
                      <div className="inline-error" role="alert">
                        {error}
                        {!cfgView && <button type="button" className="tiny-link-btn" onClick={() => void loadAll()}>重试</button>}
                      </div>
                    )}

                    <div className="settings-body dense-settings-body" data-inner-scroll="true" aria-busy={loading || saving} inert={saving}>
                      {cfgView?.available && cfgView.validation_error && <div className="inline-error">{cfgView.validation_error}</div>}
                      {cfgView && !cfgView.available ? <div className="inline-error">{cfgView.message}</div> : null}

                      {show("persona") && subject && general ? (
                        <section className="set-section">
                          <h3 className="set-sec-title">角色与外观</h3>
                          <div className="set-list">
                            <div className="set-row">
                              <div className="set-row-info">
                                <label className="set-row-title" htmlFor="ed-char-name">角色名字</label>
                                <div className="set-row-desc">显示在封面海报与对话顶栏，输入时右侧实时预览</div>
                              </div>
                              <div className="set-row-ctrl">
                                <input
                                  id="ed-char-name"
                                  className="set-ctrl-input"
                                  value={subject.character.name}
                                  onChange={(e) => {
                                    const next = e.target.value;
                                    setSubject({ ...subject, character: { ...subject.character, name: next } });
                                    onBotNamePreview(next.trim());
                                    setDirty(true);
                                  }}
                                />
                              </div>
                            </div>

                            <div className="set-row">
                              <div className="set-row-info">
                                <label className="set-row-title" htmlFor="ed-mascot-select">猫咪外观</label>
                                <div className="set-row-desc">{variantMeta.note}</div>
                              </div>
                              <div className="set-row-ctrl">
                                <select
                                  id="ed-mascot-select"
                                  className="set-ctrl-select"
                                  aria-label="猫头形象变体"
                                  value={subject.character.mascot_variant}
                                  onChange={(e) => {
                                    const v = normalizeVariant(e.target.value);
                                    setSubject({ ...subject, character: { ...subject.character, mascot_variant: v } });
                                    onVariantPreview(v);
                                    setDirty(true);
                                  }}
                                >
                                  {CAT_VARIANTS.map((v) => (
                                    <option key={v.id} value={v.id}>{v.name}</option>
                                  ))}
                                </select>
                              </div>
                            </div>

                            <div className="set-row">
                              <div className="set-row-info">
                                <div className="set-row-title">体素色环</div>
                                <div className="set-row-desc">{paletteMeta.name} · {paletteMeta.note}</div>
                              </div>
                              <div className="set-row-ctrl">
                                <div className="set-palette-swatches" role="radiogroup" aria-label="体素色环配色">
                                  {CAT_PALETTES.map((pal) => {
                                    const activePal = subject.character.mascot_palette === pal.id;
                                    return (
                                      <button
                                        key={pal.id}
                                        type="button"
                                        role="radio"
                                        aria-checked={activePal}
                                        aria-label={`${pal.name}：${pal.note}`}
                                        title={`${pal.name} · ${pal.note}`}
                                        className={`set-palette-dot ${activePal ? "active" : ""}`}
                                        style={{ background: pal.swatch }}
                                        onClick={() => {
                                          setSubject({ ...subject, character: { ...subject.character, mascot_palette: pal.id } });
                                          onPalettePreview(pal.id);
                                          setDirty(true);
                                        }}
                                      />
                                    );
                                  })}
                                </div>
                              </div>
                            </div>

                            <div className="set-row">
                              <div className="set-row-info">
                                <div className="set-row-title">网页文字回复</div>
                                <div className="set-row-desc">开启后可在本机 WebUI 对话页中直接接收与展示回复</div>
                              </div>
                              <div className="set-row-ctrl">
                                <button
                                  type="button"
                                  className="set-switch"
                                  role="switch"
                                  aria-checked={general.console}
                                  aria-label="网页文字回复"
                                  onClick={() => {
                                    setGeneral({ ...general, console: !general.console });
                                    setDirty(true);
                                  }}
                                />
                              </div>
                            </div>
                          </div>

                          <h3 className="set-sec-title">自定义人设与指令</h3>
                          <div className="set-list">
                            <div className="set-row">
                              <div className="set-row-info">
                                <div className="set-row-title">一句话简介</div>
                                <div className="set-row-desc">{previewSnippet(subject.character.one_line, "尚未填写角色简介")}</div>
                              </div>
                              <div className="set-row-ctrl">
                                <button
                                  type="button"
                                  className="set-edit-btn"
                                  onClick={() => setSubView({
                                    kind: "persona-field",
                                    field: "one_line",
                                    title: "一句话简介",
                                    description: "简短概括角色的身份与特质，展示在角色定位中。",
                                    draft: subject.character.one_line,
                                  })}
                                >
                                  编辑
                                </button>
                              </div>
                            </div>

                            <div className="set-row">
                              <div className="set-row-info">
                                <div className="set-row-title">角色性格</div>
                                <div className="set-row-desc">{previewSnippet(subject.character.persona, "设定角色的性格底色、兴趣与行事分寸")}</div>
                              </div>
                              <div className="set-row-ctrl">
                                <button
                                  type="button"
                                  className="set-edit-btn"
                                  onClick={() => setSubView({
                                    kind: "persona-field",
                                    field: "persona",
                                    title: "角色性格",
                                    description: "详细描述角色的性格底色、生活习惯与社交边界。",
                                    draft: subject.character.persona,
                                  })}
                                >
                                  编辑
                                </button>
                              </div>
                            </div>

                            <div className="set-row">
                              <div className="set-row-info">
                                <div className="set-row-title">说话习惯</div>
                                <div className="set-row-desc">{previewSnippet(subject.character.speech_style, "设定打字风格、口癖与回复长度偏好")}</div>
                              </div>
                              <div className="set-row-ctrl">
                                <button
                                  type="button"
                                  className="set-edit-btn"
                                  onClick={() => setSubView({
                                    kind: "persona-field",
                                    field: "speech_style",
                                    title: "说话习惯",
                                    description: "设定平时聊天语气、长度偏好与表达习惯。",
                                    draft: subject.character.speech_style,
                                  })}
                                >
                                  编辑
                                </button>
                              </div>
                            </div>

                            <div className="set-row">
                              <div className="set-row-info">
                                <div className="set-row-title">人际关系与补充设定</div>
                                <div className="set-row-desc">{previewSnippet(subject.character.relationship || subject.character.notes, "补充与用户的关系、生日偏好等背景信息")}</div>
                              </div>
                              <div className="set-row-ctrl">
                                <button
                                  type="button"
                                  className="set-edit-btn"
                                  onClick={() => setSubView({
                                    kind: "persona-extra",
                                    relationship: subject.character.relationship,
                                    notes: subject.character.notes,
                                  })}
                                >
                                  编辑
                                </button>
                              </div>
                            </div>
                          </div>
                        </section>
                      ) : null}

                      {show("models") ? (
                        <section className="set-section">
                          <h3 className="set-sec-title">模型与思考调度</h3>
                          <div className="set-list">
                            {subject?.foreground_turn && subject.foreground_retry && (
                              <div className="set-row">
                                <div className="set-row-info">
                                  <div className="set-row-title">消息与轮次</div>
                                  <div className="set-row-desc">
                                    {subject.attention_batch_seconds} 秒或 {subject.attention_batch_size} 条合批 · 每轮最多 {subject.foreground_turn.max_requests} 次请求
                                  </div>
                                </div>
                                <button className="set-edit-btn" type="button" aria-label="编辑消息与轮次"
                                  onClick={() => setSubView({ kind: "schedule" })}>编辑</button>
                              </div>
                            )}
                            {pt ? (
                              <div className="set-row">
                                <div className="set-row-info">
                                  <div className="set-row-title">主动思考</div>
                                  <div className="set-row-desc">
                                    {pt.enabled ? `空闲 ${Math.round(pt.idle_seconds / 60)} 分钟后自主唤醒（即时生效）` : "当前已暂停空闲自动唤醒"}
                                  </div>
                                </div>
                                <div className="set-row-ctrl">
                                  <button
                                    type="button"
                                    className="set-switch"
                                    role="switch"
                                    aria-checked={pt.enabled}
                                    aria-label="主动思考"
                                    disabled={!!proactiveReason}
                                    title={proactiveReason}
                                    onClick={() => void handleToggleProactive()}
                                  />
                                </div>
                              </div>
                            ) : null}

                            {subject ? (
                              <>
                                <div className="set-row">
                                  <div className="set-row-info">
                                    <label className="set-row-title" htmlFor="ed-foreground">前台主脑模型</label>
                                    <div className="set-row-desc">承担主要对话、推理与工具编排的模型槽位</div>
                                  </div>
                                  <div className="set-row-ctrl">
                                    <select
                                      id="ed-foreground"
                                      className="set-ctrl-select"
                                      value={subject.foreground}
                                      onChange={(e) => {
                                        setSubject({ ...subject, foreground: e.target.value });
                                        setDirty(true);
                                      }}
                                    >
                                      {models.filter((m) => m.kind === "generation").map((m) => (
                                        <option key={m.name} value={m.name}>{m.name}</option>
                                      ))}
                                    </select>
                                  </div>
                                </div>

                                <div className="set-row">
                                  <div className="set-row-info">
                                    <label className="set-row-title" htmlFor="ed-attention">注意分流模型</label>
                                    <div className="set-row-desc">对高频群聊与外界刺激进行前置唤醒评估</div>
                                  </div>
                                  <div className="set-row-ctrl">
                                    <select
                                      id="ed-attention"
                                      className="set-ctrl-select"
                                      value={subject.attention}
                                      onChange={(e) => {
                                        setSubject({ ...subject, attention: e.target.value });
                                        setDirty(true);
                                      }}
                                    >
                                      <option value="">不单独启用</option>
                                      {models.filter((m) => m.kind === "decision").map((m) => (
                                        <option key={m.name} value={m.name}>{m.name}</option>
                                      ))}
                                    </select>
                                  </div>
                                </div>
                              </>
                            ) : null}

                            {models.map((m, idx) => (
                              <div key={m.name} className="set-row">
                                <div className="set-row-info">
                                  <div className="set-row-title">{m.name}</div>
                                  <div className="set-row-desc mono">
                                    {m.model} · {m.kind} · {m.has_api_key ? m.api_key_hint || "已配 Key" : "未配 Key"}
                                  </div>
                                </div>
                                <div className="set-row-ctrl">
                                  <button
                                    type="button"
                                    className="set-edit-btn"
                                    onClick={() => setSubView({ kind: "model", index: idx, draft: { ...m } })}
                                  >
                                    编辑
                                  </button>
                                </div>
                              </div>
                            ))}
                          </div>
                        </section>
                      ) : null}

                      {show("plugins") ? (
                        <section className="set-section">
                          <h3 className="set-sec-title">已配置通道与插件（{plugins.length}）</h3>
                          <div className="set-list">
                            {plugins.length === 0 ? (
                              <div className="empty-whisper" style={{ padding: 14 }}>当前配置中没有额外插件。</div>
                            ) : (
                              plugins.map((pl, idx) => (
                                <div key={`${pl.instance_id}-${idx}`} className="set-row">
                                  <div className="set-row-info">
                                    <div className="set-row-title">{pl.instance_id}</div>
                                    <div className="set-row-desc mono">{pl.entry}</div>
                                  </div>
                                  <div className="set-row-ctrl">
                                    <button
                                      type="button"
                                      className="set-switch"
                                      role="switch"
                                      aria-checked={pl.enabled}
                                      aria-label={`启用 ${pl.instance_id}`}
                                      onClick={() => {
                                        const next = [...plugins];
                                        next[idx] = { ...pl, enabled: !pl.enabled };
                                        setPlugins(next);
                                        setDirty(true);
                                      }}
                                    />
                                  </div>
                                </div>
                              ))
                            )}
                          </div>
                        </section>
                      ) : null}

                      {show("storage") ? (
                        <section className="set-section">
                          <h3 className="set-sec-title">存储与高级配置</h3>
                          <div className="set-list">
                            <div className="set-row">
                              <div className="set-row-info">
                                <div className="set-row-title">本地数据库与媒体清理</div>
                                <div className="set-row-desc mono">
                                  {storageStats
                                    ? `SQLite ${formatBytes(storageStats.db_bytes)} · WAL ${formatBytes(storageStats.wal_bytes)} · 媒体 ${formatBytes(storageStats.media_disk_bytes)} · 轨迹 ${formatBytes(storageStats.debug_trace_bytes)}`
                                    : "连上本机 Engine 后显示实时磁盘占用"}
                                </div>
                              </div>
                              <div className="set-row-ctrl">
                                <button
                                  type="button"
                                  className="set-edit-btn"
                                  disabled={cleaning || !state.online}
                                  onClick={() => void handleCleanStorage()}
                                >
                                  {cleaning ? "清理中…" : "清理过期数据"}
                                </button>
                              </div>
                            </div>

                            {cfgView?.available ? (
                              <div className="set-row">
                                <div className="set-row-info">
                                  <div className="set-row-title">原始配置文件 (TOML)</div>
                                  <div className="set-row-desc mono">{cfgView.config_name} · 适合直接批量调整高级参数</div>
                                </div>
                                <div className="set-row-ctrl">
                                  <button
                                    type="button"
                                    className="set-edit-btn"
                                    onClick={() => setSubView({ kind: "raw", draft: rawToml })}
                                  >
                                    编辑
                                  </button>
                                </div>
                              </div>
                            ) : null}
                          </div>
                        </section>
                      ) : null}
                    </div>
                  </>
                )}
              </div>

              <aside className="settings-mirror-col dense-mirror-col">
                <div className="mirror-card poster-mirror dense-mirror">
                  <div className="mirror-tag mono">角色预览</div>
                  <div className="cat-anchor" id="slotCat5" />
                  <div className="mirror-name poster-mirror-name" title={botName}>{botName || "Purrcept"}</div>
                  <div className="mirror-meta mono">{fgModelName}</div>

                  <div className="mirror-summary-list">
                    <div className="m-sum-row"><span>外观</span><strong className="mono">{variantMeta.name}</strong></div>
                    <div className="m-sum-row"><span>色环</span><strong className="m-sum-palette"><i className="m-sum-dot" style={{ background: paletteMeta.swatch }} />{paletteMeta.name}</strong></div>
                    <div className="m-sum-row"><span>主体数量</span><strong className="mono">{Math.max(1, subjectCount)} 个</strong></div>
                    <div className="m-sum-row"><span>存储占用</span><strong className="mono">{totalBytes > 0 ? formatBytes(totalBytes) : "待读取"}</strong></div>
                    <div className="m-sum-row"><span>主动思考</span><strong className="mono">{pt ? (pt.enabled ? "ON" : "OFF") : "—"}</strong></div>
                  </div>

                  <button type="button" className="resume-pill" style={{ marginTop: 16 }} onClick={() => onGotoSpread(0)}>
                    <span>返回首页</span>
                    <span>↑</span>
                  </button>
                </div>
              </aside>
            </div>
          </div>
        </section>
      );
    }
