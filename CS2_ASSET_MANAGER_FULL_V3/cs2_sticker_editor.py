"""An isolated orthographic viewport looking at the original, evaluated weapon."""
from functools import partial

import bpy
import numpy as np
from bpy.app.handlers import persistent
from bpy.props import EnumProperty, StringProperty
from mathutils import Matrix, Vector, geometry
from mathutils.bvhtree import BVHTree

from . import cs2_stickers as decals


_TAB = "Sticker Editor"
_editors = {}


def _session(context):
    if not (context.window and context.area and context.area.type == 'VIEW_3D'):
        return None
    entry = _editors.get(context.window.as_pointer())
    return entry if entry and entry[:2] == (context.screen.session_uid, context.area.as_pointer()) else None


def _owner(context, entry):
    if entry[2] == context.scene.session_uid:
        uid, name = entry[3:]
        owner = context.scene.objects.get(name)
        if owner and owner.session_uid == uid:
            return owner
        return next((ob for ob in context.scene.objects if ob.session_uid == uid), None)
    return None


def _meshes(context, owner, viewport=None):
    return [ob for ob in decals.skins.export_meshes(owner)
            if ob.data.polygons and ob.visible_get(view_layer=context.view_layer, viewport=viewport)]


def _region(area, kind):
    return next((r for r in area.regions if r.type == kind), None)


def _rotation(normal, up):
    normal = normal.normalized()
    right = up.cross(normal).normalized()
    if right.length_squared < 1e-8:
        right = normal.orthogonal().normalized()
    return Matrix((right, normal.cross(right), normal)).transposed().to_quaternion()


def _coordinates(mesh):
    coords = np.empty((len(mesh.vertices), 3), dtype=np.float32)
    mesh.vertices.foreach_get('co', coords.ravel())
    return coords


def _model_view(space, depsgraph, meshes, game):
    evaluated = [ob.evaluated_get(depsgraph) for ob in meshes]
    normal, up = (Vector((-1, 0, 0)), Vector((0, 0, 1))) if game else (
        Vector((0, 0, -1)), Vector((0, -1, 0)))
    world = evaluated[0].matrix_world
    pose = [_coordinates(ob.data) for ob in evaluated]
    if meshes[0].modifiers and len(meshes[0].data.vertices) == len(pose[0]):
        # Object transforms don't contain the bones' rotations. Fit the
        # rest axes to the dominant rotation of the deformed body at this frame.
        rest = _coordinates(meshes[0].data)
        covariance = (pose[0] - pose[0].mean(axis=0)).T @ (rest - rest.mean(axis=0))
        u, _, vh = np.linalg.svd(covariance)
        if np.linalg.det(u @ vh) < 0:
            u[:, -1] *= -1
        oriented_basis = Matrix(u @ vh)
        normal, up = oriented_basis @ normal, oriented_basis @ up
    rotation = _rotation(world.inverted_safe().transposed().to_3x3() @ normal, world.to_3x3() @ up)
    inverse = rotation.inverted().to_matrix().to_4x4()
    oriented = []
    for ob, vertices in zip(evaluated, pose):
        relative = inverse @ ob.matrix_world
        oriented.append(vertices @ np.array(relative.to_3x3()).T + np.array(relative.translation))
    low = Vector(np.min([points.min(axis=0) for points in oriented], axis=0))
    high = Vector(np.max([points.max(axis=0) for points in oriented], axis=0))
    size = max((high - low).length, .001)
    view = space.region_3d
    view.view_perspective = 'ORTHO'
    view.view_rotation = rotation
    view.view_location = rotation @ ((high + low) / 2)
    view.view_distance = size * 1.5
    # Keep a close view usable across local imports in inches and Game in metres.
    space.clip_start = size * .0001
    space.clip_end = size * 100


