"""Blender 5, --factory-startup -b -P tests/vm_instances.py -- <assets root> <GAME|LOCAL> [cache directory]."""
from pathlib import Path
import sys
import tempfile

import bpy
import addon_utils


def run(addon, context, folder):
    slots, view = addon.cs2_vm_slots, addon.cs2_viewmodel
    scene = context.scene
    ops = bpy.ops.cs2_vm
    first = slots.active(scene)
    assert not ops.paste_settings.poll()
    first.model = 'pist9'
    first.sleeves = 'sleeve_ctm_fbi'
    finish = next(k.split(':')[1] for k, *_ in view.gloves.gallery()[0]
                  if k.startswith('glove_sporty:') and not k.endswith(':'))
    first.glove_finish = finish
    assert ops.import_model() == {'FINISHED'}
    first.root['Left Hand'] = first.root['Hide Right'] = True
    assert ops.control(command='HAND_LOCK') == {'FINISHED'}
    first.root['Offset X'] = -2.0
    angles = (0.25, -0.5, 0.125)
    first.offset.delta_rotation_euler = angles
    first.bob_amount = .625
    view._hands(first).cs2_vm_glove_seed = 29
    view._hands(first).cs2_vm_glove_wear = .375
    assert bpy.ops.cs2_skin.apply(weapon=first.rig.name, kit='cu_deagle_replica') == {'FINISHED'}
    first.rig.cs2_skin_seed = 513
    first.rig.cs2_skin_wear = .25
    first.clip = 'idle'
    assert ops.clip(command='ADD') == {'FINISHED'}
    assert ops.copy_settings() == {'FINISHED'}
    first.rig.cs2_skin_seed = 421
    first.root['Offset X'] = 1.0
    first.offset.delta_rotation_euler = (0., 0., 0.)
    first.bob_amount = 1.25
    first.enabled = False
    assert ops.new_slot() == {'FINISHED'}
    second = slots.active(scene)
    assert second != first and second.camera == scene.camera
    second.model, second.gloves = 'pist9', 'glove_hardknuckle'
    assert ops.import_model() == {'FINISHED'}
    assert first.bound == second.bound == scene.camera
    assert {p.object for p in first.parts}.isdisjoint(p.object for p in second.parts)
    # A click must not re-select the weapon over the user's selected hand.
    hand = view._hands(first)
    hand.select_set(True)
    context.view_layer.objects.active = hand
    slots._follow_selection()
    assert slots.active(scene) == first and context.active_object == hand
    context.view_layer.objects.active = scene.camera
    scene.camera.select_set(True)
    slots._follow_selection()
    assert slots.active(scene) == first
    scene.cs2_vm_slot = 'VM_1'
    rig = second.rig
    assert bpy.ops.cs2_skin.remove(weapon=rig.name) == {'FINISHED'}
    second.clip = 'draw'
    assert ops.clip(command='INSERT', start=14, frames=22, blend_in=4) == {'FINISHED'}
    assert ops.paste_settings(hands=False, sleeves=False, motion=False, skin=False) == {'FINISHED'}
    assert second.root['Left Hand'] and second.root['Offset X'] == -2
    assert tuple(second.offset.delta_rotation_euler) == angles
    assert second.gloves == 'glove_hardknuckle' and second.sleeves == 'NONE'
    assert second.bob_amount == 1 and not view.cs2_skins.skin_of(rig)
    assert ops.paste_settings() == {'FINISHED'}
    assert second.rig == rig and second.bound == scene.camera
    assert second.root['Hide Right'] and not second.root['Hide Left']
    assert second.root['Keep Same Hand']
    assert second.bob_amount == .625 and second.sleeves == first.sleeves
    assert view._hands(second).cs2_vm_glove_skin == finish
    assert view._hands(second).cs2_vm_glove_seed == 29 and view._hands(second).cs2_vm_glove_wear == .375
    assert view.cs2_skins.skin_of(rig) == 'cu_deagle_replica'
    assert rig.cs2_skin_seed == 513 and rig.cs2_skin_wear == .25
    assert view.cs2_skins.skin_material(first.rig) != view.cs2_skins.skin_material(rig)
    assert view.cs2_skins.skin_material(first.rig)['cs2_skin_seed'] == 421
    assert view.clips.timeline_strips(second)[0].frame_start == 14
    scene.frame_set(21)
    assert first.motion.location != second.motion.location or first.motion.rotation_euler != second.motion.rotation_euler
    scene.cs2_vm_slot = 'VM_0'
    assert slots.active(scene) == first and view.cs2_skins.selected_weapon(context) == first.rig
    assert ops.new_slot() == {'FINISHED'}
    third = slots.active(scene)
    third.model = 'pist1'
    assert ops.import_model() == {'FINISHED'}
    assert ops.paste_settings() == {'FINISHED'}
    assert not view.cs2_skins.skin_of(third.rig) and third.root['Hide Right']
    third.keyframe_insert(data_path='sway', frame=1)
    third.sway = 1.5
    third.keyframe_insert(data_path='sway', frame=10)
    assert first.rig.cs2_skin_seed == 421 and first.root['Offset X'] == 1.0
    first.enabled = True
    first.unlocked = True
    first.root['Offset X'] = -27.
    first.root['FOV'] = 140.
    first.root.update_tag()
    first.breathing = -100.
    first.bob_speed = -2.
    scene.frame_set(scene.render.fps)
    assert abs(first.offset.location.x + 27 * .0254) < 1e-4
    assert first.motion.location.y < -.29 and first.bob_speed == -2.
    assert not second.unlocked and not third.unlocked
    # A partial paste must not relock or clamp the excluded group.
    scene.cs2_vm_slot = 'VM_0'
    assert ops.paste_settings(placement=False, hands=False, sleeves=False, skin=False) == {'FINISHED'}
    assert first.unlocked and first.root['FOV'] == 140.
    first.breathing, first.bob_speed = -100., -2.
    assert ops.copy_settings() == {'FINISHED'}
    scene.cs2_vm_slot = 'VM_2'
    assert ops.paste_settings(hands=False, sleeves=False, skin=False) == {'FINISHED'}
    assert third.unlocked and third.breathing == -100. and third.root['Offset X'] == -27.
    scene.cs2_vm_slot = 'VM_1'
    path = str(folder / 'instances.blend')
    bpy.ops.wm.save_as_mainfile(filepath=path, relative_remap=False)
    bpy.ops.wm.open_mainfile(filepath=path)
    scene = context.scene
    first, second, third = slots.instances(scene)
    assert tuple(second.offset.delta_rotation_euler) == angles
    assert not any(first.offset.delta_rotation_euler)
    assert slots.active(scene) == second and all(vm.bound == scene.camera for vm in (first, second, third))
    assert first.unlocked and first.breathing == -100. and first.root['FOV'] == 140.
    first.unlocked = False
    assert first.root['Offset X'] == -12. and first.root['FOV'] == 110. and first.breathing == 0.
    assert abs(first.bob_speed - .1) < 1e-6
    assert [len(view.clips.timeline_strips(vm)) for vm in (first, second, third)] == [1, 1, 0]
    assert second.rig.cs2_skin_seed == 513 and view._hands(second).cs2_vm_glove_skin == finish
    assert ops.control(command='REMOVE') == {'FINISHED'}
    assert [vm.model for vm in slots.instances(scene)] == ['pist9', 'pist1']
    scene.frame_set(1)
    assert list(slots.instances(scene))[-1].sway == 1.
    scene.frame_set(10)
    assert list(slots.instances(scene))[-1].sway == 1.5
    scene.cs2_vm_slot = 'VM_0'
    assert ops.control(command='REMOVE') == {'FINISHED'}
    assert slots.active(scene).model == 'pist1'
    assert ops.new_slot() == {'FINISHED'} and not slots.active(scene).rig
    assert ops.control(command='REMOVE') == {'FINISHED'} and slots.active(scene).model == 'pist1'
    assert ops.control(command='REMOVE') == {'FINISHED'}
    assert not slots.active(scene).root and not scene.cs2_vm_more
    print("PASS: three Viewmodels, copy/paste, independent playback, reopen, removal")


if __name__ == '__main__':
    assert bpy.app.background and '--factory-startup' in sys.argv
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    addon = addon_utils.enable('CS2_ASSET_MANAGER_FULL_V3', default_set=True)
    args = sys.argv[sys.argv.index('--') + 1:]
    prefs = addon.get_addon_preferences()
    prefs.asset_source = args[1]
    prefs.gloves_base_path = str(Path(args[0]) / 'no anims/arms')
    prefs.weapons_base_path = str(Path(args[0]) / 'no anims/weapons/models')
    with tempfile.TemporaryDirectory() as folder:
        prefs.game_cache = args[2] if len(args) > 2 else folder
        run(addon, bpy.context, Path(folder))
