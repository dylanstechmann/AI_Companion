/**
 * Client-side helpers and strict SSE validation for opt-in Companion Mode.
 */

export const AFFECTION_LEVELS = [
  { level: 1, label: 'Acquaintance', minScore: 0, nextLevelScore: 20, perk: 'Getting acquainted' },
  { level: 2, label: 'Friendly', minScore: 20, nextLevelScore: 40, perk: 'Relaxed tone & playful banter' },
  { level: 3, label: 'Warm', minScore: 40, nextLevelScore: 60, perk: 'Warmer affection & mood awareness' },
  { level: 4, label: 'Close', minScore: 60, nextLevelScore: 80, perk: 'Expressive closeness & deeper rapport' },
  { level: 5, label: 'Devoted', minScore: 80, nextLevelScore: null, perk: 'Full companion bond' },
];

function clampInt(value, min, max, fallback = min) {
  if (typeof value !== 'number' || !Number.isFinite(value)) return fallback;
  return Math.max(min, Math.min(max, Math.trunc(value)));
}

export function getAffectionTier(score) {
  const clamped = clampInt(score, 0, 100, 0);
  let current = AFFECTION_LEVELS[0];
  for (const tier of AFFECTION_LEVELS) {
    if (clamped >= tier.minScore) current = tier;
  }
  return current;
}

export function normalizeRelationship(raw) {
  const source = raw && typeof raw === 'object' ? raw : {};
  const score = clampInt(source.affection_score, 0, 100, 0);
  const tier = getAffectionTier(score);
  const level = clampInt(source.affection_level, 1, 5, tier.level);
  const label =
    typeof source.affection_label === 'string' && source.affection_label.trim()
      ? source.affection_label.trim().slice(0, 40)
      : tier.label;
  const nextLevelScore =
    source.next_level_score === null
      ? null
      : typeof source.next_level_score === 'number' && Number.isFinite(source.next_level_score)
        ? clampInt(source.next_level_score, 0, 100, tier.nextLevelScore ?? 100)
        : tier.nextLevelScore;
  const perk =
    typeof source.level_perk === 'string' && source.level_perk.trim()
      ? source.level_perk.trim().slice(0, 120)
      : tier.perk;

  return {
    affection_score: score,
    affection_level: level,
    affection_label: label,
    next_level_score: nextLevelScore,
    streak_days: clampInt(source.streak_days, 0, 100_000, 0),
    interaction_count: clampInt(source.interaction_count, 0, 10_000_000, 0),
    last_interaction_at: typeof source.last_interaction_at === 'string' ? source.last_interaction_at : null,
    level_perk: perk,
  };
}

/**
 * Validate a typed `chat_affection` SSE envelope; returns null if malformed.
 */
export function parseChatAffectionEvent(parsed) {
  if (!parsed || typeof parsed !== 'object' || parsed.type !== 'chat_affection') {
    return null;
  }
  if (
    typeof parsed.character_id !== 'number' ||
    !Number.isInteger(parsed.character_id) ||
    parsed.character_id <= 0
  ) {
    return null;
  }
  if (typeof parsed.affection_score !== 'number' || !Number.isFinite(parsed.affection_score)) {
    return null;
  }
  const normalized = normalizeRelationship(parsed);
  return {
    ...normalized,
    character_id: parsed.character_id,
    delta: clampInt(parsed.delta, -100, 100, 0),
    leveled_up: Boolean(parsed.leveled_up),
  };
}

export function pointsToNextLevel(relationship) {
  const rel = normalizeRelationship(relationship);
  if (rel.next_level_score === null) return 0;
  return Math.max(0, rel.next_level_score - rel.affection_score);
}

export const ALLOWED_EMOTIONS = Object.freeze([
  'neutral',
  'happy',
  'warm',
  'playful',
  'excited',
  'thinking',
  'sad',
  'angry',
]);

export const ALLOWED_ACTIONS = Object.freeze([
  'wave',
  'nod',
  'cheer',
  'blush',
  'spin',
]);

export const DEFAULT_COMPANION_STARTERS = Object.freeze([
  'How are you feeling today?',
  'Tell me something playful',
  "Let's play 20 questions",
  'Share a cozy story',
]);

const ALLOWED_EMOTION_SET = new Set(ALLOWED_EMOTIONS);
const ALLOWED_ACTION_SET = new Set(ALLOWED_ACTIONS);
const MAX_STARTER_PROMPTS = 6;
const MAX_STARTER_PROMPT_LEN = 120;

/**
 * Validate a typed `chat_emotion` SSE envelope; returns null if malformed.
 */
export function parseChatEmotionEvent(parsed) {
  if (!parsed || typeof parsed !== 'object' || parsed.type !== 'chat_emotion') {
    return null;
  }
  if (
    typeof parsed.character_id !== 'number' ||
    !Number.isInteger(parsed.character_id) ||
    parsed.character_id <= 0
  ) {
    return null;
  }
  const emotion = typeof parsed.emotion === 'string' ? parsed.emotion.trim().toLowerCase() : '';
  if (!ALLOWED_EMOTION_SET.has(emotion)) {
    return null;
  }
  const rawAction = typeof parsed.action === 'string' ? parsed.action.trim().toLowerCase() : '';
  const action = rawAction && ALLOWED_ACTION_SET.has(rawAction) ? rawAction : null;
  return {
    character_id: parsed.character_id,
    emotion,
    action,
  };
}

/**
 * Parse a newline-delimited string or string array of quick-action starter prompts.
 * Count/length limits are checked by validateStarterPromptsInput before submit.
 */
