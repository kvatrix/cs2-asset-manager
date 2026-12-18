"""Editable surface projections. Store the hit in undeformed mesh space so the
print follows the existing rig, including moving parts, without extra objects."""
from math import cos, radians, sin
import uuid

import bpy
import numpy as np
from bpy.app.handlers import persistent
from bpy.props import (BoolProperty, CollectionProperty, FloatProperty, FloatVectorProperty,
                       IntProperty, PointerProperty, StringProperty)
from bpy_extras import view3d_utils
from mathutils import Matrix, Vector, geometry
from mathutils.bvhtree import BVHTree

from . import cs2_skins as skins


ORIGINAL = 'cs2_under_stickers'
_DECAL_VALUES = ('name', 'key', 'center', 'normal', 'up', 'left', 'width', 'x', 'y',
                 'scale', 'angle', 'opacity', 'wear', 'roughness', 'metal', 'holo', 'depth')
_DECAL_IMAGES = ('image', 'spectrum', 'mask', 'scratches')
# Local glTF keeps Source model units and axes on the mesh; the Game
# exporter puts the same bind coordinates directly in Blender's metres.
_LOCAL_TO_GAME = Matrix(((0, 0, .0254), (-.0254, 0, 0), (0, -.0254, 0)))
_clipboard = None


def icon(key):
    path = skins.texture_file(f'panorama/images/econ/stickers/{key}_png.vtex')
    return path or skins.texture_file(skins._material_params(f'stickers/{key}.vmat')['textures']['g_tSticker0'])


def selected(owner):
    i = owner.cs2_sticker_index
    return owner.cs2_decals[i] if 0 <= i < len(owner.cs2_decals) else None


def _update(item, context):
    if not item.uid:
        return
    for ob in skins.export_meshes(item.id_data):
        for slot in ob.material_slots:
            mat = slot.material
            if mat and mat.get(ORIGINAL):
                _settings(mat.node_tree.nodes, item)


class CS2Decal(bpy.types.PropertyGroup):
    uid: StringProperty()
    key: StringProperty()
    image: PointerProperty(type=bpy.types.Image)
    spectrum: PointerProperty(type=bpy.types.Image)
    mask: PointerProperty(type=bpy.types.Image)
    scratches: PointerProperty(type=bpy.types.Image)
    center: FloatVectorProperty(size=3)
    normal: FloatVectorProperty(size=3)
    up: FloatVectorProperty(size=3)
    left: BoolProperty()
    width: FloatProperty()
    x: FloatProperty(name="Offset X", soft_min=-3, soft_max=3, update=_update)
    y: FloatProperty(name="Offset Y", soft_min=-3, soft_max=3, update=_update)
    scale: FloatProperty(name="Scale", default=1, min=.01, soft_max=4, update=_update)
    angle: FloatProperty(name="Rotation", subtype='ANGLE', update=_update)
    opacity: FloatProperty(name="Opacity", default=1, min=0, max=1, update=_update)
    wear: FloatProperty(name="Wear", min=0, max=1, precision=3, update=_update,
                        description="Scrape the sticker from intact (0) to fully removed (1)")
    roughness: FloatProperty(name="Roughness", default=.4, min=0, max=1, update=_update)
    metal: FloatProperty(name="Metallic", min=0, max=1, update=_update)
    holo: FloatProperty(name="Holo", default=.85, min=0, max=1, update=_update)
    depth: FloatProperty(name="Depth", default=.22, min=.001, soft_max=1, update=_update,
                         description="Projection depth as a fraction of the original sticker width")


def _settings(nodes, item):
    prefix = item.uid
    mapping = nodes.get(prefix + ' UV')
    if not mapping or not item.image:
        return
    w, h = item.image.size
    ratio = max(w, h, 1)
    sx, sy = ratio / max(w, 1) / item.scale, ratio / max(h, 1) / item.scale
    # Inverse of the desired transform, with rotation about the image center.
    mapping.inputs['Location'].default_value = (-item.x, -item.y, 0)
    uv = nodes[prefix + ' Rotate']
    uv.inputs['Rotation'].default_value[2] = -item.angle
    nodes[prefix + ' Scale'].inputs[1].default_value = (sx, sy, 1)
    nodes[prefix + ' Depth'].inputs[1].default_value = item.depth
    nodes[prefix + ' Opacity'].inputs[1].default_value = item.opacity
    nodes[prefix + ' Wear'].inputs[1].default_value = item.wear
    if prefix + ' Holo' in nodes:
        nodes[prefix + ' Holo'].inputs[1].default_value = item.holo
    bsdf = nodes[prefix + ' Ink']
    bsdf.inputs['Roughness'].default_value = item.roughness
    bsdf.inputs['Metallic'].default_value = item.metal


