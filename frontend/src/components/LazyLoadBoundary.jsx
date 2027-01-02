import { Component, Suspense, lazy, useRef } from 'react';
import { Loader, RotateCcw, X } from 'lucide-react';
import useDialogFocus from '../hooks/useDialogFocus.js';
import { createRetryableLazy, isChunkLoadError } from '../utils/lazyChunk.js';

/**
 * Create a React component backed by a retryable lazy importer.
 * Once loaded (or while a load is in flight), the underlying React.lazy
 * reference stays stable across renders and sibling `.reset()` calls unless
 * explicitly forced (`reset({ force: true })`); if the dynamic import fails,
 * the next render or boundary retry invokes `importer()` fresh.
 */
export function makeRetryableLazy(importer) {
  const handle = createRetryableLazy(importer, lazy);
  function RetryableLazyComponent(props) {
    const Comp = handle.getComponent();
    return <Comp {...props} />;
  }
  RetryableLazyComponent.reset = (options) => handle.reset(options);
  return RetryableLazyComponent;
}

function LazyDialogFallback({ label, variant, error, onClose, onRetry, onReload }) {
  const dialogRef = useRef(null);
  useDialogFocus(dialogRef, true, onClose);

  const isError = Boolean(error);
  const errorMessage = isChunkLoadError(error)
    ? `Could not load ${label}. Check your connection or reload if the app was updated.`
    : `Failed to load ${label}.`;

  const body = (
    <div
      ref={dialogRef}
      tabIndex={-1}
      className={
        variant === 'modal'
          ? 'payment-modal lazy-dialog-fallback'
          : 'settings-panel animate-slide-in-right lazy-dialog-fallback'
      }
      role="dialog"
      aria-modal="true"
      aria-label={isError ? `${label} load error` : `Loading ${label}`}
      onClick={(e) => e.stopPropagation()}
    >
      <div className={variant === 'modal' ? 'lazy-modal-header' : 'settings-header'}>
        <h2 className="settings-title">{label}</h2>
        {onClose && (
          <button
            type="button"
            className="icon-btn"
            onClick={onClose}
            aria-label={`Close ${label}`}
            title="Close"
          >
            <X size={20} aria-hidden="true" />
          </button>
        )}
      </div>

      <div className="lazy-fallback-body">
        {isError ? (
          <>
            <p className="payment-error" role="alert" style={{ margin: 0 }}>
              {errorMessage}
            </p>
            <div className="lazy-fallback-actions">
              <button type="button" className="btn btn-primary" onClick={onRetry}>
                <RotateCcw size={14} aria-hidden="true" /> Retry
              </button>
              <button type="button" className="btn btn-ghost" onClick={onReload}>
                Reload App
              </button>
            </div>
          </>
        ) : (
          <div className="lazy-loading-row">
            <Loader size={18} className="spin" aria-hidden="true" />
            <span role="status" aria-live="polite">Loading {label}…</span>
          </div>
        )}
      </div>
    </div>
  );

  if (variant === 'modal') {
    return (
      <div className="payment-modal-overlay" onClick={onClose}>
        {body}
      </div>
    );
  }
  return body;
}

function LazyInlineFallback({ label, error, onRetry, onReload }) {
  const isError = Boolean(error);
  const errorMessage = isChunkLoadError(error)
    ? `Could not load ${label}. Check your connection or reload if the app was updated.`
    : `Failed to load ${label}.`;

  if (isError) {
    return (
      <div className="lazy-inline-fallback lazy-inline-error">
        <p role="alert" style={{ margin: 0 }}>{errorMessage}</p>
        <div className="lazy-fallback-actions">
          <button type="button" className="btn btn-ghost" onClick={onRetry}>
            <RotateCcw size={14} aria-hidden="true" /> Retry
          </button>
          <button type="button" className="btn btn-ghost" onClick={onReload}>
            Reload App
          </button>
        </div>
      </div>
    );
  }

  return (
    <div className="lazy-inline-fallback">
      <Loader size={16} className="spin" aria-hidden="true" />
      <span role="status" aria-live="polite">Loading {label}…</span>
    </div>
  );
}

/**
 * Combined React Suspense + retryable chunk-load ErrorBoundary.
 *
 * - Supports `variant="drawer" | "modal" | "inline"`.
 * - Honors `visible={false}` (e.g. background-mounted AgentPanel) so no hidden
 *   loading/error overlay ever intercepts input or traps focus.
 * - Clears prior errors automatically whenever `resetKey` changes while errored.
 */
export default class LazyLoadBoundary extends Component {
  constructor(props) {
    super(props);
    this.state = { hasError: false, error: null, retryCount: 0, prevResetKey: props.resetKey };
  }

  static getDerivedStateFromError(error) {
    return { hasError: true, error };
  }

  static getDerivedStateFromProps(nextProps, prevState) {
    if (nextProps.resetKey !== prevState.prevResetKey) {
      if (prevState.hasError) {
        return {
          hasError: false,
          error: null,
          retryCount: prevState.retryCount + 1,
          prevResetKey: nextProps.resetKey,
        };
      }
      return { prevResetKey: nextProps.resetKey };
    }
    return null;
  }

  componentDidCatch(error, info) {
    console.error(`[LazyLoadBoundary:${this.props.label || 'chunk'}]`, error?.message || error, info);
  }

  handleRetry = () => {
    this.props.onRetry?.();
    this.setState((prev) => ({
      hasError: false,
      error: null,
      retryCount: prev.retryCount + 1,
    }));
  };

  handleReload = () => {
    window.location.reload();
  };

  render() {
    const {
      label = 'panel',
      variant = 'drawer',
      visible = true,
      onClose,
      children,
    } = this.props;
    const { hasError, error, retryCount } = this.state;

    if (hasError) {
      if (!visible) return null;
      if (variant === 'inline') {
        return (
          <LazyInlineFallback
            label={label}
            error={error}
            onRetry={this.handleRetry}
            onReload={this.handleReload}
          />
        );
      }
      return (
        <LazyDialogFallback
          label={label}
          variant={variant}
          error={error}
          onClose={onClose}
          onRetry={this.handleRetry}
          onReload={this.handleReload}
        />
      );
    }

    const suspenseFallback = !visible
      ? null
      : variant === 'inline'
        ? <LazyInlineFallback label={label} />
        : <LazyDialogFallback label={label} variant={variant} onClose={onClose} />;

    return (
      <Suspense key={retryCount} fallback={suspenseFallback}>
        {children}
      </Suspense>
    );
  }
}
