/**
 * 纯前端、无 HTML 注入的 Markdown 解析器（面向记忆手账阅读预览）。
 * 支持 YAML frontmatter、标题、引用、有序/无序列表、代码块、分隔线、简单表格以及加粗、斜体、删除线、行内代码与安全链接。
 */

export type InlineNode =
  | { readonly kind: "text"; readonly text: string }
  | { readonly kind: "code"; readonly text: string }
  | { readonly kind: "bold"; readonly children: readonly InlineNode[] }
  | { readonly kind: "italic"; readonly children: readonly InlineNode[] }
  | { readonly kind: "strike"; readonly children: readonly InlineNode[] }
  | { readonly kind: "link"; readonly label: string; readonly href: string; readonly external: boolean };

export type MarkdownBlock =
  | { readonly kind: "h1" | "h2" | "h3" | "h4" | "p" | "quote"; readonly text: string }
  | { readonly kind: "list"; readonly ordered: boolean; readonly items: readonly string[] }
  | { readonly kind: "code"; readonly language: string; readonly text: string }
  | { readonly kind: "table"; readonly headers: readonly string[]; readonly rows: readonly (readonly string[])[] }
  | { readonly kind: "hr" };

export interface ParsedMarkdown {
  readonly meta: readonly [string, string][];
  readonly blocks: readonly MarkdownBlock[];
}

/** 仅允许安全链接协议，拒绝 javascript:/data: 等潜在 XSS 载体。 */
export function isSafeMarkdownHref(raw: string): { safe: boolean; external: boolean } {
  const trimmed = raw.trim();
  if (!trimmed) return { safe: false, external: false };
  if (trimmed.startsWith("#/")) return { safe: true, external: false };
  const lower = trimmed.toLowerCase();
  if (lower.startsWith("https://") || lower.startsWith("http://")) {
    return { safe: true, external: true };
  }
  if (lower.startsWith("mailto:")) {
    return { safe: true, external: false };
  }
  return { safe: false, external: false };
}

function splitTableRow(line: string): string[] {
  let trimmed = line.trim();
  if (trimmed.startsWith("|")) trimmed = trimmed.slice(1);
  if (trimmed.endsWith("|") && !trimmed.endsWith("\\|")) trimmed = trimmed.slice(0, -1);
  const cells: string[] = [];
  let current = "";
  for (let i = 0; i < trimmed.length; i++) {
    if (trimmed[i] === "\\" && trimmed[i + 1] === "|") {
      current += "|";
      i++;
    } else if (trimmed[i] === "|") {
      cells.push(current.trim());
      current = "";
    } else {
      current += trimmed[i];
    }
  }
  cells.push(current.trim());
  return cells;
}

function isTableSeparator(line: string): boolean {
  const trimmed = line.trim();
  if (!trimmed.includes("-")) return false;
  const cells = splitTableRow(trimmed);
  return cells.length >= 1 && cells.every((cell) => /^:?-{3,}:?$/.test(cell));
}

function isBlockStarter(trimmed: string): boolean {
  return (
    trimmed.startsWith("```") ||
    /^#{1,4}\s+/.test(trimmed) ||
    trimmed.startsWith(">") ||
    /^[-*+]\s+/.test(trimmed) ||
    /^\d+\.\s+/.test(trimmed) ||
    /^(?:-{3,}|\*{3,}|_{3,})$/.test(trimmed)
  );
}

