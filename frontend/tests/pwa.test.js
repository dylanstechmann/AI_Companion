import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync, existsSync } from 'node:fs';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { runInNewContext } from 'node:vm';
import { matchesAppNavigation, handleNavigationFetchSuccess } from '../src/pwaNavigation.js';

const root = fileURLToPath(new URL('..', import.meta.url));

test('offline.html exists and references external CSP-safe offline.js without inline scripts', () => {
  const offlinePath = join(root, 'public/offline.html');
  const offlineJsPath = join(root, 'public/offline.js');
  assert.ok(existsSync(offlinePath), 'public/offline.html must exist');
  assert.ok(existsSync(offlineJsPath), 'public/offline.js must exist');

  const content = readFileSync(offlinePath, 'utf8');
  assert.ok(content.includes('Connection Paused') || content.includes('Offline'), 'Must have offline header');
  assert.ok(content.includes('net-status'), 'Must have network status diagnostic indicator');
  assert.ok(content.includes('<script src="/offline.js" defer></script>'), 'Must load /offline.js via external script');
  assert.equal(/<script\b(?![^>]*\bsrc=)/i.test(content), false, 'Must not contain inline <script> blocked by strict CSP');

  const scriptContent = readFileSync(offlineJsPath, 'utf8');
  assert.ok(scriptContent.includes('checkConnection'), 'Must have reconnect check function');
  assert.ok(scriptContent.includes('visibilitychange') && scriptContent.includes('document.hidden'), 'Must pause polling when tab is hidden');
  assert.ok(scriptContent.includes('MAX_POLL_MS'), 'Must cap exponential backoff polling');
});

test('public/manifest.json contains enhanced PWA install metadata without orientation lock or WCO', () => {
  const manifestPath = join(root, 'public/manifest.json');
  assert.ok(existsSync(manifestPath), 'public/manifest.json must exist');
  const manifest = JSON.parse(readFileSync(manifestPath, 'utf8'));

  assert.equal(manifest.name, 'AI Companion');
  assert.equal(manifest.short_name, 'AI Companion');
  assert.equal(manifest.display, 'standalone');
  assert.equal(manifest.orientation, undefined, 'Must not lock orientation (WCAG 1.3.4)');
  assert.ok(!manifest.display_override?.includes('window-controls-overlay'), 'Must not enable unstyled WCO');
  assert.ok(manifest.id, 'PWA must declare an app id');
  assert.ok(Array.isArray(manifest.categories) && manifest.categories.includes('productivity'), 'Must have categories');
  assert.ok(Array.isArray(manifest.shortcuts) && manifest.shortcuts.length >= 2, 'Must provide shortcuts for Voice and Avatars');

  const voiceShortcut = manifest.shortcuts.find((s) => s.short_name === 'Voice');
  assert.ok(voiceShortcut, 'Must have Voice shortcut');

  const has192 = manifest.icons.some((i) => i.sizes === '192x192' && i.purpose?.includes('maskable'));
  const has512 = manifest.icons.some((i) => i.sizes === '512x512' && i.purpose?.includes('maskable'));
  assert.ok(has192 && has512, 'Must include maskable 192x192 and 512x512 icons');
});

