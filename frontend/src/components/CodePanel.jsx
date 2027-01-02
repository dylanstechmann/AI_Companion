import useSSE from '../hooks/useSSE.js';
import {
  classifyCodeStreamEvent,
  getCodeExecutionAnnouncement,
  getCodeLanguageLabel,
} from '../utils/codePanel.js';
import { useState, useRef, useCallback, useEffect } from 'react';
import { Play, Square, Copy, Check, ChevronDown, ChevronUp, Terminal } from 'lucide-react';

const MAX_OUTPUT_LINES = 500;

/**
 * CodePanel — Terminal-style panel for live code execution output.
 * Connects to POST /api/code/execute/stream and displays output in real-time.
 */
export default function CodePanel({ language = 'python', code, autoRun = false }) {
  const [output, setOutput] = useState([]);
  const [isExpanded, setIsExpanded] = useState(true);
  const [exitCode, setExitCode] = useState(null);
  const [executionTime, setExecutionTime] = useState(null);
  const [executionOutcome, setExecutionOutcome] = useState(null);
  const [copied, setCopied] = useState(false);

  const bodyRef = useRef(null);
  const runBtnRef = useRef(null);
  const stopBtnRef = useRef(null);
  const prevRunningRef = useRef(false);
  const copyTimerRef = useRef(null);
  const pendingLinesRef = useRef([]);
  const flushRafRef = useRef(null);

  const { startStream, isStreaming: isRunning, close: closeStream } = useSSE();

  // Preserve keyboard focus when the active Run/Stop button swaps out.
  useEffect(() => {
    const wasRunning = prevRunningRef.current;
    prevRunningRef.current = isRunning;
    if (wasRunning !== isRunning && (!document.activeElement || document.activeElement === document.body)) {
      (isRunning ? stopBtnRef : runBtnRef).current?.focus();
    }
  }, [isRunning]);

  // Scroll body container without per-line smooth-scroll layout thrashing
  useEffect(() => {
    const el = bodyRef.current;
    if (!el || !isExpanded) return;
    const raf = requestAnimationFrame(() => {
      el.scrollTop = el.scrollHeight;
    });
    return () => cancelAnimationFrame(raf);
  }, [output, isExpanded]);

  const flushLines = useCallback(() => {
    if (flushRafRef.current !== null) {
      cancelAnimationFrame(flushRafRef.current);
      flushRafRef.current = null;
    }
    const batch = pendingLinesRef.current;
    if (!batch.length) return;
    pendingLinesRef.current = [];
    setOutput((prev) => {
      const combined = prev.length + batch.length <= MAX_OUTPUT_LINES
        ? [...prev, ...batch]
        : [...prev, ...batch].slice(-MAX_OUTPUT_LINES);
      return combined;
    });
  }, []);

  const enqueueLine = useCallback((line) => {
    pendingLinesRef.current.push(line);
    if (flushRafRef.current === null) {
      flushRafRef.current = requestAnimationFrame(() => {
        flushRafRef.current = null;
        flushLines();
      });
    }
  }, [flushLines]);

  const runCode = useCallback(() => {
    if (flushRafRef.current !== null) {
      cancelAnimationFrame(flushRafRef.current);
      flushRafRef.current = null;
    }
    pendingLinesRef.current = [];
    setOutput([]);
    setExitCode(null);
    setExecutionTime(null);
    setExecutionOutcome(null);
    setIsExpanded(true);

    startStream(
      '/api/code/execute/stream',
      { language, code },
      (event) => {
        const classified = classifyCodeStreamEvent(event);
        if (classified.kind === 'output') {
          enqueueLine(classified.line);
        } else if (classified.kind === 'status') {
          flushLines();
          setExitCode(classified.exitCode);
          setExecutionTime(classified.executionTime);
          if (classified.isError) {
            setExecutionOutcome('error');
          }
          if (classified.errorLine) {
            enqueueLine(classified.errorLine);
            flushLines();
          }
        } else if (classified.kind === 'error') {
          setExecutionOutcome('error');
          enqueueLine(classified.errorLine);
          flushLines();
        }
      },
      () => {
        flushLines();
      },
      {
        mode: 'json',
        errorFallback: 'Execution failed',
        onError: (msg) => {
          setExecutionOutcome('error');
          enqueueLine({
            text: `Error: ${msg}`,
            stream: 'stderr',
          });
          flushLines();
        },
      }
    );
  }, [language, code, startStream, enqueueLine, flushLines]);

  const stopCode = useCallback(() => {
    setExecutionOutcome('stopped');
    closeStream();
    flushLines();
  }, [closeStream, flushLines]);

  const copyOutput = useCallback(async () => {
    const text = output.map((o) => o.text).join('\n');
    if (!navigator.clipboard?.writeText) return;
    try {
      await navigator.clipboard.writeText(text);
      setCopied(true);
      if (copyTimerRef.current) clearTimeout(copyTimerRef.current);
      copyTimerRef.current = setTimeout(() => setCopied(false), 2000);
    } catch {
      // Clipboard permission denied or unavailable
    }
  }, [output]);

  useEffect(() => {
    if (autoRun) runCode();
    return () => {
      if (flushRafRef.current !== null) cancelAnimationFrame(flushRafRef.current);
      if (copyTimerRef.current) clearTimeout(copyTimerRef.current);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const langLabel = getCodeLanguageLabel(language);
  const langColor = language === 'python' ? 'var(--text-accent)' : 'var(--accent-tertiary)';
  const executionAnnouncement = getCodeExecutionAnnouncement({
    language,
    executionOutcome,
    isRunning,
    exitCode,
    executionTime,
  });

  return (
    <div className="code-panel">
      <div className="sr-only" role="status" aria-live="polite">{executionAnnouncement}</div>
      <div className="code-panel-header">
        <div className="code-panel-title">
          <Terminal size={14} style={{ color: langColor }} aria-hidden="true" />
          <span className="code-panel-lang" style={{ color: langColor }}>{langLabel}</span>
          {isRunning && <span className="code-panel-running">● running</span>}
          {exitCode !== null && !isRunning && (
            <span className={`code-panel-exit ${exitCode === 0 ? 'exit-ok' : 'exit-err'}`}>
              {exitCode === 0 ? '✓' : '✗'} exit {exitCode}
              {executionTime != null && ` · ${executionTime}s`}
            </span>
          )}
        </div>

        <div className="code-panel-actions">
          {output.length > 0 && (
            <button type="button" className="code-panel-btn" onClick={copyOutput} title="Copy output" aria-label="Copy output">
              {copied ? <Check size={14} /> : <Copy size={14} />}
            </button>
          )}
          {!isRunning ? (
            <button ref={runBtnRef} type="button" className="code-panel-btn code-panel-run" onClick={runCode} title="Run code" aria-label="Run code">
              <Play size={14} />
            </button>
          ) : (
            <button ref={stopBtnRef} type="button" className="code-panel-btn code-panel-stop" onClick={stopCode} title="Stop" aria-label="Stop code">
              <Square size={14} />
            </button>
          )}
          <button
            type="button"
            className="code-panel-btn"
            onClick={() => setIsExpanded(!isExpanded)}
            aria-expanded={isExpanded}
            aria-label={isExpanded ? 'Collapse output' : 'Expand output'}
          >
            {isExpanded ? <ChevronDown size={14} /> : <ChevronUp size={14} />}
          </button>
        </div>
      </div>

      {isExpanded && (
        <div ref={bodyRef} className="code-panel-body scrollbar-custom" role="region" aria-label={`${langLabel} code output`} tabIndex={0}>
          {output.length === 0 && !isRunning && (
            <div className="code-panel-empty">
              {exitCode !== null
                ? 'No output'
                : `Click ▶ to run this ${langLabel} code`}
            </div>
          )}
          {output.map((line, i) => (
            <div
              key={i}
              className={`code-panel-line ${line.stream === 'stderr' ? 'stderr' : 'stdout'}`}
            >
              {line.text || '\u00A0'}
            </div>
          ))}
          {isRunning && (
            <div className="code-panel-line code-panel-cursor">
              <span className="cursor-blink" aria-hidden="true">▊</span>
            </div>
          )}
        </div>
      )}
    </div>
  );
}
