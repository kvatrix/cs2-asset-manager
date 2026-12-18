"""CS2 weapon skins (paint kits) on the imported weapons.

Everything comes from the game files: items_game.txt (paint kits: style, wear range, legacy
model), csgo_english.txt (names), the econ icons (which weapon takes which kit, and the
thumbnails), each kit's composite material (.vcompmat: seed ranges) and paint material (.vmat:
style, colours, pattern, roughness), and the weapon's composite inputs (paint-by-number masks,
ambient occlusion). Textures are decoded once into a cache (BC formats as .dds, which Blender
reads itself).

CS2 builds the skin texture with its own compositor (shader csgo_customweapon); here a
Blender material does the same work per pixel, after Valve's finish guide
(counter-strike.net/workshop/workshopfinishes): the styles' colour layering, the pattern's
alpha for durability, wear revealing the substrate (the weapon's own material), grime with
wear. Kits made for the CS:GO model ("use_legacy_model") go on the weapon's body_legacy mesh."""
import hashlib
import json
import math
import os
import re
import struct

import bpy
import numpy as np
from bpy.app.handlers import persistent

from . import cs2_anim as anim
from . import cs2_gamedata as gd
from . import cs2_stickers as stickers

# F_PAINT_STYLE of the paint .vmat (items_game "style" is one more)
STYLES = {0: "Solid Color", 1: "Hydrographic", 2: "Spray-Paint", 3: "Anodized", 4: "Anodized Multicolored",
          5: "Anodized Airbrushed", 6: "Custom Paint", 7: "Patina", 8: "Gunsmith"}
RARITIES = [("unusual", "★"), ("immortal", "Contraband"), ("ancient", "Covert"), ("legendary", "Classified"),
            ("mythical", "Restricted"), ("rare", "Mil-Spec"), ("uncommon", "Industrial"), ("common", "Consumer"), ("other", "Other")]
WEARS = [(0.07, "Factory New"), (0.15, "Minimal Wear"), (0.38, "Field-Tested"), (0.45, "Well-Worn"), (1.01, "Battle-Scarred")]
ICON_DIR = "panorama/images/econ/default_generated/"
CATALOG_VERSION = 4


RARITY_STEPS = ["common", "uncommon", "rare", "mythical", "legendary", "ancient", "immortal"]


def item_rarity(kit_rarity, cls):
    """Grade shown for the skin on a weapon: the paint kit's rarity one step up (Asiimov's kit is
    'legendary', the AK-47 | Asiimov is Covert); knives and gloves are star items."""
    if "knife" in cls or "bayonet" in cls:
        return "★"
    if kit_rarity not in RARITY_STEPS:
        return "Other"
    key = RARITY_STEPS[min(RARITY_STEPS.index(kit_rarity) + 1, len(RARITY_STEPS) - 1)]
    return dict(RARITIES).get(key, "Other")


def wear_name(w):
    return next(name for top, name in WEARS if w < top)


def cache_dir(*sub):
    path = os.path.join(bpy.utils.user_resource('CONFIG'), "cs2_asset_manager_v3", "skins", *sub)
    os.makedirs(path, exist_ok=True)
    return path


_pak = {}


def pak():
    """pak01 listing the files skins need (the add-on's cached one keeps only animations)."""
    if "v" not in _pak:
        _pak["v"] = gd.VPK(anim.game_vpk_path(), {'vtex_c', 'vmat_c', 'vcompmat_c', 'txt'})
    return _pak["v"]


# ----------------------------------------------------------------------------------------------
# KeyValues and the catalog
# ----------------------------------------------------------------------------------------------

_TOKEN = re.compile(r'"((?:[^"\\]|\\.)*)"|(\{)|(\})|//[^\n]*')


def parse_kv(text):
    """Valve KeyValues text -> nested dicts; duplicate keys holding blocks are merged."""
    root = {}
    stack = [root]
    key = None
    for m in _TOKEN.finditer(text):
        s, ob, cb = m.group(1), m.group(2), m.group(3)
        if ob:
            cur = stack[-1]
            d = cur.get(key) if isinstance(cur.get(key), dict) else None
            if d is None:
                d = {}
                cur[key] = d
            stack.append(d)
            key = None
        elif cb:
            if len(stack) > 1:
                stack.pop()
            key = None
        elif s is not None:
            if key is None:
                key = s
            else:
                stack[-1][key] = s
                key = None
    return root


_catalog = {}


def catalog():
    """{'kits': {kit: {...}}, 'weapons': {class: {'model': 'ak47', 'kits': [...]}}}, cached
    on disk until the game updates."""
    if _catalog:
        return _catalog
    vpk_path = anim.game_vpk_path()
    st = os.stat(vpk_path)
    stamp = [CATALOG_VERSION, st.st_size, int(st.st_mtime)]
    path = os.path.join(cache_dir(), "catalog.json")
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        if data.get("stamp") == stamp:
            _catalog.update(data)
            return _catalog
    except (OSError, ValueError):
        pass
    v = pak()
    ig = parse_kv(v.read('scripts/items/items_game.txt').decode('utf-8', 'replace')).get('items_game', {})
    lang = parse_kv(v.read('resource/csgo_english.txt').decode('utf-8-sig', 'replace'))
    tokens = {k.lower(): s for k, s in lang.get('lang', {}).get('Tokens', {}).items()}

    def text(tag):
        return tokens.get((tag or "").lstrip('#').lower(), "")

    rarity = ig.get('paint_kits_rarity', {})
    kits = {}
    for pid, k in ig.get('paint_kits', {}).items():
        if not isinstance(k, dict) or 'name' not in k or k['name'] in ('default', 'workshop_default'):
            continue
        kits[k['name']] = {
            "id": int(pid) if pid.isdigit() else 0,
            "title": text(k.get('description_tag')) or k['name'],
            "style": int(k.get('style', 0) or 0) - 1,
            "wear_min": float(k.get('wear_remap_min', 0.0)), "wear_max": float(k.get('wear_remap_max', 1.0)),
            "legacy": k.get('use_legacy_model') == "1",
            "rarity": rarity.get(k['name'], ""),
        }
    stickers = {}
    for item in ig.get('sticker_kits', {}).values():
        if not isinstance(item, dict):
            continue
        token = item.get('item_name', '').lstrip('#')
        key = item.get('sticker_material', '').lower()
        if not token.lower().startswith('stickerkit') or not key or key == 'default':
            continue
        if f'stickers/{key}.vmat_c' in v.entries:
            stickers[key] = text(token) or item.get('name', key)
    prefabs = ig.get('prefabs', {})

    def inherited(it, key):
        for _ in range(12):
            if not it:
                return None
            if key in it:
                return it[key]
            it = prefabs.get(it.get('prefab', '').split(' ')[0])
        return None

    def model_of(it):
        return inherited(it, 'model_player')

    weapons = {}
    for it in ig.get('items', {}).values():
        if isinstance(it, dict) and it.get('name', '').startswith('weapon_'):
            m = model_of(it)
            if m and m.startswith('weapons/models/'):
                weapons[it['name']] = {"model": os.path.dirname(m)[len('weapons/models/'):],
                                       "title": text(inherited(it, 'item_name')) or it['name'], "kits": []}
    classes = sorted(weapons, key=len, reverse=True)
    for name in v.entries:
        if not (name.startswith(ICON_DIR) and name.endswith('_light_png.vtex_c')):
            continue
        stem = name[len(ICON_DIR):-len('_light_png.vtex_c')]
        for cls in classes:
            if stem.startswith(cls + '_') and stem[len(cls) + 1:] in kits:
                weapons[cls]["kits"].append(stem[len(cls) + 1:])
                break
    for w in weapons.values():
        w["kits"].sort(key=lambda k: kits[k]["title"].lower())
    data = {"stamp": stamp, "kits": kits, "stickers": stickers,
            "weapons": {c: w for c, w in weapons.items() if w["kits"]}}
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh)
    _catalog.update(data)
    return _catalog


def model_key_of(obj):
    """'ak47' / 'knife_karambit' of an imported weapon: from its stored model path, else from the
    object name the glTF importer gives every part (weapons/models/ak47/weapon_rif_ak47.vmdl_c...)."""
    for path in (obj.get('cs2_game_resource') or "", obj.get(anim.MODEL_PATH_KEY) or "", obj.get(MODEL_KEY) or "", obj.name):
        path = path.replace('\\', '/').lower()
        if 'weapons/models/' in path:
            return os.path.dirname(path.split('weapons/models/', 1)[1])
    return None


def weapon_class(weapon):
    """Item class of an imported weapon (weapon_ak47) from its model path."""
    model = model_key_of(weapon)
    if model is None:
        return None
    for cls, w in catalog()["weapons"].items():
        if w["model"].lower() == model:
            return cls
    return None


# ----------------------------------------------------------------------------------------------
# Textures
# ----------------------------------------------------------------------------------------------

DXGI = {1: 71, 2: 77, 19: 95, 20: 98, 21: 83, 27: 80}      # vtex format -> DXGI (BC1, BC3, BC6H, BC7, BC5, BC4)
BLOCK = {71: 8, 77: 16, 95: 16, 98: 16, 83: 16, 80: 8}


