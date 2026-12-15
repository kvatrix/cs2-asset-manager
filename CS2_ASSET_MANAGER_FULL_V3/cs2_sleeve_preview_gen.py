"""Offline Cycles thumbnails for the Viewmodel sleeve picker.

blender --factory-startup --background --disable-autoexec --python-exit-code 1
        --python cs2_sleeve_preview_gen.py -- --assets D:/3d_cs2 [NONE sleeve_ctm_fbi ...]
"""
import argparse
from math import radians
from pathlib import Path
import sys

import addon_utils
import bpy
from mathutils import Matrix, Vector


ADDON = Path(__file__).resolve().parent
OUTPUT = ADDON / 'previews' / 'sleeves'


def studio():
    bpy.ops.object.select_all(action='SELECT')
    bpy.ops.object.delete()
    scene = bpy.context.scene
    bpy.ops.object.camera_add(location=(0, 0, 2))
    scene.camera = bpy.context.object
    scene.camera.data.type = 'ORTHO'
    scene.render.engine = 'CYCLES'
    scene.cycles.samples = 32
    scene.cycles.max_bounces = 3
    scene.cycles.use_denoising = True
    scene.cycles.filter_width = 1.15
    scene.render.resolution_x = scene.render.resolution_y = 320
    scene.render.resolution_percentage = 100
    scene.render.film_transparent = True
    scene.render.image_settings.file_format = 'PNG'
    scene.render.image_settings.color_mode = 'RGBA'
    scene.render.image_settings.color_depth = '8'
    scene.view_settings.view_transform = 'AgX'
    scene.view_settings.look = 'AgX - Medium High Contrast'
    bg = scene.world.node_tree.nodes['Background']
    bg.inputs['Color'].default_value = (.86, .9, 1., 1.)
    bg.inputs['Strength'].default_value = .4
    for pos, power, size in [((-.56, .54, .5), 18, .50),
                             ((.48, -.35, .36), 4, .42),
                             ((.34, .42, -.34), 10, .36)]:
        bpy.ops.object.light_add(type='AREA', location=pos)
        light = bpy.context.object
        light.data.energy = power
        light.data.shape = 'DISK'
        light.data.size = size
        light.rotation_euler = (-light.location).to_track_quat('-Z', 'Y').to_euler()
    return scene


def bounds(points):
    axes = list(zip(*points))
    return (Vector([min(a) for a in axes]), Vector([max(a) for a in axes]))


