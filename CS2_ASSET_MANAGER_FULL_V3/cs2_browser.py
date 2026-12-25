"""Animation browser: a separate window with the library as a grid of previews, tabs per
category and a search; hovering a clip plays its little preview video, a click applies it to
the selected character.

The window is a temporary Blender window (opened like the Preferences, then turned into an
empty Movie Clip Editor, which nothing else reuses) with everything drawn by a POST_PIXEL
handler and driven by one modal operator. Nothing runs while the mouse rests: the timer only
ticks while a preview plays, thumbnails load, or the preview job is running."""
from collections import namedtuple
import json
import math
import os
import subprocess
import sys
import time
import weakref

import blf
import bpy
import gpu
from gpu_extras.batch import batch_for_shader

from . import cs2_anim as anim
from . import cs2_vm_slots as slots
from .cod_anim import SECTION as BO2, MW2_SECTION as MW2

SECTIONS = (("CS2", "Counter-Strike 2"), ("BO2", "Black Ops 2"), ("MW2", "Modern Warfare 2"))
SKIN_PREFIX = "skin:"
GLOVES = "viewmodel_gloves"
AGENT_GLOVES = "agent_gloves"
AGENTS = "agents"
SLEEVES = "viewmodel_sleeves"
STICKERS = "weapon_stickers"
MODEL_TABS = ("CS2 · New", "CS:GO · Legacy")


def section_of(category):
    return "BO2" if category.startswith(BO2) else "MW2" if category.startswith(MW2) else "CS2"


def tab_label(category):
    for prefix in (BO2, MW2):
        if category.startswith(prefix):
            return category[len(prefix):]
    return category

PREVIEW_VERSION = "v1"
PREVIEW_FPS = 10
MAX_FRAMES = 32
COLS = 8                 # frames per sprite row (cs2_preview_gen.py)
THUMB_CACHE = 400
SPRITE_CACHE = 6

COL_BG = (0.11, 0.11, 0.12, 1.0)
COL_BAR = (0.16, 0.16, 0.17, 1.0)
COL_CELL = (0.19, 0.19, 0.20, 1.0)
COL_HOVER = (0.30, 0.30, 0.32, 1.0)
COL_ACCENT = (0.33, 0.55, 0.95, 1.0)
COL_TAB = (0.20, 0.20, 0.21, 1.0)
COL_TAB_ON = (0.33, 0.45, 0.70, 1.0)
COL_TEXT = (0.88, 0.88, 0.88, 1.0)
COL_DIM = (0.58, 0.58, 0.60, 1.0)
# Blend marks: how far the main joints travel from the end of the base clip to the start of a
# clip (or back), cm. Measured on 400 clip pairs blended on the IK RIG (records 23.10): below
# 25 cm no bone twisted, 25-40 cm a few mildly, from 40 cm knees and elbows flip.
BLEND_GOOD, BLEND_OK = 25.0, 40.0
COL_GOOD = (0.32, 0.78, 0.38, 1.0)
COL_OK = (0.92, 0.74, 0.22, 1.0)
COL_BAD = (0.86, 0.30, 0.28, 1.0)


def preview_dir():
    path = os.path.join(bpy.utils.user_resource('CONFIG'), "cs2_asset_manager_v3", "anim_previews", PREVIEW_VERSION)
    os.makedirs(path, exist_ok=True)
    return path


def clip_key(path):
    """Preview file name of a clip. Black Ops 2 clips go by file name, not by their folder, so
    previews made on one PC work on another (records 20.10)."""
    import hashlib
    if path.lower().endswith(".cast"):
        # BO2 and MW2 share clip names (pb_stand_alert): MW2 clips (cod_anim.MW2_FOLDER) get their own keys
        folder = os.path.basename(os.path.dirname(path)).lower()
        path = ("mw2:" if folder == "mw2_xanims" else "cast:") + os.path.basename(path).lower()
    return hashlib.md5(path.encode('utf-8')).hexdigest()[:16]


Preview = namedtuple("Preview", "stem frames fps")
_shared_durations = weakref.WeakKeyDictionary()


def _same_motion(a, b):
    """Compare every compressed track, including secondary skeletons, ignoring timing."""
    return (all(getattr(a, k) == getattr(b, k) for k in
                ('skeleton', 'num_frames', 'additive', 'settings', 'data', 'offsets'))
            and len(a.secondary) == len(b.secondary)
            and all(_same_motion(x, y) for x, y in zip(a.secondary, b.secondary)))


def available_previews(entries, out_dir):
    """Return complete pairs for this library only. Never write into the older cache."""
    legacy = os.path.join(bpy.utils.user_resource('CONFIG'), 'cs2_asset_manager', 'anim_previews', PREVIEW_VERSION)
    pairs = {}
    counts = {str(n): n for n in range(1, MAX_FRAMES + 1)}
    for folder in (out_dir, legacy):
        try:
            with os.scandir(folder) as files:
                names = {f.name for f in files if f.name.endswith('.jpg') and f.is_file() and f.stat().st_size}
        except OSError:
            continue
        for name in names:
            parts = name.split('.')
            if len(parts) != 3:
                continue
            key, count, _ = parts
            if key not in pairs and count in counts and key + '.t.jpg' in names:
                pairs[key] = Preview(os.path.join(folder, key), counts[count], PREVIEW_FPS)

    available = {}
    vpk = None
    for path, _, _ in entries:
        preview = pairs.get(clip_key(path))
        if preview:
            available[path] = preview
        elif path.endswith('_silent.vnmclip_c'):
            base = path.removesuffix('_silent.vnmclip_c') + '.vnmclip_c'
            source = pairs.get(clip_key(base))
            if not source:
                continue
            # Silent variants can have identical samples but run 2x or 4x slower.
            # Cache only the verified duration, for the lifetime of this archive.
            try:
                if vpk is None:
                    vpk = anim.open_game()[0]
                durations = _shared_durations.setdefault(vpk, {})
                if path not in durations:
                    clip = anim.gd.load_clip(vpk, path)
                    original = anim.gd.load_clip(vpk, base)
                    durations[path] = clip.duration if _same_motion(clip, original) else 0
                duration = durations[path]
            except Exception:  # An unreadable clip can still get its own preview later.
                continue
            if duration > 0 and source.frames > 1:
                available[path] = source._replace(fps=(source.frames - 1) / duration)
    return available


# ----------------------------------------------------------------------------------------------
# Preview job (a separate low-priority Blender renders the sprites)
# ----------------------------------------------------------------------------------------------

_job = {"proc": None}


def job_progress():
    """(done, total, running) from the job's progress file."""
    path = os.path.join(preview_dir(), "progress.txt")
    try:
        with open(path, encoding="utf-8") as fh:
            parts = fh.read().split()
        done, total, pid = int(parts[0]), int(parts[1]), int(parts[2])
        age = time.time() - os.path.getmtime(path)
    except (OSError, ValueError, IndexError):
        return 0, 0, _job_alive()
    running = _job_alive() or (pid != 0 and age < 60)
    return done, total, running


def _job_alive():
    proc = _job["proc"]
    return proc is not None and proc.poll() is None


def start_job():
    if job_progress()[2]:
        return
    script = os.path.join(os.path.dirname(__file__), "cs2_preview_gen.py")
    flags = 0
    if sys.platform == 'win32':
        flags = 0x00000040 | 0x08000000      # IDLE_PRIORITY_CLASS | CREATE_NO_WINDOW
    _job["proc"] = subprocess.Popen(
        [bpy.app.binary_path, "-b", "--factory-startup", "-t", "2", "--python", script, "--", preview_dir()],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=flags)


