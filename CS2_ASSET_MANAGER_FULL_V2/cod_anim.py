"""Call of Duty: Black Ops II player animations (Cast files exported by Greyhound) and Modern
Warfare 2 character animations (Cast files from the game's fastfiles, written by the IW4L-based
mw2_xanim_export tool in the same convention) on the CS2 agents.

The clips animate the BO2 multiplayer body: rotations are absolute bone-local quaternions,
translations are offsets from the bind pose (centimetres, X forward, Y left, Z up - the
Source axes). The bind skeleton (cod_bo2_bind.json) comes from c_usa_mp_seal6_assault_fb.

Retarget: every agent bone with a BO2 counterpart turns in the world like its counterpart
turns away from the BO2 bind pose; the agent rest pose is first turned into the BO2 bind
posture (arms down with the forearms forward) bone by bone, by the directions of the bones.
Positions come from the agent's own bone lengths, the pelvis moves like j_mainroot (scaled
by the pelvis height). Torso clips (pt_*) only move the upper body; the legs come from a
standing / crouching / prone base clip."""
import json
import os
import struct

import numpy as np
from mathutils import Matrix, Quaternion, Vector

SECTION = "BO2 · "                 # category prefix: the browser shows them as their own section
MW2_SECTION = "MW2 · "
MW2_FOLDER = "mw2_xanims"          # the exporter's folder name: tells MW2 clips from BO2 ones
# MW2 clips animate the same IW-style skeleton (j_mainroot, j_spinelower, j_elbow_le ...) with the
# same rules as the BO2 casts - absolute local rotations, translations as offsets from the bind
# pose (records 25.10: IW4 DObj composition adds the clip translation to the base pose) - so
# they go through the BO2 bind and retarget.
CM = 1.0 / 2.54                    # BO2 export units -> Source inches

_CAST_DTYPES = {0x62: ('<u1', 1), 0x68: ('<u2', 1), 0x69: ('<u4', 1), 0x6C: ('<u8', 1), 0x66: ('<f4', 1),
                0x64: ('<f8', 1), 0x7632: ('<f4', 2), 0x7633: ('<f4', 3), 0x7634: ('<f4', 4)}
_ANIM, _CURVE = 0x6D696E61, 0x76727563


# ----------------------------------------------------------------------------------------------
# Cast files
# ----------------------------------------------------------------------------------------------

def _read_node(b, o):
    ident, size, _hash, nprop, nchild = struct.unpack_from('<IIQII', b, o)
    p = o + 24
    props = {}
    for _ in range(nprop):
        pid, nlen, alen = struct.unpack_from('<HHI', b, p)
        p += 8
        name = b[p:p + nlen].decode('utf-8', 'replace')
        p += nlen
        if pid == 0x73:                                  # string
            e = b.index(b'\0', p)
            props[name] = b[p:e].decode('utf-8', 'replace')
            p = e + 1
            continue
        dtype, comp = _CAST_DTYPES[pid]
        arr = np.frombuffer(b, dtype=dtype, count=alen * comp, offset=p)
        p += arr.nbytes
        props[name] = arr.reshape(alen, comp) if comp > 1 else arr
    children = []
    for _ in range(nchild):
        child, p = _read_node(b, p)
        children.append(child)
    return (ident, props, children), o + size


def read_cast_animation(path):
    """{'fps', 'loop', 'frames', 'curves': {bone: {key property: (frames, values, mode)}}}"""
    with open(path, 'rb') as fh:
        b = fh.read()
    magic, _version, roots, _flags = struct.unpack_from('<IIII', b, 0)
    if magic != 0x74736163:
        raise ValueError("not a Cast file: " + path)
    o = 16
    anim = None
    for _ in range(roots):
        node, o = _read_node(b, o)
        stack = [node]
        while stack and anim is None:
            n = stack.pop()
            if n[0] == _ANIM:
                anim = n
            stack.extend(n[2])
    if anim is None:
        raise ValueError("no animation in " + path)
    props = anim[1]
    curves = {}
    last = 0
    for ident, cp, _children in anim[2]:
        if ident != _CURVE:
            continue
        kb = np.asarray(cp['kb'], dtype=np.int64)
        kv = np.asarray(cp['kv'], dtype=np.float64)
        if len(kb):
            last = max(last, int(kb[-1]))
        curves.setdefault(cp['nn'], {})[cp['kp']] = (kb, kv, cp.get('m', 'absolute'))
    fps = float(props['fr'][0]) if 'fr' in props else 30.0
    loop = bool(props['lo'][0]) if 'lo' in props else False
    return {"fps": fps, "loop": loop, "frames": last + 1, "curves": curves}


