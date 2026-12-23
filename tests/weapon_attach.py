"""blender -b --factory-startup --python-exit-code 1 -P tests/weapon_attach.py -- "D:/3d_cs2/no anims"

Requires the Windows build and an installed CS2. Optional trailing item IDs
restrict a diagnostic run, e.g. pist8 knife_push. No blend or preferences saved.
"""
import os
from pathlib import Path
import sys
import traceback

import addon_utils
import bpy
from mathutils import Matrix
import numpy as np


args = sys.argv[sys.argv.index('--') + 1:]
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
addon = addon_utils.enable('CS2_ASSET_MANAGER_FULL_V3', default_set=True)
anim = addon.cs2_anim
prefs = addon.get_addon_preferences()
context = bpy.context
scene = context.scene
if os.environ.get('CS2_TEST_CACHE'):
    prefs.game_cache = os.environ['CS2_TEST_CACHE']
prefs.assets_root = str(Path(args[0]).resolve(strict=True))
assert prefs.agent_base_path and prefs.weapons_base_path and prefs.knife_base_path
assert addon.game_assets.archive(), 'CS2 game archive missing'
print('TEST', bpy.app.version_string, addon.__file__, flush=True)

guns = {k: title for k, title, *_ in addon.weapon_items}
knives = {k: title for k, title, *_ in addon.knife_items}
items = guns | knives
assert (len(guns), len(knives), len(items)) == (34, 22, 56)
keys = args[1:] or list(items)
assert set(keys) <= items.keys() and len(set(keys)) == len(keys)
failures = []
results = {}


def check(ok, message):
    if not ok:
        failures.append(f'{source} {key} {model} ({items[key]}): {message}')
        print('FAIL', failures[-1], flush=True)


def hand_frame(arm, side):
    return (arm.matrix_world @ arm.pose.bones['hand_' + side].matrix).normalized()


def measure(arm, side, root, generation):
    """Measure the visible surface in metres, with scale independent of hand rotation."""
    bone = 'hand_' + side
    check(root.parent == arm and root.parent_type == 'BONE' and root.parent_bone == bone,
          f'{root.name} parent={root.parent}, {root.parent_type}, {root.parent_bone}, expected {bone}')
    hd, legacy = addon.cs2_skins.skin_meshes(root)
    meshes, hidden = (hd, legacy) if generation == 'HD' else (legacy, hd)
    assert meshes, (side, generation, 'missing body', hd, legacy)
    check(all(o.visible_get() and not o.hide_render for o in meshes) and
          all(not o.visible_get() and o.hide_render for o in hidden), f'{side} wrong model visibility')
    dg = context.evaluated_depsgraph_get()
    frame = hand_frame(arm, side)
    # Wrist to middle knuckle: sample the centre of the palm, not the wrist pivot.
    knuckle = arm.matrix_world @ arm.pose.bones['finger_middle_0_' + side].head
    palm = frame.translation.lerp(knuckle, 0.5)
    points = []
    area = 0.
    distance = float('inf')
    transforms = {}
    for obj in meshes:
        ev = obj.evaluated_get(dg)
        world = ev.matrix_world.copy()
        scale = np.array(world.to_scale())
        assert np.allclose(scale, scale[0], rtol=1e-4), (obj.name, 'nonuniform scale', scale)
        areas = np.empty(len(ev.data.polygons), dtype=np.float32)
        ev.data.polygons.foreach_get('area', areas)
        area += areas.sum(dtype=np.float64) * scale[0] ** 2
        transforms[obj] = world
        hit, point, _, _ = ev.closest_point_on_mesh(world.inverted() @ palm)
        assert hit, (obj.name, 'no surface')
        distance = min(distance, (world @ point - palm).length)
        xyz = np.empty(3 * len(ev.data.vertices), dtype=np.float32)
        ev.data.vertices.foreach_get('co', xyz)
        m = np.array(frame.inverted() @ world)
        points.append(xyz.reshape(-1, 3) @ m[:3, :3].T + m[:3, 3])
    xyz = np.concatenate(points)
    size = float(np.linalg.norm(np.ptp(xyz, axis=0)))
    print(f'MEASURE {source} {key} {model} {side} {generation} '
          f'palm={distance*1000:.2f}mm diagonal={size*1000:.2f}mm area={area:.7f}m2', flush=True)
    check(np.isfinite(xyz).all() and .10 < size < 2, f'{side} invalid size {size:.4f}m')
    assert np.isfinite(area) and area > 0, (side, area)
    check(distance < .065, f'{side} palm gap {distance*1000:.1f}mm')
    results[source, key, model, side] = distance, size, area
    compare(side, distance, size, area)

    # An empty parent alone is insufficient: moving the hand must carry the meshes.
    pb = arm.pose.bones[bone]
    saved = pb.matrix_basis.copy()
    try:
        pb.matrix_basis = saved @ Matrix.Rotation(.31, 4, 'X')
        context.view_layer.update()
        delta = hand_frame(arm, side) @ frame.inverted()
        check(delta.to_quaternion().angle > .2, f'{bone} did not rotate')
        for obj, before in transforms.items():
            after = obj.evaluated_get(dg).matrix_world
            check(np.allclose(after, delta @ before, atol=2e-5), f'{obj.name} did not follow {bone}')
    finally:
        pb.matrix_basis = saved
        context.view_layer.update()


