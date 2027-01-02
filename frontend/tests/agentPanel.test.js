import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';

const root = fileURLToPath(new URL('..', import.meta.url));
const appSource = readFileSync(join(root, 'src/App.jsx'), 'utf8');
const agentPanelSource = readFileSync(join(root, 'src/components/AgentPanel.jsx'), 'utf8');
const statusBarSource = readFileSync(join(root, 'src/components/StatusBar.jsx'), 'utf8');

// Return the text inside a balanced (...) group whose opening paren is at start.
function readParenBlock(source, start) {
  let depth = 0;
  let quote = null;
  let lineComment = false;
  let blockComment = false;
  for (let i = start; i < source.length; i++) {
    const ch = source[i];
    const next = source[i + 1];
    if (lineComment) {
      if (ch === '\n') lineComment = false;
      continue;
    }
    if (blockComment) {
      if (ch === '*' && next === '/') {
        blockComment = false;
        i++;
      }
      continue;
    }
    if (quote) {
      if (ch === '\\') {
        i++;
      } else if (ch === quote) {
        quote = null;
      }
      continue;
    }
    if (ch === '/' && next === '/') {
      lineComment = true;
      i++;
      continue;
    }
    if (ch === '/' && next === '*') {
      blockComment = true;
      i++;
      continue;
    }
    if (ch === "'" || ch === '"' || ch === '`') {
      quote = ch;
      continue;
    }
    if (ch === '(') depth++;
    if (ch === ')') {
      depth--;
      if (depth === 0) return source.slice(start + 1, i);
    }
  }
  return null;
}

function findCallBlocks(source, pattern) {
  const blocks = [];
  const regex = new RegExp(pattern, 'g');
  let match;
  while ((match = regex.exec(source)) !== null) {
    const openParen = source.indexOf('(', match.index + match[0].length - 1);
    const block = readParenBlock(source, openParen);
    if (block !== null) blocks.push(block);
  }
  return blocks;
}