def _wear_mask(g, pattern, wear, prefix, x, y):
    # A finite transition on either side of the threshold keeps the first
    # scrapes subtle and guarantees full coverage at 0 and none at 1.
    softness = .12
    threshold = g.math('MULTIPLY_ADD', 1 + softness, wear, loc=(x, y-180))
    threshold.node.inputs[2].default_value = -softness
    threshold.node.name = prefix + ' Wear'
    difference = g.math('SUBTRACT', pattern, threshold, loc=(x+180, y))
    fade = g.node('ShaderNodeMapRange', (x+360, y), interpolation_type='SMOOTHSTEP')
    fade.inputs['From Max'].default_value = softness
    g.link(difference, fade.inputs['Value'])
    return fade.outputs['Result']


def _scratch_pattern(g, color, loc):
    # CS2's scratches are packed in R; RGB-to-value conversion shrinks
    # the usable range of the default texture from 0–1 to roughly 0–.21.
    channel = g.node('ShaderNodeSeparateColor', loc)
    g.link(color, channel.inputs['Color'])
    return channel.outputs['Red']


def _noise_pattern(g, fac, loc):
    pattern = g.math('MULTIPLY_ADD', fac, 1/.6, clamp=True, loc=loc)
    pattern.node.inputs[2].default_value = -.2/.6
    return pattern


def _upgrade_wear(mat):
    """Replace only the old wear branch on material wrappers saved in .blend files."""
    g = skins.Graph(mat.node_tree)
    for node in list(g.nt.nodes):
        if not (node.type == 'MATH' and node.operation == 'GREATER_THAN'
                and node.name.startswith('cs2_decal_') and node.name.endswith(' Wear')
                and node.inputs[0].is_linked):
            continue
        prefix = node.name[:-len(' Wear')]
        ramp = node.inputs[0].links[0].from_node
        if ramp.type != 'MATH' or ramp.operation != 'MULTIPLY_ADD' or not ramp.inputs[0].is_linked:
            continue
        source = ramp.inputs[0].links[0].from_socket
        targets = [link.to_socket for link in node.outputs[0].links]
        wear = node.inputs[1].default_value
        x, y = node.location
        g.nt.nodes.remove(node)
        if not ramp.outputs[0].is_linked:
            g.nt.nodes.remove(ramp)
        if source.node == g.nt.nodes.get(prefix + ' Scratches'):
            pattern = _scratch_pattern(g, source, (x-180, y))
        else:
            pattern = _noise_pattern(g, source, (x-180, y))
        worn = _wear_mask(g, pattern, wear, prefix, x, y)
        for target in targets:
            g.link(worn, target)


def _layer(g, shader, item, row):
    p = item.uid
    x, y = shader.node.location.x + 260, -600 * (row + 1)
    attr = g.node('ShaderNodeAttribute', (x, y), attribute_name=p)
    move = g.node('ShaderNodeMapping', (x+220, y), name=p+' UV')
    turn = g.node('ShaderNodeMapping', (x+440, y), name=p+' Rotate')
    scale = g.node('ShaderNodeVectorMath', (x+660, y), operation='MULTIPLY', name=p+' Scale')
    center = g.node('ShaderNodeVectorMath', (x+860, y), operation='ADD')
    center.inputs[1].default_value = (.5, .5, 0)
    vector = attr.outputs['Vector']
    for node in (move, turn, scale, center):
        g.link(vector, node.inputs[0])
        vector = node.outputs[0]
    tex = g.image(item.image, vector, p+' Image', (x+1060, y))
    tex.label, tex.extension = item.name, 'CLIP'
    split = g.node('ShaderNodeSeparateXYZ', (x+220, y-420))
    g.link(attr.outputs['Vector'], split.inputs[0])
    depth = g.math('ABSOLUTE', split.outputs['Z'], loc=(x+440, y-420))
    mask = g.math('LESS_THAN', depth, item.depth, loc=(x+660, y-420))
    mask.node.name = p+' Depth'
    if item.scratches:
        scratch = g.image(item.scratches, vector, p+' Scratches', (x+1060, y-360))
        pattern = _scratch_pattern(g, scratch.outputs['Color'], (x+1320, y-450))
    else:
        noise = g.node('ShaderNodeTexNoise', (x+1060, y-360))
        noise.inputs['Scale'].default_value = 95
        g.link(vector, noise.inputs['Vector'])
        pattern = _noise_pattern(g, noise.outputs['Fac'], (x+1320, y-450))
    worn = _wear_mask(g, pattern, item.wear, p, x+1500, y-450)
    coverage = tex.outputs['Alpha']
    if item.key:
        # CS2 encodes wear in the coverage channel, including a low-valued
        # background on signatures. Preserve a soft edge without tinting it.
        coverage = g.math('MULTIPLY_ADD', coverage, 8, clamp=True, loc=(x+1300, y+20))
        coverage.node.inputs[2].default_value = -1.35
    alpha = g.math('MULTIPLY', coverage, mask, loc=(x+1320, y-170))
    alpha = g.math('MULTIPLY', alpha, worn, loc=(x+1500, y-200))
    alpha = g.math('MULTIPLY', alpha, item.opacity, loc=(x+1680, y-200))
    alpha.node.name = p+' Opacity'
    ink = g.node('ShaderNodeBsdfPrincipled', (x+1880, y), name=p+' Ink', label=item.name)
    color = tex.outputs['Color']
    if item.spectrum and item.mask:
        # Approximate the game's view-dependent foil with its mask and spectrum.
        mask_tex = g.image(item.mask, vector, p+' Mask', (x+700, y+560))
        channels = g.node('ShaderNodeSeparateXYZ', (x+990, y+510))
        g.link(mask_tex.outputs['Color'], channels.inputs[0])
        facing = g.node('ShaderNodeLayerWeight', (x+980, y+270))
        coord = g.node('ShaderNodeCombineXYZ', (x+1180, y+420))
        g.link(facing.outputs['Facing'], coord.inputs[0])
        g.link(channels.outputs['Y'], coord.inputs[1])
        spectrum = g.image(item.spectrum, coord.outputs[0], p+' Spectrum', (x+1400, y+500))
        spectrum.extension = 'EXTEND'
        strength = g.math('MULTIPLY', channels.outputs['X'], item.holo, loc=(x+1400, y+180))
        strength.node.name = p+' Holo'
        color = g.mix(strength, color, spectrum.outputs['Color'], (x+1700, y+360))
    g.link(color, ink.inputs['Base Color'])
    mix = g.node('ShaderNodeMixShader', (x+2200, y+240))
    for i, source in enumerate((alpha, shader, ink.outputs[0])):
        g.link(source, mix.inputs[i])
    _settings(g.nt.nodes, item)
    return mix.outputs[0]


