import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

import {
  INVOICE_ID_PATTERN,
  PENDING_PAYMENT_KEY,
  classifyInvoiceStatus,
  clearPendingPayment,
  clearPendingPaymentIfMatches,
  extractInvoiceId,
  isTerminalInvoiceHttpStatus,
  readPendingPayment,
  resolveSelectedPack,
  writePendingPayment,
} from '../src/utils/paymentSession.js';

const NOW = 1_800_000_000_000;
const HOUR_MS = 60 * 60 * 1000;

function createStorage(initial = {}) {
  const data = new Map(Object.entries(initial));
  return {
    data,
    getItem(key) {
      return data.has(key) ? data.get(key) : null;
    },
    setItem(key, value) {
      data.set(key, String(value));
    },
    removeItem(key) {
      data.delete(key);
    },
  };
}

function seedRecord(storage, overrides = {}) {
  const record = {
    invoiceId: 'cs_test_123',
    checkoutUrl: 'https://checkout.stripe.com/c/pay/cs_test_123',
    mock: false,
    packId: 'plus',
    method: 'stripe',
    createdAt: NOW - HOUR_MS,
    userId: 7,
    ...overrides,
  };
  storage.setItem(PENDING_PAYMENT_KEY, JSON.stringify(record));
  return record;
}

test('invoice id pattern matches the backend safe-id contract', () => {
  assert.equal(INVOICE_ID_PATTERN.source, '^[A-Za-z0-9_-]{1,128}$');
});

test('extractInvoiceId prefers session_id, then order_id, invoice_id, id', () => {
  assert.equal(
    extractInvoiceId({ session_id: 'sess', order_id: 'order', invoice_id: 'inv', id: 'raw' }),
    'sess'
  );
  assert.equal(extractInvoiceId({ order_id: 'order', invoice_id: 'inv', id: 'raw' }), 'order');
  assert.equal(extractInvoiceId({ invoice_id: 'inv', id: 'raw' }), 'inv');
  assert.equal(extractInvoiceId({ id: 'raw' }), 'raw');
  assert.equal(extractInvoiceId({ session_id: '  padded  ' }), 'padded');
});

test('extractInvoiceId rejects empty, non-string, and missing values', () => {
  assert.equal(extractInvoiceId(null), null);
  assert.equal(extractInvoiceId(undefined), null);
  assert.equal(extractInvoiceId('id'), null);
  assert.equal(extractInvoiceId({}), null);
  assert.equal(extractInvoiceId({ session_id: '', id: 'fallback' }), 'fallback');
  assert.equal(extractInvoiceId({ session_id: 42, id: 'fallback' }), 'fallback');
  assert.equal(extractInvoiceId({ session_id: '   ', id: 'fallback' }), 'fallback');
  assert.equal(extractInvoiceId({ session_id: null, id: null }), null);
});

test('extractInvoiceId skips invalid candidates and falls back to the next key', () => {
  assert.equal(extractInvoiceId({ session_id: 'bad id!', order_id: 'good_order' }), 'good_order');
  assert.equal(
    extractInvoiceId({ session_id: 'x'.repeat(129), id: 'valid_id' }),
    'valid_id'
  );
  assert.equal(
    extractInvoiceId({ session_id: 'bad id!', order_id: 'also bad!', invoice_id: '', id: 42 }),
    null
  );
});

test('isTerminalInvoiceHttpStatus only treats definitive 4xx responses as terminal', () => {
  for (const status of [400, 404, 410, 422]) {
    assert.equal(isTerminalInvoiceHttpStatus(status), true, String(status));
  }
  for (const status of [401, 403, 408, 429, 500, 200, '400', null, undefined]) {
    assert.equal(isTerminalInvoiceHttpStatus(status), false, String(status));
  }
});

test('classifyInvoiceStatus separates paid, terminal, and pending', () => {
  for (const status of ['paid', 'confirmed', 'complete', 'completed', 'PAID', ' Confirmed ']) {
    assert.equal(classifyInvoiceStatus(status), 'paid', status);
  }
  for (const status of ['failed', 'expired', 'canceled', 'cancelled', 'not_found', 'error', 'FAILED']) {
    assert.equal(classifyInvoiceStatus(status), 'terminal', status);
  }
  for (const status of ['pending', 'processing', 'new', '', null, undefined, 42]) {
    assert.equal(classifyInvoiceStatus(status), 'pending', String(status));
  }
});

