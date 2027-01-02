/**
 * Face poses and one-shot gestures for the avatar. Kept free of three.js so they can be
 * tested directly.
 */

// The bundled GLBs only have jawOpen, eyeBlink*, mouthSmile*, mouthFrown*, browInnerUp and
// browDown*, so every pose must differ in those. Other names add detail on richer models.
export const EMOTION_POSES = {
  neutral: {},
  happy: { mouthSmileLeft: 0.7, mouthSmileRight: 0.7, cheekSquintLeft: 0.4, cheekSquintRight: 0.4 },
  warm: { mouthSmileLeft: 0.45, mouthSmileRight: 0.45, browInnerUp: 0.5, eyeBlinkLeft: 0.3, eyeBlinkRight: 0.3, cheekSquintLeft: 0.55, cheekSquintRight: 0.55, eyeSquintLeft: 0.2, eyeSquintRight: 0.2 },
  playful: { mouthSmileLeft: 0.9, mouthSmileRight: 0.3, browInnerUp: 0.3, browDownRight: 0.5, eyeBlinkRight: 0.4, eyeSquintRight: 0.35, cheekSquintLeft: 0.35 },
  sad: { mouthFrownLeft: 0.6, mouthFrownRight: 0.6, browInnerUp: 0.4 },
  excited: { mouthSmileLeft: 0.9, mouthSmileRight: 0.9, jawOpen: 0.35, browInnerUp: 0.5, eyeWideLeft: 0.5, eyeWideRight: 0.5 },
  thinking: { browInnerUp: 0.3, browDownLeft: 0.5, mouthFrownRight: 0.2, mouthShrugLower: 0.3, eyeSquintLeft: 0.1 },
  angry: { browDownLeft: 0.7, browDownRight: 0.7, mouthFrownLeft: 0.3, mouthFrownRight: 0.3, mouthPressLeft: 0.4, mouthPressRight: 0.4 },
};

export const ACTION_DURATION_SECONDS = 1.6;

// Bones driven on rigged avatars (the bundled MPFB GLBs share this 53-bone layout).
// Any bone absent from a custom model is skipped cleanly.
export const FINGER_NAMES = Object.freeze(['index', 'middle', 'ring', 'pinky']);
export const FINGER_SEGMENTS = Object.freeze(['01', '02', '03']);

const FINGER_BONES = ['l', 'r'].flatMap((side) =>
  FINGER_NAMES.flatMap((finger) =>
    FINGER_SEGMENTS.map((seg) => `${finger}_${seg}_${side}`),
  ),
);

const BODY_BONE_NAMES = Object.freeze([
  'spine_01', 'spine_02', 'spine_03', 'neck_01', 'head',
  'clavicle_l', 'upperarm_l', 'lowerarm_l', 'hand_l',
  'clavicle_r', 'upperarm_r', 'lowerarm_r', 'hand_r',
]);

export const SKELETAL_BONES = Object.freeze([
  ...BODY_BONE_NAMES,
  ...FINGER_BONES,
]);

const FINGER_KEY_SPECS = Object.freeze(
  ['l', 'r'].flatMap((side) =>
    FINGER_NAMES.map((finger) => {
      const spread = finger === 'pinky' ? 1.12 : finger === 'ring' ? 1.06 : finger === 'index' ? 0.92 : 1.0;
      return Object.freeze({
        side,
        spread,
        k01: `${finger}_01_${side}`,
        k02: `${finger}_02_${side}`,
        k03: `${finger}_03_${side}`,
      });
    }),
  ),
);

const EMPTY_ACTION_OFFSETS = Object.freeze({
  rotX: 0,
  rotY: 0,
  rotZ: 0,
  posY: 0,
  scaleBoost: 0,
  morphBoost: null,
});

const EMPTY_ACTION_BONE_OFFSETS = Object.freeze({
  weight: 0,
  override: Object.freeze({}),
  additive: Object.freeze({}),
  fingerCurl: Object.freeze({ l: null, r: null }),
});

