/** 按时间范围读取模型用量，图表与明细使用同一批宿主统计。 */
import { useCallback, useEffect, useMemo, useRef, useState, type ReactElement } from "react";
    import type { PanelClient, PanelState } from "../client";
    import type { ModelUsage, ModelUsagePeriod } from "../contracts";
    import { mark } from "../semantics";
    import { formatCompact, formatDateTime, formatHHMM, formatLatency, formatRate } from "./spreads";

    const PERIODS: readonly { id: ModelUsagePeriod; label: string }[] = [
      { id: "24h", label: "近 24 小时" },
      { id: "7d", label: "近 7 天" },
      { id: "30d", label: "近 30 天" },
      { id: "all", label: "全部" },
    ];

    /** 按时间范围读取模型用量。 */
    export function SpreadUsage({
      client,
      state,
      active,
      onNudge,
      onHitRateChange,
    }: {
      client: PanelClient;
      state: PanelState;
      active: boolean;
      onNudge: (dx: number, dy: number, roll: number) => void;
      onHitRateChange?: (label: string) => void;
    }): ReactElement {
      const [period, setPeriod] = useState<ModelUsagePeriod>("24h");
      const [tab, setTab] = useState<"models" | "scopes" | "recent">("models");
      const [usage, setUsage] = useState<ModelUsage | null>(null);
      const [loading, setLoading] = useState(false);
      const [error, setError] = useState<string | null>(null);

      const [highlight, setHighlight] = useState<number | null>(null);
      const request = useRef(0);
      const loadUsage = useCallback(async (p: ModelUsagePeriod): Promise<void> => {
        const version = ++request.current;
        setLoading(true);
        setError(null);
        try {
          const res = await client.modelUsage(p);
          // 快速切换统计周期时只接收最后一次选择的汇总和趋势。
          if (version !== request.current) return;
          setUsage(res);
          onHitRateChange?.(
            res.total.cache_hit_rate !== null
              ? `缓存 ${formatRate(res.total.cache_hit_rate)}`
              : `${formatCompact(res.total.total_tokens)} tok`,
          );
        } catch (err) {
          if (version !== request.current) return;
          setError(err instanceof Error ? err.message : String(err));
        } finally {
          if (version === request.current) setLoading(false);
        }
      }, [client, onHitRateChange]);

      useEffect(() => {
        if (!state.online) return;
        void loadUsage(period);
        return () => { request.current++; };
      }, [loadUsage, period, state.online]);

      const hitText = useMemo(() => {
        if (!usage) return "—";
        if (usage.total.cache_hit_rate !== null) return `${(usage.total.cache_hit_rate * 100).toFixed(1)}%`;
        return formatCompact(usage.total.total_tokens);
      }, [usage]);

      const hitSubtitle = useMemo(() => {
        if (!usage) return loading ? "正在读取用量…" : "暂无统计";
        if (!usage.total.attempts) return "所选时间内没有模型请求。";
        return `${usage.overview.requests} 次请求，${formatCompact(usage.total.cached_input_tokens)} 个 Token 命中缓存`;
      }, [loading, usage]);

      const visibleSeries = usage?.series ?? [];
      const focused = highlight === null ? undefined : visibleSeries[highlight];
      const maxBucket = Math.max(1, ...visibleSeries.map((b) => Math.max(1, b.total_tokens)));
      const totalTok = Math.max(1, usage?.total.total_tokens ?? 1);
      const successPct = usage?.overview.success_rate !== null && usage?.overview.success_rate !== undefined
        ? Math.round(usage.overview.success_rate * 100)
        : 0;

      return (
        <section inert={!active} className="spread poster-usage" data-index="4" aria-label="模型用量与缓存">
          <div className="poster-bg-num" aria-hidden="true">05</div>
          <div className="spread-frame dense-spread">
            <div className="dense-usage-grid">
              <aside className="poster-hero-col left-aligned dense-usage-rail">
                <div className="poster-cat-stack compact-stack">
                  <div className="cat-anchor" id="slotCat4" />
                  <div className="monument-num poster-monument dense-monument">{hitText}</div>
                </div>
                <div className="monument-label">{usage && usage.total.cache_hit_rate === null ? "Token 总量" : "提示词缓存命中率"}</div>
                <p className="poster-whisper compact-whisper">{hitSubtitle}</p>

                <div className="ws-filters dense-filters">
                  {PERIODS.map((p) => (
                    <button
                      key={p.id}
                      type="button"
                      className={`seg-chip${period === p.id ? " active" : ""}`}
                      aria-pressed={period === p.id} disabled={!state.online}
                      onClick={() => {
                        if (p.id === period) return;
                        setHighlight(null);
                        setUsage(null);
                        setPeriod(p.id);
                        onNudge(0.24, -0.14, 1.1);
                      }}
                    >
                      {p.label}
                    </button>
                  ))}
                </div>

                <div className="usage-sub-kpis dense-kpis">
                  <div className="sub-kpi-tile">
                    <div className="sub-kpi-lbl">Token 总量</div>
                    <div className="sub-kpi-val mono">{usage ? formatCompact(usage.total.total_tokens) : "—"}</div>
                    <div className="sub-kpi-sub">
                      {usage ? `入 ${formatCompact(usage.total.input_tokens)} · 出 ${formatCompact(usage.total.output_tokens)}` : "等待数据"}
                    </div>
                  </div>
                  <div className="sub-kpi-tile">
                    <div className="sub-kpi-lbl">缓存命中 Token</div>
                    <div className="sub-kpi-val mono">{usage ? formatCompact(usage.total.cached_input_tokens) : "—"}</div>
                    <div className="sub-kpi-sub">
                      {usage ? `写入 ${formatCompact(usage.total.cache_write_input_tokens)}` : "—"}
                    </div>
                  </div>
                  <div className="sub-kpi-tile">
                    <div className="sub-kpi-lbl">延迟 P50 / P95</div>
                    <div className="sub-kpi-val mono">
                      {usage ? `${formatLatency(usage.overview.p50_latency_ms)} / ${formatLatency(usage.overview.p95_latency_ms)}` : "—"}
                    </div>
                    <div className="sub-kpi-sub">
                      {usage ? `均值 ${formatLatency(usage.overview.avg_latency_ms)}` : "—"}
                    </div>
                  </div>
                  <div className="sub-kpi-tile">
                    <div className="sub-kpi-lbl">请求 / 尝试</div>
                    <div className="sub-kpi-val mono">
                      {usage ? `${usage.overview.requests} / ${usage.total.attempts}` : "—"}
                    </div>
                    <div className="sub-kpi-sub">
                      {usage ? `失败 ${usage.overview.failed_attempts} · 重试 ${usage.overview.retry_attempts}` : "—"}
                    </div>
                  </div>
                </div>

                <div className="budget-meter-card">
                  <div className="budget-head">
                    <span>请求成功率</span>
                    <strong className="mono">{usage && usage.overview.success_rate !== null ? `${formatRate(usage.overview.success_rate)} (${usage.overview.succeeded_attempts}/${usage.total.attempts})` : "—"}</strong>
                  </div>
                  {usage && usage.overview.success_rate !== null && (
                    <div className="budget-track">
                      <div className="budget-fill" style={{ width: `${successPct}%` }} />
                    </div>
                  )}
                </div>
              </aside>

              <div className="usage-right-col dense-usage-right" data-inner-scroll="true">
                {error ? <div className="inline-error">用量读取失败：{error}</div> : null}

                <div className="usage-chart-card dense-chart-card">
                  <div className="chart-head">
                    <div className="td-section-label" style={{ margin: 0 }}>Token 用量趋势</div>
                    <div className="chart-legend">
                      <span><i style={{ background: "var(--ink)", opacity: 0.85 }} />缓存命中</span>
                      <span><i style={{ background: "var(--ink-soft)", opacity: 0.45 }} />未命中</span>
                      <span><i style={{ background: "var(--accent)", opacity: 0.9 }} />输出</span>
                      <button type="button" className="tiny-link-btn" disabled={loading || !state.online} onClick={() => void loadUsage(period)}>
                        {loading ? "…" : "刷新"}
                      </button>
                    </div>
                  </div>
                  {visibleSeries.length === 0 || !visibleSeries.some((bucket) => bucket.total_tokens > 0) ? (
                    <div className="empty-whisper">{loading ? "正在加载统计曲线…" : "当前时间窗口暂无分时段数据。"}</div>
                  ) : (
                    <div className="bar-chart" onMouseLeave={() => setHighlight(null)}>
                      <div className="bucket-detail" aria-hidden="true">
                        {focused && (
                          <>
                            <b>{formatDateTime(focused.start_at)}</b>
                            <span>共 {formatCompact(focused.total_tokens)}</span>
                            <span>命中 {formatCompact(focused.cached_input_tokens)}</span>
                            <span>未命中 {formatCompact(Math.max(0, focused.input_tokens - focused.cached_input_tokens))}</span>
                            <span>输出 {formatCompact(focused.output_tokens)}</span>
                          </>
                        )}
                      </div>
                      {visibleSeries.map((b, index) => {
                        const totalH = (b.total_tokens / maxBucket) * 150;
                        const cached = b.cached_input_tokens;
                        const uncached = Math.max(0, b.input_tokens - cached);
                        const out = b.output_tokens;
                        const sum = Math.max(1, cached + uncached + out);
                        const outH = out > 0 ? Math.max(2, Math.round((out / sum) * totalH)) : 0;
                        const uncH = uncached > 0 ? Math.max(2, Math.round((uncached / sum) * totalH)) : 0;
                        const cacH = cached > 0 ? Math.max(2, Math.round((cached / sum) * totalH)) : 0;
                        // 时间标签按列抽样，所有实际时段仍可通过悬停、触摸和方向键查看。
                        const lbl = period === "24h" ? formatHHMM(b.start_at) : formatDateTime(b.start_at).slice(0, 5);
                        const showLabel = index % Math.ceil(visibleSeries.length / 6) === 0;
                        return (
                          <button
                            key={b.start_at}
                            type="button"
                            className="bar-col"
                            tabIndex={index === (highlight ?? 0) ? 0 : -1}
                            aria-pressed={index === highlight}
                            onFocus={() => setHighlight(index)}
                            onClick={() => setHighlight(index)}
                            onMouseEnter={() => setHighlight(index)}
                            onBlur={() => setHighlight(null)}
                            onKeyDown={(event) => {
                              if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
                              event.preventDefault();
                              const target = index + (event.key === "ArrowLeft" ? -1 : 1);
                              const bars = event.currentTarget.parentElement?.querySelectorAll<HTMLButtonElement>(".bar-col");
                              bars?.[target]?.focus();
                            }}
                            aria-label={`${formatDateTime(b.start_at)}，共 ${b.total_tokens} 个 Token，缓存命中 ${cached}，未命中 ${uncached}，输出 ${out}`}
                          >
                            <div className="u-bar-stack">
                              {outH > 0 ? <div className="u-bar-seg out" style={{ height: outH }} /> : null}
                              {uncH > 0 ? <div className="u-bar-seg uncached" style={{ height: uncH }} /> : null}
                              <div className="u-bar-seg cached" style={{ height: cacH }} />
                            </div>
                            <span className="bar-lbl mono">{showLabel ? lbl : ""}</span>
                          </button>
                        );
                      })}
                    </div>
                  )}
                </div>

                <div className="usage-table-card dense-table-card">
                  <div className="usage-tab-bar">
                    <div className="td-section-label" style={{ margin: 0 }}>调用明细</div>
                    <div className="ws-filters">
                      <button type="button" aria-pressed={tab === "models"} className={`seg-chip${tab === "models" ? " active" : ""}`} onClick={() => setTab("models")}>
                        按模型 ({usage?.model_metrics.length ?? 0})
                      </button>
                      <button type="button" aria-pressed={tab === "scopes"} className={`seg-chip${tab === "scopes" ? " active" : ""}`} onClick={() => setTab("scopes")}>
                        按模块 ({usage?.scopes.length ?? 0})
                      </button>
                      <button type="button" aria-pressed={tab === "recent"} className={`seg-chip${tab === "recent" ? " active" : ""}`} onClick={() => setTab("recent")}>
                        最近调用 ({usage?.recent_attempts.length ?? 0})
                      </button>
                    </div>
                  </div>

                  <div style={{ overflowX: "auto" }}>
                    {tab === "models" ? (
                      <table className="u-table">
                        <thead>
                          <tr>
                            <th>模型</th>
                            <th className="num">请求</th>
                            <th className="num">输入</th>
                            <th className="num">缓存命中</th>
                            <th className="num">输出</th>
                            <th className="num">P95</th>
                            <th className="num">占比</th>
                          </tr>
                        </thead>
                        <tbody>
                          {(usage?.model_metrics ?? []).length === 0 ? (
                            <tr><td colSpan={7} className="empty-whisper">暂无模型明细</td></tr>
                          ) : (
                            (usage?.model_metrics ?? []).map((m) => {
                              const share = Math.round((m.total_tokens / totalTok) * 100);
                              return (
                                <tr key={m.model}>
                                  <td><span className="mono" style={{ fontWeight: 700, color: "var(--ink)" }}>{m.model}</span></td>
                                  <td className="num mono">{m.requests}</td>
                                  <td className="num mono">{formatCompact(m.input_tokens)}</td>
                                  <td className="num"><span className="hit-pill mono">{formatRate(m.cache_hit_rate)}</span></td>
                                  <td className="num mono">{formatCompact(m.output_tokens)}</td>
                                  <td className="num mono">{formatLatency(m.p95_latency_ms)}</td>
                                  <td className="num">
                                    <span className="u-share-wrap">
                                      <span className="u-share-bar"><i style={{ width: `${share}%` }} /></span>
                                      <span className="mono" style={{ fontSize: 11 }}>{share}%</span>
                                    </span>
                                  </td>
                                </tr>
                              );
                            })
                          )}
                        </tbody>
                      </table>
                    ) : tab === "scopes" ? (
                      <table className="u-table">
                        <thead>
                          <tr>
                            <th>模块作用域</th>
                            <th className="num">请求</th>
                            <th className="num">输入</th>
                            <th className="num">缓存命中</th>
                            <th className="num">输出</th>
                            <th className="num">P95</th>
                          </tr>
                        </thead>
                        <tbody>
                          {!usage?.scopes.length && <tr><td colSpan={6} className="empty-whisper">暂无模块明细</td></tr>}
                          {(usage?.scopes ?? []).map((sc) => (
                            <tr key={sc.scope}>
                              <td><span className="mono" style={{ fontWeight: 700 }}>{sc.scope}</span></td>
                              <td className="num mono">{sc.requests}</td>
                              <td className="num mono">{formatCompact(sc.input_tokens)}</td>
                              <td className="num"><span className="hit-pill mono">{formatRate(sc.cache_hit_rate)}</span></td>
                              <td className="num mono">{formatCompact(sc.output_tokens)}</td>
                              <td className="num mono">{formatLatency(sc.p95_latency_ms)}</td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    ) : (
                      <table className="u-table">
                        <thead>
                          <tr>
                            <th>时间</th>
                            <th>模型 / 作用域</th>
                            <th>结果</th>
                            <th className="num">输入 (缓存)</th>
                            <th className="num">输出</th>
                            <th className="num">耗时</th>
                          </tr>
                        </thead>
                        <tbody>
                          {!usage?.recent_attempts.length && <tr><td colSpan={6} className="empty-whisper">暂无调用记录</td></tr>}
                          {(usage?.recent_attempts ?? []).slice(0, 30).map((a) => (
                            <tr key={a.attempt_id}>
                              <td className="mono">{formatHHMM(a.created_at)}</td>
                              <td>
                                <span className="mono" style={{ fontWeight: 600 }}>{a.model}</span>
                                <span className="u-model-sub">{a.scope}</span>
                              </td>
                              <td><span className={`attempt-outcome mono ${a.outcome === "succeeded" ? "ok" : ""}`}>{a.outcome === "succeeded" ? "成功" : mark(a.outcome).label}</span></td>
                              <td className="num mono">{formatCompact(a.input_tokens)} ({formatCompact(a.cached_input_tokens)})</td>
                              <td className="num mono">{formatCompact(a.output_tokens)}</td>
                              <td className="num mono">{formatLatency(a.latency_ms)}</td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    )}
                  </div>
                </div>
              </div>
            </div>
          </div>
        </section>
      );
    }
