import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import * as THREE from 'three';
import { GLTFLoader } from 'three/addons/loaders/GLTFLoader.js';
import {
  applyAvatarPose,
  captureAvatarRig,
  classifyAvatarUrl,
  prepareAvatarModel,
} from '../src/utils/avatarModel.js';
import { computeSkeletonPose } from '../src/utils/avatarMotion.js';

const AVATARS = ['tiffany_3d', 'greg_3d', 'friendly_ai_3d'];
const JSON_CHUNK = 0x4e4f534a;

// Load a bundled avatar without its images, which Node cannot decode.
async function loadAvatar(name) {
  const file = readFileSync(new URL(`../public/avatars/${name}.glb`, import.meta.url));
  const jsonLength = file.readUInt32LE(12);
  const doc = JSON.parse(file.subarray(20, 20 + jsonLength));
  doc.materials = doc.materials.map((material) => ({ name: material.name }));
  delete doc.images;
  delete doc.textures;
  delete doc.samplers;

  const text = JSON.stringify(doc);
  const json = Buffer.from(text.padEnd(text.length + ((4 - (Buffer.byteLength(text) % 4)) % 4)));
  const binary = file.subarray(20 + jsonLength);
  const header = Buffer.from(file.subarray(0, 20));
  header.writeUInt32LE(20 + json.length + binary.length, 8);
  header.writeUInt32LE(json.length, 12);
  header.writeUInt32LE(JSON_CHUNK, 16);
  const glb = Uint8Array.from(Buffer.concat([header, json, binary]));

  const { scene } = await new GLTFLoader().parseAsync(glb.buffer, '');
  scene.updateMatrixWorld(true);
  return scene;
}

// The skin mesh is the one that can blink.
function findSkin(root) {
  let skin;
  root.traverse((child) => {
    if (child.isSkinnedMesh && 'eyeBlinkLeft' in (child.morphTargetDictionary || {})) skin ??= child;
  });
  return skin;
}

function skinPoint(skin, index) {
  return skin.getVertexPosition(index, new THREE.Vector3()).applyMatrix4(skin.matrixWorld);
}

/** Every point a face shape moves at full strength, with where it rests and how far it goes. */
function movedPoints(skin, shape) {
  const moves = skin.geometry.morphAttributes.position[skin.morphTargetDictionary[shape]];
  const found = [];
  for (let i = 0; i < moves.count; i += 1) {
    const move = new THREE.Vector3().fromBufferAttribute(moves, i);
    if (move.length() > 1e-4) found.push({ point: skinPoint(skin, i), move });
  }
  return found;
}

/** A plain copy of the skin with the given face shapes applied, for ray tests. */
function shapedSkin(skin, shapes) {
  for (const name of ['eyeBlinkLeft', 'eyeBlinkRight']) {
    skin.morphTargetInfluences[skin.morphTargetDictionary[name]] = shapes[name] ?? 0;
  }
  const { count } = skin.geometry.attributes.position;
  const points = new Float32Array(count * 3);
  for (let i = 0; i < count; i += 1) skinPoint(skin, i).toArray(points, i * 3);
  const geometry = new THREE.BufferGeometry();
  geometry.setAttribute('position', new THREE.BufferAttribute(points, 3));
  geometry.setIndex(skin.geometry.index);
  return new THREE.Mesh(geometry, new THREE.MeshBasicMaterial({ side: THREE.DoubleSide }));
}

function averageHeight(root, material) {
  const heights = [];
  root.traverse((child) => {
    if (!child.isSkinnedMesh || !material.test(child.material.name)) return;
    for (let i = 0; i < child.geometry.attributes.position.count; i += 1) heights.push(skinPoint(child, i).y);
  });
  return heights.reduce((sum, y) => sum + y, 0) / heights.length;
}

