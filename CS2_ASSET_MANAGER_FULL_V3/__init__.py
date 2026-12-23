bl_info = {
    "name": "CS2 Asset Manager V3 - Game & Local",
    "blender": (5, 0, 0),
    "category": "Object",
    "version": (3, 3, 3),
    "author": "kvatrix",
    "description": "Import assets from installed CS2 or local folders, animate characters and viewmodels",
}

import bpy
import sys
import os
import json
import bpy.utils.previews
from bpy.types import Panel, Operator
from bpy.props import EnumProperty
from bpy.props import StringProperty
from bpy.types import Operator, AddonPreferences
from bpy_extras.io_utils import ImportHelper
from mathutils import Vector, Matrix, Quaternion, Euler
import csv
from math import radians, degrees
import webbrowser
import re

from . import cs2_anim
from . import cs2_gamedata
from . import cs2_face
from . import cs2_viewmodel
from . import cs2_maza
from . import cs2_vm_slots
from . import cs2_vm_settings
from . import cs2_update
from . import game_assets
from . import cs2_legacy_agents

ADDON_NAME = __name__.partition('.')[0]


################################################################################################################
#BLENDER 5.0 COMPATIBILITY
################################################################################################################

def import_gltf(filepath, *, bone_heuristic='TEMPERANCE', agent=False):
    """glTF import that gives the same result as the Blender 3.3 importer did.

    - 3.3 used the TEMPERANCE bone heuristic by default, 5.0 defaults to BLENDER
      (different bone orientations), so it is passed explicitly.
    - 5.0 adds an icosphere bone shape and a "glTF_not_exported" collection,
      3.3 did not.
    - 3.3 always linked the imported objects to the Scene Collection, 5.0 uses the
      active collection; the weapon/knife import unlinks them from the Scene
      Collection, so the active collection is switched to it for the import.
    """
    game = game_assets.is_game_path(filepath)
    if game and game_assets.append_cached(filepath, bone_heuristic):
        return {'FINISHED'}
    view_layer = bpy.context.view_layer
    previous = view_layer.active_layer_collection
    view_layer.active_layer_collection = view_layer.layer_collection
    materials_before = set(bpy.data.materials)
    objects_before = set(bpy.data.objects) if game or agent else None
    try:
        result = bpy.ops.import_scene.gltf(filepath=filepath, bone_heuristic=bone_heuristic,
                                           import_pack_images=not game, disable_bone_shape=True)
    except Exception:
        if game:
            bpy.data.batch_remove(ids=set(bpy.data.objects) - objects_before)
        raise
    finally:
        view_layer.active_layer_collection = previous
    if agent and 'FINISHED' in result:
        # glTF bakes scene units into bone and vertex coordinates. Keep the
        # IK bind in inches and put the scene unit factor on the root only.
        unit = bpy.context.scene.unit_settings.scale_length
        if unit != 1.0:
            scale = Matrix.Scale(unit, 4)
            for obj in set(bpy.data.objects) - objects_before:
                if obj.type == 'ARMATURE':
                    obj.data.transform(scale)
                    obj.scale /= unit
                    for bone in obj.pose.bones:
                        bone.location *= unit
                elif obj.type == 'MESH':
                    obj.data.transform(scale, shape_keys=True)
            view_layer.update()
    fix_cs2_materials(set(bpy.data.materials) - materials_before)
    if game and 'FINISHED' in result:
        game_assets.store_import(filepath, bone_heuristic, set(bpy.data.objects) - objects_before)
    return result


def fix_cs2_materials(materials):
    """Fix the glTF materials Source2Viewer exports from CS2 (bugs of the 3.3 version too).

    - CS2 keeps masks, not colors, in the vertex colors (mean ~0.2 on ctm_diver /
      ctm_fbi bodies). The importer multiplies them into Base Color ("Mix Vertex
      Color", Factor 1) and into Alpha ("Mix Vertex Alpha"), which turns 70
      materials of 24 agents black (and thins out visors/hair).
    - Where CS2 uses a constant roughness (.vmat: TextureRoughness "[1 1 1]", e.g.
      ctm_fbi_v2_body_variantb) the exported ORM texture has an empty green
      channel, i.e. roughness 0, a mirror: 50 materials, mostly bodies and heads.
      In the decompiled .vmat files such a constant is 1.0 on everything but
      glasses, and real glass/visor materials do export their roughness (0.125).
    """
    empty_green = {}
    for material in materials:
        if material.node_tree is None:
            continue
        for node in material.node_tree.nodes:
            if node.bl_idname == 'ShaderNodeMix' and node.label == 'Mix Vertex Color':
                node.inputs['Factor'].default_value = 0.0
            elif node.bl_idname == 'ShaderNodeMath' and node.label == 'Mix Vertex Alpha':
                vertex_alpha = node.inputs[1]
                for link in list(vertex_alpha.links):
                    material.node_tree.links.remove(link)
                vertex_alpha.default_value = 1.0

        for node in material.node_tree.nodes:
            if node.type != 'BSDF_PRINCIPLED':
                continue
            roughness = node.inputs['Roughness']
            image = orm_green_image(roughness)
            if image is None:
                continue
            if image.name not in empty_green:
                empty_green[image.name] = channel_max(image, 1) <= 2 / 255
            if empty_green[image.name]:
                material.node_tree.links.remove(roughness.links[0])
                roughness.default_value = 1.0


def orm_green_image(socket):
    """Image wired into `socket` through Separate Color > Green (glTF ORM texture)."""
    if not socket.is_linked:
        return None
    link = socket.links[0]
    if link.from_node.type != 'SEPARATE_COLOR' or link.from_socket.name != 'Green':
        return None
    color = link.from_node.inputs[0]
    if not color.is_linked or color.links[0].from_node.type != 'TEX_IMAGE':
        return None
    return color.links[0].from_node.image


def channel_max(image, channel):
    """Largest value of one channel; 1.0 when the image has no pixels."""
    import numpy
    if image.channels <= channel or not image.size[0]:
        return 1.0
    pixels = numpy.empty(len(image.pixels), dtype=numpy.float32)
    image.pixels.foreach_get(pixels)
    return float(pixels[channel::image.channels].max())


# records 06.11: everything the add-on spawns goes to the 3D cursor, not the world origin.
# an agent armature as the glTF importer makes it (Source -> Blender axes, inches -> meters); the
# real one is kept on the armature at import (IMPORT_MATRIX_KEY), this is for older characters
AGENT_IMPORT_MATRIX = Matrix(((0.0, 0.0, 0.0254, 0.0), (-0.0254, 0.0, 0.0, 0.0), (0.0, -0.0254, 0.0, 0.0), (0.0, 0.0, 0.0, 1.0)))
IMPORT_MATRIX_KEY = "cs2_import_matrix"


def import_matrix(armature):
    m = list(armature.get(IMPORT_MATRIX_KEY, []))
    return Matrix([m[0:4], m[4:8], m[8:12], m[12:16]]) if len(m) == 16 else AGENT_IMPORT_MATRIX.copy()


def move_to_cursor(context, objects):
    """Move the imported objects to the 3D cursor (its location; the rotation stays as imported,
    like Blender's own Add menu with Align: World). Only the roots move, children follow."""
    offset = context.scene.cursor.location.copy()
    if offset.length < 1e-9:
        return
    objects = [o for o in objects if o is not None]
    names = {o.name for o in objects}
    for obj in objects:
        if obj.parent is None or obj.parent.name not in names:
            if obj.parent is None:
                obj.matrix_world = Matrix.Translation(offset) @ obj.matrix_world
    context.view_layer.update()


RIG_ROOT_BONE = "Master_CTRL"


def bind_skeleton_to_rig(skeleton, rig):
    """Fix (bug of the 3.3 version too): scaling an IK RIG stretched the character.

    The skeleton follows the rig through world-space Copy Location/Rotation, which
    carry no scale: scaling the rig object or Master_CTRL moved the bones apart
    while the body kept its size (tm_phoenix x2.5: 15% of the height off on average,
    32% at the hands). Parented to Master_CTRL, the skeleton object takes the rig's
    scale too, so the character scales, moves and turns with the rig as one piece."""
    if rig.pose.bones.get(RIG_ROOT_BONE) is None:
        return False
    if skeleton.parent == rig and skeleton.parent_type == 'BONE' and skeleton.parent_bone == RIG_ROOT_BONE:
        return False
    world = skeleton.matrix_world.copy()
    skeleton.parent = rig
    skeleton.parent_type = 'BONE'
    skeleton.parent_bone = RIG_ROOT_BONE
    bpy.context.view_layer.update()
    skeleton.matrix_world = world
    return True


POLE_HELPERS_COLLECTION = "IK RIG Helpers"


def link_pole_line_helpers(context, rig, parent_collection):
    """Fix (bug of the 3.3 version too): lines from the pole controls to the world origin.

    The pole-vector shapes in target_armature.blend are meshes whose end vertex is
    hooked to an empty that copies the elbow/knee bone, so each pole control draws
    a line to its joint. Appending only the armature leaves those shapes and empties
    outside the scene; the empties are never evaluated and the lines end at the
    origin. They are linked into a collection hidden with the eye: "Disable in
    Viewports" would stop their evaluation again.
    """
    helpers = []
    for pose_bone in rig.pose.bones:
        shape = pose_bone.custom_shape
        hooks = [m.object for m in getattr(shape, "modifiers", ()) if m.type == 'HOOK' and m.object]
        if hooks:
            helpers += [shape] + hooks
    if not helpers:
        return

    collection = bpy.data.collections.get(POLE_HELPERS_COLLECTION)
    if collection is None:
        collection = bpy.data.collections.new(POLE_HELPERS_COLLECTION)
        collection.hide_render = True
    if collection.name not in parent_collection.children:
        parent_collection.children.link(collection)
    for obj in helpers:
        if obj.name not in collection.objects:
            collection.objects.link(obj)

    layer = find_layer_collection(context.view_layer.layer_collection, collection)
    if layer is not None:
        layer.hide_viewport = True


def find_layer_collection(layer_collection, collection):
    if layer_collection.collection == collection:
        return layer_collection
    for child in layer_collection.children:
        found = find_layer_collection(child, collection)
        if found is not None:
            return found
    return None


# Blender 4.0 replaced the 32 armature layers with bone collections and converts
# old files to collections named "Layer N", so the same names are used here.
LAYER_COLLECTION_NAME = re.compile(r"Layer \d+")


def get_layer_collection(armature_data, index):
    """Bone collection standing in for armature layer `index` (0-based)."""
    name = f"Layer {index + 1}"
    collection = armature_data.collections_all.get(name)
    if collection is None:
        collection = armature_data.collections.new(name)
        # A 3.3 armature shows only the first layer by default.
        collection.is_visible = index == 0
    return collection


def set_bone_layer(armature_data, bone, index):
    """Same as `bone.layers = [i == index for i in range(32)]` in 3.3."""
    target = get_layer_collection(armature_data, index)
    for collection in list(bone.collections):
        if collection != target and LAYER_COLLECTION_NAME.fullmatch(collection.name):
            collection.unassign(bone)
    target.assign(bone)


def assign_to_visible_layers(armature_data, edit_bone):
    """3.3 put a new bone on every visible armature layer. Without layer
    collections the bone stays unassigned, which is always visible too."""
    for collection in armature_data.collections_all:
        if LAYER_COLLECTION_NAME.fullmatch(collection.name) and collection.is_visible:
            collection.assign(edit_bone)


def action_name_contains(action, text):
    """3.3's glTF importer named actions "<animation>_<object>", e.g.
    "dropped_weapons/models/ak47/...". The 5.0 importer names them "dropped" and
    keeps the object name on the action slot, so the slots are checked too."""
    names = [action.name] + [slot.name_display for slot in action.slots]
    return any(text in name.lower() for name in names)


def bone_widget_available(context):
    """The BoneWidget add-on provides scene.widget_list and bonewidget.create_widget."""
    return hasattr(context.scene, "widget_list") and hasattr(bpy.types, "BONEWIDGET_OT_create_widget")


class PreviewsExamplePanel(bpy.types.Panel):
    bl_label = "Asset Manager V3"
    bl_idname = "VIEW3D_PT_asset_manager"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "CS2 Asset Manager"
    bl_order = 1 

    def draw(self, context):
        layout = self.layout
        wm = context.window_manager
        layout.scale_y = 1.2

        layout.operator("preferences.addon_show", text="Setup", icon='PREFERENCES').module = ADDON_NAME
        game_assets.draw_status(layout)
        if cs2_update._job:
            cs2_update.draw(layout)
        layout.label(text="Select Your Agent", icon='COMMUNITY')
        asset_selection_box = layout.box()

        local_agents = cs2_legacy_agents.visible()
        if local_agents:
            asset_selection_box.row(align=True).prop(wm, "cs2_agent_filter", expand=True)
        asset_selection_box.template_icon_view(wm, "my_previews_enum", show_labels=local_agents,
                                                scale_popup=7 if local_agents else 5)
        if local_agents and wm.my_previews_enum.startswith(cs2_legacy_agents.PREFIX):
            asset_selection_box.label(text=cs2_legacy_agents.title(wm.my_previews_enum))

        button_row = asset_selection_box.row()
        button_row.scale_y = 1.2  
        button_row.operator("am.import_asset", text="Import Agent")
        button_row.operator("object.cs2_replace_agent", text="Replace Agent", icon='FILE_REFRESH')
        button_row = asset_selection_box.row()
        button_row.scale_y = 1.2
        button_row.operator("object.cs2_duplicate_character", text="Duplicate Character", icon='DUPLICATE')
        eyes_row = asset_selection_box.row(align=True)
        eyes_row.scale_y = 1.2
        eyes_row.prop(wm, "cs2_eye_color", text="")
        eyes_row.operator("object.cs2_add_eyes", text="Add Eyes", icon='HIDE_OFF')
        if context.active_object is not None:
            for eye_mesh in character_eye_meshes(context, context.active_object)[:1]:
                look = asset_selection_box.column(align=True)
                look.prop(eye_mesh, f'["{EYE_LOOK_PROPERTY}"]', index=0, text="Look Left/Right")
                look.prop(eye_mesh, f'["{EYE_LOOK_PROPERTY}"]', index=1, text="Look Up/Down")

        draw_equipment(layout, context)

        # Preserve the original UV-slot editor for older projects.
        header, legacy = layout.panel("cs2_old_sticker_slots", default_closed=True)
        header.label(text="Legacy Sticker Slots")
        if not legacy:
            return
        mytool = context.scene.my_props
        main_box = legacy.box()
        main_box.scale_y = 1.1

        unified_box = main_box.box()
        row = unified_box.row(align=True)
        row.prop(mytool, "weapon_select", icon="OBJECT_DATA")
        row.operator("cs2_sticker_config.cs2_operator", text="Apply Sticker")
        unified_box.scale_y = 1.1

        slots_box = main_box.box()
        slots_label = slots_box.row()
        slots_label.label(text="Sticker Slots:",icon="SURFACE_NSURFACE")
        slots_box.scale_y = 1.05

        for idx, slot in enumerate(mytool.slots):
            if slot.active:
                row = slots_box.row(align=True)
                row.prop(slot, "file", text=f"Slot #{idx + 1}", icon="FILE_IMAGE")
                remove_btn = row.operator("cs2_sticker.remove_slot", text="", icon='X')
                remove_btn.index = idx

        if sum(slot.active for slot in mytool.slots) < 5:
            slots_box.operator("cs2_sticker.add_slot", text="Add New Sticker Slot", icon="ADD")



        obj = context.object
        if obj and obj.active_material and obj.active_material.use_nodes:
            mat = obj.active_material
            rotations_dict = json.loads(context.scene.rotations_degrees_json) if context.scene.rotations_degrees_json else {}

            node_controls_box = main_box.box()

            # 5.0: bpy.props values are no longer readable through scene.get()
            show_controls = context.scene.show_node_group_controls
            node_controls_box.scale_y = 1.05
            toggle_btn = node_controls_box.operator("wm.toggle_node_group_controls", text="Reveal Sticker Controls", icon='TRIA_DOWN' if show_controls else 'TRIA_RIGHT')

    
            if show_controls:
                for node in mat.node_tree.nodes:
                    if node.type == 'GROUP':
                        node_controls_box.label(text=node.node_tree.name, icon='NODETREE')
                
                        if node.inputs:
                            row = node_controls_box.row(align=True)
                            row.prop(node.inputs[0], 'default_value', text="Sticker Scale Value")
                
                        for inner_node in node.node_tree.nodes:
                            if inner_node.label == "LOC_CONTROL_SLOT":
                                row = node_controls_box.row(align=True)
                                row.prop(inner_node.inputs['X'], 'default_value', text="X")
                                row.prop(inner_node.inputs['Y'], 'default_value', text="Y")

                            if inner_node.label == "ROT_CONTROL_SLOT":
                                degrees_val = rotations_dict.get(node.node_tree.name, 0)
                                row.prop(inner_node.outputs[0], "default_value", text="R")



def draw_equipment(layout, context):
    """Weapons, knives and gloves in one place (records 23.10): pick by picture, import, the
    hands, and the skin of the selected weapon right under it."""
    scene = context.scene
    layout.label(text="Weapons, Knives, Gloves", icon='FAKE_USER_OFF')
    box = layout.box()
    row = box.row(align=True)
    row.scale_y = 1.25
    row.prop(scene, "cs2_item_tab", expand=True)
    tab = scene.cs2_item_tab
    if tab == 'WEAPON':
        box.prop(scene, "weapon_search_term", icon='VIEWZOOM', text="")
        box.template_icon_view(scene, "weapon_enum", show_labels=True, scale=7.0, scale_popup=6.0)
        title, op = item_title(weapon_items, scene.weapon_enum), "am.weapon_select"
    elif tab == 'KNIFE':
        box.template_icon_view(scene, "knife_enum", show_labels=True, scale=7.0, scale_popup=6.0)
        title, op = item_title(knife_items, scene.knife_enum), AM_OT_knifeSelect.bl_idname
    else:
        box.template_icon_view(scene, "gloves_enum", show_labels=True, scale=7.0, scale_popup=6.0)
        title, op = item_title(equipment_gloves, scene.gloves_enum), AM_OT_GLOVE_Select.bl_idname
    row = box.row(align=True)
    row.scale_y = 1.3
    row.operator(op, text=f"Import {title}" if title else "Import", icon='IMPORT')
    if tab == 'GLOVE':
        if scene.gloves_enum not in view_hands:
            row.operator(OBJECT_OT_connect_mesh_to_armature.bl_idname, text="Change Glove", icon='MOD_ARMATURE')
        return
    if title and not cs2_vm_slots.active(scene).root:
        box.operator("cs2_vm.import_model", text="Import Viewmodel", icon='CAMERA_DATA').from_picker = True
    hands = box.column(align=True)
    cs2_anim.draw_weapon_buttons(hands, context, hands=(tab == 'WEAPON'))
    from . import cs2_skins
    cs2_skins.draw_skin_box(box, context)


class WM_OT_ToggleNodeGroupControls(bpy.types.Operator):
    bl_idname = "wm.toggle_node_group_controls"
    bl_label = "Toggle Node Group Controls"
    
    def execute(self, context):
        context.scene.show_node_group_controls = not context.scene.show_node_group_controls
        return {'FINISHED'}



class PT_Armature_Modifiers(bpy.types.Panel):
    bl_label = "Armature Modifier"
    bl_idname = "PT_Armature_Modifiers"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "CS2 Asset Manager"
    bl_order = 2
    bl_options = {'DEFAULT_CLOSED'}


    def draw(self, context):
        layout = self.layout
        layout.scale_y = 1.2
        row = layout.row()
        layout.label(text="Armature Operators", icon='POSE_HLT')

        box = layout.box()
        row = box.row()
        row.scale_y = 1.2
        
        row.operator("armature.clean_armature", text="Clean Armature", icon='BRUSH_DATA')
        row = box.row()
        row.scale_y = 1.2
        row.operator("armature.basic_ik_setup", text="Convert to Basic IK", icon='CON_SPLINEIK')
        row = box.row()
        row.scale_y = 1.2
        row.operator("object.append_and_setup_constraints", text="Complete IK RIG", icon='OUTLINER_DATA_ARMATURE')
        row.scale_y = 1.2
        row = box.row()
        row.scale_y = 1.2
        row.operator("object.cs2_fix_rig_scale", text="Fix Scaling (rigs made before)", icon='FULLSCREEN_ENTER')
            
        layout = self.layout
        
        layout.label(text= "Object Operators", icon= 'OBJECT_DATAMODE')
        box = layout.box()
        row = box.row()
        row.scale_y = 1.2
        row.operator("armature.modify_example", text="Clean The Mesh",icon= 'GROUP')
        row.operator("object.clean_blender_scene", text="Clean The Scene",icon= 'MATFLUID')
        row = box.row()
        row.operator("object.add_subdivision_modifier", text="Subdivision",icon= 'SNAP_FACE_NEAREST')
        row.operator("object.add_bevel_and_subdivision_modifier", text="Bevel + SubDiv",icon= 'PARTICLE_POINT')
        row.scale_y = 1.2
        row = layout.row()
        
class PT_Credits(bpy.types.Panel):
    bl_label = "Credits"
    bl_idname = "PT_Credits"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "CS2 Asset Manager"
    bl_options = {'DEFAULT_CLOSED'}

    def draw(self, context):
        layout = self.layout
        layout.scale_y = 1.2

        op = layout.operator("wm.open_webpage", text="KeisarKine (Stickers)", icon='URL')
        op.url = "https://github.com/KeisariKine/cs2-stickers-blender"

        op = layout.operator("wm.open_webpage", text="mpsterprod (FULL IK RIG)", icon='URL')
        op.url = "https://github.com/mpsterprod/Blender-CSGO-Rigger"

        op = layout.operator("wm.open_webpage", text="kvatrix", icon='URL')
        op.url = "https://t.me/kvatrix_x"

class OpenWebPageOperator(bpy.types.Operator):
    bl_idname = "wm.open_webpage"
    bl_label = "Open a web page"
    url: bpy.props.StringProperty()

    def execute(self, context):
        webbrowser.open(self.url)
        return {'FINISHED'}
        






################################################################################################################################################################################################################################   
################################################################################################################################################################################################################################
#STICKER_MANAGER
################################################################################################################################################################################################################################       
################################################################################################################################################################################################################################   



class VIEW3D_OT_AddStickerSlot(bpy.types.Operator):
    bl_idname = "cs2_sticker.add_slot"
    bl_label = "Add Sticker Slot"

    def execute(self, context):
        mytool = context.scene.my_props
        active_slots_count = sum(slot.active for slot in mytool.slots)

        if active_slots_count < 5:
            if active_slots_count < len(mytool.slots):

                for slot in mytool.slots:
                    if not slot.active:
                        slot.active = True
                        break
            else:
                new_slot = mytool.slots.add()
                new_slot.active = True

        return {'FINISHED'}