def _is_left(ob):
    return bool(ob.parent and ob.parent.get(skins.anim.LEFT_GUN_OF_KEY))


def _project(ob, item):
    """Unbounded UV and signed depth per corner. Reject rear faces before
    interpolation, so even thin parts don't show the print on both sides."""
    mesh = ob.data
    normal, up = Vector(item.normal), Vector(item.up)
    matrix = np.array((up.cross(normal), up, normal), dtype=np.float32)
    vertices = np.empty(len(mesh.vertices)*3, dtype=np.float32)
    mesh.vertices.foreach_get('co', vertices)
    coords = ((vertices.reshape(-1, 3) - np.array(item.center, dtype=np.float32)) @ matrix.T) / item.width
    indices = np.empty(len(mesh.loops), dtype=np.int32)
    mesh.loops.foreach_get('vertex_index', indices)
    values = coords[indices]
    normals = np.empty(len(mesh.polygons)*3, dtype=np.float32)
    mesh.polygons.foreach_get('normal', normals)
    counts = np.empty(len(mesh.polygons), dtype=np.int32)
    mesh.polygons.foreach_get('loop_total', counts)
    back = normals.reshape(-1, 3) @ matrix[2] <= .05
    values[np.repeat(back, counts), 2] = 1e6
    attribute = mesh.attributes.get(item.uid) or mesh.attributes.new(item.uid, 'FLOAT_VECTOR', 'CORNER')
    attribute.data.foreach_set('vector', values.ravel())
    mesh.update()


def original(mat):
    return mat.get(ORIGINAL, mat) if mat else None


def _own_mesh(ob):
    if ob.data.users > 1:
        ob.data = ob.data.copy()


def _set_material(ob, index, mat):
    if ob.material_slots[index].link == 'DATA':
        _own_mesh(ob)
    ob.material_slots[index].material = mat


def strip(owner):
    for group in skins.skin_meshes(owner):
        for ob in group:
            for index in range(len(ob.material_slots)):
                mat = ob.material_slots[index].material
                if mat and mat.get(ORIGINAL):
                    _set_material(ob, index, mat[ORIGINAL])
                    if not mat.users:
                        bpy.data.materials.remove(mat)


def rebuild(owner, decals=None):
    decals = owner.cs2_decals if decals is None else decals
    layers = {ob: [i for i in decals if i.image and i.left == _is_left(ob)]
              for ob in skins.export_meshes(owner)}
    replacements, created, retired = [], [], set()
    try:
        # Build everything before changing the target's material slots.
        for group in skins.skin_meshes(owner):
            for ob in group:
                items = layers.get(ob)
                for index, slot in enumerate(ob.material_slots):
                    previous = slot.material
                    base = mat = original(previous)
                    nt = base.node_tree if base else None
                    output = nt.get_output_node('ALL') if nt else None
                    if items and output and output.inputs['Surface'].is_linked:
                        mat = base.copy()
                        created.append(mat)
                        mat[ORIGINAL] = base
                        mat.name = 'Stickers • ' + base.name
                        nt = mat.node_tree
                        output = nt.get_output_node('ALL')
                        shader = output.inputs['Surface'].links[0].from_socket
                        for row, item in enumerate(items):
                            shader = _layer(skins.Graph(nt), shader, item, row)
                        output.location.x = shader.node.location.x + 240
                        nt.links.new(shader, output.inputs['Surface'])
                    if mat != previous:
                        replacements.append((ob, index, previous, mat))
                        if previous and previous != base:
                            retired.add(previous)
        for ob, items in layers.items():
            if items:
                _own_mesh(ob)
                for item in items:
                    _project(ob, item)
    except Exception:
        for mat in created:
            bpy.data.materials.remove(mat)
        raise
    applied = []
    try:
        for ob, index, previous, mat in replacements:
            _set_material(ob, index, mat)
            applied.append((ob, index, previous))
    except Exception:
        for ob, index, previous in reversed(applied):
            _set_material(ob, index, previous)
        for mat in created:
            bpy.data.materials.remove(mat)
        raise
    for mat in retired:
        if not mat.users:
            bpy.data.materials.remove(mat)
    if owner.get(skins.SKIN_KEY):
        # While wrapped, wear and seed edits are applied to the visible
        # wrapper; the original skin copied above may still have old values.
        skins.update_skin(owner)


