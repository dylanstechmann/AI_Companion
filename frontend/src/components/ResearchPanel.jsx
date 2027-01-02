import { apiFetch, readErrorDetail } from '../api.js';
import useDialogFocus from '../hooks/useDialogFocus.js';
import { savePdf } from '../utils/chatPdf.js';
import { parseReport, reportFileName } from '../utils/reportMarkdown.js';
import { createSequentialPoller, mergeResearchPage } from '../utils/researchPolling.js';
import InlineMarkdown from './InlineMarkdown.jsx';
import { Fragment, useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  AlertCircle, ArrowLeft, CheckCircle, Clock, Download, FileSearch, Loader, RefreshCw, Trash2, X,
} from 'lucide-react';

const POLL_MS = 3000;
const PAGE_SIZE = 25;
const STATUS = {
  queued: { label: 'Waiting', style: 'queued', Icon: Clock },
  running: { label: 'Working', style: 'running', Icon: Loader },
  completed: { label: 'Ready', style: 'done', Icon: CheckCircle },
  failed: { label: 'Failed', style: 'failed', Icon: AlertCircle },
};

const isUnfinished = (job) => job.status === 'queued' || job.status === 'running';

async function request(path, options, fallback) {
  const res = await apiFetch(`/api/agent/research${path}`, options);
  if (!res.ok) throw new Error(await readErrorDetail(res, fallback));
  return res;
}

function formatDate(timestamp) {
  const date = new Date(timestamp);
  if (Number.isNaN(date.getTime())) return '';
  return date.toLocaleString([], { dateStyle: 'medium', timeStyle: 'short' });
}

function Block({ block }) {
  if (block.type === 'heading') {
    const Heading = `h${Math.min(block.level + 2, 6)}`; // The panel title is the h2.
    return <Heading><InlineMarkdown segments={block.line} /></Heading>;
  }
  if (block.type === 'list') {
    const List = block.ordered ? 'ol' : 'ul';
    return (
      <List start={block.ordered ? block.start : undefined} style={{ marginLeft: `${block.depth * 20}px` }}>
        {block.items.map((item, i) => <li key={i}><InlineMarkdown segments={item} /></li>)}
      </List>
    );
  }
  if (block.type === 'table') {
    const [head, ...rows] = block.rows;
    return (
      <div className="research-table scrollbar-custom" role="region" aria-label="Table" tabIndex={0}>
        <table>
          <thead>
            <tr>{head.map((cell, i) => <th key={i} scope="col"><InlineMarkdown segments={cell} /></th>)}</tr>
          </thead>
          <tbody>
            {rows.map((row, r) => (
              <tr key={r}>{row.map((cell, i) => <td key={i}><InlineMarkdown segments={cell} /></td>)}</tr>
            ))}
          </tbody>
        </table>
      </div>
    );
  }
  if (block.type === 'code') return <pre className="scrollbar-custom"><code>{block.text}</code></pre>;
  return (
    <p>
      {block.lines.map((line, i) => (
        <Fragment key={i}>{i > 0 && <br />}<InlineMarkdown segments={line} /></Fragment>
      ))}
    </p>
  );
}

/**
 * ResearchPanel — start deep research, follow its progress, and read the reports.
 * Jobs run on the server, so closing the panel does not stop them.
 */
