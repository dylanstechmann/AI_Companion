import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import {
  parseSSEChunkData,
  readSSEStream,
  runSSEStream,
  shouldFollowChat,
  splitInlineMarkdown,
  validateCheckoutUrl,
} from '../src/utils/streamAndUi.js';
import { decodePdfs } from '../src/utils/chatPdf.js';

const root = fileURLToPath(new URL('..', import.meta.url));

function makeStreamResponse(chunks) {
  const encoder = new TextEncoder();
  let cancelled = false;
  const stream = new ReadableStream({
    start(controller) {
      for (const ch of chunks) {
        controller.enqueue(typeof ch === 'string' ? encoder.encode(ch) : ch);
      }
      controller.close();
    },
    cancel() {
      cancelled = true;
    },
  });
  const response = new Response(stream, {
    status: 200,
    headers: { 'Content-Type': 'text/event-stream' },
  });
  return { response, wasCancelled: () => cancelled };
}

test('parseSSEChunkData preserves numeric, boolean, null, {} tokens and strips trailing CR', () => {
  for (const token of ['42', '0', 'true', 'false', 'null', '{}', '[1]']) {
    const parsed = parseSSEChunkData(token);
    assert.equal(parsed.done, false);
    assert.equal(parsed.error, undefined);
    assert.equal(parsed.text, token, `Token ${token} must survive intact`);
  }

  assert.deepEqual(parseSSEChunkData('[DONE]'), { done: true, text: '' });
  assert.deepEqual(parseSSEChunkData('[DONE]\r'), { done: true, text: '' });
  assert.deepEqual(parseSSEChunkData('{"text":"hello\\nworld"}'), { done: false, text: 'hello\nworld' });
  assert.deepEqual(parseSSEChunkData('{"text":"{}"}'), { done: false, text: '{}' });
  assert.deepEqual(parseSSEChunkData('{"content":"0"}'), { done: false, text: '0' });
  assert.deepEqual(parseSSEChunkData('{"delta":"false"}'), { done: false, text: 'false' });
  assert.deepEqual(parseSSEChunkData('{"error":"Out of credits"}'), {
    done: false,
    error: 'Out of credits',
    text: '',
  });
  assert.deepEqual(parseSSEChunkData('plain unquoted chunk'), {
    done: false,
    text: 'plain unquoted chunk',
  });
});

test('only typed chat attachment events can offer PDFs, never streamed model text', () => {
  const id = 'a'.repeat(32);
  const event = JSON.stringify({
    type: 'chat_pdfs',
    text: '',
    pdf_ids: [id, id, `${id}\n`, 5, '/api/chat/pdfs/report.pdf', 'https://example.test/a.pdf'],
  });
  assert.deepEqual(parseSSEChunkData(event), { done: false, text: '', pdfIds: [id] });
  assert.deepEqual(parseSSEChunkData(JSON.stringify({ text: event })), { done: false, text: event });
  assert.deepEqual(parseSSEChunkData('{"type":"chat_pdfs","pdf_ids":"invalid"}'), {
    done: false, text: '', pdfIds: [],
  });
});

test('only typed chat affection events update relationship state, never streamed model text', () => {
  const event = JSON.stringify({
    type: 'chat_affection',
    text: '',
    character_id: 1,
    affection_score: 22,
    affection_level: 2,
    affection_label: 'Friendly',
    next_level_score: 40,
    streak_days: 2,
    interaction_count: 6,
    delta: 3,
    leveled_up: true,
    level_perk: 'Relaxed tone & playful banter',
  });
  const parsed = parseSSEChunkData(event);
  assert.equal(parsed.done, false);
  assert.equal(parsed.text, '');
  assert.equal(parsed.affection.character_id, 1);
  assert.equal(parsed.affection.affection_score, 22);
  assert.equal(parsed.affection.affection_level, 2);
  assert.equal(parsed.affection.delta, 3);
  assert.equal(parsed.affection.leveled_up, true);

  assert.deepEqual(parseSSEChunkData(JSON.stringify({ text: event })), { done: false, text: event });
  assert.deepEqual(parseSSEChunkData('{"type":"chat_affection","character_id":"bad"}'), {
    done: false, text: '', affection: null,
  });
});

