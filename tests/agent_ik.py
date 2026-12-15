"""blender -b --factory-startup --python-exit-code 1 -P tests/agent_ik.py

Run after build.ps1 with CS2 installed. Compare the actual evaluated mesh,
not the object's unapplied scale or the unposed armature's dimensions.
"""
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

import addon_utils
import bpy
import numpy as np
from mathutils import Matrix

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
addon = addon_utils.enable('CS2_ASSET_MANAGER_FULL_V3', default_set=True)
context = bpy.context
prefs = addon.get_addon_preferences()


def vertices(obj):
    context.view_layer.update()
    ev = obj.evaluated_get(context.evaluated_depsgraph_get())
    points = np.empty(3 * len(ev.data.vertices), dtype=np.float32)
    ev.data.vertices.foreach_get('co', points)
    transform = np.array(ev.matrix_world)
    return points.reshape(-1, 3) @ transform[:3, :3].T + transform[:3, 3]


def check(agent, unit, factor):
    context.scene.unit_settings.scale_length = unit
    context.scene.cursor.location = (3, -2, 1)
    context.window_manager.my_previews_enum = agent + '.png'
    assert bpy.ops.am.import_asset() == {'FINISHED'}
    arm = context.active_object
    assert arm.get('cs2_agent') == agent
    arm.matrix_world = arm.matrix_world @ Matrix.Scale(factor, 4)
    body = next(obj for obj in addon.body_meshes(context, arm) if 'thirdperson_body' in obj.name)
    before = vertices(body)
    assert 1.7 < np.ptp(before[:, 2]) * unit / factor < 2.2
    assert bpy.ops.object.append_and_setup_constraints() == {'FINISHED'}
    after = vertices(body)
    drift = np.linalg.norm(after - before, axis=1).max() * unit / factor
    assert drift < 0.015, (agent, 'IK distorted mesh', drift)
    rig = arm.parent
    assert rig and rig.name.startswith('IK_CONTROLLER_CS2')
    assert all(c.target == rig for b in arm.pose.bones for c in b.constraints if hasattr(c, 'target'))
    rig['L_ARM_IK_SWITCH'] = 1.0
    rig.update_tag()
    context.view_layer.update()
    hand = arm.pose.bones['hand_l']
    start = arm.matrix_world @ hand.head
    rig.pose.bones['L_Hand_CTRL_IK'].location.x += 0.12
    posed = vertices(body)
    delta = (arm.matrix_world @ hand.head - start).length * unit / factor
    assert 0.05 < delta < 0.6 and np.isfinite(posed).all(), (agent, 'IK hand', delta)
    rig.scale *= 1.75
    scaled = vertices(body)
    assert np.allclose(np.ptp(scaled, axis=0), np.ptp(posed, axis=0) * 1.75, rtol=0.001)
    print(f'PASS {agent} unit={unit} scale={factor} drift={drift:.6f} hand={delta:.6f}')


with TemporaryDirectory() as cache:
    prefs.asset_source = 'GAME'
    prefs.game_cache = cache
    # A name collision must not redirect the constraints to another object.
    context.scene.collection.objects.link(bpy.data.objects.new('Target', None))
    check('tm_balkan_variantg', 1.0, 1.0)
    check('tm_balkan_variantg', 1.0, 2.5)
    check('ctm_fbi', 0.01, 1.0)
