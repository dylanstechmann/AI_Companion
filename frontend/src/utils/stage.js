/**
 * Stage Mode helpers: the saved preference, and what the caption card shows.
 *
 * Kept free of React so the caption rules can be unit-tested in Node.
 */
import { parseChatPdfIds } from './chatPdf.js';

const STAGE_MODE_KEY = 'stage_mode';

/** Read the saved preference. Stage Mode is off by default and when storage is blocked. */
export function loadStageMode() {
  try {
    return localStorage.getItem(STAGE_MODE_KEY) === 'true';
  } catch {
    return false;
  }
}

/** Remember the preference for the next visit, when the browser allows it. */
export function saveStageMode(enabled) {
  try {
    localStorage.setItem(STAGE_MODE_KEY, String(Boolean(enabled)));
  } catch {
    // localStorage may be disabled in private browsing
  }
}

/**
 * Describe the caption card.
 *
 * A reply is shown only while it is the newest message. Otherwise a question that was
 * stopped before its answer would sit above an older, unrelated reply.
 */
export function getStageCaption({
  messages = [],
  isStreaming = false,
  streamingText = '',
  greeting = '',
} = {}) {
  let userEcho = '';
  for (let i = messages.length - 1; i >= 0; i -= 1) {
    if (messages[i].role === 'user') {
      userEcho = messages[i].content?.trim() || (messages[i].image_url ? 'Sent an image' : '');
      break;
    }
  }

  const caption = { userEcho, text: '', pdfIds: [], unanswered: false, interrupted: false };
  if (isStreaming) return { ...caption, text: streamingText };
  if (messages.length === 0) return { ...caption, text: greeting };

  const newest = messages[messages.length - 1];
  if (newest.role !== 'assistant') return { ...caption, unanswered: true };
  return {
    ...caption,
    text: newest.content || '',
    pdfIds: parseChatPdfIds(newest.pdf_ids),
    interrupted: Boolean(newest.interrupted),
  };
}
