"""Local p_mazafakastrike pack -> muted firstperson tracks on a Blender VM."""
from functools import lru_cache
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
import zipfile

import bpy
import numpy as np
from bpy_extras import anim_utils
from mathutils import Matrix, Quaternion, Vector

from . import cs2_anim as anim, cs2_gamedata as gd, cs2_vm_clips as clips, game_rig
from . import cs2_vm_slots as slots


PACK = "p_mazafakastrike-CSGO-animations-for-CS2.zip"
FOLDERS = {"glock18": "glock", "sg556": "sg553", "hkp2000": "p2000",
           "m4a1_silencer": "m4a1s", "knife_default_ct": "knife_ct", "knife_default_t": "knife_t"}


def pack_path():
    custom = anim.prefs().maza_path
    if custom:
        return Path(bpy.path.abspath(custom))
    return Path(bpy.utils.user_resource('CONFIG')) / 'cs2_asset_manager_v3' / 'animation_packs' / PACK


@lru_cache(maxsize=4)
def _index(path, stamp, size):
    """Only keep relative member names. Never unpack files into the scene or add-on."""
    catalog = {}
    with zipfile.ZipFile(path) as archive:
        for info in archive.infolist():
            member = PurePosixPath(info.filename)
            parts = member.parts
            if member.suffix != '.vnmclip_c' or 'cycles' not in parts or 'viewmodel' not in parts:
                continue
            folder = parts[parts.index('cycles') + 1]
            catalog.setdefault(folder, []).append(info.filename)
    if not catalog:
        raise ValueError("No p_mazafakastrike Viewmodel clips found in this ZIP")
    return catalog


def _model(rig):
    return gd.weapon_skeleton_name(Path(rig.get(anim.MODEL_PATH_KEY, '')).stem)


def _members(path, model):
    stat = path.stat()
    return _index(path, stat.st_mtime_ns, stat.st_size).get(FOLDERS.get(model, model), ())


def _pose(archive, member, vpk, item):
    if archive.getinfo(member).file_size > 16 * 1024 * 1024:
        raise ValueError("Oversized animation: " + member)
    clip = gd.Clip(gd.resource_data(archive.read(member)))
    if (clip.skeleton != "animation/skeletons/characters/viewmodel.vnmskel" or
            len(clip.secondary) != 1 or clip.secondary[0].skeleton != item.name or
            clip.secondary[0].num_frames != clip.num_frames or clip.num_frames > 10000):
        raise ValueError("Unexpected Viewmodel tracks: " + member)
    skeleton = gd.skeleton(vpk, clip.skeleton)
    if len(clip.settings) != len(skeleton.bones) or len(clip.secondary[0].settings) != len(item.bones):
        raise ValueError("Animation pack and installed skeletons do not match")
    pos, rot = gd.model_space(clip, skeleton)[:2]
    return SimpleNamespace(path=member, clip=clip, skel=skeleton, mp=pos, mr=rot, frames=len(pos))


def _idle_pose(rig, order):
    """Evaluate the original Local idle without touching playback, NLA or the scene frame."""
    _, strip = clips._sources(rig)['idle']
    bag = anim_utils.action_get_channelbag_for_slot(strip.action, strip.action_slot)
    if bag is None:
        raise ValueError("Local Viewmodel idle has no curves")
    curves = {(fc.data_path, fc.array_index): fc.evaluate(strip.action_frame_start) for fc in bag.fcurves}
    out = {}
    for bone in order:
        base = rig.pose.bones[bone.name].path_from_id()
        loc = Vector([curves.get((base + '.location', i), 0.) for i in range(3)])
        rot = Quaternion([curves.get((base + '.rotation_quaternion', i), float(i == 0)) for i in range(4)])
        rest = bone.matrix_local
        if bone.parent:
            rest = out[bone.parent.name] @ bone.parent.matrix_local.inverted() @ rest
        out[bone.name] = rest @ Matrix.Translation(loc) @ rot.to_matrix().to_4x4()
    return out


def _local_frames(cp, item, order):
    """Map new model-space tracks to legacy glTF joints in inches."""
    p, q = gd.model_space(cp.clip.secondary[0], item)[:2]
    anchor = cp.skel.index['wpn']
    pos, rot = cp.mp[:, anchor:anchor+1], cp.mr[:, anchor:anchor+1]
    p, q = pos + gd.quat_rotate(rot, p), gd.quat_mul(rot, q)
    main = {name.lower(): i for i, name in enumerate(cp.skel.bones)}
    props = sorted(item.index, key=len, reverse=True)
    tracks = {}
    for bone in order:
        key = bone.name.lower()
        if key in main:
            tracks[bone.name] = cp.mp, cp.mr, main[key]
        else:
            slot = 'econ' if key == 'weapon_hand_r' else next(
                (n for n in props if key == n or key.endswith('_' + n)), None)
            if slot in item.index:
                tracks[bone.name] = p, q, item.index[slot]
    for f in range(cp.frames):
        yield {name: anim.src_matrix(pp[f, i], qq[f, i]) for name, (pp, qq, i) in tracks.items()}


