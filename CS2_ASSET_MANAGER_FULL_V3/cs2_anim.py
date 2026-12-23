"""CS2 animation library and weapon-in-hands for the CS2 Asset Manager.

Animations are the game's own AnimGraph2 clips, read one at a time straight from
pak01_dir.vpk (see cs2_gamedata.py). A clip is put on the character the way the game
does it: every bone of the clip skeleton (worldmodel.vnmskel) gives its model-space
transform to the agent bone of the same name (ValveResourceFormat SkeletonRetargeter).

Weapons are held like in the game: the weapon root sits on the `wpn` bone of the clips,
which follows the right hand (`attachHand_R`), the left hand goes to `wpnHand_L`; the
grip of each weapon comes from its standing idle clip.
"""
import json
import math
import os
import sys
import time

import bpy
import numpy as np
from bpy_extras import anim_utils
from mathutils import Euler, Matrix, Quaternion, Vector

from . import cs2_agent_timeline as timeline
from . import cs2_gamedata as gd
from . import cs2_weapon_selection as selection

ADDON = __package__

# Source model space -> armature space of the imported glTF models (Y-up, inches).
KINV = Matrix(((1, 0, 0, 0), (0, 0, -1, 0), (0, 1, 0, 0), (0, 0, 0, 1)))

PREVIEW_ACTION_KEY = "cs2_anim_preview_action"
PREVIEW_MUTED_KEY = "cs2_anim_preview_muted"
CLIP_KEY = "cs2_clip"
WEAPON_KEY = "cs2_weapon"
WEAPON_GRIP_KEY = "cs2_weapon_grip"
GRIP_EMPTY_KEY = "cs2_grip_empty"
LEFT_GUN_EMPTY_KEY = "cs2_left_gun_empty"
MODEL_PATH_KEY = "cs2_model_path"
RIG_POSE_KEY = "cs2_pose_before_clip"
WEAPON_ROOT_KEY = "cs2_weapon_root"          # the empty that replaced a weapon's glTF armature
LEFT_GUN_OF_KEY = "cs2_left_gun_of"          # Dual Berettas: left gun empty -> name of its weapon

# Agent bones whose twist is spread from their neighbours (fraction along the bone).
LOWER_TWIST = (("arm_lower_{}_twist", 1 / 3), ("arm_lower_{}_twist1", 2 / 3))
UPPER_TWIST = (("arm_upper_{}_twist", 1 / 3), ("arm_upper_{}_twist1", 2 / 3))
LEG_TWIST = (("leg_upper_{}_twist", 1 / 3), ("leg_upper_{}_twist1", 2 / 3))
FINGERS = ("thumb", "index", "middle", "ring", "pinky")


def pkg():
    return sys.modules[ADDON]


def prefs():
    return bpy.context.preferences.addons[ADDON].preferences


# ----------------------------------------------------------------------------------------------
# Math helpers
# ----------------------------------------------------------------------------------------------

def src_matrix(p, q):
    """Source model-space position + xyzw quaternion -> armature-space Matrix."""
    return KINV @ Matrix.Translation(Vector((p[0], p[1], p[2]))) @ Quaternion((q[3], q[0], q[1], q[2])).to_matrix().to_4x4()


def local_matrix(p, q):
    """Parent-space Source transform (relative, no axis change)."""
    return Matrix.Translation(Vector((p[0], p[1], p[2]))) @ Quaternion((q[3], q[0], q[1], q[2])).to_matrix().to_4x4()


def twist_angle(q, axis):
    """Twist of q about axis, in (-pi, pi]. q and -q are the same rotation; without picking
    w >= 0 a quarter of the clip frames gave ~360 degrees and crushed the forearm."""
    if q.w < 0:
        q = -q
    v = Vector((q.x, q.y, q.z))
    return 2.0 * math.atan2(v.dot(axis), q.w)


def rotation_about_x(angle):
    return Matrix.Rotation(angle, 4, 'X')


def without_scale(m):
    loc, rot, _scale = m.decompose()
    return Matrix.Translation(loc) @ rot.to_matrix().to_4x4()


_bind = None


def agent_bind():
    """Source bind frames of the agent skeleton (shared by every CS2 agent), armature space."""
    global _bind
    if _bind is None:
        path = os.path.join(os.path.dirname(__file__), "agent_bind.json")
        with open(path, encoding='utf-8') as f:
            raw = json.load(f)
        _bind = {name: src_matrix(v[:3], v[3:7]) for name, v in raw.items()}
    return _bind


def corrections(skeleton):
    """Per bone: Source frame -> Blender bone frame (pose matrix = Source frame @ C).

    The glTF importer turns bones to point at their children, and Basic IK moves some
    tails, so this is measured from the rest pose instead of assumed."""
    bind = agent_bind()
    out = {}
    for bone in skeleton.data.bones:
        rest = bind.get(bone.name)
        if rest is not None:
            out[bone.name] = rest.inverted() @ bone.matrix_local
    return out


def depth_order(armature):
    def depth(b):
        d = 0
        while b.parent is not None:
            b = b.parent
            d += 1
        return d
    return sorted(armature.data.bones, key=depth)


# ----------------------------------------------------------------------------------------------
# Characters and weapons in the scene
# ----------------------------------------------------------------------------------------------

def is_weapon_armature(obj):
    """A weapon model as the glTF importer makes it (armature with first-person arm bones)."""
    if obj is None or obj.type != 'ARMATURE':
        return False
    bones = obj.data.bones
    return ('weapon_hand_r' in bones or bool(obj.get('cs2_game_item'))) and 'pelvis' not in bones


def is_weapon(obj):
    return weapon_root(obj) is not None


def weapon_root(obj):
    """The object that stands for the weapon: its root empty (or the glTF armature of weapons
    imported before the armature was dropped), from any of its parts."""
    part = obj
    while obj is not None:
        if obj.get(WEAPON_ROOT_KEY) or is_weapon_armature(obj):
            return obj
        if obj.get(LEFT_GUN_OF_KEY):
            return obj.get("cs2_pair_root") or bpy.data.objects.get(obj[LEFT_GUN_OF_KEY])
        if obj.type not in ('MESH', 'EMPTY'):
            break
        obj = obj.parent
    # A user can clear the parent with Alt+P and delete the original empty.
    # Keep this fallback after the parent walk so HD/Legacy parts stay one item.
    if part and part.type == 'MESH' and (part.get('cs2_mount_r') or
                                        (not part.parent and part.name.startswith('weapons/models/')
                                         and '.vmdl_c.body_' in part.name)):
        return part
    return None


def strip_weapon_armature(context, arm):
    """Replace the glTF armature of a weapon by an empty (records 17.10: the user does not
    want the first-person arm skeleton that comes with every weapon model). The meshes keep
    their look and place - at rest the armature deforms nothing - and lose the modifier; the
    weapon's part bones are not used here. The Dual Berettas' left gun is split off onto its
    own empty, it goes into the left hand. Returns the root empty."""
    if not is_weapon_armature(arm):
        return arm
    name = arm.name
    path = weapon_model_path(arm)
    for pb in arm.pose.bones:
        pb.matrix_basis = Matrix.Identity(4)
    if arm.animation_data is not None:
        arm.animation_data_clear()
    context.view_layer.update()
    root = bpy.data.objects.new(name + " root", None)
    root.empty_display_type = 'PLAIN_AXES'
    root.empty_display_size = 3.0                    # model units (inches)
    for coll in arm.users_collection:
        coll.objects.link(root)
    root.parent = arm.parent
    root.parent_type = arm.parent_type
    if arm.parent_type == 'BONE':
        root.parent_bone = arm.parent_bone
    root.matrix_parent_inverse = arm.matrix_parent_inverse.copy()
    root.rotation_mode = arm.rotation_mode
    root.matrix_basis = arm.matrix_basis.copy()
    for key in list(arm.keys()):
        if key.startswith("cs2_"):
            root[key] = arm[key]
    root[WEAPON_ROOT_KEY] = True
    if path:
        root[MODEL_PATH_KEY] = path

    old_left = bpy.data.objects.get(arm.get(LEFT_GUN_EMPTY_KEY, ""))
    if old_left is not None and not old_left.get(LEFT_GUN_OF_KEY):
        bpy.data.objects.remove(old_left)            # the hand empty of the old Child Of left gun
        if LEFT_GUN_EMPTY_KEY in root:
            del root[LEFT_GUN_EMPTY_KEY]
    left_bones = set()
    hand_l = arm.data.bones.get('weapon_hand_l')
    if hand_l is not None:
        left_bones = {hand_l.name} | {b.name for b in hand_l.children_recursive}
    left_root = None
    children = list(arm.children)
    context.view_layer.update()          # a new object's matrix_world is identity until evaluated
    for child in children:
        world = child.matrix_world.copy()
        child.parent = root
        child.parent_type = 'OBJECT'
        child.matrix_world = world
    context.view_layer.update()
    split = [(child, split_mesh_by_groups(child, left_bones) if left_bones else (child, None))
             for child in children if child.type == 'MESH']
    context.view_layer.update()
    dg = context.evaluated_depsgraph_get()
    for child, parts in split:
        for mesh_obj in parts:
            if mesh_obj is not None:
                apply_deform(mesh_obj, dg)
    for child, parts in split:
        if parts[1] is not None:
            if left_root is None:
                left_root = bpy.data.objects.new(name + " left gun", None)
                left_root.empty_display_type = 'PLAIN_AXES'
                left_root.empty_display_size = 2.0
                for coll in root.users_collection:
                    coll.objects.link(left_root)
                left_root.parent = root
                left_root.matrix_basis = Matrix.Identity(4)
                left_root[LEFT_GUN_OF_KEY] = name
                root[LEFT_GUN_EMPTY_KEY] = left_root.name
            local = child.matrix_basis.copy()        # in the root's space, the left root sits on it at rest
            parts[1].parent = left_root
            parts[1].matrix_parent_inverse = Matrix.Identity(4)
            parts[1].matrix_basis = local
    data = arm.data
    bpy.data.objects.remove(arm)
    if data.users == 0:
        bpy.data.armatures.remove(data)
    root.name = name                                 # weapon_model_path() reads the model from it
    if left_root is not None:
        link_pair(root, left_root)
    context.view_layer.update()
    if left_root is None and root.get('cs2_mount_r'):
        values = root['cs2_mount_r']
        mount = Matrix([values[i:i+4] for i in range(0, 16, 4)])
        for mesh, _parts in split:
            for key in (MODEL_PATH_KEY, 'cs2_game_item', 'cs2_game_resource', 'cs2_weapon_unit'):
                if key in root:
                    mesh[key] = root[key]
            local = mesh.matrix_local.inverted_safe() @ mount
            mesh['cs2_mount_r'] = [v for row in local for v in row]
    return root


def apply_deform(obj, depsgraph):
    """Make the evaluated (armature-deformed) shape the mesh itself and drop the modifiers:
    the glTF meshes are bound in another pose than the armature rest (records 17.10: just
    removing the modifier moved the AK by 0.7 m)."""
    # preserve_all_data_layers=True re-evaluates without the armature: take the evaluated
    # mesh as it is (UVs and materials come along, vertex groups are not needed any more)
    me = bpy.data.meshes.new_from_object(obj.evaluated_get(depsgraph))
    old = obj.data
    obj.modifiers.clear()
    obj.data = me
    obj.vertex_groups.clear()
    if old.users == 0:
        bpy.data.meshes.remove(old)
    me.name = obj.name.split('/')[-1]


def split_mesh_by_groups(obj, groups):
    """(rest, part) of a mesh object: `part` is a copy holding the vertices mostly weighted to
    `groups`, `rest` the original without them. Either is None when it would be empty."""
    import bmesh
    names = {g.index: g.name for g in obj.vertex_groups}
    me = obj.data
    left = []
    for v in me.vertices:
        best, weight = None, 0.0
        for g in v.groups:
            if g.weight > weight:
                best, weight = names.get(g.group), g.weight
        left.append(best in groups)
    if not any(left):
        return obj, None
    if all(left):
        return None, obj

    def keep(mesh, keep_left):
        bm = bmesh.new()
        bm.from_mesh(mesh)
        bm.verts.ensure_lookup_table()
        bmesh.ops.delete(bm, geom=[v for v in bm.verts if left[v.index] != keep_left], context='VERTS')
        bm.to_mesh(mesh)
        bm.free()

    part = obj.copy()
    part.data = me.copy()
    part.name = obj.name + " left"
    for coll in obj.users_collection:
        coll.objects.link(part)
    keep(part.data, True)
    keep(me, False)
    return obj, part


def link_pair(weapon, left):
    left[LEFT_GUN_OF_KEY] = weapon.name
    weapon[LEFT_GUN_EMPTY_KEY] = left.name
    left["cs2_pair_root"] = weapon
    weapon["cs2_pair_left"] = left


def left_gun_root(weapon):
    name = weapon.get(LEFT_GUN_EMPTY_KEY)
    obj = weapon.get("cs2_pair_left") or (bpy.data.objects.get(name) if name else None)
    return obj if obj is not None and obj.get(LEFT_GUN_OF_KEY) else None


# Panels and button polls ask "which character is selected" on every redraw, and
# character_armatures() scans the constraints of every armature in the scene. Results are
# kept (by object name, never as object references: those die on undo) until the scene changes.
_armature_cache = {}


@bpy.app.handlers.persistent
def _forget_characters(*_args):
    _armature_cache.clear()


def cached_armatures(context, obj):
    """character_armatures() of the add-on, remembered until the next scene change."""
    if obj is None:
        return None, None
    key = obj.name_full
    hit = _armature_cache.get(key)
    if hit is not None:
        objs = bpy.data.objects
        rig, skel = (objs.get(n) if n else None for n in hit)
        if (rig is None) == (hit[0] is None) and (skel is None) == (hit[1] is None):
            return rig, skel
    rig, skel = pkg().character_armatures(context, obj)
    _armature_cache[key] = (rig.name_full if rig else None, skel.name_full if skel else None)
    return rig, skel


def find_character(context, obj=None):
    """(rig, skeleton) of the character `obj` belongs to; a held weapon counts as part of it."""
    obj = obj if obj is not None else context.active_object
    seen = set()
    while obj is not None and obj not in seen:
        seen.add(obj)
        weapon = weapon_root(obj)
        if weapon is None:
            break
        obj = weapon.parent
    if obj is None:
        return None, None
    rig, skeleton = cached_armatures(context, obj)
    if skeleton is None or 'pelvis' not in skeleton.data.bones:
        return None, None
    return rig, skeleton


def character_kind(rig, skeleton):
    if rig is not None and rig is not skeleton:
        return 'RIG'
    if skeleton is not None and 'hand_l_IK' in skeleton.data.bones:
        return 'BASIC'
    return 'PLAIN'


def held_weapons(skeleton):
    return [o for o in skeleton.children if o.get(WEAPON_KEY) and o.parent_type == 'BONE'] if skeleton else []


# ----------------------------------------------------------------------------------------------
# Game data access
# ----------------------------------------------------------------------------------------------

def game_vpk_path():
    from . import game_assets
    path = game_assets.data_archive()
    if not path:
        raise RuntimeError("CS2 not found. Set the game folder in the add-on preferences (…/game/csgo).")
    return path


def open_game():
    vpk = gd.game_vpk(game_vpk_path())
    return vpk, gd.skeleton(vpk, gd.CHARACTER_SKELETON)


def clip_stem(path):
    """Clip name for action names: 'reload_ak', 'pb_stand_alert'."""
    name = os.path.basename(path.replace(os.sep, '/'))
    name = name.split('.vnmclip')[0]
    return name[:-5] if name.lower().endswith('.cast') else name


def load_clip_pose(vpk, path):
    """ClipPose of a CS2 clip, or the Black Ops 2 stand-in for a .cast file."""
    if path.lower().endswith(".cast"):
        from . import cod_anim
        return cod_anim.CodClipPose(path)
    return ClipPose(vpk, path)


def all_library_entries(vpk):
    """CS2 clips, then the Black Ops 2 ones (folder from the preferences)."""
    from . import cod_anim
    entries = gd.library_entries(vpk) if vpk is not None else []
    folder = bpy.path.abspath(getattr(prefs(), "cod_anims_path", "") or "")
    cache = os.path.join(bpy.utils.user_resource('CONFIG'), "cs2_asset_manager_v3", "bo2_clips.json")
    try:
        entries = entries + cod_anim.library_entries(folder, cache)
    except Exception as exc:  # noqa: BLE001 - the CS2 library still works
        print("Black Ops 2 animations:", exc)
    folder = bpy.path.abspath(getattr(prefs(), "mw2_anims_path", "") or "")
    cache = os.path.join(bpy.utils.user_resource('CONFIG'), "cs2_asset_manager_v3", "mw2_clips.json")
    try:
        entries = entries + cod_anim.library_entries(folder, cache, mw2=True)
    except Exception as exc:  # noqa: BLE001
        print("Modern Warfare 2 animations:", exc)
    return entries


class ClipPose:
    """Model-space pose of every clip bone and frame, in the armature space of the agents."""

    def __init__(self, vpk, clip_path):
        self.path = clip_path
        self.clip = gd.load_clip(vpk, clip_path)
        sk = gd.skeleton(vpk, self.clip.skeleton or gd.CHARACTER_SKELETON)
        self.skel = sk
        self.mp, self.mr, self.lp, self.lr = gd.model_space(self.clip, sk)
        self.frames = self.mp.shape[0]
        self.cache = {}

    def source(self, bone, f):
        """Model-space frame of a clip bone; a fractional f blends the neighbouring frames."""
        i = self.skel.index.get(bone)
        if i is None:
            return None
        if isinstance(f, int) or float(f).is_integer():
            f = min(int(f), self.frames - 1)
            return src_matrix(self.mp[f, i], self.mr[f, i])
        f = min(max(float(f), 0.0), self.frames - 1.0)
        f0 = int(f)
        f1 = min(f0 + 1, self.frames - 1)
        w = f - f0
        q0, q1 = self.mr[f0, i], self.mr[f1, i]
        if np.dot(q0, q1) < 0:
            q1 = -q1
        q = q0 * (1 - w) + q1 * w
        return src_matrix(self.mp[f0, i] * (1 - w) + self.mp[f1, i] * w, q / np.linalg.norm(q))

    def local(self, bone, f):
        i = self.skel.index[bone]
        return local_matrix(self.lp[f, i], self.lr[f, i])


