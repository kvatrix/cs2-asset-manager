"""Viewmodel gloves and optional local MultiRig finishes."""
from pathlib import Path
import re

import bpy
from . import cs2_vm_slots as vm_slots
from bpy.props import BoolProperty, CollectionProperty, FloatProperty, IntProperty, PointerProperty, StringProperty

from . import cs2_anim, cs2_skins, game_assets


_LIBRARY = "CS2_MultiRig_V2.blend"
_templates = {}
_FAMILIES = {
    'glove_bloodhound': "Bloodhound",
    'glove_brokenfang': "Broken Fang",
    'glove_handwrap': "Hand Wraps",
    'glove_hydra': "Hydra Gloves",
    'glove_motorcycle': "Moto Gloves",
    'glove_slick': "Driver Gloves",
    'glove_specialist': "Specialist Gloves",
    'glove_sporty': "Sport Gloves",
}
_HARD_KNUCKLE = {'glove_hardknuckle': "Classic", 'glove_hardknuckle_black': "Black"}
_PLAIN = {'bare_arms': "Bare Arms", 'glove_fingerless': "Fingerless", 'glove_fullfinger': "Full Finger"}


def _library():
    prefs = cs2_anim.prefs()
    folders = []
    if prefs.gloves_base_path:
        arms = Path(bpy.path.abspath(prefs.gloves_base_path))
        folders.extend((arms.parent, arms.parent / '1 view', arms.parent.parent / '1 view'))
    if prefs.assets_root:
        root = Path(bpy.path.abspath(prefs.assets_root))
        folders.extend((root / '1 view', root))
    for folder in folders:
        path = folder / _LIBRARY
        if path.is_file():
            return str(path)
    raise ValueError(f"Check the gloves path: {_LIBRARY} not found")


def finish_library():
    # Game determines the rig and mesh source, not the optional shader library.
    try:
        return _library()
    except ValueError:
        return None


def _compatible(glove_id, name):
    if glove_id in _HARD_KNUCKLE:
        return name in _HARD_KNUCKLE and name != glove_id
    return glove_id in _FAMILIES and name.startswith(_FAMILIES[glove_id] + " | ")


def _title(name):
    return _HARD_KNUCKLE.get(name, name.partition(" | ")[2]) if name else "Default"


def preview_path(glove_id, name):
    stem = re.sub('[^a-z0-9]+', '_', _title(name).lower()).strip('_')
    return Path(__file__).parent / "previews" / "glove_skins" / f"{glove_id}_{stem}.png"


def _category(family):
    return _FAMILIES.get(family, "Standard").removesuffix(" Gloves")


def _label(family, name):
    if name:
        return _title(name)
    if family in _HARD_KNUCKLE:
        return "Hard Knuckle " + _HARD_KNUCKLE[family]
    return _PLAIN.get(family, _category(family) + " Default")


def gallery(*, world=False):
    """Only read the library directory here; load shaders on selection."""
    entries, icons = [], {}
    names = []
    library = finish_library()
    if library:
        with bpy.data.libraries.load(library) as (src, _):
            names = sorted(src.materials)
    for family in (_FAMILIES if world else [*_PLAIN, *_FAMILIES, *_HARD_KNUCKLE]):
        finishes = [n for n in names if _compatible(family, n)] if family in _FAMILIES else []
        for name in ['', *finishes]:
            key = family + ':' + name
            image = preview_path(family, name)
            if not image.is_file():
                raise ValueError(f"Missing glove preview: {image.name}")
            entries.append((key, _label(family, name), _category(family)))
            icons[key] = str(image)
    return entries, icons


def _selected_finish(vm, mesh):
    if mesh:
        return mesh.cs2_vm_glove_skin
    return vm.glove_finish if vm.glove_finish and finish_library() else ''


def current_key(vm):
    from . import cs2_viewmodel as view
    mesh = view._hands(vm)
    family = view._glove_id(mesh) if mesh else vm.gloves
    name = _selected_finish(vm, mesh)
    if name in _HARD_KNUCKLE:
        family, name = name, ''
    return family + ':' + name


