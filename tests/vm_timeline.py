"""blender -b --factory-startup --python-exit-code 1 -P tests/vm_timeline.py

Only a generated single-bone rig and local actions; no add-on installation or game data.
"""
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from types import ModuleType

import bpy


sys.dont_write_bytecode = True
package = sys.modules['timeline_test'] = ModuleType('timeline_test')
package.__path__ = [str(Path(__file__).resolve().parents[1] / 'CS2_ASSET_MANAGER_FULL_V3')]
from timeline_test import cs2_vm_clips as clips, cs2_vm_fx as fx


class TestViewmodel(bpy.types.PropertyGroup):
    rig: bpy.props.PointerProperty(type=bpy.types.Object)


clips.register(TestViewmodel)
fx.register(TestViewmodel)
bpy.utils.register_class(TestViewmodel)
bpy.types.Scene.cs2_vm = bpy.props.PointerProperty(type=TestViewmodel)


def fixture():
    bpy.ops.object.armature_add()
    rig = bpy.context.object
    rig.name = 'Neutral'
    bone = rig.pose.bones[0]
    ad = rig.animation_data_create()
    for label, x, duration in (('idle', 0, 0), ('wave', 2, 24), ('nod', 10, 12), ('csgo_sway', 0, 10),
                               ('step_loop', 6, 8), ('hide_helper', 12, 4), ('wave_additive', 5, 6)):
        ad.action = None
        bone.location.x = x
        bone.keyframe_insert('location', index=0, frame=1)
        if duration:
            if label == 'csgo_sway':
                bone.location.x = 8
            bone.keyframe_insert('location', index=0, frame=1 + duration)
        action, slot = ad.action, ad.action_slot
        action.name = clips.PREFIX + label + '.001'
        track = ad.nla_tracks.new()
        track.name, track.mute = clips.PREFIX + label, True
        source = track.strips.new(label, 1, action)
        source.action_slot = slot
    vm = bpy.context.scene.cs2_vm
    vm.rig = rig
    sources = clips._sources(rig)
    assert set(sources) == {'idle', 'wave', 'nod', 'step_loop', 'csgo_sway'}
    assert clips._title('csgo_sway') == 'CS:GO · Sway'
    idle = sources['idle'][1]
    ad.action, ad.action_slot = idle.action, idle.action_slot
    clips.reset(vm)


def run(command, **kw):
    result = bpy.ops.cs2_vm.clip(command=command, **kw)
    assert result == {'FINISHED'}, (command, kw, result)
    return clips._selected(bpy.context.scene.cs2_vm)


def ranges():
    return [(s.frame_start, s.frame_end) for s in clips.timeline_strips(bpy.context.scene.cs2_vm)]


def check_pose(frame, expected):
    scene = bpy.context.scene
    scene.frame_set(frame)
    rig = scene.cs2_vm.rig.evaluated_get(bpy.context.evaluated_depsgraph_get())
    value = rig.pose.bones[0].location.x
    assert abs(value - expected) < .001, (frame, value, expected, ranges())


def sequence():
    scene = bpy.context.scene
    scene.frame_end = 10
    vm = scene.cs2_vm
    vm.clip = 'wave'
    assert vm.clip_frames == 24
    first = run('ADD')
    assert first.action_slot == clips._sources(vm.rig)['wave'][1].action_slot
    assert ranges() == [(1, 25)] and scene.frame_end == 25
    vm.clip = 'step_loop'
    vm.clip_frames = 16
    assert run('ADD').repeat == 2
    assert ranges() == [(1, 25), (25, 41)]
    run('UP')
    assert ranges() == [(1, 17), (17, 41)] and vm.clip_index == 0
    run('DOWN')
    vm.clip_index = 0
    run('EDIT', start=3, frames=28)
    assert ranges() == [(3, 31), (31, 47)]
    check_pose(9, 2)
    vm.clip = 'nod'
    inserted = run('INSERT')
    assert (inserted.blend_in, inserted.blend_out) == (4, 4)
    assert ranges() == [(3, 31), (9, 21), (31, 47)] and vm.clip_index == 1
    assert len(vm.clip_rows) == 3
    for frame, x in [(8, 2), (9, 2), (11, 6), (13, 10), (19, 6), (22, 2)]:
        check_pose(frame, x)
    # Independent retiming and another overlay at the exact same start frame.
    run('EDIT', start=7, frames=16, blend_in=2, blend_out=6)
    assert ranges() == [(3, 31), (7, 23), (31, 47)]
    check_pose(8, 6)
    check_pose(20, 6)
    vm.clip = 'step_loop'
    other = run('INSERT', start=7, frames=8, blend_in=0, blend_out=0)
    assert vm.clip_index == 2 and other.name != inserted.name
    check_pose(10, 6)
    run('UP')
    assert vm.clip_index == 1
    check_pose(10, 10)
    run('DOWN')
    assert vm.clip_index == 2
    check_pose(10, 6)
    run('REMOVE')
    check_pose(10, 10)
    assert ranges() == [(3, 31), (7, 23), (31, 47)]