def stop_job():
    proc = _job["proc"]
    if proc is not None and proc.poll() is None:
        proc.terminate()
        _job["proc"] = None
        return
    path = os.path.join(preview_dir(), "progress.txt")
    try:
        with open(path, encoding="utf-8") as fh:
            pid = int(fh.read().split()[2])
        if pid:
            os.kill(pid, 9)
    except (OSError, ValueError, IndexError):
        pass


# ----------------------------------------------------------------------------------------------
# Blend index: pose prints of the clips (cs2_blend_index.py; the add-on ships one, a job adds
# clips it does not know)
# ----------------------------------------------------------------------------------------------

_blend = {"clips": None, "stamp": None, "checked": 0.0, "missing": None}
_index_job = {"proc": None}


def shipped_index():
    return os.path.join(os.path.dirname(__file__), "blend_index.json")


def user_index():
    return os.path.join(bpy.utils.user_resource('CONFIG'), "cs2_asset_manager_v3", "blend_index.json")


def blend_index():
    """{clip key: {"s": joints, "e": joints, "a": additive}} of the shipped and the user index
    (the files are looked at once a second at most)."""
    now = time.time()
    if _blend["clips"] is not None and now - _blend["checked"] < 1.0:
        return _blend["clips"]
    _blend["checked"] = now
    stamp = tuple(os.path.getmtime(p) if os.path.exists(p) else 0 for p in (shipped_index(), user_index()))
    if _blend["clips"] is None or stamp != _blend["stamp"]:
        _blend["missing"] = None
        clips = {}
        for path in (shipped_index(), user_index()):
            try:
                with open(path, encoding="utf-8") as fh:
                    clips.update(json.load(fh).get("clips", {}))
            except (OSError, ValueError):
                pass
        _blend["clips"], _blend["stamp"] = clips, stamp
    return _blend["clips"]


def index_missing():
    """Library clips the index does not know yet (counted again when the index changes)."""
    idx = blend_index()
    key = (id(idx), len(anim._entries))
    if _blend["missing"] is None or _blend["missing"][0] != key:
        _blend["missing"] = (key, sum(1 for e in anim._entries if clip_key(e[0]) not in idx))
    return _blend["missing"][1]


def _travel(a, b):
    """RMS distance (cm) of the joints of two pose prints."""
    d = [(p[0] - q[0]) ** 2 + (p[1] - q[1]) ** 2 + (p[2] - q[2]) ** 2 for p, q in zip(a, b) if p and q]
    return math.sqrt(sum(d) / len(d)) if d else None


def blend_distance(base, path):
    """How far the joints go blending `base` into `path` or `path` into `base` (cm), None if
    a clip is not indexed; 'layer' for additive clips."""
    idx = blend_index()
    a, b = idx.get(clip_key(base)), idx.get(clip_key(path))
    if not a or not b or "s" not in a or "s" not in b:
        return None
    if b.get("a"):
        return 'layer'
    d = [x for x in (_travel(a["e"], b["s"]), _travel(b["e"], a["s"])) if x is not None]
    return min(d) if d else None


def blend_direction(base, path):
    """Which way round the blend works best: 'into' (base end -> clip start) or 'from'
    (clip end -> base start)."""
    idx = blend_index()
    a, b = idx.get(clip_key(base)), idx.get(clip_key(path))
    if not a or not b or "s" not in a or "s" not in b:
        return ""
    into, back = _travel(a["e"], b["s"]), _travel(b["e"], a["s"])
    if into is None or back is None:
        return ""
    return "into" if into <= back else "from"


def blend_color(d):
    if d is None or d == 'layer':
        return None
    return COL_GOOD if d < BLEND_GOOD else COL_OK if d < BLEND_OK else COL_BAD


def blend_words(d):
    if d == 'layer':
        return "additive layer, not a full pose"
    if d is None:
        return "not in the blend index"
    return ("blends well" if d < BLEND_GOOD else "blends, check it" if d < BLEND_OK else "does not blend") + f" ({d:.0f} cm)"


def index_progress():
    path = os.path.join(os.path.dirname(user_index()), "blend_progress.txt")
    try:
        with open(path, encoding="utf-8") as fh:
            parts = fh.read().split()
        done, total, pid = int(parts[0]), int(parts[1]), int(parts[2])
        age = time.time() - os.path.getmtime(path)
    except (OSError, ValueError, IndexError):
        return 0, 0, _index_job["proc"] is not None and _index_job["proc"].poll() is None
    alive = _index_job["proc"] is not None and _index_job["proc"].poll() is None
    return done, total, alive or (pid != 0 and age < 60)


def start_index_job():
    if index_progress()[2]:
        return
    os.makedirs(os.path.dirname(user_index()), exist_ok=True)
    script = os.path.join(os.path.dirname(__file__), "cs2_blend_index.py")
    flags = 0x00000040 | 0x08000000 if sys.platform == 'win32' else 0      # idle priority, no window
    _index_job["proc"] = subprocess.Popen(
        [bpy.app.binary_path, "-b", "--factory-startup", "-t", "2", "--python", script, "--", user_index(), shipped_index()],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=flags)


# ----------------------------------------------------------------------------------------------
# Textures
# ----------------------------------------------------------------------------------------------

class TextureCache:
    """GPU textures of JPEGs, least recently used dropped. The image datablocks they come
    from are hidden (dot names), never saved (no users) and removed with the texture."""

    def __init__(self, size):
        self.size = size
        self.items = {}          # path -> (image, texture)
        self.order = []

    def get(self, path):
        hit = self.items.get(path)
        if hit is not None:
            self.order.remove(path)
            self.order.append(path)
            return hit[1]
        return None

    def load(self, path):
        hit = self.get(path)
        if hit is not None:
            return hit
        try:
            img = bpy.data.images.load(path, check_existing=False)
        except RuntimeError:
            return None
        img.name = ".cs2_preview"
        img.colorspace_settings.name = 'Non-Color'       # draw the sRGB bytes as they are
        try:
            tex = gpu.texture.from_image(img)
        except Exception:  # noqa: BLE001
            bpy.data.images.remove(img)
            return None
        self.items[path] = (img, tex)
        self.order.append(path)
        while len(self.order) > self.size:
            self.drop(self.order[0])
        return tex

    def drop(self, path):
        img, _tex = self.items.pop(path)
        self.order.remove(path)
        if img.name in bpy.data.images and bpy.data.images[img.name] == img:
            bpy.data.images.remove(img)

    def clear(self):
        for path in list(self.items):
            self.drop(path)


# ----------------------------------------------------------------------------------------------
# Browser state, layout and drawing
# ----------------------------------------------------------------------------------------------