# ----------------------------------------------------------------------------------------------
# BO2 skeleton and clips
# ----------------------------------------------------------------------------------------------

class Bind:
    def __init__(self, file="cod_bo2_bind.json"):
        path = os.path.join(os.path.dirname(__file__), file)
        with open(path, encoding='utf-8') as fh:
            raw = json.load(fh)["bones"]
        self.names = [r[0] for r in raw]
        self.parents = np.array([r[1] for r in raw])
        self.lp = np.array([r[2] for r in raw], dtype=np.float64)
        self.lr = np.array([r[3] for r in raw], dtype=np.float64)
        self.wp = np.array([r[4] for r in raw], dtype=np.float64)
        self.wr = np.array([r[5] for r in raw], dtype=np.float64)
        self.index = {n: i for i, n in enumerate(self.names)}
        assert all(p < i for i, p in enumerate(self.parents)), "parents must come first"


_binds = {}
# MW2's bodies have the BO2 bind pose but not its helper bones (pelvis, back_low, back_mid,
# shoulder): the clips' local rotations hang off other parents, so they need their own
# skeleton (records 25.10: on the BO2 one the torsos folded). From body_us_army_assault_a.
BIND_FILES = {"bo2": "cod_bo2_bind.json", "mw2": "cod_mw2_bind.json"}


def bind(kind="bo2"):
    sk = _binds.get(kind)
    if sk is None:
        sk = _binds[kind] = Bind(BIND_FILES[kind])
    return sk


def bind_for(path):
    return bind("mw2" if is_mw2(path) else "bo2")


def _qmul(a, b):
    ax, ay, az, aw = a[..., 0], a[..., 1], a[..., 2], a[..., 3]
    bx, by, bz, bw = b[..., 0], b[..., 1], b[..., 2], b[..., 3]
    return np.stack([aw * bx + ax * bw + ay * bz - az * by, aw * by - ax * bz + ay * bw + az * bx,
                     aw * bz + ax * by - ay * bx + az * bw, aw * bw - ax * bx - ay * by - az * bz], axis=-1)


def _qrot(q, v):
    u = q[..., :3]
    w = q[..., 3:4]
    return v + 2.0 * np.cross(u, np.cross(u, v) + w * v)


def _interp_track(kb, kv, frames):
    t = np.arange(frames, dtype=np.float64)
    if kv.ndim == 1:
        return np.interp(t, kb, kv)
    kv = kv.copy()
    for j in range(1, len(kv)):                          # shortest way between the keys
        if np.dot(kv[j], kv[j - 1]) < 0:
            kv[j] = -kv[j]
    out = np.stack([np.interp(t, kb, kv[:, c]) for c in range(kv.shape[1])], axis=1)
    return out / np.linalg.norm(out, axis=1, keepdims=True)


