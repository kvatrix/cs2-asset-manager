"""Agent clips are ordinary Blender NLA strips. The NLA editor owns their timing."""
import math
from contextlib import contextmanager

import bpy
from bpy_extras import anim_utils


TRACK = "CS2 Agent | "
PLACEMENTS = (
    ('REPLACE', "Replace", "Play a single active action from the scene start, above the NLA tracks"),
    ('APPEND', "Append", "Overlap the end of the last clip, or start at the scene start"),
    ('CURRENT', "Current Frame", "Layer the new clip starting at the playhead"),
    ('FRAME', "At Frame", "Layer the new clip starting at the specified frame"),
)


def clips(owner):
    ad = owner.animation_data if owner else None
    if ad:
        for track in ad.nla_tracks:
            if track.name.startswith(TRACK):
                for strip in track.strips:
                    if strip.action and strip.action.get("cs2_clip"):
                        yield track, strip


def add_strip(ad, action, slot, start, managed):
    track = ad.nla_tracks.new()
    track.name = (TRACK if managed else "") + action.name
    try:
        strip = track.strips.new(action.name, int(start), action)
        if slot is not None:
            strip.action_slot = slot
        strip.extrapolation = 'NOTHING'
        strip.use_auto_blend = False
        return strip
    except Exception:
        ad.nla_tracks.remove(track)
        raise


@contextmanager
def recording(owner):
    """Push down the active slot before the legacy baker unassigns its action.

    The IK solver must see its own controls, never the pose from the previous strip.
    Roll back the push-down and partial bake if sampling or strip creation fails.
    """
    ad = owner.animation_data_create()
    if ad.use_tweak_mode or any(t.is_solo for t in ad.nla_tracks):
        raise RuntimeError("Exit NLA Tweak Mode and turn off Solo before adding a clip.")
    if not ad.use_nla and ad.nla_tracks:
        raise RuntimeError("Enable NLA evaluation before adding a clip.")
    previous, slot, enabled = ad.action, ad.action_slot, ad.use_nla
    count = len(ad.nla_tracks)
    modes = [(pb, pb.rotation_mode, pb.matrix_basis.copy()) for pb in owner.pose.bones]
    baked = None
    try:
        if previous:
            # Blender ignores active-action mix settings until an enabled, nonempty
            # NLA track exists. Preserve the evaluated pose in both cases.
            stacked = any(t.strips and not t.mute for t in ad.nla_tracks)
            managed = bool(previous.get("cs2_clip"))
            start = previous.frame_range[0]
            base = add_strip(ad, previous, slot, math.floor(start), managed)
            if start != base.frame_start:
                base.frame_start_ui = start
            base.blend_type = ad.action_blend_type if stacked else 'REPLACE'
            if not managed:
                base.extrapolation = ad.action_extrapolation if stacked else 'HOLD'
            if stacked and ad.action_influence != 1.0:
                base.influence = ad.action_influence
                base.use_animated_influence = True
                base.fcurves.find("influence").keyframe_points.insert(start, ad.action_influence)
            ad.action = None
        ad.use_nla = False
        yield ad
        ad.use_nla = True
    except Exception:
        if ad.action and ad.action != previous:
            baked = ad.action
        ad.action = previous
        if slot:
            ad.action_slot = slot
        for track in list(ad.nla_tracks)[count:]:
            ad.nla_tracks.remove(track)
        if baked and not baked.users:
            bpy.data.actions.remove(baked)
        ad.use_nla = enabled
        for pb, mode, basis in modes:
            pb.rotation_mode = mode
            pb.matrix_basis = basis
        raise


