"""Editable surface projections. Store the hit in undeformed mesh space so the
print follows the existing rig, including moving parts, without extra objects."""
import uuid

import bpy
import numpy as np
from bpy.props import (BoolProperty, CollectionProperty, FloatProperty, FloatVectorProperty,
                       IntProperty, PointerProperty, StringProperty)
from bpy_extras import view3d_utils
from mathutils import Vector, geometry
from mathutils.bvhtree import BVHTree

from . import cs2_skins as skins


ORIGINAL = 'cs2_under_stickers'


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
    wear: FloatProperty(name="Wear", min=0, max=1, update=_update)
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
        pattern = scratch.outputs['Color']
    else:
        noise = g.node('ShaderNodeTexNoise', (x+1060, y-360))
        noise.inputs['Scale'].default_value = 95
        g.link(vector, noise.inputs['Vector'])
        pattern = noise.outputs['Fac']
    pattern = g.math('MULTIPLY_ADD', pattern, .998, loc=(x+1320, y-450))
    pattern.node.inputs[2].default_value = .001
    worn = g.math('GREATER_THAN', pattern, item.wear, loc=(x+1500, y-450))
    worn.node.name = p+' Wear'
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


def strip(owner):
    for group in skins.skin_meshes(owner):
        for ob in group:
            for slot in ob.material_slots:
                mat = slot.material
                if mat and mat.get(ORIGINAL):
                    slot.material = mat[ORIGINAL]
                    if not mat.users:
                        bpy.data.materials.remove(mat)


def rebuild(owner):
    strip(owner)
    for ob in skins.export_meshes(owner):
        items = [i for i in owner.cs2_decals if i.image and i.left == _is_left(ob)]
        if not items:
            continue
        if ob.data.users > 1:
            ob.data = ob.data.copy()
        for item in items:
            _project(ob, item)
        for slot in ob.material_slots:
            base = slot.material
            if not base or not base.node_tree:
                continue
            mat = base.copy()
            mat[ORIGINAL] = base
            mat.name = 'Stickers • ' + base.name
            nt = mat.node_tree
            output = nt.get_output_node('ALL')
            if not output or not output.inputs['Surface'].links:
                bpy.data.materials.remove(mat)
                continue
            shader = output.inputs['Surface'].links[0].from_socket
            for row, item in enumerate(items):
                shader = _layer(skins.Graph(nt), shader, item, row)
            output.location.x = shader.node.location.x + 240
            nt.links.new(shader, output.inputs['Surface'])
            slot.material = mat
    if owner.get(skins.SKIN_KEY):
        skins.update_skin(owner)


def _anchor(item, ob, center, normal, up):
    normal = normal.normalized()
    tangent = up - normal * up.dot(normal)
    item.normal = normal
    item.up = tangent.normalized() if tangent.length > 1e-6 else normal.orthogonal().normalized()
    item.center = center
    item.left = _is_left(ob)
    item.x = item.y = 0


def _initial(item, ob):
    mesh = ob.data
    spans = Vector(mesh.texspace_size) * 2
    axis = min(range(3), key=lambda i: spans[i])
    normal = Vector((0, 0, 0))
    normal[axis] = -1
    face = max(mesh.polygons, key=lambda f: f.area * max(0, f.normal.dot(normal)))
    up = Vector((0, 0, 1)) if axis != 2 else Vector((0, -1, 0))
    item.width = max(.00001, min(max(spans)*.09, sorted(spans)[1]*.19))
    # Start on the exterior, even when the broadest polygon is under a cover.
    tree = BVHTree.FromPolygons([v.co for v in mesh.vertices],
                               [tuple(t.vertices) for t in mesh.loop_triangles], all_triangles=True)
    point, outward, _, _ = tree.ray_cast(face.center + normal*max(spans), -normal)
    _anchor(item, ob, point if point is not None else face.center,
            outward if outward is not None else face.normal, up)


def hit(context, owner, origin, direction, view_up):
    """Map the evaluated triangle back to bind space, not the pose at this frame."""
    dg = context.evaluated_depsgraph_get()
    closest = None
    for ob in skins.export_meshes(owner):
        if not ob.visible_get():
            continue
        evaluated = ob.evaluated_get(dg)
        mesh = evaluated.data
        if len(mesh.vertices) != len(ob.data.vertices):
            continue
        inv = evaluated.matrix_world.inverted_safe()
        triangles = [tuple(t.vertices) for t in mesh.loop_triangles]
        tree = BVHTree.FromPolygons([v.co for v in mesh.vertices], triangles, all_triangles=True)
        point, _, index, _ = tree.ray_cast(inv @ origin, inv.to_3x3() @ direction)
        if index is None:
            continue
        dist = (evaluated.matrix_world @ point - origin).length
        if closest and closest[0] <= dist:
            continue
        ids = triangles[index]
        pose = [mesh.vertices[i].co for i in ids]
        rest = [ob.data.vertices[i].co for i in ids]
        center = geometry.barycentric_transform(point, *pose, *rest)
        upper = geometry.barycentric_transform(point + inv.to_3x3() @ view_up, *pose, *rest)
        closest = dist, ob, center, geometry.normal(*rest), upper - center
    return closest[1:] if closest else None


