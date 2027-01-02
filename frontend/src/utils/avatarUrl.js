/**
 * Pure avatar URL classifier kept free of Three.js so eager components
 * (ChatArea, HumanAvatar3D shell) never pull the 3D bundle into the entry chunk.
 */

const _IMAGE_EXT_RE = /\.(png|jpe?g|webp|gif)(?:[?#]|$)/i;

/**
 * Classify an avatar URL as `'glb'`, `'image'`, or `'none'`.
 * `.glb` takes priority over generic `/avatars/` path matching so 3D models
 * stored under `/avatars/*.glb` always select the 3D renderer.
 */
export function classifyAvatarUrl(url) {
  if (!url || typeof url !== 'string') return 'none';
  const trimmed = url.trim();
  if (!trimmed) return 'none';
  if (/\.glb(?:[?#]|$)/i.test(trimmed)) return 'glb';
  if (_IMAGE_EXT_RE.test(trimmed) || trimmed.includes('/avatars/')) return 'image';
  return 'none';
}
