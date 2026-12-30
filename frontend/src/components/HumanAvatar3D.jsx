import { useRef, useState, useEffect, useMemo, Suspense, useCallback, Component } from 'react';
import usePrefersReducedMotion from '../hooks/usePrefersReducedMotion.js';
import { Canvas, useFrame, useThree } from '@react-three/fiber';
import { OrbitControls, useGLTF, Environment, Lightformer, ContactShadows } from '@react-three/drei';
import * as THREE from 'three';
import {
  applyAvatarPose,
  captureAvatarRig,
  classifyAvatarUrl,
  prepareAvatarModel,
} from '../utils/avatarModel.js';
import {
  ACTION_DURATION_SECONDS,
  CONTROLLED_MORPHS,
  EMOTION_POSES,
  computeActionOffsets,
  computeSkeletonPose,
  createSkeletonPoseBuffer,
  normalizeAction,
} from '../utils/avatarMotion.js';

// Only dispose what each copy owns: its THREE.Material instances and bone texture.
// Geometries and textures remain owned by drei's shared useGLTF cache so
// React.StrictMode and character switches never destroy live GPU buffers.
function disposeClonedMaterials(root) {
  if (!root || typeof root.traverse !== 'function') return;
  root.traverse((child) => {
    if (child.isSkinnedMesh) child.skeleton?.dispose();
    if (!child.isMesh || !child.material) return;
    if (Array.isArray(child.material)) {
      child.material.forEach((mat) => {
        if (mat && typeof mat.dispose === 'function') mat.dispose();
      });
    } else if (typeof child.material.dispose === 'function') {
      child.material.dispose();
    }
  });
}

// Outer boundary around <Canvas> so WebGL initialization failure or context loss
// degrades gracefully instead of crashing the entire application.
class CanvasErrorBoundary extends Component {
  constructor(props) {
    super(props);
    this.state = { hasError: false };
  }

  static getDerivedStateFromError() {
    return { hasError: true };
  }

  componentDidCatch(error, info) {
    // eslint-disable-next-line no-console
    console.error('[CANVAS_ERROR]', error?.message || error, info);
    if (this.props.onError) this.props.onError(error);
  }

  handleRetry = () => {
    this.setState({ hasError: false });
  };

  render() {
    if (this.state.hasError) {
      return (
        <div className="avatar-error" role="status">
          <span aria-hidden="true">🎭</span>
          <p>{this.props.characterName ? `${this.props.characterName} — 3D view unavailable` : '3D view unavailable'}</p>
          <button type="button" className="avatar-retry-btn" onClick={this.handleRetry}>
            Retry 3D View
          </button>
        </div>
      );
    }
    return this.props.children;
  }
}

// Catches errors thrown while loading/parsing the GLB (inside the Canvas tree)
// so we can log the real reason and fall back to the procedural avatar.
class GLBErrorBoundary extends Component {
  constructor(props) {
    super(props);
    this.state = { hasError: false };
  }

  static getDerivedStateFromError() {
    return { hasError: true };
  }

  componentDidCatch(error, info) {
    // eslint-disable-next-line no-console
    console.error('[GLB_ERROR]', error?.message || error, info);
    if (this.props.onError) this.props.onError(error);
  }

  render() {
    if (this.state.hasError) return null;
    return this.props.children;
  }
}

// A long frame (slow GPU, or returning to a background tab) would push the easing
// past its target, so faces stretched into spikes. Cap the time one frame covers.
const MAX_FRAME_SECONDS = 0.1;

// Runs each one-shot gesture to its end, however slow the frames are. A gesture that
// arrives while the avatar is paused is skipped rather than played late on resume.
function useGesture(action, isPaused) {
  const gestureRef = useRef({ name: null, elapsed: 0 });
  const isPausedRef = useRef(isPaused);
  isPausedRef.current = isPaused;
  const { name, key } = normalizeAction(action);

  useEffect(() => {
    if (name && !isPausedRef.current) gestureRef.current = { name, elapsed: 0 };
  }, [name, key]);

  return useCallback((delta) => {
    const gesture = gestureRef.current;
    gesture.elapsed += delta;
    const progress = gesture.elapsed / ACTION_DURATION_SECONDS;
    return {
      name: gesture.name,
      progress,
      offsets: computeActionOffsets(gesture.name, progress),
    };
  }, []);
}