def agent_name_map(clip_skel, skeleton):
    """clip bone -> agent bone (same name, any case). root_motion is the game's movement
    track and stays on the agent's own root."""
    agent = {b.name.lower(): b.name for b in skeleton.data.bones}
    out = {}
    for name in clip_skel.bones:
        target = agent.get(name.lower())
        if target is not None and name != 'root_motion':
            out[name] = target
    return out


def pose_targets(cp, f, skeleton, corr, names):
    """Armature-space pose matrices for frame `f`: {agent bone: Matrix}, twist bones included."""
    if hasattr(cp, "agent_targets"):                 # Black Ops 2 clips retarget themselves
        return cp.agent_targets(f, skeleton, corr)
    out = {}
    src = {}
    for clip_name, bone in names.items():
        if bone in corr:
            s = cp.source(clip_name, f)
            src[bone] = s
            out[bone] = s @ corr[bone]
    add_twist(out, src, corr)
    return out


def add_twist(out, src, corr):
    """Spread the forearm, upper arm and thigh twist over the twist bones (fractions 1/3, 2/3)."""
    bind = agent_bind()
    x = Vector((1, 0, 0))
    for side in "lr":
        lower, hand = "arm_lower_" + side, "hand_" + side
        if lower in src and hand in src:
            rel = src[lower].to_quaternion().inverted() @ src[hand].to_quaternion()
            rest = bind[lower].to_quaternion().inverted() @ bind[hand].to_quaternion()
            theta = twist_angle(rel @ rest.inverted(), x)
            for template, k in LOWER_TWIST:
                put_twist(out, corr, bind, template.format(side), lower, src[lower], k * theta)
        for parent, bone_name, table in (("clavicle_" + side, "arm_upper_" + side, UPPER_TWIST),
                                         ("pelvis", "leg_upper_" + side, LEG_TWIST)):
            if parent in src and bone_name in src:
                rel = src[parent].to_quaternion().inverted() @ src[bone_name].to_quaternion()
                rest = bind[parent].to_quaternion().inverted() @ bind[bone_name].to_quaternion()
                theta = twist_angle(rest.inverted() @ rel, x)
                for template, k in table:
                    put_twist(out, corr, bind, template.format(side), bone_name, src[bone_name], (k - 1.0) * theta)


def put_twist(out, corr, bind, name, parent, parent_src, angle):
    if name not in corr or name not in bind:
        return
    rest_local = bind[parent].inverted() @ bind[name]
    out[name] = parent_src @ rest_local @ rotation_about_x(angle) @ corr[name]


def basis_from_pose(skeleton, poses, order=None):
    """matrix_basis of every bone that reproduces the armature-space `poses`; bones
    without a pose follow their parent."""
    final = {}
    basis = {}
    for bone in order or depth_order(skeleton):
        rest = bone.matrix_local
        if bone.parent is not None:
            ref = final[bone.parent.name] @ bone.parent.matrix_local.inverted() @ rest
        else:
            ref = rest
        pose = poses.get(bone.name)
        if pose is None:
            final[bone.name] = ref
        else:
            final[bone.name] = pose
            basis[bone.name] = ref.inverted() @ pose
    return basis


# ----------------------------------------------------------------------------------------------
# Actions
# ----------------------------------------------------------------------------------------------

def new_action(owner, name):
    action = bpy.data.actions.new(name)
    owner.animation_data_create()
    owner.animation_data.action = action
    slot = owner.animation_data.action_slot or action.slots.new(id_type='OBJECT', name=owner.name)
    owner.animation_data.action_slot = slot
    return action, anim_utils.action_ensure_channelbag_for_slot(action, slot)


def write_curve(channelbag, data_path, index, frames, values, group):
    fc = channelbag.fcurves.new(data_path, index=index, group_name=group)
    n = len(frames)
    fc.keyframe_points.add(n)
    co = np.empty(n * 2, dtype=np.float32)
    co[0::2] = frames
    co[1::2] = values
    fc.keyframe_points.foreach_set('co', co)
    fc.keyframe_points.foreach_set('interpolation', np.ones(n, dtype=np.int32))  # LINEAR
    fc.update()


def remove_action(owner):
    """Unassign the owner's action. Clips put on by the library are deleted when nothing
    else uses them (they are big); any other action is kept with a fake user."""
    ad = owner.animation_data
    if ad is None or ad.action is None:
        return
    action = ad.action
    ad.action = None
    if action.users == 0:
        if action.get(CLIP_KEY):
            bpy.data.actions.remove(action)
        else:
            action.use_fake_user = True


def library_action(owner):
    """The game clip the library put on `owner`, if that is what plays now."""
    ad = owner.animation_data if owner is not None else None
    action = ad.action if ad is not None else None
    return action if action is not None and action.get(CLIP_KEY) else None


def bake_clip_to_skeleton(context, cp, skeleton, start_frame, *, keep_euler=()):
    """Keyframe the clip on the skeleton; returns (action, last scene frame)."""
    corr = corrections(skeleton)
    names = agent_name_map(cp.skel, skeleton)
    order = depth_order(skeleton)
    fps = context.scene.render.fps / context.scene.render.fps_base
    step = fps / cp.clip.fps
    frames = np.array([start_frame + f * step for f in range(cp.frames)], dtype=np.float64)

    per_bone = {}
    for f in range(cp.frames):
        basis = basis_from_pose(skeleton, pose_targets(cp, f, skeleton, corr, names), order)
        for bone, m in basis.items():
            loc, rot, _ = m.decompose()
            per_bone.setdefault(bone, []).append((loc, rot))

    for pb in skeleton.pose.bones:
        pb.matrix_basis = Matrix.Identity(4)
    remove_action(skeleton)
    action, channelbag = new_action(skeleton, "CS2 " + clip_stem(cp.path))
    for bone, samples in per_bone.items():
        pb = skeleton.pose.bones[bone]
        if bone not in keep_euler:
            pb.rotation_mode = 'QUATERNION'
        group = bone
        quats = []
        prev = None
        for _loc, q in samples:
            if prev is not None and prev.dot(q) < 0:
                q = -q
            quats.append(q)
            prev = q
        path = f'pose.bones["{bpy.utils.escape_identifier(bone)}"]'
        for i in range(3):
            write_curve(channelbag, path + ".location", i, frames, [s[0][i] for s in samples], group)
        if bone in keep_euler:
            prev = pb.rotation_euler.copy()
            rotations = []
            for q in quats:
                prev = q.to_euler(pb.rotation_mode, prev)
                rotations.append(prev)
            for i in range(3):
                write_curve(channelbag, path + ".rotation_euler", i, frames, [r[i] for r in rotations], group)
        else:
            for i in range(4):
                write_curve(channelbag, path + ".rotation_quaternion", i, frames, [q[i] for q in quats], group)
    action[CLIP_KEY] = cp.path
    return action, int(math.ceil(frames[-1]))


# ----------------------------------------------------------------------------------------------
# Baking a clip onto the IK RIG (editable, sparse keys)
# ----------------------------------------------------------------------------------------------

RIG_KEYS_LOC = ("Body_CTRL", "L_Hand_CTRL_IK", "R_Hand_CTRL_IK", "L_FOOT_CTRL", "R_FOOT_CTRL",
                "L_ARM_PoleVector", "R_ARM_PoleVector", "L_LEG_PoleVector", "R_LEG_PoleVector")
RIG_KEYS_ROT = ("Hips_CTRL", "Spine_1", "Spine_3", "Neck", "HEAD", "L_Clavicle", "R_Clavicle",
                "L_Hand_CTRL_IK", "R_Hand_CTRL_IK", "L_FOOT_CTRL", "R_FOOT_CTRL", "L_Ball", "R_Ball",
                "L_Shoulder_FK", "L_Elbow_FK", "L_Hand_FK", "R_Shoulder_FK", "R_Elbow_FK", "R_Hand_FK") + tuple(
    f"{s}_FINGER_{f}_{lv}" for s in "LR" for f in ("Index", "Middle", "Ring", "Pink") for lv in ("META", "0", "1", "2")) + tuple(
    f"{s}_FINGER_Thumb_{lv}" for s in "LR" for lv in ("0", "1", "2"))
TOL_LOC = 0.0004                 # rig units (the rig is scaled x2.54): ~1 mm
TOL_POLE = 0.002                 # a pole only turns the elbow/knee plane: 5 mm is far below a degree
TOL_ROT = math.radians(0.25)
# Typical orientation (Euler XYZ, degrees) of the controls that turn far from their rest, averaged
# over 70 baked CS2 and BO2 clips. Every clip writes its rotations in the Euler branch nearest
# to it, so the same pose gets the same numbers in every clip and the NLA can blend them
# (records 23.10: hands keyed -164 in one clip, +154 / -324 in others; the blend spun the
# hand the long way round in 248 of 400 clip pairs). Other controls: nearest to rest.
REF_EULER = {
    "L_Hand_CTRL_IK": (94, 21, -15), "R_Hand_CTRL_IK": (86, -2, 12),
    "L_FOOT_CTRL": (-20, 2, -15), "R_FOOT_CTRL": (-49, -6, -40),
    "L_Clavicle": (34, -11, 6), "R_Clavicle": (31, 19, -12),
    "Body_CTRL": (6, -31, 2), "Spine_1": (3, -1, 21), "HEAD": (-11, 9, 19), "R_Ball": (19, 2, 2),
}


def reference_rotation(control, mode):
    ref = REF_EULER.get(control, (0.0, 0.0, 0.0))
    return Euler([math.radians(v) for v in ref], mode if mode not in ('QUATERNION', 'AXIS_ANGLE') else 'XYZ')


def _rdp(x, y, tol):
    """Indices of a polyline simplification (Ramer-Douglas-Peucker) of y(x)."""
    keep = {0, len(x) - 1}
    stack = [(0, len(x) - 1)]
    while stack:
        a, b = stack.pop()
        if b - a < 2:
            continue
        t = (x[a + 1:b] - x[a]) / (x[b] - x[a])
        err = np.abs(y[a + 1:b] - (y[a] + (y[b] - y[a]) * t))
        i = int(np.argmax(err))
        if err[i] > tol:
            m = a + 1 + i
            keep.add(m)
            stack += [(a, m), (m, b)]
    return sorted(keep)


def _hermite_fit(x, y, knots, dy=None):
    """Least-squares values and slopes at the knots of a cubic Hermite spline. Every sample
    touches the 4 unknowns of its segment, so the normal equations are built per sample.
    The slopes lean very lightly on the sampled slope so short segments stay well defined."""
    xs = x[knots]
    k = len(knots)
    seg = np.clip(np.searchsorted(xs, x, side='right') - 1, 0, k - 2)
    h = xs[seg + 1] - xs[seg]
    t = (x - xs[seg]) / h
    t2, t3 = t * t, t * t * t
    basis = np.empty((len(x), 4))
    basis[:, 0] = 2 * t3 - 3 * t2 + 1
    basis[:, 1] = (t3 - 2 * t2 + t) * h
    basis[:, 2] = -2 * t3 + 3 * t2
    basis[:, 3] = (t3 - t2) * h
    idx = 2 * seg[:, None] + np.arange(4)
    flat = (idx[:, :, None] * (2 * k) + idx[:, None, :]).ravel()
    ata = np.bincount(flat, (basis[:, :, None] * basis[:, None, :]).ravel(), minlength=4 * k * k).reshape(2 * k, 2 * k)
    atb = np.bincount(idx.ravel(), (basis * y[:, None]).ravel(), minlength=2 * k)
    w2 = (1e-3 * (x[-1] - x[0]) / k) ** 2
    odd = 2 * np.arange(k) + 1
    ata[odd, odd] += w2
    atb[odd] += w2 * (np.gradient(y, x) if dy is None else dy)[knots]
    sol = np.linalg.solve(ata, atb)
    return sol[0::2], sol[1::2], (basis * sol[idx]).sum(axis=1), seg


