"""Adapt two VRF 21.2 glTF armatures to the Viewmodel NLA interface."""
from pathlib import Path

import bpy
import numpy as np
from bpy_extras import anim_utils
from mathutils import Matrix, Vector

from . import cs2_anim as anim, cs2_gamedata as gd


# V3 imports in metres, with Source +X along Blender -Y. Unlike the older
# agent importer, BLENDER keeps each glTF joint's own coordinate frame.
_AXES = Matrix(((0, 1, 0, 0), (-1, 0, 0, 0), (0, 0, 1, 0), (0, 0, 0, 1)))
_INCH = 0.0254
_VM = gd.ANIM_ROOT + "viewmodel/"
_FOLDERS = {
    "m4a1_silencer": "rifle/_default_rifle",
    "usp_silencer": "pistol/_default_pistol",
    "knife_default_ct": "knife/_default_knife",
    "glock18": "pistol/pistol_glock18",
    "scar20": "rifle/rifle_scar20",
}


def _clips(vpk, name):
    folder = _FOLDERS.get(name, gd.WEAPON_CLIP_FOLDERS.get(name))
    if folder is None and name.startswith("knife_"):
        folder = "knife/" + name
    if folder == "grenade/_default_grenade" and name != "decoy":
        folder = "grenade/grenade_" + name
    if not folder:
        raise ValueError("No Viewmodel folder for " + name)

    prefix = _VM + folder + "/"
    paths = {}
    for path in sorted(p for p in vpk.entries if p.startswith(prefix) and p.endswith(".vnmclip_c")):
        stem = anim.clip_stem(path)
        if stem not in paths or path.endswith(gd.NON_ADDITIVE):
            paths[stem] = path
    # The model, folder and clip suffix can all differ (ak47 / rifle_ak / _ak).
    idle = min((s for s in paths if s.startswith(("idle_", "idle1_"))),
               key=len, default=None)
    if idle is None:
        raise RuntimeError("No Viewmodel idle for " + name)
    suffix = idle[idle.index("_"):]
    yield "firstperson_idle", paths.pop(idle)
    for stem, path in paths.items():
        yield "firstperson_" + stem.removesuffix(suffix), path


def _frame(p, q):
    return _AXES @ anim.local_matrix(p, q)


def adapt_bare(context, arm):
    """Move a legacy v_bare_arms bind into modern Viewmodel pose space."""
    basis = arm.matrix_basis.copy()
    if not 0.0253 < basis.to_scale().x < 0.0255:
        raise ValueError("Unsupported Bare Arms rig. Select the local Source v_bare_arms model.")
    arm.data.transform(basis)
    arm.matrix_basis = Matrix.Identity(4)
    for mesh in arm.children:
        if mesh.type == 'MESH':
            mesh.data.transform(basis, shape_keys=True)
            mesh['cs2_game_limb'] = True
    # Legacy forearms and the mirrored right fingers use opposite joint axes.
    # Change rest frames, not the animated rig shared by the other gloves.
    objects = context.view_layer.objects
    active = objects.active
    try:
        objects.active = arm
        arm.select_set(True)
        bpy.ops.object.mode_set(mode='EDIT')
        try:
            for b in arm.data.edit_bones:
                b.use_connect = False
            for b in arm.data.edit_bones:
                name = b.name.lower()
                if name.startswith('arm_lower_'):
                    axis = 'X' if name.startswith('arm_lower_l') else 'Y'
                elif name.endswith('_r') and name.startswith(('hand_', 'finger_')):
                    axis = 'Z'
                else:
                    continue
                b.matrix = b.matrix @ Matrix.Rotation(np.pi, 4, axis)
        finally:
            bpy.ops.object.mode_set(mode='OBJECT')
    finally:
        objects.active = active
    arm['cs2_legacy_hands'] = True


