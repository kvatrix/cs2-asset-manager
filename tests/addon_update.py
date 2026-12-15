"""Blender 5 on Windows, from the repository root:

blender -b --factory-startup --disable-autoexec --offline-mode --python-exit-code 1 \
    -P tests/addon_update.py -- "D:/3d_cs2" [--prepare-only]
"""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from zipfile import ZipFile

import addon_utils
import bpy


SCRIPT = Path(__file__).resolve()
PROJECT = SCRIPT.parents[1]
PACKAGE = 'CS2_ASSET_MANAGER_FULL_V3'
UPDATER = PROJECT / PACKAGE / 'cs2_update.py'
FLAGS = ('-b', '--factory-startup', '--disable-autoexec', '--offline-mode', '--python-exit-code', '1')


def launch(args):
    # Blender caches resource paths at startup. The parent also owns cleanup:
    # Windows releases the loaded vm_motion.dll only after the worker exits.
    with tempfile.TemporaryDirectory(prefix='v3-update-test-') as directory:
        work = Path(directory)
        env = os.environ.copy()
        for key in ('BLENDER_USER_RESOURCES', 'BLENDER_USER_CONFIG', 'BLENDER_USER_SCRIPTS',
                    'BLENDER_USER_DATAFILES', 'BLENDER_USER_EXTENSIONS', 'LOCALAPPDATA', 'APPDATA'):
            folder = work / key
            folder.mkdir()
            env[key] = str(folder)
        env.update(TEMP=directory, TMP=directory, V31_UPDATE_WORKER=directory)
        subprocess.run([bpy.app.binary_path, *FLAGS, '-P', str(SCRIPT), '--', *args],
                       cwd=work, env=env, check=True)


def extract(parent, patch):
    parent.mkdir()
    source = min(patch, 1)
    with ZipFile(PROJECT / 'dist' / f'CS2_Asset_Manager_3.1.{source}_Windows_x64.zip') as archive:
        archive.extractall(parent)
    root = parent / PACKAGE
    init = root / '__init__.py'
    original = init.read_bytes()
    version = f'"version": (3, 1, {source})'.encode()
    assert original.count(version) == 1
    if patch != source:
        init.write_bytes(original.replace(version, f'"version": (3, 1, {patch})'.encode()))
    return root


def load_updater():
    spec = importlib.util.spec_from_file_location('updater_test', UPDATER)
    updater = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = updater
    spec.loader.exec_module(updater)
    return updater


def prepare_scene(addon, assets, work):
    prefs = addon.get_addon_preferences()
    prefs.asset_source = 'LOCAL'
    prefs.gloves_base_path = str(assets / 'no anims/arms')
    prefs.weapons_base_path = str(assets / 'no anims/weapons/models')
    prefs.game_cache = str(work / 'game cache')
    prefs.pose_library_path = str(work / 'poses')
    addon.save_preferences()

    scene = bpy.context.scene
    vm = addon.cs2_vm_slots.active(scene)
    vm.model, vm.gloves = 'pist9', 'glove_sporty'
    paths = addon.cs2_viewmodel._paths(vm.model, vm.gloves, vm.sleeves)
    assert len(paths) == 2 and all(p.suffix == '.gltf' and p.is_relative_to(assets) for p in paths), paths
    assert bpy.ops.cs2_vm.import_model() == {'FINISHED'}
    assert vm.rig.type == 'ARMATURE' and vm.bound == scene.camera
    assert any(p.object.type == 'MESH' and p.object.data.vertices for p in vm.parts)
    vm.clip = 'idle'
    assert bpy.ops.cs2_vm.clip(command='ADD') == {'FINISHED'}
    assert bpy.ops.wm.save_as_mainfile(filepath=str(work / 'open.blend'), relative_remap=False) == {'FINISHED'}
    # Unsaved edits must survive both activations, not just a reload of the .blend.
    scene.frame_set(17)
    scene['update_marker'] = 'unsaved'
    vm.bob_amount, vm.sway = .625, 1.375
    vm.root['Offset X'] = -2.0
    addon.cs2_viewmodel._hands(vm).cs2_vm_glove_seed = 29


def snapshot(addon):
    # Resolve all RNA again after unregister/register; never use stale wrappers.
    scene = bpy.context.scene
    vm = addon.cs2_vm_slots.active(scene)
    view = addon.cs2_viewmodel
    return {
        'file': bpy.data.filepath,
        'scene': (scene.as_pointer(), scene.name, scene.frame_current, scene['update_marker']),
        'objects': {obj.name: obj.as_pointer() for obj in scene.objects},
        'slot': scene.cs2_vm_slot,
        'bindings': tuple(obj.as_pointer() for obj in
                          (scene.camera, vm.bound, vm.root, vm.rig, vm.motion, vm.offset, vm.collection)),
        'parts': tuple(part.object.as_pointer() for part in vm.parts),
        'settings': (vm.model, vm.gloves, vm.bob_amount, vm.sway, vm.root['Offset X'],
                     view._hands(vm).cs2_vm_glove_seed),
        'timeline': [(s.action.name, s.frame_start, s.frame_end) for s in view.clips.timeline_strips(vm)],
    }


