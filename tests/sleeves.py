"""Blender 5.0 integration test with the full local library and CS2 installed.

blender -b --factory-startup --disable-autoexec --python-exit-code 1 \
    -P tests/sleeves.py -- --assets D:/3d_cs2 [--cache DIR] [--legacy DIR]

Optional legacy fixtures: GAME-303.blend and LOCAL-303.blend saved by 3.0.3
with the default Viewmodel, FBI sleeves, Mirror and Hide Left enabled.
"""
import argparse
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

import addon_utils
import bpy
import numpy as np


assert bpy.app.background and '--factory-startup' in sys.argv and not bpy.data.filepath
sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
addon = addon_utils.enable('CS2_ASSET_MANAGER_FULL_V3', default_set=True)
view = addon.cs2_viewmodel
ctx = bpy.context
prefs = addon.get_addon_preferences()


def catalog(mode, count):
    prefs.asset_source = mode
    view.refresh_sleeves()
    keys = [k for k, _, _ in view._sleeve_items]
    assert keys[0] == 'NONE' and len(keys) == len(set(keys)) == count + 1, (mode, keys)
    return keys[1:]


def check_previews(keys):
    images = []
    for key in keys:
        path = Path(addon.__file__).parent / 'previews' / 'sleeves' / (key + '.png')
        image = bpy.data.images.load(str(path))
        assert tuple(image.size) == (320, 320)
        pixels = np.empty(320 * 320 * 4, dtype=np.float32)
        image.pixels.foreach_get(pixels)
        rgba = pixels.reshape(320, 320, 4)
        alpha = rgba[:, :, 3]
        assert .05 < alpha.mean() < .9 and not alpha[[0, -1]].any() and not alpha[:, [0, -1]].any(), key
        # Compare downsampled pixels, not filenames, metadata or PNG bytes.
        thumb = rgba.reshape(20, 16, 20, 16, 4).mean(axis=(1, 3))
        for other, previous in images:
            assert np.abs(thumb - previous).mean() > .0001, (key, other)
        images.append((key, thumb))
        bpy.data.images.remove(image)
    print('PASS distinct Cycles thumbnails:', len(images))


def sleeve(vm):
    hands = view._hands(vm)
    return [p.object for p in vm.parts if p.object and p.object.type == 'MESH'
            and p.object.parent not in (vm.rig, hands.parent)]


def camera_points(vm, mesh):
    ev = mesh.evaluated_get(ctx.evaluated_depsgraph_get())
    for mask in (m for m in ev.modifiers if m.type == 'MASK'):
        assert mask.show_render == mask.show_viewport
    points = np.empty(len(ev.data.vertices) * 3, dtype=np.float32)
    ev.data.vertices.foreach_get('co', points)
    matrix = np.array(vm.bound.matrix_world.inverted() @ ev.matrix_world)
    return points.reshape(-1, 3) @ matrix[:3, :3].T + matrix[:3, 3]


def check_mirror(vm):
    # Relative projected X, not the sign of X: offset can put both hands
    # on the same side of the centre line. Check actual evaluated vertices.
    meshes = [view._hands(vm), *sleeve(vm)]
    assert len(meshes) == 2
    for mirror in (True, False):
        counts, position = [], []
        for left, right in ((True, False), (False, True), (True, True), (False, False)):
            vm.root['Left Hand'] = mirror
            vm.root['Hide Left'], vm.root['Hide Right'] = left, right
            vm.root.update_tag()
            ctx.view_layer.update()
            pts = [camera_points(vm, mesh) for mesh in meshes]
            counts.append(np.array([len(p) for p in pts]))
            if left != right:
                position.append(np.array([np.median(p[:, 0] / -p[:, 2]) for p in pts]))
        assert (position[0] > position[1]).all(), (mirror, position)
        assert not counts[2].any() and np.array_equal(counts[0] + counts[1], counts[3])
    # Optional anatomical lock must preserve the same vertices under reflection.
    # Mirror is below procedural sway in the transform stack.
    enabled, vm.enabled = vm.enabled, False
    assert bpy.ops.cs2_vm.control(command='HAND_LOCK') == {'FINISHED'}
    vm.root['Hide Right'] = True
    vm.root.update_tag()
    ctx.view_layer.update()
    before = [camera_points(vm, mesh) for mesh in meshes]
    vm.root['Left Hand'] = True
    vm.root.update_tag()
    ctx.view_layer.update()
    for mesh, pts in zip(meshes, before):
        assert len(pts) and np.allclose(camera_points(vm, mesh), pts * [-1, 1, 1], atol=1e-5)
    assert bpy.ops.cs2_vm.control(command='HAND_LOCK') == {'FINISHED'}
    vm.root['Left Hand'] = vm.root['Hide Right'] = False
    vm.enabled = enabled
    vm.root.update_tag()
    print('PASS Mirror: hands and sleeves', prefs.asset_source, bpy.data.filepath)


