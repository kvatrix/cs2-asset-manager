"""Offline thumbnail builder. Run in a factory-startup background Blender only."""
from math import radians
from pathlib import Path
import sys

import addon_utils
import bmesh
import bpy
from mathutils import Matrix, Vector


def studio():
    scene = bpy.context.scene
    bpy.ops.object.select_all(action='SELECT')
    bpy.ops.object.delete()
    bpy.ops.object.camera_add()
    camera = scene.camera = bpy.context.object
    camera.data.type = 'ORTHO'
    camera.data.clip_start = 0.001
    scene.render.engine = 'CYCLES'
    scene.cycles.samples = 8
    scene.cycles.max_bounces = 3
    scene.cycles.use_denoising = True
    scene.render.resolution_x = scene.render.resolution_y = 320
    scene.render.resolution_percentage = 100
    scene.render.film_transparent = True
    scene.render.image_settings.file_format = 'PNG'
    scene.render.image_settings.color_mode = 'RGBA'
    scene.render.image_settings.color_depth = '8'
    scene.view_settings.view_transform = 'AgX'
    scene.view_settings.look = 'AgX - Medium High Contrast'
    bg = scene.world.node_tree.nodes.get('Background')
    bg.inputs[0].default_value = (.86, .9, 1., 1.)
    bg.inputs[1].default_value = .82
    return scene, camera


def frame(scene, camera, mesh, indices):
    # Frame the glove materials in icon_pose, excluding the long forearms.
    bm = bmesh.new()
    bm.from_mesh(mesh.data)
    bmesh.ops.delete(bm, geom=[f for f in bm.faces if f.material_index not in indices], context='FACES')
    bm.to_mesh(mesh.data)
    bm.free()
    mesh.data.update()
    scene.frame_set(1)
    ev = mesh.evaluated_get(bpy.context.evaluated_depsgraph_get())
    rot = Vector((1, -.15, .12)).to_track_quat('Z', 'Y').to_matrix() @ Matrix.Rotation(radians(-38), 3, 'Z')
    verts = [rot.transposed() @ (ev.matrix_world @ v.co) for v in ev.data.vertices]
    low, high = (Vector([op(c) for c in zip(*verts)]) for op in (min, max))
    center = rot @ ((low + high) * .5)
    camera.matrix_world = Matrix.Translation(center + rot @ Vector((0, 0, 1))) @ rot.to_4x4()
    camera.data.ortho_scale = max((high - low)[:2]) * 1.10
    lights = []
    for pos, power in [((-.4, .45, .55), 12), ((.42, .16, -.25), 7)]:
        bpy.ops.object.light_add(type='AREA', location=center + rot @ Vector(pos))
        light = bpy.context.object
        light.data.energy = power
        light.data.shape = 'DISK'
        light.data.size = .48
        light.rotation_euler = (center - light.location).to_track_quat('-Z', 'Y').to_euler()
        lights.append(light)
    return lights


def main():
    if not bpy.app.background or bpy.data.filepath:
        raise RuntimeError("Use --background --factory-startup without a scene")
    addon = addon_utils.enable(Path(__file__).parent.name, default_set=True)
    gloves = addon.cs2_viewmodel.gloves
    args = sys.argv[sys.argv.index('--') + 1:] if '--' in sys.argv else []
    scene, camera = studio()
    with bpy.data.libraries.load(gloves._library()) as (src, _):
        names = sorted(src.materials)
    for family in [*gloves._FAMILIES, *gloves._HARD_KNUCKLE, *gloves._PLAIN]:
        if args and args[0] != family:
            continue
        before = set(bpy.data.objects)
        folder = 'glove_hardknuckle' if family in gloves._HARD_KNUCKLE else family
        path = addon.cs2_viewmodel._arms_path() / folder / f'v_{family}.gltf'
        addon.import_gltf(str(path), bone_heuristic='BLENDER')
        arm = next(o for o in bpy.context.selected_objects if o.type == 'ARMATURE')
        ad = arm.animation_data
        pose = ad.nla_tracks['icon_pose'].strips[0]
        ad.action = pose.action
        ad.action_slot = pose.action_slot
        mesh = next(o for o in arm.children if o.type == 'MESH')
        indices = gloves._indices(mesh, family)
        if family in gloves._PLAIN:
            indices = [i for i, slot in enumerate(mesh.material_slots)
                       if family == 'bare_arms' or slot.name.startswith(family)]
        if not indices:
            raise RuntimeError(f"No glove slots for {family}")
        frame(scene, camera, mesh, indices)
        finishes = [n for n in names if gloves._compatible(family, n)] if family in gloves._FAMILIES else []
        for name in ['', *finishes]:
            if len(args) > 1 and name != args[1]:
                continue
            if name:
                gloves.apply(mesh, family, name)
            output = gloves.preview_path(family, name)
            output.parent.mkdir(exist_ok=True, parents=True)
            scene.render.filepath = str(output)
            bpy.ops.render.render(write_still=True)
        bpy.data.batch_remove(ids=set(bpy.data.objects) - before)
        bpy.data.orphans_purge(do_recursive=True)


if __name__ == '__main__':
    main()
