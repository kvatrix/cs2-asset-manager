"""First-person sleeves: one key per distinct mesh/material combination."""
from functools import lru_cache
from math import pi
from pathlib import Path
from zlib import crc32

import bpy
from mathutils import Color, Matrix

from . import cs2_gamedata as gd, game_assets, game_rig


# Never derive the saved RNA number from the visible list or the game mapping.
# Slots 0–11 are the original Viewmodel enum, including the two local Heavy
# and Jumpsuit entries. Keep new families in their own numbered ranges.
_LEGACY = ('NONE', 'sleeve_ctm_diver', 'sleeve_ctm_fbi', 'sleeve_ctm_gendarmerie',
           'sleeve_ctm_sas', 'sleeve_ctm_st6_variante', 'sleeve_ctm_swat_variante',
           'sleeve_balkan', 'sleeve_balkan_variantf', 'sleeve_tm_heavy',
           'sleeve_tm_jumpsuit', 'sleeve_tm_professional')
NUMBERS = {key: i for i, key in enumerate(_LEGACY)}
TITLES = {'NONE': 'None'}
GAME = {}


def _entry(number, key, title, agent=''):
    key = 'sleeve_' + key
    NUMBERS.setdefault(key, number)
    TITLES[key] = title
    if agent:
        GAME[key] = (title, agent.partition('_var')[0] + '/' + agent)


def _variants(number, family, title, letters):
    stem = 'balkan' if family == 'tm_balkan' else family
    for letter in letters:
        suffix = '_variant' + letter
        _entry(number + ord(letter) - ord('a'), stem + suffix,
               title + ' ' + letter.upper(), family + suffix)


_entry(1, 'ctm_diver', 'CT / Diver', 'ctm_diver_varianta')
_entry(2, 'ctm_fbi', 'CT / FBI', 'ctm_fbi')
_entry(12, 'ctm_fbi_dark', 'CT / FBI Dark', 'ctm_fbi_variantb')
_entry(13, 'ctm_fbi_gray', 'CT / FBI Gray', 'ctm_fbi_varianth')
_entry(14, 'ctm_fbi_green', 'CT / FBI Green', 'ctm_fbi_variantg')
_entry(15, 'ctm_fbi_light_green', 'CT / FBI Light Green', 'ctm_fbi_variantf')
_entry(3, 'ctm_gendarmerie', 'CT / Gendarmerie', 'ctm_gendarmerie_varianta')
_entry(16, 'ctm_heavy', 'CT / Heavy CT')
_entry(4, 'ctm_sas', 'CT / SAS', 'ctm_sas')
_variants(20, 'ctm_sas', 'CT / SAS', 'fg')
_variants(40, 'ctm_st6', 'CT / ST6', 'egjklmn')
_variants(60, 'ctm_swat', 'CT / SWAT', 'efghijk')
_entry(7, 'balkan', 'T / Balkan')
# Agent I uses F's exact sleeve. The old, unlettered Balkan mesh is local only.
_variants(80, 'tm_balkan', 'T / Balkan', 'fghjkl')
_entry(9, 'tm_heavy', 'T / Heavy T')
_entry(10, 'tm_jumpsuit', 'T / Jumpsuit')
_entry(17, 'tm_jungle_raider_varianta', 'T / Jungle Raider A', 'tm_jungle_raider_varianta')
_entry(18, 'tm_jungle_vare_armpad', 'T / Jungle Arm Pad')
# These short sleeves use the agent's body material, not a sleeve_*.vmat.
_variants(100, 'tm_leet', 'T / Leet', 'abcdefghjk')
_entry(19, 'tm_phoenix', 'T / Phoenix', 'tm_phoenix')
_variants(120, 'tm_phoenix', 'T / Phoenix', 'abcdfghi')
_entry(11, 'tm_professional', 'T / Professional', 'tm_professional_vari')
_entry(140, 'tm_professional_watch_bronze', 'T / Watch Bronze', 'tm_professional_varf4')
_entry(141, 'tm_professional_watch_gold', 'T / Watch Gold', 'tm_professional_varf')
_entry(142, 'tm_professional_watch_silver', 'T / Watch Silver', 'tm_professional_varf1')


def enum_item(key, title, description):
    # Reserve the high range for custom local exports, even across restarts.
    number = NUMBERS.get(key, 0x40000000 | (crc32(key.encode()) & 0x3fffffff))
    return key, title, description, 0, number


@lru_cache(maxsize=2)
def _available(archive, revision):
    index = gd.VPK(archive, {'vmdl_c'}).entries
    return frozenset(key for key, (_, agent) in GAME.items()
                     if f'agents/models/{agent}.vmdl_c' in index)


def game_keys():
    archive = game_assets.archive()
    if archive:
        try:
            return _available(archive, game_assets.revision(archive))
        except (OSError, ValueError):
            pass
    return frozenset()


_SAS = {'sleeve_ctm_sas_variantf': 'ukmtp', 'sleeve_ctm_sas_variantg': 'variantg'}


def _sas_color(path, key):
    return next(path.parent.glob(f'sleeve_sas_{_SAS[key]}_color*.png'), None)


