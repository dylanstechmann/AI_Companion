import { apiFetch, readErrorDetail } from '../api.js';
import {
  buildAvatarAppearanceUpdatePayload,
  formatStarterPromptsInput,
  normalizeRelationship,
  validateStarterPromptsInput,
} from '../utils/companion.js';
import {
  CLOUD_VOICES,
  loadVoiceSettings,
  normalizeCloudVoice,
  saveVoiceSetting,
} from '../utils/voiceSettings.js';
import {
  INITIAL_HEALTH_SNAPSHOT,
  normalizeHealthSnapshot,
} from '../utils/healthStatus.js';
import useDialogFocus from '../hooks/useDialogFocus.js';
import usePrefersReducedMotion from '../hooks/usePrefersReducedMotion.js';
import AvatarImage from './AvatarImage.jsx';
import CharacterPersonaFields from './CharacterPersonaFields.jsx';
import { useState, useEffect, useCallback, useRef } from 'react';
import {
  X,
  Save,
  Server,
  Cpu,
  Volume2,
  Loader,
  Sparkles,
  Bell,
  Heart,
  RotateCcw,
} from 'lucide-react';

function urlBase64ToUint8Array(base64String) {
  const padding = '='.repeat((4 - (base64String.length % 4)) % 4);
  const base64 = (base64String + padding).replace(/-/g, '+').replace(/_/g, '/');
  const rawData = atob(base64);
  const outputArray = new Uint8Array(rawData.length);
  for (let i = 0; i < rawData.length; i++) {
    outputArray[i] = rawData.charCodeAt(i);
  }
  return outputArray;
}

