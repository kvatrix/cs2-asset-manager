"""Offline Cycles thumbnails for the local Viewmodel sleeve picker.

blender --factory-startup --background --disable-autoexec --python-exit-code 1
        --python cs2_sleeve_preview_gen.py [-- NONE sleeve_ctm_fbi ...]
"""
import json
from math import radians
from pathlib import Path
import sys

import bpy
from mathutils import Matrix, Vector


ADDON = Path(__file__).resolve().parent
OUTPUT = ADDON / 'previews' / 'sleeves'


def sources():
    # Mirror cs2_viewmodel._sleeves_path and _sleeves without registering the add-on.
    prefs = json.loads((ADDON / 'addon_prefs.json').read_text(encoding='utf-8-sig'))
    arms = Path(prefs['gloves_base_path'])
    models = {'NONE': arms / 'bare_arms' / 'v_bare_arms.gltf'}
    for root in (arms, arms.parent / '1 view' / 'Arms', arms.parent.parent / '1 view' / 'Arms'):
        if any((root / side / 'Sleeves').is_dir() for side in ('CT', 'T')):
            for side in ('CT', 'T'):
                for path in sorted((root / side / 'Sleeves').glob('*/*.gltf')):
                    models[path.stem] = path
            break
    if len(models) == 1:
        raise FileNotFoundError(f"No local sleeves found for {arms}")
    return models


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


def arrange(scene, path):
    result = bpy.ops.import_scene.gltf(filepath=str(path), bone_heuristic='BLENDER',
                                       disable_bone_shape=True)
    if 'FINISHED' not in result:
        raise RuntimeError(f"Could not import {path}")
    mesh, = [o for o in bpy.context.selected_objects if o.type == 'MESH']
    # Use the bind mesh, including for bare arms which import with an active clip.
    mesh.parent = None
    mesh.modifiers.clear()
    other = mesh.copy()
    scene.collection.objects.link(other)
    bare = path.stem == 'v_bare_arms'
    halves = []
    top_roll = 205 if path.stem == 'sleeve_ctm_fbi' else 150
    for obj, side, roll in [(mesh, 1, top_roll), (other, -1, 127)]:
        # Split on bind-space Z as in _hand_controls. Masks preserve normals,
        # UVs and the additional SWAT equipment material.
        verts = [v for v in obj.data.vertices if v.co.z * side > 0]
        group = obj.vertex_groups.new(name='Preview')
        group.add([v.index for v in verts], 1., 'REPLACE')
        mask = obj.modifiers.new('Preview', 'MASK')
        mask.vertex_group = group.name
        # Align the elbow-to-wrist axis horizontally, then turn the cuff
        # towards the camera. The two rolls reveal opposite sides of the cloth.
        along = Vector((0, 7.02, side * 7.53)).normalized()
        across = Vector((1, 0, 0))
        basis = Matrix((along, across, along.cross(across)))
        tilt = Matrix.Rotation(radians(-23 if bare else -30), 3, 'Y')
        rotation = tilt @ Matrix.Rotation(radians(roll), 3, 'X') @ basis
        points = [rotation @ v.co for v in verts]
        low, high = bounds(points)
        halves.append((obj, rotation, points, (low + high) / 2, high - low))

    width = sum(size.y for *_, size in halves) / 2
    diagonal = Matrix.Rotation(radians(44), 3, 'Z')
    framed = []
    for sign, (obj, rotation, points, center, size) in zip((1, -1), halves):
        offset = Vector((-.025 * size.x, .52 * width, -.15 * width)) * sign
        obj.matrix_world = (Matrix.Scale(.0254, 4) @ diagonal.to_4x4()
                            @ Matrix.Translation(offset - center) @ rotation.to_4x4())
        framed.extend(diagonal @ (p - center + offset) * .0254 for p in points)
    low, high = bounds(framed)
    scene.camera.location = (low + high) / 2 + Vector((0, 0, 2))
    scene.camera.data.ortho_scale = max((high - low)[:2]) * 1.10


def main():
    if not bpy.app.background or bpy.data.filepath or '--factory-startup' not in sys.argv:
        raise RuntimeError("Run in a separate factory-startup background Blender without a scene")
    sys.dont_write_bytecode = True
    models = sources()
    args = sys.argv[sys.argv.index('--') + 1:] if '--' in sys.argv else []
    selected = {key: models[key] for key in args} if args else models
    scene = studio()
    OUTPUT.mkdir(parents=True, exist_ok=True)
    for key, path in selected.items():
        before = set(bpy.data.objects)
        arrange(scene, path)
        scene.render.filepath = str(OUTPUT / f'{key}.png')
        if 'FINISHED' not in bpy.ops.render.render(write_still=True):
            raise RuntimeError(f"Could not render {key}")
        bpy.data.batch_remove(ids=set(bpy.data.objects) - before)
        bpy.data.orphans_purge(do_recursive=True)
        print(f"Rendered {key}: {path}", flush=True)


if __name__ == '__main__':
    main()