def _vtex_top_mip(b):
    p, size = gd.resource_blocks(b)['DATA']
    _ver, _flags, _r0, _r1, _r2, _r3, w, h, _depth, fmt, mips, _pic = struct.unpack_from('<HH4fHHHBBI', b, p)
    if fmt == 16:
        start = b.find(b'\x89PNG\r\n\x1a\n', p + size)
        if start < 0:
            raise ValueError("Invalid embedded PNG")
        return w, h, fmt, b[start:]
    extra_off, extra_count = struct.unpack_from('<II', b, p + 32)
    q = p + 32 + extra_off
    compressed = None
    for i in range(extra_count):
        typ, off, esz = struct.unpack_from('<III', b, q + i * 12)
        if typ == 4:                                    # compressed mip sizes: (?, ?, count) then one size per mip
            at = q + i * 12 + 4 + off
            count = struct.unpack_from('<I', b, at + 8)[0]
            compressed = struct.unpack_from('<%dI' % count, b, at + 12)
    sizes = []
    for m in range(max(1, mips)):
        mw, mh = max(1, w >> m), max(1, h >> m)
        if fmt in DXGI:
            sizes.append(((mw + 3) // 4) * ((mh + 3) // 4) * BLOCK[DXGI[fmt]])
        elif fmt in (4, 28):
            sizes.append(mw * mh * 4)
        elif fmt == 10:
            sizes.append(mw * mh * 8)
        else:
            raise RuntimeError("texture format %d not supported" % fmt)
    raw = b[p + size:]
    # mips are stored smallest first, so the top level is the last chunk; each mip is its own
    # LZ4 block when compressed (a size equal to the raw size means stored as it is)
    if compressed:
        chunk = raw[sum(compressed) - compressed[0]:sum(compressed)]
        top = chunk if compressed[0] == sizes[0] else gd._lz4_block(chunk, sizes[0])
    else:
        top = raw[sum(sizes) - sizes[0]:sum(sizes)]
    return w, h, fmt, top


def texture_file(path):
    """A game texture as a file Blender opens (cached): .dds for BC formats, .png otherwise."""
    name = path if path.endswith('_c') else path + '_c'
    from .game_assets import revision
    key = hashlib.md5((revision(anim.game_vpk_path()) + name).encode()).hexdigest()[:16]
    folder = cache_dir("textures")
    for ext in ('.dds', '.png'):
        out = os.path.join(folder, key + ext)
        if os.path.exists(out):
            return out
    v = pak()
    if name not in v.entries:
        return None
    w, h, fmt, data = _vtex_top_mip(v.read(name))
    if fmt == 16:
        out = os.path.join(folder, key + '.png')
        with open(out + '.part', 'wb') as fh:
            fh.write(data)
        os.replace(out + '.part', out)
        return out
    if fmt in DXGI:
        out = os.path.join(folder, key + '.dds')
        hdr = struct.pack('<4sIIIIIII44sIIIIIIIIIIIII', b'DDS ', 124, 0x1 | 0x2 | 0x4 | 0x1000 | 0x80000, h, w, len(data),
                          0, 1, b'\0' * 44, 32, 0x4, 0x30315844, 0, 0, 0, 0, 0, 0x1000, 0, 0, 0, 0)
        with open(out + '.part', 'wb') as fh:
            fh.write(hdr + struct.pack('<IIIII', DXGI[fmt], 3, 0, 1, 0) + data)
        os.replace(out + '.part', out)
        return out
    if fmt in (4, 28):
        px = np.frombuffer(data, dtype=np.uint8).reshape(h, w, 4).astype(np.float32) / 255.0
        if fmt == 28:
            px = px[..., [2, 1, 0, 3]]
        out = os.path.join(folder, key + '.png')
        img = bpy.data.images.new(".cs2_skin_tex", w, h, alpha=True)
        img.pixels.foreach_set(np.ascontiguousarray(px[::-1]).ravel())
        img.filepath_raw = out + '.part.png'
        img.file_format = 'PNG'
        img.save()
        bpy.data.images.remove(img)
        os.replace(out + '.part.png', out)
        return out
    return None


def icon_file(cls, kit, wear="light"):
    return texture_file(f"{ICON_DIR}{cls}_{kit}_{wear}_png.vtex")


def load_image(path, color=True):
    """Blender image of a cached texture (one datablock per file)."""
    if not path:
        return None
    name = "CS2 " + os.path.basename(path)
    img = bpy.data.images.get(name)
    if img is None or bpy.path.abspath(img.filepath) != path:
        img = bpy.data.images.load(path, check_existing=True)
        img.name = name
    img.colorspace_settings.name = 'sRGB' if color else 'Non-Color'
    img.alpha_mode = 'CHANNEL_PACKED'
    return img


# ----------------------------------------------------------------------------------------------
# Paint kits and composite inputs
# ----------------------------------------------------------------------------------------------

def _material_params(path):
    d = gd.resource_data(pak().read(path if path.endswith('_c') else path + '_c'))
    out = {"ints": {}, "floats": {}, "vectors": {}, "textures": {}}
    for p in d.get("m_intParams", []):
        out["ints"][p["m_name"]] = p["m_nValue"]
    for p in d.get("m_floatParams", []):
        out["floats"][p["m_name"]] = p["m_flValue"]
    for p in d.get("m_vectorParams", []):
        out["vectors"][p["m_name"]] = list(p["m_value"])
    for p in d.get("m_textureParams", []):
        out["textures"][p["m_name"]] = p["m_pValue"]
    for p in d.get("m_stringAttributes", []):
        if p.get("m_name") == "layer_name_1":                 # composite inputs: the material they paint
            out["target"] = os.path.splitext(os.path.basename(p["m_value"].replace('\\', '/')))[0]
    return out


_compmats = {}
_paints = {}


def paint_kit(kit):
    """Paint material params and the seed ranges of a kit (kept for the session)."""
    hit = _paints.get(kit)
    if hit is not None:
        return hit
    if not _compmats:
        for n in pak().entries:
            if n.endswith('.vcompmat_c'):
                _compmats.setdefault(os.path.basename(n)[:-len('.vcompmat_c')], n)
    path = _compmats.get(kit)
    vmat, bounds, loose = None, {}, []
    if path:
        doc = gd.resource_data(pak().read(path))
        for point in doc.get("m_Points", []):
            for proc in point.get("m_vecCompositeMaterialAssemblyProcedures", []):
                for c in proc.get("m_vecCompositeInputContainers", []):
                    if c.get("m_strAlias") == "paint" and c.get("m_strSpecificContainerMaterial"):
                        vmat = c["m_strSpecificContainerMaterial"]
                    if c.get("m_strAlias") == "econ_instance":
                        for var in c.get("m_vecLooseVariables", []):
                            if var.get("m_bHasFloatBounds") and var.get("m_strName") != "g_flWearAmount":
                                bounds[var["m_strName"]] = (var.get("m_flValueFloatX_Min", 0), var.get("m_flValueFloatX_Max", 0),
                                                             var.get("m_flValueFloatY_Min", 0), var.get("m_flValueFloatY_Max", 0))
                    if c.get("m_nCompositeMaterialInputContainerSourceType") == "CONTAINER_SOURCE_TYPE_LOOSE_VARIABLES":
                        loose += [var for var in c.get("m_vecLooseVariables", [])
                                  if var.get("m_strName") != "g_flWearAmount"]
    if vmat is None:
        vmat = "materials/models/weapons/customization/paints/vmats/%s.vmat" % kit
    params = _material_params(vmat)
    # kits made in CS2 keep their textures, colours and sizes as variables of the composite
    # material over a template paint (workshop/paintkits/templates/*.vmat)
    for var in loose:
        name, kind = var.get("m_strName", ""), var.get("m_nVariableType", "")
        if kind == "LOOSE_VARIABLE_TYPE_FLOAT1":
            params["floats"][name] = var.get("m_flValueFloatX", 0.0)
        elif kind == "LOOSE_VARIABLE_TYPE_FLOAT2":
            params["vectors"][name] = [var.get("m_flValueFloatX", 0.0), var.get("m_flValueFloatY", 0.0)]
        elif kind == "LOOSE_VARIABLE_TYPE_COLOR4":
            params["vectors"][name] = [c / 255.0 for c in var.get("m_cValueColor4", [255, 255, 255])[:3]] + [1.0]
        elif kind == "LOOSE_VARIABLE_TYPE_RESOURCE_TEXTURE" and var.get("m_strTextureRuntimeResourcePath"):
            params["textures"][name] = var["m_strTextureRuntimeResourcePath"]
        elif kind == "LOOSE_VARIABLE_TYPE_BOOLEAN":
            params["ints"][name] = 1 if var.get("m_bValueBoolean") else 0
        elif kind == "LOOSE_VARIABLE_TYPE_INTEGER1":
            params["ints"][name] = var.get("m_nValueIntX", 0)
    params["bounds"] = bounds
    params["style"] = params["ints"].get("F_PAINT_STYLE", catalog()["kits"].get(kit, {}).get("style", 0))
    _paints[kit] = params
    return params


LEGACY_NAMES = {"ak47": "rif_ak47", "m4a1_silencer": "rif_m4a1_s", "m4a4": "rif_m4a1", "cz75a": "pist_cz_75",
                "usp_silencer": "pist_223", "m249": "mach_m249para", "galilar": "rif_galilar"}


def composite_inputs(model, legacy):
    """Paint-by-number masks, AO and sizes of the weapon model (the CS:GO model's for legacy kits)."""
    entries = [n for n in pak().entries if n.endswith('_composite_inputs.vmat_c')]
    path = None
    if legacy:
        name = LEGACY_NAMES.get(model)
        cands = [n for n in entries if n.startswith('materials/models/weapons/customization/')]
        if name:
            path = next((n for n in cands if n.split('/')[-2] == name), None)
        if path is None:
            path = next((n for n in cands if n.split('/')[-2].split('_', 1)[-1] == model), None)
    if path is None:
        prefix = 'weapons/models/%s/' % model
        path = next((n for n in entries if n.startswith(prefix)), None)
    if not path:
        return None
    params = _material_params(path)
    params["cs2_model"] = path.startswith('weapons/models/')
    params["model"] = model
    return params


# ----------------------------------------------------------------------------------------------
# Seed: Valve's uniform random stream (Numerical Recipes ran1), rolled in the order of the
# shared paint composite (_shared_paint_generic.vcompmat)
# ----------------------------------------------------------------------------------------------

class RandomStream:
    NTAB, IA, IM, IQ, IR = 32, 16807, 2147483647, 127773, 2836

    def __init__(self, seed):
        self.idum = seed if seed < 0 else -seed
        self.iy = 0
        self.iv = [0] * self.NTAB

    def _next(self):
        ndiv = 1 + (self.IM - 1) // self.NTAB
        if self.idum <= 0 or not self.iy:
            self.idum = 1 if -self.idum < 1 else -self.idum
            for j in range(self.NTAB + 7, -1, -1):
                k = self.idum // self.IQ
                self.idum = self.IA * (self.idum - k * self.IQ) - self.IR * k
                if self.idum < 0:
                    self.idum += self.IM
                if j < self.NTAB:
                    self.iv[j] = self.idum
            self.iy = self.iv[0]
        k = self.idum // self.IQ
        self.idum = self.IA * (self.idum - k * self.IQ) - self.IR * k
        if self.idum < 0:
            self.idum += self.IM
        j = self.iy // ndiv
        self.iy = self.iv[j]
        self.iv[j] = self.idum
        return self.iy

    def uniform(self, lo, hi):
        f = min(self._next() / self.IM, 1.0 - 1.2e-7)
        return lo + (hi - lo) * f


WEAR_ROLLS = {"g_flWearTexCoordScale": (1.6, 1.8), "g_vWearTexCoordOffset": (0.0, 1.0, 0.0, 1.0),
              "g_flWearTexCoordRotation": (0.0, 360.0), "g_flGrungeTexCoordScale": (1.6, 1.8),
              "g_vGrungeTexCoordOffset": (0.0, 1.0, 0.0, 1.0), "g_flGrungeTexCoordRotation": (0.0, 360.0)}
PATTERN_ROLLS = ("g_vPatternTexCoordOffset", "g_flPatternTexCoordRotation")
ROLL_ORDER = (*PATTERN_ROLLS, *WEAR_ROLLS)


def seed_values(paint, seed):
    """Pattern / wear / grime placement for a seed."""
    rnd = RandomStream(int(seed))
    out = {}
    for name in ROLL_ORDER:
        b = paint["bounds"].get(name) or WEAR_ROLLS.get(name)
        two = name.startswith("g_v")
        if b is None:                                   # not seeded: the paint's own value
            v = list(paint["vectors"].get(name, [0, 0])[:2]) if two else paint["floats"].get(name, 0.0)
        elif two:
            v = [rnd.uniform(b[0], b[1]), rnd.uniform(b[2], b[3])]
        else:
            v = rnd.uniform(b[0], b[1])
        out[name] = v
    return out


def _pattern_varies(paint):
    offset = paint["bounds"].get(PATTERN_ROLLS[0], (0, 0, 0, 0))
    angle = paint["bounds"].get(PATTERN_ROLLS[1], (0, 0, 0, 0))
    return offset[0] != offset[1] or offset[2] != offset[3] or angle[0] != angle[1]


# ----------------------------------------------------------------------------------------------
# The material
# ----------------------------------------------------------------------------------------------

# CS2 models whose scope lenses are part of the weapon's own texture
SCOPED = {"awp", "ssg08", "g3sg1", "scar20", "aug", "sg556"}
GLASS_ATTR = "cs2_glass"             # face attribute: 1 on the scope lenses
SKIN_KEY = "cs2_skin"
ORIGINAL_KEY = "cs2_skin_original"
BASE_KEY = "cs2_skin_base"          # skin material -> the weapon material it was made from (keeps it saved)
MODEL_KEY = "cs2_skin_model"        # skinned mesh -> model path, so it stays a weapon without its root
SEED_INPUTS_KEY = "cs2_skin_seed_inputs"
DEFAULT_WEAR_TEXTURE = "materials/models/weapons/customization/shared/paint_wear_psd_a2abffd8.vtex"
DEFAULT_GRUNGE_TEXTURE = "materials/models/weapons/customization/shared/gun_grunge_psd_f3419fed.vtex"
WEAR_BLACK_LEVEL = 0.32             # the shared wear texture starts at ~0.32, not at black
WEAR_THRESHOLD_SCALE = 0.52
WEAR_THRESHOLD_POWER = 0.60        # retain visible changes on finishes with a very low maximum float


def skin_meshes(weapon):
    """(hd meshes, legacy meshes) under the weapon root (the left gun's too), or the weapon
    itself when it is a lone mesh."""
    hd, legacy = [], []
    for ob in ([weapon] if weapon.type == 'MESH' else weapon.children_recursive):
        if ob.type != 'MESH':
            continue
        name = (ob.name + " " + ob.data.name).lower()
        if ".eholster" in name:
            continue
        (legacy if "legacy" in name else hd).append(ob)
    return hd, legacy


def _show_model(hd, legacy, targets):
    """Keep the visible part active when changing mesh generation."""
    layer = bpy.context.view_layer
    active = layer.objects.active
    switch = active in hd + legacy and active not in targets
    for ob in hd + legacy:
        ob.hide_render = ob.hide_viewport = ob not in targets
    if hd and legacy:
        layer.update()
        for ob in targets:
            if ob.name in layer.objects and ob.hide_get():
                ob.hide_set(False)
    if switch and bpy.context.mode == 'OBJECT':
        layer.update()
        replacement = next((ob for ob in targets if ob.name in layer.objects and not ob.hide_get()), None)
        if replacement:
            replacement.select_set(True)
            layer.objects.active = replacement


def _restore_generation(owner, legacy):
    """Old ordinary imports could delete the other body. Recover it from the
    original glTF, retaining the existing root, rig, placement and constraints."""
    from . import import_gltf
    path = anim.weapon_model_path(owner)
    if not path or bpy.context.mode != 'OBJECT':
        raise ValueError("Missing model generation. Reimport the full model from Game or Local.")
    context = bpy.context
    previous = set(bpy.data.objects)
    active, selection = context.view_layer.objects.active, list(context.selected_objects)
    keep = set()
    try:
        if 'FINISHED' not in import_gltf(path):
            raise ValueError("Cannot load the missing model")
        arm = next((o for o in set(bpy.data.objects)-previous if anim.is_weapon_armature(o)), None)
        if not arm:
            raise ValueError("Missing source armature")
        donor = anim.strip_weapon_armature(context, arm) if owner.type == 'EMPTY' else arm
        parts = skin_meshes(donor)[int(legacy)]
        if not parts:
            raise ValueError("This source file does not contain the requested model")
        for part in parts:
            parent = owner
            if part.parent != donor and part.parent.get(anim.LEFT_GUN_OF_KEY):
                parent = bpy.data.objects.get(owner.get(anim.LEFT_GUN_EMPTY_KEY, ""))
                if not parent:
                    raise ValueError("Missing second model root")
            part.parent = parent
            for modifier in part.modifiers:
                if modifier.type == 'ARMATURE' and modifier.object == donor:
                    modifier.object = owner
            for coll in owner.users_collection:
                if coll not in part.users_collection:
                    coll.objects.link(part)
            for coll in tuple(part.users_collection):
                if coll not in owner.users_collection:
                    coll.objects.unlink(part)
            part.select_set(False)
            part.hide_viewport = part.hide_render = True
        if owner.type == 'ARMATURE' and hasattr(context.scene, 'cs2_vm'):
            from . import cs2_vm_slots
            vm = next((vm for vm in cs2_vm_slots.instances(context.scene) if vm.rig == owner), None)
            if vm:
                # Restored bodies are owned parts too: selecting, replacing
                # and deleting the Viewmodel must include them.
                for part in parts:
                    vm.parts.add().object = part
        keep.update(parts)
    finally:
        bpy.data.batch_remove(ids=set(bpy.data.objects)-previous-keep)
        context.view_layer.update()
        for obj in selection:
            obj.select_set(True)
        context.view_layer.objects.active = active


class Graph:
    def __init__(self, nt):
        self.nt = nt
        self.x = -1600

    def node(self, kind, loc=None, **props):
        n = self.nt.nodes.new(kind)
        for k, v in props.items():
            setattr(n, k, v)
        if loc:
            n.location = loc
        return n

    def link(self, a, b):
        self.nt.links.new(a, b)

    def math(self, op, a, b=None, clamp=False, loc=None):
        n = self.node('ShaderNodeMath', loc, operation=op, use_clamp=clamp)
        for i, v in enumerate((a, b)):
            if v is None:
                continue
            if isinstance(v, (int, float)):
                n.inputs[i].default_value = v
            else:
                self.link(v, n.inputs[i])
        return n.outputs[0]

    def mix(self, fac, a, b, loc=None, blend='MIX'):
        n = self.node('ShaderNodeMix', loc, data_type='RGBA', blend_type=blend)
        for sock, v in ((n.inputs[0], fac), (n.inputs[6], a), (n.inputs[7], b)):
            if isinstance(v, (int, float)):
                sock.default_value = v
            elif isinstance(v, (tuple, list)):
                sock.default_value = tuple(v[:3]) + (1.0,)
            else:
                self.link(v, sock)
        return n.outputs[2]

    def image(self, img, vector, name, loc=None, box=False):
        n = self.node('ShaderNodeTexImage', loc, image=img, name=name, label=name)
        n.extension = 'REPEAT'
        if box:
            n.projection = 'BOX'
            n.projection_blend = 0.35
        if vector is not None:
            self.link(vector, n.inputs['Vector'])
        return n


class _Sockets:
    """Stands in for an image node: .outputs['Color'] / ['Alpha']."""

    def __init__(self, color, alpha):
        self.outputs = {'Color': color, 'Alpha': alpha}


def triplanar_pattern(g, img, scale, center, length):
    """Spray-paint / airbrush: the pattern projected from the three axes of the model, each
    projection placed like the UV pattern (scale, rotation, offset), blended by the normal.
    Positions are normalised like the game's position maps: the weapon's length spans 0..1, the
    other axes are centred on 0.5 (records 19.10: Fade spans the whole blade on every weapon)."""
    tc = g.node('ShaderNodeTexCoord', (-2600, -900))
    norm = g.node('ShaderNodeMapping', (-2400, -900), name="CS2 Position Normalise", label="CS2 Position Normalise")
    s = 1.0 / max(length, 1e-6)
    norm.inputs['Scale'].default_value = (s, s, s)
    norm.inputs['Location'].default_value = tuple(0.5 - c * s for c in center)
    g.link(tc.outputs['Object'], norm.inputs['Vector'])
    pos = g.node('ShaderNodeSeparateXYZ', (-2200, -900))
    g.link(norm.outputs['Vector'], pos.inputs['Vector'])
    absn = g.node('ShaderNodeVectorMath', (-2200, -1200), operation='ABSOLUTE')
    g.link(tc.outputs['Normal'], absn.inputs[0])
    nsep = g.node('ShaderNodeSeparateXYZ', (-2000, -1200))
    g.link(absn.outputs['Vector'], nsep.inputs['Vector'])
    weights = []
    for axis in "XYZ":
        weights.append(g.math('POWER', nsep.outputs[axis], 4.0))
    total = g.math('ADD', g.math('ADD', weights[0], weights[1]), weights[2])
    color = alpha = None
    for k, (axis, (a, b)) in enumerate((("X", ("Y", "Z")), ("Y", ("X", "Z")), ("Z", ("X", "Y")))):
        comb = g.node('ShaderNodeCombineXYZ', (-1900, -900 - k * 250))
        g.link(pos.outputs[a], comb.inputs['X'])
        g.link(pos.outputs[b], comb.inputs['Y'])
        m = g.node('ShaderNodeMapping', (-1700, -900 - k * 250), name="CS2 Pattern Map " + axis, label="CS2 Pattern Map " + axis)
        m.inputs['Scale'].default_value = (scale, scale, scale)
        g.link(comb.outputs['Vector'], m.inputs['Vector'])
        img_node = g.image(img, m.outputs['Vector'], "CS2 Pattern " + axis, (-1450, -900 - k * 250))
        w = g.math('DIVIDE', weights[k], total)
        c = g.node('ShaderNodeVectorMath', (-1200, -900 - k * 250), operation='SCALE')
        g.link(img_node.outputs['Color'], c.inputs[0])
        g.link(w, c.inputs['Scale'])
        a_ = g.math('MULTIPLY', img_node.outputs['Alpha'], w)
        if color is None:
            color, alpha = c.outputs['Vector'], a_
        else:
            add = g.node('ShaderNodeVectorMath', (-1000, -900 - k * 250), operation='ADD')
            g.link(color, add.inputs[0])
            g.link(c.outputs['Vector'], add.inputs[1])
            color, alpha = add.outputs['Vector'], g.math('ADD', alpha, a_)
    return _Sockets(color, alpha)


def _linked_or_value(nt, socket):
    if socket.is_linked:
        return socket.links[0].from_socket
    v = socket.default_value
    return tuple(v) if hasattr(v, "__len__") else float(v)


def base_material(mat):
    """The weapon's own material behind a skin material (None for a plain material)."""
    if mat is None or not mat.get(SKIN_KEY):
        return None
    base = mat.get(BASE_KEY)
    if isinstance(base, bpy.types.Material):
        return base
    m = re.search(r'\((.+)\)$', mat.name)               # skins made before the pointer was kept
    return bpy.data.materials.get(m.group(1)) if m else None


def glass_attribute(ob, ci):
    """Mark the scope glass of a scoped CS2 model on its mesh (face attribute GLASS_ATTR, kept
    with the mesh). The lens texels are the only ones this glossy - roughness 0.055 on the two
    lenses of all six scoped models, the rest >= 0.07 - and their whole UV islands are glass,
    the bevel the artists paint along with the lens too (records 19.10: Black Box painted the
    AWP's lenses green and wore them)."""
    me = ob.data
    if GLASS_ATTR in me.attributes:
        return True
    if not (ci and ci.get("cs2_model") and ci.get("model") in SCOPED and "g_tMetalness" in ci["textures"]):
        return False
    uv = me.uv_layers.active
    img = load_image(texture_file(ci["textures"]["g_tMetalness"]), False)
    if uv is None or img is None or not me.polygons:
        return False
    w, h = img.size
    px = np.empty(w * h * 4, np.float32)
    img.pixels.foreach_get(px)
    rough = px[0::4].reshape(h, w).copy()                    # rows from the bottom, like V
    del px
    n = len(me.polygons)
    co = np.empty(len(me.loops) * 2, np.float32)
    uv.data.foreach_get("uv", co)
    counts = np.empty(n, np.int32)
    me.polygons.foreach_get("loop_total", counts)
    cen = np.zeros((n, 2), np.float64)
    np.add.at(cen, np.repeat(np.arange(n), counts), co.reshape(-1, 2))
    cen /= counts[:, None]
    x = np.clip((cen[:, 0] % 1.0 * w).astype(int), 0, w - 1)
    y = np.clip((cen[:, 1] % 1.0 * h).astype(int), 0, h - 1)
    seed = rough[y, x] < 0.065
    if not seed.any():
        return False
    from bpy_extras.mesh_utils import mesh_linked_uv_islands
    glass = np.zeros(n, np.float32)
    for island in mesh_linked_uv_islands(me):
        idx = np.asarray(island, dtype=np.int64)
        if seed[idx].mean() > 0.25:
            glass[idx] = 1.0
    attr = me.attributes.new(GLASS_ATTR, 'FLOAT', 'FACE')
    attr.data.foreach_set("value", glass)
    return True


def paints_slot(material, ci):
    """Does the skin go on this material? Only on the one the composite inputs name, like the
    game (the CS:GO AWP's scope glass is a material of its own: shared_scope); without that name,
    everything but glass."""
    if material is None or material.node_tree is None:
        return False
    if not any(n.type == 'BSDF_PRINCIPLED' for n in material.node_tree.nodes):
        return False
    stem = re.sub(r'\.\d{3}$', '', material.name).lower()  # awp.001 -> awp
    target = (ci or {}).get("target", "").lower()
    if target:
        return stem == target
    return not any(w in stem for w in ("scope", "glass", "lens"))


def _paint_image(path, color):
    if not path:
        return None
    img = load_image(texture_file(path), color)
    return img if img is not None and img.size[0] else None


def build_material(base, kit, paint, ci, legacy, ob=None):
    """A copy of the weapon's own material with the paint composited over it."""
    mat = base.copy()
    mat.name = f"CS2 Skin {kit} ({base.name})"
    mat[SKIN_KEY] = kit
    mat[BASE_KEY] = base                  # an ID property is a user: the base survives saving
    nt = mat.node_tree
    bsdf = next((n for n in nt.nodes if n.type == 'BSDF_PRINCIPLED'), None)
    if bsdf is None:
        return mat
    g = Graph(nt)
    style = paint["style"]
    f, vec, tex = paint["floats"], paint["vectors"], paint["textures"]
    mat[SEED_INPUTS_KEY] = json.dumps({
        table: {name: paint[table][name] for name in ROLL_ORDER if name in paint[table]}
        for table in ("bounds", "floats", "vectors")
    })
    sub_color = _linked_or_value(nt, bsdf.inputs['Base Color'])
    sub_rough = _linked_or_value(nt, bsdf.inputs['Roughness'])
    sub_metal = _linked_or_value(nt, bsdf.inputs['Metallic'])
    for s in ('Base Color', 'Roughness', 'Metallic'):
        for l in list(bsdf.inputs[s].links):
            nt.links.remove(l)
    uv = g.node('ShaderNodeUVMap', (-2200, 400)).outputs['UV']
    if ci and ci["textures"].get("g_tColor"):
        sub_img = load_image(texture_file(ci["textures"]["g_tColor"]), True)
        if sub_img is not None:
            sub_color = g.image(sub_img, uv, "CS2 Substrate", (-1650, 1300)).outputs['Color']
    # pattern placement: scale per weapon size (36 inch sheets, 18 for triplanar)
    triplanar = style in (2, 5)
    length = (ci or {}).get("floats", {}).get("g_flWeaponLength1", 32.0)
    uvscale = (ci or {}).get("floats", {}).get("g_flUvScale1", 1.0)
    scale = f.get("g_flPatternTexCoordScale", 1.0)
    if not paint["ints"].get("g_bIgnoreWeaponSizeScale", 0):
        # same feature size on every weapon: 36 inch pattern sheets over the UVs, 18 inch over
        # the normalised positions of triplanar styles
        scale *= (length / 18.0) if triplanar else (length / 36.0 * uvscale)
    pattern = None
    pattern_img = _paint_image(tex.get("g_tPattern"), color=style in (6, 7, 8)) if style not in (0, 3) else None
    if pattern_img is not None and not triplanar:
        pmap = g.node('ShaderNodeMapping', (-1900, 400), name="CS2 Pattern Map", label="CS2 Pattern Map")
        pmap.inputs['Scale'].default_value = (scale, scale, scale)
        g.link(uv, pmap.inputs['Vector'])
        pattern = g.image(pattern_img, pmap.outputs['Vector'], "CS2 Pattern", (-1650, 400))
    elif pattern_img is not None:
        from mathutils import Vector
        corners = [Vector(c) for c in ob.bound_box] if ob is not None else [Vector((-1, -1, -1)), Vector((1, 1, 1))]
        lo = Vector([min(c[i] for c in corners) for i in range(3)])
        hi = Vector([max(c[i] for c in corners) for i in range(3)])
        pattern = triplanar_pattern(g, pattern_img, scale, (lo + hi) / 2, max(hi - lo))
    # wear and grime (their placement comes from the seed)
    def mapped_texture(key, default, color, y):
        path = tex.get(f"g_t{key}", default)
        img = _paint_image(path, color)
        if img is None and path != default:
            img = _paint_image(default, color)
        if img is None:
            return None
        mapping = g.node('ShaderNodeMapping', (-1900, y), name=f"CS2 {key} Map", label=f"CS2 {key} Map")
        g.link(uv, mapping.inputs['Vector'])
        return g.image(img, mapping.outputs['Vector'], f"CS2 {key} Texture", (-1650, y))

    wear_tex = mapped_texture("Wear", DEFAULT_WEAR_TEXTURE, False, -100)
    grunge_tex = mapped_texture("Grunge", DEFAULT_GRUNGE_TEXTURE, True, -400)
    wear = g.node('ShaderNodeValue', (-1650, -700), name="CS2 Wear", label="CS2 Wear").outputs[0]
    # weapon inputs: paint-by-number masks, cavity / AO
    masks = cavity = None
    if ci:
        if "g_tMasks" in ci["textures"]:
            masks = g.node('ShaderNodeSeparateColor', (-1400, 700))
            g.link(g.image(load_image(texture_file(ci["textures"]["g_tMasks"]), False), uv, "CS2 Masks", (-1650, 700)).outputs['Color'],
                   masks.inputs['Color'])
        if "g_tAmbientOcclusion" in ci["textures"]:
            cav_img = g.image(load_image(texture_file(ci["textures"]["g_tAmbientOcclusion"]), False), uv, "CS2 Cavity", (-1650, 1000))
            cavity = (g.node('ShaderNodeSeparateColor', (-1400, 1000)), cav_img)
            g.link(cav_img.outputs['Color'], cavity[0].inputs['Color'])
    # the weapon's AO texture (CS2 "cavity" and CS:GO "ao" alike): red = edges / curvature, green = AO
    ao = cavity[0].outputs['Green'] if cavity else 1.0
    edge = cavity[0].outputs['Red'] if cavity else 0.5
    bright = f.get("g_flColorBrightness", 1.0)

    def linear(c, scale=1.0):
        c = min(1.0, max(0.0, c * scale))
        return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4

    # the kit colours are authored in sRGB (records 19.10: Blue Laminate's gun-metal base came out light grey)
    col = [tuple(linear(c, bright if style in (1, 2, 4, 5) else 1.0) for c in vec.get(f"g_vColor{i}", (0.5, 0.5, 0.5, 1))[:3])
           for i in range(4)]
    # paint colour by style
    if style in (6, 7, 8) and pattern is not None:
        paint_col = pattern.outputs['Color']
        if bright != 1.0:
            paint_col = g.mix(1.0, paint_col, (bright, bright, bright), blend='MULTIPLY')
        if style == 7:                                   # patina: tinted metal, aged with wear
            tint = g.mix(wear, col[1], col[2])
            paint_col = g.mix(1.0, paint_col, tint, blend='MULTIPLY')
    elif style == 3:
        paint_col = tuple(linear(c, bright) for c in vec.get("g_vColor0", (0.5, 0.5, 0.5, 1))[:3])
    else:
        paint_col = col[0]
        if pattern is not None:
            sep = g.node('ShaderNodeSeparateColor', (-1400, 400))
            g.link(pattern.outputs['Color'], sep.inputs['Color'])
            for ch, c in (('Red', col[1]), ('Green', col[2]), ('Blue', col[3])):
                paint_col = g.mix(sep.outputs[ch], paint_col, c)
        # green areas of a CS2 model's masks take colour 2 (the karambit's handle inlays); on the
        # CS:GO models' masks they just take the paint (Blue Laminate AK's magazine)
        if masks is not None and ci.get("cs2_model") and style in (1, 2, 4):
            paint_col = g.mix(masks.outputs['Green'], paint_col, col[2])
    # where the paint is: refinishable areas, the pattern's alpha (masking / durability)
    coverage = 1.0
    if masks is not None:
        if style in (3, 5, 7):
            # anodized, airbrushed and patina only go on the metal: the red channel of the masks
            # (records 19.10: Case Hardened keeps the AK's wood, Fade the karambit's silver ring)
            area = masks.outputs['Red']
        elif style in (1, 2, 4):
            # hydrographic, spray and multicolored skip the blue areas (the karambit's handle)
            area = g.math('SUBTRACT', 1.0, masks.outputs['Blue'])
        else:
            area = None
        if area is not None:
            coverage = area if coverage == 1.0 else g.math('MULTIPLY', coverage, area)
    if ob is not None and glass_attribute(ob, ci):
        # the scope glass stays clean on every skin
        glass = g.node('ShaderNodeAttribute', (-1650, 1600), attribute_name=GLASS_ATTR)
        area = g.math('SUBTRACT', 1.0, glass.outputs['Fac'])
        coverage = area if coverage == 1.0 else g.math('MULTIPLY', coverage, area)
    durability = 1.0
    if pattern is not None and style in (1, 4, 6, 8):
        a = pattern.outputs['Alpha']
        keep_mask = g.math('GREATER_THAN', g.math('ABSOLUTE', g.math('SUBTRACT', a, 0.77)), 0.06)
        coverage = keep_mask if coverage == 1.0 else g.math('MULTIPLY', coverage, keep_mask)
        durability = g.math('ADD', 1.0, g.math('MULTIPLY', g.math('MAXIMUM', g.math('SUBTRACT', 0.5, a), 0.0), 4.0))
    # wear: scratches through the paint, more on exposed edges, less where the paint is durable
    level = g.math('SUBTRACT', wear_tex.outputs['Color'], WEAR_BLACK_LEVEL, clamp=True) if wear_tex else 0.5
    score = g.math('MULTIPLY', level, durability)
    score = g.math('MULTIPLY', score, g.math('SUBTRACT', 1.25, g.math('MULTIPLY', edge, 0.5)))
    threshold = g.math('MULTIPLY', g.math('POWER', wear, WEAR_THRESHOLD_POWER), WEAR_THRESHOLD_SCALE)
    keep = g.node('ShaderNodeMapRange', (-900, -100), name="CS2 Wear Coverage", label="CS2 Wear Coverage")
    keep.clamp = True
    g.link(score, keep.inputs['Value'])
    g.link(g.math('SUBTRACT', threshold, 0.04 + 0.12 * f.get("g_fWearSoftness", 0.0)), keep.inputs['From Min'])
    g.link(threshold, keep.inputs['From Max'])
    paint_amount = keep.outputs['Result'] if coverage == 1.0 else g.math('MULTIPLY', keep.outputs['Result'], coverage)
    if grunge_tex is not None:
        grime = g.mix(g.math('MULTIPLY', g.math('MINIMUM', g.math('MULTIPLY', wear, 1.2), 1.0), 0.7), (1, 1, 1), grunge_tex.outputs['Color'])
        paint_col = g.mix(1.0, paint_col, grime, blend='MULTIPLY')
    if not isinstance(ao, float):
        paint_col = g.mix(0.5, paint_col, ao, blend='MULTIPLY')
    albedo = g.mix(paint_amount, sub_color, paint_col, (-500, 300))
    g.link(albedo, bsdf.inputs['Base Color'])
    paint_rough = f.get("g_flPaintRoughness", 0.45)
    paint_metal = 1.0 if style in (3, 4, 5, 7) else (f.get("g_flPaintMetalness", 0.0) if style == 8 else 0.0)

    def blend_scalar(sub, value, socket):
        """substrate value or socket -> paint value, by the paint amount"""
        m = g.node('ShaderNodeMix', None, data_type='FLOAT')
        for sock, v in ((m.inputs[0], paint_amount), (m.inputs[2], sub), (m.inputs[3], value)):
            if isinstance(v, (int, float)):
                sock.default_value = v
            else:
                g.link(v, sock)
        g.link(m.outputs[0], socket)

    blend_scalar(sub_rough, paint_rough, bsdf.inputs['Roughness'])
    blend_scalar(sub_metal, paint_metal, bsdf.inputs['Metallic'])
    return mat


def _skin_materials(weapon, kit=None):
    """The displayed skin and the material that a sticker layer will restore."""
    hd, legacy = skin_meshes(weapon)
    for ob in sorted(hd + legacy, key=lambda ob: ob.hide_viewport and ob.hide_render):
        for slot in ob.material_slots:
            mat = slot.material
            source = stickers.original(mat)
            for candidate in (mat, source) if source != mat else (mat,):
                if candidate is not None and candidate.get(SKIN_KEY) and (kit is None or candidate[SKIN_KEY] == kit):
                    yield candidate


def skin_material(weapon):
    """First skin material on the weapon's meshes."""
    return next(_skin_materials(weapon), None)


def skin_of(weapon):
    """Kit on the weapon: its own record, or that of its skin materials (records 19.10: the root
    that held the record was deleted, only the mesh is left)."""
    kit = weapon.get(SKIN_KEY)
    if kit:
        return kit
    m = skin_material(weapon)
    return m[SKIN_KEY] if m is not None else None


def _seed_inputs(kit, materials):
    for mat in materials:
        if SEED_INPUTS_KEY in mat:
            return json.loads(mat[SEED_INPUTS_KEY])
    try:
        return paint_kit(kit)
    except (OSError, KeyError, ValueError, RuntimeError):
        return None


def _pattern_maps(nodes):
    return [node for node in nodes if node.type == 'MAPPING' and node.name.startswith("CS2 Pattern Map")]


def _mapped_image(node):
    return any(link.to_node.type == 'TEX_IMAGE' and link.to_node.image is not None
               for link in node.outputs['Vector'].links)


def _skin_controls(kit, materials):
    """Only show controls that have an input in the loaded finish."""
    wear = pattern = wear_seed = False
    for mat in materials:
        if mat.node_tree is None:
            continue
        nodes = mat.node_tree.nodes
        wear_node = nodes.get("CS2 Wear")
        wear |= bool(wear_node and wear_node.outputs[0].is_linked)
        pattern |= any(_mapped_image(node) for node in _pattern_maps(nodes))
        wear_seed |= any(_mapped_image(nodes[name]) for name in ("CS2 Wear Map", "CS2 Grunge Map") if name in nodes)
    paint = _seed_inputs(kit, materials) if pattern else None
    return wear, bool(paint and _pattern_varies(paint)), wear_seed


def _update_mapping(node, values, channel):
    offset = values[f"g_v{channel}TexCoordOffset"]
    node.inputs['Location'].default_value[:2] = offset
    node.inputs['Rotation'].default_value[2] = math.radians(values[f"g_fl{channel}TexCoordRotation"])
    if channel != "Pattern":
        scale = values[f"g_fl{channel}TexCoordScale"]
        node.inputs['Scale'].default_value = (scale, scale, scale)


def _upgrade_wear_graph(tree):
    """Update an unmodified old wear branch in place, including the copy under stickers."""
    nodes = tree.nodes
    if "CS2 Wear Coverage" in nodes or "CS2 Wear Texture" not in nodes:
        return
    wear, texture = nodes.get("CS2 Wear"), nodes["CS2 Wear Texture"]
    if wear is None or texture.type != 'TEX_IMAGE' or texture.image is None:
        return

    def source(socket, operation):
        if socket.is_linked:
            node = socket.links[0].from_node
            if node.type == 'MATH' and node.operation == operation:
                return node
        return None

    for keep in list(nodes):
        if keep.type != 'MAP_RANGE':
            continue
        lower = source(keep.inputs['From Min'], 'SUBTRACT')
        upper = source(keep.inputs['From Max'], 'ADD')
        if lower is None or upper is None:
            continue
        threshold = source(lower.inputs[0], 'MULTIPLY')
        if threshold is None or threshold != source(upper.inputs[0], 'MULTIPLY'):
            continue
        edge_score = source(keep.inputs['Value'], 'MULTIPLY')
        score = source(edge_score.inputs[0], 'MULTIPLY') if edge_score else None
        if (not threshold.inputs[0].is_linked or threshold.inputs[0].links[0].from_node != wear
                or threshold.inputs[1].is_linked or not math.isclose(threshold.inputs[1].default_value, 0.85, abs_tol=1e-6)
                or score is None or not score.inputs[0].is_linked or score.inputs[0].links[0].from_node != texture):
            continue
        graph = Graph(tree)
        level = graph.math('SUBTRACT', texture.outputs['Color'], WEAR_BLACK_LEVEL, clamp=True, loc=(-1450, -100))
        graph.link(level, score.inputs[0])
        curve = graph.math('POWER', wear.outputs[0], WEAR_THRESHOLD_POWER)
        graph.link(curve, threshold.inputs[0])
        threshold.inputs[1].default_value = WEAR_THRESHOLD_SCALE
        graph.link(threshold.outputs[0], keep.inputs['From Max'])
        if not upper.outputs[0].is_linked:
            nodes.remove(upper)
        keep.name = keep.label = "CS2 Wear Coverage"
        break


def update_skin(weapon, wear=None, seed=None):
    """Synchronize the visible materials and their sticker-free sources."""
    kit = skin_of(weapon)
    if not kit:
        return
    wear = weapon.cs2_skin_wear if wear is None else wear
    seed = weapon.cs2_skin_seed if seed is None else seed
    materials = dict.fromkeys(_skin_materials(weapon, kit))
    values = paint = None
    for mat in materials:
        tree = mat.node_tree
        if tree is None or not mat.is_editable:
            continue
        node = tree.nodes.get("CS2 Wear")
        if node is not None and node.outputs[0].default_value != wear:
            _upgrade_wear_graph(tree)
            node.outputs[0].default_value = wear
        if mat.get("cs2_skin_wear") != wear:
            mat["cs2_skin_wear"] = wear                 # retains settings if the mesh loses its owner
        if mat.get("cs2_skin_seed") == seed:
            continue
        if values is None:
            paint = _seed_inputs(kit, materials)
            values = seed_values(paint or {"bounds": {}, "floats": {}, "vectors": {}}, seed)
        if paint is not None:
            for mapping in _pattern_maps(tree.nodes):
                _update_mapping(mapping, values, "Pattern")
        for key in ("Wear", "Grunge"):
            mapping = tree.nodes.get(f"CS2 {key} Map")
            if mapping is not None and mapping.type == 'MAPPING':
                _update_mapping(mapping, values, key)
        mat["cs2_skin_seed"] = seed


last_note = ""          # warning of the last apply_skin (the browser shows it)


def apply_skin(weapon, kit):
    """Put a paint kit on an imported weapon (its root empty or armature, or a lone mesh of it).
    Returns (kit info, warning or "")."""
    weapon = anim.weapon_root(weapon) or weapon
    _adopt(weapon.name)
    cat = catalog()
    info = cat["kits"].get(kit)
    if info is None:
        raise RuntimeError("unknown paint kit " + kit)
    cls = weapon_class(weapon)
    model = cat["weapons"].get(cls, {}).get("model") if cls else None
    paint = paint_kit(kit)
    hd, legacy = skin_meshes(weapon)
    if (model and 'knife' not in model and (weapon.get(anim.WEAPON_ROOT_KEY) or anim.is_weapon_armature(weapon))
            and not (legacy if info['legacy'] else hd)):
        _restore_generation(weapon, info['legacy'])
        hd, legacy = skin_meshes(weapon)
    use_legacy = info["legacy"] and bool(legacy)
    targets = legacy if use_legacy else (hd or legacy)        # knives come with one model only
    on_legacy = bool(legacy) and targets is legacy
    # masks and AO must fit the mesh that gets painted
    ci = composite_inputs(model, on_legacy) if model else None
    # a lone mesh may be the other model than the kit is made for (knives have one model only)
    note = ""
    if ci is not None and info["legacy"] and ci.get("cs2_model"):
        lci = composite_inputs(model, True)
        if lci is not None and not lci.get("cs2_model"):
            note = "This skin is made for the CS:GO model (body_legacy) - the pattern may not fit this mesh."
    elif ci is not None and not info["legacy"] and not ci.get("cs2_model"):
        note = "This skin is made for the CS2 model (body_hd) - the pattern may not fit this mesh."
    global last_note
    last_note = note
    # Prepare first: a missing texture must not remove the previous finish.
    prepared = []
    try:
        for ob in targets:
            bases = [base_material(m) or m for m in (stickers.original(s.material) for s in ob.material_slots)]
            indices = [i for i, mat in enumerate(bases) if paints_slot(mat, ci)]
            if not indices and ci and ci.get("target"):
                indices = [i for i, mat in enumerate(bases) if paints_slot(mat, None)]
            for i in indices:
                prepared.append((ob, i, build_material(bases[i], kit, paint, ci, use_legacy, ob)))
        if not prepared:
            raise ValueError("No compatible material slots on this model")
    except Exception:
        for _, _, mat in prepared:
            if not mat.users:
                bpy.data.materials.remove(mat)
        raise
    raw = weapon.get(ORIGINAL_KEY)
    visible = json.loads(raw).get("visible", {}) if raw else {}
    remove_skin(weapon, keep_props=True)
    originals = {"materials": {}, "visible": visible or {ob.name: [ob.hide_render, ob.hide_viewport] for ob in hd + legacy}}
    for ob in targets:
        originals["materials"][ob.name] = [s.material.name if s.material else "" for s in ob.material_slots]
        if model:
            ob[MODEL_KEY] = 'weapons/models/%s/' % model
    for ob, i, material in prepared:
        ob.material_slots[i].material = material
    _show_model(hd, legacy, targets)
    weapon[ORIGINAL_KEY] = json.dumps(originals)
    weapon[SKIN_KEY] = kit
    if not weapon.is_property_set("cs2_skin_wear"):        # first skin: a fresh one within its range
        weapon.cs2_skin_wear = max(info["wear_min"], min(info["wear_max"], 0.05))
    update_skin(weapon)
    if weapon.cs2_decals:
        stickers.rebuild(weapon)
    return info, note


def remove_skin(weapon, keep_props=False):
    weapon = anim.weapon_root(weapon) or weapon
    stickers.strip(weapon)
    raw = weapon.get(ORIGINAL_KEY)
    originals = json.loads(raw) if raw else {}
    hd, legacy = skin_meshes(weapon)
    for ob in hd + legacy:
        names = originals.get("materials", {}).get(ob.name) or []
        for i, slot in enumerate(ob.material_slots):
            old = slot.material
            base = base_material(old)
            if base is None and old is not None and old.get(SKIN_KEY) and i < len(names):
                base = bpy.data.materials.get(names[i])
            if base is None:
                continue
            slot.material = base
            if old.users == 0:
                bpy.data.materials.remove(old)
        vis = originals.get("visible", {}).get(ob.name)
        if vis is not None and not keep_props and not (hd and legacy):
            ob.hide_render, ob.hide_viewport = vis
    if not keep_props and hd and legacy:
        # Older scenes may have recorded the previous kit's legacy visibility.
        _show_model(hd, legacy, hd)
    if ORIGINAL_KEY in weapon:
        del weapon[ORIGINAL_KEY]
    if not keep_props and SKIN_KEY in weapon:
        del weapon[SKIN_KEY]
    if not keep_props and weapon.cs2_decals:
        stickers.rebuild(weapon)


# ----------------------------------------------------------------------------------------------
# UI
# ----------------------------------------------------------------------------------------------

def skin_owner(obj):
    """The object that carries the skin settings: the weapon's root, or a weapon mesh on its own
    (records 19.10: parent cleared with Alt+P, root and skeleton deleted)."""
    if obj is None:
        return None
    root = anim.weapon_root(obj)
    if root is not None:
        return root
    if obj.type == 'MESH' and (model_key_of(obj) or skin_material(obj) is not None):
        return obj
    return None


def selected_weapon(context):
    root = skin_owner(context.active_object)
    if root is None:
        for o in context.selected_objects:
            root = skin_owner(o)
            if root is not None:
                break
    if root is None and context.active_object is not None:
        # a character is selected: the weapon in its hands
        _rig, skeleton = anim.find_character(context)
        held = anim.held_weapons(skeleton) if skeleton is not None else []
        root = held[0] if held else None
    return root


_adopting = set()


def _adopt(name):
    """A mesh that lost its root takes over the skin record from its skin material (wear and seed
    included). Runs from a timer: the panel may not write to objects while it draws."""
    _adopting.discard(name)
    ob = bpy.data.objects.get(name)
    if ob is None or ob.get(SKIN_KEY):
        return None
    m = skin_material(ob)
    if m is None:
        return None
    global _quiet
    ob[SKIN_KEY] = m[SKIN_KEY]
    _quiet = True
    try:
        if not ob.is_property_set("cs2_skin_wear"):
            if "cs2_skin_wear" in m:
                ob.cs2_skin_wear = float(m["cs2_skin_wear"])
            elif m.node_tree is not None and "CS2 Wear" in m.node_tree.nodes:
                ob.cs2_skin_wear = float(m.node_tree.nodes["CS2 Wear"].outputs[0].default_value)
        if not ob.is_property_set("cs2_skin_seed") and "cs2_skin_seed" in m:
            ob.cs2_skin_seed = int(m["cs2_skin_seed"])
    finally:
        _quiet = False
    for win in bpy.context.window_manager.windows:
        for area in win.screen.areas:
            area.tag_redraw()
    return None


_quiet = False          # settings written back from a material: nothing to update


def _on_wear(self, context):
    if not _quiet:
        _adopt(self.name)
        update_skin(self)


def _on_seed(self, context):
    if not _quiet:
        _adopt(self.name)
        update_skin(self)


@persistent
def _animate_skin(scene, depsgraph):
    # Evaluating an F-curve updates the object property without running its RNA callback.
    for weapon in scene.objects:
        if weapon.animation_data is not None and weapon.get(SKIN_KEY):
            evaluated = weapon.evaluated_get(depsgraph)
            update_skin(weapon, evaluated.cs2_skin_wear, evaluated.cs2_skin_seed)


class CS2_OT_skin_apply(bpy.types.Operator):
    """Put this skin on the selected weapon"""
    bl_idname = "cs2_skin.apply"
    bl_label = "Apply Skin"
    bl_options = {'REGISTER', 'UNDO'}

    kit: bpy.props.StringProperty(options={'HIDDEN'})
    weapon: bpy.props.StringProperty(options={'HIDDEN'})

    def execute(self, context):
        weapon = bpy.data.objects.get(self.weapon) if self.weapon else selected_weapon(context)
        if weapon is None:
            self.report({'WARNING'}, "Select a weapon.")
            return {'CANCELLED'}
        try:
            info, note = apply_skin(weapon, self.kit)
        except Exception as exc:  # noqa: BLE001
            self.report({'ERROR'}, f"Could not apply {self.kit}: {exc}")
            return {'CANCELLED'}
        if note:
            self.report({'WARNING'}, note)
            return {'FINISHED'}
        self.report({'INFO'}, f"{info['title']} ({STYLES.get(paint_kit(self.kit)['style'], '')}) on {weapon.name.split('/')[-1]}.")
        return {'FINISHED'}


class CS2_OT_skin_remove(bpy.types.Operator):
    """Take the skin off the selected weapon"""
    bl_idname = "cs2_skin.remove"
    bl_label = "Remove Skin"
    bl_options = {'REGISTER', 'UNDO'}

    weapon: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})

    def execute(self, context):
        target = context.scene.objects.get(self.weapon) if self.weapon else selected_weapon(context)
        if not target or not skin_of(target):
            self.report({'WARNING'}, "Select a model with a skin")
            return {'CANCELLED'}
        remove_skin(target)
        return {'FINISHED'}