def _anchor(item, ob, center, normal, up, *, offset=(0., 0.)):
    normal = normal.normalized()
    tangent = up - normal * up.dot(normal)
    item.normal = normal
    item.up = tangent.normalized() if tangent.length > 1e-6 else normal.orthogonal().normalized()
    item.center = center
    item.left = _is_left(ob)
    # Avoid tagging every shader node on every mouse move.
    if item.x != offset[0]:
        item.x = offset[0]
    if item.y != offset[1]:
        item.y = offset[1]


def _axes(game):
    # Player-facing side and top in each exporter's bind coordinates.
    if game:
        return Vector((1, 0, 0)), Vector((0, 0, 1))
    return Vector((0, 0, 1)), Vector((0, -1, 0))


def _outside(mesh, origin, side, spacing=None):
    tree = BVHTree.FromPolygons([v.co for v in mesh.vertices],
                               [tuple(t.vertices) for t in mesh.loop_triangles], all_triangles=True)
    start = origin + side * (Vector(mesh.texspace_size).length * 3)
    if spacing is not None:
        # Try the adjacent slot on real geometry, never offset into empty air.
        point, outward, _, _ = tree.ray_cast(start + spacing, -side)
        if point is not None and outward.dot(side) > .5:
            return point, outward
    point, outward, _, _ = tree.ray_cast(start, -side)
    return point, outward


