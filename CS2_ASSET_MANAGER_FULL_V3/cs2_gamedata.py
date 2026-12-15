"""CS2 game data readers for the animation library (no bpy here).

- VPK archives, Source 2 resource blocks and binary KV3 (versions 1-5, LZ4 / zstd),
  ported from ValveResourceFormat (BinaryKV3.cs).
- AnimGraph2 clips (.vnmclip_c) and skeletons (.vnmskel_c), ported from
  ValveResourceFormat (AnimationClip.cs). One clip is read and decoded at a time,
  straight from pak01_dir.vpk, so nothing is extracted or preloaded.
"""
import os
import struct

import numpy as np

try:
    import zstandard
except ImportError:  # Blender ships it
    zstandard = None


# ----------------------------------------------------------------------------------------------
# VPK / resource / KV3
# ----------------------------------------------------------------------------------------------

class VPK:
    """Directory of a *_dir.vpk; files are read on demand from the numbered archives."""

    def __init__(self, dir_path, extensions=None):
        self.base = dir_path[:-len("_dir.vpk")]
        self.dir_path = dir_path
        with open(dir_path, 'rb') as f:
            data = f.read()
        sig, ver, tree_size = struct.unpack_from('<III', data, 0)
        if sig != 0x55AA1234:
            raise ValueError("not a VPK: " + dir_path)
        header = 12 if ver == 1 else 28
        self.data_offset = header + tree_size
        self.entries = {}
        pos = header

        def cstr():
            nonlocal pos
            end = data.index(b'\0', pos)
            s = data[pos:end].decode('utf-8', 'replace')
            pos = end + 1
            return s
        while True:
            ext = cstr()
            if not ext:
                break
            wanted = extensions is None or ext in extensions
            while True:
                path = cstr()
                if not path:
                    break
                while True:
                    name = cstr()
                    if not name:
                        break
                    crc, preload, archive, offset, length, term = struct.unpack_from('<IHHIIH', data, pos)
                    pos += 18
                    if wanted:
                        full = (path + '/' if path != ' ' else '') + name + '.' + ext
                        self.entries[full] = (archive, offset, length, pos, preload)
                    pos += preload

    def read(self, name):
        archive, offset, length, pre_pos, preload = self.entries[name]
        out = b''
        if preload:
            with open(self.dir_path, 'rb') as f:
                f.seek(pre_pos)
                out = f.read(preload)
        if length:
            if archive == 0x7fff:
                path, offset = self.dir_path, self.data_offset + offset
            else:
                path = f"{self.base}_{archive:03d}.vpk"
            with open(path, 'rb') as f:
                f.seek(offset)
                out += f.read(length)
        return out


def resource_blocks(b):
    size, hver, ver, boff, bcount = struct.unpack_from('<IHHII', b, 0)
    out, pos = {}, 8 + boff
    for _ in range(bcount):
        kind = b[pos:pos + 4].decode('latin1')
        off, sz = struct.unpack_from('<II', b, pos + 4)
        out[kind] = (pos + 4 + off, sz)
        pos += 12
    return out


def resource_data(b):
    """Root object of the DATA block of a compiled resource."""
    off, sz = resource_blocks(b)['DATA']
    return read_kv3(b[off:off + sz])


def _lz4_block(src, size, history=b''):
    """LZ4 block decompression; `history` are earlier bytes a chained block may reference."""
    dst = bytearray(history)
    base = len(history)
    i, n = 0, len(src)
    while i < n:
        token = src[i]
        i += 1
        lit = token >> 4
        if lit == 15:
            while True:
                b = src[i]
                i += 1
                lit += b
                if b != 255:
                    break
        dst += src[i:i + lit]
        i += lit
        if i >= n or len(dst) - base >= size:
            break
        off = src[i] | (src[i + 1] << 8)
        i += 2
        ml = token & 15
        if ml == 15:
            while True:
                b = src[i]
                i += 1
                ml += b
                if b != 255:
                    break
        ml += 4
        start = len(dst) - off
        if off >= ml:
            dst += dst[start:start + ml]
        else:
            for k in range(ml):
                dst.append(dst[start + k])
    return bytes(dst[base:])