export default function SettingsPanel({
  character,
  health,
  healthSnapshot,
  isRefreshingHealth = false,
  onRefreshHealth,
  initialSection = null,
  onClose,
  onUpdateCharacter,
}) {
  const [sttMode, setSttMode] = useState('local');
  const [charData, setCharData] = useState(null);
  const [starterPromptsText, setStarterPromptsText] = useState('');
  const [showPersonaOptions, setShowPersonaOptions] = useState(false);
  const [isGeneratingAvatar, setIsGeneratingAvatar] = useState(false);
  const [isSaving, setIsSaving] = useState(false);
  const [confirmResetRel, setConfirmResetRel] = useState(false);
  const [isResettingRel, setIsResettingRel] = useState(false);
  const [balance, setBalance] = useState(null);
  const [panelError, setPanelError] = useState(null);
  const [panelNotice, setPanelNotice] = useState(null);
  const prefersReducedMotion = usePrefersReducedMotion();

  const resolvedHealthSnapshot =
    healthSnapshot ||
    (health
      ? normalizeHealthSnapshot({
          ok: health.status !== 'error',
          httpStatus: health.status === 'error' ? 503 : 200,
          payload: health,
        })
      : INITIAL_HEALTH_SNAPSHOT);

  // TTS & voice settings (stored separately for cloud vs browser voices)
  const [ttsEnabled, setTtsEnabled] = useState(true);
  const [ttsMode, setTtsMode] = useState('browser');
  const [ttsVoice, setTtsVoice] = useState('alloy');
  const [ttsVoiceURI, setTtsVoiceURI] = useState('');
  const [ttsRate, setTtsRate] = useState(1.0);
  const [ttsStreamBrowser, setTtsStreamBrowser] = useState(true);
  const [ttsStreamCloud, setTtsStreamCloud] = useState(false);
  const companionSwitchRef = useRef(null);
  const resetRelBtnRef = useRef(null);
  const cancelResetBtnRef = useRef(null);
  const [voiceBargeIn, setVoiceBargeIn] = useState(true);
  const [browserVoices, setBrowserVoices] = useState([]);

  // Web Push notification state
  const [vapidConfig, setVapidConfig] = useState({ configured: false, public_key: '' });
  const [pushBusy, setPushBusy] = useState(false);
  const [pushSubscribed, setPushSubscribed] = useState(false);

  const panelRef = useRef(null);
  const systemHealthRef = useRef(null);
  useDialogFocus(panelRef, true, onClose, { disableEscape: isSaving || isGeneratingAvatar });

  useEffect(() => {
    if (initialSection === 'health' && systemHealthRef.current?.scrollIntoView) {
      systemHealthRef.current.scrollIntoView({
        block: 'start',
        behavior: prefersReducedMotion ? 'auto' : 'smooth',
      });
    }
  }, [initialSection, prefersReducedMotion]);

  // Load config, balance, and VAPID public key (health is shared from App via useHealthStatus)
  useEffect(() => {
    const controller = new AbortController();

    apiFetch('/api/config', { signal: controller.signal })
      .then(async (res) => {
        if (!res.ok) throw new Error(await readErrorDetail(res, 'Failed to load config'));
        return res.json();
      })
      .then((data) => {
        if (!controller.signal.aborted) {
          setSttMode(data.stt_mode || data.STT_MODE || 'local');
        }
      })
      .catch((err) => {
        if (err.name !== 'AbortError') console.error('Failed to load config:', err);
      });

    apiFetch('/api/payments/balance', { signal: controller.signal })
      .then((res) => (res.ok ? res.json() : null))
      .then((data) => {
        if (data && !controller.signal.aborted) {
          setBalance(data.credits_exact ?? data.credits ?? 0);
        }
      })
      .catch(() => {});

    apiFetch('/api/notifications/vapid-public-key', { signal: controller.signal })
      .then((res) => (res.ok ? res.json() : null))
      .then((data) => {
        if (data && !controller.signal.aborted) {
          setVapidConfig({
            configured: Boolean(data.configured),
            public_key: data.public_key || '',
          });
        }
      })
      .catch(() => {});

    if ('serviceWorker' in navigator && 'PushManager' in window) {
      navigator.serviceWorker.ready
        .then((reg) => reg.pushManager.getSubscription())
        .then((sub) => {
          if (!controller.signal.aborted) setPushSubscribed(Boolean(sub));
        })
        .catch(() => {});
    }

    return () => controller.abort();
  }, []);

  // Load TTS settings from localStorage (migrating any legacy browser voiceURI stored in tts_voice)
  useEffect(() => {
    const voices =
      typeof window !== 'undefined' && 'speechSynthesis' in window
        ? window.speechSynthesis.getVoices()
        : [];
    const loaded = loadVoiceSettings({ browserVoices: voices });
    setTtsEnabled(loaded.enabled);
    setTtsMode(loaded.mode);
    setTtsVoice(loaded.voice);
    setTtsVoiceURI(loaded.voiceURI);
    setTtsRate(loaded.rate);
    setTtsStreamBrowser(loaded.streamBrowser);
    setTtsStreamCloud(loaded.streamCloud);
    setVoiceBargeIn(loaded.bargeIn);

    if ('speechSynthesis' in window) {
      const loadVoices = () => {
        setBrowserVoices(window.speechSynthesis.getVoices());
      };
      loadVoices();
      window.speechSynthesis.addEventListener?.('voiceschanged', loadVoices);
      return () => {
        window.speechSynthesis.removeEventListener?.('voiceschanged', loadVoices);
      };
    }
    return undefined;
  }, []);

  useEffect(() => {
    if (character) {
      setCharData({ ...character });
      setStarterPromptsText(formatStarterPromptsInput(character.starter_prompts));
      const hasCustomPersona = Boolean(
        (character.voice_id && character.voice_id.trim()) ||
        (character.model_override && character.model_override.trim()) ||
        (character.greeting && character.greeting.trim()) ||
        (Array.isArray(character.starter_prompts) && character.starter_prompts.length > 0)
      );
      setShowPersonaOptions(hasCustomPersona);
      setConfirmResetRel(false);
    }
  }, [character?.id]);

  // A reply can update affection while this panel is open. Take only that change, so
  // unsaved edits stay in the form.
  useEffect(() => {
    if (!character) return;
    setCharData((prev) =>
      prev?.id === character.id ? { ...prev, relationship: character.relationship } : prev
    );
  }, [character?.id, character?.relationship]);

  const handleConfigSave = async (key, value) => {
    setPanelError(null);
    try {
      const res = await apiFetch('/api/config', {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ [key]: value }),
      });
      if (!res.ok) {
        setPanelError(await readErrorDetail(res, 'Failed to update configuration'));
        return;
      }
      if (key === 'STT_MODE' || key === 'stt_mode') setSttMode(value);
    } catch (err) {
      console.error('Failed to update config', err);
      setPanelError(err.message || 'Failed to update configuration');
    }
  };

  const handleTTSSave = useCallback((key, value) => {
    saveVoiceSetting(key, value);
  }, []);

  const handleTtsEnabledChange = (enabled) => {
    setTtsEnabled(enabled);
    handleTTSSave('tts_enabled', enabled);
  };

  const handleTtsModeChange = (mode) => {
    setTtsMode(mode);
    handleTTSSave('tts_mode', mode);
    if (mode === 'cloud') {
      const normalized = normalizeCloudVoice(ttsVoice, ttsVoiceURI, browserVoices);
      if (normalized !== ttsVoice) {
        setTtsVoice(normalized);
        handleTTSSave('tts_voice', normalized);
      }
    }
  };

  const handleTtsStreamBrowserChange = (enabled) => {
    setTtsStreamBrowser(enabled);
    handleTTSSave('tts_stream', enabled);
  };

  const handleTtsStreamCloudChange = (enabled) => {
    setTtsStreamCloud(enabled);
    handleTTSSave('tts_stream_cloud', enabled);
  };

  const handleVoiceBargeInChange = (enabled) => {
    setVoiceBargeIn(enabled);
    handleTTSSave('voice_barge_in', enabled);
  };

  const handleTtsVoiceSelection = (val) => {
    if (ttsMode === 'cloud') {
      setTtsVoice(val);
      handleTTSSave('tts_voice', val);
    } else {
      setTtsVoiceURI(val);
      handleTTSSave('tts_voiceURI', val);
    }
  };

  const handleTtsRateChange = (rate) => {
    setTtsRate(rate);
    handleTTSSave('tts_rate', rate);
  };

  const saveCharacterToServer = async (data, promptsRaw = starterPromptsText) => {
    const cleanName = (data.name || '').trim();
    const cleanPrompt = (data.system_prompt || '').trim();
    if (!cleanName) {
      throw new Error('Name is required.');
    }
    if (!cleanPrompt) {
      throw new Error('System prompt is required.');
    }
    const starterPromptValidation = validateStarterPromptsInput(promptsRaw);
    if (starterPromptValidation.error) {
      setShowPersonaOptions(true);
      throw new Error(starterPromptValidation.error);
    }
    const res = await apiFetch(`/api/characters/${data.id}`, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        name: cleanName,
        description: data.description,
        system_prompt: cleanPrompt,
        avatar_url: data.avatar_url,
        avatar_3d_url: data.avatar_3d_url,
        appearance_description: data.appearance_description,
        companion_mode: Boolean(data.companion_mode),
        voice_id: (data.voice_id || '').trim(),
        model_override: (data.model_override || '').trim(),
        greeting: (data.greeting || '').trim(),
        starter_prompts: starterPromptValidation.prompts,
      }),
    });
    if (!res.ok) {
      throw new Error(await readErrorDetail(res, 'Failed to save character'));
    }
    return res.json();
  };

  const handleCharSave = async () => {
    if (!charData) return;
    setIsSaving(true);
    setPanelError(null);
    setPanelNotice(null);
    try {
      const updated = await saveCharacterToServer(charData);
      if (onUpdateCharacter) onUpdateCharacter(updated);
      if (onClose) onClose();
    } catch (err) {
      console.error('Failed to save character', err);
      setPanelError(err.message || 'Network error while saving character.');
    } finally {
      setIsSaving(false);
    }
  };

  const handleResetRelationship = async () => {
    if (!charData?.id) return;
    setIsResettingRel(true);
    setPanelError(null);
    setPanelNotice(null);
    try {
      const res = await apiFetch(`/api/characters/${charData.id}/relationship`, {
        method: 'DELETE',
      });
      if (!res.ok) {
        throw new Error(await readErrorDetail(res, 'Could not reset affection progress'));
      }
      const freshRel = await res.json();
      setCharData((prev) => ({ ...prev, relationship: freshRel }));
      onUpdateCharacter?.({ ...character, relationship: freshRel });
      setConfirmResetRel(false);
      setPanelNotice('Affection progress reset to Level 1.');
    } catch (err) {
      console.error('Failed to reset relationship', err);
      setPanelError(err.message || 'Could not reset affection progress.');
    } finally {
      setIsResettingRel(false);
    }
  };

  const handleGenerateAvatar = async () => {
    const appearancePayload = buildAvatarAppearanceUpdatePayload(charData?.appearance_description);
    if (!charData?.id || !appearancePayload) {
      setPanelError('Please specify what the character looks like first.');
      return;
    }
    setPanelError(null);
    setPanelNotice(null);
    setIsGeneratingAvatar(true);
    try {
      // Save only appearance_description first so backend generates from latest text
      // without silently committing or reverting unrelated unsaved character edits.
      const saveRes = await apiFetch(`/api/characters/${charData.id}`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(appearancePayload),
      });
      if (!saveRes.ok) {
        throw new Error(await readErrorDetail(saveRes, 'Failed to save appearance description'));
      }
      const saved = await saveRes.json();
      setCharData((prev) =>
        prev
          ? {
              ...prev,
              appearance_description: saved.appearance_description,
              avatar_url: saved.avatar_url,
            }
          : saved
      );
      onUpdateCharacter?.(saved);
      const response = await apiFetch(`/api/characters/${saved.id}/generate-avatar`, {
        method: 'POST',
      });
      if (!response.ok) {
        throw new Error(await readErrorDetail(response, 'Could not generate avatar'));
      }
      const data = await response.json();
      setCharData((prev) => (prev ? { ...prev, avatar_url: data.avatar_url } : prev));
      onUpdateCharacter?.({ ...saved, avatar_url: data.avatar_url });
      setPanelNotice('Avatar generated successfully.');
    } catch (err) {
      console.error(err);
      setPanelError(err.message || 'Failed to generate avatar.');
    } finally {
      setIsGeneratingAvatar(false);
    }
  };

  const handleEnablePush = async () => {
    if (!('serviceWorker' in navigator && 'PushManager' in window)) {
      setPanelError('Web Push is not supported in this browser.');
      return;
    }
    if (!vapidConfig.configured || !vapidConfig.public_key) {
      setPanelError('Web Push is not configured on the server.');
      return;
    }
    setPanelError(null);
    setPanelNotice(null);
    setPushBusy(true);
    try {
      const permission = await Notification.requestPermission();
      if (permission !== 'granted') {
        throw new Error('Notification permission was denied.');
      }
      const reg = await navigator.serviceWorker.ready;
      const existing = await reg.pushManager.getSubscription();
      const subscription = existing || await reg.pushManager.subscribe({
        userVisibleOnly: true,
        applicationServerKey: urlBase64ToUint8Array(vapidConfig.public_key),
      });
      const subJson = subscription.toJSON();
      const res = await apiFetch('/api/notifications/subscribe', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          endpoint: subscription.endpoint,
          keys: {
            p256dh: subJson.keys?.p256dh || '',
            auth: subJson.keys?.auth || '',
          },
        }),
      });
      if (!res.ok) {
        throw new Error(await readErrorDetail(res, 'Failed to register push subscription'));
      }
      setPushSubscribed(true);
      setPanelNotice('Push notifications enabled.');
    } catch (err) {
      setPanelError(err.message || 'Could not enable push notifications.');
    } finally {
      setPushBusy(false);
    }
  };

  const handleTestPush = async () => {
    setPanelError(null);
    setPanelNotice(null);
    setPushBusy(true);
    try {
      const res = await apiFetch('/api/notifications/test', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          title: 'AI Companion',
          body: 'Push notifications are working!',
        }),
      });
      if (!res.ok) {
        throw new Error(await readErrorDetail(res, 'Test notification failed'));
      }
      const data = await res.json();
      setPanelNotice(`Sent test notification (${data.sent_count ?? 0} delivered).`);
    } catch (err) {
      setPanelError(err.message || 'Could not send test notification.');
    } finally {
      setPushBusy(false);
    }
  };

  const pushSupported = typeof window !== 'undefined' && 'serviceWorker' in navigator && 'PushManager' in window;

  return (
    <div
      ref={panelRef}
      tabIndex={-1}
      className="settings-panel animate-slide-in-right"
      role="dialog"
      aria-modal="true"
      aria-labelledby="settings-panel-title"
    >
      <div className="settings-header">
        <h2 id="settings-panel-title" className="settings-title">Settings</h2>
        <button
          type="button"
          onClick={onClose}
          disabled={isSaving || isGeneratingAvatar}
          className="icon-btn"
          title="Close settings"
          aria-label="Close settings"
        >
          <X size={20} />
        </button>
      </div>

      {panelError && (
        <div className="error-banner" role="alert">
          <span>{panelError}</span>
          <button
            type="button"
            className="error-banner-close"
            onClick={() => setPanelError(null)}
            aria-label="Dismiss error"
          >
            <X size={16} />
          </button>
        </div>
      )}

      {panelNotice && (
        <div className="settings-notice" role="status" style={{ margin: '8px 16px 0' }}>
          {panelNotice}
        </div>
      )}

      <div className="settings-body scrollbar-custom">

        {/* ── TTS Settings ──────────────────────────────────────── */}
        <section className="settings-section">
          <h3 className="settings-section-title">
            <Volume2 size={14} /> Text-to-Speech
          </h3>

          <div className="settings-row">
            <label htmlFor="settings-tts-enabled" className="settings-label">Enable TTS</label>
            <button
              id="settings-tts-enabled"
              type="button"
              role="switch"
              aria-checked={ttsEnabled}
              className={`toggle-btn ${ttsEnabled ? 'toggle-on' : ''}`}
              onClick={() => handleTtsEnabledChange(!ttsEnabled)}
              title={ttsEnabled ? 'TTS is on' : 'TTS is off'}
            >
              <span className="toggle-slider" />
            </button>
          </div>

          {ttsEnabled && (
            <>
              <div className="settings-row">
                <span className="settings-label">TTS Engine</span>
                <div className="toggle-group">
                  <button
                    type="button"
                    aria-pressed={ttsMode === 'browser'}
                    className={`toggle-option ${ttsMode === 'browser' ? 'active' : ''}`}
                    onClick={() => handleTtsModeChange('browser')}
                  >
                    Browser
                  </button>
                  <button
                    type="button"
                    aria-pressed={ttsMode === 'cloud'}
                    className={`toggle-option ${ttsMode === 'cloud' ? 'active' : ''}`}
                    onClick={() => handleTtsModeChange('cloud')}
                  >
                    Cloud
                  </button>
                </div>
              </div>

              <div className="settings-field">
                <label htmlFor="settings-tts-voice" className="settings-field-label">Voice</label>
                <select
                  id="settings-tts-voice"
                  className="settings-select"
                  value={ttsMode === 'cloud' ? ttsVoice : ttsVoiceURI}
                  onChange={(e) => handleTtsVoiceSelection(e.target.value)}
                >
                  {ttsMode === 'cloud' ? (
                    CLOUD_VOICES.map((v) => (
                      <option key={v.value} value={v.value}>{v.label}</option>
                    ))
                  ) : (
                    <>
                      <option value="">Browser Default</option>
                      {browserVoices.map((v) => (
                        <option key={v.voiceURI} value={v.voiceURI}>
                          {v.name} ({v.lang})
                        </option>
                      ))}
                    </>
                  )}
                </select>
                {ttsMode === 'browser' && browserVoices.length === 0 && (
                  <p className="settings-hint">No voices detected. Your browser may not support TTS.</p>
                )}
                {ttsMode === 'cloud' && (
                  <p className="settings-hint">Cloud TTS requires a TTS API key configured on the backend.</p>
                )}
              </div>

              <div className="settings-field">
                <label htmlFor="settings-tts-rate" className="settings-field-label">
                  Speed: {ttsRate.toFixed(1)}x
                </label>
                <input
                  id="settings-tts-rate"
                  type="range"
                  className="settings-slider"
                  min="0.5"
                  max="2.0"
                  step="0.1"
                  value={ttsRate}
                  onChange={(e) => handleTtsRateChange(parseFloat(e.target.value))}
                />
              </div>

              {ttsMode === 'browser' ? (
                <div className="settings-field">
                  <div className="settings-row">
                    <label htmlFor="settings-tts-stream-browser" className="settings-label">
                      Stream speech live
                    </label>
                    <button
                      id="settings-tts-stream-browser"
                      type="button"
                      role="switch"
                      aria-checked={ttsStreamBrowser}
                      aria-describedby="settings-tts-stream-browser-hint"
                      className={`toggle-btn ${ttsStreamBrowser ? 'toggle-on' : ''}`}
                      onClick={() => handleTtsStreamBrowserChange(!ttsStreamBrowser)}
                      title={ttsStreamBrowser ? 'Stream browser speech is on' : 'Stream browser speech is off'}
                    >
                      <span className="toggle-slider" />
                    </button>
                  </div>
                  <p id="settings-tts-stream-browser-hint" className="settings-hint">
                    Speaks completed sentences while the reply is still streaming (free in-browser voice).
                  </p>
                </div>
              ) : (
                <div className="settings-field">
                  <div className="settings-row">
                    <label htmlFor="settings-tts-stream-cloud" className="settings-label">
                      Stream cloud speech
                    </label>
                    <button
                      id="settings-tts-stream-cloud"
                      type="button"
                      role="switch"
                      aria-checked={ttsStreamCloud}
                      aria-describedby="settings-tts-stream-cloud-hint"
                      className={`toggle-btn ${ttsStreamCloud ? 'toggle-on' : ''}`}
                      onClick={() => handleTtsStreamCloudChange(!ttsStreamCloud)}
                      title={ttsStreamCloud ? 'Stream cloud speech is on' : 'Stream cloud speech is off'}
                    >
                      <span className="toggle-slider" />
                    </button>
                  </div>
                  <p id="settings-tts-stream-cloud-hint" className="settings-hint">
                    Starts Cloud TTS while streaming with look-ahead prefetching. Off by default because each spoken chunk is a separate Cloud TTS request (0.8 credits).
                  </p>
                </div>
              )}
            </>
          )}

          <div className="settings-field">
            <div className="settings-row">
              <label htmlFor="settings-voice-barge-in" className="settings-label">
                Voice barge-in
              </label>
              <button
                id="settings-voice-barge-in"
                type="button"
                role="switch"
                aria-checked={voiceBargeIn}
                aria-label="Allow voice barge-in during replies"
                className={`toggle-btn ${voiceBargeIn ? 'toggle-on' : ''}`}
                onClick={() => handleVoiceBargeInChange(!voiceBargeIn)}
                title={voiceBargeIn ? 'Voice barge-in is on' : 'Voice barge-in is off'}
              >
                <span className="toggle-slider" />
              </button>
            </div>
            <p className="settings-hint">
              When hands-free mic is on, sustained speech interrupts active generation and speech so you can cut in naturally.
            </p>
          </div>
        </section>

        <hr className="settings-divider" />

        {/* ── Push Notifications ────────────────────────────────── */}
        <section className="settings-section">
          <h3 className="settings-section-title">
            <Bell size={14} /> Notifications
          </h3>
          {!pushSupported ? (
            <p className="settings-hint">Web Push notifications are not supported in this browser.</p>
          ) : !vapidConfig.configured ? (
            <p className="settings-hint">Web Push is disabled (VAPID keys are not configured on the server).</p>
          ) : (
            <div style={{ display: 'flex', gap: '8px', flexWrap: 'wrap' }}>
              <button
                type="button"
                className="settings-save-btn"
                onClick={handleEnablePush}
                disabled={pushBusy}
                style={{ margin: 0, width: 'auto' }}
              >
                {pushBusy ? <Loader size={14} className="spin" /> : <Bell size={14} />}
                {pushSubscribed ? 'Refresh Push Subscription' : 'Enable Push Notifications'}
              </button>
              {pushSubscribed && (
                <button
                  type="button"
                  className="btn btn-ghost"
                  onClick={handleTestPush}
                  disabled={pushBusy}
                >
                  Send Test
                </button>
              )}
            </div>
          )}
        </section>

        <hr className="settings-divider" />

        {/* ── System Config ─────────────────────────────────────── */}
        <section className="settings-section">
          <h3 className="settings-section-title">
            <Server size={14} aria-hidden="true" /> System Configuration
          </h3>

          <div ref={systemHealthRef} className="settings-health-card">
            <div className="settings-health-header">
              <span className="settings-field-label" style={{ margin: 0 }}>System Health</span>
              {onRefreshHealth && (
                <button
                  type="button"
                  className="btn btn-ghost settings-health-refresh-btn"
                  aria-disabled={isRefreshingHealth}
                  style={isRefreshingHealth ? { opacity: 0.6, cursor: 'not-allowed' } : undefined}
                  onClick={() => {
                    if (isRefreshingHealth) return;
                    onRefreshHealth();
                  }}
                >
                  {isRefreshingHealth ? (
                    <Loader size={13} className="spin" aria-hidden="true" />
                  ) : (
                    <RotateCcw size={13} aria-hidden="true" />
                  )}
                  {isRefreshingHealth ? 'Refreshing…' : 'Refresh Status'}
                </button>
              )}
            </div>
            <div className="settings-health-row">
              <span className="settings-label">Backend &amp; Database (SQLite)</span>
              <span className={`settings-badge badge-${resolvedHealthSnapshot.backendBadge.tone}`}>
                {resolvedHealthSnapshot.backendBadge.label}
              </span>
            </div>
            <div className="settings-health-row">
              <span className="settings-label">Semantic Memory (ChromaDB)</span>
              <span className={`settings-badge badge-${resolvedHealthSnapshot.memoryBadge.tone}`}>
                {resolvedHealthSnapshot.memoryBadge.label}
              </span>
            </div>
            <p className="settings-hint" role="status" aria-live="polite" style={{ margin: 0 }}>
              {resolvedHealthSnapshot.summary}
            </p>
          </div>

          <div className="settings-field">
            <span className="settings-field-label">
              STT Mode
              <span className={`settings-badge ${resolvedHealthSnapshot.gpuAvailable ? 'badge-success' : 'badge-warning'}`}>
                {resolvedHealthSnapshot.gpuAvailable ? 'GPU Available' : 'CPU Only'}
              </span>
            </span>
            <div className="toggle-group">
              <button
                type="button"
                aria-pressed={sttMode === 'local'}
                className={`toggle-option ${sttMode === 'local' ? 'active' : ''}`}
                onClick={() => handleConfigSave('stt_mode', 'local')}
              >
                Local Whisper
              </button>
              <button
                type="button"
                aria-pressed={sttMode === 'cloud'}
                className={`toggle-option ${sttMode === 'cloud' ? 'active' : ''}`}
                onClick={() => handleConfigSave('stt_mode', 'cloud')}
              >
                Cloud API
              </button>
            </div>
            <p className="settings-hint">
              Local runs on your machine (GPU if available). Cloud requires STT_API_KEY and STT_BASE_URL configured on the backend. Applies until backend restart; set STT_MODE in .env to persist.
            </p>
          </div>
        </section>

        <hr className="settings-divider" />

        {/* ── Character Editor ──────────────────────────────────── */}
        {charData && (
          <section className="settings-section">
            <h3 className="settings-section-title">
              <Cpu size={14} /> Character Editor
            </h3>

            {charData.is_default && (
              <div className="settings-notice">
                This is a default character. You can customize its persona and appearance.
              </div>
            )}

            <div className="settings-field">
              <label htmlFor="settings-char-name" className="settings-field-label">Name</label>
              <input
                id="settings-char-name"
                type="text"
                className="settings-input"
                value={charData.name}
                onChange={(e) => setCharData({ ...charData, name: e.target.value })}
              />
            </div>

            <div className="settings-field">
              <label htmlFor="settings-char-desc" className="settings-field-label">Description (UI only)</label>
              <input
                id="settings-char-desc"
                type="text"
                className="settings-input"
                value={charData.description}
                onChange={(e) => setCharData({ ...charData, description: e.target.value })}
              />
            </div>

            <div className="settings-field">
              <label htmlFor="settings-char-prompt" className="settings-field-label">System Prompt (AI Persona)</label>
              <textarea
                id="settings-char-prompt"
                className="settings-textarea scrollbar-custom"
                value={charData.system_prompt}
                onChange={(e) => setCharData({ ...charData, system_prompt: e.target.value })}
              />
            </div>

            {(() => {
              const rel = normalizeRelationship(charData.relationship);
              const hasProgress = rel.affection_score > 0 || rel.interaction_count > 0;
              return (
                <div className="settings-companion-card">
                  <div className="settings-row">
                    <label htmlFor="settings-char-companion-mode" className="settings-label settings-companion-label">
                      <Heart size={14} aria-hidden="true" /> Companion Mode
                    </label>
                    <button
                      ref={companionSwitchRef}
                      id="settings-char-companion-mode"
                      type="button"
                      role="switch"
                      aria-checked={Boolean(charData.companion_mode)}
                      className={`toggle-btn ${charData.companion_mode ? 'toggle-on' : ''}`}
                      onClick={() =>
                        setCharData({ ...charData, companion_mode: !charData.companion_mode })
                      }
                      title={charData.companion_mode ? 'Companion Mode is on' : 'Companion Mode is off'}
                    >
                      <span className="toggle-slider" />
                    </button>
                  </div>
                  <p className="settings-hint">
                    Tracks an affection level (1–5) per account as you chat and reflects your closeness in replies. Turning it off pauses updates without erasing progress. Click Save Character below to apply changes.
                  </p>
                  {(charData.companion_mode || hasProgress) && (
                    <div className="settings-companion-summary">
                      <div className="settings-companion-stats">
                        <strong>
                          Lv. {rel.affection_level} · {rel.affection_label}
                        </strong>
                        <span>
                          {rel.affection_score}/100 · {rel.interaction_count} exchange
                          {rel.interaction_count === 1 ? '' : 's'}
                          {rel.streak_days >= 2 ? ` · ${rel.streak_days}d streak` : ''}
                        </span>
                      </div>
                      {hasProgress && !confirmResetRel && (
                        <button
                          ref={resetRelBtnRef}
                          type="button"
                          className="btn btn-ghost settings-companion-reset-btn"
                          onClick={() => {
                            setConfirmResetRel(true);
                            requestAnimationFrame(() => cancelResetBtnRef.current?.focus());
                          }}
                          disabled={isResettingRel}
                        >
                          <RotateCcw size={13} aria-hidden="true" /> Reset Affection
                        </button>
                      )}
                      {hasProgress && confirmResetRel && (
                        <div className="settings-companion-confirm" role="group" aria-label="Confirm affection reset">
                          <button
                            type="button"
                            className="btn settings-companion-reset-btn settings-companion-reset-confirm"
                            onClick={async () => {
                              await handleResetRelationship();
                              requestAnimationFrame(() => companionSwitchRef.current?.focus());
                            }}
                            disabled={isResettingRel}
                            aria-label={isResettingRel ? 'Resetting affection…' : 'Confirm Reset'}
                          >
                            {isResettingRel ? (
                              <>
                                <Loader size={13} className="spin" aria-hidden="true" /> Resetting…
                              </>
                            ) : (
                              'Confirm Reset'
                            )}
                          </button>
                          <button
                            ref={cancelResetBtnRef}
                            type="button"
                            className="btn btn-ghost settings-companion-reset-btn"
                            onClick={() => {
                              setConfirmResetRel(false);
                              requestAnimationFrame(() => resetRelBtnRef.current?.focus());
                            }}
                            disabled={isResettingRel}
                          >
                            Cancel
                          </button>
                        </div>
                      )}
                    </div>
                  )}
                </div>
              );
            })()}

            <CharacterPersonaFields
              idPrefix="settings-char"
              toggleLabel="Voice, Model, Greeting & Quick Prompts"
              isOpen={showPersonaOptions}
              onToggle={() => setShowPersonaOptions((prev) => !prev)}
              voiceId={charData.voice_id || ''}
              onVoiceIdChange={(val) => setCharData({ ...charData, voice_id: val })}
              modelOverride={charData.model_override || ''}
              onModelOverrideChange={(val) => setCharData({ ...charData, model_override: val })}
              greeting={charData.greeting || ''}
              onGreetingChange={(val) => setCharData({ ...charData, greeting: val })}
              starterPromptsText={starterPromptsText}
              onStarterPromptsChange={setStarterPromptsText}
              browserVoices={browserVoices}
            />

            <div className="settings-field">
              <label htmlFor="settings-char-appearance" className="settings-field-label">Appearance Description (for AI Avatar)</label>
              <textarea
                id="settings-char-appearance"
                className="settings-textarea scrollbar-custom"
                style={{ height: '80px' }}
                placeholder="Describe what this character should look like..."
                value={charData.appearance_description || ''}
                onChange={(e) => setCharData({ ...charData, appearance_description: e.target.value })}
              />
            </div>

            <div className="settings-field">
              <span className="settings-field-label">Avatar Portrait</span>
              <div style={{ display: 'flex', gap: '15px', alignItems: 'center', marginTop: '5px' }}>
                <AvatarImage
                  src={charData.avatar_url}
                  alt="Avatar Preview"
                  style={{ width: '60px', height: '60px', borderRadius: '50%', objectFit: 'cover', border: '1px solid var(--border-glass)' }}
                  fallback={
                    <div style={{ width: '60px', height: '60px', borderRadius: '50%', background: 'var(--bg-tertiary)', display: 'flex', alignItems: 'center', justifyContent: 'center', border: '1px solid var(--border-glass)', fontSize: '20px' }}>
                      🤖
                    </div>
                  }
                />
                <div style={{ display: 'flex', flexDirection: 'column', gap: '5px' }}>
                  <button
                    type="button"
                    onClick={handleGenerateAvatar}
                    disabled={isGeneratingAvatar || isSaving || !charData.id}
                    className="settings-save-btn"
                    style={{ margin: 0, padding: '6px 12px', width: 'fit-content' }}
                  >
                    {isGeneratingAvatar ? <Loader size={14} className="spin" aria-hidden="true" /> : <Sparkles size={14} aria-hidden="true" />}
                    <span style={{ marginLeft: '5px' }}>{isGeneratingAvatar ? 'Generating…' : 'Generate Avatar'}</span>
                  </button>
                  <span className="settings-hint">
                    Requires an Image API key on the backend (4.4 credits{balance !== null ? ` · Balance: ${balance}` : ''}).
                  </span>
                </div>
              </div>
            </div>

            {(() => {
              const hasUnsavedChanges = Boolean(
                character &&
                  (charData.name !== character.name ||
                    charData.description !== character.description ||
                    charData.system_prompt !== character.system_prompt ||
                    (charData.appearance_description || '') !== (character.appearance_description || '') ||
                    Boolean(charData.companion_mode) !== Boolean(character.companion_mode) ||
                    (charData.voice_id || '') !== (character.voice_id || '') ||
                    (charData.model_override || '') !== (character.model_override || '') ||
                    (charData.greeting || '') !== (character.greeting || '') ||
                    starterPromptsText !== formatStarterPromptsInput(character.starter_prompts)),
              );
              return (
                <button
                  type="button"
                  onClick={handleCharSave}
                  disabled={isSaving || isGeneratingAvatar}
                  className="settings-save-btn"
                >
                  {isSaving ? <Loader size={18} className="spin" aria-hidden="true" /> : <Save size={18} aria-hidden="true" />}
                  {isSaving
                    ? 'Saving…'
                    : hasUnsavedChanges
                      ? 'Save Character (Unsaved changes)'
                      : 'Save Character'}
                </button>
              );
            })()}
          </section>
        )}
      </div>
    </div>
  );
}
