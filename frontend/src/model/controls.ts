/**
 * 根据快照确定控制资格，防止重复提交，并按本次请求核对反馈。
 * 宿主拥有设备和活动状态，页面不通过点击提前修改结果。
 */
import { awaiting, isSnapshotDelayed } from "../client";
import type { PanelClient, PanelState } from "../client";

/**
 * 读取全局控制入口当前不可用的原因。
 *
 * @param state 页面观察者持有的连接、宿主阶段与权威写入状态。
 * @returns 阻止新控制的原因；undefined 表示全局条件允许。
 */
export function blocked(state: PanelState): string | undefined {
  if (!state.online) return isSnapshotDelayed(state) ? "正在等待最新状态，更新后才能操作。" : "与本机服务的连接中断，恢复后才能操作。";
  if (!state.snapshot?.authority_available) return "数据无法保存，暂时不能发起新操作。";
  if (state.snapshot.phase !== "running") return "Engine 尚未就绪或正在关闭。";
  if (!state.snapshot.health.can_process) return "主体组件发生故障，新的操作已暂停。";
  return undefined;
}
/**
 * 合并同一目标下仍在途的相同控制意图。
 *
 * @param state 当前共享页面观察状态。
 * @param target 目标活动或设备的稳定身份。
 * @param operation 明确控制操作名，停止和结束与其他操作分别判断。
 * @returns 全局或同操作阻止原因；undefined 表示页面可提交新意图。
 */
export function targetReason(state: PanelState, target: string, operation: string): string | undefined {
  return blocked(state) ?? (state.entries.some((entry) => entry.request.instance_id === state.snapshot?.instance_id && entry.request.target === target && entry.request.operation === operation && awaiting(entry)) ? "同样的操作还在进行，请等它完成。" : undefined);
}

/**
 * 给需要立即反馈的控件核对本次回执。submit 完成只表示客户端结束本轮观察，
 * 业务拒绝与通信错误仍在控制记录中。只有当前请求已完成才允许清空表单。
 */
export async function submitAndCheck(client: PanelClient, ...args: Parameters<PanelClient["submit"]>): Promise<boolean> {
  const [target, operation] = args;
  const before = client.getState();
  const reason = targetReason(before, target, operation);
  if (reason) throw new Error(reason);

  await client.submit(...args);
  const state = client.getState();
  const entry = state.entries.find(({ request }) =>
    request.target === target && request.operation === operation &&
    !before.entries.some((old) => old.request.request_id === request.request_id));
  if (!entry) throw new Error(state.controlError ?? "操作未提交，请刷新后重试。");
  if (entry.error || entry.result?.error || entry.rejected || entry.result?.state === "rejected") {
    throw new Error(entry.error || entry.result?.error || "宿主未接受本次操作。");
  }
  return entry.result?.state === "finished";
}
