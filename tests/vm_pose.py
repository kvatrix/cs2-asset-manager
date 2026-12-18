"""Blender 5 --background --factory-startup --disable-autoexec --python-exit-code 1 -P tests/vm_pose.py -- D:/3d_cs2 LOCAL"""

import sys
import tempfile
from pathlib import Path

import addon_utils
import bpy


def _close(first, second, *, tolerance=.0001):
    error = max(abs(a - b) for row1, row2 in zip(first, second) for a, b in zip(row1, row2))
    assert error < tolerance, (error, first, second)


def _matrix(context, obj, bone, world=False):
    evaluated = obj.evaluated_get(context.evaluated_depsgraph_get())
    matrix = evaluated.pose.bones[bone].matrix.copy()
    return evaluated.matrix_world @ matrix if world else matrix


def _timeline(rig):
    ad = rig.animation_data
    strips = tuple((track.name, track.mute, tuple((s.name, s.action.name, s.frame_start, s.frame_end)
                                                 for s in track.strips))
                   for track in ad.nla_tracks)
    return ad.action.name if ad.action else None, strips


def run(addon, context, folder):
    from CS2_ASSET_MANAGER_FULL_V3 import cs2_vm_pose as pose
    if not pose.CS2VM_OT_hand_pose.is_registered:
        pose.register()
    slots, view = addon.cs2_vm_slots, addon.cs2_viewmodel
    scene = context.scene
    vm = slots.active(scene)
    vm.model = 'pist1'
    vm.sleeves = 'sleeve_ctm_fbi'
    assert bpy.ops.cs2_vm.import_model() == {'FINISHED'}
    vm.clip = 'draw'
    assert bpy.ops.cs2_vm.clip(command='INSERT', start=14, frames=22) == {'FINISHED'}
    vm.rig.animation_data.use_nla = True
    source = vm.rig
    timeline = _timeline(source)
    root_bone = pose._weapon_bone(source)
    gloves = view._hands(vm).parent
    followers = {p.object for p in vm.parts if p.object.type == 'ARMATURE' and p.object != source}
    pairs = [(obj, b.name) for obj in followers for b in obj.pose.bones
             if b.name.lower().startswith(('hand_', 'finger_', 'arm_lower_'))]
    samples = {}
    for frame in (1, 16, 29):
        scene.frame_set(frame)
        samples[frame] = [_matrix(context, *pair) for pair in pairs]
    neutral_gun = _matrix(context, source, root_bone)
    controls = pose.build(context, vm)
    assert pose.build(context, vm) == controls
    assert controls.parent == source and controls in {p.object for p in vm.parts}
    assert _timeline(source) == timeline
    _close(neutral_gun, _matrix(context, source, root_bone), tolerance=.001)
    for frame, matrices in samples.items():
        scene.frame_set(frame)
        for pair, before in zip(pairs, matrices):
            try:
                _close(before, _matrix(context, *pair), tolerance=.001)
            except AssertionError as exc:
                raise AssertionError(f"Neutral pose changed {pair[0].name} / {pair[1]} at {frame}") from exc

    scene.frame_set(16)
    wrists = {side: controls.pose.bones[f'Wrist.{side}'] for side in 'LR'}
    thumb = controls.pose.bones['Thumb 1.L']
    left, right = (wrists[s].bone[pose._SOURCE] for s in 'LR')
    finger = thumb.bone[pose._SOURCE]
    left_glove, right_glove, finger_glove = (
        next(b.name for b in gloves.pose.bones if b.name.lower() == name.lower())
        for name in (left, right, finger))
    previous_source = _matrix(context, source, left)
    previous_right = _matrix(context, gloves, right_glove)
    previous_left = _matrix(context, gloves, left_glove)
    wrists['L'].location.x = wrists['L'].bone.length * .25
    thumb.rotation_euler.z = .35
    thumb.keyframe_insert("rotation_euler", frame=16)
    wrists['L'].keyframe_insert("location", frame=16)
    context.view_layer.update()
    after_edit = _matrix(context, gloves, left_glove)
    assert (after_edit.translation - previous_left.translation).length > wrists['L'].bone.length * .2
    previous_finger = samples[16][pairs.index((gloves, finger_glove))]
    wrist_only = after_edit @ previous_left.inverted() @ previous_finger
    finger_edit = _matrix(context, gloves, finger_glove)
    assert wrist_only.to_quaternion().rotation_difference(finger_edit.to_quaternion()).angle > .2
    _close(_matrix(context, source, left), previous_source)
    _close(_matrix(context, gloves, right_glove), previous_right)

    external = bpy.data.objects.new("Attachment prop", None)
    scene.collection.objects.link(external)
    context.view_layer.update()
    before_left = _matrix(context, controls, wrists['L'].name, world=True)
    pose.bind(context, vm, 'L', 'OBJECT', external)
    after_bind = _matrix(context, controls, wrists['L'].name, world=True)
    _close(after_bind, before_left)
    external.location.x += .03
    context.view_layer.update()
    moved = _matrix(context, controls, wrists['L'].name, world=True)
    assert abs(moved.translation.x - after_bind.translation.x - .03) < .0001
    _close(_matrix(context, gloves, right_glove), previous_right)
    camera_base = vm.bound.location.copy()
    vm.bound.location.x += .05
    context.view_layer.update()
    _close(_matrix(context, controls, wrists['L'].name, world=True), moved)
    vm.bound.location = camera_base
    context.view_layer.update()
    assert bpy.ops.cs2_vm.hand_attachment(side='R', space='WEAPON') == {'FINISHED'}
    pinned = _matrix(context, controls, wrists['R'].name, world=True)
    weapon = controls[pose._WEAPON_CTL]
    original_gun = _matrix(context, source, root_bone, world=True)
    weapon.location.x = wrists['R'].bone.length * .25
    weapon.rotation_euler.y = .2
    weapon.keyframe_insert("location", frame=16)
    weapon.keyframe_insert("rotation_euler", frame=16)
    context.view_layer.update()
    corrected_gun = _matrix(context, source, root_bone, world=True)
    corrected_wrist = _matrix(context, controls, wrists['R'].name, world=True)
    assert (corrected_gun.translation - original_gun.translation).length > .001
    _close(corrected_wrist, corrected_gun @ original_gun.inverted() @ pinned)
    _close(_matrix(context, controls, wrists['L'].name, world=True), moved)
    scene.frame_set(29)
    _close(_matrix(context, controls, wrists['L'].name, world=True), moved)
    assert (_matrix(context, controls, wrists['R'].name, world=True).translation - pinned.translation).length > .0001
    pose.bind(context, vm, 'R', 'FREE')
    free = _matrix(context, controls, wrists['R'].name)
    scene.frame_set(16)
    _close(_matrix(context, controls, wrists['R'].name), free)
    assert _timeline(source) == timeline
    influence_path = f'["{pose._key("L")}"]'
    controls.keyframe_insert(influence_path, frame=16)
    controls.keyframe_insert(influence_path, frame=29)
    controls[pose._key('L')] = 0.
    controls.keyframe_insert(influence_path, frame=45)
    scene.frame_set(45)
    _close(_matrix(context, controls, wrists['L'].name),
           _matrix(context, source, left) @ wrists['L'].matrix_basis, tolerance=.001)
    scene.frame_set(16)

    assert bpy.ops.cs2_vm.new_slot() == {'FINISHED'}
    second = slots.active(scene)
    assert bpy.ops.cs2_vm.import_model() == {'FINISHED'}
    second_controls = pose.build(context, second)
    assert second_controls != controls
    assert {p.object for p in second.parts}.isdisjoint(p.object for p in vm.parts)
    scene.cs2_vm_slot = 'VM_0'
    assert slots.active(scene) == vm and pose.rig_for(vm) == controls

    view.replace_gloves(context, vm, view._hands(vm), 'glove_hardknuckle', '')
    new_glove = view._hands(vm).parent
    assert any(c.type == 'COPY_TRANSFORMS' and c.target == controls
               for b in new_glove.pose.bones for c in b.constraints)
    assert bpy.ops.cs2_vm.sleeves(key='NONE') == {'FINISHED'}
    assert pose.rig_for(vm) == controls
    assert bpy.ops.cs2_vm.sleeves(key='sleeve_ctm_fbi') == {'FINISHED'}
    assert any(c.type in {'COPY_TRANSFORMS', 'COPY_ROTATION'} and c.target == controls
               for p in vm.parts if p.object.type == 'ARMATURE' and p.object not in (controls, source, new_glove)
               for b in p.object.pose.bones for c in b.constraints)

    path = str(folder / 'hand-pose.blend')
    bpy.ops.wm.save_as_mainfile(filepath=path, relative_remap=False)
    bpy.ops.wm.open_mainfile(filepath=path)
    vm, second = slots.instances(context.scene)
    controls = pose.rig_for(vm)
    assert controls.animation_data.action and pose.rig_for(second)
    context.scene.frame_set(29)
    _close(_matrix(context, controls, "Wrist.L", world=True), moved)
    _close(_matrix(context, controls, 'Wrist.R'), free)
    owned_names = [controls.name, controls[pose._WEAPON_CTL].name,
                   *(controls[pose._pin_key(side)].name for side in 'LR')]
    assert bpy.ops.cs2_vm.hand_pose(command='REMOVE') == {'FINISHED'}
    assert all(bpy.data.objects.get(name) is None for name in owned_names)
    assert not pose.rig_for(vm) and pose.rig_for(second)
    assert _timeline(vm.rig) == timeline
    controls = pose.build(context, vm)
    assert bpy.ops.cs2_vm.import_model() == {'FINISHED'}
    assert pose.rig_for(vm) == controls and _timeline(vm.rig) == timeline
    controls_name = controls.name
    vm.model = 'pist9'
    assert bpy.ops.cs2_vm.import_model() == {'FINISHED'}
    assert not pose.rig_for(vm) and bpy.data.objects.get(controls_name) is None
    second_name = pose.rig_for(second).name
    context.scene.cs2_vm_slot = 'VM_1'
    assert bpy.ops.cs2_vm.control(command='REMOVE') == {'FINISHED'}
    assert bpy.data.objects.get(second_name) is None and len(list(slots.instances(context.scene))) == 1
    print("PASS: Viewmodel Hand Pose, NLA, attachments, weapon offset, slot and asset replacement, reopen, clear")


