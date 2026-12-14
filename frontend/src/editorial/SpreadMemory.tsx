/** 按笔记实例与相对路径读取、编辑 Markdown，保存时校验当前文件的版本。 */
import { useCallback, useEffect, useMemo, useState, type ReactElement } from "react";
    import type { PanelClient } from "../client";
    import type { NotebookFileContent, NotebookFileSummary, NotebooksOverview } from "../model/admin";
    import { isSafeMarkdownHref, parseInlineMarkdown, parseNotebookMarkdown, type InlineNode } from "../model/markdown";
    import { formatBytes, formatDateTime } from "./spreads";

    interface FlatNote {
      readonly key: string;
      readonly instanceId: string;
      readonly summary: NotebookFileSummary;
      readonly scope: "journal" | "memory" | "ideas" | "skills";
      readonly kindLabel: string;
    }

    /** 缺少独立标题时，路径已在副标题显示，文件名只保留可读部分。 */
    function noteTitle(summary: NotebookFileSummary): string {
      if (summary.title && summary.title !== summary.path) return summary.title;
      return summary.path.split("/").pop()?.replace(/\.md$/i, "") || summary.path;
    }

    function classifyScope(path: string, category: string): { scope: FlatNote["scope"]; kindLabel: string } {
      const lower = path.toLowerCase();
      if (lower.startsWith("memory/") || category === "memory") return { scope: "memory", kindLabel: "记忆" };
      if (lower.startsWith("skills/") || category === "skills") return { scope: "skills", kindLabel: "技能" };
      if (lower.startsWith("ideas/") || lower.startsWith("blog/")) return { scope: "ideas", kindLabel: "灵感" };
      return { scope: "journal", kindLabel: "随笔" };
    }

    function renderInlineNodes(nodes: readonly InlineNode[]): ReactElement[] {
          return nodes.map((node, i) => {
            switch (node.kind) {
              case "text": return <span key={i}>{node.text}</span>;
              case "code": return <code key={i}>{node.text}</code>;
              case "bold": return <strong key={i}>{renderInlineNodes(node.children)}</strong>;
              case "italic": return <em key={i}>{renderInlineNodes(node.children)}</em>;
              case "strike": return <del key={i}>{renderInlineNodes(node.children)}</del>;
              case "link": {
                const check = isSafeMarkdownHref(node.href);
                if (!check.safe) return <span key={i}>{node.label}</span>;
                return (
                  <a key={i} href={node.href} target={check.external ? "_blank" : undefined} rel={check.external ? "noreferrer noopener" : undefined}>
                    {node.label}
                  </a>
                );
              }
            }
          });
        }

        function MarkdownView({ source, title }: { source: string; title: string }): ReactElement {
          const parsed = useMemo(() => parseNotebookMarkdown(source), [source]);
          return (
            <div className="mem-md-body">
              {parsed.blocks.map((block, i) => {
                // 标题栏已展示相同标题时，只在阅读视图略去重复的首行，原文仍可完整编辑。
                if (i === 0 && block.kind === "h1" && block.text === title) return null;
                switch (block.kind) {
                  case "h1": return <h1 key={i}>{renderInlineNodes(parseInlineMarkdown(block.text))}</h1>;
                  case "h2": return <h2 key={i}>{renderInlineNodes(parseInlineMarkdown(block.text))}</h2>;
                  case "h3": return <h3 key={i}>{renderInlineNodes(parseInlineMarkdown(block.text))}</h3>;
                  case "h4": return <h4 key={i}>{renderInlineNodes(parseInlineMarkdown(block.text))}</h4>;
                  case "p": return <p key={i}>{renderInlineNodes(parseInlineMarkdown(block.text))}</p>;
                  case "list":
                    return block.ordered ? (
                      <ol key={i}>{block.items.map((it, idx) => <li key={idx}>{renderInlineNodes(parseInlineMarkdown(it))}</li>)}</ol>
                    ) : (
                      <ul key={i}>{block.items.map((it, idx) => <li key={idx}>{renderInlineNodes(parseInlineMarkdown(it))}</li>)}</ul>
                    );
                  case "quote": return <blockquote key={i}>{renderInlineNodes(parseInlineMarkdown(block.text))}</blockquote>;
                  case "code": return <pre key={i}><code>{block.text}</code></pre>;
                  case "table":
                    return (
                      <table key={i} className="u-table" style={{ margin: "10px 0" }}>
                        <thead><tr>{block.headers.map((h, hi) => <th key={hi}>{renderInlineNodes(parseInlineMarkdown(h))}</th>)}</tr></thead>
                        <tbody>{block.rows.map((row, ri) => <tr key={ri}>{row.map((c, ci) => <td key={ci}>{renderInlineNodes(parseInlineMarkdown(c))}</td>)}</tr>)}</tbody>
                      </table>
                    );
                  case "hr": return <hr key={i} style={{ border: 0, borderTop: "1px solid var(--line)", margin: "14px 0" }} />;
                }
              })}
            </div>
          );
        }

    /** 按笔记实例与相对路径读取、编辑 Markdown。 */
    export function SpreadMemory({
      client,
      active,
      onNudge,
      onCheer,
      onCountChange,
    }: {
      client: PanelClient;
      active: boolean;
      onNudge: (dx: number, dy: number, roll: number) => void;
      onCheer: () => void;
      onCountChange?: (count: number) => void;
    }): ReactElement {
      const [overview, setOverview] = useState<NotebooksOverview | null>(null);
      const [loadingList, setLoadingList] = useState(false);
      const [listError, setListError] = useState<string | null>(null);
      const [scope, setScope] = useState<"all" | FlatNote["scope"]>("all");
      const [query, setQuery] = useState("");
      const [selectedKey, setSelectedKey] = useState("");
      const [content, setContent] = useState<NotebookFileContent | null>(null);
      const [loadingNote, setLoadingNote] = useState(false);
      const [editing, setEditing] = useState(false);
      const [draft, setDraft] = useState("");
      const [saving, setSaving] = useState(false);
      const [feedback, setFeedback] = useState<string | null>(null);
      const [creating, setCreating] = useState(false);
      const [newPath, setNewPath] = useState("journal/new-note.md");
      const [renaming, setRenaming] = useState(false);
      const [renameTarget, setRenameTarget] = useState("");

      const loadList = useCallback(async (): Promise<void> => {
        setLoadingList(true);
        setListError(null);
        try {
          const next = await client.listNotebooks();
          setOverview(next);
        } catch (err) {
          setListError(err instanceof Error ? err.message : String(err));
        } finally {
          setLoadingList(false);
        }
      }, [client]);

      // 首页只读取目录数量，正文在进入日记后按需加载。失败由刷新按钮重试。
      useEffect(() => { void loadList(); }, [loadList]);

      const flatNotes = useMemo<FlatNote[]>(() => {
        if (!overview) return [];
        const list: FlatNote[] = [];
        for (const inst of overview.instances) {
          for (const f of inst.files) {
            const cls = classifyScope(f.path, f.category);
            list.push({ key: `${inst.instance_id}:${f.path}`, instanceId: inst.instance_id, summary: f, scope: cls.scope, kindLabel: cls.kindLabel });
          }
        }
        return list.sort((a, b) => (b.summary.updated_at ?? 0) - (a.summary.updated_at ?? 0));
      }, [overview]);

      useEffect(() => { onCountChange?.(flatNotes.length); }, [flatNotes.length, onCountChange]);

      const filtered = useMemo(() => {
        const q = query.trim().toLowerCase();
        return flatNotes.filter((n) => {
          if (scope !== "all" && n.scope !== scope) return false;
          if (!q) return true;
          return (n.summary.title || n.summary.path).toLowerCase().includes(q) || n.summary.path.toLowerCase().includes(q) || (n.summary.description ?? "").toLowerCase().includes(q);
        });
      }, [flatNotes, query, scope]);

      useEffect(() => {
        if (filtered.length > 0 && !filtered.some((n) => n.key === selectedKey)) {
          setSelectedKey(filtered[0]!.key);
          setEditing(false);
          setRenaming(false);
        }
      }, [filtered, selectedKey]);

      const selected = filtered.find((n) => n.key === selectedKey);

      useEffect(() => {
        if (!active || editing || !selected) return;
        let current = true;
        setLoadingNote(true);
        setContent(null);
        void client.readNote(selected.instanceId, selected.summary.path).then(
          (note) => {
            if (!current) return;
            setContent(note);
            setDraft(note.content);
          },
          (error: unknown) => {
            if (current) setFeedback(error instanceof Error ? error.message : String(error));
          },
        ).finally(() => { if (current) setLoadingNote(false); });
        // 切走笔记或开始编辑后，之前的请求不能覆盖用户草稿。
        return () => { current = false; };
      }, [active, client, selected, editing]);

      const handleSave = async (): Promise<void> => {
            if (!selected || !content || saving) return;
            setSaving(true);
            setFeedback(null);
            try {
              const saved = await client.saveNote(selected.instanceId, selected.summary.path, draft, content.revision);
              setContent({
                instance: selected.instanceId,
                path: saved.path,
                content: draft,
                revision: saved.revision,
                updated_at: saved.updated_at,
              });
              setEditing(false);
              setFeedback("已保存回本地 Markdown 文件。");
              onCheer();
              void loadList();
            } catch (err) {
              setFeedback(err instanceof Error ? err.message : String(err));
            } finally {
              setSaving(false);
            }
          };

          const handleCreate = async (): Promise<void> => {
            const instId = selected?.instanceId ?? overview?.instances[0]?.instance_id;
            if (!instId) return;
            const clean = newPath.trim();
            if (!clean || saving) return;
            setSaving(true);
            setFeedback(null);
            try {
              const initText = `# ${clean.split("/").pop()?.replace(/\.md$/i, "") || "新随笔"}\n\n`;
              const saved = await client.saveNote(instId, clean, initText, "missing");
              setCreating(false);
              setScope("all");
              setQuery("");
              await loadList();
              setSelectedKey(`${instId}:${saved.path}`);
              setContent({
                instance: instId,
                path: saved.path,
                content: initText,
                revision: saved.revision,
                updated_at: saved.updated_at,
              });
              setDraft(initText);
              setLoadingNote(false);
              setEditing(true);
              onCheer();
            } catch (err) {
              setFeedback(err instanceof Error ? err.message : String(err));
            } finally {
              setSaving(false);
            }
          };

          const handleRename = async (): Promise<void> => {
        if (!selected || !renameTarget.trim() || saving) return;
        setSaving(true);
        setFeedback(null);
        try {
          const res = await client.renameNote(selected.instanceId, selected.summary.path, renameTarget.trim());
          setRenaming(false);
          setScope("all");
          setQuery("");
          await loadList();
          setSelectedKey(`${selected.instanceId}:${res.path}`);
          setFeedback(`已移动至 ${res.path}`);
        } catch (err) {
          setFeedback(err instanceof Error ? err.message : String(err));
        } finally {
          setSaving(false);
        }
      };

      const handleDelete = async (): Promise<void> => {
        if (!selected || saving) return;
        if (!window.confirm(`确定删除 ${selected.summary.path} 吗？`)) return;
        setSaving(true);
        setFeedback(null);
        try {
          await client.deleteNote(selected.instanceId, selected.summary.path);
          setSelectedKey("");
          setContent(null);
          await loadList();
          setFeedback("已删除该手账文件。");
        } catch (err) {
          setFeedback(err instanceof Error ? err.message : String(err));
        } finally {
          setSaving(false);
        }
      };

      return (
        <section inert={!active} className="spread poster-memory" data-index="2" aria-label="记忆手账">
          <div className="poster-bg-num right-side" aria-hidden="true">03</div>
          <div className="spread-frame dense-spread">
            <div className="dense-mem-grid">
              <div className="mem-focal-col">
                <div className="mem-toolbar">
                  <div className="mem-scopes">
                    {([["all", "全部"], ["journal", "随笔"], ["memory", "记忆"], ["ideas", "灵感"], ["skills", "技能"]] as const).map(([id, lbl]) => (
                      <button key={id} type="button" className={`seg-chip${scope === id ? " active" : ""}`} disabled={editing || saving} aria-pressed={scope === id} onClick={() => { setScope(id); onNudge(-0.18, 0.14, 0.9); }}>
                        {lbl}
                      </button>
                    ))}
                  </div>
                  <div className="mem-search-row">
                    <div className="mem-search-box">
                      <svg viewBox="0 0 20 20" width="14" height="14" fill="none" stroke="currentColor" strokeWidth={1.8}>
                        <circle cx="9" cy="9" r="5.5" />
                        <path d="M13.5 13.5 17 17" strokeLinecap="round" />
                      </svg>
                      <input type="search" disabled={editing || saving} value={query} onChange={(e) => setQuery(e.target.value)} placeholder="搜索标题或路径" aria-label="搜索记忆笔记" />
                    </div>
                    <button
                      type="button"
                      className="ed-btn primary"
                      disabled={!overview?.instances.length || editing || saving || renaming}
                      onClick={() => {
                        const today = new Date().toISOString().slice(0, 10);
                        setNewPath(`journal/${today}-note.md`);
                        setCreating((v) => !v);
                      }}
                    >
                      写新随笔
                    </button>
                  </div>
                </div>

                {creating ? (
                  <div className="mem-inline-form">
                    <input type="text" value={newPath} onChange={(e) => setNewPath(e.target.value)} aria-label="新随笔路径" placeholder="journal/new.md" />
                    <button type="button" className="ed-btn primary" disabled={saving} onClick={() => void handleCreate()}>创建</button>
                    <button type="button" className="ed-btn" onClick={() => setCreating(false)}>取消</button>
                  </div>
                ) : null}

                {feedback && <div className="inline-ok" role="status">{feedback}</div>}
                {listError ? <div className="inline-error">手账加载失败：{listError}</div> : null}

                <div className="mem-sheets-row dense-sheets">
                  <aside className="mem-list" data-inner-scroll="true">
                    {filtered.length === 0 ? (
                      <div className="td-input-box">{loadingList ? "正在读取手账目录…" : "没有匹配的笔记。"}</div>
                    ) : (
                      filtered.map((n) => (
                        <button key={n.key} type="button" disabled={editing || saving} aria-pressed={n.key === selectedKey} className={`mem-item${n.key === selectedKey ? " selected" : ""}`} onClick={() => { setFeedback(null); setSelectedKey(n.key); setEditing(false); setRenaming(false); onNudge(-0.22, 0.2, 1.3); }}>
                          <div className="mem-item-title">{noteTitle(n.summary)}</div>
                          <div className="mem-item-path mono">{n.summary.path}</div>
                          <div className="mem-item-meta">
                            <span className={`mem-kind-tag ${n.scope === "memory" ? "org" : n.scope === "skills" ? "skill" : ""}`}>{n.kindLabel}</span>
                            <span className="mono">{formatBytes(n.summary.size_bytes)}</span>
                          </div>
                        </button>
                      ))
                    )}
                  </aside>

                  <article key={selectedKey} className="mem-reader dense-reader" data-inner-scroll="true">
                    {!selected ? (
                      <div className="empty-whisper">{overview && !overview.instances.length ? "当前主体没有可用的笔记本。" : "选择一篇笔记，或写一篇新随笔。"}</div>
                    ) : (
                      <>
                        <div className="mem-reader-head">
                          <div>
                            <div className="mem-reader-title">{noteTitle(selected.summary)}</div>
                            <div className="mem-reader-sub mono"><span>{selected.summary.path}</span> · <span>{selected.kindLabel}</span> · <span className="nowrap">{formatBytes(selected.summary.size_bytes)}</span></div>
                          </div>
                          <div className="mem-actions-bar">
                            {editing ? (
                              <>
                                <button type="button" className="ed-btn primary" disabled={saving} onClick={() => void handleSave()}>{saving ? "保存中…" : "保存"}</button>
                                <button type="button" className="ed-btn" disabled={saving} onClick={() => { setEditing(false); if (content) setDraft(content.content); }}>取消</button>
                              </>
                            ) : (
                              <>
                                <button type="button" className="ed-btn" disabled={!content || loadingNote || saving || creating || renaming} onClick={() => { setEditing(true); onNudge(-0.32, 0.22, 2.0); }}>编辑原文</button>
                                <button type="button" className="ed-btn" disabled={creating || saving} onClick={() => { setRenameTarget(selected.summary.path); setRenaming((v) => !v); }}>移动</button>
                                <button type="button" className="ed-btn danger" disabled={saving} onClick={() => void handleDelete()}>删除</button>
                              </>
                            )}
                          </div>
                        </div>

                        {renaming ? (
                          <div className="mem-inline-form">
                            <input type="text" value={renameTarget} onChange={(e) => setRenameTarget(e.target.value)} aria-label="移动到" placeholder="输入新路径…" />
                            <button type="button" className="ed-btn primary" disabled={saving} onClick={() => void handleRename()}>确认移动</button>
                            <button type="button" className="ed-btn" onClick={() => setRenaming(false)}>取消</button>
                          </div>
                        ) : null}

                        {loadingNote ? (
                          <div className="empty-whisper">正在读取正文…</div>
                        ) : content ? (
                          editing ? (
                            <textarea className="mem-textarea" disabled={saving} value={draft} onChange={(e) => setDraft(e.target.value)} aria-label="编辑手账 Markdown 正文" />
                          ) : (
                            <MarkdownView source={content.content} title={noteTitle(selected.summary)} />
                          )
                        ) : null}
                      </>
                    )}
                  </article>
                </div>
              </div>

              <aside className="poster-hero-col right-aligned dense-mem-aside">
                <div className="poster-cat-stack right-stack compact-stack">
                  <div className="cat-anchor" id="slotCat2" />
                  <h2 className="poster-word dense-word">日记</h2>
                </div>
                <p className="poster-whisper right-text compact-whisper">手账摊开给你看可以，别笑里面记的碎碎念和吃食清单。</p>

                <div className="note-dossier-card">
                  <div className="nd-head">
                    <span className="nd-role">{selected ? selected.kindLabel : "手账档案"}</span>
                    <span className="nd-ver mono">{content ? `v:${content.revision.slice(0, 8)}` : `${flatNotes.length} 篇`}</span>
                  </div>
                  <div className="nd-kv-grid">
                    <div className="nd-kv"><div className="nd-k">体积</div><div className="nd-v mono">{selected ? formatBytes(selected.summary.size_bytes) : "—"}</div></div>
                    <div className="nd-kv"><div className="nd-k">最近更新</div><div className="nd-v mono">{selected ? formatDateTime(selected.summary.updated_at) : "—"}</div></div>
                  </div>
                  <div className="nd-prov-box">
                    <div className="nd-prov-lbl">存储实例</div>
                    <div className="nd-prov-desc">{selected ? selected.instanceId : "尚未选择笔记。"}</div>
                  </div>
                  <button type="button" className="ed-btn" disabled={loadingList || editing || saving} onClick={() => void loadList()}>
                    {loadingList ? "刷新中…" : "刷新手账目录"}
                  </button>
                </div>
              </aside>
            </div>
          </div>
        </section>
      );
    }