def _zstd(data, size):
    if zstandard is None:
        raise RuntimeError("zstandard module is not available")
    return zstandard.ZstdDecompressor().decompress(data, max_output_size=size)


class _Lanes:
    __slots__ = ('b1', 'b2', 'b4', 'b8', 'p1', 'p2', 'p4', 'p8')

    def __init__(self):
        self.b1 = self.b2 = self.b4 = self.b8 = b''
        self.p1 = self.p2 = self.p4 = self.p8 = 0

    def u8(self):
        v = self.b1[self.p1]
        self.p1 += 1
        return v

    def take(self, lane, fmt, size):
        if lane == 1:
            v = struct.unpack_from(fmt, self.b1, self.p1)[0]
            self.p1 += size
        elif lane == 2:
            v = struct.unpack_from(fmt, self.b2, self.p2)[0]
            self.p2 += size
        elif lane == 4:
            v = struct.unpack_from(fmt, self.b4, self.p4)[0]
            self.p4 += size
        else:
            v = struct.unpack_from(fmt, self.b8, self.p8)[0]
            self.p8 += size
        return v


def _align(o, a):
    return (o + a - 1) & ~(a - 1)


def _split_lanes(buf, off, c1, c2, c4, c8, v5):
    lanes = _Lanes()
    if c1:
        lanes.b1 = buf[off:off + c1]
        off += c1
    if c2:
        off = _align(off, 2)
        lanes.b2 = buf[off:off + c2 * 2]
        off += c2 * 2
    if c4:
        off = _align(off, 4)
        lanes.b4 = buf[off:off + c4 * 4]
        off += c4 * 4
    if c8:
        off = _align(off, 8)
        lanes.b8 = buf[off:off + c8 * 8]
        off += c8 * 8
    elif not v5:
        off = _align(off, 8)
    return lanes, off


# node type -> (lane, struct format, size) for the plain numeric types
_NUMERIC = {2: (1, '<B', 1), 22: (1, '<b', 1), 23: (1, '<B', 1), 20: (2, '<h', 2), 21: (2, '<H', 2),
            11: (4, '<i', 4), 12: (4, '<I', 4), 19: (4, '<f', 4), 3: (8, '<q', 8), 4: (8, '<Q', 8), 5: (8, '<d', 8)}
_CONST = {1: None, 13: True, 14: False, 15: 0, 16: 1, 17: 0.0, 18: 1.0, 26: 0, 27: 1}