def round_trip():
    with TemporaryDirectory() as work:
        path = str(Path(work) / 'timeline.blend')
        bpy.ops.wm.save_as_mainfile(filepath=path, check_existing=False)
        bpy.ops.wm.open_mainfile(filepath=path)
        assert ranges() == [(3, 31), (7, 23), (31, 47)]
        check_pose(8, 6)
        check_pose(20, 6)


def link_clock(vm, strip):
    """Neutral cue with the same strip and track RNA references used by the add-on."""
    cue = vm.shots.add()
    cue.strip = strip.name
    cue.target = bpy.data.objects.new('Guide', None)
    clock = bpy.data.objects.new('Clock', None)
    for obj in (cue.target, clock):
        bpy.context.scene.collection.objects.link(obj)
        cue.parts.add().obj = obj
    cue.target.cs2_shot.clock = clock
    path = strip.path_from_id()
    driver = clock.driver_add('location', 0).driver
    for key, prop in [('start', path + '.frame_start'), ('muted', path + '.mute'),
                      ('off', path.split('.strips[')[0] + '.mute')]:
        var = driver.variables.new()
        var.name = key
        var.type = 'SINGLE_PROP'
        var.targets[0].id = vm.rig
        var.targets[0].data_path = prop
    driver.expression = 'start if not (muted or off) else -1'
    return clock


def cleanup():
    scene = bpy.context.scene
    vm = scene.cs2_vm
    vm.clip_index = 1
    run('JUMP')
    assert scene.frame_current == 7
    run('REMOVE')
    assert ranges() == [(3, 31), (31, 47)] and not vm.clip_rows
    clock = link_clock(vm, clips._selected(vm))
    run('EDIT', start=20, frames=40, blend_in=4, blend_out=2)
    assert ranges() == [(3, 31), (20, 60)] and scene.frame_end == 60
    check_pose(22, 4)
    assert clock.location.x == 20
    track = clips._entries(vm)[1][0]
    track.mute = True
    check_pose(22, 2)
    assert clock.location.x == -1
    track.mute = False
    vm.clip = 'idle'
    assert vm.clip_frames == 2 * scene.render.fps
    vm.clip_frames = 3
    assert run('ADD').frame_start == 60
    run('AUTO')
    assert vm.clip_frames == 2 * scene.render.fps
    run('REMOVE')
    run('REMOVE')
    assert ranges() == [(3, 31)] and not vm.shots
    vm.clip = 'nod'
    tiny = run('INSERT', start=-3, frames=1, blend_in=10, blend_out=10)
    assert tiny.blend_in + tiny.blend_out <= 1
    check_pose(-3, 10)
    run('REMOVE')
    run('REMOVE')
    ad = vm.rig.animation_data
    assert not ranges() and clips.TRACK not in ad.nla_tracks
    assert len(ad.nla_tracks) == 7 and all(t.mute for t in ad.nla_tracks)
    assert ad.action == clips._sources(vm.rig)['idle'][1].action
    check_pose(10, 0)
    vm.clip = 'csgo_sway'
    run('INSERT', start=2, frames=20, blend_in=0, blend_out=0)
    check_pose(12, 4)
    vm.clip = 'nod'
    run('INSERT', start=30, frames=10)
    run('UP')
    assert ranges() == [(2, 12), (30, 50)] and vm.clip_index == 0
    run('DOWN')
    check_pose(12, 4)
    run('REMOVE')
    run('REMOVE')
    assert len(ad.nla_tracks) == 7
    scene.frame_set(1)
    vm.clip = 'wave'
    run('ADD')
    vm.clip = 'nod'
    run('ADD')
    vm.clip_index = 0
    run('EDIT', start=19, frames=12, ripple=False, blend_out=4)
    assert ranges() == [(19, 31), (25, 37)]
    check_pose(29, 6)
    run('REMOVE')
    assert ranges() == [(25, 37)]
    run('REMOVE')
    assert len(ad.nla_tracks) == 7


fixture()
sequence()
round_trip()
cleanup()
del bpy.types.Scene.cs2_vm
bpy.utils.unregister_class(TestViewmodel)
fx.unregister()
clips.unregister()
print('PASS: Viewmodel timeline, evaluated NLA blends and .blend round trip')