function GLBAvatar({ url, emotion, action, amplitudeRef, isStreaming, isPaused }) {
  const { scene } = useGLTF(url);
  const groupRef = useRef();
  const morphMeshesRef = useRef([]);
  const poseBufferRef = useRef(null);
  const targetMorphsRef = useRef({});
  const time = useRef(0);
  const blinkTimer = useRef(0);
  const blinkPhase = useRef(0);
  const nextBlink = useRef(2 + Math.random() * 3);
  const currentEmotion = useRef({});
  const currentEmotionName = useRef(emotion || 'neutral');
  const quickMorphs = useRef({ jawOpen: 0, eyeBlinkLeft: 0, eyeBlinkRight: 0 });
  const advanceGesture = useGesture(action, isPaused);

  const { cloned, rig } = useMemo(() => {
    const copy = prepareAvatarModel(scene);
    const captured = captureAvatarRig(copy);
    if (captured.hasRig) {
      // Ease out of the raw A-pose immediately, even when paused or reduced-motion.
      applyAvatarPose(captured, computeSkeletonPose({ emotion: 'neutral' }), 1);
    }
    return { cloned: copy, rig: captured };
  }, [scene]);

  useEffect(() => {
    const meshes = [];

    cloned.traverse((child) => {
      if (!child.isMesh) return;

      const name = (child.name || '').toLowerCase();
      if (name.includes('high-poly') || name.includes('highpoly')) {
        child.visible = false;
        return;
      }

      if (child.morphTargetDictionary) {
        meshes.push(child);
        const applyOffset = (mat) => {
          mat.polygonOffset = true;
          mat.polygonOffsetFactor = 2;
          mat.polygonOffsetUnits = 2;
        };
        if (child.material) {
          if (Array.isArray(child.material)) {
            child.material.forEach(applyOffset);
          } else {
            applyOffset(child.material);
          }
        }
      }

      // Fix material transparency: MPFB exports materials as BLEND, which can make
      // skin invisible in Three.js. Only hair/eyebrows/eyelashes need transparency.
      if (child.material) {
        const fixMat = (mat) => {
          const n = (mat.name || '').toLowerCase();
          const needsTransparency = n.includes('eyelash') || n.includes('eyebrow') ||
            n.includes('hair') || n.includes('long01');
          if (needsTransparency) {
            mat.transparent = true;
            mat.alphaTest = 0.5;
            mat.side = THREE.DoubleSide;
            mat.depthWrite = true;
          } else {
            mat.transparent = false;
            mat.alphaTest = 0;
            mat.opacity = 1.0;
            mat.depthWrite = true;
            mat.side = THREE.FrontSide;
            mat.blending = THREE.NormalBlending;
          }

          if ('envMapIntensity' in mat) {
            if (n.includes('skin') || n.includes('lips')) {
              mat.envMapIntensity = 0.5;
              mat.roughness = Math.min(mat.roughness ?? 0.6, 0.62);
            } else if (n.includes('eye')) {
              mat.envMapIntensity = 1.4;
              mat.roughness = 0.12;
            } else if (n.includes('hair')) {
              mat.envMapIntensity = 0.7;
              mat.roughness = 0.4;
            } else {
              mat.envMapIntensity = 0.85;
            }
          }
          mat.needsUpdate = true;
        };
        if (Array.isArray(child.material)) {
          child.material.forEach(fixMat);
        } else {
          fixMat(child.material);
        }
      }
    });
    morphMeshesRef.current = meshes;

    return () => {
      disposeClonedMaterials(cloned);
      morphMeshesRef.current = [];
    };
  }, [cloned]);

  useEffect(() => {
    currentEmotionName.current = emotion || 'neutral';
    currentEmotion.current = EMOTION_POSES[emotion] || EMOTION_POSES.neutral;
  }, [emotion]);

  useFrame((_, elapsed) => {
    const delta = Math.min(elapsed, MAX_FRAME_SECONDS);
    if (isPaused || !groupRef.current) return;
    time.current += delta;

    const amp = amplitudeRef?.current || 0;
    const { name: actionName, progress: actionProgress, offsets: actionOffsets } = advanceGesture(delta);

    if (rig.hasRig) {
      if (!poseBufferRef.current) {
        poseBufferRef.current = createSkeletonPoseBuffer();
      }
      const skeletonPose = computeSkeletonPose(
        {
          time: time.current,
          emotion: currentEmotionName.current,
          actionName,
          actionProgress,
          isStreaming,
          amplitude: amp,
        },
        poseBufferRef.current,
      );
      applyAvatarPose(rig, skeletonPose, Math.min(1, delta * 10));

      // Keep the body grounded: breathing and gestures live in the spine, head, arms, and hands.
      groupRef.current.scale.set(1, 1, 1);
      groupRef.current.position.y = actionOffsets.posY;
      groupRef.current.rotation.x = 0;
      groupRef.current.rotation.z = Math.sin(time.current * 0.4) * 0.01;
      groupRef.current.rotation.y =
        Math.sin(time.current * 0.2) * 0.04 + (actionName === 'spin' ? actionOffsets.rotY : 0);
    } else {
      const baseScaleY = 1 + Math.sin(time.current * 1.5) * 0.015 + actionOffsets.scaleBoost;
      groupRef.current.scale.set(1 + actionOffsets.scaleBoost * 0.5, baseScaleY, 1 + actionOffsets.scaleBoost * 0.5);
      groupRef.current.position.y = actionOffsets.posY;
      groupRef.current.rotation.x = actionOffsets.rotX;
      groupRef.current.rotation.z = Math.sin(time.current * 0.4) * 0.02 + actionOffsets.rotZ;
      groupRef.current.rotation.y = Math.sin(time.current * 0.2) * 0.05 + actionOffsets.rotY;
    }

    // Blink
    blinkTimer.current += delta;
    let eyeBlink = 0;
    if (blinkPhase.current === 0 && blinkTimer.current > nextBlink.current) {
      blinkPhase.current = 1; blinkTimer.current = 0;
    }
    if (blinkPhase.current === 1) {
      eyeBlink = Math.min(1, blinkTimer.current / 0.08);
      if (eyeBlink >= 1) { blinkPhase.current = 2; blinkTimer.current = 0; }
    } else if (blinkPhase.current === 2) {
      eyeBlink = 1;
      if (blinkTimer.current > 0.05) { blinkPhase.current = 3; blinkTimer.current = 0; }
    } else if (blinkPhase.current === 3) {
      eyeBlink = Math.max(0, 1 - blinkTimer.current / 0.1);
      if (eyeBlink <= 0) { blinkPhase.current = 0; blinkTimer.current = 0; nextBlink.current = 2 + Math.random() * 4; }
    }

    const pose = currentEmotion.current;
    const targetMorphs = targetMorphsRef.current;
    for (const key in targetMorphs) {
      delete targetMorphs[key];
    }
    for (const key in pose) {
      targetMorphs[key] = pose[key];
    }
    if (actionOffsets.morphBoost) {
      const boostMap = actionOffsets.morphBoost;
      for (const morphName in boostMap) {
        targetMorphs[morphName] = Math.min(1, (targetMorphs[morphName] || 0) + boostMap[morphName]);
      }
    }
    if (isStreaming) {
      targetMorphs.eyeSquintLeft = 0.15;
      targetMorphs.eyeSquintRight = 0.15;
      targetMorphs.browInnerUp = 0.2;
    }

    // Speech and blinks are over before the slow easing below gets there, which left the
    // mouth nearly shut and the eyes half open, so these three are followed closely.
    const quick = quickMorphs.current;
    const jawAlpha = Math.min(1, delta * 18);
    const blinkAlpha = Math.min(1, delta * 8);
    quick.jawOpen = THREE.MathUtils.lerp(quick.jawOpen, Math.max(amp * 0.8, pose.jawOpen || 0), jawAlpha);
    quick.eyeBlinkLeft = THREE.MathUtils.lerp(quick.eyeBlinkLeft, pose.eyeBlinkLeft || 0, blinkAlpha);
    quick.eyeBlinkRight = THREE.MathUtils.lerp(quick.eyeBlinkRight, pose.eyeBlinkRight || 0, blinkAlpha);

    const meshes = morphMeshesRef.current;
    for (let m = 0; m < meshes.length; m += 1) {
      const mesh = meshes[m];
      const dict = mesh.morphTargetDictionary;
      const influences = mesh.morphTargetInfluences;
      if (!dict || !influences) continue;
      for (let i = 0; i < CONTROLLED_MORPHS.length; i += 1) {
        const idx = dict[CONTROLLED_MORPHS[i]];
        if (idx !== undefined) {
          influences[idx] = THREE.MathUtils.lerp(influences[idx] || 0, 0, delta * 5);
        }
      }
      for (const name in targetMorphs) {
        const idx = dict[name];
        if (idx !== undefined) {
          influences[idx] = THREE.MathUtils.lerp(influences[idx] || 0, targetMorphs[name], delta * 8);
        }
      }
      const jawIdx = dict.jawOpen;
      if (jawIdx !== undefined) influences[jawIdx] = quick.jawOpen;
      const blIdx = dict.eyeBlinkLeft;
      if (blIdx !== undefined) influences[blIdx] = Math.max(quick.eyeBlinkLeft, eyeBlink);
      const brIdx = dict.eyeBlinkRight;
      if (brIdx !== undefined) influences[brIdx] = Math.max(quick.eyeBlinkRight, eyeBlink);
    }
  });

  return (
    <group ref={groupRef} dispose={null}>
      <primitive object={cloned} />
    </group>
  );
}