for (const name of AVATARS) {
  test(`${name}: gestures move the whole body and leave the cached model alone`, async () => {
    const scene = await loadAvatar(name);
    const original = skinPoint(findSkin(scene), 0);
    const group = new THREE.Group();
    group.add(prepareAvatarModel(scene));
    group.updateMatrixWorld(true);

    const size = new THREE.Box3().setFromObject(group).getSize(new THREE.Vector3());
    assert.ok(Math.abs(size.y - 2.8) < 0.01, `drawn ${size.y.toFixed(2)} units tall`);

    const skin = findSkin(group);
    const before = skinPoint(skin, 0);
    group.position.y = 0.5;
    group.updateMatrixWorld(true);
    assert.ok(Math.abs(skinPoint(skin, 0).y - before.y - 0.5) < 1e-4, 'the body did not follow the avatar');
    assert.deepEqual(skinPoint(findSkin(scene), 0).toArray(), original.toArray());
  });

  test(`${name}: a blink covers the eyes and leaves the brows alone`, async () => {
    const scene = await loadAvatar(name);
    const skin = findSkin(scene);
    for (const [blink, eyeName] of [['eyeBlinkLeft', 'EyeL'], ['eyeBlinkRight', 'EyeR']]) {
      const eye = scene.getObjectByName(eyeName).getWorldPosition(new THREE.Vector3());
      const seen = (shape) => {
        const mesh = shapedSkin(skin, shape);
        const ray = new THREE.Raycaster(eye.clone().setZ(eye.z + 0.1), new THREE.Vector3(0, 0, -1));
        return ray.intersectObject(mesh)[0]?.point.z ?? -Infinity;
      };
      // Straight ahead the pupil is visible with open lids, and hidden behind them when shut.
      assert.ok(seen({}) < eye.z, `${eyeName} is not visible through its eyelids`);
      assert.ok(seen({ [blink]: 1 }) > eye.z + 0.0135, `${eyeName} stays open during a blink`);

      const moved = movedPoints(skin, blink);
      assert.ok(moved.every(({ point }) => point.y < eye.y + 0.02), 'the brow moves with the blink');
    }
  });

  test(`${name}: speech moves the jaw, not the neck or upper lip`, async () => {
    const scene = await loadAvatar(name);
    const skin = findSkin(scene);
    const lipHeight = averageHeight(scene, /lips/);
    const moved = movedPoints(skin, 'jawOpen');
    const lowest = Math.max(...moved.map(({ point }) => lipHeight - point.y));
    const furthest = Math.max(...moved.map(({ move }) => move.length()));
    assert.ok(moved.length > 50, 'the mouth never opens');
    assert.ok(lowest < 0.08, `skin ${(lowest * 100).toFixed(0)} cm below the lips moves`);
    assert.ok(furthest < 0.03, `skin moves ${(furthest * 100).toFixed(1)} cm`);
  });

  test(`${name}: skeletal gestures raise arms/hands, nod the head, and keep the cached scene untouched`, async () => {
    const scene = await loadAvatar(name);
    const cachedHand = scene.getObjectByName('hand_r').getWorldPosition(new THREE.Vector3()).clone();
    const copy = prepareAvatarModel(scene);
    const rig = captureAvatarRig(copy);
    assert.equal(rig.hasRig, true);
    assert.ok(rig.bones.size >= 30, `expected upper-body + finger bones, got ${rig.bones.size}`);

    const worldOf = (boneName) => {
      copy.updateMatrixWorld(true);
      return copy.getObjectByName(boneName).getWorldPosition(new THREE.Vector3());
    };

    // Relaxed idle lowers both hands closer to the torso than raw A-pose.
    applyAvatarPose(rig, computeSkeletonPose({ time: 0, emotion: 'neutral' }), 1);
    const idleHandR = worldOf('hand_r');
    const idleHandL = worldOf('hand_l');
    const shoulderR = worldOf('upperarm_r');
    const pelvisRest = worldOf('pelvis');
    const idleEyeL = worldOf('EyeL');
    assert.ok(idleHandR.y < shoulderR.y, 'idle hand_r should rest below the shoulder');

    // Wave lifts the right hand above shoulder height and sweeps it side-to-side.
    applyAvatarPose(rig, computeSkeletonPose({ time: 0, actionName: 'wave', actionProgress: 0.30 }), 1);
    const waveRight = worldOf('hand_r');
    applyAvatarPose(rig, computeSkeletonPose({ time: 0, actionName: 'wave', actionProgress: 0.50 }), 1);
    const waveLeft = worldOf('hand_r');
    assert.ok(waveRight.y > shoulderR.y + 0.2, `wave hand_r did not rise above shoulder (${waveRight.y.toFixed(2)} <= ${shoulderR.y.toFixed(2)})`);
    assert.ok(Math.abs(waveRight.x - waveLeft.x) > 0.12, `wave hand_r did not sweep horizontally (${waveRight.x.toFixed(2)} vs ${waveLeft.x.toFixed(2)})`);

    // Cheer lifts both hands above shoulder height.
    applyAvatarPose(rig, computeSkeletonPose({ time: 0, actionName: 'cheer', actionProgress: 0.50 }), 1);
    const cheerR = worldOf('hand_r');
    const cheerL = worldOf('hand_l');
    assert.ok(cheerR.y > shoulderR.y + 0.35 && cheerL.y > shoulderR.y + 0.35, 'cheer must raise both hands');

    // Nod pitches the head and attached eyes without shifting the pelvis.
    applyAvatarPose(rig, computeSkeletonPose({ time: 0, actionName: 'nod', actionProgress: 0.125 }), 1);
    const nodEyeL = worldOf('EyeL');
    const nodPelvis = worldOf('pelvis');
    assert.ok(nodEyeL.distanceTo(idleEyeL) > 0.015, 'nod did not move the head/eyes');
    assert.ok(nodPelvis.distanceTo(pelvisRest) < 1e-4, 'nod shifted the pelvis');

    // Blush raises both hands above idle toward the upper chest.
    applyAvatarPose(rig, computeSkeletonPose({ time: 0, actionName: 'blush', actionProgress: 0.5 }), 1);
    const blushR = worldOf('hand_r');
    const blushL = worldOf('hand_l');
    assert.ok(blushR.y > idleHandR.y + 0.3 && blushL.y > idleHandL.y + 0.3, 'blush did not lift hands');

    // Tiffany's long hair has light shoulder weights; raising arms must not stretch its height.
    if (name === 'tiffany_3d') {
      const hairHeight = () => {
        copy.updateMatrixWorld(true);
        const box = new THREE.Box3();
        const pt = new THREE.Vector3();
        copy.traverse((c) => {
          if (!c.isSkinnedMesh || !c.name.includes('long01')) return;
          c.skeleton.update();
          for (let i = 0; i < c.geometry.attributes.position.count; i += 4) {
            box.expandByPoint(c.getVertexPosition(i, pt).applyMatrix4(c.matrixWorld));
          }
        });
        return box.getSize(new THREE.Vector3()).y;
      };
      applyAvatarPose(rig, computeSkeletonPose({ time: 0, emotion: 'neutral' }), 1);
      const idleHairH = hairHeight();
      applyAvatarPose(rig, computeSkeletonPose({ time: 0, actionName: 'cheer', actionProgress: 0.5 }), 1);
      const cheerHairH = hairHeight();
      assert.ok(Math.abs(cheerHairH - idleHairH) < 0.08, `cheer distorted hair height (${idleHairH.toFixed(2)} -> ${cheerHairH.toFixed(2)})`);
    }

    // Shared cached scene remains untouched.
    scene.updateMatrixWorld(true);
    assert.deepEqual(
      scene.getObjectByName('hand_r').getWorldPosition(new THREE.Vector3()).toArray(),
      cachedHand.toArray(),
    );
  });
}

