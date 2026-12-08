import { Fragment, type ReactNode } from "react";

interface MarkdownContentProps {
  content: string;
}

const HEADING_RE = /^(#{1,3})\s+(.+)$/;
const UL_ITEM_RE = /^(\s*)[-*]\s+(.+)$/;
const OL_ITEM_RE = /^(\s*)(\d+)\.\s+(.+)$/;
const HR_RE = /^([-*_])\1{2,}$/;
const FENCE_RE = /^```/;

function renderInline(text: string, keyPrefix: string): ReactNode[] {
  const nodes: ReactNode[] = [];
  // Match inline code (`...`), bold (**...**), italic (*...*), or safe HTTP(S) links ([label](https://...)).
  // Plain text and any literal HTML/XML tags remain unparsed text nodes for XSS safety.
  const tokenRe =
    /(`[^`\n]+`|\*\*[^*\n]+?\*\*|\*[^*\n]+?\*|\[([^\]\n]+)\]\((https?:\/\/[^\s)]+)\))/g;

  let lastIndex = 0;
  let matchIndex = 0;

  for (const match of text.matchAll(tokenRe)) {
    const start = match.index ?? 0;
    if (start > lastIndex) {
      nodes.push(text.slice(lastIndex, start));
    }

    const token = match[0];
    const key = `${keyPrefix}-${matchIndex++}`;

    if (token.startsWith("`") && token.endsWith("`")) {
      nodes.push(
        <code key={key} className="md-inline-code">
          {token.slice(1, -1)}
        </code>,
      );
    } else if (token.startsWith("**") && token.endsWith("**")) {
      nodes.push(
        <strong key={key}>
          {renderInline(token.slice(2, -2), `${key}-b`)}
        </strong>,
      );
    } else if (token.startsWith("*") && token.endsWith("*")) {
      nodes.push(
        <em key={key}>{renderInline(token.slice(1, -1), `${key}-i`)}</em>,
      );
    } else if (match[2] && match[3]) {
      nodes.push(
        <a
          key={key}
          href={match[3]}
          target="_blank"
          rel="noopener noreferrer"
          className="md-link"
        >
          {match[2]}
        </a>,
      );
    } else {
      nodes.push(token);
    }

    lastIndex = start + token.length;
  }

  if (lastIndex < text.length) {
    nodes.push(text.slice(lastIndex));
  }

  return nodes;
}

interface ParsedListItem {
  text: string;
  children: ParsedListBlock | null;
}

interface ParsedListBlock {
  ordered: boolean;
  start: number;
  items: ParsedListItem[];
}

function parseListBlock(
  lines: string[],
  startIndex: number,
  baseIndent: number,
  ordered: boolean,
): { list: ParsedListBlock; nextIndex: number } {
  const items: ParsedListItem[] = [];
  let idx = startIndex;
  let firstNumber = 1;

  while (idx < lines.length) {
    const line = lines[idx]!;
    if (!line.trim()) {
      // Allow a single blank line only if another sibling/nested list item follows at >= baseIndent.
      const nextLine = lines[idx + 1];
      if (
        nextLine &&
        (UL_ITEM_RE.test(nextLine) || OL_ITEM_RE.test(nextLine))
      ) {
        const nextMatch =
          OL_ITEM_RE.exec(nextLine) ?? UL_ITEM_RE.exec(nextLine);
        const nextIndent = nextMatch?.[1]?.length ?? 0;
        if (nextIndent >= baseIndent) {
          idx += 1;
          continue;
        }
      }
      break;
    }

    const olMatch = OL_ITEM_RE.exec(line);
    const ulMatch = UL_ITEM_RE.exec(line);
    const activeMatch = ordered ? olMatch : ulMatch;

    if (!activeMatch) {
      // Handle nested sublist inside the previous list item if indented further.
      const subOl = OL_ITEM_RE.exec(line);
      const subUl = UL_ITEM_RE.exec(line);
      const subMatch = subOl ?? subUl;
      if (subMatch && items.length > 0 && subMatch[1]!.length > baseIndent) {
        const nested = parseListBlock(
          lines,
          idx,
          subMatch[1]!.length,
          Boolean(subOl),
        );
        items[items.length - 1]!.children = nested.list;
        idx = nested.nextIndex;
        continue;
      }
      break;
    }

    const indent = activeMatch[1]!.length;
    if (indent < baseIndent) {
      break;
    }
    if (indent > baseIndent) {
      if (items.length > 0) {
        const nested = parseListBlock(lines, idx, indent, ordered);
        items[items.length - 1]!.children = nested.list;
        idx = nested.nextIndex;
        continue;
      }
      break;
    }

    if (ordered && olMatch) {
      if (items.length === 0) {
        firstNumber = Number.parseInt(olMatch[2]!, 10) || 1;
      }
      items.push({ text: olMatch[3]!, children: null });
    } else if (!ordered && ulMatch) {
      items.push({ text: ulMatch[2]!, children: null });
    }
    idx += 1;
  }

  return {
    list: { ordered, start: firstNumber, items },
    nextIndex: idx,
  };
}

