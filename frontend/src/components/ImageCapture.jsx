import { useRef, useState, useEffect } from 'react';
import { Camera, Image as ImageIcon } from 'lucide-react';

const ACCEPTED_IMAGE_TYPES = 'image/png,image/jpeg,image/webp,image/gif';

export default function ImageCapture({ onImageSelect, disabled = false }) {
  const [showOptions, setShowOptions] = useState(false);
  const containerRef = useRef(null);
  const triggerBtnRef = useRef(null);
  const fileInputRef = useRef(null);
  const cameraInputRef = useRef(null);

  useEffect(() => {
    if (disabled && showOptions) setShowOptions(false);
  }, [disabled, showOptions]);

  useEffect(() => {
    if (!showOptions) return undefined;
    const handlePointerDown = (e) => {
      if (containerRef.current && !containerRef.current.contains(e.target)) {
        setShowOptions(false);
      }
    };
    const handleKeyDown = (e) => {
      if (e.key === 'Escape') {
        e.preventDefault();
        setShowOptions(false);
        triggerBtnRef.current?.focus();
      }
    };
    document.addEventListener('pointerdown', handlePointerDown);
    document.addEventListener('keydown', handleKeyDown);
    return () => {
      document.removeEventListener('pointerdown', handlePointerDown);
      document.removeEventListener('keydown', handleKeyDown);
    };
  }, [showOptions]);

  const handleFileChange = (e) => {
    const file = e.target.files?.[0];
    if (file) {
      onImageSelect(file);
    }
    setShowOptions(false);
    e.target.value = '';
  };

  const handleContainerBlur = (e) => {
    // Only dismiss when keyboard focus explicitly moves to another element outside
    // the popover (outside pointer clicks are handled by the document pointerdown listener;
    // macOS Safari/Firefox fire blur with relatedTarget === null on mouse click inside buttons).
    if (showOptions && e.relatedTarget && !containerRef.current?.contains(e.relatedTarget)) {
      setShowOptions(false);
    }
  };

  return (
    <div ref={containerRef} style={{ position: 'relative' }} onBlur={handleContainerBlur}>
      <button
        ref={triggerBtnRef}
        type="button"
        className="icon-btn"
        disabled={disabled}
        onClick={() => !disabled && setShowOptions((prev) => !prev)}
        title="Attach Image"
        aria-label="Attach image"
        aria-expanded={showOptions}
      >
        <Camera className="icon" />
      </button>

      {showOptions && (
        <div className="image-capture-dropdown animate-fade-in">
          <button
            type="button"
            className="image-capture-option"
            onClick={() => fileInputRef.current?.click()}
          >
            <ImageIcon size={16} />
            Photo Library
          </button>

          <button
            type="button"
            className="image-capture-option"
            onClick={() => cameraInputRef.current?.click()}
          >
            <Camera size={16} />
            Take Photo
          </button>
        </div>
      )}

      <input
        type="file"
        accept={ACCEPTED_IMAGE_TYPES}
        style={{ display: 'none' }}
        ref={fileInputRef}
        onChange={handleFileChange}
      />
      <input
        type="file"
        accept={ACCEPTED_IMAGE_TYPES}
        capture="environment"
        style={{ display: 'none' }}
        ref={cameraInputRef}
        onChange={handleFileChange}
      />
    </div>
  );
}