class VIEW3D_OT_RemoveStickerSlot(bpy.types.Operator):
    bl_idname = "cs2_sticker.remove_slot"
    bl_label = "Remove Sticker Slot"

    index: bpy.props.IntProperty()

    def execute(self, context):
        mytool = context.scene.my_props
        mytool.slots[self.index].active = False
        return {'FINISHED'}


class CS2_Sticker_Slot(bpy.types.PropertyGroup):
    file: bpy.props.StringProperty(
        name="Sticker File",
        description="Choose Image File for the Sticker",
        default="",
        maxlen=1023,
        subtype='FILE_PATH')
    active: bpy.props.BoolProperty(
        name="Active",
        description="Whether the slot is active",
        default=False)


class CS2_Sticker_Properties(bpy.types.PropertyGroup):
    slots : bpy.props.CollectionProperty(type=CS2_Sticker_Slot)
    active_slot_index : bpy.props.IntProperty(name = "Active Slot Index", default = 0)

    slot1_file : bpy.props.StringProperty(
        name = "Slot 1 Sticker",
        description="Choose Image File for the Sticker in Slot 1",
        default="",
        maxlen=1023,
        subtype='FILE_PATH')
        
    slot2_file : bpy.props.StringProperty(
        name = "Slot 2 Sticker",
        description="Choose Image File for the Sticker in Slot 2",
        default="",
        maxlen=1023,
        subtype='FILE_PATH')
        
    slot3_file : bpy.props.StringProperty(
        name = "Slot 3 Sticker",
        description="Choose Image File for the Sticker in Slot 3",
        default="",
        maxlen=1023,
        subtype='FILE_PATH')
        
    slot4_file : bpy.props.StringProperty(
        name = "Slot 4 Sticker",
        description="Choose Image File for the Sticker in Slot 4",
        default="",
        maxlen=1023,
        subtype='FILE_PATH')
        
    slot5_file : bpy.props.StringProperty(
        name = "Slot 5 Sticker",
        description="Choose Image File for the Sticker in Slot 5 (will be ignored if weapon has no fifth slot)",
        default="",
        maxlen=1023,
        subtype='FILE_PATH')
        
    weapon_select : bpy.props.EnumProperty(
        name= "",
        description= "sample text",
        items= [('pist1', "Glock-18", ""),
                ('pist2', "P2000", ""),
                ('pist3', "USP-S", ""),
                ('pist4', "P250", ""),
                ('pist5', "Five-SeveN", ""),
                ('pist6', "Tec-9", ""),
                ('pist7', "CZ75-Auto", ""),
                ('pist8', "Dual Berettas", ""),
                ('pist9', "Desert Eagle", ""),
                ('pist10', "R8 Revolver", ""),
                ('rif1', "AK-47", ""),
                ('rif2', "AUG", ""),
                ('rif3', "FAMAS", ""),
                ('rif4', "Galil AR", ""),
                ('rif5', "M4A1-S", ""),
                ('rif6', "M4A4", ""),
                ('rif7', "SG 553", ""),
                ('snp1',"AWP",""),
                ('snp2',"G3SG1",""),
                ('snp3',"Scar-20",""),
                ('snp4',"SSG-08",""),
                ('smg1', "MAC-10", ""),
                ('smg2', "MP5-SD", ""),
                ('smg3', "MP7", ""),
                ('smg4', "MP9", ""),
                ('smg5', "P90", ""),
                ('smg6', "PP-Bizon", ""),
                ('smg7', "UMP-45", ""),
                ('sh1', "M249", ""),
                ('sh2', "MAG-7", ""),
                ('sh3', "Negev", ""),
                ('sh4', "Nova", ""),
                ('sh5', "Sawed-Off", ""),
                ('sh6', "XM1014", "")
        ]
)



def GetOffset(csv_file,selected,slot,offset):
    data = []

    with open(csv_file) as f:
        reader = csv.DictReader(f)

        for row in reader:
            data.append(row)
    for option in data:
        if(option["Operator"] == selected):
            if slot == 1:
                 offset.x = float(option["Slot1X"])
                 offset.y = abs(float(option["Slot1Y"]))
                 offset.s = float(option["Slot1S"])
            elif slot == 2:
                 offset.x = float(option["Slot2X"])
                 offset.y = abs(float(option["Slot2Y"]))
                 offset.s = float(option["Slot2S"])
            elif slot == 3:
                 offset.x = float(option["Slot3X"])
                 offset.y = abs(float(option["Slot3Y"]))
                 offset.s = float(option["Slot3S"])
            elif slot == 4:
                 offset.x = float(option["Slot4X"])
                 offset.y = abs(float(option["Slot4Y"]))
                 offset.s = float(option["Slot4S"])
            elif slot == 5:
                 offset.x = float(option["Slot5X"])
                 offset.y = abs(float(option["Slot5Y"]))
                 offset.s = float(option["Slot5S"])
    return offset

def CreateNodes(node_name, offset,img_path):
    #Create Node Group
    sticker_group = bpy.data.node_groups.new(node_name, 'ShaderNodeTree')
    
    group_outputs = sticker_group.nodes.new(type='NodeGroupOutput')
    group_outputs.location = (1800,0)
    group_inputs = sticker_group.nodes.new(type='NodeGroupInput')
    group_inputs.location = (-800,-400)
    
    # 4.0+: group sockets live in node_tree.interface
    sticker_group.interface.new_socket('Sticker UV', in_out='OUTPUT', socket_type='NodeSocketVector')
    sticker_group.interface.new_socket('Sticker Color', in_out='OUTPUT', socket_type='NodeSocketColor')
    sticker_group.interface.new_socket('Sticker Alpha', in_out='OUTPUT', socket_type='NodeSocketFloat')

    scale_input = sticker_group.interface.new_socket('Sticker Scale', in_out='INPUT', socket_type='NodeSocketFloat')
    scale_input.default_value = offset.s
    
    mod_nodes = sticker_group.nodes
    
    #Create nodes inside Group
    #Reversing the axis with multiply add node
    vec_math_transform = mod_nodes.new(type="ShaderNodeVectorMath")
    vec_math_transform.operation = "MULTIPLY_ADD"
    #set multply values
    vec_math_transform.inputs[1].default_value[0] = -1
    vec_math_transform.inputs[1].default_value[1] = -1
    vec_math_transform.inputs[1].default_value[2] = 0
    #set addend values
    vec_math_transform.inputs[2].default_value[0] = 1
    vec_math_transform.inputs[2].default_value[1] = 1
    vec_math_transform.inputs[2].default_value[2] = 0
    vec_math_transform.location=(-900,0)
    
    #creating the centering offset node
    vec_math_center1 = mod_nodes.new(type="ShaderNodeVectorMath")
    vec_math_center1.operation = "ADD"
    vec_math_center1.inputs[1].default_value[0] = -0.5
    vec_math_center1.inputs[1].default_value[1] = -0.5
    vec_math_center1.inputs[1].default_value[2] = 0
    vec_math_center1.location=(-700,0)
    
    #creating the CS2 offset value node
    vec_math_offset = mod_nodes.new(type="ShaderNodeVectorMath")
    vec_math_offset.operation = "ADD"
    vec_math_offset.inputs[1].default_value[0] = offset.x
    vec_math_offset.inputs[1].default_value[1] = offset.y
    vec_math_offset.inputs[1].default_value[2] = 0
    vec_math_offset.location=(-500,0)
    
    #Create node to reverse scale value to negative
    scale_negative = mod_nodes.new(type='ShaderNodeMath')
    scale_negative.operation = "MULTIPLY"
    scale_negative.location = (0,-200)
    scale_negative.inputs[1].default_value = -1
    sticker_group.links.new(group_inputs.outputs[0],scale_negative.inputs[0])
    
    #Create UV map and set property to second UV channel
    uvmap = mod_nodes.new(type='ShaderNodeUVMap')
    sticker_group.nodes["UV Map"].uv_map = "UVMap.001"
    uvmap.location=(-1200,0)

    # New ShaderNodeVectorMath before ShaderNodeMapping
    vec_math_before_mapping = mod_nodes.new(type="ShaderNodeVectorMath")
    vec_math_before_mapping.operation = "ADD"
    vec_math_before_mapping.location = (-100,100)

    # Add ShaderNodeCombineXYZ and connect to the second vector input of the new ShaderNodeVectorMath node
    combine_xyz1 = mod_nodes.new(type="ShaderNodeCombineXYZ")
    combine_xyz1.location = (-250, -100)
    combine_xyz1.label = "LOC_CONTROL_SLOT"
    sticker_group.links.new(combine_xyz1.outputs[0], vec_math_before_mapping.inputs[1])

    #create Mapping node and scale it per CS2 Value
    mapping = mod_nodes.new(type="ShaderNodeMapping")
    sticker_group.links.new(scale_negative.outputs[0],mapping.inputs[3])
    mapping.location = (200,0)

    combine_xyz2 = mod_nodes.new(type="ShaderNodeCombineXYZ")
    combine_xyz2.location = (-400, -400)
    sticker_group.links.new(combine_xyz2.outputs[0], mapping.inputs[2])  # Connect to Rotation input

    # Add ShaderNodeValue and connect that to "Z" input of the combine_xyz2
    value_node = mod_nodes.new(type="ShaderNodeValue")
    value_node.location = (-600, -400) 
    value_node.label = "ROT_CONTROL_SLOT"
    sticker_group.links.new(value_node.outputs[0], combine_xyz2.inputs[2])
 
    #create last centering vector math
    vec_math_center2 = mod_nodes.new(type="ShaderNodeVectorMath")
    vec_math_center2.operation = "ADD"
    vec_math_center2.inputs[1].default_value[0] = 0.5
    vec_math_center2.inputs[1].default_value[1] = 0.5
    vec_math_center2.inputs[1].default_value[2] = 0
    vec_math_center2.location = (400,0)
    
    #create image texture node
    img_node = mod_nodes.new(type="ShaderNodeTexImage")
    sticker_img = bpy.data.images.load(filepath=img_path)
    sticker_img.alpha_mode = 'CHANNEL_PACKED'
    img_node.image = sticker_img
    img_node.extension = 'CLIP'
    img_node.location = (600,-50)
    
    #create alpha math
    alpha_math = mod_nodes.new(type='ShaderNodeMath')
    alpha_math.operation='GREATER_THAN'
    alpha_math.inputs[1].default_value = 0.05
    alpha_math.location = (930,-90)
    

    #Create Links
    sticker_group.links.new(uvmap.outputs[0], vec_math_transform.inputs[0])
    sticker_group.links.new(vec_math_transform.outputs[0], vec_math_center1.inputs[0])
    sticker_group.links.new(vec_math_center1.outputs[0], vec_math_offset.inputs[0])
    sticker_group.links.new(vec_math_offset.outputs[0], vec_math_before_mapping.inputs[0])
    sticker_group.links.new(vec_math_before_mapping.outputs[0], mapping.inputs[0])
    sticker_group.links.new(mapping.outputs[0],vec_math_center2.inputs[0])


    #connect UV to output
    sticker_group.links.new(vec_math_center2.outputs[0],group_outputs.inputs[0])
    
    #connect UV to image and image to outputs
    sticker_group.links.new(vec_math_center2.outputs[0],img_node.inputs[0])
    sticker_group.links.new(img_node.outputs[0],group_outputs.inputs[1])
        
    sticker_group.links.new(img_node.outputs[1],alpha_math.inputs[0])
    sticker_group.links.new(alpha_math.outputs[0],group_outputs.inputs[2])
    
    return sticker_group

class VIEW3D_OT_CS2_operator(bpy.types.Operator):
    bl_idname = "cs2_sticker_config.cs2_operator"
    bl_label = "Add Stickers"
    bl_description = "Add Stickers to the active material on the active object based on the options selected"

    def execute(self, context):
        scene = context.scene
        mytool = scene.my_props
        addon_directory = os.path.dirname(os.path.realpath(__file__))
        csv_file_relative_path = 'sticker_offsets_db.csv'
        csv_file = os.path.join(addon_directory, csv_file_relative_path)
        weapon = mytool.weapon_select

        class Offset: 
            def __init__(self, x, y, s):
                self.x = x
                self.y = y
                self.s = s

        # Ensure the active object has a material
        obj = bpy.context.active_object
        if not obj or not obj.active_material:
            self.report({'WARNING'}, "Active object has no active material.")
            return {'CANCELLED'}

        mat_tree = obj.active_material.node_tree

        for idx, slot in enumerate(mytool.slots):
            if slot.active and slot.file != '':
                # Construct a unique name for the node group based on the slot
                node_group_name = f'CS2 Sticker Slot {idx+1}'

                # Check if this node group already exists in the material
                existing_group_node = next((node for node in mat_tree.nodes if node.type == 'GROUP' and node.node_tree and node.node_tree.name == node_group_name), None)
                
                if existing_group_node is None:
                    offsetvar = GetOffset(csv_file, weapon, idx+1, Offset(0,0,0))
                    sticker_group = CreateNodes(node_group_name, offsetvar, slot.file)
                    add_group_node = mat_tree.nodes.new(type='ShaderNodeGroup')
                    add_group_node.node_tree = sticker_group
                else:
                    self.report({'INFO'}, f"Node group for {node_group_name} already exists. Skipping.")

        return {'FINISHED'}





################################################################################################################################################################################################################################   
################################################################################################################################################################################################################################
#STICKER_MANAGER
################################################################################################################################################################################################################################       
################################################################################################################################################################################################################################   



    
################################################################################################################################################################################################################################   
################################################################################################################################################################################################################################
#FULL IK RIG
################################################################################################################################################################################################################################       
################################################################################################################################################################################################################################   



def append_armature_from_blend(file_path, object_name, link=False):
    with bpy.data.libraries.load(file_path, link=link) as (data_from, data_to):
        if object_name in data_from.objects:
            data_to.objects = [object_name]
    for obj in data_to.objects:
        if bpy.context.scene.collection.objects.get(obj.name) is None:
            bpy.context.collection.objects.link(obj)
        return obj

def apply_constraints_from_file(file_path, source_armature_name, target_armature_name):
    print(f"Applying constraints from {file_path} to '{source_armature_name}' from '{target_armature_name}'")
    target_armature = bpy.data.objects.get(target_armature_name)
    if not target_armature:
        print(f"Target armature '{target_armature_name}' not found.")
        return

    source_armature = bpy.data.objects.get(source_armature_name)
    if not source_armature:
        print(f"Source armature '{source_armature_name}' not found.")
        return

    try:
        with open(file_path, 'r') as file:
            constraint_data = file.read()
            
            exec_context = {
                'bpy': bpy,
                '__builtins__': __builtins__,
                'source_armature': source_armature,
                'target_armature': target_armature
            }
            
            exec(constraint_data, exec_context)
            
    except Exception as e:
        print(f"Failed to apply constraints: {str(e)}")




def repair_game_bind(context, skeleton):
    """Upgrade an unmodified 3.0.0 Game deform skeleton, keeping its object,
    constraints, rig, meshes, materials and animation in the scene."""
    bones = skeleton.data.bones
    pelvis = bones.get("pelvis")
    agent = skeleton.get("cs2_agent")
    if not (agent and pelvis and pelvis.parent and pelvis.parent.name == "root_motion"
            and "wpnpivot" in bones and "chesthier_offset" not in bones):
        return False
    if context.mode != 'OBJECT':
        raise ValueError("Switch to Object Mode to update the Game skeleton")
    if abs(pelvis.head_local.y + 42.8248) > 0.01:
        raise ValueError("This older skeleton has custom units. Reimport the agent in Game mode.")
    path = get_agent_file_path(agent, source='GAME')
    selected, active = list(context.selected_objects), context.view_layer.objects.active
    pools = (bpy.data.objects, bpy.data.meshes, bpy.data.armatures, bpy.data.materials, bpy.data.images)
    before = [set(pool) for pool in pools]
    keep = None
    try:
        import_gltf(path, agent=True)
        new = next((o for o in set(bpy.data.objects) - before[0] if o.type == 'ARMATURE'), None)
        if not new or new.data.bones["pelvis"].parent or set(bones.keys()) - set(new.data.bones.keys()):
            raise ValueError("Non-standard skeleton. Reimport the agent to use the new bind pose.")
        skeleton.data = new.data
        keep = new.data
    finally:
        temporary = set().union(*(set(pool) - prev for pool, prev in zip(pools, before)))
        temporary.discard(keep)
        if temporary:
            bpy.data.batch_remove(ids=temporary)
        context.view_layer.update()
        for obj in selected:
            obj.select_set(True)
        context.view_layer.objects.active = active
    return True


class OBJECT_OT_append_and_setup_constraints(bpy.types.Operator):
    bl_idname = "object.append_and_setup_constraints"
    bl_label = "Complete IK RIG"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return context.active_object is not None and context.active_object.type == 'ARMATURE'

    @game_assets.deferred
    def execute(self, context):
        repair_game_bind(context, context.active_object)
        source_armature_name = context.active_object.name
        addon_path = os.path.dirname(os.path.realpath(__file__))
        target_blend_file_path = os.path.join(addon_path, "target_armature.blend")
        bone_mapping_file_path = os.path.join(addon_path, "bone_mapping.txt")
    
        target_armature = append_armature_from_blend(target_blend_file_path, "Target")
        if target_armature is None:
            self.report({'ERROR'}, "Failed to append 'Target' armature.")
            return {'CANCELLED'}
        # the rig is saved around the world origin and its constraints are set up there: a
        # character spawned elsewhere (3D cursor) is built at the origin, then the whole rig is
        # moved back where the character stood
        offset = None
        source = bpy.data.objects.get(source_armature_name)
        if source is not None and source.parent is None:
            offset = source.matrix_world @ import_matrix(source).inverted()
            if all(abs(offset[i][j] - (1.0 if i == j else 0.0)) < 1e-5 for i in range(4) for j in range(4)):
                offset = None
            else:
                source.matrix_world = offset.inverted() @ source.matrix_world
                context.view_layer.update()
    
        # Setup constraints
        apply_constraints_from_file(bone_mapping_file_path, source_armature_name, target_armature.name)
    
        # Hide the "Source" armature from the viewport
        source_armature = bpy.data.objects.get(source_armature_name)
        if source_armature:
            source_armature.hide_viewport = True

        if "IK RIG" not in bpy.data.collections:
            ik_rig_collection = bpy.data.collections.new("IK RIG")
            bpy.context.scene.collection.children.link(ik_rig_collection)
        else:
            ik_rig_collection = bpy.data.collections["IK RIG"]
    
        for obj in [source_armature, target_armature] + list(source_armature.children):
            for coll in obj.users_collection:
                coll.objects.unlink(obj)
            ik_rig_collection.objects.link(obj)

        link_pole_line_helpers(context, target_armature, ik_rig_collection)
        bind_skeleton_to_rig(source_armature, target_armature)

        target_armature.name = "IK_CONTROLLER_CS2"
        if offset is not None:
            target_armature.matrix_world = offset @ target_armature.matrix_world
            context.view_layer.update()
        cs2_anim.ensure_fist_controls(context, target_armature)

        return {'FINISHED'}





################################################################################################################################################################################################################################   
################################################################################################################################################################################################################################
#CHANGE GLOVE OPERATOR
################################################################################################################################################################################################################################       
################################################################################################################################################################################################################################   


class OBJECT_OT_connect_mesh_to_armature(bpy.types.Operator):
    bl_idname = "object.connect_mesh_to_armature"
    bl_label = "Connect Mesh to Armature"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        if len(context.selected_objects) == 2:
            types = {obj.type for obj in context.selected_objects}
            return 'ARMATURE' in types and 'MESH' in types
        return False

    def execute(self, context):
        selected_objects = context.selected_objects
        armature = None
        mesh = None
        
        for obj in selected_objects:
            if obj.type == 'ARMATURE':
                armature = obj
            elif obj.type == 'MESH':
                mesh = obj
        
        if not armature or not mesh:
            self.report({'ERROR'}, "Must select exactly one armature and one mesh.")
            return {'CANCELLED'}

        excluded_meshes = {child for child in armature.children if "defusekit" in child.name.lower()}
        eligible_meshes = [child for child in armature.children if child not in excluded_meshes and child.type == 'MESH']
        
        if eligible_meshes:
            least_faces_obj = min(eligible_meshes, key=lambda x: len(x.data.polygons), default=None)
            if least_faces_obj:
                bpy.data.objects.remove(least_faces_obj, do_unlink=True)

        mesh.location = armature.location
        mesh.rotation_euler = armature.rotation_euler

        mesh.select_set(True)
        context.view_layer.objects.active = armature
        bpy.ops.object.parent_set(type='ARMATURE', keep_transform=True)

        for modifier in mesh.modifiers:
            if modifier.type == 'ARMATURE':
                mesh.modifiers.remove(modifier)

        armature_mod = mesh.modifiers.new(name="Armature", type='ARMATURE')
        armature_mod.object = armature
        mesh.select_set(False)
        armature.select_set(False)

        return {'FINISHED'}




################################################################################################################################################################################################################################   
################################################################################################################################################################################################################################
#Import Gloves Operator
################################################################################################################################################################################################################################       
################################################################################################################################################################################################################################   


_item_enum_cache = {}        # Blender keeps no reference to dynamic enum items: we must


def item_icon(kind, item_id):
    """Icon of a picker item: <addon>/previews/<kind>/<id>.png (the game's default icon of the
    weapon or knife, a render of the gloves), 0 when there is none."""
    pcoll = preview_collections.get("cs2_items")
    if pcoll is None:
        pcoll = bpy.utils.previews.new()
        preview_collections["cs2_items"] = pcoll
    key = kind + "/" + item_id
    if key not in pcoll:
        path = os.path.join(os.path.dirname(__file__), "previews", kind, item_id + ".png")
        if kind == 'gloves' and item_id in view_hands:
            path = str(cs2_viewmodel.gloves.preview_path(item_id, ''))
        if not os.path.isfile(path):
            return 0
        pcoll.load(key, path, 'IMAGE')
    return pcoll[key].icon_id


def picture_items(kind, items, term=""):
    """Enum items with pictures; the numbers stay those of the full list, so a filtered list
    keeps the choice."""
    out = [(i_id, name, name, item_icon(kind, i_id), n) for n, (i_id, name, _d) in enumerate(items)
           if term.lower() in name.lower()]
    if not out:
        out = [('NONE', "Nothing found", "", 'ERROR', len(items))]
    _item_enum_cache[kind] = out
    return out


def item_title(items, item_id):
    return next((name for i_id, name, _d in items if i_id == item_id), "")


