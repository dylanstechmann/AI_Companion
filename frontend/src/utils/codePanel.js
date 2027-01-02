/**
 * Pure event classification and screen-reader announcement helpers for CodePanel.
 * Kept DOM-free so execution stream state transitions can be unit-tested in Node.
 */

export function getCodeLanguageLabel(language) {
  return language === 'python' ? 'Python' : 'JavaScript';
}

/**
 * Classify a single JSON SSE event emitted by POST /api/code/execute/stream.
 */
export function classifyCodeStreamEvent(event) {
  if (!event || typeof event !== 'object') {
    return { kind: 'ignore' };
  }
  if (event.type === 'output') {
    return {
      kind: 'output',
      line: {
        text: event.text,
        stream: event.stream || 'stdout',
      },
    };
  }
  if (event.type === 'status') {
    const exitCode = event.exit_code ?? null;
    const executionTime = event.execution_time ?? null;
    const isError = Boolean(event.error || (typeof exitCode === 'number' && exitCode < 0));
    return {
      kind: 'status',
      exitCode,
      executionTime,
      isError,
      errorLine: event.error
        ? { text: `Error: ${event.error}`, stream: 'stderr' }
        : null,
    };
  }
  if (event.error) {
    return {
      kind: 'error',
      isError: true,
      errorLine: {
        text: `Error: ${event.error}`,
        stream: 'stderr',
      },
    };
  }
  return { kind: 'ignore' };
}

/**
 * Build the polite screen-reader announcement for the current code execution state.
 */
export function getCodeExecutionAnnouncement({
  language = 'python',
  executionOutcome = null,
  isRunning = false,
  exitCode = null,
  executionTime = null,
} = {}) {
  const langLabel = getCodeLanguageLabel(language);
  if (executionOutcome === 'stopped') {
    return `Stopped ${langLabel} code.`;
  }
  if (executionOutcome === 'error') {
    return `${langLabel} code execution failed.`;
  }
  if (isRunning) {
    return `Running ${langLabel} code.`;
  }
  if (exitCode !== null && exitCode !== undefined) {
    const timing = executionTime != null ? ` in ${executionTime} seconds` : '';
    return `Finished ${langLabel} code with exit code ${exitCode}${timing}.`;
  }
  return '';
}
