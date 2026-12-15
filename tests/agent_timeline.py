"""blender -b --factory-startup --python-exit-code 1 -P tests/agent_timeline.py

Requires the built local agent importer and a CS2 installation.
"""
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

import addon_utils
import bpy
from mathutils import Vector

sys.dont_write_bytecode = True
root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root))
addon = addon_utils.enable('CS2_ASSET_MANAGER_FULL_V3', default_set=True)
assert root in Path(addon.__file__).resolve().parents
anim = addon.cs2_anim
context = bpy.context
scene = context.scene
scene.render.fps = 30
scene.render.fps_base = 1
vpk, _ = anim.open_game()
paths = {anim.clip_stem(path): path for path, *_ in anim.gd.library_entries(vpk)}
turn, jump = paths['ui_turn_left_180'], paths['jump_crouch_n_knife']


def agent():
    if context.mode != 'OBJECT':
        bpy.ops.object.mode_set(mode='OBJECT')
    context.window_manager.my_previews_enum = 'tm_balkan_variantg.png'
    assert bpy.ops.am.import_asset() == {'FINISHED'}
    return context.active_object


def apply(path, **kwargs):
    # Same entry point as the animation browser, including its scene defaults.
    assert bpy.ops.cs2_anim.apply('EXEC_DEFAULT', clip_path=path, **kwargs) == {'FINISHED'}


def strips(owner):
    return [s for _, s in anim.timeline.clips(owner)]


def sample(owner, bone, frame):
    scene.frame_set(frame)
    return owner.pose.bones[bone].location.copy()


def check_sequence(kind):
    skeleton = agent()
    if kind == 'RIG':
        assert bpy.ops.object.append_and_setup_constraints() == {'FINISHED'}
    elif kind == 'BASIC':
        assert bpy.ops.armature.basic_ik_setup() == {'FINISHED'}
    assert anim.character_kind(*anim.find_character(context)) == kind
    owner = skeleton.parent if kind == 'RIG' else skeleton
    bone = 'Body_CTRL' if kind == 'RIG' else 'pelvis'
    scene.frame_start = 1
    scene.cs2_anim_placement = 'REPLACE'
    apply(turn)
    original = owner.animation_data.action
    assert original.get(anim.CLIP_KEY) == turn
    before = sample(owner, bone, 24)
    scene.frame_end = 200
    scene.cs2_anim_placement = 'APPEND'
    scene.cs2_anim_blend_frames = 6
    apply(jump)
    first, second = strips(owner)
    assert not owner.animation_data.action and first.action == original
    assert second.frame_start == 21 and abs(second.blend_in - 6) < 0.01
    assert scene.frame_end == 200 and scene.frame_current == 24
    blended = sample(owner, bone, 24)
    second.blend_in = 0
    full = sample(owner, bone, 24)
    second.blend_in = 6
    assert (full - before).length > 0.01
    assert (blended - before.lerp(full, 0.5)).length < 0.0001, (kind, before, full, blended)
    # Blender blends the quaternion components, so opposite signs would collapse at the seam.
    scene.frame_set(24)
    for pb in owner.pose.bones:
        if pb.rotation_mode == 'QUATERNION':
            assert Vector(pb.rotation_quaternion).length > 0.69, (kind, pb.name)

    baseline = {f: sample(owner, bone, f) for f in (3, 5, 11, 17, 19, 30)}
    scene.cs2_anim_placement = 'CURRENT'
    scene.cs2_anim_blend_frames = 3
    scene.frame_set(5)
    apply(jump)
    insert = strips(owner)[-1]
    assert insert.frame_start == 5 and insert.blend_in == 3 and insert.blend_out == 3
    assert scene.frame_current == 5
    for frame, value in baseline.items():
        delta = (sample(owner, bone, frame) - value).length
        assert delta > 0.01 if frame == 11 else delta < 0.0001, (frame, delta)
    scene.cs2_anim_placement = 'FRAME'
    scene.cs2_anim_start_frame = 218
    apply(jump)
    placed = strips(owner)[-1]
    assert placed.frame_start == 218 and not placed.blend_in and not placed.blend_out
    assert scene.frame_end >= placed.frame_end
    placed.frame_start_ui = 240
    apply(jump, placement='APPEND', blend_frames=0, set_range=False)
    assert strips(owner)[-1].frame_start == int(placed.frame_end) + 1 and scene.frame_end < 240
    apply(turn, placement='REPLACE')
    assert owner.animation_data.action and len(strips(owner)) == 5
    assert bpy.ops.cs2_anim.stop() == {'FINISHED'}
    assert not owner.animation_data.action and len(strips(owner)) == 5
    for count in reversed(range(5)):
        assert bpy.ops.cs2_anim.remove_last() == {'FINISHED'}
        assert len(strips(owner)) == count
    assert not anim.in_preview(skeleton) and anim.RIG_POSE_KEY not in owner
    print('PASS sequence:', kind)


def check_user_animation(muted):
    arm = agent()
    head = arm.pose.bones['head_0']
    head.rotation_mode = 'XYZ'
    for f in (1, 90):
        head.rotation_euler.x = f / 100
        head.keyframe_insert(data_path='rotation_euler', frame=f)
    ad = arm.animation_data
    user, slot = ad.action, ad.action_slot
    other = ad.nla_tracks.new()
    other.name = 'Existing'
    other.mute = muted
    other.strips.new('Unrelated', 300, user).extrapolation = 'NOTHING'
    ad.action_influence = 0.75
    scene.frame_set(65)
    expected = head.rotation_euler.x
    # Out-of-range placement fails after baking. The active action must be restored.
    try:
        bpy.ops.cs2_anim.apply(clip_path=turn, placement='FRAME', start_frame=1048570)
    except RuntimeError as exc:
        assert 'last frame' in str(exc)
    else:
        raise AssertionError('Expected Blender frame limit error')
    assert ad.action == user and ad.action_slot == slot and len(ad.nla_tracks) == 1
    apply(jump, placement='FRAME', start_frame=10)
    assert ad.nla_tracks[0] == other and other.mute == muted and other.strips[0].frame_start == 300
    base = ad.nla_tracks[1].strips[0]
    assert base.action == user and base.action_slot == slot
    assert head.rotation_mode == 'XYZ' and abs(head.rotation_euler.x - expected) < 1e-5
    assert bpy.ops.cs2_anim.remove_last() == {'FINISHED'}
    assert len(ad.nla_tracks) == 2 and base.action == user
    print('PASS user keys, NLA and rollback, muted:', muted)


with TemporaryDirectory() as cache:
    prefs = addon.get_addon_preferences()
    prefs.asset_source = 'GAME'
    prefs.game_cache = cache
    for kind in ('PLAIN', 'RIG', 'BASIC'):
        check_sequence(kind)
    check_user_animation(True)
    check_user_animation(False)
