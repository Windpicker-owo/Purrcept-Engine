/** 编辑角色、模型和插件配置，右侧预览与表单同步，保存仍由宿主校验版本。 */
import { useCallback, useEffect, useState, type ReactElement } from "react";
    import { CAT_VARIANTS, normalizeVariant, type MascotVariant } from "../cat3d/engine";
    import type { PanelClient, PanelState } from "../client";
    import type {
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
    import { formatBytes } from "./spreads";

    type SectionTab = "all" | "persona" | "models" | "plugins" | "storage" | "raw";

    /** 编辑角色、模型和插件配置。 */
    export function SpreadSettings({
      client,
      state,
      active,
      botName,
      mascotVariant,
      subjectCount,
      onBotNamePreview,
      onVariantPreview,
      onGotoSpread,
      onConfigMetaChange,
    }: {
      client: PanelClient;
      state: PanelState;
      active: boolean;
      botName: string;
      mascotVariant: MascotVariant;
      subjectCount: number;
      onBotNamePreview: (name: string) => void;
      onVariantPreview: (variant: MascotVariant) => void;
      onGotoSpread: (index: number) => void;
      onConfigMetaChange?: (meta: { model: string; storageMB: number }) => void;
    }): ReactElement {
      const [sec, setSec] = useState<SectionTab>("all");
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

      const handleSaveVisual = async (): Promise<void> => {
        if (!cfgView?.available || !general || !subject) return;
        setSaving(true);
        setError(null);
        try {
          const payload: VisualSavePayload = {
            mode: "visual",
            revision: cfgView.revision,
            general,
            subject,
            storage: storagePolicy,
            models: models.map((m) => ({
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
            plugins,
          };
          const saved = await client.saveVisualConfig(payload);
          setCfgView(saved);
          if (saved.available) {
            setGeneral(saved.general);
            setSubject(saved.subject);
            setStoragePolicy(saved.storage);
            setModels(saved.models);
            setPlugins(saved.plugins);
            setRawToml(saved.raw_toml);
            onBotNamePreview(saved.subject.character.name.trim());
            onVariantPreview(normalizeVariant(saved.subject.character.mascot_variant));
          }
          showToast("配置已保存");
        } catch (err) {
          setError(err instanceof Error ? err.message : String(err));
        } finally {
          setSaving(false);
        }
      };

      const handleSaveRaw = async (): Promise<void> => {
        if (!cfgView?.available) return;
        setSaving(true);
        setError(null);
        try {
          const saved = await client.saveRawConfig(cfgView.revision, rawToml);
          setCfgView(saved);
          if (saved.available) {
            setGeneral(saved.general);
            setSubject(saved.subject);
            setStoragePolicy(saved.storage);
            setModels(saved.models);
            setPlugins(saved.plugins);
            setRawToml(saved.raw_toml);
            onBotNamePreview(saved.subject.character.name.trim());
            onVariantPreview(normalizeVariant(saved.subject.character.mascot_variant));
          }
          showToast("TOML 已校验并保存");
        } catch (err) {
          setError(err instanceof Error ? err.message : String(err));
        } finally {
          setSaving(false);
        }
      };

      const handleToggleProactive = async (): Promise<void> => {
        const pt = state.snapshot?.proactive_thinking;
        if (!pt || !state.online) return;
        try {
          setError(null);
          const finished = await submitAndCheck(client,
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
      const fgModelName = models.find((m) => m.name === subject?.foreground)?.model ?? models[0]?.model ?? "主脑未配置";
      const totalBytes = storageStats
        ? storageStats.db_bytes + storageStats.wal_bytes + storageStats.media_disk_bytes + storageStats.debug_trace_bytes
        : 0;
      const pt = state.snapshot?.proactive_thinking;
      const proactiveReason = targetReason(state, "subject", "set_proactive_thinking");
      const show = (tab: SectionTab): boolean => sec === "all" || sec === tab;

      return (
        <section inert={!active} className="spread poster-settings" data-index="5" aria-label="系统设置">

          <div className="spread-frame dense-spread">
            <div className="dense-settings-grid">
              <div className="settings-left-col dense-settings-left">
                <div className="settings-top-bar">
                  <div className="settings-head">
                    <h2 className="poster-word sm-word">设置</h2>
                    <span className="save-toast" role="status">{toast ?? (loading ? "读取配置中…" : "")}</span>
                    {cfgView?.available && sec !== "raw" && (
                      <button type="button" className="ed-btn primary" disabled={saving} onClick={() => void handleSaveVisual()}>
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
                      ["storage", "存储"],
                      ["raw", "TOML 源码"],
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
                  {cfgView && !cfgView.available ? (
                    <div className="inline-error">{cfgView.message}</div>
                  ) : null}

                  {sec === "raw" && cfgView?.available ? (
                    <div className="s-group">
                      <div className="s-group-head">
                        <span className="s-group-title">原始配置文件 · {cfgView.config_name}</span>
                        <button type="button" className="ed-btn primary" disabled={saving} onClick={() => void handleSaveRaw()}>
                          {saving ? "校验中…" : "保存 TOML"}
                        </button>
                      </div>
                      <textarea className="s-toml-editor" aria-label="TOML 源码" value={rawToml} onChange={(e) => setRawToml(e.target.value)} spellCheck={false} />
                    </div>
                  ) : (
                    <>
                      {show("persona") && subject && general ? (
                        <div className="s-group">
                          <div className="s-group-head">
                            <span className="s-group-title">角色与外观</span>
                            <button type="button" className="seg-chip console-toggle" role="switch" aria-checked={general.console}
                              aria-label="网页文字回复" onClick={() => setGeneral({ ...general, console: !general.console })}>
                              网页文字回复
                            </button>
                          </div>
                          <div className="s-grid-2">
                            <div className="s-row">
                              <label className="s-label" htmlFor="ed-char-name">角色名字</label>
                              <input
                                id="ed-char-name"
                                className="s-input"
                                value={subject.character.name}
                                onChange={(e) => {
                                  const next = e.target.value;
                                  setSubject({ ...subject, character: { ...subject.character, name: next } });
                                  onBotNamePreview(next.trim());
                                }}
                              />
                            </div>
                            <div className="s-row">
                              <label className="s-label" htmlFor="ed-char-oneline">一句话简介</label>
                              <input
                                id="ed-char-oneline"
                                className="s-input"
                                value={subject.character.one_line}
                                onChange={(e) => setSubject({ ...subject, character: { ...subject.character, one_line: e.target.value } })}
                              />
                            </div>
                          </div>

                          <div className="s-row">
                            <span className="s-label">猫咪外观</span>
                            <div className="variant-grid" id="variantPicker" role="radiogroup" aria-label="猫头形象变体"
                              onKeyDown={(event) => {
                                if (!["ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown"].includes(event.key)) return;
                                event.preventDefault();
                                const buttons = Array.from(event.currentTarget.querySelectorAll("button"));
                                const index = buttons.indexOf(event.target as HTMLButtonElement);
                                const step = event.key === "ArrowLeft" || event.key === "ArrowUp" ? -1 : 1;
                                const next = buttons[(index + step + buttons.length) % buttons.length];
                                next?.focus();
                                next?.click();
                              }}>
                              {CAT_VARIANTS.map((v) => {
                                const activeV = subject.character.mascot_variant === v.id;
                                return (
                                  <button
                                    key={v.id}
                                    type="button"
                                    role="radio"
                                    aria-checked={activeV}
                                    tabIndex={activeV ? 0 : -1}
                                    className={`seg-chip ${activeV ? "active" : ""}`}
                                    title={v.note}
                                    onClick={() => {
                                      setSubject({ ...subject, character: { ...subject.character, mascot_variant: v.id } });
                                      onVariantPreview(v.id);
                                    }}
                                  >
                                    {v.name}
                                  </button>
                                );
                              })}
                            </div>
                          </div>

                          <div className="s-grid-2">
                            <div className="s-row">
                              <label className="s-label" htmlFor="ed-persona">角色性格</label>
                              <textarea id="ed-persona"
                                className="s-textarea"
                                value={subject.character.persona}
                                onChange={(e) => setSubject({ ...subject, character: { ...subject.character, persona: e.target.value } })}
                              />
                            </div>
                            <div className="s-row">
                              <label className="s-label" htmlFor="ed-speech-style">说话习惯</label>
                              <textarea id="ed-speech-style"
                                className="s-textarea"
                                value={subject.character.speech_style}
                                onChange={(e) => setSubject({ ...subject, character: { ...subject.character, speech_style: e.target.value } })}
                              />
                            </div>
                          </div>
                        </div>
                      ) : null}

                      {show("models") ? (
                        <div className="s-group">
                          <div className="s-group-head">
                            <span className="s-group-title">模型分工与主动思考</span>
                            {pt ? (
                              <button type="button" className="ed-btn" disabled={!!proactiveReason} title={proactiveReason} aria-pressed={pt.enabled} onClick={() => void handleToggleProactive()}>
                                主动思考：{pt.enabled ? `已开启 (${Math.round(pt.idle_seconds / 60)}m)` : "已暂停"}
                              </button>
                            ) : null}
                          </div>
                          {subject ? (
                            <div className="s-grid-2">
                              <div className="s-row">
                                <label className="s-label" htmlFor="ed-foreground">前台主脑模型</label>
                                <select id="ed-foreground"
                                  className="s-input"
                                  value={subject.foreground}
                                  onChange={(e) => setSubject({ ...subject, foreground: e.target.value })}
                                >
                                  {models.map((m) => (
                                    <option key={m.name} value={m.name}>{m.name} ({m.model})</option>
                                  ))}
                                </select>
                              </div>
                              <div className="s-row">
                                <label className="s-label" htmlFor="ed-attention">注意分流模型</label>
                                <select id="ed-attention"
                                  className="s-input"
                                  value={subject.attention}
                                  onChange={(e) => setSubject({ ...subject, attention: e.target.value })}
                                >
                                  <option value="">不单独启用</option>
                                  {models.map((m) => (
                                    <option key={m.name} value={m.name}>{m.name} ({m.model})</option>
                                  ))}
                                </select>
                              </div>
                            </div>
                          ) : null}
                          {models.map((m, idx) => (
                            <div key={m.name} className="s-model-row">
                              <div>
                                <strong>{m.name}</strong>
                                <span style={{ marginLeft: 8 }}>{m.kind} · {m.has_api_key ? m.api_key_hint || "已配 Key" : "未配 Key"}</span>
                              </div>
                              <input
                                className="s-input"
                                aria-label={`${m.name} 模型名称`}
                                value={m.model}
                                onChange={(e) => {
                                  const next = [...models];
                                  next[idx] = { ...m, model: e.target.value };
                                  setModels(next);
                                }}
                              />
                            </div>
                          ))}
                        </div>
                      ) : null}

                      {show("plugins") ? (
                        <div className="s-group">
                          <div className="s-group-head">
                            <span className="s-group-title">已配置通道与插件（{plugins.length}）</span>
                          </div>
                          {plugins.length === 0 ? (
                            <div className="empty-whisper" style={{ padding: 14 }}>当前配置中没有额外插件。</div>
                          ) : (
                            plugins.map((pl, idx) => (
                              <div key={`${pl.instance_id}-${idx}`} className="s-model-row">
                                <div>
                                  <strong>{pl.instance_id}</strong>
                                  <span style={{ marginLeft: 8 }}>entry: {pl.entry}</span>
                                </div>
                                <button
                                  type="button"
                                  aria-pressed={pl.enabled}
                                  className={`seg-chip ${pl.enabled ? "active" : ""}`}
                                  onClick={() => {
                                    const next = [...plugins];
                                    next[idx] = { ...pl, enabled: !pl.enabled };
                                    setPlugins(next);
                                  }}
                                >
                                  {pl.enabled ? "已启用" : "已停用"}
                                </button>
                              </div>
                            ))
                          )}
                        </div>
                      ) : null}

                      {show("storage") ? (
                        <div className="s-group">
                          <div className="s-group-head">
                            <span className="s-group-title">存储健康与过期清理</span>
                            <button type="button" className="ed-btn" disabled={cleaning || !state.online} onClick={() => void handleCleanStorage()}>
                              {cleaning ? "清理中…" : "立即清理过期数据"}
                            </button>
                          </div>
                          {storageStats ? (
                            <div className="studio-facts">
                              <div className="studio-fact"><span>SQLite 主库</span><strong className="mono">{formatBytes(storageStats.db_bytes)}</strong></div>
                              <div className="studio-fact"><span>WAL 日志</span><strong className="mono">{formatBytes(storageStats.wal_bytes)}</strong></div>
                              <div className="studio-fact"><span>媒体附件 ({storageStats.media_count})</span><strong className="mono">{formatBytes(storageStats.media_disk_bytes)}</strong></div>
                              <div className="studio-fact"><span>调试轨迹</span><strong className="mono">{formatBytes(storageStats.debug_trace_bytes)}</strong></div>
                            </div>
                          ) : (
                            <div className="empty-whisper" style={{ padding: 12 }}>连上本机 Engine 后显示实时磁盘占用。</div>
                          )}
                        </div>
                      ) : null}
                    </>
                  )}
                </div>
              </div>

              <aside className="settings-mirror-col dense-mirror-col">
                <div className="mirror-card poster-mirror dense-mirror">
                  <div className="mirror-tag mono">角色预览</div>
                  <div className="cat-anchor" id="slotCat5" />
                  <div className="mirror-name poster-mirror-name" title={botName}>{botName || "Purrcept"}</div>
                  <div className="mirror-meta mono">{fgModelName}</div>

                  <div className="mirror-summary-list">
                    <div className="m-sum-row"><span>外观</span><strong className="mono">{variantMeta.name}</strong></div>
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