def _extend(context, rig, hands, sk):
    """Mirror the glove bind and hierarchy for _follow; retain VM helper bones."""
    # Some first-person gloves come from a full agent. Do not copy the
    # pelvis, face and body hierarchy into the reusable Viewmodel rig.
    glove = {b.name.lower(): b for b in hands.data.bones
             if b.name.lower().startswith(('arm_', 'hand_', 'finger_'))}
    names = [glove[n.lower()].name if n.lower() in glove else n for n in sk.bones]
    rp, rq = gd.model_space(gd.Clip({}), sk)[:2]
    specs = {}
    for i, name in enumerate(names):
        parent = sk.parents[i]
        specs[name] = (_frame(rp[0, i] * _INCH, rq[0, i]), _INCH,
                       names[parent] if parent >= 0 else None)
    for b in glove.values():
        parent = b.parent.name if b.parent and b.parent.name.lower() in glove else None
        specs[b.name] = (b.matrix_local.copy(), b.length, parent)
    # Legacy _idle checks this exact joint name. Follow its V3 equivalent
    # without renaming any skinned bones or invalidating the glTF actions.
    for side in "rl":
        source = rig.data.bones.get("ag1_hand_" + side)
        if source:
            specs["weapon_hand_" + side] = (source.matrix_local.copy(), source.length, source.name)
        elif side == "r":
            specs["weapon_hand_r"] = (specs["wpn"][0], _INCH, "wpn")

    objects = context.view_layer.objects
    active, selected = objects.active, list(context.selected_objects)
    try:
        for obj in selected:
            obj.select_set(False)
        objects.active = rig
        rig.select_set(True)
        bpy.ops.object.mode_set(mode='EDIT')
        try:
            bones = rig.data.edit_bones
            added = []
            for name, (matrix, length, parent) in specs.items():
                if name in bones:
                    continue
                bone = bones.new(name)
                bone.tail = (0, length, 0)
                bone.matrix = matrix
                bone.use_deform = False
                added.append((bone, parent))
            for bone, parent in added:
                if parent:
                    bone.parent = bones[parent]
        finally:
            bpy.ops.object.mode_set(mode='OBJECT')
    finally:
        rig.select_set(False)
        for obj in selected:
            obj.select_set(True)
        objects.active = active
    return names


def _samples(cp, names, item, order, rig):
    """One time base for the VM skeleton and its item-local secondary clip."""
    secondary = next((s for s in cp.clip.secondary if s.skeleton == item.name), None)
    if secondary is None:
        raise RuntimeError("Missing secondary skeleton for " + cp.path)
    p, q = gd.model_space(secondary, item)[:2]
    anchor = cp.skel.index["wpn"]
    wp = cp.mp[:, anchor:anchor + 1]
    wq = cp.mr[:, anchor:anchor + 1]
    pos = np.concatenate((cp.mp, wp + gd.quat_rotate(wq, p)), axis=1) * _INCH
    rot = np.concatenate((cp.mr, gd.quat_mul(wq, q)), axis=1)
    by_name = {b.name.lower(): b.name for b in order}
    targets = list(enumerate(names))
    targets.extend((len(names) + i, by_name[n.lower()]) for i, n in enumerate(item.bones)
                   if n.lower() in by_name)
    samples = {name: np.empty((cp.frames, 7)) for _, name in targets}
    for f in range(cp.frames):
        poses = {name: _frame(pos[f, i], rot[f, i]) for i, name in targets}
        for name, m in anim.basis_from_pose(rig, poses, order).items():
            samples[name][f, :3] = m.translation
            samples[name][f, 3:] = m.to_quaternion()

    # VM has no forearm twist tracks. Split wrist twist like anim.add_twist,
    # using the glove's actual local bind rather than the old agent bind.
    for side in "lr":
        hand = by_name["hand_" + side]
        lower = by_name["arm_lower_" + side]
        rest = rig.data.bones[lower].matrix_local.inverted() @ rig.data.bones[hand].matrix_local
        axis = rest.to_quaternion().inverted() @ Vector((1, 0, 0))
        wrist = samples[hand][:, 3:]
        angle = np.arctan2(wrist[:, 1:] @ np.array(axis), wrist[:, 0])
        for template, fraction in anim.LOWER_TWIST:
            name = by_name.get(template.format(side))
            if name:
                values = samples[name] = np.zeros((cp.frames, 7))
                values[:, 3] = np.cos(angle * fraction)
                values[:, 4] = np.sin(angle * fraction)
    return samples


