"""blender -b --factory-startup --python-exit-code 1 -P tests/glove_finishes.py -- D:/3d_cs2

Requires the Windows build, CS2, no anims/arms and 1 view/CS2_MultiRig_V2.blend.
"""
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

import addon_utils
import bpy
import numpy as np

root = Path(sys.argv[sys.argv.index('--') + 1]).resolve()
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
addon = addon_utils.enable('CS2_ASSET_MANAGER_FULL_V3', default_set=True)
prefs = addon.get_addon_preferences()
view = addon.cs2_viewmodel
gloves = view.gloves
vm = bpy.context.scene.cs2_vm


def select(family, name):
    assert bpy.ops.cs2_vm.select_gloves(glove_id=family, skin=name) == {'FINISHED'}
    assert gloves.current_key(vm) == family + ':' + name


def hands(family, heuristic='BLENDER'):
    path = view._hands_path(family)
    assert addon.import_gltf(str(path), bone_heuristic=heuristic) == {'FINISHED'}
    return next(o for o in bpy.context.selected_objects if o.type == 'MESH')


def check_color(mesh, family):
    data = list(mesh.data.materials)
    gloves.ensure_hard_knuckle(mesh, family)
    slot = next(s for s in mesh.material_slots if s.name.startswith('glove_hardknuckle'))
    mat = slot.material
    gloves.ensure_hard_knuckle(mesh, family)
    assert slot.material == mat and data == list(mesh.data.materials)
    bsdf = next(n for n in mat.node_tree.nodes if n.type == 'BSDF_PRINCIPLED')
    image = bsdf.inputs['Base Color'].links[0].from_node.image
    px = np.empty(len(image.pixels), np.float32)
    image.pixels.foreach_get(px)
    rgb = px.reshape(-1, 4)[:, :3].mean(axis=0, dtype=np.float64)
    expected = (.337, .308, .229) if family == 'glove_hardknuckle' else (.30, .30, .30)
    assert np.allclose(rgb, expected, atol=.015), (family, rgb)
    print('PASS', prefs.asset_source, family, rgb.round(3))


def check_finishes(mesh, family, names):
    original = list(mesh.data.materials)
    indices = [i for i, mat in enumerate(original) if mat.name.startswith(family + '_')]
    assert len(indices) == 2
    patterned = 0
    for name in names:
        select(family, name)
        mat = mesh.material_slots[indices[0]].material
        assert all(s.material == (mat if i in indices else original[i])
                   for i, s in enumerate(mesh.material_slots)), name
        group, pattern, damage = gloves._controls(mat)
        assert group and damage, name
        patterned += int(bool(pattern))
        mappings = [n for n in (pattern, damage) if n]
        start = [tuple(n.inputs['Location'].default_value) for n in mappings]
        mesh.cs2_vm_glove_seed = 427
        mesh.cs2_vm_glove_wear = .73
        assert abs(group.inputs['Damage Amount'].default_value - .73) < 1e-5, name
        assert all(tuple(n.inputs['Location'].default_value) != uv for n, uv in zip(mappings, start)), name
        mesh.cs2_vm_glove_seed = 0
        assert [tuple(n.inputs['Location'].default_value) for n in mappings] == start, name

    # A missing override must be repairable by selecting the same tile again.
    mesh.material_slots[indices[1]].material = None
    select(family, names[-1])
    assert mesh.material_slots[indices[0]].material == mesh.material_slots[indices[1]].material
    duplicate = mesh.copy()
    bpy.context.scene.collection.objects.link(duplicate)
    duplicate.cs2_vm_glove_wear = .1
    assert duplicate.material_slots[indices[0]].material != mesh.material_slots[indices[0]].material
    select(family, '')
    assert [s.material for s in mesh.material_slots] == original
    return patterned


with TemporaryDirectory() as cache:
    prefs.game_cache = cache
    prefs.asset_source = 'GAME'
    prefs.assets_root = prefs.gloves_base_path = ''
    assert not gloves.finish_library() and len(gloves.gallery()[0]) == 13
    for family in gloves._HARD_KNUCKLE:
        check_color(hands(family, 'TEMPERANCE'), family)
    prefs.gloves_base_path = str(root / 'no anims' / 'arms')
    for source in ('GAME', 'LOCAL'):
        prefs.asset_source = source
        entries, icons = gloves.gallery()
        assert len(entries) == len(icons) == 85
        patterned = finishes = 0
        for family in (*gloves._PLAIN, *gloves._HARD_KNUCKLE, *gloves._FAMILIES):
            names = [key.split(':', 1)[1] for key, _, _ in entries
                     if key.startswith(family + ':') and not key.endswith(':')]
            select(family, names[0] if names else '')
            mesh = hands(family)
            mesh['cs2_vm_gloves'] = family
            vm.parts.add().object = mesh
            if family in gloves._HARD_KNUCKLE:
                check_color(mesh, family)
            elif names:
                patterned += check_finishes(mesh, family, names)
                finishes += len(names)
            vm.parts.clear()
        assert (patterned, finishes) == (55, 72)
        print(f'PASS {source}: {len(entries)} entries, {patterned} pattern + {finishes-patterned} wear seeds')