def read_kv3(d):
    magic = struct.unpack_from('<I', d, 0)[0]
    version = magic & 0xFF
    if magic & 0xFFFFFF00 != 0x4B563300 or not 1 <= version <= 5:
        raise ValueError("unsupported KV3 block")
    pos = 20
    method = struct.unpack_from('<I', d, pos)[0]
    pos += 4
    c2 = 0
    if version == 1:
        c1, c4, c8, size_total = struct.unpack_from('<iiii', d, pos)
        pos += 16
        frame = count_types = count_blocks = size_blobs = 0
        size_comp_total = len(d) - pos
    else:
        dict_id, frame = struct.unpack_from('<HH', d, pos)
        c1, c4, c8, count_types = struct.unpack_from('<iiii', d, pos + 4)
        size_total, size_comp_total, count_blocks, size_blobs = struct.unpack_from('<iiii', d, pos + 24)
        pos += 40
    if version >= 4:
        c2 = struct.unpack_from('<i', d, pos)[0]
        pos += 8
    if version >= 5:
        u1, cmp1, u2, cmp2, c1b, c2b, c4b, c8b, _nodes, n_obj2, _arr2, _elem = struct.unpack_from('<12i', d, pos)
        pos += 48
    else:
        u1, cmp1 = size_total, size_comp_total

    def block(size_u, size_c, extra=0):
        nonlocal pos
        if method == 0:
            out = d[pos:pos + size_u]
            pos += size_u
        elif method == 1:
            out = _lz4_block(d[pos:pos + size_c], size_u)
            pos += size_c
        elif method == 2:
            out = _zstd(d[pos:pos + size_c], size_u + extra)
            pos += size_c
        else:
            raise ValueError("unknown KV3 compression %d" % method)
        return out

    buf1 = block(u1, cmp1, size_blobs if version < 5 else 0)
    lanes1, off = _split_lanes(buf1, 0, c1, c2, c4, c8, version >= 5)
    n_strings = lanes1.take(4, '<i', 4)
    strings = []
    blob_sizes = None
    obj_lengths = b''
    if version >= 5:
        for _ in range(n_strings):
            end = lanes1.b1.index(b'\0', lanes1.p1)
            strings.append(lanes1.b1[lanes1.p1:end].decode('utf-8', 'replace'))
            lanes1.p1 = end + 1
        aux = lanes1
        buf2 = block(u2, cmp2)
        obj_lengths = buf2[:n_obj2 * 4]
        main, off2 = _split_lanes(buf2, n_obj2 * 4, c1b, c2b, c4b, c8b, True)
        types = buf2[off2:off2 + count_types]
        off2 += count_types
        if count_blocks:
            blob_sizes = buf2[off2:]
    else:
        aux = main = lanes1
        start = off
        for _ in range(n_strings):
            end = buf1.index(b'\0', off)
            strings.append(buf1[off:end].decode('utf-8', 'replace'))
            off = end + 1
        tlen = (size_total - off - 4) if version == 1 else (count_types - off + start)
        types = buf1[off:off + tlen]
        off += tlen
        if count_blocks:
            blob_sizes = buf1[off:]

    blob_lengths = []
    blobs = b''
    if count_blocks:
        blob_lengths = list(struct.unpack_from('<%di' % count_blocks, blob_sizes, 0))
        bpos = count_blocks * 4 + 4  # lengths, then the 0xFFEEDD00 trailer
        if method == 0:
            blobs = d[pos:pos + size_blobs]
        elif method == 2:
            blobs = _zstd(d[pos:pos + size_comp_total - cmp1 - cmp2], size_blobs) if version >= 5 else buf1[u1:u1 + size_blobs]
        else:
            # LZ4 blobs are chained frames of up to `frame` bytes, their sizes follow as uint16
            out = bytearray()
            for ln in blob_lengths:
                target = len(out) + ln
                while len(out) < target:
                    csz = struct.unpack_from('<H', blob_sizes, bpos)[0]
                    bpos += 2
                    out += _lz4_block(d[pos:pos + csz], min(frame, target - len(out)), bytes(out[-65536:]))
                    pos += csz
            blobs = bytes(out)

    state = [0, 0, 0, 0]  # type cursor, object-length cursor, blob index, blob offset

    def read_type():
        b = types[state[0]]
        state[0] += 1
        if version >= 3:
            if b & 0x80:
                state[0] += 1
            if b & 0x40:
                state[0] += 1
            return b & 0x3F
        if b & 0x80:
            state[0] += 1
        return b & 0x7F

    def value(t, lane):
        if t in _CONST:
            return _CONST[t]
        num = _NUMERIC.get(t)
        if num is not None:
            v = lane.take(*num)
            return v != 0 if t == 2 else v
        if t == 6:
            i = main.take(4, '<i', 4)
            return strings[i] if 0 <= i < len(strings) else ''
        if t == 7:
            if version < 2:
                n = main.take(4, '<i', 4)
                v = main.b1[main.p1:main.p1 + n]
                main.p1 += n
                return bytes(v)
            n = blob_lengths[state[2]]
            state[2] += 1
            v = blobs[state[3]:state[3] + n]
            state[3] += n
            return bytes(v)
        if t == 8:
            n = main.take(4, '<i', 4)
            return [value(read_type(), main) for _ in range(n)]
        if t in (10, 24, 25):
            n = main.take(4, '<i', 4) if t == 10 else main.u8()
            sub = read_type()
            el = aux if t == 25 else main
            return [value(sub, el) for _ in range(n)]
        if t == 9:
            if version >= 5:
                n = struct.unpack_from('<i', obj_lengths, state[1])[0]
                state[1] += 4
            else:
                n = main.take(4, '<i', 4)
            obj = {}
            for _ in range(n):
                sub = read_type()
                i = main.take(4, '<i', 4)
                obj[strings[i] if 0 <= i < len(strings) else ''] = value(sub, main)
            return obj
        raise ValueError("unknown KV3 node type %d" % t)

    return value(read_type(), main)