test('captureAvatarRig and applyAvatarPose degrade safely on unrigged models', () => {
  const plain = new THREE.Group();
  plain.add(new THREE.Mesh(new THREE.BoxGeometry(), new THREE.MeshBasicMaterial()));
  const rig = captureAvatarRig(plain);
  assert.equal(rig.hasRig, false);
  assert.equal(rig.bones.size, 0);
  assert.doesNotThrow(() => applyAvatarPose(rig, computeSkeletonPose({ actionName: 'wave', actionProgress: 0.5 }), 1));
});

test('applyAvatarPose slerps smoothly with alpha < 1 and handles boundary alpha values', async () => {
  const scene = await loadAvatar('friendly_ai_3d');
  const copy = prepareAvatarModel(scene);
  const rig = captureAvatarRig(copy);
  const idle = computeSkeletonPose({ time: 0, emotion: 'neutral' });
  const wave = computeSkeletonPose({ time: 0, actionName: 'wave', actionProgress: 0.5 });

  applyAvatarPose(rig, idle, 1);
  const startQuat = rig.bones.get('upperarm_r').bone.quaternion.clone();

  applyAvatarPose(rig, wave, 0.2);
  const step1 = rig.bones.get('upperarm_r').bone.quaternion.clone();
  assert.ok(step1.angleTo(startQuat) > 0.05, 'alpha=0.2 should move toward target');

  for (let i = 0; i < 30; i += 1) {
    applyAvatarPose(rig, wave, 0.2);
  }
  const converged = rig.bones.get('upperarm_r').bone.quaternion.clone();
  applyAvatarPose(rig, wave, 1);
  const exact = rig.bones.get('upperarm_r').bone.quaternion.clone();
  assert.ok(converged.angleTo(exact) < 0.02, 'multi-frame slerp should converge to target');

  // Boundary alpha values must clamp cleanly and leave unit quaternions:
  // alpha <= 0 keeps current pose; alpha >= 1 or NaN snaps to target.
  for (const noopAlpha of [0, -0.5]) {
    applyAvatarPose(rig, idle, noopAlpha);
    const q = rig.bones.get('upperarm_r').bone.quaternion;
    assert.ok(Math.abs(q.length() - 1) < 1e-5);
    assert.ok(q.angleTo(exact) < 1e-5, `alpha=${noopAlpha} must leave pose unchanged`);
  }
  for (const snapAlpha of [1.5, Number.NaN]) {
    applyAvatarPose(rig, wave, 1);
    applyAvatarPose(rig, idle, snapAlpha);
    const q = rig.bones.get('upperarm_r').bone.quaternion;
    assert.ok(Math.abs(q.length() - 1) < 1e-5);
    assert.ok(q.angleTo(startQuat) < 1e-5, `alpha=${snapAlpha} must snap to target`);
  }
});

