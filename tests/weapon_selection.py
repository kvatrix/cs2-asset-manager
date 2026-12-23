"""Blender 5.0: -b --factory-startup --python-exit-code 1 -P tests/weapon_selection.py

Requires the built importer and CS2. Optionally pass -- <local assets folder>.
"""
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

import addon_utils
import bpy

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
addon = addon_utils.enable('CS2_ASSET_MANAGER_FULL_V3', default_set=True)
anim = addon.cs2_anim
prefs = addon.get_addon_preferences()
ctx = bpy.context
scene = ctx.scene
ops = bpy.ops.cs2_weapon


def select(*objects):
    if ctx.mode != 'OBJECT':
        bpy.ops.object.mode_set(mode='OBJECT')
    bpy.ops.object.select_all(action='DESELECT')
    for obj in objects:
        obj.select_set(True)
    ctx.view_layer.objects.active = objects[-1] if objects else None


def agent(name):
    ctx.window_manager.my_previews_enum = name + '.png'
    assert bpy.ops.am.import_asset() == {'FINISHED'}
    return ctx.active_object


def weapon(key, **kwargs):
    before = set(scene.objects)
    scene.weapon_enum = key
    assert bpy.ops.am.weapon_select(**kwargs) == {'FINISHED'}
    ctx.view_layer.update()
    root, = [o for o in set(scene.objects) - before if anim.weapon_root(o) == o]
    return root


def mesh(root):
    return next(o for o in root.children_recursive if o.type == 'MESH' and o.visible_get())


def verify(root, arm, owner):
    ctx.view_layer.update()
    assert anim.held_weapons(arm) == [root] and root.parent_bone == 'hand_r'
    drivers = [fc.driver for fc in root.animation_data.drivers if fc.data_path.startswith('delta_')]
    assert len(drivers) == 7 and all(d.variables[0].targets[0].id == owner for d in drivers)


def cases(tmp):
    a = agent('ctm_fbi')
    select(a)
    assert bpy.ops.object.append_and_setup_constraints() == {'FINISHED'}
    rig, skel = anim.find_character(ctx, a)
    assert rig != a and skel == a
    select(rig)
    bpy.ops.object.mode_set(mode='POSE')
    ak = weapon('rif1')
    assert ctx.mode == 'POSE' and ctx.active_object == rig
    verify(ak, a, rig)
    scene.knife_enum = 'knife_karambit'
    assert bpy.ops.am.knife_select() == {'FINISHED'}
    knife, = anim.held_weapons(a)
    assert ak.parent is None and ctx.mode == 'POSE' and ctx.active_object == rig
    assert ops.attach() == {'FINISHED'}  # only one loose weapon
    verify(ak, a, rig)
    assert knife.parent is None
    select(mesh(knife))
    assert ops.attach() == {'FINISHED'}  # only one visible agent
    verify(knife, a, rig)
    print('PASS Pose Mode, repeats, single counterpart')

    b = agent('tm_balkan_variantg')
    select(mesh(ak))
    ctx.view_layer.objects.active = b  # stale, deselected
    assert ops.attach() == {'CANCELLED'}
    assert ak.parent is None and not anim.held_weapons(b)
    assert ops.attach(agent_name=a.name) == {'FINISHED'}
    verify(ak, a, rig)
    assert anim.weapon_follow(rig).target.parent == ak
    select(mesh(b), mesh(ak))
    assert ops.attach() == {'FINISHED'}
    assert not anim.held_weapons(a) and not anim.weapon_follow(rig)
    verify(ak, b, b)
    select(mesh(ak))
    assert ops.reset_grip() == {'FINISHED'}
    assert ops.detach() == {'FINISHED'} and not ak.parent and not ak.animation_data.drivers
    select(ak, mesh(b))
    assert ops.attach() == {'FINISHED'}
    verify(ak, b, b)
    print('PASS transfer, stale active object, ambiguous agent, drop/reset')

    select()
    loose = weapon('rif1', attach_to_character=False)
    part = mesh(loose)
    world = part.matrix_world.copy()
    part.parent = None
    part.matrix_world = world
    part.name = 'Loose AK'
    select(part, mesh(b))
    assert ops.attach() == {'FINISHED'}
    verify(part, b, b)
    assert ops.detach() == {'FINISHED'}
    print('PASS detached and renamed mesh')

    select(mesh(b))
    dual = weapon('pist8')
    left = anim.left_gun_root(dual)
    dual.name, left.name = 'Right', 'Left'
    assert anim.weapon_root(mesh(left)) == dual
    assert bpy.ops.object.cs2_duplicate_character() == {'FINISHED'}
    copy = ctx.active_object
    other, = anim.held_weapons(copy)
    second = anim.left_gun_root(other)
    assert second != left and second.parent == copy and anim.weapon_root(second) == other
    verify(other, copy, copy)
    select(mesh(second), rig)
    assert ops.attach() == {'FINISHED'}
    assert left.parent == b and second.parent == a
    verify(dual, b, b)
    verify(other, a, rig)
    select(mesh(left))
    assert ops.detach() == {'FINISHED'} and left.parent == dual
    dual[anim.MODEL_PATH_KEY] = '//moved/weapon_pist_elite.gltf'
    select(mesh(left), b)
    assert ops.attach() == {'FINISHED'} and left.parent == b
    print('PASS duplicate, rename, transfer by left mesh, missing source')

    select(copy)
    keep = weapon('rif1', keep_skeleton=True, attach_to_character=False)
    assert keep.type == 'ARMATURE' and keep.parent is None
    select(copy, mesh(keep))
    assert ops.attach() == {'FINISHED'}
    verify(keep, copy, copy)
    assert keep.type == 'ARMATURE'
    clip = anim.weapon_grip_for(keep).clip_path
    assert bpy.ops.cs2_anim.apply(clip_path=clip, placement='APPEND') == {'FINISHED'}
    strip, = [s for _, s in anim.timeline.clips(copy)]
    action = strip.action
    scene.frame_set(3)
    pose = copy.pose.bones['hand_r'].matrix.copy()
    replacement = weapon('pist1')
    verify(replacement, copy, copy)
    assert strip.action == action and scene.frame_current == 3
    assert (copy.pose.bones['hand_r'].matrix.translation - pose.translation).length < .001
    print('PASS keep skeleton, active NLA')

    vm = addon.cs2_vm_slots.active(scene)
    vm.model = 'pist9'
    assert bpy.ops.cs2_vm.import_model() == {'FINISHED'}
    select(vm.rig)
    assert not ops.attach.poll()
    assert vm.rig.name not in anim.selection.candidates(ctx, scene_fallback=True)[0]
    path = str(Path(tmp) / 'scene.blend')
    bpy.ops.wm.save_as_mainfile(filepath=path, relative_remap=False)
    bpy.ops.wm.open_mainfile(filepath=path)
    right, left = (bpy.data.objects[n] for n in ('Right', 'Left'))
    assert anim.left_gun_root(right) == left and anim.weapon_root(left) == right
    select(mesh(left))
    assert ops.detach() == {'FINISHED'}
    assert ops.attach(agent_name=bpy.data.objects['Left.001'].parent.name) == {'FINISHED'}
    print('PASS Viewmodel isolation and save/reopen')


with TemporaryDirectory() as tmp:
    if '--' in sys.argv:
        prefs.assets_root = sys.argv[sys.argv.index('--') + 1]
        prefs.asset_source = 'LOCAL'
    else:
        prefs.asset_source = 'GAME'
    cases(tmp)