class Browser:
    def __init__(self):
        self.window_ptr = 0
        self.area_ptr = 0
        self.handler = None
        self.timer = None
        self.timer_step = 0.0
        self.category = "All"
        self.section = "CS2"
        self.search = ""
        self.scroll = 0.0
        self.reveal_agent = False
        self.scroll_pointer = None
        self.shown = []              # entries after filter
        self.prefix = ""
        self.available = {}          # clip path -> Preview
        self.scan_time = 0.0
        self.thumbs = TextureCache(THUMB_CACHE)
        self.sprites = TextureCache(SPRITE_CACHE)
        self.queue = []
        self.hover = None            # ('cell', index) | ('tab', name) | ('button', name)
        self.hover_since = 0.0
        self.hits = []               # (kind, value, x0, y0, x1, y1) of the last draw
        self.pending = None          # clip path to apply on the next tick
        self.message = ""
        self.message_time = 0.0
        self.progress = (0, 0, False)
        self.index_progress = (0, 0, False)
        self.width = self.height = 0
        self.skin_weapon = ""        # object the Skins section dresses
        self.skin_class = ""
        self.skin_title = ""
        self.skin_entries = []       # ("skin:<kit>", name, rarity)
        self.skin_categories = []
        self.skin_models = {}
        self.skin_icons = {}         # kit -> cached icon file
        self.picker_scene = 0
        self.picker_vm = None
        self.picker_agent = None
        self.picker_window = 0
        self.grid_height = 0
        self.icon_want = []
        self.blend_base = ""         # clip chosen with right-click as the blend base
        self.applied = ""            # clip on the selected character (the base otherwise)
        self.blend_only = False      # show only the clips that blend with the base
        self.filter_base = None      # base the list was last filtered for
        self.distances = {}          # path -> blend distance to the base
        self.distance_base = ""

    # -- data
    @property
    def wearable(self):
        return self.section == "SKINS" and self.skin_class in {GLOVES, AGENT_GLOVES, AGENTS, SLEEVES, STICKERS}

    def section_entries(self):
        if self.section == "SKINS":
            return self.skin_entries
        return [e for e in anim._entries if section_of(e[2]) == self.section]

    def section_categories(self):
        if self.section == "SKINS":
            return self.skin_categories
        return [c for c in anim._categories if section_of(c) == self.section]

    def refilter(self):
        words = self.search.lower().split()
        entries = self.section_entries()
        if self.section == "SKINS":
            def matches(entry):
                path, title, family = entry
                model = self.skin_models.get(path)
                if self.category not in ("All", family, model):
                    return False
                if not words:
                    return True
                text = title + " " + family
                if model:
                    text += " " + model + (" csgo old старая старые" if model == MODEL_TABS[1] else " новая новые")
                elif self.skin_class in {STICKERS, AGENTS}:
                    text += " " + path
                text = text.lower()
                return all(w in text for w in words)
            self.shown = [e for e in entries if matches(e)]
            self.icon_want.clear()
        elif words:
            self.shown = [e for e in entries if all(w in (e[1] + " " + e[2]).lower() for w in words)]
        elif self.category == "All":
            self.shown = list(entries)
        else:
            self.shown = [e for e in entries if e[2] == self.category]
        base = self.base()
        self.filter_base = base if self.blend_only else None
        if self.blend_only and base and self.section != "SKINS":
            # the clips that blend with the base, the closest first (the base itself on top)
            scored = []
            for e in self.shown:
                d = 0.0 if e[0] == base else self.distance(e[0])
                if isinstance(d, float) and d < BLEND_OK:
                    scored.append((d, e))
            scored.sort(key=lambda x: x[0])
            self.shown = [e for _d, e in scored]
        self.scroll = 0.0
        self.queue.clear()
        # the part every name of a tab shares ("ct_main_menu_") is left out of the labels
        self.prefix = ""
        if not words and self.category != "All" and len(self.shown) > 1 and self.section != "SKINS":
            common = os.path.commonprefix([e[1] for e in self.shown])
            cut = max(common.rfind('_'), common.rfind(' '))
            if cut >= 3:
                self.prefix = common[:cut + 1]

    def base(self):
        return self.blend_base or self.applied

    def distance(self, path):
        base = self.base()
        if base != self.distance_base:
            self.distances, self.distance_base = {}, base
        if path not in self.distances:
            self.distances[path] = blend_distance(base, path) if base else None
        return self.distances[path]

    def rescan(self):
        self.available = available_previews(anim._entries, preview_dir())
        self.scan_time = time.time()
        self.progress = job_progress()
        self.index_progress = index_progress()

    # -- layout (pixels, scaled)
    def scale(self):
        return bpy.context.preferences.system.ui_scale

    def grid_metrics(self):
        s = self.scale()
        thumb = int(128 * s)
        pad = int(8 * s)
        if self.wearable:
            cols = max(1, round((self.width - pad) / (176 * s)))
            cell_w = max(1, (self.width - pad) // cols)
            thumb = max(1, cell_w - pad)
            return s, thumb, pad, cell_w, cell_w + int(24 * s), cols
        cell_w = thumb + pad
        cell_h = thumb + int(22 * s) + pad
        cols = max(1, (self.width - pad) // cell_w)
        return s, thumb, pad, cell_w, cell_h, cols

    def visible_range(self, top):
        s, thumb, pad, cell_w, cell_h, cols = self.grid_metrics()
        first_row = int(self.scroll // cell_h)
        rows = int(top // cell_h) + 2
        start = first_row * cols
        return start, min(len(self.shown), start + rows * cols)


_browser = Browser()


def _rect(x0, y0, x1, y1, color):
    shader = gpu.shader.from_builtin('UNIFORM_COLOR')
    batch = batch_for_shader(shader, 'TRIS', {"pos": ((x0, y0), (x1, y0), (x1, y1), (x0, y1))}, indices=((0, 1, 2), (0, 2, 3)))
    shader.uniform_float("color", color)
    batch.draw(shader)


def _image(tex, x0, y0, x1, y1, uv=(0.0, 0.0, 1.0, 1.0)):
    # Text drawing can reset blending between adjacent tiles.
    gpu.state.blend_set('ALPHA')
    shader = gpu.shader.from_builtin('IMAGE')
    u0, v0, u1, v1 = uv
    batch = batch_for_shader(shader, 'TRI_FAN', {"pos": ((x0, y0), (x1, y0), (x1, y1), (x0, y1)),
                                                 "texCoord": ((u0, v0), (u1, v0), (u1, v1), (u0, v1))})
    shader.uniform_sampler("image", tex)
    batch.draw(shader)


def _text(x, y, text, size, color=COL_TEXT, max_w=None):
    blf.size(0, size)
    if max_w is not None and blf.dimensions(0, text)[0] > max_w:
        lo, hi = 0, len(text)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if blf.dimensions(0, text[:mid] + "…")[0] <= max_w:
                lo = mid
            else:
                hi = mid - 1
        text = text[:lo] + "…"
    blf.color(0, *color)
    blf.position(0, x, y, 0)
    blf.draw(0, text)
    return blf.dimensions(0, text)[0]


def _character_label():
    try:
        rig, skeleton = anim.find_character(bpy.context)
    except Exception:  # noqa: BLE001
        return None, ""
    if skeleton is None:
        return None, ""
    kind = anim.character_kind(rig, skeleton)
    name = skeleton.name.split('/')[-1].split('.vmdl')[0]
    return skeleton, f"{name} ({ {'RIG': 'IK RIG', 'BASIC': 'Basic IK', 'PLAIN': 'no rig'}[kind]})"


def draw_browser():
    b = _browser
    area = bpy.context.area
    if area is None or area.as_pointer() != b.area_ptr:
        return
    region = bpy.context.region
    b.width, b.height = region.width, region.height
    s, thumb, pad, cell_w, cell_h, cols = b.grid_metrics()
    W, H = b.width, b.height
    gpu.state.blend_set('ALPHA')
    hits = []
    _rect(0, 0, W, H, COL_BG)

    # header: title, target character, search, preview job
    head_h = int(34 * s)
    _rect(0, H - head_h, W, H, COL_BAR)
    y_text = H - head_h + int(11 * s)
    x = pad + int(4 * s)
    # sections: the CS2 library and the Black Ops 2 clips, each with its own tabs
    present = {section_of(e[2]) for e in anim._entries}
    blf.size(0, int(13 * s))
    sections = [] if b.wearable else [(k, t) for k, t in SECTIONS if k in present or k == b.section]
    if b.skin_class:
        sections.append(("SKINS", b.skin_title if b.wearable else "Skins: " + b.skin_title))
    compact = x + sum(blf.dimensions(0, t)[0] + int(24 * s) for _, t in sections) > W - pad
    for key, title in sections:
        if compact and key != "SKINS":
            title = key
        w = int(blf.dimensions(0, title)[0]) + int(20 * s)
        on = key == b.section
        _rect(x, H - head_h + int(5 * s), x + w, H - int(5 * s),
              COL_TAB_ON if on else (COL_HOVER if b.hover == ('section', key) else COL_TAB))
        _text(x + int(10 * s), y_text, title, int(13 * s), COL_TEXT if on else COL_DIM)
        hits.append(('section', key, x, H - head_h, x + w, H))
        x += w + int(4 * s)
    x += int(12 * s)
    actions = []
    if b.section == "SKINS":
        skeleton, label = None, ""
        target = "" if b.wearable else "→ " + b.skin_weapon.split('/')[-1].split('.vmdl')[0]
        if b.skin_class == AGENT_GLOVES:
            target = "→ " + b.picker_agent[0].split('/')[-1].replace('.vmdl_c', '')
    else:
        skeleton, label = _character_label()
        target = "→ " + label if label else "Select a character in the 3D view"
        actions.append(('blend', ("✓ " if b.blend_only else "") + "Only what blends",
                        int(150 * s), COL_TEXT if b.base() else COL_DIM))
        missing = index_missing()
        i_done, i_total, i_running = b.index_progress
        if missing or i_running:
            text = f"Indexing {i_done}/{i_total}" if i_running else f"Index {missing} new clips"
            actions.append(('index', text, int(150 * s), COL_DIM if i_running else COL_TEXT))
        done, total, running = b.progress
        have = len(b.available)
        if running or have < len(anim._entries):
            text = f"Previews {done}/{total}  ■ Stop" if running else f"Build previews ({have}/{len(anim._entries)})"
            actions.append(('job', text, int(200 * s), COL_DIM if running else COL_TEXT))

    # Keep section hit boxes clear of the right-aligned search and job controls.
    blf.size(0, int(12 * s))
    search_w = min(int(220 * s), W - 2 * pad)
    controls_w = search_w + sum(w + pad for _, _, w, _ in actions)
    top = H
    if x + blf.dimensions(0, target)[0] + pad + controls_w > W - pad:
        top -= head_h
        _rect(0, top - head_h, W, top, COL_BAR)
    if target and x < W - 2 * pad:
        _text(x, y_text, target, int(12 * s), COL_TEXT if label or b.section == "SKINS" else (0.95, 0.6, 0.3, 1.0),
              W - x - 2 * pad)
    y_text = top - head_h + int(11 * s)
    sx0 = W - pad - search_w
    _rect(sx0, top - head_h + int(6 * s), W - pad, top - int(6 * s), (0.09, 0.09, 0.10, 1.0))
    _text(sx0 + pad, y_text, (b.search + "|") if b.search else "Type to search…", int(12 * s),
          COL_TEXT if b.search else COL_DIM, search_w - 2 * pad - (int(24 * s) if b.search else 0))
    if b.search:
        hits.append(('button', 'clear', W - pad - int(24 * s), top - head_h, W - pad, top))
        _text(W - pad - int(18 * s), y_text, "×", int(14 * s), COL_DIM)
    right = sx0
    for key, text, bw, color in actions:
        if right - pad - bw < pad:
            top -= head_h
            _rect(0, top - head_h, W, top, COL_BAR)
            right = W
        right -= pad + bw
        on = key == 'blend' and b.blend_only
        _rect(right, top - head_h + int(6 * s), right + bw, top - int(6 * s),
              COL_TAB_ON if on else (COL_HOVER if b.hover == ('button', key) else COL_TAB))
        _text(right + pad, top - head_h + int(11 * s), text, int(11 * s), color, bw - 2 * pad)
        hits.append(('button', key, right, top - head_h, right + bw, top))

    # tabs (wrap into rows)
    tab_h = int(24 * s)
    tabs = ["All"] + b.section_categories()
    blf.size(0, int(11 * s))
    rows, row, row_w = [], [], pad
    for name in tabs:
        w = int(blf.dimensions(0, tab_label(name))[0]) + int(16 * s)
        if row and row_w + w > W - pad:
            rows.append(row)
            row, row_w = [], pad
        row.append((name, w))
        row_w += w + int(4 * s)
    if row:
        rows.append(row)
    y = top - head_h - pad
    active = None if b.search and b.section != "SKINS" else b.category
    for row in rows:
        x = pad
        for name, w in row:
            col = COL_TAB_ON if name == active else (COL_HOVER if b.hover == ('tab', name) else COL_TAB)
            _rect(x, y - tab_h, x + w, y, col)
            _text(x + int(8 * s), y - tab_h + int(7 * s), tab_label(name), int(11 * s), COL_TEXT if name == active or not b.search else COL_DIM)
            hits.append(('tab', name, x, y - tab_h, x + w, y))
            x += w + int(4 * s)
        y -= tab_h + int(4 * s)
    grid_top = y - int(4 * s)
    foot_h = int(24 * s)
    b.grid_height = max(0, grid_top - foot_h)
    if b.skin_class == AGENTS and b.reveal_agent and b.grid_height:
        key = SKIN_PREFIX + bpy.context.window_manager.my_previews_enum
        index = next((i for i, row in enumerate(b.shown) if row[0] == key), 0)
        b.scroll = max(0, (index // cols + 1) * cell_h - b.grid_height)
        b.reveal_agent = False
    if b.wearable:
        b.scroll = min(b.scroll, max(0, math.ceil(len(b.shown) / cols) * cell_h - b.grid_height))

    # grid
    applied = ""
    if b.skin_class == AGENTS and b.wearable:
        applied = SKIN_PREFIX + bpy.context.window_manager.my_previews_enum
    elif b.skin_class == STICKERS and b.wearable:
        from . import cs2_stickers
        owner = bpy.data.objects.get(b.skin_weapon)
        item = cs2_stickers.selected(owner) if owner else None
        applied = SKIN_PREFIX + item.key if item else ""
    elif b.skin_class == AGENT_GLOVES and b.wearable:
        from . import cs2_agent_gloves
        owner = bpy.data.objects.get(b.picker_agent[0])
        if owner and owner.session_uid == b.picker_agent[1]:
            applied = SKIN_PREFIX + cs2_agent_gloves.current_key(owner)
    elif b.wearable:
        from . import cs2_vm_gloves
        scene = next((sc for sc in bpy.data.scenes if sc.session_uid == b.picker_scene), None)
        if scene:
            vm = slots.active(scene)
            applied = SKIN_PREFIX + (vm.sleeves if b.skin_class == SLEEVES else cs2_vm_gloves.current_key(vm))
    elif b.section == "SKINS":
        weapon = bpy.data.objects.get(b.skin_weapon)
        applied = SKIN_PREFIX + weapon.get("cs2_skin", "") if weapon is not None else ""
    elif skeleton is not None:
        rig, _sk = anim.find_character(bpy.context)
        act = anim.character_action(rig, skeleton)
        applied = act.get(anim.CLIP_KEY, "") if act is not None else ""
    if b.section != "SKINS":
        b.applied = applied
        if b.blend_only and b.filter_base != b.base():
            b.refilter()
            first, last = b.visible_range(grid_top - foot_h)
    base = b.base() if b.section != "SKINS" else ""
    gpu.state.scissor_test_set(True)
    gpu.state.scissor_set(0, foot_h, W, max(0, grid_top - foot_h))
    first, last = b.visible_range(grid_top - foot_h)
    want = []
    now = time.time()
    for i in range(first, last):
        path, name, category = b.shown[i]
        r, c = divmod(i, cols)
        x0 = pad + c * cell_w
        y1 = grid_top - (r * cell_h - b.scroll)
        y0 = y1 - cell_h + pad
        if y0 > grid_top or y1 < foot_h:
            continue
        if b.scroll_pointer is not None:
            px, py = b.scroll_pointer
            if x0 <= px <= x0 + thumb and max(y0, foot_h) <= py <= min(y1, grid_top):
                b.hover = ('cell', i)
        hovered = b.hover == ('cell', i)
        _rect(x0, y0, x0 + thumb, y1, COL_HOVER if hovered else COL_CELL)
        tx0, ty0, tx1, ty1 = x0, y1 - thumb, x0 + thumb, y1
        drawn = False
        n = None
        if path.startswith(SKIN_PREFIX):
            kit = path[len(SKIN_PREFIX):]
            icon = b.skin_icons.get(kit)
            if icon:
                tex = b.thumbs.get(icon)
                if tex is not None:
                    h4 = thumb if b.wearable and b.skin_class != STICKERS else int(thumb * 0.75)
                    _image(tex, tx0, ty0 + (thumb - h4) // 2, tx1, ty0 + (thumb - h4) // 2 + h4)
                    drawn = True
                else:
                    want.append(icon)
            elif icon is None and (not b.wearable or b.skin_class == STICKERS) and kit not in b.icon_want:
                b.icon_want.append(kit)
            n = None if b.skin_class == AGENTS and not icon else 0
        else:
            preview = b.available.get(path)
            n = preview.frames if preview else None
        if n:
            if hovered and n > 1:
                sprite = f"{preview.stem}.{n}.jpg"
                tex = b.sprites.get(sprite) or b.sprites.load(sprite)
                if tex is not None:
                    frame = int((now - b.hover_since) * preview.fps) % n
                    rows_n = (n + COLS - 1) // COLS
                    cols_n = min(n, COLS)
                    fr, fc = divmod(frame, COLS)
                    uv = (fc / cols_n, 1.0 - (fr + 1) / rows_n, (fc + 1) / cols_n, 1.0 - fr / rows_n)
                    _image(tex, tx0, ty0, tx1, ty1, uv)
                    drawn = True
            if not drawn:
                tpath = preview.stem + ".t.jpg"
                tex = b.thumbs.get(tpath)
                if tex is not None:
                    _image(tex, tx0, ty0, tx1, ty1)
                    drawn = True
                else:
                    want.append(tpath)
        if not drawn:
            _text(tx0 + int(8 * s), ty0 + thumb // 2, "no preview" if n is None else "…", int(10 * s), COL_DIM)
        if path == applied or path == base:
            w = max(1, int(2 * s))
            col = COL_ACCENT if path == applied else COL_TEXT
            for rx0, ry0, rx1, ry1 in ((x0, y0, x0 + thumb, y0 + w), (x0, y1 - w, x0 + thumb, y1),
                                       (x0, y0, x0 + w, y1), (x0 + thumb - w, y0, x0 + thumb, y1)):
                _rect(rx0, ry0, rx1, ry1, col)
        if base and not path.startswith(SKIN_PREFIX):
            # blend mark in the corner: green / yellow / red, "B" on the base, "+" on layers
            m = int(14 * s)
            mx0, my1 = x0 + int(4 * s), y1 - int(4 * s)
            if path == base:
                _rect(mx0, my1 - m, mx0 + m, my1, COL_TEXT)
                _text(mx0 + int(3 * s), my1 - m + int(3 * s), "B", int(10 * s), (0.1, 0.1, 0.1, 1.0))
            else:
                d = b.distance(path)
                col = blend_color(d)
                if col is not None:
                    _rect(mx0, my1 - m, mx0 + m, my1, col)
                elif d == 'layer':
                    _rect(mx0, my1 - m, mx0 + m, my1, COL_TAB)
                    _text(mx0 + int(3 * s), my1 - m + int(2 * s), "+", int(11 * s), COL_TEXT)
        label_name = name[len(b.prefix):] if b.prefix and name.startswith(b.prefix) else name
        if path in b.skin_models and b.category not in MODEL_TABS:
            label_name = ("New · " if b.skin_models[path] == MODEL_TABS[0] else "Legacy · ") + name
        if b.wearable:
            blf.size(0, int(12 * s))
            tx = max(pad, (thumb - blf.dimensions(0, label_name)[0]) / 2)
            _text(x0 + tx, y0 + pad, label_name, int(12 * s), COL_TEXT, thumb - 2 * pad)
        else:
            _text(x0 + int(4 * s), y0 + int(6 * s), label_name, int(10 * s), COL_TEXT if hovered else COL_DIM, thumb - int(8 * s))
        hits.append(('cell', i, x0, max(y0, foot_h), x0 + thumb, min(y1, grid_top)))
    gpu.state.scissor_test_set(False)
    b.queue = want
    if want and not bpy.app.timers.is_registered(_load_thumbs):
        bpy.app.timers.register(_load_thumbs, first_interval=0.01)
    if b.icon_want and not bpy.app.timers.is_registered(_decode_icons):
        bpy.app.timers.register(_decode_icons, first_interval=0.01)

    # scrollbar
    total_rows = (len(b.shown) + cols - 1) // cols
    content = total_rows * cell_h
    view = grid_top - foot_h
    if content > view > 0:
        bar_h = max(int(20 * s), int(view * view / content))
        pos = (b.scroll / (content - view)) * (view - bar_h)
        _rect(W - int(5 * s), grid_top - pos - bar_h, W - int(2 * s), grid_top - pos, COL_HOVER)

    # footer: hovered clip, hint, messages
    _rect(0, 0, W, foot_h, COL_BAR)
    if b.pending:
        text = "Applying " + next((e[1] for e in list(anim._entries) + b.skin_entries if e[0] == b.pending), b.pending) + " …"
    elif b.message and now - b.message_time < 6:
        text = b.message
    elif b.hover and b.hover[0] == 'cell' and b.hover[1] < len(b.shown):
        path, name, category = b.shown[b.hover[1]]
        if b.skin_class == AGENTS and b.wearable:
            text = name
        elif b.wearable:
            text = f"{category}   ·   {name}"
        elif path.startswith(SKIN_PREFIX):
            text = f"{name}   ·   {category}   ·   {_skin_info(path[len(SKIN_PREFIX):])}   ·   click: put it on the weapon"
        else:
            text = f"{name}   ·   {tab_label(category)}   ·   click: apply to the selected character"
            base = b.base()
            if base and base != path:
                base_name = next((e[1] for e in anim._entries if e[0] == base), os.path.basename(base))
                way = blend_direction(base, path)
                where = f"{base_name} → start of this clip" if way == "into" else f"end of this clip → {base_name}" if way else base_name
                text += f"   ·   {where}: {blend_words(b.distance(path))}"
            elif base == path:
                text += "   ·   blend base (right-click another clip to change it)"
    else:
        what = "skins" if b.section == "SKINS" else "animations"
        text = f"{len(b.shown)} {what}   ·   hover: preview   ·   click: apply   ·   right-click: blend base   ·   type: search   ·   Esc: close"
        if b.wearable:
            text = f"{len(b.shown)} {b.skin_title.lower()}   ·   Click to select   ·   Esc to close"
        elif b.section != "SKINS" and b.base():
            text = f"{len(b.shown)} {what}   ·   marks: green blends well, yellow check it, red does not (from the base B)   ·   right-click: blend base"
    _text(pad, int(7 * s), text, int(11 * s), COL_DIM, W - 2 * pad)
    if b.pending:
        _rect(0, 0, W, H, (0, 0, 0, 0.35))
    b.scroll_pointer = None
    b.hits = hits
    gpu.state.blend_set('NONE')


# ----------------------------------------------------------------------------------------------
# Window and modal operator
# ----------------------------------------------------------------------------------------------

def _find_window(ptr):
    for win in bpy.context.window_manager.windows:
        if win.as_pointer() == ptr:
            return win
    return None


def _browser_area(win):
    for area in win.screen.areas:
        if area.as_pointer() == _browser.area_ptr:
            return area
    return None


def _main_view3d(exclude_ptr):
    for win in bpy.context.window_manager.windows:
        if win.as_pointer() == exclude_ptr:
            continue
        for area in win.screen.areas:
            if area.type == 'VIEW_3D':
                region = next((r for r in area.regions if r.type == 'WINDOW'), None)
                return win, area, region
    return None, None, None


class CS2_OT_anim_browser(bpy.types.Operator):
    """Open the animation browser: the library with live previews in its own window"""
    bl_idname = "cs2_anim.browser"
    bl_label = "Animation Browser"

    def execute(self, context):
        b = _browser
        if _find_window(b.window_ptr) is not None and b.handler is not None:
            self.report({'INFO'}, "The animation browser is already open.")
            return {'CANCELLED'}
        if not anim._entries and not b.wearable:
            anim.fill_library()
        if b.section == "SKINS" and not b.skin_class:
            b.section = "CS2"
        before = {w.as_pointer() for w in context.window_manager.windows}
        bpy.ops.screen.userpref_show('INVOKE_DEFAULT')
        win = next((w for w in context.window_manager.windows if w.as_pointer() not in before), None)
        if win is None:
            # the Preferences were open already: Blender raised that window, take it over
            win = next((w for w in context.window_manager.windows
                        if len(w.screen.areas) == 1 and w.screen.areas[0].type == 'PREFERENCES'), None)
        if win is None:
            self.report({'ERROR'}, "Could not open a window.")
            return {'CANCELLED'}
        area = win.screen.areas[0]
        area.type = 'CLIP_EDITOR'
        space = area.spaces.active
        space.clip = None
        for attr in ("show_region_header", "show_region_toolbar", "show_region_ui", "show_region_hud"):
            if hasattr(space, attr):
                setattr(space, attr, False)
        region = next(r for r in area.regions if r.type == 'WINDOW')
        with context.temp_override(window=win, area=area, region=region):
            bpy.ops.cs2_anim.browser_run('INVOKE_DEFAULT')
        return {'FINISHED'}


class CS2_OT_anim_browser_run(bpy.types.Operator):
    bl_idname = "cs2_anim.browser_run"
    bl_label = "Animation Browser (running)"
    bl_options = {'INTERNAL'}

    def invoke(self, context, event):
        b = _browser
        b.window_ptr = context.window.as_pointer()
        b.area_ptr = context.area.as_pointer()
        b.refilter()
        if not b.wearable:
            b.rescan()
        b.handler = bpy.types.SpaceClipEditor.draw_handler_add(draw_browser, (), 'WINDOW', 'POST_PIXEL')
        context.window_manager.modal_handler_add(self)
        self.set_timer(context, 0.05)
        context.area.tag_redraw()
        return {'RUNNING_MODAL'}

    # -- helpers
    def set_timer(self, context, step):
        b = _browser
        if step == b.timer_step:
            return
        wm = context.window_manager
        if b.timer is not None:
            wm.event_timer_remove(b.timer)
            b.timer = None
        b.timer_step = step
        if step:
            win = _find_window(b.window_ptr)
            if win is not None:
                b.timer = wm.event_timer_add(step, window=win)

    def cleanup(self, context):
        b = _browser
        if b.handler is not None:
            bpy.types.SpaceClipEditor.draw_handler_remove(b.handler, 'WINDOW')
            b.handler = None
        if b.timer is not None:
            context.window_manager.event_timer_remove(b.timer)
            b.timer = None
        b.timer_step = 0.0
        b.thumbs.clear()
        b.sprites.clear()
        b.queue = []
        b.scroll_pointer = None
        b.pending = None
        b.window_ptr = b.area_ptr = 0
        if b.wearable:
            b.section, b.skin_class = "CS2", ""
            b.skin_entries, b.skin_icons = [], {}
            b.category, b.search = "All", ""
        for fn in (_load_thumbs, _apply_pending, _decode_icons):
            if bpy.app.timers.is_registered(fn):
                bpy.app.timers.unregister(fn)

    def cancel(self, context):
        self.cleanup(context)

    def redraw(self, context):
        win = _find_window(_browser.window_ptr)
        area = _browser_area(win) if win else None
        if area is not None:
            area.tag_redraw()

    def mouse(self, context, event):
        win = _find_window(_browser.window_ptr)
        area = _browser_area(win) if win else None
        if area is None:
            return None
        region = next(r for r in area.regions if r.type == 'WINDOW')
        return event.mouse_x - region.x, event.mouse_y - region.y

    def hit(self, pos):
        if pos is None:
            return None
        x, y = pos
        for kind, value, x0, y0, x1, y1 in _browser.hits:
            if x0 <= x <= x1 and y0 <= y <= y1:
                return (kind, value)
        return None

    def close(self, context, win):
        ptr = win.as_pointer()
        self.cleanup(context)
        bpy.app.timers.register(lambda: _close_window(ptr), first_interval=0.01)
        return {'FINISHED'}

    # -- events
    def modal(self, context, event):
        b = _browser
        win = _find_window(b.window_ptr)
        if win is None or _browser_area(win) is None:
            self.cleanup(context)
            return {'CANCELLED'}
        area = _browser_area(win)
        if area.type != 'CLIP_EDITOR':
            self.cleanup(context)
            return {'CANCELLED'}
        etype, value = event.type, event.value

        if etype == 'TIMER':
            if not b.wearable and time.time() - b.scan_time > (2.0 if b.progress[2] or b.index_progress[2] else 30.0):
                previous = b.available, b.progress, b.index_progress
                b.rescan()
                if previous != (b.available, b.progress, b.index_progress):
                    self.redraw(context)
            preview = None
            if b.hover and b.hover[0] == 'cell' and b.hover[1] < len(b.shown):
                preview = b.available.get(b.shown[b.hover[1]][0])
            playing = preview is not None and preview.frames > 1
            if playing:
                self.redraw(context)
            step = 0.05 if playing else (1.0 if b.progress[2] or b.index_progress[2] else 0.0)
            self.set_timer(context, step)
            return {'PASS_THROUGH'}

        if etype == 'WINDOW_DEACTIVATE':
            b.scroll_pointer = None
            b.hover = None                     # the mouse left: stop the preview
            self.redraw(context)
            return {'PASS_THROUGH'}
        pos = self.mouse(context, event)
        if etype == 'MOUSEMOVE':
            b.scroll_pointer = None
            h = self.hit(pos)
            if h != b.hover:
                b.hover = h
                b.hover_since = time.time()
                self.redraw(context)
                if h is not None and h[0] == 'cell':
                    self.set_timer(context, 0.05)
            return {'RUNNING_MODAL'}
        if etype in ('WHEELUPMOUSE', 'WHEELDOWNMOUSE', 'TRACKPADPAN'):
            s, thumb, pad, cell_w, cell_h, cols = b.grid_metrics()
            if etype == 'TRACKPADPAN':
                delta = event.mouse_y - event.mouse_prev_y
            else:
                delta = cell_h * 0.6 * (1 if etype == 'WHEELDOWNMOUSE' else -1)
            rows = (len(b.shown) + cols - 1) // cols
            b.scroll = max(0.0, min(b.scroll + delta, max(0.0, rows * cell_h - b.grid_height)))
            # The old hit rectangles still refer to the rows before scrolling.
            b.hover = None
            b.scroll_pointer = pos
            self.redraw(context)
            self.set_timer(context, 0.05)
            return {'RUNNING_MODAL'}
        if etype == 'LEFTMOUSE' and value == 'PRESS':
            h = self.hit(pos)
            if h is None:
                return {'RUNNING_MODAL'}
            kind, val = h
            if kind == 'tab':
                b.category = val
                if b.section != "SKINS":
                    b.search = ""
                b.refilter()
            elif kind == 'section' and val != b.section:
                b.section = val
                b.category = "All"
                b.refilter()
            elif kind == 'cell' and val < len(b.shown):
                if b.skin_class == AGENTS and b.wearable:
                    from . import enum_previews_from_directory_items, cs2_legacy_agents
                    wm = context.window_manager
                    key = b.shown[val][0].removeprefix(SKIN_PREFIX)
                    if any(row[0] == key for row in enum_previews_from_directory_items(wm, context)):
                        wm.my_previews_enum = key
                        cs2_legacy_agents._redraw()
                    else:
                        self.report({'WARNING'}, "Agent list changed. Reopen the gallery.")
                    return self.close(context, win)
                b.pending = b.shown[val][0]          # applied by _apply_pending after this redraw
                if not bpy.app.timers.is_registered(_apply_pending):
                    bpy.app.timers.register(_apply_pending, first_interval=0.05)
            elif kind == 'button' and val == 'job':
                if b.progress[2]:
                    stop_job()
                else:
                    start_job()
                b.rescan()
                self.set_timer(context, 1.0)
            elif kind == 'button' and val == 'clear':
                b.search = ""
                b.refilter()
            elif kind == 'button' and val == 'blend':
                b.blend_only = not b.blend_only
                b.refilter()
            elif kind == 'button' and val == 'index':
                if not b.index_progress[2]:
                    start_index_job()
                b.rescan()
                self.set_timer(context, 1.0)
            self.redraw(context)
            return {'RUNNING_MODAL'}
        if value == 'PRESS':
            if etype == 'ESC':
                if b.search:
                    b.search = ""
                    b.refilter()
                    self.redraw(context)
                    return {'RUNNING_MODAL'}
                return self.close(context, win)
            if etype == 'BACK_SPACE':
                b.search = "" if event.ctrl else b.search[:-1]
                b.refilter()
                self.redraw(context)
                return {'RUNNING_MODAL'}
            if event.unicode and event.unicode.isprintable() and not event.ctrl and not event.alt:
                b.search += event.unicode
                b.refilter()
                self.redraw(context)
                return {'RUNNING_MODAL'}
        if etype == 'RIGHTMOUSE' and value == 'PRESS':
            h = self.hit(pos)
            if h is not None and h[0] == 'cell' and h[1] < len(b.shown) and b.section != "SKINS":
                path = b.shown[h[1]][0]
                b.blend_base = "" if b.blend_base == path else path       # again: back to the applied clip
                if b.blend_only:
                    b.refilter()
                self.redraw(context)
            return {'RUNNING_MODAL'}
        if etype in ('LEFTMOUSE', 'RIGHTMOUSE', 'MIDDLEMOUSE') or etype.startswith(('NDOF', 'EVT_TWEAK')):
            return {'RUNNING_MODAL'}
        return {'PASS_THROUGH'}


def _redraw_browser():
    win = _find_window(_browser.window_ptr)
    area = _browser_area(win) if win else None
    if area is not None:
        area.tag_redraw()


def _load_thumbs():
    """App timer: load the thumbnails the last draw asked for, a few per tick."""
    b = _browser
    if not b.window_ptr:
        b.queue = []
        return None
    loaded = 0
    while b.queue and loaded < 12:
        if b.thumbs.load(b.queue.pop(0)) is not None:
            loaded += 1
    if loaded:
        _redraw_browser()
    return 0.02 if b.queue else None


def _skin_info(kit):
    from . import cs2_skins
    k = cs2_skins.catalog()["kits"].get(kit, {})
    return MODEL_TABS[bool(k.get("legacy"))] + f"   ·   wear {k.get('wear_min', 0):.2f} - {k.get('wear_max', 1):.2f}"


def _decode_icons():
    """App timer: turn a few of the wanted skin icons into files."""
    from . import cs2_skins
    b = _browser
    if b.wearable and b.skin_class != STICKERS:
        return None
    done = 0
    while b.icon_want and done < 3:
        kit = b.icon_want.pop(0)
        if kit in b.skin_icons:
            continue
        try:
            if b.skin_class == STICKERS:
                b.skin_icons[kit] = cs2_skins.stickers.icon(kit) or ""
            else:
                b.skin_icons[kit] = cs2_skins.icon_file(b.skin_class, kit) or ""
        except Exception as exc:  # noqa: BLE001
            print("CS2 skin icon", kit, exc)
            b.skin_icons[kit] = ""
        done += 1
    if done:
        _redraw_browser()
    return 0.01 if b.icon_want else None


def open_stickers(context, owner, catalog):
    entries = []
    for key, title in catalog.items():
        family = next((name for name in ('Holo', 'Foil', 'Gold', 'Glitter', 'Lenticular')
                       if name.lower() in title.lower()), "Paper")
        entries.append((key, title, family))
    _browser.skin_weapon = owner.name
    _browser.sticker_owner = owner.session_uid
    return open_wearable(context, STICKERS, sorted(entries, key=lambda e: e[1].casefold()), {})


class CS2_OT_choose_agent(bpy.types.Operator):
    """Scroll or type to search, then click a portrait to select an agent"""
    bl_idname = "am.choose_agent"
    bl_label = "Choose Agent"

    def execute(self, context):
        from . import cs2_legacy_agents as legacy, enum_previews_from_directory_items, get_addon_path
        entries, icons = [], {}
        for key, title, _, icon, _ in enum_previews_from_directory_items(context.window_manager, context):
            local = key.startswith(legacy.PREFIX)
            entries.append((key, title, "CS:GO" if local else "CS2"))
            if local:
                icons[key] = str(legacy._models[key.removesuffix('.png')][2]) if isinstance(icon, int) else ""
            else:
                icons[key] = os.path.join(get_addon_path(), "images", key)
        return open_wearable(context, AGENTS, entries, icons)


def open_wearable(context, kind, entries, icons, *, agent=None):
    """Same window, GPU cache, search and selection behavior as weapon skins."""
    b = _browser
    b.picker_window = context.window.as_pointer()
    b.picker_scene = context.scene.session_uid
    vm = slots.active(context.scene)
    b.picker_vm = (vm.path_from_id(), vm.root.session_uid if vm.root else 0)
    b.picker_agent = (agent.name, agent.session_uid) if agent else None
    b.skin_class = kind
    b.reveal_agent = kind == AGENTS
    b.skin_models.clear()
    b.skin_title = {SLEEVES: "Sleeves", GLOVES: "Gloves", AGENT_GLOVES: "Agent Gloves",
                    AGENTS: "Agents", STICKERS: "Stickers"}[kind]
    b.skin_entries = [(SKIN_PREFIX + key, title, family) for key, title, family in entries]
    b.skin_categories = list(dict.fromkeys(row[2] for row in entries))
    b.skin_icons, b.icon_want = icons, []
    b.section, b.category, b.search = "SKINS", "All", ""
    b.pending, b.hover, b.message = None, None, ""
    b.refilter()
    if _find_window(b.window_ptr) is None or b.handler is None:
        return bpy.ops.cs2_anim.browser()
    _redraw_browser()
    return {'FINISHED'}


def open_skins(context, weapon_name, cls):
    """The browser on the skins of a weapon (opens the window if needed)."""
    from . import cs2_skins
    b = _browser
    cat = cs2_skins.catalog()
    b.skin_weapon = weapon_name
    if cls != b.skin_class:
        b.skin_icons = {}
        b.pending, b.hover, b.message, b.icon_want = None, None, "", []
    b.skin_class = cls
    b.skin_title = cat["weapons"][cls]["title"]
    kits = cat["kits"]
    keys = sorted(cat["weapons"][cls]["kits"], key=lambda k: (kits[k]["legacy"], kits[k]["title"].casefold()))
    b.skin_models = {SKIN_PREFIX + k: MODEL_TABS[kits[k]["legacy"]] for k in keys}
    b.skin_entries = [(SKIN_PREFIX + k, kits[k]["title"], cs2_skins.item_rarity(kits[k]["rarity"], cls))
                      for k in keys]
    present = {e[2] for e in b.skin_entries}
    b.skin_categories = [title for title in MODEL_TABS if title in b.skin_models.values()]
    b.skin_categories.extend(title for _key, title in cs2_skins.RARITIES if title in present)
    b.section = "SKINS"
    b.category = "All"
    b.search = ""
    b.refilter()
    if _find_window(b.window_ptr) is None or b.handler is None:
        bpy.ops.cs2_anim.browser()
    else:
        _redraw_browser()


def _apply_pending():
    """App timer: apply the clicked clip (after the "Applying" overlay was drawn)."""
    b = _browser
    path, b.pending = b.pending, None
    if not path or not b.window_ptr:
        return None
    if b.wearable:
        win = _find_window(b.picker_window)
        if not win or win.scene.session_uid != b.picker_scene:
            b.message, b.message_time = f"Reopen {b.skin_title} in the current scene", time.time()
            _redraw_browser()
            return None
        vm = slots.active(win.scene)
        if b.skin_class == STICKERS:
            owner = win.scene.objects.get(b.skin_weapon)
            if not owner or owner.session_uid != b.sticker_owner:
                b.message, b.message_time = "Reopen Stickers for this model", time.time()
                _redraw_browser()
                return None
        elif b.skin_class == AGENT_GLOVES:
            owner = win.scene.objects.get(b.picker_agent[0])
            if not owner or owner.session_uid != b.picker_agent[1]:
                b.message, b.message_time = "Reopen Gloves for this agent", time.time()
                _redraw_browser()
                return None
        elif b.picker_vm != (vm.path_from_id(), vm.root.session_uid if vm.root else 0):
            b.message, b.message_time = f"Reopen {b.skin_title} for this Viewmodel", time.time()
            _redraw_browser()
            return None
        area = next((a for a in win.screen.areas if a.type == 'VIEW_3D'), None)
        region = next((r for r in area.regions if r.type == 'WINDOW'), None) if area else None
        if not region:
            win = None
    else:
        win, area, region = _main_view3d(b.window_ptr)
    if win is None:
        b.message = "No 3D View to apply the animation in."
    elif b.wearable and path.startswith(SKIN_PREFIX):
        family, _, name = path[len(SKIN_PREFIX):].partition(':')
        with bpy.context.temp_override(window=win, area=area, region=region):
            try:
                if b.skin_class == STICKERS:
                    result = bpy.ops.cs2_sticker.edit('EXEC_DEFAULT', weapon=b.skin_weapon, action='ADD',
                                                     key=path[len(SKIN_PREFIX):])
                elif b.skin_class == SLEEVES:
                    result = bpy.ops.cs2_vm.sleeves('EXEC_DEFAULT', key=family)
                elif b.skin_class == AGENT_GLOVES:
                    result = bpy.ops.am.equip_gloves('EXEC_DEFAULT', target=owner.name,
                                                      glove_id=family, skin=name)
                else:
                    result = bpy.ops.cs2_vm.select_gloves('EXEC_DEFAULT', glove_id=family, skin=name)
                b.message = ("Preparing model…" if 'RUNNING_MODAL' in result else
                             "Not applied" if 'CANCELLED' in result else
                             next((e[1] for e in b.skin_entries if e[0] == path), name))
            except RuntimeError as exc:
                b.message = str(exc).splitlines()[-1]
        for a in win.screen.areas:
            a.tag_redraw()
    elif path.startswith(SKIN_PREFIX):
        kit = path[len(SKIN_PREFIX):]
        with bpy.context.temp_override(window=win, area=area, region=region):
            try:
                bpy.ops.cs2_skin.apply('EXEC_DEFAULT', kit=kit, weapon=b.skin_weapon)
                from . import cs2_skins
                b.message = cs2_skins.last_note or (next((e[1] for e in b.skin_entries if e[0] == path), kit) + " is on the weapon.")
            except RuntimeError as exc:
                b.message = str(exc).splitlines()[-1]
        for a in win.screen.areas:
            a.tag_redraw()
    else:
        with bpy.context.temp_override(window=win, area=area, region=region):
            rig, skeleton = anim.find_character(bpy.context)
            if skeleton is None:
                b.message = "Select a character in the 3D View first."
            else:
                try:
                    bpy.ops.cs2_anim.apply('EXEC_DEFAULT', clip_path=path)
                    name = next((e[1] for e in anim._entries if e[0] == path), path)
                    b.message = f"{name} applied to {skeleton.name.split('/')[-1].split('.vmdl')[0]}."
                except RuntimeError as exc:
                    b.message = str(exc).splitlines()[-1]
        for a in win.screen.areas:
            a.tag_redraw()
    b.message_time = time.time()
    _redraw_browser()
    return None


def _close_window(ptr):
    win = _find_window(ptr)
    if win is not None:
        with bpy.context.temp_override(window=win):
            bpy.ops.wm.window_close()
    return None


classes = (CS2_OT_anim_browser, CS2_OT_anim_browser_run, CS2_OT_choose_agent)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)


def unregister():
    b = _browser
    if b.handler is not None:
        bpy.types.SpaceClipEditor.draw_handler_remove(b.handler, 'WINDOW')
        b.handler = None
    b.thumbs.clear()
    b.sprites.clear()
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
