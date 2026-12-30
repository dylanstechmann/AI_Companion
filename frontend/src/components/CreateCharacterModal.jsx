import { apiFetch } from '../api.js';
import useDialogFocus from '../hooks/useDialogFocus.js';
import CharacterPersonaFields from './CharacterPersonaFields.jsx';
import { useState, useEffect, useRef } from 'react';
import { X, Loader, Cpu, Save } from 'lucide-react';

export default function CreateCharacterModal({ onClose, onCreate }) {
  const [name, setName] = useState('');
  const [description, setDescription] = useState('');
  const [systemPrompt, setSystemPrompt] = useState('You are a helpful AI assistant.');
  const [appearanceDescription, setAppearanceDescription] = useState('');
  const [companionMode, setCompanionMode] = useState(false);
  const [showPersonaOptions, setShowPersonaOptions] = useState(false);
  const [voiceId, setVoiceId] = useState('');
  const [modelOverride, setModelOverride] = useState('');
  const [greeting, setGreeting] = useState('');
  const [starterPromptsText, setStarterPromptsText] = useState('');
  const [browserVoices, setBrowserVoices] = useState([]);
  const [generateImmediately, setGenerateImmediately] = useState(false);
  const [isSubmitting, setIsSubmitting] = useState(false);
  const [userBalance, setUserBalance] = useState(null);
  const [error, setError] = useState('');

  const modalRef = useRef(null);
  const errorAlertRef = useRef(null);
  const userEditedAutoGenerateRef = useRef(false);

  useEffect(() => {
    if (!error) return;
    if (errorAlertRef.current?.scrollIntoView) {
      errorAlertRef.current.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
    } else if (modalRef.current) {
      modalRef.current.scrollTop = 0;
    }
  }, [error]);
  const costCredits = 4.4;
  const hasEnoughBalance = userBalance !== null && userBalance >= costCredits;

  useDialogFocus(modalRef, true, onClose, { disableEscape: isSubmitting });

  useEffect(() => {
    const controller = new AbortController();
    const fetchBalance = async () => {
      try {
        const res = await apiFetch('/api/payments/balance', { signal: controller.signal });
        if (res.ok && !controller.signal.aborted) {
          const data = await res.json();
          setUserBalance(data.credits_exact ?? data.credits ?? 0);
        } else if (!controller.signal.aborted) {
          setUserBalance(0);
        }
      } catch (err) {
        if (err.name !== 'AbortError') {
          console.error('Failed to fetch balance:', err);
          if (!controller.signal.aborted) setUserBalance(0);
        }
      }
    };
    fetchBalance();

    return () => {
      controller.abort();
    };
  }, []);

  useEffect(() => {
    if (typeof window === 'undefined' || !('speechSynthesis' in window)) return undefined;
    const loadVoices = () => setBrowserVoices(window.speechSynthesis.getVoices() || []);
    loadVoices();
    window.speechSynthesis.addEventListener?.('voiceschanged', loadVoices);
    return () => {
      window.speechSynthesis.removeEventListener?.('voiceschanged', loadVoices);
    };
  }, []);

  // Auto-check generate checkbox only while user has not manually toggled it
  useEffect(() => {
    if (userEditedAutoGenerateRef.current) return;
    if (appearanceDescription.trim() && hasEnoughBalance) {
      setGenerateImmediately(true);
    } else {
      setGenerateImmediately(false);
    }
  }, [appearanceDescription, hasEnoughBalance]);

  const handleSubmit = async (e) => {
    e.preventDefault();
    if (!name.trim()) {
      setError('Name is required.');
      return;
    }
    if (!description.trim()) {
      setError('Description is required.');
      return;
    }
    if (!systemPrompt.trim()) {
      setError('System prompt is required.');
      return;
    }

    setIsSubmitting(true);
    setError('');

    try {
      await onCreate({
        name: name.trim(),
        description: description.trim(),
        system_prompt: systemPrompt.trim(),
        appearance_description: appearanceDescription.trim(),
        companion_mode: companionMode,
        voice_id: voiceId.trim(),
        model_override: modelOverride.trim(),
        greeting: greeting.trim(),
        starter_prompts: starterPromptsText.split('\n'),
      }, generateImmediately && hasEnoughBalance);
    } catch (err) {
      setError(err.message || 'Failed to create character.');
      setIsSubmitting(false);
    }
  };

  return (
    <div className="payment-modal-overlay" onClick={() => !isSubmitting && onClose?.()}>
      <div
        ref={modalRef}
        tabIndex={-1}
        className="payment-modal"
        role="dialog"
        aria-modal="true"
        aria-labelledby="create-character-title"
        onClick={(e) => e.stopPropagation()}
        style={{ maxWidth: '550px' }}
      >
        <button
          type="button"
          className="payment-close"
          onClick={onClose}
          disabled={isSubmitting}
          aria-label="Close modal"
        >
          <X size={20} />
        </button>

        <h2 id="create-character-title" className="payment-title" style={{ display: 'flex', alignItems: 'center', gap: '8px' }}>
          <Cpu size={22} /> Create New Character
        </h2>

        {error && (
          <div ref={errorAlertRef} className="payment-error" role="alert" style={{ margin: '0 0 10px 0' }}>
            {error}
          </div>
        )}

        <form onSubmit={handleSubmit} style={{ display: 'flex', flexDirection: 'column', gap: '15px' }}>
          <div className="settings-field">
            <label htmlFor="create-char-name" className="settings-field-label">Name</label>
            <input
              id="create-char-name"
              type="text"
              className="settings-input"
              placeholder="e.g. Maya"
              value={name}
              onChange={(e) => setName(e.target.value)}
              disabled={isSubmitting}
              required
            />
          </div>

          <div className="settings-field">
            <label htmlFor="create-char-desc" className="settings-field-label">Short Description</label>
            <input
              id="create-char-desc"
              type="text"
              className="settings-input"
              placeholder="e.g. Deep thinker and friendly coding assistant"
              value={description}
              onChange={(e) => setDescription(e.target.value)}
              disabled={isSubmitting}
              required
            />
          </div>

          <div className="settings-field">
            <label htmlFor="create-char-prompt" className="settings-field-label">System Prompt (AI Persona)</label>
            <textarea
              id="create-char-prompt"
              className="settings-textarea scrollbar-custom"
              style={{ height: '90px' }}
              placeholder="Define how the AI companion should behave, speak, and respond..."
              value={systemPrompt}
              onChange={(e) => setSystemPrompt(e.target.value)}
              disabled={isSubmitting}
              required
            />
          </div>

          <div className="settings-field">
            <label htmlFor="create-char-appearance" className="settings-field-label">Appearance Description (Optional)</label>
            <textarea
              id="create-char-appearance"
              className="settings-textarea scrollbar-custom"
              style={{ height: '80px' }}
              placeholder="Describe what they look like (e.g. 'A professional woman in her late 20s, smiling, dark curly hair, studio lighting')."
              value={appearanceDescription}
              onChange={(e) => setAppearanceDescription(e.target.value)}
              disabled={isSubmitting}
            />
          </div>

          {appearanceDescription.trim() && (
            <div style={{
              background: 'var(--bg-glass-hover)',
              padding: '12px',
              borderRadius: 'var(--radius-md)',
              border: '1px solid var(--border-glass)',
              display: 'flex',
              flexDirection: 'column',
              gap: '8px',
            }}>
              <label htmlFor="create-char-generate-avatar" style={{ display: 'flex', alignItems: 'center', gap: '8px', cursor: 'pointer', fontSize: '13px', fontWeight: 'bold' }}>
                <input
                  id="create-char-generate-avatar"
                  type="checkbox"
                  checked={generateImmediately}
                  onChange={(e) => {
                    userEditedAutoGenerateRef.current = true;
                    setGenerateImmediately(e.target.checked);
                  }}
                  disabled={isSubmitting || !hasEnoughBalance}
                />
                Generate AI Avatar immediately
              </label>
              <div style={{ display: 'flex', justifyContent: 'space-between', fontSize: '11px', color: 'var(--text-secondary)', paddingLeft: '20px' }}>
                <span>Cost: {costCredits} Credits</span>
                <span>Your Balance: {userBalance === null ? 'Loading…' : `${userBalance} Credits`}</span>
              </div>
              {userBalance !== null && !hasEnoughBalance && (
                <span style={{ fontSize: '11px', color: 'var(--danger-text)', paddingLeft: '20px' }}>
                  Insufficient balance to generate avatar immediately. (Needs {costCredits} credits)
                </span>
              )}
            </div>
          )}

          <div className="settings-companion-card">
            <label htmlFor="create-char-companion-mode" className="settings-companion-checkbox">
              <input
                id="create-char-companion-mode"
                type="checkbox"
                checked={companionMode}
                onChange={(e) => setCompanionMode(e.target.checked)}
                disabled={isSubmitting}
              />
              <span>Enable Companion Mode</span>
            </label>
            <p className="settings-hint">
              Tracks an opt-in affection level (1–5) for your account as you chat and reflects your closeness in replies.
            </p>
          </div>

          <CharacterPersonaFields
            idPrefix="create-char"
            toggleLabel="Voice, Model, Greeting & Quick Prompts (Optional)"
            isOpen={showPersonaOptions}
            onToggle={() => setShowPersonaOptions((prev) => !prev)}
            voiceId={voiceId}
            onVoiceIdChange={setVoiceId}
            modelOverride={modelOverride}
            onModelOverrideChange={setModelOverride}
            greeting={greeting}
            onGreetingChange={setGreeting}
            starterPromptsText={starterPromptsText}
            onStarterPromptsChange={setStarterPromptsText}
            browserVoices={browserVoices}
            disabled={isSubmitting}
          />

          <button
            type="submit"
            disabled={isSubmitting}
            className="settings-save-btn"
            style={{ width: '100%', marginTop: '10px', padding: '12px', justifyContent: 'center' }}
          >
            {isSubmitting ? (
              <>
                <Loader size={18} className="spin" />
                <span style={{ marginLeft: '10px' }}>
                  {generateImmediately && hasEnoughBalance ? 'Generating character & AI avatar...' : 'Creating character...'}
                </span>
              </>
            ) : (
              <>
                <Save size={18} />
                <span style={{ marginLeft: '10px' }}>Create Character</span>
              </>
            )}
          </button>
        </form>
      </div>
    </div>
  );
}