test('write/read round-trips a pending payment record', () => {
  const storage = createStorage();
  const written = writePendingPayment(
    {
      invoiceId: 'cs_test_abc',
      checkoutUrl: 'https://checkout.stripe.com/c/pay/cs_test_abc',
      mock: true,
      packId: 'plus',
      method: 'paypal',
      createdAt: NOW - 1000,
      userId: 7,
    },
    storage,
    NOW
  );
  assert.equal(written, true);

  const record = readPendingPayment(storage, 7, NOW);
  assert.deepEqual(record, {
    invoiceId: 'cs_test_abc',
    checkoutUrl: 'https://checkout.stripe.com/c/pay/cs_test_abc',
    mock: true,
    packId: 'plus',
    method: 'paypal',
    createdAt: NOW - 1000,
    userId: 7,
  });
});

test('reading for a different user clears the record and returns null', () => {
  const storage = createStorage();
  seedRecord(storage);

  assert.equal(readPendingPayment(storage, 8, NOW), null);
  assert.equal(storage.data.has(PENDING_PAYMENT_KEY), false);
});

test('missing user id clears the record instead of returning it', () => {
  const storage = createStorage();
  seedRecord(storage);

  assert.equal(readPendingPayment(storage, undefined, NOW), null);
  assert.equal(storage.data.has(PENDING_PAYMENT_KEY), false);
});

test('malformed JSON is non-fatal and clears the record', () => {
  const storage = createStorage({ [PENDING_PAYMENT_KEY]: '{not valid json' });

  assert.doesNotThrow(() => readPendingPayment(storage, 7, NOW));
  assert.equal(readPendingPayment(storage, 7, NOW), null);
  assert.equal(storage.data.has(PENDING_PAYMENT_KEY), false);
});

test('invalid invoice id format is rejected and cleared', () => {
  const storage = createStorage();
  seedRecord(storage, { invoiceId: 'bad id!' });

  assert.equal(readPendingPayment(storage, 7, NOW), null);
  assert.equal(storage.data.has(PENDING_PAYMENT_KEY), false);
});

test('writePendingPayment refuses invalid invoice ids', () => {
  const storage = createStorage();
  const written = writePendingPayment(
    { invoiceId: 'invalid id', userId: 7, createdAt: NOW },
    storage,
    NOW
  );

  assert.equal(written, false);
  assert.equal(storage.getItem(PENDING_PAYMENT_KEY), null);
});

test('expired records are rejected and cleared after 24 hours', () => {
  const fresh = createStorage();
  seedRecord(fresh, { createdAt: NOW - 23 * HOUR_MS });
  assert.notEqual(readPendingPayment(fresh, 7, NOW), null);

  const stale = createStorage();
  seedRecord(stale, { createdAt: NOW - 25 * HOUR_MS });
  assert.equal(readPendingPayment(stale, 7, NOW), null);
  assert.equal(stale.data.has(PENDING_PAYMENT_KEY), false);
});

test('unsafe checkout URL is dropped while the invoice id is retained', () => {
  const storage = createStorage();
  seedRecord(storage, { checkoutUrl: 'javascript:alert(1)' });

  const record = readPendingPayment(storage, 7, NOW);
  assert.notEqual(record, null);
  assert.equal(record.invoiceId, 'cs_test_123');
  assert.equal(record.checkoutUrl, null);
});

test('writePendingPayment drops an unsafe checkout URL', () => {
  const storage = createStorage();
  writePendingPayment(
    { invoiceId: 'cs_test_123', checkoutUrl: 'http://evil.example/pay', userId: 7, createdAt: NOW },
    storage,
    NOW
  );

  assert.equal(readPendingPayment(storage, 7, NOW).checkoutUrl, null);
});

test('clearPendingPayment removes the record', () => {
  const storage = createStorage();
  seedRecord(storage);

  clearPendingPayment(storage);
  assert.equal(storage.getItem(PENDING_PAYMENT_KEY), null);
});

