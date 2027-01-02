import { test } from 'node:test';
import assert from 'node:assert/strict';
import {
  AFFECTION_LEVELS,
  ALLOWED_ACTIONS,
  ALLOWED_EMOTIONS,
  DEFAULT_COMPANION_STARTERS,
  formatStarterPromptsInput,
  getAffectionTier,
  getEffectiveStarterPrompts,
  normalizeRelationship,
  parseChatAffectionEvent,
  parseChatEmotionEvent,
  parseStarterPromptsInput,
  pointsToNextLevel,
  resolveCharacterVoice,
  validateStarterPromptsInput,
} from '../src/utils/companion.js';

test('getAffectionTier maps boundary scores to the five companion tiers', () => {
  assert.equal(AFFECTION_LEVELS.length, 5);
  assert.equal(getAffectionTier(-10).level, 1);
  assert.equal(getAffectionTier(0).label, 'Acquaintance');
  assert.equal(getAffectionTier(19).level, 1);
  assert.equal(getAffectionTier(20).label, 'Friendly');
  assert.equal(getAffectionTier(40).label, 'Warm');
  assert.equal(getAffectionTier(60).label, 'Close');
  assert.equal(getAffectionTier(80).label, 'Devoted');
  assert.equal(getAffectionTier(120).level, 5);
});

test('normalizeRelationship clamps scores and fills safe defaults for missing fields', () => {
  const fallback = normalizeRelationship(null);
  assert.equal(fallback.affection_score, 0);
  assert.equal(fallback.affection_level, 1);
  assert.equal(fallback.affection_label, 'Acquaintance');
  assert.equal(fallback.next_level_score, 20);
  assert.equal(pointsToNextLevel(fallback), 20);

  const clamped = normalizeRelationship({
    affection_score: 145,
    affection_level: 9,
    streak_days: -3,
    interaction_count: 14,
  });
  assert.equal(clamped.affection_score, 100);
  assert.equal(clamped.affection_level, 5);
  assert.equal(clamped.streak_days, 0);
  assert.equal(clamped.interaction_count, 14);
  assert.equal(clamped.next_level_score, null);
  assert.equal(pointsToNextLevel(clamped), 0);
});

test('parseChatAffectionEvent validates envelope shape and rejects malformed payloads', () => {
  const valid = parseChatAffectionEvent({
    type: 'chat_affection',
    text: '',
    character_id: 2,
    affection_score: 24,
    affection_level: 2,
    affection_label: 'Friendly',
    next_level_score: 40,
    streak_days: 3,
    interaction_count: 7,
    delta: 3,
    leveled_up: true,
    level_perk: 'Relaxed tone & playful banter',
  });
  assert.equal(valid.character_id, 2);
  assert.equal(valid.affection_score, 24);
  assert.equal(valid.delta, 3);
  assert.equal(valid.leveled_up, true);
  assert.equal(pointsToNextLevel(valid), 16);

  assert.equal(parseChatAffectionEvent({ type: 'chat_affection', character_id: 0, affection_score: 10 }), null);
  assert.equal(parseChatAffectionEvent({ type: 'chat_affection', character_id: '1', affection_score: 10 }), null);
  assert.equal(parseChatAffectionEvent({ type: 'chat_affection', character_id: 1, affection_score: 'high' }), null);
  assert.equal(parseChatAffectionEvent({ type: 'other', character_id: 1, affection_score: 10 }), null);
});

test('parseChatEmotionEvent validates allowed emotions and optional actions', () => {
  assert.ok(ALLOWED_EMOTIONS.includes('warm'));
  assert.ok(ALLOWED_EMOTIONS.includes('playful'));
  assert.ok(ALLOWED_ACTIONS.includes('spin'));

  assert.deepEqual(
    parseChatEmotionEvent({
      type: 'chat_emotion',
      text: '',
      character_id: 3,
      emotion: 'Playful',
      action: 'SPIN',
    }),
    { character_id: 3, emotion: 'playful', action: 'spin' },
  );

  assert.deepEqual(
    parseChatEmotionEvent({
      type: 'chat_emotion',
      text: '',
      character_id: 3,
      emotion: 'warm',
      action: 'unknown_gesture',
    }),
    { character_id: 3, emotion: 'warm', action: null },
  );

  assert.equal(parseChatEmotionEvent({ type: 'chat_emotion', character_id: 0, emotion: 'warm' }), null);
  assert.equal(parseChatEmotionEvent({ type: 'chat_emotion', character_id: 3, emotion: 'flying' }), null);
  assert.equal(parseChatEmotionEvent({ type: 'other', character_id: 3, emotion: 'warm' }), null);
});