def _erase(owner, index):
    uid = owner.cs2_decals[index].uid
    for group in skins.skin_meshes(owner):
        for ob in group:
            attr = ob.data.attributes.get(uid)
            if attr:
                ob.data.attributes.remove(attr)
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
                _initial(item, ob)
                item.x = len(owner.cs2_decals) // 2 * (-1 if len(owner.cs2_decals) % 2 == 0 else 1)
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


class CS2_OT_decal_place(bpy.types.Operator):
    """Click a surface in the 3D view to reposition this sticker. Esc cancels"""
    bl_idname = 'cs2_sticker.place'
    bl_label = "Place on Surface"
    bl_options = {'UNDO', 'BLOCKING'}
    weapon: StringProperty(options={'SKIP_SAVE'})

    def invoke(self, context, event):
        owner = context.scene.objects.get(self.weapon)
        if not owner or not selected(owner) or context.area.type != 'VIEW_3D':
            return {'CANCELLED'}
        self.uid = selected(owner).uid
        self.area = context.area
        context.window.cursor_modal_set('CROSSHAIR')
        context.workspace.status_text_set("Click model to place sticker   •   Esc / Right click to cancel")
        context.window_manager.modal_handler_add(self)
        return {'RUNNING_MODAL'}

    def cancel(self, context):
        context.window.cursor_modal_restore()
        context.workspace.status_text_set(None)

    def modal(self, context, event):
        owner = context.scene.objects.get(self.weapon)
        if event.type in {'ESC', 'RIGHTMOUSE'} or not owner or not selected(owner) or selected(owner).uid != self.uid:
            self.cancel(context)
            return {'CANCELLED'}
        if event.type in {'MIDDLEMOUSE', 'WHEELUPMOUSE', 'WHEELDOWNMOUSE'}:
            return {'PASS_THROUGH'}
        if event.type != 'LEFTMOUSE' or event.value != 'PRESS':
            return {'RUNNING_MODAL'}
        region = next(r for r in self.area.regions if r.type == 'WINDOW')
        xy = event.mouse_x - region.x, event.mouse_y - region.y
        rv = self.area.spaces.active.region_3d
        origin = view3d_utils.region_2d_to_origin_3d(region, rv, xy)
        direction = view3d_utils.region_2d_to_vector_3d(region, rv, xy)
        result = hit(context, owner, origin, direction, rv.view_rotation @ Vector((0, 1, 0)))
        if not result:
            context.workspace.status_text_set("Click the selected model   •   Esc to cancel")
            return {'RUNNING_MODAL'}
        self.cancel(context)
        _anchor(selected(owner), *result)
        rebuild(owner)
        self.area.tag_redraw()
        return {'FINISHED'}


def draw(layout, owner):
    layout.prop(owner, 'cs2_stickers_open', text=f"Stickers ({len(owner.cs2_decals)})",
                icon='TRIA_DOWN' if owner.cs2_stickers_open else 'TRIA_RIGHT', emboss=False)
    if not owner.cs2_stickers_open:
        return
    body = layout.column()
    def button(row, action, text, icon):
        op = row.operator('cs2_sticker.edit', text=text, icon=icon)
        op.action, op.weapon = action, owner.name
    button(body, 'BROWSE', "Choose Sticker", 'IMAGE_DATA')
    row = body.row(align=True)
    row.template_ID(owner, 'cs2_sticker_image', open='image.open')
    add = row.row(align=True)
    add.enabled = bool(owner.cs2_sticker_image)
    button(add, 'ADD', "Add", 'ADD')
    item = selected(owner)
    if not item:
        return
    body.template_list('UI_UL_list', 'decals', owner, 'cs2_decals', owner, 'cs2_sticker_index',
                       rows=min(4, len(owner.cs2_decals)))
    row = body.row(align=True)
    row.operator('cs2_sticker.place', icon='PIVOT_CURSOR').weapon = owner.name
    button(row, 'REMOVE', "", 'TRASH')
    for name in ('x', 'y', 'scale', 'angle', 'depth', 'opacity', 'wear', 'roughness', 'metal'):
        body.prop(item, name)
    if item.mask and item.spectrum:
        body.prop(item, 'holo')


_classes = (CS2Decal, CS2_OT_decal, CS2_OT_decal_place)


def register():
    for cls in _classes:
        bpy.utils.register_class(cls)
    bpy.types.Object.cs2_decals = CollectionProperty(type=CS2Decal)
    bpy.types.Object.cs2_stickers_open = BoolProperty(options=set())
    bpy.types.Object.cs2_sticker_index = IntProperty(min=0)
    bpy.types.Object.cs2_sticker_image = PointerProperty(type=bpy.types.Image, name="Custom Image")


def unregister():
    del bpy.types.Object.cs2_stickers_open
    del bpy.types.Object.cs2_sticker_image, bpy.types.Object.cs2_sticker_index, bpy.types.Object.cs2_decals
    for cls in reversed(_classes):
        bpy.utils.unregister_class(cls)
