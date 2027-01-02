import useDialogFocus from '../hooks/useDialogFocus.js';
import useSSE from '../hooks/useSSE.js';
import { decodePdfs, savePdf } from '../utils/chatPdf.js';
import { useState, useRef, useCallback, useEffect } from 'react';
import { X, Play, Square, CheckCircle, AlertCircle, Loader, Clock, Download } from 'lucide-react';

/**
 * AgentPanel — Multi-agent orchestration UI.
 * Shows the orchestrator's plan as a visual task list with live progress.
 */
export default function AgentPanel({ isOpen, onClose, onRunningChange }) {
  const [query, setQuery] = useState('');
  const [tasks, setTasks] = useState([]);
  const [taskOutputs, setTaskOutputs] = useState({});
  const [finalResult, setFinalResult] = useState('');
  const [pdfs, setPdfs] = useState([]);
  const [error, setError] = useState(null);
  const [statusNotice, setStatusNotice] = useState(null);
  const panelRef = useRef(null);
  const startBtnRef = useRef(null);
  const cancelBtnRef = useRef(null);
  const isRunningRef = useRef(false);
  const prevRunningRef = useRef(false);

  const { startStream, isStreaming: isRunning, close: closeStream, clearError } = useSSE();

  useEffect(() => {
    const wasRunning = prevRunningRef.current;
    prevRunningRef.current = isRunning;
    isRunningRef.current = isRunning;
    onRunningChange?.(isRunning);
    if (wasRunning !== isRunning && (!document.activeElement || document.activeElement === document.body)) {
      (isRunning ? cancelBtnRef : startBtnRef).current?.focus();
    }
  }, [isRunning, onRunningChange]);

  useEffect(() => () => {
    onRunningChange?.(false);
  }, [onRunningChange]);

  useDialogFocus(panelRef, isOpen, onClose);

  const markUnfinishedFailed = useCallback((reason) => {
    setTasks((prev) =>
      prev.map((t) =>
        t.status === 'running' || t.status === 'queued'
          ? { ...t, status: 'failed', error: reason }
          : t
      )
    );
  }, []);

  const cancelOrchestration = useCallback(() => {
    const hadActive = isRunningRef.current;
    closeStream();
    if (hadActive) {
      markUnfinishedFailed('Cancelled');
      setStatusNotice('Orchestration cancelled.');
    }
  }, [closeStream, markUnfinishedFailed]);

  const runOrchestration = useCallback(() => {
    if (!query.trim() || isRunning) return;
    setError(null);
    setStatusNotice(null);
    clearError();
    setTasks([]);
    setTaskOutputs({});
    setFinalResult('');
    setPdfs([]);

    startStream(
      '/api/agents/orchestrate',
      { query },
      (event) => {
        if (event.type === 'plan') {
          const plannedTasks = (event.tasks || []).map((t) => ({
            ...t,
            status: 'queued',
            output: '',
          }));
          setTasks(plannedTasks);
        } else if (event.type === 'task_started') {
          setTasks((prev) =>
            prev.map((t) => (t.id === event.task_id ? { ...t, status: 'running' } : t))
          );
        } else if (event.type === 'task_output') {
          setTaskOutputs((prev) => ({
            ...prev,
            [event.task_id]: (prev[event.task_id] || '') + (event.text || ''),
          }));
        } else if (event.type === 'task_completed') {
          setTasks((prev) =>
            prev.map((t) =>
              t.id === event.task_id ? { ...t, status: 'done', result: event.result } : t
            )
          );
          const newPdfs = decodePdfs(event.pdfs);
          if (newPdfs.length > 0) setPdfs((prev) => [...prev, ...newPdfs]);
        } else if (event.type === 'task_failed') {
          setTasks((prev) =>
            prev.map((t) =>
              t.id === event.task_id
                ? { ...t, status: 'failed', error: event.error || 'Task failed' }
                : t
            )
          );
          if (event.error) setError(String(event.error));
        } else if (event.type === 'final_result') {
          setFinalResult(event.text || '');
        } else if (event.type === 'error' || event.error) {
          const msg = String(event.error || 'Orchestration failed.');
          setError(msg);
          markUnfinishedFailed(msg);
        }
      },
      undefined,
      {
        mode: 'json',
        errorFallback: 'Orchestration failed',
        onError: (msg) => {
          setError(msg);
          markUnfinishedFailed(msg);
        },
      }
    );
  }, [query, isRunning, clearError, startStream, markUnfinishedFailed]);

  if (!isOpen) return null;

  const totalTasks = tasks.length;
  const completedTasks = tasks.filter((t) => t.status === 'done' || t.status === 'failed').length;
  const progressPct = totalTasks > 0 ? (completedTasks / totalTasks) * 100 : 0;

  return (
    <div
      ref={panelRef}
      tabIndex={-1}
      className="agent-panel animate-slide-in-right"
      role="dialog"
      aria-modal="true"
      aria-labelledby="agent-panel-title"
    >
      <div className="agent-panel-header">
        <h2 id="agent-panel-title" className="settings-title">Agent Orchestrator</h2>
        <button type="button" onClick={onClose} className="icon-btn" title="Close" aria-label="Close Agent Orchestrator">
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
        <section className="settings-section">
          <label htmlFor="agent-query-input" className="settings-section-title">Task Request</label>
          <div className="settings-field">
            <textarea
              id="agent-query-input"
              className="settings-textarea"
              placeholder="Describe a complex task for the AI agents to work on..."
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              rows={3}
              style={{ minHeight: '80px', resize: 'vertical' }}
            />
          </div>
          <div className="agent-controls">
            {!isRunning ? (
              <button
                ref={startBtnRef}
                type="button"
                className="settings-save-btn"
                onClick={runOrchestration}
                disabled={!query.trim()}
              >
                <Play size={16} aria-hidden="true" /> Start Orchestration
              </button>
            ) : (
              <button
                ref={cancelBtnRef}
                type="button"
                className="stop-btn"
                onClick={cancelOrchestration}
              >
                <Square size={16} aria-hidden="true" /> Cancel
              </button>
            )}
          </div>
          <p className="settings-hint">
            Uses 2.2 credits once at least one task finishes (returned on failure). Autonomous code execution requires SANDBOX_ALLOW_LLM_TOOL=true.
          </p>
          <p className="settings-hint">
            Closing this panel keeps a running orchestration going, and its results remain available when you reopen it.
          </p>
        </section>

        {isRunning && totalTasks === 0 && (
          <div className="browser-loading" role="status" aria-live="polite">
            <Loader size={16} className="spin" />
            <span>Planning tasks…</span>
          </div>
        )}

        {statusNotice && !isRunning && (
          <div className="settings-notice" role="status" aria-live="polite">
            {statusNotice}
          </div>
        )}

        {totalTasks > 0 && (
          <div
            className="agent-progress-bar"
            role="progressbar"
            aria-label="Orchestration task progress"
            aria-valuenow={completedTasks}
            aria-valuemin={0}
            aria-valuemax={totalTasks}
          >
            <div className="agent-progress-fill" style={{ width: `${progressPct}%` }} />
            <span className="agent-progress-text">{completedTasks}/{totalTasks} tasks</span>
          </div>
        )}

        {tasks.length > 0 && (
          <section className="settings-section">
            <h3 className="settings-section-title">Execution Plan</h3>
            <div className="agent-plan">
              {tasks.map((task) => (
                <div key={task.id} className={`agent-task-card status-${task.status}`}>
                  <div className="agent-task-header">
                    <span className="agent-task-name">
                      {task.status === 'running' && <Loader size={12} className="spin" />}
                      {task.status === 'done' && <CheckCircle size={12} />}
                      {task.status === 'failed' && <AlertCircle size={12} />}
                      {task.status === 'queued' && <Clock size={12} />}
                      <span>{task.agent} — {task.description}</span>
                    </span>
                    <span className={`agent-task-status status-${task.status}`}>{task.status}</span>
                  </div>
                  {taskOutputs[task.id] && (
                    <div className="agent-task-output scrollbar-custom">
                      {taskOutputs[task.id].slice(-500)}
                    </div>
                  )}
                  {task.error && task.status === 'failed' && (
                    <div className="agent-task-output scrollbar-custom">
                      {task.error}
                    </div>
                  )}
                  {task.result && task.status === 'done' && !taskOutputs[task.id] && (
                    <div className="agent-task-output scrollbar-custom">
                      {typeof task.result === 'string' ? task.result.slice(0, 500) : JSON.stringify(task.result).slice(0, 500)}
                    </div>
                  )}
                </div>
              ))}
            </div>
          </section>
        )}

        {pdfs.length > 0 && (
          <section className="settings-section">
            <h3 className="settings-section-title">Documents</h3>
            <div className="chat-pdf-attachments">
              {pdfs.map((pdf, index) => (
                <button
                  key={index}
                  type="button"
                  className="btn btn-ghost chat-pdf-button"
                  onClick={() => savePdf(pdf, `companion-document-${index + 1}.pdf`)}
                >
                  <Download size={16} aria-hidden="true" />
                  {pdfs.length === 1 ? 'Download PDF' : `Download PDF ${index + 1}`}
                </button>
              ))}
            </div>
            <p className="settings-hint">Not stored server-side; files are only in memory for this page. Download before starting another task or leaving or reloading the page.</p>
          </section>
        )}

        {finalResult && (
          <section className="settings-section">
            <h3 className="settings-section-title">Final Result</h3>
            <div className="agent-final-result">
              {finalResult}
            </div>
          </section>
        )}
      </div>
    </div>
  );
}
