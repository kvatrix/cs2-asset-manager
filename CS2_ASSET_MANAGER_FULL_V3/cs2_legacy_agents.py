"""Local, compiled CS:GO agents in Blender's existing agent picker."""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
from zlib import crc32

import bpy
import bpy.utils.previews

from . import game_assets as assets


PREFIX = 'legacy_'
_NAME = re.compile(r'c?tm_[a-z0-9_]+')
_path = None
_checked = 0.
_stamp = None
_items = []
_models = {}
_icons = None
_combined = {}
_job = None
_error = ''
_selection = ''


def title(identifier):
    name = identifier.removesuffix('.png').lower()
    prefix = 'CS:GO · ' if name.startswith(PREFIX) else ''
    family = name.removeprefix(PREFIX).split('_', 1)[-1]
    family = family.replace('pro_var', 'professional_var').replace('phoenix03', 'phoenix')
    family = re.sub(r'_var(?:iant)?([a-z0-9]+)$', lambda m: ' ' + m[1].upper(), family)
    words = family.replace('_', ' ').split()
    return prefix + ' '.join(w.upper() if len(w) <= 4 else w.title() for w in words)


def _files(root):
    if not root.as_posix().endswith('/cycles/legacy'):
        return
    for folder in sorted(root.iterdir()):
        name = folder.name.lower()
        if not _NAME.fullmatch(name) or name.endswith(('_head', '_legs', '_body')):
            continue
        path = folder / (name + '.vmdl_c')
        if path.is_file():
            yield name, path


def _materials(directory):
    """Include shared material edits in the cache key without reading textures."""
    digest = hashlib.sha256()
    if directory.is_dir():
        with os.scandir(directory) as entries:
            for entry in sorted(entries, key=lambda e: e.name):
                if entry.name.lower().endswith(('.vmat_c', '.vtex_c')):
                    st = entry.stat()
                    digest.update(f'{entry.name}:{st.st_size}:{st.st_mtime_ns};'.encode())
    return digest.hexdigest()


def _clear():
    global _icons, _path, _stamp
    if _icons is not None:
        bpy.utils.previews.remove(_icons)
    _icons = _path = _stamp = None
    _items.clear()
    _models.clear()
    _combined.clear()


def refresh(*, force=False):
    global _path, _stamp, _icons, _checked, _error
    prefs = assets.prefs()
    raw = prefs.legacy_agents_path
    if not raw:
        if _path:
            _clear()
        return
    root = Path(bpy.path.abspath(raw))
    cache = assets.cache_dir()
    key = root, cache
    now = time.monotonic()
    if not force and key == _path and now - _checked < 2:
        return
    _checked = now
    try:
        files = list(_files(root))
        materials = _materials(root / 'materials')
        models = {}
        for name, path in files:
            revision = f'legacy:1:{assets.revision(path)}:{materials}:{_materials(path.parent)}'
            folder = cache / 'models' / hashlib.sha256(revision.encode()).hexdigest()[:24]
            models[PREFIX + name] = (path, folder / (name + '.gltf'), folder / 'portrait.png')
    except OSError:
        models = {}
    stamp = tuple(png.is_file() for _, _, png in models.values()) if not busy() else None
    if not force and key == _path and models == _models and stamp == _stamp:
        return
    _clear()
    _path, _stamp = key, stamp
    _error = ''
    _models.update(models)
    _icons = bpy.utils.previews.new()
    used = set()
    for agent, (path, _, portrait) in models.items():
        icon = 'COMMUNITY'
        if portrait.is_file():
            icon = _icons.load(agent, str(portrait), 'IMAGE').icon_id
        # Blender's icon grid passes clicks through a 32-bit float. Keep IDs
        # exactly representable and separate from the bundled PNG indices.
        number = 0x800000 | (crc32(agent.encode()) & 0x7fffff)
        while number in used:
            number = 0x800000 | ((number + 1) & 0x7fffff)
        used.add(number)
        _items.append((agent + '.png', title(agent), path.stem, icon, number))


def choices(wm, base):
    refresh()
    category = getattr(wm, 'cs2_agent_filter', 'ALL')
    if not _items or category == 'CS2':
        return base
    if category == 'CSGO':
        return _items
    # Dynamic enum strings must outlive Blender's callback.
    if id(base) not in _combined:
        _combined[id(base)] = base + _items
    return _combined[id(base)]


def visible():
    if assets.mode() == 'GAME':
        return False
    refresh()
    return bool(_items)


def resolve(agent):
    refresh()
    if agent not in _models or not _models[agent][0].is_file():
        raise ValueError('CS:GO agent missing. Check Setup → CS:GO Agents.')
    source, result, _ = _models[agent]
    if busy() and not assets._valid(result.parent, result) and _job[0].poll() is None:
        raise assets.Pending(source.stem)
    resource = f'cycles/legacy/{source.stem}/{source.name}'
    return assets.convert(source, resource, 'legacy_agent', result)


