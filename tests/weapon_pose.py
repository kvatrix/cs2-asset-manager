"""blender -b --factory-startup --python-exit-code 1 -P tests/weapon_pose.py

Requires the built local importer and CS2. Measure evaluated world-agent bones
in metres, including the elbows: Basic IK can copy a disconnected wrist.
"""
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

import addon_utils
import bpy
from mathutils import Matrix

sys.dont_write_bytecode = True
root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root))
addon = addon_utils.enable('CS2_ASSET_MANAGER_FULL_V3', default_set=True)
assert root in Path(addon.__file__).resolve().parents
anim = addon.cs2_anim
ctx = bpy.context


def agent(kind):
    ctx.window_manager.my_previews_enum = 'tm_balkan_variantg.png'
    assert bpy.ops.am.import_asset() == {'FINISHED'}
    arm = ctx.active_object
    if kind == 'RIG':
        assert bpy.ops.object.append_and_setup_constraints() == {'FINISHED'}
    elif kind == 'BASIC':
        assert bpy.ops.armature.basic_ik_setup() == {'FINISHED'}
    if ctx.mode != 'OBJECT':
        bpy.ops.object.mode_set(mode='OBJECT')
    rig, skeleton = anim.find_character(ctx, arm)
    assert skeleton == arm and anim.character_kind(rig, arm) == kind
    return rig, arm


def attach(rig, arm, model, two):
    path = addon.get_weapon_file_path(model)
    addon.import_gltf(path)
    weapon = next(o for o in ctx.selected_objects if anim.is_weapon_armature(o))
    weapon[anim.MODEL_PATH_KEY] = path
    return anim.attach_weapon(ctx, weapon, rig, arm, grip_left=two)


def measure(kind, arm, grip, *, idle=False):
    ctx.view_layer.update()
    now = anim.skeleton_pose_now(ctx, arm)
    corr = anim.corrections(arm)
    wf = list(grip.weapon["cs2_weapon_frame"])
    model = grip.weapon.matrix_world @ Matrix([wf[i:i+4] for i in range(0, 16, 4)])
    unit = ctx.scene.unit_settings.scale_length
    errors = {}
    for side, rel in (('l', grip.weapon_to_left), ('r', grip.hand_to_weapon.inverted())):
        bone = "hand_" + side
        expected = model @ rel @ corr[bone]
        actual = arm.matrix_world @ now[bone]
        errors[bone] = (expected.translation - actual.translation).length * unit
        assert errors[bone] < 0.001, (kind, grip.skel_name, errors)
        assert abs(actual.to_quaternion().dot(expected.to_quaternion())) > 0.9999
    if idle:
        names = anim.agent_name_map(grip.cp.skel, arm)
        targets = anim.pose_targets(grip.cp, 0, arm, corr, names)
        for side in 'lr':
            for prefix, tol in (('arm_lower_', 0.02), ('hand_', 0.001), ('finger_index_2_', 0.01)):
                bone = prefix + side
                delta = now[bone].translation - targets[bone].translation
                distance = (arm.matrix_world.to_3x3() @ delta).length * unit
                errors['idle_' + bone] = distance
                assert distance < tol, (kind, grip.skel_name, errors)
    print('PASS', kind, grip.skel_name, 'metres', {n: round(d, 6) for n, d in errors.items()})


def check(kind, model):
    rig, arm = agent(kind)
    two = model != 'pist1'
    before = anim.skeleton_pose_now(ctx, arm)
    grip = attach(rig, arm, model, two)
    if not two:
        now = anim.skeleton_pose_now(ctx, arm)
        assert (now['hand_l'].translation - before['hand_l'].translation).length < 0.001
        bpy.ops.object.select_all(action='DESELECT')
        rig.select_set(True)
        ctx.view_layer.objects.active = rig
        assert anim.set_weapon_hands(ctx, True) == 1
    measure(kind, arm, grip, idle=True)
    if model == 'pist1':
        # A rifle held in the pistol stance puts the fore-end beyond arm length.
        chest = arm.pose.bones['spine_3'].matrix.copy()
        grip = attach(rig, arm, 'rif1', True)
        measure(kind, arm, grip)
        assert (arm.pose.bones['spine_3'].matrix.translation - chest.translation).length < 0.001
    if kind == 'RIG':
        rig.pose.bones['R_Hand_CTRL_IK'].location.z += 0.01
        measure(kind, arm, grip)
        ctrl = rig.pose.bones['L_Hand_CTRL_IK']
        left = arm.pose.bones['hand_l'].head.copy()
        ctrl.location.x += 0.01
        ctx.view_layer.update()
        assert (arm.pose.bones['hand_l'].head - left).length > 0.1
        right = arm.pose.bones['hand_r'].head.copy()
        anim.put_hands_on_weapon(ctx, grip.weapon, rig, arm, grip)
        measure(kind, arm, grip)
        assert (arm.pose.bones['hand_r'].head - right).length < 0.001
        ctrl.location.x += 0.01
    else:
        ctrl = arm.pose.bones['hand_l_IK' if kind == 'BASIC' else 'hand_l']
        ctrl.location.x += 0.1
    ctrl.keyframe_insert(data_path="location", frame=1)
    action = rig.animation_data.action
    saved = ctrl.location.copy()
    anim.put_hands_on_weapon(ctx, grip.weapon, rig, arm, grip)
    assert rig.animation_data.action == action and (ctrl.location - saved).length < 1e-5
    if kind == 'RIG':
        assert anim.weapon_follow(rig) is not None
    track = rig.animation_data.nla_tracks.new()
    strip = track.strips.new('User pose', 1, action)
    rig.animation_data.action = None
    ctx.scene.frame_set(1)
    saved = ctrl.location.copy()
    anim.put_hands_on_weapon(ctx, grip.weapon, rig, arm, grip)
    assert strip.action == action and (ctrl.location - saved).length < 1e-5


with TemporaryDirectory() as cache:
    prefs = addon.get_addon_preferences()
    prefs.asset_source = 'GAME'
    prefs.game_cache = cache
    ctx.scene.cursor.location = (3, -2, 1)
    for kind in ('PLAIN', 'BASIC', 'RIG'):
        for model in ('rif1', 'pist1', 'snp1'):
            check(kind, model)
