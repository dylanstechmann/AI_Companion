import { Fragment } from 'react';

/**
 * Shared pure-React inline Markdown renderer for both ChatArea and ResearchPanel.
 * Renders only safe React elements (never HTML strings).
 */
export default function InlineMarkdown({ segments }) {
  if (!Array.isArray(segments) || segments.length === 0) return null;
  return segments.map((seg, idx) => {
    if (seg.type === 'bold') {
      return (
        <strong key={idx}>
          {Array.isArray(seg.children) ? (
            <InlineMarkdown segments={seg.children} />
          ) : (
            seg.value
          )}
        </strong>
      );
    }
    if (seg.type === 'italic') {
      return <em key={idx}>{seg.value}</em>;
    }
    if (seg.type === 'code') {
      return <code key={idx}>{seg.value}</code>;
    }
    if (seg.type === 'link') {
      return (
        <a key={idx} href={seg.href} target="_blank" rel="noopener noreferrer">
          {seg.value}
        </a>
      );
    }
    return <Fragment key={idx}>{seg.value}</Fragment>;
  });
}
