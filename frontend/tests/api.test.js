import { afterEach, beforeEach, test } from 'node:test';
import assert from 'node:assert/strict';

const storage = new Map();
globalThis.location = { origin: 'http://localhost:3000' };
Object.defineProperty(globalThis, 'sessionStorage', { configurable: true, value: {
  getItem: (key) => storage.get(key) ?? null,
  setItem: (key, value) => storage.set(key, value),
  removeItem: (key) => storage.delete(key),
} });
const { apiFetch, getSession, setSession, subscribeSession, readErrorDetail } = await import('../src/api.js');
const { decodePdfs, fetchChatPdf, savePdf } = await import('../src/utils/chatPdf.js');
const originalFetch = globalThis.fetch;
const initial = () => ({ access_token: 'old-access', refresh_token: 'refresh', user: { id: 1 } });
const fresh = () => ({ access_token: 'new-access', refresh_token: 'next-refresh', user: { id: 1 } });
const json = (value, status = 200) => new Response(JSON.stringify(value), { status });
beforeEach(() => setSession(initial()));
afterEach(() => { setSession(null); globalThis.fetch = originalFetch; });

test('attaches Bearer auth while preserving JSON headers, signal and the streaming response', async () => {
  const controller = new AbortController();
  const streamed = new Response('data: hello\n\n', { headers: { 'Content-Type': 'text/event-stream' } });
  globalThis.fetch = async (url, options) => {
    assert.equal(url, '/api/chat');
    assert.equal(options.headers.get('Authorization'), 'Bearer old-access');
    assert.equal(options.headers.get('Content-Type'), 'application/json');
    assert.equal(options.body, '{"message":"hello"}');
    assert.equal(options.signal, controller.signal);
    assert.equal(options.cache, 'no-store');
    return streamed;
  };
  const result = await apiFetch('/api/chat', { method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: '{"message":"hello"}', signal: controller.signal });
  assert.equal(result, streamed);
  assert.equal(result.bodyUsed, false);
});

test('chat PDF download takes only an ID, sends bearer auth and expects PDF bytes', async () => {
  const id = 'a'.repeat(32);
  const controller = new AbortController();
  let requests = 0;
  globalThis.fetch = async (url, options) => {
    requests++;
    assert.equal(url, `/api/chat/pdfs/${id}`);
    assert.equal(options.headers.get('Authorization'), 'Bearer old-access');
    assert.equal(options.signal, controller.signal);
    assert.equal(options.redirect, 'error');
    assert.equal(options.cache, 'no-store');
    return new Response('%PDF-1.4', { headers: { 'Content-Type': 'application/pdf' } });
  };
  await assert.rejects(() => fetchChatPdf('https://example.test/report.pdf'), /Invalid PDF attachment/);
  assert.equal(requests, 0);
  assert.equal(await (await fetchChatPdf(id, controller.signal)).text(), '%PDF-1.4');
  assert.equal(requests, 1);
  globalThis.fetch = async () => new Response('<html>Not a PDF</html>');
  await assert.rejects(() => fetchChatPdf(id), /did not return a PDF/);
  globalThis.fetch = async () => json({ detail: 'Chat PDF not found.' }, 404);
  await assert.rejects(() => fetchChatPdf(id), /Chat PDF not found/);
});

test('agent PDFs are decoded byte for byte and anything else is skipped', async () => {
  const bytes = Buffer.concat([Buffer.from('%PDF-1.4\n'), Buffer.from([0, 127, 128, 255])]);
  const values = [bytes.toString('base64'), btoa('<html>Not a PDF</html>'), 'not base64!', null, { path: '/data/x.pdf' }];
  const pdfs = decodePdfs(values);
  assert.equal(pdfs.length, 1);
  assert.equal(pdfs[0].type, 'application/pdf');
  assert.deepEqual(Buffer.from(await pdfs[0].arrayBuffer()), bytes);
  for (const nothing of [undefined, null, 'JVBERi0xLjQK', {}]) assert.deepEqual(decodePdfs(nothing), []);
});