def local_models(arms=None, agents=None, root=None):
    """Resolve both MultiRig layouts and the decompiled agent library."""
    libraries = [agents] if agents else []
    views = [arms] if arms else []
    bases = [root] if root else []
    if arms:
        bases.extend([arms.parent, arms.parent.parent])
    if agents:
        bases.extend(agents.parents[2:4])
    for base in dict.fromkeys(bases):
        views.extend((base / 'Arms', base / '1 view' / 'Arms'))
        for folder in (base, base / 'no anims'):
            libraries.append(folder / 'characters no anim' / 'characters' / 'models')
    models = {}
    for folder in dict.fromkeys(views):
        for side in ('CT', 'T'):
            for path in sorted((folder / side / 'Sleeves').glob('*/*.gl*')):
                if path.suffix.lower() in {'.gltf', '.glb'} and path.is_file():
                    models.setdefault(path.stem, (f'{side} / {path.parent.name}', path))
    for folder in dict.fromkeys(libraries):
        for path in sorted(folder.glob('*/sleeve/sleeve_*.gl*')):
            if path.suffix.lower() in {'.gltf', '.glb'} and path.is_file():
                side = 'CT' if path.parent.parent.name.startswith('ctm_') else 'T'
                models.setdefault(path.stem, (f'{side} / {path.stem[7:]}', path))
    # MultiRig stores SAS F/G as two extra albedos for one glTF. The .blend
    # references those same external PNGs, sharing the normal and ORM maps.
    if 'sleeve_ctm_sas' in models:
        base = models['sleeve_ctm_sas'][1]
        for key in _SAS:
            if key not in models and _sas_color(base, key):
                models[key] = (TITLES[key], base)
    return models


def apply_material(mesh, path, key):
    # VRF 6/8 exported these tint factors in 8-bit sRGB instead of linear
    # glTF space. VRF 21 already supplies the correct linear multiplier.
    if key.startswith(('sleeve_ctm_fbi', 'sleeve_ctm_diver')) and not game_assets.is_game_path(path):
        for node in mesh.active_material.node_tree.nodes:
            if node.type == 'MIX' and node.label == 'Color Factor':
                color = next(i for i in node.inputs if i.type == 'RGBA' and i.name == 'B')
                rgb = color.default_value[:3]
                if all(abs(c * 255 - round(c * 255)) < .001 for c in rgb):
                    color.default_value = (*Color(rgb).from_srgb_to_scene_linear(), 1)
    if key not in _SAS or path.stem != 'sleeve_ctm_sas':
        return
    color = _sas_color(path, key)
    material = mesh.active_material
    node = next((n for n in material.node_tree.nodes if n.type == 'TEX_IMAGE'
                 and n.image and 'sleeve_sas_color' in n.image.filepath.lower()), None)
    if not color or not node:
        raise ValueError(f'Missing SAS color map: {TITLES[key]}')
    image = bpy.data.images.load(str(color), check_existing=True)
    if not image.packed_file:
        image.pack()
    node.image = image
    material.name = key


def _arm_weights(mesh, rig, legacy):
    """Agent shirt cuffs can include spine, neck and shoulder weights.

    Viewmodels have no torso. Transfer just the unsupported influences to
    the corresponding arm so these vertices follow it instead of stretching
    to the standing agent's rest pose. Legacy rigs start at the elbow.
    """
    available = {b.name.lower() for b in rig.data.bones}
    groups = mesh.vertex_groups
    unsupported = {g.index for g in groups if g.name.lower() not in available}
    for vertex in mesh.data.vertices:
        missing = [(a.group, a.weight) for a in vertex.groups if a.group in unsupported]
        if not missing:
            continue
        side = 'L' if vertex.co.x >= 0 else 'R'
        anchor = ('arm_lower_' if legacy else 'arm_upper_') + side
        for index, weight in missing:
            name = groups[index].name
            target = name[:-1] if legacy and name.endswith('_TWIST1') and name.startswith('arm_lower_') else anchor
            groups[target].add([vertex.index], weight, 'ADD')
            groups[index].remove([vertex.index])


def _to_legacy(context, arm, rig, meshes):
    # Inverse of the modern hand axis conversion. Keep the game mesh's X
    # split for visibility masks; the parent supplies the local scene basis.
    scale = Matrix.Scale(1 / .0254, 4)
    arm.data.transform(scale)
    arm.matrix_basis = rig.matrix_basis
    for mesh in meshes:
        mesh.data.transform(scale, shape_keys=True)
    objects = context.view_layer.objects
    active = objects.active
    try:
        objects.active = arm
        arm.select_set(True)
        bpy.ops.object.mode_set(mode='EDIT')
        try:
            bones = arm.data.edit_bones
            for bone in bones:
                bone.use_connect = False
            for bone in bones:
                name = bone.name.lower()
                if name.startswith('arm_lower_'):
                    axis = 'X' if name.startswith('arm_lower_l') else 'Y'
                    if name.endswith('_twist'):
                        bone.translate(bones[bone.name[:-6]].head - bone.head)
                elif name.endswith('_r') and name.startswith(('hand_', 'finger_')):
                    axis = 'Z'
                else:
                    continue
                bone.matrix = bone.matrix @ Matrix.Rotation(pi, 4, axis)
        finally:
            bpy.ops.object.mode_set(mode='OBJECT')
    finally:
        objects.active = active


def prepare(context, arm, rig, path, key):
    meshes = [o for o in arm.children_recursive if o.type == 'MESH']
    if not meshes:
        raise ValueError('No sleeve meshes')
    modern = bool(rig.get('cs2_game_item'))
    if game_assets.is_game_path(path):
        for mesh in meshes:
            _arm_weights(mesh, rig, not modern)
        if not modern:
            _to_legacy(context, arm, rig, meshes)
    elif modern:
        game_rig.adapt_bare(context, arm)
        # A sleeve-only twist can be a root, unlike the bare hand rig.
        targets = {b.name.lower(): b.name for b in rig.pose.bones}
        for bone in arm.pose.bones:
            if not bone.parent and bone.name.lower().endswith('_twist'):
                con = bone.constraints.new('COPY_LOCATION')
                con.target, con.subtarget = rig, targets[bone.name.lower()[:-6]]
                con.owner_space = con.target_space = 'POSE'
    for mesh in meshes:
        apply_material(mesh, path, key)
        mesh['cs2_vm_sleeve'] = key
    return meshes
