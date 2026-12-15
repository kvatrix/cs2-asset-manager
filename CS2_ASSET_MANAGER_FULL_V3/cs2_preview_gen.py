"""Renders the hover previews of the CS2 animation library (run by the add-on in a separate,
low-priority Blender: blender -b --factory-startup --python cs2_preview_gen.py -- <out dir>).

Per clip: up to MAX_FRAMES frames spread over the clip, SIZE x SIZE workbench renders of one
agent (with the clip's weapon when it animates one), saved as a JPEG sprite '<key>.<n>.jpg'
(COLS frames per row, first row on top) and a still '<key>.t.jpg'. Clips that already have
a sprite are skipped, so the job can be stopped and started again."""
import os
import sys
import time
import hashlib

import bpy
import addon_utils
import numpy as np
from mathutils import Matrix, Vector

SIZE = 128
COLS = 8
MAX_FRAMES = 32
PREVIEW_FPS = 10
AGENT = "tm_phoenix.png"
VERSION = "v1"


def clip_key(path):
    """Same as cs2_browser.clip_key (this script runs in its own Blender)."""
    if path.lower().endswith(".cast"):
        # BO2 and MW2 share clip names (pb_stand_alert): MW2 clips (cod_anim.MW2_FOLDER) get their own keys
        folder = os.path.basename(os.path.dirname(path)).lower()
        path = ("mw2:" if folder == "mw2_xanims" else "cast:") + os.path.basename(path).lower()
    return hashlib.md5(path.encode('utf-8')).hexdigest()[:16]


def existing(out_dir):
    """{key: frame count} of the sprites in out_dir."""
    done = {}
    for name in os.listdir(out_dir):
        parts = name.split('.')
        if len(parts) == 3 and parts[2] == 'jpg' and parts[1].isdigit():
            done[parts[0]] = int(parts[1])
    return done


def slim():
    """Drop what the flat grey renders never use: the glTF textures and first-person
    animations of every imported model (records 17.10: 2.1 GB -> 0.6 GB for ten weapons)."""
    for o in bpy.data.objects:
        if o.animation_data is not None:
            o.animation_data_clear()
    for a in list(bpy.data.actions):
        bpy.data.actions.remove(a)
    for i in list(bpy.data.images):
        bpy.data.images.remove(i)