def fit_sparse(x, y, tol):
    """Fewest knots (values + slopes) whose Hermite spline stays within tol of every sample."""
    if np.ptp(y) <= tol or len(x) < 3:
        return [0], np.array([y.mean() if np.ptp(y) <= tol else y[0]]), np.zeros(1)
    knots = _rdp(x, y, tol * 3.0)
    dy = np.gradient(y, x)
    for _ in range(40):
        vals, slopes, ev, seg = _hermite_fit(x, y, knots, dy)
        err = np.abs(ev - y)
        if err.max() <= tol:
            break
        add = set()
        for s in np.unique(seg[err > tol]):
            idx = np.nonzero(seg == s)[0]
            m = idx[int(np.argmax(err[idx]))]
            if m in knots:          # worst sample on a knot: split the larger neighbour gap
                m = idx[len(idx) // 2]
            add.add(int(m))
        add -= set(knots)
        if not add:
            break
        knots = sorted(set(knots) | add)
    # drop knots the spline does not need (keep the ends)
    i = 1
    while i < len(knots) - 1:
        trial = knots[:i] + knots[i + 1:]
        tv, ts, tev, _ = _hermite_fit(x, y, trial, dy)
        if np.abs(tev - y).max() <= tol:
            knots, vals, slopes = trial, tv, ts
        else:
            i += 1
    vals, slopes, _ev, _seg = _hermite_fit(x, y, knots, dy)
    return knots, vals, slopes


def write_sparse_curve(channelbag, data_path, index, frames, values, group, tol):
    """F-curve with as few Bezier keys as reproduce the samples within `tol`. Keys get aligned
    handles a third of the way to their neighbours, so each segment is the fitted cubic."""
    x = np.asarray(frames, dtype=np.float64)
    y = np.asarray(values, dtype=np.float64)
    knots, vals, slopes = fit_sparse(x, y, tol)
    xs = x[knots]
    k = len(knots)
    fc = channelbag.fcurves.new(data_path, index=index, group_name=group)
    fc.keyframe_points.add(k)
    co = np.empty(2 * k, dtype=np.float32)
    co[0::2], co[1::2] = xs, vals
    fc.keyframe_points.foreach_set('co', co)
    if k == 1:
        fc.keyframe_points[0].interpolation = 'BEZIER'
        fc.update()
        return 1
    gap = np.diff(xs)
    left = np.concatenate([[gap[0]], gap]) / 3.0
    right = np.concatenate([gap, [gap[-1]]]) / 3.0
    hl = np.empty(2 * k, dtype=np.float32)
    hr = np.empty(2 * k, dtype=np.float32)
    hl[0::2], hl[1::2] = xs - left, vals - slopes * left
    hr[0::2], hr[1::2] = xs + right, vals + slopes * right
    for kp in fc.keyframe_points:
        kp.interpolation = 'BEZIER'
        kp.handle_left_type = kp.handle_right_type = 'ALIGNED'
    fc.keyframe_points.foreach_set('handle_left', hl)
    fc.keyframe_points.foreach_set('handle_right', hr)
    fc.update()
    return k


def save_rig_pose(rig):
    """Remember the user's rig pose (and own action) before the first clip is baked on it,
    so Remove Animation gives it back like the skeleton preview did."""
    if library_action(rig) is not None or rig.get(RIG_POSE_KEY):
        return
    pose = {pb.name: [v for row in pb.matrix_basis for v in row] for pb in rig.pose.bones
            if pb.name != "Master_CTRL" and pb.matrix_basis != Matrix.Identity(4)}
    ad = rig.animation_data
    own = ad.action.name if ad is not None and ad.action is not None else ""
    rig[RIG_POSE_KEY] = json.dumps({"pose": pose, "action": own})


def restore_rig_pose(rig):
    remove_action(rig)
    raw = rig.get(RIG_POSE_KEY)
    saved = json.loads(raw) if raw else {"pose": {}, "action": ""}
    reset_rig_controls(rig)
    for name, m in saved["pose"].items():
        pb = rig.pose.bones.get(name)
        if pb is not None:
            pb.matrix_basis = Matrix([m[0:4], m[4:8], m[8:12], m[12:16]])
    own = bpy.data.actions.get(saved["action"]) if saved["action"] else None
    if own is not None:
        rig.animation_data_create().action = own
    if RIG_POSE_KEY in rig:
        del rig[RIG_POSE_KEY]


def reset_rig_controls(rig):
    for pb in rig.pose.bones:
        if pb.name != "Master_CTRL":
            pb.matrix_basis = Matrix.Identity(4)


RIG_LIMBS = (("L_ARM_PoleVector", "arm_upper_l", "arm_lower_l", "hand_l"),
             ("R_ARM_PoleVector", "arm_upper_r", "arm_lower_r", "hand_r"),
             ("L_LEG_PoleVector", "leg_upper_l", "leg_lower_l", "ankle_l"),
             ("R_LEG_PoleVector", "leg_upper_r", "leg_lower_r", "ankle_r"))


def clip_pole_setup(context, cp, rig, skeleton, n, fps, corr, names, cache=None):
    """Per limb over the clip: the bend direction in the root bone's frame (weighted by how
    bent the limb is) and the pole angle, searched on the frame where the limb bends most -
    on a straight limb the search has nothing to go by."""
    sums = {limb[0]: Vector() for limb in RIG_LIMBS}
    best = {limb[0]: (0.0, 0) for limb in RIG_LIMBS}
    for k in range(0, n, 2):
        targets = pose_targets(cp, k * cp.clip.fps / fps, skeleton, corr, names)
        if cache is not None:
            cache[k] = targets
        for control, root, mid, tip in RIG_LIMBS:
            if not all(b in targets for b in (root, mid, tip)):
                continue
            a, b, c = (targets[x].translation for x in (root, mid, tip))
            axis = c - a
            if axis.length < 1e-9:
                continue
            axis.normalize()
            off = (b - a) - axis * (b - a).dot(axis)
            sums[control] += targets[root].to_3x3().normalized().inverted() @ off
            if off.length > best[control][0]:
                best[control] = (off.length, k)
    bend_dirs = {c: v.normalized() for c, v in sums.items() if v.length > 1e-6}
    pole_angles = {}
    for k in sorted({k for size, k in best.values() if size > 0}):
        targets = pose_targets(cp, k * cp.clip.fps / fps, skeleton, corr, names)
        found = {}
        snap_rig(context, rig, skeleton, targets, iterations=3, pole_angles=found, bend_dirs=bend_dirs)
        for control, (size, kk) in best.items():
            if kk == k and control in found:
                pole_angles[control] = found[control]
    reset_rig_controls(rig)
    return pole_angles, bend_dirs


def sample_clip_on_rig(context, cp, rig, skeleton):
    """Snap the IK RIG to the clip on every scene frame. Returns {control: [matrix_basis]}."""
    scene = context.scene
    fps = scene.render.fps / scene.render.fps_base
    n = int(math.floor(cp.clip.duration * fps + 1e-6)) + 1 if cp.frames > 1 else 1
    corr = corrections(skeleton)
    names = agent_name_map(cp.skel, skeleton)
    ctrls = [c for c in dict.fromkeys(RIG_KEYS_LOC + RIG_KEYS_ROT) if c in rig.pose.bones]
    if in_preview(skeleton):
        end_preview(skeleton, keep_weapon_pose=False)
    save_rig_pose(rig)
    pause_weapon_follow(rig)
    remove_action(rig)
    reset_rig_controls(rig)
    # only the armatures are evaluated while baking (meshes off), much faster
    quiet = []
    for ob in context.view_layer.objects:
        if ob.type == 'MESH':
            for m in ob.modifiers:
                if m.type == 'ARMATURE' and m.object in (skeleton, rig) and m.show_viewport:
                    m.show_viewport = False
                    quiet.append(m)
    samples = {c: [] for c in ctrls}
    wm = context.window_manager
    wm.progress_begin(0, n)
    try:
        cache = {}
        pole_angles, bend_dirs = clip_pole_setup(context, cp, rig, skeleton, n, fps, corr, names, cache)
        fast = rig_fast_ok(rig) and all(limb[0] in pole_angles for limb in RIG_LIMBS if limb[0] in rig.pose.bones)
        context.view_layer.update()
        for k in range(n):
            targets = cache.pop(k, None) or pose_targets(cp, k * cp.clip.fps / fps, skeleton, corr, names)
            if fast:
                snap_rig_fast(context, rig, skeleton, targets, pole_angles, bend_dirs)
            else:
                snap_rig(context, rig, skeleton, targets, iterations=3, pole_angles=pole_angles, bend_dirs=bend_dirs)
            for c in ctrls:
                samples[c].append(rig.pose.bones[c].matrix_basis.copy())
            wm.progress_update(k)
    finally:
        for m in quiet:
            m.show_viewport = True
        wm.progress_end()
    # channels the action does not key must sit at rest, not at the last baked frame
    reset_rig_controls(rig)
    return samples


def write_rig_action(rig, name, samples, start):
    """Sparse Bezier keys for sampled control matrices. Returns (action, keys, samples)."""
    action, channelbag = new_action(rig, name)
    n = len(next(iter(samples.values())))
    frames = start + np.arange(n, dtype=np.float64)
    keys = total = 0
    for c, mats in samples.items():
        pb = rig.pose.bones[c]
        esc = bpy.utils.escape_identifier(c)
        # location: IK targets and poles always, the rest only when the solver moved them
        # (Spine_1 swings about the skeleton's spine_1, which is not its own head)
        locs = [m.translation for m in mats]
        if c in RIG_KEYS_LOC or max(v.length for v in locs) > TOL_LOC * 0.5:
            for i in range(3):
                keys += write_sparse_curve(channelbag, f'pose.bones["{esc}"].location', i, frames,
                                           [v[i] for v in locs], c, TOL_POLE if "PoleVector" in c else TOL_LOC)
                total += n
        if c not in RIG_KEYS_ROT and max(m.to_quaternion().angle for m in mats) <= TOL_ROT * 0.5:
            continue
        ref = reference_rotation(c, pb.rotation_mode)
        if pb.rotation_mode in ('QUATERNION', 'AXIS_ANGLE'):
            pb.rotation_mode = 'QUATERNION'
            rots, prev = [], ref.to_quaternion()       # first key in the reference's hemisphere
            for m in mats:
                q = m.to_quaternion()
                if prev.dot(q) < 0:
                    q.negate()
                rots.append(q)
                prev = q
            path, count, tol = f'pose.bones["{esc}"].rotation_quaternion', 4, TOL_ROT * 0.5
        else:
            # every frame in the branch nearest the reference, unless that jumps somewhere
            # (records 23.10: a finger ended a clip on 181/181/188 instead of 1/-1/8)
            rots = [m.to_euler(pb.rotation_mode, ref) for m in mats]
            if any(abs(a[i] - b[i]) > math.pi / 2 for a, b in zip(rots, rots[1:]) for i in range(3)):
                rots, prev = [], ref                   # a long turn: follow it from the reference
                for m in mats:
                    e = m.to_euler(pb.rotation_mode, prev)
                    rots.append(e)
                    prev = e
                # a clip that keeps turning drifts by whole turns: bring its middle back
                for i in range(3):
                    turns = round((sum(r[i] for r in rots) / len(rots) - ref[i]) / (2 * math.pi))
                    if turns:
                        for r in rots:
                            r[i] -= turns * 2 * math.pi
            path, count, tol = f'pose.bones["{esc}"].rotation_euler', 3, TOL_ROT
        for i in range(count):
            keys += write_sparse_curve(channelbag, path, i, frames, [r[i] for r in rots], c, tol)
            total += n
    return action, keys, total


# Controls whose rotations are keyed as quaternions. They turn far (hands, feet) or pitch past
# 90 degrees (the body on ladders, prone, deaths; a finger in the Bowie draw), where Euler XYZ
# winds x and z by a whole turn inside one clip - no choice of Euler numbers lets two such
# clips blend in the NLA (records 23.10).
QUAT_CONTROLS = tuple(c for c in dict.fromkeys(RIG_KEYS_LOC + RIG_KEYS_ROT) if "PoleVector" not in c)


def rig_actions(obj):
    """(action, slot) pairs an armature plays: its active action and its NLA strips."""
    ad = obj.animation_data
    if ad is None:
        return []
    out = [(ad.action, ad.action_slot)] if ad.action is not None else []
    for track in ad.nla_tracks:
        for strip in track.strips:
            if strip.action is not None:
                out.append((strip.action, strip.action_slot))
    return out


def euler_keys_to_quaternion(action, slot, bone, mode, static, resample):
    """Replace a bone's Euler rotation keys by quaternion keys. resample: every frame between
    the first and the last key, fitted sparse again (baked clips); else on the same frames."""
    cb = anim_utils.action_get_channelbag_for_slot(action, slot) if slot is not None else None
    if cb is None:
        return
    base = f'pose.bones["{bpy.utils.escape_identifier(bone)}"]'
    eul = {fc.array_index: fc for fc in cb.fcurves if fc.data_path == base + ".rotation_euler"}
    if not eul:
        return
    keyed = sorted({kp.co.x for fc in eul.values() for kp in fc.keyframe_points})
    if resample and len(keyed) > 1:
        frames = np.arange(math.floor(keyed[0]), math.ceil(keyed[-1]) + 1, 1.0)
    else:
        frames = np.array(keyed)
    first = next(iter(eul.values()))
    group = first.group.name if first.group is not None else bone
    quats, prev = [], reference_rotation(bone, mode).to_quaternion()
    for f in frames:
        q = Euler([eul[i].evaluate(f) if i in eul else static[i] for i in range(3)], mode).to_quaternion()
        if prev.dot(q) < 0:
            q.negate()
        quats.append(q)
        prev = q
    for fc in list(cb.fcurves):
        if fc.data_path in (base + ".rotation_euler", base + ".rotation_quaternion"):
            cb.fcurves.remove(fc)
    for i in range(4):
        values = [q[i] for q in quats]
        if resample:
            write_sparse_curve(cb, base + ".rotation_quaternion", i, frames, values, group, TOL_ROT * 0.5)
            continue
        fc = cb.fcurves.new(base + ".rotation_quaternion", index=i, group_name=group)
        fc.keyframe_points.add(len(frames))
        for kp, f, v in zip(fc.keyframe_points, frames, values):
            kp.co = (f, v)
            kp.interpolation = 'BEZIER'
            kp.handle_left_type = kp.handle_right_type = 'AUTO_CLAMPED'
        fc.update()


def ensure_quaternion_controls(rig):
    """Switch the rig's QUAT_CONTROLS to quaternion rotation, keys of every action it plays
    included - and of the other armatures playing those actions (duplicated characters)."""
    if not any(c in rig.pose.bones and rig.pose.bones[c].rotation_mode != 'QUATERNION' for c in QUAT_CONTROLS):
        return
    actions = {a for a, _s in rig_actions(rig)}
    rigs = [rig] + [o for o in bpy.data.objects if o.type == 'ARMATURE' and o is not rig
                    and any(a in actions for a, _s in rig_actions(o))]
    done = set()
    for r in rigs:
        todo = [r.pose.bones[c] for c in QUAT_CONTROLS
                if c in r.pose.bones and r.pose.bones[c].rotation_mode not in ('QUATERNION', 'AXIS_ANGLE')]
        for action, slot in rig_actions(r):
            key = (action.name, slot.handle if slot is not None else -1)
            if key in done:
                continue
            done.add(key)
            for pb in todo:
                euler_keys_to_quaternion(action, slot, pb.name, pb.rotation_mode, tuple(pb.rotation_euler),
                                         resample=bool(action.get(CLIP_KEY)))
        for pb in todo:
            pb.rotation_mode = 'QUATERNION'          # converts the current pose value too


def bake_clip_to_rig(context, cp, rig, skeleton, start, *, keep_euler=None):
    """Put the clip on the IK RIG controls, sampled on every scene frame and stored as sparse
    keys. Returns (action, last frame, samples, keys)."""
    if keep_euler is None:
        ensure_quaternion_controls(rig)
    else:
        for name in QUAT_CONTROLS:
            if name in rig.pose.bones and name not in keep_euler:
                rig.pose.bones[name].rotation_mode = 'QUATERNION'
    samples = sample_clip_on_rig(context, cp, rig, skeleton)
    action, keys, total = write_rig_action(rig, "CS2 " + clip_stem(cp.path), samples, start)
    action[CLIP_KEY] = cp.path
    n = len(next(iter(samples.values())))
    return action, start + n - 1, total, keys


def character_action(rig, skeleton):
    """The library clip on this character: on the IK RIG when it was baked there."""
    if rig is not None and rig is not skeleton:
        act = library_action(rig)
        if act is not None:
            return act
    return library_action(skeleton)


# ----------------------------------------------------------------------------------------------
# Preview on rigged characters (the clip plays on the deforming skeleton)
# ----------------------------------------------------------------------------------------------

def grip_constraint_names():
    return ("CS2 Grip IK", "CS2 Grip Rotation")


def mute_skeleton_constraints(skeleton, rig):
    """Mute what drives the skeleton (IK RIG copies, Basic IK, weapon grip) so the clip shows."""
    if skeleton.get(PREVIEW_MUTED_KEY):
        return
    muted = []
    for pb in skeleton.pose.bones:
        for c in pb.constraints:
            target = getattr(c, "target", None)
            drives = (target is not None and (target is rig or target is skeleton)) or c.name in grip_constraint_names()
            if drives and not c.mute:
                c.mute = True
                muted.append([pb.name, c.name])
    skeleton[PREVIEW_MUTED_KEY] = json.dumps(muted)


def unmute_skeleton_constraints(skeleton):
    raw = skeleton.get(PREVIEW_MUTED_KEY)
    if not raw:
        return
    for bone, name in json.loads(raw):
        pb = skeleton.pose.bones.get(bone)
        c = pb.constraints.get(name) if pb else None
        if c is not None:
            c.mute = False
    del skeleton[PREVIEW_MUTED_KEY]


def in_preview(skeleton):
    return skeleton is not None and bool(skeleton.get(PREVIEW_ACTION_KEY))


def end_preview(skeleton, keep_weapon_pose):
    rig, _sk = find_character(bpy.context, skeleton)
    kept = {w.name: current_weapon_offset(w) for w in held_weapons(skeleton)} if keep_weapon_pose else {}
    remove_action(skeleton)
    for pb in skeleton.pose.bones:
        pb.matrix_basis = Matrix.Identity(4)
    for weapon in held_weapons(skeleton):
        stop_weapon_animation(weapon, keep_weapon_pose)
        settle_weapon_offset(weapon, rig, skeleton, kept.get(weapon.name))
    unmute_skeleton_constraints(skeleton)
    if PREVIEW_ACTION_KEY in skeleton:
        del skeleton[PREVIEW_ACTION_KEY]


# ----------------------------------------------------------------------------------------------
# Posing the IK RIG from target bone matrices
# ----------------------------------------------------------------------------------------------

def set_control(rig, pb, desired_pose, evaluated_basis=None):
    """Give a rig bone the final armature-space matrix `desired_pose`, whatever constraint
    multiplies it from the left (Child Of, space switches). pb.matrix must be evaluated with
    the current basis, or `evaluated_basis` is the basis it was evaluated with."""
    basis = pb.matrix_basis if evaluated_basis is None else evaluated_basis
    basis_pose = rig.convert_space(pose_bone=pb, matrix=basis, from_space='LOCAL', to_space='POSE')
    current = pb.matrix
    new_pose = basis_pose @ current.inverted() @ desired_pose
    pb.matrix_basis = rig.convert_space(pose_bone=pb, matrix=new_pose, from_space='POSE', to_space='LOCAL')


def snap_step(context, rig, skeleton, targets, step, update=True):
    """Move rig controls so the skeleton bones they drive reach their targets.

    step: [(control, skeleton bone, 'rot' | 'loc' | 'full')]. Measured on the skeleton,
    applied to the control as a world-space correction."""
    if update:
        context.view_layer.update()
    # without an update, read what is evaluated now: evaluated_depsgraph_get() would evaluate
    dg = context.evaluated_depsgraph_get() if update else context.view_layer.depsgraph
    se = skeleton.evaluated_get(dg)
    sw = se.matrix_world
    rw = rig.matrix_world
    rwi = rw.inverted()
    for control, bone, mode in step:
        pb = rig.pose.bones.get(control)
        if pb is None or bone not in targets or bone not in se.pose.bones:
            continue
        cur = sw @ se.pose.bones[bone].matrix
        tgt = sw @ targets[bone]
        wc = rw @ pb.matrix
        if mode == 'loc':
            wn = Matrix.Translation(tgt.translation - cur.translation) @ wc
        else:
            delta = without_scale(tgt) @ without_scale(cur).inverted()
            if mode == 'rot':
                head = wc.translation
                wn = Matrix.Translation(head) @ delta.to_3x3().normalized().to_4x4() @ Matrix.Translation(-head) @ wc
            else:
                wn = delta @ wc
        set_control(rig, pb, rwi @ wn)


def solve_poles(context, owner, skeleton, targets, limbs, coarse=12, refine=8, known=None, bend_dirs=None):
    """Turn IK pole controls around the root-tip axis until the elbows/knees of the
    skeleton land where the targets have them. The pole angle of each IK constraint is
    unknown here (Basic IK uses 123 degrees), so the angle is searched, all limbs at once.

    limbs: [(pole control, root bone, mid bone, tip bone)]
    known: {pole control: angle} found before; those poles are placed without a search,
    and the dict gets the angles of the searched ones.
    bend_dirs: {pole control: bend direction in the root bone's frame}. A straight limb has no
    bend plane, so its pole would stay anywhere (records 17.10: arms rolled 21 degrees on
    straight-arm frames); the elbow/knee is a hinge, so the root bone tells the plane."""
    context.view_layer.update()
    sw = skeleton.evaluated_get(context.evaluated_depsgraph_get()).matrix_world
    ow = owner.matrix_world
    jobs = pole_jobs(owner, sw, targets, limbs, bend_dirs)
    if not jobs:
        return
    known = {} if known is None else known
    fixed = [job for job in jobs if job["pb"].name in known]
    for job in fixed:
        job["best"] = (0.0, known[job["pb"].name])
    jobs_all = jobs
    jobs = [job for job in jobs if job["pb"].name not in known]

    def place(angles):
        for job, ang in zip(jobs, angles):
            place_pole(owner, job, ang)
        context.view_layer.update()
        se = skeleton.evaluated_get(context.evaluated_depsgraph_get())
        for job, ang in zip(jobs, angles):
            err = (se.matrix_world @ se.pose.bones[job["mid"]].matrix.translation - job["goal"]).length
            if err < job["best"][0]:
                job["best"] = (err, ang)

    if jobs:
        for k in range(coarse):
            place([2 * math.pi * k / coarse] * len(jobs))
        step = 2 * math.pi / coarse
        for _ in range(refine):
            step *= 0.5
            for sign in (-1, 1):
                place([job["best"][1] + sign * step for job in jobs])
    jobs = jobs_all
    place([job["best"][1] for job in jobs])
    for job in jobs:
        known[job["pb"].name] = job["best"][1]
    return known


def pole_jobs(owner, sw, targets, limbs, bend_dirs=None):
    """Where each pole may go: a circle around the root-tip axis of the limb targets."""
    jobs = []
    for control, root, mid, tip in limbs:
        pb = owner.pose.bones.get(control)
        if pb is None or not all(n in targets for n in (root, mid, tip)):
            continue
        a, b, c = (sw @ targets[n].translation for n in (root, mid, tip))
        axis = c - a
        if axis.length < 1e-9:
            continue
        axis.normalize()
        center = a + axis * (b - a).dot(axis)
        u = b - center
        if bend_dirs and control in bend_dirs:
            ub = sw.to_3x3() @ (targets[root].to_3x3().normalized() @ bend_dirs[control])
            ub -= axis * ub.dot(axis)
            if ub.length > 1e-9:
                # elbow position where the limb is bent, root bone where it is (almost) straight
                bend = (b - a).angle(c - b, 0.0)
                w = min(max((bend - math.radians(5)) / math.radians(20), 0.0), 1.0)
                w = w * w * (3 - 2 * w)
                u = (u.normalized() if u.length > 1e-9 else ub.normalized()) * w + ub.normalized() * (1 - w)
        if u.length < 1e-9:
            continue  # straight limb, any pole works
        u.normalize()
        v = axis.cross(u)
        radius = ((b - a).length + (c - b).length) * 1.5
        jobs.append({"pb": pb, "mid": mid, "goal": b, "center": center, "u": u, "v": v, "r": radius, "best": (1e30, 0.0)})
    return jobs


def place_pole(owner, job, angle):
    ow = owner.matrix_world
    pos = job["center"] + (job["u"] * math.cos(angle) + job["v"] * math.sin(angle)) * job["r"]
    wc = ow @ job["pb"].matrix
    set_control(owner, job["pb"], ow.inverted() @ (Matrix.Translation(pos - wc.translation) @ wc))


def arm_uses_ik(rig, side):
    value = rig.get(f"{side}_ARM_IK_SWITCH")
    return value is None or value >= 0.5


def finger_steps(sides):
    steps = []
    for level in ("META", "0", "1", "2"):
        step = []
        for side in sides:
            for finger, rig_name in (("index", "Index"), ("middle", "Middle"), ("ring", "Ring"), ("pinky", "Pink")):
                step.append((f"{side.upper()}_FINGER_{rig_name}_{level}", f"finger_{finger}_{level.lower()}_{side}", 'rot'))
            if level != "META":
                thumb = {"0": "0", "1": "1", "2": "2"}[level]
                step.append((f"{side.upper()}_FINGER_Thumb_{thumb}", f"finger_thumb_{thumb}_{side}", 'rot'))
        steps.append(step)
    return steps


def align_spine(context, rig, skeleton, targets, control, base, end):
    """Swing `control` about the skeleton's `base` bone so that `end` gets its target place.
    The skeleton's spine_2 is not driven by the rig, so spine_1 takes up its bend."""
    pb = rig.pose.bones.get(control)
    if pb is None or base not in targets or end not in targets:
        return
    context.view_layer.update()
    se = skeleton.evaluated_get(context.evaluated_depsgraph_get())
    sw = se.matrix_world
    pivot = sw @ se.pose.bones[base].matrix.translation
    cur = sw @ se.pose.bones[end].matrix.translation - pivot
    tgt = sw @ targets[end].translation - pivot
    if cur.length < 1e-9 or tgt.length < 1e-9:
        return
    swing = cur.rotation_difference(tgt).to_matrix().to_4x4()
    wc = rig.matrix_world @ pb.matrix
    wn = Matrix.Translation(pivot) @ swing @ Matrix.Translation(-pivot) @ wc
    set_control(rig, pb, rig.matrix_world.inverted() @ wn)


def rest_tip_offset(rig, skeleton, control, bone):
    """World-space offset control -> skeleton bone with the rig in rest pose (where every
    IK control sits on its bone). Constant, so a control can be placed for a bone target
    in one go, reachable or not."""
    rw = rig.matrix_world
    skel_rest = skeleton.matrix_world
    master = rig.pose.bones.get("Master_CTRL")
    if master is not None and skeleton.parent is rig and skeleton.parent_type == 'BONE' and skeleton.parent_bone == "Master_CTRL":
        moved = rw @ master.matrix @ master.bone.matrix_local.inverted() @ rw.inverted()
        skel_rest = moved.inverted() @ skel_rest
    ctrl_rest = rw @ rig.data.bones[control].matrix_local
    bone_rest = skel_rest @ skeleton.data.bones[bone].matrix_local
    return ctrl_rest.inverted() @ bone_rest


def tip_errors(context, skeleton, targets, tips):
    context.view_layer.update()
    se = skeleton.evaluated_get(context.evaluated_depsgraph_get())
    return {bone: (se.pose.bones[bone].matrix.translation - targets[bone].translation).length for _c, bone, _m in tips}


def snap_tips(context, rig, skeleton, targets, tips, iterations=4):
    """IK hands and feet. The first pass puts each control where its bone has to be (rest
    offset), further passes refine only while that helps: for a target the limb cannot reach
    a correction loop would push the control further away on every pass."""
    tips = [t for t in tips if t[1] in targets and rig.pose.bones.get(t[0]) is not None]
    if not tips:
        return
    sw = skeleton.matrix_world
    for control, bone, _mode in tips:
        pb = rig.pose.bones[control]
        want = sw @ targets[bone] @ rest_tip_offset(rig, skeleton, control, bone).inverted()
        set_control(rig, pb, rig.matrix_world.inverted() @ want)
    err = tip_errors(context, skeleton, targets, tips)
    active = [t for t in tips if err[t[1]] > 0.02]
    for _ in range(iterations - 1):
        if not active:
            break
        saved = {t[0]: rig.pose.bones[t[0]].matrix_basis.copy() for t in active}
        snap_step(context, rig, skeleton, targets, active)
        new = tip_errors(context, skeleton, targets, active)
        still = []
        for t in active:
            if new[t[1]] > err[t[1]] * 0.7:      # out of reach: keep the control on the target
                rig.pose.bones[t[0]].matrix_basis = saved[t[0]]
            else:
                err[t[1]] = new[t[1]]
                if new[t[1]] > 0.02:
                    still.append(t)
        active = still
    context.view_layer.update()


def snap_chain(context, rig, skeleton, targets, steps, moved=None):
    """snap_step over a whole control hierarchy with one evaluation. Steps come parents
    first; what a control's ancestors were turned by in this call is predicted for its
    skeleton bone (it moves with them rigidly), so no depsgraph update is needed in between.
    `moved` collects (world change, evaluated basis) of every control set, for the steps
    that follow. Reads the evaluated state without evaluating (context.evaluated_depsgraph_get()
    would evaluate the controls set so far and the prediction would count them twice)."""
    se = skeleton.evaluated_get(context.view_layer.depsgraph)
    sw = se.matrix_world
    rw = rig.matrix_world
    rwi = rw.inverted()
    moved = {} if moved is None else moved
    for control, bone, mode in steps:
        pb = rig.pose.bones.get(control)
        if pb is None or bone not in targets or bone not in se.pose.bones:
            continue
        acc = ancestor_change(pb, moved)
        cur = acc @ sw @ se.pose.bones[bone].matrix
        tgt = sw @ targets[bone]
        evaluated = rw @ pb.matrix
        wc = acc @ evaluated
        if mode == 'loc':
            wn = Matrix.Translation(tgt.translation - cur.translation) @ wc
        else:
            delta = without_scale(tgt) @ without_scale(cur).inverted()
            if mode == 'rot':
                head = wc.translation
                wn = Matrix.Translation(head) @ delta.to_3x3().normalized().to_4x4() @ Matrix.Translation(-head) @ wc
            else:
                wn = delta @ wc
        # set_control measures against the evaluated parent, which has not taken acc yet
        basis = moved[control][1] if control in moved else pb.matrix_basis.copy()
        set_control(rig, pb, rwi @ acc.inverted() @ wn, basis)
        moved[control] = (wn @ evaluated.inverted(), basis)
    return moved


def ancestor_change(pb, moved):
    p = pb.parent
    while p is not None:
        if p.name in moved:
            return moved[p.name][0]
        p = p.parent
    return Matrix.Identity(4)


def align_spine_predicted(context, rig, skeleton, targets, moved, control="Spine_1", base="spine_1", end="spine_3"):
    """align_spine on the predicted state of snap_chain."""
    pb = rig.pose.bones.get(control)
    if pb is None or control not in moved or base not in targets or end not in targets:
        return
    rw = rig.matrix_world
    own, basis = moved[control]
    se = skeleton.evaluated_get(context.view_layer.depsgraph)
    sw = se.matrix_world
    pivot = own @ (sw @ se.pose.bones[base].matrix.translation)
    cur = own @ (sw @ se.pose.bones[end].matrix.translation) - pivot
    tgt = sw @ targets[end].translation - pivot
    if cur.length < 1e-9 or tgt.length < 1e-9:
        return
    swing = cur.rotation_difference(tgt).to_matrix().to_4x4()
    evaluated = rw @ pb.matrix
    wn = Matrix.Translation(pivot) @ swing @ Matrix.Translation(-pivot) @ own @ evaluated
    acc = ancestor_change(pb, moved)
    set_control(rig, pb, rw.inverted() @ acc.inverted() @ wn, basis)    # set twice before an update
    moved[control] = (wn @ evaluated.inverted(), basis)


def rig_fast_ok(rig):
    return all(arm_uses_ik(rig, s) for s in "LR") and all(
        n in rig.pose.bones for n in ("Body_CTRL", "Spine_1", "Spine_3", "Hips_CTRL"))


def snap_rig_fast(context, rig, skeleton, targets, pole_angles, bend_dirs=None):
    """snap_rig for baking clips: two depsgraph updates per frame instead of ~17. The rig
    must be evaluated on entry (the previous frame leaves it so, apart from fingers and
    balls, which nothing here reads before they are evaluated again).
    Pole angles must be known (clip_pole_setup)."""
    for name in ("Spine_2", "Hips_CTRL"):
        if name in rig.pose.bones:
            rig.pose.bones[name].matrix_basis = Matrix.Identity(4)
    # body: Body_CTRL takes the whole pelvis motion (it carries Spine_1), the spine swings
    # so spine_3 lands, then the chest chain - all on one evaluation
    moved = snap_chain(context, rig, skeleton, targets, [("Body_CTRL", "pelvis", 'full'), ("Spine_1", "spine_1", 'rot')])
    align_spine_predicted(context, rig, skeleton, targets, moved)
    snap_chain(context, rig, skeleton, targets, [("Spine_3", "spine_3", 'rot'), ("Neck", "neck_0", 'rot'),
                                                 ("L_Clavicle", "clavicle_l", 'rot'), ("R_Clavicle", "clavicle_r", 'rot')], moved)
    context.view_layer.update()
    # limbs: IK tips by their rest offsets, poles at the known angles, the head (its group
    # follows the neck through a constraint, so it waits for this evaluation)
    tips = [(f"{s}_Hand_CTRL_IK", f"hand_{s.lower()}", 'full') for s in "LR"] + \
           [(f"{s}_FOOT_CTRL", f"ankle_{s.lower()}", 'full') for s in "LR"]
    tips = [tp for tp in tips if tp[1] in targets and tp[0] in rig.pose.bones]
    sw = skeleton.matrix_world
    for control, bone, _mode in tips:
        want = sw @ targets[bone] @ rest_tip_offset(rig, skeleton, control, bone).inverted()
        set_control(rig, rig.pose.bones[control], rig.matrix_world.inverted() @ want)
    jobs = pole_jobs(rig, skeleton.evaluated_get(context.view_layer.depsgraph).matrix_world, targets, RIG_LIMBS, bend_dirs)
    for job in jobs:
        if job["pb"].name in pole_angles:
            place_pole(rig, job, pole_angles[job["pb"].name])
    snap_step(context, rig, skeleton, targets, [("HEAD", "head_0", 'rot')], update=False)
    err = tip_errors(context, skeleton, targets, tips)          # evaluates
    active = [tp for tp in tips if err[tp[1]] > 0.02]
    for _ in range(2):
        if not active:
            break
        saved = {tp[0]: rig.pose.bones[tp[0]].matrix_basis.copy() for tp in active}
        snap_step(context, rig, skeleton, targets, active, update=False)
        new = tip_errors(context, skeleton, targets, active)
        still = []
        for tp in active:
            if new[tp[1]] > err[tp[1]] * 0.7:      # out of reach: keep the control on the target
                rig.pose.bones[tp[0]].matrix_basis = saved[tp[0]]
            else:
                err[tp[1]] = new[tp[1]]
                if new[tp[1]] > 0.02:
                    still.append(tp)
        active = still
    # balls and fingers hang off evaluated feet/hands: one chain pass
    steps = [("L_Ball", "ball_l", 'rot'), ("R_Ball", "ball_r", 'rot')]
    for step in finger_steps("lr"):
        steps += step
    snap_chain(context, rig, skeleton, targets, steps)


def snap_rig(context, rig, skeleton, targets, body=True, arms="lr", fingers="lr", iterations=4, pole_angles=None,
             bend_dirs=None):
    if body:
        if "Spine_2" in rig.pose.bones:
            rig.pose.bones["Spine_2"].matrix_basis = Matrix.Identity(4)
        # Body_CTRL takes the whole pelvis motion: Spine_1 hangs off it (not off Hips_CTRL),
        # so a pelvis that only turned through Hips_CTRL would leave the spine behind
        for step in ([("Body_CTRL", "pelvis", 'full')], [("Hips_CTRL", "pelvis", 'rot')],
                     [("Spine_1", "spine_1", 'rot')]):
            snap_step(context, rig, skeleton, targets, step)
        align_spine(context, rig, skeleton, targets, "Spine_1", "spine_1", "spine_3")
        for step in ([("Spine_3", "spine_3", 'rot')], [("Neck", "neck_0", 'rot')], [("HEAD", "head_0", 'rot')],
                     [("L_Clavicle", "clavicle_l", 'rot'), ("R_Clavicle", "clavicle_r", 'rot')]):
            snap_step(context, rig, skeleton, targets, step)
    tips, poles = [], []
    for side in arms:
        s = side.upper()
        if arm_uses_ik(rig, s):
            tips.append((f"{s}_Hand_CTRL_IK", f"hand_{side}", 'full'))
            poles.append((f"{s}_ARM_PoleVector", f"arm_upper_{side}", f"arm_lower_{side}", f"hand_{side}"))
        else:
            for control, bone in ((f"{s}_Shoulder_FK", f"arm_upper_{side}"), (f"{s}_Elbow_FK", f"arm_lower_{side}"),
                                  (f"{s}_Hand_FK", f"hand_{side}")):
                snap_step(context, rig, skeleton, targets, [(control, bone, 'rot')])
    if body:
        for side in "lr":
            s = side.upper()
            tips.append((f"{s}_FOOT_CTRL", f"ankle_{side}", 'full'))
            poles.append((f"{s}_LEG_PoleVector", f"leg_upper_{side}", f"leg_lower_{side}", f"ankle_{side}"))
    snap_tips(context, rig, skeleton, targets, tips, iterations)
    if poles:
        solve_poles(context, rig, skeleton, targets, poles, known=pole_angles, bend_dirs=bend_dirs)
        snap_tips(context, rig, skeleton, targets, tips, 2)
    if body:
        snap_step(context, rig, skeleton, targets, [("L_Ball", "ball_l", 'rot'), ("R_Ball", "ball_r", 'rot')])
    for step in finger_steps(fingers):
        snap_step(context, rig, skeleton, targets, step)
    context.view_layer.update()


def skeleton_pose_now(context, skeleton, names=None):
    dg = context.evaluated_depsgraph_get()
    se = skeleton.evaluated_get(dg)
    return {pb.name: pb.matrix.copy() for pb in se.pose.bones if names is None or pb.name in names}


def pose_residual(context, skeleton, targets):
    """Largest position (inches) and angle (degrees) error of the skeleton against targets."""
    now = skeleton_pose_now(context, skeleton, targets.keys())
    dp = da = 0.0
    for name, t in targets.items():
        m = now.get(name)
        if m is None:
            continue
        dp = max(dp, (m.translation - t.translation).length)
        da = max(da, math.degrees(m.to_quaternion().rotation_difference(t.to_quaternion()).angle))
    return dp, da


def apply_static_pose(skeleton, targets, only=None, keep_offsets=()):
    """Pose the skeleton bones directly (no rig). `targets` must cover the parents of the
    posed bones; `only` limits which bones get a new basis. Bones in keep_offsets keep
    their rest offset from the parent and only take the rotation."""
    basis = basis_from_pose(skeleton, targets)
    for name, m in basis.items():
        if only is not None and name not in only:
            continue
        if name in keep_offsets:
            m = m.to_quaternion().to_matrix().to_4x4()
        skeleton.pose.bones[name].matrix_basis = m


def apply_basic_ik_helpers(context, skeleton, targets):
    """Basic IK: put the IK bones where the targets want hands and feet, poles at the bends."""
    # the right hand first: a held weapon hangs on it and carries the left hand's grip
    pairs = (("hand_r_IK", "hand_r"), ("hand_l_IK", "hand_l"), ("ankle_l_IK", "ankle_l"), ("ankle_r_IK", "ankle_r"))
    for _ in range(2):
        for helper, bone in pairs:
            pb = skeleton.pose.bones.get(helper)
            if pb is not None and bone in targets:
                set_control(skeleton, pb, targets[bone])
            context.view_layer.update()
    solve_poles(context, skeleton, skeleton, targets,
                (("arm_l_pole", "arm_upper_l", "arm_lower_l", "hand_l"), ("arm_r_pole", "arm_upper_r", "arm_lower_r", "hand_r"),
                 ("leg_pole_l", "leg_upper_l", "leg_lower_l", "ankle_l"), ("leg_pole_r", "leg_upper_r", "leg_lower_r", "ankle_r")))


def pose_character(context, rig, skeleton, targets, parts="all"):
    """Give the character the pose `targets` (skeleton armature-space matrices), through
    the IK RIG / Basic IK controls when there are any."""
    kind = character_kind(rig, skeleton)
    finger_bones = {n for n in targets if n.startswith("finger_")}
    if kind == 'RIG':
        if parts == "all":
            snap_rig(context, rig, skeleton, targets)
        else:  # weapon grip: left arm IK + fingers of both hands
            snap_rig(context, rig, skeleton, targets, body=False, arms="l", fingers="lr")
    elif parts == "all":
        apply_static_pose(skeleton, targets)
        context.view_layer.update()
        if kind == 'BASIC':
            apply_basic_ik_helpers(context, skeleton, targets)
            context.view_layer.update()
    else:
        # fingers only, relative to the hands where the grip puts them
        poses = skeleton_pose_now(context, skeleton)
        poses.update(targets)
        apply_static_pose(skeleton, poses, only=finger_bones, keep_offsets=finger_bones)
        context.view_layer.update()


# ----------------------------------------------------------------------------------------------
# Weapons
# ----------------------------------------------------------------------------------------------

def weapon_model_path(weapon):
    """glTF of an imported weapon: stored at import, else derived from the model name."""
    stored = weapon.get(MODEL_PATH_KEY)
    if stored and os.path.isfile(stored):
        return stored
    if weapon.get('cs2_game_item'):
        # A local glTF of the same model uses a different bind and different units.
        return ""
    name = weapon.name
    base = name.split('.vmdl_c')[0]
    if base.startswith('weapons/models/'):
        rel = base[len('weapons/models/'):]
        p = prefs()
        for root in (p.weapons_base_path, os.path.dirname(os.path.normpath(p.knife_base_path)) if p.knife_base_path else ""):
            if root:
                path = os.path.join(bpy.path.abspath(root), *rel.split('/')) + ".gltf"
                if os.path.isfile(path):
                    return path
    return ""


def gltf_bone_frame(path, bone):
    """Source frame of a joint relative to the model root, from the glTF file."""
    with open(path, 'rb') as f:
        data = f.read()
    if data[:4] == b'glTF':
        import struct
        ln = struct.unpack_from('<I', data, 12)[0]
        g = json.loads(data[20:20 + ln])
    else:
        g = json.loads(data.decode('utf-8'))
    nodes = g['nodes']
    parent = {}
    for i, n in enumerate(nodes):
        for c in n.get('children', []):
            parent[c] = i
    idx = next((i for i, n in enumerate(nodes) if n.get('name') == bone), None)
    if idx is None:
        return None
    m = Matrix.Identity(4)
    i = idx
    while True:
        n = nodes[i]
        r = n.get('rotation', [0, 0, 0, 1])
        local = Matrix.Translation(Vector(n.get('translation', [0, 0, 0]))) @ Quaternion((r[3], r[0], r[1], r[2])).to_matrix().to_4x4()
        if 'matrix' in n:
            break  # the model root: Source -> glTF axes, not part of the bone frame
        m = local @ m
        if i not in parent:
            break
        i = parent[i]
    return KINV @ m


def weapon_model_frames(vpk, cp, skel_name, f):
    """Frames of the weapon model in clip frame `f` (armature space): 'r' is the model's
    weapon_hand_r, 'l' the left gun's weapon_hand_l (Dual Berettas only).

    The weapon root follows the clip's `wpn` bone; inside the weapon skeleton the model
    origin is the `econ` bone (`econ_l` for the left gun), checked on every weapon model.
    Clips with a weapon animation (menus, draws) move it, the others use its rest pose."""
    wpn = cp.source('wpn', f)
    name = "animation/skeletons/weapons/%s.vnmskel_c" % skel_name
    sec = next((s for s in cp.clip.secondary if s.skeleton.split('/')[-1].split('.')[0] == skel_name), None)
    if name not in vpk.entries:
        return {'r': wpn, 'l': None}
    wsk = gd.skeleton(vpk, name)
    if sec is not None:
        key = ('sec', skel_name)
        if key not in cp.cache:
            cp.cache[key] = gd.model_space(sec, wsk)
        smp, smr = cp.cache[key][:2]
        f = min(f, smp.shape[0] - 1)
    else:
        key = ('ref', skel_name)
        if key not in cp.cache:
            ref = gd.Clip({'m_nNumFrames': 1, 'm_trackCompressionSettings': []})
            cp.cache[key] = gd.model_space(ref, wsk)
        smp, smr = cp.cache[key][:2]
        f = 0
    out = {}
    for side, bone in (('r', 'econ'), ('l', 'econ_l')):
        # Shadow Daggers animate the blades themselves. The right econ point
        # rotates independently of the blade, including in the idle clip.
        if skel_name == 'knife_push':
            bone = 'weapon_' + side
        i = wsk.index.get(bone)
        out[side] = wpn @ local_matrix(smp[f, i], smr[f, i]) if i is not None else (wpn if side == 'r' else None)
    return out


class WeaponGrip:
    """How a weapon sits in the hands in the game, from its standing idle clip."""

    def __init__(self, vpk, model_stem):
        self.skel_name = gd.weapon_skeleton_name(model_stem)
        self.clip_path = gd.weapon_idle_clip(vpk, self.skel_name)
        if not self.clip_path:
            raise RuntimeError("No idle animation for " + self.skel_name)
        self.cp = ClipPose(vpk, self.clip_path)
        frames = weapon_model_frames(vpk, self.cp, self.skel_name, 0)
        hand_r = self.cp.source('hand_R', 0)
        hand_l = self.cp.source('hand_L', 0)
        self.hand_to_weapon = hand_r.inverted() @ frames['r']    # right hand -> model (weapon_hand_r)
        self.weapon_to_left = frames['r'].inverted() @ hand_l    # model -> left hand
        # Dual Berettas: the left gun is held by the left hand, no hand goes on the right gun
        self.left_gun = hand_l.inverted() @ frames['l'] if frames['l'] is not None else None
        # knives, grenades, Zeus and the healthshot are held in one hand
        kind = gd.WEAPON_CLIP_FOLDERS.get(self.skel_name, 'knife/').split('/')[0]
        self.two_handed = (kind in ('rifle', 'pistol') and self.skel_name != 'taser') or self.skel_name == 'c4'

    def finger_targets(self, hand_frames, corr):
        """Finger pose matrices for the given hand Source frames {'l': S, 'r': S}."""
        out = {}
        for side, hand in hand_frames.items():
            s = side.upper()
            for finger in FINGERS:
                chain = ([f"finger_{finger}_meta_{s}"] if finger != "thumb" else []) + [f"finger_{finger}_{k}_{s}" for k in range(3)]
                frame = hand
                for clip_name in chain:
                    if clip_name not in self.cp.skel.index:
                        break
                    frame = frame @ self.cp.local(clip_name, 0)
                    bone = clip_name.lower()
                    if bone in corr:
                        out[bone] = frame @ corr[bone]
        return out


def weapon_stem(weapon):
    source = (weapon.get(MODEL_PATH_KEY) or weapon.get("cs2_game_resource") or weapon.get(WEAPON_KEY) or weapon.name)
    return source.replace('\\', '/').split('/')[-1].split('.')[0]


def _game_frame(path, side):
    # VRF exports the attachment in metres, not at the mesh origin.
    from .game_rig import _INCH
    joint = 'weapon_' if os.path.basename(path).startswith('weapon_knife_push.') else 'ag1_hand_'
    anchor = gltf_bone_frame(path, joint + side)
    return anchor @ Matrix.Scale(_INCH, 4) if anchor is not None else None


def _dagger_frame(side):
    # The local export keeps the same blade geometry but omits weapon_r/l.
    # Its mesh origin is half an inch below the secondary skeleton's root.
    vpk, _ = open_game()
    sk = gd.skeleton(vpk, 'animation/skeletons/weapons/knife_push.vnmskel_c')
    idx = sk.index['weapon_' + side]
    ref = gd.Clip({'m_nNumFrames': 1, 'm_trackCompressionSettings': []})
    pos, rot = gd.model_space(ref, sk)[:2]
    return KINV @ Matrix.Translation((0, 0, .5)) @ local_matrix(pos[0, idx], rot[0, idx])


def weapon_frame_matrix(weapon, path, side='r'):
    key = 'cs2_mount_' + side
    stored = weapon.get(key, ())
    if len(stored) == 16:
        return Matrix([stored[i:i+4] for i in range(0, 16, 4)])
    frame = None
    if path:
        if weapon.get('cs2_game_item'):
            frame = _game_frame(path, side)
        elif weapon_stem(weapon) == 'weapon_knife_push':
            frame = _dagger_frame(side)
        else:
            frame = gltf_bone_frame(path, 'weapon_hand_' + side)
    elif side == 'r' and len(weapon.get('cs2_weapon_frame', ())) == 16:
        saved = weapon['cs2_weapon_frame']
        return Matrix([saved[i:i+4] for i in range(0, 16, 4)])
    if frame is None:
        raise RuntimeError("Could not read the weapon model (%s)" % (path or weapon.name))
    # glTF divides all vertex and joint positions by the scene unit scale.
    # The agent importer instead puts that factor on the armature object.
    return Matrix.Scale(1 / weapon.get('cs2_weapon_unit', bpy.context.scene.unit_settings.scale_length), 4) @ frame


def remember_mount(weapon, path, context):
    weapon[MODEL_PATH_KEY] = path
    weapon['cs2_weapon_unit'] = context.scene.unit_settings.scale_length
    for side in ('r', 'l') if 'weapon_hand_l' in weapon.data.bones else ('r',):
        try:
            mat = weapon_frame_matrix(weapon, path, side)
        except (ValueError, KeyError, RuntimeError, OSError):
            continue  # Still allow ordinary prop imports without a matching grip.
        weapon['cs2_mount_' + side] = [v for row in mat for v in row]


def clear_weapon_animation(weapon):
    ad = weapon.animation_data
    if ad is not None:
        ad.action = None
        for track in list(ad.nla_tracks):
            ad.nla_tracks.remove(track)
    if weapon.pose is not None:              # weapons on their glTF armature
        for pb in weapon.pose.bones:
            pb.matrix_basis = Matrix.Identity(4)


def bone_parent_basis(skeleton, bone, weapon_local):
    """matrix_basis of an object parented to `bone` (identity parent inverse) that puts it at
    `weapon_local` in the bone's own pose frame. Bone parenting is relative to the tail."""
    length = skeleton.data.bones[bone].length
    return Matrix.Translation((0, -length, 0)) @ weapon_local


def attach_weapon(context, weapon, rig, skeleton, grip_left=True, fingers=True):
    """Put `weapon` in the right hand of the character like in the game, the left hand on it.
    A weapon still on its glTF armature gets an empty instead (strip_weapon_armature); the
    returned grip's .weapon is the object that holds it then."""
    if not skeleton or not rig or not all(b in skeleton.pose.bones for b in ('hand_r', 'hand_l')):
        raise ValueError("Select a CS2 agent with hand bones")
    if selection.viewmodel(context.scene, weapon):
        raise ValueError("Import a world weapon from Weapons or Knives")
    if not all(obj.is_editable for obj in (weapon, rig, skeleton)):
        raise ValueError("Make the weapon and agent local before attaching")
    if not skeleton.matrix_world.determinant() or not rig.matrix_world.determinant():
        raise ValueError("The character has zero scale")
    path = weapon_model_path(weapon)
    grip = weapon_grip_for(weapon)
    weapon_frame = weapon_frame_matrix(weapon, path)
    left_frame = weapon_frame_matrix(weapon, path, 'l') if grip.left_gun is not None else None
    if left_frame is not None and weapon.type != 'ARMATURE' and not left_gun_root(weapon):
        raise ValueError("The left half of this pair is missing. Import the pair again.")
    if not weapon_frame.determinant() or (left_frame is not None and not left_frame.determinant()):
        raise ValueError("Invalid weapon attachment transform")
    corr = corrections(skeleton)

    same_owner = weapon.parent == skeleton and weapon.get(WEAPON_KEY)
    if not weapon.get('cs2_keep_skeleton'):
        weapon = strip_weapon_armature(context, weapon)
    if weapon.get(WEAPON_KEY) and weapon.parent:
        previous, skel = find_character(context, weapon.parent)
        if skel:
            detach_weapon(context, weapon, previous, skel)
    for old in held_weapons(skeleton):
        if old is not weapon:
            detach_weapon(context, old, rig, skeleton)
    clear_weapon_animation(weapon)

    context.view_layer.update()
    pose = skeleton_pose_now(context, skeleton)
    # in the right hand's Blender bone frame: (bone frame -> Source frame) @ grip
    local = corr['hand_r'].inverted() @ grip.hand_to_weapon @ weapon_frame.inverted()

    weapon.parent = skeleton
    weapon.parent_type = 'BONE'
    weapon.parent_bone = 'hand_r'
    weapon.matrix_parent_inverse = Matrix.Identity(4)
    weapon.rotation_mode = 'QUATERNION'
    weapon.matrix_basis = bone_parent_basis(skeleton, 'hand_r', local)
    weapon[WEAPON_KEY] = grip.skel_name
    if weapon.type == 'MESH':
        weapon[WEAPON_ROOT_KEY] = True
    weapon[WEAPON_GRIP_KEY] = [v for row in weapon.matrix_basis for v in row]
    if path:
        weapon[MODEL_PATH_KEY] = path
    weapon["cs2_weapon_frame"] = [v for row in weapon_frame for v in row]
    owner = timeline_owner(rig, skeleton)
    if not same_owner and not rig_actions(owner):
        set_weapon_offset(owner)
    drive_weapon_offset(weapon, owner)

    if grip.left_gun is not None:
        hand_l = pose['hand_l'] @ corr['hand_l'].inverted()
        left_gun_in_hand(context, weapon, left_frame, skeleton, hand_l @ grip.left_gun)
    put_hands_on_weapon(context, weapon, rig, skeleton, grip, grip_left, fingers)
    grip.weapon = weapon
    return grip


def put_hands_on_weapon(context, weapon, rig, skeleton, grip, grip_left=True, fingers=True):
    """Left hand to the game grip on the weapon where it is now, grip fingers on both hands.

    On an IK RIG the left control's group then follows the weapon (follow_weapon) and the
    control stays free to adjust; a Child Of on the control itself moved it twice when the
    character moved. Run again to put the hand back on the grip."""
    from . import cs2_hand_pose
    cs2_hand_pose.release_import_preview(skeleton)
    dual = grip.left_gun is not None
    grip_left = grip_left and grip.two_handed and not dual
    weapon["cs2_hands"] = 'TWO' if grip_left or dual else 'ONE'
    if cs2_hand_pose.animated(rig, skeleton):
        return
    remove_grip_constraints(rig, skeleton, weapon)
    drop_weapon_follow(context, rig, keep_world=False)
    old = grip_empty(weapon, create=False)
    if old is not None:
        bpy.data.objects.remove(old)
        del weapon[GRIP_EMPTY_KEY]
    cs2_hand_pose.prepare_grip(context, rig, skeleton, grip, grip_left, fingers)
    corr = corrections(skeleton)
    context.view_layer.update()
    pose = skeleton_pose_now(context, skeleton)
    hand_r = pose['hand_r'] @ corr['hand_r'].inverted()
    wf = list(weapon.get("cs2_weapon_frame", []))
    model = skeleton.matrix_world.inverted() @ weapon.matrix_world @ Matrix([wf[0:4], wf[4:8], wf[8:12], wf[12:16]])
    hand_l = model @ grip.weapon_to_left if grip_left else pose['hand_l'] @ corr['hand_l'].inverted()
    targets = {}
    if grip_left and 'hand_l' in corr:
        targets['hand_l'] = hand_l @ corr['hand_l']
    if fingers:
        targets.update(grip.finger_targets({'r': hand_r, 'l': hand_l} if grip_left or dual else {'r': hand_r}, corr))
    if not targets:
        return
    kind = character_kind(rig, skeleton)
    if grip_left and kind == 'RIG':
        if "L_ARM_IK_SWITCH" in rig.keys():
            rig["L_ARM_IK_SWITCH"] = 1.0
        pose_character(context, rig, skeleton, targets, parts="grip")
        follow_weapon(context, rig, weapon)
    elif grip_left and kind == 'BASIC':
        pb = skeleton.pose.bones.get("hand_l_IK")
        if pb is not None:
            set_control(skeleton, pb, targets['hand_l'])
        pose_character(context, rig, skeleton, targets, parts="grip")
    elif grip_left:
        reach_with_arm(context, skeleton, targets, "l")
    else:
        pose_character(context, rig, skeleton, targets, parts="grip")
    context.view_layer.update()


def two_hands_wanted(context):
    """The Two Hands / One Hand choice of the panel (scene setting)."""
    return getattr(context.scene, "cs2_weapon_hands", 'TWO') == 'TWO'


def set_weapon_hands(context, two):
    """Switch the selected character's weapon between two hands (left hand on the game grip,
    following the weapon) and one hand (the left hand lets go and stays free where it is)."""
    rig, skeleton = held_character(context)
    if skeleton is None:
        return 0
    weapons = held_weapons(skeleton)
    for w in weapons:
        grip = weapon_grip_for(w)
        if two:
            put_hands_on_weapon(context, w, rig, skeleton, grip, grip_left=True)
        else:
            drop_weapon_follow(context, rig, keep_world=True)
            remove_grip_constraints(rig, skeleton, w)
        w["cs2_hands"] = 'TWO' if grip.left_gun or (two and grip.two_handed) else 'ONE'
    return len(weapons)


def weapon_grip_for(weapon):
    vpk, _ = open_game()
    return WeaponGrip(vpk, weapon_stem(weapon))


def grip_empty(weapon, create=True):
    """The weapon's left-hand grip empty. Looked up among the weapon's children, not by the
    stored name: a duplicated character's weapon would find the original's empty by name."""
    empty = next((c for c in weapon.children if c.type == 'EMPTY' and c.name.startswith("CS2 left hand grip")), None)
    if empty is None and create:
        empty = bpy.data.objects.new("CS2 left hand grip", None)
        empty.empty_display_type = 'SPHERE'
        empty.empty_display_size = 0.03
        empty.hide_render = True
        for coll in weapon.users_collection:
            coll.objects.link(empty)
        empty.parent = weapon
    if empty is not None:
        weapon[GRIP_EMPTY_KEY] = empty.name
    return empty


WEAPON_FOLLOW = "CS2 Weapon Follow"
LEFT_IK_GROUP, LEFT_IK = "L_Hand_CTRL_IK_grp", "L_Hand_CTRL_IK"


def weapon_follow(rig):
    pb = rig.pose.bones.get(LEFT_IK_GROUP) if rig is not None and rig.type == 'ARMATURE' else None
    return pb.constraints.get(WEAPON_FOLLOW) if pb is not None else None


def _left_ik_rel(rig):
    """Rest offset of the left IK control from its group (control pose = group pose @ this @ basis)."""
    return rig.data.bones[LEFT_IK_GROUP].matrix_local.inverted() @ rig.data.bones[LEFT_IK].matrix_local


def follow_weapon(context, rig, weapon):
    """The left-hand IK control rides on the weapon: its group copies an empty on the weapon
    (records 17.10: turning the right hand left the left hand behind). The control keeps a
    free offset from it - zero is the grip - so it can still be moved by hand."""
    grp = rig.pose.bones.get(LEFT_IK_GROUP)
    ctrl = rig.pose.bones.get(LEFT_IK)
    if grp is None or ctrl is None:
        return
    context.view_layer.update()
    world_ctrl = rig.matrix_world @ ctrl.matrix
    empty = grip_empty(weapon)
    empty.matrix_world = world_ctrl @ _left_ik_rel(rig).inverted()
    if empty.name in context.view_layer.objects:
        empty.hide_set(True)
    con = grp.constraints.get(WEAPON_FOLLOW)
    if con is None:
        con = grp.constraints.new('COPY_TRANSFORMS')
        con.name = WEAPON_FOLLOW
    con.target = empty
    con.owner_space = con.target_space = 'WORLD'
    con.influence = 1.0
    # a clip baked on the rig keys the control without the follow (sample_clip_on_rig)
    con.mute = library_action(rig) is not None or any(timeline.clips(rig))
    if not con.mute:
        ctrl.matrix_basis = Matrix.Identity(4)
    context.view_layer.update()


def pause_weapon_follow(rig):
    con = weapon_follow(rig)
    if con is not None:
        con.mute = True


def resume_weapon_follow(context, rig, keep_world=True):
    """Follow the weapon again. keep_world: the control stays where it is now (its offset
    from the grip is recomputed), else it keeps its basis (a pose saved with the follow on)."""
    con = weapon_follow(rig)
    if con is None or not con.mute:
        return
    if con.target is None:
        rig.pose.bones[LEFT_IK_GROUP].constraints.remove(con)
        return
    ctrl = rig.pose.bones.get(LEFT_IK)
    if keep_world and ctrl is not None:
        context.view_layer.update()
        pose_now = ctrl.matrix.copy()
        group_pose = rig.matrix_world.inverted() @ con.target.matrix_world
        ctrl.matrix_basis = _left_ik_rel(rig).inverted() @ group_pose.inverted() @ pose_now
    con.mute = False
    context.view_layer.update()


def drop_weapon_follow(context, rig, keep_world=True):
    con = weapon_follow(rig)
    if con is None:
        return
    grp = rig.pose.bones[LEFT_IK_GROUP]
    ctrl = rig.pose.bones.get(LEFT_IK)
    if keep_world and ctrl is not None and not con.mute:
        context.view_layer.update()
        pose_now = ctrl.matrix.copy()
        grp.constraints.remove(con)
        context.view_layer.update()
        set_control(rig, ctrl, pose_now)
    else:
        grp.constraints.remove(con)


def left_gun_in_hand(context, weapon, rest, skeleton, gun_frame):
    """Dual Berettas: put the left gun into the left hand and let it follow that hand. The
    left gun is its own empty (strip_weapon_armature), on old weapons the bone weapon_hand_l."""
    left = left_gun_root(weapon)
    if left is not None and rest is not None:
        # the empty's children sit in the weapon's model space: put that space where the
        # left gun frame lands on the gun, in the left hand bone's frame
        hand = skeleton_pose_now(context, skeleton, ('hand_l',))['hand_l']
        left.parent = skeleton
        left.parent_type = 'BONE'
        left.parent_bone = 'hand_l'
        left.matrix_parent_inverse = Matrix.Identity(4)
        left.matrix_basis = bone_parent_basis(skeleton, 'hand_l', hand.inverted() @ gun_frame @ rest.inverted())
        context.view_layer.update()
        return
    if weapon.type != 'ARMATURE':
        return
    pb = weapon.pose.bones.get('weapon_hand_l')
    if pb is None or rest is None:
        return
    name = weapon.get(LEFT_GUN_EMPTY_KEY)
    empty = bpy.data.objects.get(name) if name else None
    if empty is None:
        # an empty, not the skeleton: an armature as constraint target would make the
        # weapon look like the character's rig to character_armatures()
        empty = bpy.data.objects.new("CS2 left gun hand", None)
        empty.empty_display_size = 0.02
        for coll in weapon.users_collection:
            coll.objects.link(empty)
        weapon[LEFT_GUN_EMPTY_KEY] = empty.name
    empty.parent = skeleton
    empty.parent_type = 'BONE'
    empty.parent_bone = 'hand_l'
    empty.matrix_parent_inverse = Matrix.Identity(4)
    empty.matrix_basis = Matrix.Identity(4)
    c = pb.constraints.get("CS2 Left Gun") or pb.constraints.new('CHILD_OF')
    c.name = "CS2 Left Gun"
    c.target = empty
    c.mute = True
    context.view_layer.update()
    corr = rest.inverted() @ pb.bone.matrix_local
    pb.matrix = weapon.matrix_world.inverted() @ skeleton.matrix_world @ gun_frame @ corr
    c.mute = False
    c.set_inverse_pending = True
    context.view_layer.update()


def reach_with_arm(context, skeleton, targets, side="l"):
    """Character without rig: bend the arm once so the hand takes its target (two-bone IK
    in the plane the arm bends in now), fingers from the targets too.

    No constraint here: an IK on the skeleton aimed at something that hangs on the same
    skeleton's right hand is a dependency cycle in Blender."""
    context.view_layer.update()
    poses = skeleton_pose_now(context, skeleton)
    upper, lower, hand = f"arm_upper_{side}", f"arm_lower_{side}", f"hand_{side}"
    if hand not in targets or not all(n in poses for n in (upper, lower, hand)):
        return
    s, e, w = (poses[n].translation.copy() for n in (upper, lower, hand))
    goal = targets[hand]
    a, b = (e - s).length, (w - e).length
    to_goal = goal.translation - s
    d = min(max(to_goal.length, abs(a - b) + 1e-4), a + b - 1e-4)
    u = to_goal.normalized()
    bend = (e - s) - u * (e - s).dot(u)
    v = (bend if bend.length > 1e-6 else u.orthogonal()).normalized()
    cos_a = max(-1.0, min(1.0, (a * a + d * d - b * b) / (2 * a * d)))
    elbow = s + (u * cos_a + v * math.sqrt(1.0 - cos_a * cos_a)) * a
    m1 = Matrix.Translation(s) @ (e - s).rotation_difference(elbow - s).to_matrix().to_4x4() @ Matrix.Translation(-s)
    wrist = m1 @ w
    reach = s + u * d
    m2 = Matrix.Translation(elbow) @ (wrist - elbow).rotation_difference(reach - elbow).to_matrix().to_4x4() @ Matrix.Translation(-elbow)
    poses[upper] = m1 @ poses[upper]
    poses[lower] = m2 @ m1 @ poses[lower]
    hand_pose = goal.copy()
    hand_pose.translation = reach
    poses[hand] = hand_pose
    fingers = {n for n in targets if n.startswith("finger_")}
    for n in fingers:
        poses[n] = targets[n]
    apply_static_pose(skeleton, poses, only={upper, lower, hand} | fingers, keep_offsets=fingers)
    context.view_layer.update()


def remove_grip_constraints(rig, skeleton, weapon=None):
    for arm in {rig, skeleton}:
        if arm is None:
            continue
        for pb in arm.pose.bones:
            for c in list(pb.constraints):
                if c.name in ("CS2 Grip",) + grip_constraint_names():
                    pb.constraints.remove(c)


def detach_weapon(context, weapon, rig, skeleton):
    world = weapon.matrix_world.copy()
    if rig is not None and grip_empty(weapon, create=False) is not None:
        drop_weapon_follow(context, rig, keep_world=True)
    remove_grip_constraints(rig, skeleton, weapon)
    left = left_gun_root(weapon)
    if left is not None:
        left.parent = weapon
        left.parent_type = 'OBJECT'
        left.matrix_parent_inverse = Matrix.Identity(4)
        left.matrix_basis = Matrix.Identity(4)
    for empty in (grip_empty(weapon, create=False), None if left is not None else bpy.data.objects.get(weapon.get(LEFT_GUN_EMPTY_KEY, ""))):
        if empty is not None:
            bpy.data.objects.remove(empty)
    pb = weapon.pose.bones.get('weapon_hand_l') if weapon.type == 'ARMATURE' else None
    if pb is not None and pb.constraints.get("CS2 Left Gun"):
        pb.constraints.remove(pb.constraints["CS2 Left Gun"])
        pb.matrix_basis = Matrix.Identity(4)
    stop_weapon_animation(weapon, keep_pose=False)
    undrive_weapon_offset(weapon)
    weapon.parent = None
    weapon.matrix_world = world
    for key in (WEAPON_KEY, WEAPON_GRIP_KEY, GRIP_EMPTY_KEY) + (() if left is not None else (LEFT_GUN_EMPTY_KEY,)):
        if key in weapon:
            del weapon[key]


def stop_weapon_animation(weapon, keep_pose):
    if weapon.animation_data is None or weapon.animation_data.action is None:
        return
    basis = weapon.matrix_basis.copy()
    remove_action(weapon)
    if keep_pose:
        weapon.matrix_basis = basis
    elif weapon.get(WEAPON_GRIP_KEY):
        g = list(weapon[WEAPON_GRIP_KEY])
        weapon.matrix_basis = Matrix([g[0:4], g[4:8], g[8:12], g[12:16]])


# The weapon's move in the hand during a clip (draws, reloads, the hold of another weapon's clip)
# is keyed as a custom property of the character's animated armature, in the same action as the
# body, and reaches the weapon through drivers on its delta transform. So the NLA blends it with
# the body (records 23.10: the weapon kept its own action of the last clip and jumped when two
# clips were blended; BO2 clips never moved it back), and the weapon's own transform stays the
# grip, free to adjust by hand. [dx, dy, dz, qw, qx, qy, qz]: delta from the stored grip, in the
# weapon's parent (hand bone) space.
WEAPON_OFFSET = "cs2_weapon_offset"
IDENTITY_OFFSET = (0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0)
OFFSET_TOL = (0.01, 0.0005)        # location (armature units, inches: 0.25 mm), quaternion


def weapon_offset_owner(rig, skeleton):
    """The armature whose actions carry the weapon offset: the IK RIG, else the skeleton."""
    return rig if rig is not None and character_kind(rig, skeleton) == 'RIG' else skeleton


def drive_weapon_offset(weapon, owner):
    """Delta transform of the weapon <- owner[WEAPON_OFFSET] (plain average drivers: no Python,
    nothing for Blender's auto-run protection to block)."""
    if owner.get(WEAPON_OFFSET) is None:
        owner[WEAPON_OFFSET] = list(IDENTITY_OFFSET)
    if weapon.rotation_mode != 'QUATERNION':
        weapon.rotation_mode = 'QUATERNION'
    for prop, count, base in (("delta_location", 3, 0), ("delta_rotation_quaternion", 4, 3)):
        for i in range(count):
            fc = weapon.driver_add(prop, i)
            for m in list(fc.modifiers):
                fc.modifiers.remove(m)
            drv = fc.driver
            drv.type = 'AVERAGE'
            var = drv.variables[0] if len(drv.variables) else drv.variables.new()
            var.name = "offset"
            var.type = 'SINGLE_PROP'
            var.targets[0].id_type = 'OBJECT'
            var.targets[0].id = owner
            var.targets[0].data_path = f'["{WEAPON_OFFSET}"][{base + i}]'
    sync_weapon_offset(weapon, owner)


def sync_weapon_offset(weapon, owner):
    """New drivers are not evaluated until the object is tagged (records 06.11: the weapon sat
    with a zero delta quaternion - turned by 180 degrees - right after Weapon In Hands, the left
    hand was put on that wrong place, and the weapon jumped only after a file reload). Write the
    values the drivers give and tag both objects for the depsgraph."""
    value = list(owner.get(WEAPON_OFFSET, IDENTITY_OFFSET))
    if len(value) == 7:
        weapon.delta_location = value[:3]
        q = Quaternion(value[3:7])
        weapon.delta_rotation_quaternion = q.normalized() if q.magnitude > 1e-9 else Quaternion()
    owner.update_tag()
    weapon.update_tag()


def undrive_weapon_offset(weapon):
    for prop, count in (("delta_location", 3), ("delta_rotation_quaternion", 4)):
        for i in range(count):
            weapon.driver_remove(prop, i)
    weapon.delta_location = (0.0, 0.0, 0.0)
    weapon.delta_rotation_quaternion = (1.0, 0.0, 0.0, 0.0)


def set_weapon_offset(owner, values=IDENTITY_OFFSET):
    if owner is not None:
        owner[WEAPON_OFFSET] = list(values)
        owner.update_tag()               # the weapon drivers read it: re-evaluate them now


def weapon_grip_basis(weapon):
    g = list(weapon.get(WEAPON_GRIP_KEY, []))
    return Matrix([g[0:4], g[4:8], g[8:12], g[12:16]]) if len(g) == 16 else weapon.matrix_basis.copy()


def clip_weapon_offsets(context, weapon, cp, skeleton):
    """Per clip frame (loc delta, quat delta) of the weapon from its grip, or None when the clip
    does not hold a weapon (BO2, gestures): then it sits on its grip."""
    wf = list(weapon.get("cs2_weapon_frame", []))
    if 'wpn' not in cp.skel.index or 'hand_R' not in cp.skel.index or len(wf) != 16 or cp.path.lower().endswith(".cast"):
        return None
    corr = corrections(skeleton)
    vpk, _ = open_game()
    skel_name = weapon.get(WEAPON_KEY, "")
    weapon_frame = Matrix([wf[0:4], wf[4:8], wf[8:12], wf[12:16]])
    tail = Matrix.Translation((0, -skeleton.data.bones['hand_r'].length, 0))
    inv_c = corr['hand_r'].inverted()
    grip_loc, grip_rot, _s = weapon_grip_basis(weapon).decompose()
    grip_inv = grip_rot.inverted()
    out, prev = [], Quaternion()
    for f in range(cp.frames):
        g = cp.source('hand_R', f).inverted() @ weapon_model_frames(vpk, cp, skel_name, f)['r']
        loc, q, _ = (tail @ inv_c @ g @ weapon_frame.inverted()).decompose()
        dq = q @ grip_inv                    # object rotation = delta @ main
        if prev.dot(dq) < 0:
            dq.negate()
        prev = dq
        out.append((loc - grip_loc, dq))
    return out


def current_weapon_offset(weapon):
    """The offset the weapon's drivers read now (the value of the frame shown), or None."""
    ad = weapon.animation_data
    fc = ad.drivers.find("delta_location", index=0) if ad is not None else None
    owner = fc.driver.variables[0].targets[0].id if fc is not None and len(fc.driver.variables) else None
    value = owner.get(WEAPON_OFFSET) if owner is not None else None
    return list(value) if value is not None else None


def settle_weapon_offset(weapon, rig, skeleton, value=None):
    """After a clip is taken off: the offset lives on the character's usual owner again, at
    `value` (a kept pose) or on the grip."""
    if not weapon.get(WEAPON_KEY):
        return
    owner = weapon_offset_owner(rig, skeleton)
    drive_weapon_offset(weapon, owner)
    set_weapon_offset(owner, value or IDENTITY_OFFSET)


def key_weapon_offset(context, weapon, cp, skeleton, owner, action, frames):
    """Key the weapon offset of the clip into `action` (the owner's clip action)."""
    stop_weapon_animation(weapon, keep_pose=False)           # an object action of older versions
    drive_weapon_offset(weapon, owner)
    ad = owner.animation_data
    channelbag = anim_utils.action_ensure_channelbag_for_slot(action, ad.action_slot)
    path = f'["{WEAPON_OFFSET}"]'
    for fc in list(channelbag.fcurves):
        if fc.data_path == path:
            channelbag.fcurves.remove(fc)
    offsets = clip_weapon_offsets(context, weapon, cp, skeleton)
    if offsets is None or len(frames) < 2:
        values = [list(IDENTITY_OFFSET)] if offsets is None else [list(offsets[0][0]) + list(offsets[0][1])]
        keyed = frames[:1]
    else:
        # clip frames -> the scene frames the body was keyed on
        src = np.linspace(0, len(offsets) - 1, len(frames))
        values = []
        for s in src:
            a = int(math.floor(s))
            b = min(a + 1, len(offsets) - 1)
            t = s - a
            loc = offsets[a][0].lerp(offsets[b][0], t)
            q = offsets[a][1].slerp(offsets[b][1], t)
            values.append(list(loc) + list(q))
        keyed = frames
    for i in range(7):
        write_sparse_curve(channelbag, path, i, np.asarray(keyed, dtype=np.float64), [v[i] for v in values],
                           "CS2 Weapon", OFFSET_TOL[0] if i < 3 else OFFSET_TOL[1])
    set_weapon_offset(owner, values[0])


# ----------------------------------------------------------------------------------------------
# Fist controls on the IK RIG
# ----------------------------------------------------------------------------------------------

FIST_BONE = "{}_Hand_Fist"
FIST_RANGE = 0.02          # drag range of the control, armature units (x2.54 on the rig = 5 cm)
FIST_CONSTRAINTS = ("CS2 Fist", "CS2 Open")
# Rig finger controls bend about their local Z: +Z curls the four fingers (measured on the rig
# with the game's rifle grip) and lays the thumb over them (checked on renders; -Z sticks it
# out sideways). Degrees per joint: (fist, open).
FIST_ANGLES = {
    "Index": ((0, 0), (85, -22), (100, -10), (75, -5)),
    "Middle": ((0, 0), (88, -22), (100, -10), (75, -5)),
    "Ring": ((0, 0), (90, -22), (100, -10), (75, -5)),
    "Pink": ((0, 0), (92, -22), (100, -10), (75, -5)),
    "Thumb": (None, (20, -12), (30, -10), (45, -8)),
}
# spread of the open hand (local X of joint 0), degrees: index away from the middle finger etc.
OPEN_SPREAD = {"Index": 8, "Middle": 0, "Ring": -6, "Pink": -12}
FIST_WIDGET = "WGT_CS2_Fist"


def fist_widget(rig):
    """Custom shape of the fist control: a ring with a stroke to the palm."""
    ob = bpy.data.objects.get(FIST_WIDGET)
    if ob is not None:
        return ob
    me = bpy.data.meshes.new(FIST_WIDGET)
    n = 16
    verts = [(math.cos(2 * math.pi * k / n) * 0.5, 0.0, math.sin(2 * math.pi * k / n) * 0.5) for k in range(n)]
    verts += [(0.0, 0.0, 0.0), (0.0, 1.0, 0.0)]
    edges = [(k, (k + 1) % n) for k in range(n)] + [(n, n + 1)]
    me.from_pydata(verts, edges, [])
    ob = bpy.data.objects.new(FIST_WIDGET, me)
    shape = next((pb.custom_shape for pb in rig.pose.bones if pb.custom_shape is not None), None)
    colls = shape.users_collection if shape is not None and shape.users_collection else []
    (colls[0] if colls else bpy.context.scene.collection).objects.link(ob)
    ob.hide_viewport = ob.hide_render = True
    return ob


def has_fist_controls(rig):
    return rig is not None and FIST_BONE.format("L") in rig.data.bones


def ensure_fist_controls(context, rig):
    """Add a fist control to each hand of an IK RIG: drag it toward the palm and the fingers
    close into a fist, drag it the other way and they open and spread. It adds to the finger
    rotations, so single fingers can still be posed by hand."""
    if rig is None or "L_Hand_FK" not in rig.data.bones:
        return False
    view_layer = context.view_layer
    prev_active, prev_mode = view_layer.objects.active, context.mode
    hidden = rig.hide_get(), rig.hide_viewport
    rig.hide_set(False)
    rig.hide_viewport = False
    if prev_mode != 'OBJECT':
        bpy.ops.object.mode_set(mode='OBJECT')
    view_layer.objects.active = rig
    bpy.ops.object.mode_set(mode='EDIT')
    eb = rig.data.edit_bones
    for side in "LR":
        name = FIST_BONE.format(side)
        hand, middle = eb[f"{side}_Hand_FK"], eb[f"{side}_FINGER_Middle_0"]
        back = middle.matrix.to_3x3().col[0].normalized()       # +X of the fingers: back of the hand
        along = (middle.head - hand.head)
        bone = eb.get(name) or eb.new(name)
        bone.head = hand.head + along * 0.55 + back * (hand.length * 0.9)
        bone.tail = bone.head - back * (hand.length * 0.45)       # +Y points into the palm
        bone.align_roll(along)
        bone.parent = hand
        bone.use_connect = False
        bone.use_deform = False
    bpy.ops.object.mode_set(mode='POSE')
    widget = fist_widget(rig)
    for side in "LR":
        name = FIST_BONE.format(side)
        pb = rig.pose.bones[name]
        b = pb.bone
        finger = rig.data.bones[f"{side}_FINGER_Middle_0"]
        for coll in list(b.collections):
            coll.unassign(b)
        for coll in finger.collections:
            coll.assign(b)
        b.color.palette = 'THEME01'
        pb.custom_shape = widget
        pb.custom_shape_scale_xyz = (1.6, 1.6, 1.6)
        pb.use_custom_shape_bone_size = True
        pb.lock_location = (True, False, True)
        pb.lock_rotation = (True, True, True)
        pb.lock_rotation_w = True
        pb.lock_scale = (True, True, True)
        lim = pb.constraints.get("CS2 Fist Range") or pb.constraints.new('LIMIT_LOCATION')
        lim.name = "CS2 Fist Range"
        lim.use_min_y = lim.use_max_y = True
        lim.min_y, lim.max_y = -FIST_RANGE, FIST_RANGE
        lim.owner_space = 'LOCAL'
        lim.use_transform_limit = True
        for finger_name, joints in FIST_ANGLES.items():
            for level, angles in zip(("META", "0", "1", "2"), joints):
                if angles is None or angles == (0, 0):
                    continue
                fpb = rig.pose.bones.get(f"{side}_FINGER_{finger_name}_{level}")
                if fpb is None:
                    continue
                spread = OPEN_SPREAD.get(finger_name, 0) if level == "0" else 0
                for cname, lo, hi, z, x in (("CS2 Fist", 0.0, FIST_RANGE, angles[0], 0),
                                            ("CS2 Open", -FIST_RANGE, 0.0, angles[1], spread)):
                    c = fpb.constraints.get(cname) or fpb.constraints.new('TRANSFORM')
                    c.name = cname
                    c.target, c.subtarget = rig, name
                    c.target_space = c.owner_space = 'LOCAL'
                    c.map_from, c.map_to = 'LOCATION', 'ROTATION'
                    c.map_to_x_from = c.map_to_y_from = c.map_to_z_from = 'Y'   # the control moves along Y only
                    c.from_min_y, c.from_max_y = lo, hi
                    c.use_motion_extrapolate = False
                    c.mix_mode_rot = 'BEFORE'
                    # the closed/open end gets the angle, the neutral end (location 0) none
                    rad_z, rad_x = math.radians(z), math.radians(x)
                    if cname == "CS2 Fist":
                        c.to_min_z_rot, c.to_max_z_rot = 0.0, rad_z
                        c.to_min_x_rot, c.to_max_x_rot = 0.0, rad_x
                    else:
                        c.to_min_z_rot, c.to_max_z_rot = rad_z, 0.0
                        c.to_min_x_rot, c.to_max_x_rot = rad_x, 0.0
    bpy.ops.object.mode_set(mode='OBJECT')
    rig.hide_set(hidden[0])
    rig.hide_viewport = hidden[1]
    if prev_active is not None:
        view_layer.objects.active = prev_active
    _armature_cache.clear()
    return True


class CS2_OT_add_fist_controls(bpy.types.Operator):
    """Add fist controls to the IK RIG of the selected character (rigs made before them)"""
    bl_idname = "cs2_rig.add_fist_controls"
    bl_label = "Add Fist Controls"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        rig, skeleton = find_character(context)
        return skeleton is not None and character_kind(rig, skeleton) == 'RIG'

    def execute(self, context):
        rig, skeleton = find_character(context)
        ensure_fist_controls(context, rig)
        self.report({'INFO'}, "Fist controls: drag L_Hand_Fist / R_Hand_Fist toward the palm (fist) or away (open).")
        return {'FINISHED'}


def draw_fist_sliders(layout, context):
    """Fist sliders for the selected character's IK RIG (the same as dragging the controls)."""
    rig, skeleton = find_character(context)
    if skeleton is None or character_kind(rig, skeleton) != 'RIG':
        return
    box = layout.box()
    if has_fist_controls(rig):
        row = box.row(align=True)
        for side, label in (("L", "Left Fist"), ("R", "Right Fist")):
            row.prop(rig.pose.bones[FIST_BONE.format(side)], "location", index=1, text=label)
    else:
        box.operator(CS2_OT_add_fist_controls.bl_idname, icon='HAND')


# ----------------------------------------------------------------------------------------------
# Library list (window manager collection, filled from the game files on demand)
# ----------------------------------------------------------------------------------------------

class CS2AnimClip(bpy.types.PropertyGroup):
    path: bpy.props.StringProperty()
    category: bpy.props.StringProperty()


_library_state = {"loading": False, "error": ""}
# The whole library lives here in Python; the window-manager collection only holds what the
# list shows (one category or the search results). A UIList over all 1702 clips with a Python
# filter re-ran on every redraw and made the whole sidebar lag.
_entries = []          # (path, name, category)
_categories = []
_category_items = [('NONE', "(load the library)", "")]


def category_items(self, context):
    return _category_items


def refill_list(context=None):
    """Put the clips of the chosen category (or of the search) into the shown list."""
    wm = (context or bpy.context).window_manager
    words = wm.cs2_anim_search.lower().split()
    if words:
        shown = [e for e in _entries if all(w in (e[1] + " " + e[2]).lower() for w in words)]
    else:
        category = wm.cs2_anim_category if _categories else ""
        shown = [e for e in _entries if e[2] == category]
    current = wm.cs2_anim_clips[wm.cs2_anim_clip_index].path if 0 <= wm.cs2_anim_clip_index < len(wm.cs2_anim_clips) else ""
    clips = wm.cs2_anim_clips
    clips.clear()
    index = 0
    for i, (path, name, category) in enumerate(shown):
        item = clips.add()
        item.name = f"{name}   ({category})" if words else name
        item.path = path
        item.category = category
        if path == current:
            index = i
    wm.cs2_anim_clip_index = index


def on_filter_change(self, context):
    refill_list(context)


def fill_library():
    global _entries, _categories, _category_items
    _library_state["loading"] = False
    from . import cod_anim
    try:
        vpk, _ = open_game()
    except Exception as exc:  # noqa: BLE001 - shown in the panel when nothing else is there
        vpk = None
        _library_state["error"] = str(exc)
    entries = all_library_entries(vpk)
    if not entries:
        return None
    _library_state["error"] = ""
    _entries = entries
    order = [title for _p, title in gd.CATEGORIES] + cod_anim.CATEGORY_TITLES
    _categories = sorted({e[2] for e in entries}, key=lambda c: order.index(c) if c in order else len(order))
    _category_items = [(c, c, "") for c in _categories] or [('NONE', "(no animations found)", "")]
    refill_list()
    wm = bpy.context.window_manager
    for window in wm.windows:
        for area in window.screen.areas:
            if area.type == 'VIEW_3D':
                area.tag_redraw()
    return None


_refill_pending = [False]


def request_list_refill():
    if not _refill_pending[0]:
        _refill_pending[0] = True

        def run():
            _refill_pending[0] = False
            refill_list()
        bpy.app.timers.register(run, first_interval=0.0)


def request_library_fill():
    if not _library_state["loading"]:
        _library_state["loading"] = True
        bpy.app.timers.register(fill_library, first_interval=0.0)


class CS2_UL_anim_clips(bpy.types.UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        layout.label(text=item.name, icon='ACTION')


def selected_clip(context):
    wm = context.window_manager
    idx = wm.cs2_anim_clip_index
    if 0 <= idx < len(wm.cs2_anim_clips):
        return wm.cs2_anim_clips[idx]
    return None


# ----------------------------------------------------------------------------------------------
# Operators
# ----------------------------------------------------------------------------------------------

class CS2_OT_anim_reload(bpy.types.Operator):
    """Read the animation list from the game files again"""
    bl_idname = "cs2_anim.reload"
    bl_label = "Reload Game Animations"

    def execute(self, context):
        gd._vpk_cache.clear()
        gd._skel_cache.clear()
        fill_library()
        if _library_state["error"]:
            self.report({'ERROR'}, _library_state["error"])
            return {'CANCELLED'}
        self.report({'INFO'}, f"{len(_entries)} animations")
        return {'FINISHED'}


def timeline_owner(rig, skeleton, bake_to_rig=True):
    """Keep adding to the same stack, including a skeleton preview on an IK character."""
    if character_kind(rig, skeleton) == 'RIG':
        if library_action(rig) or any(timeline.clips(rig)):
            return rig
        if bake_to_rig and not (in_preview(skeleton) or library_action(skeleton) or any(timeline.clips(skeleton))):
            return rig
    return skeleton


def keyed_euler_bones(owner):
    """Never rewrite an existing user action or the rotation modes on other rigs."""
    euler = [pb for pb in owner.pose.bones if pb.rotation_mode not in ('QUATERNION', 'AXIS_ANGLE')]
    if not euler:
        return set()
    paths = set()
    for action, slot in rig_actions(owner):
        bag = anim_utils.action_get_channelbag_for_slot(action, slot) if slot else None
        if bag:
            paths.update(fc.data_path for fc in bag.fcurves if fc.data_path.endswith(".rotation_euler"))
    return {pb.name for pb in euler if pb.path_from_id("rotation_euler") in paths}


def apply_timeline(context, cp, rig, skeleton, placement, start_frame, blend_frames, bake_to_rig, set_range):
    scene = context.scene
    owner = timeline_owner(rig, skeleton, bake_to_rig)
    on_rig = owner != skeleton
    keep_euler = keyed_euler_bones(owner)
    fps = scene.render.fps / scene.render.fps_base
    frames = 1 + np.arange(cp.frames) * (fps / cp.clip.fps)
    current, subframe = scene.frame_current, scene.frame_subframe
    saved_pose = owner.get(RIG_POSE_KEY)
    follow = weapon_follow(owner) if on_rig else None
    muted = follow.mute if follow else False
    try:
        with timeline.recording(owner) as ad:
            if on_rig:
                action, last, _, _ = bake_clip_to_rig(context, cp, rig, skeleton, 1, keep_euler=keep_euler)
                duration = last - 1
            else:
                action, _ = bake_clip_to_skeleton(context, cp, skeleton, 1, keep_euler=keep_euler)
                duration = float(frames[-1]) - 1
            for weapon in held_weapons(skeleton):
                key_weapon_offset(context, weapon, cp, skeleton, owner, action, frames)
            strip = timeline.place(context, owner, ad, duration, placement, start_frame, blend_frames)
        if not on_rig and (character_kind(rig, skeleton) != 'PLAIN' or
                           any(c.name in grip_constraint_names() for pb in skeleton.pose.bones for c in pb.constraints)):
            mute_skeleton_constraints(skeleton, rig)
            skeleton[PREVIEW_ACTION_KEY] = action.name
        if set_range:
            scene.frame_start = min(scene.frame_start, math.floor(strip.frame_start))
            scene.frame_end = max(scene.frame_end, math.ceil(strip.frame_end))
        return strip
    except Exception:
        if follow:
            follow.mute = muted
        if saved_pose is None and RIG_POSE_KEY in owner:
            del owner[RIG_POSE_KEY]
        raise
    finally:
        scene.frame_set(current, subframe=subframe)


class CS2_OT_anim_apply(bpy.types.Operator):
    """Put the chosen game animation on the selected character (only this one clip is loaded)"""
    bl_idname = "cs2_anim.apply"
    bl_label = "Apply Animation"
    bl_options = {'REGISTER', 'UNDO'}

    set_range: bpy.props.BoolProperty(name="Set Scene Frame Range", default=True)
    clip_path: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})     # from the browser
    placement: bpy.props.EnumProperty(name="Placement", items=timeline.PLACEMENTS, options={'SKIP_SAVE'})
    start_frame: bpy.props.IntProperty(name="Start Frame", default=1, min=-1048574, max=1048574, options={'SKIP_SAVE'})
    blend_frames: bpy.props.IntProperty(name="Blend Frames", default=6, min=0, options={'SKIP_SAVE'})
    bake_to_rig: bpy.props.BoolProperty(
        name="Bake To IK RIG", default=True,
        description="Characters with IK RIG: key the clip on the rig controls (editable, sparse keys). "
                    "Off: play it on the skeleton with the rig switched off")

    @classmethod
    def poll(cls, context):
        return find_character(context)[1] is not None

    def execute(self, context):
        if self.clip_path:
            name = next((e[1] for e in _entries if e[0] == self.clip_path), os.path.basename(self.clip_path))
            item = type("Clip", (), {"path": self.clip_path, "name": name})
        else:
            item = selected_clip(context)
            if item is None:
                self.report({'WARNING'}, "Choose an animation in the list.")
                return {'CANCELLED'}
        rig, skeleton = find_character(context)
        try:
            vpk = None if item.path.lower().endswith(".cast") else open_game()[0]
            cp = load_clip_pose(vpk, item.path)
        except Exception as exc:  # noqa: BLE001
            self.report({'ERROR'}, f"Could not read {item.path}: {exc}")
            return {'CANCELLED'}
        if cp.clip.skeleton and 'worldmodel' not in cp.clip.skeleton:
            self.report({'ERROR'}, f"{item.name} is made for {cp.clip.skeleton}, not for agents.")
            return {'CANCELLED'}

        scene = context.scene
        for key in ("placement", "start_frame", "blend_frames"):
            if not self.properties.is_property_set(key):
                setattr(self, key, getattr(scene, "cs2_anim_" + key))
        if self.placement != 'REPLACE':
            try:
                strip = apply_timeline(context, cp, rig, skeleton, self.placement, self.start_frame,
                                       self.blend_frames, self.bake_to_rig, self.set_range)
            except Exception as exc:
                self.report({'ERROR'}, f"Could not add {item.name}: {exc}")
                return {'CANCELLED'}
            self.report({'INFO'}, f"{strip.name}: frames {strip.frame_start:g}–{strip.frame_end:g}, "
                                  f"blend in {strip.blend_in:g}, out {strip.blend_out:g}.")
            return {'FINISHED'}
        start = scene.frame_start
        owner = timeline_owner(rig, skeleton)
        queued = any(timeline.clips(owner))
        bake_to_rig = owner != skeleton if queued else self.bake_to_rig
        if in_preview(skeleton):
            end_preview(skeleton, keep_weapon_pose=False)
        kind = character_kind(rig, skeleton)
        fps = scene.render.fps / scene.render.fps_base
        frames = np.array([start + f * fps / cp.clip.fps for f in range(cp.frames)])
        add = " (additive clip, shown over the bind pose)" if cp.clip.additive else ""
        if kind == 'RIG' and bake_to_rig:
            t0 = time.time()
            if not queued:
                remove_action(skeleton)
            ad = rig.animation_data_create()
            enabled = ad.use_nla
            try:
                if queued:
                    ad.use_nla = False
                action, last, samples, keys = bake_clip_to_rig(context, cp, rig, skeleton, start,
                                                               keep_euler=keyed_euler_bones(rig) if queued else None)
            finally:
                ad.use_nla = enabled
            for weapon in held_weapons(skeleton):
                key_weapon_offset(context, weapon, cp, skeleton, rig, action, frames)
            if self.set_range:
                scene.frame_end = max(last, scene.frame_end if queued else start + 1)
            scene.frame_set(scene.frame_current)
            self.report({'INFO'}, f"{item.name}: baked to the IK RIG, {last - start + 1} frames, "
                                  f"{keys} keys instead of {samples} ({time.time() - t0:.1f} s){add}.")
            return {'FINISHED'}
        if kind == 'RIG' and library_action(rig) is not None:
            restore_rig_pose(rig)
            resume_weapon_follow(context, rig, keep_world=False)
        action, last = bake_clip_to_skeleton(context, cp, skeleton, start,
                                              keep_euler=keyed_euler_bones(skeleton) if queued else ())
        if kind != 'PLAIN' or any(c.name in grip_constraint_names() for pb in skeleton.pose.bones for c in pb.constraints):
            mute_skeleton_constraints(skeleton, rig)
            skeleton[PREVIEW_ACTION_KEY] = action.name
        for weapon in held_weapons(skeleton):
            key_weapon_offset(context, weapon, cp, skeleton, skeleton, action, frames)
        if self.set_range:
            scene.frame_end = max(last, scene.frame_end if queued else start + 1)
        scene.frame_set(scene.frame_current)
        extra = "  It plays on the skeleton: pick a frame and press Pose Rig From This Frame." if kind == 'RIG' else ""
        self.report({'INFO'}, f"{item.name}: {cp.frames} frames, {cp.clip.duration:.2f} s{add}.{extra}")
        return {'FINISHED'}


