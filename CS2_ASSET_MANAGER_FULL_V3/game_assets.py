"""V3 game import bridge. Only Blender's main thread touches RNA."""
from functools import lru_cache, wraps
from pathlib import Path
import hashlib
import json
import os
import subprocess
import sys
import time
import uuid

import bpy
from . import cs2_gamedata as gd
from . import cs2_vm_slots as slots

TOOLS = Path(__file__).parent / "tools"
SOURCES = (
    ('AUTO', 'Auto', 'Use each local model when available, otherwise extract it from CS2'),
    ('GAME', 'Game', 'Read models from the installed CS2 and reuse the converted files'),
    ('LOCAL', 'Local', 'Use only the configured folders for model imports'),
)
SLEEVES = {
    'sleeve_ctm_diver': ('CT / Diver', 'ctm_diver/ctm_diver_varianta'),
    'sleeve_ctm_fbi': ('CT / FBI', 'ctm_fbi/ctm_fbi'),
    'sleeve_ctm_gendarmerie': ('CT / Gendarmerie', 'ctm_gendarmerie/ctm_gendarmerie_varianta'),
    'sleeve_ctm_sas': ('CT / SAS', 'ctm_sas/ctm_sas'),
    'sleeve_ctm_st6_variante': ('CT / ST6', 'ctm_st6/ctm_st6_variante'),
    'sleeve_ctm_swat_variante': ('CT / SWAT', 'ctm_swat/ctm_swat_variante'),
    'sleeve_balkan': ('T / Balkan', 'tm_balkan/tm_balkan_variantg'),
    'sleeve_balkan_variantf': ('T / Balkan F', 'tm_balkan/tm_balkan_variantf'),
    'sleeve_tm_professional': ('T / Professional', 'tm_professional/tm_professional_varf'),
}
_jobs = {}
_waiting = None
_batch = False


class Pending(Exception):
    """The operator can retry without side effects on the next timer tick."""


def prefs():
    return bpy.context.preferences.addons[__package__].preferences


def mode():
    return prefs().asset_source


def inherit_library(settings):
    """Only fill empty library fields; keep V3 preferences independent."""
    if not settings or settings.assets_root:
        return
    parent = Path(__file__).resolve().parent.parent
    for module in ('CS2_ASSET_MANAGER_FULL_V2', 'CS2_ASSET_MANAGER_FULL'):
        path = parent / module / 'addon_prefs.json'
        try:
            saved = json.loads(path.read_bytes())
        except (OSError, ValueError):
            continue
        if not isinstance(saved, dict):
            continue
        for field in ('agent_base_path', 'gloves_base_path', 'weapons_base_path', 'knife_base_path',
                      'cod_anims_path', 'mw2_anims_path'):
            if field in ('cod_anims_path', 'mw2_anims_path') and settings.is_property_set(field):
                continue  # An explicitly empty path disables that section in V3.
            value = saved.get(field)
            if (not getattr(settings, field) and isinstance(value, str) and
                    Path(value).is_absolute() and os.path.isdir(value)):
                setattr(settings, field, value)


def bare_arms():
    """Modern VPK gloves only contain the exposed skin, not whole hands."""
    p = prefs()
    folders = []
    if p.gloves_base_path:
        arms = Path(bpy.path.abspath(p.gloves_base_path))
        folders.extend((arms / 'bare_arms', arms / 'Shared', arms,
                        arms.parent.parent / '1 view' / 'Arms' / 'Shared'))
    if p.assets_root:
        base = Path(bpy.path.abspath(p.assets_root))
        folders.extend((base / '1 view' / 'Arms' / 'Shared', base / 'Arms' / 'Shared', base / 'Shared'))
    if p.agent_base_path:
        folders.append(Path(bpy.path.abspath(p.agent_base_path)) / 'shared' / 'arms' / 'bare_arms')
    for folder in folders:
        for ext in ('.gltf', '.glb'):
            path = folder / ('v_bare_arms' + ext)
            if path.is_file() and (ext == '.glb' or path.with_suffix('.bin').is_file()):
                return path
    raise ValueError('Bare Arms needs the local v_bare_arms model. Set Assets Folder or the glove path in Preferences.')