test('only typed chat emotion events drive avatar expression, never streamed model text', () => {
  const event = JSON.stringify({
    type: 'chat_emotion',
    text: '',
    character_id: 2,
    emotion: 'playful',
    action: 'spin',
  });
  assert.deepEqual(parseSSEChunkData(event), {
    done: false,
    text: '',
    emotion: { character_id: 2, emotion: 'playful', action: 'spin' },
  });

  assert.deepEqual(parseSSEChunkData(JSON.stringify({ text: event })), { done: false, text: event });
  assert.deepEqual(parseSSEChunkData('{"type":"chat_emotion","character_id":2,"emotion":"invalid"}'), {
    done: false, text: '', emotion: null,
  });
});

test('readSSEStream handles CRLF endings, cross-chunk splits, EOF flush, early cancel, and premature EOF', async () => {
  // 1. CRLF + chunk boundary splits mid-JSON + [DONE]\r\n
  const { response: crlfRes } = makeStreamResponse([
    'data: {"text":"hel',
    'lo"}\r\n\r\ndata: {"text":" world"}\r\ndata: [DONE]\r\n',
  ]);
  const received = [];
  const crlfOutcome = await readSSEStream(crlfRes, {
    onData: (raw) => {
      received.push(parseSSEChunkData(raw).text);
      return true;
    },
  });
  assert.equal(crlfOutcome.receivedDone, true);
  assert.equal(received.join(''), 'hello world');

  // 2. Trailing event at EOF without final newline still flushes
  const { response: eofRes } = makeStreamResponse([
    'data: {"text":"tail-without-nl"}',
  ]);
  const tailReceived = [];
  const eofOutcome = await readSSEStream(eofRes, {
    onData: (raw) => {
      tailReceived.push(parseSSEChunkData(raw).text);
      return true;
    },
  });
  assert.equal(eofOutcome.receivedDone, false);
  assert.deepEqual(tailReceived, ['tail-without-nl']);

  // 3. Early stop (e.g. error event) cancels the stream reader and stops reading further chunks
  const { response: errRes, wasCancelled } = makeStreamResponse([
    'data: {"error":"boom"}\n\n',
    'data: {"text":"should-not-arrive"}\n\n',
  ]);
  const seenAfterErr = [];
  const errOutcome = await readSSEStream(errRes, {
    onData: (raw) => {
      const parsed = parseSSEChunkData(raw);
      if (parsed.error) return false;
      seenAfterErr.push(parsed.text);
      return true;
    },
  });
  assert.equal(errOutcome.stoppedEarly, true);
  assert.equal(wasCancelled(), true);
  assert.deepEqual(seenAfterErr, []);
});

test('splitInlineMarkdown preserves XSS payloads and angle brackets as literal text', () => {
  const xss = '<img src=x onerror=alert(1)> <script>alert(1)</script> a < b && Vector<int>';
  const segments = splitInlineMarkdown(xss);
  assert.deepEqual(segments, [{ type: 'text', value: xss }]);

  const mixed = splitInlineMarkdown('Check **<script>bold</script>** and `a < b` now');
  assert.deepEqual(mixed, [
    { type: 'text', value: 'Check ' },
    { type: 'bold', value: '<script>bold</script>' },
    { type: 'text', value: ' and ' },
    { type: 'code', value: 'a < b' },
    { type: 'text', value: ' now' },
  ]);
});