export default function ResearchPanel({ onClose }) {
  const [jobs, setJobs] = useState(null);
  const [isLoadingJobs, setIsLoadingJobs] = useState(true);
  const [hasMore, setHasMore] = useState(false);
  const [cost, setCost] = useState(null);
  const [report, setReport] = useState(null);
  const [query, setQuery] = useState('');
  const [email, setEmail] = useState('');
  const [busy, setBusy] = useState(null);
  const [error, setError] = useState(null);
  const [loadError, setLoadError] = useState(null);
  const panelRef = useRef(null);
  const listHeadingRef = useRef(null);
  const reportBtnRefs = useRef(new Map());
  const deleteBtnRefs = useRef(new Map());
  const lastOpenedJobIdRef = useRef(null);
  const jobsRef = useRef(null);
  const pendingFocusRef = useRef(null);
  const listAbortRef = useRef(null);
  const actionAbortRef = useRef(null);
  const mountedRef = useRef(true);
  const expandedRef = useRef(false);
  const appendingRef = useRef(false);

  useDialogFocus(panelRef, true, onClose);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      listAbortRef.current?.abort();
      actionAbortRef.current?.abort();
    };
  }, []);

  const loadJobs = useCallback(async ({ mode = 'refresh', offset = 0, fromPoll = false, signal: externalSignal = null } = {}) => {
    if (fromPoll && appendingRef.current) return true;
    if (externalSignal?.aborted) return true;
    listAbortRef.current?.abort();
    const controller = new AbortController();
    listAbortRef.current = controller;
    const forwardAbort = () => controller.abort();
    externalSignal?.addEventListener('abort', forwardAbort, { once: true });
    if (mode === 'append') appendingRef.current = true;
    if (!fromPoll && mode === 'refresh') setIsLoadingJobs(true);

    try {
      const qs = `?limit=${PAGE_SIZE}&offset=${offset}`;
      const data = await (
        await request(qs, { signal: controller.signal }, 'Could not load your research')
      ).json();
      if (!mountedRef.current || listAbortRef.current !== controller || controller.signal.aborted) {
        return true;
      }
      if (mode === 'append') expandedRef.current = true;
      const merged = mergeResearchPage(jobsRef.current, data.jobs, {
        mode,
        pageSize: PAGE_SIZE,
        preserveOlder: expandedRef.current,
      });
      if (mode === 'refresh' && merged.length <= PAGE_SIZE) {
        expandedRef.current = false;
      }
      jobsRef.current = merged;
      setJobs(merged);
      setCost(data.cost_credits);
      if (mode === 'append' || !expandedRef.current) {
        setHasMore(Boolean(data.has_more));
      }
      setLoadError(null);
      return true;
    } catch (err) {
      if (err.name !== 'AbortError' && mountedRef.current && listAbortRef.current === controller) {
        setLoadError(err.message || 'Could not load your research.');
        return false;
      }
      return true;
    } finally {
      externalSignal?.removeEventListener('abort', forwardAbort);
      if (mode === 'append') appendingRef.current = false;
      if (listAbortRef.current === controller) {
        listAbortRef.current = null;
        if (mountedRef.current) setIsLoadingJobs(false);
      }
    }
  }, []);

  // Load once on open.
  useEffect(() => {
    loadJobs();
  }, [loadJobs]);

  // Keep polling strictly one request at a time while something is still being written.
  const hasUnfinished = Boolean(jobs?.some(isUnfinished));
  useEffect(() => {
    if (!hasUnfinished) return undefined;
    const poller = createSequentialPoller({
      run: (signal) => loadJobs({ fromPoll: true, signal }),
      intervalMs: POLL_MS,
      isHidden: () => document.hidden,
    });
    const onVisibility = () => {
      if (!document.hidden) poller.notifyVisible();
    };
    document.addEventListener('visibilitychange', onVisibility);
    poller.start({ immediate: false });
    return () => {
      document.removeEventListener('visibilitychange', onVisibility);
      poller.stop();
    };
  }, [hasUnfinished, loadJobs]);

  const runAction = async (name, action) => {
    if (busy) return;
    actionAbortRef.current?.abort();
    const controller = new AbortController();
    actionAbortRef.current = controller;
    setBusy(name);
    setError(null);
    try {
      await action(controller.signal);
    } catch (err) {
      if (err.name !== 'AbortError' && mountedRef.current) {
        setError(err.message || 'Something went wrong. Please try again.');
      }
    } finally {
      if (actionAbortRef.current === controller) {
        actionAbortRef.current = null;
      }
      if (mountedRef.current) {
        setBusy(null);
      }
    }
  };

  const startResearch = (event) => {
    event.preventDefault();
    if (!query.trim() || busy) return;
    runAction('start', async (signal) => {
      await request('', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ query: query.trim(), email: email.trim() || null }),
        signal,
      }, 'Could not start the research');
      if (signal.aborted || !mountedRef.current) return;
      setQuery('');
      await loadJobs({ mode: 'refresh', signal });
    });
  };

  const openReport = (job) => {
    if (busy) return;
    lastOpenedJobIdRef.current = job.job_id;
    runAction(`open:${job.job_id}`, async (signal) => {
      const res = await request(`/${job.job_id}`, { signal }, 'Could not open the report');
      const data = await res.json();
      if (!signal.aborted && mountedRef.current) {
        setReport(data);
      }
    });
  };

  const closeReport = () => {
    if (busy === 'download') return;
    pendingFocusRef.current = lastOpenedJobIdRef.current
      ? { jobId: lastOpenedJobIdRef.current }
      : { heading: true };
    setReport(null);
    setError(null);
  };

  const downloadPdf = () => {
    if (busy || !report) return;
    runAction('download', async (signal) => {
      const res = await request(`/${report.job_id}/pdf`, { signal }, 'Could not create the PDF');
      const blob = await res.blob();
      if (!signal.aborted && mountedRef.current) {
        savePdf(blob, reportFileName(report.query));
      }
    });
  };

  const deleteJob = (job) => {
    if (busy) return;
    if (!window.confirm('Delete this research and its report? This cannot be undone.')) return;
    const currentList = jobs || [];
    const removedIdx = currentList.findIndex((item) => item.job_id === job.job_id);
    const nextFocusJob =
      currentList[removedIdx + 1] || currentList[removedIdx - 1] || null;
    runAction(`delete:${job.job_id}`, async (signal) => {
      await request(`/${job.job_id}`, { method: 'DELETE', signal }, 'Could not delete the research');
      if (signal.aborted || !mountedRef.current) return;
      pendingFocusRef.current = nextFocusJob ? { jobId: nextFocusJob.job_id } : { heading: true };
      const filtered = (jobsRef.current || []).filter((item) => item.job_id !== job.job_id);
      jobsRef.current = filtered;
      setJobs(filtered);
      await loadJobs({ mode: 'refresh', signal });
    });
  };

  const loadOlder = () => {
    if (busy || !hasMore) return;
    runAction('more', async (signal) => {
      await loadJobs({ mode: 'append', offset: jobs?.length || 0, signal });
    });
  };

  // Apply deferred keyboard focus only once the list is mounted and action buttons are re-enabled.
  useEffect(() => {
    if (report || busy !== null || !pendingFocusRef.current) return;
    const target = pendingFocusRef.current;
    pendingFocusRef.current = null;
    const btn = target.jobId
      ? reportBtnRefs.current.get(target.jobId) || deleteBtnRefs.current.get(target.jobId)
      : null;
    if (btn && !btn.disabled && typeof btn.focus === 'function') {
      btn.focus();
    } else {
      listHeadingRef.current?.focus();
    }
  }, [report, busy, jobs]);

  const parsedBlocks = useMemo(
    () => (report ? parseReport(report.report) : []),
    [report],
  );

  const message = error || loadError;

  return (
    <div
      ref={panelRef}
      tabIndex={-1}
      className="agent-panel research-panel animate-slide-in-right"
      role="dialog"
      aria-modal="true"
      aria-labelledby="research-panel-title"
    >
      <div className="agent-panel-header">
        <h2 id="research-panel-title" className="settings-title">Deep Research</h2>
        <button type="button" onClick={onClose} className="icon-btn" title="Close" aria-label="Close Deep Research">
          <X size={20} />
        </button>
      </div>

      {message && (
        <div className="error-banner" role="alert">
          <span>{message}</span>
          {loadError && !error && (
            <button
              type="button"
              className="btn btn-ghost error-banner-retry"
              onClick={() => loadJobs({ mode: 'refresh' })}
              disabled={isLoadingJobs}
            >
              <RefreshCw size={14} className={isLoadingJobs ? 'spin' : undefined} aria-hidden="true" /> Retry
            </button>
          )}
          <button
            type="button"
            className="error-banner-close"
            onClick={() => { setError(null); setLoadError(null); }}
            aria-label="Dismiss error"
          >
            <X size={16} />
          </button>
        </div>
      )}

      {report ? (
        <div key="report" className="settings-body scrollbar-custom">
          <div className="research-actions">
            <button
              type="button"
              className="btn btn-ghost"
              onClick={closeReport}
              disabled={busy === 'download'}
              autoFocus
            >
              <ArrowLeft size={16} aria-hidden="true" /> All research
            </button>
            <button type="button" className="btn btn-ghost" onClick={downloadPdf} disabled={busy !== null}>
              {busy === 'download' ? <Loader size={16} className="spin" aria-hidden="true" /> : <Download size={16} aria-hidden="true" />}
              Download PDF
            </button>
          </div>
          <section className="settings-section">
            <h3 className="settings-section-title">Your question</h3>
            <p className="research-question">{report.query}</p>
          </section>
          <article className="research-report">
            {parsedBlocks.map((block, i) => <Block key={i} block={block} />)}
          </article>
        </div>
      ) : (
        <div key="list" className="settings-body scrollbar-custom">
          <form className="settings-section" onSubmit={startResearch}>
            <div className="settings-field">
              <label htmlFor="research-query-input" className="settings-field-label">What do you want to know?</label>
              <textarea
                id="research-query-input"
                className="settings-textarea"
                placeholder="Ask a question that needs several sources"
                value={query}
                onChange={(e) => setQuery(e.target.value)}
                maxLength={4000}
                rows={3}
                style={{ minHeight: '80px' }}
              />
            </div>
            <div className="settings-field">
              <label htmlFor="research-email-input" className="settings-field-label">Email the PDF to (optional)</label>
              <input
                id="research-email-input"
                className="settings-input"
                type="email"
                autoComplete="email"
                placeholder="you@example.com"
                value={email}
                onChange={(e) => setEmail(e.target.value)}
                maxLength={320}
              />
              <p className="settings-hint">Requires SMTP configured on the server.</p>
            </div>
            <button type="submit" className="settings-save-btn" disabled={busy !== null || !query.trim()}>
              {busy === 'start' ? <Loader size={16} className="spin" aria-hidden="true" /> : <FileSearch size={16} aria-hidden="true" />}
              Start Research
            </button>
            <p className="settings-hint">
              {cost !== null && `Costs ${cost} credits, returned if it fails. `}
              It keeps running if you close this panel.
            </p>
          </form>

          <section className="settings-section">
            <h3 ref={listHeadingRef} tabIndex={-1} className="settings-section-title">Your research</h3>
            {isLoadingJobs && jobs === null && !loadError && (
              <p className="settings-hint" role="status">Loading…</p>
            )}
            {jobs === null && (loadError || !isLoadingJobs) && (
              <div className="research-empty-retry">
                <p className="settings-hint" role="status">
                  {isLoadingJobs ? 'Retrying…' : 'Could not load your research history.'}
                </p>
                <button
                  type="button"
                  className="btn btn-ghost"
                  onClick={() => loadJobs({ mode: 'refresh' })}
                  disabled={isLoadingJobs}
                >
                  <RefreshCw size={14} className={isLoadingJobs ? 'spin' : undefined} aria-hidden="true" />
                  {isLoadingJobs ? 'Retrying…' : 'Retry'}
                </button>
              </div>
            )}
            {jobs?.length === 0 && (
              <p className="settings-hint">Nothing yet. Reports are kept here once they are ready.</p>
            )}
            <p className="sr-only" role="status">
              {hasUnfinished ? 'Research in progress.' : jobs?.length > 0 && 'No research in progress.'}
            </p>
            <ul className="agent-plan">
              {jobs?.map((job) => {
                const { label, style, Icon } = STATUS[job.status];
                const isOpening = busy === `open:${job.job_id}`;
                const isDeleting = busy === `delete:${job.job_id}`;
                return (
                  <li key={job.job_id} className={`agent-task-card status-${style}`}>
                    <div className="agent-task-header">
                      <span className="agent-task-name">
                        <Icon size={14} className={job.status === 'running' ? 'spin' : undefined} aria-hidden="true" />
                        <span className="research-question">{job.query}</span>
                      </span>
                      <span className={`agent-task-status status-${style}`}>{label}</span>
                    </div>
                    {job.error && <p className="settings-hint">{job.error} Your credits were returned.</p>}
                    {job.email_sent !== null && (
                      <p className="settings-hint">{job.email_sent ? 'Email sent.' : 'The email could not be sent.'}</p>
                    )}
                    <div className="research-actions">
                      <span className="settings-hint">{formatDate(job.created_at)}</span>
                      {job.status === 'completed' && (
                        <button
                          ref={(el) => {
                            if (el) reportBtnRefs.current.set(job.job_id, el);
                            else reportBtnRefs.current.delete(job.job_id);
                          }}
                          type="button"
                          className="btn btn-ghost"
                          onClick={() => openReport(job)}
                          disabled={busy !== null}
                        >
                          {isOpening && <Loader size={14} className="spin" aria-hidden="true" />}
                          {isOpening ? 'Opening…' : 'Read report'}
                        </button>
                      )}
                      {!isUnfinished(job) && (
                        <button
                          ref={(el) => {
                            if (el) deleteBtnRefs.current.set(job.job_id, el);
                            else deleteBtnRefs.current.delete(job.job_id);
                          }}
                          type="button"
                          className="skill-delete-btn"
                          onClick={() => deleteJob(job)}
                          disabled={busy !== null}
                          title="Delete"
                          aria-label={isDeleting ? 'Deleting research…' : `Delete research: ${job.query.slice(0, 80)}`}
                        >
                          {isDeleting ? <Loader size={14} className="spin" aria-hidden="true" /> : <Trash2 size={14} aria-hidden="true" />}
                        </button>
                      )}
                    </div>
                  </li>
                );
              })}
            </ul>
            {hasMore && (
              <div className="research-load-more">
                <button
                  type="button"
                  className="btn btn-ghost"
                  onClick={loadOlder}
                  disabled={busy !== null}
                >
                  {busy === 'more' && <Loader size={14} className="spin" aria-hidden="true" />}
                  {busy === 'more' ? 'Loading…' : 'Load older research'}
                </button>
              </div>
            )}
          </section>
        </div>
      )}
    </div>
  );
}