function renderListBlock(block: ParsedListBlock, keyPrefix: string): ReactNode {
  const Tag = block.ordered ? "ol" : "ul";
  return (
    <Tag
      key={keyPrefix}
      className={block.ordered ? "md-list md-list--ordered" : "md-list"}
      start={block.ordered && block.start !== 1 ? block.start : undefined}
    >
      {block.items.map((item, itemIdx) => {
        const itemKey = `${keyPrefix}-${itemIdx}`;
        return (
          <li key={itemKey} className="md-list-item">
            <span>{renderInline(item.text, itemKey)}</span>
            {item.children
              ? renderListBlock(item.children, `${itemKey}-sub`)
              : null}
          </li>
        );
      })}
    </Tag>
  );
}

/**
 * Pure-React Markdown formatter with zero HTML parsing or dangerouslySetInnerHTML.
 * Converts headings, lists, bold, italic, and inline code into safe JSX while
 * keeping literal HTML/script strings strictly as escaped text nodes.
 */
export function MarkdownContent({ content }: MarkdownContentProps) {
  const normalized = content.replace(/\r\n?/g, "\n");
  const lines = normalized.split("\n");
  const blocks: ReactNode[] = [];
  let idx = 0;

  while (idx < lines.length) {
    const line = lines[idx]!;
    const trimmed = line.trim();

    if (!trimmed) {
      idx += 1;
      continue;
    }

    if (FENCE_RE.test(trimmed)) {
      const codeLines: string[] = [];
      idx += 1;
      while (idx < lines.length && !FENCE_RE.test(lines[idx]!.trim())) {
        codeLines.push(lines[idx]!);
        idx += 1;
      }
      if (idx < lines.length) {
        idx += 1;
      }
      blocks.push(
        <pre key={`code-${blocks.length}`} className="md-code-block">
          <code>{codeLines.join("\n")}</code>
        </pre>,
      );
      continue;
    }

    if (HR_RE.test(trimmed)) {
      blocks.push(<hr key={`hr-${blocks.length}`} className="md-divider" />);
      idx += 1;
      continue;
    }

    const headingMatch = HEADING_RE.exec(trimmed);
    if (headingMatch) {
      const level = headingMatch[1]!.length;
      const Tag = level === 1 ? "h3" : "h4";
      blocks.push(
        <Tag key={`h-${blocks.length}`} className="md-heading">
          {renderInline(headingMatch[2]!, `h-${blocks.length}`)}
        </Tag>,
      );
      idx += 1;
      continue;
    }

    const olMatch = OL_ITEM_RE.exec(line);
    const ulMatch = UL_ITEM_RE.exec(line);
    if (olMatch || ulMatch) {
      const baseIndent = (olMatch ?? ulMatch)![1]!.length;
      const { list, nextIndex } = parseListBlock(
        lines,
        idx,
        baseIndent,
        Boolean(olMatch),
      );
      blocks.push(renderListBlock(list, `list-${blocks.length}`));
      idx = nextIndex;
      continue;
    }

    if (trimmed.startsWith(">")) {
      const quoteLines: string[] = [];
      while (idx < lines.length && lines[idx]!.trim().startsWith(">")) {
        quoteLines.push(lines[idx]!.trim().replace(/^>\s?/, ""));
        idx += 1;
      }
      blocks.push(
        <blockquote key={`q-${blocks.length}`} className="md-quote">
          {quoteLines.map((ql, qi) => (
            <Fragment key={qi}>
              {qi > 0 ? <br /> : null}
              {renderInline(ql, `q-${blocks.length}-${qi}`)}
            </Fragment>
          ))}
        </blockquote>,
      );
      continue;
    }

    const paraLines: string[] = [];
    while (idx < lines.length) {
      const current = lines[idx]!;
      const curTrim = current.trim();
      if (
        !curTrim ||
        FENCE_RE.test(curTrim) ||
        HR_RE.test(curTrim) ||
        HEADING_RE.test(curTrim) ||
        OL_ITEM_RE.test(current) ||
        UL_ITEM_RE.test(current) ||
        curTrim.startsWith(">")
      ) {
        break;
      }
      paraLines.push(current);
      idx += 1;
    }

    blocks.push(
      <p key={`p-${blocks.length}`} className="md-paragraph">
        {paraLines.map((pl, pi) => (
          <Fragment key={pi}>
            {pi > 0 ? <br /> : null}
            {renderInline(pl, `p-${blocks.length}-${pi}`)}
          </Fragment>
        ))}
      </p>,
    );
  }

  return <div className="md-content">{blocks}</div>;
}
