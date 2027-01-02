import { useState } from 'react';

/** A character portrait that shows `fallback` when there is no image or it fails to load. */
export default function AvatarImage({ src, alt = '', className, style, fallback }) {
  const [failedSrc, setFailedSrc] = useState(null);
  if (!src || src === failedSrc) return fallback;
  return (
    <img src={src} alt={alt} className={className} style={style} onError={() => setFailedSrc(src)} />
  );
}