test('splitInlineMarkdown links web addresses and nothing else', () => {
  const clip = 'https://v3.fal.media/files/a_b/clip(1).mp4?x=1&y=2';
  const link = (value, href = value) => ({ type: 'link', href, value });
  const text = (value) => ({ type: 'text', value });

  assert.deepEqual(splitInlineMarkdown(`Your clip: ${clip}.`), [text('Your clip: '), link(clip), text('.')]);
  assert.deepEqual(splitInlineMarkdown(`[Watch it](${clip}) now`), [link('Watch it', clip), text(' now')]);
  assert.deepEqual(splitInlineMarkdown(`(see ${clip})`), [text('(see '), link(clip), text(')')]);
  assert.deepEqual(splitInlineMarkdown(`**[Watch it](${clip})**`), [
    { type: 'bold', value: `[Watch it](${clip})`, children: [link('Watch it', clip)] },
  ]);
  // Pictures from the web are linked, never loaded.
  assert.deepEqual(splitInlineMarkdown(`![cat](${clip})`), [link('cat', clip)]);

  for (const unsafe of [
    '[click](javascript:alert(1))',
    '[click](data:text/html,<script>alert(1)</script>)',
    '[click](/api/keys)',
    'javascript:alert(1) file:///etc/passwd ftp://example.test',
  ]) {
    assert.deepEqual(splitInlineMarkdown(unsafe), [text(unsafe)]);
  }
  // React escapes attributes, so quotes stay part of the address.
  assert.deepEqual(splitInlineMarkdown('https://a.test/"onclick="alert(1)'), [link('https://a.test/"onclick="alert(1)')]);
  assert.deepEqual(splitInlineMarkdown(`\`${clip}\``), [{ type: 'code', value: clip }]);
});

test('shouldFollowChat keeps the newest message in view unless someone scrolled up', () => {
  const follow = (previousHeight, scrollTop) => shouldFollowChat({ previousHeight, scrollTop, clientHeight: 400 });
  assert.equal(follow(400, 0), true, 'a long history arrives in an empty list');
  assert.equal(follow(0, 0), true, 'the list was hidden, or a message was just sent');
  assert.equal(follow(2000, 1600), true, 'at the end, however long the next message is');
  assert.equal(follow(2000, 1500), true, 'nearly at the end');
  assert.equal(follow(2000, 900), false, 'reading older messages');
});

test('validateCheckoutUrl allows https and same-origin URLs while rejecting dangerous schemes', () => {
  assert.equal(
    validateCheckoutUrl('https://checkout.stripe.com/c/pay/cs_test_123', 'http://localhost:3000'),
    'https://checkout.stripe.com/c/pay/cs_test_123'
  );
  assert.equal(
    validateCheckoutUrl('/mock-checkout?id=1', 'http://localhost:3000'),
    'http://localhost:3000/mock-checkout?id=1'
  );
  assert.equal(validateCheckoutUrl('javascript:alert(1)', 'http://localhost:3000'), null);
  assert.equal(validateCheckoutUrl('data:text/html,<script>alert(1)</script>', 'http://localhost:3000'), null);
  assert.equal(validateCheckoutUrl('http://evil.example/phish', 'http://localhost:3000'), null);
});

test('ChatArea.jsx has no UTF-8 BOM and no dangerouslySetInnerHTML', () => {
  const chatArea = readFileSync(join(root, 'src/components/ChatArea.jsx'), 'utf8');
  assert.equal(chatArea.includes('\uFEFF'), false, 'ChatArea.jsx must not contain UTF-8 BOM');
  assert.equal(chatArea.includes('dangerouslySetInnerHTML'), false, 'ChatArea.jsx must not use dangerouslySetInnerHTML');
});

test('ChatArea explicitly opts into JSON text framing for chat and image chat', () => {
  const chatArea = readFileSync(join(root, 'src/components/ChatArea.jsx'), 'utf8');
  assert.match(chatArea, /message: text, stream_format: 'json'/);
  assert.match(chatArea, /formData\.append\('stream_format', 'json'\)/);
  assert.match(chatArea, /messages\?order=newest/);
});

test('index.html allows pinch-zoom accessibility', () => {
  const html = readFileSync(join(root, 'index.html'), 'utf8');
  assert.equal(html.includes('user-scalable=no'), false);
  assert.equal(html.includes('maximum-scale=1.0'), false);
});

