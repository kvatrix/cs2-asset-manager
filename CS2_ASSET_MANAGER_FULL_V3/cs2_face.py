"""Opt-in facial controls for the Source 2 agent skeleton (Blender 5.0)."""
import re
from math import exp

import bpy
from mathutils import Matrix, Vector
from . import cs2_teeth

BOARD = "cs2_v2_face_board"
READY = "cs2_v2_face_ready"
PREFIX = "CS2 Face - "
# Order also defines the permanent rows of the viewport control board.
LABELS = ("Brow L", "Brow R", "Smile L", "Smile R", "Jaw Open", "Blink L", "Blink R")
NATIVE = {
    "blink_eyes": "Blink", "look_up_eye": "Look Up", "look_down_eye": "Look Down",
    "look_up": "Look Up", "look_down": "Look Down",
    "jawopen": "Jaw Open", "mouthsmileleft": "Smile L", "mouthsmileright": "Smile R",
    "eyeblinkleft": "Blink L", "eyeblinkright": "Blink R",
    "browouterupleft": "Brow L", "browouterupright": "Brow R",
}


def native_keys(mesh):
    keys = mesh.shape_keys
    if keys and keys.use_relative:
        for key in list(keys.key_blocks)[1:]:
            label = NATIVE.get(key.name.casefold())
            if label:
                yield label, key


def face_frame(skel):
    from . import eye_axes
    bones = skel.data.bones
    if not all(n in bones for n in ("eyeball_l", "eyeball_r", "head_0", "pelvis")):
        return None
    a, b = (bones["eyeball_" + side].head_local for side in "lr")
    span = (a - b).length
    axes = eye_axes(skel)
    if span < 1e-6 or axes is None:
        return None
    left = (a - b).normalized()
    up = (axes[1] - left * left.dot(axes[1])).normalized()
    front = left.cross(up).normalized()
    origin = (a + b) * .5
    if front.dot(origin - bones["head_0"].head_local) < 0:
        front.negate()
    return origin, left, up, front, span


def skin_slots(mesh):
    """Combined .body meshes include hats, armour, glasses and separate eye islands."""
    slots = set()
    for i, mat in enumerate(mesh.materials):
        if not mat:
            continue
        name = mat.name.lower().replace("\\", "/").rsplit("/", 1)[-1]
        if re.search(r"(?:^|_)(?:head|face)(?:[_.]|$)", name) and not any(
            t in name for t in ("mask", "helmet", "wetsuit", "hood", "goggle", "visor", "glasses", "eyewear", "lens")
        ):
            slots.add(i)
    return slots


def ramp(a, b, x):
    t = min(1., max(0., (x - a) / (b - a)))
    return t*t*(3.-2.*t)


MOUTH_VERSION = "cs2_mouth_fit_revision"
MOUTH_REVISION = 4
MOUTH_LABELS = {"Jaw Open", "Smile L", "Smile R"}


