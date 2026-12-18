"""Discover file-backed Viewmodel clips and retarget them when placed."""
from dataclasses import dataclass
from functools import lru_cache
from hashlib import blake2b
from math import isfinite
from pathlib import Path, PurePosixPath
from struct import error as StructError
from time import monotonic
from types import SimpleNamespace
import zipfile
from zlib import error as ZlibError

import bpy
import numpy as np
from bpy_extras import anim_utils
from mathutils import Matrix, Quaternion, Vector

from . import cs2_anim as anim, cs2_gamedata as gd, cs2_vm_clips as clips, game_rig


FOLDERS = {"glock18": "glock", "sg556": "sg553", "hkp2000": "p2000",
           "m4a1_silencer": "m4a1s", "knife_default_ct": "knife_ct", "knife_default_t": "knife_t"}
SKELETON = "animation/skeletons/characters/viewmodel.vnmskel"
MAX_MEMBER_SIZE = 16 * 1024 * 1024
READ_ERRORS = (LookupError, OSError, RuntimeError, TypeError, ValueError, StructError, ZlibError, zipfile.BadZipFile)
if gd.zstandard is not None:
    READ_ERRORS += (gd.zstandard.ZstdError,)


@dataclass(frozen=True)
class Source:
    path: Path
    member: str
    idle: str
    duration: float
    fingerprint: str = ''


def _archives():
    addon = bpy.context.preferences.addons.get(anim.ADDON)
    prefs = addon.preferences if addon else None
    # RNA evaluates all the clip fields several times in one panel redraw.
    # Rescan automatically for new ZIPs, immediately when a Setup path changes.
    custom = bpy.path.abspath(getattr(prefs, 'maza_path', ''))
    extra_dir = bpy.path.abspath(getattr(prefs, 'csgo_packs_path', ''))
    return _archive_paths(custom, extra_dir, bpy.utils.user_resource('CONFIG'), int(monotonic()))


@lru_cache(maxsize=2)
def _archive_paths(custom, extra_dir, config, _second):
    paths = []
    if custom:
        paths.append(Path(custom))
    folders = []
    if extra_dir:
        folders.append(Path(extra_dir))
    if config:
        folders.append(Path(config) / 'cs2_asset_manager_v3' / 'animation_packs')
    for folder in folders:
        try:
            paths.extend(sorted(folder.glob('*.zip')))
        except OSError:
            continue
    unique = {}
    for path in paths:
        try:
            real = path.resolve()
        except (OSError, RuntimeError):
            real = path
        unique.setdefault(real, path)
    return tuple(unique.values())


@lru_cache(maxsize=64)
def _index(path, stamp, size):
    """Only keep relative member names. Never unpack files into the scene or add-on."""
    catalog = {}
    with zipfile.ZipFile(path) as archive:
        for info in archive.infolist():
            member = PurePosixPath(info.filename)
            parts = member.parts
            if (member.suffix != '.vnmclip_c' or 'cycles' not in parts or 'viewmodel' not in parts
                    or info.file_size > MAX_MEMBER_SIZE):
                continue
            folder = parts[parts.index('cycles') + 1]
            catalog.setdefault(folder, []).append(info.filename)
    if not catalog:
        raise ValueError("No Viewmodel clips found in the local CS:GO ZIP")
    return catalog


def _model(rig):
    return gd.weapon_skeleton_name(Path(rig.get(anim.MODEL_PATH_KEY, '')).stem)


def _skeletons(vpk, model):
    return gd.skeleton(vpk, SKELETON), gd.skeleton(vpk, f"animation/skeletons/weapons/{model}.vnmskel")


def _member_data(archive, member):
    if archive.getinfo(member).file_size > MAX_MEMBER_SIZE:
        raise ValueError("Oversized CS:GO animation")
    return archive.read(member)


def _read_clip(data, skeleton, item):
    clip = gd.Clip(gd.resource_data(data))
    secondary = _secondary(clip, item)
    if len(clip.settings) != len(skeleton.bones) or len(secondary.settings) != len(item.bones):
        raise ValueError("Animation pack and installed skeletons do not match")
    return clip


def _secondary(clip, item):
    secondary = next((s for s in clip.secondary if s.skeleton == item.name), None)
    if (clip.skeleton != SKELETON or not secondary or secondary.num_frames != clip.num_frames or
            clip.num_frames > 10000 or not isfinite(clip.duration)):
        raise ValueError("Incompatible Viewmodel tracks")
    return secondary


@lru_cache(maxsize=64)
def _catalog(path, stamp, size, model, skeleton, item, needs_idle):
    members = sorted(_index(path, stamp, size).get(FOLDERS.get(model, model), ()))
    idle = min((m for m in members if PurePosixPath(m).stem.startswith(('idle_', 'idle1_'))),
               key=lambda m: len(PurePosixPath(m).stem), default=None)
    if not members or (needs_idle and not idle):
        return ()
    suffix = '_' + PurePosixPath(idle).stem.split('_', 1)[1] if idle else ''
    result = []
    with zipfile.ZipFile(path) as archive:
        if needs_idle:
            _read_clip(_member_data(archive, idle), skeleton, item)
        for member in members:
            key = PurePosixPath(member).stem.removesuffix(suffix)
            if not clips._usable(key):
                continue
            try:
                data = _member_data(archive, member)
                clip = _read_clip(data, skeleton, item)
            except READ_ERRORS:
                continue
            fingerprint = blake2b(data, digest_size=16).hexdigest()
            result.append(('csgo_' + key, Source(path, member, idle, (clip.num_frames - 1) / clip.fps, fingerprint)))
    return tuple(result)


