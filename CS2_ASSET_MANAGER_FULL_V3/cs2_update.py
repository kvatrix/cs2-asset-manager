"""Blender-side activation of the verified Windows release staged by cs2-assets."""
import ast
import filecmp
import importlib
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time

import addon_utils
import bpy


_job = None
_message = ""
_error = False


def _version():
    return '.'.join(map(str, sys.modules[__package__].bl_info['version']))


def _preferences(module):
    prefs = module.get_addon_preferences()
    return {key: getattr(prefs, key) for key in module.MyAddonPreferences.__annotations__
            if isinstance(getattr(prefs, key, None), (str, bool, int, float))}


def _enable(name, persistent, values):
    # Import the entire package again, not just __init__.py. Keep Blender's
    # enabled-addons entry and its RNA values throughout the swap.
    for key in list(sys.modules):
        if key == name or key.startswith(name + '.'):
            del sys.modules[key]
    importlib.invalidate_caches()
    errors = []
    module = addon_utils.enable(name, default_set=False, persistent=persistent,
                                refresh_handled=True, handle_error=errors.append)
    if not module:
        raise RuntimeError(str(errors[0]) if errors else "Could not enable the add-on")
    prefs = module.get_addon_preferences()
    module._loading_prefs = True
    try:
        for key, value in values.items():
            if hasattr(prefs, key) and getattr(prefs, key) != value:
                setattr(prefs, key, value)
    finally:
        module._loading_prefs = False
    module.cs2_viewmodel.refresh_sleeves()
    return module


def _activate(root, staged):
    """Run on Blender's main thread after operator return and worker exit."""
    name = root.name
    old = sys.modules[name]
    if Path(old.__file__).resolve().parent != root.resolve() or not old.__addon_enabled__:
        raise RuntimeError("The installed add-on changed")
    values = _preferences(old)
    persistent = getattr(old, '__addon_persistent__', False)
    # Replace only packaged files. Unrelated files, local models and preferences
    # stay in place. In particular older sessions may still map unchanged DLLs.
    changes = []
    for source in staged.rglob('*'):
        rel = source.relative_to(staged)
        if not source.is_file() or '__pycache__' in rel.parts or rel.name == 'addon_prefs.json':
            continue
        dest = root / rel
        if not dest.resolve().is_relative_to(root.resolve()):
            raise RuntimeError("Linked paths in add-on folder")
        if dest.exists() and filecmp.cmp(source, dest, shallow=False):
            continue
        changes.append((source, dest, rel))
    backup = Path(tempfile.mkdtemp(prefix='.cs2-rollback-', dir=root.parent))
    moved = []
    errors = []
    addon_utils.disable(name, default_set=False, refresh_handled=True, handle_error=errors.append)
    try:
        if errors:
            raise errors[0]
        for source, dest, rel in changes:
            saved = None
            if dest.exists():
                saved = backup / rel
                saved.parent.mkdir(parents=True, exist_ok=True)
                dest.replace(saved)
            moved.append((dest, saved))
            dest.parent.mkdir(parents=True, exist_ok=True)
            source.replace(dest)
            if dest.suffix == '.py':
                Path(importlib.util.cache_from_source(str(dest))).unlink(missing_ok=True)
        module = _enable(name, persistent, values)
    except Exception:
        current = sys.modules.get(name)
        if getattr(current, '__addon_enabled__', False):
            addon_utils.disable(name, default_set=False, refresh_handled=True)
        for dest, saved in reversed(moved):
            if saved:
                saved.replace(dest)
            else:
                dest.unlink(missing_ok=True)
            if dest.suffix == '.py':
                Path(importlib.util.cache_from_source(str(dest))).unlink(missing_ok=True)
        _enable(name, persistent, values)
        shutil.rmtree(backup, ignore_errors=True)
        raise
    shutil.rmtree(backup, ignore_errors=True)
    addon_utils.addons_fake_modules.pop(name, None)
    return module


def _busy():
    from . import cs2_browser as browser, cs2_sticker_editor as editor, game_assets, cs2_legacy_agents
    if browser._browser.handler is not None:
        return "Close the asset browser"
    if any(w.as_pointer() in editor._editors for w in bpy.context.window_manager.windows):
        return "Close the Sticker Editor"
    processes = [browser._job['proc'], browser._index_job['proc'], *game_assets._jobs.values()]
    if cs2_legacy_agents.busy() or game_assets._waiting or any(p and p.poll() is None for p in processes):
        return "Waiting for asset jobs"
    wm = bpy.context.window_manager
    if wm.is_interface_locked or bpy.app.is_job_running('RENDER'):
        return "Waiting for Blender"
    for win in wm.windows:
        if win.screen and win.screen.is_animation_playing:
            return "Pause playback to update"
        if any(op.bl_idname.startswith(('CS2', 'AM_OT_')) for op in win.modal_operators):
            return "Finish the current operation"
    return ""


def _redraw():
    for win in bpy.context.window_manager.windows:
        for area in win.screen.areas:
            if area.type in {'VIEW_3D', 'PREFERENCES'}:
                area.tag_redraw()


def _status(text, error=False):
    global _message, _error
    _message, _error = text, error
    _redraw()


def _check_info(staged, expected):
    tree = ast.parse((staged / '__init__.py').read_bytes())
    info = next(ast.literal_eval(stmt.value) for stmt in tree.body
                if isinstance(stmt, ast.Assign) and getattr(stmt.targets[0], 'id', '') == 'bl_info')
    if tuple(info['version']) != tuple(map(int, expected.split('.'))):
        raise ValueError("ZIP version mismatch")
    if tuple(info['blender']) > bpy.app.version:
        raise ValueError("Requires Blender " + '.'.join(map(str, info['blender'])))