class CS2_OT_skin_browser(bpy.types.Operator):
    """Choose a skin for the selected weapon in the browser (icons from the game)"""
    bl_idname = "cs2_skin.browser"
    bl_label = "Choose Skin"
    weapon: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})

    def execute(self, context):
        weapon = context.scene.objects.get(self.weapon) if self.weapon else selected_weapon(context)
        if weapon is None:
            self.report({'WARNING'}, "Select a weapon.")
            return {'CANCELLED'}
        _adopt(weapon.name)
        cls = weapon_class(weapon)
        if cls is None:
            self.report({'WARNING'}, "No skins for this weapon.")
            return {'CANCELLED'}
        from . import cs2_browser
        cs2_browser.open_skins(context, weapon.name, cls)
        return {'FINISHED'}


# ----------------------------------------------------------------------------------------------
# Export for After Effects
# ----------------------------------------------------------------------------------------------
# records 06.11: in After Effects the weapon came without its skin, with the plain weapon texture.
# The skin is a node network over the weapon's own material (Mix / Mapping / triplanar nodes);
# the glTF, FBX and OBJ exporters only follow a Base Color linked straight to an Image Texture,
# so they wrote the substrate image, and the hidden other model (body_legacy / body_hd) went
# along with the plain material. Here every channel the skin drives is baked into an image
# through an Emission shader (Cycles), the exported copies get a plain Principled material with
# those images, and only the meshes that render are exported.