def _material(glove_id, name):
    if not _compatible(glove_id, name):
        raise ValueError("Select a skin for the current gloves")
    library = finish_library()
    if not library:
        raise ValueError("Choose default gloves or set the local MultiRig library in Preferences")
    # Browsing back to a finish should not reopen the whole .blend library.
    # Keep only IDs: undo, file loads and orphan cleanup can free the material.
    key = (library, Path(library).stat().st_mtime_ns, name)
    saved, uid = _templates.get(key, ('', 0))
    mat = bpy.data.materials.get(saved)
    if not mat or mat.session_uid != uid or mat.users:
        with bpy.data.libraries.load(library, link=False, reuse_local_id=True) as (src, dst):
            if name not in src.materials:
                raise ValueError(f"Skin missing from {_LIBRARY}: {name}")
            dst.materials = [name]
        mat = dst.materials[0]
    if not mat or not mat.node_tree:
        raise ValueError(f"Could not load {name}")
    for node in mat.node_tree.nodes:
        if node.type == 'TEX_IMAGE':
            image = node.image
            if not image or not (image.packed_file or Path(image.filepath_from_user()).is_file()):
                raise ValueError(f"Missing texture: {image.filepath if image else node.name}")
    if glove_id in _FAMILIES:
        _templates[key] = (mat.name, mat.session_uid)
    return mat


class CS2VMGloveSlot(bpy.types.PropertyGroup):
    index: IntProperty()
    original: PointerProperty(type=bpy.types.Material)
    object_link: BoolProperty()


def _indices(mesh, glove_id):
    if not mesh or mesh.type != 'MESH':
        return ()
    if glove_id in _FAMILIES:
        names = {glove_id + '_left', glove_id + '_right'}
    elif glove_id in _HARD_KNUCKLE:
        # The Game viewmodel exports the black material for both variants.
        return tuple(i for i, mat in enumerate(mesh.data.materials)
                     if mat and mat.name.split('.')[0] in _HARD_KNUCKLE)
    else:
        return ()
    # Slot order varies between Local and Game, even for the same family.
    slots = {mat.name.split('.')[0]: i for i, mat in enumerate(mesh.data.materials) if mat}
    if names <= slots.keys():
        return tuple(sorted(slots[n] for n in names))
    if _compatible(glove_id, mesh.cs2_vm_glove_skin) and len(_finish_slots(mesh)) == 2:
        return tuple(s.index for s in mesh.cs2_vm_glove_slots)
    return ()


def ensure_hard_knuckle(mesh, glove_id):
    """Resolve the requested default after glTF import or a cached append."""
    if glove_id not in _HARD_KNUCKLE:
        return
    indices = _indices(mesh, glove_id)
    if len(indices) != 1:
        raise ValueError("Missing or ambiguous Hard Knuckle material slot")
    slot = mesh.material_slots[indices[0]]
    original = slot.material
    if not original or not original.node_tree:
        raise ValueError("Missing Hard Knuckle material")
    source = original.name.split('.')[0]
    if source == glove_id:
        return
    if source not in _HARD_KNUCKLE:
        raise ValueError("The Hard Knuckle material has been replaced")

    # The two VMATs share normal, metalness and AO. Read the actual g_tColor
    # reference instead of guessing its compiled texture hash. Keep the cached
    # material and any other hands using the same mesh untouched.
    path = f'characters/models/shared/arms/glove_hardknuckle/materials/{glove_id}.vmat'
    try:
        texture = cs2_skins._material_params(path)['textures']['g_tColor']
        image = cs2_skins.load_image(cs2_skins.texture_file(texture))
        if not image:
            raise ValueError(f"Missing texture: {texture}")
    except (KeyError, OSError, RuntimeError, ValueError) as exc:
        if not finish_library():
            raise ValueError(f"Cannot load Hard Knuckle {_HARD_KNUCKLE[glove_id]}: {exc}") from exc
        mat = _material(source, glove_id)
    else:
        color = next((n for n in original.node_tree.nodes
                      if n.type == 'TEX_IMAGE' and n.label == 'BASE COLOR'), None)
        if not color:
            raise ValueError("Missing Hard Knuckle base color node")
        mat = original.copy()
        mat.name = glove_id
        mat.node_tree.nodes[color.name].image = image
    slot.link = 'OBJECT'
    slot.material = mat


