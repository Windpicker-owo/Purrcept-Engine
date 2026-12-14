/**
 * 绘制已分流的对话。折叠由原生 details 持有，轮询追加同组事件时保留展开状态。
 * 回复和网页输入直接显示，外部输入永远保留来源，不能伪装成网页用户发言。
 */
import type { ReactElement } from "react";
import { stimulusPreview, type ChatRow, type StimulusGroup } from "../model/chat-timeline";
import { stageName } from "../model/names";
import { ActionNodeCard } from "./ActionNodeCard";
import { PanelIcon } from "./PanelIcon";
import { formatHHMM } from "./spreads";

/** 折叠行按通道汇总，展开后才逐个列出会话，避免多个同类来源挤掉其他通道。 */
function breakdown(groups: readonly StimulusGroup[]): string {
  const counts = new Map<string, number>();
  for (const group of groups) {
    counts.set(group.channel, (counts.get(group.channel) ?? 0) + group.items.length);
  }
  return Array.from(counts, ([label, count]) => `${label} ${count}`).join(" · ");
}

function Stimulus({ group, expanded, muted }: {
  group: StimulusGroup;
  expanded: boolean;
  muted: boolean;
}): ReactElement {
  const last = group.items[group.items.length - 1]!;
  const source = group.source.replace(/^(group|private):/, "");
  const sender = last.display_name?.trim() || source;
  const multiple = group.items.length > 1;
  return (
    <details className={muted ? "ambient-source" : "sense-strip"} open={expanded}
      data-kind={last.event_kind} data-stage={last.stage}>
      <summary>
        <span className="sense-tag">{group.channel}</span>
        <strong>{muted || multiple ? source : sender}</strong>
        {multiple && <span className="stimulus-count">{group.items.length} 条</span>}
        <span className="sense-preview">{stimulusPreview(last)}</span>
        <time className="mono">{formatHHMM(last.received_at)}</time>
        <PanelIcon name="next" size={13} />
      </summary>
      <div className="stimulus-detail">
        {multiple ? group.items.map((item) => (
          <div key={item.input_id} className="stimulus-message">
            <strong>{item.display_name || group.channel}</strong>
            <span>{item.text || "附件"}</span>
            <time className="mono">{formatHHMM(item.received_at)}</time>
          </div>
        )) : (
          <div className="stimulus-single">
            {muted && last.display_name && <strong>{last.display_name}　</strong>}
            {last.text || "附件"}
          </div>
        )}
        <div className="stimulus-source">{last.adapter_id} · {group.source} · {stageName(last.stage)}</div>
      </div>
    </details>
  );
}

/** 顺序绘制同一时间轴上的对话、环境折叠、提醒与行动摘要。 */
export function ChatStream({ rows, displayName, expanded, onNudge }: {
  rows: readonly ChatRow[];
  displayName: string;
  expanded: boolean;
  onNudge: (dx: number, dy: number, roll: number) => void;
}): ReactElement {
  return (
    <>
      {rows.map((row) => {
        const key = `${row.kind}-${row.id}`;
        switch (row.kind) {
          case "user":
            return (
              <div key={key} className="msg-row user">
                <div className="msg-bubble user">
                  <div className="msg-meta">你 <time className="mono">{formatHHMM(row.time)}</time></div>
                  <div>{row.text}</div>
                </div>
              </div>
            );
          case "ambient":
            if (expanded) return <Stimulus key={key} group={row.groups[0]!} expanded muted />;
            return (
              <details key={key} className="ambient-fold">
                <summary>
                  <span>{row.count} 条环境感知</span>
                  <small>{breakdown(row.groups)}</small>
                  <PanelIcon name="next" size={13} />
                </summary>
                <div className="ambient-groups">
                  {row.groups.map((group) => <Stimulus key={group.key} group={group} muted expanded={false} />)}
                </div>
              </details>
            );
          case "notice":
            return <Stimulus key={key} group={row.group} muted={false} expanded={expanded} />;
          case "action": {
            const action = row.action;
            return (
              <div key={key} className="msg-row agent">
                {action.calls.length > 0 && (
                  <ActionNodeCard
                    data={{
                      actionId: action.action_id,
                      state: action.state,
                      dur: action.finished_at === null ? "运行中" : `${Math.max(0, action.finished_at - action.created_at).toFixed(2)}s`,
                      calls: action.calls.map((call) => ({
                        callId: call.call_id, path: call.path, state: call.state,
                      })),
                    }}
                    onInteract={() => onNudge(0.18, 0.05, 0.8)}
                  />
                )}
                {action.replies.length > 0 && (
                  <div className="msg-bubble agent">
                    <div className="msg-meta msg-author">{displayName} · <time className="mono">{formatHHMM(row.time)}</time></div>
                    {action.replies.map((reply) => (
                      <div key={reply.call_id}>{reply.text}{reply.truncated ? "…" : ""}</div>
                    ))}
                  </div>
                )}
              </div>
            );
          }
        }
      })}
    </>
  );
}