function ProceduralAvatar({ emotion, action, amplitudeRef, isStreaming, isPaused }) {
  const groupRef = useRef();
  const bodyRef = useRef();
  const mouthRef = useRef();
  const leftEyeRef = useRef();
  const rightEyeRef = useRef();
  const time = useRef(0);
  const blinkTimer = useRef(0);
  const blinkPhase = useRef(0);
  const nextBlink = useRef(2 + Math.random() * 3);
  const advanceGesture = useGesture(action, isPaused);

  const colors = {
    neutral: { emissive: '#6366f1', glow: '#818cf8' },
    happy: { emissive: '#10b981', glow: '#34d399' },
    warm: { emissive: '#f472b6', glow: '#f9a8d4' },
    playful: { emissive: '#ec4899', glow: '#f472b6' },
    excited: { emissive: '#f59e0b', glow: '#fbbf24' },
    sad: { emissive: '#3b82f6', glow: '#60a5fa' },
    thinking: { emissive: '#8b5cf6', glow: '#a78bfa' },
    angry: { emissive: '#ef4444', glow: '#f87171' },
  }[emotion] || { emissive: '#6366f1', glow: '#818cf8' };

  const targetEmissive = useMemo(() => new THREE.Color(colors.emissive), [colors.emissive]);
  const currentEmissive = useMemo(() => new THREE.Color(colors.emissive), []);

  useFrame((_, elapsed) => {
    const delta = Math.min(elapsed, MAX_FRAME_SECONDS);
    if (isPaused) return;
    time.current += delta;
    if (!groupRef.current) return;

    const { offsets: actionOffsets } = advanceGesture(delta);

    groupRef.current.position.y = Math.sin(time.current * 1.5) * 0.08 + actionOffsets.posY;
    groupRef.current.rotation.x = actionOffsets.rotX;
    groupRef.current.rotation.z = actionOffsets.rotZ;
    groupRef.current.rotation.y = Math.sin(time.current * 0.3) * 0.15 + actionOffsets.rotY;

    if (bodyRef.current) {
      const breathe = 1 + Math.sin(time.current * 2) * 0.02 + actionOffsets.scaleBoost;
      bodyRef.current.scale.set(breathe, breathe * 1.01, breathe);
      currentEmissive.lerp(targetEmissive, delta * 3);
      bodyRef.current.material.emissive.copy(currentEmissive);
      bodyRef.current.material.emissiveIntensity = 0.3 + Math.sin(time.current * 2) * 0.05;
    }

    blinkTimer.current += delta;
    let eyeScaleY = 1;
    if (blinkPhase.current === 0 && blinkTimer.current > nextBlink.current) {
      blinkPhase.current = 1; blinkTimer.current = 0;
    }
    if (blinkPhase.current === 1) {
      eyeScaleY = 1 - blinkTimer.current / 0.08;
      if (eyeScaleY <= 0.1) { blinkPhase.current = 2; blinkTimer.current = 0; }
    } else if (blinkPhase.current === 2) {
      eyeScaleY = 0.1;
      if (blinkTimer.current > 0.05) { blinkPhase.current = 3; blinkTimer.current = 0; }
    } else if (blinkPhase.current === 3) {
      eyeScaleY = 0.1 + blinkTimer.current / 0.1;
      if (eyeScaleY >= 1) { eyeScaleY = 1; blinkPhase.current = 0; blinkTimer.current = 0; nextBlink.current = 2 + Math.random() * 4; }
    }
    if (isStreaming) eyeScaleY = 0.5 + Math.sin(time.current * 10) * 0.3;
    if (leftEyeRef.current) leftEyeRef.current.scale.y = eyeScaleY;
    if (rightEyeRef.current) rightEyeRef.current.scale.y = eyeScaleY;

    const amp = amplitudeRef?.current || 0;
    if (mouthRef.current) {
      mouthRef.current.scale.y = THREE.MathUtils.lerp(mouthRef.current.scale.y, 0.3 + amp * 2.5, 0.3);
      mouthRef.current.scale.x = 1 + amp * 0.5;
    }
  });

  return (
    <group ref={groupRef}>
      <mesh ref={bodyRef}>
        <icosahedronGeometry args={[1, 4]} />
        <meshStandardMaterial color="#1a1a3e" emissive={colors.emissive} emissiveIntensity={0.3} metalness={0.8} roughness={0.2} />
      </mesh>
      <mesh ref={leftEyeRef} position={[-0.35, 0.2, 0.85]}>
        <sphereGeometry args={[0.12, 16, 16]} />
        <meshStandardMaterial color="#ffffff" emissive={colors.glow} emissiveIntensity={0.8} />
      </mesh>
      <mesh ref={rightEyeRef} position={[0.35, 0.2, 0.85]}>
        <sphereGeometry args={[0.12, 16, 16]} />
        <meshStandardMaterial color="#ffffff" emissive={colors.glow} emissiveIntensity={0.8} />
      </mesh>
      <mesh ref={mouthRef} position={[0, -0.25, 0.85]}>
        <sphereGeometry args={[0.15, 16, 16]} />
        <meshStandardMaterial color="#2a2a4e" emissive={colors.emissive} emissiveIntensity={0.3} />
      </mesh>
    </group>
  );
}