def _assign(mesh, glove_id, name, mat):
    indices = _indices(mesh, glove_id)
    if not indices or not mesh.is_editable:
        raise ValueError("The original glove slots are unavailable")
    backup = mesh.cs2_vm_glove_slots
    if backup and tuple(b.index for b in backup) != indices:
        raise ValueError("Glove slots changed; restore their original order first")
    if mat:
        # MultiRig uses the glTF render UV directly, including negative U on
        # the right hand. Preserve its REPEAT, pattern mappings and normals.
        uv = mesh.data.uv_layers
        if not uv or ('UVMap' in uv and not uv['UVMap'].active_render):
            raise ValueError("Set the original glove UV map as the render UV")
        if not backup:
            for i in indices:
                slot = mesh.material_slots[i]
                saved = backup.add()
                saved.index = i
                saved.object_link = slot.link == 'OBJECT'
                if saved.object_link:
                    saved.original = slot.material
        for i in indices:
            slot = mesh.material_slots[i]
            slot.link = 'OBJECT'
            slot.material = mat
    else:
        for saved in backup:
            slot = mesh.material_slots[saved.index]
            if slot.link == 'OBJECT':
                slot.material = saved.original
                if not saved.object_link:
                    slot.link = 'DATA'
        backup.clear()
    mesh.cs2_vm_glove_skin = name


def transfer(old_mesh, new_mesh, glove_id):
    """Keep the live shader (including edits) but use the new hands' defaults."""
    copy_settings(old_mesh, new_mesh)
    name = old_mesh.cs2_vm_glove_skin
    if not _compatible(glove_id, name):
        return
    targets = _finish_slots(old_mesh)
    if targets:
        _assign(new_mesh, glove_id, name, targets[0].material)
    elif finish_library():
        apply(new_mesh, glove_id, name)


def copy_settings(old, new):
    new.cs2_vm_glove_seed = old.cs2_vm_glove_seed
    new.cs2_vm_glove_wear = old.cs2_vm_glove_wear


def _controls(mat):
    """Find the material instance sockets, never modify the shared shader graph."""
    if not mat or not mat.node_tree:
        return None, None, None
    group = pattern = damage = None
    for node in mat.node_tree.nodes:
        if node.type == 'GROUP' and 'Damage Amount' in node.inputs:
            group = node
        elif node.type == 'TEX_IMAGE' and node.label in {'g_tPattern', 'g_tGrunge1'}:
            # Hydra and Moto leave the wear mapping itself unlabeled.
            links = node.inputs['Vector'].links
            if links and links[0].from_node.type == 'MAPPING':
                if node.label == 'g_tPattern':
                    pattern = links[0].from_node
                else:
                    damage = links[0].from_node
    return group, pattern, damage