def check_import(mode, keys):
    prefs.asset_source = mode
    vm = ctx.scene.cs2_vm
    first = {'GAME': 'sleeve_ctm_swat_variantk', 'LOCAL': 'sleeve_ctm_sas_variantf',
             'AUTO': 'sleeve_tm_leet_varianta'}[mode]
    assert bpy.ops.cs2_vm.sleeves(key=first) == {'FINISHED'} and not vm.root
    assert bpy.ops.cs2_vm.import_model() == {'FINISHED'}
    assert sleeve(vm)[0].get('cs2_vm_sleeve') == first
    rig, hands = vm.rig, view._hands(vm)
    assert bool(rig.get('cs2_game_item')) == (mode == 'GAME')
    materials = set()
    for key in keys:
        assert bpy.ops.cs2_vm.sleeves(key=key) == {'FINISHED'}
        assert vm.sleeves == key and vm.rig == rig and view._hands(vm) == hands
        mesh, = sleeve(vm)
        assert mesh.get('cs2_vm_sleeve') == key
        assert all(m and m.node_tree for m in mesh.data.materials)
        names = tuple(sorted(m.name.partition('.')[0] for m in mesh.data.materials))
        assert names not in materials, (key, names)
        materials.add(names)
        if key.startswith('sleeve_ctm_swat'):
            assert len(names) == 2 and any(n.endswith('_gear') for n in names)
        if key == 'sleeve_tm_professional':
            assert names == ('sleeve_professional',)
        points = camera_points(vm, mesh)
        assert np.isfinite(points).all() and np.abs(points).max() < 1.5, (key, points.min(0), points.max(0))
        if key == 'sleeve_ctm_fbi':
            check_mirror(vm)
        bpy.data.orphans_purge(do_recursive=True)
    if mode == 'GAME':
        prefs.asset_source = 'AUTO'
        for key in ('sleeve_ctm_heavy', 'sleeve_tm_jungle_vare_armpad', 'sleeve_tm_jumpsuit',
                    'sleeve_balkan', 'sleeve_tm_heavy'):
            assert bpy.ops.cs2_vm.sleeves(key=key) == {'FINISHED'}
            assert vm.rig == rig and np.abs(camera_points(vm, sleeve(vm)[0])).max() < 1.5
    assert bpy.ops.cs2_vm.sleeves(key='NONE') == {'FINISHED'} and not sleeve(vm)
    assert bpy.ops.cs2_vm.control(command='REMOVE') == {'FINISHED'}
    print('PASS before/after import:', mode, len(keys))


def run(args, cache):
    prefs.game_cache = str(cache)
    prefs.gloves_base_path = str(args.assets / 'no anims' / 'arms')
    prefs.weapons_base_path = str(args.assets / 'no anims' / 'weapons' / 'models')
    prefs.agent_base_path = str(args.assets / 'no anims' / 'characters no anim' / 'characters' / 'models')
    local = catalog('LOCAL', 39)
    game = catalog('GAME', 54)
    auto = catalog('AUTO', 59)
    assert set(auto) == set(local) | set(game)
    check_previews(['NONE', *auto])
    vm = ctx.scene.cs2_vm
    for key in auto:
        vm.sleeves = key
        number = vm['sleeves']
        for mode in ('LOCAL', 'GAME', 'AUTO'):
            prefs.asset_source = mode
            assert vm.sleeves == key and vm['sleeves'] == number
    for mode, keys in [('LOCAL', local), ('GAME', game), ('AUTO', auto)]:
        check_import(mode, keys)
    if args.legacy:
        for mode in ('GAME', 'LOCAL'):
            prefs.asset_source = mode
            bpy.ops.wm.open_mainfile(filepath=str(args.legacy / f'{mode}-303.blend'))
            vm = ctx.scene.cs2_vm
            assert vm.sleeves == 'sleeve_ctm_fbi' and vm.root['Left Hand'] and vm.root['Hide Left']
            check_mirror(vm)


parser = argparse.ArgumentParser()
parser.add_argument('--assets', type=Path, required=True)
parser.add_argument('--cache', type=Path)
parser.add_argument('--legacy', type=Path)
args = parser.parse_args(sys.argv[sys.argv.index('--') + 1:])
with TemporaryDirectory() as temp:
    run(args, args.cache.resolve() if args.cache else temp)