def cache_dir():
    custom = prefs().game_cache
    if custom:
        return Path(bpy.path.abspath(custom)) / 'CS2AssetManagerV3'
    return Path(os.environ.get('LOCALAPPDATA') or bpy.utils.user_resource('CONFIG')) / 'CS2AssetManagerV3'


@lru_cache(maxsize=4)
def _find(hint):
    return gd.find_game_vpk(hint)


def data_archive():
    # The clip picker and shader panel can ask several times per redraw.
    # Share Steam discovery with model imports, including invalidation in Setup.
    return _find(bpy.path.abspath(prefs().cs2_game_path))


def archive():
    path = data_archive()
    return path if path and Path(path).name.lower() == 'pak01_dir.vpk' else ''


def sleeve_items():
    if not archive():
        return []
    return [(k, v[0], k + '.gltf') for k, v in SLEEVES.items()]


def changed(settings, context):
    _find.cache_clear()
    am = sys.modules[__package__]
    if not am._loading_prefs and hasattr(bpy.types.Scene, "cs2_vm"):
        am.cs2_viewmodel.refresh_sleeves()
        if context and context.window_manager:
            wm = context.window_manager
            am.cs2_legacy_agents.filter_changed(wm, context)
            if settings.asset_source == 'GAME' and not wm.my_previews_enum:
                wm.my_previews_enum = 'ctm_fbi.png'
        gd._vpk_cache.clear()
        gd._skel_cache.clear()
        for module, attrs in (('cs2_skins', ('_pak', '_catalog', '_compmats', '_paints')),
                              ('cs2_scene', ('_maps', '_lighting'))):
            mod = sys.modules.get(__package__ + '.' + module)
            for name in attrs:
                obj = getattr(mod, name, None)
                if isinstance(obj, dict):
                    obj.clear()
                    if name == '_maps':
                        obj['list'] = None


def _resource(local, kind, key):
    if kind in {'agent', 'weapon', 'knife'}:
        if not local.suffix or not local.parent.name:
            raise ValueError(f'Unknown {kind}: {key}')
        if kind == 'agent' and local.stem.startswith('tm_jumpsuit'):
            raise ValueError('This agent needs a local model. Choose Auto or Local.')
        prefix = {'agent': 'agents/models', 'weapon': 'weapons/models',
                  'knife': 'weapons/models/knife'}[kind]
        stem = f'{prefix}/{local.parent.name}/{local.stem}'
    elif kind == 'sleeve':
        if key not in SLEEVES:
            raise ValueError(f'No game sleeve for {key}. Use the Local folder.')
        stem = 'agents/models/' + SLEEVES[key][1]
    elif kind in {'world_glove', 'glove'}:
        if key == 'glove_hardknuckle_black':
            stem = 'agents/models/ctm_fbi/ctm_fbi'
        else:
            stem = f'agents/models/shared/arms/{key}/{key}'
    else:
        raise ValueError(f'Unknown model type: {kind}')
    return stem + '.vmdl_c'


def _valid(folder, model):
    try:
        checks = json.loads((folder / 'ready.json').read_bytes())
        return bool(checks) and model.is_file() and all(
            (folder / f).stat().st_size == length for f, length in checks)
    except (OSError, ValueError, TypeError):
        return False


def is_game_path(path):
    return Path(path).is_relative_to(cache_dir() / 'models')


def _library(filepath, heuristic):
    major, minor = bpy.app.version[:2]
    scene = bpy.context.scene
    rate = scene.render.fps / scene.render.fps_base
    return Path(filepath).with_name(f'blender-{major}.{minor}-v2-{heuristic}-{scene.unit_settings.scale_length:g}-{rate:.6g}.blend')


def store_import(filepath, heuristic, data):
    """Cache pristine objects before the operator changes materials or poses."""
    if not any(obj.type == 'ARMATURE' for obj in data):
        return
    for obj in data:
        if obj.type == 'ARMATURE' and Path(filepath).stem.startswith('weapon_'):
            obj['cs2_game_item'] = True
            obj['cs2_game_resource'] = obj.name
        if obj.type == 'MESH' and heuristic == 'BLENDER':
            obj['cs2_game_limb'] = True
    if heuristic != 'BLENDER' or not Path(filepath).stem.startswith('weapon_'):
        _store(_library(filepath, heuristic), data)