def shape_plan(obj, skel, frame, mouth_only=False, liners=None):
    """Sparse offsets in Basis space, normalized by interocular span, independent of world pose."""
    from . import EYE_DISTANCE, find_eyeballs
    mesh = obj.data
    slots = skin_slots(mesh)
    if not slots:
        return {}
    ids = {i for p in mesh.polygons if p.material_index in slots for i in p.vertices}
    origin, left, up, front, span = frame
    to_arm = skel.matrix_world.inverted_safe() @ obj.matrix_world
    to_mesh = to_arm.to_3x3().inverted_safe()
    heads = {s: skel.data.bones["eyeball_" + s].head_local for s in "lr"}
    eyes = find_eyeballs(obj, to_arm, heads, span / EYE_DISTANCE)
    for _, _, island in eyes.values():
        ids.difference_update(island)
    u, l, f = (to_mesh @ (v * span) for v in (up, left, front))
    basis = mesh.shape_keys.reference_key.data if mesh.shape_keys else mesh.vertices
    already = {label for label, _ in native_keys(mesh)}
    plan = {name: [] for name in LABELS if name not in already}
    from .cs2_mouth import fit
    from .cs2_oral_shell import native_bag
    mouth = fit(mesh, basis, ids, slots, to_arm, frame, (u, l, f), liners,
                lambda: native_bag(obj,skel,frame,slots) is not None)
    plan.update({n:v for n,v in mouth.items() if n not in already})
    if mouth_only:
        return {n:v for n,v in plan.items() if n in MOUTH_LABELS and len(v)>=4}
    from .cs2_face_surface import brow_skin
    brow_ids = brow_skin(obj, skel, frame, slots)
    if "Blink" in already:
        plan.pop("Blink L", None)
        plan.pop("Blink R", None)
    for i in ids:
        v = (to_arm @ basis[i].co - origin) / span
        x, z, y = v.dot(left), v.dot(up), v.dot(front)
        ax = abs(x)
        if ax > 1.24 or not -2.15 < z < .85 or y < -.20:
            continue
        skin = ramp(-.20, .12, y)
        side = "L" if x >= 0. else "R"

        def add(name, weight, delta):
            if name in plan and weight > .015:
                plan[name].append((i, delta * weight))

        brow = exp(-((ax-.52)/.37)**2 - ((z-.30)/.19)**2)
        if i in brow_ids:
            add("Brow " + side, brow * skin * ramp(.06, .20, z), .12*u)
        # Only synthesize lids around an identified, separate eyeball surface.
        if side.lower() in eyes:
            center, radius, _ = eyes[side.lower()]
            q = (to_arm @ basis[i].co - center) / radius
            h, d, w = q.dot(up), q.dot(front), abs(q.dot(left))
            if -.03 < h < .96 and d > .28 and w < 1.08:
                fall = (1.-ramp(.62, 1.08, w)) * (1.-ramp(.40, .96, h))
                add("Blink " + side, fall, -(max(0., h)+.20)*radius/span*u)
    return {name: points for name, points in plan.items() if len(points) >= 4}


def board_for(skel):
    return next((o for o in skel.children if o.type == 'ARMATURE' and o.get(BOARD)), None)


def make_board(context, skel, frame):
    origin, left, up, front, span = frame
    data = bpy.data.armatures.new("CS2 Face Controls")
    board = bpy.data.objects.new("Face Controls • " + skel.name.split("/")[-1], data)
    context.collection.objects.link(board)
    board[BOARD] = True
    board.parent = skel
    board.parent_type = 'BONE'
    board.parent_bone = "head_0"
    head = skel.data.bones[board.parent_bone]
    if not head.use_relative_parent:
        board.matrix_parent_inverse = (head.matrix_local @ Matrix.Translation((0., head.length, 0.))).inverted_safe()
    # A unit of control travel equals 0.40 interocular spans in the viewport.
    x, z = left, up
    mat = Matrix((x, z.cross(x), z)).transposed().to_4x4() @ Matrix.Scale(.40*span, 4)
    mat.translation = origin + span*(1.55*left + .68*up + .48*front)
    board.matrix_basis = mat
    board.show_in_front = True
    data.display_type = 'STICK'
    data.show_names = True
    return board


def add_handles(context, board, labels):
    missing = [n for n in labels if n not in board.data.bones]
    if not missing:
        return
    layer = context.view_layer
    active = layer.objects.active
    was_pose = context.mode == 'POSE'
    if was_pose:
        bpy.ops.object.mode_set(mode='OBJECT')
    selected = board.select_get()
    try:
        board.select_set(True)
        layer.objects.active = board
        # Avoid Blender's multi-object Edit Mode on any selected body armatures.
        with context.temp_override(active_object=board, object=board, selected_objects=[board],
                                   selected_editable_objects=[board]):
            bpy.ops.object.mode_set(mode='EDIT')
            try:
                for name in missing:
                    bone = board.data.edit_bones.new(name)
                    height = -LABELS.index(name)*.77
                    bone.head, bone.tail = (0., 0., height), (.52, 0., height)
                    bone.use_deform = False
            finally:
                bpy.ops.object.mode_set(mode='OBJECT')
        for name in missing:
            pb = board.pose.bones[name]
            pb.lock_location = (True, False, True)
            pb.lock_rotation = pb.lock_scale = (True, True, True)
            pb.lock_rotation_w = True
            limit = pb.constraints.new('LIMIT_LOCATION')
            limit.owner_space = 'LOCAL'
            limit.use_min_y = limit.use_max_y = True
            limit.min_y, limit.max_y = 0., 1.
            limit.use_transform_limit = True
            pb.bone.color.palette = 'THEME04'
    finally:
        board.select_set(selected)
        layer.objects.active = active
        if was_pose and active:
            bpy.ops.object.mode_set(mode='POSE')