gloves_items = [('glove_bloodhound', "Bloodhound", ""),
               ('glove_brokenfang', "Broken Fang", ""),
               ('glove_handwrap', "Hand Wrap", ""),
               ('glove_hydra', "Hydra", ""),
               ('glove_motorcycle', "Motorcycle", ""),
               ('glove_slick', "Slick/Driver", ""),
               ('glove_specialist', "Specialist", ""),
               ('glove_sporty', "Sporty", ""),
               ('bare_arms', "Bare Arms", "Local first-person hands without gloves")]

# These models include the forearms and use first-person bones, unlike the
# separate world gloves above. Keep the existing saved picker indices.
equipment_gloves = gloves_items + [
    ('glove_hardknuckle', "Hard Knuckle Classic", "First-person hands"),
    ('glove_hardknuckle_black', "Hard Knuckle Black", "First-person hands"),
    ('glove_fingerless', "Fingerless", "First-person hands"),
    ('glove_fullfinger', "Full Finger", "First-person hands"),
]
view_hands = {key for key, _, _ in equipment_gloves[len(gloves_items) - 1:]}

def update_gloves(self, context):
    print("Selected gloves:", self.gloves_enum)

_equipment_props = {}
# V2 leaves these RNA properties on Scene when disabled. Restore its
# declarations when switching back in the same Blender session.
_prior_equipment = {}
_equipment_props["gloves_enum"] = bpy.props.EnumProperty(
    name="gloves",
    description="Choose a gloves",
    items=lambda self, context: picture_items("gloves", equipment_gloves),
    update=update_gloves
)

def get_gloves_file_path(gloves_id):
    if gloves_id in view_hands:
        return str(cs2_viewmodel._hands_path(gloves_id))
    addon_prefs = bpy.context.preferences.addons[ADDON_NAME].preferences
    gloves_base_path = addon_prefs.gloves_base_path

    mapping = {
        'glove_bloodhound': "glove_bloodhound\\w_glove_bloodhound.gltf",
        'glove_brokenfang': "glove_brokenfang\\w_glove_brokenfang.gltf",
        'glove_handwrap': "glove_handwrap\\w_glove_handwrap.gltf",
        'glove_hydra': "glove_hydra\\w_glove_hydra.gltf",
        'glove_motorcycle': "glove_motorcycle\\w_glove_motorcycle.gltf",
        'glove_slick': "glove_slick\\w_glove_slick.gltf",
        'glove_specialist': "glove_specialist\\w_glove_specialist.gltf",
        'glove_sporty': "glove_sporty\\w_glove_sporty.gltf",

    }
    return game_assets.resolve(os.path.join(gloves_base_path, mapping.get(gloves_id, "")), 'world_glove', gloves_id)

class AM_OT_GLOVE_Select(bpy.types.Operator):
    bl_idname = "am.gloves_select"
    bl_label = "Import gloves"
    bl_options = {'REGISTER', 'UNDO'}

    cleanup_post_import: bpy.props.BoolProperty(
        name="Clean Up After Import",
        description="Execute clean up operations after importing gloves",
        default=False,
    )

    def invoke(self, context, event):
        wm = context.window_manager
        return wm.invoke_props_dialog(self)

    @game_assets.deferred
    def execute(self, context):
        gloves_id = context.scene.gloves_enum
        file_path = get_gloves_file_path(gloves_id)

        if file_path:
            import_gltf(file_path)
            imported_objects = bpy.context.selected_objects
            if gloves_id in ('glove_hardknuckle', 'glove_hardknuckle_black'):
                for mesh in imported_objects:
                    if mesh.type == 'MESH':
                        cs2_viewmodel.gloves.ensure_hard_knuckle(mesh, gloves_id)
            move_to_cursor(context, imported_objects)

            if self.cleanup_post_import:
                self.cleanup_imported_gloves(context, imported_objects)

            self.always_cleanup_temp_gloves_collection(context)

            return {'FINISHED'}
        else:
            self.report({'WARNING'}, "File path for selected gloves not found.")
            return {'CANCELLED'}

    def cleanup_imported_gloves(self, context, imported_objects):
        temp_collection_name = "temp_gloves"
        temp_collection = bpy.data.collections.get(temp_collection_name) or bpy.data.collections.new(temp_collection_name)
        if temp_collection.name not in context.scene.collection.children:
            context.scene.collection.children.link(temp_collection)

        for obj in imported_objects:
            if obj.name not in temp_collection.objects:
                temp_collection.objects.link(obj)
            for coll in bpy.data.collections:
                if obj.name in coll.objects and coll != temp_collection:
                    coll.objects.unlink(obj)
            bpy.context.view_layer.objects.active = obj
            obj.select_set(True)
            bpy.ops.object.parent_clear(type='CLEAR_KEEP_TRANSFORM')

            if obj.type != 'ARMATURE':
                for group in obj.vertex_groups:
                    if group.name.endswith(("_R", "_L", "_TWIST1")):
                        group.name = group.name.lower()

        for obj in [o for o in temp_collection.objects if o.type == 'ARMATURE']:
            bpy.data.objects.remove(obj, do_unlink=True)


    def always_cleanup_temp_gloves_collection(self, context):
        temp_collection_name = "temp_gloves"
        temp_collection = bpy.data.collections.get(temp_collection_name)

        if temp_collection:
            for obj in temp_collection.objects[:]:
                temp_collection.objects.unlink(obj)

            if not temp_collection.objects and not temp_collection.children:
                bpy.data.collections.remove(temp_collection)       
            return {'FINISHED'}

        return {'FINISHED'}

################################################################################################################################################################################################################################
################################################################################################################################################################################################################################
#WIPE THE SCENE
################################################################################################################################################################################################################################       
################################################################################################################################################################################################################################   


class CleanBlenderScene(bpy.types.Operator):
    """Clean the Blender Scene"""
    bl_idname = "object.clean_blender_scene"
    bl_label = "Clean Scene"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        bpy.ops.object.select_all(action='SELECT')
        bpy.ops.object.delete()

        for armature in bpy.data.armatures:
            bpy.data.armatures.remove(armature)

        for action in bpy.data.actions:
            bpy.data.actions.remove(action)

        for material in bpy.data.materials:
            bpy.data.materials.remove(material)

        for mesh in bpy.data.meshes:
            bpy.data.meshes.remove(mesh)

        for image in bpy.data.images:
            bpy.data.images.remove(image)
            
        return {'FINISHED'}

################################################################################################################################################################################################################################   
################################################################################################################################################################################################################################
#Import Weapons Operator
################################################################################################################################################################################################################################       
################################################################################################################################################################################################################################   


weapon_items = [
               ('pist1', "Glock-18", ""),
               ('pist2', "P2000", ""),
               ('pist3', "USP-S", ""),
               ('pist4', "P250", ""),
               ('pist5', "Five-SeveN", ""),
               ('pist6', "Tec-9", ""),
               ('pist7', "CZ75-Auto", ""),
               ('pist8', "Dual Berettas", ""),
               ('pist9', "Desert Eagle", ""),
               ('pist10', "R8 Revolver", ""),
               ('rif1', "AK-47", ""),
               ('rif2', "AUG", ""),
               ('rif3', "FAMAS", ""),
               ('rif4', "Galil AR", ""),
               ('rif5', "M4A1-S", ""),
               ('rif6', "M4A4", ""),
               ('rif7', "SG 553", ""),
               ('snp1',"AWP",""),
               ('snp2',"G3SG1",""),
               ('snp3',"Scar-20",""),
               ('snp4',"SSG-08",""),
               ('smg1', "MAC-10", ""),
               ('smg2', "MP5-SD", ""),
               ('smg3', "MP7", ""),
               ('smg4', "MP9", ""),
               ('smg5', "P90", ""),
               ('smg6', "PP-Bizon", ""),
               ('smg7', "UMP-45", ""),
               ('sh1', "M249", ""),
               ('sh2', "MAG-7", ""),
               ('sh3', "Negev", ""),
               ('sh4', "Nova", ""),
               ('sh5', "Sawed-Off", ""),
               ('sh6', "XM1014", "")
               ]

def filter_weapons(context):
    search_term = context.scene.weapon_search_term.lower()
    return [item for item in weapon_items if search_term in item[1].lower()]


def weapon_enum_items(self, context):
    term = context.scene.weapon_search_term if context is not None and context.scene is not None else ""
    return picture_items("weapons", weapon_items, term)


def update_weapon_search(self, context):
    filtered_items = filter_weapons(context)
    # the choice follows the search when it is no longer in the list
    if filtered_items and context.scene.weapon_enum not in {i[0] for i in filtered_items}:
        context.scene.weapon_enum = filtered_items[0][0]

_equipment_props["weapon_search_term"] = bpy.props.StringProperty(
    name="",
    description="Search for a weapon by name",
    default="",
    update=update_weapon_search
)

def update_weapon(self, context):
    print("Selected weapon:", self.weapon_enum)

_equipment_props["weapon_enum"] = bpy.props.EnumProperty(
    items=weapon_enum_items,
    name="Weapons",
    description="Choose a weapon",
    update=update_weapon
)


def update_weapon_hands(self, context):
    try:
        cs2_anim.set_weapon_hands(context, self.cs2_weapon_hands == 'TWO')
    except Exception as exc:  # noqa: BLE001 - the setting itself still changes
        print("CS2 Asset Manager: hands:", exc)


_equipment_props["cs2_weapon_hands"] = bpy.props.EnumProperty(
    name="Hands",
    items=[('TWO', "Two Hands", "Left hand on the game grip of the weapon, it follows the weapon", 'HAND', 0),
           ('ONE', "One Hand", "Only the right hand holds the weapon, the left hand stays free", 'VIEW_PAN', 1)],
    default='TWO',
    description="How the character holds a weapon: new imports and Weapon In Hands use it; "
                "switching it changes the weapon of the selected character",
    update=update_weapon_hands)
_equipment_props["cs2_item_tab"] = bpy.props.EnumProperty(
    name="Equipment",
    items=[('WEAPON', "Weapons", "Guns", 0),
           ('KNIFE', "Knives", "Knives", 1),
           ('GLOVE', "Gloves", "Gloves", 2)],
    default='WEAPON')


def get_weapon_file_path(weapon_id, *, source=None):
    addon_prefs = bpy.context.preferences.addons[ADDON_NAME].preferences
    weapons_base_path = addon_prefs.weapons_base_path 
    mapping = {
        'pist1': "glock18\\weapon_pist_glock18.gltf",
        'pist2': "hkp2000\\weapon_pist_hkp2000.gltf",
        'pist3': "usp_silencer\\weapon_pist_usp_silencer.gltf",
        'pist4': "p250\\weapon_pist_p250.gltf",
        'pist5': "fiveseven\\weapon_pist_fiveseven.gltf",
        'pist6': "tec9\\weapon_pist_tec9.gltf",
        'pist7': "cz75a\\weapon_pist_cz75a.gltf",
        'pist8': "elite\\weapon_pist_elite.gltf",
        'pist9': "deagle\\weapon_pist_deagle.gltf",
        'pist10': "revolver\\weapon_pist_revolver.gltf",
        'rif1': "ak47\\weapon_rif_ak47.gltf",
        'rif2': "aug\\weapon_rif_aug.gltf",
        'rif3': "famas\\weapon_rif_famas.gltf",
        'rif4': "galilar\\weapon_rif_galilar.gltf",
        'rif5': "m4a1_silencer\\weapon_rif_m4a1_silencer.gltf",
        'rif6': "m4a4\\weapon_rif_m4a4.gltf",
        'rif7': "sg556\\weapon_rif_sg556.gltf",
        'snp1': "awp\\weapon_snip_awp.gltf",
        'snp2': "g3sg1\\weapon_snip_g3sg1.gltf",
        'snp3': "scar20\\weapon_snip_scar20.gltf",
        'snp4': "ssg08\\weapon_snip_ssg08.gltf",
        'smg1': "mac10\\weapon_smg_mac10.gltf",
        'smg2': "mp5sd\\weapon_smg_mp5sd.gltf",
        'smg3': "mp7\\weapon_smg_mp7.gltf",
        'smg4': "mp9\\weapon_smg_mp9.gltf",
        'smg5': "p90\\weapon_smg_p90.gltf",
        'smg6': "bizon\\weapon_smg_bizon.gltf",
        'smg7': "ump45\\weapon_smg_ump45.gltf",
        'sh1': "m249\\weapon_mach_m249.gltf",
        'sh2': "mag7\\weapon_shot_mag7.gltf",
        'sh3': "negev\\weapon_mach_negev.gltf",
        'sh4': "nova\\weapon_shot_nova.gltf",
        'sh5': "sawedoff\\weapon_shot_sawedoff.gltf",
        'sh6': "xm1014\\weapon_shot_xm1014.gltf"
    }
    return game_assets.resolve(os.path.join(weapons_base_path, mapping.get(weapon_id, "")), 'weapon', weapon_id, source=source)


def remember_character(context):
    """Skeleton of the character selected before an import (the import changes the selection)."""
    if context.active_object is None:
        return ""
    rig, skeleton = cs2_anim.find_character(context)
    return skeleton.name if skeleton is not None else ""


def drop_weapon_skeletons(context, imported_names):
    """Weapon models come with a first-person arm skeleton: replace it by an empty."""
    for n in imported_names:
        obj = bpy.data.objects.get(n)
        if cs2_anim.is_weapon_armature(obj):
            cs2_anim.strip_weapon_armature(context, obj)


def put_in_hands(operator, context, imported_names, character_name):
    skeleton = bpy.data.objects.get(character_name) if character_name else None
    weapon = next((bpy.data.objects[n] for n in imported_names
                   if n in bpy.data.objects and cs2_anim.weapon_root(bpy.data.objects[n]) is bpy.data.objects[n]), None)
    if skeleton is None or weapon is None:
        return
    rig, skeleton = cs2_anim.find_character(context, skeleton)
    try:
        cs2_anim.attach_weapon(context, weapon, rig, skeleton, grip_left=cs2_anim.two_hands_wanted(context))
    except Exception as exc:  # the import itself is done, only the grip failed
        operator.report({'WARNING'}, f"Imported, but not put in hands: {exc}")


class AM_OT_WeaponSelect(bpy.types.Operator):
    bl_idname = "am.weapon_select"
    bl_label = "Import Weapon"
    bl_options = {'REGISTER', 'UNDO'}
    
    remove_nla_and_keyframes: bpy.props.BoolProperty(
        name="Remove NLA/FCurves",
        description="Remove all NLA tracks and keyframes from the imported armature",
        default=False
    )
    initial_model: bpy.props.EnumProperty(
        name="Model",
        items=[('HD', "CS2 · New", "Start with the new model"),
               ('LEGACY', "CS:GO · Legacy", "Start with the old model")],
        default='HD'
    )
    remove_weapons_animations_bool: bpy.props.BoolProperty(
        name="Remove Weapons Animations",
        description="Remove all animations with 'weapons' in the name from the scene",
        default=False
    )
    attach_to_character: bpy.props.BoolProperty(
        name="Put In Hands Of Selected Character",
        description="Right hand on the grip, left hand on the weapon, like in the game",
        default=True
    )
    keep_skeleton: bpy.props.BoolProperty(
        name="Keep Weapon Skeleton",
        description="Keep the glTF armature of the model (first-person arm bones, moving parts). "
                    "Off: the weapon gets a plain empty as its root",
        default=False
    )
    character: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})

    def draw(self, context):
        self.layout.prop(self, "initial_model", expand=True)
        for prop in ("remove_nla_and_keyframes", "remove_weapons_animations_bool", "keep_skeleton"):
            self.layout.prop(self, prop)
        if self.character:
            self.layout.prop(self, "attach_to_character")

    def invoke(self, context, event):
        self.character = remember_character(context)
        return context.window_manager.invoke_props_dialog(self)

    def _import(self, context):
        weapon_id = context.scene.weapon_enum
        file_path = get_weapon_file_path(weapon_id)
        if file_path:
            self.character = remember_character(context)
            import_gltf(file_path)
            move_to_cursor(context, context.selected_objects)
            temp_collection = bpy.data.collections.new(name="temp_weapon")
            context.scene.collection.children.link(temp_collection)
            for obj in context.selected_objects:
                context.scene.collection.objects.unlink(obj)
                temp_collection.objects.link(obj)
                if obj.type == 'ARMATURE':
                    obj[cs2_anim.MODEL_PATH_KEY] = file_path

            bpy.ops.object.select_all(action='DESELECT')
            
            return temp_collection
        else:
            raise ValueError("File path for selected weapon not found.")

    def remove_weapons_animations(self, context):
       for action in list(bpy.data.actions):
          if action_name_contains(action, 'weapons'):
             bpy.data.actions.remove(action)
             

    @game_assets.deferred
    def execute(self, context):
        temp_collection = self._import(context)
        if temp_collection:
            if self.remove_nla_and_keyframes:
                self.clean_armature(context, temp_collection)
            if self.remove_weapons_animations_bool:
                self.remove_weapons_animations(context)

            imported = [obj.name for obj in temp_collection.objects]
            for obj in list(temp_collection.objects):
                temp_collection.objects.unlink(obj)
                context.scene.collection.objects.link(obj)
            bpy.data.collections.remove(temp_collection)
            if not self.keep_skeleton:
                drop_weapon_skeletons(context, imported)
            from . import cs2_skins
            for name in imported:
                root = bpy.data.objects.get(name)
                if root and cs2_anim.weapon_root(root) == root:
                    hd, legacy = cs2_skins.skin_meshes(root)
                    targets = (legacy if self.initial_model == 'LEGACY' else hd) or hd or legacy
                    cs2_skins._show_model(hd, legacy, targets)
                    if targets and not (self.attach_to_character and self.character):
                        context.view_layer.update()
                        targets[0].select_set(True)
                        context.view_layer.objects.active = targets[0]
                    break
            if self.attach_to_character:
                put_in_hands(self, context, imported, self.character)

        return {'FINISHED'}

    def clean_armature(self, context, collection):
        for obj in collection.objects:
            if obj.type == 'ARMATURE' and obj.animation_data:
                nla_tracks = obj.animation_data.nla_tracks
                for track in nla_tracks:
                    nla_tracks.remove(track)
                if obj.animation_data.action:
                    bpy.data.actions.remove(obj.animation_data.action, do_unlink=True)
                    obj.animation_data.action = None








################################################################################################################################################################################################################################   
################################################################################################################################################################################################################################
#Import Knife Operator
################################################################################################################################################################################################################################       
################################################################################################################################################################################################################################   



knife_items = [('knife_bayonet',"Bayonet Knife",""),
               ('knife_bowie', "Bowie Knife", ""),
               ('knife_butterfly', "Butterfly Knife", ""),
               ('knife_canis', "Survival Knife", ""),
               ('knife_cord', "Paracord Knife", ""),
               ('knife_css', "Classic Knife", ""),
               ('knife_default_t', "Default Knife T", ""),
               ('knife_default_ct', "Default Knife CT", ""),
               ('knife_falchion', "Falchion Knife", ""),
               ('knife_flip', "Flip Knife", ""),
               ('knife_gut', "Gut Knife", ""),
               ('knife_karambit', "Karambit Knife", ""),
               ('knife_kukri', "Kukri Knife", ""),
               ('knife_m9', "M9 Knife", ""),
               ('knife_navaja', "Navaja Knife", ""),
               ('knife_outdoor', "Nomad Knife", ""),
               ('knife_push', "Shadow Daggers", ""),
               ('knife_skeleton', "Skeleton Knife", ""),
               ('knife_stiletto', "Stiletto Knife", ""),
               ('knife_tactical', "Huntsman Knife", ""),
               ('knife_talon', "Talon Knife", ""),
               ('knife_ursus', "Ursus Knife", "")
               ]

def update_knife(self, context):
    print("Selected knife:", self.knife_enum)

_equipment_props["knife_enum"] = bpy.props.EnumProperty(
    name="knife",
    description="Choose a knife",
    items=lambda self, context: picture_items("knives", knife_items),
    update=update_knife
)

def get_knife_file_path(knife_id, *, source=None):
    addon_prefs = bpy.context.preferences.addons[ADDON_NAME].preferences
    knife_base_path = addon_prefs.knife_base_path

    mapping = {
        'knife_bayonet': "knife_bayonet\\weapon_knife_bayonet.gltf",
        'knife_bowie': "knife_bowie\\weapon_knife_bowie.gltf",
        'knife_butterfly': "knife_butterfly\\weapon_knife_butterfly.gltf",
        'knife_canis': "knife_canis\\weapon_knife_canis.gltf",
        'knife_cord': "knife_cord\\weapon_knife_cord.gltf",
        'knife_css': "knife_css\\weapon_knife_css.gltf",
        'knife_default_t': "knife_default_t\\weapon_knife_default_t.gltf",
        'knife_default_ct': "knife_default_ct\\weapon_knife_default_ct.gltf",
        'knife_falchion': "knife_falchion\\weapon_knife_falchion.gltf",
        'knife_flip': "knife_flip\\weapon_knife_flip.gltf",
        'knife_gut': "knife_gut\\weapon_knife_gut.gltf",
        'knife_karambit': "knife_karambit\\weapon_knife_karambit.gltf",
        'knife_kukri': "knife_kukri\\weapon_knife_kukri.gltf",
        'knife_m9': "knife_m9\\weapon_knife_m9.gltf",
        'knife_navaja': "knife_navaja\\weapon_knife_navaja.gltf",
        'knife_outdoor': "knife_outdoor\\weapon_knife_outdoor.gltf",
        'knife_push': "knife_push\\weapon_knife_push.gltf",
        'knife_skeleton': "knife_skeleton\\weapon_knife_skeleton.gltf",
        'knife_stiletto': "knife_stiletto\\weapon_knife_stiletto.gltf",
        'knife_tactical': "knife_tactical\\weapon_knife_tactical.gltf",
        'knife_talon': "knife_talon\\weapon_knife_talon.gltf",
        'knife_ursus': "knife_ursus\\weapon_knife_ursus.gltf"
    }
    return game_assets.resolve(os.path.join(knife_base_path, mapping.get(knife_id, "")), 'knife', knife_id, source=source)


