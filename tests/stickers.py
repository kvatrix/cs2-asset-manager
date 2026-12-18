"""Blender 5 --background --factory-startup --python-exit-code 1 -P tests/stickers.py -- D:/3d_cs2 LOCAL"""
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

import addon_utils
import bpy
import numpy as np
from mathutils import Vector, geometry
from mathutils.bvhtree import BVHTree


def assert_sticker_side(ctx, decals, vm, ob, label):
    item = decals.selected(vm.rig)
    dg = ctx.evaluated_depsgraph_get()
    camera = vm.bound.evaluated_get(dg).matrix_world
    evaluated = ob.evaluated_get(dg)
    mesh = ob.data
    center = Vector(item.center)
    # Intersect the body across its thickness at the actual sticker position.
    # Infer the axis from the mesh and the player side from the posed camera distances.
    vertices = [v.co for v in mesh.vertices]
    spans = np.ptp(np.asarray(vertices), axis=0)
    axis = int(spans.argmin())
    across = Vector((0, 0, 0))
    across[axis] = spans[axis] * 2
    tree = BVHTree.FromPolygons(vertices, [tuple(t.vertices) for t in mesh.loop_triangles], all_triangles=True)

    def surface(offset):
        point, normal, index, _ = tree.ray_cast(center + offset, -offset)
        assert index is not None, (label, offset)
        tri = mesh.loop_triangles[index]
        rest = [vertices[i] for i in tri.vertices]
        pose = [evaluated.matrix_world @ evaluated.data.vertices[i].co for i in tri.vertices]
        world = geometry.barycentric_transform(point, *rest, *pose)
        facing = geometry.normal(*pose).dot(camera.translation - world)
        return SimpleNamespace(world=world, point=point, normal=normal, facing=facing, tri=tri)

    near, far = sorted((surface(across), surface(-across)), key=lambda s: (camera.translation - s.world).length)
    assert near.facing > 0 > far.facing, (label, 'camera facing', near.facing, far.facing)
    thickness = (near.point - far.point).length
    assert thickness > 0, label
    tolerance = thickness * .001
    # Cast along the same chord in the animated scene, from both ends.
    # hit() must return the first surface in bind space, not just the right object.
    for side, other in ((near, far), (far, near)):
        delta = side.world - other.world
        hit = decals.hit(ctx, vm.rig, side.world + 4 * delta, -delta.normalized(), camera.col[1].xyz)
        assert hit and hit[0] == ob, (label, side.point)
        assert (hit[1] - side.point).length < tolerance, (label, side.point, hit[1])
        assert hit[2].dot(side.normal) > .99, (label, side.normal, hit[2])

    assert (center - near.point).length < tolerance, (label, 'ADD', center, 'player side', near.point)
    assert Vector(item.normal).dot(near.normal) > .99, (label, item.normal, near.normal)
    # The projected center must also land on the camera-facing triangle.
    attr = evaluated.data.attributes[item.uid].data
    projected = geometry.barycentric_transform(near.point, *(vertices[i] for i in near.tri.vertices),
                                              *(attr[i].vector for i in near.tri.loops))
    assert projected.length < .001, (label, projected)
    assert all(attr[i].vector.z > item.depth for i in far.tri.loops), label
    item.angle, item.scale, item.wear = .5, .75, .25
    material = ob.active_material
    for surface_hit in (far, near):
        assert bpy.ops.cs2_sticker.edit(weapon=vm.rig.name, action='FLIP') == {'FINISHED'}
        assert (Vector(item.center) - surface_hit.point).length < tolerance, label
        assert Vector(item.normal).dot(surface_hit.normal) > .99, label
        assert ob.active_material == material and (item.angle, item.scale, item.wear) == (.5, .75, .25)


def assert_editor_proportions(ctx, vm, ob, label):
    """Compare the editor silhouette to the source mesh, independent of the FOV drivers."""
    from CS2_ASSET_MANAGER_FULL_V3 import cs2_sticker_editor as editor

    spans = sorted(np.ptp(editor._coordinates(ob.data), axis=0))
    expected = spans[2] / spans[1]
    original = vm.root['FOV'], vm.root['Left Hand'], vm.bound.data.lens
    try:
        for fov, mirror, lens in ((38., False, 30.), (105., True, 84.)):
            vm.root['FOV'], vm.root['Left Hand'], vm.bound.data.lens = fov, mirror, lens
            vm.root.update_tag()
            ctx.view_layer.update()
            dg = ctx.evaluated_depsgraph_get()
            transform = editor._unproject(ctx.scene, vm.rig, dg)
            assert transform is not None
            assert editor.editor_space(ctx, vm.rig, dg) is None  # ordinary 3D view
            view = SimpleNamespace(region_3d=SimpleNamespace())
            editor._model_view(view, dg, [ob], vm.rig.get('cs2_game_item'), transform=transform)
            ev = ob.evaluated_get(dg)
            rotation = view.region_3d.view_rotation.inverted().to_matrix()
            axes = rotation @ (transform @ ev.matrix_world).to_3x3()
            xy = editor._coordinates(ev.data) @ np.asarray(axes).T
            width, height, _ = np.ptp(xy, axis=0)
            assert abs(width / height / expected - 1) < .01, (label, fov, width / height, expected)
    finally:
        vm.root['FOV'], vm.root['Left Hand'], vm.bound.data.lens = original
        vm.root.update_tag()
        ctx.view_layer.update()


