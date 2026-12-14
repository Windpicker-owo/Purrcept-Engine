import { useCallback, useEffect, useMemo, useState, type ReactElement } from "react";
    import type { PanelClient, PanelState } from "../client";
    import type { ModelUsage, ModelUsagePeriod } from "../contracts";
    import { formatCompact, formatDateTime, formatHHMM, formatLatency, formatRate } from "./spreads";

    const PERIODS: readonly { id: ModelUsagePeriod; label: string }[] = [
      { id: "24h", label: "近 24 小时" },
      { id: "7d", label: "近 7 天" },
      { id: "30d", label: "近 30 天" },
      { id: "all", label: "全部" },
    ];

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

      const loadUsage = useCallback(async (p: ModelUsagePeriod): Promise<void> => {
        setLoading(true);
        setError(null);
        try {
          const res = await client.modelUsage(p);
          setUsage(res);
          onHitRateChange?.(
            res.total.cache_hit_rate !== null
              ? `${(res.total.cache_hit_rate * 100).toFixed(1)}% 缓存`
              : `${formatCompact(res.total.total_tokens)} tok`,
          );
        } catch (err) {
          setError(err instanceof Error ? err.message : String(err));
        } finally {
          setLoading(false);
        }
      }, [client, onHitRateChange]);

      useEffect(() => {
        setUsage(null);
        if (state.online) void loadUsage(period);
      }, [client, loadUsage, period, state.online]);

      useEffect(() => {
        if (active && state.online && !usage && !loading && !error) void loadUsage(period);
      }, [active, error, loadUsage, loading, period, state.online, usage]);

      const hitText = useMemo(() => {
        if (!usage) return "—";
        if (usage.total.cache_hit_rate !== null) return `${(usage.total.cache_hit_rate * 100).toFixed(1)}%`;
        return formatCompact(usage.total.total_tokens);
      }, [usage]);

      const hitSubtitle = useMemo(() => {
        if (!usage) return loading ? "正在拉取本机模型调用账本…" : "连上本机服务后即可查看实时缓存命中与耗时。";
        if (usage.total.attempts === 0) return "这段时间还没跑过模型请求，零消耗躺平中～";
        const ratio =
          usage.total.output_tokens > 0
            ? Math.round(usage.total.input_tokens / usage.total.output_tokens)
            : usage.total.input_tokens;
        return `共 ${usage.overview.requests} 次请求 · 缓存命中 ${formatCompact(usage.total.cached_input_tokens)} tok · 输入/输出约 ${ratio}:1！`;
      }, [loading, usage]);

      const series = usage?.series ?? [];
      const visibleSeries = series.length > 20 ? series.slice(-20) : series;
      const maxBucket = Math.max(1, ...visibleSeries.map((b) => Math.max(1, b.total_tokens)));
      const totalTok = Math.max(1, usage?.total.total_tokens ?? 1);
      const successPct = usage?.overview.success_rate !== null && usage?.overview.success_rate !== undefined
        ? Math.round(usage.overview.success_rate * 100)
        : 100;

      return (
        <section className="spread poster-usage" data-index="4" aria-label="模型用量与缓存">
          <div className="poster-bg-num" aria-hidden="true">05</div>
          <div className="spread-frame dense-spread">
            <div className="dense-usage-grid">
              <aside className="poster-hero-col left-aligned dense-usage-rail">
                <div className="poster-cat-stack compact-stack">
                  <div className="cat-anchor" id="slotCat4" style={{ width: 210, height: 210 }} />
                  <div className="monument-num poster-monument dense-monument">{hitText}</div>
                </div>
                <div className="monument-label">Prompt 缓存命中率</div>
                <p className="poster-whisper compact-whisper">{hitSubtitle}</p>

                <div className="ws-filters dense-filters">
                  {PERIODS.map((p) => (
                    <button
                      key={p.id}
                      type="button"
                      className={`seg-chip${period === p.id ? " active" : ""}`}
                      onClick={() => {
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
                    <div className="sub-kpi-lbl">总 Token 吞吐</div>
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
                    <span>请求成功率与健康度</span>
                    <strong className="mono">{usage ? `${formatRate(usage.overview.success_rate)} (${usage.overview.succeeded_attempts}/${usage.total.attempts})` : "—"}</strong>
                  </div>
                  <div className="budget-track">
                    <div className="budget-fill" style={{ width: `${successPct}%` }} />
                  </div>
                </div>
              </aside>

              <div className="usage-right-col dense-usage-right" data-inner-scroll="true">
                {error ? <div className="inline-error">用量读取失败：{error}</div> : null}

                <div className="usage-chart-card dense-chart-card">
                  <div className="chart-head">
                    <div className="td-section-label" style={{ margin: 0 }}>Token 构成与分时段曲线（缓存命中 vs 未命中 vs 输出）</div>
                    <div className="chart-legend">
                      <span><i style={{ background: "var(--ink)", opacity: 0.85 }} />缓存命中</span>
                      <span><i style={{ background: "var(--ink-soft)", opacity: 0.45 }} />未命中入</span>
                      <span><i style={{ background: "var(--accent)", opacity: 0.9 }} />输出</span>
                      <button type="button" className="tiny-link-btn" disabled={loading} onClick={() => void loadUsage(period)}>
                        {loading ? "…" : "刷新"}
                      </button>
                    </div>
                  </div>
                  {visibleSeries.length === 0 ? (
                    <div className="empty-whisper">{loading ? "正在加载统计曲线…" : "当前时间窗口暂无分时段数据。"}</div>
                  ) : (
                    <div className="bar-chart">
                      {visibleSeries.map((b) => {
                        const totalH = Math.max(14, Math.round((b.total_tokens / maxBucket) * 150));
                        const cached = b.cached_input_tokens;
                        const uncached = Math.max(0, b.input_tokens - cached);
                        const out = b.output_tokens;
                        const sum = Math.max(1, cached + uncached + out);
                        const outH = out > 0 ? Math.max(2, Math.round((out / sum) * totalH)) : 0;
                        const uncH = uncached > 0 ? Math.max(2, Math.round((uncached / sum) * totalH)) : 0;
                        const cacH = Math.max(2, totalH - outH - uncH);
                        const lbl = period === "24h" ? formatHHMM(b.start_at) : formatDateTime(b.start_at).slice(0, 5);
                        return (
                          <div
                            key={b.start_at}
                            className="bar-col"
                            title={`${formatDateTime(b.start_at)} · 总 ${formatCompact(b.total_tokens)} (缓存 ${formatCompact(cached)} / 未命中 ${formatCompact(uncached)} / 出 ${formatCompact(out)})`}
                          >
                            <span className="bar-val-tip mono">{formatCompact(b.total_tokens)}</span>
                            <div className="u-bar-stack">
                              {outH > 0 ? <div className="u-bar-seg out" style={{ height: outH }} /> : null}
                              {uncH > 0 ? <div className="u-bar-seg uncached" style={{ height: uncH }} /> : null}
                              <div className="u-bar-seg cached" style={{ height: cacH }} />
                            </div>
                            <span className="bar-lbl mono">{lbl}</span>
                          </div>
                        );
                      })}
                    </div>
                  )}
                </div>

                <div className="usage-table-card dense-table-card">
                  <div className="usage-tab-bar">
                    <div className="td-section-label" style={{ margin: 0 }}>细粒度消耗台账</div>
                    <div className="ws-filters">
                      <button type="button" className={`seg-chip${tab === "models" ? " active" : ""}`} onClick={() => setTab("models")}>
                        按模型 ({usage?.model_metrics.length ?? 0})
                      </button>
                      <button type="button" className={`seg-chip${tab === "scopes" ? " active" : ""}`} onClick={() => setTab("scopes")}>
                        按模块 ({usage?.scopes.length ?? 0})
                      </button>
                      <button type="button" className={`seg-chip${tab === "recent" ? " active" : ""}`} onClick={() => setTab("recent")}>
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
                                  <td className="num mono">{formatLatency(m.p50_latency_ms)}</td>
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
                          {(usage?.recent_attempts ?? []).slice(0, 30).map((a) => (
                            <tr key={a.attempt_id}>
                              <td className="mono">{formatHHMM(a.created_at)}</td>
                              <td>
                                <span className="mono" style={{ fontWeight: 600 }}>{a.model}</span>
                                <span className="u-model-sub">{a.scope}</span>
                              </td>
                              <td><span className="hit-pill mono">{a.outcome}</span></td>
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
    