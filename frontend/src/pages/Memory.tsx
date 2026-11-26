/**
 * 暖调记忆手账工作台（Cozy Notebook 场域）：
 * 支持浏览、全文搜索、新建、编辑、重命名/移动、删除手账，提供未保存离开确认与安全富文本 Markdown 预览。
 */
import { Fragment, useEffect, useMemo, useRef, useState, type FormEvent, type ReactElement, type ReactNode } from "react";
import { AnimatePresence, motion } from "motion/react";
import { Button, Dialog, Feedback, Field, transitions } from "@purrcept/cel";
import type { PanelClient } from "../client";
import type { NotebookFileContent, NotebookFileSummary, NotebooksOverview } from "../model/admin";
import { parseInlineMarkdown, parseNotebookMarkdown, type InlineNode } from "../model/markdown";
import type { Route } from "../model/routes";
import { EmptyState, FilterPill, PageHeading, relative, Section } from "../ui/common";

type CategoryFilter = "all" | "journal" | "memory" | "skills" | "notes";
type EditorMode = "read" | "edit";

const CATEGORIES: readonly { key: CategoryFilter; label: string }[] = [
  { key: "all", label: "全部手账" },
  { key: "journal", label: "亲笔随笔" },
  { key: "memory", label: "长期记忆" },
  { key: "skills", label: "技能卡片" },
  { key: "notes", label: "日常便签" },
];

function categoryBadge(cat: NotebookFileSummary["category"]): string {
  switch (cat) {
    case "journal":
      return "亲笔随笔";
    case "memory":
      return "长期记忆";
    case "skills":
      return "技能卡";
    case "notes":
      return "便签";
  }
}

function inferCategoryFromPath(path: string): NotebookFileSummary["category"] {
  if (path.startsWith("journal/")) return "journal";
  if (path.startsWith("memory/")) return "memory";
  if (path.startsWith("skills/")) return "skills";
  return "notes";
}

function renderInlineNodes(nodes: readonly InlineNode[], prefix: string): ReactNode {
  return nodes.map((node, index) => {
    const key = `${prefix}-${index}`;
    switch (node.kind) {
      case "text":
        return <Fragment key={key}>{node.text}</Fragment>;
      case "code":
        return (
          <code key={key} className="notebook-inline-code">
            {node.text}
          </code>
        );
      case "bold":
        return <strong key={key}>{renderInlineNodes(node.children, key)}</strong>;
      case "italic":
        return <em key={key}>{renderInlineNodes(node.children, key)}</em>;
      case "strike":
        return <del key={key}>{renderInlineNodes(node.children, key)}</del>;
      case "link":
        return node.external ? (
          <a key={key} href={node.href} target="_blank" rel="noopener noreferrer">
            {node.label}
          </a>
        ) : (
          <a key={key} href={node.href}>
            {node.label}
          </a>
        );
    }
  });
}

function InlineText({ text, id }: { text: string; id: string }): ReactElement {
  return <>{renderInlineNodes(parseInlineMarkdown(text), id)}</>;
}

