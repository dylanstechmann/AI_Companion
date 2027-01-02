/**
 * Pure chunk-loading, retryable lazy controller, and Vite manualChunks helpers.
 * Kept DOM- and React-free so both vite.config.js and node:test can import it directly.
 */

const THREE_VENDOR_PACKAGES = new Set(['three']);

const R3F_VENDOR_PACKAGES = new Set([
  '@react-three/fiber',
  '@react-three/drei',
  'three-stdlib',
  'react-reconciler',
  '@monogrid/gainmap-js',
  'its-fine',
  'react-use-measure',
  'suspend-react',
  'zustand',
  'camera-controls',
  'maath',
  'troika-three-text',
  'troika-three-utils',
  'troika-worker-utils',
  'webgl-sdf-generator',
  'bidi-js',
  'hls.js',
  'three-mesh-bvh',
  'meshline',
  'stats.js',
  'stats-gl',
  '@use-gesture/core',
  '@use-gesture/react',
  '@pmndrs/vanilla',
]);

const REACT_VENDOR_PACKAGES = new Set(['react', 'react-dom', 'scheduler']);

/**
 * Detect dynamic-import / chunk fetch errors (e.g. offline tab or stale hashed
 * chunk URL after a self-hosted container redeploy).
 */
export function isChunkLoadError(error) {
  if (!error) return false;
  const name = typeof error.name === 'string' ? error.name : '';
  const msg = typeof error.message === 'string' ? error.message : String(error);
  if (name === 'ChunkLoadError') return true;
  return (
    /Failed to fetch dynamically imported module/i.test(msg) ||
    /Importing a module script failed/i.test(msg) ||
    /Loading chunk [\w-]+ failed/i.test(msg) ||
    /Unable to preload CSS/i.test(msg) ||
    /error loading dynamically imported module/i.test(msg)
  );
}

/**
 * Retryable lazy-component handle.
 *
 * React.lazy() memoizes a rejected import promise forever on the returned
 * component object. Clearing `cachedComponent` on failure guarantees a retry
 * invokes `importer()` fresh instead of replaying a cached rejection, while
 * keeping component identity stable once loaded (or while a load is already in
 * flight) so retrying one sibling boundary never unmounts live sibling instances.
 */
export function createRetryableLazy(importer, lazyFactory) {
  if (typeof importer !== 'function') {
    throw new TypeError('createRetryableLazy requires an importer function');
  }
  if (typeof lazyFactory !== 'function') {
    throw new TypeError('createRetryableLazy requires a lazyFactory function');
  }

  let cachedComponent = null;
  let loaded = false;
  let pending = false;
  let activeToken = null;
  let version = 0;

  return {
    getComponent() {
      if (!cachedComponent) {
        version += 1;
        const token = Symbol('lazy-attempt');
        activeToken = token;
        const load = () => {
          if (activeToken === token) {
            pending = true;
          }
          let importPromise;
          try {
            importPromise = Promise.resolve(importer());
          } catch (err) {
            importPromise = Promise.reject(err);
          }
          return importPromise
            .then((mod) => {
              if (activeToken === token) {
                pending = false;
                loaded = true;
              }
              return mod;
            })
            .catch((err) => {
              if (activeToken === token) {
                pending = false;
                loaded = false;
                cachedComponent = null;
                activeToken = null;
              }
              throw err;
            });
        };
        cachedComponent = lazyFactory(load);
      }
      return cachedComponent;
    },
    reset(options = {}) {
      const force = options?.force === true;
      if ((!loaded && !pending) || force) {
        loaded = false;
        pending = false;
        cachedComponent = null;
        activeToken = null;
      }
      return version;
    },
    isLoaded() {
      return loaded;
    },
    getVersion() {
      return version;
    },
  };
}

/**
 * Rollup `output.manualChunks` resolver splitting long-lived vendor bundles:
 * - `vendor-react`: eager React core (~142 kB min)
 * - `vendor-three`: async-only Three.js engine (~690 kB min)
 * - `vendor-r3f`: async-only R3F / drei / stdlib / reconciler stack (~350 kB min)
 */
export function resolveManualChunk(id) {
  if (typeof id !== 'string' || !id) return undefined;
  const normalized = id.replace(/\\/g, '/');

  // Pin Vite's preload helper and Rollup CJS helpers to the eager React vendor
  // chunk so Rollup never places them inside async vendor-r3f (which would
  // create an eager entry -> vendor-r3f -> vendor-three static import chain).
  if (
    normalized.includes('vite/preload-helper') ||
    normalized.includes('commonjsHelpers')
  ) {
    return 'vendor-react';
  }

  const marker = '/node_modules/';
  const idx = normalized.lastIndexOf(marker);
  if (idx === -1) return undefined;

  // Keep nested dependencies of react-reconciler and @react-three/* (such as
  // private scheduler copies) inside vendor-r3f so vendor-react stays decoupled.
  if (
    normalized.includes('/node_modules/react-reconciler/') ||
    normalized.includes('/node_modules/@react-three/')
  ) {
    return 'vendor-r3f';
  }

  const rest = normalized.slice(idx + marker.length);
  const parts = rest.split('/');
  const pkgName =
    parts[0].startsWith('@') && parts.length > 1 ? `${parts[0]}/${parts[1]}` : parts[0];

  if (THREE_VENDOR_PACKAGES.has(pkgName)) return 'vendor-three';
  if (R3F_VENDOR_PACKAGES.has(pkgName)) return 'vendor-r3f';
  if (REACT_VENDOR_PACKAGES.has(pkgName)) return 'vendor-react';
  return undefined;
}