test('saving a PDF names the file and releases its object URL afterwards', (t) => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const pdf = new Blob(['%PDF-1.4'], { type: 'application/pdf' });
  const link = { click: t.mock.fn() };
  t.mock.method(URL, 'createObjectURL', () => 'blob:pdf');
  const release = t.mock.method(URL, 'revokeObjectURL', () => {});
  globalThis.document = { createElement: () => link };
  t.after(() => { delete globalThis.document; });

  savePdf(pdf, 'companion-document-1.pdf');
  assert.deepEqual([link.href, link.download], ['blob:pdf', 'companion-document-1.pdf']);
  assert.equal(link.click.mock.callCount(), 1);
  assert.equal(release.mock.callCount(), 0);
  t.mock.timers.tick(1000);
  assert.deepEqual(release.mock.calls[0].arguments, ['blob:pdf']);
});

test('preserves multipart bodies without imposing a JSON content type', async () => {
  const body = new FormData();
  body.append('file', new Blob(['audio']), 'voice.wav');
  globalThis.fetch = async (_url, options) => {
    assert.equal(options.body, body);
    assert.equal(options.headers.has('Content-Type'), false);
    assert.equal(options.headers.get('Authorization'), 'Bearer old-access');
    return json({ text: 'hello' });
  };
  assert.equal((await apiFetch('/api/stt', { method: 'POST', body })).status, 200);
});

test('never attaches stored credentials to external, asset or login URLs', async () => {
  globalThis.fetch = async (_url, options) => {
    assert.equal(options.headers.has('Authorization'), false);
    return json({});
  };
  for (const url of ['https://external.test/api/data', '//external.test/api/data',
    '/audio.wav', '/api/auth/login', '/api/auth/demo', '/api/auth/refresh', '/api/auth/options']) {
    await apiFetch(url);
  }
});

test('coalesces concurrent expired-token requests into one refresh and retries once', async () => {
  let refreshes = 0;
  let attempts = 0;
  globalThis.fetch = async (url, options) => {
    if (url === '/api/auth/refresh') {
      refreshes++;
      assert.equal(JSON.parse(options.body).refresh_token, 'refresh');
      return json(fresh());
    }
    attempts++;
    return options.headers.get('Authorization') === 'Bearer new-access' ? json({ ok: true }) : json({}, 401);
  };
  const results = await Promise.all([apiFetch('/api/skills'), apiFetch('/api/config')]);
  assert.ok(results.every((response) => response.ok));
  assert.equal(refreshes, 1);
  assert.equal(attempts, 4);
  assert.equal(getSession().access_token, 'new-access');
});

for (const status of [429, 503]) {
  test(`refresh status ${status} keeps the tab session available for the next request`, async () => {
    let refreshes = 0;
    let attempts = 0;
    globalThis.fetch = async (url, options) => {
      if (url === '/api/auth/refresh') {
        refreshes++;
        return refreshes === 1 ? json({}, status) : json(fresh());
      }
      attempts++;
      return options.headers.get('Authorization') === 'Bearer new-access' ? json({}) : json({}, 401);
    };
    const saved = getSession();
    assert.equal((await apiFetch('/api/skills')).status, 401);
    assert.equal(getSession(), saved);
    assert.deepEqual(JSON.parse(storage.get('ai-companion-session')), saved);
    assert.equal(attempts, 1);
    assert.equal((await apiFetch('/api/skills')).status, 200);
    assert.equal(refreshes, 2);
    assert.equal(attempts, 3);
  });
}

test('invalid refresh clears the session, storage and notifies the UI', async () => {
  const states = [];
  const unsubscribe = subscribeSession((value) => states.push(value));
  globalThis.fetch = async () => json({}, 401);
  try {
    assert.equal((await apiFetch('/api/skills')).status, 401);
    assert.equal(getSession(), null);
    assert.equal(storage.size, 0);
    assert.deepEqual(states, [null]);
  } finally { unsubscribe(); }
});

test('a second 401 is returned without a refresh loop', async () => {
  let requests = 0;
  globalThis.fetch = async (url) => {
    requests++;
    return url === '/api/auth/refresh' ? json(fresh()) : json({}, 401);
  };
  assert.equal((await apiFetch('/api/skills')).status, 401);
  assert.equal(requests, 3);
  assert.equal(getSession(), null);
});

test('logout during refresh cannot restore credentials or replay the request', async () => {
  let finishRefresh;
  let startedRefresh;
  const started = new Promise((resolve) => { startedRefresh = resolve; });
  let requests = 0;
  globalThis.fetch = async (url) => {
    requests++;
    if (url !== '/api/auth/refresh') return json({}, 401);
    startedRefresh();
    return new Promise((resolve) => { finishRefresh = () => resolve(json(fresh())); });
  };
  const result = apiFetch('/api/skills');
  await started;
  setSession(null);
  finishRefresh();
  assert.equal((await result).status, 401);
  assert.equal(getSession(), null);
  assert.equal(requests, 2);
});

