import { useCallback, useEffect, useMemo, useState, type ReactElement } from "react";
    import type { PanelClient, PanelState } from "../client";
    import { reviewTarget, type Action, type Review, type ReviewItem } from "../contracts";
    import type { AttentionItem } from "../model/attention";
    import { ActionNodeCard, type ActionCardData } from "./ActionNodeCard";
    import { formatDateTime, formatHHMM } from "./spreads";

    export interface TraceSummaryCounts {
      total: number;
      issues: number;
      attention: number;
    }

    function actionDuration(a: Action): string {
      if (a.finished_at === null) return "运行中";
      const s = Math.max(0, a.finished_at - a.created_at);
      return s >= 10 ? `${s.toFixed(1)}s` : `${s.toFixed(2)}s`;
    }

    function actionTitle(a: Action): string {
      if (a.calls.length === 0) return a.error?.text || `行动 ${a.action_id.slice(0, 8)}`;
      const paths = a.calls.map((c) => c.path.split(".").slice(-2).join("."));
      const uniq = Array.from(new Set(paths));
      return uniq.slice(0, 3).join(" → ") + (uniq.length > 3 ? ` 等 ${a.calls.length} 步` : "");
    }

    function toCardDataFromAction(a: Action): ActionCardData {
      return {
        actionId: a.action_id,
        state: a.state,
        dur: actionDuration(a),
        error: a.error?.text ?? null,
        calls: a.calls.map((c) => ({
          callId: c.call_id,
          path: c.path,
          state: c.state,
          detail: c.error?.text || c.result?.text || undefined,
          dur: c.started_at !== null && c.finished_at !== null ? `${Math.max(0, c.finished_at - c.started_at).toFixed(2)}s` : undefined,
        })),
      };
    }

    export function SpreadTrace({
      client,
      state,
      attention,
      active,
      initialActionId,
      onNudge,
      onCheer,
      onCountsChange,
    }: {
      client: PanelClient;
      state: PanelState;
      attention: readonly AttentionItem[];
      active: boolean;
      initialActionId: string | null;
      onNudge: (dx: number, dy: number, roll: number) => void;
      onCheer: () => void;
      onCountsChange?: (counts: TraceSummaryCounts) => void;
    }): ReactElement {
      const [filter, setFilter] = useState<"all" | "issues" | "attention">("all");
      const [kind, setKind] = useState<"action" | "turn" | "call">("action");
      const [remoteItems, setRemoteItems] = useState<ReviewItem[]>([]);
      const [nextCursor, setNextCursor] = useState<string | null>(null);
      const [loadingList, setLoadingList] = useState(false);
      const [selectedId, setSelectedId] = useState<string>(initialActionId ?? "");
      const [detail, setDetail] = useState<Review | null>(null);
      const [loadingDetail, setLoadingDetail] = useState(false);
      const [detailError, setDetailError] = useState<string | null>(null);
      const [rating, setRating] = useState<"good" | "bad" | null>(null);
      const [comment, setComment] = useState("");
      const [submitting, setSubmitting] = useState(false);
      const [submitMsg, setSubmitMsg] = useState<string | null>(null);

      const snapshotActions = state.snapshot?.recent_actions ?? [];
      const activities = state.snapshot?.activities ?? [];
      const runningActivities = activities.filter((a) => a.state === "running" || a.state === "paused");

      const loadTargets = useCallback(
        async (cursor: string | null = null, append = false): Promise<void> => {
          if (!state.online) return;
          setLoadingList(true);
          try {
            const res = await client.reviewTargets(kind, cursor);
            setRemoteItems((prev) => (append ? [...prev, ...res.items] : res.items));
            setNextCursor(res.next_cursor);
          } catch {
            // fallback gracefully
          } finally {
            setLoadingList(false);
          }
        },
        [client, kind, state.online],
      );

      useEffect(() => {
        setRemoteItems([]);
        setSelectedId("");
        setDetail(null);
      }, [client]);

      useEffect(() => {
        if (active && state.online) void loadTargets(null, false);
      }, [active, state.online, kind, loadTargets]);

      useEffect(() => {
        if (initialActionId) {
          setSelectedId(initialActionId);
          setFilter("all");
        }
      }, [initialActionId]);

      interface UnifiedTraceRow {
        id: string;
        reviewId: string;
        kind: "action" | "turn" | "call";
        title: string;
        source: string;
        state: string;
        time: string;
        dur: string;
        beads: string[];
        action?: Action;
      }

      const rows = useMemo<UnifiedTraceRow[]>(() => {
        const map = new Map<string, UnifiedTraceRow>();
        if (kind === "action") {
          for (const a of snapshotActions) {
            map.set(a.action_id, {
              id: a.action_id,
              reviewId: a.action_id,
              kind: "action",
              title: actionTitle(a),
              source: "play_action",
              state: a.state,
              time: formatHHMM(a.created_at),
              dur: actionDuration(a),
              beads: a.calls.map((c) => c.state),
              action: a,
            });
          }
        }
        for (const item of remoteItems) {
          const rid = item.target_kind === "action" ? item.target_id : `${item.target_kind}:${item.target_id}`;
          if (!map.has(rid)) {
            map.set(rid, {
              id: rid,
              reviewId: rid,
              kind: item.target_kind,
              title: item.label || item.target_id,
              source: item.target_kind === "turn" ? "思考轮次" : item.target_kind === "call" ? "单步调用" : "play_action",
              state: item.state,
              time: formatHHMM(item.created_at),
              dur: "",
              beads: [item.state],
            });
          }
        }
        return Array.from(map.values());
      }, [kind, remoteItems, snapshotActions]);

      const issueRows = useMemo(() => rows.filter((r) => r.state !== "completed" && r.state !== "confirmed"), [rows]);

      useEffect(() => {
        onCountsChange?.({ total: rows.length, issues: issueRows.length, attention: attention.length });
      }, [attention.length, issueRows.length, onCountsChange, rows.length]);

      const filteredRows = filter === "issues" ? issueRows : rows;

      useEffect(() => {
        if (filter !== "attention" && filteredRows.length > 0 && !filteredRows.some((r) => r.reviewId === selectedId)) {
          setSelectedId(filteredRows[0]!.reviewId);
        }
      }, [filter, filteredRows, selectedId]);

      const loadDetail = useCallback(
        async (rid: string): Promise<void> => {
          if (!rid || !state.online) return;
          setLoadingDetail(true);
          setDetailError(null);
          setSubmitMsg(null);
          try {
            const res = await client.review(rid);
            setDetail(res);
          } catch (err) {
            setDetail(null);
            setDetailError(err instanceof Error ? err.message : String(err));
          } finally {
            setLoadingDetail(false);
          }
        },
        [client, state.online],
      );

      useEffect(() => {
        if (active && filter !== "attention" && selectedId && state.online) void loadDetail(selectedId);
      }, [active, filter, loadDetail, selectedId, state.online]);

      const selectedRow = filteredRows.find((r) => r.reviewId === selectedId);

      const handleSubmitReview = async (): Promise<void> => {
        if (!detail || !rating || submitting || !state.online) return;
        setSubmitting(true);
        setSubmitMsg(null);
        try {
          await client.submit(
            reviewTarget(selectedId),
            "review",
            detail.revision,
            { rating, comment: comment.trim() },
            `行为评价：${rating === "good" ? "夸一下" : "再改改"}`,
          );
          setSubmitMsg("人工评价已提交至本机引擎。");
          setComment("");
          if (rating === "good") onCheer();
          else onNudge(-0.45, 0.2, -1.6);
          void loadDetail(selectedId);
        } catch (err) {
          setSubmitMsg(err instanceof Error ? err.message : String(err));
        } finally {
          setSubmitting(false);
        }
      };

      const whisper = useMemo(() => {
        if (filter === "attention") {
          return attention.length > 0 ? `当前有 ${attention.length} 项待处理事项，点右边可直接查看详情。` : "全部事项清清爽爽，没有卡住或待确认的条目喵。";
        }
        if (!selectedRow) return "眯眼盯着右边每步回执——点击任意行动链路复盘或审查。";
        if (selectedRow.state === "unknown") return "咦，这轮有超时未知状态——先核对事实再决定要不要重跑。";
        if (selectedRow.state === "failed") return "这步踩到报错啦，点开节点看看原始回执和源码。";
        return "这条链路已落盘，右边可以展开每步参数、看原始刺激或留人工审查评价。";
      }, [attention.length, filter, selectedRow]);

      return (
        <section className="spread poster-trace" data-index="1" aria-label="轨迹与审查">
          <div className="poster-bg-num" aria-hidden="true">02</div>
          <div className="spread-frame dense-spread">
            <div className="dense-trace-grid">
              <aside className="poster-hero-col left-aligned dense-rail">
                <div className="poster-cat-stack compact-stack">
                  <div className="cat-anchor" id="slotCat1" style={{ width: 204, height: 204 }} />
                  <h2 className="poster-word dense-word">轨迹</h2>
                </div>
                <p className="poster-whisper compact-whisper">{whisper}</p>

                <div className={`activity-mini-strip${runningActivities.length > 0 ? " running" : ""}`}>
                  <i className="act-banner-dot" />
                  <span className="act-mini-text">
                    {runningActivities.length > 0
                      ? `${runningActivities[0]!.definition} · ${runningActivities.length} 个活动进行中`
                      : `后台空闲 · ${activities.length} 活动 · ${attention.length} 待处理`}
                  </span>
                  <button type="button" className="tiny-link-btn" onClick={() => { void loadTargets(null, false); onNudge(0.2, -0.1, 1.0); }}>刷新</button>
                </div>

                <div className="ws-filters dense-filters">
                  <button type="button" className={`seg-chip${filter === "all" ? " active" : ""}`} onClick={() => { setFilter("all"); onNudge(0.18, 0.04, 0.9); }}>
                    全部 <span className="mono f-cnt">{rows.length}</span>
                  </button>
                  <button type="button" className={`seg-chip${filter === "issues" ? " active" : ""}`} onClick={() => { setFilter("issues"); onNudge(-0.18, 0.06, -0.9); }}>
                    异常 <span className="mono f-cnt">{issueRows.length}</span>
                  </button>
                  <button type="button" className={`seg-chip${filter === "attention" ? " active" : ""}`} onClick={() => { setFilter("attention"); onNudge(0.24, 0.06, 1.1); }}>
                    待处理 <span className="mono f-cnt">{attention.length}</span>
                  </button>
                </div>

                {filter !== "attention" ? (
                  <div className="ws-filters dense-filters">
                    {(["action", "turn", "call"] as const).map((k) => (
                      <button key={k} type="button" className={`seg-chip${kind === k ? " active" : ""}`} onClick={() => setKind(k)}>
                        {k === "action" ? "行动" : k === "turn" ? "轮次" : "单步调用"}
                      </button>
                    ))}
                  </div>
                ) : null}

                <div className="trace-list dense-list" data-inner-scroll="true">
                  {filter === "attention" ? (
                    attention.length === 0 ? (
                      <div className="td-input-box">当前没有需要人工介入的异常、未知回执或待核对活动。</div>
                    ) : (
                      attention.map((item) => (
                        <div key={item.id} className="trace-item selected">
                          <div className="trace-item-top">
                            <span className="trace-src-pill">{item.needsUser ? "需你核对" : item.state}</span>
                            <span className="trace-rev-tag bad">待处理</span>
                          </div>
                          <div className="trace-item-title">{item.title}</div>
                          <div className="trace-item-foot"><span>{item.impact}</span></div>
                        </div>
                      ))
                    )
                  ) : filteredRows.length === 0 ? (
                    <div className="td-input-box">{loadingList ? "正在读取真实执行轨迹…" : "当前筛选下还没有记录。"}</div>
                  ) : (
                    <>
                      {filteredRows.map((row) => (
                        <button key={row.reviewId} type="button" className={`trace-item${row.reviewId === selectedId ? " selected" : ""}`} onClick={() => { setSelectedId(row.reviewId); onNudge(0.28, 0.08, 1.4); }}>
                          <div className="trace-item-top">
                            <span className="trace-src-pill">{row.source}</span>
                            <span className={`trace-rev-tag ${row.state === "completed" || row.state === "confirmed" ? "good" : row.state === "failed" || row.state === "unknown" ? "bad" : "pending"}`}>
                              {row.state === "completed" || row.state === "confirmed" ? "已确认" : row.state === "failed" ? "失败" : row.state === "unknown" ? "未知" : row.state}
                            </span>
                          </div>
                          <div className="trace-item-title">{row.title}</div>
                          <div className="trace-item-foot">
                            <span className="mini-beads">
                              {row.beads.slice(0, 8).map((b, i) => (
                                <span key={i} className={`mini-bead ${b === "confirmed" || b === "completed" ? "confirmed" : b === "failed" ? "failed" : b === "unknown" ? "unknown" : "running"}`} />
                              ))}
                            </span>
                            <span className="mono">{row.time}{row.dur ? ` · ${row.dur}` : ""}</span>
                          </div>
                        </button>
                      ))}
                      {nextCursor ? (
                        <button type="button" className="ed-btn" disabled={loadingList} onClick={() => void loadTargets(nextCursor, true)}>
                          {loadingList ? "加载中…" : "加载更早记录"}
                        </button>
                      ) : null}
                    </>
                  )}
                </div>
              </aside>

              <div className="trace-workbench" data-inner-scroll="true">
                {filter === "attention" ? (
                  <div className="tw-graph-zone">
                    <div className="tw-head">
                      <div>
                        <div className="tw-title">待处理与后台活动总览</div>
                        <div className="tw-meta-row mono"><span>{attention.length} 项待处理</span><span>·</span><span>{activities.length} 个局部活动</span></div>
                      </div>
                    </div>
                    {attention.length === 0 && activities.length === 0 ? <div className="empty-whisper">全部运行平滑，没有挂起、失败或待核对的局部活动。</div> : null}
                    {attention.map((item) => (
                      <div key={item.id} className="tw-trigger-strip">
                        <span className="tw-trigger-lbl">{item.needsUser ? "需你核对" : item.state}</span>
                        <span><strong>{item.title}</strong> — {item.impact}</span>
                      </div>
                    ))}
                    {activities.length > 0 ? (
                      <>
                        <div className="td-section-label">局部活动（me.activity）</div>
                        {activities.map((act) => (
                          <div key={act.activity_id} className="rv-history-item">
                            <div>
                              <strong>{act.definition}</strong> · {act.goal}
                              <div className="mono" style={{ fontSize: 11, color: "var(--muted)" }}>{act.activity_id} · {act.state} · 剩余 {Math.round(act.remaining_seconds)}s</div>
                            </div>
                            <span className="trace-rev-tag pending">{act.state}</span>
                          </div>
                        ))}
                      </>
                    ) : null}
                  </div>
                ) : !selectedRow ? (
                  <div className="empty-whisper">选中左侧任意一条行动、轮次或单步调用，即可在这里展开完整触发刺激、Git 执行节点图、原始脚本与人工审查面板。</div>
                ) : (
                  <>
                    <div className="tw-head">
                      <div>
                        <div className="tw-title">{selectedRow.title}</div>
                        <div className="tw-meta-row mono">
                          <span>{selectedRow.reviewId}</span><span>·</span><span>{selectedRow.source}</span><span>·</span><span>{selectedRow.time}</span>
                          {selectedRow.dur ? (<><span>·</span><span>{selectedRow.dur}</span></>) : null}
                        </div>
                      </div>
                      <span className={`tw-badge ${selectedRow.state === "completed" || selectedRow.state === "confirmed" ? "completed" : selectedRow.state === "unknown" ? "unknown" : "partial"}`}>{selectedRow.state}</span>
                    </div>

                    {detailError ? <div className="inline-error">审查材料读取失败：{detailError}</div> : null}
                    {loadingDetail ? <div className="td-input-box">正在从本机引擎读取完整上下文与回执…</div> : null}

                    {detail && detail.stimuli.length > 0 ? (
                      <div className="tw-graph-zone">
                        <div className="td-section-label">触发刺激（{detail.stimuli.length} 条）</div>
                        {detail.stimuli.slice(0, 6).map((st) => (
                          <div key={st.input_id} className="tw-trigger-strip" style={{ flexDirection: "column", alignItems: "flex-start", gap: 4 }}>
                            <div className="mono" style={{ fontSize: 11, color: "var(--muted)" }}>{st.adapter_id} · {st.display_name || "系统"} · {formatDateTime(st.occurred_at)}</div>
                            <div style={{ whiteSpace: "pre-wrap", wordBreak: "break-word" }}>{st.text.length > 420 ? `${st.text.slice(0, 420)}…` : st.text}</div>
                            {st.media.length > 0 ? (
                              <div className="rv-media-grid">
                                {st.media.filter((m) => m.media_type.startsWith("image/")).slice(0, 4).map((m) => (
                                  <img key={m.media_id} className="rv-media-thumb" src={client.apiPath(`/api/reviews/${encodeURIComponent(selectedId)}/media/${encodeURIComponent(m.media_id)}`)} alt={m.name || "刺激图片"} />
                                ))}
                              </div>
                            ) : null}
                          </div>
                        ))}
                      </div>
                    ) : null}

                    <div className="tw-graph-zone">
                      <div className="td-section-label">执行节点图（点击卡片切换简略/节点图，点单步查看真实参数与回执）</div>
                      {detail && (detail.action || detail.actions.length > 0) ? (
                        (detail.action ? [detail.action] : detail.actions).map((ra) => (
                          <ActionNodeCard
                            key={ra.action_id}
                            defaultView="graph"
                            onInteract={() => onNudge(0.18, 0.05, 0.8)}
                            data={{
                              actionId: ra.action_id,
                              state: ra.state,
                              code: ra.source,
                              output: ra.output,
                              error: ra.error,
                              calls: ra.calls.map((c) => ({ callId: c.call_id, path: c.path, state: c.state, args: c.arguments_json, detail: c.error || c.result_json || undefined })),
                            }}
                          />
                        ))
                      ) : selectedRow.action ? (
                        <ActionNodeCard defaultView="graph" onInteract={() => onNudge(0.18, 0.05, 0.8)} data={toCardDataFromAction(selectedRow.action)} />
                      ) : null}

                      {detail?.action?.source ? (
                        <>
                          <div className="td-section-label" style={{ marginTop: 6 }}>play_action 原始脚本快照</div>
                          <pre className="tw-code-pre mono">{detail.action.source}</pre>
                        </>
                      ) : null}
                    </div>

                    {detail ? (
                      <div className="rv-feedback-card">
                        <div className="td-section-label" style={{ margin: 0 }}>人工行为审查（source=human_feedback）</div>
                        <div className="rv-rating-row">
                          <button type="button" className={`rv-rate-btn good${rating === "good" ? " active" : ""}`} onClick={() => setRating("good")}>夸一下 (good)</button>
                          <button type="button" className={`rv-rate-btn bad${rating === "bad" ? " active" : ""}`} onClick={() => setRating("bad")}>再改改 (bad)</button>
                          <button type="button" className="ed-btn primary" disabled={!rating || submitting || !state.online} onClick={() => void handleSubmitReview()}>{submitting ? "提交中…" : "提交人工评价"}</button>
                        </div>
                        <textarea className="rv-textarea" value={comment} onChange={(e) => setComment(e.target.value)} placeholder="留一句具体原因或改进建议（可选，提交后真实交付给主脑）…" maxLength={4000} />
                        {submitMsg ? <div className="inline-ok">{submitMsg}</div> : null}
                        {detail.feedback.length > 0 ? (
                          <div className="rv-history-list">
                            {detail.feedback.map((fb) => (
                              <div key={fb.evidence_id} className="rv-history-item">
                                <div><strong style={{ color: fb.rating === "good" ? "var(--st-ok)" : "#dc2626" }}>{fb.rating === "good" ? "夸过" : "待改"}</strong> {fb.comment || "（未附文字）"}</div>
                                <span className="mono" style={{ fontSize: 11, color: "var(--muted)" }}>{formatDateTime(fb.created_at)}</span>
                              </div>
                            ))}
                          </div>
                        ) : null}
                      </div>
                    ) : null}
                  </>
                )}
              </div>
            </div>
          </div>
        </section>
      );
    }
    