test('public/sw-push.js executes push and notificationclick handlers properly', async () => {
  const swPushPath = join(root, 'public/sw-push.js');
  assert.ok(existsSync(swPushPath), 'public/sw-push.js must exist');
  const script = readFileSync(swPushPath, 'utf8');

  const listeners = {};
  const shown = [];
  const opened = [];
  const focused = [];
  let clientList = [];

  const selfEnv = {
    location: { origin: 'https://companion.example' },
    registration: {
      showNotification: async (title, opts) => {
        shown.push({ title, opts });
      },
    },
    clients: {
      matchAll: async () => clientList,
      openWindow: async (url) => {
        opened.push(url);
      },
    },
    addEventListener: (name, fn) => {
      listeners[name] = fn;
    },
  };

  runInNewContext(script, { self: selfEnv });
  assert.equal(typeof listeners.push, 'function');
  assert.equal(typeof listeners.notificationclick, 'function');

  // Valid JSON push payload
  const waits = [];
  listeners.push({
    data: { json: () => ({ notification: { title: 'Hello', body: 'World' } }) },
    waitUntil: (p) => waits.push(p),
  });
  await Promise.all(waits);
  assert.equal(shown.length, 1);
  assert.equal(shown[0].title, 'Hello');
  assert.equal(shown[0].opts.body, 'World');
  assert.equal(shown[0].opts.icon, '/icons/icon-192x192.png');

  // Malformed JSON falls back to text()
  waits.length = 0;
  listeners.push({
    data: {
      json: () => { throw new SyntaxError('bad json'); },
      text: () => 'Plain fallback alert',
    },
    waitUntil: (p) => waits.push(p),
  });
  await Promise.all(waits);
  assert.equal(shown.length, 2);
  assert.equal(shown[1].opts.body, 'Plain fallback alert');

  // notificationclick focuses an existing same-origin client when present
  let closed = false;
  clientList = [{
    url: 'https://companion.example/?tab=characters',
    focus: async () => { focused.push('existing'); },
  }];
  waits.length = 0;
  listeners.notificationclick({
    notification: { close: () => { closed = true; } },
    waitUntil: (p) => waits.push(p),
  });
  await Promise.all(waits);
  assert.equal(closed, true);
  assert.deepEqual(focused, ['existing']);
  assert.deepEqual(opened, []);

  // notificationclick opens a new window when no same-origin client exists
  clientList = [];
  waits.length = 0;
  listeners.notificationclick({
    notification: { close: () => {} },
    waitUntil: (p) => waits.push(p),
  });
  await Promise.all(waits);
  assert.deepEqual(opened, ['/']);
});

test('vite.config.js uses single manifest, sw-push importScripts, and pwaNavigation helpers', () => {
  const viteConfigPath = join(root, 'vite.config.js');
  const content = readFileSync(viteConfigPath, 'utf8');
  assert.ok(content.includes('manifest: false'), 'Must use single manifest from public/manifest.json');
  assert.ok(content.includes("importScripts: ['/sw-push.js']"), 'Must import sw-push.js into generated SW');
  assert.ok(!content.includes('includeAssets:'), 'Must not duplicate globPatterns entries via includeAssets');
  assert.ok(content.includes('navigateFallback: null'));
  assert.ok(content.includes("'**/index.html'"), 'The entry document must use the navigation strategy');
  assert.ok(content.includes("precacheFallback: { fallbackURL: '/offline.html' }"));
  assert.ok(content.includes('VITE_API_PROXY_TARGET'), 'Proxy target should be env configurable');
  assert.ok(!content.includes('networkTimeoutSeconds'), 'Workbox build rejects this option for NetworkOnly');

  const request = { mode: 'navigate' };
  assert.equal(matchesAppNavigation({ request, sameOrigin: true, url: new URL('https://example.test/?mode=voice') }), true);
  assert.equal(matchesAppNavigation({ request, sameOrigin: true, url: new URL('https://example.test/api/health') }), false);
  assert.equal(matchesAppNavigation({ request, sameOrigin: false, url: new URL('https://example.test/') }), false);

  for (const status of [200, 404]) {
    const response = { status };
    assert.equal(handleNavigationFetchSuccess({ response }), response);
  }
  assert.throws(() => handleNavigationFetchSuccess({ response: { status: 502 } }), /frontend unavailable/);
});