class CodClip:
    """World (model-space) transforms of every BO2 bone at every frame, centimetres."""

    def __init__(self, path, base_path=None):
        sk = bind_for(path)
        anim = read_cast_animation(path)
        self.path = path
        self.fps = anim["fps"]
        self.loop = anim["loop"]
        frames = max(1, anim["frames"])
        self.frames = frames
        n = len(sk.names)
        lp = np.repeat(sk.lp[None], frames, axis=0)
        lr = np.repeat(sk.lr[None], frames, axis=0)
        own = np.zeros(n, dtype=bool)
        for bone, tracks in anim["curves"].items():
            i = sk.index.get(bone)
            if i is None:
                continue
            own[i] = True
            if 'rq' in tracks:
                kb, kv, _m = tracks['rq']
                lr[:, i] = _interp_track(kb, kv, frames)
            for axis, key in enumerate(('tx', 'ty', 'tz')):
                if key in tracks:
                    kb, kv, mode = tracks[key]
                    values = _interp_track(kb, kv, frames)
                    lp[:, i, axis] = values if mode == 'absolute' else sk.lp[i, axis] + values
        self.torso_only = 'j_mainroot' not in anim["curves"]
        if self.torso_only and base_path:
            # torso clips leave the legs alone: they come from a looping base clip
            base = CodClip(base_path)
            idx = np.arange(frames) % base.frames
            for i in np.nonzero(~own)[0]:
                lp[:, i] = base.lp[idx, i]
                lr[:, i] = base.lr[idx, i]
        self.lp, self.lr = lp, lr
        wp = np.empty_like(lp)
        wr = np.empty_like(lr)
        for i, p in enumerate(sk.parents):
            if p < 0:
                wp[:, i], wr[:, i] = lp[:, i], lr[:, i]
            else:
                wr[:, i] = _qmul(wr[:, p], lr[:, i])
                wp[:, i] = wp[:, p] + _qrot(wr[:, p], lp[:, i])
        self.wp, self.wr = wp, wr

    @property
    def duration(self):
        return (self.frames - 1) / self.fps if self.frames > 1 else 0.0

    def sample(self, f):
        """World positions (n, 3) and xyzw rotations (n, 4) at a (fractional) frame."""
        f = min(max(float(f), 0.0), self.frames - 1.0)
        f0 = int(f)
        f1 = min(f0 + 1, self.frames - 1)
        w = f - f0
        if w < 1e-6:
            return self.wp[f0], self.wr[f0]
        q0, q1 = self.wr[f0], self.wr[f1].copy()
        q1[np.sum(q0 * q1, axis=1) < 0] *= -1
        q = q0 * (1 - w) + q1 * w
        return self.wp[f0] * (1 - w) + self.wp[f1] * w, q / np.linalg.norm(q, axis=1, keepdims=True)


# ----------------------------------------------------------------------------------------------
# Retargeting onto an agent
# ----------------------------------------------------------------------------------------------

FINGERS = (("thumb", "thumb"), ("index", "index"), ("middle", "mid"), ("ring", "ring"), ("pinky", "pinky"))


def mapping(sk=None):
    """(agent bone, BO2 bone or (bone a, bone b, weight), agent aim bone, BO2 aim bone, side
    vector kind). Q of an entry without an aim is taken from `same_q_as`."""
    rows = [
        ("pelvis", "j_mainroot", None, None, None),
        ("spine_0", "j_spinelower", "spine_1", "j_spineupper", None),
        ("spine_1", ("j_spinelower", "j_spineupper", 0.5), "spine_2", "j_spineupper", None),
        ("spine_2", "j_spineupper", "spine_3", "j_spine4", None),
        ("spine_3", "j_spine4", "neck_0", "j_neck", None),
        ("neck_0", "j_neck", "head_0", "j_head", None),
        ("head_0", "j_head", None, None, "neck_0"),
    ]
    sk = sk or bind()
    for side, cs in (("l", "le"), ("r", "ri")):
        upper = "shoulder" if cs == "ri" and "shoulder" in sk.index else "j_shoulder_" + cs   # the right arm has an extra bone
        rows += [
            ("clavicle_" + side, "j_clavicle_" + cs, "arm_upper_" + side, "j_shoulder_" + cs, None),
            ("arm_upper_" + side, upper, "arm_lower_" + side, "j_elbow_" + cs, None),
            ("arm_lower_" + side, "j_elbow_" + cs, "hand_" + side, "j_wrist_" + cs, "hand"),
            ("hand_" + side, "j_wrist_" + cs, f"finger_middle_0_{side}", f"j_mid_{cs}_1", "hand"),
            ("leg_upper_" + side, "j_hip_" + cs, "leg_lower_" + side, "j_knee_" + cs, "foot"),
            ("leg_lower_" + side, "j_knee_" + cs, "ankle_" + side, "j_ankle_" + cs, "foot"),
            ("ankle_" + side, "j_ankle_" + cs, "ball_" + side, "j_ball_" + cs, "left"),
            ("ball_" + side, "j_ball_" + cs, None, None, "ankle_" + side),
        ]
        for agent_f, cod_f in FINGERS:
            for k in range(3):
                a = f"finger_{agent_f}_{k}_{side}"
                c = f"j_{cod_f}_{cs}_{k + 1}"
                if k < 2:
                    rows.append((a, c, f"finger_{agent_f}_{k + 1}_{side}", f"j_{cod_f}_{cs}_{k + 2}", "hand"))
                else:
                    rows.append((a, c, None, None, f"finger_{agent_f}_1_{side}"))
    return rows


