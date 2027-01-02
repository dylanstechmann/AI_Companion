import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

import { classifyAvatarUrl } from '../src/utils/avatarUrl.js';
import {
  createRetryableLazy,
  isChunkLoadError,
  resolveManualChunk,
} from '../src/utils/lazyChunk.js';

const avatarUrlSource = readFileSync(new URL('../src/utils/avatarUrl.js', import.meta.url), 'utf8');
const avatarModelSource = readFileSync(new URL('../src/utils/avatarModel.js', import.meta.url), 'utf8');
const chatAreaSource = readFileSync(new URL('../src/components/ChatArea.jsx', import.meta.url), 'utf8');
const humanAvatarSource = readFileSync(new URL('../src/components/HumanAvatar3D.jsx', import.meta.url), 'utf8');
const appSource = readFileSync(new URL('../src/App.jsx', import.meta.url), 'utf8');
const lazyBoundarySource = readFileSync(new URL('../src/components/LazyLoadBoundary.jsx', import.meta.url), 'utf8');
const viteConfigSource = readFileSync(new URL('../vite.config.js', import.meta.url), 'utf8');

test('classifyAvatarUrl lives in a Three-free module and stays re-exported by avatarModel', () => {
  assert.equal(classifyAvatarUrl('/avatars/greg_3d.glb'), 'glb');
  assert.equal(classifyAvatarUrl('https://cdn.example/a.glb?v=2#head'), 'glb');
  assert.equal(classifyAvatarUrl('/api/avatars/portrait.png'), 'image');
  assert.equal(classifyAvatarUrl('/avatars/custom'), 'image');
  assert.equal(classifyAvatarUrl(''), 'none');
  assert.equal(classifyAvatarUrl(null), 'none');

  assert.doesNotMatch(avatarUrlSource, /from\s+['"]three/);
  assert.match(avatarModelSource, /export \{ classifyAvatarUrl \} from '\.\/avatarUrl\.js'/);
  assert.match(chatAreaSource, /from '\.\.\/utils\/avatarUrl\.js'/);
  assert.doesNotMatch(chatAreaSource, /from '\.\.\/utils\/avatarModel\.js'/);
  assert.doesNotMatch(humanAvatarSource, /from\s+['"](three|@react-three\/)/);
});

test('isChunkLoadError identifies dynamic-import and chunk fetch failures', () => {
  assert.equal(isChunkLoadError(null), false);
  assert.equal(isChunkLoadError(new Error('Regular runtime bug')), false);

  const chunkErr = new Error('Chunk load failure');
  chunkErr.name = 'ChunkLoadError';
  assert.equal(isChunkLoadError(chunkErr), true);

  for (const msg of [
    'Failed to fetch dynamically imported module: https://app.example/assets/SettingsPanel-abc.js',
    'Importing a module script failed.',
    'Loading chunk 12 failed.',
    'Unable to preload CSS for assets/index.css',
    'error loading dynamically imported module',
  ]) {
    assert.equal(isChunkLoadError(new TypeError(msg)), true, msg);
  }
});

test('createRetryableLazy retries after failures and preserves loaded identity across sibling resets', async () => {
  let calls = 0;
  const importer = async () => {
    calls += 1;
    if (calls === 1) {
      throw new TypeError('Failed to fetch dynamically imported module: /assets/Panel.js');
    }
    return { default: `PanelV${calls}` };
  };
  const stubLazy = (loader) => ({ loader, token: Symbol('lazy') });

  const handle = createRetryableLazy(importer, stubLazy);
  const first = handle.getComponent();
  // Stable reference while pending/unloaded
  assert.equal(handle.getComponent(), first);
  assert.equal(handle.getVersion(), 1);
  assert.equal(handle.isLoaded(), false);

  // First load rejects and clears the cached wrapper automatically
  await assert.rejects(() => first.loader(), /Failed to fetch dynamically imported module/);
  assert.equal(calls, 1);
  assert.equal(handle.isLoaded(), false);

  // Subsequent getComponent() creates a brand-new lazy wrapper and retries fresh
  const second = handle.getComponent();
  assert.notEqual(second, first);
  assert.equal(handle.getVersion(), 2);
  const loaded = await second.loader();
  assert.deepEqual(loaded, { default: 'PanelV2' });
  assert.equal(calls, 2);
  assert.equal(handle.isLoaded(), true);

  // Sibling boundary calling reset() after load must be a no-op so live siblings are never unmounted
  assert.equal(handle.getComponent(), second);
  handle.reset();
  assert.equal(handle.getComponent(), second);
  assert.equal(handle.getVersion(), 2);
  assert.equal(handle.isLoaded(), true);

  // Explicit forced reset clears cache and mints a fresh lazy wrapper
  handle.reset({ force: true });
  assert.equal(handle.isLoaded(), false);
  const third = handle.getComponent();
  assert.notEqual(third, second);
  assert.equal(handle.getVersion(), 3);
  const reloaded = await third.loader();
  assert.deepEqual(reloaded, { default: 'PanelV3' });
  assert.equal(handle.isLoaded(), true);
});

test('createRetryableLazy preserves in-flight identity on normal reset and ignores stale forced-out settlements', async () => {
  let resolveFirst;
  let rejectSecond;
  let calls = 0;
  const importer = () => {
    calls += 1;
    if (calls === 1) {
      return new Promise((resolve) => {
        resolveFirst = resolve;
      });
    }
    if (calls === 2) {
      return new Promise((_, reject) => {
        rejectSecond = reject;
      });
    }
    return Promise.resolve({ default: `PanelV${calls}` });
  };
  const stubLazy = (loader) => ({ loader, token: Symbol('lazy') });

  const handle = createRetryableLazy(importer, stubLazy);
  const first = handle.getComponent();
  const firstPromise = first.loader();

  // While attempt #1 is in flight, a sibling boundary calling reset() shares the same component
  handle.reset();
  assert.equal(handle.getComponent(), first);
  assert.equal(handle.getVersion(), 1);

  // Forcing a reset mid-flight invalidates attempt #1 so its late resolution cannot poison the new attempt
  handle.reset({ force: true });
  const second = handle.getComponent();
  assert.notEqual(second, first);
  assert.equal(handle.getVersion(), 2);

  resolveFirst({ default: 'StaleV1' });
  await firstPromise;
  assert.equal(handle.isLoaded(), false);
  assert.equal(handle.getComponent(), second);

  // Attempt #2 starts and is forced out before rejecting; its stale rejection must not clobber attempt #3
  const secondPromise = second.loader();
  handle.reset({ force: true });
  const third = handle.getComponent();
  assert.equal(handle.getVersion(), 3);
  const thirdResult = await third.loader();
  assert.deepEqual(thirdResult, { default: 'PanelV3' });
  assert.equal(handle.isLoaded(), true);

  rejectSecond(new Error('stale rejection'));
  await assert.rejects(() => secondPromise, /stale rejection/);
  assert.equal(handle.isLoaded(), true);
  assert.equal(handle.getComponent(), third);
});

test('resolveManualChunk partitions React, Three.js, and R3F vendor chunks cleanly', () => {
  assert.equal(resolveManualChunk('/workspace/frontend/src/App.jsx'), undefined);
  assert.equal(resolveManualChunk(''), undefined);

  assert.equal(resolveManualChunk('/app/node_modules/react/index.js'), 'vendor-react');
  assert.equal(resolveManualChunk('/app/node_modules/react-dom/client.js'), 'vendor-react');
  assert.equal(resolveManualChunk('/app/node_modules/scheduler/cjs/scheduler.production.min.js'), 'vendor-react');

  assert.equal(resolveManualChunk('/app/node_modules/three/build/three.module.js'), 'vendor-three');
  assert.equal(resolveManualChunk('C:\\app\\node_modules\\three\\examples\\jsm\\utils\\SkeletonUtils.js'), 'vendor-three');

  assert.equal(resolveManualChunk('/app/node_modules/@react-three/fiber/dist/index.js'), 'vendor-r3f');
  assert.equal(resolveManualChunk('/app/node_modules/@react-three/drei/core/Environment.js'), 'vendor-r3f');
  assert.equal(resolveManualChunk('/app/node_modules/three-stdlib/controls/OrbitControls.js'), 'vendor-r3f');
  assert.equal(resolveManualChunk('/app/node_modules/@monogrid/gainmap-js/dist/decode.js'), 'vendor-r3f');
  // Vite preload-helper and CJS helpers stay in eager vendor-react so Rollup
  // never links entry -> vendor-r3f -> vendor-three statically.
  assert.equal(resolveManualChunk('\0vite/preload-helper.js'), 'vendor-react');
  assert.equal(resolveManualChunk('\0commonjsHelpers.js'), 'vendor-react');

  // Nested react-reconciler / @react-three scheduler copies stay in vendor-r3f.
  assert.equal(
    resolveManualChunk('/app/node_modules/react-reconciler/node_modules/scheduler/index.js'),
    'vendor-r3f'
  );
  assert.equal(
    resolveManualChunk('/app/node_modules/@react-three/fiber/node_modules/scheduler/cjs/scheduler.production.min.js'),
    'vendor-r3f'
  );
  assert.equal(resolveManualChunk('/app/node_modules/lucide-react/dist/esm/icons/x.js'), undefined);
});

test('App, ChatArea, HumanAvatar3D, LazyLoadBoundary, and vite.config.js wire code-splitting and PWA ignores', () => {
  for (const panel of [
    'SettingsPanel',
    'AgentPanel',
    'ResearchPanel',
    'SkillsPanel',
    'BrowserView',
    'PaymentModal',
    'CreateCharacterModal',
  ]) {
    assert.match(
      appSource,
      new RegExp(`const ${panel} = makeRetryableLazy\\(\\(\\) => import\\('\\./components/${panel}\\.jsx'\\)\\);`),
      `${panel} must be lazy-loaded via makeRetryableLazy`
    );
  }
  assert.match(chatAreaSource, /const CodePanel = makeRetryableLazy\(\(\) => import\('\.\/CodePanel\.jsx'\)\);/);
  assert.match(humanAvatarSource, /const Avatar3DScene = makeRetryableLazy\(\(\) => import\('\.\/Avatar3DScene\.jsx'\)\);/);

  // Dialog fallback uses useDialogFocus and keeps interactive buttons outside live regions.
  assert.match(lazyBoundarySource, /useDialogFocus\(dialogRef, true, onClose\)/);
  assert.match(lazyBoundarySource, /<span role="status" aria-live="polite">Loading \{label\}…<\/span>/);
  assert.match(lazyBoundarySource, /role="alert"[\s\S]*?<\/p>[\s\S]*?Retry/);
  assert.match(lazyBoundarySource, /if \(!visible\) return null;/);

  // Vite config wires resolveManualChunk, keeps default 500 kB warning limit, and excludes async 3D vendors from SW precache.
  assert.match(viteConfigSource, /manualChunks:\s*resolveManualChunk/);
  assert.doesNotMatch(viteConfigSource, /chunkSizeWarningLimit/);
  assert.match(viteConfigSource, /vendor-three-\*\.js/);
  assert.match(viteConfigSource, /vendor-r3f-\*\.js/);
});