/** Pre-allocate a reusable `{ bones, fingers }` buffer for zero-GC per-frame posing. */
export function createSkeletonPoseBuffer() {
  const bones = {};
  for (const bone of BODY_BONE_NAMES) {
    bones[bone] = [0, 0, 0];
  }
  const fingers = {};
  for (const bone of FINGER_BONES) {
    fingers[bone] = [0, 0, 0];
  }
  return { bones, fingers };
}

// Subtle upper-body and head posture tints per emotion, in character space:
// +X pitches forward, +Y turns left, +Z tilts counter-clockwise when facing the avatar.
export const EMOTION_BODY_POSES = Object.freeze({
  neutral: {},
  happy: { spine_03: [-0.03, 0, 0], head: [-0.04, 0, 0.03] },
  warm: { neck_01: [0.02, 0, 0.05], head: [0.03, 0.04, 0.07] },
  playful: { spine_03: [0, 0.04, -0.02], neck_01: [-0.02, -0.04, -0.06], head: [-0.03, -0.06, -0.09] },
  excited: {
    spine_02: [-0.03, 0, 0],
    spine_03: [-0.05, 0, 0],
    head: [-0.06, 0, 0],
    clavicle_l: [0, 0, 0.04],
    clavicle_r: [0, 0, -0.04],
  },
  thinking: { neck_01: [-0.03, 0.06, 0.06], head: [-0.06, 0.09, 0.09] },
  sad: {
    spine_02: [0.04, 0, 0],
    spine_03: [0.05, 0, 0],
    neck_01: [0.08, 0, 0],
    head: [0.10, 0, -0.03],
    clavicle_l: [0, 0, -0.04],
    clavicle_r: [0, 0, 0.04],
  },
  angry: {
    spine_03: [0.04, 0, 0],
    neck_01: [0.05, 0, 0],
    head: [0.06, 0, 0],
    clavicle_l: [0, 0, 0.05],
    clavicle_r: [0, 0, -0.05],
  },
});

// Relaxed standing pose that eases the bundled A-pose arms comfortably beside the torso.
const RELAXED_ARM_POSE = Object.freeze({
  clavicle_l: [0, 0, 0],
  upperarm_l: [0.06, 0, -0.42],
  lowerarm_l: [-0.22, -0.12, -0.08],
  hand_l: [0.04, 0, 0.04],
  clavicle_r: [0, 0, 0],
  upperarm_r: [0.06, 0, 0.42],
  lowerarm_r: [-0.22, 0.12, 0.08],
  hand_r: [0.04, 0, -0.04],
});

const IDLE_FINGER_CURL = 0.30;

function addRotation(map, bone, rx, ry, rz) {
  const prev = map[bone];
  if (prev) {
    prev[0] += rx;
    prev[1] += ry;
    prev[2] += rz;
  } else {
    map[bone] = [rx, ry, rz];
  }
}

function blendPose(target, base, goal, weight) {
  for (const bone in goal) {
    const goalVec = goal[bone];
    const baseVec = base[bone];
    const bx = baseVec ? baseVec[0] : 0;
    const by = baseVec ? baseVec[1] : 0;
    const bz = baseVec ? baseVec[2] : 0;
    const nx = bx + (goalVec[0] - bx) * weight;
    const ny = by + (goalVec[1] - by) * weight;
    const nz = bz + (goalVec[2] - bz) * weight;
    const dest = target[bone];
    if (dest) {
      dest[0] = nx;
      dest[1] = ny;
      dest[2] = nz;
    } else {
      target[bone] = [nx, ny, nz];
    }
  }
}