def drive(key, board, name):
    drv = key.driver_add("value").driver
    var = drv.variables.new()
    var.name, var.type = "amount", 'SINGLE_PROP'
    var.targets[0].id = board
    var.targets[0].data_path = board.pose.bones[name].path_from_id("location") + "[1]"
    drv.expression = "min(max(amount, 0.0), 1.0)"


def update_surface(obj, skel, board, frame):
    from .cs2_face_surface import isolate_brows
    from .cs2_oral_shell import matte_material, repair, native_bag
    from .cs2_mouth import add_lining
    if obj.data.users > 1:
        obj.data = obj.data.copy()
    slots = skin_slots(obj.data)
    isolate_brows(obj, skel, frame, slots)
    keys = obj.data.shape_keys
    if not keys or PREFIX+'Jaw Open' not in keys.key_blocks:
        return True
    for i,mat in enumerate(obj.data.materials):
        if mat and (mat.get("cs2_v22_native_oral") or mat.get("cs2_v23_matte")):
            obj.data.materials[i] = matte_material()
            return True
    if repair(obj,skel,frame):
        return True
    recipes=[]
    plan=shape_plan(obj,skel,frame,mouth_only=True,liners=recipes) if frame else {}
    if not board or not recipes or not recipes[0][0]:
        return False
    split=next((m for m in obj.modifiers if m.type=='NODES' and m.name.startswith('CS2 Lip Opening')
                and m.node_group and any(n.bl_idname=='GeometryNodeSplitEdges' for n in m.node_group.nodes)),None)
    # Earlier revisions could mistake a skin-coloured inner wall for welded
    # lips and cut an already open rim (e.g. tm_leet_variantf).
    unnecessary=split and not recipes[0][2] and native_bag(obj,skel,frame,slots)
    generalist=any('ctm_st6_generalist_head' in obj.data.materials[i].name.lower() for i in slots)
    if (recipes[0][2] and not split) or generalist or unnecessary:
        # A previously stretched surface needs new upper/lower lip offsets.
        for name,values in plan.items():
            if name!='Jaw Open' and not generalist:
                continue
            key=keys.key_blocks.get(PREFIX+name)
            if key:
                for dst,src in zip(key.data,keys.reference_key.data):dst.co=src.co
                for i,delta in values:key.data[i].co+=delta
    if unnecessary:
        ng=split.node_group
        if obj.animation_data:
            for fc in list(obj.animation_data.drivers):
                if fc.data_path.startswith(split.path_from_id()+'['):
                    obj.driver_remove(fc.data_path)
        obj.modifiers.remove(split)
        if not ng.users:
            bpy.data.node_groups.remove(ng)
        return repair(obj,skel,frame)
    return add_lining(obj,skel,board,recipes[0])