AE_CHANNELS = (("Base Color", "color", True), ("Roughness", "roughness", False), ("Metallic", "metallic", False))


def _safe_name(text):
    return re.sub(r'[^A-Za-z0-9_.-]+', '_', text).strip('_') or "weapon"


def export_meshes(weapon):
    """The weapon's meshes that render (the model the skin is on), the left gun's too."""
    hd, legacy = skin_meshes(weapon)
    return [ob for ob in hd + legacy if not ob.hide_render]


def _socket_source(socket):
    """(from_socket, constant) of a BSDF input: what the exported texture has to hold."""
    if socket.is_linked:
        return socket.links[0].from_socket, None
    v = socket.default_value
    return None, (tuple(v)[:3] if hasattr(v, "__len__") else (float(v),) * 3)


def _bake_size(mat, default):
    """Size of the substrate texture of a skin material, else `default`."""
    for n in mat.node_tree.nodes:
        if n.type == 'TEX_IMAGE' and n.image is not None and n.image.size[0] > 0 and n.name.startswith("CS2 Substrate"):
            return max(n.image.size[0], n.image.size[1])
    return default


def _normal_chain(mat):
    """(image, uv map name, strength) of the material's normal map, or None."""
    bsdf = next((n for n in mat.node_tree.nodes if n.type == 'BSDF_PRINCIPLED'), None)
    if bsdf is None or not bsdf.inputs['Normal'].is_linked:
        return None
    nm = bsdf.inputs['Normal'].links[0].from_node
    if nm.type != 'NORMAL_MAP' or not nm.inputs['Color'].is_linked:
        return None
    img = nm.inputs['Color'].links[0].from_node
    if img.type != 'TEX_IMAGE' or img.image is None:
        return None
    return img.image, nm.uv_map, nm.inputs['Strength'].default_value


