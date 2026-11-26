/**
 * 人工审查从持久行动历史分页读取，选择只加载原文，不运行模型或重做行动。
 * 评价使用现有稳定控制身份；材料版本由宿主再次核验，原始记录保持不变。
 */
import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { reviewTarget } from "../contracts";
import type { ReactElement } from "react";
import { Button, Field } from "@purrcept/cel";
import type { PanelClient, PanelState } from "../client";
import type { ReviewItem, Review } from "../contracts";
import type { ReviewWorkspace } from "../model/review-workspace";
import type { Route } from "../model/routes";

import { capabilityName } from "../model/names";
import { awaiting } from "../client";
import { mark } from "../semantics";
import { EmptyNote, PageHeading, StateMark, TechDetails, time, Unavailable } from "../ui/common";

function failure(error: unknown): string { return error instanceof Error ? error.message : "无法读取审查材料，请重试。"; }

/** 用原始时间换算本地显示，损坏时间保留原文，不猜测为当前时刻。 */
function stimulusTime(value: string): string {
  const timestamp = Date.parse(value);
  return Number.isFinite(timestamp) ? time(timestamp / 1000) : value;
}

/** 分页浏览权威历史，切换宿主或游标时丢弃迟到的旧查询结果。 */
export function Reviews({ client, state, selected, go, workspace }: {
  client: PanelClient; state: PanelState; selected: string | null; go: (route: Route) => void; workspace: ReviewWorkspace;
}): ReactElement {
  const [kind, setKind] = useState(workspace.kind);
  const [cursor, setCursor] = useState(workspace.cursor);
  const [page, setPage] = useState<{ items: ReviewItem[]; next_cursor: string | null } | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [refresh, setRefresh] = useState(0);
  const listRef = useRef<HTMLDivElement>(null);
  const detailRef = useRef<HTMLDivElement>(null);
  const lastSelected = useRef(selected);

  useEffect(() => {
    let active = true;
    setPage(null);
    setError(null);
    void client.reviewTargets(kind, cursor).then(
      (value) => { if (active) setPage(value); },
      (reason: unknown) => { if (active) setError(failure(reason)); },
    );
    return () => { active = false; };
  }, [client, kind, cursor, refresh, state.snapshot?.instance_id]);

  // 详情仍处在同一个工作区中。返回时恢复列表阅读位置，而不是重建列表或清除筛选。
  useLayoutEffect(() => {
    if (selected !== null) {
      detailRef.current?.focus({ preventScroll: true });
      window.scrollTo(0, 0);
    } else if (lastSelected.current !== null) {
      listRef.current?.querySelector<HTMLButtonElement>('[data-last-selected="true"]')?.focus({ preventScroll: true });
      window.scrollTo(0, workspace.scrollY);
    }
    if (selected !== null) lastSelected.current = selected;
  }, [selected, workspace]);

  function changeKind(value: ReviewWorkspace["kind"]): void {
    workspace.kind = value;
    workspace.cursor = null;
    workspace.scrollY = 0;
    setKind(value);
    setCursor(null);
    go({ page: "reviews", id: null });
  }

  return <>
    <PageHeading title="行为审查">阅读当时的输入与实际行动，再留下评价。提交后的评价会直接反馈给主脑，未提交的留言会在本页保留。</PageHeading>
    <div className="review-workspace" data-selected={selected !== null}>
      <div className="review-list" ref={listRef}>
        <fieldset className="toolbar"><legend>评价对象</legend>
          {(["action", "turn", "call"] as const).map((value) => <label key={value} className="filter" data-selected={kind === value}>
            <input type="radio" name="review-kind" checked={kind === value} onChange={() => changeKind(value)} />
            {{ action: "行动", turn: "轮次", call: "能力调用" }[value]}
          </label>)}
        </fieldset>
        <p className="page-note">轮次包含没有产生行动的回应。</p>
        <Button variant="secondary" onClick={() => { workspace.cursor = null; setCursor(null); setRefresh((value) => value + 1); }}>刷新最新记录</Button>
        {error ? <p role="alert">{error}</p> : page === null ? <p role="status">正在读取行动历史…</p>
          : page.items.length === 0 ? <EmptyNote icon="timeline">还没有可审查的行动。</EmptyNote>
          : <div className="item-list">{page.items.map((action) => {
            const id = kind === "action" ? action.target_id : `${kind}:${action.target_id}`;
            return <button key={id} className="item-row pc-focusable" data-interactive="true"
              data-last-selected={lastSelected.current === id} aria-current={selected === id ? "true" : undefined}
              onClick={() => { workspace.scrollY = window.scrollY; go({ page: "reviews", id }); }}>
              <span className="item-text"><strong>{action.label}</strong><span className="item-subtitle">{time(action.created_at)} · {action.target_kind === "turn" ? "完整轮次" : "实际执行记录"}</span></span>
              <StateMark {...mark(action.state)} />
            </button>;
          })}</div>}
        {page?.next_cursor ? <Button variant="secondary" onClick={() => { workspace.cursor = page.next_cursor; setCursor(page.next_cursor); }}>查看更早的行动</Button> : null}
      </div>
      <div className="review-material" ref={detailRef} tabIndex={-1} aria-label="审查材料">
        {selected === null ? <div className="review-empty"><h2>选择一条记录开始审查</h2><p>这里会并列组织输入、实际回执和你的评价，结果未知的操作不会自动重做。</p></div> : <>
          <Button variant="ghost" onClick={() => go({ page: "reviews", id: null })}>返回记录列表</Button>
          <ReviewDetail key={`${state.snapshot?.instance_id}:${selected}`} client={client} state={state} actionId={selected} workspace={workspace} />
        </>}
      </div>
    </div>
  </>;
}