# ----------------------------------------------------------------------------------------------
# Skeletons and clips
# ----------------------------------------------------------------------------------------------

SQRT1_2 = 0.7071067811865476
QSCALE = (2 * SQRT1_2) / 0x7FFF


def _transform8(t):
    """KV3 transform -> [px, py, pz, scale, qx, qy, qz, qw] (a 7 float variant has no scale)."""
    t = list(t)
    return t if len(t) >= 8 else t[:3] + [1.0] + t[3:7]


class Skeleton:
    def __init__(self, kv):
        self.name = kv.get('m_ID', '')
        self.bones = list(kv['m_boneIDs'])
        self.parents = list(kv['m_parentIndices'])
        self.ref = np.array([_transform8(t) for t in kv['m_parentSpaceReferencePose']], dtype=np.float64)
        self.index = {n: i for i, n in enumerate(self.bones)}


def _rng(r):
    return r['m_flRangeStart'], r['m_flRangeLength']


class Clip:
    def __init__(self, kv):
        self.skeleton = kv.get('m_skeleton', '')
        self.num_frames = max(1, int(kv.get('m_nNumFrames', 1)))
        self.duration = float(kv.get('m_flDuration', 0.0))
        self.additive = bool(kv.get('m_bIsAdditive', False))
        self.settings = kv.get('m_trackCompressionSettings', [])
        self.data = kv.get('m_compressedPoseData', b'')
        self.offsets = list(kv.get('m_compressedPoseOffsets', []))
        self.secondary = [Clip(s) for s in kv.get('m_secondaryAnimations', [])]

    @property
    def fps(self):
        if self.duration > 0 and self.num_frames > 1:
            return (self.num_frames - 1) / self.duration
        return 30.0

    def decode(self):
        """Parent-space transforms of every track and frame: pos (F, T, 3), quat xyzw (F, T, 4)."""
        F, T = self.num_frames, len(self.settings)
        pos = np.zeros((F, T, 3))
        rot = np.zeros((F, T, 4))
        layout = []
        col = 0
        for i, s in enumerate(self.settings):
            rx, ry, rz = _rng(s['m_translationRangeX']), _rng(s['m_translationRangeY']), _rng(s['m_translationRangeZ'])
            rs = _rng(s['m_scaleRange'])
            pos[:, i] = (rx[0], ry[0], rz[0])
            rot[:, i] = s['m_constantRotation']
            rc = tc = -1
            if not s['m_bIsRotationStatic']:
                rc = col
                col += 3
            if not s['m_bIsTranslationStatic']:
                tc = col
                col += 3
            if not s['m_bIsScaleStatic']:
                col += 1  # scale is not used, CS2 characters are never scaled by clips
            layout.append((rc, tc, rx, ry, rz))
        u16 = np.frombuffer(self.data, dtype='<u2') if self.data else np.zeros(0, dtype='<u2')
        if col == 0 or not len(u16):
            return pos, rot
        frames = np.zeros((F, col), dtype=np.float64)
        for f in range(F):
            o = int(self.offsets[f]) if f < len(self.offsets) else 0
            row = u16[o:o + col]
            frames[f, :len(row)] = row
        for i, (rc, tc, rx, ry, rz) in enumerate(layout):
            if rc >= 0:
                d0 = frames[:, rc].astype(np.int64)
                d1 = frames[:, rc + 1].astype(np.int64)
                d2 = frames[:, rc + 2].astype(np.int64)
                a = (d0 & 0x7FFF) * QSCALE - SQRT1_2
                b = (d1 & 0x7FFF) * QSCALE - SQRT1_2
                c = d2 * QSCALE - SQRT1_2
                m = np.sqrt(np.maximum(0.0, 1.0 - a * a - b * b - c * c))
                largest = ((d0 >> 14) & 2) | (d1 >> 15)
                q = np.stack([a, b, c, m], axis=1)
                for idx, order in ((0, (m, a, b, c)), (1, (a, m, b, c)), (2, (a, b, m, c))):
                    sel = largest == idx
                    if sel.any():
                        q[sel] = np.stack(order, axis=1)[sel]
                rot[:, i] = q
            if tc >= 0:
                pos[:, i, 0] = frames[:, tc] / 65535.0 * rx[1] + rx[0]
                pos[:, i, 1] = frames[:, tc + 1] / 65535.0 * ry[1] + ry[0]
                pos[:, i, 2] = frames[:, tc + 2] / 65535.0 * rz[1] + rz[0]
        return pos, rot