def _cod_frame(p, q):
    """BO2 world transform (cm, xyzw) -> armature-space Matrix, like the agents' Source frames."""
    from .cs2_anim import src_matrix
    return src_matrix((p[0] * CM, p[1] * CM, p[2] * CM), q)


def _frame(v1, v2):
    """Orthonormal frame (columns) with x along v1 and y towards v2."""
    x = v1.normalized()
    y = v2 - x * v2.dot(x)
    if y.length < 1e-6:
        return None
    y.normalize()
    return Matrix((x, y, x.cross(y))).transposed()


def _align(a1, a2, c1, c2):
    """Rotation taking direction a1 to c1 (and the a2 side to the c2 side when given)."""
    if a2 is None or c2 is None:
        return a1.rotation_difference(c1).to_matrix()

    def frame(v1, v2):
        x = v1.normalized()
        y = v2 - x * v2.dot(x)
        if y.length < 1e-6:
            return None
        y.normalize()
        return Matrix((x, y, x.cross(y))).transposed()

    fa, fc = frame(a1, a2), frame(c1, c2)
    if fa is None or fc is None:
        return a1.rotation_difference(c1).to_matrix()
    return fc @ fa.transposed()


class Retarget:
    """BO2 world transforms -> armature-space pose matrices of an agent's bones."""

    def __init__(self, skeleton, sk=None):
        from .cs2_anim import KINV
        sk = self.sk = sk or bind()
        bones = skeleton.data.bones
        self.order = sorted((b.name for b in bones), key=lambda n: len(bones[n].parent_recursive))
        self.parent = {b.name: (b.parent.name if b.parent else None) for b in bones}
        self.rest = {b.name: b.matrix_local.copy() for b in bones}
        self.rest_rot = {n: m.to_3x3().normalized() for n, m in self.rest.items()}
        self.rest_pos = {n: m.translation.copy() for n, m in self.rest.items()}
        self.cod_rest = {name: _cod_frame(sk.wp[i], sk.wr[i]) for name, i in sk.index.items()}
        self.rows = [r for r in mapping(sk) if r[0] in self.rest]
        kinv3 = KINV.to_3x3()
        left = kinv3 @ Vector((0, 1, 0))

        def apos(n):
            return self.rest_pos[n]

        def cpos(n):
            return self.cod_rest[n].translation

        side_vec = {}
        for side, cs in (("l", "le"), ("r", "ri")):
            side_vec["hand", side] = (apos(f"finger_index_0_{side}") - apos(f"finger_pinky_0_{side}"),
                                      cpos(f"j_index_{cs}_1") - cpos(f"j_pinky_{cs}_1"))
            side_vec["foot", side] = (apos("ball_" + side) - apos("ankle_" + side), cpos("j_ball_" + cs) - cpos("j_ankle_" + cs))
            side_vec["left", side] = (left, left)
        self.q = {}
        for agent, cod, aim_a, aim_c, side in self.rows:
            if aim_a is None:
                continue
            if aim_a not in self.rest:
                self.q[agent] = Matrix.Identity(3)
                continue
            s = agent.rsplit('_', 1)[-1]
            sv = side_vec.get((side, s)) if side else None
            c0 = cpos(cod[0]) * (1 - cod[2]) + cpos(cod[1]) * cod[2] if isinstance(cod, tuple) else cpos(cod)
            self.q[agent] = _align(apos(aim_a) - apos(agent), sv[0] if sv else None,
                                   cpos(aim_c) - c0, sv[1] if sv else None)
        self.q["pelvis"] = Matrix.Identity(3)
        for agent, cod, aim_a, aim_c, side in self.rows:
            if aim_a is None and agent != "pelvis":
                self.q[agent] = self.q.get(side, Matrix.Identity(3))
        # elbows and knees are hinges: the upper and lower limb bones take their roll from the
        # bend plane (as the IK RIG does) instead of the BO2 joint frames, which carry their
        # own twist (records 17.10: forearms rolled 20 degrees against the rig)
        self.hinges = {}
        for side, cs in (("l", "le"), ("r", "ri")):
            for agent_chain, cod_chain in (
                    (("arm_upper_" + side, "arm_lower_" + side, "hand_" + side), ("j_shoulder_" + cs, "j_elbow_" + cs, "j_wrist_" + cs)),
                    (("leg_upper_" + side, "leg_lower_" + side, "ankle_" + side), ("j_hip_" + cs, "j_knee_" + cs, "j_ankle_" + cs))):
                if not all(n in self.rest for n in agent_chain):
                    continue
                a, b, c = (apos(n) for n in agent_chain)
                normal = (b - a).cross(c - b)
                if normal.length < 1e-3 * (b - a).length * (c - b).length:
                    # a straight rest limb: the hinge axis of the BO2 bind, carried over by Q
                    ca, cb, cc = (cpos(n) for n in cod_chain)
                    normal = self.q[agent_chain[0]].transposed() @ (cb - ca).cross(cc - cb)
                if normal.length < 1e-6:
                    continue
                normal.normalize()
                for k in (0, 1):
                    aim_rest = (b - a) if k == 0 else (c - b)
                    self.hinges[agent_chain[k]] = (cod_chain, k, aim_rest, normal)
        # the pelvis moves like j_mainroot, scaled by the pelvis heights
        kinv_inv = KINV.inverted()
        agent_h = (kinv_inv @ self.rest_pos["pelvis"]).z
        cod_h = sk.wp[sk.index["j_mainroot"]][2] * CM
        self.scale = agent_h / cod_h if cod_h > 1e-6 else 1.0

    def hinge_rotation(self, hinge, rot, frame, name):
        import math
        cod_chain, k, aim_rest, normal_rest = hinge
        a, b, c = (frame(n).translation for n in cod_chain)
        u, l = b - a, c - b
        normal = u.cross(l)
        if normal.length < 1e-9:
            return rot
        bend = u.angle(l, 0.0)
        w = min(max((bend - math.radians(5)) / math.radians(15), 0.0), 1.0)
        if w <= 0.0:
            return rot
        f_rest = _frame(aim_rest, normal_rest)
        f_now = _frame(u if k == 0 else l, normal)
        if f_rest is None or f_now is None:
            return rot
        hinged = f_now @ f_rest.transposed() @ self.rest_rot[name]
        if w >= 1.0:
            return hinged
        return rot.to_quaternion().slerp(hinged.to_quaternion(), w * w * (3 - 2 * w)).to_matrix()

    def pose(self, clip, f, corr):
        from .cs2_anim import add_twist
        sk = self.sk
        wp, wr = clip.sample(f)

        def frame(name):
            i = sk.index[name]
            return _cod_frame(wp[i], wr[i])

        delta = {}
        cache = {}
        for agent, cod, _aa, _ac, _s in self.rows:
            names = (cod[0], cod[1]) if isinstance(cod, tuple) else (cod,)
            ds = []
            for name in names:
                if name not in cache:
                    cache[name] = frame(name).to_3x3() @ self.cod_rest[name].to_3x3().transposed()
                ds.append(cache[name])
            d = ds[0] if len(ds) == 1 else ds[0].to_quaternion().slerp(ds[1].to_quaternion(), cod[2]).to_matrix()
            delta[agent] = d
        root_now = frame("j_mainroot").translation
        root_rest = self.cod_rest["j_mainroot"].translation
        world_rot, world_pos, out = {}, {}, {}
        for name in self.order:
            par = self.parent[name]
            if name in delta:
                rot = delta[name] @ self.q[name] @ self.rest_rot[name]
                hinge = self.hinges.get(name)
                if hinge is not None:
                    rot = self.hinge_rotation(hinge, rot, frame, name)
            elif par is not None:
                rot = world_rot[par] @ self.rest_rot[par].transposed() @ self.rest_rot[name]
            else:
                rot = self.rest_rot[name]
            if name == "pelvis":
                pos = self.rest_pos[name] + (root_now - root_rest) * self.scale
            elif par is not None:
                carry = world_rot[par] @ self.rest_rot[par].transposed()
                pos = world_pos[par] + carry @ (self.rest_pos[name] - self.rest_pos[par])
            else:
                pos = self.rest_pos[name]
            world_rot[name], world_pos[name] = rot, pos
            out[name] = Matrix.Translation(pos) @ rot.to_4x4()
        # twist bones: the forearm / upper arm / thigh twist spread like on the CS2 clips
        src = {b: out[b] @ corr[b].inverted() for b in corr if b in out}
        add_twist(out, src, corr)
        return {b: out[b] for b in corr if b in out}


