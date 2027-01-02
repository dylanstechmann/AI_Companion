import { apiFetch, readErrorDetail } from '../api.js';
import useDialogFocus from '../hooks/useDialogFocus.js';
import { useState, useCallback, useEffect, useRef } from 'react';
import { X, Camera, Navigation, Globe, Loader } from 'lucide-react';

/**
 * BrowserView — Browser automation display.
 * Lets the user watch and interact with the AI's browser sessions.
 */
export default function BrowserView({ isOpen, onClose }) {
  const [url, setUrl] = useState('');
  const [screenshot, setScreenshot] = useState(null);
  const [pageContent, setPageContent] = useState(null);
  const [isLoading, setIsLoading] = useState(false);
  const [error, setError] = useState(null);
  const abortRef = useRef(null);
  const panelRef = useRef(null);

  useDialogFocus(panelRef, isOpen, onClose);

  useEffect(() => {
    if (!isOpen && abortRef.current) {
      abortRef.current.abort();
      abortRef.current = null;
    }
    return () => {
      if (abortRef.current) {
        abortRef.current.abort();
        abortRef.current = null;
      }
    };
  }, [isOpen]);

  const navigate = useCallback(async () => {
    if (!url.trim() || isLoading) return;
    setIsLoading(true);
    setError(null);
    setScreenshot(null);
    setPageContent(null);

    if (abortRef.current) abortRef.current.abort();
    const controller = new AbortController();
    abortRef.current = controller;

    try {
      const res = await apiFetch('/api/browser/navigate', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ url }),
        signal: controller.signal,
      });

      if (!res.ok) {
        throw new Error(await readErrorDetail(res, `Navigation failed (${res.status})`));
      }

      const data = await res.json();
      if (data?.error) {
        setError(String(data.error));
        return;
      }
      setPageContent(data);
    } catch (err) {
      if (err.name !== 'AbortError') {
        setError(err.message || 'Navigation failed.');
      }
    } finally {
      setIsLoading(false);
      if (abortRef.current === controller) abortRef.current = null;
    }
  }, [url, isLoading]);

  const takeScreenshot = useCallback(async () => {
    if (isLoading) return;
    setIsLoading(true);
    setError(null);

    if (abortRef.current) abortRef.current.abort();
    const controller = new AbortController();
    abortRef.current = controller;

    try {
      const res = await apiFetch('/api/browser/screenshot', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(url.trim() ? { url } : {}),
        signal: controller.signal,
      });

      if (!res.ok) {
        throw new Error(await readErrorDetail(res, `Screenshot failed (${res.status})`));
      }

      const data = await res.json();
      if (data?.error) {
        setError(String(data.error));
        return;
      }
      if (data.screenshot) {
        setScreenshot(`data:${data.mime_type || 'image/png'};base64,${data.screenshot}`);
      }
    } catch (err) {
      if (err.name !== 'AbortError') {
        setError(err.message || 'Screenshot failed.');
      }
    } finally {
      setIsLoading(false);
      if (abortRef.current === controller) abortRef.current = null;
    }
  }, [url, isLoading]);

  if (!isOpen) return null;

  return (
    <div
      ref={panelRef}
      tabIndex={-1}
      className="browser-view animate-slide-in-right"
      role="dialog"
      aria-modal="true"
      aria-labelledby="browser-view-title"
    >
      <div className="browser-view-header">
        <h2 id="browser-view-title" className="settings-title">Browser</h2>
        <button type="button" onClick={onClose} className="icon-btn" title="Close" aria-label="Close Browser">
          <X size={20} />
        </button>
      </div>

      {error && (
        <div className="error-banner" role="alert">
          <span>{error}</span>
          <button
            type="button"
            className="error-banner-close"
            onClick={() => setError(null)}
            aria-label="Dismiss error"
          >
            <X size={16} />
          </button>
        </div>
      )}

      <div className="settings-body scrollbar-custom">
        <div className="browser-url-bar">
          <Globe size={16} className="browser-url-icon" aria-hidden="true" />
          <input
            id="browser-url-input"
            type="text"
            className="browser-url-input"
            aria-label="Browser URL"
            placeholder="https://example.com"
            value={url}
            onChange={(e) => setUrl(e.target.value)}
            onKeyDown={(e) => e.key === 'Enter' && navigate()}
          />
          <button
            type="button"
            className="browser-action-btn"
            onClick={navigate}
            disabled={isLoading || !url.trim()}
            title="Navigate"
          >
            <Navigation size={14} /> Go
          </button>
          <button
            type="button"
            className="browser-action-btn"
            onClick={takeScreenshot}
            disabled={isLoading}
            title="Screenshot"
          >
            <Camera size={14} /> Shot
          </button>
        </div>

        {isLoading && (
          <div className="browser-loading" role="status" aria-live="polite">
            <Loader size={24} className="spin" />
            <p>Loading...</p>
          </div>
        )}

        {screenshot && (
          <div className="browser-screenshot">
            <img src={screenshot} alt="Browser screenshot" />
          </div>
        )}

        {pageContent && (
          <div className="settings-section">
            <h3 className="settings-section-title">Page Content</h3>
            <div className="agent-task-output scrollbar-custom" style={{ maxHeight: '400px' }}>
              <strong>{pageContent.title}</strong>
              <br />
              <span style={{ color: 'var(--text-muted)', fontSize: '0.75rem' }}>{pageContent.url}</span>
              <br /><br />
              <div style={{ whiteSpace: 'pre-wrap' }}>
                {pageContent.text_content?.slice(0, 3000)}
              </div>
            </div>
          </div>
        )}

        {!isLoading && !error && !screenshot && !pageContent && (
          <div className="settings-hint" style={{ textAlign: 'center', padding: '40px 16px' }}>
            Enter a URL above to navigate and take screenshots.
            The AI can also control the browser through its tool-calling system.
          </div>
        )}
      </div>
    </div>
  );
}