class CS2_OT_anim_pose_from_frame(bpy.types.Operator):
    """Keep the pose of the current frame: the IK RIG (or Basic IK) takes it over, the animation is removed"""
    bl_idname = "cs2_anim.pose_from_frame"
    bl_label = "Pose From This Frame"
    bl_options = {'REGISTER', 'UNDO'}

    insert_keyframes: bpy.props.BoolProperty(name="Insert Keyframes", default=False,
                                             description="Key the posed controls on this frame")

    @classmethod
    def poll(cls, context):
        rig, skeleton = find_character(context)
        return skeleton is not None and character_action(rig, skeleton) is not None

    def execute(self, context):
        rig, skeleton = find_character(context)
        if character_kind(rig, skeleton) == 'RIG' and library_action(rig) is not None:
            # baked on the rig: drop the keys, the controls keep the pose of this frame
            context.view_layer.update()
            kept = {pb.name: pb.matrix_basis.copy() for pb in rig.pose.bones}
            kept_offsets = {w.name: current_weapon_offset(w) for w in held_weapons(skeleton)}
            remove_action(rig)
            for name, m in kept.items():
                rig.pose.bones[name].matrix_basis = m
            if RIG_POSE_KEY in rig:
                del rig[RIG_POSE_KEY]
            for weapon in held_weapons(skeleton):
                stop_weapon_animation(weapon, keep_pose=True)
                settle_weapon_offset(weapon, rig, skeleton, kept_offsets.get(weapon.name))
            resume_weapon_follow(context, rig, keep_world=True)
            if self.insert_keyframes:
                for pb in rig.pose.bones:
                    pkg().keyframe_pose_bone(pb)
            self.report({'INFO'}, "Pose of this frame kept on the IK RIG, animation removed.")
            return {'FINISHED'}
        context.view_layer.update()
        targets = skeleton_pose_now(context, skeleton)
        kind = character_kind(rig, skeleton)
        end_preview(skeleton, keep_weapon_pose=True)
        if kind == 'PLAIN':
            apply_static_pose(skeleton, targets)
        else:
            pose_character(context, rig, skeleton, targets, parts="all")
        if self.insert_keyframes:
            owner = rig if kind == 'RIG' else skeleton
            for pb in owner.pose.bones:
                pkg().keyframe_pose_bone(pb)
        dp, da = pose_residual(context, skeleton, {k: v for k, v in targets.items() if k in ('hand_l', 'hand_r', 'ankle_l', 'ankle_r', 'head_0', 'pelvis')})
        self.report({'INFO'}, f"Pose kept ({'IK RIG' if kind == 'RIG' else kind.title()}); hands/feet off by {dp * 2.54:.1f} cm, {da:.1f}°")
        return {'FINISHED'}