export function parseStarterPromptsInput(raw) {
  const lines = Array.isArray(raw)
    ? raw
    : typeof raw === 'string'
      ? raw.split(/\r?\n/)
      : [];
  const cleaned = [];
  const seen = new Set();
  for (const item of lines) {
    if (typeof item !== 'string') continue;
    const text = item.trim();
    if (!text) continue;
    const key = text.toLowerCase();
    if (seen.has(key)) continue;
    seen.add(key);
    cleaned.push(text);
  }
  return cleaned;
}

/**
 * Normalize starter prompts and surface the same limits enforced by the API.
 */
export function validateStarterPromptsInput(raw) {
  const rawLines = Array.isArray(raw) ? raw : typeof raw === 'string' ? raw.split(/\r?\n/) : [];
  if (rawLines.length > 50) {
    return { prompts: [], error: 'Starter prompts must contain at most 50 input lines.' };
  }
  const parsed = parseStarterPromptsInput(rawLines);
  const prompts = [];
  const seen = new Set();
  for (const prompt of parsed) {
    const text = prompt.replace(/\s+/gu, ' ').trim();
    const key = text.toLowerCase();
    if (!text || seen.has(key)) continue;
    seen.add(key);
    prompts.push(text);
  }
  if (prompts.length > MAX_STARTER_PROMPTS) {
    return { prompts, error: `Use at most ${MAX_STARTER_PROMPTS} starter prompts.` };
  }
  const tooLong = prompts.find((prompt) => [...prompt].length > MAX_STARTER_PROMPT_LEN);
  if (tooLong) {
    return { prompts, error: `Each starter prompt must be ${MAX_STARTER_PROMPT_LEN} characters or fewer (one is ${[...tooLong].length}).` };
  }
  return { prompts, error: '' };
}

export function formatStarterPromptsInput(prompts) {
  return parseStarterPromptsInput(prompts).join('\n');
}

/**
 * Return custom starter prompts if set (bounded defensively to API limits),
 * built-in defaults for companion mode, or [].
 */
export function getEffectiveStarterPrompts(character) {
  if (!character || typeof character !== 'object') return [];
  const raw = parseStarterPromptsInput(character.starter_prompts);
  const custom = [];
  const seen = new Set();
  for (const item of raw) {
    const normalized = item.replace(/\s+/gu, ' ').trim();
    if (!normalized) continue;
    const bounded = [...normalized].slice(0, MAX_STARTER_PROMPT_LEN).join('').trim();
    if (!bounded) continue;
    const key = bounded.toLowerCase();
    if (seen.has(key)) continue;
    seen.add(key);
    custom.push(bounded);
    if (custom.length >= MAX_STARTER_PROMPTS) break;
  }
  if (custom.length > 0) return custom;
  if (character.companion_mode) return [...DEFAULT_COMPANION_STARTERS];
  return [];
}

/**
 * Join only rendered/truthy element IDs for aria-describedby, returning undefined when none exist.
 */
export function composeDescribedBy(...ids) {
  const valid = ids
    .filter((id) => typeof id === 'string' && id.trim().length > 0)
    .map((id) => id.trim());
  return valid.length > 0 ? valid.join(' ') : undefined;
}

/**
 * Build a minimal partial CharacterUpdate payload for avatar generation so
 * unrelated unsaved form edits are neither silently committed nor reverted.
 */
export function buildAvatarAppearanceUpdatePayload(appearanceDescription) {
  const trimmed = typeof appearanceDescription === 'string' ? appearanceDescription.trim() : '';
  if (!trimmed) return null;
  return { appearance_description: trimmed };
}

/**
 * Derive display label and eligibility for immediate avatar generation in CreateCharacterModal.
 */
export function getAvatarBalanceState({
  userBalance = null,
  balanceError = false,
  isRetryingBalance = false,
  costCredits = 4.4,
} = {}) {
  const hasBalance = typeof userBalance === 'number' && Number.isFinite(userBalance);
  const hasEnoughBalance = !balanceError && hasBalance && userBalance >= costCredits;
  const insufficient = !balanceError && hasBalance && !hasEnoughBalance;
  const label = isRetryingBalance
    ? 'Retrying…'
    : balanceError
      ? 'Unavailable'
      : !hasBalance
        ? 'Loading…'
        : `${userBalance} Credits`;
  return { hasEnoughBalance, insufficient, label };
}

/**
 * Resolve effective cloud voice and browser voiceURI for a character override.
 * `useBrowser` is true when the override names an installed browser voice, which a cloud
 * TTS provider would reject.
 */
export function resolveCharacterVoice(character, ttsSettings = {}, browserVoices = []) {
  const override = typeof character?.voice_id === 'string' ? character.voice_id.trim() : '';
  const fallbackVoice = ttsSettings?.voice || 'alloy';
  const fallbackVoiceURI = ttsSettings?.voiceURI || '';
  const voice = override || fallbackVoice;

  let voiceURI = fallbackVoiceURI;
  let useBrowser = false;
  if (override && Array.isArray(browserVoices) && browserVoices.length > 0) {
    const lower = override.toLowerCase();
    const match =
      browserVoices.find((v) => v?.voiceURI === override) ||
      browserVoices.find((v) => typeof v?.voiceURI === 'string' && v.voiceURI.toLowerCase() === lower) ||
      browserVoices.find((v) => typeof v?.name === 'string' && v.name.toLowerCase() === lower);
    if (match?.voiceURI) {
      voiceURI = match.voiceURI;
      useBrowser = true;
    }
  }

  return { voice, voiceURI, useBrowser };
}