# ----------------------------------------------------------------------------------------------
# A clip as the rest of the add-on sees it
# ----------------------------------------------------------------------------------------------

class _Info:
    def __init__(self, **kw):
        self.__dict__.update(kw)


class CodClipPose:
    """Stands in for cs2_anim.ClipPose: pose_targets() asks agent_targets() for the pose."""

    def __init__(self, path):
        self.path = path
        self.cod = CodClip(path, base_clip_for(path))
        self.frames = self.cod.frames
        self.clip = _Info(fps=self.cod.fps, duration=self.cod.duration, additive=False, skeleton='', secondary=[])
        self.skel = _Info(index={}, bones=[])           # nothing for the CS2 weapon tracks
        self.cache = {}
        self._retarget = {}

    def source(self, bone, f):
        return None

    def agent_targets(self, f, skeleton, corr):
        key = skeleton.data.name
        rt = self._retarget.get(key)
        if rt is None:
            rt = self._retarget[key] = Retarget(skeleton, bind_for(self.path))
        return rt.pose(self.cod, f, corr)


def base_clip_for(path):
    """Standing / crouching / prone body clip under a torso clip (pt_*), else None."""
    name = os.path.basename(path).lower()
    if not (name.startswith(("pt_", "p_knife"))):
        return None
    folder = os.path.dirname(path)
    stance = "prone" if "prone" in name else "crouch" if "crouch" in name else "stand"
    weapon = "pistol" if "pistol" in name else "rpg" if ("rpg" in name or "bazooka" in name) else ""
    if stance == "prone":
        names = ["pb_prone_aim_" + weapon, "pb_prone_aim"] if weapon else ["pb_prone_aim"]
    else:
        names = ([f"pb_{stance}_alert_{weapon}"] if weapon else []) + [f"pb_{stance}_alert"]
    for n in names + ["pb_stand_alert"]:
        candidate = os.path.join(folder, n + ".cast")
        if os.path.isfile(candidate):
            return candidate
    return None