def _tune(mat, mesh):
    group, pattern, damage = _controls(mat)
    if not group:
        raise ValueError("Missing MultiRig damage shader")
    wear = mesh.cs2_vm_glove_wear
    group.inputs['Damage Amount'].default_value = wear
    # MultiRig clamps each channel with Minimum; some editions even ship
    # completely disabled. Respect individual disabled channels when possible.
    factors = [socket for channel in ('Color', 'Roughness', 'Normal')
               if (socket := group.inputs.get('Grunge ' + channel + ' Factor'))]
    muted = not any(socket.default_value for socket in factors)
    for socket in factors:
        if muted or socket.default_value > 0:
            socket.default_value = 1.

    seed = mesh.cs2_vm_glove_seed
    rng = cs2_skins.RandomStream(seed)
    for node in (pattern, damage):
        # Seed zero restores the authored UVs. Keep each finish's original
        # scale, rotation, and the independent mappings of its fabric details.
        dx, dy = rng.uniform(0., 1.), rng.uniform(0., 1.)
        if node:
            location = node.inputs['Location'].default_value
            if 'vm_uv_origin' not in node:
                node['vm_uv_origin'] = list(location)
            x, y, z = node['vm_uv_origin']
            location[:] = (x + dx, y + dy, z) if seed else (x, y, z)
    mat['cs2_vm_finish'] = True


def _finish_slots(mesh):
    """Use the assigned pair even if the underlying glTF materials were renamed."""
    slots = mesh.cs2_vm_glove_slots
    name = mesh.cs2_vm_glove_skin
    if not name or len(slots) != (1 if name in _HARD_KNUCKLE else 2):
        return ()
    if any(not 0 <= s.index < len(mesh.material_slots) for s in slots):
        return ()
    targets = [mesh.material_slots[s.index] for s in slots]
    mat = targets[0].material
    if not mat or any(s.link != 'OBJECT' or s.material != mat for s in targets):
        return ()
    return targets if name in _HARD_KNUCKLE or _controls(mat)[0] else ()


def _update_settings(mesh, context):
    targets = _finish_slots(mesh)
    if not targets:
        return
    mat = targets[0].material
    if mesh.cs2_vm_glove_skin in _HARD_KNUCKLE:
        return
    # First edit of a 2.7 scene, or of a duplicated pair of hands.
    if not mat.get('cs2_vm_finish') or mat.users > len(targets):
        mat = mat.copy()
        for slot in targets:
            slot.link = 'OBJECT'
            slot.material = mat
    _tune(mat, mesh)


def apply(mesh, glove_id, name):
    mat = _material(glove_id, name) if name else None
    if mat and glove_id in _FAMILIES:
        mat = mat.copy()
        _tune(mat, mesh)
    _assign(mesh, glove_id, name, mat)
    if not name:
        ensure_hard_knuckle(mesh, glove_id)