def store_rig(filepath, rig):
    """Keep NLA and bind data, never the active camera or scene controls."""
    data = {rig, *rig.children_recursive}
    parent = rig.parent
    rig.parent = None
    try:
        _store(_library(filepath, 'BLENDER'), data)
    finally:
        rig.parent = parent


def _store(library, data):
    temp = library.with_name(f'.{uuid.uuid4().hex}.blend')
    try:
        bpy.data.libraries.write(str(temp), data, path_remap='ABSOLUTE', compress=False)
        os.replace(temp, library)
    except (RuntimeError, OSError):
        temp.unlink(missing_ok=True)


def append_cached(filepath, heuristic):
    library = _library(filepath, heuristic)
    if not library.is_file():
        return False
    context = bpy.context
    before = set(bpy.data.images)
    try:
        with bpy.data.libraries.load(str(library), link=False) as (src, dst):
            dst.objects = src.objects
    except (OSError, RuntimeError):
        return False
    objects = [obj for obj in dst.objects if obj]
    if not objects:
        return False
    # Only reuse pristine texture files; geometry, materials and animation
    # stay independently editable for every instance.
    def key(image):
        return (bpy.path.abspath(image.filepath), image.colorspace_settings.name, image.alpha_mode)
    shared = {key(i): i for i in before if i.source == 'FILE' and i.filepath and not
              (i.is_dirty or i.packed_file or i.library)}
    for image in set(bpy.data.images) - before:
        other = shared.get(key(image))
        if other and not image.packed_file:
            image.user_remap(other)
            bpy.data.images.remove(image)
    for obj in context.selected_objects:
        obj.select_set(False)
    for obj in objects:
        context.scene.collection.objects.link(obj)
    context.view_layer.update()
    for obj in objects:
        obj.select_set(True)
    context.view_layer.objects.active = next((o for o in objects if o.type == 'ARMATURE'), objects[0])
    return True


def revision(vpk):
    st = os.stat(vpk)
    return f'{vpk}:{st.st_size}:{st.st_mtime_ns}'


def resolve(local_path, kind, key, *, source=None):
    local = Path(bpy.path.abspath(str(local_path)))
    source = source or mode()
    if source != 'GAME' and local.is_absolute() and local.suffix.lower() in ('.gltf', '.glb'):
        if local.is_file():
            return str(local)
        alternate = local.with_suffix('.glb' if local.suffix.lower() == '.gltf' else '.gltf')
        if alternate.is_file():
            return str(alternate)
    if source == 'LOCAL':
        raise ValueError(f'Local model missing: {local.name}. Check Assets Folder.')
    vpk = archive()
    if not vpk or not os.path.isfile(vpk):
        _find.cache_clear()
        raise ValueError('CS2 not found. Set CS2 Game Folder or choose Local.')
    resource = _resource(local, kind, key)
    schema = 6 if kind == 'agent' else 5
    identity = f'VRF21.2:{schema}:{revision(vpk)}:{kind}:{key}:{resource}'
    folder = cache_dir() / 'models' / hashlib.sha256(identity.encode()).hexdigest()[:24]
    result = folder / local.with_suffix('.gltf').name
    return convert(vpk, resource, kind, result)


def convert(vpk, resource, kind, result):
    folder = result.parent
    job = _jobs.get(folder)
    if job is None:
        if _valid(folder, result):
            return str(result)
        if folder.exists():
            # Keep damaged exports for recovery without treating them as hits.
            folder.rename(folder.with_name(f'{folder.name}.incomplete-{uuid.uuid4().hex}'))
        worker = TOOLS / 'cs2-assets.exe'
        if not worker.is_file() or not (TOOLS / 'Source2Viewer-CLI.exe').is_file():
            raise ValueError('Game tools missing. Install the Windows x64 release ZIP.')
        job = subprocess.Popen([str(worker), vpk, resource, kind, str(folder), result.name],
                               stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                               creationflags=subprocess.CREATE_NO_WINDOW)
        _jobs[folder] = job
    if job.poll() is None and (_batch or not bpy.app.background):
        raise Pending(result.stem)
    _, err = job.communicate()
    del _jobs[folder]
    if job.returncode or not _valid(folder, result):
        raise ValueError(err.decode('utf8', 'replace').strip()[:250] or f'Incomplete export: {result.stem}')
    return str(result)