test('clearPendingPaymentIfMatches keeps a different invoice and removes the matching one', () => {
  const storage = createStorage();
  seedRecord(storage, { invoiceId: 'newer_invoice' });

  clearPendingPaymentIfMatches('older_invoice', storage);
  assert.notEqual(storage.getItem(PENDING_PAYMENT_KEY), null);

  clearPendingPaymentIfMatches('newer_invoice', storage);
  assert.equal(storage.getItem(PENDING_PAYMENT_KEY), null);
});

test('clearPendingPaymentIfMatches ignores corrupt storage, invalid ids, and storage errors', () => {
  const corrupt = createStorage({ [PENDING_PAYMENT_KEY]: '{not json' });
  assert.doesNotThrow(() => clearPendingPaymentIfMatches('cs_test_123', corrupt));
  assert.equal(corrupt.getItem(PENDING_PAYMENT_KEY), '{not json');

  const storage = createStorage();
  seedRecord(storage);
  assert.doesNotThrow(() => clearPendingPaymentIfMatches('bad id!', storage));
  assert.notEqual(storage.getItem(PENDING_PAYMENT_KEY), null);

  const throwingStorage = {
    getItem() {
      throw new Error('storage disabled');
    },
    removeItem() {
      throw new Error('storage disabled');
    },
  };
  assert.doesNotThrow(() => clearPendingPaymentIfMatches('cs_test_123', throwingStorage));
});

test('createdAt more than five minutes in the future is rejected', () => {
  const storage = createStorage();
  assert.equal(
    writePendingPayment(
      { invoiceId: 'cs_test_123', userId: 7, createdAt: NOW + 6 * 60 * 1000 },
      storage,
      NOW
    ),
    false
  );
  assert.equal(storage.getItem(PENDING_PAYMENT_KEY), null);

  seedRecord(storage, { createdAt: NOW + 10 * 60 * 1000 });
  assert.equal(readPendingPayment(storage, 7, NOW), null);
  assert.equal(storage.data.has(PENDING_PAYMENT_KEY), false);

  seedRecord(storage, { createdAt: NOW + 2 * 60 * 1000 });
  assert.notEqual(readPendingPayment(storage, 7, NOW), null);
});

test('non-finite, empty, and missing user ids are rejected', () => {
  const storage = createStorage();
  for (const userId of [NaN, Infinity, -Infinity, '', '   ', null, undefined]) {
    assert.equal(
      writePendingPayment({ invoiceId: 'cs_test_123', userId, createdAt: NOW }, storage, NOW),
      false,
      String(userId)
    );
  }
  assert.equal(storage.getItem(PENDING_PAYMENT_KEY), null);

  for (const userId of ['', '   ', NaN, Infinity]) {
    const seeded = createStorage();
    seedRecord(seeded, { userId });
    assert.equal(readPendingPayment(seeded, 7, NOW), null, String(userId));
    assert.equal(seeded.data.has(PENDING_PAYMENT_KEY), false);
  }
});

test('user ids are trimmed before persisting', () => {
  const storage = createStorage();
  writePendingPayment(
    { invoiceId: 'cs_test_123', userId: '  user-a  ', createdAt: NOW },
    storage,
    NOW
  );

  const record = readPendingPayment(storage, 'user-a', NOW);
  assert.equal(record.userId, 'user-a');
});

test('storage errors are non-fatal', () => {
  const throwingStorage = {
    getItem() {
      throw new Error('storage disabled');
    },
    setItem() {
      throw new Error('quota exceeded');
    },
    removeItem() {
      throw new Error('storage disabled');
    },
  };

  assert.doesNotThrow(() => readPendingPayment(throwingStorage, 7, NOW));
  assert.equal(readPendingPayment(throwingStorage, 7, NOW), null);
  assert.equal(
    writePendingPayment({ invoiceId: 'cs_test_123', userId: 7, createdAt: NOW }, throwingStorage, NOW),
    false
  );
  assert.doesNotThrow(() => clearPendingPayment(throwingStorage));
  assert.doesNotThrow(() => readPendingPayment(null, 7, NOW));
  assert.doesNotThrow(() => writePendingPayment({ invoiceId: 'cs_test_123', userId: 7 }, null, NOW));
});