test('prepareAvatarModel clones multi-material arrays without mutating originals', () => {
  const matA = new THREE.MeshStandardMaterial({ color: 0xff0000 });
  const matB = new THREE.MeshStandardMaterial({ color: 0x00ff00 });
  const group = new THREE.Group();
  const mesh = new THREE.Mesh(new THREE.BoxGeometry(), [matA, matB]);
  group.add(mesh);
  const copy = prepareAvatarModel(group);
  let clonedMesh = null;
  copy.traverse((child) => {
    if (child.isMesh) clonedMesh = child;
  });
  assert.ok(Array.isArray(clonedMesh.material) && clonedMesh.material.length === 2);
  assert.notEqual(clonedMesh.material[0], matA);
  assert.notEqual(clonedMesh.material[1], matB);
});

test('classifyAvatarUrl handles glb priority, gif portraits, query strings, and empty input', () => {
  assert.equal(classifyAvatarUrl('/avatars/greg_3d.glb'), 'glb');
  assert.equal(classifyAvatarUrl('https://cdn.example/model.glb?v=2'), 'glb');
  assert.equal(classifyAvatarUrl('/api/avatars/portrait.gif'), 'image');
  assert.equal(classifyAvatarUrl('/api/avatars/portrait.webp?t=1'), 'image');
  assert.equal(classifyAvatarUrl('/avatars/custom'), 'image');
  assert.equal(classifyAvatarUrl(''), 'none');
  assert.equal(classifyAvatarUrl(null), 'none');
});