def timing(scene, ad, placement, frame, blend, duration):
    visible = [s for t in ad.nla_tracks if not t.mute for s in t.strips if not s.mute]
    if placement == 'APPEND':
        if not visible:
            return scene.frame_start, 0, 0
        agents = [s for s in visible if s.action and s.action.get("cs2_clip")]
        last = max(agents or visible, key=lambda s: s.frame_end)
        end = last.frame_end
        # Do not overlap an earlier fade-in when repeatedly appending very short clips.
        available = end - last.frame_start - last.blend_in
        overlap = min(blend, math.floor(duration) - 1, math.floor(available) - 1)
        if overlap <= 0:
            return math.floor(end) + 1, 0, 0
        start = round(end) - overlap
        return start, min(overlap, end - start), 0

    start = scene.frame_current if placement == 'CURRENT' else frame
    end = start + duration
    ranges = [(s.frame_start, s.frame_end) for s in visible]
    incoming = max((b - start for a, b in ranges if a <= start < b), default=0)
    outgoing = max((end - a for a, b in ranges if a < end < b), default=0)
    left, right = min(blend, incoming), min(blend, outgoing)
    scale = min(1.0, max(0, duration - 1) / (left + right)) if left or right else 1.0
    return start, left * scale, right * scale


def align_rotations(context, owner, bag, start, duration, left, right):
    """NLA REPLACE interpolates quaternion components, including opposite signs.

    Compare against the evaluated stack at maximum mixing, not just its top action.
    Only edit the new curves. A full turn can require opposite signs at the two
    joins; change sign between them at full influence, without changing the pose.
    """
    groups = {}
    for fc in bag.fcurves:
        if fc.data_path.endswith(".rotation_quaternion"):
            groups.setdefault(fc.data_path, {})[fc.array_index] = fc

    def signs(offset):
        frame = start + offset
        context.scene.frame_set(math.floor(frame), subframe=frame - math.floor(frame))
        obj = owner.evaluated_get(context.evaluated_depsgraph_get())
        result = {}
        for path, curves in groups.items():
            q = obj.path_resolve(path)
            result[path] = sum(q[i] * fc.evaluate(1 + offset) for i, fc in curves.items()) < 0
        return result

    before = signs(left / 2) if left else {}
    after = signs(duration - right / 2) if right else {}
    cut = math.floor(1 + (left + duration - right) / 2) + 0.5
    for path, curves in groups.items():
        a = before.get(path, after.get(path, False))
        b = after.get(path, a)
        if not (a or b):
            continue
        for fc in curves.values():
            if a != b:
                # Insert around a half-frame, avoiding existing integer keys.
                value = fc.evaluate(cut)
                fc.keyframe_points.insert(cut, value)
                fc.keyframe_points.insert(cut + 0.01, value)
                for kp in fc.keyframe_points:
                    if abs(kp.co.x - cut) < 0.001:
                        kp.interpolation = 'CONSTANT'
            for kp in fc.keyframe_points:
                flip = a if kp.co.x < cut + 0.005 else b
                if flip:
                    kp.co.y *= -1
                    kp.handle_left.y *= -1
                    kp.handle_right.y *= -1
            fc.update()


def place(context, owner, ad, duration, placement, frame, blend):
    action, slot = ad.action, ad.action_slot
    # Source durations are rounded to 1/10000 s (e.g. 26.001 or 11.99999 frames).
    if abs(duration - round(duration)) < 0.002:
        duration = round(duration)
    duration = max(1.0, duration)
    start, left, right = timing(context.scene, ad, placement, frame, blend, duration)
    if start + duration > 1048574:
        raise RuntimeError("The clip extends beyond Blender's last frame.")
    if left or right:
        ad.action = None
        ad.use_nla = True
        try:
            bag = anim_utils.action_get_channelbag_for_slot(action, slot)
            align_rotations(context, owner, bag, start, duration, left, right)
        finally:
            ad.action = action
            ad.action_slot = slot
    strip = add_strip(ad, action, slot, start, True)
    # Sparse IK actions can have just one key even for a long static pose.
    strip.action_frame_start = 1
    strip.action_frame_end = 1 + duration
    strip.blend_in = left
    strip.blend_out = right
    ad.action = None
    return strip
