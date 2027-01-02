import { Sparkles, Plus, X, Heart } from 'lucide-react';
import { useEffect, useRef, useState } from 'react';
import useDialogFocus from '../hooks/useDialogFocus.js';
import AvatarImage from './AvatarImage.jsx';

export default function Sidebar({
  characters = [],
  selectedCharacterId,
  onSelect,
  onCreate,
  onClose,
  isOpen,
  focusOnOpen = false,
  isLoading = false,
  hasLoadError = false,
}) {
  const sidebar = useRef(null);
  const [isMobileViewport, setIsMobileViewport] = useState(() =>
    typeof window !== 'undefined' && typeof window.matchMedia === 'function'
      ? window.matchMedia('(max-width: 768px)').matches
      : false
  );

  useEffect(() => {
    if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') return undefined;
    const mq = window.matchMedia('(max-width: 768px)');
    const onChange = (e) => setIsMobileViewport(e.matches);
    setIsMobileViewport(mq.matches);
    mq.addEventListener?.('change', onChange);
    return () => mq.removeEventListener?.('change', onChange);
  }, []);

  // On mobile viewports, treat open sidebar as a modal drawer with focus trap & restore
  useDialogFocus(sidebar, isOpen && isMobileViewport, onClose);

  useEffect(() => {
    if (focusOnOpen && !isMobileViewport) sidebar.current?.focus();
  }, [focusOnOpen, isMobileViewport]);

  const getInitial = (name) => {
    return name ? name.charAt(0).toUpperCase() : '?';
  };

  return (
    <aside
      id="app-sidebar"
      ref={sidebar}
      tabIndex={-1}
      role={isMobileViewport && isOpen ? 'dialog' : undefined}
      aria-modal={isMobileViewport && isOpen ? 'true' : undefined}
      aria-label="Characters"
      className={`sidebar ${isOpen ? 'open' : ''}`}
    >
      {/* Header */}
      <div className="sidebar-header">
        <div className="sidebar-logo" aria-hidden="true">
          <Sparkles size={20} />
        </div>
        <div style={{ flex: 1 }}>
          <h1 className="sidebar-title">AI Companion</h1>
          <div className="sidebar-subtitle">Your AI Friends</div>
        </div>
        {onClose && (
          <button
            type="button"
            className="sidebar-close-btn icon-btn"
            onClick={onClose}
            aria-label="Close sidebar"
            title="Close sidebar"
          >
            <X size={18} />
          </button>
        )}
      </div>

      {/* Character List */}
      <div className="sidebar-list">
        {isLoading && (
          <div aria-hidden="true">
            {[0, 1, 2].map((i) => (
              <div key={`skeleton-${i}`} className="character-card skeleton-card">
                <div className="character-avatar skeleton-avatar" />
                <div className="character-info">
                  <div className="skeleton-line skeleton-line-w70" />
                  <div className="skeleton-line skeleton-line-w50" />
                </div>
              </div>
            ))}
          </div>
        )}

        {!isLoading && !hasLoadError && characters.length === 0 && (
          <div
            style={{
              padding: '32px 16px',
              textAlign: 'center',
              color: 'var(--text-muted)',
              fontSize: '13px',
            }}
          >
            No characters yet. Create one to get started!
          </div>
        )}

        {characters.map((character, index) => (
          <button
            type="button"
            key={character.id}
            className={`character-card ${
              selectedCharacterId === character.id ? 'active' : ''
            }`}
            onClick={() => onSelect(character.id)}
            aria-pressed={selectedCharacterId === character.id}
            style={{ animationDelay: `${index * 50}ms` }}
          >
            <div className="character-avatar" aria-hidden="true">
              <AvatarImage
                src={character.avatar_url}
                className="character-avatar-img"
                fallback={character.avatar_emoji || getInitial(character.name)}
              />
            </div>
            <div className="character-info">
              <div className="character-name-row">
                <span className="character-name">{character.name}</span>
                {character.companion_mode && (
                  <span
                    className="character-companion-badge"
                    title={`Companion Mode · Lv. ${character.relationship?.affection_level ?? 1} ${character.relationship?.affection_label || 'Acquaintance'}`}
                  >
                    <Heart size={10} aria-hidden="true" />
                    Lv.{character.relationship?.affection_level ?? 1}
                  </span>
                )}
              </div>
              <div className="character-desc">
                {character.description || 'No description'}
              </div>
            </div>
          </button>
        ))}
      </div>

      {/* Footer — New Character */}
      <div className="sidebar-footer">
        <button type="button" className="new-character-btn" onClick={onCreate}>
          <Plus size={18} />
          New Character
        </button>
      </div>
    </aside>
  );
}