async function checkReconnect(initialURL, destination, expectedNavigation) {
  const markup = readFileSync(join(root, 'public/offline.html'), 'utf8');
  assert.ok(markup.includes('<script src="/offline.js" defer></script>'));
  const script = readFileSync(join(root, 'public/offline.js'), 'utf8');
  assert.ok(script);

  const initial = new URL(initialURL, 'https://example.test');
  const navigations = [];
  const requested = [];
  const windowEvents = {};
  const docEvents = {};
  const retryButton = {
    disabled: false,
    addEventListener: (name, handler) => { windowEvents[`btn_${name}`] = handler; },
  };
  const retryStatus = { textContent: '' };
  const elements = { 'net-status': {}, 'retry-btn': retryButton, 'retry-status': retryStatus };
  const health = { ok: true, json: async () => ({ status: 'ok' }) };
  const responses = [
    { ok: false },
    health,
    { ok: false },
    health,
    { ok: true, headers: new Headers({ 'Content-Type': 'text/html; charset=utf-8' }) },
  ];
  let nextTimerId = 1;
  runInNewContext(script, {
    AbortController,
    document: {
      hidden: false,
      getElementById: (id) => elements[id],
      addEventListener: (name, handler) => { docEvents[name] = handler; },
    },
    navigator: { onLine: true },
    fetch: async (url) => {
      requested.push(url);
      return responses.shift();
    },
    window: {
      location: {
        pathname: initial.pathname,
        href: initial.href,
        replace: (url) => navigations.push(['replace', url]),
        reload: () => navigations.push(['reload']),
      },
      addEventListener: (name, handler) => { windowEvents[name] = handler; },
      setInterval: () => nextTimerId++,
      clearInterval: () => {},
      setTimeout: () => nextTimerId++,
      clearTimeout: () => {},
    },
  });

  await windowEvents.online();
  assert.deepEqual(navigations, []);
  assert.match(retryStatus.textContent, /server unavailable/);
  await windowEvents.btn_click();
  assert.deepEqual(navigations, []);
  await windowEvents.btn_click();
  assert.deepEqual(requested, ['/api/health', '/api/health', destination, '/api/health', destination]);
  assert.deepEqual(navigations, [expectedNavigation]);
}

test('reconnect reloads a shortcut document after both probes succeed', async () => {
  for (const url of ['/?mode=voice', '/?mode=voice#saved', '/index.html?tab=characters#selected']) {
    await checkReconnect(url, new URL(url, 'https://example.test').href, ['reload']);
  }
});

test('reconnect navigates a directly opened offline page to the app root', async () => {
  await checkReconnect('/offline.html#preview', '/', ['replace', '/']);
});

test('offline.js backs off poll delays, clears timer when hidden, and resets on visible', async () => {
  const script = readFileSync(join(root, 'public/offline.js'), 'utf8');
  assert.ok(script);

  let nextId = 1;
  const activeTimers = new Map();
  const clearedIds = [];
  let fetchCalls = 0;
  const docEvents = {};
  const windowEvents = {};
  const retryButton = {
    disabled: false,
    addEventListener: (name, handler) => { windowEvents[`btn_${name}`] = handler; },
  };
  const retryStatus = { textContent: '' };
  const elements = { 'net-status': {}, 'retry-btn': retryButton, 'retry-status': retryStatus };
  const doc = {
    hidden: false,
    getElementById: (id) => elements[id],
    addEventListener: (name, handler) => { docEvents[name] = handler; },
  };

  runInNewContext(script, {
    AbortController,
    document: doc,
    navigator: { onLine: true },
    fetch: async () => {
      fetchCalls += 1;
      return { ok: false };
    },
    window: {
      location: { pathname: '/offline.html', href: 'https://example.test/offline.html', replace: () => {}, reload: () => {} },
      addEventListener: (name, handler) => { windowEvents[name] = handler; },
      setTimeout: (fn, ms) => {
        const id = nextId++;
        activeTimers.set(id, { id, ms, fn });
        return id;
      },
      clearTimeout: (id) => {
        clearedIds.push(id);
        activeTimers.delete(id);
      },
    },
  });

  const getOnlyPollTimer = () => {
    assert.equal(activeTimers.size, 1, `Expected 1 active poll timer, found ${activeTimers.size}`);
    return [...activeTimers.values()][0];
  };

  // Initial scheduleNextPoll -> 5000ms
  assert.equal(getOnlyPollTimer().ms, 5000);

  // Track status mutations and ensure background polls do NOT disable retryButton or spam status text
  let statusWrites = 0;
  let statusVal = '';
  Object.defineProperty(retryStatus, 'textContent', {
    get: () => statusVal,
    set: (v) => { statusWrites += 1; statusVal = v; },
  });

  // Simulate consecutive automatic poll timeouts (5s -> 10s -> 20s -> 30s -> 30s capped)
  for (const expectedNext of [10000, 20000, 30000, 30000]) {
    const current = getOnlyPollTimer();
    activeTimers.delete(current.id);
    await current.fn();
    assert.equal(retryButton.disabled, false, 'Background polls must not disable retry button');
    assert.equal(getOnlyPollTimer().ms, expectedNext);
  }
  assert.equal(statusWrites, 1, 'Background polls must not repeatedly toggle role="status" live region');

  // Hiding the document MUST cancel the active pending poll timer via clearTimeout
  const pendingBeforeHide = getOnlyPollTimer();
  assert.equal(pendingBeforeHide.ms, 30000);
  doc.hidden = true;
  docEvents.visibilitychange();
  assert.ok(clearedIds.includes(pendingBeforeHide.id), 'Hiding tab must clear active poll timer');
  assert.equal(activeTimers.size, 0, 'No poll timer should remain active while hidden');

  // Even if an old callback were invoked while hidden, it must not call fetch or schedule a timer
  const fetchCountWhileHidden = fetchCalls;
  await pendingBeforeHide.fn();
  assert.equal(fetchCalls, fetchCountWhileHidden);
  assert.equal(activeTimers.size, 0);

  // Returning visibility must immediately probe and reset next automatic poll delay to 5000ms
  doc.hidden = false;
  docEvents.visibilitychange();
  // Drain microtasks/event-loop until the async visibility-triggered probe settles
  for (let i = 0; i < 10 && (retryButton.disabled || activeTimers.size === 0); i += 1) {
    await new Promise((resolve) => setImmediate(resolve));
  }
  assert.ok(fetchCalls > fetchCountWhileHidden, 'Visible tab must immediately probe /api/health');
  assert.equal(retryButton.disabled, false, 'Visibility-triggered probe should have settled');
  assert.equal(getOnlyPollTimer().ms, 5000, 'Backoff must reset to 5000ms after returning visible');
});

