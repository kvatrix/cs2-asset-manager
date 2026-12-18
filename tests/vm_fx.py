"""Blender 5.0, --factory-startup -b --python-exit-code 1 -P tests/vm_fx.py --
<assets root> <GAME|LOCAL> [cache directory]
"""
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

import addon_utils
import bpy


def _eval(shot, context, on, power=0.):
    dg = context.evaluated_depsgraph_get()
    flash = next(p.obj for p in shot.parts if p.obj.name.startswith('FX • Flash')).evaluated_get(dg)
    light = shot.light.evaluated_get(dg)
    assert flash.hide_render == flash.hide_viewport == (not on)
    assert light.hide_render == light.hide_viewport == (power == 0.)
    assert abs(light.data.energy - power) < .001, (light.data.energy, power)
    if on:
        assert (light.matrix_world.translation - flash.matrix_world.translation).length < .00001
    return light.matrix_world.translation.copy()


def _names(vm):
    return ({part.obj.name for shot in vm.shots for part in shot.parts},
            {shot.light.data.name for shot in vm.shots}, vm.fx_collection.name)


def _deleted(names):
    objects, lights, collection = names
    assert all(name not in bpy.data.objects for name in objects)
    assert all(name not in bpy.data.lights for name in lights)
    assert collection not in bpy.data.collections


