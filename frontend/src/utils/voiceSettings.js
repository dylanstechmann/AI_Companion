/**
 * Centralized voice & TTS preference storage, legacy migration, and cross-component sync.
 * Kept DOM-free (accepting injectable storage/window targets) so it can be unit-tested in Node.
 */

export const VOICE_SETTINGS_EVENT = 'ai-companion:voice-settings-changed';

export const CLOUD_VOICES = Object.freeze([
  Object.freeze({ value: 'alloy', label: 'Alloy' }),
  Object.freeze({ value: 'echo', label: 'Echo' }),
  Object.freeze({ value: 'fable', label: 'Fable' }),
  Object.freeze({ value: 'onyx', label: 'Onyx' }),
  Object.freeze({ value: 'nova', label: 'Nova' }),
  Object.freeze({ value: 'shimmer', label: 'Shimmer' }),
]);

const CLOUD_VOICE_VALUE_SET = new Set(CLOUD_VOICES.map((v) => v.value));

function defaultStorage() {
  try {
    return typeof localStorage !== 'undefined' ? localStorage : null;
  } catch {
    return null;
  }
}

export function getStoredItem(key, fallback = null, storage = defaultStorage()) {
  if (!storage) return fallback;
  try {
    const val = storage.getItem(key);
    return val === null ? fallback : val;
  } catch {
    return fallback;
  }
}

export function setStoredItem(key, value, storage = defaultStorage()) {
  if (!storage) return;
  try {
    storage.setItem(key, String(value));
  } catch {
    // localStorage may be disabled in private browsing
  }
}

/**
 * Normalize the global Cloud TTS voice key.
 *
 * Pre-delta builds wrote browser `voiceURI` values (e.g. "Google US English") into
 * `localStorage.tts_voice`. When a stored value is not a valid Cloud voice (or matches
 * the browser `voiceURI`), fall back to `'alloy'` so Cloud TTS does not send a browser
 * voice URI to `POST /api/tts`.
 */
export function normalizeCloudVoice(rawVoice, browserVoiceURI = '', browserVoices = []) {
  const cleaned = typeof rawVoice === 'string' ? rawVoice.trim() : '';
  if (!cleaned) return 'alloy';
  if (browserVoiceURI && cleaned === browserVoiceURI) return 'alloy';
  if (
    Array.isArray(browserVoices) &&
    browserVoices.some((v) => v && v.voiceURI && v.voiceURI === cleaned)
  ) {
    return 'alloy';
  }
  if (!CLOUD_VOICE_VALUE_SET.has(cleaned.toLowerCase())) {
    return 'alloy';
  }
  return cleaned.toLowerCase();
}

export function loadVoiceSettings({ storage = defaultStorage(), browserVoices = [] } = {}) {
  const rawVoiceURI = getStoredItem('tts_voiceURI', '', storage) || '';
  const rawCloudVoice = getStoredItem('tts_voice', 'alloy', storage) || 'alloy';
  const normalizedVoice = normalizeCloudVoice(rawCloudVoice, rawVoiceURI, browserVoices);
  if (rawCloudVoice !== normalizedVoice && storage) {
    setStoredItem('tts_voice', normalizedVoice, storage);
  }
  const parsedRate = parseFloat(getStoredItem('tts_rate', '1.0', storage));
  const modeRaw = getStoredItem('tts_mode', 'browser', storage);
  const mode = modeRaw === 'cloud' ? 'cloud' : 'browser';

  return {
    enabled: getStoredItem('tts_enabled', 'true', storage) !== 'false',
    mode,
    voice: normalizedVoice,
    rate: Number.isFinite(parsedRate) && parsedRate >= 0.25 && parsedRate <= 4.0 ? parsedRate : 1.0,
    voiceURI: rawVoiceURI,
    streamBrowser: getStoredItem('tts_stream', 'true', storage) !== 'false',
    // Cloud TTS streaming must default to OFF so users are not hit with per-sentence charges.
    streamCloud: getStoredItem('tts_stream_cloud', 'false', storage) === 'true',
    bargeIn: getStoredItem('voice_barge_in', 'true', storage) !== 'false',
  };
}

export function saveVoiceSetting(
  key,
  value,
  { storage = defaultStorage(), eventTarget = typeof window !== 'undefined' ? window : null } = {},
) {
  let persisted = value;
  if (key === 'tts_voice') {
    const uri = getStoredItem('tts_voiceURI', '', storage) || '';
    persisted = normalizeCloudVoice(value, uri);
  }
  setStoredItem(key, persisted, storage);
  if (eventTarget && typeof eventTarget.dispatchEvent === 'function' && typeof CustomEvent === 'function') {
    eventTarget.dispatchEvent(
      new CustomEvent(VOICE_SETTINGS_EVENT, {
        detail: { key, value: persisted },
      }),
    );
  }
  return persisted;
}