def _frame_sticker(space, depsgraph, meshes, layer):
    center, up, normal = Vector(layer.center), Vector(layer.up), Vector(layer.normal)
    tolerance = layer.width * .0001
    nearest = None
    for ob in meshes:
        if decals._is_left(ob) != layer.left:
            continue
        evaluated = ob.evaluated_get(depsgraph)
        mesh = ob.data
        if len(mesh.vertices) != len(evaluated.data.vertices):
            continue
        triangles = [tuple(t.vertices) for t in mesh.loop_triangles]
        tree = BVHTree.FromPolygons([v.co for v in mesh.vertices], triangles, all_triangles=True)
        for _point, outward, index, distance in tree.find_nearest_range(center, layer.width):
            alignment = outward.dot(normal)
            if alignment > .25:
                # Coincident triangles can deform differently. Prefer the
                # normal of the original hit when distances are indistinguishable.
                score = max(0, distance - tolerance), -alignment
                if nearest is None or score < nearest[0]:
                    nearest = score, ob, evaluated, triangles[index]
    if nearest is None:
        return False
    _, ob, evaluated, indices = nearest
    rest = [ob.data.vertices[i].co for i in indices]
    pose = [evaluated.data.vertices[i].co for i in indices]
    right = up.cross(normal)
    pivot = center + layer.width * (right * layer.x + up * layer.y)
    world = evaluated.matrix_world
    location = world @ geometry.barycentric_transform(pivot, *rest, *pose)
    upper = world @ geometry.barycentric_transform(pivot + up * layer.width, *rest, *pose)
    outward = world.inverted_safe().transposed().to_3x3() @ geometry.normal(*pose)
    view = space.region_3d
    view.view_perspective = 'ORTHO'
    view.view_location = location
    view.view_rotation = _rotation(outward, upper - location)
    view.view_distance = max(3 * (upper - location).length * layer.scale, space.clip_start * 10)
    return True


def _window(ptr):
    manager = getattr(bpy.context, 'window_manager', None)
    return next((win for win in manager.windows if win.as_pointer() == ptr), None) if manager else None


def _close(ptr, screen_uid):
    win = _window(ptr)
    _editors.pop(ptr, None)
    if win and win.screen.session_uid == screen_uid:
        with bpy.context.temp_override(window=win, area=None, region=None):
            bpy.ops.wm.window_close()


def _activate_sidebar(ptr, screen_uid):
    win = _window(ptr)
    if win and win.screen.session_uid == screen_uid:
        area = win.screen.areas[0]
        region = _region(area, 'UI')
        if region and area.type == 'VIEW_3D':
            region.active_panel_category = _TAB
            area.tag_redraw()


def _isolate(context, space, meshes):
    if space.local_view:
        bpy.ops.view3d.localview(frame_selected=False)
    active = context.view_layer.objects.active
    selection = context.selected_objects[:]
    try:
        for ob in selection:
            ob.select_set(False)
        for ob in meshes:
            ob.select_set(True)
        context.view_layer.objects.active = meshes[0]
        if 'FINISHED' not in bpy.ops.view3d.localview(frame_selected=False):
            raise RuntimeError("Could not isolate the weapon")
    finally:
        for ob in meshes:
            ob.select_set(False)
        for ob in selection:
            ob.select_set(True)
        context.view_layer.objects.active = active


