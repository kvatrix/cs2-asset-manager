"""Blender 5.0: -b --factory-startup --python-exit-code 1 -P tests/agent_gloves.py -- D:/3d_cs2

Requires the Windows build, CS2, local models and the optional MultiRig library.
"""
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

import addon_utils
import bpy
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
root = Path(sys.argv[sys.argv.index('--') + 1])
addon = addon_utils.enable('CS2_ASSET_MANAGER_FULL_V3', default_set=True)
world = addon.cs2_agent_gloves
anim = addon.cs2_anim
gloves = world.gloves
prefs = addon.get_addon_preferences()
ctx = bpy.context
scene = ctx.scene
equip = bpy.ops.am.equip_gloves


def select(obj):
    if ctx.mode != 'OBJECT':
        bpy.ops.object.mode_set(mode='OBJECT')
    bpy.ops.object.select_all(action='DESELECT')
    ctx.view_layer.objects.active = obj
    obj.select_set(True)


def agent(key):
    ctx.window_manager.my_previews_enum = key + '.png'
    assert bpy.ops.am.import_asset() == {'FINISHED'}
    arm = ctx.active_object
    assert arm['cs2_agent'] == key
    return arm


def points(obj):
    ctx.view_layer.update()
    ev = obj.evaluated_get(ctx.evaluated_depsgraph_get())
    co = np.empty(3 * len(ev.data.vertices), dtype=np.float32)
    ev.data.vertices.foreach_get('co', co)
    mat = np.array(ev.matrix_world)
    return (co.reshape(-1, 3) @ mat[:3, :3].T + mat[:3, 3]) * scene.unit_settings.scale_length


def geometry(arm, obj):
    assert set(obj.vertex_groups.keys()) <= set(arm.data.bones.keys())
    assert all(abs(sum(w.weight for w in v.groups) - 1) < .01 for v in obj.data.vertices)
    xyz = points(obj)
    hands = np.array([arm.matrix_world @ arm.pose.bones['hand_' + side].head for side in 'lr'])
    distances = np.linalg.norm(xyz[:, None] - hands[None] * scene.unit_settings.scale_length, axis=2)
    assert np.all(distances.min(axis=0) < .06), distances.min(axis=0)
    assert distances.min(axis=1).max() < .32, distances.min(axis=1).max()


def check_gallery(source):
    prefs.asset_source = source
    arm = agent('ctm_fbi')
    obj = world._mesh(arm)
    select(obj)
    original = obj.data
    wrist = arm.pose.bones['hand_r']
    wrist.rotation_mode = 'QUATERNION'
    wrist.rotation_quaternion = (.9864184, .1642523, 0, 0)
    ctx.view_layer.update()
    initial = wrist.matrix_basis.copy()
    before = set(scene.objects)
    original_body = {o: o.data for o in addon.body_meshes(ctx, arm) if o != obj}
    entries, icons = gloves.gallery(world=True)
    assert len(entries) == len(icons) == 80
    assert all(Path(path).is_file() for path in icons.values())
    for key, _, _ in entries:
        family, skin = key.split(':', 1)
        assert family in gloves._FAMILIES
        data = obj.data
        assert equip(glove_id=family, skin=skin) == {'FINISHED'}, key
        assert world.current_key(arm) == key and ctx.active_object == obj
        assert np.allclose(wrist.matrix_basis, initial, atol=1e-5), key
        assert all(o.data == d for o, d in original_body.items()) and set(scene.objects) == before
        if not skin:
            assert not obj.cs2_vm_glove_skin and not obj.cs2_vm_glove_slots
            geometry(arm, obj)
        else:
            assert data == obj.data
            slots = gloves._finish_slots(obj)
            assert len(slots) == 2 and slots[0].material == slots[1].material
            obj.cs2_vm_glove_wear = .4
            obj.cs2_vm_glove_seed = 253
            shader = gloves._controls(slots[0].material)[0]
            assert abs(shader.inputs['Damage Amount'].default_value - .4) < 1e-5
    assert equip(glove_id='ORIGINAL') == {'FINISHED'}
    assert obj.data == original and not world.current_key(arm) and set(scene.objects) == before
    print('PASS', source, len(entries), 'world models and finishes, materials, geometry, reset', flush=True)


def check_rig(tmp):
    prefs.asset_source = 'AUTO'
    scene.unit_settings.scale_length = .01
    arm = agent('tm_balkan_variantg')
    select(arm)
    assert bpy.ops.object.append_and_setup_constraints() == {'FINISHED'}
    rig, _ = anim.find_character(ctx, arm)
    select(rig)
    scene.weapon_enum = 'rif1'
    assert bpy.ops.am.weapon_select(attach_to_character=True) == {'FINISHED'}
    weapon, = anim.held_weapons(arm)
    select(weapon)
    obj = world._mesh(arm)
    original = obj.data
    assert equip(glove_id='glove_sporty', skin='Sport Gloves | Amphibious') == {'FINISHED'}
    assert ctx.active_object == weapon
    geometry(arm, obj)
    select(rig)
    bpy.ops.object.mode_set(mode='POSE')
    pb = rig.pose.bones['R_Hand_CTRL_IK']
    pb.keyframe_insert(data_path='location', frame=1)
    action = rig.animation_data.action
    pose = weapon.matrix_world.copy()
    before = set(scene.objects)
    assert equip(glove_id='glove_motorcycle') == {'FINISHED'}
    assert ctx.mode == 'POSE' and ctx.active_object == rig and rig.animation_data.action == action
    assert set(scene.objects) == before and np.allclose(weapon.matrix_world, pose, atol=1e-4)
    geometry(arm, obj)
    data = obj.data
    try:
        equip(glove_id='glove_sporty', skin='Sport Gloves | Missing finish')
    except RuntimeError as err:
        assert 'Skin missing' in str(err)
    else:
        raise AssertionError("Invalid skin accepted")
    assert ctx.mode == 'POSE' and ctx.active_object == rig and obj.data == data and set(scene.objects) == before
    select(rig)
    assert bpy.ops.object.cs2_duplicate_character() == {'FINISHED'}
    other, duplicate = anim.find_character(ctx)
    assert duplicate != arm and world.current_key(duplicate) == world.current_key(arm)
    assert equip(glove_id='glove_slick') == {'FINISHED'}
    assert obj.data == data and world.current_key(duplicate) == 'glove_slick:'
    try:
        equip(glove_id='glove_sporty', target=arm.name)
    except RuntimeError as err:
        assert 'reopen' in str(err)
    else:
        raise AssertionError("Stale target accepted")
    select(rig)
    names = arm.name, original.name, rig.name
    path = str(Path(tmp) / 'gloves.blend')
    bpy.ops.wm.save_as_mainfile(filepath=path, relative_remap=False)
    bpy.ops.wm.open_mainfile(filepath=path)
    arm = bpy.data.objects[names[0]]
    select(bpy.data.objects[names[2]])
    assert equip(glove_id='ORIGINAL') == {'FINISHED'}
    assert world._mesh(arm).data.name == names[1] and anim.held_weapons(arm)
    print('PASS IK, Pose Mode, animation, weapon, failure, duplicate, save/reopen, restore')


prefs.gloves_base_path = prefs.assets_root = ''
assert len(gloves.gallery(world=True)[0]) == 8
prefs.assets_root = str(root / 'no anims')
for mode in ('LOCAL', 'GAME'):
    check_gallery(mode)
with TemporaryDirectory() as tmp:
    check_rig(tmp)