def together(*getters):
    # Start independent conversions on the same tick (model, hands, sleeves).
    global _batch
    pending, paths = [], []
    _batch = True
    try:
        for get in getters:
            try:
                paths.append(get())
            except Pending as exc:
                pending.append(str(exc))
    finally:
        _batch = False
    if pending:
        if bpy.app.background:
            return [get() for get in getters]
        raise Pending(', '.join(pending))
    return paths


def _snapshot(context):
    scene = context.scene
    vm = slots.active(scene)
    p = prefs()
    return (scene.as_pointer(), context.mode, context.active_object, mode(), p.cs2_game_path,
            p.game_cache, p.assets_root, p.agent_base_path, p.legacy_agents_path, p.gloves_base_path,
            p.weapons_base_path, p.knife_base_path, context.window_manager.my_previews_enum,
            scene.weapon_enum, scene.knife_enum, scene.gloves_enum, scene.cs2_item_tab,
            vm.path_from_id(), vm.model, vm.gloves, vm.sleeves, vm.root, vm.camera, scene.camera)


def _release(op, context):
    global _waiting
    if _waiting is not None:
        context.window_manager.event_timer_remove(_waiting[0])
        context.workspace.status_text_set(None)
        _waiting = None
        if context.area:
            context.area.tag_redraw()


def _modal(op, context, event):
    if not _waiting:
        return {'CANCELLED'}
    if event.type == 'ESC':
        _release(op, context)
        _notify_browser({'CANCELLED'})
        return {'CANCELLED'}
    if event.type != 'TIMER':
        return {'PASS_THROUGH'}
    if _snapshot(context) != _waiting[1] or time.monotonic() - _waiting[2] > 120:
        _release(op, context)
        op.report({'WARNING'}, 'Import cancelled: selection changed or timed out')
        return {'CANCELLED'}
    try:
        result = op.execute(context)
        if result != {'RUNNING_MODAL'}:
            _notify_browser(result)
        return result
    except Exception:
        _release(op, context)
        raise


def _notify_browser(result):
    browser = sys.modules.get(__package__ + '.cs2_browser')
    if browser and browser._browser.wearable:
        browser._browser.message = 'Applied' if result == {'FINISHED'} else 'Import cancelled'
        browser._redraw_browser()


def bind_operators(*modules):
    if _before_load not in bpy.app.handlers.load_pre:
        bpy.app.handlers.load_pre.append(_before_load)
    for module in modules:
        for cls in vars(module).values():
            if isinstance(cls, type) and getattr(getattr(cls, 'execute', None), '_deferred', False):
                cls.modal = _modal
                cls.cancel = _release


def deferred(fn):
    @wraps(fn)
    def execute(self, context):
        global _waiting
        if _waiting and _waiting[3] != self.as_pointer():
            self.report({'WARNING'}, 'Another import is in progress. Esc to cancel.')
            return {'CANCELLED'}
        try:
            result = fn(self, context)
        except Pending as exc:
            if not _waiting:
                wm = context.window_manager
                timer = wm.event_timer_add(0.06, window=context.window)
                _waiting = (timer, _snapshot(context), time.monotonic(), self.as_pointer())
                wm.modal_handler_add(self)
                context.workspace.status_text_set(f'Preparing {exc}   •   Esc to cancel')
                if context.area:
                    context.area.tag_redraw()
            return {'RUNNING_MODAL'}
        except (ValueError, OSError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc))
            result = {'CANCELLED'}
        _release(self, context)
        return result
    execute._deferred = True
    return execute


def draw_status(layout):
    if _waiting:
        layout.label(text='Preparing model…   Esc to cancel', icon='TIME')
    elif mode() == 'GAME' and not archive():
        layout.label(text='Setup: choose CS2 folder', icon='ERROR')
    elif mode() == 'LOCAL' and not all(getattr(prefs(), field) for field in (
            'agent_base_path', 'gloves_base_path', 'weapons_base_path', 'knife_base_path')):
        layout.label(text='Setup: check local paths', icon='INFO')


@bpy.app.handlers.persistent
def _before_load(_):
    if _waiting:
        _release(None, bpy.context)


def shutdown():
    _before_load(None)
    if _before_load in bpy.app.handlers.load_pre:
        bpy.app.handlers.load_pre.remove(_before_load)
    _find.cache_clear()