// Only these facial morph targets are driven/reset each frame. MPFB GLBs also
// ship internal macro shape keys (body shape: muscle, cupsize, height, etc.,
// named like "$md-...") which are exported with non-zero default weights. Those
// MUST be left untouched, otherwise every character collapses to an identical
// neutral body. So we explicitly reset only the face morphs we control.
export const CONTROLLED_MORPHS = [
  'jawOpen',
  'eyeBlinkLeft', 'eyeBlinkRight',
  'eyeWideLeft', 'eyeWideRight',
  'eyeSquintLeft', 'eyeSquintRight',
  'browInnerUp', 'browDownLeft', 'browDownRight',
  'mouthSmileLeft', 'mouthSmileRight',
  'mouthFrownLeft', 'mouthFrownRight',
  'mouthPressLeft', 'mouthPressRight',
  'mouthShrugLower',
  'cheekSquintLeft', 'cheekSquintRight',
];

export function normalizeAction(action) {
  if (!action) return { name: null, key: 0 };
  if (typeof action === 'string') return { name: action, key: action };
  return { name: action.name || null, key: action.key ?? action.name ?? 0 };
}

/** Whole-body offsets for a gesture at `progress` (0-1); zero before, after, and when unknown. */
export function computeActionOffsets(actionName, progress) {
  if (!actionName || progress <= 0 || progress >= 1) return EMPTY_ACTION_OFFSETS;
  const empty = EMPTY_ACTION_OFFSETS;
  const envelope = Math.sin(Math.PI * progress);
  switch (actionName) {
    case 'wave':
      return {
        ...empty,
        rotZ: Math.sin(progress * Math.PI * 4) * 0.14 * envelope,
        rotY: Math.sin(progress * Math.PI * 2) * 0.12 * envelope,
        posY: 0.04 * envelope,
      };
    case 'nod':
      return {
        ...empty,
        rotX: Math.sin(progress * Math.PI * 4) * 0.14 * envelope,
      };
    case 'cheer':
      return {
        ...empty,
        posY: Math.abs(Math.sin(progress * Math.PI * 2)) * 0.18 * envelope,
        scaleBoost: 0.03 * envelope,
      };
    case 'blush':
      return {
        ...empty,
        rotZ: 0.09 * envelope,
        rotX: 0.06 * envelope,
        morphBoost: {
          cheekSquintLeft: 0.35 * envelope,
          cheekSquintRight: 0.35 * envelope,
          mouthSmileLeft: 0.2 * envelope,
          mouthSmileRight: 0.2 * envelope,
        },
      };
    case 'spin':
      return {
        ...empty,
        rotY: Math.PI * 2 * (0.5 - 0.5 * Math.cos(Math.PI * progress)),
      };
    default:
      return empty;
  }
}

/**
 * Per-bone character-space rotation targets for a one-shot gesture at `progress` (0–1).
 * `override` bones blend from the relaxed idle pose toward the gesture target using `weight`;
 * `additive` bones layer smoothly on top of spine/head posture; `fingerCurl` sets local +X curl.
 */