class OBJECT_OT_cs2_v2_face(bpy.types.Operator):
    """Fit expression controls using the eye bones and the agent's head material"""
    bl_idname = "object.cs2_v2_auto_face_rig"
    bl_label = "Add Auto Face Rig"
    bl_options = {'REGISTER', 'UNDO'}

    refit: bpy.props.BoolProperty(default=False, options={'HIDDEN', 'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        from . import cs2_anim
        _, skel = cs2_anim.cached_armatures(context, context.active_object)
        return bool(context.mode in ('OBJECT', 'POSE') and skel and "head_0" in skel.data.bones)

    def execute(self, context):
        from . import body_meshes, character_armatures
        from .cs2_oral_shell import repair
        _, skel = character_armatures(context, context.active_object)
        frame = face_frame(skel)
        board = board_for(skel)
        plans = []
        linings = {}
        count = 0
        checked = incomplete = 0
        for obj in [o for o in body_meshes(context, skel) if not o.get("cs2_v2_mouth_interior") and not o.get(cs2_teeth.TAG)]:
            if obj.library or obj.data.library or (obj.data.shape_keys and not obj.data.shape_keys.use_relative):
                continue
            if obj.get(READY) and self.refit and 2 <= obj.get(MOUTH_VERSION,0) < MOUTH_REVISION:
                if update_surface(obj,skel,board,frame):
                    obj[MOUTH_VERSION] = MOUTH_REVISION
                    cs2_teeth.ensure(obj,skel,frame)
                else:
                    incomplete += 1
                checked += 1
                continue
            updating = bool(obj.get(READY) and self.refit and obj.get(MOUTH_VERSION,0)<2)
            if obj.get(READY) and not updating:
                count += 1
                continue
            mesh = obj.data
            recipes = []
            plan = shape_plan(obj, skel, frame, mouth_only=updating, liners=recipes) if frame else {}
            if updating and mesh.shape_keys and PREFIX+"Jaw Open" in mesh.shape_keys.key_blocks and "Jaw Open" not in plan:
                continue
            if recipes and "Jaw Open" in plan:
                linings[obj] = recipes[0]
            if mesh.shape_keys and not updating:
                plan = {n: v for n, v in plan.items() if PREFIX+n not in mesh.shape_keys.key_blocks}
            if plan or (not updating and any(native_keys(mesh))) or (updating and mesh.shape_keys and any(
                    PREFIX+n in mesh.shape_keys.key_blocks for n in ("Brow L","Brow R"))):
                plans.append((obj, plan))
        if not plans:
            if checked:
                context.view_layer.update()
                self.report({'WARNING'} if incomplete else {'INFO'}, "Brows updated; lip rim could not be fitted." if incomplete
                            else "Face rig updated.")
                return {'FINISHED'}
            if self.refit:
                self.report({'WARNING'}, "Could not identify a lip seam on this head. Existing expressions kept.")
                return {'CANCELLED'}
            self.report({'INFO'} if count else {'WARNING'}, "Face rig already exists." if count else
                        "No supported facial shapes or exposed CS2 head material on this agent.")
            return {'FINISHED'} if count else {'CANCELLED'}
        labels = {n for _, p in plans for n in p}
        if labels:
            board = board or make_board(context, skel, frame)
            add_handles(context, board, labels)
        for obj, plan in plans:
            if obj.data.users > 1:
                obj.data = obj.data.copy()
            if plan and not obj.data.shape_keys:
                obj.shape_key_add(name="Basis", from_mix=False)
            for name, points in plan.items():
                key = obj.data.shape_keys.key_blocks.get(PREFIX+name)
                if key is None:
                    key = obj.shape_key_add(name=PREFIX+name, from_mix=False)
                    drive(key, board, name)
                else:
                    import numpy as np
                    coords = np.empty(3*len(key.data), dtype=np.float32)
                    obj.data.shape_keys.reference_key.data.foreach_get("co", coords)
                    key.data.foreach_set("co", coords)
                for i, delta in points:
                    key.data[i].co += delta
            obj[READY] = True
            if self.refit:
                from .cs2_face_surface import isolate_brows
                isolate_brows(obj,skel,frame,skin_slots(obj.data))
            obj[MOUTH_VERSION] = MOUTH_REVISION
            # Welded heads require their dynamic split. Only retire the flat
            # backing when an original recessed, fully matching bag exists.
            recipe = linings.get(obj)
            use_native = (not recipe or not recipe[2]) and repair(obj, skel, frame)
            if recipe and not use_native:
                from .cs2_mouth import add_lining
                add_lining(obj, skel, board, linings[obj])
            cs2_teeth.ensure(obj,skel,frame)
        context.view_layer.update()
        self.report({'INFO'}, f"Face rig: {len(labels)} fitted controls, "
                    f"{sum(len(list(native_keys(o.data))) for o, _ in plans)} original shapes.")
        return {'FINISHED'}


class OBJECT_OT_cs2_v2_add_teeth(bpy.types.Operator):
    """Fit upper and lower teeth to this character's existing face rig"""
    bl_idname = "object.cs2_v2_add_teeth"
    bl_label = "Add Teeth"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return OBJECT_OT_cs2_v2_face.poll(context)

    def execute(self, context):
        from . import body_meshes, character_armatures
        _,skel = character_armatures(context,context.active_object)
        frame = face_frame(skel)
        for obj in body_meshes(context,skel):
            if not obj.get(READY) or obj.get(MOUTH_VERSION,0)<MOUTH_REVISION or obj.library or skel.library:
                continue
            if cs2_teeth.ensure(obj,skel,frame):
                context.view_layer.update()
                return {'FINISHED'}
            if cs2_teeth.existing(obj):
                self.report({'WARNING'}, "These teeth no longer match the generated V2.4 mesh.")
                return {'CANCELLED'}
        self.report({'WARNING'}, "Build or update a face rig with Jaw Open first.")
        return {'CANCELLED'}


class VIEW3D_PT_cs2_v2_face(bpy.types.Panel):
    bl_label = "Face Rig"
    bl_idname = "VIEW3D_PT_cs2_v2_face"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "CS2 Asset Manager"
    bl_options = {'DEFAULT_CLOSED'}

    def draw(self, context):
        from . import body_meshes, cs2_anim
        layout = self.layout
        _, skel = cs2_anim.cached_armatures(context, context.active_object)
        if not skel or "head_0" not in skel.data.bones:
            layout.label(text="Select a CS2 agent or its IK rig.", icon='ARMATURE_DATA')
            return
        meshes = [o for o in body_meshes(context, skel) if o.get(READY)]
        if not meshes:
            layout.operator("object.cs2_v2_auto_face_rig", icon='ARMATURE_DATA')
            return
        board = board_for(skel)
        if any(o.get(MOUTH_VERSION,0)<MOUTH_REVISION and o.data.shape_keys and any(
                PREFIX+n in o.data.shape_keys.key_blocks for n in LABELS) for o in meshes):
            layout.operator("object.cs2_v2_auto_face_rig", text="Update Face Rig", icon='FILE_REFRESH').refit = True
        if board:
            controls = layout.column(align=True)
            for name in LABELS:
                pb = board.pose.bones.get(name)
                if pb and any(o.data.shape_keys and PREFIX+name in o.data.shape_keys.key_blocks for o in meshes):
                    controls.prop(pb, "location", index=1, text=name)
        for obj in meshes:
            keys = list(native_keys(obj.data))
            if keys:
                layout.label(text="Original Expressions" if len(meshes) == 1 else obj.name)
                col = layout.column(align=True)
                for label, key in keys:
                    col.prop(key, "value", text=label, slider=True)
        teeth = next((child for o in meshes for child in o.children if child.get(cs2_teeth.TAG)),None)
        if teeth:
            layout.prop(skel,'["'+cs2_teeth.SHOW+'"]',text="Show Teeth")
            if teeth.get(cs2_teeth.TUNED):
                col = layout.column(align=True)
                col.active = bool(skel.get(cs2_teeth.SHOW,True))
                col.prop(skel,'["'+cs2_teeth.SCALE+'"]',text="Teeth Scale",slider=True)
                col.prop(skel,'["'+cs2_teeth.BRIGHTNESS+'"]',text="Enamel Brightness",slider=True)
            else:
                layout.operator("object.cs2_v2_add_teeth",text="Update Teeth")
        elif any(o.get(MOUTH_VERSION,0)>=MOUTH_REVISION and o.data.shape_keys and
                 PREFIX+"Jaw Open" in o.data.shape_keys.key_blocks for o in meshes):
            layout.operator("object.cs2_v2_add_teeth")


def register():
    bpy.utils.register_class(OBJECT_OT_cs2_v2_face)
    bpy.utils.register_class(OBJECT_OT_cs2_v2_add_teeth)
    bpy.utils.register_class(VIEW3D_PT_cs2_v2_face)


def unregister():
    bpy.utils.unregister_class(VIEW3D_PT_cs2_v2_face)
    bpy.utils.unregister_class(OBJECT_OT_cs2_v2_add_teeth)
    bpy.utils.unregister_class(OBJECT_OT_cs2_v2_face)
