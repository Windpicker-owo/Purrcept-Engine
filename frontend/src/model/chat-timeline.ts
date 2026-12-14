/**
 * 把宿主流水投影成网页对话、唤醒提醒和环境感知。先按真实时间排序，
 * 只合并相邻刺激，消息或行动会截断分组。筛选不改变宿主的注意调度。
 */
import type { ChatActionItem, ChatFeed, ChatInputItem } from "./admin";
import { DEVICE_NAMES } from "./names";

export type ChatFilter = "calm" | "dialogue" | "all";

export interface StimulusGroup {
  key: string;
  channel: string;
  source: string;
  items: ChatInputItem[];
}

export type ChatRow =
  | { kind: "user"; id: string; time: number; text: string; sender: string }
  | { kind: "action"; id: string; time: number; action: ChatActionItem }
  | { kind: "notice"; id: string; time: number; group: StimulusGroup }
  | { kind: "ambient"; id: string; time: number; groups: StimulusGroup[]; count: number };

/** 刺激等级与来源名称分开判断，未注册的插件也沿用相同的分流规则。 */
function shouldNotify(input: ChatInputItem): boolean {
  if (input.disposition === "wake" || input.disposition === "urgent") return true;
  if (input.disposition === "observe" || input.disposition === "sleeping") return false;
  // 心跳、屏幕采样、起音等也可能带有唤醒信号，正文或最终识别结果另行到达。
  if (input.adapter_id === "subject.idle" ||
      ["computer.observation", "observe.overflow", "speech_started", "voice.speech_started"].includes(input.event_kind ?? "")) return false;
  if (input.stage === "failed" || input.stage === "priority") return true;
  // 同一批中一条刺激就可以唤醒整个批次，不能据此提升相邻输入的显示等级。
  if (input.stage === "foreground" && input.reason !== "trusted.batch_wake") return true;
  if (input.reason === "wake" || input.reason === "urgent" || input.reason === "peer.wake") return true;
  if (input.minimum_wake !== undefined) return input.minimum_wake;

  // 旧宿主没有持久化信号时只使用明确的路由和状态，不能从正文里的 @ 字符猜测收件人。
  return input.reason === "trusted.minimum_wake" || input.conversation_id.startsWith("private:") ||
    ["clock", "voice_input", "phone", "engine.feedback"].includes(input.adapter_id);
}

/** 从宿主封装的通知中只取适合单行阅读的部分，展开后仍保留完整输入。 */
export function stimulusPreview(item: ChatInputItem): string {
  if (item.event_kind === "clock.alarm.fired" && item.text.trimStart().startsWith("{")) {
    try {
      const alarm = JSON.parse(item.text);
      if (typeof alarm.message === "string" && alarm.message.trim()) return alarm.message;
    } catch {
      // 旧记录和第三方时钟可能直接提供纯文本。
    }
  }
  if (item.event_kind === "computer.command_task" && item.text.startsWith("宿主后台命令状态通知")) {
    const headline = item.text.split("\n", 2)[1];
    if (headline) return headline;
  }
  return item.text || "附件";
}

function stimulusChannel(input: ChatInputItem): string {
  const kind = input.event_kind ?? "";
  if (kind.startsWith("qq.") || input.adapter_id === "qq") {
    return input.conversation_id.startsWith("private:") ? "QQ 私聊" : "QQ 群";
  }
  if (kind === "computer.command_task") return "后台任务";
  if (kind === "computer.observation") return "屏幕感知";
  if (kind.startsWith("clock.") || input.adapter_id === "clock") return "提醒";
  if (kind.startsWith("phone.")) return "手机";
  if (kind.startsWith("voice.") || kind === "speech_started" || kind === "utterance") return "收音";
  if (input.adapter_id === "console") return "终端";
  if (input.adapter_id === "subject.idle") return "空闲感知";
  if (input.adapter_id === "engine.feedback") return "反馈";
  return DEVICE_NAMES[input.adapter_id] ?? input.adapter_id;
}

/** 只给当前 WebUI 会话的用户消息实体气泡，其他输入按来源和唤醒级别展示。 */
export function chatTimeline(feed: ChatFeed | null, filter: ChatFilter): ChatRow[] {
  if (!feed) return [];
  const events: Array<{ time: number; input: ChatInputItem } | { time: number; action: ChatActionItem }> = [];
  for (const input of feed.inputs) {
    events.push({ time: Date.parse(input.received_at || input.occurred_at) || 0, input });
  }
  for (const action of feed.actions) events.push({ time: action.created_at * 1000, action });
  events.sort((a, b) => a.time - b.time);

  const rows: ChatRow[] = [];
  for (const event of events) {
    const { time } = event;
    if ("action" in event) {
      const action = event.action;
      // 回复已由契约层按目标渠道过滤。投递动作也不重复绘制为工具卡片，
      // 尤其不能通过失败回执把外发内容重新带回对话。
      const calls = filter === "dialogue" ? [] : action.calls.filter((call) => !/\.(send|speak|output)$/.test(call.path));
      if (!action.replies.length && !calls.length && !action.error) continue;
      rows.push({ kind: "action", id: action.action_id, time, action: { ...action, calls } });
      continue;
    }

    const input = event.input;
    const id = input.input_id;
    if (input.adapter_id === "console" && input.conversation_id === "web-admin") {
      rows.push({ kind: "user", id, time, text: input.text, sender: input.display_name?.trim() || "你" });
      continue;
    }
    if (filter === "dialogue") continue;

    const key = JSON.stringify([input.adapter_id, input.conversation_id, input.event_kind]);
    const channel = stimulusChannel(input);
    const source = input.conversation_id || input.adapter_id;
    const group = { key, channel, source, items: [input] };
    const previous = rows.at(-1);
    if (shouldNotify(input)) {
      if (filter === "calm" && previous?.kind === "notice" && previous.group.key === key && time - previous.time < 90000) {
        previous.group.items.push(input);
        previous.time = time;
      } else {
        rows.push({ kind: "notice", id, time, group });
      }
    } else if (filter === "calm" && previous?.kind === "ambient") {
      const existing = previous.groups.find((item) => item.key === key);
      if (existing) existing.items.push(input);
      else previous.groups.push(group);
      previous.count++;
      previous.time = time;
    } else {
      rows.push({ kind: "ambient", id, time, groups: [group], count: 1 });
    }
  }
  return rows;
}