def selected(wm, context):
    global _selection
    _selection = wm.my_previews_enum


def filter_changed(wm, context):
    # Avoid reading an RNA enum value that just disappeared from its list.
    if visible() and wm.cs2_agent_filter == 'CSGO':
        if not any(item[0] == _selection for item in _items):
            wm.my_previews_enum = _items[0][0]
    elif _selection.startswith(PREFIX) and (
            not visible() or wm.cs2_agent_filter == 'CS2' or
            not any(item[0] == _selection for item in _items)):
        wm.my_previews_enum = 'ctm_fbi.png'


def changed(settings, context):
    refresh(force=True)
    wm = getattr(context, 'window_manager', None)
    if wm and hasattr(wm, 'cs2_agent_filter'):
        filter_changed(wm, context)


def _redraw():
    for window in bpy.context.window_manager.windows:
        for area in window.screen.areas:
            if area.type in ('VIEW_3D', 'PREFERENCES'):
                area.tag_redraw()


def _tick():
    global _job, _error
    if not _job:
        return
    proc, manifest, entries = _job
    _redraw()
    if proc.poll() is None:
        return .5
    manifest.unlink(missing_ok=True)
    _job = None
    refresh(force=True)
    missing = sum(not png.is_file() for _, _, png in entries)
    if missing:
        _error = f'{missing} previews unavailable. Check the models and materials.'


def busy():
    return _job is not None


class CS2_OT_agent_previews(bpy.types.Operator):
    """Convert missing local agents and render their portraits in a separate Blender process"""
    bl_idname = 'cs2_agent.previews'
    bl_label = "Build CS:GO Previews"

    def execute(self, context):
        global _job, _error
        if busy():
            return {'CANCELLED'}
        if assets._waiting or any(p.poll() is None for p in assets._jobs.values()):
            self.report({'WARNING'}, 'Wait for model imports to finish')
            return {'CANCELLED'}
        refresh(force=True)
        entries = [row for row in _models.values() if not row[2].is_file()]
        if not entries:
            self.report({'INFO'}, 'No missing CS:GO previews')
            return {'FINISHED'}
        manifest = None
        try:
            with tempfile.NamedTemporaryFile('w', suffix='.json', delete=False) as file:
                manifest = Path(file.name)
                json.dump(entries, file, default=str)
            script = Path(__file__).with_name('legacy_batch.py')
            proc = subprocess.Popen([bpy.app.binary_path, '-b', '--factory-startup', '--disable-autoexec',
                                     '--python-exit-code', '1', '-P', str(script), '--', str(manifest)],
                                    creationflags=subprocess.CREATE_NO_WINDOW,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError as exc:
            if manifest:
                manifest.unlink(missing_ok=True)
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        _error = ''
        _job = proc, manifest, entries
        bpy.app.timers.register(_tick, first_interval=.5, persistent=True)
        return {'FINISHED'}


def draw(folders, prefs):
    row = folders.row()
    row.enabled = not busy()
    row.prop(prefs, 'legacy_agents_path')
    if not prefs.legacy_agents_path:
        return
    refresh()
    if busy():
        entries = _job[2]
        count = sum(png.is_file() for _, _, png in entries)
        folders.label(text=f'Preparing CS:GO portraits: {count} / {len(entries)}', icon='TIME')
    elif not _items:
        folders.label(text="Select cycles/legacy with the agent subfolders", icon='ERROR')
    elif len(_icons) < len(_items):
        folders.operator('cs2_agent.previews', icon='RENDER_STILL')
    else:
        folders.label(text=f'{len(_items)} CS:GO agents', icon='CHECKMARK')
    if _error:
        folders.label(text=_error, icon='ERROR')


def register():
    bpy.types.WindowManager.cs2_agent_filter = bpy.props.EnumProperty(
        name="Agents", items=(('ALL', "All", "All available agents"),
                              ('CS2', "CS2", "Standard agents"),
                              ('CSGO', "CS:GO", "Locally converted agents")),
        default='ALL', update=filter_changed, options={'SKIP_SAVE'})
    bpy.utils.register_class(CS2_OT_agent_previews)


def unregister():
    global _job, _selection
    _selection = ''
    del bpy.types.WindowManager.cs2_agent_filter
    if bpy.app.timers.is_registered(_tick):
        bpy.app.timers.unregister(_tick)
    if _job:
        # The isolated renderer can finish independently if Blender closes.
        _job = None
    bpy.utils.unregister_class(CS2_OT_agent_previews)
    _clear()
