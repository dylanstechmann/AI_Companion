import * as THREE from 'three';
import { clone as cloneWithSkeleton } from 'three/addons/utils/SkeletonUtils.js';
import { SKELETAL_BONES } from './avatarMotion.js';

// Scene units. The camera, orbit target and floor shadow are placed for this height.
const AVATAR_HEIGHT = 2.8;

const RIG_BONE_SET = new Set(SKELETAL_BONES);
const _scratchEuler = new THREE.Euler(0, 0, 0, 'XYZ');
const _scratchWorldDelta = new THREE.Quaternion();
const _scratchLocalDelta = new THREE.Quaternion();
const _scratchTarget = new THREE.Quaternion();

/**
 * Copy a loaded avatar so it can be posed without changing the shared cached scene.
 * The copy is centered at the origin and scaled to one height, so all avatars frame alike.
 *
 * Rigged bodies need their skeleton copied too. With a plain `scene.clone()` the body
 * stays attached to the original bones, so sizing and gestures move only the eyes.
 */
export function prepareAvatarModel(scene) {
  const model = cloneWithSkeleton(scene);
  model.traverse((child) => {
    if (!child.isMesh || !child.material) return;
    // Multi-primitive meshes can hold an array of materials.
    child.material = Array.isArray(child.material)
      ? child.material.map((material) => material.clone())
      : child.material.clone();
  });

  model.updateMatrixWorld(true);
  const box = new THREE.Box3().setFromObject(model);
  const size = box.getSize(new THREE.Vector3());
  model.position.sub(box.getCenter(new THREE.Vector3()));

  const wrapper = new THREE.Group();
  wrapper.add(model);
  wrapper.scale.setScalar(AVATAR_HEIGHT / (Math.max(size.x, size.y, size.z) || 1));
  return wrapper;
}

/**
 * Snapshot rest quaternions for any recognized upper-body bones on `root`.
 * Call once before `root` is rotated by a parent group so `restWorld` stays
 * aligned with character space (+X left, +Y up, +Z forward).
 */
export function captureAvatarRig(root) {
  const bones = new Map();
  if (!root || typeof root.traverse !== 'function') {
    return { bones, hasRig: false };
  }
  root.updateMatrixWorld(true);
  root.traverse((child) => {
    if (!child.isBone || !RIG_BONE_SET.has(child.name) || bones.has(child.name)) return;
    const restWorld = child.getWorldQuaternion(new THREE.Quaternion());
    bones.set(child.name, {
      bone: child,
      restLocal: child.quaternion.clone(),
      restWorld,
      restWorldInv: restWorld.clone().invert(),
    });
  });
  const hasRig = bones.has('head') && bones.has('upperarm_r') && bones.has('lowerarm_r');
  return { bones, hasRig };
}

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

/**
 * Apply a `computeSkeletonPose()` result to a captured rig.
 * `bones` rotations are conjugated from character space into each bone's local frame;
 * `fingers` rotations apply directly in bone-local space (+X curls inward).
 */
export function applyAvatarPose(rig, pose, alpha = 1) {
  if (!rig?.bones?.size) return;
  const bodyRotations = pose?.bones || {};
  const fingerRotations = pose?.fingers || {};
  const blend = Number.isFinite(alpha) ? Math.min(1, Math.max(0, alpha)) : 1;

  for (const [name, entry] of rig.bones) {
    const bodyVec = bodyRotations[name];
    const fingerVec = fingerRotations[name];

    if (bodyVec) {
      _scratchEuler.set(bodyVec[0], bodyVec[1], bodyVec[2], 'XYZ');
      _scratchWorldDelta.setFromEuler(_scratchEuler);
      _scratchLocalDelta
        .copy(entry.restWorldInv)
        .multiply(_scratchWorldDelta)
        .multiply(entry.restWorld);
      _scratchTarget.copy(entry.restLocal).multiply(_scratchLocalDelta);
    } else if (fingerVec) {
      _scratchEuler.set(fingerVec[0], fingerVec[1], fingerVec[2], 'XYZ');
      _scratchLocalDelta.setFromEuler(_scratchEuler);
      _scratchTarget.copy(entry.restLocal).multiply(_scratchLocalDelta);
    } else {
      _scratchTarget.copy(entry.restLocal);
    }

    if (blend >= 1) {
      entry.bone.quaternion.copy(_scratchTarget);
    } else {
      entry.bone.quaternion.slerp(_scratchTarget, blend);
    }
  }
}