def bake_skin_material(mat, size, folder):
    """Bake the skin channels of `mat` (on the selected objects, which use it) into images
    saved in `folder`; returns a plain Principled material with them."""
    nt = mat.node_tree
    bsdf = next((n for n in nt.nodes if n.type == 'BSDF_PRINCIPLED'), None)
    out = next((n for n in nt.nodes if n.type == 'OUTPUT_MATERIAL' and n.is_active_output), None) \
        or next((n for n in nt.nodes if n.type == 'OUTPUT_MATERIAL'), None)
    if bsdf is None or out is None:
        return None
    stem = _safe_name(mat.name.replace("CS2 Skin ", ""))
    surface_from = out.inputs['Surface'].links[0].from_socket if out.inputs['Surface'].is_linked else None
    emit = nt.nodes.new('ShaderNodeEmission')
    target = nt.nodes.new('ShaderNodeTexImage')
    images = {}
    try:
        nt.links.new(emit.outputs[0], out.inputs['Surface'])
        for socket_name, key, is_color in AE_CHANNELS:
            src, const = _socket_source(bsdf.inputs[socket_name])
            for link in list(emit.inputs['Color'].links):
                nt.links.remove(link)
            if src is not None:
                nt.links.new(src, emit.inputs['Color'])
            else:
                emit.inputs['Color'].default_value = (*const, 1.0)
            name = f"{stem}_{key}"
            old = bpy.data.images.get(name)
            if old is not None:
                bpy.data.images.remove(old)
            img = bpy.data.images.new(name, size, size, alpha=False, float_buffer=False)
            img.colorspace_settings.name = 'sRGB' if is_color else 'Non-Color'
            target.image = img
            nt.nodes.active = target
            bpy.ops.object.bake(type='EMIT', margin=16, use_clear=True, target='IMAGE_TEXTURES')
            img.filepath_raw = os.path.join(folder, name + ".png")
            img.file_format = 'PNG'
            img.save()
            images[key] = img
    finally:
        nt.nodes.remove(emit)
        nt.nodes.remove(target)
        if surface_from is not None:
            nt.links.new(surface_from, out.inputs['Surface'])

    ae = bpy.data.materials.new(f"{stem} AE")
    ae.use_nodes = True
    ant = ae.node_tree
    p = next(n for n in ant.nodes if n.type == 'BSDF_PRINCIPLED')
    for socket_name, key, _is_color in AE_CHANNELS:
        tex = ant.nodes.new('ShaderNodeTexImage')
        tex.image = images[key]
        ant.links.new(tex.outputs['Color'], p.inputs[socket_name])
    normal = _normal_chain(mat)
    if normal is not None:
        tex = ant.nodes.new('ShaderNodeTexImage')
        tex.image = normal[0]
        nm = ant.nodes.new('ShaderNodeNormalMap')
        nm.uv_map = normal[1]
        nm.inputs['Strength'].default_value = normal[2]
        ant.links.new(tex.outputs['Color'], nm.inputs['Color'])
        ant.links.new(nm.outputs['Normal'], p.inputs['Normal'])
    return ae


