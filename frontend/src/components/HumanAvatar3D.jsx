import { useState, useEffect, useCallback } from 'react';
import usePrefersReducedMotion from '../hooks/usePrefersReducedMotion.js';
import { classifyAvatarUrl } from '../utils/avatarUrl.js';
import { normalizeAction } from '../utils/avatarMotion.js';
import LazyLoadBoundary, { makeRetryableLazy } from './LazyLoadBoundary.jsx';

const Avatar3DScene = makeRetryableLazy(() => import('./Avatar3DScene.jsx'));

/**
 * Lightweight avatar host shell (zero Three.js imports).
 * Renders 2D portrait images directly and lazy-loads Avatar3DScene (Three.js + R3F)
 * only when a 3D GLB or procedural avatar is actually displayed.
 */
export default function HumanAvatar3D({
  avatarUrl = null,
  emotion = 'neutral',
  action = null,
  amplitudeRef,
  isStreaming = false,
  isPaused = false,
  isCompanion = false,
  stageMode = false,
  characterName,
}) {
  const [useFallback, setUseFallback] = useState(false);
  const [webglLost, setWebglLost] = useState(false);
  const prefersReducedMotion = usePrefersReducedMotion();

  useEffect(() => {
    setUseFallback(false);
    setWebglLost(false);
  }, [avatarUrl]);

  const handleError = useCallback((e) => {
    const msg = e?.message || e?.error?.message || (typeof e === 'string' ? e : '') || '(no error object)';
    // eslint-disable-next-line no-console
    console.error('[AVATAR_FALLBACK] reason:', msg, e);
    setUseFallback(true);
  }, []);

  const handleContextLost = useCallback(() => setWebglLost(true), []);
  const handleContextRestored = useCallback(() => setWebglLost(false), []);

  const effectiveUrl = useFallback ? null : avatarUrl;
  const effectivePaused = isPaused || prefersReducedMotion;

  const avatarKind = classifyAvatarUrl(effectiveUrl);
  const isGlbUrl = avatarKind === 'glb';
  const isImageUrl = avatarKind === 'image';

  if (isImageUrl) {
    const emotionColors = {
      neutral: 'var(--accent-primary)',
      happy: 'var(--success)',
      warm: '#f472b6',
      playful: '#ec4899',
      excited: '#f59e0b',
      sad: '#6366f1',
      angry: 'var(--danger)',
      thinking: 'var(--accent-secondary)',
    };
    const glowColor = emotionColors[emotion] || emotionColors.neutral;
    const activeActionName = normalizeAction(action).name;

    return (
      <div className="avatar-canvas-wrapper">
        <div
          className={`avatar-portrait ${stageMode ? 'avatar-portrait-stage' : ''} ${isStreaming ? 'avatar-portrait-streaming' : ''} ${effectivePaused ? 'avatar-portrait-paused' : ''}`}
          data-avatar-action={activeActionName || undefined}
          style={{ '--avatar-glow-color': glowColor }}
        >
          <div className="avatar-portrait-ring" />
          <img
            src={effectiveUrl}
            alt={characterName ? `${characterName} avatar` : 'Character avatar'}
            className="avatar-portrait-img"
            onError={handleError}
          />
          {isStreaming && (
            <div className="avatar-portrait-thinking" aria-hidden="true">
              <span /><span /><span />
            </div>
          )}
        </div>
      </div>
    );
  }

  if (webglLost) {
    return (
      <div className="avatar-canvas-wrapper">
        <div className="avatar-error" role="status">
          <span aria-hidden="true">🎭</span>
          <p>{characterName ? `${characterName} — WebGL context lost` : 'WebGL context lost'}</p>
          <button type="button" className="avatar-retry-btn" onClick={() => setWebglLost(false)}>
            Retry 3D View
          </button>
        </div>
      </div>
    );
  }

  return (
    <div className="avatar-canvas-wrapper" onContextMenu={(e) => e.preventDefault()}>
      <LazyLoadBoundary
        label="3D avatar"
        variant="inline"
        resetKey={effectiveUrl || 'procedural'}
        onRetry={Avatar3DScene.reset}
      >
        <Avatar3DScene
          effectiveUrl={effectiveUrl}
          isGlbUrl={isGlbUrl}
          emotion={emotion}
          action={action}
          amplitudeRef={amplitudeRef}
          isStreaming={isStreaming}
          effectivePaused={effectivePaused}
          isCompanion={isCompanion}
          stageMode={stageMode}
          characterName={characterName}
          onError={handleError}
          onContextLost={handleContextLost}
          onContextRestored={handleContextRestored}
        />
      </LazyLoadBoundary>
    </div>
  );
}
