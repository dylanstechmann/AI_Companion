/**
 * Turn a research report's Markdown into plain data for React to render.
 *
 * Reports quote pages from the open web, so nothing here becomes HTML: text
 * stays text, and only http(s) addresses turn into links.
 */

export const WEB_URL = String.raw`https?:\/\/(?:[^\s()<>\[\]]|\([^\s()<>]*\))+`;
const INLINE_WITH_ITALIC = new RegExp(
  [
    String.raw`\*\*(?<bold>.+?)\*\*`,
    String.raw`\*(?<italic>[^\s*](?:[^*]*[^\s*])?)\*`,
    '`(?<code>[^`]+)`',
    String.raw`!?\[(?<label>[^\[\]]+)\]\((?<href>${WEB_URL})\)`,
    `(?<url>${WEB_URL})`,
  ].join('|'),
  'g'
);
const INLINE_NO_ITALIC = new RegExp(
  [
    String.raw`\*\*(?<bold>[^*]+)\*\*`,
    '`(?<code>[^`]+)`',
    String.raw`!?\[(?<label>[^\[\]]+)\]\((?<href>${WEB_URL})\)`,
    `(?<url>${WEB_URL})`,
  ].join('|'),
  'g'
);
const TRAILING_URL_PUNCTUATION = /[.,;:!?'"*。，、！？；：]+$/;
const HEADING = /^(#{1,6})\s+(.+)$/;
const LIST_ITEM = /^(\s*)(?:[-*•+]|(\d+)[.)])\s+(.+)$/;
const RULE = /^([-*_])(?:\s*\1){2,}$/;
const TABLE_DIVIDER = /^:?-+:?$/;

function trimTrailingHeadingHashes(raw) {
  let end = raw.length;
  while (end > 0 && raw[end - 1] === '#') end -= 1;
  while (end > 0 && /\s/.test(raw[end - 1])) end -= 1;
  return end > 0 ? raw.slice(0, end) : raw;
}

/** Split one line into text, bold, optional italic, code, and link segments. */
export function parseInline(text, { italic = true, preserveBoldValue = false } = {}) {
  if (!text) return [];
  const pattern = italic ? INLINE_WITH_ITALIC : INLINE_NO_ITALIC;
  const segments = [];
  let position = 0;
  const addText = (end) => {
    if (end > position) segments.push({ type: 'text', value: text.slice(position, end) });
  };

  for (const match of text.matchAll(pattern)) {
    const { bold, italic: italicText, code, label, href, url } = match.groups;
    addText(match.index);
    position = match.index + match[0].length;
    if (bold) {
      const children = parseInline(bold, { italic, preserveBoldValue });
      if (preserveBoldValue) {
        const hasRichChild = children.some((child) => child.type !== 'text');
        segments.push({ type: 'bold', value: bold, ...(hasRichChild && { children }) });
      } else {
        segments.push({ type: 'bold', children });
      }
    } else if (italicText) {
      segments.push({ type: 'italic', value: italicText });
    } else if (code) {
      segments.push({ type: 'code', value: code });
    } else {
      const address = href || url.replace(TRAILING_URL_PUNCTUATION, '');
      segments.push({ type: 'link', href: address, value: (label || address).replaceAll('**', '') });
      if (url) position = match.index + address.length; // Punctuation after a bare address is text.
    }
  }
  addText(text.length);
  return segments;
}

/**
 * Split a report into blocks:
 * heading {level, line}, list {ordered, start, depth, items}, table {rows},
 * code {text}, and paragraph {lines}.
 */
export function parseReport(text) {
  const blocks = [];
  let previous = null; // The block the next line may continue; null after a blank line.
  let inCode = false;

  const add = (block) => {
    blocks.push(block);
    previous = block;
  };

  for (const line of String(text ?? '').split(/\r?\n/)) {
    const stripped = line.trim();
    if (stripped.startsWith('```')) {
      inCode = !inCode;
      if (inCode) add({ type: 'code', text: '' });
      else previous = null;
      continue;
    }
    if (inCode) {
      previous.text += previous.text ? `\n${line}` : line;
      continue;
    }

    const heading = HEADING.exec(stripped);
    const item = LIST_ITEM.exec(line);
    if (!stripped || RULE.test(stripped)) {
      previous = null;
    } else if (heading) {
      add({
        type: 'heading',
        level: heading[1].length,
        line: parseInline(trimTrailingHeadingHashes(heading[2])),
      });
    } else if (item) {
      const depth = Math.min(Math.floor(item[1].replaceAll('\t', '    ').length / 2), 4);
      const ordered = Boolean(item[2]);
      if (previous?.type !== 'list' || previous.ordered !== ordered || previous.depth !== depth) {
        add({ type: 'list', ordered, start: Number(item[2] || 1), depth, items: [] });
      }
      previous.items.push(parseInline(item[3]));
    } else if (/^\|.+\|$/.test(stripped)) {
      const cells = stripped.slice(1, -1).split('|').map((cell) => cell.trim());
      if (previous?.type !== 'table') add({ type: 'table', rows: [cells.map(parseInline)] });
      else if (!cells.every((cell) => TABLE_DIVIDER.test(cell))) previous.rows.push(cells.map(parseInline));
    } else {
      if (previous?.type !== 'paragraph') add({ type: 'paragraph', lines: [] });
      previous.lines.push(parseInline(stripped));
    }
  }
  return blocks;
}

/** Name a downloaded report after its question, e.g. "history-of-tea.pdf". */
export function reportFileName(query) {
  const slug = String(query ?? '')
    .toLowerCase()
    .replace(/[^\p{L}\p{N}]+/gu, '-')
    .slice(0, 60)
    .replace(/^-+|-+$/g, '');
  return `${slug || 'research-report'}.pdf`;
}