// Below this height, in pixels, a view only has room for a head and shoulders.
const SMALL_VIEW_HEIGHT = 240;

/**
 * Camera and orbit controls. With `closeUp` the avatar is framed from the waist up, or head
 * and shoulders in a small view, and keeps facing you so its expressions can be read.
 * Otherwise it is the slowly turning full-body view.
 */
function AvatarCamera({ closeUp, stageMode, isGlb, isPaused }) {
  const camera = useThree((state) => state.camera);
  const invalidate = useThree((state) => state.invalidate);
  const isSmall = useThree((state) => state.size.height < SMALL_VIEW_HEIGHT);
  const isNarrowPortrait = useThree(
    (state) => state.size.width < 520 && state.size.height > state.size.width
  );
  let [targetY, distance] = [0.8, 5.5];
  if (stageMode) {
    // Frame chest/waist-up above the bottom floating captions bar and face forward.
    if (isGlb) {
      [targetY, distance] = isNarrowPortrait ? [0.64, 4.45] : [0.62, 3.15];
    } else {
      [targetY, distance] = isNarrowPortrait ? [-0.1, 4.8] : [-0.15, 4.35];
    }
  } else if (closeUp) {
    [targetY, distance] = isSmall ? [1.15, 1.5] : [0.8, 3.4];
  }

  useEffect(() => {
    camera.position.set(0, targetY, distance);
    invalidate();
  }, [camera, invalidate, targetY, distance]);

  return (
    <OrbitControls
      enableZoom={true}
      enablePan={true}
      target={[0, targetY, 0]}
      autoRotate={!isPaused && !closeUp && !(stageMode && isGlb)}
      autoRotateSpeed={0.3}
      minPolarAngle={Math.PI / 6}
      maxPolarAngle={Math.PI / 1.4}
      minDistance={1.5}
      maxDistance={10}
      enableDamping={true}
      dampingFactor={0.05}
      mouseButtons={{
        LEFT: THREE.MOUSE.ROTATE,
        MIDDLE: THREE.MOUSE.DOLLY,
        RIGHT: THREE.MOUSE.PAN,
      }}
    />
  );
}