test('App keeps AgentPanel mounted per user and reflects active background runs in StatusBar', () => {
  const tags = appSource.match(/<AgentPanel\b[\s\S]*?\/>/g) || [];
  assert.equal(tags.length, 1, 'App.jsx should render exactly one AgentPanel');
  assert.match(tags[0], /key=\{\s*user\?\.id\s*\}/, 'AgentPanel must be keyed by user?.id');
  assert.match(tags[0], /isOpen=\{\s*showAgents\s*\}/, 'AgentPanel must receive isOpen={showAgents}');
  assert.match(tags[0], /onRunningChange=\{\s*setAgentsRunning\s*\}/, 'AgentPanel must report running state to App');
  assert.match(appSource, /agentsRunning=\{agentsRunning && !showAgents\}/, 'StatusBar must receive background running state');

  // Switching/closing panels must never clear agentsRunning while AgentPanel stays mounted.
  const closeAllBlocks = findCallBlocks(appSource, 'const\\s+closeAllPanels\\s*=\\s*useCallback\\s*\\(');
  assert.equal(closeAllBlocks.length, 1, 'App.jsx should define closeAllPanels');
  assert.doesNotMatch(
    closeAllBlocks[0],
    /\bsetAgentsRunning\s*\(/,
    'closeAllPanels must not clear agentsRunning when opening another panel'
  );
  const logoutBlocks = findCallBlocks(appSource, 'const\\s+handleLogout\\s*=\\s*useCallback\\s*\\(');
  assert.equal(logoutBlocks.length, 1, 'App.jsx should define handleLogout');
  assert.match(
    logoutBlocks[0],
    /\bsetAgentsRunning\(\s*false\s*\)/,
    'handleLogout must still reset agentsRunning'
  );

  // Guard against reintroducing `{showAgents && <AgentPanel ... />}`, which would
  // unmount the panel, discard local run state, and abort its SSE stream.
  // Lazy mounting on first open must gate strictly on sticky `hasOpenedAgents`
  // (never `showAgents`) and reset on logout or user switch.
  assert.doesNotMatch(
    appSource,
    /showAgents\s*&&\s*(?:<LazyLoadBoundary\b[\s\S]*?>\s*)?<AgentPanel\b/,
    'AgentPanel must not be conditionally mounted behind showAgents &&'
  );
  assert.match(
    appSource,
    /\{hasOpenedAgents && \(\s*<LazyLoadBoundary[\s\S]*?visible=\{showAgents\}[\s\S]*?<AgentPanel\b/,
    'AgentPanel must lazy-mount on sticky hasOpenedAgents and stay mounted while hidden'
  );
  assert.match(
    logoutBlocks[0],
    /\bsetHasOpenedAgents\(\s*false\s*\)/,
    'handleLogout must reset hasOpenedAgents'
  );
  assert.match(
    appSource,
    /useEffect\(\(\) => \{\s*setHasOpenedAgents\(false\);[\s\S]*?\}, \[user\?\.id, fetchCharacters\]\)/,
    'Changing user?.id must reset hasOpenedAgents so prior user streams cannot leak'
  );
});

test('AgentPanel does not cancel or close its stream from an isOpen effect', () => {
  const effects = findCallBlocks(agentPanelSource, 'useEffect\\s*\\(');
  assert.ok(effects.length > 0, 'AgentPanel should still have its running-state focus effect');
  for (const effect of effects) {
    assert.doesNotMatch(
      effect,
      /\b(isOpen|cancelOrchestration|closeStream|close)\b/,
      'A useEffect must not observe isOpen or abort/close the SSE stream'
    );
  }
  assert.doesNotMatch(
    agentPanelSource,
    /if\s*\(\s*!\s*isOpen\s*\)\s*\{?\s*cancelOrchestration/,
    'Closing the panel must not cancel the orchestration'
  );
});

test('AgentPanel explicit Cancel still aborts the stream, marks unfinished tasks failed, and announces cancellation', () => {
  const cancelBlocks = findCallBlocks(agentPanelSource, 'const\\s+cancelOrchestration\\s*=\\s*useCallback\\s*\\(');
  assert.equal(cancelBlocks.length, 1, 'cancelOrchestration should remain the explicit cancel handler');
  assert.match(cancelBlocks[0], /\bcloseStream\s*\(\s*\)/, 'Cancel must call closeStream()');
  assert.match(cancelBlocks[0], /markUnfinishedFailed\(\s*['"]Cancelled['"]\s*\)/, 'Cancel must mark unfinished tasks failed');
  assert.match(cancelBlocks[0], /setStatusNotice\(\s*['"]Orchestration cancelled\.['"]\s*\)/, 'Cancel must surface visible/SR feedback even during planning');
  assert.match(agentPanelSource, /statusNotice && !isRunning[\s\S]*?role="status" aria-live="polite"/);
  assert.match(agentPanelSource, /onClick=\{\s*cancelOrchestration\s*\}/, 'Cancel button must still call cancelOrchestration');
  assert.match(agentPanelSource, /if\s*\(\s*!\s*isOpen\s*\)\s*return\s+null/, 'Closed panel should hide by returning null');
});

test('StatusBar displays a subtle background-running indicator and accessible label on Agents', () => {
  assert.match(statusBarSource, /agentsRunning = false/);
  assert.match(statusBarSource, /aria-label=\{agentsRunning \? 'Agents \(running\)' : 'Agents'\}/);
  assert.match(statusBarSource, /status-bar-activity-dot/);
});

test('AgentPanel PDF copy no longer claims closing the panel loses files', () => {
  assert.doesNotMatch(
    agentPanelSource,
    /before you close this panel/i,
    'Stale "before you close this panel" warning must be removed'
  );
  assert.match(agentPanelSource, /in memory/i, 'PDF hint should say files stay in memory');
  assert.match(agentPanelSource, /reload/i, 'PDF hint should warn about reloading or leaving the page');
  assert.match(
    agentPanelSource,
    /Closing this panel keeps a running orchestration going/i,
    'Panel should explain that closing keeps the orchestration running'
  );
});
