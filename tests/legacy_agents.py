"""blender -b --factory-startup --python-exit-code 1 -P tests/legacy_agents.py -- <legacy> [--list-only]"""
from pathlib import Path
import sys
import tempfile
import time

import addon_utils
import bpy
import numpy as np


sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
addon = addon_utils.enable('CS2_ASSET_MANAGER_FULL_V3', default_set=True)
legacy = addon.cs2_legacy_agents
prefs = addon.get_addon_preferences()
context = bpy.context
wm = context.window_manager
root = Path(sys.argv[sys.argv.index('--') + 1]).resolve()


def choices():
    return addon.enum_previews_from_directory_items(wm, context)


prefs.asset_source = 'LOCAL'
prefs.legacy_agents_path = ''
ordinary = choices()
prefs.legacy_agents_path = str(root / 'missing')
assert choices() == ordinary
prefs.legacy_agents_path = str(root)
items = choices()
assert items[:len(ordinary)] == ordinary
names = [item[0] for item in items[len(ordinary):]]
expected = sorted('legacy_' + p.stem + '.png' for p in root.glob('*/*.vmdl_c')
                  if p.stem == p.parent.name and p.stem.startswith(('tm_', 'ctm_')))
assert names and names == expected
assert len({i[4] for i in items}) == len(items)
assert all(int(np.float32(i[4])) == i[4] for i in items)
for name in names:
    wm.my_previews_enum = name
    assert wm.my_previews_enum == name and legacy.visible()
assert all(row[1].startswith('CS:GO') for row in items[len(ordinary):])
wm.cs2_agent_filter = 'CSGO'
assert [item[0] for item in choices()] == names and wm.my_previews_enum == names[-1]
wm.cs2_agent_filter = 'CS2'
assert choices() == ordinary and wm.my_previews_enum == 'ctm_fbi.png'
wm.cs2_agent_filter = 'CSGO'
assert wm.my_previews_enum == names[0]
prefs.asset_source = 'GAME'
assert not set(names).intersection(i[0] for i in choices())
assert wm.my_previews_enum == 'ctm_fbi.png'
prefs.agent_base_path = ''
prefs.asset_source = 'AUTO'
assert wm.my_previews_enum == names[0]
wm.cs2_agent_filter = 'ALL'
assert [item[0] for item in choices()[-len(names):]] == names
prefs.asset_source = 'LOCAL'
wm.my_previews_enum = names[0]
prefs.legacy_agents_path = ''
assert wm.my_previews_enum == 'ctm_fbi.png'
prefs.legacy_agents_path = str(root)
print('PASS picker:', len(ordinary), '+', len(names), 'agents;', len(legacy._icons), 'portraits')


def points(obj):
    context.view_layer.update()
    ev = obj.evaluated_get(context.evaluated_depsgraph_get())
    xyz = np.empty(3 * len(ev.data.vertices), dtype=np.float32)
    ev.data.vertices.foreach_get('co', xyz)
    m = np.array(ev.matrix_world)
    return xyz.reshape(-1, 3) @ m[:3, :3].T + m[:3, 3]


def check(name, ik=False):
    wm.my_previews_enum = name
    start = time.monotonic()
    assert bpy.ops.am.import_asset() == {'FINISHED'}
    arm = context.active_object
    assert arm.get('cs2_agent') == name[:-4], (name, arm)
    assert all(b in arm.data.bones for b in ('pelvis', 'head_0', 'hand_l', 'hand_r', 'chesthier_offset'))
    meshes = addon.body_meshes(context, arm)
    assert meshes, name
    materials = {m for obj in meshes for m in obj.data.materials}
    assert materials and None not in materials
    images = {n.image for m in materials for n in m.node_tree.nodes if n.type == 'TEX_IMAGE'}
    assert images and all(im and Path(bpy.path.abspath(im.filepath)).is_file() for im in images), name
    xyz = np.concatenate([points(o) for o in meshes])
    height = np.ptp(xyz[:, 2])
    assert np.isfinite(xyz).all() and 1.55 < height < 2.4, (name, height)
    print(f'PASS {name}: {len(meshes)} meshes {len(materials)} materials {len(images)} textures '
          f'{height:.3f}m {time.monotonic()-start:.3f}s', flush=True)
    if ik:
        assert bpy.ops.object.append_and_setup_constraints() == {'FINISHED'}
        after = np.concatenate([points(o) for o in meshes])
        drift = np.linalg.norm(after - xyz, axis=1).max()
        assert drift < 0.02, (name, drift)
        rig = arm.parent
        assert rig and rig.name.startswith('IK_CONTROLLER_CS2')
        rig['L_ARM_IK_SWITCH'] = 1.0
        rig.update_tag()
        context.view_layer.update()
        hand = arm.pose.bones['hand_l']
        start = arm.matrix_world @ hand.head
        ctrl = rig.pose.bones['L_Hand_CTRL_IK']
        ctrl.keyframe_insert('location', frame=1)
        ctrl.location.x += .12
        ctrl.keyframe_insert('location', frame=10)
        context.scene.frame_set(10)
        assert .05 < (arm.matrix_world @ hand.head - start).length < .6
        print('PASS IK and hand animation', name, drift)
    return arm


if '--list-only' not in sys.argv:
    for name in names:
        check(name)
        bpy.data.batch_remove(ids=list(context.scene.objects))
        bpy.data.orphans_purge(do_recursive=True)
    prefs.asset_source = 'AUTO'
    arm = check(names[0], ik=True)
    old_rig = arm.parent
    action = old_rig.animation_data.action
    context.view_layer.objects.active = addon.body_meshes(context, arm)[0]
    wm.my_previews_enum = names[-1]
    assert bpy.ops.object.cs2_replace_agent() == {'FINISHED'}
    assert arm['cs2_agent'] == names[-1][:-4] and arm.parent == old_rig
    assert old_rig.animation_data.action == action and addon.body_meshes(context, arm)
    for infected in (n for n in names if n.endswith('_infected.png')):
        wm.my_previews_enum = infected
        assert bpy.ops.object.cs2_replace_agent() == {'FINISHED'}
        assert not any(map(addon.is_glove_mesh, addon.body_meshes(context, arm)))
    wm.my_previews_enum = names[-1]
    assert bpy.ops.object.cs2_replace_agent() == {'FINISHED'}
    with tempfile.TemporaryDirectory() as tmp:
        file = str(Path(tmp) / 'legacy.blend')
        bpy.ops.wm.save_as_mainfile(filepath=file, relative_remap=False)
        bpy.ops.wm.open_mainfile(filepath=file)
        arm = next(o for o in context.scene.objects if o.get('cs2_agent') == names[-1][:-4])
        assert arm.parent.animation_data.action and addon.body_meshes(context, arm)
    print('PASS cached import, replace on selected mesh, save and reopen')
