import test from 'node:test';
import assert from 'node:assert/strict';
import { closeSync, openSync, readSync, readdirSync } from 'node:fs';

import {
  CONTROLLED_MORPHS,
  EMOTION_BODY_POSES,
  EMOTION_POSES,
  SKELETAL_BONES,
  computeActionBoneOffsets,
  computeActionOffsets,
  computeSkeletonPose,
  createSkeletonPoseBuffer,
  normalizeAction,
} from '../src/utils/avatarMotion.js';
import { ALLOWED_ACTIONS, ALLOWED_EMOTIONS } from '../src/utils/companion.js';

const AVATAR_DIR = new URL('../public/avatars/', import.meta.url);

/** Read a GLB's morph target names from its JSON chunk without loading the whole file. */
function readMorphNames(fileName) {
  const fd = openSync(new URL(fileName, AVATAR_DIR));
  try {
    const header = Buffer.alloc(20);
    readSync(fd, header, 0, 20, 0);
    const json = Buffer.alloc(header.readUInt32LE(12));
    readSync(fd, json, 0, json.length, 20);
    return new Set(JSON.parse(json.toString('utf8')).meshes.flatMap((m) => m.extras?.targetNames ?? []));
  } finally {
    closeSync(fd);
  }
}

test('every emotion has a pose that only drives face controls', () => {
  assert.deepEqual(Object.keys(EMOTION_POSES).sort(), [...ALLOWED_EMOTIONS].sort());
  for (const [emotion, pose] of Object.entries(EMOTION_POSES)) {
    for (const [morph, value] of Object.entries(pose)) {
      assert.ok(CONTROLLED_MORPHS.includes(morph), `${emotion} drives ${morph}`);
      assert.ok(value > 0 && value <= 1, `${emotion}.${morph} is ${value}`);
    }
  }
  // Body-shape keys carry each character's build and must never be reset.
  assert.equal(CONTROLLED_MORPHS.some((name) => name.startsWith('$md')), false);
});

test('every emotion looks different on every bundled avatar', () => {
  const files = readdirSync(AVATAR_DIR).filter((name) => name.endsWith('.glb'));
  assert.ok(files.length > 0);
  for (const file of files) {
    const available = CONTROLLED_MORPHS.filter((name) => readMorphNames(file).has(name));
    for (const a of ALLOWED_EMOTIONS) {
      for (const b of ALLOWED_EMOTIONS) {
        if (a >= b) continue;
        const difference = Math.max(
          ...available.map((name) => Math.abs((EMOTION_POSES[a][name] ?? 0) - (EMOTION_POSES[b][name] ?? 0))),
        );
        assert.ok(difference >= 0.3, `${file}: ${a} and ${b} differ by only ${difference}`);
      }
    }
  }
});

test('gestures start and end at rest, and unknown ones do nothing', () => {
  const rest = computeActionOffsets(null, 0.5);
  for (const action of ALLOWED_ACTIONS) {
    assert.deepEqual(computeActionOffsets(action, 0), rest);
    assert.deepEqual(computeActionOffsets(action, 1), rest);
    assert.notDeepEqual(computeActionOffsets(action, 0.3), rest, `${action} does not move`);
  }
  assert.deepEqual(computeActionOffsets('backflip', 0.5), rest);
  // A spin comes back round to where it started instead of snapping there.
  assert.ok(Math.abs(computeActionOffsets('spin', 0.999).rotY - Math.PI * 2) < 0.01);
});

test('normalizeAction accepts names, keyed actions, and nothing', () => {
  assert.deepEqual(normalizeAction(null), { name: null, key: 0 });
  assert.deepEqual(normalizeAction('nod'), { name: 'nod', key: 'nod' });
  assert.deepEqual(normalizeAction({ name: 'nod', key: 7 }), { name: 'nod', key: 7 });
});

test('every emotion has a valid upper-body posture using only recognized bones', () => {
  assert.deepEqual(Object.keys(EMOTION_BODY_POSES).sort(), [...ALLOWED_EMOTIONS].sort());
  const validBones = new Set(SKELETAL_BONES);
  for (const [emotion, pose] of Object.entries(EMOTION_BODY_POSES)) {
    for (const [bone, vec] of Object.entries(pose)) {
      assert.ok(validBones.has(bone), `${emotion} drives unrecognized bone ${bone}`);
      assert.equal(vec.length, 3);
      assert.ok(vec.every(Number.isFinite));
    }
  }
});

test('skeletal gestures start and end at zero and animate real bones mid-gesture', () => {
  const rest = computeActionBoneOffsets(null, 0.5);
  assert.equal(rest.weight, 0);
  const validBones = new Set(SKELETAL_BONES);

  for (const action of ALLOWED_ACTIONS) {
    assert.deepEqual(computeActionBoneOffsets(action, 0), rest);
    assert.deepEqual(computeActionBoneOffsets(action, 1), rest);
    const mid = computeActionBoneOffsets(action, 0.35);
    assert.ok(mid.weight > 0, `${action} has no skeletal weight`);
    const touched = [...Object.keys(mid.override), ...Object.keys(mid.additive)];
    assert.ok(touched.length > 0, `${action} moves no bones`);
    for (const bone of touched) {
      assert.ok(validBones.has(bone), `${action} drives unrecognized bone ${bone}`);
    }
  }
  assert.deepEqual(computeActionBoneOffsets('backflip', 0.5), rest);
});

test('computeSkeletonPose relaxes A-pose arms and layers speech, emotion, and gestures', () => {
  const idle = computeSkeletonPose({ time: 0, emotion: 'neutral' });
  assert.ok(idle.bones.upperarm_r[2] > 0.3, 'right arm stays stuck in A-pose');
  assert.ok(idle.bones.upperarm_l[2] < -0.3, 'left arm stays stuck in A-pose');
  assert.ok(idle.fingers.index_01_r[0] > 0.1, 'idle fingers are not softly curled');

  const waving = computeSkeletonPose({ time: 0, emotion: 'happy', actionName: 'wave', actionProgress: 0.5 });
  assert.ok(waving.bones.upperarm_r[2] < -0.4, 'wave does not raise right upper arm');
  assert.ok(waving.fingers.index_01_r[0] < 0, 'wave does not open right fingers');

  const cheering = computeSkeletonPose({ time: 0, emotion: 'excited', actionName: 'cheer', actionProgress: 0.5 });
  assert.ok(cheering.bones.upperarm_r[2] < -0.8 && cheering.bones.upperarm_l[2] > 0.8);
  assert.ok(cheering.fingers.index_01_r[0] > idle.fingers.index_01_r[0]);

  const speaking = computeSkeletonPose({ time: 0.3, amplitude: 0.8, isStreaming: true });
  for (const vec of [...Object.values(speaking.bones), ...Object.values(speaking.fingers)]) {
    assert.ok(vec.every(Number.isFinite));
  }

  // Reusing a pre-allocated buffer yields identical rotations without cross-frame bleed.
  const buf = createSkeletonPoseBuffer();
  const reusedWave = computeSkeletonPose({ time: 0, emotion: 'happy', actionName: 'wave', actionProgress: 0.5 }, buf);
  assert.equal(reusedWave, buf);
  assert.deepEqual(reusedWave, waving);
  const reusedIdle = computeSkeletonPose({ time: 0, emotion: 'neutral' }, buf);
  assert.deepEqual(reusedIdle, idle);
});
