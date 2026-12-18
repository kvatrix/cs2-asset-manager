"""Blender 5 --background --factory-startup --python-exit-code 1 -P tests/skin_controls.py -- D:/3d_cs2 LOCAL"""
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import addon_utils
import bpy


class Layout:
    def __init__(self):
        self.fields = {}

    def box(self):
        return self

    def row(self, **kwargs):
        return self

    column = row

    def label(self, **kwargs):
        pass

    def operator(self, *args, **kwargs):
        return SimpleNamespace()

    def prop(self, owner, name, **kwargs):
        assert name in owner.bl_rna.properties
        self.fields[name] = kwargs.get("text", name)


def mapping(node):
    return tuple(node.inputs["Location"].default_value), tuple(node.inputs["Rotation"].default_value)


def run(folder, mode, work):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    addon = addon_utils.enable('CS2_ASSET_MANAGER_FULL_V3', default_set=True)
    skins = addon.cs2_skins
    prefs = addon.get_addon_preferences()
    prefs.asset_source = mode
    prefs.weapons_base_path = str(folder / 'no anims/weapons/models')
    prefs.knife_base_path = str(folder / 'no anims/weapons/models/knife')
    prefs.gloves_base_path = str(folder / 'no anims/arms')
    prefs.game_cache = str(work / 'game-cache')
    context = bpy.context
    scene = context.scene
    scene.weapon_enum = 'rif1'
    assert bpy.ops.am.weapon_select(attach_to_character=False) == {'FINISHED'}
    owner = skins.selected_weapon(context)

    def test_finish(weapon, kit, pattern_count, moving_pattern):
        assert bpy.ops.cs2_skin.apply(weapon=weapon.name, kit=kit) == {'FINISHED'}
        layout = Layout()
        skins.draw_skin_box(layout, context, weapon)
        assert layout.fields["cs2_skin_wear"].startswith("Wear:")
        assert layout.fields["cs2_skin_seed"] == ("Pattern Seed" if moving_pattern else "Wear Seed")
        mat = skins.skin_material(weapon)
        nodes = mat.node_tree.nodes
        pattern = [node for node in nodes if node.name.startswith("CS2 Pattern Map")]
        assert len(pattern) == pattern_count
        assert all(node.outputs[0].is_linked for node in pattern)
        assert nodes["CS2 Wear"].outputs[0].is_linked
        assert nodes["CS2 Wear Coverage"].outputs[0].is_linked
        weapon.cs2_skin_seed = 29
        before = [mapping(node) for node in pattern]
        wear_before = mapping(nodes["CS2 Wear Map"])
        weapon.cs2_skin_seed = 513
        assert ([mapping(node) for node in pattern] != before) == moving_pattern
        assert mapping(nodes["CS2 Wear Map"]) != wear_before
        weapon.cs2_skin_wear = .375
        assert nodes["CS2 Wear"].outputs[0].default_value == .375
        return mat

    test_finish(owner, 'cu_ak47_asiimov', 1, False)
    test_finish(owner, 'sp_spray_jungle', 3, True)
    test_finish(owner, 'hye_ak47_nouveau', 0, False)
    old_material = test_finish(owner, 'aq_oiled', 1, True)
    # Recreate the links of the old wear branch on a real legacy finish.
    tree = old_material.node_tree
    coverage = tree.nodes["CS2 Wear Coverage"]
    threshold = coverage.inputs["From Max"].links[0].from_node
    score = coverage.inputs["Value"].links[0].from_node.inputs[0].links[0].from_node
    graph = skins.Graph(tree)
    graph.link(tree.nodes["CS2 Wear Texture"].outputs["Color"], score.inputs[0])
    graph.link(tree.nodes["CS2 Wear"].outputs[0], threshold.inputs[0])
    threshold.inputs[1].default_value = .85
    graph.link(graph.math('ADD', threshold.outputs[0], .04), coverage.inputs["From Max"])
    coverage.name = "Map Range"
    del old_material[skins.SEED_INPUTS_KEY]
    owner.cs2_skin_wear = .5
    assert coverage.name == "CS2 Wear Coverage"
    assert score.inputs[0].links[0].from_node.operation == 'SUBTRACT'
    assert coverage.inputs["From Max"].links[0].from_node == threshold
    # Reapply to verify the migrated material can still be removed and replaced.
    test_finish(owner, 'aq_oiled', 1, True)

    vm = addon.cs2_vm_slots.active(scene)
    vm.model = 'rif1'
    assert bpy.ops.cs2_vm.import_model() == {'FINISHED'}
    rig = vm.rig
    assert skins.skin_of(rig) == 'aq_oiled'
    test_finish(rig, 'ak47_autoexec_camo', 1, False)
    test_finish(rig, 'sp_spray_jungle', 3, True)
    assert skins.skin_of(owner) == 'aq_oiled'

    edit = bpy.ops.cs2_sticker.edit
    for weapon in (owner, rig):
        assert edit(weapon=weapon.name, action='ADD', key='dreamhack/dh_gologo1') == {'FINISHED'}
        mat = skins.skin_material(weapon)
        source = skins.stickers.original(mat)
        assert mat != source
        for frame, wear, seed in ((1, .125, 29), (10, .875, 513)):
            weapon.cs2_skin_wear, weapon.cs2_skin_seed = wear, seed
            weapon.keyframe_insert(data_path='cs2_skin_wear', frame=frame)
            weapon.keyframe_insert(data_path='cs2_skin_seed', frame=frame)
        for frame, wear, seed in ((1, .125, 29), (10, .875, 513)):
            scene.frame_set(frame)
            evaluated = mat.node_tree.evaluated_get(context.evaluated_depsgraph_get())
            assert evaluated.nodes["CS2 Wear"].outputs[0].default_value == wear
            for layer in (mat, source):
                assert layer.node_tree.nodes["CS2 Wear"].outputs[0].default_value == wear
                assert layer["cs2_skin_seed"] == seed
                assert mapping(layer.node_tree.nodes["CS2 Wear Map"]) == mapping(mat.node_tree.nodes["CS2 Wear Map"])
        assert edit(weapon=weapon.name, action='REMOVE') == {'FINISHED'}
        assert skins.skin_material(weapon) == source
        assert source.node_tree.nodes["CS2 Wear"].outputs[0].default_value == .875

    scene.knife_enum = 'knife_karambit'
    previous = set(scene.objects)
    assert bpy.ops.am.knife_select(attach_to_character=False) == {'FINISHED'}
    knife = next(obj for obj in set(scene.objects) - previous if skins.skin_owner(obj) == obj)
    test_finish(knife, 'so_night', 0, False)
    test_finish(knife, 'am_emerald_marbleized', 1, True)
    test_finish(knife, 'aa_fade', 3, True)
    owner_name, rig_name, knife_name = owner.name, rig.name, knife.name
    path = str(work / 'skin-controls.blend')
    bpy.ops.wm.save_as_mainfile(filepath=path, relative_remap=False)
    bpy.ops.wm.open_mainfile(filepath=path)
    with patch.object(skins, 'paint_kit', side_effect=FileNotFoundError):
        for name in (owner_name, rig_name, knife_name):
            weapon = bpy.data.objects[name]
            mat = skins.skin_material(weapon)
            weapon.cs2_skin_wear, weapon.cs2_skin_seed = .625, 41
            assert mat.node_tree.nodes["CS2 Wear"].outputs[0].default_value == .625
            assert mat["cs2_skin_seed"] == 41
            layout = Layout()
            skins.draw_skin_box(layout, context, weapon)
            assert layout.fields["cs2_skin_seed"] == "Pattern Seed"
        mesh = skins.export_meshes(bpy.data.objects[owner_name])[0]
        mesh.parent = None
        assert skins.skin_owner(mesh) == mesh and not mesh.get(skins.SKIN_KEY)
        mesh.cs2_skin_wear = .75
        assert mesh.cs2_skin_seed == 41 and mesh.cs2_skin_wear == .75
        assert skins.skin_of(mesh) == 'aq_oiled'
    print("PASS Wear/Seed, regular and VM, fixed and variable art, stickers, keyframes, save/reopen:", mode)


if __name__ == '__main__':
    assert bpy.app.background and '--factory-startup' in sys.argv
    args = sys.argv[sys.argv.index('--') + 1:]
    with tempfile.TemporaryDirectory() as work:
        run(Path(args[0]), args[1], Path(work))