export function computeActionBoneOffsets(actionName, progress) {
  if (!actionName || progress <= 0 || progress >= 1) return EMPTY_ACTION_BONE_OFFSETS;
  const empty = EMPTY_ACTION_BONE_OFFSETS;

  const envelope = Math.sin(Math.PI * progress);
  // Quick raise, steady middle for the gesture, smooth lower back to idle.
  const hold = Math.pow(envelope, 0.65);

  switch (actionName) {
    case 'wave': {
      const swing = Math.sin(progress * Math.PI * 5) * envelope;
      return {
        weight: hold,
        override: {
          clavicle_r: [0, 0, -0.09],
          upperarm_r: [-0.40, 0.42, -0.46],
          lowerarm_r: [-1.28, 0.14 + swing * 0.32, -1.04],
          hand_r: [0.06, 0.24 + swing * 0.22, -0.38],
        },
        additive: {
          spine_03: [0, -0.04 * envelope, 0.04 * envelope],
          neck_01: [-0.02 * envelope, 0.03 * envelope, 0.04 * envelope],
          head: [-0.04 * envelope, 0.05 * envelope, 0.08 * envelope],
        },
        fingerCurl: { l: null, r: -0.06 },
      };
    }
    case 'nod': {
      const nod = Math.sin(progress * Math.PI * 4) * envelope;
      return {
        weight: envelope,
        override: {},
        additive: {
          spine_03: [nod * 0.05, 0, 0],
          neck_01: [nod * 0.14, 0, 0],
          head: [nod * 0.24, 0, 0],
        },
        fingerCurl: { l: null, r: null },
      };
    }
    case 'cheer': {
      const pump = Math.sin(progress * Math.PI * 4) * 0.10 * envelope;
      return {
        weight: hold,
        override: {
          clavicle_r: [0, 0, -0.11],
          upperarm_r: [-0.46, 0.28, -0.90 - pump],
          lowerarm_r: [-1.18, 0.14 + pump * 0.5, -0.82],
          hand_r: [-0.04, 0.24, -0.28],
          clavicle_l: [0, 0, 0.11],
          upperarm_l: [-0.46, -0.28, 0.90 + pump],
          lowerarm_l: [-1.18, -0.14 - pump * 0.5, 0.82],
          hand_l: [-0.04, -0.24, 0.28],
        },
        additive: {
          spine_02: [-0.03 * envelope, 0, 0],
          spine_03: [-0.06 * envelope, 0, 0],
          head: [-0.08 * envelope, 0, 0],
        },
        fingerCurl: { l: 0.72, r: 0.72 },
      };
    }
    case 'blush':
      return {
        weight: hold,
        override: {
          clavicle_r: [0.04, 0, -0.05],
          upperarm_r: [-0.42, 0.45, 0.26],
          lowerarm_r: [-1.15, 0.72, 0.45],
          hand_r: [0.05, -0.20, 0.20],
          clavicle_l: [0.04, 0, 0.05],
          upperarm_l: [-0.42, -0.45, -0.26],
          lowerarm_l: [-1.15, -0.72, -0.45],
          hand_l: [0.05, 0.20, -0.20],
        },
        additive: {
          spine_03: [0.04 * envelope, 0, 0.03 * envelope],
          neck_01: [0.10 * envelope, -0.06 * envelope, 0.09 * envelope],
          head: [0.14 * envelope, -0.10 * envelope, 0.12 * envelope],
        },
        fingerCurl: { l: 0.38, r: 0.38 },
      };
    case 'spin':
      return {
        weight: hold,
        override: {
          upperarm_r: [-0.06, 0, -0.26],
          lowerarm_r: [-0.30, 0.06, -0.14],
          hand_r: [0.02, 0, -0.06],
          upperarm_l: [-0.06, 0, 0.26],
          lowerarm_l: [-0.30, -0.06, 0.14],
          hand_l: [0.02, 0, 0.06],
        },
        additive: {
          head: [0, 0.14 * Math.sin(progress * Math.PI * 2) * envelope, 0],
        },
        fingerCurl: { l: 0.10, r: 0.10 },
      };
    default:
      return empty;
  }
}

/**
 * Full upper-body skeletal pose for one animation frame: relaxed standing arms,
 * breathing, subtle speaking/listening head motion, emotion posture, and active gesture.
 *
 * Returns `{ bones, fingers }`:
 * - `bones`: map of bone name -> `[rx, ry, rz]` Euler delta in character space
 * - `fingers`: map of finger bone name -> `[rx, ry, rz]` local Euler curl
 */