def run(addon, context, folder):
    fx, clips, slots = addon.cs2_viewmodel.fx, addon.cs2_viewmodel.clips, addon.cs2_vm_slots
    ops = bpy.ops.cs2_vm
    scene = context.scene
    for i, model in enumerate(('pist9', 'pist1', 'rif1')):
        if i:
            assert ops.new_slot() == {'FINISHED'}
        vm = slots.active(scene)
        vm.model, vm.enabled = model, False
        assert ops.import_model() == {'FINISHED'}
        assert fx.available(vm)
        vm.root['Offset X'] = (i - 1) * 5.
        vm.root.update_tag()
        vm.auto_fx = i != 1
        vm.clip = 'shoot1'
        scene.frame_set(36 if i == 2 else 20)
        assert ops.clip(command='ADD') == {'FINISHED'}
        assert len(vm.shots) == int(vm.auto_fx)

    first, second, third = slots.instances(scene)
    assert slots.active(scene) == third
    fx.add(context, clips.timeline_strips(second)[0])
    assert [len(vm.shots) for vm in (first, second, third)] == [1, 1, 1]
    assert slots.active(scene) == third
    a, b, c = (vm.shots[0] for vm in (first, second, third))
    for vm, shot in zip((first, second, third), (a, b, c)):
        assert vm.fx_collection in tuple(vm.collection.children)
        assert shot.light.data.users == 1
        targets = {var.targets[0].id for curve in shot.target.cs2_shot.clock.animation_data.drivers
                   for var in curve.driver.variables if var.name in {'start', 'muted', 'off'}}
        assert targets == {vm.rig}
    assert len({shot.light.data for shot in (a, b, c)}) == 3

    scene.frame_set(20)
    loc_a = _eval(a, context, True, 24.)
    loc_b = _eval(b, context, True, 24.)
    assert (loc_a - loc_b).length > .03
    _eval(c, context, False)
    scene.frame_set(21)
    _eval(a, context, True, 8.4)
    _eval(b, context, True, 8.4)
    scene.frame_set(21, subframe=.5)
    _eval(a, context, False)
    _eval(b, context, False)

    cfg = b.target.cs2_shot
    cfg.light_power, cfg.light_color, cfg.light_radius = 16., (.25, .6, 1.), .03
    cfg.offset = 2
    scene.frame_set(22)
    _eval(a, context, False)
    moved = _eval(b, context, True, 16.)
    lamp = b.light.evaluated_get(context.evaluated_depsgraph_get()).data
    assert abs(lamp.shadow_soft_size - .03) < .0001
    assert all(abs(actual - custom) < .0001 for actual, custom in zip(lamp.color, cfg.light_color))
    cfg.light_enabled = False
    scene.frame_set(22)
    _eval(b, context, True)
    cfg.light_enabled = True
    cfg.light_power = 0.
    scene.frame_set(22)
    _eval(b, context, True)
    cfg.light_power = 16.
    cfg.flash = False
    scene.frame_set(22)
    _eval(b, context, False)
    cfg.flash = True
    track, _ = clips._entries(second)[0]
    track.mute = True
    scene.frame_set(22)
    _eval(b, context, False)
    track.mute = False
    second.root['Offset X'] = 7.
    second.root.update_tag()
    scene.frame_set(22)
    after_edit = _eval(b, context, True, 16.)
    assert (after_edit - moved).length > .03, (moved, after_edit, second.offset.location[:])

    # Switching rigs and syncing don't recreate, move or overwrite other cues.
    scene.cs2_vm_slot = 'VM_0'
    assert ops.fx(command='SYNC') == {'FINISHED'}
    assert first.shots[0].target == a.target and len(first.shots) == 1
    # A native NLA cross-track move changes driver paths outside our operators.
    original, strip = clips._entries(first)[0]
    original.name = clips.LAYER + '099'
    assert ops.fx(command='SYNC') == {'FINISHED'}
    assert first.shots[0].target == a.target and len(first.shots) == 1
    scene.frame_set(20)
    _eval(a, context, True, 24.)
    original.mute = True
    scene.frame_set(20)
    _eval(a, context, False)
    original.mute = False
    scene.cs2_vm_slot = 'VM_1'
    camera = scene.camera.copy()
    scene.collection.objects.link(camera)
    camera.location.x += .4
    second.camera = camera
    assert ops.control(command='BIND') == {'FINISHED'}
    assert second.bound == camera and first.bound == third.bound == scene.camera
    scene.frame_set(22)
    assert (_eval(b, context, True, 16.) - after_edit).length > .3
    _eval(a, context, False)
    scene.frame_set(44)
    assert ops.fx(command='ADD') == {'FINISHED'}
    manual = second.shots[1]
    assert not manual.strip and manual.target.cs2_shot.light_power == 16.
    _eval(manual, context, True, 16.)
    assert ops.fx(command='REMOVE') == {'FINISHED'}
    assert len(second.shots) == 1 and second.shots[0].target == b.target

    # Simulate the former fixed light, then load it alongside the two newer cues.
    legacy = c.light
    c.light = None
    legacy.data.driver_remove('color')
    legacy.data.driver_remove('shadow_soft_size')
    legacy.data.color = (1., .38, .08)
    legacy.data.shadow_soft_size = .08
    fx._drive(legacy.data, 'energy', -1, '4*s*s if on and -0.5<=t<1.5 else 0', c.target,
              {'s': 'flash_size', 'on': 'flash', 't': '["age"]'})
    path = str(folder / 'shot-fx.blend')
    bpy.ops.wm.save_as_mainfile(filepath=path, relative_remap=False)
    bpy.ops.wm.open_mainfile(filepath=path, use_scripts=False)
    scene = context.scene
    first, second, third = slots.instances(scene)
    assert slots.active(scene) == second
    scene.frame_set(36)
    _eval(third.shots[0], context, True, 4. * .82 ** 2)
    scene.frame_set(22)
    _eval(second.shots[0], context, True, 16.)
    second_names = _names(second)
    assert ops.clip(command='REMOVE') == {'FINISHED'}
    assert not second.shots
    _deleted(second_names)

    first_names = _names(first)
    scene.cs2_vm_slot = 'VM_0'
    first.model = 'rif1'
    assert ops.import_model() == {'FINISHED'}
    assert not first.shots and not clips.timeline_strips(first)
    _deleted(first_names)
    scene.frame_set(36)
    _eval(third.shots[0], context, True, 4. * .82 ** 2)
    third_names = _names(third)
    scene.cs2_vm_slot = 'VM_2'
    assert ops.control(command='REMOVE') == {'FINISHED'}
    _deleted(third_names)
    print("PASS: Shot FX on three Viewmodels; simultaneous lights, scrub, mute, camera rebind, re-open, replace and remove")


if __name__ == '__main__':
    assert bpy.app.background and '--factory-startup' in sys.argv
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    addon = addon_utils.enable('CS2_ASSET_MANAGER_FULL_V3', default_set=True)
    args = sys.argv[sys.argv.index('--') + 1:]
    prefs = addon.get_addon_preferences()
    prefs.asset_source = args[1]
    prefs.gloves_base_path = str(Path(args[0]) / 'no anims/arms')
    prefs.weapons_base_path = str(Path(args[0]) / 'no anims/weapons/models')
    with TemporaryDirectory() as folder:
        prefs.game_cache = args[2] if len(args) > 2 else folder
        run(addon, bpy.context, Path(folder))