def _write(action, rig, frames, samples):
    slot = action.slots.new(id_type='OBJECT', name=rig.name)
    bag = anim_utils.action_ensure_channelbag_for_slot(action, slot)
    for name, values in samples.items():
        path = rig.pose.bones[name].path_from_id()
        quat = values[:, 3:]
        # Pick the same hemisphere as the preceding sample even across 180°.
        flips = np.sum(quat[1:] * quat[:-1], axis=1) < 0
        quat[1:] *= np.cumprod(np.where(flips, -1, 1))[:, None]
        for i, channel in enumerate(values.T):
            prop = ".location" if i < 3 else ".rotation_quaternion"
            step = max(1, len(frames) - 1) if np.ptp(channel) < 1e-6 else 1
            anim.write_curve(bag, path + prop, i if i < 3 else i - 3,
                             frames[::step], channel[::step], name)
    return slot


def prepare(context, rig, hands, model_path):
    """Prepare freshly imported BLENDER armatures; caller runs _idle and _follow."""
    if context.mode != 'OBJECT' or rig == hands or any(
            getattr(o, "type", None) != 'ARMATURE' for o in (rig, hands)):
        raise ValueError("Viewmodel needs two separate armatures in Object mode")
    if not {"hand_l", "hand_r"} <= {b.name.lower() for b in hands.data.bones}:
        raise ValueError("Missing Viewmodel hand bones")
    ad = rig.animation_data_create()
    if ad.nla_tracks.get("firstperson_idle"):
        return rig
    name = gd.weapon_skeleton_name(Path(model_path).stem)
    path = anim.game_vpk_path() if anim.ADDON in context.preferences.addons else gd.find_game_vpk()
    if not path:
        raise RuntimeError("CS2 not found. Set the game folder in the add-on preferences.")
    vpk = gd.game_vpk(path)
    clips = list(_clips(vpk, name))
    item = gd.skeleton(vpk, "animation/skeletons/weapons/" + name + ".vnmskel")
    render = context.scene.render
    fps = render.fps / render.fps_base
    actions = []
    try:
        for label, path in clips:
            cp = anim.ClipPose(vpk, path)
            if not actions:
                names = _extend(context, rig, hands, cp.skel)
                order = anim.depth_order(rig)
            samples = _samples(cp, names, item, order, rig)
            frames = np.arange(cp.frames) * (fps / cp.clip.fps)
            action = bpy.data.actions.new(label)
            actions.append(action)
            slot = _write(action, rig, frames, samples)
            track = ad.nla_tracks.new()
            track.name = label
            track.mute = True
            strip = track.strips.new(label, 1, action)
            strip.action_slot = slot
    except Exception:
        for track in list(ad.nla_tracks):
            if any(s.action in actions for s in track.strips):
                ad.nla_tracks.remove(track)
        for action in actions:
            if not action.users:
                bpy.data.actions.remove(action)
        raise

    for obj in (rig, hands):
        if obj.animation_data:
            obj.animation_data.action = None
            for track in obj.animation_data.nla_tracks:
                track.mute = True
        for pb in obj.pose.bones:
            pb.rotation_mode = 'QUATERNION'
            pb.matrix_basis = Matrix.Identity(4)
    ad.action = actions[0]
    ad.action_slot = actions[0].slots[0]
    context.view_layer.update()
    return rig