class CS2_OT_anim_stop(bpy.types.Operator):
    """Remove the game animation from the character and give it back to its rig"""
    bl_idname = "cs2_anim.stop"
    bl_label = "Remove Animation"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        rig, skeleton = find_character(context)
        return skeleton is not None and character_action(rig, skeleton) is not None

    def execute(self, context):
        rig, skeleton = find_character(context)
        owner = rig if library_action(rig) else skeleton
        if any(timeline.clips(owner)):
            remove_action(owner)
            context.scene.frame_set(context.scene.frame_current)
            self.report({'INFO'}, "Active animation removed. NLA clips are playing.")
            return {'FINISHED'}
        if character_kind(rig, skeleton) == 'RIG' and library_action(rig) is not None:
            restore_rig_pose(rig)      # the pose the rig had before the clip
            for weapon in held_weapons(skeleton):
                stop_weapon_animation(weapon, keep_pose=False)
                settle_weapon_offset(weapon, rig, skeleton)
            resume_weapon_follow(context, rig, keep_world=False)
        end_preview(skeleton, keep_weapon_pose=False)
        self.report({'INFO'}, "Animation removed.")
        return {'FINISHED'}


class CS2_OT_anim_remove_last(bpy.types.Operator):
    """Remove only the top agent clip from the NLA stack"""
    bl_idname = "cs2_anim.remove_last"
    bl_label = "Remove Last Clip"
    bl_options = {'UNDO'}

    def execute(self, context):
        rig, skeleton = find_character(context)
        owner = timeline_owner(rig, skeleton)
        clips = list(timeline.clips(owner))
        if not clips or owner.animation_data.use_tweak_mode:
            self.report({'WARNING'}, "Select an agent with NLA clips and exit Tweak Mode.")
            return {'CANCELLED'}
        track, strip = clips[-1]
        action = strip.action
        track.strips.remove(strip)
        if not track.strips:
            owner.animation_data.nla_tracks.remove(track)
        if not action.users:
            bpy.data.actions.remove(action)
        if len(clips) == 1 and not owner.animation_data.action:
            if owner != skeleton:
                restore_rig_pose(owner)
                resume_weapon_follow(context, rig, keep_world=False)
            else:
                end_preview(skeleton, keep_weapon_pose=False)
        context.scene.frame_set(context.scene.frame_current)
        return {'FINISHED'}


