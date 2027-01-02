import { apiFetch, readErrorDetail } from '../api.js';
import { validateCheckoutUrl } from '../utils/streamAndUi.js';
import {
  classifyInvoiceStatus,
  clearPendingPaymentIfMatches,
  extractInvoiceId,
  formatInvoiceStatusMessage,
  getVisibilityResumeDelayMs,
  parseRetryAfterMs,
  readPendingPayment,
  resolveSelectedPack,
  shouldRetainPendingInvoice,
  writePendingPayment,
} from '../utils/paymentSession.js';
import useDialogFocus from '../hooks/useDialogFocus.js';
import { useState, useEffect, useRef, useCallback, useMemo } from 'react';
import { X, Zap, Check, Loader, CreditCard, DollarSign } from 'lucide-react';

const POLL_INTERVAL_MS = 4000;
const MAX_POLL_BACKOFF_MS = 60_000;
const MAX_POLL_ATTEMPTS = 150; // 10 minutes
const TRANSIENT_ERROR_HINT_THRESHOLD = 3;

const PACK_FEATURES = {
  starter: ['Credit/Debit, PayPal, BTC', 'No expiration'],
  plus: ['Bonus credits included', 'No expiration'],
  pro: ['Higher bonus tier', 'No expiration'],
  enterprise: ['Maximum bonus tier', 'No expiration'],
};

function buildPackList(serverPacks) {
  const entries = serverPacks && typeof serverPacks === 'object' ? Object.entries(serverPacks) : [];
  if (entries.length === 0) return DEFAULT_PACKS;
  return entries.map(([id, p]) => {
    const credits = Number(p.credits) || 0;
    const flashEst = Math.floor(credits / 0.05).toLocaleString();
    return {
      id,
      name: p.name || id,
      price_usd: Number(p.price_usd) || 0,
      credits,
      features: [`~${flashEst} Flash chats`, ...(PACK_FEATURES[id] || ['No expiration'])],
    };
  });
}

const DEFAULT_PACKS = [
  {
    id: 'starter',
    name: 'Starter Pack',
    price_usd: 5.00,
    credits: 500,
    features: ['~10,000 Flash chats', 'Credit/Debit, PayPal, BTC', 'No expiration'],
  },
  {
    id: 'plus',
    name: 'Plus Pack',
    price_usd: 20.00,
    credits: 2500,
    features: ['~50,000 Flash chats', 'Bonus credits included', 'No expiration'],
  },
  {
    id: 'pro',
    name: 'Pro Pack',
    price_usd: 75.00,
    credits: 10000,
    features: ['~200,000 Flash chats', 'Higher bonus tier', 'No expiration'],
  },
  {
    id: 'enterprise',
    name: 'Enterprise Pack',
    price_usd: 300.00,
    credits: 50000,
    features: ['~1,000,000 Flash chats', 'Maximum bonus tier', 'No expiration'],
  },
];

