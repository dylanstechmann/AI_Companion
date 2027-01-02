import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

import {
  buildAvatarAppearanceUpdatePayload,
  composeDescribedBy,
  getAvatarBalanceState,
} from '../src/utils/companion.js';

const createModalSource = readFileSync(
  new URL('../src/components/CreateCharacterModal.jsx', import.meta.url),
  'utf8'
);
const personaFieldsSource = readFileSync(
  new URL('../src/components/CharacterPersonaFields.jsx', import.meta.url),
  'utf8'
);
const settingsPanelSource = readFileSync(
  new URL('../src/components/SettingsPanel.jsx', import.meta.url),
  'utf8'
);

test('composeDescribedBy omits unrendered/falsy IDs so aria-describedby never dangles', () => {
  assert.equal(composeDescribedBy('help-id', false), 'help-id');
  assert.equal(composeDescribedBy('help-id', '', null, undefined), 'help-id');
  assert.equal(composeDescribedBy('help-id', 'error-id'), 'help-id error-id');
  assert.equal(composeDescribedBy(false, '', null), undefined);
});

test('getAvatarBalanceState separates loading, error, retrying, insufficient, and ready states', () => {
  assert.deepEqual(
    getAvatarBalanceState({ userBalance: null, balanceError: false, isRetryingBalance: false }),
    { hasEnoughBalance: false, insufficient: false, label: 'Loading…' }
  );
  assert.deepEqual(
    getAvatarBalanceState({ userBalance: null, balanceError: true, isRetryingBalance: false }),
    { hasEnoughBalance: false, insufficient: false, label: 'Unavailable' }
  );
  assert.deepEqual(
    getAvatarBalanceState({ userBalance: null, balanceError: true, isRetryingBalance: true }),
    { hasEnoughBalance: false, insufficient: false, label: 'Retrying…' }
  );
  assert.deepEqual(
    getAvatarBalanceState({ userBalance: 2, balanceError: false, isRetryingBalance: false, costCredits: 4.4 }),
    { hasEnoughBalance: false, insufficient: true, label: '2 Credits' }
  );
  assert.deepEqual(
    getAvatarBalanceState({ userBalance: 4.4, balanceError: false, isRetryingBalance: false, costCredits: 4.4 }),
    { hasEnoughBalance: true, insufficient: false, label: '4.4 Credits' }
  );
});

test('buildAvatarAppearanceUpdatePayload emits a minimal partial update only for non-blank descriptions', () => {
  assert.equal(buildAvatarAppearanceUpdatePayload(''), null);
  assert.equal(buildAvatarAppearanceUpdatePayload('   \n  '), null);
  assert.equal(buildAvatarAppearanceUpdatePayload(null), null);
  assert.deepEqual(buildAvatarAppearanceUpdatePayload('  Warm studio portrait  '), {
    appearance_description: 'Warm studio portrait',
  });
});

test('CreateCharacterModal keeps Retry balance focusable, composes aria-describedby, and expands persona on error', () => {
  assert.match(createModalSource, /setUserBalance\(null\);\s*setBalanceError\(true\)/);
  assert.match(createModalSource, /fetchBalance\(\);[\s\S]*?\}, \[balanceRetry\]\);/);
  assert.match(createModalSource, /Retry balance/);
  assert.match(createModalSource, /aria-disabled=\{isRetryingBalance\}/);
  assert.match(createModalSource, /if \(isRetryingBalance\) return;/);
  assert.match(createModalSource, /setBalanceRetry\(\(value\) => value \+ 1\)/);
  assert.match(createModalSource, /composeDescribedBy\(\s*'avatar-balance-status',\s*showInsufficientBalance && 'avatar-balance-warning'\s*\)/);
  assert.doesNotMatch(createModalSource, /balanceStatusRef/);
  assert.match(createModalSource, /if \(starterPromptValidation\.error\)\s*\{\s*setShowPersonaOptions\(true\);/);
  assert.match(createModalSource, /starter_prompts: starterPromptValidation\.prompts/);
});

test('CharacterPersonaFields composes aria-describedby conditionally and alerts inline starter prompt errors', () => {
  assert.match(
    personaFieldsSource,
    /aria-describedby=\{composeDescribedBy\(\s*starterPromptsHelpId,\s*starterPromptValidation\.error && starterPromptsErrorId\s*\)\}/
  );
  assert.match(personaFieldsSource, /id=\{starterPromptsErrorId\} role="alert"/);
});

test('SettingsPanel Generate Avatar sends only appearance_description without clobbering unsaved edits', () => {
  assert.match(
    settingsPanelSource,
    /const appearancePayload = buildAvatarAppearanceUpdatePayload\(charData\?\.appearance_description\)/
  );
  assert.match(settingsPanelSource, /body: JSON\.stringify\(appearancePayload\)/);
  assert.doesNotMatch(settingsPanelSource, /saveCharacterToServer\(charData,\s*starterPromptsText,\s*false\)/);
  assert.match(settingsPanelSource, /if \(starterPromptValidation\.error\)\s*\{\s*setShowPersonaOptions\(true\);/);
});