class AM_OT_knifeSelect(bpy.types.Operator):
    bl_idname = "am.knife_select"
    bl_label = "Import knife"
    bl_options = {'REGISTER', 'UNDO'}
    
    remove_nla_and_keyframes: bpy.props.BoolProperty(
        name="Remove NLA/FCurves",
        description="Remove all NLA tracks and keyframes from the imported armature",
        default=False
    )
    remove_knifes_animations_bool: bpy.props.BoolProperty(
        name="Remove Knife Animations",
        description="Remove all animations with 'Weapons' in their name from the scene",
        default=False
    )
    attach_to_character: bpy.props.BoolProperty(
        name="Put In Hand Of Selected Character",
        description="Knife in the right hand like in the game",
        default=True
    )
    keep_skeleton: bpy.props.BoolProperty(
        name="Keep Weapon Skeleton",
        description="Keep the glTF armature of the model (first-person arm bones, moving parts). "
                    "Off: the weapon gets a plain empty as its root",
        default=False
    )
    character: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})

    def draw(self, context):
        for prop in ("remove_nla_and_keyframes", "remove_knifes_animations_bool", "keep_skeleton"):
            self.layout.prop(self, prop)
        if self.character:
            self.layout.prop(self, "attach_to_character")

    def invoke(self, context, event):
        self.character = remember_character(context)
        return context.window_manager.invoke_props_dialog(self)

    def _import(self, context):
        knife_id = context.scene.knife_enum
        file_path = get_knife_file_path(knife_id)
        if file_path:
            self.character = remember_character(context)
            import_gltf(file_path)
            move_to_cursor(context, context.selected_objects)
            temp_collection = bpy.data.collections.new(name="temp_knife")
            context.scene.collection.children.link(temp_collection)
            for obj in context.selected_objects:
                context.scene.collection.objects.unlink(obj)
                temp_collection.objects.link(obj)
                if obj.type == 'ARMATURE':
                    obj[cs2_anim.MODEL_PATH_KEY] = file_path
            
            bpy.ops.object.select_all(action='DESELECT')
            
            return temp_collection
        else:
            raise ValueError("File path for selected knife not found.")

    def remove_knifes_animations(self, context):
       for action in list(bpy.data.actions):
          if action_name_contains(action, 'weapons'):
             bpy.data.actions.remove(action)
             
    def clean_armature(self, context, collection):
        for obj in collection.objects:
            if obj.type == 'ARMATURE' and obj.animation_data:
                nla_tracks = obj.animation_data.nla_tracks
                for track in nla_tracks:
                    nla_tracks.remove(track)
                if obj.animation_data.action:
                    bpy.data.actions.remove(obj.animation_data.action, do_unlink=True)
                    obj.animation_data.action = None

    @game_assets.deferred
    def execute(self, context):
        temp_collection = self._import(context)
        if temp_collection:
            if self.remove_nla_and_keyframes:
                self.clean_armature(context, temp_collection)
            if self.remove_knifes_animations_bool:
                self.remove_knifes_animations(context)

            imported = [obj.name for obj in temp_collection.objects]
            for obj in list(temp_collection.objects):
                temp_collection.objects.unlink(obj)
                context.scene.collection.objects.link(obj)
            bpy.data.collections.remove(temp_collection)
            if not self.keep_skeleton:
                drop_weapon_skeletons(context, imported)
            if self.attach_to_character:
                put_in_hands(self, context, imported, self.character)

        return {'FINISHED'}

################################################################################################################################################################################################################################   
################################################################################################################################################################################################################################
#IMPORT AGENTS
################################################################################################################################################################################################################################       
################################################################################################################################################################################################################################   



preview_collections = {}

def get_addon_path():
    """Returns the path of the add-on directory."""
    return os.path.dirname(__file__)

def _bundled_agents():
    directory = os.path.join(get_addon_path(), "images")
    if directory in preview_collections:
        return preview_collections[directory]

    pcoll = bpy.utils.previews.new()
    pcoll.my_previews_dir = directory
    pcoll.my_previews = []

    if os.path.exists(directory):
        for i, name in enumerate(os.listdir(directory)):
            if name.lower().endswith(".png"):
                filepath = os.path.join(directory, name)
                thumb = pcoll.load(filepath, filepath, 'IMAGE')
                pcoll.my_previews.append((name, cs2_legacy_agents.title(name), name, thumb.icon_id, i))

    preview_collections[directory] = pcoll
    pcoll.game_previews = [entry for entry in pcoll.my_previews if not entry[0].startswith('tm_jumpsuit')]
    return pcoll


def enum_previews_from_directory_items(self, context):
    pcoll = _bundled_agents()
    prefs = get_addon_preferences()
    if not prefs or prefs.asset_source == 'GAME':
        return pcoll.game_previews
    game_base = prefs.asset_source == 'AUTO' and not prefs.agent_base_path
    return cs2_legacy_agents.choices(self, pcoll.game_previews if game_base else pcoll.my_previews)

class AM_OT_ImportAsset(bpy.types.Operator):
    """Import the selected asset."""
    bl_idname = "am.import_asset"
    bl_label = "Import Selected Asset"
    bl_options = {'REGISTER', 'UNDO'}

    @game_assets.deferred
    def execute(self, context):
        wm = context.window_manager
        selected_preview_name = wm.my_previews_enum
        agent_id = selected_preview_name.split('.')[0]
        file_path = get_agent_file_path(agent_id)
        
        if file_path:
            objects_before = set(bpy.data.objects)
            # bone_heuristic='TEMPERANCE' is passed inside import_gltf()
            import_gltf(file_path, agent=True)
            self.report({'INFO'}, f"Imported {agent_id}")
            # The export has blank eyeballs; give every new agent CS2 eyes.
            armature = next((o for o in bpy.data.objects if o not in objects_before and o.type == 'ARMATURE'), None)
            if armature is not None:
                armature["cs2_agent"] = agent_id
                base = armature.matrix_world @ Matrix.Scale(context.scene.unit_settings.scale_length, 4)
                armature[IMPORT_MATRIX_KEY] = [v for row in base for v in row]
                if not agent_id.startswith(cs2_legacy_agents.PREFIX):
                    setup_cs2_eyes(context, armature, wm.cs2_eye_color)
            move_to_cursor(context, [o for o in bpy.data.objects if o not in objects_before])
        else:
            self.report({'WARNING'}, "File path not found.")
        
        return {'FINISHED'}


# ------------------------------------------------------------------------------------------------
# Replace Agent (records 07.11): another agent on an existing character - its skeleton, IK RIG, animation,
# weapon, place and keys stay; only the meshes change. Every CS2 agent has the same skeleton, so the new
# agent's meshes are bound to the character's skeleton as they were to their own.
# ------------------------------------------------------------------------------------------------

def body_meshes(context, skeleton):
    """Meshes the skeleton deforms (the agent's body, head, gloves); weapons and props hang off bones instead."""
    return [o for o in context.scene.objects
            if o.type == 'MESH' and any(m.type == 'ARMATURE' and m.object is skeleton for m in o.modifiers)]


def is_glove_mesh(obj):
    return "glove" in obj.name.lower()


def replace_agent(context, obj, agent_id, keep_gloves=True):
    """Put agent `agent_id` on the character `obj` belongs to. Returns (meshes put on, message)."""
    rig, skeleton = character_armatures(context, obj)
    if skeleton is None or "pelvis" not in skeleton.data.bones:
        return 0, "Select a CS2 character (its mesh, skeleton or IK RIG)."
    file_path = get_agent_file_path(agent_id)
    if not file_path or not os.path.isfile(file_path):
        return 0, f"Agent file not found: {agent_id}"
    old = body_meshes(context, skeleton)
    if context.mode != 'OBJECT':
        bpy.ops.object.mode_set(mode='OBJECT')

    before = set(bpy.data.objects)
    import_gltf(file_path, agent=True)
    new_objs = [o for o in bpy.data.objects if o not in before]
    new_names = [o.name for o in new_objs]
    new_arm = next((o for o in new_objs if o.type == 'ARMATURE'), None)
    if new_arm is None:
        for o in new_objs:
            bpy.data.objects.remove(o)
        return 0, f"{agent_id}: no skeleton in the model."
    if new_arm.animation_data is not None:
        new_arm.animation_data_clear()
    # the same skeleton? (bone heads in armature space; the meshes are bound to these)
    shift = 0.0
    for b in new_arm.data.bones:
        ob = skeleton.data.bones.get(b.name)
        if ob is not None:
            shift = max(shift, (ob.head_local - b.head_local).length)
    # the eyes on the new agent first (its name tells its folder of eye masks), then the meshes move over
    if not agent_id.startswith(cs2_legacy_agents.PREFIX):
        setup_cs2_eyes(context, new_arm, context.window_manager.cs2_eye_color)
    context.view_layer.update()
    new_meshes = [o for o in new_objs if o.type == 'MESH']
    if agent_id.startswith(cs2_legacy_agents.PREFIX) and not any(map(is_glove_mesh, new_meshes)):
        # Infected characters have fully modelled hands in the body mesh.
        keep_gloves = False
    if keep_gloves and any(is_glove_mesh(o) for o in old):
        drop = [o for o in new_meshes if is_glove_mesh(o)]
        new_meshes = [o for o in new_meshes if o not in drop]
        for o in drop:
            data = o.data
            bpy.data.objects.remove(o)
            if data.users == 0:
                bpy.data.meshes.remove(data)
    kept = [o for o in old if keep_gloves and is_glove_mesh(o)]
    replaced = [o for o in old if o not in kept]

    # where the old body lived: its collections and its keys (visibility keyed by the player import)
    template = replaced[0] if replaced else None
    collections = list(template.users_collection) if template else list(skeleton.users_collection)
    ad = template.animation_data if template else None
    action, slot = (ad.action, ad.action_slot) if ad is not None and ad.action is not None else (None, None)

    arm_inv = new_arm.matrix_world.inverted()
    for mesh_obj in new_meshes:
        rel = arm_inv @ mesh_obj.matrix_world
        mesh_obj.parent = skeleton
        mesh_obj.parent_type = 'OBJECT'
        mesh_obj.matrix_parent_inverse = Matrix.Identity(4)
        mesh_obj.matrix_world = skeleton.matrix_world @ rel
        for m in mesh_obj.modifiers:
            if m.type == 'ARMATURE':
                m.object = skeleton
        for c in list(mesh_obj.users_collection):
            c.objects.unlink(mesh_obj)
        for c in collections:
            c.objects.link(mesh_obj)
        if action is not None:
            mesh_obj.animation_data_create()
            mesh_obj.animation_data.action = action
            if slot is not None:
                try:
                    mesh_obj.animation_data.action_slot = slot
                except (TypeError, RuntimeError):
                    pass
        if template is not None:
            mesh_obj.hide_render = template.hide_render
    for o in replaced:
        data = o.data
        bpy.data.objects.remove(o)
        if data is not None and data.users == 0:
            bpy.data.meshes.remove(data)
    arm_data = new_arm.data
    new_name = new_arm.name
    bpy.data.objects.remove(new_arm)
    if arm_data.users == 0:
        bpy.data.armatures.remove(arm_data)
    keep = {o.name for o in new_meshes}
    for n in new_names:
        o = bpy.data.objects.get(n)
        if o is not None and n not in keep and o.type != 'MESH':
            bpy.data.objects.remove(o)
    # a skeleton named after its model takes the new model's name (the eyes and the weapon grips read the agent
    # from it); a renamed one (the player import's "<player> (<agent>)") keeps its own
    if "models/" in skeleton.name or skeleton.name.startswith("cycles/legacy/"):
        skeleton.name = new_name
    skeleton["cs2_agent"] = agent_id
    _forget_cached_characters()
    context.view_layer.update()
    note = f" (bones differ by up to {shift:.2f} in: a different skeleton build)" if shift > 0.5 else ""
    return len(new_meshes), f"{agent_id} on {skeleton.name}: {len(new_meshes)} meshes" + (", gloves kept" if kept else "") + note


def _forget_cached_characters():
    try:
        cs2_anim._forget_characters()
    except Exception:  # noqa: BLE001 - only a cache
        pass


class OBJECT_OT_cs2_replace_agent(bpy.types.Operator):
    """Put the agent chosen above on the selected character: its skeleton, IK RIG, animation, weapon and place stay,
    only the body changes"""
    bl_idname = "object.cs2_replace_agent"
    bl_label = "Replace Agent"
    bl_options = {'REGISTER', 'UNDO'}

    keep_gloves: bpy.props.BoolProperty(name="Keep Gloves", default=True,
                                        description="Keep the character's gloves (else the new agent's own come with it)")

    @classmethod
    def poll(cls, context):
        return context.active_object is not None and owning_armature(context.active_object) is not None

    @game_assets.deferred
    def execute(self, context):
        agent_id = context.window_manager.my_previews_enum.split('.')[0]
        active = context.active_object
        selected = [o.name for o in context.selected_objects]
        active_name = active.name
        rig, skeleton = character_armatures(context, active)
        count, message = replace_agent(context, active, agent_id, self.keep_gloves)
        # the selection back (the import selected the new agent; its old meshes are gone)
        for o in context.selected_objects:
            o.select_set(False)
        for name in selected:
            if (o := context.view_layer.objects.get(name)) is not None:
                o.select_set(True)
        keep = context.view_layer.objects.get(active_name) or rig or skeleton
        if keep is not None and keep.name in context.view_layer.objects:
            keep.select_set(True)
            context.view_layer.objects.active = keep
        self.report({'INFO'} if count else {'WARNING'}, message)
        return {'FINISHED'} if count else {'CANCELLED'}


def get_agent_file_path(agent_id, *, source=None):
    addon_prefs = bpy.context.preferences.addons[ADDON_NAME].preferences
    if agent_id.startswith(cs2_legacy_agents.PREFIX):
        if (source or addon_prefs.asset_source) == 'GAME':
            raise ValueError("CS:GO agents require Auto or Local.")
        return cs2_legacy_agents.resolve(agent_id)
    agent_base_path = addon_prefs.agent_base_path
    mapping = {
        'ctm_diver_varianta': "ctm_diver\\ctm_diver_varianta.glb",
        'ctm_diver_variantb': "ctm_diver\\ctm_diver_variantb.glb",
        'ctm_diver_variantc': "ctm_diver\\ctm_diver_variantc.glb",
        #
        'ctm_fbi': "ctm_fbi\\ctm_fbi.glb",
        'ctm_fbi_varianta': "ctm_fbi\\ctm_fbi_varianta.glb",
        'ctm_fbi_variantb': "ctm_fbi\\ctm_fbi_variantb.glb",
        'ctm_fbi_variantc': "ctm_fbi\\ctm_fbi_variantc.glb",
        'ctm_fbi_variantd': "ctm_fbi\\ctm_fbi_variantd.glb",
        'ctm_fbi_variante': "ctm_fbi\\ctm_fbi_variante.glb",
        'ctm_fbi_variantf': "ctm_fbi\\ctm_fbi_variantf.glb",
        'ctm_fbi_variantg': "ctm_fbi\\ctm_fbi_variantg.glb",
        'ctm_fbi_varianth': "ctm_fbi\\ctm_fbi_varianth.glb",
        #
        'ctm_gendarmerie_varianta': "ctm_gendarmerie\\ctm_gendarmerie_varianta.glb",
        'ctm_gendarmerie_variantb': "ctm_gendarmerie\\ctm_gendarmerie_variantb.glb",
        'ctm_gendarmerie_variantc': "ctm_gendarmerie\\ctm_gendarmerie_variantc.glb",
        'ctm_gendarmerie_variantd': "ctm_gendarmerie\\ctm_gendarmerie_variantd.glb",
        'ctm_gendarmerie_variante': "ctm_gendarmerie\\ctm_gendarmerie_variante.glb",
        #
        'ctm_sas': "ctm_sas\\ctm_sas.glb",
        'ctm_sas_variantf': "ctm_sas\\ctm_sas_variantf.glb",
        'ctm_sas_variantg': "ctm_sas\\ctm_sas_variantg.glb",
        #
        'ctm_st6_variante': "ctm_st6\\ctm_st6_variante.glb",
        'ctm_st6_variantg': "ctm_st6\\ctm_st6_variantg.glb",
        'ctm_st6_varianti': "ctm_st6\\ctm_st6_varianti.glb",
        'ctm_st6_variantj': "ctm_st6\\ctm_st6_variantj.glb",
        'ctm_st6_variantk': "ctm_st6\\ctm_st6_variantk.glb",
        'ctm_st6_variantl': "ctm_st6\\ctm_st6_variantl.glb",
        'ctm_st6_variantm': "ctm_st6\\ctm_st6_variantm.glb",
        'ctm_st6_variantn': "ctm_st6\\ctm_st6_variantn.glb",
        #
        'ctm_swat_variante': "ctm_swat\\ctm_swat_variante.glb",
        'ctm_swat_variantf': "ctm_swat\\ctm_swat_variantf.glb",
        'ctm_swat_variantg': "ctm_swat\\ctm_swat_variantg.glb",
        'ctm_swat_varianth': "ctm_swat\\ctm_swat_varianth.glb",
        'ctm_swat_varianti': "ctm_swat\\ctm_swat_varianti.glb",
        'ctm_swat_variantj': "ctm_swat\\ctm_swat_variantj.glb",
        'ctm_swat_variantk': "ctm_swat\\ctm_swat_variantk.glb",
        #
        'tm_balkan_variantf': "tm_balkan\\tm_balkan_variantf.glb",
        'tm_balkan_variantg': "tm_balkan\\tm_balkan_variantg.glb",
        'tm_balkan_varianth': "tm_balkan\\tm_balkan_varianth.glb",
        'tm_balkan_varianti': "tm_balkan\\tm_balkan_varianti.glb",
        'tm_balkan_variantj': "tm_balkan\\tm_balkan_variantj.glb",
        'tm_balkan_variantl': "tm_balkan\\tm_balkan_variantl.glb",
        #
        'tm_jumpsuit_varianta': "tm_jumpsuit\\tm_jumpsuit_varianta.glb",
        'tm_jumpsuit_variantb': "tm_jumpsuit\\tm_jumpsuit_variantb.glb",
        'tm_jumpsuit_variantc': "tm_jumpsuit\\tm_jumpsuit_variantc.glb",
        #
        'tm_jungle_raider_varianta': "tm_jungle_raider\\tm_jungle_raider_varianta.glb",
        'tm_jungle_raider_variantb': "tm_jungle_raider\\tm_jungle_raider_variantb.glb",
        'tm_jungle_raider_variantb2': "tm_jungle_raider\\tm_jungle_raider_variantb2.glb",
        'tm_jungle_raider_variantc': "tm_jungle_raider\\tm_jungle_raider_variantc.glb",
        'tm_jungle_raider_variantd': "tm_jungle_raider\\tm_jungle_raider_variantd.glb",
        'tm_jungle_raider_variante': "tm_jungle_raider\\tm_jungle_raider_variante.glb",
        'tm_jungle_raider_variantf': "tm_jungle_raider\\tm_jungle_raider_variantf.glb",
        'tm_jungle_raider_variantf2': "tm_jungle_raider\\tm_jungle_raider_variantf2.glb",
        #
        'tm_leet_varianta': "tm_leet\\tm_leet_varianta.glb",
        'tm_leet_variantb': "tm_leet\\tm_leet_variantb.glb",
        'tm_leet_variantc': "tm_leet\\tm_leet_variantc.glb",
        'tm_leet_variantd': "tm_leet\\tm_leet_variantd.glb",
        'tm_leet_variante': "tm_leet\\tm_leet_variante.glb",
        'tm_leet_variantf': "tm_leet\\tm_leet_variantf.glb",
        'tm_leet_variantg': "tm_leet\\tm_leet_variantg.glb",
        'tm_leet_varianth': "tm_leet\\tm_leet_varianth.glb",
        'tm_leet_varianti': "tm_leet\\tm_leet_varianti.glb",
        'tm_leet_variantj': "tm_leet\\tm_leet_variantj.glb",
        'tm_leet_variantk': "tm_leet\\tm_leet_variantk.glb",
        #
        'tm_phoenix': "tm_phoenix\\tm_phoenix.glb",
        'tm_phoenix_varianta': "tm_phoenix\\tm_phoenix_varianta.glb",
        'tm_phoenix_variantb': "tm_phoenix\\tm_phoenix_variantb.glb",
        'tm_phoenix_variantc': "tm_phoenix\\tm_phoenix_variantc.glb",
        'tm_phoenix_variantd': "tm_phoenix\\tm_phoenix_variantd.glb",
        'tm_phoenix_variantf': "tm_phoenix\\tm_phoenix_variantf.glb",
        'tm_phoenix_variantg': "tm_phoenix\\tm_phoenix_variantg.glb",
        'tm_phoenix_varianth': "tm_phoenix\\tm_phoenix_varianth.glb",
        'tm_phoenix_varianti': "tm_phoenix\\tm_phoenix_varianti.glb",
        #
        'T_PRO_VARF': "tm_professional\\tm_professional_varf.glb",
        'T_PRO_VARF1': "tm_professional\\tm_professional_varf1.glb",
        'T_PRO_VARF2': "tm_professional\\tm_professional_varf2.glb",
        'T_PRO_VARF3': "tm_professional\\tm_professional_varf3.glb",
        'T_PRO_VARF4': "tm_professional\\tm_professional_varf4.glb",
        'T_PRO_VARF5': "tm_professional\\tm_professional_varf5.glb",
        'T_PRO_VARG': "tm_professional\\tm_professional_varg.glb",
        'T_PRO_VARH': "tm_professional\\tm_professional_varh.glb",
        'T_PRO_VARI': "tm_professional\\tm_professional_vari.glb",
        'T_PRO_VARJ': "tm_professional\\tm_professional_varj.glb",

    }
    return game_assets.resolve(os.path.join(agent_base_path, mapping.get(agent_id, "")), 'agent', agent_id, source=source)


################################################################################################################################################################################################################################       
################################################################################################################################################################################################################################   
#Add Subdivision and Bevel
################################################################################################################################################################################################################################       
################################################################################################################################################################################################################################   


class AM_OT_AddBevelAndSubdivisionModifier(bpy.types.Operator):
    """Add Bevel and Subdivision Modifiers to Selected Object"""
    bl_idname = "object.add_bevel_and_subdivision_modifier"
    bl_label = "Equipment SubDiv"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        obj = context.active_object
        if obj and obj.type == 'MESH':
            # Add Bevel modifier
            bevel_modifier = obj.modifiers.new(name="Bevel", type='BEVEL')
            # Add Subdivision Surface modifier
            subsurf_modifier = obj.modifiers.new(name="Subdivision", type='SUBSURF')

            # Reorder modifiers to ensure Bevel is first, followed by Subdivision
            bpy.ops.object.modifier_move_to_index(modifier="Bevel", index=0)
            bpy.ops.object.modifier_move_to_index(modifier="Subdivision", index=1)

            self.report({'INFO'}, "Bevel and Subdivision Modifiers added.")
        else:
            self.report({'WARNING'}, "No mesh object selected.")
            return {'CANCELLED'}

        return {'FINISHED'}


################################################################################################################################################################################################################################   
################################################################################################################################################################################################################################
#Add Subdivision (Body)
################################################################################################################################################################################################################################       
################################################################################################################################################################################################################################   