test('runSSEStream prioritizes server error over abort, catches premature EOF, and supports JSON + FormData', async () => {
  // 1. Server-sent error aborts stream internally yet MUST surface error rather than silent cancel
  const ac1 = new AbortController();
  const errors1 = [];
  const { response: errRes } = makeStreamResponse(['data: {"error":"Model refused"}\n\n']);
  const out1 = await runSSEStream({
    fetchFn: async () => errRes,
    readErrorDetailFn: async () => 'fallback',
    url: '/api/chat',
    body: { message: 'hi' },
    abortController: ac1,
    isCurrent: () => !ac1.signal.aborted,
    onChunk: () => {},
    onComplete: () => { throw new Error('must not complete on error'); },
    onError: (msg) => errors1.push(msg),
    warn: () => {},
  });
  assert.equal(out1.status, 'error');
  assert.deepEqual(errors1, ['Model refused']);

  // 2. Premature EOF without [DONE] reports error instead of committing truncated reply
  const ac2 = new AbortController();
  const errors2 = [];
  const { response: eofRes } = makeStreamResponse(['data: {"text":"partial"}\n\n']);
  const out2 = await runSSEStream({
    fetchFn: async () => eofRes,
    readErrorDetailFn: async () => 'fallback',
    url: '/api/chat',
    body: { message: 'hi' },
    abortController: ac2,
    isCurrent: () => !ac2.signal.aborted,
    onChunk: () => {},
    onComplete: () => { throw new Error('must not complete without [DONE]'); },
    onError: (msg) => errors2.push(msg),
    warn: () => {},
  });
  assert.equal(out2.status, 'error');
  assert.match(errors2[0], /interrupted/i);

  // 3. JSON mode parses structured events, warns on malformed lines, and FormData omits Content-Type
  const ac3 = new AbortController();
  const seenEvents = [];
  const warnings = [];
  let seenFetchOpts = null;
  const { response: jsonRes } = makeStreamResponse([
    'data: {"type":"plan","tasks":[{"id":0}]}\n\n',
    'data: {broken json\n\n',
    'data: {"type":"task_completed","task_id":0,"result":"ok"}\n\n',
    'data: [DONE]\n\n',
  ]);
  const fd = new FormData();
  fd.append('message', 'upload');
  const out3 = await runSSEStream({
    fetchFn: async (_url, opts) => { seenFetchOpts = opts; return jsonRes; },
    readErrorDetailFn: async () => 'fallback',
    url: '/api/agents/orchestrate',
    body: fd,
    mode: 'json',
    abortController: ac3,
    isCurrent: () => !ac3.signal.aborted,
    onChunk: (ev) => seenEvents.push(ev),
    onComplete: () => {},
    onError: (msg) => { throw new Error(`unexpected error: ${msg}`); },
    warn: (w) => warnings.push(w),
  });
  assert.equal(out3.status, 'completed');
  assert.equal(seenFetchOpts.headers, undefined, 'FormData must not set JSON Content-Type');
  assert.equal(seenEvents.length, 2);
  assert.equal(warnings.length, 1);

  // 4. Multi-chunk single SSE line (base64 PDF simulation) and decodePdfs loop
  const pdfText = `%PDF-1.4\n${'A'.repeat(20000)}`;
  const pdfB64 = Buffer.from(pdfText, 'latin1').toString('base64');
  const line = `data: ${JSON.stringify({ type: 'task_completed', pdfs: [pdfB64] })}\n\n`;
  const parts = [];
  for (let i = 0; i < line.length; i += 512) parts.push(line.slice(i, i + 512));
  parts.push('data: [DONE]\n\n');
  const { response: bigRes } = makeStreamResponse(parts);
  const bigPayloads = [];
  const bigOutcome = await readSSEStream(bigRes, {
    onData: (raw) => { bigPayloads.push(JSON.parse(raw)); return true; },
  });
  assert.equal(bigOutcome.receivedDone, true);
  const blobs = decodePdfs(bigPayloads[0].pdfs);
  assert.equal(blobs.length, 1);
  assert.equal(blobs[0].size, pdfText.length);

  // 5. Completing default chat mode dispatches text, pdfIds, affection, emotion, warns on bad typed events, and passes requestId
  const ac5 = new AbortController();
  const chatChunks = [];
  const chatWarnings = [];
  let completedMeta = null;
  const pdfHex = 'f'.repeat(32);
  const { response: chatRes } = makeStreamResponse([
    'data: {"text":"Hello "}\n\n',
    `data: {"type":"chat_pdfs","text":"","pdf_ids":["${pdfHex}"]}\n\n`,
    'data: {"type":"chat_affection","text":"","character_id":1,"affection_score":15,"affection_level":1,"affection_label":"Acquaintance","next_level_score":20,"streak_days":1,"interaction_count":1,"delta":2,"leveled_up":false,"level_perk":"Getting acquainted"}\n\n',
    'data: {"type":"chat_emotion","text":"","character_id":1,"emotion":"warm","action":"wave"}\n\n',
    'data: {"type":"chat_emotion","text":"","character_id":1,"emotion":"invalid_mood"}\n\n',
    'data: [DONE]\n\n',
  ]);
  chatRes.headers.set('x-request-id', 'req-chat-42');
  const out5 = await runSSEStream({
    fetchFn: async () => chatRes,
    readErrorDetailFn: async () => 'fallback',
    url: '/api/chat',
    body: { character_id: 1, message: 'hi' },
    abortController: ac5,
    isCurrent: () => true,
    onChunk: (c) => chatChunks.push(c),
    onComplete: (meta) => { completedMeta = meta; },
    onError: (msg) => { throw new Error(`unexpected error: ${msg}`); },
    warn: (w) => chatWarnings.push(w),
  });
  assert.equal(out5.status, 'completed');
  assert.equal(completedMeta?.requestId, 'req-chat-42');
  assert.equal(chatChunks.length, 4);
  assert.deepEqual(chatChunks[0], { text: 'Hello ' });
  assert.deepEqual(chatChunks[1], { pdfIds: [pdfHex] });
  assert.equal(chatChunks[2].affection.affection_score, 15);
  assert.equal(chatChunks[3].emotion.emotion, 'warm');
  assert.equal(chatWarnings.length, 1);

  // 6. Non-OK HTTP 402 invokes readErrorDetailFn and propagates x-request-id to onError
  const ac6 = new AbortController();
  const errMeta6 = [];
  const out6 = await runSSEStream({
    fetchFn: async () => ({
      ok: false,
      status: 402,
      headers: new Headers({ 'x-request-id': 'req-402' }),
    }),
    readErrorDetailFn: async () => 'Insufficient credits',
    url: '/api/chat',
    body: { character_id: 1, message: 'hi' },
    abortController: ac6,
    isCurrent: () => true,
    onChunk: () => {},
    onComplete: () => { throw new Error('must not complete on 402'); },
    onError: (msg, meta) => errMeta6.push({ msg, meta }),
    warn: () => {},
  });
  assert.equal(out6.status, 'error');
  assert.deepEqual(errMeta6, [{ msg: 'Insufficient credits', meta: { requestId: 'req-402' } }]);

  // 7. External abort & supersession settle without firing onError or onComplete
  const ac7 = new AbortController();
  let sideEffect7 = false;
  ac7.abort();
  const out7 = await runSSEStream({
    fetchFn: async (_u, opts) => {
      if (opts.signal.aborted) {
        const err = new Error('Aborted');
        err.name = 'AbortError';
        throw err;
      }
      return makeStreamResponse([]).response;
    },
    readErrorDetailFn: async () => 'fallback',
    url: '/api/chat',
    body: { character_id: 1, message: 'hi' },
    abortController: ac7,
    isCurrent: () => false,
    onChunk: () => { sideEffect7 = true; },
    onComplete: () => { sideEffect7 = true; },
    onError: () => { sideEffect7 = true; },
    warn: () => {},
  });
  assert.equal(out7.status, 'aborted');
  assert.equal(sideEffect7, false);

  // 8. Mid-stream exception inside onData cancels the underlying reader and aborts fetch
  const ac8 = new AbortController();
  let cancelled8 = false;
  const { response: throwRes, wasCancelled: throwWasCancelled } = makeStreamResponse([
    'data: {"text":"boom"}\n\n',
    'data: {"text":"never"}\n\n',
  ]);
  const out8 = await runSSEStream({
    fetchFn: async () => throwRes,
    readErrorDetailFn: async () => 'fallback',
    url: '/api/chat',
    body: { character_id: 1, message: 'hi' },
    abortController: ac8,
    isCurrent: () => true,
    onChunk: () => { throw new Error('consumer blew up'); },
    onComplete: () => { throw new Error('must not complete'); },
    onError: () => { cancelled8 = true; },
    warn: () => {},
  });
  assert.equal(out8.status, 'error');
  assert.equal(cancelled8, true);
  assert.equal(throwWasCancelled(), true, 'reader must cancel when onData throws');
  assert.equal(ac8.signal.aborted, true, 'abortController must abort on unexpected stream error');
});
