"""Replace only the selected world agent's glove geometry and material slots."""
from contextlib import contextmanager

import bpy
from bpy.props import StringProperty
from mathutils import Matrix

from . import cs2_anim as anim, cs2_vm_gloves as gloves, game_assets


FAMILY = 'cs2_agent_gloves'
ORIGINAL = 'cs2_original_gloves'
ORIGINAL_SLOTS = 'cs2_original_glove_slots'


def is_glove(obj):
    if obj.type != 'MESH':
        return False
    names = (obj.name + ' ' + obj.data.name).lower()
    return bool(obj.get(FAMILY)) or 'default_gloves' in names or 'w_glove_' in names or (
        'glove_' in names and '.worldmodel' in names)


def _mesh(skeleton):
    if not skeleton:
        return None
    matches = [obj for obj in skeleton.children if is_glove(obj) and
               any(m.type == 'ARMATURE' and m.object == skeleton for m in obj.modifiers)]
    return matches[0] if len(matches) == 1 else None


def _selected(context):
    if context.mode not in {'OBJECT', 'POSE'}:
        return None
    return anim.selection.character(context)[1]


def _destination(context, name=''):
    skeleton = _selected(context)
    if not skeleton or (name and name != skeleton.name):
        raise ValueError("Select the agent and reopen Change Gloves")
    obj = _mesh(skeleton)
    if not obj:
        raise ValueError("This agent needs a separate glove mesh")
    if not obj.is_editable or not skeleton.is_editable:
        raise ValueError("Make the agent local before changing gloves")
    return skeleton, obj


def current_key(skeleton):
    obj = _mesh(skeleton)
    return obj.get(FAMILY) + ':' + obj.cs2_vm_glove_skin if obj and obj.get(FAMILY) else ''


@contextmanager
def _keep_pose(context, skeleton):
    """A glTF append can re-evaluate active actions, including the stock eye_test.
    Restore changed inputs without converting the user's Euler or quaternion values.
    """
    rig, _ = anim.find_character(context, skeleton)
    channels = []
    for arm in {rig, skeleton}:
        if not arm or not arm.animation_data:
            continue
        for pb in arm.pose.bones:
            rotation = {'QUATERNION': 'rotation_quaternion', 'AXIS_ANGLE': 'rotation_axis_angle'}.get(
                pb.rotation_mode, 'rotation_euler')
            for name in ('location', rotation, 'scale'):
                channels.append((pb, name, tuple(getattr(pb, name))))
    try:
        yield
    finally:
        if channels:
            context.view_layer.update()
            for pb, name, value in channels:
                if tuple(getattr(pb, name)) != value:
                    setattr(pb, name, value)
            context.view_layer.update()


@contextmanager
def _import(context, path):
    """Keep glTF selection changes and temporary armatures outside the character."""
    layer = context.view_layer
    selected, active = list(context.selected_objects), context.active_object
    pose = context.mode == 'POSE'
    if pose:
        bpy.ops.object.mode_set(mode='OBJECT')
    before = set(bpy.data.objects)
    try:
        anim.pkg().import_gltf(path)
        parts = set(bpy.data.objects) - before
        models = [o for o in parts if o.type == 'MESH']
        if len(models) != 1 or models[0].parent not in parts or models[0].parent.type != 'ARMATURE':
            raise ValueError("Expected one rigged world glove mesh")
        yield models[0]
    finally:
        parts = set(bpy.data.objects) - before
        data = {o.data for o in parts if o.type in {'MESH', 'ARMATURE'}}
        for obj in parts:
            bpy.data.objects.remove(obj, do_unlink=True)
        for block in data:
            if not block.users:
                collection = bpy.data.meshes if isinstance(block, bpy.types.Mesh) else bpy.data.armatures
                collection.remove(block)
        for obj in selected:
            obj.select_set(True)
        layer.objects.active = active
        if pose:
            bpy.ops.object.mode_set(mode='POSE')
        layer.update()


def _prepare(context, source, skeleton, family):
    if not gloves._indices(source, family):
        raise ValueError("Missing world glove material slots")
    for group in source.vertex_groups:
        group.name = group.name.lower()
    # Local fingertips and Moto's game-only attachment groups have weighted
    # vertices. Merge them into the corresponding deform bones on the agent.
    helpers = {}
    for group in source.vertex_groups:
        if group.name.startswith('finger_') and group.name.endswith('_end'):
            finger, side = group.name[:-4].rsplit('_', 1)
            target = f'{finger}_2_{side}'
        elif group.name in ('attachhand_l', 'attachhand_r'):
            target = 'hand_' + group.name[-1]
        else:
            continue
        if target in source.vertex_groups:
            helpers[group.index] = source.vertex_groups[target]
    if helpers:
        for vertex in source.data.vertices:
            moved = [(helpers[w.group], w.weight) for w in vertex.groups if w.group in helpers and w.weight]
            for group, value in moved:
                group.add([vertex.index], value, 'ADD')
        for i in sorted(helpers, reverse=True):
            source.vertex_groups.remove(source.vertex_groups[i])
    names = set(source.vertex_groups.keys())
    if not {'hand_l', 'hand_r'} <= names or not names <= set(skeleton.data.bones.keys()):
        raise ValueError("Glove weights do not match this skeleton")
    # glTF bakes the scene unit into vertex positions. The agent stores it
    # on the armature object; its mesh coordinates remain in Source inches.
    unit = context.scene.unit_settings.scale_length
    if unit != 1.0:
        source.data.transform(Matrix.Scale(unit, 4))