test('wrong-user and corrupt records never leak invoice details', () => {
  const storage = createStorage();
  seedRecord(storage, { userId: 'user-a' });

  assert.equal(readPendingPayment(storage, 'user-b', NOW), null);

  const own = createStorage();
  seedRecord(own, { userId: 'user-a' });
  assert.notEqual(readPendingPayment(own, 'user-a', NOW), null);

  const corrupt = createStorage();
  corrupt.setItem(PENDING_PAYMENT_KEY, JSON.stringify({ invoiceId: 'ok_id', userId: 7 }));
  assert.equal(readPendingPayment(corrupt, 7, NOW), null);
  assert.equal(corrupt.data.has(PENDING_PAYMENT_KEY), false);
});

const frontendRoot = fileURLToPath(new URL('..', import.meta.url));
const paymentModalSource = readFileSync(
  fileURLToPath(new URL('../src/components/PaymentModal.jsx', import.meta.url)),
  'utf8'
);
const appSource = readFileSync(fileURLToPath(new URL('../src/App.jsx', import.meta.url)), 'utf8');

test('PaymentModal restores, persists, and clears the pending payment', () => {
  assert.match(paymentModalSource, /readPendingPayment\(undefined, userId\)/);
  assert.match(paymentModalSource, /writePendingPayment\(\{/);
  assert.match(paymentModalSource, /clearPendingPaymentIfMatches\(pendingInvoiceId\)/);
  assert.match(paymentModalSource, /startPolling\(record\.invoiceId, 0\)/);
  assert.equal(/clearPendingPayment\(/.test(paymentModalSource), false);
  assert.ok(frontendRoot);
});

test('resolveSelectedPack preserves valid selection and falls back safely when packs change', () => {
  const packs = [{ id: 'plus' }, { id: 'pro' }];
  assert.equal(resolveSelectedPack(packs, 'pro'), 'pro');
  assert.equal(resolveSelectedPack(packs, 'starter'), 'plus');
  assert.equal(resolveSelectedPack([], 'starter'), null);
  assert.equal(resolveSelectedPack(null, 'starter'), null);
});

test('PaymentModal replaces the purchase action with Done after success and focuses a pack card on Buy another pack', () => {
  assert.match(paymentModalSource, /onClick=\{status === 'paid' \? onClose : handlePurchase\}/);
  assert.match(paymentModalSource, /status === 'paid' \? \(\s*'Done'/);
  assert.match(paymentModalSource, /Buy another pack/);
  assert.match(paymentModalSource, /if \(status === 'paid'\) successRef\.current\?\.focus\(\)/);
  assert.match(paymentModalSource, /ref=\{successRef\}/);
  assert.match(paymentModalSource, /tabIndex=\{-1\}/);
  assert.match(paymentModalSource, /focusTimerRef\.current = setTimeout\(/);
  assert.match(paymentModalSource, /clearTimeout\(focusTimerRef\.current\)/);
  assert.match(paymentModalSource, /packButtonRefs\.current\[selectedPack\]/);
  assert.doesNotMatch(paymentModalSource, /purchaseButtonRef/);

  const purchaseIdx = paymentModalSource.indexOf('const handlePurchase = async () =>');
  const guardIdx = paymentModalSource.indexOf('if (!pack)', purchaseIdx);
  const pendingIdx = paymentModalSource.indexOf("setStatus('pending')", purchaseIdx);
  assert.ok(purchaseIdx > -1 && guardIdx > purchaseIdx && pendingIdx > guardIdx, 'missing pack must bail before setStatus("pending")');
});

test('PaymentModal unmount cleanup keeps the persisted record', () => {
  const cleanup = paymentModalSource.match(
    /return \(\) => \{\s*mountedRef\.current = false;\s*clearPolling\(\);\s*\}/
  );
  assert.notEqual(cleanup, null);
  assert.equal(cleanup[0].includes('clearPendingPayment'), false);
});

test('PaymentModal opens checkout only from the purchase handler', () => {
  const opens = paymentModalSource.match(/window\.open\(/g) || [];
  assert.equal(opens.length, 1);
});

test('App passes the user id and clears pending payment on logout', () => {
  assert.match(
    appSource,
    /<PaymentModal key=\{user\?\.id\} onClose=\{closePayment\} userId=\{user\?\.id\} \/>/
  );
  assert.match(appSource, /const handleLogout = useCallback\(\(\) => \{\s*clearPendingPayment\(\);/);
});
