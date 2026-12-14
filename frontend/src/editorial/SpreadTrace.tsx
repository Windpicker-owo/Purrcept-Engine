/** 按行动、轮次或调用浏览审查材料，待处理入口也沿用宿主提供的目标和路由。 */
import { useCallback, useEffect, useMemo, useRef, useState, type ReactElement } from "react";
    import type { PanelClient, PanelState } from "../client";
    import { reviewTarget, type Action, type Review, type ReviewItem } from "../contracts";
    import type { AttentionItem } from "../model/attention";
    import { ActionNodeCard, type ActionCardData } from "./ActionNodeCard";
    import { formatDateTime, formatHHMM } from "./spreads";

    import { routeHref, type Route } from "../model/routes";
    import { submitAndCheck, targetReason } from "../model/controls";
    import { mark } from "../semantics";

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

    /** 按行动、轮次或调用浏览审查材料。 */
    export function SpreadTrace({
      client,
      state,
      attention,
      active,
      route,
      onNudge,
      onCheer,
    }: {
      client: PanelClient;
      state: PanelState;
      attention: readonly AttentionItem[];
      active: boolean;
      route: Route;
      onNudge: (dx: number, dy: number, roll: number) => void;
      onCheer: () => void;
    }): ReactElement {
      const initialActionId = route.page === "timeline" || route.page === "reviews" ? route.id : null;
      const [filter, setFilter] = useState<"all" | "issues" | "attention">("all");
      const [kind, setKind] = useState<"action" | "turn" | "call">("action");
      const [remoteItems, setRemoteItems] = useState<ReviewItem[]>([]);
      const [nextCursor, setNextCursor] = useState<string | null>(null);
      const listVersion = useRef(0);
      const detailVersion = useRef(0);
      const [listError, setListError] = useState<string | null>(null);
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
          const version = ++listVersion.current;
          setLoadingList(true);
          setListError(null);
          try {
            const res = await client.reviewTargets(kind, cursor);
            if (version !== listVersion.current) return;
            setRemoteItems((prev) => (append ? [...prev, ...res.items] : res.items));
            setNextCursor(res.next_cursor);
          } catch (error) {
            if (version === listVersion.current) setListError(error instanceof Error ? error.message : String(error));
          } finally {
            if (version === listVersion.current) setLoadingList(false);
          }
        },
        [client, kind, state.online],
      );

      useEffect(() => {
        setRemoteItems([]);
        setNextCursor(null);
        setListError(null);
      }, [kind]);

      useEffect(() => {
        if (active && state.online) void loadTargets();
        return () => { listVersion.current++; };
      }, [active, state.online, kind, loadTargets]);

      useEffect(() => {
        if (!active) return;
        if (route.page === "attention" || route.page === "activities" || initialActionId?.startsWith("control:")) {
          setFilter("attention");
        } else {
          setFilter("all");
          if (initialActionId) {
            setKind(initialActionId.startsWith("turn:") ? "turn" : initialActionId.startsWith("call:") ? "call" : "action");
            setSelectedId(initialActionId);
          }
        }
      }, [active, route.page, initialActionId]);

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
              source: "行动",
              state: a.state,
              time: formatHHMM(a.created_at),
              dur: actionDuration(a),
              beads: a.calls.map((c) => c.state),
              action: a,
            });
          }
        }
        for (const item of remoteItems) {
          if (item.target_kind !== kind) continue;
          const rid = item.target_kind === "action" ? item.target_id : `${item.target_kind}:${item.target_id}`;
          if (!map.has(rid)) {
            map.set(rid, {
              id: rid,
              reviewId: rid,
              kind: item.target_kind,
              title: item.label || item.target_id,
              source: item.target_kind === "turn" ? "思考轮次" : item.target_kind === "call" ? "单步调用" : "行动",
              state: item.state,
              time: formatHHMM(item.created_at),
              dur: "",
              beads: [item.state],
            });
          }
        }
        return Array.from(map.values());
      }, [kind, remoteItems, snapshotActions]);

      const issueRows = useMemo(() => rows.filter((r) => ["failed", "unknown", "interrupted", "timed_out", "cancelled"].includes(r.state) || r.beads.includes("unknown")), [rows]);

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
          const version = ++detailVersion.current;
          setDetailError(null);
          try {
            const res = await client.review(rid);
            if (version === detailVersion.current) setDetail(res);
          } catch (err) {
            if (version !== detailVersion.current) return;
            setDetail(null);
            setDetailError(err instanceof Error ? err.message : String(err));
          } finally {
            if (version === detailVersion.current) setLoadingDetail(false);
          }
        },
        [client, state.online],
      );

      const selectedRow = filteredRows.find((r) => r.reviewId === selectedId);
      const reviewId = filter !== "attention" ? selectedRow?.reviewId : undefined;
      useEffect(() => {
        setDetail(null);
        setRating(null);
        setComment("");
        setDetailError(null);
        setSubmitMsg(null);
      }, [reviewId]);

      useEffect(() => {
        // 选中项改变后，较慢的旧回执不能再替换材料或参与新评价。
        if (active && reviewId && state.online) void loadDetail(reviewId);
        return () => { detailVersion.current++; };
      }, [active, loadDetail, reviewId, state.online, selectedRow?.state]);

      const reviewBlocked = loadingDetail || !detail || detailError !== null ||
        ["running", "started", "prepared"].includes(detail.target.state) ||
        !!targetReason(state, reviewTarget(selectedId), "review");

      const handleSubmitReview = async (): Promise<void> => {
        if (!detail || !rating || submitting || reviewBlocked) return;
        const version = detailVersion.current;
        setSubmitting(true);
        setSubmitMsg(null);
        try {
          const finished = await submitAndCheck(client,
            reviewTarget(selectedId),
            "review",
            detail.revision,
            { rating, comment: comment.trim() },
            `行为评价：${rating === "good" ? "夸一下" : "再改改"}`,
          );
          if (version !== detailVersion.current) return;
          if (!finished) {
            setSubmitMsg("已提交，正在等待评价回执。");
            return;
          }
          setSubmitMsg("评价已保存。");
          setRating(null);
          setComment("");
          if (rating === "good") onCheer();
          else onNudge(-0.45, 0.2, -1.6);
          void loadDetail(selectedId);
        } catch (err) {
          if (version === detailVersion.current) setSubmitMsg(err instanceof Error ? err.message : String(err));
        } finally {
          setSubmitting(false);
        }
      };

      return (
        <section inert={!active} className="spread poster-trace" data-index="1" aria-label="轨迹与审查">
          <div className="poster-bg-num" aria-hidden="true">02</div>
          <div className="spread-frame dense-spread">
            <div className="dense-trace-grid">
              <aside className="poster-hero-col left-aligned dense-rail">
                <div className="poster-cat-stack compact-stack">
                  <div className="cat-anchor" id="slotCat1" />
                  <h2 className="poster-word dense-word">轨迹</h2>
                </div>
                <p className="poster-whisper compact-whisper">眯眼盯着每步回执——点击链路复盘源码与审查。</p>

                <div className={`activity-mini-strip${runningActivities.length > 0 ? " running" : ""}`}>
                  <i className="act-banner-dot" />
                  <span className="act-mini-text">
                    {runningActivities.length > 0
                      ? `${runningActivities.length} 个活动 · ${mark(runningActivities[0]!.state).label}`
                      : `共 ${activities.length} 个活动`}
                  </span>
                  <button type="button" className="tiny-link-btn" disabled={!state.online || loadingList} onClick={() => {
                    void client.refresh();
                    void loadTargets();
                    if (reviewId) void loadDetail(reviewId);
                    onNudge(0.2, -0.1, 1.0);
                  }}>刷新</button>
                </div>

                <div className="ws-filters dense-filters">
                  <button type="button" aria-pressed={filter === "all"} className={`seg-chip${filter === "all" ? " active" : ""}`} onClick={() => { setFilter("all"); onNudge(0.18, 0.04, 0.9); }}>
                    全部 <span className="mono f-cnt">{rows.length}</span>
                  </button>
                  <button type="button" aria-pressed={filter === "issues"} className={`seg-chip${filter === "issues" ? " active" : ""}`} onClick={() => { setFilter("issues"); onNudge(-0.18, 0.06, -0.9); }}>
                    异常 <span className="mono f-cnt">{issueRows.length}</span>
                  </button>
                  <button type="button" aria-pressed={filter === "attention"} className={`seg-chip${filter === "attention" ? " active" : ""}`} onClick={() => { setFilter("attention"); onNudge(0.24, 0.06, 1.1); }}>
                    待处理 <span className="mono f-cnt">{attention.length}</span>
                  </button>
                </div>

                {filter !== "attention" ? (
                  <div className="ws-filters dense-filters">
                    {(["action", "turn", "call"] as const).map((k) => (
                      <button key={k} type="button" aria-pressed={kind === k} className={`seg-chip${kind === k ? " active" : ""}`} onClick={() => setKind(k)}>
                        {k === "action" ? "行动" : k === "turn" ? "轮次" : "单步调用"}
                      </button>
                    ))}
                  </div>
                ) : null}

                {listError && filter !== "attention" && <div role="alert" className="inline-error">历史记录读取失败，{listError}</div>}
                <div className="trace-list dense-list" data-inner-scroll="true">
                  {filter === "attention" ? (
                    attention.length === 0 ? (
                      <div className="td-input-box">当前没有需要人工介入的异常、未知回执或待核对活动。</div>
                    ) : (
                      attention.map((item) => (
                        <a key={item.id} href={routeHref(item.route)} className="trace-item">
                          <div className="trace-item-top">
                            <span className="trace-src-pill">{item.needsUser ? "需你核对" : "等待处理"}</span>
                            <span className="trace-rev-tag bad">待处理</span>
                          </div>
                          <div className="trace-item-title">{item.title}</div>
                          <div className="trace-item-foot"><span>{item.next}</span></div>
                        </a>
                      ))
                    )
                  ) : filteredRows.length === 0 ? (
                    <div className="td-input-box">{loadingList ? "正在读取行动轨迹…" : "当前筛选下还没有记录。"}</div>
                  ) : (
                    <>
                      {filteredRows.map((row) => (
                        <button key={row.reviewId} type="button" aria-pressed={selectedId === row.reviewId} className={`trace-item${row.reviewId === selectedId ? " selected" : ""}`} onClick={() => { setSelectedId(row.reviewId); onNudge(0.28, 0.08, 1.4); }}>
                          <div className="trace-item-top">
                            <span className="trace-src-pill">{row.source}</span>
                            <span className={`trace-rev-tag ${row.state === "completed" || row.state === "confirmed" ? "good" : row.state === "failed" || row.state === "unknown" ? "bad" : "pending"}`}>
                              {mark(row.state).label}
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

              <div key={reviewId ?? filter} className="trace-workbench" data-inner-scroll="true">
                {filter === "attention" ? (
                  <div className="tw-graph-zone">
                    <div className="tw-head">
                      <div>
                        <div className="tw-title">待处理与后台活动</div>
                        <div className="tw-meta-row mono"><span>{attention.length} 项待处理</span><span>·</span><span>{activities.length} 个活动</span></div>
                      </div>
                    </div>
                    {attention.length === 0 && activities.length === 0 ? <div className="empty-whisper">暂无待处理事项或后台活动。</div> : null}
                    {attention.map((item) => (
                      <div key={item.id} className="tw-trigger-strip">
                        <span className="tw-trigger-lbl">{item.needsUser ? "需你核对" : "等待处理"}</span>
                        <span><strong>{item.title}</strong> — {item.impact}</span>
                      </div>
                    ))}
                    {activities.length > 0 ? (
                      <>
                        <div className="td-section-label">后台活动</div>
                        {activities.map((act) => (
                          <div key={act.activity_id} className="rv-history-item">
                            <div>
                              <strong>{act.definition}</strong> · {act.goal}
                              <div className="mono" style={{ fontSize: 11, color: "var(--muted)" }}>{act.activity_id} · {act.state} · 剩余 {Math.round(act.remaining_seconds)}s</div>
                            </div>
                            <span className="trace-rev-tag pending">{mark(act.state).label}</span>
                          </div>
                        ))}
                      </>
                    ) : null}
                  </div>
                ) : !selectedRow ? (
                  <div className="empty-whisper">选择一条记录查看执行详情。</div>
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
                      <span className={`tw-badge ${selectedRow.state === "completed" || selectedRow.state === "confirmed" ? "completed" : selectedRow.state === "unknown" ? "unknown" : "partial"}`}>{mark(selectedRow.state).label}</span>
                    </div>

                    {detailError ? <div className="inline-error">审查材料读取失败：{detailError}</div> : null}
                    {loadingDetail ? <div className="td-input-box">正在从本机引擎读取完整上下文与回执…</div> : null}

                    {detail && detail.stimuli.length > 0 ? (() => {
                      const totalSt = detail.stimuli.length;
                      const collapsed = totalSt > 3 ? detail.stimuli.slice(0, totalSt - 2) : [];
                      const visible = totalSt > 3 ? detail.stimuli.slice(totalSt - 2) : detail.stimuli;
                      const renderStimulus = (st: typeof detail.stimuli[number]) => (
                        <div key={st.input_id} className="tw-trigger-strip tw-trigger-col">
                          <div className="tw-trigger-meta mono">{st.adapter_id} · {st.display_name || "系统"} · {formatDateTime(st.occurred_at)}</div>
                          <div className="tw-trigger-text">{st.text}</div>
                          {st.media.length > 0 ? (
                            <div className="rv-media-grid">
                              {st.media.filter((m) => m.media_type.startsWith("image/")).slice(0, 4).map((m) => (
                                <img key={m.media_id} className="rv-media-thumb" src={client.apiPath(`/api/reviews/${encodeURIComponent(selectedId)}/media/${encodeURIComponent(m.media_id)}`)} alt={m.name || "刺激图片"} />
                              ))}
                            </div>
                          ) : null}
                        </div>
                      );
                      return (
                        <div className="tw-graph-zone">
                          <div className="td-section-label">触发消息（{totalSt} 条）</div>
                          {collapsed.length > 0 ? (
                            <details className="tw-stimuli-fold">
                              <summary>展开更早的 {collapsed.length} 条触发与背景观察记录</summary>
                              <div className="tw-stimuli-fold-list">{collapsed.map(renderStimulus)}</div>
                            </details>
                          ) : null}
                          {visible.map(renderStimulus)}
                        </div>
                      );
                    })() : null}

                    <div className="tw-graph-zone">
                      <div className="td-section-label">执行步骤</div>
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

                    </div>

                    {detail ? (
                      <div className="rv-feedback-card">
                        <div className="rv-bar-label">人工行为审查</div>
                        <div className="rv-inline-bar">
                          <input
                            type="text"
                            className="rv-inline-input"
                            aria-label="评价建议"
                            disabled={submitting}
                            value={comment}
                            onChange={(e) => setComment(e.target.value)}
                            onKeyDown={(e) => {
                              if (e.key === "Enter" && rating && !submitting && !reviewBlocked) {
                                e.preventDefault();
                                void handleSubmitReview();
                              }
                            }}
                            placeholder="留一句原因或改进建议（可选）…"
                            maxLength={4000}
                          />
                          <button type="button" aria-pressed={rating === "good"} className={`rv-rate-btn good${rating === "good" ? " active" : ""}`} onClick={() => setRating("good")}>夸一下</button>
                          <button type="button" aria-pressed={rating === "bad"} className={`rv-rate-btn bad${rating === "bad" ? " active" : ""}`} onClick={() => setRating("bad")}>再改改</button>
                          <button type="button" className="ed-btn primary" disabled={!rating || submitting || reviewBlocked} onClick={() => void handleSubmitReview()}>{submitting ? "提交中…" : "提交"}</button>
                        </div>
                        {submitMsg ? <div className="inline-ok" role="status">{submitMsg}</div> : null}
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