export function Memory({
  client,
  selected,
  botName,
  go,
}: {
  client: PanelClient;
  selected: string | null;
  botName: string;
  go: (route: Route) => void;
}): ReactElement {
  const [overview, setOverview] = useState<NotebooksOverview | null>(null);
  const [instanceId, setInstanceId] = useState<string>("");
  const [filter, setFilter] = useState<CategoryFilter>("all");
  const [query, setQuery] = useState("");
  const [activeFile, setActiveFile] = useState<NotebookFileContent | null>(null);
  const [draftContent, setDraftContent] = useState("");
  const [mode, setMode] = useState<EditorMode>("read");
  const [dirty, setDirty] = useState(false);
  const [creating, setCreating] = useState(false);
  const [newPath, setNewPath] = useState("journal/today.md");
  const [loading, setLoading] = useState(false);
  const [saving, setSaving] = useState(false);
  const [mutating, setMutating] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  const [deleteDialogOpen, setDeleteDialogOpen] = useState(false);
  const [renameDialogOpen, setRenameDialogOpen] = useState(false);
  const [renameTarget, setRenameTarget] = useState("");
  const [unsavedConfirm, setUnsavedConfirm] = useState<{ label: string; proceed: () => void } | null>(null);

  const dirtyRef = useRef(false);
  dirtyRef.current = dirty;

  const loadList = async (): Promise<void> => {
    setLoading(true);
    try {
      const res = await client.listNotebooks();
      setOverview(res);
      if (res.instances.length > 0 && !res.instances.some((item) => item.instance_id === instanceId)) {
        setInstanceId(res.instances[0]!.instance_id);
      }
      setError(null);
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : "读取笔记本目录失败。");
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    void loadList();
  }, [client]);

  useEffect(() => {
    if (!dirty) return;
    const onBeforeUnload = (event: BeforeUnloadEvent): void => {
      event.preventDefault();
      event.returnValue = "";
    };
    window.addEventListener("beforeunload", onBeforeUnload);
    return () => window.removeEventListener("beforeunload", onBeforeUnload);
  }, [dirty]);

  const currentInstance =
    overview?.instances.find((item) => item.instance_id === instanceId) ?? overview?.instances[0] ?? null;

  useEffect(() => {
    if (!selected || !currentInstance) return;
    let active = true;
    const openSelected = async (): Promise<void> => {
      try {
        const doc = await client.readNote(currentInstance.instance_id, selected);
        if (!active) return;
        setActiveFile(doc);
        setDraftContent(doc.content);
        setDirty(false);
        setCreating(false);
        setMode("read");
        setError(null);
      } catch (err: unknown) {
        if (active) setError(err instanceof Error ? err.message : "读取笔记正文失败。");
      }
    };
    void openSelected();
    return () => {
      active = false;
    };
  }, [selected, currentInstance?.instance_id, client]);

  const confirmLeaveIfDirty = (label: string, action: () => void): void => {
    if (!dirtyRef.current) {
      action();
      return;
    }
    setUnsavedConfirm({
      label,
      proceed: () => {
        setUnsavedConfirm(null);
        setDirty(false);
        action();
      },
    });
  };

  const handleSave = async (event?: FormEvent): Promise<void> => {
    event?.preventDefault();
    if (!currentInstance || saving) return;
    const targetPath = creating ? newPath.trim() : activeFile?.path ?? "";
    if (!targetPath) return;
    setSaving(true);
    setError(null);
    setNotice(null);
    try {
      const res = await client.saveNote(
        currentInstance.instance_id,
        targetPath,
        draftContent,
        creating ? "missing" : activeFile?.revision ?? null,
      );
      setActiveFile({
        instance: currentInstance.instance_id,
        path: res.path,
        content: draftContent,
        revision: res.revision,
        updated_at: res.updated_at,
      });
      setDirty(false);
      setCreating(false);
      setMode("read");
      setNotice(`已妥善夹入手账：${res.path}`);
      await loadList();
      go({ page: "memory", id: res.path });
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : "保存笔记失败。");
    } finally {
      setSaving(false);
    }
  };

  const handleDelete = async (): Promise<void> => {
    if (!currentInstance || !activeFile || mutating) return;
    setMutating(true);
    setError(null);
    setNotice(null);
    try {
      const deletedPath = activeFile.path;
      await client.deleteNote(currentInstance.instance_id, deletedPath);
      setDeleteDialogOpen(false);
      setActiveFile(null);
      setDraftContent("");
      setDirty(false);
      setCreating(false);
      setNotice(`已删除手账：${deletedPath}`);
      await loadList();
      go({ page: "memory", id: null });
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : "删除笔记失败。");
    } finally {
      setMutating(false);
    }
  };

  const handleRename = async (): Promise<void> => {
    if (!currentInstance || !activeFile || mutating) return;
    const nextPath = renameTarget.trim();
    if (!nextPath || nextPath === activeFile.path) {
      setRenameDialogOpen(false);
      return;
    }
    setMutating(true);
    setError(null);
    setNotice(null);
    try {
      const res = await client.renameNote(currentInstance.instance_id, activeFile.path, nextPath);
      setRenameDialogOpen(false);
      setActiveFile({ ...activeFile, path: res.path });
      setNotice(`已重命名并移动至：${res.path}`);
      await loadList();
      go({ page: "memory", id: res.path });
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : "重命名或移动笔记失败。");
    } finally {
      setMutating(false);
    }
  };

  const startNewNote = (): void => {
    confirmLeaveIfDirty("新建随笔", () => {
      const today = new Date().toISOString().slice(0, 10);
      setCreating(true);
      setMode("edit");
      setNewPath(`journal/${today}.md`);
      setDraftContent(`# ${today} 日常随笔\n\n记录今天值得留下的片段——\n`);
      setDirty(true);
      setNotice(null);
    });
  };

  const files = (currentInstance?.files ?? []).filter((f) => {
    if (filter !== "all" && f.category !== filter) return false;
    if (!query.trim()) return true;
    const q = query.trim().toLowerCase();
    return (
      f.title.toLowerCase().includes(q) ||
      f.path.toLowerCase().includes(q) ||
      f.description.toLowerCase().includes(q)
    );
  });

  const hasEditor = creating || activeFile !== null;
  const parsed = useMemo(() => parseNotebookMarkdown(draftContent), [draftContent]);
  const activePath = creating ? newPath : activeFile?.path ?? "";
  const activeCategory = inferCategoryFromPath(activePath);
  const resolvedBot = botName.trim();
  const now = Date.now();

  return (
    <>
      <PageHeading
        eyebrow="COZY NOTEBOOK // DIARY & MEMORY"
        tone="notebook"
        title={resolvedBot ? `${resolvedBot}的记忆与手账本` : "记忆与技能手账本"}
        aside={
          <div className="actions">
            {overview && overview.instances.length > 1 ? (
              <Field label="当前笔记本">
                {(control) => (
                  <select
                    {...control}
                    value={currentInstance?.instance_id ?? ""}
                    onChange={(e) => {
                      const nextInst = e.target.value;
                      confirmLeaveIfDirty("切换笔记本", () => {
                        setInstanceId(nextInst);
                        setActiveFile(null);
                        setCreating(false);
                        go({ page: "memory", id: null });
                      });
                    }}
                  >
                    {overview.instances.map((inst) => (
                      <option key={inst.instance_id} value={inst.instance_id}>
                        {inst.instance_id}（{inst.root_dir}/）
                      </option>
                    ))}
                  </select>
                )}
              </Field>
            ) : null}
            <Button variant="secondary" onClick={() => void loadList()} loading={loading}>
              刷新手账
            </Button>
            {overview?.available ? <Button onClick={startNewNote}>写新随笔</Button> : null}
          </div>
        }
      >
        翻阅在方格纸上亲笔写下的日常随笔（journal/）、与你有关的长期记忆（memory/），以及按需挂载的技能便签（skills/）。
      </PageHeading>

      {error ? (
        <Feedback state="failed" scope="region" urgency="passive" persistence="retained" title="手账操作提示">
          {error}
        </Feedback>
      ) : null}
      {notice ? (
        <Feedback
          state="completed"
          scope="region"
          urgency="passive"
          persistence="transient"
          onDismiss={() => setNotice(null)}
          title={notice}
        />
      ) : null}

      {overview && !overview.available ? (
        <EmptyState
          icon="review"
          title="尚未绑定手账本目录"
          action={
            <Button onClick={() => go({ page: "system", id: null })}>
              前往设置启用 notebook 插件
            </Button>
          }
        >
          当前以无配置文件的嵌入模式运行。通过 purrcept.toml 启动后，即可在此翻阅并编辑 notes/ 目录下的全部记忆手账。
        </EmptyState>
      ) : (
        <>
          <div className="timeline-tools notebook-tools">
            <fieldset className="toolbar notebook-tabs">
              <legend className="visually-hidden">按手账分类筛选</legend>
              {CATEGORIES.map((cat) => (
                <FilterPill
                  key={cat.key}
                  group="memory-category"
                  value={cat.key}
                  label={cat.label}
                  category={cat.key}
                  checked={filter === cat.key}
                  onChange={() => setFilter(cat.key)}
                />
              ))}
            </fieldset>
            <Field label="搜索手账">
              {(control) => (
                <input
                  {...control}
                  type="search"
                  placeholder="标题、路径或手账摘要关键词"
                  value={query}
                  onChange={(e) => setQuery(e.target.value)}
                />
              )}
            </Field>
          </div>

          <div className="review-workspace notebook-workspace" data-selected={hasEditor}>
            <div className="notebook-index-wrap">
              <Section
                id="notebook-index"
                surface="notebook"
                eyebrow="INDEX // 手账目录"
                title={currentInstance ? `手账夹：${currentInstance.root_dir}/` : "手账目录"}
                aside={
                  <span className="notebook-count">
                    {currentInstance?.truncated
                      ? `已载入 ${files.length} / 共 ${currentInstance.total_files} 篇`
                      : `${files.length} 篇`}
                  </span>
                }
              >
                {currentInstance?.truncated ? (
                  <p className="notebook-truncation-note" role="status">
                    当前目录共有 {currentInstance.total_files} 篇手账，列表仅展示最近更新的前 {currentInstance.files.length} 篇。
                  </p>
                ) : null}
                {files.length === 0 ? (
                  <div className="notebook-empty">
                    <p className="notebook-warm-note">
                      这页索引还是空白的。点击右上角「写新随笔」，就能在暖调方格纸上留下第一篇记录。
                    </p>
                  </div>
                ) : (
                  <div className="notebook-list">
                    {files.map((file) => {
                      const isCurrent = !creating && activeFile?.path === file.path;
                      return (
                        <button
                          key={file.path}
                          type="button"
                          className="notebook-entry pc-focusable"
                          aria-current={isCurrent ? "true" : undefined}
                          onClick={() => {
                            if (isCurrent) return;
                            confirmLeaveIfDirty(`打开 ${file.path}`, () => go({ page: "memory", id: file.path }));
                          }}
                        >
                          <div className="notebook-entry-top">
                            <span className="note-sticker" data-category={file.category}>
                              {categoryBadge(file.category)}
                            </span>
                            <span className="notebook-entry-time">{relative(file.updated_at, now)}</span>
                          </div>
                          <span className="notebook-entry-title">{file.title}</span>
                          <span className="notebook-entry-path">{file.path}</span>
                          {file.description ? (
                            <span className="notebook-entry-desc">{file.description}</span>
                          ) : null}
                        </button>
                      );
                    })}
                  </div>
                )}
              </Section>
            </div>

            {hasEditor ? (
              <form className="review-material notebook-sheet" onSubmit={(e) => void handleSave(e)}>
                <div className="notebook-sheet-header">
                  <div className="notebook-sheet-titles">
                    <div className="notebook-sheet-badges">
                      <span className="note-sticker" data-category={activeCategory}>
                        {categoryBadge(activeCategory)}
                      </span>
                      <span className="notebook-meta-stamp">
                        {creating
                          ? "新页草稿 · 尚未落盘"
                          : activeFile
                            ? `${dirty ? "有未保存修改 · " : ""}最近落笔：${relative(activeFile.updated_at, now)}`
                            : ""}
                      </span>
                    </div>
                    <h2>{creating ? "执笔写新随笔" : activeFile?.path}</h2>
                  </div>

                  <div className="actions">
                    {!creating && activeFile ? (
                      <>
                        <Button
                          variant="secondary"
                          onClick={() => setMode((m) => (m === "read" ? "edit" : "read"))}
                        >
                          {mode === "read" ? "编辑手账源码" : "预览纸面排版"}
                        </Button>
                        <Button
                          variant="ghost"
                          disabledReason={dirty ? "请先保存当前改动，再重命名或移动。" : undefined}
                          onClick={() => {
                            setRenameTarget(activeFile.path);
                            setRenameDialogOpen(true);
                          }}
                        >
                          重命名 / 移动
                        </Button>
                        <Button
                          variant="ghost"
                          onClick={() => setDeleteDialogOpen(true)}
                        >
                          删除
                        </Button>
                      </>
                    ) : null}
                    <Button
                      variant="ghost"
                      onClick={() => {
                        confirmLeaveIfDirty("收起当前手账页", () => {
                          setCreating(false);
                          setActiveFile(null);
                          go({ page: "memory", id: null });
                        });
                      }}
                    >
                      收起手账页
                    </Button>
                    {creating || mode === "edit" || dirty ? (
                      <Button
                        type="submit"
                        loading={saving}
                        disabledReason={!creating && !dirty ? "内容尚未修改。" : undefined}
                      >
                        保存手账
                      </Button>
                    ) : null}
                  </div>
                </div>

                {creating ? (
                  <Field
                    label="手账归档路径（须以 .md 结尾）"
                    description="例如 journal/2026-11-16.md（亲笔随笔）、memory/preferences.md（长期记忆）或 skills/search-tips.md（技能卡）"
                  >
                    {(control) => (
                      <input
                        {...control}
                        type="text"
                        value={newPath}
                        onChange={(e) => {
                          setNewPath(e.target.value);
                          setDirty(true);
                        }}
                      />
                    )}
                  </Field>
                ) : null}

                <AnimatePresence mode="wait" initial={false}>
                  {!creating && mode === "read" ? (
                    <motion.div
                      key={`read-${activeFile?.path ?? "draft"}`}
                      className="notebook-reading-margin"
                      initial={{ opacity: 0, y: 4 }}
                      animate={{ opacity: 1, y: 0 }}
                      exit={{ opacity: 0, y: -3 }}
                      transition={transitions.snap}
                    >
                      {parsed.meta.length > 0 ? (
                        <dl className="notebook-frontmatter">
                          {parsed.meta.map(([k, v]) => (
                            <div key={k} className="notebook-frontmatter-chip">
                              <dt>{k}</dt>
                              <dd>{v}</dd>
                            </div>
                          ))}
                        </dl>
                      ) : null}
                      {parsed.blocks.length === 0 ? (
                        <p className="notebook-warm-note">这页手账目前是空白的，点击上方「编辑手账源码」即可添上内容。</p>
                      ) : (
                        <article className="notebook-prose">
                          {parsed.blocks.map((block, idx) => {
                            if (block.kind === "h1") {
                              return (
                                <h3 key={idx} className="notebook-h1">
                                  <InlineText text={block.text} id={`h1-${idx}`} />
                                </h3>
                              );
                            }
                            if (block.kind === "h2") {
                              return (
                                <h4 key={idx} className="notebook-h2">
                                  <InlineText text={block.text} id={`h2-${idx}`} />
                                </h4>
                              );
                            }
                            if (block.kind === "h3" || block.kind === "h4") {
                              return (
                                <h5 key={idx} className="notebook-h3">
                                  <InlineText text={block.text} id={`h3-${idx}`} />
                                </h5>
                              );
                            }
                            if (block.kind === "hr") {
                              return <hr key={idx} className="notebook-hr" />;
                            }
                            if (block.kind === "quote") {
                              return (
                                <blockquote key={idx} className="notebook-quote">
                                  {block.text.split("\n").map((line, lineIdx) => (
                                    <p key={lineIdx}>
                                      <InlineText text={line} id={`q-${idx}-${lineIdx}`} />
                                    </p>
                                  ))}
                                </blockquote>
                              );
                            }
                            if (block.kind === "list") {
                              return block.ordered ? (
                                <ol key={idx} className="notebook-ul">
                                  {block.items.map((item, j) => (
                                    <li key={j}>
                                      <InlineText text={item} id={`ol-${idx}-${j}`} />
                                    </li>
                                  ))}
                                </ol>
                              ) : (
                                <ul key={idx} className="notebook-ul">
                                  {block.items.map((item, j) => (
                                    <li key={j}>
                                      <InlineText text={item} id={`ul-${idx}-${j}`} />
                                    </li>
                                  ))}
                                </ul>
                              );
                            }
                            if (block.kind === "code") {
                              return (
                                <pre key={idx} className="notebook-code">
                                  <code>{block.text}</code>
                                </pre>
                              );
                            }
                            if (block.kind === "table") {
                              return (
                                <div key={idx} className="notebook-table-wrap">
                                  <table className="notebook-table">
                                    <thead>
                                      <tr>
                                        {block.headers.map((head, cIdx) => (
                                          <th key={cIdx} scope="col">
                                            <InlineText text={head} id={`th-${idx}-${cIdx}`} />
                                          </th>
                                        ))}
                                      </tr>
                                    </thead>
                                    <tbody>
                                      {block.rows.map((row, rIdx) => (
                                        <tr key={rIdx}>
                                          {row.map((cell, cIdx) => (
                                            <td key={cIdx}>
                                              <InlineText text={cell} id={`td-${idx}-${rIdx}-${cIdx}`} />
                                            </td>
                                          ))}
                                        </tr>
                                      ))}
                                    </tbody>
                                  </table>
                                </div>
                              );
                            }
                            return (
                              <p key={idx}>
                                <InlineText text={block.text} id={`p-${idx}`} />
                              </p>
                            );
                          })}
                        </article>
                      )}
                    </motion.div>
                  ) : (
                    <motion.div
                      key="edit-mode"
                      className="notebook-reading-margin"
                      initial={{ opacity: 0, y: 4 }}
                      animate={{ opacity: 1, y: 0 }}
                      exit={{ opacity: 0, y: -3 }}
                      transition={transitions.snap}
                    >
                      <Field label="Markdown 手账正文（技能卡可在顶部用 --- YAML 声明 name 与 description）">
                        {(control) => (
                          <textarea
                            {...control}
                            className="code-editor notebook-textarea"
                            rows={18}
                            value={draftContent}
                            onChange={(e) => {
                              setDraftContent(e.target.value);
                              setDirty(true);
                            }}
                          />
                        )}
                      </Field>
                    </motion.div>
                  )}
                </AnimatePresence>
              </form>
            ) : null}
          </div>
        </>
      )}

      <Dialog
        open={deleteDialogOpen}
        onOpenChange={(open) => {
          if (!open && !mutating) setDeleteDialogOpen(false);
        }}
        title="确认删除这篇手账？"
        description={`将从本地笔记本目录中永久删除「${activeFile?.path ?? ""}」，删除后无法撤销。`}
        actions={
          <>
            <Button variant="secondary" disabledReason={mutating ? "正在处理。" : undefined} onClick={() => setDeleteDialogOpen(false)}>
              取消
            </Button>
            <Button loading={mutating} onClick={() => void handleDelete()}>
              确认删除
            </Button>
          </>
        }
      >
        <p className="muted">删除后该笔记将不再出现在记忆检索与手账列表中。</p>
      </Dialog>

      <Dialog
        open={renameDialogOpen}
        onOpenChange={(open) => {
          if (!open && !mutating) setRenameDialogOpen(false);
        }}
        title="重命名或移动手账"
        description={`原路径：${activeFile?.path ?? ""}`}
        actions={
          <>
            <Button variant="secondary" disabledReason={mutating ? "正在处理。" : undefined} onClick={() => setRenameDialogOpen(false)}>
              取消
            </Button>
            <Button
              loading={mutating}
              disabledReason={!renameTarget.trim() ? "请输入新的手账路径。" : undefined}
              onClick={() => void handleRename()}
            >
              确认移动
            </Button>
          </>
        }
      >
        <Field label="新路径（相对笔记本根目录，须以 .md 或 .markdown 结尾）" description="支持调整子目录，如 memory/preferences.md 或 journal/2026-11-27.md">
          {(control) => (
            <input
              {...control}
              type="text"
              value={renameTarget}
              onChange={(e) => setRenameTarget(e.target.value)}
            />
          )}
        </Field>
      </Dialog>

      <Dialog
        open={unsavedConfirm !== null}
        onOpenChange={(open) => {
          if (!open) setUnsavedConfirm(null);
        }}
        title="有尚未保存的手账改动"
        description={`你正在「${unsavedConfirm?.label ?? "切换页面"}」，继续操作会丢弃当前尚未保存的修改。`}
        actions={
          <>
            <Button variant="secondary" onClick={() => setUnsavedConfirm(null)}>
              继续编辑
            </Button>
            <Button onClick={() => unsavedConfirm?.proceed()}>
              丢弃改动并离开
            </Button>
          </>
        }
      >
        <p className="muted">如需保留内容，请先取消并点击右上角「保存手账」。</p>
      </Dialog>
    </>
  );
}
