"""Blender 5.0: -b --factory-startup --disable-autoexec -P legacy_preview.py -- jobs.json

Each job is [absolute game-agent glTF path, absolute output PNG path].
"""
import json
import math
import sys
import time
from pathlib import Path

import bpy
from mathutils import Vector


def studio():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    scene = bpy.context.scene
    render = scene.render
    render.engine = 'CYCLES'
    render.resolution_x = render.resolution_y = 256
    render.resolution_percentage = 100
    render.image_settings.file_format = 'PNG'
    render.image_settings.color_mode = 'RGB'
    render.image_settings.color_depth = '8'
    scene.view_settings.view_transform = 'Standard'
    scene.cycles.device = 'CPU'
    scene.cycles.samples = 12
    scene.cycles.max_bounces = 0
    scene.cycles.use_adaptive_sampling = False
    scene.cycles.use_light_tree = False
    scene.cycles.filter_width = 1
    scene.cycles.use_denoising = True
    scene.cycles.denoising_prefilter = 'NONE'
    scene.cycles.denoising_input_passes = 'RGB_ALBEDO_NORMAL'

    scene.world = bpy.data.worlds.new("Studio")
    scene.world.node_tree.nodes['Background'].inputs['Color'].default_value = (.86, .85, .86, 1)

    camera = bpy.data.objects.new("Portrait", bpy.data.cameras.new("Portrait"))
    scene.collection.objects.link(camera)
    scene.camera = camera
    camera.data.type = 'ORTHO'
    camera.rotation_euler = (math.pi / 2, 0, 0)  # Normalized agents face -Y.

    for location, power, color in (
        ((1.2, -1.7, 2.95), 75, (1, .95, .9)),
        ((-1, -.8, 1.95), 20, (.85, .92, 1)),
        ((-.9, .8, 2.4), 45, (1, .96, .91)),
        ((.9, .8, 2.4), 34, (.88, .95, 1)),
    ):
        light = bpy.data.lights.new("Softbox", 'AREA')
        light.energy = power
        light.size = 1.5
        light.color = color
        obj = bpy.data.objects.new(light.name, light)
        obj.location = location
        obj.rotation_euler = (Vector((0, 0, 1.76)) - obj.location).to_track_quat('-Z', 'Y').to_euler()
        scene.collection.objects.link(obj)
    return scene


def add_irises(tree, base, armature):
    """The game projects irises at the front of the eyes; glTF only has the whites."""
    nodes, links = tree.nodes, tree.links
    position = nodes.new('ShaderNodeNewGeometry').outputs['Position']
    nearest = nodes.new('ShaderNodeMath')
    nearest.operation = 'MINIMUM'
    for index, name in enumerate(('eyeball_l', 'eyeball_r')):
        bone = armature.data.bones.get(name)
        if bone is None:
            return
        eye = armature.matrix_world @ bone.head_local
        distance = nodes.new('ShaderNodeVectorMath')
        distance.operation = 'DISTANCE'
        links.new(position, distance.inputs[0])
        distance.inputs[1].default_value = eye + Vector((0, -.01524, 0))
        links.new(distance.outputs['Value'], nearest.inputs[index])

    radius = nodes.new('ShaderNodeMath')
    radius.operation = 'DIVIDE'
    radius.inputs[1].default_value = .0065
    links.new(nearest.outputs[0], radius.inputs[0])
    iris = nodes.new('ShaderNodeValToRGB')
    links.new(radius.outputs[0], iris.inputs[0])
    ramp = iris.color_ramp
    ramp.elements[0].color = (.003, .002, .002, 1)
    ramp.elements[1].color = (.007, .005, .004, 0)
    ramp.elements.new(.42).color = (.006, .004, .003, 1)
    ramp.elements.new(.58).color = (.085, .037, .016, 1)
    ramp.elements.new(.88).color = (.012, .008, .005, 1)
    mix = nodes.new('ShaderNodeMixRGB')
    links.new(base.links[0].from_socket, mix.inputs[1])
    links.new(iris.outputs['Color'], mix.inputs[2])
    links.new(iris.outputs['Alpha'], mix.inputs[0])
    links.new(mix.outputs[0], base)


def prepare_material(material, armature):
    tree = material.node_tree
    textures = material.get('vmat', {}).get('TextureParams', {})
    for node in list(tree.nodes):
        # Source vertex colors are masks, not diffuse color or opacity.
        if node.label == 'Mix Vertex Color':
            node.inputs['Factor'].default_value = 0
        elif node.label == 'Mix Vertex Alpha':
            for link in list(node.inputs[1].links):
                tree.links.remove(link)
            node.inputs[1].default_value = 1
        elif node.type == 'BSDF_PRINCIPLED':
            # Some exported ORM maps contain zero in place of constant roughness.
            rough = node.inputs['Roughness']
            if rough.is_linked:
                floor = tree.nodes.new('ShaderNodeMath')
                floor.operation = 'MAXIMUM'
                floor.inputs[1].default_value = .5
                tree.links.new(rough.links[0].from_socket, floor.inputs[0])
                tree.links.new(floor.outputs[0], rough)
            base = node.inputs['Base Color']
            if base.is_linked and 'g_tEyeAlbedo1' in textures:
                add_irises(tree, base, armature)


def portrait(scene, source, output):
    result = bpy.ops.import_scene.gltf(filepath=str(source), bone_heuristic='TEMPERANCE',
                                       import_pack_images=False, disable_bone_shape=True)
    if 'FINISHED' not in result:
        raise RuntimeError(f"Cannot import {source}")
    bpy.context.view_layer.update()
    armature = next(obj for obj in scene.objects if obj.type == 'ARMATURE')
    head = armature.matrix_world @ armature.data.bones['head_0'].head_local
    heights = {obj: max((obj.matrix_world @ Vector(p)).z for p in obj.bound_box)
               for obj in scene.objects if obj.type == 'MESH'}
    # Keep a common eye line, zooming out for tall helmets and headgear.
    scale = max(.606, (max(heights.values()) - head.z) / .36)
    scene.camera.data.ortho_scale = scale
    scene.camera.location = (head.x, -4, head.z - .035 * scale)
    for obj, top in heights.items():
        obj.hide_render = top < scene.camera.location.z - scale / 2
    for mat in {m for obj in heights if not obj.hide_render for m in obj.data.materials if m}:
        prepare_material(mat, armature)
    output.parent.mkdir(parents=True, exist_ok=True)
    scene.render.filepath = str(output)
    if 'FINISHED' not in bpy.ops.render.render(write_still=True):
        raise RuntimeError(f"Cannot render {output}")


def render_all(jobs):
    scene = studio()
    fixed = set(bpy.data.objects)
    errors = 0
    for source, output in jobs:
        start = time.perf_counter()
        try:
            portrait(scene, Path(source), Path(output))
        except Exception as exc:
            errors += 1
            print(f"Preview failed: {source}: {exc}", file=sys.stderr, flush=True)
        else:
            print(f"Preview: {Path(output).name} {time.perf_counter() - start:.2f}s", flush=True)
        finally:
            bpy.data.batch_remove(ids=set(bpy.data.objects) - fixed)
            bpy.data.orphans_purge(do_recursive=True)
    if errors:
        raise SystemExit(1)


if __name__ == '__main__':
    render_all(json.loads(Path(sys.argv[sys.argv.index('--') + 1]).read_bytes()))