def run_local_knives(addon, context):
    from CS2_ASSET_MANAGER_FULL_V3 import cs2_vm_pose as pose
    scene = context.scene
    tolerance = .002  # Legacy armature units are inches: about 0.05 mm.
    for model in ('knife_karambit', 'knife_butterfly'):
        vm = addon.cs2_vm_slots.active(scene)
        vm.model = model
        assert bpy.ops.cs2_vm.import_model() == {'FINISHED'}
        vm.clip = 'draw'
        assert bpy.ops.cs2_vm.clip(command='INSERT', start=14, frames=22) == {'FINISHED'}
        source = vm.rig
        timeline = _timeline(source)
        gloves = addon.cs2_viewmodel._hands(vm).parent
        source_bones = {bone.name.lower(): bone for bone in source.data.bones}
        for side in 'lr':
            assert (source_bones[f'hand_{side}'].head_local
                    - source_bones[f'arm_lower_{side}'].head_local).length < 1e-5
        names = [b.name for b in gloves.pose.bones
                 if b.name.lower().startswith(('hand_', 'finger_', 'arm_lower_'))]
        baseline = {}
        for frame in (1, 16, 29):
            scene.frame_set(frame)
            baseline[frame] = {name: _matrix(context, gloves, name) for name in names}
        # Exercise both reference sources on real assets: the evaluated draw
        # clip, and glove geometry while the source is shown in Rest Position.
        use_glove_reference = model == 'knife_butterfly'
        if use_glove_reference:
            source.data.pose_position = 'REST'
            context.view_layer.update()
            rest = {name: _matrix(context, gloves, name) for name in names}
        controls = pose.build(context, vm)
        if use_glove_reference:
            context.view_layer.update()
            for name in names:
                _close(rest[name], _matrix(context, gloves, name), tolerance=tolerance)
            source.data.pose_position = 'POSE'

        for frame, matrices in baseline.items():
            scene.frame_set(frame)
            for name, first in matrices.items():
                try:
                    _close(first, _matrix(context, gloves, name), tolerance=tolerance)
                except AssertionError as exc:
                    raise AssertionError(f"Neutral pose changed {model} / {name} at {frame}") from exc

        wrist = controls.pose.bones['Wrist.R']
        finger = controls.pose.bones['Index 1.R']
        wrist_name = next(name for name in names if name.lower() == 'hand_r')
        finger_name = next(name for name in names if name.lower() == 'finger_index_0_r')
        elbow_name = next(name for name in names if name.lower() == 'arm_lower_r')
        other_name = next(name for name in names if name.lower() == 'hand_l')
        wrist.keyframe_insert("location", frame=16)
        finger.keyframe_insert("rotation_euler", frame=16)
        wrist.location.z = wrist.bone.length * .4
        finger.rotation_euler.z = .35
        wrist.keyframe_insert("location", frame=29)
        finger.keyframe_insert("rotation_euler", frame=29)
        scene.frame_set(16)
        _close(baseline[16][wrist_name], _matrix(context, gloves, wrist_name), tolerance=tolerance)
        _close(baseline[16][finger_name], _matrix(context, gloves, finger_name), tolerance=tolerance)
        scene.frame_set(29)
        edited_wrist = _matrix(context, gloves, wrist_name)
        neutral = baseline[29]
        assert (edited_wrist.translation - neutral[wrist_name].translation).length > wrist.bone.length * .3
        wrist_only = edited_wrist @ neutral[wrist_name].inverted() @ neutral[finger_name]
        edited_finger = _matrix(context, gloves, finger_name)
        assert wrist_only.to_quaternion().rotation_difference(edited_finger.to_quaternion()).angle > .2
        edited_elbow = _matrix(context, gloves, elbow_name)
        assert (edited_elbow.translation - neutral[elbow_name].translation).length < tolerance
        assert edited_elbow.to_quaternion().rotation_difference(neutral[elbow_name].to_quaternion()).angle > .01
        _close(neutral[other_name], _matrix(context, gloves, other_name), tolerance=tolerance)
        assert _timeline(source) == timeline
        print(f"PASS: LOCAL {model}, neutral NLA pose and keyed wrist, forearm and finger")


if __name__ == '__main__':
    assert bpy.app.background and '--factory-startup' in sys.argv
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    addon = addon_utils.enable('CS2_ASSET_MANAGER_FULL_V3', default_set=True)
    args = sys.argv[sys.argv.index('--') + 1:]
    folder = Path(args[0])
    prefs = addon.get_addon_preferences()
    prefs.asset_source = args[1]
    prefs.gloves_base_path = str(folder / 'no anims/arms')
    prefs.weapons_base_path = str(folder / 'no anims/weapons/models')
    prefs.knife_base_path = str(folder / 'no anims/weapons/models/knife')
    with tempfile.TemporaryDirectory() as work:
        prefs.game_cache = args[2] if len(args) > 2 else str(Path(work) / 'game-cache')
        run(addon, bpy.context, Path(work))
        if args[1] == 'LOCAL':
            run_local_knives(addon, bpy.context)