/** 展示完整刺激和回执，评分与执行结果分开；断线和受理未知期间不创建新评价。 */
export function ReviewDetail({ client, state, actionId, workspace }: { client: PanelClient; state: PanelState; actionId: string; workspace: ReviewWorkspace }): ReactElement {
  const [data, setData] = useState<Review | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [refresh, setRefresh] = useState(0);
  const draftKey = `${state.snapshot?.instance_id}:${actionId}`;
  const [rating, setRating] = useState<"good" | "bad" | null>(() => workspace.drafts.get(draftKey)?.rating ?? null);
  const [comment, setComment] = useState(() => workspace.drafts.get(draftKey)?.comment ?? "");
  // 草稿由 App 持有到刷新/关闭页面，不进入持久记录，也不跨宿主身份混用。
  function changeDraft(nextRating: typeof rating, nextComment: string): void {
    workspace.drafts.set(draftKey, { rating: nextRating, comment: nextComment });
    setRating(nextRating);
    setComment(nextComment);
  }
  const [sending, setSending] = useState(false);
  const [loading, setLoading] = useState(true);
  const instance = state.snapshot?.instance_id;
  const entry = state.entries.find((item) => item.request.instance_id === instance && item.request.target === reviewTarget(actionId) && item.request.operation === "review");
  const pending = entry !== undefined && awaiting(entry);
  const resultState = entry?.result?.state;
  useEffect(() => {
    let active = true;
    // 保留已读材料和表单，刷新不能先卸载输入框或让已保存评价闪回空白页。
    setLoading(true); setError(null);
    void client.review(actionId).then((value) => { if (active) setData(value); }, (reason: unknown) => { if (active) setError(failure(reason)); })
      .finally(() => { if (active) setLoading(false); });
    return () => { active = false; };
  }, [client, actionId, instance, refresh, resultState]);
  const disabled = !state.online ? "本机服务暂时不在线。" : state.snapshot?.phase !== "running" || !state.snapshot.authority_available ? "引擎当前无法保存评价。"
    : data === null || loading ? "请先取得完整审查材料。" : error !== null ? "请先刷新审查材料。" : ["running", "started", "prepared"].includes(data.target.state) ? "请等待行动结束，再刷新材料。" : pending ? "请先确认上一条评价是否保存。" : rating === null ? "请选择好或坏。" : undefined;
  async function submit(): Promise<void> {
    if (disabled !== undefined || data === null || rating === null || sending) return;
    setSending(true);
    try {
      await client.submit(reviewTarget(actionId), "review", data.revision, { rating, comment }, `行为评价：${rating === "good" ? "好" : "坏"}`);
      setRefresh((value) => value + 1);
    } finally { setSending(false); }
  }
  return <div className="detail review-detail">
    <h2>审查这次表现</h2>
    <Button variant="ghost" onClick={() => setRefresh((v) => v + 1)}>刷新完整材料</Button>
    {error ? <p role="alert">{error}</p> : data === null ? <p role="status">正在读取完整刺激和行动…</p> : <>
      <StateMark {...mark(data.target.state)} />
      <section><h3>当时收到的刺激</h3>
        {data.turn_id === null ? <p className="muted">这次行动未关联主脑轮次；以下仅展示明确关联的输入。</p> : null}
        {data.stimuli.length === 0 ? <Unavailable>没有关联的输入刺激，可能来自手动控制或嵌入调用。</Unavailable> : data.stimuli.map((s) => <article className="call-item" key={s.input_id}>
          <p><strong>{s.display_name ?? s.adapter_id}</strong></p><p className="muted">发生：{stimulusTime(s.occurred_at)} · 接收：{stimulusTime(s.received_at)}</p>
          <p className="reading-text">{s.text || "（无文字正文）"}</p>
          {s.media.map((m) => {
            const url = client.apiPath(`/api/reviews/${encodeURIComponent(actionId)}/media/${encodeURIComponent(m.media_id)}`);
            return <div key={m.media_id} className="review-media">
              {["image/png", "image/jpeg", "image/gif", "image/webp"].includes(m.media_type) ? <img src={url} alt={m.name ?? "原始刺激图片"} loading="lazy" />
                : m.media_type.startsWith("audio/") ? <audio src={url} controls preload="none" aria-label={m.name ?? "原始刺激音频"} /> : null}
              <a href={url} download>下载原始媒体：{m.name ?? m.media_type}</a>
            </div>;
          })}
        </article>)}
      </section>
      <section><h3>实际行动与完整回执</h3>
        {(data.action === null ? data.actions : [data.action]).flatMap((action) => action.calls).map((call) => <article className="call-item" key={call.call_id}>
          <p><strong>{capabilityName(call.path, state.snapshot)}</strong></p><StateMark {...mark(call.state)} />
          <p className="muted">调用参数</p><pre>{call.arguments_json}</pre>
          {call.result_json !== null ? <><p className="muted">实际结果</p><pre>{call.result_json}</pre></> : null}
          {call.error !== null ? <p>{call.error}</p> : null}
        </article>)}
        {data.action === null && data.actions.length === 0 ? <p>这一轮没有产生行动，可以评价遗漏的回应或操作。</p> : null}
        {(data.action === null ? data.actions : [data.action]).map((action) => <details key={action.action_id}><summary>行动源码与内部结果</summary><pre>{action.source}</pre>{action.output ? <pre>{action.output}</pre> : null}{action.result_json !== null ? <pre>{action.result_json}</pre> : null}{action.error ? <p>{action.error}</p> : null}</details>)}
      </section>
      <form className="review-form" onSubmit={(event) => { event.preventDefault(); void submit(); }}>
        <h3>你的评价</h3><fieldset className="toolbar" disabled={sending || pending}><legend>这次做得怎么样？</legend>
          {(["good", "bad"] as const).map((value) => <label className="filter" key={value} data-selected={rating === value}><input type="radio" name={`rating-${actionId}`} value={value} checked={rating === value} onChange={() => changeDraft(value, comment)} />{value === "good" ? "好" : "坏"}</label>)}
        </fieldset>
        <Field label="留言（可选）">{(control) => <textarea {...control} rows={5} maxLength={4000} disabled={sending || pending} value={comment} onChange={(event) => changeDraft(rating, event.target.value)} placeholder="为什么这样做不好？怎么做会更好？也可以说明哪些表现值得保持。" />}</Field>
        <Button type="submit" variant="primary" loading={sending} disabledReason={disabled}>提交评价</Button>
      </form>
      {entry ? <div role="status">
        {entry.result?.error ?? entry.error ?? (data.feedback.some((f) => f.request_id === entry.request.request_id) ? "评价已保存，你的反馈将直接传达给主脑。" : "正在确认评价是否保存。")}
        {entry.unresolved ? <div className="actions"><Button variant="ghost" disabledReason={!state.online ? "本机服务暂时不在线。" : undefined} onClick={() => void client.observe(entry.request.request_id)}>查询原评价</Button><Button variant="ghost" loading={entry.sending} disabledReason={!state.online ? "本机服务暂时不在线。" : undefined} onClick={() => void client.retry(entry.request.request_id)}>原样重传</Button></div> : null}
      </div> : null}
      <section><h3>评价记录（最近 32 条）</h3>{data.feedback.length === 0 ? <p className="muted">还没有人工评价。</p> : data.feedback.map((f) => <article key={f.evidence_id} className="call-item"><p><strong>{f.rating === "good" ? "好" : "坏"}</strong> · {time(f.created_at)}</p><p className="review-comment reading-text">{f.comment || "未留言"}</p>{f.revision !== data.revision ? <p className="muted">这条评价针对之前的回执版本。</p> : null}</article>)}</section>
      <TechDetails items={[["行动", actionId], ["轮次", data.turn_id], ["审查版本", data.revision]]} />
    </>}
  </div>;
}