def main():
    args = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []
    out_dir = args[0]
    limit = int(args[1]) if len(args) > 1 else 0
    only = args[2] if len(args) > 2 else ""
    os.makedirs(out_dir, exist_ok=True)
    tmp = os.path.join(out_dir, "_tmp")
    os.makedirs(tmp, exist_ok=True)
    progress = os.path.join(out_dir, "progress.txt")

    # every operator with undo (the glTF import) would keep a copy of the scene: 6 GB after
    # an hour (records 17.10)
    bpy.context.preferences.edit.undo_steps = 0
    mod = addon_utils.enable(os.path.basename(os.path.dirname(__file__)), default_set=True)
    A = mod.cs2_anim
    gd = A.gd
    C = bpy.context
    scene = C.scene
    for o in list(bpy.data.objects):
        bpy.data.objects.remove(o)
    C.window_manager.my_previews_enum = AGENT
    bpy.ops.am.import_asset()
    skel = next(o for o in scene.objects if o.type == 'ARMATURE')
    skel.animation_data_clear()              # the glTF's own action would override the pose
    slim()
    corr = A.corrections(skel)

    # look: flat grey agent with outlines on the browser's dark grey, a little from above
    scene.render.engine = 'BLENDER_WORKBENCH'
    scene.render.resolution_x = scene.render.resolution_y = SIZE
    scene.render.resolution_percentage = 100
    scene.render.film_transparent = False
    scene.render.use_compositing = False
    scene.render.use_sequencer = False
    scene.render.image_settings.file_format = 'PNG'
    scene.render.image_settings.color_mode = 'RGB'
    scene.view_settings.view_transform = 'Standard'
    sh = scene.display.shading
    sh.light = 'STUDIO'
    sh.color_type = 'SINGLE'
    sh.single_color = (0.72, 0.72, 0.72)
    sh.show_object_outline = True
    sh.object_outline_color = (0.05, 0.05, 0.05)
    sh.show_cavity = True
    sh.cavity_type = 'WORLD'
    if scene.world is None:
        scene.world = bpy.data.worlds.new("World")
    scene.world.color = (0.035, 0.035, 0.04)
    scene.display.render_aa = '8'
    cam = bpy.data.objects.new("PreviewCam", bpy.data.cameras.new("PreviewCam"))
    scene.collection.objects.link(cam)
    scene.camera = cam
    cam.data.type = 'ORTHO'
    cam.data.ortho_scale = 2.1
    view_dir = Vector((0.55, -1.0, 0.22)).normalized()          # agents face -Y
    cam.rotation_euler = (-view_dir).to_track_quat('-Z', 'Y').to_euler()

    vpk, _ = A.open_game()
    entries = A.all_library_entries(vpk)
    if only:
        entries = [e for e in entries if only in e[0]]
    done = existing(out_dir)
    todo = [e for e in entries if clip_key(e[0]) not in done]
    if limit:
        todo = todo[:limit]
    total = len(entries)
    weapons = {}                  # skeleton name -> (object, frame matrix) or None
    weapons_root = ""
    prefs_file = os.path.join(os.path.dirname(mod.__file__), "addon_prefs.json")
    if os.path.exists(prefs_file):
        import json
        with open(prefs_file, encoding="utf-8") as fh:
            weapons_root = json.load(fh).get("weapons_base_path", "")

    def weapon_for(cp):
        if 'wpn' not in cp.skel.index or 'hand_R' not in cp.skel.index:
            return None
        names = [s.skeleton.split('/')[-1].split('.')[0] for s in cp.clip.secondary]
        rel = cp.path[len(gd.ANIM_ROOT):]
        if rel.startswith('world/'):
            folder = '/'.join(rel.split('/')[1:3])
            by_folder = {v: k for k, v in reversed(list(gd.WEAPON_CLIP_FOLDERS.items()))}
            guess = by_folder.get(folder) or {'rifle/_default_rifle': 'ak47', 'pistol/_default_pistol': 'glock18',
                                             'grenade/_default_grenade': 'hegrenade'}.get(folder)
            if guess is None and folder.startswith('knife/'):
                guess = 'knife_default_t'
            if guess:
                names.append(guess)
        for name in names:
            if name in weapons:
                if weapons[name] is not None:
                    return name
                continue
            sub = {'galil': 'galilar'}.get(name, name)
            if name.startswith('knife'):
                sub = 'knife/' + name
            elif name in ('hegrenade', 'flashbang', 'smokegrenade', 'decoy', 'incendiary', 'molotov'):
                sub = 'grenade/' + name
            folder = os.path.join(weapons_root, sub)
            files = sorted(f for f in os.listdir(folder) if f.startswith('weapon_') and f.endswith('.gltf')
                           and '_mag' not in f) if os.path.isdir(folder) else []
            if not files:
                weapons[name] = None
                continue
            path = os.path.join(folder, files[0])
            before = set(bpy.data.objects)
            mod.import_gltf(path)
            slim()
            new = [o for o in bpy.data.objects if o not in before]
            arm = next((o for o in new if o.type == 'ARMATURE'), None)
            if arm is None:
                weapons[name] = None
                continue
            arm[A.MODEL_PATH_KEY] = path
            arm.parent = skel
            arm.parent_type = 'BONE'
            arm.parent_bone = 'hand_r'
            arm.matrix_parent_inverse = Matrix.Identity(4)
            weapons[name] = (arm, A.weapon_frame_matrix(arm, path), new)
            return name
        return None

    def show_weapon(active):
        for name, w in weapons.items():
            if w is None:
                continue
            for o in w[2]:
                o.hide_render = name != active

    tail = Matrix.Translation((0, -skel.data.bones['hand_r'].length, 0))
    inv_c = corr['hand_r'].inverted()
    start = time.time()
    for count, (path, display, category) in enumerate(todo):
        try:
            cp = A.load_clip_pose(vpk, path)
        except Exception as exc:  # noqa: BLE001 - a broken clip must not stop the job
            print("skip", path, exc)
            continue
        names = A.agent_name_map(cp.skel, skel)
        n = 1 if cp.frames <= 1 else max(2, min(MAX_FRAMES, int(round(cp.clip.duration * PREVIEW_FPS)) + 1))
        wname = weapon_for(cp)
        show_weapon(wname)
        order = A.depth_order(skel)          # bone references go stale when a weapon is imported
        rows = (n + COLS - 1) // COLS
        cols = min(n, COLS)
        sprite = np.empty((rows * SIZE, cols * SIZE, 4), dtype=np.float32)
        sprite[:] = (0.21, 0.21, 0.22, 1.0)
        key = clip_key(path)
        for i in range(n):
            f = 0.0 if n == 1 else i * (cp.frames - 1) / (n - 1)
            targets = A.pose_targets(cp, f, skel, corr, names)
            for bone, m in A.basis_from_pose(skel, targets, order).items():
                skel.pose.bones[bone].matrix_basis = m
            if wname:
                arm, frame, _objs = weapons[wname]
                g = cp.source('hand_R', f).inverted() @ A.weapon_model_frames(vpk, cp, wname, int(round(f)))['r']
                arm.matrix_basis = tail @ inv_c @ g @ frame.inverted()
            C.view_layer.update()
            se = skel.evaluated_get(C.evaluated_depsgraph_get())
            mid = skel.matrix_world @ ((se.pose.bones['pelvis'].matrix.translation + se.pose.bones['neck_0'].matrix.translation) * 0.5)
            target = Vector((mid.x, mid.y, 0.92))          # follows root motion and leaning, not height
            cam.location = target + view_dir * 6.0
            frame_png = os.path.join(tmp, "f.png")
            scene.render.filepath = frame_png
            bpy.ops.render.render(write_still=True)
            img = bpy.data.images.load(frame_png, check_existing=False)
            px = np.empty(SIZE * SIZE * 4, dtype=np.float32)
            img.pixels.foreach_get(px)
            bpy.data.images.remove(img)
            r, c = divmod(i, COLS)
            y0 = (rows - 1 - r) * SIZE          # pixel rows start at the bottom
            sprite[y0:y0 + SIZE, c * SIZE:(c + 1) * SIZE] = px.reshape(SIZE, SIZE, 4)
        out = bpy.data.images.new(".cs2_sprite", cols * SIZE, rows * SIZE, alpha=False)
        out.pixels.foreach_set(sprite.ravel())
        out.file_format = 'JPEG'
        part = os.path.join(tmp, key + ".jpg")
        out.save(filepath=part, quality=82)
        bpy.data.images.remove(out)
        ti = int(n * 0.4)
        r, c = divmod(ti, COLS)
        y0 = (rows - 1 - r) * SIZE
        thumb = bpy.data.images.new(".cs2_thumb", SIZE, SIZE, alpha=False)
        thumb.pixels.foreach_set(np.ascontiguousarray(sprite[y0:y0 + SIZE, c * SIZE:(c + 1) * SIZE]).ravel())
        thumb.file_format = 'JPEG'
        tpart = os.path.join(tmp, key + ".t.jpg")
        thumb.save(filepath=tpart, quality=85)
        bpy.data.images.remove(thumb)
        os.replace(tpart, os.path.join(out_dir, key + ".t.jpg"))
        os.replace(part, os.path.join(out_dir, "%s.%d.jpg" % (key, n)))     # last: marks the clip done
        with open(progress, "w", encoding="utf-8") as fh:
            fh.write("%d %d %d %.0f\n" % (len(done) + count + 1, total, os.getpid(), time.time() - start))
        print("done %d/%d %s (%d frames, weapon %s)" % (count + 1, len(todo), display, n, wname))
        if count % 50 == 49:
            bpy.data.orphans_purge(do_recursive=True)
        sys.stdout.flush()
    with open(progress, "w", encoding="utf-8") as fh:
        fh.write("%d %d 0 %.0f\n" % (len(existing(out_dir)), total, time.time() - start))


main()
