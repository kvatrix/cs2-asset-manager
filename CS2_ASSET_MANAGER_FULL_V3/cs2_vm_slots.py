"""Scene-local Viewmodel selection. The original RNA path stays valid for old scenes."""
import bpy


_labels = {}
_selection_owner = object()


def _numbered(scene):
    yield 0, scene.cs2_vm
    for i, vm in enumerate(getattr(scene, 'cs2_vm_more', ()), 1):
        if not vm.get('retired'):
            yield i, vm


def instances(scene):
    for _, vm in _numbered(scene):
        yield vm


def _index(scene):
    # Blender 5 separates RNA storage from ID properties. Use a distinct key
    # so enum callbacks can read the index without recursing into _choices.
    return scene.get('cs2_vm_index', 0)


def _set_index(scene, value):
    scene['cs2_vm_index'] = value


def active(scene):
    i = _index(scene)
    if 0 < i <= len(getattr(scene, 'cs2_vm_more', ())):
        return scene.cs2_vm_more[i - 1]
    return scene.cs2_vm


def _choices(scene, context):
    result = []
    for i, vm in _numbered(scene):
        if not i and not vm.parts and scene.cs2_vm_more and _index(scene):
            continue
        camera = vm.bound or vm.camera or scene.camera
        label = "New Viewmodel"
        if vm.rig:
            model = vm.rig.name.split('/')[-1].split('.vmdl')[0].removeprefix('weapon_')
            label = vm.get('model_title') or model
        result.append((f"VM_{i}", f"{i+1} · {label}", camera.name if camera else "No camera", i))
    # Dynamic enum strings are borrowed by Blender.
    _labels[scene.session_uid] = result
    return result


def _select(scene, context):
    vm = active(scene)
    if context and context.scene == scene and context.mode == 'OBJECT' and vm.rig:
        from .cs2_viewmodel import _select_model
        _select_model(context, vm.rig)
    if context and context.window_manager:
        _redraw(context, scene)


def _redraw(context, scene):
    from . import cs2_vm_clips
    cs2_vm_clips.follow_instance(context, active(scene))
    for win in context.window_manager.windows:
        if win.scene == scene:
            for area in win.screen.areas:
                if area.type == 'VIEW_3D':
                    area.tag_redraw()


def _follow_selection():
    """Follow actual changes of the active part, never frame or pose updates.
    Bypass the enum's update callback: it would select the weapon even when
    the artist clicked a glove or a controller, and lose multi-selection.
    """
    context = bpy.context
    scene = context.scene
    if not scene or not scene.cs2_vm_more or not scene.is_editable:
        return
    obj = context.view_layer.objects.active
    if not obj or not obj.select_get():
        return
    for index, vm in _numbered(scene):
        if vm.root and (any(part.object == obj for part in vm.parts)
                        or any(shot.target == obj for shot in vm.shots)):
            if _index(scene) != index:
                _set_index(scene, index)
                _redraw(context, scene)
            break


@bpy.app.handlers.persistent
def _subscribe(*_args):
    bpy.msgbus.clear_by_owner(_selection_owner)
    bpy.msgbus.subscribe_rna(key=(bpy.types.LayerObjects, 'active'), owner=_selection_owner,
                             args=(), notify=_follow_selection, options={'PERSISTENT'})


class CS2VM_OT_new_slot(bpy.types.Operator):
    """Set up another independent Viewmodel on the same camera"""
    bl_idname = "cs2_vm.new_slot"
    bl_label = "Add Viewmodel"
    bl_options = {'UNDO'}

    @classmethod
    def poll(cls, context):
        return context.mode == 'OBJECT' and active(context.scene).root is not None

    def execute(self, context):
        scene = context.scene
        current = active(scene)
        camera = current.bound or scene.camera
        # Reuse an unfinished setup rather than accumulating empty slots.
        index = next((i for i, vm in _numbered(scene) if not vm.parts), None)
        if index is None:
            scene.cs2_vm_more.add()
            index = len(scene.cs2_vm_more)
        if not index:
            _set_index(scene, 0)
        scene.cs2_vm_slot = f"VM_{index}"
        vm = active(scene)
        vm.camera = camera
        return {'FINISHED'}


def removed(scene):
    index = _index(scene)
    if index:
        # Blender keys PropertyGroup members by numeric RNA path, even if
        # named. Removing a middle entry would redirect the next rig's keys.
        more = scene.cs2_vm_more
        more[index - 1]['retired'] = True
        more[index - 1].camera = None
        while more and more[-1].get('retired'):
            more.remove(len(more) - 1)
    elif scene.cs2_vm_more:
        scene.property_unset('cs2_vm')
    choices = [i for i, vm in _numbered(scene) if vm.parts]
    target = min(choices, key=lambda x: abs(x - index)) if choices else 0
    if not target:
        _set_index(scene, 0)
    scene.cs2_vm_slot = f"VM_{target}"


def draw(layout, context):
    scene = context.scene
    vm = active(scene)
    if not vm.root and not scene.cs2_vm_more:
        return
    row = layout.row(align=True)
    row.prop(scene, 'cs2_vm_slot', text="")
    if vm.root:
        row.operator("cs2_vm.new_slot", icon='ADD', text="")
        actions = layout.row(align=True)
        actions.operator("cs2_vm.copy_settings", icon='COPYDOWN')
        actions.operator("cs2_vm.paste_settings", icon='PASTEDOWN')
    else:
        row.operator("cs2_vm.control", icon='X', text="").command = 'REMOVE'


def register(vm_type):
    bpy.utils.register_class(CS2VM_OT_new_slot)
    bpy.types.Scene.cs2_vm_more = bpy.props.CollectionProperty(type=vm_type)
    bpy.types.Scene.cs2_vm_slot = bpy.props.EnumProperty(
        name="Viewmodel", items=_choices, get=_index, set=_set_index, update=_select, options=set(),
        description="Choose the Viewmodel to edit; all instances stay in the scene")
    _subscribe()
    bpy.app.handlers.load_post.append(_subscribe)


def unregister():
    bpy.msgbus.clear_by_owner(_selection_owner)
    bpy.app.handlers.load_post.remove(_subscribe)
    del bpy.types.Scene.cs2_vm_slot
    del bpy.types.Scene.cs2_vm_more
    bpy.utils.unregister_class(CS2VM_OT_new_slot)
    _labels.clear()