class CS2_OT_sticker_open_editor(bpy.types.Operator):
    """Open an orthographic close-up on the real weapon at the current frame"""
    bl_idname = 'cs2_sticker.open_editor'
    bl_label = "Open Sticker Editor"
    weapon: StringProperty(options={'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        return (not bpy.app.background and context.area and context.area.type == 'VIEW_3D'
                and context.mode == 'OBJECT' and not _session(context))

    def execute(self, context):
        owner = context.scene.objects.get(self.weapon)
        # A Viewmodel panel may point to a different weapon than the source
        # viewport's Local View. Check global visibility without that area.
        with context.temp_override(area=None, region=None):
            meshes = _meshes(bpy.context, owner) if owner else []
        if not meshes:
            self.report({'WARNING'}, "Show the weapon in the scene before opening the editor")
            return {'CANCELLED'}
        before = {win.as_pointer() for win in context.window_manager.windows}
        for ptr in _editors.keys() - before:
            del _editors[ptr]
        if 'FINISHED' not in bpy.ops.screen.area_dupli('INVOKE_DEFAULT'):
            self.report({'WARNING'}, "Could not open the Sticker Editor window")
            return {'CANCELLED'}
        win = next((w for w in context.window_manager.windows if w.as_pointer() not in before), None)
        if win is None:
            self.report({'WARNING'}, "Could not open the Sticker Editor window")
            return {'CANCELLED'}
        area = win.screen.areas[0]
        ptr, screen_uid = win.as_pointer(), win.screen.session_uid
        with context.temp_override(window=win, area=area, region=_region(area, 'WINDOW')):
            try:
                space = area.spaces.active
                if len(space.region_quadviews):
                    bpy.ops.screen.region_quadview()
                space.lock_camera = False
                space.use_local_camera = True
                space.lock_object = None
                space.lock_cursor = False
                space.lens = 50
                space.show_region_ui = True
                space.show_region_toolbar = False
                space.overlay.show_overlays = False
                space.shading.type = 'MATERIAL'
                space.shading.use_scene_world = False
                space.shading.use_scene_lights = False
                # localview must see the temporarily selected weapon meshes.
                space.show_object_select_mesh = True
                _isolate(bpy.context, space, meshes)
                space.show_object_select_mesh = False
                _model_view(space, bpy.context.evaluated_depsgraph_get(),
                            meshes, owner.get('cs2_game_item'))
            except (RuntimeError, AttributeError) as exc:
                bpy.app.timers.register(partial(_close, ptr, screen_uid))
                self.report({'WARNING'}, str(exc))
                return {'CANCELLED'}
        _editors[ptr] = (screen_uid, area.as_pointer(), win.scene.session_uid, owner.session_uid, owner.name)
        bpy.app.timers.register(partial(_activate_sidebar, ptr, screen_uid), first_interval=.1)
        return {'FINISHED'}


class CS2_OT_sticker_editor_view(bpy.types.Operator):
    bl_idname = 'cs2_sticker.editor_view'
    bl_label = "Sticker Editor View"
    action: EnumProperty(items=(
        ('MODEL', "Frame Model", "Fit the entire weapon in the orthographic view"),
        ('STICKER', "Frame Sticker", "Zoom to the active sticker on the posed weapon"),
        ('CLOSE', "Close Editor", "Close the window; keep edits on the weapon"),
    ))

    @classmethod
    def poll(cls, context):
        return _session(context) is not None

    @classmethod
    def description(cls, _context, properties):
        return cls.bl_rna.properties['action'].enum_items[properties.action].description

    def execute(self, context):
        entry = _session(context)
        if self.action == 'CLOSE':
            bpy.app.timers.register(partial(_close, context.window.as_pointer(), entry[0]))
            return {'FINISHED'}
        owner = _owner(context, entry)
        space = context.space_data
        meshes = _meshes(context, owner, space) if owner else []
        if not meshes:
            return {'CANCELLED'}
        depsgraph = context.evaluated_depsgraph_get()
        if self.action == 'MODEL':
            _model_view(space, depsgraph, meshes, owner.get('cs2_game_item'))
        else:
            layer = decals.selected(owner)
            if not layer or not _frame_sticker(space, depsgraph, meshes, layer):
                return {'CANCELLED'}
        context.area.tag_redraw()
        return {'FINISHED'}


class CS2_PT_sticker_editor(bpy.types.Panel):
    bl_label = "Stickers"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = _TAB

    @classmethod
    def poll(cls, context):
        return _session(context) is not None

    def draw(self, context):
        owner = _owner(context, _session(context))
        layout = self.layout
        if owner:
            row = layout.row(align=True)
            row.operator('cs2_sticker.editor_view', text="Frame Model", icon='VIEWZOOM').action = 'MODEL'
            sticker = row.row(align=True)
            sticker.enabled = decals.selected(owner) is not None
            sticker.operator('cs2_sticker.editor_view', text="Frame Sticker").action = 'STICKER'
            layout.separator()
            decals.draw_controls(layout, owner)
        else:
            layout.label(text="Weapon unavailable", icon='INFO')
        layout.separator()
        layout.operator('cs2_sticker.editor_view', text="Close Editor", icon='X').action = 'CLOSE'


_classes = (CS2_OT_sticker_open_editor, CS2_OT_sticker_editor_view, CS2_PT_sticker_editor)


@persistent
def _clear_windows(_):
    _editors.clear()


def register():
    for cls in _classes:
        bpy.utils.register_class(cls)
    bpy.app.handlers.load_pre.append(_clear_windows)


def unregister():
    bpy.app.handlers.load_pre.remove(_clear_windows)
    for ptr, entry in tuple(_editors.items()):
        _close(ptr, entry[0])
    for cls in reversed(_classes):
        bpy.utils.unregister_class(cls)