@lru_cache(maxsize=64)
def _game_catalog(path, model, imported):
    """Local GLBs may omit clips available for the same skeleton in CS2."""
    vpk = gd.game_vpk(path)
    _, item = _skeletons(vpk, model)
    members = [(name.removeprefix(clips.PREFIX), member) for name, member in game_rig._clips(vpk, model)]
    idle = next((member for name, member in members if name == 'idle'), None)
    if not idle:
        return {}
    result = {}
    for key, member in members:
        if key in imported or not clips._usable(key):
            continue
        try:
            clip = gd.load_clip(vpk, member)
            _secondary(clip, item)
        except READ_ERRORS:
            continue
        result[key] = Source(Path(path), member, idle, (clip.num_frames - 1) / clip.fps)
    return result


def catalog(rig, imported=()):
    """Return compatible metadata only; never unpack or create Blender data here."""
    model = _model(rig)
    sources = {}
    status = ''
    if not model:
        return sources, status
    game_rig_import = bool(rig.get('cs2_game_item'))
    try:
        archives = _archives()
    except (AttributeError, OSError, RuntimeError):
        archives = []
    try:
        game_path = anim.game_vpk_path() if archives or not game_rig_import else ''
    except (OSError, KeyError, RuntimeError):
        game_path = ''
    if game_path and not game_rig_import:
        try:
            sources.update(_game_catalog(game_path, model, tuple(sorted(imported))))
        except READ_ERRORS:
            pass
    seen = set()
    for path in archives:
        try:
            stat = path.stat()
            folders = _index(path, stat.st_mtime_ns, stat.st_size)
            if not folders.get(FOLDERS.get(model, model)):
                continue
        except READ_ERRORS:
            status = "CS:GO ZIP unavailable · Setup"
            continue
        if not game_path:
            return sources, "CS:GO needs game skeletons · Setup"
        try:
            skeleton, item = _skeletons(gd.game_vpk(game_path), model)
        except READ_ERRORS:
            continue
        try:
            needs_idle = not game_rig_import
            catalog = _catalog(path, stat.st_mtime_ns, stat.st_size, model, skeleton, item, needs_idle)
            if not needs_idle and not set(s.lower() for s in skeleton.bones).issubset(
                    b.name.lower() for b in rig.data.bones):
                continue
            for key, source in catalog:
                identity = key, source.fingerprint
                if identity in seen:
                    continue
                seen.add(identity)
                if key in sources or key in imported:
                    key += clips.PACK_VARIANT + source.fingerprint
                sources[key] = source
        except READ_ERRORS:
            status = "Incompatible local CS:GO ZIP"
    return sources, status if not any(k.startswith('csgo_') for k in sources) else ''


def _pose(clip, skeleton):
    pos, rot = gd.model_space(clip, skeleton)[:2]
    return SimpleNamespace(clip=clip, skel=skeleton, mp=pos, mr=rot, frames=len(pos))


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
    p, q = gd.model_space(_secondary(cp.clip, item), item)[:2]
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


def action(rig, key, source, fps):
    """Create just the selected clip. The caller adopts or removes the new Action."""
    is_csgo = key.startswith('csgo_')
    order = anim.depth_order(rig)
    on_game_rig = rig.get('cs2_game_item')
    try:
        vpk = gd.game_vpk(anim.game_vpk_path() if is_csgo else str(source.path))
        skeleton, item = _skeletons(vpk, _model(rig))
        if is_csgo:
            with zipfile.ZipFile(source.path) as archive:
                data = _member_data(archive, source.member)
                if blake2b(data, digest_size=16).hexdigest() != source.fingerprint:
                    raise ValueError("The clip has changed since indexing")
                clip = _read_clip(data, skeleton, item)
                idle = None if on_game_rig else _read_clip(_member_data(archive, source.idle), skeleton, item)
        else:
            clip = gd.load_clip(vpk, source.member)
            idle = gd.load_clip(vpk, source.idle)
        cp = _pose(clip, skeleton)
        if on_game_rig:
            by_name = {bone.name.lower(): bone.name for bone in order}
            names = [by_name[n.lower()] for n in skeleton.bones]
            samples = game_rig._samples(cp, names, item, order, rig)
        else:
            reference = _idle_pose(rig, order)
            bind = next(_local_frames(_pose(idle, skeleton), item, order))
            correction = {name: mat.inverted() @ reference[name] for name, mat in bind.items()}
            samples = _local_samples(cp, item, rig, order, correction)
    except READ_ERRORS:
        game = "local CS:GO" if is_csgo else "CS2"
        raise ValueError(f"Could not read the selected {game} clip") from None
    action = bpy.data.actions.new(clips.PREFIX + key)
    try:
        slot = game_rig._write(action, rig, np.arange(cp.frames) * (fps / cp.clip.fps), samples)
    except Exception:
        bpy.data.actions.remove(action)
        raise
    return action, slot


class CS2VM_OT_maza(bpy.types.Operator):
    """Open the Viewmodel clip chooser"""
    bl_idname = "cs2_vm.load_csgo"
    bl_label = "Choose Viewmodel Clip"
    bl_options = {'INTERNAL'}

    def execute(self, context):
        return bpy.ops.cs2_vm.choose_clip('INVOKE_DEFAULT')