class CS2VM_OT_glove_skin(bpy.types.Operator):
    bl_idname = "cs2_vm.glove_skin"
    bl_label = "Apply Glove Skin"
    bl_options = {'UNDO'}

    target: StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    glove_id: StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    skin: StringProperty(options={'HIDDEN', 'SKIP_SAVE'})

    @classmethod
    def description(cls, context, properties):
        return f"Apply {properties.skin}" if properties.skin else "Restore the original glove materials"

    def execute(self, context):
        mesh = context.scene.objects.get(self.target)
        try:
            if not _indices(mesh, self.glove_id):
                raise ValueError("Viewmodel gloves have changed")
            apply(mesh, self.glove_id, self.skin)
            vm_slots.active(context.scene).glove_finish = self.skin
        except (OSError, RuntimeError, ValueError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


def _button(layout, target, glove_id, name, text, icon):
    op = layout.operator(CS2VM_OT_glove_skin.bl_idname, text=text, icon=icon)
    op.target, op.glove_id, op.skin = target, glove_id, name


class CS2VM_OT_select_gloves(bpy.types.Operator):
    bl_idname = "cs2_vm.select_gloves"
    bl_label = "Select Gloves"
    bl_options = {'UNDO', 'INTERNAL'}
    glove_id: StringProperty(options={'SKIP_SAVE'})
    skin: StringProperty(options={'SKIP_SAVE'})

    @game_assets.deferred
    def execute(self, context):
        from . import cs2_viewmodel as view
        vm = vm_slots.active(context.scene)
        mesh = view._hands(vm)
        family, name = self.glove_id, self.skin
        try:
            if family not in {*_PLAIN, *_HARD_KNUCKLE, *_FAMILIES} or (name and not _compatible(family, name)):
                raise ValueError("Select a compatible glove finish")
            if family == 'bare_arms':
                game_assets.bare_arms()
            if name and not finish_library():
                raise ValueError("Reopen Gloves to choose an available finish")
            if mesh:
                if view._glove_id(mesh) != family:
                    view.replace_gloves(context, vm, mesh, family, name)
                elif name != mesh.cs2_vm_glove_skin or (name and not _finish_slots(mesh)):
                    apply(mesh, family, name)
                elif not name:
                    ensure_hard_knuckle(mesh, family)
            vm.gloves, vm.glove_finish = family, name
        except game_assets.Pending:
            raise
        except (OSError, RuntimeError, ValueError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class CS2VM_OT_choose_glove_skin(bpy.types.Operator):
    bl_idname = "cs2_vm.choose_glove_skin"
    bl_label = "Glove Skin"
    bl_description = "Browse rendered previews of all glove models and skins"

    def execute(self, context):
        from . import cs2_browser
        try:
            entries, icons = gallery()
            return cs2_browser.open_wearable(context, cs2_browser.GLOVES, entries, icons)
        except (OSError, RuntimeError, ValueError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}


def draw(layout, context, mesh, glove_id):
    row = layout.row(align=True)
    name = _selected_finish(vm_slots.active(context.scene), mesh)
    row.operator(CS2VM_OT_choose_glove_skin.bl_idname,
                 text=f"Gloves: {_label(glove_id, name)}", icon='FILE_IMAGE')
    if name and mesh:
        _button(row, mesh.name, glove_id, "", "", 'X')
        draw_settings(layout, context, mesh, glove_id)


def draw_settings(layout, context, mesh, glove_id):
    if mesh.cs2_vm_glove_skin:
        targets = _finish_slots(mesh)
        if targets and glove_id in _FAMILIES:
            group, pattern, damage = _controls(targets[0].material)
            col = layout.column(align=True)
            if group:
                col.prop(mesh, "cs2_vm_glove_wear", slider=True,
                         text=f"Wear: {cs2_skins.wear_name(mesh.cs2_vm_glove_wear)}")
            if pattern or damage:
                col.prop(mesh, "cs2_vm_glove_seed", text="Pattern Seed" if pattern else "Wear Seed")
        # Solid texture mode only shows a detail map, not the layered shader.
        space = context.space_data
        if space and space.type == 'VIEW_3D' and space.shading.type in {'SOLID', 'WIREFRAME'}:
            layout.prop_enum(space.shading, "type", 'MATERIAL', text="Material Preview", icon='SHADING_TEXTURE')


_classes = (CS2VMGloveSlot, CS2VM_OT_glove_skin, CS2VM_OT_select_gloves, CS2VM_OT_choose_glove_skin)


def register():
    for cls in _classes:
        bpy.utils.register_class(cls)
    bpy.types.Object.cs2_vm_glove_slots = CollectionProperty(type=CS2VMGloveSlot)
    bpy.types.Object.cs2_vm_glove_skin = StringProperty(name="Glove Skin", options=set())
    bpy.types.Object.cs2_vm_glove_seed = IntProperty(
        name="Pattern Seed", min=0, max=1000, default=0, options=set(), update=_update_settings,
        description="Shift the pattern and wear textures. Zero restores the MultiRig mapping")
    bpy.types.Object.cs2_vm_glove_wear = FloatProperty(
        name="Wear", min=0., max=1., default=0.06, precision=4, options=set(), update=_update_settings,
        description="Damage amount in the glove material")


def unregister():
    _templates.clear()
    del bpy.types.Object.cs2_vm_glove_wear
    del bpy.types.Object.cs2_vm_glove_seed
    del bpy.types.Object.cs2_vm_glove_skin
    del bpy.types.Object.cs2_vm_glove_slots
    for cls in reversed(_classes):
        bpy.utils.unregister_class(cls)