# ----------------------------------------------------------------------------------------------
# Library
# ----------------------------------------------------------------------------------------------

CATEGORIES = [
    ("Deaths", ("death",)),
    ("Mantle / Climb / Jump", ("mantle", "climb", "jump", "dive")),
    ("Flinch / Stumble", ("flinch", "stumble", "shellshock", "pain")),
    ("Knife / Melee", ("knife", "melee", "tomahawk")),
    ("Riot Shield", ("riot",)),
    ("Pistol / Dual Wield", ("pistol", "_dw", "dw_")),
    ("Heavy (RPG / LMG / Minigun)", ("rpg", "minigun", "mg42", "_saw", "lmg", "crossbow", "bazooka")),
    ("Grenades / Equipment", ("grenade", "hold", "briefcase", "bomb", "radio", "flare", "_rc_", "pt_rc", "chicken")),
    ("Prone", ("prone",)),
    ("Crouch", ("crouch",)),
    ("Run / Walk / Turn", ("run", "walk", "sprint", "turn")),
    ("Stand / Aim / Shoot", ("",)),
]
CATEGORY_TITLES = [SECTION + title for title, _words in CATEGORIES]


def _category(stem):
    for title, words in CATEGORIES:
        if any(w in stem for w in words):
            return SECTION + title
    return SECTION + CATEGORIES[-1][0]


