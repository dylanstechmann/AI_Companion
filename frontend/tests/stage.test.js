import test from 'node:test';
import assert from 'node:assert/strict';

import { getStageCaption, loadStageMode, saveStageMode } from '../src/utils/stage.js';

const PDF_ID = 'a'.repeat(32);
const user = (content, extra = {}) => ({ role: 'user', content, ...extra });
const assistant = (content, extra = {}) => ({ role: 'assistant', content, ...extra });

test('getStageCaption greets, then follows the newest message', () => {
  assert.deepEqual(getStageCaption({ greeting: 'Hey you.' }), {
    userEcho: '', text: 'Hey you.', pdfIds: [], unanswered: false, interrupted: false,
  });
  assert.deepEqual(
    getStageCaption({
      greeting: 'Hey you.',
      messages: [user('One?'), assistant('First.'), user('Two?'), assistant('Second.', { pdf_ids: [PDF_ID] })],
    }),
    { userEcho: 'Two?', text: 'Second.', pdfIds: [PDF_ID], unanswered: false, interrupted: false },
  );
  assert.deepEqual(
    getStageCaption({
      messages: [user('Tell me a story'), assistant('Once upon', { interrupted: true })],
    }),
    { userEcho: 'Tell me a story', text: 'Once upon', pdfIds: [], unanswered: false, interrupted: true },
  );
});

test('getStageCaption never pairs a question with an older answer', () => {
  const messages = [user('One?'), assistant('First.', { pdf_ids: [PDF_ID] }), user('Two?')];
  assert.deepEqual(getStageCaption({ messages, greeting: 'Hey you.' }), {
    userEcho: 'Two?', text: '', pdfIds: [], unanswered: true, interrupted: false,
  });
  // While the answer is on its way, only its own text is shown.
  assert.deepEqual(getStageCaption({ messages, isStreaming: true, streamingText: 'Sec' }), {
    userEcho: 'Two?', text: 'Sec', pdfIds: [], unanswered: false, interrupted: false,
  });
});

test('getStageCaption handles replies and questions without text', () => {
  const caption = getStageCaption({
    messages: [user('', { image_url: 'blob:x' }), assistant('', { pdf_ids: [PDF_ID] })],
  });
  assert.deepEqual(caption, {
    userEcho: 'Sent an image', text: '', pdfIds: [PDF_ID], unanswered: false, interrupted: false,
  });
});

test('the saved Stage preference survives a reload and blocked storage', () => {
  const store = new Map();
  globalThis.localStorage = {
    getItem: (key) => (store.has(key) ? store.get(key) : null),
    setItem: (key, value) => store.set(key, value),
  };
  try {
    assert.equal(loadStageMode(), false);
    saveStageMode(true);
    assert.equal(loadStageMode(), true);
    saveStageMode(false);
    assert.equal(loadStageMode(), false);

    globalThis.localStorage = {
      getItem: () => { throw new Error('blocked'); },
      setItem: () => { throw new Error('blocked'); },
    };
    assert.doesNotThrow(() => saveStageMode(true));
    assert.equal(loadStageMode(), false);
  } finally {
    delete globalThis.localStorage;
  }
});