class AM_OT_AddSubdivisionModifier(bpy.types.Operator):
    """Add Subdivision Modifier to Selected Object"""
    bl_idname = "object.add_subdivision_modifier"
    bl_label = "Body Subdiv"
    bl_options = {'REGISTER', 'UNDO'}

    levels: bpy.props.IntProperty(
        name="Levels Viewport",
        description="Set the viewport subdivision levels",
        default=1,
        min=0,
        max=6
    )

    def execute(self, context):
        obj = context.active_object
        if obj and obj.type == 'MESH':
            # Add subdivision surface modifier
            modifier = obj.modifiers.new(name="Subdivision", type='SUBSURF')
            modifier.levels = self.levels

            # Move the modifier to the top of the stack
            bpy.ops.object.modifier_move_to_index(modifier="Subdivision", index=0)

            self.report({'INFO'}, "Subdivision Modifier added.")
        else:
            self.report({'WARNING'}, "No mesh object selected.")
            return {'CANCELLED'}

        return {'FINISHED'}

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self)


################################################################################################################################################################################################################################   
################################################################################################################################################################################################################################
#cLEAN THE MESH
################################################################################################################################################################################################################################       
################################################################################################################################################################################################################################   


class AM_OT_ModifyExample(bpy.types.Operator):
    """Example Modifier to convert tris to quads on a mesh"""
    bl_idname = "armature.modify_example"
    bl_label = "Example Modify Armature"
    bl_options = {'REGISTER', 'UNDO'}

    remove_shape_keys: bpy.props.BoolProperty(
        name="Remove Shape Keys",
        description="Remove all shape keys from the object",
        default=False,
    )

    def execute(self, context):
        # Ensure an object is selected
        if context.active_object is None or context.active_object.type != 'MESH':
            self.report({'WARNING'}, "No mesh selected.")
            return {'CANCELLED'}

        # Store current mode to return to it after operation
        current_mode = context.object.mode

        # Enter Edit Mode and select all faces
        bpy.ops.object.mode_set(mode='EDIT')
        bpy.ops.mesh.select_all(action='SELECT')

        # Convert tris to quads with various options
        bpy.ops.mesh.tris_convert_to_quads()
        bpy.ops.mesh.tris_convert_to_quads(materials=True)
        bpy.ops.mesh.tris_convert_to_quads(sharp=True, materials=True)
        bpy.ops.mesh.tris_convert_to_quads(seam=True, sharp=True, materials=True)
        bpy.ops.mesh.tris_convert_to_quads(vcols=True, seam=True, sharp=True, materials=True)
        bpy.ops.mesh.tris_convert_to_quads(uvs=True, vcols=True, seam=True, sharp=True, materials=True)
        bpy.ops.mesh.remove_doubles()

        # Exit Edit Mode
        bpy.ops.object.mode_set(mode=current_mode)

        # Conditionally remove all shape keys if the user has checked the option
        if self.remove_shape_keys:
            obj = context.active_object
            if obj and obj.type == 'MESH' and obj.data.shape_keys:
                obj.shape_key_clear()
                self.report({'INFO'}, "All shape keys removed.")
            else:
                self.report({'WARNING'}, "No mesh object with shape keys selected.")

        self.report({'INFO'}, "Example modification done.")
        return {'FINISHED'}


################################################################################################################################################################################################################################   
################################################################################################################################################################################################################################
#CLEAN ARMATURE
################################################################################################################################################################################################################################       
################################################################################################################################################################################################################################   

class AM_OT_CleanArmature(bpy.types.Operator):
    """Cleans the armature by organizing specified bones and setting display in front"""
    bl_idname = "armature.clean_armature"
    bl_label = "Clean Armature"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        # Enable armature to show in front
        context.object.show_in_front = True

        # Specified bone names to organize
        bone_names = [
            "pelvis","spine_0", "spine_1", "spine_2", "spine_3", "neck_0", "head_0", "arm_lower_l_twist1",
            "arm_lower_l_twist", "arm_lower_l_twist", "arm_upper_l_twist", "arm_lower_r_twist1", "arm_lower_r_twist", "arm_lower_r_twist1", "leg_upper_l_twist", "leg_upper_l_twist1", "leg_upper_r_twist", "leg_upper_r_twist1", "", "", "", "", "", "", "", "", "", "", 
            "clavicle_l", "arm_upper_l", "arm_lower_l", "hand_l", "finger_middle_0_l", "finger_middle_1_l", "finger_middle_2_l",
            "finger_pinky_0_l", "finger_pinky_1_l", "finger_pinky_2_l", "finger_index_0_l", "finger_index_1_l", "finger_index_2_l",
            "finger_thumb_0_l", "finger_thumb_1_l", "finger_thumb_2_l", "finger_ring_0_l", "finger_ring_1_l", "finger_ring_2_l",
            "clavicle_r", "arm_upper_r", "arm_lower_r", "hand_r", "finger_middle_0_r", "finger_middle_1_r", "finger_middle_2_r",
            "finger_pinky_0_r", "finger_pinky_1_r", "finger_pinky_2_r", "finger_index_0_r", "finger_index_1_r", "finger_index_2_r",
            "finger_thumb_0_r", "finger_thumb_1_r", "finger_thumb_2_r", "finger_ring_0_r", "finger_ring_1_r", "finger_ring_2_r",
            "leg_lower_l", "ankle_l", "ball_l", "leg_lower_r", "ankle_r", "ball_r", "arm_upper_r_twist"
        ]
        # Get the active armature object
        armature_obj = context.active_object

        # Proceed only if the active object is an armature
        if armature_obj and armature_obj.type == 'ARMATURE':
            bone_name_set = set(bone_names)

            for bone in armature_obj.data.bones:
                if bone.name in bone_name_set:
                    # Move specified bones to the first layer
                    set_bone_layer(armature_obj.data, bone, 0)
                else:
                    # Move unspecified bones to the second layer, clearing their first layer
                    set_bone_layer(armature_obj.data, bone, 1)
    
            for obj in context.selected_objects:
                if obj.type == 'ARMATURE' and obj.animation_data:
                    # Clear NLA Tracks
                    nla_tracks = obj.animation_data.nla_tracks
                    for track in list(nla_tracks):
                        nla_tracks.remove(track)

                    # Remove Actions
                    if obj.animation_data.action:
                        bpy.data.actions.remove(obj.animation_data.action, do_unlink=True)
                        obj.animation_data.action = None

                    self.report({'INFO'}, f"NLA and Actions removed from {obj.name}.")

        self.report({'INFO'}, "Armature cleaned.")
        return {'FINISHED'}
    
class AM_OT_RemoveNLAAndKeyframes(bpy.types.Operator):
    """Remove all NLA and Keyframes from the imported weapon's armature"""
    bl_idname = "am.remove_nla_keyframes"
    bl_label = "Remove NLA and Keyframes"

    def execute(self, context):
        for obj in context.selected_objects:
            if obj.type == 'ARMATURE' and obj.animation_data:
                # Clear NLA Tracks
                nla_tracks = obj.animation_data.nla_tracks
                for track in list(nla_tracks):
                    nla_tracks.remove(track)

                # Remove Actions
                if obj.animation_data.action:
                    bpy.data.actions.remove(obj.animation_data.action, do_unlink=True)
                    obj.animation_data.action = None

                self.report({'INFO'}, "NLA and Actions removed from {obj.name}.")
                return {'FINISHED'}


################################################################################################################################################################################################################################   
################################################################################################################################################################################################################################
#BASIC IK
################################################################################################################################################################################################################################       
################################################################################################################################################################################################################################   


class AM_OT_BasicIKSetup(bpy.types.Operator):
    """Sets up basic IK for armature"""
    bl_idname = "armature.basic_ik_setup"
    bl_label = "Basic IK Setup"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        armature = context.object
        # Ensure we're in object mode before switching to edit mode
        bpy.ops.object.mode_set(mode='OBJECT')
        bpy.ops.object.mode_set(mode='EDIT', toggle=False)
        
        for side in ['l', 'r']:
            hand_bone_name = f'hand_{side}'
            if hand_bone_name not in armature.data.edit_bones:
                self.report({'WARNING'}, f"Bone '{hand_bone_name}' not found.")
                continue
            
            hand_bone = armature.data.edit_bones[hand_bone_name]
            # Duplicate the hand bone for IK purposes
            new_ik_bone_name = f"{hand_bone_name}_IK"
            new_ik_bone = armature.data.edit_bones.new(name=new_ik_bone_name)
            new_ik_bone.head = hand_bone.head
            new_ik_bone.tail = hand_bone.tail
            new_ik_bone.roll = hand_bone.roll
            new_ik_bone.parent = None  # Ensure new IK bone is not parented
            assign_to_visible_layers(armature.data, new_ik_bone)

            # Adjust the tail of the arm_lower bone
            arm_lower_bone_name = f'arm_lower_{side}'
            if arm_lower_bone_name in armature.data.edit_bones:
                arm_lower_bone = armature.data.edit_bones[arm_lower_bone_name]
                arm_lower_bone.tail = new_ik_bone.head

########################## POLE BONES 
       
        for side in ['l', 'r']:
            arm_lower_bone_name = f'arm_lower_{side}'
            arm_lower_bone = armature.data.edit_bones.get(arm_lower_bone_name)
            if not arm_lower_bone:
                self.report({'WARNING'}, f"Bone '{arm_lower_bone_name}' not found.")
                continue

            # Create and position the pole bone
            pole_bone_name = f"arm_{side}_pole"
            pole_bone = armature.data.edit_bones.new(name=pole_bone_name)
            assign_to_visible_layers(armature.data, pole_bone)
            pole_bone.head = arm_lower_bone.head
            pole_bone.tail = pole_bone.head + Vector((0, 0.2, 0))
            pole_bone.parent = arm_lower_bone
            pole_bone.use_connect = False
            pole_bone.parent = None

            # Apply transformations
            offset_vector = Vector((-10, 0, 0))  # Global X-axis offset
            pole_bone.head += offset_vector
            pole_bone.tail += offset_vector
            
            
        for side in ['l', 'r']:
            leg_lower_bone_name = f'leg_lower_{side}'
            leg_lower_bone = armature.data.edit_bones.get(leg_lower_bone_name)
            if not leg_lower_bone:
                self.report({'WARNING'}, f"Bone '{leg_lower_bone_name}' not found.")
                continue

            # Create and position the leg pole bone
            pole_bone_name = f"leg_pole_{side}"
            pole_bone = armature.data.edit_bones.new(name=pole_bone_name)
            assign_to_visible_layers(armature.data, pole_bone)
            pole_bone.head = leg_lower_bone.head  # Start at the same position as leg_lower_{} bone's head
            pole_bone.tail = pole_bone.head + Vector((0, 0.2, 0))  # Small offset along Z-axis
            pole_bone.parent = leg_lower_bone
            pole_bone.use_connect = False
            pole_bone.parent = None

            # Apply transformations
            offset_vector = Vector((10, 0, 0))  # Global X-axis offset towards positive direction
            pole_bone.head += offset_vector
            pole_bone.tail += offset_vector
            
########################## POLE BONES

        # Switching back to object mode to apply pose mode changes
        bpy.ops.object.mode_set(mode='POSE')
        
        for side in ['l', 'r']:
            # Adding IK constraint to the arm_lower bone
            arm_lower_bone_name = f'arm_lower_{side}'
            ik_bone_name = f"hand_{side}_IK"
            arm_lower_bone = armature.pose.bones.get(arm_lower_bone_name)
            if arm_lower_bone:
                ik_constraint = arm_lower_bone.constraints.new(type='IK')
                ik_constraint.target = armature
                ik_constraint.subtarget = ik_bone_name
                ik_constraint.chain_count = 3

            # Adding Copy Transforms constraint to the hand bone
            hand_bone = armature.pose.bones.get(f'hand_{side}')
            if hand_bone:
                copy_transforms_constraint = hand_bone.constraints.new(type='COPY_TRANSFORMS')
                copy_transforms_constraint.name = f"Copy Transforms IK {side.upper()}"
                copy_transforms_constraint.target = armature
                copy_transforms_constraint.subtarget = ik_bone_name
        
        # Switching back to object mode to apply pose mode changes
        bpy.ops.object.mode_set(mode='POSE')
        
        # Setup for hands was here
        
        # New setup for legs
        for side in ['l', 'r']:
            # Duplicate the ankle bone for IK purposes
            ankle_bone_name = f'ankle_{side}'
            ik_bone_name = f"{ankle_bone_name}_IK"

            # Ensure we're back in edit mode for duplicating bones
            bpy.ops.object.mode_set(mode='EDIT')
            if ankle_bone_name not in armature.data.edit_bones:
                self.report({'WARNING'}, f"Bone '{ankle_bone_name}' not found.")
                continue
            
            ankle_bone = armature.data.edit_bones[ankle_bone_name]
            new_ik_bone = armature.data.edit_bones.new(name=ik_bone_name)
            new_ik_bone.head = ankle_bone.head
            new_ik_bone.tail = ankle_bone.tail
            new_ik_bone.roll = ankle_bone.roll
            new_ik_bone.parent = None  # Ensure new IK bone is not parented
            assign_to_visible_layers(armature.data, new_ik_bone)

            # Switching to pose mode to add IK constraint
            bpy.ops.object.mode_set(mode='POSE')
            leg_lower_bone_name = f'leg_lower_{side}'
            leg_lower_bone = armature.pose.bones.get(leg_lower_bone_name)
            if leg_lower_bone:
                ik_constraint = leg_lower_bone.constraints.new(type='IK')
                ik_constraint.target = armature
                ik_constraint.subtarget = ik_bone_name
                ik_constraint.chain_count = 2  # Chain length for legs
            
            # Adding Copy Transforms constraint to the ankle bone
            ankle_bone = armature.pose.bones.get(f'ankle_{side}')
            if ankle_bone:
                copy_transforms_constraint = ankle_bone.constraints.new(type='COPY_TRANSFORMS')
                copy_transforms_constraint.target = armature
                copy_transforms_constraint.subtarget = ik_bone_name
                
        for side in ['l', 'r']:
            arm_lower_bone_name = f'arm_lower_{side}'
            pole_bone_name = f'arm_{side}_pole'
            if arm_lower_bone_name in armature.pose.bones:
                # Access the IK constraint of the bone
                ik_constraints = [c for c in armature.pose.bones[arm_lower_bone_name].constraints if c.type == 'IK']
                if ik_constraints:  # Check if there is at least one IK constraint
                    ik_constraint = ik_constraints[0]
                    ik_constraint.pole_target = armature
                    ik_constraint.pole_subtarget = pole_bone_name
                    # Set pole angle
                    if side == 'l':
                        ik_constraint.pole_angle = -2.14675
                    else:  # side == 'r'
                        ik_constraint.pole_angle = 2.14675
            else:
                self.report({'WARNING'}, f"IK constraint or bone '{arm_lower_bone_name}' not found.")

        for side in ['l', 'r']:
            leg_lower_bone_name = f'leg_lower_{side}'
            pole_bone_name = f'leg_pole_{side}'
            if leg_lower_bone_name in armature.pose.bones:
                # Access the IK constraint of the bone
                ik_constraints = [c for c in armature.pose.bones[leg_lower_bone_name].constraints if c.type == 'IK']
                if ik_constraints:  # Check if there is at least one IK constraint
                    ik_constraint = ik_constraints[0]
                    ik_constraint.pole_target = armature
                    ik_constraint.pole_subtarget = pole_bone_name
                    # Set pole angle
                    if side == 'l':
                        ik_constraint.pole_angle = -1.79245
                    else:  # side == 'r'
                        ik_constraint.pole_angle = 1.79245
            else:
                self.report({'WARNING'}, f"IK constraint or bone '{leg_lower_bone_name}' not found.")
        
        # BoneWidget is a separate add-on; without it the shapes are skipped
        widgets = bone_widget_available(context)

        # List of IK bones to customize
        ik_bones = [f'hand_{side}_IK' for side in ['l', 'r']] + [f'ankle_{side}_IK' for side in ['l', 'r']]

        for bone_name in ik_bones:
            if bone_name in armature.pose.bones:
                # Deselect all bones
                bpy.ops.pose.select_all(action='DESELECT')
                # Set the bone as active and select it for the widget addon
                armature.data.bones.active = armature.data.bones[bone_name]
                armature.pose.bones[bone_name].select = True  # 5.0: selection lives on pose bones
                
                if widgets:
                    context.scene.widget_list = 'Circle'
                    bpy.ops.bonewidget.create_widget(relative_size=False, global_size=3)
            else:
                self.report({'WARNING'}, f"IK bone '{bone_name}' not found.")

        # Custom shapes for pole bones
        pole_bones = [(f'arm_{side}_pole', (0, 0, 1.5708)) for side in ['l', 'r']] + \
                     [(f'leg_pole_{side}', (0, 0, -1.5708)) for side in ['l', 'r']]

        for bone_name, rotation in pole_bones:
            if bone_name in armature.pose.bones:
                # Deselect all bones
                bpy.ops.pose.select_all(action='DESELECT')
                # Set the bone as active and select it for the widget addon
                armature.data.bones.active = armature.data.bones[bone_name]
                armature.pose.bones[bone_name].select = True
                
                if widgets:
                    context.scene.widget_list = 'Rhomboid'
                    bpy.ops.bonewidget.create_widget(relative_size=False, global_size=5, rotation=rotation)
            else:
                self.report({'WARNING'}, f"Pole bone '{bone_name}' not found.")

        # Move specified bones to the third layer
        bones_to_move = ['leg_lower_{}', 'arm_lower_{}', 'hand_{}', 'ankle_{}']
        for template in bones_to_move:
            for side in ['l', 'r']:
                bone_name = template.format(side)
                if bone_name in armature.pose.bones:
                    bone = armature.pose.bones[bone_name]
                    # Deselect all bones first
                    bpy.ops.pose.select_all(action='DESELECT')
                    # Select and move the bone to the third layer
                    bone.select = True
                    set_bone_layer(armature.data, bone.bone, 2)
                    
        def create_and_assign_group(bones, group_name, theme_id):
            # Bone groups were removed in 4.0. Their visible effect was the bone
            # color, which Blender now converts to a per-bone color - same here.
            for bone_name in bones:
                if bone_name in armature.data.bones:
                    # Select the bone
                    armature.data.bones.active = armature.data.bones[bone_name]
                    armature.pose.bones[bone_name].select = True
                    
                    # Color the bone like the group did
                    armature.data.bones[bone_name].color.palette = theme_id
            
            # Deselect all after assignment
            bpy.ops.pose.select_all(action='DESELECT')

        # Right side bones to group 'R' with green color
        right_bones = [f'hand_r_IK', f'arm_r_pole', f'leg_pole_r', f'ankle_r_IK']
        create_and_assign_group(right_bones, 'R', 'THEME03')

        # Left side bones to group 'L' with blue color
        left_bones = [f'hand_l_IK', f'arm_l_pole', f'leg_pole_l', f'ankle_l_IK']
        create_and_assign_group(left_bones, 'L', 'THEME09')
        
        self.change_bone_shape(context, 'finger_pinky_0_l', 'Circle', 0.4, (0, 0, 0), (0, 0.6, 0.2))    
        self.change_bone_shape(context, 'finger_pinky_1_l', 'Circle', 0.4, (0, 0, 0), (0, 0.3, 0.2))
        self.change_bone_shape(context, 'finger_pinky_2_l', 'Circle', 0.4, (0, 0, 0), (0, 0.3, 0.2))
        self.change_bone_shape(context, 'finger_ring_0_l', 'Circle', 0.4, (0, 0, 0), (0, 0.6, 0.2))    
        self.change_bone_shape(context, 'finger_ring_1_l', 'Circle', 0.4, (0, 0, 0), (0, 0.3, 0.2))
        self.change_bone_shape(context, 'finger_ring_2_l', 'Circle', 0.4, (0, 0, 0), (0, 0.3, 0.2))
        self.change_bone_shape(context, 'finger_middle_0_l', 'Circle', 0.4, (0, 0, 0), (0, 0.6, 0.2))
        self.change_bone_shape(context, 'finger_middle_1_l', 'Circle', 0.4, (0, 0, 0), (0, 0.3, 0.2))
        self.change_bone_shape(context, 'finger_middle_2_l', 'Circle', 0.4, (0, 0, 0), (0, 0.3, 0.2))
        self.change_bone_shape(context, 'finger_index_0_l', 'Circle', 0.4, (0, 0, 0), (0, 0.6, 0.2))
        self.change_bone_shape(context, 'finger_index_1_l', 'Circle', 0.4, (0, 0, 0), (0, 0.3, 0.2))
        self.change_bone_shape(context, 'finger_index_2_l', 'Circle', 0.4, (0, 0, 0), (0, 0.3, 0.2))
        self.change_bone_shape(context, 'finger_thumb_0_l', 'Circle', 0.4, (0, 0, 0), (-0.2, 0, 0))
        self.change_bone_shape(context, 'finger_thumb_1_l', 'Circle', 0.4, (0, 0, 0), (-0.2, 0.21, 0))
        self.change_bone_shape(context, 'finger_thumb_2_l', 'Circle', 0.4, (0, 0, 0), (-0.2, 0.19, 0))
        self.change_bone_shape(context, 'finger_pinky_0_r', 'Circle', 0.4, (0, 0, 0), (0, 0.6, -0.2))    
        self.change_bone_shape(context, 'finger_pinky_1_r', 'Circle', 0.4, (0, 0, 0), (0, 0.3, -0.2))
        self.change_bone_shape(context, 'finger_pinky_2_r', 'Circle', 0.4, (0, 0, 0), (0, 0.3, -0.2))
        self.change_bone_shape(context, 'finger_ring_0_r', 'Circle', 0.4, (0, 0, 0), (0, 0.6, -0.29))    
        self.change_bone_shape(context, 'finger_ring_1_r', 'Circle', 0.4, (0, 0, 0), (0, 0.3, -0.29))
        self.change_bone_shape(context, 'finger_ring_2_r', 'Circle', 0.4, (0, 0, 0), (0, 0.3, -0.29))
        self.change_bone_shape(context, 'finger_middle_0_r', 'Circle', 0.4, (0, 0, 0), (0, 0.6, -0.29))
        self.change_bone_shape(context, 'finger_middle_1_r', 'Circle', 0.4, (0, 0, 0), (0, 0.3, -0.29))
        self.change_bone_shape(context, 'finger_middle_2_r', 'Circle', 0.4, (0, 0, 0), (0, 0.3, -0.29))
        self.change_bone_shape(context, 'finger_index_0_r', 'Circle', 0.4, (0, 0, 0), (0, 0.6, -0.29))
        self.change_bone_shape(context, 'finger_index_1_r', 'Circle', 0.4, (0, 0, 0), (0, 0.3, -0.29))
        self.change_bone_shape(context, 'finger_index_2_r', 'Circle', 0.4, (0, 0, 0), (0, 0.3, -0.29))
        self.change_bone_shape(context, 'finger_thumb_0_r', 'Circle', 0.4, (0, 0, 0), (-0.2, 0, 0))
        self.change_bone_shape(context, 'finger_thumb_1_r', 'Circle', 0.4, (0, 0, 0), (-0.2, 0.21, 0))
        self.change_bone_shape(context, 'finger_thumb_2_r', 'Circle', 0.4, (0, 0, 0), (-0.2, 0.19, 0))
        self.change_bone_shape(context, 'finger_ring_3_l', 'Circle', 0.4, (0, 0, 0), (0, 0, 0.2))
        self.change_bone_shape(context, 'finger_ring_3_l', 'Circle', 0.4, (0, 0, 0), (0, 0, 0.2))
        self.change_bone_shape(context, 'finger_ring_3_l', 'Circle', 0.4, (0, 0, 0), (0, 0, 0.2))
        self.change_bone_shape(context, 'finger_ring_3_l', 'Circle', 0.4, (0, 0, 0), (0, 0, 0.2))
        self.change_bone_shape(context, 'finger_ring_3_l', 'Circle', 0.4, (0, 0, 0), (0, 0, 0.2))
        self.change_bone_shape(context, 'finger_ring_3_l', 'Circle', 0.4, (0, 0, 0), (0, 0, 0.2))
        self.change_bone_shape(context, 'finger_ring_3_l', 'Circle', 0.4, (0, 0, 0), (0, 0, 0.2))
        self.change_bone_shape(context, 'finger_ring_3_l', 'Circle', 0.4, (0, 0, 0), (0, 0, 0.2))
        self.change_bone_shape(context, 'finger_ring_3_l', 'Circle', 0.4, (0, 0, 0), (0, 0, 0.2))
        self.change_bone_shape(context, 'finger_ring_3_l', 'Circle', 0.4, (0, 0, 0), (0, 0, 0.2))
        self.change_bone_shape(context, 'finger_ring_3_l', 'Circle', 0.4, (0, 0, 0), (0, 0, 0.2))
        self.change_bone_shape(context, 'finger_ring_3_l', 'Circle', 0.4, (0, 0, 0), (0, 0, 0.2))
        self.change_bone_shape(context, 'finger_ring_3_l', 'Circle', 0.4, (0, 0, 0), (0, 0, 0.2))
        self.change_bone_shape(context, 'finger_ring_3_l', 'Circle', 0.4, (0, 0, 0), (0, 0, 0.2))
        self.change_bone_shape(context, 'neck_0', 'Circle', 2.5, (0, 0, 0), (0, 0, 0))
        self.change_bone_shape(context, 'arm_lower_l_twist1', 'Paddle (square)', 6, (1.5708, 0, 0), (0, 0, 0))
        self.change_bone_shape(context, 'arm_lower_l_twist', 'Paddle (square)', 6, (1.5708, 0, 0), (0, 0, 0))
        self.change_bone_shape(context, 'arm_upper_l_twist', 'Paddle (square)', 6, (1.5708, 0, 0), (0, 0, 0))
        self.change_bone_shape(context, 'leg_upper_l_twist', 'Paddle (square)', 6, (-1.5708, 0, 0), (0, 0, 0))
        self.change_bone_shape(context, 'leg_upper_l_twist1', 'Paddle (square)', 6, (-1.5708, 0, 0), (0, 0, 0))
        self.change_bone_shape(context, 'arm_lower_r_twist1', 'Paddle (square)', 6, (-1.5708, 0, 0), (0, 0, 0))
        self.change_bone_shape(context, 'arm_lower_r_twist', 'Paddle (square)', 6, (-1.5708, 0, 0), (0, 0, 0))
        self.change_bone_shape(context, 'arm_upper_r_twist', 'Paddle (square)', 6, (-1.5708, 0, 0), (0, 0, 0))
        self.change_bone_shape(context, 'leg_upper_r_twist', 'Paddle (square)', 6, (1.5708, 0, 0), (0, 0, 0))
        self.change_bone_shape(context, 'leg_upper_r_twist1', 'Paddle (square)', 6, (1.5708, 0, 0), (0, 0, 0))
        self.change_bone_shape(context, 'pelvis', 'Torso', 10, (-1.5708, 0, 0), (0, 0, 0))
        self.change_bone_shape(context, 'ball_l', 'Sphere (half)', 1, (0, 0, 0), (0, 4.15, 0))
        self.change_bone_shape(context, 'ball_r', 'Sphere (half)', 1, (0, 0, 0), (0, 4.15, 0))


      
        self.report({'INFO'}, "Basic IK Setup Complete.")
        if not widgets:
            self.report({'WARNING'}, "BoneWidget add-on not found: bone shapes were skipped.")
        return {'FINISHED'}
    
    def change_bone_shape(self, context, bone_name, widget_shape, global_size, rotation, translation=None):
        """
        Changes the shape of a specified bone and optionally adjusts its translation.

        :param context: Blender context.
        :param bone_name: The name of the bone to change the shape of.
        :param widget_shape: The shape of the widget to use.
        :param global_size: The global size of the widget.
        :param rotation: The rotation of the widget (tuple of 3 values).
        :param translation: Optional translation adjustment as a tuple (x, y, z).
        """
        armature = context.object

        if bone_name in armature.pose.bones:
            # Ensure the bone is in pose mode to change its shape
            bpy.ops.object.mode_set(mode='POSE')

            # Set the bone as active and select it
            armature.data.bones.active = armature.data.bones[bone_name]
            bone = armature.pose.bones[bone_name]
            # 3.3 selected the bone when making it active, 5.0 does not
            bone.select = True

            if bone_widget_available(context):
                # Set the widget list to the desired shape
                context.scene.widget_list = widget_shape

                # Create the widget with specified parameters
                bpy.ops.bonewidget.create_widget(relative_size=False, global_size=global_size, rotation=rotation)

            # Adjust custom shape translation if specified
            if translation:
                bone.custom_shape_translation = translation

            # Deselect all after changes
            bpy.ops.pose.select_all(action='DESELECT')
        else:
            self.report({'WARNING'}, f"Bone '{bone_name}' not found.")


                
        self.report({'INFO'}, "Basic IK Setup Complete.")
        return {'FINISHED'}