def export_weapon_for_ae(context, weapon, filepath, size=2048, fmt='GLB', at_origin=False):
    """Bake the skin of `weapon` and export its visible meshes for After Effects.
    Returns (exported file, texture folder)."""
    meshes = export_meshes(weapon)
    if not meshes:
        raise RuntimeError("the weapon has no visible meshes")
    base = os.path.splitext(bpy.path.abspath(filepath))[0]
    filepath = base + ('.obj' if fmt == 'OBJ' else '.glb')
    folder = base + "_textures"
    os.makedirs(folder, exist_ok=True)
    scene = context.scene
    view_layer = context.view_layer
    if context.mode != 'OBJECT':
        bpy.ops.object.mode_set(mode='OBJECT')
    saved = {
        "engine": scene.render.engine, "samples": scene.cycles.samples, "device": scene.cycles.device,
        "selected": [o.name for o in context.selected_objects],
        "active": view_layer.objects.active.name if view_layer.objects.active else "",
        "hidden": {},
    }
    root_inv = weapon.matrix_world.inverted() if at_origin else None
    copies, made = [], []

    def select_only(objs):
        for o in context.selected_objects:
            o.select_set(False)
        for o in objs:
            o.select_set(True)
        view_layer.objects.active = objs[0] if objs else None

    try:
        scene.render.engine = 'CYCLES'
        scene.cycles.samples = 4
        scene.cycles.device = 'CPU'
        # baking needs the meshes visible and selectable in the view layer
        for ob in meshes:
            saved["hidden"][ob.name] = (ob.hide_get(), ob.hide_viewport, ob.hide_select)
            ob.hide_viewport = False
            ob.hide_select = False
            ob.hide_set(False)
        baked = {}
        for ob in meshes:
            for slot in ob.material_slots:
                m = slot.material
                if m is None or not m.get(SKIN_KEY) or m.name in baked or m.node_tree is None:
                    continue
                select_only([o for o in meshes if any(s.material == m for s in o.material_slots)])
                baked[m.name] = bake_skin_material(m, _bake_size(m, size), folder)
                made.append(baked[m.name])
        dg = context.evaluated_depsgraph_get()
        for ob in meshes:
            me = bpy.data.meshes.new_from_object(ob.evaluated_get(dg))
            for i, slot in enumerate(ob.material_slots):
                m = slot.material
                if i < len(me.materials):
                    me.materials[i] = (baked.get(m.name) or m) if m is not None else None
            name = ob.name.split('/')[-1].replace('.vmdl_c', '') or "weapon"
            cp = bpy.data.objects.new(name, me)
            scene.collection.objects.link(cp)
            cp.matrix_world = (root_inv @ ob.matrix_world) if root_inv is not None else ob.matrix_world.copy()
            copies.append(cp)
        select_only(copies)
        if fmt == 'OBJ':
            bpy.ops.wm.obj_export(filepath=filepath, export_selected_objects=True, export_materials=True,
                                  export_pbr_extensions=True, path_mode='COPY', export_animation=False,
                                  apply_modifiers=True, forward_axis='NEGATIVE_Z', up_axis='Y')
        else:
            bpy.ops.export_scene.gltf(filepath=filepath, export_format='GLB', use_selection=True,
                                      export_apply=True, export_animations=False, export_skins=False,
                                      export_image_format='AUTO', export_materials='EXPORT', export_yup=True)
    finally:
        for cp in copies:
            me = cp.data
            bpy.data.objects.remove(cp)
            if me.users == 0:
                bpy.data.meshes.remove(me)
        for m in made:
            if m is not None and m.users == 0:
                bpy.data.materials.remove(m)
        for name, (hide, hide_vp, hide_sel) in saved["hidden"].items():
            ob = bpy.data.objects.get(name)
            if ob is not None:
                ob.hide_viewport = hide_vp
                ob.hide_select = hide_sel
                ob.hide_set(hide)
        scene.render.engine = saved["engine"]
        scene.cycles.samples = saved["samples"]
        scene.cycles.device = saved["device"]
        select_only([o for o in (bpy.data.objects.get(n) for n in saved["selected"])
                     if o is not None and o.name in view_layer.objects])
        view_layer.objects.active = bpy.data.objects.get(saved["active"]) if saved["active"] else None
    return filepath, folder


