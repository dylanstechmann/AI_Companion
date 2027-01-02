import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

import {
  classifyCodeStreamEvent,
  getCodeExecutionAnnouncement,
  getCodeLanguageLabel,
} from '../src/utils/codePanel.js';

const source = readFileSync(new URL('../src/components/CodePanel.jsx', import.meta.url), 'utf8');

test('classifyCodeStreamEvent handles output, status, timeout, and bare error events', () => {
  assert.deepEqual(
    classifyCodeStreamEvent({ type: 'output', text: 'hello' }),
    { kind: 'output', line: { text: 'hello', stream: 'stdout' } }
  );
  assert.deepEqual(
    classifyCodeStreamEvent({ type: 'output', text: 'warn', stream: 'stderr' }),
    { kind: 'output', line: { text: 'warn', stream: 'stderr' } }
  );

  assert.deepEqual(
    classifyCodeStreamEvent({ type: 'status', exit_code: 0, execution_time: 0.12 }),
    { kind: 'status', exitCode: 0, executionTime: 0.12, isError: false, errorLine: null }
  );
  assert.deepEqual(
    classifyCodeStreamEvent({ type: 'status', exit_code: 1, execution_time: 0.05 }),
    { kind: 'status', exitCode: 1, executionTime: 0.05, isError: false, errorLine: null }
  );
  assert.deepEqual(
    classifyCodeStreamEvent({ type: 'status', exit_code: -1, execution_time: 30.0 }),
    { kind: 'status', exitCode: -1, executionTime: 30.0, isError: true, errorLine: null }
  );
  assert.deepEqual(
    classifyCodeStreamEvent({ type: 'status', exit_code: -1, error: 'Sandbox busy' }),
    {
      kind: 'status',
      exitCode: -1,
      executionTime: null,
      isError: true,
      errorLine: { text: 'Error: Sandbox busy', stream: 'stderr' },
    }
  );

  // Bare { error } events must also classify as error outcomes for SR announcements.
  assert.deepEqual(
    classifyCodeStreamEvent({ error: 'Execution aborted' }),
    {
      kind: 'error',
      isError: true,
      errorLine: { text: 'Error: Execution aborted', stream: 'stderr' },
    }
  );

  assert.deepEqual(classifyCodeStreamEvent(null), { kind: 'ignore' });
  assert.deepEqual(classifyCodeStreamEvent({ type: 'noop' }), { kind: 'ignore' });
});

test('getCodeExecutionAnnouncement produces clear polite status messages across outcomes', () => {
  assert.equal(getCodeLanguageLabel('python'), 'Python');
  assert.equal(getCodeLanguageLabel('javascript'), 'JavaScript');

  assert.equal(getCodeExecutionAnnouncement({ language: 'python' }), '');
  assert.equal(
    getCodeExecutionAnnouncement({ language: 'python', isRunning: true }),
    'Running Python code.'
  );
  assert.equal(
    getCodeExecutionAnnouncement({ language: 'javascript', executionOutcome: 'stopped' }),
    'Stopped JavaScript code.'
  );
  assert.equal(
    getCodeExecutionAnnouncement({ language: 'python', executionOutcome: 'error', exitCode: -1 }),
    'Python code execution failed.'
  );
  assert.equal(
    getCodeExecutionAnnouncement({ language: 'python', exitCode: 0, executionTime: 0.42 }),
    'Finished Python code with exit code 0 in 0.42 seconds.'
  );
  assert.equal(
    getCodeExecutionAnnouncement({ language: 'javascript', exitCode: 1 }),
    'Finished JavaScript code with exit code 1.'
  );
});

test('CodePanel wires error outcomes, Run/Stop focus handoff, and semantic keyboard-scrollable region', () => {
  assert.match(source, /classifyCodeStreamEvent\(event\)/);
  assert.match(source, /getCodeExecutionAnnouncement\(/);
  assert.match(source, /classified\.kind === 'error'[\s\S]*?setExecutionOutcome\('error'\)/);
  assert.match(source, /setExecutionOutcome\('stopped'\)/);
  assert.match(source, /\(isRunning \? stopBtnRef : runBtnRef\)\.current\?\.focus\(\)/);
  assert.match(source, /ref=\{runBtnRef\}/);
  assert.match(source, /ref=\{stopBtnRef\}/);
  assert.match(source, /role="region" aria-label=\{`\$\{langLabel\} code output`\} tabIndex=\{0\}/);
  assert.doesNotMatch(source, /role="log"/);
  assert.match(source, /className="sr-only" role="status" aria-live="polite"/);
});