################################################################################################################
#CHARACTER: DUPLICATE AND POSE LIBRARY
################################################################################################################


def owning_armature(obj):
    """Armature a selected object belongs to: itself, a parent or its Armature modifier."""
    probe = obj
    while probe is not None:
        if probe.type == 'ARMATURE' and probe.get(cs2_face.BOARD) and probe.parent:
            probe = probe.parent
            continue
        if probe.type == 'ARMATURE':
            return probe
        probe = probe.parent
    if obj is not None and obj.type == 'MESH':
        for modifier in obj.modifiers:
            if modifier.type == 'ARMATURE' and modifier.object is not None:
                return modifier.object
    return None


def constraint_target_armatures(armature):
    """Other armatures the bones of `armature` copy their transforms from."""
    targets = []
    for pose_bone in armature.pose.bones:
        for constraint in pose_bone.constraints:
            target = getattr(constraint, "target", None)
            if target is not None and target is not armature and target.type == 'ARMATURE' and target not in targets:
                targets.append(target)
    return targets


def character_armatures(context, obj):
    """(posed armature, deforming armature) of the character `obj` belongs to.

    After Complete IK RIG the deforming skeleton is hidden and copies the bones of
    IK_CONTROLLER_CS2, so the rig is the armature that gets posed. Without a rig
    both are the same armature."""
    armature = owning_armature(obj)
    if armature is None:
        return None, None
    rigs = constraint_target_armatures(armature)
    if rigs:
        return rigs[0], armature
    for other in context.scene.objects:
        if other.type == 'ARMATURE' and other is not armature and armature in constraint_target_armatures(other):
            return armature, other
    return armature, armature


def character_objects(context, rig, skeleton):
    """Scene objects that make up a character: both armatures, their children
    (meshes, gloves, attached items), meshes they deform and the rig's pole-line helpers."""
    in_view_layer = set(context.view_layer.objects)
    found = []

    def add(obj):
        if obj is not None and obj in in_view_layer and obj not in found:
            found.append(obj)
            for child in obj.children:
                add(child)

    add(rig)
    add(skeleton)
    for obj in in_view_layer:
        if obj.type == 'MESH' and any(m.type == 'ARMATURE' and m.object in (rig, skeleton) for m in obj.modifiers):
            add(obj)
    for pose_bone in rig.pose.bones:
        shape = pose_bone.custom_shape
        hooks = [m.object for m in getattr(shape, "modifiers", ()) if m.type == 'HOOK' and m.object]
        if hooks:
            add(shape)
            for hook in hooks:
                add(hook)
    return found


class OBJECT_OT_cs2_fix_rig_scale(bpy.types.Operator):
    """Make an IK RIG made before this fix scale the character in one piece (it used to stretch)"""
    bl_idname = "object.cs2_fix_rig_scale"
    bl_label = "Fix Rig Scaling"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        if context.active_object is None or owning_armature(context.active_object) is None:
            return False
        rig, skeleton = cs2_anim.cached_armatures(context, context.active_object)
        return rig is not skeleton

    @game_assets.deferred
    def execute(self, context):
        rig, skeleton = character_armatures(context, context.active_object)
        upgraded = repair_game_bind(context, skeleton)
        if bind_skeleton_to_rig(skeleton, rig) or upgraded:
            self.report({'INFO'}, f"{rig.name} now scales the whole character.")
        else:
            self.report({'INFO'}, f"{rig.name} already scales correctly.")
        return {'FINISHED'}


DUPLICATE_SOURCE_KEY = "cs2_duplicate_source"


class OBJECT_OT_cs2_duplicate_character(bpy.types.Operator):
    """Duplicate the selected character with its meshes, gloves and IK RIG, then move the copy"""
    bl_idname = "object.cs2_duplicate_character"
    bl_label = "Duplicate Character"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return context.active_object is not None and owning_armature(context.active_object) is not None

    def invoke(self, context, event):
        result = self.execute(context)
        if 'FINISHED' in result:
            bpy.ops.transform.translate('INVOKE_DEFAULT')
        return result

    def execute(self, context):
        if context.mode != 'OBJECT':
            bpy.ops.object.mode_set(mode='OBJECT')
        rig, skeleton = character_armatures(context, context.active_object)
        objects = character_objects(context, rig, skeleton)
        view_layer = context.view_layer

        # bpy.ops.object.duplicate remaps parents, modifiers, constraints, drivers
        # and custom shapes to the copies, but it only takes visible, selectable
        # objects: the hidden IK skeleton and pole helpers are shown for the call.
        hidden_layers = []
        for obj in objects:
            for collection in obj.users_collection:
                layer = find_layer_collection(view_layer.layer_collection, collection)
                if layer is not None and layer.hide_viewport and layer not in hidden_layers:
                    hidden_layers.append(layer)
        state = {obj.name: (obj.hide_viewport, obj.hide_get(), obj.hide_select) for obj in objects}

        for layer in hidden_layers:
            layer.hide_viewport = False
        bpy.ops.object.select_all(action='DESELECT')
        for obj in objects:
            obj.hide_viewport = False
            obj.hide_set(False)
            obj.hide_select = False
            obj.select_set(True)
            obj[DUPLICATE_SOURCE_KEY] = obj.name
        view_layer.objects.active = rig

        copies = {}
        try:
            bpy.ops.object.duplicate()
        finally:
            # The copies carry the source name in the property, so originals and
            # copies get the visibility the originals had.
            for obj in list(bpy.data.objects):
                source = obj.get(DUPLICATE_SOURCE_KEY)
                if source is None:
                    continue
                del obj[DUPLICATE_SOURCE_KEY]
                if source not in state:
                    continue
                hide_viewport, hidden, hide_select = state[source]
                obj.hide_viewport = hide_viewport
                obj.hide_select = hide_select
                if obj.name in view_layer.objects:
                    obj.hide_set(hidden)
                if obj.name != source:
                    copies[source] = obj
            for layer in hidden_layers:
                layer.hide_viewport = True

        copy_rig = copies.get(rig.name)
        if copy_rig is None:
            self.report({'WARNING'}, "Nothing was duplicated.")
            return {'CANCELLED'}
        copy_skel = copies.get(skeleton.name)
        if copy_skel:
            for obj in copies.values():
                if obj.get(cs2_face.cs2_teeth.TUNED):
                    cs2_face.cs2_teeth.personal_enamel(obj,copy_skel)
        bpy.ops.object.select_all(action='DESELECT')
        copy_rig.select_set(True)
        view_layer.objects.active = copy_rig
        self.report({'INFO'}, f"Duplicated {copy_rig.name} ({len(copies)} objects).")
        return {'FINISHED'}


# The star under the feet of Complete IK RIG: it places the whole character, so
# "Keep Placement" leaves it alone and the pose lands where the character stands.
PLACEMENT_BONES = {"Master_CTRL"}
POSE_FILE_VERSION = 1


def pose_library_dir():
    prefs = bpy.context.preferences.addons[ADDON_NAME].preferences
    if prefs.pose_library_path:
        folder = bpy.path.abspath(prefs.pose_library_path)
    else:
        folder = bpy.utils.user_resource('CONFIG', path="cs2_asset_manager_v3/poses")
    os.makedirs(folder, exist_ok=True)
    return folder


def pose_file_path(name):
    return os.path.join(pose_library_dir(), name + ".json")


def safe_pose_name(name):
    return "".join(c if c.isalnum() or c in " -_." else "_" for c in name).strip(" .")


def bone_rotation_values(pose_bone):
    if pose_bone.rotation_mode == 'QUATERNION':
        return list(pose_bone.rotation_quaternion)
    if pose_bone.rotation_mode == 'AXIS_ANGLE':
        return list(pose_bone.rotation_axis_angle)
    return list(pose_bone.rotation_euler)


def set_bone_rotation(pose_bone, mode, values):
    """Apply a saved rotation, converting it when the bone uses another rotation mode."""
    if pose_bone.rotation_mode == mode:
        if mode == 'QUATERNION':
            pose_bone.rotation_quaternion = values
        elif mode == 'AXIS_ANGLE':
            pose_bone.rotation_axis_angle = values
        else:
            pose_bone.rotation_euler = values
        return
    if mode == 'QUATERNION':
        quaternion = Quaternion(values)
    elif mode == 'AXIS_ANGLE':
        quaternion = Quaternion(values[1:], values[0])
    else:
        quaternion = Euler(values, mode).to_quaternion()
    if pose_bone.rotation_mode == 'QUATERNION':
        pose_bone.rotation_quaternion = quaternion
    elif pose_bone.rotation_mode == 'AXIS_ANGLE':
        axis, angle = quaternion.to_axis_angle()
        pose_bone.rotation_axis_angle = (angle, *axis)
    else:
        pose_bone.rotation_euler = quaternion.to_euler(pose_bone.rotation_mode, pose_bone.rotation_euler)


def bone_custom_values(pose_bone):
    """Numeric custom properties of a bone (rig switches), part of the pose."""
    values = {}
    for key in pose_bone.keys():
        value = pose_bone[key]
        if isinstance(value, (int, float)):
            values[key] = value
    return values


def skeleton_visual_pose(context, rig, skeleton):
    """Local transforms that reproduce what the deforming skeleton shows now,
    constraints included, without the rig's placement. Lets a pose made with
    IK RIG be applied to a character that has no rig."""
    depsgraph = context.evaluated_depsgraph_get()
    rig_eval = rig.evaluated_get(depsgraph)
    placement = rig_eval.matrix_world.copy()
    master = rig_eval.pose.bones.get("Master_CTRL")
    if master is not None:
        placement = placement @ master.matrix @ master.bone.matrix_local.inverted()
    unplace = skeleton.matrix_world.inverted() @ placement.inverted() @ skeleton.matrix_world

    skeleton_eval = skeleton.evaluated_get(depsgraph)
    pose = {pose_bone.name: unplace @ pose_bone.matrix for pose_bone in skeleton_eval.pose.bones}
    result = {}
    for pose_bone in skeleton_eval.pose.bones:
        rest = pose_bone.bone.matrix_local
        if pose_bone.parent is not None:
            reference = pose[pose_bone.parent.name] @ pose_bone.parent.bone.matrix_local.inverted() @ rest
        else:
            reference = rest
        basis = reference.inverted() @ pose[pose_bone.name]
        result[pose_bone.name] = [list(row) for row in basis]
    return result


def keyframe_pose_bone(pose_bone):
    group = pose_bone.name
    pose_bone.keyframe_insert("location", group=group)
    if pose_bone.rotation_mode == 'QUATERNION':
        pose_bone.keyframe_insert("rotation_quaternion", group=group)
    elif pose_bone.rotation_mode == 'AXIS_ANGLE':
        pose_bone.keyframe_insert("rotation_axis_angle", group=group)
    else:
        pose_bone.keyframe_insert("rotation_euler", group=group)
    pose_bone.keyframe_insert("scale", group=group)


_pose_enum_items = []


def pose_enum_items(self, context):
    # Blender keeps no copy of dynamic enum strings, so the list stays referenced.
    global _pose_enum_items
    try:
        names = sorted(f[:-5] for f in os.listdir(pose_library_dir()) if f.lower().endswith(".json"))
    except OSError:
        names = []
    _pose_enum_items = [(name, name, "") for name in names] or [('NONE', "(no saved poses)", "")]
    return _pose_enum_items


class CS2_OT_pose_save(bpy.types.Operator):
    """Save the pose of the selected character to the pose library"""
    bl_idname = "cs2_pose.save"
    bl_label = "Save Pose"

    @classmethod
    def poll(cls, context):
        return context.active_object is not None and owning_armature(context.active_object) is not None

    def execute(self, context):
        wm = context.window_manager
        rig, skeleton = character_armatures(context, context.active_object)
        name = safe_pose_name(wm.cs2_pose_name)
        if not name:
            number = 1
            while os.path.exists(pose_file_path(f"Pose {number}")):
                number += 1
            name = f"Pose {number}"
        replaced = os.path.exists(pose_file_path(name))

        bones = {}
        for pose_bone in rig.pose.bones:
            bones[pose_bone.name] = {
                "location": list(pose_bone.location),
                "rotation_mode": pose_bone.rotation_mode,
                "rotation": bone_rotation_values(pose_bone),
                "scale": list(pose_bone.scale),
                "props": bone_custom_values(pose_bone),
            }
        data = {"version": POSE_FILE_VERSION, "name": name, "armature": rig.name,
                "ik_rig": rig is not skeleton, "bones": bones}
        if rig is not skeleton:
            data["skeleton"] = skeleton_visual_pose(context, rig, skeleton)

        with open(pose_file_path(name), 'w', encoding='utf-8') as pose_file:
            json.dump(data, pose_file, indent=1)
        wm.cs2_pose = name
        self.report({'INFO'}, f"Pose '{name}' {'replaced' if replaced else 'saved'}.")
        return {'FINISHED'}


class CS2_OT_pose_apply(bpy.types.Operator):
    """Apply the chosen pose to the selected character (bones are matched by name)"""
    bl_idname = "cs2_pose.apply"
    bl_label = "Apply Pose"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return (context.active_object is not None and owning_armature(context.active_object) is not None
                and context.window_manager.cs2_pose != 'NONE')

    def execute(self, context):
        wm = context.window_manager
        path = pose_file_path(wm.cs2_pose)
        try:
            with open(path, 'r', encoding='utf-8') as pose_file:
                data = json.load(pose_file)
        except (OSError, ValueError) as exc:
            self.report({'ERROR'}, f"Could not read {path}: {exc}")
            return {'CANCELLED'}

        rig, skeleton = character_armatures(context, context.active_object)
        target_has_rig = rig is not skeleton
        if target_has_rig and not data.get("ik_rig"):
            self.report({'WARNING'}, "This pose was saved without IK RIG and cannot drive an IK RIG.")
            return {'CANCELLED'}
        # A pose made with IK RIG goes onto a rig-less character through the
        # skeleton it produced; otherwise the posed bones are copied by name.
        use_skeleton = data.get("ik_rig") and not target_has_rig

        applied = []
        if use_skeleton:
            for name, rows in data.get("skeleton", {}).items():
                pose_bone = rig.pose.bones.get(name)
                if pose_bone is None or (wm.cs2_pose_selected_only and not pose_bone.select):
                    continue
                pose_bone.matrix_basis = Matrix(rows)
                applied.append(pose_bone)
        else:
            for name, values in data.get("bones", {}).items():
                pose_bone = rig.pose.bones.get(name)
                if pose_bone is None or (wm.cs2_pose_selected_only and not pose_bone.select):
                    continue
                if wm.cs2_pose_keep_placement and name in PLACEMENT_BONES:
                    continue
                pose_bone.location = values["location"]
                set_bone_rotation(pose_bone, values["rotation_mode"], values["rotation"])
                pose_bone.scale = values["scale"]
                for key, value in values.get("props", {}).items():
                    if key in pose_bone.keys():
                        pose_bone[key] = value
                applied.append(pose_bone)

        if not applied:
            self.report({'WARNING'}, "No bone of this character matches the pose.")
            return {'CANCELLED'}
        if context.scene.tool_settings.use_keyframe_insert_auto:
            for pose_bone in applied:
                keyframe_pose_bone(pose_bone)
        self.report({'INFO'}, f"Pose '{wm.cs2_pose}' applied to {len(applied)} bones of {rig.name}.")
        return {'FINISHED'}


class CS2_OT_pose_delete(bpy.types.Operator):
    """Delete the chosen pose from the pose library"""
    bl_idname = "cs2_pose.delete"
    bl_label = "Delete Pose"

    @classmethod
    def poll(cls, context):
        return context.window_manager.cs2_pose != 'NONE'

    def invoke(self, context, event):
        return context.window_manager.invoke_confirm(self, event)

    def execute(self, context):
        name = context.window_manager.cs2_pose
        try:
            os.remove(pose_file_path(name))
        except OSError as exc:
            self.report({'ERROR'}, f"Could not delete '{name}': {exc}")
            return {'CANCELLED'}
        self.report({'INFO'}, f"Pose '{name}' deleted.")
        return {'FINISHED'}