def import_item(arm):
    bpy.ops.object.select_all(action='DESELECT')
    arm.select_set(True)
    context.view_layer.objects.active = arm
    before = set(scene.objects)
    if key in guns:
        scene.weapon_enum = key
        assert scene.weapon_enum == key
        status = bpy.ops.am.weapon_select(initial_model=model, attach_to_character=True)
    else:
        scene.knife_enum = key
        assert scene.knife_enum == key
        status = bpy.ops.am.knife_select(attach_to_character=True)
    assert status == {'FINISHED'}, status
    context.view_layer.update()
    added = set(scene.objects) - before
    roots = [o for o in added if anim.weapon_root(o) == o]
    assert len(roots) == 1, ('weapon roots', roots, [o.name for o in added])
    root = roots[0]
    check(context.active_object == arm and arm.select_get(), 'agent selection lost')
    check(anim.held_weapons(arm) == [root], f'held={anim.held_weapons(arm)}, new={root.name}')
    path = anim.weapon_model_path(root)
    check(path and addon.game_assets.is_game_path(path) == (source == 'GAME'), f'wrong source {path}')
    left = anim.left_gun_root(root)
    check(bool(left) == (key in {'pist8', 'knife_push'}), f'left root={left}')
    stale = [o.name for o in arm.children if o in before and o.parent_type == 'BONE'
             and o.parent_bone in {'hand_r', 'hand_l'} and anim.weapon_root(o)]
    check(not stale, f'previous import still attached: {stale}')
    generation = model if key in guns else 'LEGACY'
    measure(arm, 'r', root, generation)
    grip = anim.weapon_grip_for(root)
    if grip.two_handed and not left:
        scene.frame_set(scene.frame_current + 1)
        frame = anim.weapon_frame_matrix(root, path)
        expected = root.matrix_world @ frame @ grip.weapon_to_left @ anim.corrections(arm)['hand_l']
        gap = (hand_frame(arm, 'l').translation - expected.translation).length
        check(gap < .001, f'left wrist off grip after frame change: {gap*1000:.2f}mm')
    if left:
        check(left in added and anim.weapon_root(left) == root, f'wrong left owner {left.name}')
        measure(arm, 'l', left, generation)


def compare(side, distance, size, area):
    if model in {'LEGACY', 'repeat'}:
        first = 'HD' if key in guns else 'first'
        previous = results.get((source, key, first, side))
        if previous:
            gap = abs(distance - previous[0])
            check(gap < (.015 if key in guns else .0001), f'{side} {first} gap delta {gap*1000:.1f}mm')
            if key in knives:
                check(abs(size - previous[1]) < .0001, f'{side} repeat size changed')
    local = results.get(('LOCAL', key, model, side))
    if source == 'GAME' and local:
        # A separate moving part (e.g. R8 speedloader) changes the bounds but
        # preserves surface area. Its square root gives a linear scale ratio.
        ratio = np.sqrt(area / local[2])
        check(abs(ratio - 1) < .05, f'{side} GAME/LOCAL scale={ratio:.4f}')
        if abs(size / local[1] - 1) >= .05:
            print(f'BOUNDS {key} {model} {side} GAME/LOCAL diagonal={size/local[1]:.4f} scale={ratio:.4f}')
        check(abs(distance - local[0]) < .015, f'{side} GAME/LOCAL gap delta {(distance-local[0])*1000:.1f}mm')


for source in ('LOCAL', 'GAME'):
    prefs.asset_source = source
    scene.cursor.location = (1.2, -2.0, .3)
    context.window_manager.my_previews_enum = 'ctm_fbi.png'
    assert bpy.ops.am.import_asset() == {'FINISHED'}
    arm = context.active_object
    assert arm.get('cs2_agent') == 'ctm_fbi'
    baseline = set(scene.objects)
    rest = {pb.name: pb.matrix_basis.copy() for pb in arm.pose.bones}
    scene.cursor.location = (-1, 1, 0)
    for key in keys:
        for model in (('HD', 'LEGACY') if key in guns else ('first', 'repeat')):
            try:
                import_item(arm)
            except Exception as exc:
                traceback.print_exc()
                check(False, repr(exc))
        for held in anim.held_weapons(arm):
            anim.detach_weapon(context, held, arm, arm)
        bpy.data.batch_remove(ids=list(set(scene.objects) - baseline))
        for pb in arm.pose.bones:
            pb.matrix_basis = rest[pb.name]
        context.view_layer.update()
        bpy.data.orphans_purge(do_recursive=True)
    bpy.data.batch_remove(ids=list(scene.objects))
    bpy.data.orphans_purge(do_recursive=True)

print(f'SUMMARY {len(keys)} items x 2 sources x 2 imports, {len(results)} measurements, '
      f'{len(failures)} failures', flush=True)
assert not failures, '\n' + '\n'.join(failures)