MW2_CATEGORIES = [
    ("Multiplayer", ("pb_", "pt_", "mp_")),
    ("Deaths", ("death", "dying", "_dead", "dead_")),
    ("Wounded / Crawl", ("crawl", "wounded", "injured", "hurt", "limp", "drag", "carry")),
    ("Vehicles / Helicopters", ("little_bird", "littlebird", "ch46", "heli", "pilot", "zodiac", "snowmobile", "boat",
                                "humvee", "uaz", "bmp", "truck", "jeep", "gaz", "driver", "passenger", "blackhawk", "pavelow")),
    ("Civilians / Hostages", ("civilian", "civ_", "civilain", "hostage", "prisoner", "captive")),
    ("Smoking / Casual / Talking", ("smok", "casual", "bored", "talk", "texting", "reader", "phone", "coffee", "hackey",
                                    "patrol", "guard", "sleep", "stretch", "cough", "chat", "laugh", "wave", "salute",
                                    "drunk", "dance", "piss")),
    ("Sitting / Lying", ("sit", "lying", "laying", "_lay", "bench", "chair")),
    ("Cover / Corners", ("corner", "cover", "exposed", "wall", "window", "doorway", "breach")),
    ("Melee / Knife", ("melee", "knife", "stab", "takedown", "choke", "neck")),
    ("Run / Walk / Turn", ("run", "walk", "sprint", "turn", "jog", "_stop", "_start")),
    ("Crouch / Prone", ("crouch", "prone")),
    ("Stand / Aim / Other", ("",)),
]
CATEGORY_TITLES += [MW2_SECTION + title for title, _words in MW2_CATEGORIES]


def _mw2_category(stem):
    for title, words in MW2_CATEGORIES:
        if any(w in stem for w in words):
            return MW2_SECTION + title
    return MW2_SECTION + MW2_CATEGORIES[-1][0]


def is_mw2(path):
    return os.path.basename(os.path.dirname(path)).lower() == MW2_FOLDER


def library_entries(folder, cache_path, mw2=False):
    """(path, display name, category) of the BO2 (or MW2) body and torso clips in folder. Which
    files are character clips (not props, vehicles, faces, the first-person camera) is decided
    by their bones once and kept in cache_path."""
    if not folder or not os.path.isdir(folder):
        return []
    try:
        with open(cache_path, encoding='utf-8') as fh:
            cache = json.load(fh)
    except (OSError, ValueError):
        cache = {}
    changed = False
    out = []
    for name in sorted(os.listdir(folder)):
        if not name.lower().endswith('.cast'):
            continue
        path = os.path.join(folder, name)
        try:
            st = os.stat(path)
        except OSError:
            continue
        stamp = [st.st_size, int(st.st_mtime)]
        hit = cache.get(name)
        if hit is None or hit[:2] != stamp:
            with open(path, 'rb') as fh:
                data = fh.read()
            kind = "body" if (b'j_mainroot' in data and b'j_hip_le' in data) else "torso" if b'j_spinelower' in data else ""
            cache[name] = stamp + [kind]
            changed = True
            hit = cache[name]
        if not hit[2]:
            continue
        stem = name[:-5]
        out.append((path, stem, _mw2_category(stem.lower()) if mw2 else _category(stem.lower())))
    if changed:
        try:
            os.makedirs(os.path.dirname(cache_path), exist_ok=True)
            with open(cache_path, 'w', encoding='utf-8') as fh:
                json.dump(cache, fh)
        except OSError:
            pass
    return out