export default function PaymentModal({ onClose, userId }) {
  const [packs, setPacks] = useState(DEFAULT_PACKS);
  const [selectedPack, setSelectedPack] = useState('starter');
  const [paymentMethod, setPaymentMethod] = useState('stripe'); // stripe | paypal | btcpay
  const [balance, setBalance] = useState(null);
  const [balanceError, setBalanceError] = useState(false);
  const [invoice, setInvoice] = useState(null);
  const [status, setStatus] = useState('idle'); // idle | pending | paid | error
  const [error, setError] = useState('');
  const [pollHint, setPollHint] = useState('');
  const [isCheckingStatus, setIsCheckingStatus] = useState(false);
  const [isSettlingMock, setIsSettlingMock] = useState(false);

  const modalRef = useRef(null);
  const successRef = useRef(null);
  const errorRef = useRef(null);
  const packButtonRefs = useRef({});
  const focusTimerRef = useRef(null);
  const pollTimerRef = useRef(null);
  const abortRef = useRef(null);
  const activeInvoiceRef = useRef(null);
  const activeMethodRef = useRef('stripe');
  const pollAttemptsRef = useRef(0);
  const consecutiveErrorsRef = useRef(0);
  const retryAfterUntilRef = useRef(0);
  const prevStatusRef = useRef('idle');
  const mountedRef = useRef(true);

  useDialogFocus(modalRef, true, onClose);

  useEffect(() => {
    const prev = prevStatusRef.current;
    prevStatusRef.current = status;
    if (status === 'paid') successRef.current?.focus();
    else if (
      status === 'error' &&
      prev !== 'error' &&
      (!document.activeElement || document.activeElement === document.body)
    ) {
      errorRef.current?.focus();
    }
  }, [status]);

  useEffect(() => () => {
    if (focusTimerRef.current) {
      clearTimeout(focusTimerRef.current);
      focusTimerRef.current = null;
    }
  }, []);

  const clearPolling = useCallback(() => {
    activeInvoiceRef.current = null;
    consecutiveErrorsRef.current = 0;
    retryAfterUntilRef.current = 0;
    if (pollTimerRef.current) {
      clearTimeout(pollTimerRef.current);
      pollTimerRef.current = null;
    }
    if (abortRef.current) {
      abortRef.current.abort();
      abortRef.current = null;
    }
    if (mountedRef.current) {
      setIsCheckingStatus(false);
    }
  }, []);

  // Separate from clearPolling: unmount/close keeps the persisted invoice so it
  // can be restored on reopen. Only settled/explicitly cancelled payments drop it,
  // and only when the stored record still belongs to this invoice.
  const clearPersistedPending = useCallback((pendingInvoiceId) => {
    clearPendingPaymentIfMatches(pendingInvoiceId);
  }, []);

  const fetchBalance = useCallback(async () => {
    try {
      const res = await apiFetch('/api/payments/balance');
      if (!mountedRef.current) return;
      if (res.ok) {
        const data = await res.json();
        setBalance(data.credits_exact ?? data.credits ?? 0);
        setBalanceError(false);
      } else {
        setBalanceError(true);
        setError((prev) => prev || `Could not load balance (HTTP ${res.status}).`);
      }
    } catch (err) {
      console.error('Failed to fetch balance', err);
      if (mountedRef.current) {
        setBalanceError(true);
      }
    }
  }, []);

  useEffect(() => {
    mountedRef.current = true;
    fetchBalance();

    // Sync credit pack pricing/credits from backend source of truth
    apiFetch('/api/payments/credit-packs')
      .then((res) => (res.ok ? res.json() : null))
      .then((data) => {
        if (mountedRef.current && data?.packs) {
          const nextPacks = buildPackList(data.packs);
          setPacks(nextPacks);
          setSelectedPack((current) => resolveSelectedPack(nextPacks, current) || current);
        }
      })
      .catch(() => {
        // Keep static defaults if offline
      });

    return () => {
      mountedRef.current = false;
      clearPolling();
    };
  }, [fetchBalance, clearPolling]);

  const schedulePoll = useCallback((invoiceId, delayMs = POLL_INTERVAL_MS) => {
    const runPoll = async () => {
      pollTimerRef.current = null;
      if (!mountedRef.current || activeInvoiceRef.current !== invoiceId) return;
      if (document.hidden) return;

      if (pollAttemptsRef.current >= MAX_POLL_ATTEMPTS) {
        clearPolling();
        if (mountedRef.current) {
          setPollHint('');
          setStatus('error');
          setError(
            'Payment verification timed out. If you completed payment, click Check Status Now or reopen this dialog to check again.'
          );
        }
        return;
      }

      pollAttemptsRef.current += 1;
      const controller = new AbortController();
      abortRef.current = controller;
      setIsCheckingStatus(true);
      let nextDelayMs = POLL_INTERVAL_MS;

      try {
        const res = await apiFetch(`/api/payments/invoice/${encodeURIComponent(invoiceId)}`, {
          signal: controller.signal,
        });
        if (!mountedRef.current || activeInvoiceRef.current !== invoiceId) return;

        if (!res.ok) {
          if (res.status === 429) {
            nextDelayMs = parseRetryAfterMs(
              res.headers?.get?.('retry-after'),
              POLL_INTERVAL_MS,
              MAX_POLL_BACKOFF_MS
            );
            retryAfterUntilRef.current = Date.now() + nextDelayMs;
            const waitSeconds = Math.max(1, Math.ceil(nextDelayMs / 1000));
            setPollHint(`Checking status too frequently — retrying automatically in ${waitSeconds}s.`);
          } else if (res.status >= 400 && res.status < 500) {
            const detail = await readErrorDetail(res, 'Could not verify payment status');
            if (!mountedRef.current || activeInvoiceRef.current !== invoiceId) return;
            if (!shouldRetainPendingInvoice({ httpStatus: res.status })) {
              clearPersistedPending(invoiceId);
              setInvoice(null);
            }
            clearPolling();
            if (mountedRef.current) {
              setPollHint('');
              setStatus('error');
              setError(detail);
            }
            return;
          } else {
            consecutiveErrorsRef.current += 1;
            if (consecutiveErrorsRef.current >= TRANSIENT_ERROR_HINT_THRESHOLD) {
              setPollHint('Having trouble reaching the server; still checking…');
            }
          }
        } else {
          consecutiveErrorsRef.current = 0;
          retryAfterUntilRef.current = 0;
          setPollHint('');
          const data = await res.json();
          if (!mountedRef.current || activeInvoiceRef.current !== invoiceId) return;
          const s = (data.status || '').toLowerCase();
          const outcome = classifyInvoiceStatus(s);
          if (outcome === 'paid') {
            clearPolling();
            clearPersistedPending(invoiceId);
            setStatus('paid');
            fetchBalance();
            return;
          }
          if (outcome === 'terminal') {
            clearPolling();
            clearPersistedPending(invoiceId);
            setInvoice(null);
            setStatus('error');
            setError(formatInvoiceStatusMessage(s, activeMethodRef.current));
            return;
          }
        }
      } catch (err) {
        if (err.name === 'AbortError') return;
        if (mountedRef.current && activeInvoiceRef.current === invoiceId) {
          consecutiveErrorsRef.current += 1;
          if (consecutiveErrorsRef.current >= TRANSIENT_ERROR_HINT_THRESHOLD) {
            setPollHint('Having trouble reaching the server; still checking…');
          }
        }
      } finally {
        if (abortRef.current === controller) {
          abortRef.current = null;
        }
        if (mountedRef.current) {
          setIsCheckingStatus(false);
        }
      }

      if (mountedRef.current && activeInvoiceRef.current === invoiceId && !document.hidden) {
        pollTimerRef.current = setTimeout(runPoll, nextDelayMs);
      }
    };

    pollTimerRef.current = setTimeout(runPoll, delayMs);
  }, [clearPolling, clearPersistedPending, fetchBalance]);

  const startPolling = useCallback((invoiceId, delayMs = POLL_INTERVAL_MS, method = null) => {
    clearPolling();
    activeInvoiceRef.current = invoiceId;
    if (method) activeMethodRef.current = method;
    pollAttemptsRef.current = 0;
    schedulePoll(invoiceId, delayMs);
  }, [clearPolling, schedulePoll]);

  // Reopening the modal restores a pending invoice for the same user and checks
  // it immediately. The checkout URL is shown as a link, never auto-opened.
  const knownPackIds = useMemo(() => new Set(DEFAULT_PACKS.map((p) => p.id)), []);
  useEffect(() => {
    const record = readPendingPayment(undefined, userId);
    if (!record) return;

    if (record.packId && knownPackIds.has(record.packId)) {
      setSelectedPack(record.packId);
    }
    if (record.method) {
      setPaymentMethod(record.method);
      activeMethodRef.current = record.method;
    }
    setInvoice({
      invoice_id: record.invoiceId,
      checkout_url: record.checkoutUrl || undefined,
      mock: record.mock,
      method: record.method || undefined,
    });
    setStatus('pending');
    startPolling(record.invoiceId, 0, record.method);
  }, [userId, knownPackIds, startPolling]);

  // Resume polling when the user returns from the external checkout tab,
  // preserving any active 429 Retry-After backoff window.
  useEffect(() => {
    const onVisibilityChange = () => {
      const invoiceId = activeInvoiceRef.current;
      if (!document.hidden && invoiceId && !pollTimerRef.current && !abortRef.current) {
        schedulePoll(invoiceId, getVisibilityResumeDelayMs(retryAfterUntilRef.current));
      }
    };
    document.addEventListener('visibilitychange', onVisibilityChange);
    return () => document.removeEventListener('visibilitychange', onVisibilityChange);
  }, [schedulePoll]);

  const focusSelectedPackCard = useCallback(() => {
    if (focusTimerRef.current) {
      clearTimeout(focusTimerRef.current);
    }
    focusTimerRef.current = setTimeout(() => {
      focusTimerRef.current = null;
      if (!mountedRef.current) return;
      const target =
        packButtonRefs.current[selectedPack] ||
        Object.values(packButtonRefs.current).find(Boolean);
      target?.focus();
    }, 0);
  }, [selectedPack]);

  const handleCancelPending = useCallback(() => {
    const pendingInvoiceId = activeInvoiceRef.current || extractInvoiceId(invoice);
    clearPolling();
    clearPersistedPending(pendingInvoiceId);
    setStatus('idle');
    setInvoice(null);
    setPollHint('');
    setError('');
    focusSelectedPackCard();
  }, [clearPolling, clearPersistedPending, invoice, focusSelectedPackCard]);

  const handleBuyAnother = useCallback(() => {
    clearPolling();
    setStatus('idle');
    setInvoice(null);
    setPollHint('');
    setError('');
    focusSelectedPackCard();
  }, [clearPolling, focusSelectedPackCard]);

  const handleCheckStatusNow = useCallback(() => {
    const currentInvoiceId = activeInvoiceRef.current || extractInvoiceId(invoice);
    if (!currentInvoiceId || isCheckingStatus || isSettlingMock) return;
    retryAfterUntilRef.current = 0;
    setError('');
    setPollHint('');
    setStatus('pending');
    startPolling(currentInvoiceId, 0, invoice?.method || activeMethodRef.current || paymentMethod);
  }, [invoice, isCheckingStatus, isSettlingMock, paymentMethod, startPolling]);

  const handlePurchase = async () => {
    if (focusTimerRef.current) {
      clearTimeout(focusTimerRef.current);
      focusTimerRef.current = null;
    }
    const pack = packs.find((p) => p.id === selectedPack);
    if (!pack) {
      setError('Please select a valid credit pack.');
      return;
    }

    setError('');
    setPollHint('');
    setStatus('pending');
    setInvoice(null);
    clearPolling();

    const controller = new AbortController();
    abortRef.current = controller;

    try {
      let endpoint = '';
      if (paymentMethod === 'stripe') {
        endpoint = '/api/payments/stripe/checkout';
      } else if (paymentMethod === 'paypal') {
        endpoint = '/api/payments/paypal/create-order';
      } else if (paymentMethod === 'btcpay') {
        endpoint = '/api/payments/btcpay/invoice';
      }

      const res = await apiFetch(endpoint, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ pack_id: selectedPack }),
        signal: controller.signal,
      });

      if (!res.ok) {
        throw new Error(await readErrorDetail(res, 'Failed to create payment session'));
      }
      const data = await res.json();
      if (!mountedRef.current) return;

      const nextInvoiceId = extractInvoiceId(data);
      if (!nextInvoiceId) {
        setInvoice(null);
        setStatus('error');
        setError('Payment provider did not return a usable invoice ID. Please try again.');
        return;
      }

      const checkoutUrl = validateCheckoutUrl(data.checkout_url || data.payment_url);
      const nextIsMock = Boolean(
        data.mock === true || data.mode === 'mock' || String(nextInvoiceId).includes('-mock-')
      );

      setInvoice({ ...data, method: paymentMethod });
      activeMethodRef.current = paymentMethod;

      if (checkoutUrl) {
        window.open(checkoutUrl, '_blank', 'noopener,noreferrer');
      }

      writePendingPayment({
        invoiceId: nextInvoiceId,
        checkoutUrl,
        mock: nextIsMock,
        packId: selectedPack,
        method: paymentMethod,
        createdAt: Date.now(),
        userId,
      });
      startPolling(nextInvoiceId, POLL_INTERVAL_MS, paymentMethod);
    } catch (err) {
      if (err.name !== 'AbortError' && mountedRef.current) {
        setError(err.message || 'Purchase checkout failed');
        setStatus('error');
      }
    } finally {
      if (abortRef.current === controller) {
        abortRef.current = null;
      }
    }
  };

  const invoiceId = extractInvoiceId(invoice);
  const safeCheckoutUrl = validateCheckoutUrl(invoice?.checkout_url || invoice?.payment_url);
  const isMockInvoice = Boolean(
    invoice &&
    (invoice.mock === true || invoice.mode === 'mock' || String(invoiceId || '').includes('-mock-'))
  );

  const handleSimulateMockSettle = async () => {
    if (!invoiceId || isSettlingMock) return;
    setIsSettlingMock(true);
    setError('');
    try {
      const res = await apiFetch('/api/payments/mock/settle', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ invoice_id: invoiceId }),
      });
      if (!res.ok) {
        throw new Error(await readErrorDetail(res, 'Mock payment settlement failed'));
      }
      if (mountedRef.current) {
        setStatus('paid');
        clearPolling();
        clearPersistedPending(invoiceId);
        fetchBalance();
      }
    } catch (err) {
      if (mountedRef.current) {
        setError(err.message || 'Mock payment settlement failed');
      }
    } finally {
      if (mountedRef.current) setIsSettlingMock(false);
    }
  };

  const isPending = status === 'pending';
  const isRecoverablePending = status === 'error' && Boolean(invoiceId);

  return (
    <div className="payment-modal-overlay" onClick={onClose}>
      <div
        ref={modalRef}
        tabIndex={-1}
        className="payment-modal"
        role="dialog"
        aria-modal="true"
        aria-labelledby="payment-modal-title"
        onClick={(e) => e.stopPropagation()}
      >
        <button type="button" className="payment-close" onClick={onClose} aria-label="Close payment modal">
          <X size={20} />
        </button>
        <h2 id="payment-modal-title" className="payment-title">
          <DollarSign size={22} /> Buy Credit Packs
        </h2>

        <div style={{
          background: 'var(--bg-glass-hover)',
          padding: '10px 15px',
          borderRadius: 'var(--radius-md)',
          border: '1px solid var(--border-glass)',
          display: 'flex',
          justifyContent: 'space-between',
          alignItems: 'center',
          fontSize: '14px',
        }}>
          <span>Your Balance:</span>
          <strong>
            {balance !== null
              ? `${balance} Credits ($${(Number(balance) / 100).toFixed(2)})`
              : balanceError
                ? 'Unavailable'
                : 'Loading…'}
          </strong>
        </div>

        {error && <div ref={errorRef} tabIndex={-1} className="payment-error" role="alert">{error}</div>}

        <div className="payment-plans">
          {packs.map((pack) => (
            <button
              ref={(el) => {
                if (el) packButtonRefs.current[pack.id] = el;
                else delete packButtonRefs.current[pack.id];
              }}
              type="button"
              key={pack.id}
              className={`payment-plan-card ${selectedPack === pack.id ? 'selected' : ''}`}
              onClick={() => !isPending && setSelectedPack(pack.id)}
              disabled={isPending || status === 'paid'}
              aria-pressed={selectedPack === pack.id}
            >
              <div className="payment-plan-header">
                <span className="payment-plan-name">{pack.name}</span>
                <Zap
                  size={16}
                  className="payment-plan-zap"
                  style={{ color: selectedPack === pack.id ? 'var(--text-accent)' : 'var(--text-muted)' }}
                />
              </div>
              <div className="payment-plan-price">${pack.price_usd.toFixed(2)}</div>
              <div style={{ fontSize: '12px', color: 'var(--text-secondary)', fontWeight: 'bold' }}>
                {pack.credits} Credits
              </div>
              <ul className="payment-features" style={{ margin: 0, padding: 0 }}>
                {pack.features.map((f, i) => (
                  <li key={i} style={{ fontSize: '11px', display: 'flex', alignItems: 'center', gap: '5px' }}>
                    <Check size={10} /> {f}
                  </li>
                ))}
              </ul>
            </button>
          ))}
        </div>

        <div style={{ marginTop: '10px' }} role="group" aria-label="Select Payment Method">
          <span className="settings-field-label">Select Payment Method</span>
          <div style={{ display: 'grid', gridTemplateColumns: 'repeat(3, 1fr)', gap: '10px', marginTop: '5px' }}>
            <button
              type="button"
              disabled={isPending || status === 'paid'}
              aria-pressed={paymentMethod === 'stripe'}
              onClick={() => setPaymentMethod('stripe')}
              style={{
                display: 'flex',
                flexDirection: 'column',
                alignItems: 'center',
                gap: '8px',
                padding: '10px',
                borderRadius: 'var(--radius-md)',
                background: paymentMethod === 'stripe' ? 'var(--bg-glass-hover)' : 'var(--bg-glass)',
                border: paymentMethod === 'stripe' ? '2px solid var(--accent-tertiary)' : '1px solid var(--border-glass)',
                color: 'var(--text-primary)',
                cursor: isPending || status === 'paid' ? 'not-allowed' : 'pointer',
                opacity: isPending || status === 'paid' ? 0.6 : 1,
              }}
            >
              <CreditCard size={20} />
              <span style={{ fontSize: '12px' }}>Stripe (Cards)</span>
            </button>
            <button
              type="button"
              disabled={isPending || status === 'paid'}
              aria-pressed={paymentMethod === 'paypal'}
              onClick={() => setPaymentMethod('paypal')}
              style={{
                display: 'flex',
                flexDirection: 'column',
                alignItems: 'center',
                gap: '8px',
                padding: '10px',
                borderRadius: 'var(--radius-md)',
                background: paymentMethod === 'paypal' ? 'var(--bg-glass-hover)' : 'var(--bg-glass)',
                border: paymentMethod === 'paypal' ? '2px solid var(--accent-tertiary)' : '1px solid var(--border-glass)',
                color: 'var(--text-primary)',
                cursor: isPending || status === 'paid' ? 'not-allowed' : 'pointer',
                opacity: isPending || status === 'paid' ? 0.6 : 1,
              }}
            >
              <span style={{ fontSize: '20px', lineHeight: 1 }} aria-hidden="true">🅿️</span>
              <span style={{ fontSize: '12px' }}>PayPal</span>
            </button>
            <button
              type="button"
              disabled={isPending || status === 'paid'}
              aria-pressed={paymentMethod === 'btcpay'}
              onClick={() => setPaymentMethod('btcpay')}
              style={{
                display: 'flex',
                flexDirection: 'column',
                alignItems: 'center',
                gap: '8px',
                padding: '10px',
                borderRadius: 'var(--radius-md)',
                background: paymentMethod === 'btcpay' ? 'var(--bg-glass-hover)' : 'var(--bg-glass)',
                border: paymentMethod === 'btcpay' ? '2px solid var(--accent-tertiary)' : '1px solid var(--border-glass)',
                color: 'var(--text-primary)',
                cursor: isPending || status === 'paid' ? 'not-allowed' : 'pointer',
                opacity: isPending || status === 'paid' ? 0.6 : 1,
              }}
            >
              <span style={{ fontSize: '20px', lineHeight: 1 }} aria-hidden="true">⚡</span>
              <span style={{ fontSize: '12px' }}>Bitcoin / Crypto</span>
            </button>
          </div>
        </div>

        <button
          type="button"
          onClick={status === 'paid' ? onClose : handlePurchase}
          disabled={isPending}
          className="settings-save-btn"
          style={{ width: '100%', marginTop: '15px', padding: '12px', justifyContent: 'center' }}
        >
          {isPending ? (
            <>
              <Loader size={18} className="spin" />
              <span style={{ marginLeft: '10px' }}>Waiting for payment...</span>
            </>
          ) : status === 'paid' ? (
            'Done'
          ) : (
            'Purchase Credits'
          )}
        </button>

        {(isPending || isRecoverablePending) && invoice && (
          <div
            className="payment-status payment-pending"
            style={{ marginTop: '10px', padding: '10px', background: 'var(--bg-glass-hover)', border: '1px solid var(--border-glass)', borderRadius: 'var(--radius-md)' }}
          >
            <div role="status" aria-live="polite">
              <div style={{ display: 'flex', alignItems: 'center', gap: '8px' }}>
                {isPending && <Loader size={16} className="spin" aria-hidden="true" />}
                <strong>{isPending ? 'Payment Pending...' : 'Pending Payment — Re-check Available'}</strong>
              </div>
              {pollHint && isPending && (
                <p style={{ fontSize: '12px', margin: '5px 0 0 0', color: 'var(--warning)' }}>
                  {pollHint}
                </p>
              )}
            </div>
            <p style={{ fontSize: '12px', margin: '5px 0 0 0', color: 'var(--text-secondary)' }}>
              Order/Invoice ID: {invoiceId}
            </p>
            {safeCheckoutUrl && (
              <a
                href={safeCheckoutUrl}
                target="_blank"
                rel="noopener noreferrer"
                style={{ fontSize: '12px', display: 'block', marginTop: '5px', color: 'var(--text-accent)', fontWeight: 'bold', textDecoration: 'underline' }}
              >
                Click here if the payment page did not open automatically.
              </a>
            )}
            <div style={{ display: 'flex', gap: '8px', marginTop: '10px', flexWrap: 'wrap' }}>
              <button
                type="button"
                className="btn btn-ghost"
                onClick={handleCheckStatusNow}
                aria-disabled={isCheckingStatus || isSettlingMock}
                style={{
                  flex: 1,
                  ...(isCheckingStatus || isSettlingMock ? { opacity: 0.6, cursor: 'not-allowed' } : null),
                }}
              >
                {isCheckingStatus ? 'Checking…' : 'Check Status Now'}
              </button>
              {isMockInvoice && (
                <button
                  type="button"
                  className="btn btn-primary"
                  onClick={handleSimulateMockSettle}
                  disabled={isSettlingMock}
                  style={{ flex: 1 }}
                >
                  {isSettlingMock ? 'Settling...' : 'Simulate Payment (Dev)'}
                </button>
              )}
              <button
                type="button"
                className="btn btn-ghost"
                onClick={handleCancelPending}
                disabled={isSettlingMock}
                style={{ flex: 1 }}
              >
                Cancel &amp; Change Pack
              </button>
            </div>
          </div>
        )}

        {status === 'paid' && (
          <>
          <div
            ref={successRef}
            tabIndex={-1}
            role="status"
            aria-live="polite"
            className="payment-status payment-paid"
            style={{
              marginTop: '10px',
              padding: '12px',
              background: 'rgba(16, 185, 129, 0.15)',
              border: '1px solid var(--success)',
              borderRadius: 'var(--radius-md)',
              display: 'flex',
              flexDirection: 'row',
              alignItems: 'center',
              gap: '10px',
            }}
          >
            <Check size={20} style={{ color: 'var(--success)', flexShrink: 0 }} />
            <div>
              <strong>Payment Successful!</strong>
              <p style={{ fontSize: '12px', margin: '3px 0 0 0' }}>Your account has been credited.</p>
            </div>
          </div>
          <button type="button" className="btn btn-ghost" onClick={handleBuyAnother} style={{ marginTop: '10px' }}>
            Buy another pack
          </button>
          </>
        )}
      </div>
    </div>
  );
}