class VIEW3D_PT_cs2_pose_library(bpy.types.Panel):
    bl_label = "Pose Library"
    bl_idname = "VIEW3D_PT_cs2_pose_library"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "CS2 Asset Manager"
    bl_order = 3

    def draw(self, context):
        layout = self.layout
        layout.scale_y = 1.2
        wm = context.window_manager
        rig, skeleton = cs2_anim.cached_armatures(context, context.active_object)

        box = layout.box()
        if rig is None:
            box.label(text="Select a character", icon='INFO')
        else:
            box.label(text=rig.name + ("  (IK RIG)" if rig is not skeleton else ""), icon='ARMATURE_DATA')
        row = box.row(align=True)
        row.prop(wm, "cs2_pose_name", text="", icon='GREASEPENCIL')
        row.operator(CS2_OT_pose_save.bl_idname, text="Save", icon='FILE_TICK')

        cs2_anim.draw_fist_sliders(layout, context)

        box = layout.box()
        row = box.row(align=True)
        row.prop(wm, "cs2_pose", text="")
        row.operator(CS2_OT_pose_delete.bl_idname, text="", icon='X')
        box.operator(CS2_OT_pose_apply.bl_idname, text="Apply Pose", icon='POSE_HLT')
        column = box.column(align=True)
        column.prop(wm, "cs2_pose_selected_only")
        column.prop(wm, "cs2_pose_keep_placement")

        layout.operator("wm.path_open", text="Open Pose Folder", icon='FILE_FOLDER').filepath = pose_library_dir()


################################################################################################################
#EYES
################################################################################################################

# CS2 draws the iris with the csgo_eyeball shader: eyeball_*_color.png is projected
# from the front onto the eyeball patch of the head mesh, centred on the
# eyeball_l/r bone. The glTF export keeps only the head texture, whose eyeball area
# is blank white. Here the projection is baked into a UV map and a node group
# mixes the eye texture into the head material.
EYE_COLORS = [
    ('brown_01', "Brown", "eyeball_brown_01"),
    ('brown_light', "Light Brown", "eyeball_brown_light"),
    ('brown_dark', "Dark Brown", "eyeball_brown_dark"),
    ('blue_brown', "Blue-Brown", "eyeball_blue_brown"),
]
EYE_UV_MAP = "CS2_EyeUV"
EYE_MASK_ATTRIBUTE = "CS2_EyeMask"
EYE_LOOK_PROPERTY = "cs2_eye_look"
EYE_NODE_LABEL = "CS2 Eyes"
# csgo_eyeball.vmat: g_flEyeBallRadius1 0.6 inches. The eye texture spans the eyeball
# diameter, so its iris (0.39 of the width) comes out ~12 mm like a real one. The
# eyeball patches of the heads measure 14-16 mm from the bone (ctm_fbi, tm_leet).
EYEBALL_RADIUS = 0.6 * 0.0254
# Armature space of the imported agents is in inches with Source axes, so sizes are
# measured against the distance between the eyeball bones (64-76 mm on the agents).
EYE_DISTANCE = 0.07


def eye_texture_path(variant):
    prefs = bpy.context.preferences.addons[ADDON_NAME].preferences
    path = os.path.join(prefs.agent_base_path, "shared", "materials", "eyes", f"eyeball_{variant}_color.png")
    if prefs.asset_source == 'GAME' or (prefs.asset_source == 'AUTO' and not os.path.isfile(path)):
        from . import cs2_skins
        prefix = f'characters/models/shared/materials/eyes/eyeball_{variant}_color_'
        try:
            name = next((p for p in cs2_skins.pak().entries if p.startswith(prefix) and p.endswith('.vtex_c')), None)
            return (cs2_skins.texture_file(name) if name else '') or ''
        except (OSError, ValueError, KeyError, RuntimeError):
            return ''
    return path


def agent_model_dir(armature):
    """Folder of the agent in the decompiled models, taken from the glTF object name
    ("characters/models/ctm_fbi/ctm_fbi_variantb.vmdl_c" -> <agents path>/ctm_fbi)."""
    parts = armature.name.split("/")
    if "models" not in parts or parts.index("models") + 1 >= len(parts):
        return None
    prefs = bpy.context.preferences.addons[ADDON_NAME].preferences
    if armature.name.startswith("agents/models/") and prefs.asset_source != 'LOCAL':
        from . import cs2_skins
        prefix = f'characters/models/{parts[parts.index("models") + 1]}/materials/'
        try:
            return [path for n in cs2_skins.pak().entries
                    if n.startswith(prefix) and '_eyemask' in n and n.endswith('.vtex_c')
                    and (path := cs2_skins.texture_file(n))]
        except (OSError, RuntimeError, ValueError, KeyError):
            return None
    folder = os.path.join(prefs.agent_base_path, parts[parts.index("models") + 1])
    return folder if os.path.isdir(folder) else None


def pick_eyemasks(mesh, to_armature, heads, unit, near_faces, model_dir):
    """Head materials whose eyeballs are part of the face mesh: among the agent's
    *_eyemask textures pick the one that covers the eyeball (vertices on the ~15 mm
    sphere, normal facing out) and leaves the skin 20-30 mm away clear. Variants
    often use another variant's mask (tm_phoenix balaclavas, ctm_fbi heads), so the
    material name alone is not enough. Returns {material: mask path}."""
    import numpy
    if model_dir is None:
        return {}
    if isinstance(model_dir, list):
        folder, files = "", model_dir
    else:
        folder = os.path.join(model_dir, "materials")
        try:
            files = sorted(f for f in os.listdir(folder) if "_eyemask" in f.lower() and f.lower().endswith(".png"))
        except OSError:
            return {}
    uv_layer = next((layer for layer in mesh.uv_layers if layer.active_render), None)
    if not files or uv_layer is None:
        return {}

    rotation = to_armature.to_3x3().normalized()
    samples = {}
    for polygon in near_faces:
        for loop_index in polygon.loop_indices:
            vertex = mesh.vertices[mesh.loops[loop_index].vertex_index]
            position = to_armature @ vertex.co
            for head in heads.values():
                offset = position - head
                distance = offset.length / unit
                if distance > 0.03 or distance < 1e-6:
                    continue
                eyeball, skin = samples.setdefault(polygon.material_index, ([], []))
                if 0.012 < distance < 0.017 and (rotation @ vertex.normal).normalized().dot(offset.normalized()) > 0.95:
                    eyeball.append(tuple(uv_layer.data[loop_index].uv))
                elif distance > 0.02:
                    skin.append(tuple(uv_layer.data[loop_index].uv))

    images_before = set(bpy.data.images)
    reds = {}

    def coverage(path, uvs):
        if path not in reds:
            image = bpy.data.images.load(path, check_existing=True)
            width, height = image.size
            pixels = numpy.empty(len(image.pixels), dtype=numpy.float32)
            image.pixels.foreach_get(pixels)
            reds[path] = (pixels.reshape(height, width, image.channels)[:, :, 0], width, height)
        red, width, height = reds[path]
        if not uvs:
            return 0.0
        return float(numpy.mean([red[int(v * height) % height, int(u * width) % width] for u, v in uvs]))

    chosen = {}
    for material_index, (eyeball, skin) in samples.items():
        material = mesh.materials[material_index]
        if material is None or len(eyeball) < 4:
            continue
        scored = []
        for name in files:
            path = os.path.join(folder, name)
            on_eye, on_skin = coverage(path, eyeball), coverage(path, skin)
            if on_eye > 0.5 and on_skin < 0.15:
                scored.append((on_eye - on_skin, path))
        if scored:
            chosen[material] = max(scored)[1]

    # Masks that were only loaded for the comparison are dropped again.
    for image in set(bpy.data.images) - images_before:
        if image.users == 0 and bpy.path.abspath(image.filepath) not in {bpy.path.abspath(p) for p in chosen.values()}:
            bpy.data.images.remove(image)
    return chosen


def fit_sphere(points):
    import numpy
    p = numpy.array([tuple(v) for v in points])
    a = numpy.hstack([2 * p, numpy.ones((len(p), 1))])
    b = (p * p).sum(axis=1)
    solution = numpy.linalg.lstsq(a, b, rcond=None)[0]
    center = solution[:3]
    radius = float(numpy.sqrt(max(solution[3] + center.dot(center), 0.0)))
    residual = float(numpy.abs(numpy.linalg.norm(p - center, axis=1) - radius).max())
    return Vector(center), radius, residual


def find_eyeballs(mesh_obj, to_armature, eye_heads, unit):
    """Eyeballs of a head: small vertex islands lying on a sphere of ~15 mm around
    an eyeball bone. `unit` = armature units per meter.
    Returns {side: (center, radius, vertex indices)}."""
    import bmesh
    bm = bmesh.new()
    bm.from_mesh(mesh_obj.data)
    bm.verts.ensure_lookup_table()
    positions = [to_armature @ v.co for v in bm.verts]
    found = {}
    seen = set()
    for side, head in eye_heads.items():
        for start in bm.verts:
            if start.index in seen or (positions[start.index] - head).length > 0.02 * unit:
                continue
            island, stack, too_big = [], [start], False
            seen.add(start.index)
            while stack:
                vert = stack.pop()
                island.append(vert.index)
                if len(island) > 400 or (positions[vert.index] - head).length > 0.03 * unit:
                    too_big = True
                for edge in vert.link_edges:
                    other = edge.other_vert(vert)
                    if other.index not in seen:
                        seen.add(other.index)
                        stack.append(other)
            if too_big or len(island) < 8:
                continue
            center, radius, residual = fit_sphere([positions[i] for i in island])
            if (0.011 * unit < radius < 0.019 * unit and residual < 0.0015 * unit
                    and (center - head).length < 0.006 * unit):
                found[side] = (center, radius, island)
    bm.free()
    return found


def eye_axes(armature):
    """Right and up of the face in armature space (Source axes after the glTF
    import); the iris is projected along forward."""
    bones = armature.data.bones
    middle = (bones["eyeball_l"].head_local + bones["eyeball_r"].head_local) / 2
    head, pelvis = bones.get("head_0"), bones.get("pelvis")
    if head is None or pelvis is None:
        return None
    up = (head.head_local - pelvis.head_local).normalized()
    forward = middle - head.head_local
    forward -= up * forward.dot(up)
    if forward.length < 1e-6:
        return None
    forward.normalize()
    return forward.cross(up), up


def mix_socket(sockets, identifier):
    return next(s for s in sockets if s.identifier == identifier)


def ensure_eye_group(variant, image):
    # Source stores an iris mask in alpha. The sclera has valid RGB but
    # zero alpha, so straight-alpha sampling would turn it black.
    image.alpha_mode = 'NONE'
    name = f"CS2 Eyes ({variant})"
    group = bpy.data.node_groups.get(name)
    if group is not None:
        for node in group.nodes:
            if node.type == 'TEX_IMAGE' and node.image:
                node.image.alpha_mode = 'NONE'
        return group
    group = bpy.data.node_groups.new(name, 'ShaderNodeTree')
    interface = group.interface
    interface.new_socket("Color", in_out='OUTPUT', socket_type='NodeSocketColor')
    interface.new_socket("Roughness", in_out='OUTPUT', socket_type='NodeSocketFloat')
    interface.new_socket("Head Color", in_out='INPUT', socket_type='NodeSocketColor')
    socket = interface.new_socket("Head Roughness", in_out='INPUT', socket_type='NodeSocketFloat')
    socket.default_value = 0.5
    interface.new_socket("Eye Mask", in_out='INPUT', socket_type='NodeSocketFloat')
    socket = interface.new_socket("Pupil Size", in_out='INPUT', socket_type='NodeSocketFloat')
    socket.default_value, socket.min_value, socket.max_value = 0.07, 0.0, 0.2
    socket = interface.new_socket("Eye Roughness", in_out='INPUT', socket_type='NodeSocketFloat')
    socket.default_value, socket.min_value, socket.max_value = 0.05, 0.0, 1.0

    nodes, links = group.nodes, group.links
    group_in = nodes.new('NodeGroupInput')
    group_in.location = (-1000, 0)
    group_out = nodes.new('NodeGroupOutput')
    group_out.location = (700, 0)

    uv = nodes.new('ShaderNodeUVMap')
    uv.uv_map = EYE_UV_MAP
    uv.location = (-1000, 400)
    look = nodes.new('ShaderNodeAttribute')
    look.attribute_type = 'OBJECT'
    look.attribute_name = EYE_LOOK_PROPERTY
    look.location = (-1000, 250)
    aim = nodes.new('ShaderNodeVectorMath')
    aim.operation = 'SUBTRACT'
    aim.location = (-800, 400)
    links.new(uv.outputs['UV'], aim.inputs[0])
    links.new(look.outputs['Vector'], aim.inputs[1])

    texture = nodes.new('ShaderNodeTexImage')
    texture.image = image
    texture.extension = 'EXTEND'
    texture.location = (-550, 500)
    links.new(aim.outputs['Vector'], texture.inputs['Vector'])

    # Pupil: the texture has none, the shader draws it (g_flEyePupilSize1).
    offset = nodes.new('ShaderNodeVectorMath')
    offset.operation = 'SUBTRACT'
    offset.inputs[1].default_value = (0.5, 0.5, 0.0)
    offset.location = (-550, 200)
    links.new(aim.outputs['Vector'], offset.inputs[0])
    distance = nodes.new('ShaderNodeVectorMath')
    distance.operation = 'LENGTH'
    distance.location = (-380, 200)
    links.new(offset.outputs['Vector'], distance.inputs[0])
    edge_in = nodes.new('ShaderNodeMath')
    edge_in.operation = 'SUBTRACT'
    edge_in.inputs[1].default_value = 0.008
    edge_in.location = (-380, 50)
    links.new(group_in.outputs['Pupil Size'], edge_in.inputs[0])
    edge_out = nodes.new('ShaderNodeMath')
    edge_out.operation = 'ADD'
    edge_out.inputs[1].default_value = 0.008
    edge_out.location = (-380, -100)
    links.new(group_in.outputs['Pupil Size'], edge_out.inputs[0])
    pupil = nodes.new('ShaderNodeMapRange')
    pupil.interpolation_type = 'SMOOTHSTEP'
    pupil.inputs['To Min'].default_value = 1.0
    pupil.inputs['To Max'].default_value = 0.0
    pupil.location = (-200, 150)
    links.new(distance.outputs['Value'], pupil.inputs['Value'])
    links.new(edge_in.outputs['Value'], pupil.inputs['From Min'])
    links.new(edge_out.outputs['Value'], pupil.inputs['From Max'])
    eye_color = nodes.new('ShaderNodeMix')
    eye_color.data_type = 'RGBA'
    eye_color.location = (0, 400)
    links.new(pupil.outputs['Result'], eye_color.inputs['Factor'])
    links.new(texture.outputs['Color'], mix_socket(eye_color.inputs, 'A_Color'))
    mix_socket(eye_color.inputs, 'B_Color').default_value = (0.004, 0.003, 0.003, 1.0)

    # Mask: the eyeball islands found on the mesh, or the head's eyemask texture.
    mask_attribute = nodes.new('ShaderNodeAttribute')
    mask_attribute.attribute_type = 'GEOMETRY'
    mask_attribute.attribute_name = EYE_MASK_ATTRIBUTE
    mask_attribute.location = (-200, -150)
    mask = nodes.new('ShaderNodeMath')
    mask.operation = 'MAXIMUM'
    mask.use_clamp = True
    mask.location = (0, -150)
    links.new(mask_attribute.outputs['Fac'], mask.inputs[0])
    links.new(group_in.outputs['Eye Mask'], mask.inputs[1])

    color = nodes.new('ShaderNodeMix')
    color.data_type = 'RGBA'
    color.location = (300, 200)
    links.new(mask.outputs['Value'], color.inputs['Factor'])
    links.new(group_in.outputs['Head Color'], mix_socket(color.inputs, 'A_Color'))
    links.new(mix_socket(eye_color.outputs, 'Result_Color'), mix_socket(color.inputs, 'B_Color'))
    links.new(mix_socket(color.outputs, 'Result_Color'), group_out.inputs['Color'])

    roughness = nodes.new('ShaderNodeMix')
    roughness.data_type = 'FLOAT'
    roughness.location = (300, -150)
    links.new(mask.outputs['Value'], roughness.inputs['Factor'])
    links.new(group_in.outputs['Head Roughness'], mix_socket(roughness.inputs, 'A_Float'))
    links.new(group_in.outputs['Eye Roughness'], mix_socket(roughness.inputs, 'B_Float'))
    links.new(mix_socket(roughness.outputs, 'Result_Float'), group_out.inputs['Roughness'])
    return group


def add_eyes_to_material(material, group, mask_path=None):
    tree = material.node_tree
    bsdf = next((n for n in tree.nodes if n.type == 'BSDF_PRINCIPLED'), None) if tree else None
    if bsdf is None:
        return False
    node = next((n for n in tree.nodes if n.type == 'GROUP' and n.label == EYE_NODE_LABEL), None)
    if node is None:
        node = tree.nodes.new('ShaderNodeGroup')
        node.node_tree = group
        node.label = EYE_NODE_LABEL
        node.location = (bsdf.location.x - 300, bsdf.location.y + 300)
        for group_input, bsdf_input in (("Head Color", 'Base Color'), ("Head Roughness", 'Roughness')):
            socket = bsdf.inputs[bsdf_input]
            if socket.is_linked:
                tree.links.new(socket.links[0].from_socket, node.inputs[group_input])
            else:
                node.inputs[group_input].default_value = socket.default_value
        tree.links.new(node.outputs['Color'], bsdf.inputs['Base Color'])
        tree.links.new(node.outputs['Roughness'], bsdf.inputs['Roughness'])
    else:
        node.node_tree = group
    if mask_path is not None and not node.inputs['Eye Mask'].is_linked:
        mask = tree.nodes.new('ShaderNodeTexImage')
        mask.image = bpy.data.images.load(mask_path, check_existing=True)
        mask.image.colorspace_settings.name = 'Non-Color'
        mask.label = "CS2 Eye Mask"
        mask.location = (node.location.x - 450, node.location.y - 250)
        separate = tree.nodes.new('ShaderNodeSeparateColor')
        separate.location = (node.location.x - 180, node.location.y - 250)
        tree.links.new(mask.outputs['Color'], separate.inputs['Color'])
        tree.links.new(separate.outputs['Red'], node.inputs['Eye Mask'])
    return True


def setup_cs2_eyes(context, obj, variant):
    """Add CS2 eyes to the character `obj` belongs to. Returns (eyes added, message)."""
    rig, skeleton = character_armatures(context, obj)
    if skeleton is None or "eyeball_l" not in skeleton.data.bones or "eyeball_r" not in skeleton.data.bones:
        return 0, "This character has no eyeball bones."
    image_path = eye_texture_path(variant)
    if not os.path.isfile(image_path):
        return 0, f"Eye texture not found: {image_path}"
    group = ensure_eye_group(variant, bpy.data.images.load(image_path, check_existing=True))
    bones = skeleton.data.bones
    heads = {side: bones["eyeball_" + side].head_local.copy() for side in ("l", "r")}
    axes = eye_axes(skeleton)
    if axes is None:
        return 0, "This character has no head_0/pelvis bones to orient the eyes."
    right, up = axes
    unit = (heads["l"] - heads["r"]).length / EYE_DISTANCE
    model_dir = agent_model_dir(skeleton)

    eyes_added = 0
    for mesh_obj in [o for o in context.scene.objects if o.type == 'MESH' and owning_armature(o) is skeleton]:
        mesh = mesh_obj.data
        to_armature = skeleton.matrix_world.inverted() @ mesh_obj.matrix_world
        eyeballs = find_eyeballs(mesh_obj, to_armature, heads, unit)
        centers = {side: (eyeballs[side][0], eyeballs[side][1]) if side in eyeballs else (heads[side], EYEBALL_RADIUS * unit)
                   for side in heads}
        near_faces = [p for p in mesh.polygons
                      if min(((to_armature @ p.center) - c).length for c, _ in centers.values()) < 0.03 * unit]

        # Materials that get eyes: the ones on the eyeball islands, otherwise the
        # head materials that have an eyemask texture.
        materials = {}
        if eyeballs:
            eye_verts = {i for side in eyeballs for i in eyeballs[side][2]}
            for polygon in near_faces:
                if polygon.vertices[0] in eye_verts and mesh.materials[polygon.material_index] is not None:
                    materials[mesh.materials[polygon.material_index]] = None
            values = [1.0 if i in eye_verts else 0.0 for i in range(len(mesh.vertices))]
            attribute = mesh.attributes.get(EYE_MASK_ATTRIBUTE) or mesh.attributes.new(EYE_MASK_ATTRIBUTE, 'FLOAT', 'POINT')
            attribute.data.foreach_set("value", values)
        else:
            materials = pick_eyemasks(mesh, to_armature, heads, unit, near_faces, model_dir)
        if not materials:
            continue

        uv_layers = mesh.uv_layers
        active_index = uv_layers.active_index
        layer = uv_layers.get(EYE_UV_MAP) or uv_layers.new(name=EYE_UV_MAP, do_init=False)
        uv_layers.active_index = active_index
        slots = {i for i, m in enumerate(mesh.materials) if m in materials}
        for polygon in near_faces:
            if polygon.material_index not in slots:
                continue
            for loop_index in polygon.loop_indices:
                position = to_armature @ mesh.vertices[mesh.loops[loop_index].vertex_index].co
                center, radius = min(centers.values(), key=lambda c: (position - c[0]).length)
                offset = position - center
                layer.data[loop_index].uv = (offset.dot(right) / (2 * radius) + 0.5,
                                             offset.dot(up) / (2 * radius) + 0.5)

        for material, mask_path in materials.items():
            add_eyes_to_material(material, group, mask_path)
        if EYE_LOOK_PROPERTY not in mesh_obj.keys():
            mesh_obj[EYE_LOOK_PROPERTY] = (0.0, 0.0, 0.0)
            mesh_obj.id_properties_ui(EYE_LOOK_PROPERTY).update(
                min=-0.3, max=0.3, soft_min=-0.3, soft_max=0.3, step=1,
                description="Where the eyes look: X left/right, Y up/down")
        mesh_obj.update_tag()
        eyes_added += len(eyeballs) if eyeballs else 2

    if not eyes_added:
        return 0, "No eyeballs found on this character (covered face?)."
    return eyes_added, f"Eyes added to {skeleton.name}."


def character_eye_meshes(context, obj):
    rig, skeleton = cs2_anim.cached_armatures(context, obj)
    if skeleton is None:
        return []
    return [o for o in context.scene.objects
            if o.type == 'MESH' and EYE_LOOK_PROPERTY in o.keys() and owning_armature(o) is skeleton]


class OBJECT_OT_cs2_add_eyes(bpy.types.Operator):
    """Add CS2 eyes (iris, pupil, wet look) to the selected character, or change their color"""
    bl_idname = "object.cs2_add_eyes"
    bl_label = "Add Eyes"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return context.active_object is not None and owning_armature(context.active_object) is not None

    def execute(self, context):
        if context.mode != 'OBJECT':
            bpy.ops.object.mode_set(mode='OBJECT')
        added, message = setup_cs2_eyes(context, context.active_object, context.window_manager.cs2_eye_color)
        self.report({'INFO'} if added else {'WARNING'}, message)
        return {'FINISHED'} if added else {'CANCELLED'}


################################################################################################################
#REGISTER PATH
################################################################################################################