test('offline.js manual Retry click during in-flight background poll promotes check and resets backoff', async () => {
  const script = readFileSync(join(root, 'public/offline.js'), 'utf8');
  let nextId = 1;
  const activeTimers = new Map();
  let resolveFetch = null;
  const docEvents = {};
  const windowEvents = {};
  const retryButton = {
    disabled: false,
    addEventListener: (name, handler) => { windowEvents[`btn_${name}`] = handler; },
  };
  const retryStatus = { textContent: 'Companion server unavailable. Try again shortly.' };
  const elements = { 'net-status': {}, 'retry-btn': retryButton, 'retry-status': retryStatus };

  runInNewContext(script, {
    AbortController,
    document: {
      hidden: false,
      getElementById: (id) => elements[id],
      addEventListener: (name, handler) => { docEvents[name] = handler; },
    },
    navigator: { onLine: true },
    fetch: () => new Promise((resolve) => { resolveFetch = resolve; }),
    window: {
      location: { pathname: '/offline.html', href: 'https://example.test/offline.html', replace: () => {}, reload: () => {} },
      addEventListener: (name, handler) => { windowEvents[name] = handler; },
      setTimeout: (fn, ms) => {
        const id = nextId++;
        activeTimers.set(id, { id, ms, fn });
        return id;
      },
      clearTimeout: (id) => activeTimers.delete(id),
    },
  });

  // Start background automatic poll (leaves retryButton enabled while fetch is pending)
  const initialTimer = [...activeTimers.values()][0];
  activeTimers.delete(initialTimer.id);
  const bgPromise = initialTimer.fn();
  assert.equal(retryButton.disabled, false);

  // User clicks manual Retry while background poll is in flight -> promotes to manual check
  await windowEvents.btn_click();
  assert.equal(retryButton.disabled, true);
  assert.match(retryStatus.textContent, /Checking/);

  // In-flight fetch fails -> button re-enables, status updates, and next poll stays reset at 5000ms
  resolveFetch({ ok: false });
  await bgPromise;
  assert.equal(retryButton.disabled, false);
  assert.match(retryStatus.textContent, /unavailable/);
  assert.equal([...activeTimers.values()][0].ms, 5000);
});