/** 解析手账 Markdown 文本为结构化块列表。 */
export function parseNotebookMarkdown(source: string): ParsedMarkdown {
  let body = source.replace(/\r\n/g, "\n");
  const meta: [string, string][] = [];

  if (body.startsWith("---\n")) {
    const end = body.indexOf("\n---\n", 4);
    if (end !== -1) {
      const front = body.slice(4, end).split("\n");
      for (const rawLine of front) {
        const sep = rawLine.indexOf(":");
        if (sep > 0) {
          const k = rawLine.slice(0, sep).trim();
          const v = rawLine.slice(sep + 1).trim().replace(/^["']|["']$/g, "");
          if (k && v) meta.push([k, v]);
        }
      }
      body = body.slice(end + 5);
    }
  }

  const lines = body.split("\n");
  const blocks: MarkdownBlock[] = [];

  let i = 0;
  while (i < lines.length) {
    const line = lines[i] ?? "";
    const trimmed = line.trim();
    if (!trimmed) {
      i++;
      continue;
    }
    if (trimmed.startsWith("```")) {
      const language = trimmed.slice(3).trim();
      const codeLines: string[] = [];
      i++;
      while (i < lines.length && !(lines[i] ?? "").trim().startsWith("```")) {
        codeLines.push(lines[i] ?? "");
        i++;
      }
      if (i < lines.length) i++;
      blocks.push({ kind: "code", language, text: codeLines.join("\n") });
      continue;
    }
    if (/^(?:-{3,}|\*{3,}|_{3,})$/.test(trimmed)) {
      blocks.push({ kind: "hr" });
      i++;
      continue;
    }
    const headingMatch = /^(#{1,4})\s+(.*)$/.exec(trimmed);
    if (headingMatch) {
      const level = headingMatch[1]!.length;
      const kind = level === 1 ? "h1" : level === 2 ? "h2" : level === 3 ? "h3" : "h4";
      blocks.push({ kind, text: headingMatch[2]!.trim() });
      i++;
      continue;
    }
    if (trimmed.startsWith(">")) {
      const quotes: string[] = [];
      while (i < lines.length && (lines[i] ?? "").trim().startsWith(">")) {
        quotes.push((lines[i] ?? "").trim().replace(/^>\s?/, ""));
        i++;
      }
      blocks.push({ kind: "quote", text: quotes.join("\n") });
      continue;
    }
    if (/^[-*+]\s+/.test(trimmed)) {
      const items: string[] = [];
      while (i < lines.length && /^[-*+]\s+/.test((lines[i] ?? "").trim())) {
        items.push((lines[i] ?? "").trim().replace(/^[-*+]\s+/, ""));
        i++;
      }
      blocks.push({ kind: "list", ordered: false, items });
      continue;
    }
    if (/^\d+\.\s+/.test(trimmed)) {
      const items: string[] = [];
      while (i < lines.length && /^\d+\.\s+/.test((lines[i] ?? "").trim())) {
        items.push((lines[i] ?? "").trim().replace(/^\d+\.\s+/, ""));
        i++;
      }
      blocks.push({ kind: "list", ordered: true, items });
      continue;
    }
    if (trimmed.includes("|") && i + 1 < lines.length && isTableSeparator(lines[i + 1] ?? "")) {
      const headers = splitTableRow(trimmed);
      i += 2;
      const rows: string[][] = [];
      while (i < lines.length) {
        const rowLine = (lines[i] ?? "").trim();
        if (!rowLine || !rowLine.includes("|")) break;
        const cells = splitTableRow(rowLine);
        while (cells.length < headers.length) cells.push("");
        rows.push(cells.slice(0, headers.length));
        i++;
      }
      blocks.push({ kind: "table", headers, rows });
      continue;
    }

    const para: string[] = [trimmed];
    i++;
    while (i < lines.length) {
      const nextTrimmed = (lines[i] ?? "").trim();
      if (!nextTrimmed || isBlockStarter(nextTrimmed)) break;
      if (nextTrimmed.includes("|") && i + 1 < lines.length && isTableSeparator(lines[i + 1] ?? "")) break;
      para.push(nextTrimmed);
      i++;
    }
    blocks.push({ kind: "p", text: para.join(" ") });
  }

  return { meta, blocks };
}

/** 将行内 Markdown 文本拆分为安全的嵌套节点数组。 */
export function parseInlineMarkdown(input: string, depth = 0): InlineNode[] {
  if (!input || depth > 4) return input ? [{ kind: "text", text: input }] : [];
  const nodes: InlineNode[] = [];
  const pattern =
    /(`[^`\n]+`)|(\[([^\]\n]+)\]\(([^)\s]+)\))|(\*\*([^*\n]+?)\*\*)|(__([^_\n]+?)__)|(~~([^~\n]+?)~~)|(\*([^*\s][^*\n]*?[^*\s]|[^*\s])\*)|((?<![A-Za-z0-9_])_([^_\s][^_\n]*?[^_\s]|[^_\s])_(?![A-Za-z0-9_]))/g;
  let lastIndex = 0;
  for (const match of input.matchAll(pattern)) {
    const start = match.index ?? 0;
    if (start > lastIndex) {
      nodes.push({ kind: "text", text: input.slice(lastIndex, start) });
    }
    if (match[1] !== undefined) {
      nodes.push({ kind: "code", text: match[1].slice(1, -1) });
    } else if (match[2] !== undefined) {
      const label = match[3] ?? "";
      const href = match[4] ?? "";
      const verdict = isSafeMarkdownHref(href);
      if (verdict.safe) {
        nodes.push({ kind: "link", label, href: href.trim(), external: verdict.external });
      } else {
        nodes.push({ kind: "text", text: match[2] });
      }
    } else if (match[5] !== undefined) {
      nodes.push({ kind: "bold", children: parseInlineMarkdown(match[6] ?? "", depth + 1) });
    } else if (match[7] !== undefined) {
      nodes.push({ kind: "bold", children: parseInlineMarkdown(match[8] ?? "", depth + 1) });
    } else if (match[9] !== undefined) {
      nodes.push({ kind: "strike", children: parseInlineMarkdown(match[10] ?? "", depth + 1) });
    } else if (match[11] !== undefined) {
      nodes.push({ kind: "italic", children: parseInlineMarkdown(match[12] ?? "", depth + 1) });
    } else if (match[13] !== undefined) {
      nodes.push({ kind: "italic", children: parseInlineMarkdown(match[14] ?? "", depth + 1) });
    }
    lastIndex = start + match[0].length;
  }
  if (lastIndex < input.length) {
    nodes.push({ kind: "text", text: input.slice(lastIndex) });
  }
  return nodes;
}