def _swap(obj, data, family, source=None):
    """Keep the original object, so modifiers, selection, visibility keys and collections survive."""
    old = obj.data
    if ORIGINAL not in obj:
        obj[ORIGINAL] = old
        obj[ORIGINAL_SLOTS] = {str(i): s.material or False for i, s in enumerate(obj.material_slots)
                               if s.link == 'OBJECT'}
    for slot in obj.material_slots:
        if slot.link == 'OBJECT':
            slot.material = None
            slot.link = 'DATA'
    obj.cs2_vm_glove_slots.clear()
    obj.cs2_vm_glove_skin = ''
    obj.data = data
    if family:
        obj[FAMILY] = family
        if source and source.cs2_vm_glove_skin:
            gloves.transfer(source, obj, family)
    else:
        for index, mat in obj[ORIGINAL_SLOTS].items():
            if int(index) < len(obj.material_slots):
                slot = obj.material_slots[int(index)]
                slot.link = 'OBJECT'
                slot.material = mat or None
        for key in (FAMILY, ORIGINAL, ORIGINAL_SLOTS):
            del obj[key]
    if not old.users:
        bpy.data.meshes.remove(old)
    obj.update_tag()


def equip(context, skeleton, obj, family, skin):
    if family == 'ORIGINAL':
        if obj.get(ORIGINAL):
            _swap(obj, obj[ORIGINAL], '')
        return
    if family not in gloves._FAMILIES or (skin and not gloves._compatible(family, skin)):
        raise ValueError("Choose third-person gloves and a matching finish")
    if obj.get(FAMILY) == family:
        if obj.cs2_vm_glove_skin != skin or (skin and not gloves._finish_slots(obj)):
            gloves.apply(obj, family, skin)
        return
    # Resolve first: an uncached game export may defer, fail or be cancelled.
    path = anim.pkg().get_gloves_file_path(family)
    with _keep_pose(context, skeleton), _import(context, path) as source:
        _prepare(context, source, skeleton, family)
        if skin:
            gloves.copy_settings(obj, source)
            gloves.apply(source, family, skin)
        _swap(obj, source.data, family, source)


def manual_pair(context):
    """Compatibility with the old operator for an already imported pair of world gloves."""
    if context.mode != 'OBJECT' or len(context.selected_objects) != 2:
        return None
    rig = next((o for o in context.selected_objects if o.type == 'ARMATURE'), None)
    loose = next((o for o in context.selected_objects if is_glove(o) and not o.parent), None)
    if not rig or not loose:
        return None
    skeleton = anim.find_character(context, rig)[1]
    family = next((key for key in gloves._FAMILIES if gloves._indices(loose, key)), None)
    if family and _mesh(skeleton) and not any(m.type == 'ARMATURE' and m.object for m in loose.modifiers):
        return loose, skeleton, family
    return None


def equip_manual(context):
    source, skeleton, family = manual_pair(context)
    _, obj = _destination(context, skeleton.name)
    temp = source.copy()
    temp.data = source.data.copy()
    try:
        _prepare(context, temp, skeleton, family)
        _swap(obj, temp.data, family, temp)
    finally:
        data = temp.data
        bpy.data.objects.remove(temp)
        if not data.users:
            bpy.data.meshes.remove(data)


class AM_OT_equip_gloves(bpy.types.Operator):
    bl_idname = "am.equip_gloves"
    bl_label = "Equip Gloves"
    bl_options = {'UNDO', 'INTERNAL'}
    glove_id: StringProperty(options={'SKIP_SAVE'})
    skin: StringProperty(options={'SKIP_SAVE'})
    target: StringProperty(options={'SKIP_SAVE'})

    @classmethod
    def description(cls, context, properties):
        if properties.glove_id == 'ORIGINAL':
            return "Restore the original gloves and materials"
        return "Put these gloves on the selected agent"

    @classmethod
    def poll(cls, context):
        if not _mesh(_selected(context)):
            cls.poll_message_set("Select an agent with separate gloves")
            return False
        return True

    @game_assets.deferred
    def execute(self, context):
        skeleton, obj = _destination(context, self.target)
        self.target = skeleton.name
        equip(context, skeleton, obj, self.glove_id, self.skin)
        return {'FINISHED'}


class AM_OT_choose_agent_gloves(bpy.types.Operator):
    bl_idname = "am.choose_agent_gloves"
    bl_label = "Change Gloves"
    bl_description = "Choose gloves and a finish for the selected agent"

    @classmethod
    def poll(cls, context):
        return AM_OT_equip_gloves.poll(context)

    def execute(self, context):
        from . import cs2_browser
        try:
            skeleton, _ = _destination(context)
            entries, icons = gloves.gallery(world=True)
            return cs2_browser.open_wearable(context, cs2_browser.AGENT_GLOVES, entries, icons, agent=skeleton)
        except (ValueError, RuntimeError, OSError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}


def draw(layout, context):
    obj = _mesh(_selected(context))
    family = obj.get(FAMILY) if obj else None
    row = layout.row(align=True)
    label = "Gloves: " + gloves._label(family, obj.cs2_vm_glove_skin) if family else "Change Gloves"
    row.operator("am.choose_agent_gloves", text=label, icon='HAND')
    if family:
        row.operator("am.equip_gloves", text="", icon='LOOP_BACK').glove_id = 'ORIGINAL'
        gloves.draw_settings(layout, context, obj, family)


def register():
    bpy.utils.register_class(AM_OT_equip_gloves)
    bpy.utils.register_class(AM_OT_choose_agent_gloves)


def unregister():
    bpy.utils.unregister_class(AM_OT_choose_agent_gloves)
    bpy.utils.unregister_class(AM_OT_equip_gloves)