def assert_viewmodel_sides(ctx, skins, mode, key):
    vm = ctx.scene.cs2_vm
    edit = bpy.ops.cs2_sticker.edit
    for model, name in (('pist1', 'Glock-18'), ('rif1', 'AK-47')):
        vm.model = model
        assert bpy.ops.cs2_vm.import_model() == {'FINISHED'}
        rig = vm.rig
        assert bool(rig.get('cs2_game_item')) == (mode == 'GAME')
        assert rig.animation_data.action.name.split('.')[0] == 'firstperson_idle'
        hd, legacy = skins.skin_meshes(rig)
        for generation, group in (('HD', hd), ('Legacy', legacy)):
            label = f'{mode} {name} {generation}'
            skins._show_model(hd, legacy, group)
            ctx.scene.frame_set(10)
            assert len(group) == 1 and skins.export_meshes(rig) == group, label
            assert edit(weapon=rig.name, action='ADD', key=key) == {'FINISHED'}
            assert_sticker_side(ctx, skins.stickers, vm, group[0], label)
            assert_editor_proportions(ctx, vm, group[0], label)
            assert edit(weapon=rig.name, action='REMOVE') == {'FINISHED'}
            print('PASS player side, both nearest hits and editor proportions:', label)


def assert_wear_curve(item, mat):
    nodes = mat.node_tree.nodes
    threshold = nodes[item.uid + ' Wear']
    assert threshold.operation == 'MULTIPLY_ADD'
    difference = threshold.outputs[0].links[0].to_node
    red = difference.inputs[0].links[0].from_socket
    assert difference.operation == 'SUBTRACT' and red.name == 'Red'
    smooth = difference.outputs[0].links[0].to_node
    assert smooth.interpolation_type == 'SMOOTHSTEP'
    pixels = np.empty(len(item.scratches.pixels), dtype=np.float32)
    item.scratches.pixels.foreach_get(pixels)
    samples = []
    previous_wear = item.wear
    for level in (0, .05, .15, .3, .5, .7, .9, 1):
        item.wear = level
        edge = threshold.inputs[0].default_value * threshold.inputs[1].default_value
        edge += threshold.inputs[2].default_value
        t = np.clip((pixels[::4] - edge) / smooth.inputs['From Max'].default_value, 0, 1)
        samples.append(float(np.mean(t*t*(3-2*t))))
    item.wear = previous_wear
    assert samples[0] == 1 and samples[-1] < 1e-10
    assert all(a > b for a, b in zip(samples, samples[1:])), samples
    assert .9 < samples[2] < .99, samples


def simulate_saved_legacy_wear(mat, item):
    nt = mat.node_tree
    threshold = nt.nodes[item.uid + ' Wear']
    threshold.name += ' Unused'
    difference = threshold.outputs[0].links[0].to_node
    smooth = difference.outputs[0].links[0].to_node
    targets = [link.to_socket for link in smooth.outputs['Result'].links]
    legacy_input = nt.nodes.new('ShaderNodeMath')
    legacy_input.operation = 'MULTIPLY_ADD'
    nt.links.new(nt.nodes[item.uid + ' Scratches'].outputs['Color'], legacy_input.inputs[0])
    legacy = nt.nodes.new('ShaderNodeMath')
    legacy.name = item.uid + ' Wear'
    legacy.operation = 'GREATER_THAN'
    legacy.inputs[1].default_value = item.wear
    nt.links.new(legacy_input.outputs[0], legacy.inputs[0])
    for target in targets:
        nt.links.new(legacy.outputs[0], target)
    for node in (smooth, difference, threshold):
        nt.nodes.remove(node)