def quat_mul(a, b):
    """Hamilton product of xyzw quaternions (broadcasts)."""
    ax, ay, az, aw = a[..., 0], a[..., 1], a[..., 2], a[..., 3]
    bx, by, bz, bw = b[..., 0], b[..., 1], b[..., 2], b[..., 3]
    return np.stack([aw * bx + ax * bw + ay * bz - az * by,
                     aw * by - ax * bz + ay * bw + az * bx,
                     aw * bz + ax * by - ay * bx + az * bw,
                     aw * bw - ax * bx - ay * by - az * bz], axis=-1)


def quat_rotate(q, v):
    u = q[..., :3]
    w = q[..., 3:4]
    t = 2.0 * np.cross(u, v)
    return v + w * t + np.cross(u, t)


def model_space(clip, skel):
    """Model-space position (F, B, 3) and rotation xyzw (F, B, 4) of every skeleton bone.

    Additive clips are put over the reference pose (AnimationBase.ComposeAdditiveOverBindPose)."""
    pos, rot = clip.decode()
    B = len(skel.bones)
    F = pos.shape[0]
    T = min(pos.shape[1], B)
    lp = np.repeat(skel.ref[None, :, :3], F, axis=0)
    lr = np.repeat(skel.ref[None, :, 4:8], F, axis=0)
    if clip.additive:
        lp[:, :T] = lp[:, :T] + pos[:, :T]
        lr[:, :T] = quat_mul(lr[:, :T], rot[:, :T])
    else:
        lp[:, :T] = pos[:, :T]
        lr[:, :T] = rot[:, :T]
    mp = np.zeros((F, B, 3))
    mr = np.zeros((F, B, 4))
    for i in range(B):
        p = skel.parents[i]
        if p < 0:
            mp[:, i] = lp[:, i]
            mr[:, i] = lr[:, i]
        else:
            mr[:, i] = quat_mul(mr[:, p], lr[:, i])
            mp[:, i] = mp[:, p] + quat_rotate(mr[:, p], lp[:, i])
    n = np.linalg.norm(mr, axis=-1, keepdims=True)
    return mp, mr / np.where(n == 0, 1, n), lp, lr


# ----------------------------------------------------------------------------------------------
# Game files
# ----------------------------------------------------------------------------------------------

CHARACTER_SKELETON = "animation/skeletons/characters/worldmodel.vnmskel_c"
_vpk_cache = {}
_skel_cache = {}


# The game files the add-on reads, packed for a PC without CS2 (records 20.10: a friend got the
# add-on but has no game) - same VPK format, everything reads it like pak01.
GAME_DATA_PACK = "cs2_game_data_dir.vpk"


def find_game_vpk(hint=""):
    """pak01_dir.vpk of CS2: the given folder/file, else the Steam libraries, else the game data
    pack in the given folder."""
    candidates = []
    if hint:
        hint = os.path.normpath(hint)
        candidates += [hint, os.path.join(hint, "pak01_dir.vpk"), os.path.join(hint, "csgo", "pak01_dir.vpk"),
                       os.path.join(hint, "game", "csgo", "pak01_dir.vpk")]
    libraries = []
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as key:
            steam = winreg.QueryValueEx(key, "SteamPath")[0]
        libraries.append(steam)
        vdf = os.path.join(steam, "steamapps", "libraryfolders.vdf")
        if os.path.isfile(vdf):
            import re
            with open(vdf, encoding='utf-8', errors='replace') as f:
                libraries += [p.replace('\\\\', '\\') for p in re.findall(r'"path"\s+"([^"]+)"', f.read())]
    except OSError:
        pass
    for lib in libraries:
        candidates.append(os.path.join(lib, "steamapps", "common", "Counter-Strike Global Offensive", "game", "csgo", "pak01_dir.vpk"))
    if hint:
        candidates.append(os.path.join(hint, GAME_DATA_PACK))
    for c in candidates:
        if c.lower().endswith("_dir.vpk") and os.path.isfile(c):
            return c
    return ""