def arrange(scene, addon, key, path):
    result = addon.import_gltf(str(path), bone_heuristic='BLENDER')
    if 'FINISHED' not in result:
        raise RuntimeError(f"Could not import {path}")
    mesh, = [o for o in bpy.context.selected_objects if o.type == 'MESH']
    addon.cs2_viewmodel.sleeves.apply_material(mesh, path, key)
    modern = mesh.get('cs2_game_limb')
    # Use the bind mesh, including for bare arms which import with an active clip.
    mesh.parent = None
    mesh.modifiers.clear()
    other = mesh.copy()
    scene.collection.objects.link(other)
    bare = path.stem == 'v_bare_arms'
    halves = []
    rolls = (205 if key.startswith('sleeve_ctm_fbi') else 150, 127)
    tilt = -23 if bare else -30
    if '_watch_' in key or key.startswith('sleeve_tm_phoenix'):
        rolls, tilt = (240, 340), -14
    elif key.startswith(('sleeve_tm_leet_', 'sleeve_tm_jungle_raider_')) and not key.endswith(('variantc', 'variante')):
        rolls, tilt = (240, 90), -14
    unit = 1 if modern else .0254
    for obj, side, roll in zip((mesh, other), (1, -1), rolls):
        # Split as in _hand_controls. Masks preserve normals,
        # UVs and the additional SWAT equipment material.
        verts = [v for v in obj.data.vertices if v.co[0 if modern else 2] * side > 0]
        if not verts:
            obj.hide_render = True  # Jungle arm pad is left-only.
            continue
        group = obj.vertex_groups.new(name='Preview')
        group.add([v.index for v in verts], 1., 'REPLACE')
        mask = obj.modifiers.new('Preview', 'MASK')
        mask.vertex_group = group.name
        # Align the elbow-to-wrist axis horizontally, then turn the cuff
        # towards the camera. The two rolls reveal opposite sides of the cloth.
        if modern:
            along = Vector((side * .159, -.083, -.217)).normalized()
            across = Vector((0, -1, 0))
            across = (across - along * along.dot(across)).normalized()
        else:
            along = Vector((0, 7.02, side * 7.53)).normalized()
            across = Vector((1, 0, 0))
        basis = Matrix((along, across, along.cross(across)))
        rotation = Matrix.Rotation(radians(tilt), 3, 'Y') @ Matrix.Rotation(radians(roll), 3, 'X') @ basis
        points = [rotation @ v.co for v in verts]
        low, high = bounds(points)
        halves.append((obj, rotation, points, (low + high) / 2, high - low))

    width = sum(size.y for *_, size in halves) / len(halves)
    diagonal = Matrix.Rotation(radians(44), 3, 'Z')
    framed = []
    for sign, (obj, rotation, points, center, size) in zip((1, -1), halves):
        offset = Vector((-.025 * size.x, .52 * width, -.15 * width)) * sign if len(halves) > 1 else Vector()
        obj.matrix_world = (Matrix.Scale(unit, 4) @ diagonal.to_4x4()
                            @ Matrix.Translation(offset - center) @ rotation.to_4x4())
        framed.extend(diagonal @ (p - center + offset) * unit for p in points)
    low, high = bounds(framed)
    scene.camera.location = (low + high) / 2 + Vector((0, 0, 2))
    scene.camera.data.ortho_scale = max((high - low)[:2]) * 1.10


def main():
    if not bpy.app.background or bpy.data.filepath or '--factory-startup' not in sys.argv:
        raise RuntimeError("Run in a separate factory-startup background Blender without a scene")
    sys.dont_write_bytecode = True
    parser = argparse.ArgumentParser()
    parser.add_argument('--assets', type=Path)
    parser.add_argument('--cache', type=Path)
    parser.add_argument('--output', type=Path, default=OUTPUT)
    parser.add_argument('keys', nargs='*')
    args = parser.parse_args(sys.argv[sys.argv.index('--') + 1:] if '--' in sys.argv else [])
    sys.path.insert(0, str(ADDON.parent))
    addon = addon_utils.enable(ADDON.name, default_set=True)
    prefs = addon.get_addon_preferences()
    if args.assets:
        prefs.gloves_base_path = str(args.assets / 'no anims' / 'arms')
        prefs.agent_base_path = str(args.assets / 'no anims' / 'characters no anim' / 'characters' / 'models')
    if args.cache:
        prefs.game_cache = str(args.cache.resolve())
    prefs.asset_source = 'AUTO'
    vm = addon.cs2_viewmodel
    vm.refresh_sleeves()
    selected = args.keys or [k for k, _, _ in vm._sleeve_items]
    scene = studio()
    args.output.mkdir(parents=True, exist_ok=True)
    for key in selected:
        path = vm._sleeve_path(key) if key != 'NONE' else addon.game_assets.bare_arms()
        before = set(bpy.data.objects)
        arrange(scene, addon, key, path)
        scene.render.filepath = str(args.output.resolve() / f'{key}.png')
        if 'FINISHED' not in bpy.ops.render.render(write_still=True):
            raise RuntimeError(f"Could not render {key}")
        bpy.data.batch_remove(ids=set(bpy.data.objects) - before)
        bpy.data.orphans_purge(do_recursive=True)
        print(f"Rendered {key}: {path}", flush=True)


if __name__ == '__main__':
    main()