class CS2_OT_skin_export_ae(bpy.types.Operator):
    """Bake the skin of the selected weapon into textures and export the weapon for After Effects
    (GLB for the Advanced 3D renderer, or OBJ + textures)"""
    bl_idname = "cs2_skin.export_ae"
    bl_label = "Export Weapon for After Effects"
    bl_options = {'REGISTER'}

    filepath: bpy.props.StringProperty(subtype='FILE_PATH')
    weapon: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    filter_glob: bpy.props.StringProperty(default="*.glb;*.obj", options={'HIDDEN'})
    file_format: bpy.props.EnumProperty(
        name="Format",
        items=[('GLB', "GLB (glTF binary)", "One file with the textures inside: After Effects 2024+ (Advanced 3D)"),
               ('OBJ', "OBJ + MTL", "OBJ with PNG textures next to it (Element 3D and older plug-ins)")],
        default='GLB')
    size: bpy.props.IntProperty(name="Texture Size", default=2048, min=256, max=8192,
                                description="Size of the baked skin textures when the weapon texture size is unknown")
    at_origin: bpy.props.BoolProperty(name="Weapon At Origin", default=False,
                                      description="Export the weapon at the world origin instead of where it is "
                                                  "(off: it lines up with a camera exported to After Effects)")

    def invoke(self, context, event):
        weapon = context.scene.objects.get(self.weapon) if self.weapon else selected_weapon(context)
        if weapon is None:
            self.report({'WARNING'}, "Select a weapon.")
            return {'CANCELLED'}
        self.weapon = weapon.name
        kit = skin_of(weapon) or "noskin"
        name = _safe_name(f"{weapon.name.split('/')[-1].split('.vmdl_c')[0]}_{kit}")
        folder = os.path.dirname(bpy.data.filepath) if bpy.data.filepath else os.path.expanduser("~")
        self.filepath = os.path.join(folder, name + ".glb")
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        weapon = context.scene.objects.get(self.weapon) if self.weapon else selected_weapon(context)
        if weapon is None:
            self.report({'WARNING'}, "Select a weapon.")
            return {'CANCELLED'}
        try:
            path, folder = export_weapon_for_ae(context, weapon, self.filepath, self.size, self.file_format, self.at_origin)
        except Exception as exc:  # noqa: BLE001
            self.report({'ERROR'}, f"Export failed: {exc}")
            return {'CANCELLED'}
        self.report({'INFO'}, f"Exported {os.path.basename(path)} (skin textures in {os.path.basename(folder)})")
        return {'FINISHED'}