def game_vpk(path):
    vpk = _vpk_cache.get(path)
    if vpk is None:
        vpk = VPK(path, {'vnmclip_c', 'vnmskel_c'})
        _vpk_cache.clear()
        _skel_cache.clear()
        _vpk_cache[path] = vpk
    return vpk


def skeleton(vpk, name):
    if not name.endswith('_c'):
        name += '_c'
    sk = _skel_cache.get(name)
    if sk is None:
        sk = Skeleton(resource_data(vpk.read(name)))
        _skel_cache[name] = sk
    return sk


def load_clip(vpk, name):
    return Clip(resource_data(vpk.read(name)))


# Library: (path prefix, title) in display order; the first match names the category
CATEGORIES = [
    ("ui_anims/main_menu/ct/", "Main Menu - CT"),
    ("ui_anims/main_menu/t/", "Main Menu - T"),
    ("ui_anims/end_round/celebrate/", "Round Win"),
    ("ui_anims/end_round/defeat/", "Round Loss"),
    ("ui_anims/mvp/", "MVP"),
    ("ui_anims/buy_menu/", "Buy Menu"),
    ("ui_anims/intro_anims/", "Intro"),
    ("ui_anims/team_select/", "Team Select"),
    ("ui_anims/inventory_pose/", "Inventory Pose"),
    ("ui_anims/", "UI - Other"),
    ("world/rifle/", "Rifles / SMG / Heavy"),
    ("world/pistol/", "Pistols"),
    ("world/knife/", "Knives"),
    ("world/grenade/", "Grenades"),
    ("world/equipment/", "C4 / Healthshot"),
    ("world/shared/", "Deaths / Flinch / Defuse"),
    ("world/", "World - Other"),
]
SKIP_FOLDERS = ("viewmodel/", "chicken/", "egg/")
ANIM_ROOT = "animation/anims/"
NON_ADDITIVE = ".vnmclip+non_additive.vnmclip_c"


def library_entries(vpk):
    """(path, display name, category) of the character clips, additive ones replaced by
    their baked '+non_additive' versions."""
    names = set(p for p in vpk.entries if p.endswith('.vnmclip_c') and p.startswith(ANIM_ROOT))
    out = []
    for p in sorted(names):
        rel = p[len(ANIM_ROOT):]
        if rel.startswith(SKIP_FOLDERS):
            continue
        if not p.endswith(NON_ADDITIVE) and p[:-len('.vnmclip_c')] + NON_ADDITIVE in names:
            continue  # the additive original, the baked version is listed instead
        category = next((title for prefix, title in CATEGORIES if rel.startswith(prefix)), "Other")
        stem = rel.rsplit('/', 1)[-1]
        stem = stem[:-len(NON_ADDITIVE)] if stem.endswith(NON_ADDITIVE) else stem[:-len('.vnmclip_c')]
        folder = rel.rsplit('/', 2)[-2] if rel.count('/') >= 2 else ''
        prefix = next(pre for pre, title in CATEGORIES if title == category) if category != "Other" else ''
        # weapon / team sub-folders are part of the name, the shared "_default_*" ones are not
        sub = rel[len(prefix):].rsplit('/', 1)[0] if '/' in rel[len(prefix):] else ''
        if sub.startswith('_default') or not sub:
            display = stem
        else:
            display = sub.replace('/', ' / ') + ': ' + stem
        out.append((p, display, category))
    return out