def check_live(root, version, paths, expected):
    assert addon_utils.check(PACKAGE) == (True, True)
    addon = sys.modules[PACKAGE]
    assert addon.bl_info['version'] == version, addon.bl_info
    assert Path(addon.__file__).resolve() == root / '__init__.py'
    assert str(root.parent) in sys.path
    for name, module in tuple(sys.modules.items()):
        if name.startswith(PACKAGE + '.'):
            assert Path(module.__file__).resolve().is_relative_to(root), name
    prefs = addon.get_addon_preferences()
    saved = json.loads((root / 'addon_prefs.json').read_bytes())
    for name, value in paths.items():
        assert getattr(prefs, name) == value, (name, getattr(prefs, name), value)
        assert saved[name] == value, (name, saved[name], value)
    actual = snapshot(addon)
    for key, value in expected.items():
        assert actual[key] == value, (key, actual[key], value)

    scene = bpy.context.scene
    vm = addon.cs2_vm_slots.active(scene)
    motion = addon.cs2_viewmodel.motion
    callbacks = [fn for fn in bpy.app.handlers.frame_change_post
                 if getattr(fn, '__module__', '') == motion.__name__ and fn.__name__ == 'preview']
    assert callbacks == [motion.preview], callbacks
    pose = tuple(vm.motion.location), tuple(vm.motion.rotation_euler)
    scene.frame_set(31)
    assert (tuple(vm.motion.location), tuple(vm.motion.rotation_euler)) != pose
    scene.frame_set(17)
    assert bpy.ops.cs2_vm.control(command='RESET') == {'FINISHED'}
    assert vm.bob_amount == vm.sway == 1.0
    vm.bob_amount, vm.sway = .625, 1.375
    assert snapshot(addon) == expected


def run(work, assets, prepare_only):
    assert Path(bpy.utils.user_resource('CONFIG')).resolve().is_relative_to(work)
    assert PACKAGE not in sys.modules and PACKAGE not in bpy.context.preferences.addons
    sys.dont_write_bytecode = True
    root = extract(work / 'installed', 0)
    staged = extract(work / 'staged', 1)
    sys.path.insert(0, str(root.parent))
    addon = addon_utils.enable(PACKAGE, default_set=True)
    assert addon and Path(addon.__file__).resolve() == root / '__init__.py'
    prepare_scene(addon, assets, work)
    paths = json.loads((root / 'addon_prefs.json').read_bytes())
    expected = snapshot(addon)
    assert expected['timeline'] and paths['asset_source'] == 'LOCAL'
    check_live(root, (3, 1, 0), paths, expected)
    print('PASS: isolated 3.1.0, local glTF Viewmodel, open scene, RNA and native motion', flush=True)
    if prepare_only:
        return

    updater = load_updater()
    updater.__package__ = PACKAGE
    updater._check_info(staged, '3.1.1')
    assert updater._probe(staged.parent).wait(timeout=90) == 0
    print('PASS: staged release metadata and Blender preflight', flush=True)
    good_init = (staged / '__init__.py').read_bytes()
    result_module = updater._activate(root, staged)
    assert result_module is sys.modules[PACKAGE]
    assert (root / '__init__.py').read_bytes() == good_init
    check_live(root, (3, 1, 1), paths, expected)
    print('PASS: live update 3.1.0 -> 3.1.1', flush=True)

    broken = extract(work / 'broken', 2)
    marker = work / 'import-attempted'
    # Fail late in package import. A stale submodule or unrelated I/O failure
    # must not count as a successful rollback.
    module = 'cs2_vm_settings.py'
    good_module = (root / module).read_bytes()
    with (broken / module).open('a', encoding='utf-8') as stream:
        stream.write(f'\nfrom pathlib import Path\nPath({str(marker)!r}).touch()\n'
                     'raise ImportError("intentional V3 update test failure")\n')
    try:
        updater._activate(root, broken)
    except Exception as exc:
        assert marker.is_file(), f'Failed before the intentional import error: {exc}'
    else:
        raise AssertionError('Broken update did not raise')
    assert (root / '__init__.py').read_bytes() == good_init
    assert (root / module).read_bytes() == good_module
    check_live(root, (3, 1, 1), paths, expected)
    print('PASS: import failure in 3.1.2 rolled back to live 3.1.1', flush=True)


if __name__ == '__main__':
    assert bpy.app.background and bpy.app.version[0] == 5 and not bpy.data.filepath
    assert '--factory-startup' in sys.argv and '--disable-autoexec' in sys.argv
    args = sys.argv[sys.argv.index('--') + 1:] if '--' in sys.argv else []
    prepare_only = '--prepare-only' in args
    if prepare_only:
        args.remove('--prepare-only')
    assert len(args) <= 1, 'Expected [assets root] [--prepare-only]'
    assets = Path(args[0]).resolve() if args else PROJECT.parent
    if 'V31_UPDATE_WORKER' in os.environ:
        run(Path(os.environ['V31_UPDATE_WORKER']), assets, prepare_only)
    else:
        launch([str(assets)] + (['--prepare-only'] if prepare_only else []))