def assert_transfer(prefs, ctx, skins, mode, first, second, source):
    edit = bpy.ops.cs2_sticker.edit
    assert bpy.ops.cs2_sticker.copy(weapon=source.name) == {'FINISHED'}
    # A subsequent edit on the source must not mutate the clipboard.
    first.angle = .75
    prefs.asset_source = 'GAME' if mode == 'LOCAL' else 'LOCAL'
    try:
        ctx.scene.weapon_enum = 'rif1'
        assert bpy.ops.am.weapon_select(attach_to_character=False, initial_model='LEGACY') == {'FINISHED'}
    finally:
        prefs.asset_source = mode
    dest = skins.selected_weapon(ctx)
    assert dest != source and bool(dest.get('cs2_game_item')) != bool(source.get('cs2_game_item'))
    assert skins.export_meshes(dest) == skins.skin_meshes(dest)[1]
    assert bpy.ops.cs2_sticker.paste(weapon=dest.name) == {'FINISHED'}
    legacy_mesh = skins.export_meshes(dest)[0]
    assert all(item.uid in legacy_mesh.data.attributes for item in dest.cs2_decals)
    skins.apply_skin(dest, 'ak47_autoexec_camo')
    assert edit(weapon=dest.name, action='ADD', key='dreamhack/dh_gologo1') == {'FINISHED'}
    dest.cs2_skin_wear = .23
    dest.cs2_skin_seed = 717
    removed = skins.stickers.selected(dest).uid
    mesh = skins.export_meshes(dest)[0]
    base = skins.stickers.original(mesh.active_material)
    assert bpy.ops.cs2_sticker.paste(weapon=dest.name) == {'FINISHED'}
    new, custom = dest.cs2_decals
    assert skins.stickers.selected(dest) == custom
    assert (new.angle, new.scale, new.wear) == (.5, .75, .25)
    assert new.image == first.image and new.mask == first.mask and new.spectrum == first.spectrum
    assert custom.image == second.image and custom.x == second.x
    assert {first.uid, second.uid, removed}.isdisjoint({new.uid, custom.uid})
    assert removed not in mesh.data.attributes
    assert new.uid in mesh.data.attributes and custom.uid in mesh.data.attributes
    assert skins.stickers.original(mesh.active_material) == base
    assert mesh.active_material['cs2_skin_seed'] == 717
    assert abs(mesh.active_material['cs2_skin_wear'] - .23) < 1e-6
    assert skins.skin_of(dest) == 'ak47_autoexec_camo'
    transform = skins.stickers._LOCAL_TO_GAME
    if mode == 'GAME':
        transform = transform.inverted()
    assert (Vector(new.center) - transform @ Vector(first.center)).length < new.width * .05
    assert abs(new.width / first.width - transform.col[0].length) < 1e-4
    assert first.angle == .75 and not skins.skin_of(source)
    first.angle = .5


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
    assert_wear_curve(first, hd[0].active_material)
    owner.cs2_sticker_image = bpy.data.images.new('Test', 64, 32, alpha=True)
    assert edit(weapon=name, action='ADD') == {'FINISHED'}
    second = decals.selected(owner)
    second.x = -.25
    assert first.x == 0 and second.image == owner.cs2_sticker_image
    assert_transfer(prefs, ctx, skins, mode, first, second, owner)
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
    simulate_saved_legacy_wear(hd[0].active_material, first)
    with tempfile.TemporaryDirectory() as work:
        path = str(Path(work) / 'stickers.blend')
        bpy.ops.wm.save_as_mainfile(filepath=path, relative_remap=False)
        bpy.ops.wm.open_mainfile(filepath=path)
        owner = ctx.scene.objects[name]
        assert len(owner.cs2_decals) == 2 and decals.selected(owner).x == -.25
        assert_wear_curve(owner.cs2_decals[0], skins.export_meshes(owner)[0].active_material)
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
        assert bpy.ops.cs2_sticker.copy(weapon=vm.name) == {'FINISHED'}
        assert bpy.ops.cs2_sticker.paste(weapon=owner.name) == {'CANCELLED'}
        assert not owner.cs2_decals
        scene.weapon_enum = 'pist9'
        assert bpy.ops.am.weapon_select(attach_to_character=False) == {'FINISHED'}
        deagle = skins.selected_weapon(ctx)
        assert bpy.ops.cs2_sticker.paste(weapon=deagle.name) == {'FINISHED'}
        vm_layer = decals.selected(vm)
        world_layer = decals.selected(deagle)
        assert vm_layer.uid != world_layer.uid and vm_layer.image == world_layer.image
        assert tuple(vm_layer.center) == tuple(world_layer.center)
        world_layer.wear = .3
        assert bpy.ops.cs2_sticker.copy(weapon=deagle.name) == {'FINISHED'}
        camera, frame, root, animation = scene.camera, scene.frame_current, vm.parent, vm.animation_data
        assert bpy.ops.cs2_sticker.paste(weapon=vm.name) == {'FINISHED'}
        assert abs(decals.selected(vm).wear - .3) < 1e-6
        assert scene.camera == camera and scene.frame_current == frame
        assert vm.parent == root and vm.animation_data == animation
        assert_viewmodel_sides(ctx, skins, mode, key)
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
    print('PASS stickers, wear and migration, Game/Local and ordinary/Viewmodel paste, skin retention, '
          'generations, recovery, save/reopen, animated surface and search:', mode)


if __name__ == '__main__':
    assert bpy.app.background and '--factory-startup' in sys.argv
    args = sys.argv[sys.argv.index('--')+1:]
    run(Path(args[0]), args[1])