test('starter prompt parsing, formatting, and effective defaults behave predictably', () => {
  const parsed = parseStarterPromptsInput('  Hello! \n\nHello!\nTwo\nThree\nFour\nFive\nSix\nSeven  ');
  assert.deepEqual(parsed, ['Hello!', 'Two', 'Three', 'Four', 'Five', 'Six', 'Seven']);
  assert.equal(formatStarterPromptsInput(parsed), 'Hello!\nTwo\nThree\nFour\nFive\nSix\nSeven');

  const longLine = 'a'.repeat(180);
  assert.equal(parseStarterPromptsInput(longLine)[0].length, 180);

  assert.deepEqual(getEffectiveStarterPrompts({ companion_mode: false, starter_prompts: [] }), []);
  assert.deepEqual(
    getEffectiveStarterPrompts({ companion_mode: true, starter_prompts: [] }),
    [...DEFAULT_COMPANION_STARTERS],
  );
  assert.deepEqual(
    getEffectiveStarterPrompts({ companion_mode: true, starter_prompts: ['Custom 1', 'Custom 2'] }),
    ['Custom 1', 'Custom 2'],
  );

  // Defensive bounds protect chat chips even if stored/external data exceeds API limits.
  const oversized = getEffectiveStarterPrompts({
    companion_mode: false,
    starter_prompts: [
      '  One   spaced  ',
      'Two',
      'Three',
      'Four',
      'Five',
      'Six',
      'Seven',
    ],
  });
  assert.deepEqual(oversized, ['One spaced', 'Two', 'Three', 'Four', 'Five', 'Six']);

  const emojiLong = '😀'.repeat(130);
  const boundedEmoji = getEffectiveStarterPrompts({
    companion_mode: false,
    starter_prompts: [emojiLong, `${emojiLong} extra`],
  });
  assert.equal(boundedEmoji.length, 1);
  assert.equal([...boundedEmoji[0]].length, 120);
  assert.equal(boundedEmoji[0], '😀'.repeat(120));
});

test('starter prompt validation reports API limits without silently truncating', () => {
  assert.deepEqual(validateStarterPromptsInput(' Hello! \nHello!\nTwo'), {
    prompts: ['Hello!', 'Two'],
    error: '',
  });
  assert.match(validateStarterPromptsInput(['1', '2', '3', '4', '5', '6', '7']).error, /at most 6/);
  assert.match(validateStarterPromptsInput('a'.repeat(180)).error, /120 characters/);
  assert.match(validateStarterPromptsInput(Array.from({ length: 51 }, () => '').join('\n')).error, /50 input lines/);
  assert.deepEqual(validateStarterPromptsInput(`a${' '.repeat(130)}b`), { prompts: ['a b'], error: '' });
  assert.equal(validateStarterPromptsInput('😀'.repeat(61)).error, '');
});

test('resolveCharacterVoice prefers character voice_id and falls back safely for browser voices', () => {
  const ttsSettings = { voice: 'alloy', voiceURI: 'default-uri' };
  const voices = [
    { name: 'Samantha', voiceURI: 'com.apple.voice.Samantha' },
    { name: 'Google US English', voiceURI: 'Google US English' },
  ];

  assert.deepEqual(resolveCharacterVoice({}, ttsSettings, voices), {
    voice: 'alloy',
    voiceURI: 'default-uri',
    useBrowser: false,
  });

  // Cloud voice override doesn't clobber browser voiceURI when no matching browser voice exists
  assert.deepEqual(resolveCharacterVoice({ voice_id: 'nova' }, ttsSettings, voices), {
    voice: 'nova',
    voiceURI: 'default-uri',
    useBrowser: false,
  });

  // Any installed browser voice match stays in the browser, including by name or case-insensitive URI.
  assert.deepEqual(resolveCharacterVoice({ voice_id: 'samantha' }, ttsSettings, voices), {
    voice: 'samantha',
    voiceURI: 'com.apple.voice.Samantha',
    useBrowser: true,
  });
  assert.deepEqual(resolveCharacterVoice({ voice_id: 'COM.APPLE.VOICE.SAMANTHA' }, ttsSettings, voices), {
    voice: 'COM.APPLE.VOICE.SAMANTHA',
    voiceURI: 'com.apple.voice.Samantha',
    useBrowser: true,
  });

  // A cloud provider would reject an installed browser voice, so that one skips the cloud.
  assert.deepEqual(resolveCharacterVoice({ voice_id: 'Google US English' }, ttsSettings, voices), {
    voice: 'Google US English',
    voiceURI: 'Google US English',
    useBrowser: true,
  });
});