export function computeSkeletonPose(
  {
    time = 0,
    emotion = 'neutral',
    actionName = null,
    actionProgress = 0,
    isStreaming = false,
    amplitude = 0,
  } = {},
  out = null,
) {
  const target = out || createSkeletonPoseBuffer();
  const { bones, fingers } = target;

  for (const bone of BODY_BONE_NAMES) {
    const relaxed = RELAXED_ARM_POSE[bone];
    const dest = bones[bone];
    if (relaxed) {
      dest[0] = relaxed[0];
      dest[1] = relaxed[1];
      dest[2] = relaxed[2];
    } else {
      dest[0] = 0;
      dest[1] = 0;
      dest[2] = 0;
    }
  }

  // Natural breathing through the ribcage and shoulders rather than scaling the whole mesh.
  const breath = Math.sin(time * 1.6);
  addRotation(bones, 'spine_01', breath * 0.012, Math.sin(time * 0.35) * 0.018, Math.sin(time * 0.42) * 0.012);
  addRotation(bones, 'spine_02', breath * 0.018, 0, Math.sin(time * 0.42) * 0.012);
  addRotation(bones, 'spine_03', -breath * 0.022, Math.sin(time * 0.28) * 0.02, 0);
  addRotation(bones, 'clavicle_l', 0, 0, breath * 0.016);
  addRotation(bones, 'clavicle_r', 0, 0, -breath * 0.016);
  addRotation(bones, 'upperarm_l', 0, 0, -breath * 0.018);
  addRotation(bones, 'upperarm_r', 0, 0, breath * 0.018);

  // Subtle living head motion, plus light emphasis while speaking or thinking.
  const speech = Math.min(1, Math.max(0, amplitude || 0));
  const speakNod = speech * Math.sin(time * 5.2) * 0.045;
  const speakTilt = speech * Math.sin(time * 2.7) * 0.035;
  const thinkTilt = isStreaming ? 0.045 + Math.sin(time * 1.1) * 0.02 : 0;
  addRotation(
    bones,
    'neck_01',
    Math.sin(time * 0.7) * 0.018 + speakNod * 0.4,
    Math.sin(time * 0.31) * 0.028,
    Math.sin(time * 0.47) * 0.015 + thinkTilt * 0.4,
  );
  addRotation(
    bones,
    'head',
    Math.sin(time * 0.85) * 0.022 + speakNod,
    Math.sin(time * 0.41) * 0.045,
    Math.sin(time * 0.53) * 0.02 + speakTilt + thinkTilt * 0.6,
  );

  // Emotion upper-body tint.
  const emotionPose = EMOTION_BODY_POSES[emotion] || EMOTION_BODY_POSES.neutral;
  for (const bone in emotionPose) {
    const vec = emotionPose[bone];
    addRotation(bones, bone, vec[0], vec[1], vec[2]);
  }

  // Blend in any active one-shot gesture.
  const gesture = computeActionBoneOffsets(actionName, actionProgress);
  if (gesture.weight > 0) {
    blendPose(bones, bones, gesture.override, gesture.weight);
    for (const bone in gesture.additive) {
      const vec = gesture.additive[bone];
      addRotation(bones, bone, vec[0], vec[1], vec[2]);
    }
  }

  // Soft finger curl in idle, opening for wave and closing into celebratory hands for cheer.
  const curlL = gesture.fingerCurl.l === null
    ? IDLE_FINGER_CURL + breath * 0.03
    : IDLE_FINGER_CURL + (gesture.fingerCurl.l - IDLE_FINGER_CURL) * gesture.weight;
  const curlR = gesture.fingerCurl.r === null
    ? IDLE_FINGER_CURL + breath * 0.03
    : IDLE_FINGER_CURL + (gesture.fingerCurl.r - IDLE_FINGER_CURL) * gesture.weight;

  for (let i = 0; i < FINGER_KEY_SPECS.length; i += 1) {
    const spec = FINGER_KEY_SPECS[i];
    const curl = spec.side === 'l' ? curlL : curlR;
    const f01 = fingers[spec.k01];
    f01[0] = curl * 0.85 * spec.spread; f01[1] = 0; f01[2] = 0;
    const f02 = fingers[spec.k02];
    f02[0] = curl * 1.05 * spec.spread; f02[1] = 0; f02[2] = 0;
    const f03 = fingers[spec.k03];
    f03[0] = curl * 0.75 * spec.spread; f03[1] = 0; f03[2] = 0;
  }

  return target;
}
