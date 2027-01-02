import { apiFetch, readErrorDetail } from '../api.js';

const isPdfId = (id) => typeof id === 'string' && id.length === 32 && /^[0-9a-f]+$/.test(id);

/** Accept only opaque attachment IDs, not model text, paths, or URLs. */
export function parseChatPdfIds(value) {
  return Array.isArray(value) ? [...new Set(value.filter(isPdfId))] : [];
}

/** Turn the base64 PDFs in an agent event into files, skipping anything that is not a PDF. */
export function decodePdfs(values) {
  if (!Array.isArray(values)) return [];
  return values.flatMap((value) => {
    try {
      const body = atob(value);
      if (!body.startsWith('%PDF-')) return [];
      const len = body.length;
      const bytes = new Uint8Array(len);
      for (let i = 0; i < len; i += 1) {
        bytes[i] = body.charCodeAt(i);
      }
      return [new Blob([bytes], { type: 'application/pdf' })];
    } catch {
      return [];
    }
  });
}

export function savePdf(pdf, fileName) {
  const url = URL.createObjectURL(pdf);
  try {
    const link = document.createElement('a');
    link.href = url;
    link.download = fileName;
    link.click();
  } finally {
    // Let the browser start the download before releasing the blob.
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }
}

export async function fetchChatPdf(pdfId, signal) {
  if (!isPdfId(pdfId)) throw new Error('Invalid PDF attachment.');
  const res = await apiFetch(`/api/chat/pdfs/${pdfId}`, { signal, redirect: 'error' });
  if (!res.ok) throw new Error(await readErrorDetail(res, 'Could not download the PDF'));
  const type = (res.headers.get('content-type') || '').split(';')[0].trim().toLowerCase();
  if (type !== 'application/pdf') throw new Error('The server did not return a PDF.');
  return res.blob();
}
