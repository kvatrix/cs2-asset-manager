"""Pose prints of the animation library for the browser's blend marks (run by the add-on in a
separate, low-priority Blender, like the previews:
blender -b --factory-startup --python cs2_blend_index.py -- <index .json>).

Per clip: where the main joints of an agent are on its first and its last frame (cm, agent
space, no root motion removed - the NLA blends the rig where it stands), and whether it is an
additive layer. Two clips blend well when the joints have little way to go from the end of one
to the start of the other (records 23.10: blending a prone clip into a standing one flips
knees and elbows; the user wanted to see which clips go together). Clips already in the index
are skipped, so the job can be stopped and started again."""
import json
import os
import sys
import time
import hashlib

import bpy
import addon_utils

JOINTS = ("pelvis", "spine_2", "head_0", "hand_l", "hand_r", "arm_lower_l", "arm_lower_r",
          "ankle_l", "ankle_r", "leg_lower_l", "leg_lower_r")
AGENT = "tm_phoenix.png"
VERSION = 1


def clip_key(path):
    """Same as cs2_browser.clip_key (this script runs in its own Blender)."""
    if path.lower().endswith(".cast"):
        # BO2 and MW2 share clip names (pb_stand_alert): MW2 clips (cod_anim.MW2_FOLDER) get their own keys
        folder = os.path.basename(os.path.dirname(path)).lower()
        path = ("mw2:" if folder == "mw2_xanims" else "cast:") + os.path.basename(path).lower()
    return hashlib.md5(path.encode('utf-8')).hexdigest()[:16]


def save(path, data):
    with open(path + ".part", "w", encoding="utf-8") as fh:
        json.dump(data, fh, separators=(',', ':'))
    os.replace(path + ".part", path)


def main():
    # -- <index to write> [<index whose clips are done already> ...]
    args = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []
    out = args[0]
    done_elsewhere = set()
    for extra in args[1:]:
        try:
            with open(extra, encoding="utf-8") as fh:
                done_elsewhere |= set(json.load(fh).get("clips", {}))
        except (OSError, ValueError):
            pass
    limit = int(os.environ.get("CS2_INDEX_LIMIT", "0") or 0)
    progress = os.path.join(os.path.dirname(out), "blend_progress.txt")
    try:
        with open(out, encoding="utf-8") as fh:
            data = json.load(fh)
        if data.get("version") != VERSION:
            data = {}
    except (OSError, ValueError):
        data = {}
    data.setdefault("version", VERSION)
    data.setdefault("joints", list(JOINTS))
    clips = data.setdefault("clips", {})

    bpy.context.preferences.edit.undo_steps = 0
    mod = addon_utils.enable(os.path.basename(os.path.dirname(__file__)), default_set=True)
    A = mod.cs2_anim
    C = bpy.context
    for o in list(bpy.data.objects):
        bpy.data.objects.remove(o)
    C.window_manager.my_previews_enum = AGENT
    bpy.ops.am.import_asset()
    skel = next(o for o in C.scene.objects if o.type == 'ARMATURE')
    skel.animation_data_clear()
    corr = A.corrections(skel)
    to_cm = skel.matrix_world.to_3x3() * 100.0          # armature space -> cm

    try:
        vpk = A.open_game()[0]
    except Exception:  # noqa: BLE001 - only the Black Ops 2 clips then
        vpk = None
    entries = A.all_library_entries(vpk)
    todo = [e for e in entries if clip_key(e[0]) not in clips and clip_key(e[0]) not in done_elsewhere]
    if limit:
        todo = todo[:limit]
    start = time.time()
    for count, (path, display, category) in enumerate(todo):
        key = clip_key(path)
        try:
            cp = A.load_clip_pose(vpk, path)
            names = A.agent_name_map(cp.skel, skel)
            prints = []
            for f in (0, max(0, cp.frames - 1)):
                targets = A.pose_targets(cp, f, skel, corr, names)
                prints.append([[round(v, 1) for v in to_cm @ targets[j].translation] if j in targets else None
                               for j in JOINTS])
            clips[key] = {"s": prints[0], "e": prints[1], "a": bool(getattr(cp.clip, "additive", False)),
                          "f": int(cp.frames)}
        except Exception as exc:  # noqa: BLE001 - a broken clip must not stop the job
            clips[key] = {"bad": str(exc)[:80]}
        if count % 100 == 99:
            save(out, data)
        with open(progress, "w", encoding="utf-8") as fh:
            fh.write("%d %d %d %.0f\n" % (count + 1, len(todo), os.getpid(), time.time() - start))
    save(out, data)
    with open(progress, "w", encoding="utf-8") as fh:
        fh.write("%d %d 0 %.0f\n" % (len(todo), len(todo), time.time() - start))
    print("INDEX", len(clips), "clips, %.0f s" % (time.time() - start))
    sys.stdout.flush()


main()
os._exit(0)