def _local_samples(cp, item, rig, order, correction):
    samples = {}
    for f, source in enumerate(_local_frames(cp, item, order)):
        pose = {name: mat @ correction[name] for name, mat in source.items()}
        for side in 'lr':
            lower, hand = 'arm_lower_' + side, 'hand_' + side
            twist = lower + '_twist'
            if twist in rig.data.bones and lower in pose and hand in pose:
                bone = rig.data.bones[lower]
                rest = bone.matrix_local.inverted() @ rig.data.bones[hand].matrix_local
                relative = pose[lower].inverted() @ pose[hand]
                theta = anim.twist_angle((relative @ rest.inverted()).to_quaternion(), Vector((1, 0, 0)))
                offset = bone.matrix_local.inverted() @ rig.data.bones[twist].matrix_local
                pose[twist] = pose[lower] @ offset @ anim.rotation_about_x(theta / 3)
        for name, matrix in anim.basis_from_pose(rig, pose, order).items():
            if name not in samples:
                samples[name] = np.empty((cp.frames, 7))
            samples[name][f, :3] = matrix.translation
            samples[name][f, 3:] = matrix.to_quaternion()
    return samples


def load(context):
    vm = slots.active(context.scene)
    rig = vm.rig
    model = _model(rig)
    path = pack_path()
    members = _members(path, model)
    if not members:
        raise ValueError("The local CS:GO pack has no animations for " + model)
    ad = rig.animation_data
    if not ad or ad.use_tweak_mode:
        raise ValueError("Exit NLA Tweak Mode before loading clips")
    # Only the reference skeletons are read from the installed game.
    vpk = gd.game_vpk(anim.game_vpk_path())
    item = gd.skeleton(vpk, f"animation/skeletons/weapons/{model}.vnmskel")
    render = context.scene.render
    fps = render.fps / render.fps_base
    order = anim.depth_order(rig)
    by_name = {bone.name.lower(): bone.name for bone in order}
    idle = next((p for p in members if PurePosixPath(p).stem.startswith(('idle_', 'idle1_'))), None)
    if not idle:
        raise ValueError("Missing CS:GO reference pose")
    suffix = '_' + PurePosixPath(idle).stem.split('_', 1)[1]
    added, actions = [], []
    try:
        with zipfile.ZipFile(path) as archive:
            if not rig.get('cs2_game_item'):
                reference = _idle_pose(rig, order)
                bind = next(_local_frames(_pose(archive, idle, vpk, item), item, order))
                correction = {name: mat.inverted() @ reference[name] for name, mat in bind.items()}
            for member in sorted(members):
                key = 'csgo_' + PurePosixPath(member).stem.removesuffix(suffix)
                label = clips.PREFIX + key
                if ad.nla_tracks.get(label):
                    continue
                cp = _pose(archive, member, vpk, item)
                if rig.get('cs2_game_item'):
                    names = [by_name[n.lower()] for n in cp.skel.bones]
                    samples = game_rig._samples(cp, names, item, order, rig)
                else:
                    samples = _local_samples(cp, item, rig, order, correction)
                action = bpy.data.actions.new(label)
                actions.append(action)
                slot = game_rig._write(action, rig, np.arange(cp.frames) * (fps / cp.clip.fps), samples)
                track = ad.nla_tracks.new()
                added.append(track)
                track.name = label
                track.mute = True
                strip = track.strips.new(label, 1, action)
                strip.action_slot = slot
        if added:
            vm.clip = clips._key(actions[0])
        return len(added)
    except Exception:
        for t in added:
            ad.nla_tracks.remove(t)
        for action in actions:
            if not action.users:
                bpy.data.actions.remove(action)
        raise


class CS2VM_OT_maza(bpy.types.Operator):
    """Load compatible first-person clips from the local p_mazafakastrike ZIP"""
    bl_idname = "cs2_vm.load_csgo"
    bl_label = "Load CS:GO Animations"
    bl_options = {'UNDO'}

    @classmethod
    def poll(cls, context):
        return slots.active(context.scene).rig is not None

    def execute(self, context):
        try:
            count = load(context)
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        self.report({'INFO'}, f"CS:GO · {count} clips added" if count else "CS:GO clips already loaded")
        return {'FINISHED'}


def draw(layout, context):
    rig = slots.active(context.scene).rig
    try:
        count = len(_members(pack_path(), _model(rig)))
    except (OSError, ValueError, zipfile.BadZipFile):
        layout.prop(anim.prefs(), 'maza_path', text="CS:GO ZIP")
        return
    if not count:
        layout.label(text="CS:GO pack: no clips for this model", icon='INFO')
    elif sum(t.name.startswith('firstperson_csgo_') for t in rig.animation_data.nla_tracks) < count:
        layout.operator("cs2_vm.load_csgo", text=f"Load CS:GO · p_mazafakastrike ({count})", icon='FILE_FOLDER')
