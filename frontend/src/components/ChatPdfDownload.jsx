import { useEffect, useRef, useState } from 'react';
import { Download, Loader } from 'lucide-react';
import { fetchChatPdf, savePdf } from '../utils/chatPdf.js';

export default function ChatPdfDownload({ pdfId, label }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const request = useRef(null);

  useEffect(() => () => request.current?.abort(), []);

  const download = async () => {
    if (request.current) return;
    const controller = new AbortController();
    request.current = controller;
    setBusy(true);
    setError('');
    try {
      const pdf = await fetchChatPdf(pdfId, controller.signal);
      if (controller.signal.aborted) return;
      savePdf(pdf, `companion-${pdfId.slice(0, 8)}.pdf`);
    } catch (err) {
      if (!controller.signal.aborted) setError(err.message || 'Could not download the PDF.');
    } finally {
      request.current = null;
      if (!controller.signal.aborted) setBusy(false);
    }
  };

  return (
    <div>
      <button type="button" className="btn btn-ghost chat-pdf-button" onClick={download} disabled={busy}>
        {busy ? <Loader size={16} className="spin" aria-hidden="true" /> : <Download size={16} aria-hidden="true" />}
        {busy ? 'Preparing download…' : label}
      </button>
      {error && <div className="chat-pdf-error" role="alert">{error}</div>}
    </div>
  );
}