def selected_weapon_and_character(context):
    weapons, agents = selection.candidates(context)
    return selection.unique(weapons), selection.unique(agents, default=(None, None))


def held_character(context):
    """Drop/reset act on the actual owner even during a transfer selection."""
    weapon, pair = selected_weapon_and_character(context)
    if weapon and weapon.get(WEAPON_KEY) and weapon.parent:
        return find_character(context, weapon.parent)
    return pair


class CS2_OT_weapon_attach(bpy.types.Operator):
    """Put the selected weapon in the hands of the selected character like in the game:
    right hand on the grip, left hand on the weapon (its IK control stays free; the round-arrow
    button puts it back on the weapon after you move the right hand)"""
    bl_idname = "cs2_weapon.attach"
    bl_label = "Weapon In Hands"
    bl_options = {'REGISTER', 'UNDO'}

    grip_left: bpy.props.BoolProperty(name="Left Hand On Weapon", default=True)
    fingers: bpy.props.BoolProperty(name="Grip Fingers", default=True)
    weapon_name: bpy.props.EnumProperty(name="Weapon", items=selection.weapon_items, options={'SKIP_SAVE'})
    agent_name: bpy.props.EnumProperty(name="Agent", items=selection.agent_items, options={'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        if context.mode not in {'OBJECT', 'POSE'}:
            cls.poll_message_set("Use Object Mode or Pose Mode")
            return False
        return any(selection.candidates(context))

    def invoke(self, context, event):
        weapons, agents = selection.candidates(context, scene_fallback=True)
        if weapons and agents and (len(weapons) > 1 or len(agents) > 1):
            self.weapon_name = sorted(weapons)[0]
            self.agent_name = sorted(agents)[0]
            return context.window_manager.invoke_props_dialog(self, width=350)
        return self.execute(context)

    def draw(self, context):
        for prop in ('weapon_name', 'agent_name', 'grip_left', 'fingers'):
            if self.properties.is_property_set(prop) or prop in ('grip_left', 'fingers'):
                self.layout.prop(self, prop)

    def execute(self, context):
        weapons, agents = selection.candidates(context, scene_fallback=True)
        weapon = selection.unique(weapons, self.weapon_name if self.properties.is_property_set('weapon_name') else '')
        rig, skeleton = selection.unique(agents, self.agent_name if self.properties.is_property_set('agent_name') else '',
                                         (None, None))
        if weapon is None or skeleton is None:
            self.report({'WARNING'}, "Select one world weapon or knife and one CS2 agent.")
            return {'CANCELLED'}
        try:
            grip = attach_weapon(context, weapon, rig, skeleton, self.grip_left and two_hands_wanted(context), self.fingers)
        except Exception as exc:  # noqa: BLE001
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        selection.select(context, rig, context.mode == 'POSE')
        self.report({'INFO'}, f"{grip.skel_name} in the hands of {skeleton.name} (grip from {os.path.basename(grip.clip_path).split('.vnmclip')[0]}).")
        return {'FINISHED'}


class CS2_OT_weapon_detach(bpy.types.Operator):
    """Take the weapon out of the character's hands (it stays where it is)"""
    bl_idname = "cs2_weapon.detach"
    bl_label = "Drop Weapon"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return bool(held_weapons(held_character(context)[1]))

    def execute(self, context):
        rig, skeleton = held_character(context)
        for w in held_weapons(skeleton):
            detach_weapon(context, w, rig, skeleton)
        return {'FINISHED'}


class CS2_OT_weapon_reset_grip(bpy.types.Operator):
    """Put the left hand back on the held weapon (game grip, fingers too); the weapon stays where it is"""
    bl_idname = "cs2_weapon.reset_grip"
    bl_label = "Hands Back On Weapon"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return bool(held_weapons(held_character(context)[1]))

    def execute(self, context):
        rig, skeleton = held_character(context)
        for w in held_weapons(skeleton):
            put_hands_on_weapon(context, w, rig, skeleton, weapon_grip_for(w), grip_left=two_hands_wanted(context))
        return {'FINISHED'}


# ----------------------------------------------------------------------------------------------
# UI
# ----------------------------------------------------------------------------------------------

def draw_timeline(layout, context):
    """Shared by the sidebar list and the browser's cs2_anim.apply call."""
    scene = context.scene
    col = layout.column(align=True)
    col.prop(scene, "cs2_anim_placement", text="Placement")
    if scene.cs2_anim_placement == 'FRAME':
        col.prop(scene, "cs2_anim_start_frame")
    if scene.cs2_anim_placement != 'REPLACE':
        col.prop(scene, "cs2_anim_blend_frames")
    rig, skeleton = find_character(context)
    if skeleton:
        clips = list(timeline.clips(timeline_owner(rig, skeleton)))
        if clips:
            strip = clips[-1][1]
            row = col.row(align=True)
            row.label(text=f"{len(clips)} · {strip.frame_start:g}–{strip.frame_end:g}  {strip.name}", icon='NLA')
            row.operator(CS2_OT_anim_remove_last.bl_idname, text="", icon='X')


class VIEW3D_PT_cs2_anim_library(bpy.types.Panel):
    bl_label = "Animation Library (CS2)"
    bl_idname = "VIEW3D_PT_cs2_anim_library"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "CS2 Asset Manager"
    bl_order = 4

    def draw(self, context):
        layout = self.layout
        wm = context.window_manager
        rig, skeleton = find_character(context)

        box = layout.box()
        if skeleton is None:
            box.label(text="Select a character", icon='INFO')
        else:
            kind = character_kind(rig, skeleton)
            box.label(text=f"{skeleton.name.split('/')[-1].split('.vmdl')[0]}  ({ {'RIG': 'IK RIG', 'BASIC': 'Basic IK', 'PLAIN': 'no rig'}[kind]})", icon='ARMATURE_DATA')

        draw_timeline(layout, context)
        row = layout.row()
        row.scale_y = 1.3
        row.operator("cs2_anim.browser", text="Animation Browser", icon='WINDOW')

        if not _entries:
            if _library_state["error"]:
                layout.label(text=_library_state["error"], icon='ERROR')
                layout.operator(CS2_OT_anim_reload.bl_idname, icon='FILE_REFRESH')
            else:
                layout.label(text="Reading the game animation list…", icon='TIME')
                request_library_fill()
            return

        if not wm.cs2_anim_clips:
            request_list_refill()   # another .blend was opened: its window manager has an empty list
        layout.prop(wm, "cs2_anim_search", text="", icon='VIEWZOOM')
        row = layout.row()
        row.enabled = not wm.cs2_anim_search.strip()
        row.prop(wm, "cs2_anim_category", text="")
        layout.template_list("CS2_UL_anim_clips", "", wm, "cs2_anim_clips", wm, "cs2_anim_clip_index", rows=8)
        row = layout.row(align=True)
        row.scale_y = 1.3
        row.enabled = selected_clip(context) is not None
        row.operator(CS2_OT_anim_apply.bl_idname, icon='PLAY')
        row.operator(CS2_OT_anim_reload.bl_idname, text="", icon='FILE_REFRESH')

        action = character_action(rig, skeleton) if skeleton is not None else None
        if action is not None:
            sub = layout.box()
            on_rig = rig is not None and rig is not skeleton and action == library_action(rig)
            sub.label(text=action.name + ("  (on IK RIG)" if on_rig else ""), icon='ACTION')
            if in_preview(skeleton):
                sub.label(text="Rig is off while the clip plays", icon='INFO')
            col = sub.column(align=True)
            col.scale_y = 1.2
            label = "Pose Rig From This Frame" if character_kind(rig, skeleton) != 'PLAIN' and not on_rig else "Keep This Frame As Pose"
            col.operator(CS2_OT_anim_pose_from_frame.bl_idname, text=label, icon='POSE_HLT')
            col.operator(CS2_OT_anim_stop.bl_idname, icon='X')


def draw_weapon_buttons(layout, context, hands=True):
    """Rows for the weapon box of the main panel: Two Hands / One Hand (weapons only), put in
    the hands of the selected character, hands back on the grip, drop."""
    if hands:
        row = layout.row(align=True)
        row.prop(context.scene, "cs2_weapon_hands", expand=True)
    row = layout.row(align=True)
    row.scale_y = 1.2
    row.operator(CS2_OT_weapon_attach.bl_idname, text="Weapon In Hands", icon='HAND')
    row.operator(CS2_OT_weapon_reset_grip.bl_idname, text="", icon='LOOP_BACK')
    row.operator(CS2_OT_weapon_detach.bl_idname, text="", icon='X')


classes = (
    CS2AnimClip,
    CS2_UL_anim_clips,
    CS2_OT_anim_reload,
    CS2_OT_anim_apply,
    CS2_OT_anim_pose_from_frame,
    CS2_OT_anim_stop,
    CS2_OT_anim_remove_last,
    CS2_OT_weapon_attach,
    CS2_OT_weapon_detach,
    CS2_OT_weapon_reset_grip,
    CS2_OT_add_fist_controls,
    VIEW3D_PT_cs2_anim_library,
)


HANDLERS = ("depsgraph_update_post", "undo_post", "redo_post", "load_post")


def register():
    for cls in classes:
        bpy.utils.register_class(cls)
    for name in HANDLERS:
        getattr(bpy.app.handlers, name).append(_forget_characters)
    wm = bpy.types.WindowManager
    wm.cs2_anim_clips = bpy.props.CollectionProperty(type=CS2AnimClip)
    wm.cs2_anim_clip_index = bpy.props.IntProperty(name="Animation")
    wm.cs2_anim_category = bpy.props.EnumProperty(name="Category", items=category_items, update=on_filter_change)
    wm.cs2_anim_search = bpy.props.StringProperty(
        name="Search", description="Words to look for in every category (e.g. 'ak walk', 'death', 'celebrate')",
        options={'TEXTEDIT_UPDATE'}, update=on_filter_change)
    scene = bpy.types.Scene
    scene.cs2_anim_placement = bpy.props.EnumProperty(name="Placement", items=timeline.PLACEMENTS, options=set())
    scene.cs2_anim_start_frame = bpy.props.IntProperty(name="Start Frame", default=1, min=-1048574,
                                                       max=1048574, options=set())
    scene.cs2_anim_blend_frames = bpy.props.IntProperty(
        name="Blend Frames", default=6, min=0, soft_max=60, options=set(),
        description="Crossfade where clips overlap, including the return to an underlying clip. Zero cuts directly")
    from . import cs2_browser, cs2_scene, cs2_skins
    cs2_browser.register()
    cs2_scene.register()
    cs2_skins.register()


def unregister():
    from . import cs2_browser, cs2_scene, cs2_skins
    cs2_skins.unregister()
    cs2_scene.unregister()
    cs2_browser.unregister()
    for name in HANDLERS:
        lst = getattr(bpy.app.handlers, name)
        if _forget_characters in lst:
            lst.remove(_forget_characters)
    wm = bpy.types.WindowManager
    del wm.cs2_anim_search
    del wm.cs2_anim_category
    del wm.cs2_anim_clip_index
    del wm.cs2_anim_clips
    del bpy.types.Scene.cs2_anim_placement
    del bpy.types.Scene.cs2_anim_start_frame
    del bpy.types.Scene.cs2_anim_blend_frames
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