# Weapon -> NM skeleton (for the 'econ' offset) and the folder of its world clips
WEAPON_CLIP_FOLDERS = {
    'ak47': 'rifle/rifle_ak', 'aug': 'rifle/rifle_aug', 'awp': 'rifle/rifle_awp', 'bizon': 'rifle/rifle_bizon',
    'famas': 'rifle/rifle_famas', 'g3sg1': 'rifle/rifle_g3sg1', 'galil': 'rifle/rifle_galilar', 'm249': 'rifle/rifle_m249',
    'm4a1_silencer': 'rifle/rifle_m4a1_silencer', 'm4a4': 'rifle/rifle_m4a4', 'mac10': 'rifle/rifle_mac10',
    'mag7': 'rifle/rifle_mag7', 'mp5sd': 'rifle/rifle_mp5sd', 'mp7': 'rifle/rifle_mp7', 'mp9': 'rifle/rifle_mp9',
    'negev': 'rifle/rifle_negev', 'nova': 'rifle/rifle_nova', 'p90': 'rifle/rifle_p90', 'sawedoff': 'rifle/rifle_sawedoff',
    'scar20': 'rifle/rifle_scar', 'sg556': 'rifle/rifle_sg556', 'ssg08': 'rifle/rifle_ssg08', 'ump45': 'rifle/rifle_ump45',
    'xm1014': 'rifle/rifle_xm1014',
    'cz75a': 'pistol/pistol_cz75a', 'deagle': 'pistol/pistol_deagle', 'elite': 'pistol/pistol_elite',
    'fiveseven': 'pistol/pistol_fiveseven', 'glock18': 'pistol/pistol_glock', 'hkp2000': 'pistol/pistol_hkp2000',
    'p250': 'pistol/pistol_p250', 'revolver': 'pistol/pistol_revolver', 'taser': 'pistol/pistol_taser',
    'tec9': 'pistol/pistol_tec9', 'usp_silencer': 'pistol/pistol_usp',
    'c4': 'equipment/c4', 'healthshot': 'equipment/healthshot',
    'hegrenade': 'grenade/_default_grenade', 'flashbang': 'grenade/_default_grenade',
    'smokegrenade': 'grenade/_default_grenade', 'decoy': 'grenade/_default_grenade',
    'incendiary': 'grenade/_default_grenade', 'molotov': 'grenade/grenade_molotov',
}
WEAPON_ALIASES = {'galilar': 'galil', 'glock': 'glock18', 'usp': 'usp_silencer', 'scar': 'scar20'}
WEAPON_KIND_DEFAULTS = {'rifle': 'rifle/_default_rifle', 'pistol': 'pistol/_default_pistol', 'knife': 'knife/_default_knife'}


def weapon_skeleton_name(model_stem):
    """NM skeleton name of a weapon model ('weapon_rif_ak47' -> 'ak47', 'weapon_knife_m9' -> 'knife_m9')."""
    stem = model_stem.lower()
    if stem.startswith('weapon_'):
        stem = stem[len('weapon_'):]
    if not stem.startswith('knife'):
        head, _, tail = stem.partition('_')
        if tail and head in ('rif', 'pist', 'snip', 'smg', 'mach', 'shot'):
            stem = tail
    return WEAPON_ALIASES.get(stem, stem)


def weapon_idle_clip(vpk, skel_name):
    """Path of the standing idle clip of a weapon (its in-game grip), or ''."""
    if skel_name.startswith('knife'):
        folder = 'knife/' + skel_name.replace('knife_default_', 'default_')
        kind = 'knife'
    else:
        folder = WEAPON_CLIP_FOLDERS.get(skel_name, '')
        kind = folder.split('/')[0] if folder else 'rifle'
    for f in (folder, WEAPON_KIND_DEFAULTS.get(kind, '')):
        if not f:
            continue
        base = ANIM_ROOT + 'world/' + f + '/'
        idles = sorted(p for p in vpk.entries if p.startswith(base) and '/' not in p[len(base):]
                       and p[len(base):].startswith('idle') and 'crouch' not in p)
        baked = [p for p in idles if p.endswith(NON_ADDITIVE)]
        if baked or idles:
            return (baked or idles)[0]
    return ''


def weapon_econ_offset(vpk, skel_name):
    """Position of the model origin ('econ' bone) in the weapon frame of the NM skeleton."""
    name = "animation/skeletons/weapons/%s.vnmskel_c" % skel_name
    if name not in vpk.entries:
        return (0.0, 0.0, 0.0)
    sk = skeleton(vpk, name)
    i = sk.index.get('econ')
    if i is None:
        return (0.0, 0.0, 0.0)
    p = np.zeros(3)
    q = np.array([0.0, 0.0, 0.0, 1.0])
    chain = []
    while i >= 0:
        chain.append(i)
        i = sk.parents[i]
    for j in reversed(chain):
        p = p + quat_rotate(q, sk.ref[j, :3])
        q = quat_mul(q, sk.ref[j, 4:8])
    return tuple(float(v) for v in p)