def _probe(folder):
    # Catch import and registration errors in a separate factory-startup
    # process before touching any of the current session's Blender classes.
    code = (
        "import addon_utils, sys, pathlib; "
        f"sys.path.insert(0, {str(folder)!r}); "
        f"m = addon_utils.enable({__package__!r}, default_set=True); "
        f"assert m and pathlib.Path(m.__file__).parent == pathlib.Path({str(folder / __package__)!r}); "
        "addon_utils.disable(m.__name__)"
    )
    return subprocess.Popen(
        [bpy.app.binary_path, '-b', '--factory-startup', '--disable-autoexec',
         '--python-exit-code', '1', '--python-expr', code],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)


class _Update:
    def __init__(self):
        self.root = Path(__file__).resolve().parent
        if self.root.name != __package__ or self.root.parent.name != 'addons':
            raise ValueError("Update the installed copy in scripts/addons")
        if not bpy.app.online_access:
            raise ValueError("Enable Allow Online Access in Preferences → System")
        self.folder = Path(tempfile.mkdtemp(prefix='.cs2-update-', dir=self.root.parent))
        self.version = None
        self.ready = False
        try:
            self.proc = subprocess.Popen(
                [str(self.root / 'tools/cs2-assets.exe'), '--update', _version(), str(self.folder)],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=subprocess.CREATE_NO_WINDOW)
        except Exception:
            shutil.rmtree(self.folder, ignore_errors=True)
            raise

    def stop(self):
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait()
        for stream in (self.proc.stdout, self.proc.stderr):
            if stream:
                stream.close()
        shutil.rmtree(self.folder, ignore_errors=True)

    def poll(self):
        if self.proc.poll() is None:
            if self.version:
                if time.monotonic() > self.deadline:
                    raise RuntimeError("Blender update test timed out")
            else:
                part = next(self.folder.glob('*.part'), None)
                if part:
                    percent = part.stat().st_size * 100 // int(part.stem)
                    _status(f"Downloading · {percent}%" if percent < 100 else "Verifying ZIP…")
            return False
        if not self.version:
            out, err = self.proc.communicate()
            if self.proc.returncode:
                raise RuntimeError(err.decode('utf8', 'replace').strip()[:250] or "GitHub unavailable")
            self.version = out.decode('ascii').strip()
            if self.version == _version():
                return True
            _check_info(self.folder / __package__, self.version)
            _status(f"Testing {self.version}…")
            self.proc = _probe(self.folder)
            self.deadline = time.monotonic() + 90
            return False
        if self.proc.returncode:
            raise RuntimeError("Blender could not load the new version")
        wait = _busy()
        if wait:
            _status(wait)
            return False
        self.ready = True
        return True


def _tick():
    global _job
    job = _job
    if not job:
        return None
    try:
        if not job.poll():
            return 0.25
        # unregister() must not cancel the timer or delete staging mid-swap.
        _job = None
        if job.ready:
            module = _activate(job.root, job.folder / __package__)
            module.cs2_update._status(f"Updated to {job.version}")
        else:
            _status("Up to date")
    except Exception as exc:
        _job = None
        current = getattr(sys.modules.get(__package__), 'cs2_update', None)
        notify = current._status if current else _status
        notify(str(exc) or "Update failed", True)
    finally:
        if _job is None:
            job.stop()
    return None


class CS2_OT_update(bpy.types.Operator):
    """Download and install the newest V3 release from kvatrix/cs2-asset-manager on GitHub"""
    bl_idname = "cs2_manager.update"
    bl_label = "Update"
    cancel_job: bpy.props.BoolProperty(options={'HIDDEN', 'SKIP_SAVE'})

    @classmethod
    def description(cls, context, properties):
        if properties.cancel_job:
            return "Cancel the download and keep the installed version"
        return "Install the newest V3 release from kvatrix/cs2-asset-manager on GitHub, including prereleases"

    def execute(self, context):
        global _job
        if self.cancel_job:
            _cancel()
            _status("Update cancelled")
        elif not _job:
            try:
                _job = _Update()
                bpy.app.timers.register(_tick, first_interval=.15, persistent=True)
                _status("Checking GitHub…")
            except Exception as exc:
                _cancel()
                _status(str(exc), True)
                return {'CANCELLED'}
        return {'FINISHED'}


def draw(layout, *, save_setup=False):
    row = layout.row(align=True)
    row.label(text="V" + _version())
    if _job:
        row.operator("cs2_manager.update", text="Cancel", icon='X').cancel_job = True
    else:
        button = row.row(align=True)
        button.enabled = bpy.app.online_access
        button.operator("cs2_manager.update", icon='FILE_REFRESH')
    if save_setup:
        row.operator("myaddon.save_prefs", text="Save Preferences", icon='FILE_TICK')
    if not _job and not bpy.app.online_access:
        if bpy.app.online_access_override:
            layout.label(text="Blender is in offline mode", icon='INFO')
        else:
            layout.prop(bpy.context.preferences.system, 'use_online_access', text="Allow Online Access")
        return
    if _message:
        if _error:
            import textwrap
            for i, line in enumerate(textwrap.wrap(_message, width=30)):
                layout.label(text=line, icon='ERROR' if not i else 'BLANK1')
        else:
            layout.label(text=_message, icon='TIME' if _job else 'CHECKMARK')


def _cancel():
    global _job
    if _job:
        if bpy.app.timers.is_registered(_tick):
            bpy.app.timers.unregister(_tick)
        _job.stop()
        _job = None


def register():
    bpy.utils.register_class(CS2_OT_update)


def unregister():
    _cancel()
    bpy.utils.unregister_class(CS2_OT_update)