def _initial(item, ob, reverse=False):
    mesh = ob.data
    spans = Vector(mesh.texspace_size) * 2
    normal, up = _axes(item.id_data.get('cs2_game_item'))
    if reverse:
        normal.negate()
    face = max(mesh.polygons, key=lambda f: f.area * max(0, f.normal.dot(normal))**4)
    item.width = max(.00001, min(max(spans)*.09, sorted(spans)[1]*.19))
    # Start on the exterior, even when the broadest polygon is under a cover.
    count = len(item.id_data.cs2_decals)
    slot = (count // 2) * (-1 if count % 2 == 0 else 1)
    spacing = up.cross(normal) * (slot * item.width) if slot else None
    point, outward = _outside(mesh, face.center, normal, spacing)
    _anchor(item, ob, point if point is not None else face.center,
            outward if outward is not None else face.normal, up)


def _flip(owner, item):
    side, up = _axes(owner.get('cs2_game_item'))
    if side.dot(Vector(item.normal)) > 0:
        side.negate()
    vertical = Vector(item.up)
    pivot = Vector(item.center) + item.width * (vertical.cross(Vector(item.normal)) * item.x + vertical * item.y)
    candidates = []
    for ob in skins.export_meshes(owner):
        if _is_left(ob) == item.left and ob.data.polygons:
            point, normal = _outside(ob.data, pivot, side)
            if point is not None and normal.dot(side) > .05:
                candidates.append((ob, point, normal))
    if not candidates:
        raise ValueError("No opposite surface here. Place the sticker on the model first")
    ob, point, normal = max(candidates, key=lambda hit: hit[1].dot(side))
    _anchor(item, ob, point, normal, up)
    _refresh_projection(owner, item)


def _refresh_projection(owner, item):
    # Only the moved layer's corner data changes; keep compiled materials alive.
    for ob in skins.export_meshes(owner):
        if _is_left(ob) == item.left:
            _own_mesh(ob)
            _project(ob, item)


def _surfaces(context, owner):
    """Snapshot one gesture. Never keep evaluated RNA references across mesh updates."""
    from . import cs2_sticker_editor as editor
    dg = context.evaluated_depsgraph_get()
    transform = editor.editor_space(context, owner, dg)
    space = context.space_data
    viewport = space if space and space.type == 'VIEW_3D' else None
    for ob in skins.export_meshes(owner):
        if not ob.visible_get(view_layer=context.view_layer, viewport=viewport):
            continue
        evaluated = ob.evaluated_get(dg)
        mesh = evaluated.data
        if len(mesh.vertices) != len(ob.data.vertices):
            continue
        triangles = [tuple(t.vertices) for t in mesh.loop_triangles]
        vertices = [v.co.copy() for v in mesh.vertices]
        tree = BVHTree.FromPolygons(vertices, triangles, all_triangles=True)
        world = editor._matrix(evaluated, transform).copy()
        yield ob, world, world.inverted_safe(), vertices, triangles, tree


def hit(context, owner, origin, direction, view_up, surfaces=None):
    """Map the closest evaluated triangle back to the original bind space."""
    closest = None
    for ob, world, inv, vertices, triangles, tree in (
            _surfaces(context, owner) if surfaces is None else surfaces):
        point, _, index, _ = tree.ray_cast(inv @ origin, inv.to_3x3() @ direction)
        if index is None:
            continue
        dist = (world @ point - origin).length
        if closest and closest[0] <= dist:
            continue
        ids = triangles[index]
        pose = [vertices[i] for i in ids]
        rest = [ob.data.vertices[i].co for i in ids]
        center = geometry.barycentric_transform(point, *pose, *rest)
        upper = geometry.barycentric_transform(point + inv.to_3x3() @ view_up, *pose, *rest)
        closest = dist, ob, center, geometry.normal(*rest), upper - center
    return closest[1:] if closest else None


def _remove_attributes(owner, uids):
    for group in skins.skin_meshes(owner):
        for ob in group:
            found = [uid for uid in uids if uid in ob.data.attributes]
            if found:
                _own_mesh(ob)
                for uid in found:
                    ob.data.attributes.remove(ob.data.attributes[uid])


def _erase(owner, index):
    _remove_attributes(owner, (owner.cs2_decals[index].uid,))
    owner.cs2_decals.remove(index)
    owner.cs2_sticker_index = max(0, min(index, len(owner.cs2_decals)-1))
    rebuild(owner)


def _texture(params, key, color=False):
    path = params['textures'].get(key)
    if path:
        try:
            return skins.load_image(skins.texture_file(path), color=color)
        except (ValueError, RuntimeError, OSError):
            return None


def _copy(owner):
    global _clipboard
    model = skins.model_key_of(owner)
    if not model or not owner.cs2_decals or any(not item.image for item in owner.cs2_decals):
        raise ValueError("No complete stickers to copy from this model")
    layers = []
    for item in owner.cs2_decals:
        values = {name: getattr(item, name) for name in _DECAL_VALUES}
        for name in ('center', 'normal', 'up'):
            values[name] = tuple(values[name])
        for name in _DECAL_IMAGES:
            image = getattr(item, name)
            values[name] = image.session_uid if image else None
        layers.append(values)
    _clipboard = (model, bool(owner.get('cs2_game_item')),
                  any(map(_is_left, skins.export_meshes(owner))), owner.cs2_sticker_index, layers)
    return len(layers)


def _paste(owner):
    if _clipboard is None:
        raise ValueError("Copy stickers first")
    model, source_game, source_split, active, copied = _clipboard
    if model != skins.model_key_of(owner):
        raise ValueError("Paste stickers onto another instance of the same weapon")
    if not owner.is_editable:
        raise ValueError("The destination weapon is read-only")
    targets = {}
    for ob in skins.export_meshes(owner):
        if not (ob.is_editable and ob.data.is_editable):
            raise ValueError("The destination surface is read-only")
        mesh = ob.data
        triangles = [tuple(t.vertices) for t in mesh.loop_triangles]
        if triangles:
            targets[ob] = BVHTree.FromPolygons([v.co for v in mesh.vertices],
                                                triangles, all_triangles=True)
    if not targets:
        raise ValueError("No destination surface")
    both_split = source_split and any(map(_is_left, targets))
    target_game = bool(owner.get('cs2_game_item'))
    change_space = _LOCAL_TO_GAME if target_game else _LOCAL_TO_GAME.inverted()
    images = {image.session_uid: image for image in bpy.data.images}
    prepared = []
    for layer in copied:
        values = layer.copy()
        for name in _DECAL_IMAGES:
            image_id = layer[name]
            if image_id is not None and image_id not in images:
                raise ValueError("A copied sticker image is no longer available")
            values[name] = images.get(image_id)
        center, normal, up = (Vector(values[name]) for name in ('center', 'normal', 'up'))
        width = values['width']
        if source_game != target_game:
            center = change_space @ center
            normal = (change_space @ normal).normalized()
            up = (change_space @ up).normalized()
            width *= change_space.col[0].length
        # New and legacy sculpts differ slightly. Snap to the closest
        # similarly facing triangle, without moving an already aligned hit.
        best = None
        for ob, tree in targets.items():
            left = _is_left(ob)
            if both_split and left != values['left']:
                continue
            for point, outward, _index, distance in tree.find_nearest_range(center, 2 * width):
                if outward.dot(normal) > .25 and (best is None or distance < best[0]):
                    best = distance, point, outward, left
        if best is None:
            raise ValueError(f"No matching surface for {values['name']}")
        distance, point, outward, left = best
        if distance > width * .0001:
            center, normal = point, outward
            up = (up - normal * up.dot(normal)).normalized()
            if up.length_squared < 1e-8:
                up = normal.orthogonal().normalized()
        values.update(center=center, normal=normal, up=up, width=width, left=left)
        prepared.append(values)

    start = len(owner.cs2_decals)
    added = []
    try:
        for values in prepared:
            item = owner.cs2_decals.add()
            for name, value in values.items():
                setattr(item, name, value)
            item.uid = 'cs2_decal_' + uuid.uuid4().hex
            added.append(item.uid)
        rebuild(owner, list(owner.cs2_decals)[start:])
    except Exception:
        _remove_attributes(owner, added)
        while len(owner.cs2_decals) > start:
            owner.cs2_decals.remove(len(owner.cs2_decals)-1)
        raise
    _remove_attributes(owner, [item.uid for item in list(owner.cs2_decals)[:start]])
    for index in reversed(range(start)):
        owner.cs2_decals.remove(index)
    owner.cs2_sticker_index = min(active, len(prepared)-1)
    return len(prepared)


class CS2_OT_sticker_copy(bpy.types.Operator):
    """Copy the sticker layers, placement and finish from this weapon"""
    bl_idname = 'cs2_sticker.copy'
    bl_label = "Copy Stickers"
    weapon: StringProperty(options={'SKIP_SAVE'})

    def execute(self, context):
        owner = context.scene.objects.get(self.weapon)
        if owner is None:
            return {'CANCELLED'}
        try:
            count = _copy(owner)
        except ValueError as exc:
            self.report({'WARNING'}, str(exc))
            return {'CANCELLED'}
        self.report({'INFO'}, f"Copied {count} sticker{'s' if count != 1 else ''}")
        return {'FINISHED'}


class CS2_OT_sticker_paste(bpy.types.Operator):
    """Replace this weapon's stickers with the copied layers; keeps the skin"""
    bl_idname = 'cs2_sticker.paste'
    bl_label = "Paste Stickers"
    bl_options = {'UNDO'}
    weapon: StringProperty(options={'SKIP_SAVE'})

    def invoke(self, context, _event):
        owner = context.scene.objects.get(self.weapon)
        if owner and owner.cs2_decals and _clipboard and skins.model_key_of(owner) == _clipboard[0]:
            return context.window_manager.invoke_confirm(
                self, _event, title="Replace Stickers?",
                message="The copied layers will replace the stickers on this weapon.",
                confirm_text="Paste")
        return self.execute(context)

    def execute(self, context):
        owner = context.scene.objects.get(self.weapon)
        if owner is None:
            return {'CANCELLED'}
        try:
            count = _paste(owner)
        except (ValueError, RuntimeError) as exc:
            self.report({'WARNING'}, str(exc))
            return {'CANCELLED'}
        self.report({'INFO'}, f"Pasted {count} sticker{'s' if count != 1 else ''}")
        return {'FINISHED'}


class CS2_OT_decal(bpy.types.Operator):
    bl_idname = 'cs2_sticker.edit'
    bl_label = "Edit Sticker"
    bl_options = {'UNDO'}
    weapon: StringProperty(options={'SKIP_SAVE'})
    action: StringProperty(options={'SKIP_SAVE'})
    key: StringProperty(options={'SKIP_SAVE'})

    def execute(self, context):
        owner = context.scene.objects.get(self.weapon)
        if not owner:
            return {'CANCELLED'}
        try:
            if self.action == 'BROWSE':
                from . import cs2_browser
                return cs2_browser.open_stickers(context, owner, skins.catalog()['stickers'])
            if self.action == 'REMOVE':
                if not selected(owner):
                    return {'CANCELLED'}
                _erase(owner, owner.cs2_sticker_index)
                return {'FINISHED'}
            if self.action == 'FLIP':
                item = selected(owner)
                if not item:
                    return {'CANCELLED'}
                try:
                    _flip(owner, item)
                except ValueError as exc:
                    self.report({'WARNING'}, str(exc))
                    return {'CANCELLED'}
                from . import cs2_sticker_editor as editor
                if editor._session(context):
                    bpy.ops.cs2_sticker.editor_view(action='STICKER')
                return {'FINISHED'}
            ob = next((o for o in skins.export_meshes(owner) if o.visible_get() and o.data.polygons), None)
            if not ob:
                raise ValueError("No visible model surface")
            image = owner.cs2_sticker_image
            title = image.name if image else ""
            if self.key:
                title = skins.catalog()['stickers'][self.key]
                params = skins._material_params(f'stickers/{self.key}.vmat')
                image = skins.load_image(skins.texture_file(params['textures']['g_tSticker0']))
            if not image or not image.size[0]:
                raise ValueError("Choose a readable image")
            item = owner.cs2_decals.add()
            try:
                item.name, item.key, item.image = title, self.key, image
                if self.key and params['ints'].get('g_bMetallicSticker0'):
                    item.metal, item.roughness = 1, .24
                if self.key:
                    item.scratches = _texture(params, 'g_tStickerScratches')
                    if params['ints'].get('g_bHolographicSticker0'):
                        item.mask = _texture(params, 'g_tSfxMaskSticker0')
                        item.spectrum = _texture(params, 'g_tHoloSpectrumSticker0', color=True)
                from . import cs2_sticker_editor as editor
                _initial(item, ob, editor.reverse_view(context, owner, ob))
                item.uid = 'cs2_decal_' + uuid.uuid4().hex
                owner.cs2_sticker_index = len(owner.cs2_decals)-1
                rebuild(owner)
            except Exception:
                _erase(owner, len(owner.cs2_decals)-1)
                raise
        except (OSError, KeyError, ValueError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


def _grab_offset(item, ob, center, normal, _up):
    """Keep the point under the cursor when grabbing the active sticker away from its center."""
    n, up = Vector(item.normal), Vector(item.up)
    delta = (center - Vector(item.center)) / item.width
    if _is_left(ob) != item.left or n.dot(normal) <= .05 or abs(delta.dot(n)) >= item.depth:
        return None
    x, y = delta.dot(up.cross(n)) - item.x, delta.dot(up) - item.y
    c, s = cos(item.angle), sin(item.angle)
    w, h = item.image.size
    unit = .5 * item.scale / max(w, h, 1)
    if abs(c*x + s*y) <= unit*w and abs(c*y - s*x) <= unit*h:
        return -x, -y
    return None


def _wheel(item, event):
    step = 1 if event.type == 'WHEELUPMOUSE' else -1
    if event.shift:
        item.angle += radians(5 * step)
    else:
        item.scale *= 1.1 ** step


class Placement:
    """One undo step per drag, including adjustments during the gesture."""
    def begin(self, context, owner, event=None):
        item = selected(owner)
        if not item or not item.image or not context.area or context.area.type != 'VIEW_3D':
            return {'CANCELLED'}
        self.weapon, self.uid = owner.name, item.uid
        self.area = context.area
        self.surfaces = None
        self.dragging = False
        self.changed = False
        self.before = (tuple(item.center), tuple(item.normal), tuple(item.up), item.left,
                       item.x, item.y, item.scale, item.angle)
        if event and not self._move(context, owner, item, event):
            return {'PASS_THROUGH'}
        context.window.cursor_modal_set('CROSSHAIR')
        context.workspace.status_text_set("Click or drag on weapon   •   Wheel: scale   •   Shift Wheel: rotate   •   Esc: cancel")
        context.window_manager.modal_handler_add(self)
        return {'RUNNING_MODAL'}

    def _move(self, context, owner, item, event):
        region = next((r for r in self.area.regions if r.type == 'WINDOW'), None)
        if not region:
            return False
        xy = event.mouse_x - region.x, event.mouse_y - region.y
        if not (0 <= xy[0] < region.width and 0 <= xy[1] < region.height):
            return False
        for other in self.area.regions:
            if (other.type in {'UI', 'TOOLS', 'HEADER', 'TOOL_HEADER', 'ASSET_SHELF'}
                    and other.width > 1 and other.height > 1
                    and other.x <= event.mouse_x < other.x + other.width
                    and other.y <= event.mouse_y < other.y + other.height):
                return False
        rv = self.area.spaces.active.region_3d
        origin = view3d_utils.region_2d_to_origin_3d(region, rv, xy)
        direction = view3d_utils.region_2d_to_vector_3d(region, rv, xy)
        if self.surfaces is None:
            self.surfaces = tuple(_surfaces(context, owner))
        result = hit(context, owner, origin, direction, rv.view_rotation @ Vector((0, 1, 0)), self.surfaces)
        if not result:
            return False
        if not self.dragging:
            self.dragging = True
            self.grab = _grab_offset(item, *result)
            self.start = xy
            if self.grab:
                return True
        if self.grab and not self.changed and (Vector(xy) - Vector(self.start)).length < 3:
            return True
        left = item.left
        _anchor(item, *result, offset=self.grab or (0., 0.))
        if left != item.left:
            rebuild(owner)
        else:
            _refresh_projection(owner, item)
        self.changed = True
        self.area.tag_redraw()
        return True

    def _finish(self, context):
        self.surfaces = None
        context.window.cursor_modal_restore()
        context.workspace.status_text_set(None)

    def cancel(self, context):
        self._finish(context)
        owner = context.scene.objects.get(self.weapon)
        if not owner or not self.changed:
            return
        item = next((i for i in owner.cs2_decals if i.uid == self.uid), None)
        if item:
            left = item.left
            (item.center, item.normal, item.up, item.left,
             item.x, item.y, item.scale, item.angle) = self.before
            if left != item.left:
                rebuild(owner)
            else:
                _refresh_projection(owner, item)

    def modal(self, context, event):
        owner = context.scene.objects.get(self.weapon)
        item = selected(owner) if owner else None
        if (event.type in {'ESC', 'RIGHTMOUSE', 'WINDOW_DEACTIVATE'}
                or not item or item.uid != self.uid or self.area.type != 'VIEW_3D'):
            self.cancel(context)
            return {'CANCELLED'}
        if not self.dragging:
            if event.type != 'LEFTMOUSE' or event.value != 'PRESS':
                return {'PASS_THROUGH'}
            if not self._move(context, owner, item, event):
                self.surfaces = None
                context.workspace.status_text_set("Click the selected weapon   •   Esc: cancel")
        elif event.type == 'LEFTMOUSE' and event.value == 'RELEASE':
            self._finish(context)
            return {'FINISHED'} if self.changed else {'CANCELLED'}
        elif event.type == 'MOUSEMOVE':
            self._move(context, owner, item, event)
        elif event.type in {'WHEELUPMOUSE', 'WHEELDOWNMOUSE'}:
            _wheel(item, event)
            self.changed = True
        return {'RUNNING_MODAL'}


class CS2_OT_decal_place(Placement, bpy.types.Operator):
    """Click or drag the sticker on the visible surface. Release to place, Esc to cancel"""
    bl_idname = 'cs2_sticker.place'
    bl_label = "Place on Surface"
    bl_options = {'UNDO', 'BLOCKING'}
    weapon: StringProperty(options={'SKIP_SAVE'})

    def invoke(self, context, event):
        owner = context.scene.objects.get(self.weapon)
        return self.begin(context, owner) if owner else {'CANCELLED'}


def draw(layout, owner):
    layout.prop(owner, 'cs2_stickers_open', text=f"Stickers ({len(owner.cs2_decals)})",
                icon='TRIA_DOWN' if owner.cs2_stickers_open else 'TRIA_RIGHT', emboss=False)
    if not owner.cs2_stickers_open:
        return
    body = layout.column()
    body.operator('cs2_sticker.open_editor', icon='VIEWZOOM').weapon = owner.name
    draw_controls(body, owner)


def draw_controls(body, owner, *, editor=False):
    row = body.row(align=True)
    copy = row.row(align=True)
    copy.enabled = bool(owner.cs2_decals)
    copy.operator('cs2_sticker.copy', icon='COPYDOWN').weapon = owner.name
    paste = row.row(align=True)
    paste.enabled = bool(_clipboard and owner.is_editable and skins.model_key_of(owner) == _clipboard[0])
    paste.operator('cs2_sticker.paste', text="Paste", icon='PASTEDOWN').weapon = owner.name

    def button(row, action, text, icon):
        op = row.operator('cs2_sticker.edit', text=text, icon=icon)
        op.action, op.weapon = action, owner.name

    button(body, 'BROWSE', "Choose Sticker", 'IMAGE_DATA')
    row = body.row(align=True)
    row.template_ID(owner, 'cs2_sticker_image', open='image.open')
    add = row.row(align=True)
    add.enabled = bool(owner.cs2_sticker_image)
    button(add, 'ADD', "Add", 'ADD')
    if not owner.cs2_decals:
        return
    body.template_list('UI_UL_list', 'decals', owner, 'cs2_decals', owner, 'cs2_sticker_index',
                       rows=min(4, len(owner.cs2_decals)))
    item = selected(owner)
    if not item:
        return
    row = body.row(align=True)
    if editor:
        button(row, 'FLIP', "Move to Other Side", 'ARROW_LEFTRIGHT')
    else:
        row.operator('cs2_sticker.place', icon='PIVOT_CURSOR').weapon = owner.name
    button(row, 'REMOVE', "", 'TRASH')
    if not editor:
        button(body, 'FLIP', "Move to Other Side", 'ARROW_LEFTRIGHT')
    transform = body
    if editor:
        header, transform = body.panel("cs2_sticker_transform", default_closed=True)
        header.label(text="Transform")
    if transform:
        for name in ('x', 'y', 'scale', 'angle', 'depth'):
            transform.prop(item, name)
    for name in ('opacity', 'wear', 'roughness', 'metal'):
        body.prop(item, name, slider=name == 'wear')
    if item.mask and item.spectrum:
        body.prop(item, 'holo')


_classes = (CS2Decal, CS2_OT_decal, CS2_OT_decal_place, CS2_OT_sticker_copy, CS2_OT_sticker_paste)


@persistent
def _file_loaded(_):
    global _clipboard
    _clipboard = None
    _upgrade_saved_wear()


def _upgrade_saved_wear():
    for mat in bpy.data.materials:
        if mat.is_editable and mat.get(ORIGINAL) and mat.node_tree:
            _upgrade_wear(mat)


def register():
    from . import cs2_sticker_editor

    for cls in _classes:
        bpy.utils.register_class(cls)
    bpy.types.Object.cs2_decals = CollectionProperty(type=CS2Decal)
    bpy.types.Object.cs2_stickers_open = BoolProperty(options=set())
    bpy.types.Object.cs2_sticker_index = IntProperty(min=0)
    bpy.types.Object.cs2_sticker_image = PointerProperty(type=bpy.types.Image, name="Custom Image")
    cs2_sticker_editor.register()
    bpy.app.handlers.load_post.append(_file_loaded)
    bpy.app.timers.register(_upgrade_saved_wear)


def unregister():
    from . import cs2_sticker_editor

    bpy.app.handlers.load_post.remove(_file_loaded)
    if bpy.app.timers.is_registered(_upgrade_saved_wear):
        bpy.app.timers.unregister(_upgrade_saved_wear)
    cs2_sticker_editor.unregister()
    del bpy.types.Object.cs2_stickers_open
    del bpy.types.Object.cs2_sticker_image, bpy.types.Object.cs2_sticker_index, bpy.types.Object.cs2_decals
    for cls in reversed(_classes):
        bpy.utils.unregister_class(cls)