def draw_skin_box(layout, context, weapon=None):
    """Skin of the selected weapon, drawn right under the weapon picker of the main panel
    (records 23.10: the skins were far down the list from the weapons)."""
    weapon = weapon or selected_weapon(context)
    box = layout.box()
    if weapon is None:
        box.label(text="Skin: select a weapon", icon='BRUSH_DATA')
        return
    row = box.row()
    row.scale_y = 1.25
    row.operator(CS2_OT_skin_browser.bl_idname, icon='BRUSH_DATA').weapon = weapon.name
    kit = skin_of(weapon)
    if not kit:
        stickers.draw(layout, weapon)
        return
    if not weapon.get(SKIN_KEY) and weapon.name not in _adopting:
        _adopting.add(weapon.name)
        bpy.app.timers.register(lambda n=weapon.name: _adopt(n), first_interval=0.01)
    info = _catalog.get("kits", {}).get(kit, {}) if _catalog else {}
    row = box.row(align=True)
    row.label(text=info.get("title", kit), icon='MATERIAL')
    row.operator(CS2_OT_skin_remove.bl_idname, text="", icon='X').weapon = weapon.name
    wear, pattern, wear_seed = _skin_controls(kit, tuple(_skin_materials(weapon, kit)))
    if wear:
        col = box.column(align=True)
        col.prop(weapon, "cs2_skin_wear", slider=True, text=f"Wear: {wear_name(weapon.cs2_skin_wear)}")
        if info:
            col.label(text=f"Range of this skin: {info['wear_min']:.2f} - {info['wear_max']:.2f}")
    if pattern or wear_seed:
        box.prop(weapon, "cs2_skin_seed", text="Pattern Seed" if pattern else "Wear Seed")
    box.operator(CS2_OT_skin_export_ae.bl_idname, text="Export For After Effects", icon='EXPORT').weapon = weapon.name
    stickers.draw(layout, weapon)


classes = (CS2_OT_skin_apply, CS2_OT_skin_remove, CS2_OT_skin_browser, CS2_OT_skin_export_ae)


def register():
    stickers.register()
    for cls in classes:
        bpy.utils.register_class(cls)
    bpy.types.Object.cs2_skin_wear = bpy.props.FloatProperty(name="Wear", min=0.0, max=1.0, default=0.05, precision=3,
                                                             update=_on_wear, description="Float of the skin: 0 Factory New ... 1 Battle-Scarred")
    bpy.types.Object.cs2_skin_seed = bpy.props.IntProperty(name="Pattern Seed", min=0, max=1000, default=0, update=_on_seed,
                                                           description="Placement of scratches, grime and any variable paint pattern")
    bpy.app.handlers.frame_change_post.append(_animate_skin)


def unregister():
    bpy.app.handlers.frame_change_post.remove(_animate_skin)
    stickers.unregister()
    del bpy.types.Object.cs2_skin_seed
    del bpy.types.Object.cs2_skin_wear
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
