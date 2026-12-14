/** 对话与轨迹共用同一份行动回执，折叠状态只影响当前卡片。 */
import { useState, type ReactElement } from "react";
    import { mark } from "../semantics";
    import { formatCallParts } from "./spreads";

    export interface NodeCallItem {
      readonly callId: string;
      readonly path: string;
      readonly state: string;
      readonly args?: string;
      readonly detail?: string;
      readonly dur?: string;
    }

    export interface ActionCardData {
      readonly actionId: string;
      readonly state: string;
      readonly dur?: string;
      readonly summary?: string;
      readonly reviewHref?: string;
      readonly calls: readonly NodeCallItem[];
      readonly code?: string;
      readonly output?: string;
      readonly error?: string | null;
    }

    function stateLabel(state: string): string {
      switch (state) {
        case "confirmed":
        case "completed":
          return "已确认";
        case "failed":
          return "失败";
        case "unknown":
          return "超时未知";
        case "running":
        case "started":
        case "prepared":
          return "执行中";
        default:
          return mark(state).label;
      }
    }

    function badgeClass(state: string): string {
      if (state === "confirmed" || state === "completed") return "confirmed";
      if (state === "failed") return "failed";
      if (state === "unknown") return "unknown";
      return "running";
    }

    function shortArgs(raw: string | undefined): string {
      if (!raw) return "";
      const trimmed = raw.trim();
      if (!trimmed || trimmed === "{}") return "";
      try {
        const parsed = JSON.parse(trimmed) as Record<string, unknown>;
        if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
          return Object.entries(parsed)
            .slice(0, 3)
            .map(([k, v]) => {
              const sv = typeof v === "string" ? `"${v.length > 26 ? `${v.slice(0, 26)}…` : v}"` : JSON.stringify(v);
              return `${k}=${sv}`;
            })
            .join(", ");
        }
      } catch {
        // 部分插件提供纯文本参数，保留原文摘要。
      }
      return trimmed.length > 72 ? `${trimmed.slice(0, 72)}…` : trimmed;
    }

    /** 在紧凑摘要与逐步回执间切换，提供键盘可达的源码和明细入口。 */
    export function ActionNodeCard({
      data,
      defaultView = "compact",
      onInteract,
    }: {
      data: ActionCardData;
      defaultView?: "compact" | "graph";
      onInteract?: () => void;
    }): ReactElement {
      const [view, setView] = useState<"compact" | "graph">(defaultView);
      const [openCallId, setOpenCallId] = useState<string | null>(null);
      const [showCode, setShowCode] = useState(false);

      const calls = data.calls;
      const primaryCall =
        calls.find((c) => c.state === "failed" || c.state === "unknown") ??
        calls.find((c) => !/\.(connect|disconnect)$/.test(c.path)) ??
        calls[calls.length - 1];
      const overallCls =
        data.state === "completed"
          ? "completed"
          : data.state === "failed"
            ? "failed"
            : data.state === "unknown"
              ? "unknown"
              : "running";

      const toggleView = (): void => {
        setView((prev) => (prev === "compact" ? "graph" : "compact"));
        onInteract?.();
      };

      return (
        <div
          className={`action-card ${view === "compact" ? "is-compact" : "is-graph"}`}
          onClick={(e) => {
            if ((e.target as HTMLElement).closest("button, a, pre, input, textarea")) return;
            toggleView();
          }}
          role="region"
          aria-label={`行动 ${data.actionId}`}
        >
          <div className="ac-head">
            <div className="ac-title-row">
              <span className="ac-icon" aria-hidden="true">
                <svg viewBox="0 0 16 16" width="13" height="13" fill="none" stroke="currentColor" strokeWidth={1.7} strokeLinecap="round" strokeLinejoin="round">
                  <circle cx="4" cy="3.5" r="1.7" />
                  <circle cx="4" cy="12.5" r="1.7" />
                  <circle cx="12" cy="8" r="1.7" />
                  <path d="M4 5.2v5.6M5.6 12.2c2.8 0 4.8-1.4 5.6-2.8" />
                </svg>
              </span>
              <span className="ac-label">行动</span>
              <span className="ac-id mono">{data.actionId.slice(0, 10)}</span>
              <span className={`ac-overall ${overallCls}`}>{stateLabel(data.state)}</span>
              {data.dur ? <span className="ac-dur mono">{data.dur}</span> : null}
            </div>
            <div className="ac-actions">
              {data.reviewHref ? (
                <a className="ac-review-link" href={data.reviewHref} onClick={(e) => e.stopPropagation()} title="在轨迹页查看完整回执与源码">
                  回看本轮
                </a>
              ) : null}
              <button type="button" className="ac-hint-tag" aria-expanded={view === "graph"} onClick={toggleView}>
                {calls.length > 0 ? `${calls.length} 步 · ` : ""}{view === "compact" ? "展开" : "收起"}
              </button>
              {data.code ? (
                <button
                  type="button"
                  className="ac-btn"
                  aria-expanded={showCode}
                  onClick={(e) => {
                    e.stopPropagation();
                    setShowCode((v) => !v);
                    onInteract?.();
                  }}
                >
                  {showCode ? "收起代码" : "源码"}
                </button>
              ) : null}
            </div>
          </div>

          {view === "compact" ? (
            <div className="ac-compact-body">
              <div className="ac-compact-row">
                <span className="ac-mini-beads" aria-hidden="true">
                  {calls.length > 0 ? (
                    (calls.length <= 6
                      ? calls
                      : [
                          ...calls.filter((c) => c.state === "failed" || c.state === "unknown").slice(0, 2),
                          ...calls.filter((c) => c.state !== "failed" && c.state !== "unknown"),
                        ].slice(0, 6)
                    ).map((c) => <span key={c.callId} className={`mini-bead ${badgeClass(c.state)}`} />)
                  ) : (
                    <span className={`mini-bead ${overallCls}`} />
                  )}
                </span>
                {data.summary ? (
                  <span className="ac-compact-summary">{data.summary}</span>
                ) : primaryCall ? (
                  <span className="ac-compact-sig mono">
                    {(() => {
                      const p = formatCallParts(primaryCall.path);
                      const a = shortArgs(primaryCall.args);
                      return (
                        <>
                          <span className="sig-ns">{p.ns}</span>
                          <span className="sig-fn">{p.fn}</span>
                          <span className="sig-paren">(</span>
                          <span className="sig-argv">{a}</span>
                          <span className="sig-paren">)</span>
                        </>
                      );
                    })()}
                  </span>
                ) : (
                  <span className="ac-compact-sig mono">{data.error || "无外部调用"}</span>
                )}
              </div>
            </div>
          ) : (
            <div className="ac-graph-body">
              {calls.length === 0 ? (
                <div className="ac-empty-calls mono">{data.error || "本次行动未产生工具调用。"}</div>
              ) : (
                <div className="git-graph">
                  {calls.map((c, idx) => {
                    const p = formatCallParts(c.path);
                    const a = shortArgs(c.args);
                    const isOpen = openCallId === c.callId;
                    const cls = badgeClass(c.state);
                    return (
                      <div key={c.callId} className={`git-row ${cls}${isOpen ? " is-open" : ""}`}>
                        <div className="git-rail" aria-hidden="true">
                          <span className={`git-node ${cls}`} />
                          {idx < calls.length - 1 ? <span className="git-line" /> : null}
                        </div>
                        <div className="git-main">
                          <button
                            type="button"
                            className="git-sig-btn"
                            aria-expanded={isOpen}
                            onClick={(e) => {
                              e.stopPropagation();
                              setOpenCallId(isOpen ? null : c.callId);
                              onInteract?.();
                            }}
                          >
                            <span className="git-sig mono">
                              <span className="sig-ns">{p.ns}</span>
                              <span className="sig-fn">{p.fn}</span>
                              <span className="sig-paren">(</span>
                              <span className="sig-argv">{a}</span>
                              <span className="sig-paren">)</span>
                            </span>
                            <span className="git-right">
                              {c.dur ? <span className="git-dur mono">{c.dur}</span> : null}
                              <span className={`git-badge ${cls}`}>{stateLabel(c.state)}</span>
                            </span>
                          </button>
                          {isOpen ? (
                            <div className="git-detail">
                              {c.args ? <pre className="git-detail-pre mono">args: {c.args}</pre> : null}
                              <pre className="git-detail-pre mono">{c.detail || "（无返回详情）"}</pre>
                            </div>
                          ) : null}
                        </div>
                      </div>
                    );
                  })}
                </div>
              )}
            </div>
          )}

          {showCode && data.code ? (
            <div className="ac-code-drawer">
              <pre className="tw-code-pre mono">{data.code}</pre>
              {data.output && <pre className="tw-code-pre mono">{data.output}</pre>}
            </div>
          ) : null}
        </div>
      );
    }
