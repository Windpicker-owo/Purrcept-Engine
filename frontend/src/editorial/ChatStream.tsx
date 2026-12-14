/**
 * 绘制三层降噪后的对话时间轴：网页对话气泡、唤醒提醒、折叠环境感知与可读行动回执。
 * 折叠由原生 details 持有，轮询追加同组事件时保留展开状态；外部输入始终保留来源标记。
 */
import type { ReactElement } from "react";
import type { Snapshot } from "../contracts";
import type { ChatCallBrief } from "../model/admin";
import { stimulusPreview, type ChatRow, type StimulusGroup } from "../model/chat-timeline";
import { capabilityName, stageName } from "../model/names";
import { routeHref } from "../model/routes";
import { ActionNodeCard } from "./ActionNodeCard";
import { PanelIcon } from "./PanelIcon";
import { formatHHMM } from "./spreads";

const METHOD_LABELS: Readonly<Record<string, string>> = {
  read_file: "读文件",
  edit_file: "改文件",
  write_file: "写文件",
  list_dir: "列目录",
  search_files: "搜文件",
  command: "执行命令",
  command_task: "后台任务",
  foreground: "前台窗口",
  screenshot: "截屏",
  open: "打开网页",
  read: "读取",
  append: "记随笔",
  write: "写笔记",
  edit: "改笔记",
  search: "搜索",
  tree: "查目录",
  send: "发消息",
  send_sticker: "发表情",
  send_bilibili: "分享视频",
  poke: "戳一戳",
  view_image: "看图",
  listen_audio: "听音频",
  watch_video: "看视频",
  watch: "看视频",
  feed: "刷动态",
  comments: "看评论",
  detail: "查详情",
  favorite: "收藏",
  generate: "生成图片",
  rest: "休息",
  leave: "起床",
  set_alarm: "定闹铃",
};

/** 折叠行按通道汇总，展开后逐个列出会话，避免单一来源刷屏。 */
function breakdown(groups: readonly StimulusGroup[]): string {
  const counts = new Map<string, number>();
  for (const group of groups) {
    counts.set(group.channel, (counts.get(group.channel) ?? 0) + group.items.length);
  }
  return Array.from(counts, ([label, count]) => `${label} ${count}`).join(" · ");
}

/** 将一次行动的调用序列压缩成一眼可读的人话摘要，忽略纯粹的连接开关噪音。 */
function summarizeCalls(calls: readonly ChatCallBrief[], snapshot: Snapshot | null): string | undefined {
  if (calls.length === 0) return undefined;
  const meaningful = calls.filter((c) => !/\.(connect|disconnect)$/.test(c.path));
  const pool = meaningful.length > 0 ? meaningful : calls;
  const labels: string[] = [];
  for (const c of pool) {
    const subject = capabilityName(c.path, snapshot);
    const rawFn = c.path.split(".").at(-1) ?? c.path;
    const fn = METHOD_LABELS[rawFn] ?? rawFn;
    const item = subject === fn ? fn : `${subject} · ${fn}`;
    if (!labels.includes(item)) labels.push(item);
  }
  const failed = calls.filter((c) => c.state === "failed" || c.state === "unknown").length;
  const head = labels.slice(0, 2).join(" → ");
  const more = labels.length > 2 ? ` 等 ${labels.length} 项` : "";
  const suffix = failed > 0 ? `（${failed} 项异常）` : "";
  return `${head}${more}${suffix}`;
}

function Stimulus({ group, muted }: {
  group: StimulusGroup;
  muted: boolean;
}): ReactElement {
  const last = group.items[group.items.length - 1]!;
  const source = group.source.replace(/^(group|private):/, "");
  const sender = last.display_name?.trim() || source;
  const multiple = group.items.length > 1;
  return (
    <details className={muted ? "ambient-source" : "sense-strip"}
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
export function ChatStream({ rows, displayName, snapshot, onNudge }: {
  rows: readonly ChatRow[];
  displayName: string;
  snapshot: Snapshot | null;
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
                  <div className="msg-meta">{row.sender} · <time className="mono">{formatHHMM(row.time)}</time></div>
                  <div>{row.text}</div>
                </div>
              </div>
            );
          case "ambient":
            return (
              <details key={key} className="ambient-fold">
                <summary>
                  <span className="ambient-pill">
                    <span className="ambient-dots" aria-hidden="true">···</span>
                    <span className="ambient-count">{row.count} 条环境感知</span>
                    <small>{breakdown(row.groups)}</small>
                    <PanelIcon name="next" size={12} />
                  </span>
                </summary>
                <div className="ambient-groups">
                  {row.groups.map((group) => <Stimulus key={group.key} group={group} muted />)}
                </div>
              </details>
            );
          case "notice":
            return <Stimulus key={key} group={row.group} muted={false} />;
          case "action": {
            const action = row.action;
            const reviewUrl = routeHref({ page: "reviews", id: action.action_id });
            const hasCard = action.calls.length > 0 || (action.error !== null && action.replies.length === 0);
            return (
              <div key={key} className="msg-row agent">
                {hasCard && (
                  <ActionNodeCard
                    data={{
                      actionId: action.action_id,
                      state: action.state,
                      dur: action.finished_at === null ? "运行中" : `${Math.max(0, action.finished_at - action.created_at).toFixed(2)}s`,
                      summary: summarizeCalls(action.calls, snapshot),
                      reviewHref: reviewUrl,
                      error: action.error,
                      calls: action.calls.map((call) => ({
                        callId: call.call_id,
                        path: call.path,
                        state: call.state,
                        detail: call.error ?? undefined,
                      })),
                    }}
                    onInteract={() => onNudge(0.18, 0.05, 0.8)}
                  />
                )}
                {action.replies.length > 0 && (
                  <div className="msg-bubble agent">
                    <div className="msg-meta msg-author">
                      <span>{displayName}</span>
                      <span className="msg-dot">·</span>
                      <time className="mono">{formatHHMM(row.time)}</time>
                      <a className="msg-review-link" href={reviewUrl} title="在轨迹页查看本轮上下文与回执">
                        回看本轮
                      </a>
                    </div>
                    {action.replies.map((reply) => (
                      <div key={reply.call_id} className="msg-reply-line">
                        {reply.text}{reply.truncated ? "…" : ""}
                      </div>
                    ))}
                    {action.error ? <div className="chat-error-note">执行附带异常：{action.error}</div> : null}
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