test('an in-flight request cannot be retried for a newly signed-in user', async () => {
  let complete;
  globalThis.fetch = async () => new Promise((resolve) => { complete = resolve; });
  const result = apiFetch('/api/skills');
  setSession({ ...fresh(), user: { id: 2 } });
  complete(json({}, 401));
  assert.equal((await result).status, 401);
  assert.equal(getSession().user.id, 2);
});

test('a valid session survives module reload within the same browser tab', async () => {
  const reloaded = await import('../src/api.js?reload-test');
  assert.deepEqual(reloaded.getSession(), initial());
});

test('an explicitly supplied Authorization header is preserved without refresh interception', async () => {
  let requests = 0;
  globalThis.fetch = async (_url, options) => {
    requests++;
    assert.equal(options.headers.get('Authorization'), 'Bearer explicit');
    return json({}, 401);
  };
  await apiFetch('/api/auth/me', { headers: { Authorization: 'Bearer explicit' } });
  assert.equal(requests, 1);
  assert.equal(getSession().access_token, 'old-access');
});

test('fast account switch during refresh starts an independent refresh for the new user', async () => {
  let finishUserARefresh;
  let userARefreshStarted;
  const userAStarted = new Promise((resolve) => { userARefreshStarted = resolve; });
  const refreshTokensSeen = [];

  globalThis.fetch = async (url, options) => {
    if (url === '/api/auth/refresh') {
      const { refresh_token } = JSON.parse(options.body);
      refreshTokensSeen.push(refresh_token);
      if (refresh_token === 'refresh') {
        userARefreshStarted();
        return new Promise((resolve) => {
          finishUserARefresh = () => resolve(json(fresh()));
        });
      }
      return json({
        access_token: 'user2-new-access',
        refresh_token: 'user2-next-refresh',
        user: { id: 2 },
      });
    }
    if (options.headers.get('Authorization') === 'Bearer user2-new-access') {
      return json({ ok: true });
    }
    return json({}, 401);
  };

  const reqA = apiFetch('/api/skills');
  await userAStarted;

  setSession({ access_token: 'user2-old', refresh_token: 'user2-refresh', user: { id: 2 } });
  const reqB = apiFetch('/api/config');

  const resB = await reqB;
  assert.equal(resB.status, 200);
  assert.equal(getSession().user.id, 2);
  assert.equal(getSession().access_token, 'user2-new-access');

  finishUserARefresh();
  const resA = await reqA;
  assert.equal(resA.status, 401);
  assert.equal(getSession().user.id, 2);
  assert.deepEqual(refreshTokensSeen, ['refresh', 'user2-refresh']);
});

test('readErrorDetail handles JSON details, validation arrays, plain text, empty, truncation, and HTML 502s', async () => {
  const jsonErr = new Response(JSON.stringify({ detail: 'Insufficient credits' }), {
    status: 402,
    headers: { 'Content-Type': 'application/json' },
  });
  assert.equal(await readErrorDetail(jsonErr, 'Fallback'), 'Insufficient credits');

  const validationErr = new Response(JSON.stringify({
    detail: [{ msg: 'Field required' }, { msg: 'Value error, Invalid value' }],
  }), { status: 422, headers: { 'Content-Type': 'application/json' } });
  assert.equal(await readErrorDetail(validationErr, 'Fallback'), 'Field required; Invalid value');

  const plainErr = new Response('Rate limited by upstream', {
    status: 429,
    headers: { 'Content-Type': 'text/plain' },
  });
  assert.equal(await readErrorDetail(plainErr, 'Fallback'), 'Rate limited by upstream');

  const emptyErr = new Response('', { status: 503 });
  assert.equal(await readErrorDetail(emptyErr, 'Service down'), 'Service down (HTTP 503)');

  const longErr = new Response('A'.repeat(350), {
    status: 500,
    headers: { 'Content-Type': 'text/plain' },
  });
  assert.equal(await readErrorDetail(longErr, 'Fallback'), `${'A'.repeat(300)}...`);

  const html502 = new Response('<html><body><h1>502 Bad Gateway</h1></body></html>', {
    status: 502,
    headers: { 'Content-Type': 'text/html' },
  });
  assert.equal(await readErrorDetail(html502, 'Backend unavailable'), 'Backend unavailable (HTTP 502)');
});
