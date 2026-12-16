"""Blender 5 --background --factory-startup --python-exit-code 1 -P tests/stickers.py -- D:/3d_cs2 LOCAL"""
import sys
import tempfile
from pathlib import Path

import addon_utils
import bpy
from mathutils import Vector


def run(folder, mode):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    addon = addon_utils.enable('CS2_ASSET_MANAGER_FULL_V3', default_set=True)
    from CS2_ASSET_MANAGER_FULL_V3 import cs2_browser as browser, cs2_skins as skins
    decals = skins.stickers
    prefs = addon.get_addon_preferences()
    prefs.asset_source = mode
    prefs.weapons_base_path = str(folder / 'no anims/weapons/models')
    prefs.gloves_base_path = str(folder / 'no anims/arms')
    ctx = bpy.context
    scene = ctx.scene
    scene.weapon_enum = 'rif1'
    assert bpy.ops.am.weapon_select(attach_to_character=False) == {'FINISHED'}
    owner = skins.selected_weapon(ctx)
    name = owner.name
    hd, legacy = skins.skin_meshes(owner)
    assert skins.export_meshes(owner) == hd and legacy
    edit = bpy.ops.cs2_sticker.edit
    key = 'emskatowice2014/ibuypower_holo'
    assert edit(weapon=name, action='ADD', key=key) == {'FINISHED'}
    first = decals.selected(owner)
    assert first.image and first.spectrum and first.mask
    first.scale, first.angle, first.wear = .75, .5, .25
    uid = first.uid
    owner.cs2_sticker_image = bpy.data.images.new('Test', 64, 32, alpha=True)
    assert edit(weapon=name, action='ADD') == {'FINISHED'}
    second = decals.selected(owner)
    second.x = -.25
    assert first.x == 0 and second.image == owner.cs2_sticker_image
    assert bpy.ops.am.weapon_select(attach_to_character=False, initial_model='LEGACY') == {'FINISHED'}
    other = skins.selected_weapon(ctx)
    assert other != owner and not other.cs2_decals
    assert skins.export_meshes(other) == skins.skin_meshes(other)[1]
    # Simulate the missing mesh of an old Remove CSGO Mesh import.
    bpy.data.objects.remove(legacy[0], do_unlink=True)
    skins.apply_skin(hd[0], 'cu_ak47_asiimov')
    hd, legacy = skins.skin_meshes(owner)
    assert legacy and skins.export_meshes(owner) == legacy
    assert uid in legacy[0].data.attributes
    assert skins.skin_of(owner) == 'cu_ak47_asiimov'
    skins.apply_skin(owner, 'ak47_autoexec_camo')
    assert skins.export_meshes(owner) == hd
    with tempfile.TemporaryDirectory() as work:
        path = str(Path(work) / 'stickers.blend')
        bpy.ops.wm.save_as_mainfile(filepath=path, relative_remap=False)
        bpy.ops.wm.open_mainfile(filepath=path)
        owner = ctx.scene.objects[name]
        assert len(owner.cs2_decals) == 2 and decals.selected(owner).x == -.25
        assert edit(weapon=name, action='REMOVE') == {'FINISHED'}
        first = decals.selected(owner)
        assert first.uid == uid and first.angle == .5 and first.scale == .75
        skins.remove_skin(owner)
        hd, legacy = skins.skin_meshes(owner)
        assert skins.export_meshes(owner) == hd and not skins.skin_of(owner)
        first.wear = .625
        assert hd[0].active_material.node_tree.nodes[uid+' Wear'].inputs[1].default_value == .625
        assert edit(weapon=name, action='REMOVE') == {'FINISHED'}
        assert not owner.cs2_decals
        assert all(uid not in o.data.attributes and not o.active_material.get(decals.ORIGINAL) for o in hd+legacy)
        scene = ctx.scene
        scene.cs2_vm.model = 'pist9'
        assert bpy.ops.cs2_vm.import_model() == {'FINISHED'}
        vm = scene.cs2_vm.rig
        assert edit(weapon=vm.name, action='ADD', key=key) == {'FINISHED'}
        scene.frame_set(10)
        ob = skins.export_meshes(vm)[0]
        evaluated = ob.evaluated_get(ctx.evaluated_depsgraph_get())
        mesh = evaluated.data
        tri = max(mesh.loop_triangles, key=lambda t: t.area)
        point = evaluated.matrix_world @ tri.center
        normal = (evaluated.matrix_world.to_3x3().inverted().transposed() @ tri.normal).normalized()
        hit = decals.hit(ctx, vm, point+normal, -normal, Vector((0, 0, 1)))
        assert hit and hit[0] == ob
        decals._anchor(decals.selected(vm), *hit)
        decals.rebuild(vm)
        scene.frame_set(30)
        assert decals.selected(vm).uid in ob.evaluated_get(ctx.evaluated_depsgraph_get()).data.attributes
        assert not owner.cs2_decals
    b = browser.Browser()
    b.section = 'SKINS'
    b.skin_entries = [('a', 'Blue Sky', 'Rare'), ('b', 'Blue Sea', 'Rare')]
    b.skin_models = dict(zip(('a', 'b'), browser.MODEL_TABS))
    for query, category, expected in [('blue', 'All', 'ab'), ('blue old', 'All', 'b'),
                                      ('new', 'All', 'a'), ('blue', browser.MODEL_TABS[1], 'b'),
                                      ('blue', browser.MODEL_TABS[0], 'a')]:
        b.search, b.category = query, category
        b.refilter()
        assert ''.join(e[0] for e in b.shown) == expected
    print('PASS stickers, skin generations, recovery, save/reopen, animated Viewmodel, search:', mode)


if __name__ == '__main__':
    assert bpy.app.background and '--factory-startup' in sys.argv
    args = sys.argv[sys.argv.index('--')+1:]
    run(Path(args[0]), args[1])