def _update_assets_root(prefs, context):
    if not _loading_prefs:
        apply_detected_paths(prefs, prefs.assets_root, report=True)


class MyAddonPreferences(bpy.types.AddonPreferences):
    bl_idname = __name__  

    asset_source: EnumProperty(name="Model source", items=game_assets.SOURCES,
                               default='AUTO', update=game_assets.changed)
    game_cache: StringProperty(name="Cache location", subtype='DIR_PATH',
        description="Parent folder for CS2AssetManagerV3 (default: LocalAppData)")
    assets_root: bpy.props.StringProperty(
        name="Assets Folder", subtype='DIR_PATH',
        description="The folder with all the decompiled assets (agents, weapons, gloves, Black Ops 2 animations): "
                    "the paths below are found inside it",
        update=_update_assets_root)
    gloves_base_path: bpy.props.StringProperty(name="Decompiled Glove Path", subtype='DIR_PATH')
    weapons_base_path: bpy.props.StringProperty(name="Decompiled Weapons Path", subtype='DIR_PATH')
    knife_base_path: bpy.props.StringProperty(name="Decompiled Knives Path", subtype='DIR_PATH')
    agent_base_path: bpy.props.StringProperty(name="Decompiled Agents Path", subtype='DIR_PATH')
    legacy_agents_path: StringProperty(
        name="CS:GO Agents", subtype='DIR_PATH', update=cs2_legacy_agents.changed,
        description="Select cycles/legacy containing the agent folders and shared materials")
    pose_library_path: bpy.props.StringProperty(
        name="Pose Library Path", subtype='DIR_PATH',
        description="Folder with saved poses (empty: config/cs2_asset_manager_v3/poses of this Blender)")
    cs2_game_path: bpy.props.StringProperty(
        name="CS2 Game Folder (game/csgo)", subtype='DIR_PATH',
        description="Folder with pak01_dir.vpk (empty: found through Steam)", update=game_assets.changed)
    cod_anims_path: bpy.props.StringProperty(
        name="Black Ops 2 Animations (xanims)", subtype='DIR_PATH',
        description="Folder with the .cast animations exported by Greyhound (empty: no Black Ops 2 section)")
    mw2_anims_path: bpy.props.StringProperty(
        name="Modern Warfare 2 Animations (mw2_xanims)", subtype='DIR_PATH',
        description="Folder 'mw2_xanims' with the .cast animations taken from MW2 (empty: no MW2 section)")
    maza_path: bpy.props.StringProperty(
        name="CS:GO Animations (ZIP)", subtype='FILE_PATH',
        description="Additional local CS:GO animation pack")
    csgo_packs_path: bpy.props.StringProperty(
        name="CS:GO Packs Folder", subtype='DIR_PATH',
        description="Folder containing compatible ZIP archives, in addition to packs in the Blender configuration folder")
    
    def draw(self, context):
        layout = self.layout
        cs2_update.draw(layout, save_setup=True)
        source = layout.row(align=True)
        source.enabled = not game_assets._waiting
        source.prop(self, "asset_source", expand=True)
        folders = layout.column()
        folders.use_property_split = True
        folders.use_property_decorate = False
        folders.prop(self, "cs2_game_path", text="CS2 Game Folder")
        if self.asset_source != 'LOCAL':
            game = game_assets.archive()
            if not game:
                folders.label(text="Select the CS2 game/csgo folder", icon='ERROR')
            elif not self.cs2_game_path:
                folders.label(text=game, icon='CHECKMARK')
            folders.prop(self, "game_cache")
        folders.prop(self, "csgo_packs_path")
        folders.prop(self, "maza_path", text="CS:GO ZIP")
        if self.asset_source != 'GAME':
            folders.separator()
            row = folders.row(align=True)
            row.prop(self, "assets_root")
            row.operator("myaddon.detect_paths", text="", icon='FILE_REFRESH')
            if _path_report:
                folders.label(text=_path_report)
            for prop, label in zip(PATH_KEYS[:4], ("Gloves", "Weapons", "Knives", "Agents")):
                folders.prop(self, prop, text=label)
            cs2_legacy_agents.draw(folders, self)
        folders.separator()
        folders.prop(self, "pose_library_path", text="Pose Library")
        folders.prop(self, "cod_anims_path", text="Black Ops 2")
        folders.prop(self, "mw2_anims_path", text="Modern Warfare 2")

# ------------------------------------------------------------------------------------------------
# Asset folders found by themselves (records 19.10: the add-on and the assets go to a friend as one
# archive, so nobody should type paths)
# ------------------------------------------------------------------------------------------------

_path_report = ""
_loading_prefs = False
PATH_KEYS = ("gloves_base_path", "weapons_base_path", "knife_base_path", "agent_base_path", "cod_anims_path",
             "cs2_game_path", "mw2_anims_path")


def detect_asset_paths(root, max_depth=7):
    """Folders of the assets under root, by what they contain:
    gloves: bare_arms + glove_* folders; weapons: ak47/awp/deagle + knife folders; agents:
    several tm_* and ctm_* folders; Black Ops 2: a folder with .cast animations ("xanims");
    game data: the folder with the pack of game files for a PC without CS2."""
    found = {}
    if not root or not os.path.isdir(root):
        return found
    root = os.path.normpath(root)
    base_depth = root.count(os.sep)
    for folder, dirs, files in os.walk(root):
        depth = folder.count(os.sep) - base_depth
        if depth >= max_depth:
            dirs[:] = []
        low = {d.lower() for d in dirs}
        dirs[:] = [d for d in dirs if not d.startswith('.') and d.lower() not in ("materials", "_images", "trash", "__pycache__")]
        if "gloves_base_path" not in found and "bare_arms" in low and any(d.startswith("glove_") for d in low):
            found["gloves_base_path"] = folder + os.sep
        if "weapons_base_path" not in found and "knife" in low and len(low & {"ak47", "awp", "deagle", "m4a4", "glock18"}) >= 2:
            found["weapons_base_path"] = folder + os.sep
            found["knife_base_path"] = os.path.join(folder, next(d for d in os.listdir(folder) if d.lower() == "knife")) + os.sep
        if "agent_base_path" not in found and sum(d.startswith("tm_") for d in low) >= 2 and sum(d.startswith("ctm_") for d in low) >= 2:
            found["agent_base_path"] = folder + os.sep
        casts = sum(f.lower().endswith(".cast") for f in files[:400]) >= 20
        mw2 = os.path.basename(folder).lower() == cs2_anim_mw2_folder()
        if "mw2_anims_path" not in found and casts and mw2:
            found["mw2_anims_path"] = folder
        elif "cod_anims_path" not in found and casts and not mw2:
            found["cod_anims_path"] = folder
        if "cs2_game_path" not in found and cs2_gamedata.GAME_DATA_PACK in files:
            found["cs2_game_path"] = folder
        if len(found) == len(PATH_KEYS):
            break
    return found


def cs2_anim_mw2_folder():
    from . import cod_anim
    return cod_anim.MW2_FOLDER


def apply_detected_paths(prefs, root, report=False):
    global _path_report
    found = detect_asset_paths(bpy.path.abspath(root))
    for key, value in found.items():
        setattr(prefs, key, value)
    names = {"gloves_base_path": "gloves", "weapons_base_path": "weapons", "knife_base_path": "knives",
             "agent_base_path": "agents", "cod_anims_path": "Black Ops 2", "cs2_game_path": "game data",
             "mw2_anims_path": "Modern Warfare 2"}
    missing = [names[k] for k in PATH_KEYS if k not in found]
    _path_report = ("Found: " + ", ".join(names[k] for k in PATH_KEYS if k in found) +
                    ("  |  not found: " + ", ".join(missing) if missing else "")) if root else ""
    if "cs2_game_path" in found:
        install_shipped_data(found["cs2_game_path"])
    if found:
        save_preferences()
        if "gloves_base_path" in found:
            cs2_viewmodel.refresh_sleeves()
    return found


def install_shipped_data(folder):
    """Animation previews and poses that come with the game data pack go where this Blender
    keeps its own; files already there are left alone."""
    import shutil
    config = os.path.join(bpy.utils.user_resource('CONFIG'), "cs2_asset_manager_v3")
    for sub in ("anim_previews", "poses"):
        src = os.path.join(folder, sub)
        if not os.path.isdir(src):
            continue
        for here, dirs, files in os.walk(src):
            dst = os.path.join(config, sub, os.path.relpath(here, src))
            os.makedirs(dst, exist_ok=True)
            for f in files:
                if f == "progress.txt" or os.path.exists(os.path.join(dst, f)):
                    continue
                try:
                    shutil.copy2(os.path.join(here, f), os.path.join(dst, f))
                except OSError as exc:
                    print("CS2 Asset Manager:", exc)


def paths_missing(prefs):
    missing = [k for k in PATH_KEYS[:4] if not os.path.isdir(bpy.path.abspath(getattr(prefs, k, "") or ""))]
    # no CS2 here and no game data pack found yet: no animation library, skins or map light
    if not cs2_gamedata.find_game_vpk(bpy.path.abspath(prefs.cs2_game_path or "")):
        missing.append("cs2_game_path")
    return missing


def auto_detect_paths():
    """At start-up: when a path is not there (another PC), look in the assets folder and next to the add-on."""
    prefs = get_addon_preferences()
    if prefs is None or prefs.asset_source == 'GAME' or not paths_missing(prefs):
        return None
    candidates = [prefs.assets_root]
    for root in candidates:
        if root and os.path.isdir(bpy.path.abspath(root)) and apply_detected_paths(prefs, root):
            if not paths_missing(prefs):
                break
    return None


class MYADDON_OT_detect_paths(bpy.types.Operator):
    """Find the asset folders inside the Assets Folder"""
    bl_idname = "myaddon.detect_paths"
    bl_label = "Find Asset Folders"

    def execute(self, context):
        prefs = get_addon_preferences()
        if not prefs.assets_root:
            self.report({'WARNING'}, "Pick the Assets Folder first.")
            return {'CANCELLED'}
        found = apply_detected_paths(prefs, prefs.assets_root, report=True)
        self.report({'INFO'} if found else {'WARNING'}, _path_report or "Nothing found.")
        return {'FINISHED'}


# Operator to save preferences
class MYADDON_OT_save_prefs(bpy.types.Operator):
    bl_idname = "myaddon.save_prefs"
    bl_label = "Save Preferences"

    def execute(self, context):
        save_preferences()
        self.report({'INFO'}, "Preferences Saved")
        return {'FINISHED'}

def get_addon_preferences():
    addon_name = __name__.split('.')[0]
    preferences = bpy.context.preferences.addons.get(addon_name)
    if preferences:
        return preferences.preferences
    else:
        return None

def save_preferences():
    prefs = get_addon_preferences()
    if prefs:
        prefs_dict = {
            "asset_source": prefs.asset_source,
            "game_cache": prefs.game_cache,
            "assets_root": prefs.assets_root,
            "gloves_base_path": prefs.gloves_base_path,
            "weapons_base_path": prefs.weapons_base_path,
            "knife_base_path": prefs.knife_base_path,
            "agent_base_path": prefs.agent_base_path,
            "legacy_agents_path": prefs.legacy_agents_path,
            "pose_library_path": prefs.pose_library_path,
            "cs2_game_path": prefs.cs2_game_path,
            "cod_anims_path": prefs.cod_anims_path,
            "mw2_anims_path": prefs.mw2_anims_path,
            "maza_path": prefs.maza_path,
            "csgo_packs_path": prefs.csgo_packs_path

        }
        prefs_file_path = os.path.join(os.path.dirname(__file__), "addon_prefs.json")
        with open(prefs_file_path, 'w') as prefs_file:
            json.dump(prefs_dict, prefs_file, indent=4)
            
def load_preferences():
    prefs_file_path = os.path.join(os.path.dirname(__file__), "addon_prefs.json")
    if os.path.isfile(prefs_file_path):
        with open(prefs_file_path, 'r') as prefs_file:
            prefs_dict = json.load(prefs_file)
            addon_prefs = bpy.context.preferences.addons[__name__].preferences
            # the folder first, without its update (that would detect again)
            global _loading_prefs
            _loading_prefs = True
            try:
                addon_prefs.asset_source = prefs_dict.get("asset_source", addon_prefs.asset_source)
                addon_prefs.game_cache = prefs_dict.get("game_cache", addon_prefs.game_cache)
                addon_prefs.assets_root = prefs_dict.get("assets_root", addon_prefs.assets_root)
            finally:
                _loading_prefs = False
            addon_prefs.gloves_base_path = prefs_dict.get("gloves_base_path", addon_prefs.gloves_base_path)
            addon_prefs.weapons_base_path = prefs_dict.get("weapons_base_path", addon_prefs.weapons_base_path)
            addon_prefs.knife_base_path = prefs_dict.get("knife_base_path", addon_prefs.knife_base_path)
            addon_prefs.agent_base_path = prefs_dict.get("agent_base_path", addon_prefs.agent_base_path)
            addon_prefs.legacy_agents_path = prefs_dict.get("legacy_agents_path", addon_prefs.legacy_agents_path)
            addon_prefs.pose_library_path = prefs_dict.get("pose_library_path", addon_prefs.pose_library_path)
            addon_prefs.cs2_game_path = prefs_dict.get("cs2_game_path", addon_prefs.cs2_game_path)
            addon_prefs.cod_anims_path = prefs_dict.get("cod_anims_path", addon_prefs.cod_anims_path)
            addon_prefs.mw2_anims_path = prefs_dict.get("mw2_anims_path", addon_prefs.mw2_anims_path)
            addon_prefs.maza_path = prefs_dict.get("maza_path", addon_prefs.maza_path)
            addon_prefs.csgo_packs_path = prefs_dict.get("csgo_packs_path", addon_prefs.csgo_packs_path)
    game_assets.inherit_library(get_addon_preferences())

################################################################################################################
#REGISTER FUNCTION
################################################################################################################

def register():
    if any(getattr(sys.modules.get(m), "__addon_enabled__", False) for m in
           ("CS2_ASSET_MANAGER_FULL", "CS2_ASSET_MANAGER_FULL_V2")):
        raise RuntimeError("Disable CS2 Asset Manager V1/V2 before enabling V3.")
    game_assets.bind_operators(sys.modules[__name__], cs2_viewmodel, cs2_viewmodel.gloves, cs2_vm_settings)
    _prior_equipment.clear()
    for name, prop in _equipment_props.items():
        old = vars(bpy.types.Scene).get(name)
        if old is not None:
            _prior_equipment[name] = old
        setattr(bpy.types.Scene, name, prop)
    from bpy.types import WindowManager
    from bpy.props import EnumProperty

    WindowManager.my_previews_enum = EnumProperty(
        items=enum_previews_from_directory_items,
        update=cs2_legacy_agents.selected,
    )
    #
    bpy.utils.register_class(OBJECT_OT_append_and_setup_constraints)
    bpy.utils.register_class(AM_OT_WeaponSelect)
    bpy.utils.register_class(PreviewsExamplePanel)
    bpy.utils.register_class(AM_OT_ImportAsset)
    bpy.utils.register_class(OBJECT_OT_cs2_replace_agent)
    bpy.utils.register_class(AM_OT_AddBevelAndSubdivisionModifier)
    bpy.utils.register_class(AM_OT_AddSubdivisionModifier)
    bpy.utils.register_class(AM_OT_ModifyExample)
    bpy.utils.register_class(AM_OT_CleanArmature)
    bpy.utils.register_class(AM_OT_BasicIKSetup)
    bpy.utils.register_class(AM_OT_GLOVE_Select)
    bpy.utils.register_class(CleanBlenderScene)
    bpy.utils.register_class(OBJECT_OT_connect_mesh_to_armature)
    bpy.utils.register_class(AM_OT_knifeSelect)
    bpy.utils.register_class(MyAddonPreferences)
    cs2_legacy_agents.register()
    bpy.utils.register_class(MYADDON_OT_save_prefs)
    bpy.utils.register_class(MYADDON_OT_detect_paths)
    load_preferences()
    bpy.app.timers.register(auto_detect_paths, first_interval=0.5)
    bpy.utils.register_class(PT_Armature_Modifiers)
    bpy.utils.register_class(PT_Credits)
    bpy.utils.register_class(CS2_Sticker_Slot)  # Register this first
    bpy.utils.register_class(CS2_Sticker_Properties)  # Then this
    bpy.utils.register_class(VIEW3D_OT_CS2_operator)
    bpy.utils.register_class(VIEW3D_OT_AddStickerSlot)
    bpy.utils.register_class(VIEW3D_OT_RemoveStickerSlot)
    bpy.types.Scene.my_props = bpy.props.PointerProperty(type=CS2_Sticker_Properties)

    bpy.utils.register_class(WM_OT_ToggleNodeGroupControls)
    bpy.types.Scene.rotations_degrees_json = bpy.props.StringProperty(default="{}")
    bpy.types.Scene.show_node_group_controls = bpy.props.BoolProperty(default=True)
    bpy.types.Scene.cs2_sticker_properties = bpy.props.PointerProperty(type=CS2_Sticker_Properties)
    bpy.utils.register_class(OpenWebPageOperator)

    bpy.utils.register_class(OBJECT_OT_cs2_duplicate_character)
    bpy.utils.register_class(OBJECT_OT_cs2_fix_rig_scale)
    bpy.utils.register_class(OBJECT_OT_cs2_add_eyes)
    WindowManager.cs2_eye_color = bpy.props.EnumProperty(
        name="Eye Color", description="CS2 eye texture for Add Eyes and for imported agents", items=EYE_COLORS)
    bpy.utils.register_class(CS2_OT_pose_save)
    bpy.utils.register_class(CS2_OT_pose_apply)
    bpy.utils.register_class(CS2_OT_pose_delete)
    bpy.utils.register_class(VIEW3D_PT_cs2_pose_library)
    WindowManager.cs2_pose_name = bpy.props.StringProperty(
        name="Pose Name", description="Name for the new pose (empty: Pose 1, Pose 2...)")
    WindowManager.cs2_pose = bpy.props.EnumProperty(
        name="Pose", description="Saved pose", items=pose_enum_items)
    WindowManager.cs2_pose_selected_only = bpy.props.BoolProperty(
        name="Only Selected Bones", description="Apply the pose only to the bones selected in Pose Mode")
    WindowManager.cs2_pose_keep_placement = bpy.props.BoolProperty(
        name="Keep Placement", default=True,
        description="Leave Master_CTRL alone, so the character keeps its place in the scene")
    cs2_anim.register()
    cs2_face.register()
    cs2_viewmodel.register()
    cs2_vm_slots.register(cs2_viewmodel.CS2Viewmodel)
    cs2_vm_settings.register()
    bpy.utils.register_class(cs2_maza.CS2VM_OT_maza)
    cs2_update.register()


def unregister():
    from bpy.types import WindowManager

    if bpy.app.timers.is_registered(auto_detect_paths):
        bpy.app.timers.unregister(auto_detect_paths)
    cs2_update.unregister()
    game_assets.shutdown()
    bpy.utils.unregister_class(cs2_maza.CS2VM_OT_maza)
    cs2_vm_settings.unregister()
    cs2_vm_slots.unregister()
    cs2_viewmodel.unregister()
    cs2_face.unregister()
    cs2_anim.unregister()
    for name in _equipment_props:
        delattr(bpy.types.Scene, name)
        if name in _prior_equipment:
            setattr(bpy.types.Scene, name, _prior_equipment[name])
    _prior_equipment.clear()
    del WindowManager.my_previews_enum
    cs2_legacy_agents.unregister()
    pcoll = preview_collections.pop("cs2_items", None)
    if pcoll is not None:
        bpy.utils.previews.remove(pcoll)
    #
    bpy.utils.unregister_class(OBJECT_OT_append_and_setup_constraints)
    bpy.utils.unregister_class(AM_OT_WeaponSelect)
    bpy.utils.unregister_class(PreviewsExamplePanel)
    bpy.utils.unregister_class(OBJECT_OT_cs2_replace_agent)
    bpy.utils.unregister_class(AM_OT_ImportAsset)
    bpy.utils.unregister_class(AM_OT_AddBevelAndSubdivisionModifier)
    bpy.utils.unregister_class(AM_OT_AddSubdivisionModifier)
    bpy.utils.unregister_class(AM_OT_ModifyExample)
    bpy.utils.unregister_class(AM_OT_CleanArmature)
    bpy.utils.unregister_class(AM_OT_BasicIKSetup)
    bpy.utils.unregister_class(AM_OT_GLOVE_Select)
    bpy.utils.unregister_class(CleanBlenderScene)
    bpy.utils.unregister_class(OBJECT_OT_connect_mesh_to_armature)
    bpy.utils.unregister_class(AM_OT_knifeSelect)
    bpy.utils.unregister_class(MyAddonPreferences)
    #bpy.utils.unregister_class(Credits)
    bpy.utils.unregister_class(MYADDON_OT_save_prefs)
    bpy.utils.unregister_class(MYADDON_OT_detect_paths)
    bpy.utils.unregister_class(PT_Armature_Modifiers)
    bpy.utils.unregister_class(PT_Credits)
    del bpy.types.Scene.my_props
    bpy.utils.unregister_class(VIEW3D_OT_RemoveStickerSlot)
    bpy.utils.unregister_class(VIEW3D_OT_AddStickerSlot)
    bpy.utils.unregister_class(VIEW3D_OT_CS2_operator)
    bpy.utils.unregister_class(CS2_Sticker_Properties)  # Unregister this first
    bpy.utils.unregister_class(CS2_Sticker_Slot)  # Then this
    bpy.utils.unregister_class(WM_OT_ToggleNodeGroupControls)
    del bpy.types.Scene.rotations_degrees_json
    del bpy.types.Scene.show_node_group_controls
    del bpy.types.Scene.cs2_sticker_properties
    bpy.utils.unregister_class(OpenWebPageOperator)

    del WindowManager.cs2_pose_name
    del WindowManager.cs2_pose
    del WindowManager.cs2_pose_selected_only
    del WindowManager.cs2_pose_keep_placement
    bpy.utils.unregister_class(VIEW3D_PT_cs2_pose_library)
    bpy.utils.unregister_class(CS2_OT_pose_delete)
    bpy.utils.unregister_class(CS2_OT_pose_apply)
    bpy.utils.unregister_class(CS2_OT_pose_save)
    bpy.utils.unregister_class(OBJECT_OT_cs2_duplicate_character)
    bpy.utils.unregister_class(OBJECT_OT_cs2_fix_rig_scale)
    bpy.utils.unregister_class(OBJECT_OT_cs2_add_eyes)
    del WindowManager.cs2_eye_color





    for pcoll in preview_collections.values():
        bpy.utils.previews.remove(pcoll)
    preview_collections.clear()

if __name__ == "__main__":
    register()
