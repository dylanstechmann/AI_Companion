import { defineConfig, loadEnv } from 'vite';
import react from '@vitejs/plugin-react';
import { VitePWA } from 'vite-plugin-pwa';
import { matchesAppNavigation, handleNavigationFetchSuccess } from './src/pwaNavigation.js';
import { resolveManualChunk } from './src/utils/lazyChunk.js';

function resolveAllowedHosts(rawValue) {
  const cleaned = (rawValue || '').trim();
  if (!cleaned) return {};
  if (cleaned.toLowerCase() === 'true') return { allowedHosts: true };
  const hosts = cleaned
    .split(',')
    .map((h) => h.trim())
    .filter(Boolean);
  return hosts.length > 0 ? { allowedHosts: hosts } : {};
}

export default defineConfig(({ mode }) => {
  // Load VITE_* from the repository root .env for non-Docker local dev, with process.env taking precedence.
  const env = { ...loadEnv(mode, '..', 'VITE_'), ...process.env };
  return {
    plugins: [
      react(),
      VitePWA({
        registerType: 'autoUpdate',
        manifest: false,
        workbox: {
          globPatterns: ['**/*.{js,css,html,ico,png,svg,woff2}'],
          // Let the navigation strategy handle the entry document, including shortcuts.
          // Async 3D vendor chunks (~1 MB) are loaded on demand and cached via immutable asset headers.
          globIgnores: [
            '**/node_modules/**/*',
            '**/index.html',
            '**/assets/vendor-three-*.js',
            '**/assets/vendor-r3f-*.js',
          ],
          navigateFallback: null,
          importScripts: ['/sw-push.js'],
          runtimeCaching: [{
            urlPattern: matchesAppNavigation,
            handler: 'NetworkOnly',
            options: {
              plugins: [{
                fetchDidSucceed: handleNavigationFetchSuccess,
              }],
              precacheFallback: { fallbackURL: '/offline.html' },
            },
          }],
        },
      }),
    ],
    build: {
      rollupOptions: {
        output: {
          manualChunks: resolveManualChunk,
        },
      },
    },
    server: {
      host: true,
      ...resolveAllowedHosts(env.VITE_ALLOWED_HOSTS),
      port: 3000,
      proxy: {
        '/api': {
          target: env.VITE_API_PROXY_TARGET || 'http://localhost:8000',
          changeOrigin: true,
          secure: false,
        },
      },
    },
  };
});
