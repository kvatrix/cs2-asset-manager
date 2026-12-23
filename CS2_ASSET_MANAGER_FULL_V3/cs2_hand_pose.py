"""Static world-agent stance for a two-handed weapon. No keys or persistent IK."""
from mathutils import Matrix
from bpy_extras import anim_utils

from . import cs2_anim as anim


def release_import_preview(skeleton):
    """Local glTFs can leave eye_test active, keying every limb at rest on frame 0.
    Only unassign the untouched preview if the importer also stashed it in NLA.
    """
    ad = skeleton.animation_data
    if not ad or not ad.action or not ad.action_slot or ad.action.name.split('.')[0] != 'eye_test':
        return
    if not any(t.mute and t.name == 'eye_test' and any(s.action == ad.action for s in t.strips)
               for t in ad.nla_tracks):
        return
    bag = anim_utils.action_get_channelbag_for_slot(ad.action, ad.action_slot)
    if not bag or len(bag.fcurves) < 100:
        return
    for curve in bag.fcurves:
        if curve.data_path.startswith('pose.bones["eye_target"].'):
            continue
        if curve.modifiers or len(curve.keyframe_points) != 1 or not curve.data_path.startswith('pose.bones['):
            return
        frame, value = curve.keyframe_points[0].co
        unit = curve.data_path.endswith('.scale') or (curve.data_path.endswith('.rotation_quaternion')
                                                     and curve.array_index == 0)
        if frame != 0 or abs(abs(value) - int(unit)) > .002:
            return
    ad.action = None


def animated(rig, skeleton):
    """Check before dropping an existing follow or writing any pose channels."""
    if anim.in_preview(skeleton):
        return True
    for owner in {rig, skeleton}:
        ad = owner.animation_data if owner is not None else None
        if ad and (ad.action or any(track.strips and not track.mute for track in ad.nla_tracks)):
            return True
    return False


def _unposed(rig, skeleton):
    # Check inputs, not evaluated matrices: Basic IK bends the elbows even at rest.
    # The supplied rig also has a nonzero left FK shoulder in its default IK mode.
    identity = Matrix.Identity(4)
    for pb in (rig or skeleton).pose.bones:
        if pb.name in {"Master_CTRL", "eye_target"} or "finger_" in pb.name.lower():
            continue  # One Hand may already have curled the right fingers.
        if pb.name == "L_Shoulder_FK" and rig and anim.arm_uses_ik(rig, "L"):
            continue
        # Local glTF preview keys have quantization errors near 0.001.
        if any(abs(x) > .002 for row in pb.matrix_basis - identity for x in row):
            return False
    return True


def _reachable(pose, idle):
    # The weapon follows hand_r. Measure from the shoulder to the prospective
    # grip, never from the current wrist: BASIC copies the IK target even when
    # the forearm cannot reach it. Use the clip's unstretched segment lengths.
    upper, lower, hand = (idle[n].translation for n in ("arm_upper_l", "arm_lower_l", "hand_l"))
    reach = (lower - upper).length + (hand - lower).length
    goal = pose["hand_r"] @ idle["hand_r"].inverted() @ hand
    return (goal - pose["arm_upper_l"].translation).length <= reach


def prepare_grip(context, rig, skeleton, grip, grip_left=True, fingers=True):
    """After removing the old follow, before reading hand_r or weapon.matrix_world.

    Start an untouched agent in the actual game stance. A posed agent keeps its
    right hand if possible; when switching e.g. Glock -> AK would put the grip
    beyond arm length, transfer only the arm chains relative to the current chest.
    Leave the final weapon-space correction and follow to put_hands_on_weapon.
    """
    if not grip_left or not grip.two_handed or grip.left_gun is not None or animated(rig, skeleton):
        return
    cp = grip.cp
    corr = anim.corrections(skeleton)
    idle = anim.pose_targets(cp, 0, skeleton, corr, anim.agent_name_map(cp.skel, skeleton))
    if not {"hand_l", "hand_r", "arm_upper_l", "arm_lower_l", "spine_3"} <= idle.keys():
        return
    if not fingers:
        idle = {n: m for n, m in idle.items() if not n.startswith("finger_")}
    kind = anim.character_kind(rig, skeleton)
    fresh = _unposed(rig, skeleton)
    if kind == 'RIG':
        for side in ("LR" if fresh else "L"):
            key = side + "_ARM_IK_SWITCH"
            if key in rig and rig[key] != 1.0:
                rig[key] = 1.0
                rig.update_tag()
    context.view_layer.update()
    if fresh:
        anim.pose_character(context, rig, skeleton, idle)
        return

    pose = anim.skeleton_pose_now(context, skeleton)
    if _reachable(pose, idle):
        return
    chest = pose["spine_3"] @ idle["spine_3"].inverted()
    arms = {n: chest @ m for n, m in idle.items() if n.startswith(("clavicle_", "arm_", "hand_"))}
    if kind == 'RIG':
        anim.snap_step(context, rig, skeleton, arms, [
            ("L_Clavicle", "clavicle_l", "rot"), ("R_Clavicle", "clavicle_r", "rot")])
        context.view_layer.update()
        anim.snap_rig(context, rig, skeleton, arms, body=False, fingers="")
    else:
        pose.update(arms)
        anim.apply_static_pose(skeleton, pose, only=arms)
        context.view_layer.update()
        if kind == 'BASIC':
            anim.apply_basic_ik_helpers(context, skeleton, arms)
            context.view_layer.update()