export default function HumanAvatar3D({
  avatarUrl = null, emotion = 'neutral', action = null, amplitudeRef,
  isStreaming = false, isPaused = false, isCompanion = false, stageMode = false, characterName,
}) {
  const [useFallback, setUseFallback] = useState(false);
  const [webglLost, setWebglLost] = useState(false);
  const prefersReducedMotion = usePrefersReducedMotion();
  const canvasElRef = useRef(null);
  const contextLostHandlerRef = useRef(null);
  const contextRestoredHandlerRef = useRef(null);

  const detachCanvasListeners = useCallback(() => {
    if (canvasElRef.current) {
      if (contextLostHandlerRef.current) {
        canvasElRef.current.removeEventListener('webglcontextlost', contextLostHandlerRef.current);
      }
      if (contextRestoredHandlerRef.current) {
        canvasElRef.current.removeEventListener('webglcontextrestored', contextRestoredHandlerRef.current);
      }
      canvasElRef.current = null;
    }
  }, []);

  useEffect(() => {
    setUseFallback(false);
    setWebglLost(false);
  }, [avatarUrl]);

  useEffect(() => detachCanvasListeners, [detachCanvasListeners]);

  const handleError = useCallback((e) => {
    const msg = e?.message || e?.error?.message || (typeof e === 'string' ? e : '') || '(no error object)';
    // eslint-disable-next-line no-console
    console.error('[AVATAR_FALLBACK] reason:', msg, e);
    setUseFallback(true);
  }, []);

  const handleCanvasCreated = useCallback(({ gl }) => {
    const el = gl?.domElement;
    if (!el) return;
    detachCanvasListeners();
    canvasElRef.current = el;
    contextLostHandlerRef.current = (event) => {
      event.preventDefault();
      setWebglLost(true);
    };
    contextRestoredHandlerRef.current = () => {
      setWebglLost(false);
    };
    el.addEventListener('webglcontextlost', contextLostHandlerRef.current);
    el.addEventListener('webglcontextrestored', contextRestoredHandlerRef.current);
  }, [detachCanvasListeners]);

  const effectiveUrl = useFallback ? null : avatarUrl;
  const effectivePaused = isPaused || prefersReducedMotion;

  const avatarKind = classifyAvatarUrl(effectiveUrl);
  const isGlbUrl = avatarKind === 'glb';
  const isImageUrl = avatarKind === 'image';

  useEffect(() => {
    if (isImageUrl || webglLost) {
      detachCanvasListeners();
    }
  }, [isImageUrl, webglLost, detachCanvasListeners]);

  if (isImageUrl) {
    const emotionColors = {
      neutral: 'var(--accent-primary)',
      happy: 'var(--success)',
      warm: '#f472b6',
      playful: '#ec4899',
      excited: '#f59e0b',
      sad: '#6366f1',
      angry: 'var(--danger)',
      thinking: 'var(--accent-secondary)',
    };
    const glowColor = emotionColors[emotion] || emotionColors.neutral;
    const activeActionName = normalizeAction(action).name;

    return (
      <div className="avatar-canvas-wrapper">
        <div
          className={`avatar-portrait ${stageMode ? 'avatar-portrait-stage' : ''} ${isStreaming ? 'avatar-portrait-streaming' : ''} ${effectivePaused ? 'avatar-portrait-paused' : ''}`}
          data-avatar-action={activeActionName || undefined}
          style={{ '--avatar-glow-color': glowColor }}
        >
          <div className="avatar-portrait-ring" />
          <img
            src={effectiveUrl}
            alt={characterName ? `${characterName} avatar` : 'Character avatar'}
            className="avatar-portrait-img"
            onError={handleError}
          />
          {isStreaming && (
            <div className="avatar-portrait-thinking" aria-hidden="true">
              <span /><span /><span />
            </div>
          )}
        </div>
      </div>
    );
  }

  if (webglLost) {
    return (
      <div className="avatar-canvas-wrapper">
        <div className="avatar-error" role="status">
          <span aria-hidden="true">🎭</span>
          <p>{characterName ? `${characterName} — WebGL context lost` : 'WebGL context lost'}</p>
          <button type="button" className="avatar-retry-btn" onClick={() => setWebglLost(false)}>
            Retry 3D View
          </button>
        </div>
      </div>
    );
  }

  return (
    <div className="avatar-canvas-wrapper" onContextMenu={(e) => e.preventDefault()}>
      <CanvasErrorBoundary characterName={characterName}>
        <Canvas
          frameloop={effectivePaused ? 'demand' : 'always'}
          camera={{ position: [0, 0.8, 5.5], fov: 35 }}
          gl={{
            antialias: true,
            alpha: true,
            powerPreference: 'high-performance',
            toneMapping: THREE.ACESFilmicToneMapping,
            toneMappingExposure: 1.15,
            outputColorSpace: THREE.SRGBColorSpace,
          }}
          dpr={[1, 2]}
          onCreated={handleCanvasCreated}
          onError={handleError}
          style={{ width: '100%', height: '100%' }}
        >
          <ambientLight intensity={0.3} />
          <directionalLight position={[3, 5, 4]} intensity={1.5} color="#fff4e6" />
          <directionalLight position={[-4, 2, 2]} intensity={0.5} color="#bcd2ff" />
          <directionalLight position={[0, 3, -5]} intensity={0.9} color="#ffffff" />

          <Environment resolution={256} frames={1}>
            <Lightformer form="rect" intensity={2.2} position={[0, 3, 3]} scale={[9, 4, 1]} color="#ffffff" />
            <Lightformer form="rect" intensity={1.0} position={[-5, 1, 2]} scale={[4, 5, 1]} color="#cfe0ff" />
            <Lightformer form="rect" intensity={1.0} position={[5, 1, -3]} scale={[4, 5, 1]} color="#ffe8cc" />
            <Lightformer form="ring" intensity={0.5} position={[0, -2, 4]} scale={3} color="#ffffff" />
          </Environment>

          <Suspense fallback={null}>
            {isGlbUrl ? (
              <GLBErrorBoundary onError={handleError}>
                <GLBAvatar
                  key={effectiveUrl}
                  url={effectiveUrl}
                  emotion={emotion}
                  action={action}
                  amplitudeRef={amplitudeRef}
                  isStreaming={isStreaming}
                  isPaused={effectivePaused}
                />
              </GLBErrorBoundary>
            ) : (
              <ProceduralAvatar
                emotion={emotion}
                action={action}
                amplitudeRef={amplitudeRef}
                isStreaming={isStreaming}
                isPaused={effectivePaused}
              />
            )}
          </Suspense>

          {isGlbUrl && (
            <ContactShadows
              position={[0, -1.45, 0]}
              opacity={0.35}
              scale={7}
              blur={2.8}
              far={4}
              resolution={512}
              frames={1}
              color="#000000"
            />
          )}

          <AvatarCamera
            closeUp={isCompanion && isGlbUrl}
            stageMode={stageMode}
            isGlb={isGlbUrl}
            isPaused={effectivePaused}
          />
        </Canvas>
      </CanvasErrorBoundary>
    </div>
  );
}
