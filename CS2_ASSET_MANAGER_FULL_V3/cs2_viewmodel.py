"""First-person glTF assemblies in the current Blender camera."""
from pathlib import Path
import sys

import bpy
from bpy.props import BoolProperty, CollectionProperty, EnumProperty, FloatProperty, PointerProperty, StringProperty
from mathutils import Matrix

from . import cs2_anim, cs2_skins, cs2_vm_motion as motion, cs2_vm_clips as clips
from . import cs2_vm_gloves as gloves, cs2_vm_fx as fx, cs2_vm_sleeves as sleeves, game_assets
from . import cs2_vm_slots as slots, cs2_vm_pose as pose


def _addon():
    return sys.modules[__package__]


def _arms_path():
    return Path(bpy.path.abspath(cs2_anim.prefs().gloves_base_path))


def refresh_sleeves(*, force=True):
    global _sleeve_source, _sleeve_local, _sleeve_game
    mode = game_assets.mode()
    prefs = game_assets.prefs()
    paths = (prefs.gloves_base_path, prefs.agent_base_path, prefs.assets_root)
    source = (mode, *paths, prefs.cs2_game_path)
    if force or source != _sleeve_source:
        folders = (Path(bpy.path.abspath(p)) if p else None for p in paths)
        _sleeve_local = sleeves.local_models(*folders) if mode != 'GAME' else {}
        _sleeve_game = sleeves.game_keys() if mode != 'LOCAL' else frozenset()
        _sleeve_items[:] = [('NONE', "None", "Bare forearms")]
        for key in dict.fromkeys((*sleeves.TITLES, *_sleeve_local)):
            if key in _sleeve_local:
                title, path = _sleeve_local[key]
                _sleeve_items.append((key, sleeves.TITLES.get(key, title), str(path)))
            elif key in _sleeve_game:
                _sleeve_items.append((key, sleeves.TITLES[key], key + '.gltf'))
        _sleeve_source = source
        _sleeve_enum.update((item[0], sleeves.enum_item(*item)) for item in _sleeve_items)


def _camera(context):
    space = context.space_data
    if space and space.type == 'VIEW_3D' and space.region_3d and space.region_3d.view_perspective == 'CAMERA':
        if space.camera and space.camera.type == 'CAMERA':
            return space.camera
    return context.scene.camera


def _target(context):
    return slots.active(context.scene).camera or _camera(context)


def _hands_path(glove_id, source=None):
    if glove_id == 'bare_arms':
        return game_assets.bare_arms()
    folder = 'glove_hardknuckle' if glove_id == 'glove_hardknuckle_black' else glove_id
    local = Path(folder) / f"v_{glove_id}.gltf"
    if (source or game_assets.mode()) != 'GAME':
        local = _arms_path() / local
    return Path(game_assets.resolve(str(local), 'glove', glove_id, source=source))


def _sleeve_path(key, source=None):
    if key == 'NONE':
        return None
    # Prefer the rig's own bind in Auto. A missing counterpart is adapted
    # on the imported sleeve, never by rebuilding the artist's rig or NLA.
    if key in _sleeve_local and (source != 'GAME' or key not in _sleeve_game):
        path = _sleeve_local[key][1]
        if path.is_file() or key not in _sleeve_game:
            return Path(game_assets.resolve(path, 'sleeve', key, source='LOCAL'))
    if key in _sleeve_game:
        return Path(game_assets.resolve(key + '.gltf', 'sleeve', key, source='GAME'))
    raise ValueError("Select an available sleeve set")


def _rig_source(vm):
    source = 'GAME' if vm.rig.get('cs2_game_item') else 'LOCAL'
    if game_assets.mode() not in ('AUTO', source):
        raise ValueError('Use Replace Model first to switch the Viewmodel source')
    return source


def _paths(model, glove_id, sleeves):
    addon = _addon()
    fn = addon.get_knife_file_path if model.startswith('knife_') else addon.get_weapon_file_path
    def load(source):
        if source == 'GAME' and glove_id == 'bare_arms':
            game_assets.bare_arms()
            # Use a full modern bind for the cached rig, even if the first
            # import has the smaller legacy hand skeleton.
            hands = 'glove_sporty'
        else:
            hands = glove_id
        getters = [lambda: Path(fn(model, source=source)), lambda: _hands_path(hands, source)]
        if sleeves != 'NONE':
            getters.append(lambda: _sleeve_path(sleeves, source))
        return game_assets.together(*getters)
    # The legacy pack uses inches, while current game limbs use metres.
    # Never silently mix incompatible bind spaces on the same rig.
    if game_assets.mode() == 'AUTO':
        try:
            paths = load('LOCAL')
        except ValueError:
            paths = load('GAME')
    else:
        paths = load(game_assets.mode())
    for path in paths:
        if not path.is_file():
            raise ValueError(f"Missing asset: {path}")
    return paths


def _empty(collection, name, parent=None):
    obj = bpy.data.objects.new(name, None)
    collection.objects.link(obj)
    obj.empty_display_size = 0.015
    obj.parent = parent
    return obj


def _drive(obj, prop, index, expression, inputs):
    obj.driver_remove(prop, index)
    driver = obj.driver_add(prop, index).driver
    for name, owner, path in inputs:
        variable = driver.variables.new()
        variable.name = name
        target = variable.targets[0]
        target.id_type = owner.id_type
        target.id = owner
        target.data_path = path
    driver.expression = expression


def _bind(scene, vm, camera):
    # Separate location and rotation constraints avoid inheriting camera/parent scale.
    for kind in ('COPY_LOCATION', 'COPY_ROTATION'):
        con = vm.root.constraints.get(kind) or vm.root.constraints.new(kind)
        con.name = kind
        con.target = camera
    # Match the 4:3 reference horizontal FOV by scaling only the camera plane.
    # Native simple drivers also evaluate in a reopened file with auto-exec off.
    data = camera.data
    vertical = data.sensor_fit == 'VERTICAL'
    sensor = 'sensor_height' if vertical else 'sensor_width'
    inputs = [('fov', vm.root, '["FOV"]'), ('lens', data, 'lens'), ('sensor', data, sensor)]
    inputs += [(name, scene, 'render.' + prop) for name, prop in (
        ('rx', 'resolution_x'), ('ry', 'resolution_y'), ('px', 'pixel_aspect_x'), ('py', 'pixel_aspect_y'))]
    ratio = '(rx*px/(ry*py))'
    fit = ratio if vertical else (f'min(1,{ratio})' if data.sensor_fit == 'AUTO' else '1')
    expression = f'sensor*{fit}/(2*lens*tan(fov*0.00872664626)*max(1,0.75*{ratio}))'
    projection = vm.motion.parent
    for index in (0, 1):
        _drive(projection, 'scale', index, expression, inputs)
    vm.bound = camera
    motion.clear_history()


PLACEMENT = (('FOV', 68., 35., 110.), ('Offset X', 2.5, -12., 12.),
             ('Offset Y', 0., -12., 24.), ('Offset Z', -1.5, -12., 12.))


def _placement_limits(root, unlocked):
    for name, default, low, high in PLACEMENT:
        if name not in root:
            root[name] = default
        if unlocked:
            # Perspective projection is undefined at 0 and 180 degrees.
            low, high = (0.1, 179.9) if name == 'FOV' else (-3.4e38, 3.4e38)
        root[name] = min(high, max(low, root[name]))
        root.id_properties_ui(name).update(min=low, max=high, soft_min=low, soft_max=high, default=default,
                                          description="Reference angle in degrees" if name == 'FOV'
                                          else "Model units: X right, Y forward, Z up")


def _controls(scene, vm, collection, camera):
    root = _empty(collection, "VM • Camera")
    _placement_limits(root, vm.unlocked)
    root['Left Hand'] = False
    projection = _empty(collection, "VM • FOV", root)
    bob = _empty(collection, "VM • Motion", projection)
    mirror = _empty(collection, "VM • Side", bob)
    _drive(mirror, 'scale', 0, '1-2*left', [('left', root, '["Left Hand"]')])
    offset = _empty(collection, "VM • Offset", mirror)
    for i, axis in enumerate('XZY'):
        sign = '-' if axis == 'Y' else ''
        _drive(offset, 'location', i, sign + 'value*0.0254/units',
               [('value', root, f'["Offset {axis}"]'), ('units', scene, 'unit_settings.scale_length')])
    # glTF import: forward -Y and up +Z. Blender's local camera looks down -Z.
    offset.rotation_euler = Matrix(((-1, 0, 0), (0, 0, 1), (0, 1, 0))).to_euler()
    vm.root, vm.motion, vm.offset, vm.collection = root, bob, offset, collection
    _bind(scene, vm, camera)


def _import_part(path, collection, parent):
    before = set(bpy.data.objects)
    # All armatures need the same bone axes. TEMPERANCE derives a different
    # basis for hands with fingers, hands with props and sleeve-only skeletons.
    if 'FINISHED' not in _addon().import_gltf(str(path), bone_heuristic='BLENDER'):
        raise ValueError(f"Import failed: {path.name}")
    objects = set(bpy.data.objects) - before
    arm = next((o for o in objects if o.type == 'ARMATURE'), None)
    if arm is None or not any(o.type == 'MESH' for o in objects):
        raise ValueError(f"No rigged mesh in {path.name}")
    for obj in objects:
        if obj.parent is None:
            obj.parent = parent
        if collection not in obj.users_collection:
            collection.objects.link(obj)
        for coll in tuple(obj.users_collection):
            if coll != collection:
                coll.objects.unlink(obj)
    return arm


def _idle(arm, path):
    ad = arm.animation_data
    if not ad or not cs2_anim.is_weapon_armature(arm):
        raise ValueError(f"No first-person skeleton in {path.name}")
    strip = next((s for t in ad.nla_tracks for s in t.strips
                  if s.action and s.action.name.split('.')[0] == 'firstperson_idle'), None)
    if not strip and not (ad.action and ad.action.name.split('.')[0] == 'firstperson_idle'):
        raise ValueError(f"No firstperson_idle in {path.name}")
    # Leave all the other imported clips in their original muted NLA tracks.
    if strip:
        ad.action = strip.action
        ad.action_slot = strip.action_slot
    ad.use_nla = True
    for track in ad.nla_tracks:
        track.mute = True
    arm[cs2_anim.MODEL_PATH_KEY] = str(path)
    hd, legacy = cs2_skins.skin_meshes(arm)
    if hd:
        for mesh in legacy:
            mesh.hide_viewport = mesh.hide_render = True
    for mesh in hd:
        if '.eholster' in mesh.name:
            mesh.hide_viewport = mesh.hide_render = True


def _follow(arm, rig):
    arm.animation_data_clear()
    targets = {bone.name.casefold(): bone.name for bone in rig.pose.bones}
    for bone in arm.pose.bones:
        bone.matrix_basis = Matrix.Identity(4)
        target = bone.name if bone.name in rig.pose.bones else targets.get(bone.name.casefold())
        if target:
            # The legacy forearm twist pivots at the elbow, not mid-forearm.
            twist = arm.get('cs2_legacy_hands') and bone.name.lower().endswith('_twist')
            con = bone.constraints.new('COPY_ROTATION' if twist else 'COPY_TRANSFORMS')
            con.target = rig
            con.subtarget = target
            con.owner_space = con.target_space = 'POSE'


def _hands(vm):
    legacy = None
    for part in vm.parts:
        obj = part.object
        if not obj or obj.type != 'MESH' or obj.parent == vm.rig:
            continue
        if obj.get('cs2_vm_gloves'):
            return obj
        if 'finger_index_0_l' in obj.vertex_groups or 'finger_index_0_L' in obj.vertex_groups:
            legacy = obj
    return legacy


def _glove_id(mesh):
    if not mesh:
        return ''
    return mesh.get('cs2_vm_gloves') or mesh.name.split('.vmdl_c')[0].split('/')[-1].removeprefix('v_')


def _hand_controls(root, meshes, *, refresh=False):
    """Two independent, keyable masks on the hands and matching sleeve meshes."""
    for side in ('Left', 'Right'):
        if f'Hide {side}' not in root:
            root[f'Hide {side}'] = False
    # glTF import can leave an evaluated copy from before the custom properties existed.
    root.update_tag()
    for mesh in meshes:
        # The paired v_arms and sleeve meshes are separated along local Z in
        # bind space, including Heavy (whose right sleeve has no hand bone).
        for side, sign, other in (('Left', 1, 'Right'), ('Right', -1, 'Left')):
            name = 'VM • Hide ' + side
            mask = mesh.modifiers.get(name)
            if mask:
                if not refresh or mask.type != 'MASK':
                    continue
            else:
                axis = 0 if mesh.get('cs2_game_limb') else 2
                indices = [v.index for v in mesh.data.vertices if (v.co[axis] >= 0) == (sign > 0)]
                group = mesh.vertex_groups.new(name=name)
                group.add(indices, 1., 'REPLACE')
                mask = mesh.modifiers.new(name, 'MASK')
                mask.vertex_group = group.name
                mask.invert_vertex_group = True
                mask.show_expanded = False
            for prop in ('show_viewport', 'show_render'):
                inputs = [('hide', root, f'["Hide {side}"]')]
                if root.get('Keep Same Hand'):
                    _drive(mask, prop, -1, 'hide', inputs)
                else:
                    inputs.extend([('mirror', root, '["Left Hand"]'), ('opposite', root, f'["Hide {other}"]')])
                    _drive(mask, prop, -1, 'opposite if mirror else hide', inputs)


def _hand_lock(vm, enabled):
    """Rebind only the visibility drivers, including masks from older scenes."""
    if bool(vm.root.get('Keep Same Hand')) == enabled and 'Hide Right' in vm.root:
        return
    vm.root['Keep Same Hand'] = enabled
    limbs = [p.object for p in vm.parts if p.object and p.object.type == 'MESH'
             and p.object.parent != vm.rig]
    _hand_controls(vm.root, limbs, refresh=True)


def _select_model(context, rig):
    obj = next((o for o in rig.children_recursive if o.type == 'MESH'
                and not o.hide_viewport and not o.hide_render), None)
    if obj and obj.name in context.view_layer.objects:
        bpy.ops.object.select_all(action='DESELECT')
        obj.select_set(True)
        context.view_layer.objects.active = obj


def _remove_objects(objects):
    if objects:
        bpy.data.batch_remove(ids=objects)


def replace_gloves(context, vm, old, glove_id, skin):
    """Swap only the hand mesh and its armature, retaining the shot and sleeves."""
    # Bare Arms always comes from disk, including on an existing Game rig.
    path = game_assets.bare_arms() if glove_id == 'bare_arms' else _hands_path(glove_id, _rig_source(vm))
    if not path.is_file():
        raise ValueError(f"Missing asset: {path}")
    if context.mode != 'OBJECT':
        raise ValueError("Switch to Object Mode to change the glove model")
    before = set(bpy.data.objects)
    selected, active = list(context.selected_objects), context.active_object
    old_arm = old.parent
    if not old_arm or not any(p.object == old_arm for p in vm.parts):
        raise ValueError("The original arm rig is missing")
    try:
        arm = _import_part(path, vm.collection, vm.offset)
        if glove_id == 'bare_arms' and vm.rig.get('cs2_game_item'):
            from . import game_rig
            game_rig.adapt_bare(context, arm)
        _follow(arm, vm.rig)
        mesh = next(o for o in arm.children if o.type == 'MESH')
        mesh['cs2_vm_gloves'] = glove_id
        gloves.ensure_hard_knuckle(mesh, glove_id)
        gloves.copy_settings(old, mesh)
        _hand_controls(vm.root, [mesh])
        if skin:
            gloves.apply(mesh, glove_id, skin)
        context.view_layer.update()
        arm.hide_set(True)
    except Exception:
        _remove_objects(list(set(bpy.data.objects) - before))
        raise
    finally:
        bpy.ops.object.select_all(action='DESELECT')
        for obj in selected:
            obj.select_set(True)
        context.view_layer.objects.active = active
    for part in vm.parts:
        if part.object == old:
            part.object = mesh
        elif part.object == old_arm:
            part.object = arm
    if active == old:
        context.view_layer.objects.active = mesh
        mesh.select_set(True)
    _remove_objects([old, old_arm])
    pose.refresh(vm)


def _replace_sleeves(context, vm, path, key):
    if context.mode != 'OBJECT':
        raise ValueError("Switch to Object Mode to change sleeves")
    hands = _hands(vm)
    if not hands or not hands.parent or not vm.rig or not vm.collection or not vm.offset:
        raise ValueError("Incomplete viewmodel")
    keep = {vm.rig, hands.parent, pose.rig_for(vm)}
    arms = {p.object for p in vm.parts if p.object and p.object.type == 'ARMATURE'
            and p.object not in keep}
    old = {p.object for p in vm.parts if p.object and (p.object in arms or p.object.parent in arms)}
    before = set(bpy.data.objects)
    selected, active = list(context.selected_objects), context.active_object
    if path:
        if not path.is_file():
            raise ValueError(f"Missing sleeves: {path.name}")
        try:
            arm = _import_part(path, vm.collection, vm.offset)
            meshes = sleeves.prepare(context, arm, vm.rig, path, key)
            _follow(arm, vm.rig)
            _hand_controls(vm.root, meshes)
            context.view_layer.update()
            arm.hide_set(True)
        except Exception:
            _remove_objects(list(set(bpy.data.objects) - before))
            raise
        finally:
            bpy.ops.object.select_all(action='DESELECT')
            for obj in selected:
                obj.select_set(True)
            context.view_layer.objects.active = active
    for i in reversed(range(len(vm.parts))):
        if vm.parts[i].object in old:
            vm.parts.remove(i)
    for obj in set(bpy.data.objects) - before:
        vm.parts.add().object = obj
    if active in old:
        context.view_layer.objects.active = meshes[0] if path else hands
        context.view_layer.objects.active.select_set(True)
    _remove_objects(list(old))
    pose.refresh(vm)


class CS2VM_OT_sleeves(bpy.types.Operator):
    bl_idname = "cs2_vm.sleeves"
    bl_label = "Choose Sleeves"
    bl_description = "Browse sleeve previews or restore bare forearms"
    bl_options = {'UNDO'}
    key: StringProperty(options={'HIDDEN', 'SKIP_SAVE'})

    @game_assets.deferred
    def execute(self, context):
        from . import cs2_browser
        vm = slots.active(context.scene)
        try:
            refresh_sleeves(force=not self.key)
            if not self.key:
                entries, icons = [], {}
                for key, title, _ in _sleeve_items:
                    side, _, name = title.partition(' / ')
                    entries.append((key, name or "Bare Forearms", side if name else "Bare"))
                    icons[key] = str(Path(__file__).parent / 'previews' / 'sleeves' / (key + '.png'))
                return cs2_browser.open_wearable(context, cs2_browser.SLEEVES, entries, icons)
            if vm.root:
                source = 'GAME' if vm.rig and vm.rig.get('cs2_game_item') else 'LOCAL'
                _replace_sleeves(context, vm, _sleeve_path(self.key, source), self.key)
            elif not any(key == self.key for key, _, _ in _sleeve_items):
                raise ValueError("Unknown sleeve set")
            vm.sleeves = self.key
        except game_assets.Pending:
            raise
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


def _draw_sleeves(layout, vm):
    refresh_sleeves(force=False)
    selected = vm.sleeves
    title = next((title for key, title, _ in _sleeve_items if key == selected), "Unavailable")
    row = layout.row(align=True)
    row.operator("cs2_vm.sleeves", text="Sleeves: " + title, icon='FILE_IMAGE')
    if selected != 'NONE':
        row.operator("cs2_vm.sleeves", text="", icon='X').key = 'NONE'


def _build(context, vm, camera, paths):
    scene = context.scene
    before = set(bpy.data.objects)
    selection, active = list(context.selected_objects), context.active_object
    source = cs2_skins.skin_owner(active)
    fresh = not vm.root
    # Keep explicit references: duplicates in the same collection belong to the artist.
    # Changing hands or sleeves should not rebuild the animation and skin owner.
    reuse = vm.rig and Path(vm.rig.get(cs2_anim.MODEL_PATH_KEY, '')) == paths[0]
    prepare_game_rig = not reuse and game_assets.is_game_path(paths[0])
    keep = {vm.rig, *vm.rig.children_recursive} if reuse else set()
    collection = bpy.data.collections.new("CS2 Viewmodel") if fresh else vm.collection
    if fresh:
        scene.collection.children.link(collection)
    try:
        if fresh:
            _controls(scene, vm, collection, camera)
        if reuse:
            rig = vm.rig
        else:
            rig = _import_part(paths[0], collection, vm.offset)
            if not prepare_game_rig:
                _idle(rig, paths[0])
        limbs = []
        for index, path in enumerate(paths[1:]):
            bare = index == 0 and vm.gloves == 'bare_arms' and rig.get('cs2_game_item')
            arm = _import_part(game_assets.bare_arms() if bare else path, collection, vm.offset)
            if prepare_game_rig and index == 0:
                from . import game_rig
                if not (rig.animation_data and rig.animation_data.nla_tracks.get('firstperson_idle')):
                    template = _import_part(path, collection, vm.offset) if bare else arm
                    game_rig.prepare(context, rig, template, paths[0])
                    if bare:
                        _remove_objects([template, *template.children_recursive])
                    game_assets.store_rig(paths[0], rig)
                _idle(rig, paths[0])
            if bare:
                from . import game_rig
                game_rig.adapt_bare(context, arm)
            if index == 1:
                sleeves.prepare(context, arm, rig, path, vm.sleeves)
            _follow(arm, rig)
            limbs.extend(o for o in arm.children_recursive if o.type == 'MESH')
        hands = limbs[0]
        hands['cs2_vm_gloves'] = vm.gloves
        gloves.ensure_hard_knuckle(hands, vm.gloves)
        previous = _hands(vm)
        if previous and _glove_id(previous) == vm.gloves:
            gloves.transfer(previous, hands, vm.gloves)
        elif vm.glove_finish and gloves._compatible(vm.gloves, vm.glove_finish) and gloves.finish_library():
            gloves.apply(hands, vm.gloves, vm.glove_finish)
        _hand_controls(vm.root, limbs)
        if not reuse and source and cs2_skins.model_key_of(source) == cs2_skins.model_key_of(rig):
            kit = cs2_skins.skin_of(source)
            if kit:
                rig.cs2_skin_wear = source.cs2_skin_wear
                rig.cs2_skin_seed = source.cs2_skin_seed
                cs2_skins.apply_skin(rig, kit)
        context.view_layer.update()
        created = set(bpy.data.objects) - before
        for obj in created:
            if obj.type in {'ARMATURE', 'EMPTY'}:
                obj.hide_set(True)
        _select_model(context, rig)
    except Exception:
        _remove_objects(list(set(bpy.data.objects) - before))
        if fresh:
            bpy.data.collections.remove(collection)
            vm.bound = None
        for obj in selection:
            obj.select_set(True)
        context.view_layer.objects.active = active
        raise
    # Commit only after the new model has loaded. Pose owns both controls and
    # an armature; don't let those leak into a replacement model's parts.
    if not reuse:
        pose.clear(vm)
    old = [part.object for part in vm.parts if part.object and part.object.type != 'EMPTY']
    retained = [obj for obj in old if obj in keep]
    old = [obj for obj in old if obj not in keep]
    controls = [part.object for part in vm.parts if part.object and part.object.type == 'EMPTY']
    vm.parts.clear()
    for obj in [*controls, *retained, *created]:
        vm.parts.add().object = obj
    vm.rig = rig
    vm.glove_finish = hands.cs2_vm_glove_skin
    if not reuse:
        fx.clear(vm)
        clips.reset(vm)
    else:
        pose.refresh(vm)
    _remove_objects(old)
    clips.follow_instance(context, vm)
    scene.frame_set(scene.frame_current, subframe=scene.frame_subframe)


def _factor(name, default=1., low=0., high=8.):
    def limit(vm, value, previous, is_set):
        return value if vm.unlocked else min(high, max(low, value))
    return FloatProperty(name=name, default=default, set_transform=limit, update=motion.update_preview)


def _limits_changed(vm, context):
    if vm.root:
        _placement_limits(vm.root, vm.unlocked)
        vm.root.update_tag()
    if not vm.unlocked:
        for name in motion.PARAMS:
            if vm.is_property_set(name):
                setattr(vm, name, getattr(vm, name))
    motion.update_preview(vm, context)


class CS2VMPart(bpy.types.PropertyGroup):
    object: PointerProperty(type=bpy.types.Object)


class CS2Viewmodel(bpy.types.PropertyGroup):
    glove_finish: StringProperty(options=set())
    camera: PointerProperty(name="Camera", type=bpy.types.Object, poll=lambda self, obj: obj.type == 'CAMERA',
                            description="Leave empty to use the current camera view or scene camera")
    bound: PointerProperty(type=bpy.types.Object)
    collection: PointerProperty(type=bpy.types.Collection)
    parts: CollectionProperty(type=CS2VMPart)
    root: PointerProperty(type=bpy.types.Object)
    rig: PointerProperty(type=bpy.types.Object)
    offset: PointerProperty(type=bpy.types.Object)
    motion: PointerProperty(type=bpy.types.Object)
    baked: PointerProperty(type=bpy.types.Action)
    unlocked: BoolProperty(name="Unlock Limits", options=set(), update=_limits_changed,
                           description="Allow extended offsets, FOV and signed motion. Lock again to clamp values to the standard range")
    enabled: BoolProperty(name="Enable Motion", default=True, update=motion.update_preview)
    bob_amount: _factor("Bob Amount")
    bob_speed: _factor("Bob Speed", low=.1, high=4.)
    sway: _factor("Sway")
    inertia: _factor("Inertia")
    breathing: _factor("Idle Breathing", 0.15)
    landing: _factor("Landing Impact")


class CS2VM_OT_import(bpy.types.Operator):
    bl_idname = "cs2_vm.import_model"
    bl_label = "Import Viewmodel"
    bl_description = "Import the selected first-person rig into the current camera. Replacing swaps the model and arms"
    bl_options = {'REGISTER', 'UNDO'}
    from_picker: BoolProperty(options={'HIDDEN', 'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        return context.mode == 'OBJECT'

    @game_assets.deferred
    def execute(self, context):
        scene = context.scene
        vm = slots.active(scene)
        camera = vm.bound if vm.root else _target(context)
        if not camera or camera.name not in scene.objects or camera.data.type != 'PERSP':
            self.report({'ERROR'}, "Choose a perspective camera in this scene")
            return {'CANCELLED'}
        if vm.root and not (vm.motion and vm.offset and vm.collection):
            self.report({'ERROR'}, "Incomplete rig. Remove Viewmodel before importing again")
            return {'CANCELLED'}
        try:
            model, glove_id = vm.model, vm.gloves
            if self.from_picker:
                model = scene.knife_enum if scene.cs2_item_tab == 'KNIFE' else scene.weapon_enum
                if not vm.is_property_set("gloves"):
                    glove_id = scene.gloves_enum
            refresh_sleeves(force=False)
            paths = _paths(model, glove_id, vm.sleeves)
            motion.solver()
            if self.from_picker:
                vm.model, vm.gloves = model, glove_id
            _build(context, vm, camera, paths)
            addon = _addon()
            vm['model_title'] = addon.item_title(addon.weapon_items + addon.knife_items, model)
        except game_assets.Pending:
            raise
        except Exception as exc:
            self.report({'ERROR'}, f"Viewmodel: {exc}")
            return {'CANCELLED'}
        self.report({'INFO'}, f"Viewmodel • {camera.name}")
        return {'FINISHED'}


class CS2VM_OT_control(bpy.types.Operator):
    bl_idname = "cs2_vm.control"
    bl_label = "Viewmodel"
    bl_options = {'UNDO'}
    command: EnumProperty(items=[(key, name, "") for key, name in (
        ('BIND', "Bind Camera"), ('SELECT', "Select Model"), ('RESET', "Reset Motion"),
        ('LEFT', "Hide Left"), ('RIGHT', "Hide Right"),
        ('HAND_LOCK', "Keep Same Hand"),
        ('BAKE', "Bake Motion"), ('LIVE', "Return to Live"), ('REMOVE', "Remove Viewmodel"))])

    @classmethod
    def description(cls, context, properties):
        return {
            'BIND': "Move this viewmodel to the chosen camera",
            'SELECT': "Select the visible model to edit its skin",
            'LEFT': "Hide the left hand and sleeve",
            'RIGHT': "Hide the right hand and sleeve",
            'HAND_LOCK': "When mirrored, keep the same physical hand and sleeve hidden instead of the same screen side",
            'RESET': "Restore the default motion settings",
            'BAKE': "Key the scene frame range. Bake for accurate scrubbing and rendering of constrained cameras",
            'LIVE': "Discard the generated motion action and follow the camera animation again",
            'REMOVE': "Remove the imported viewmodel and its camera controls",
        }.get(properties.command, "Viewmodel")

    def execute(self, context):
        scene = context.scene
        vm = slots.active(scene)
        try:
            if self.command == 'REMOVE':
                if context.mode != 'OBJECT':
                    raise ValueError("Switch to Object Mode to remove a Viewmodel")
                collection = vm.collection
                fx.clear(vm)
                pose.clear(vm)
                _remove_objects([part.object for part in vm.parts if part.object])
                vm.parts.clear()
                if collection:
                    if not collection.objects and not collection.children:
                        bpy.data.collections.remove(collection)
                for name in ('root', 'bound', 'rig', 'motion', 'offset', 'collection', 'baked'):
                    setattr(vm, name, None)
                motion.clear_history()
                slots.removed(scene)
            elif self.command == 'SELECT':
                _select_model(context, vm.rig)
            elif self.command == 'HAND_LOCK':
                _hand_lock(vm, not vm.root.get('Keep Same Hand'))
            elif self.command in {'LEFT', 'RIGHT'}:
                # Upgrade a saved 2.6 viewmodel on first use, without reimporting.
                limbs = [p.object for p in vm.parts if p.object and p.object.type == 'MESH'
                         and p.object.parent != vm.rig]
                _hand_controls(vm.root, limbs)
                vm.root['Hide ' + self.command.title()] = True
                vm.root.update_tag()
            elif self.command == 'BAKE':
                motion.bake(context)
            elif self.command == 'LIVE':
                motion.resume(scene)
            elif self.command == 'BIND':
                camera = _target(context)
                if not camera or camera.name not in scene.objects or camera.data.type != 'PERSP':
                    raise ValueError("Choose a perspective camera in this scene")
                _bind(scene, vm, camera)
                motion.preview(scene)
            elif self.command == 'RESET':
                for name in ('enabled', *motion.PARAMS):
                    vm.property_unset(name)
                motion.preview(scene)
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


def _button(layout, command, title, icon):
    layout.operator("cs2_vm.control", text=title, icon=icon).command = command


class VIEW3D_PT_cs2_viewmodel(bpy.types.Panel):
    bl_label = "Viewmodel"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "CS2 Asset Manager"
    bl_order = 0
    bl_options = {'DEFAULT_CLOSED'}

    def draw(self, context):
        layout = self.layout
        vm = slots.active(context.scene)
        slots.draw(layout, context)
        camera = _target(context)
        if vm.parts and not (vm.collection and vm.root and vm.motion and vm.motion.parent and vm.offset and vm.rig):
            layout.label(text="Incomplete viewmodel", icon='ERROR')
            _button(layout, 'REMOVE', "Remove Viewmodel", 'TRASH')
            return
        if vm.root:
            layout.label(text=vm.bound.name if vm.bound else "Camera missing", icon='CAMERA_DATA')
            if vm.rig:
                cs2_skins.draw_skin_box(layout, context, vm.rig)
            else:
                _button(layout, 'SELECT', "Select Model for Skins", 'BRUSH_DATA')
            header, setup = layout.panel("cs2_vm_setup", default_closed=True)
            header.label(text="Model & Camera")
        else:
            setup = layout
        if setup:
            setup.prop(vm, "camera", placeholder=f"Auto: {camera.name}" if camera else "Choose camera")
            if not camera or camera.data.type != 'PERSP':
                setup.label(text="Choose a perspective camera", icon='ERROR')
            elif vm.root and vm.bound != camera:
                row = setup.row()
                row.enabled = not vm.baked
                _button(row, 'BIND', f"Bind to {camera.name}", 'CONSTRAINT')
            setup.template_icon_view(vm, "model", show_labels=True, scale=7.0, scale_popup=6.0)
            if not vm.root:
                gloves.draw(setup, context, None, vm.gloves)
                _draw_sleeves(setup, vm)
            row = setup.row()
            row.enabled = bool(vm.bound if vm.root else camera and camera.data.type == 'PERSP')
            row.operator("cs2_vm.import_model", text="Replace Model" if vm.root else "Import Viewmodel", icon='IMPORT')
            if vm.root:
                _button(setup, 'REMOVE', "Remove Viewmodel", 'TRASH')
        if not vm.root:
            return
        header, body = layout.panel("cs2_vm_hands")
        header.label(text="Hands")
        if body:
            hands = _hands(vm)
            if hands:
                gloves.draw(body, context, hands, _glove_id(hands))
            _draw_sleeves(body, vm)
            row = body.row(align=True)
            for side in ('Left', 'Right'):
                name = 'Hide ' + side
                if name in vm.root:
                    row.prop(vm.root, f'["{name}"]', text=name, toggle=True,
                             icon='HIDE_ON' if vm.root[name] else 'HIDE_OFF')
                else:
                    _button(row, side.upper(), name, 'HIDE_OFF')
            locked = bool(vm.root.get('Keep Same Hand'))
            body.operator("cs2_vm.control", text="Keep Same Hand on Mirror", depress=locked,
                          icon='LOCKED' if locked else 'UNLOCKED').command = 'HAND_LOCK'
        pose.draw(layout, context, vm)
        header, body = layout.panel("cs2_vm_clips")
        header.label(text="Animations")
        if body:
            clips.draw(body, context)
        if fx.available(vm):
            header, body = layout.panel("cs2_vm_fx", default_closed=True)
            header.label(text="Shot FX")
            if body:
                fx.draw(body, context)
        layout.prop(vm, "unlocked", toggle=True, icon='UNLOCKED' if vm.unlocked else 'LOCKED',
                    text="Limits Unlocked" if vm.unlocked else "Unlock Limits")
        header, body = layout.panel("cs2_vm_placement", default_closed=True)
        header.label(text="Placement")
        if body:
            for name, *_ in PLACEMENT:
                body.prop(vm.root, f'["{name}"]', text=name)
            # Keep the import basis intact. Match the axis lines of Offset
            # (right, depth, up) in the camera's local coordinate system.
            for axis, index in zip("XYZ", (0, 2, 1)):
                body.prop(vm.offset, "delta_rotation_euler", index=index, text=f"Rotation {axis}")
            body.prop(vm.root, '["Left Hand"]', text="Mirror Viewmodel")
        header, body = layout.panel("cs2_vm_motion")
        header.label(text="Motion")
        if body:
            if vm.baked:
                body.label(text=vm.baked.name, icon='ACTION')
                _button(body, 'LIVE', "Return to Live", 'LOOP_BACK')
            else:
                body.prop(vm, "enabled")
                col = body.column()
                col.enabled = vm.enabled
                for name in motion.PARAMS:
                    col.prop(vm, name)
                row = body.row(align=True)
                row.enabled = bool(vm.bound)
                _button(row, 'BAKE', "Bake Motion", 'ACTION')
                _button(row, 'RESET', "Reset", 'LOOP_BACK')


_classes = (CS2VMPart, CS2Viewmodel, CS2VM_OT_import, CS2VM_OT_control, CS2VM_OT_sleeves, VIEW3D_PT_cs2_viewmodel)
_sleeve_items = []
_sleeve_source = None
_sleeve_enum = {}
_sleeve_local = {}
_sleeve_game = frozenset()
_original_sleeves = game_assets.SLEEVES


def _sleeve_choices(self, context):
    refresh_sleeves(force=False)
    return list(_sleeve_enum.values())


def register():
    addon = _addon()
    # Use the same authoritative catalog for the converter and the gallery.
    game_assets.SLEEVES = sleeves.GAME
    _sleeve_enum.clear()
    for key, title in sleeves.TITLES.items():
        _sleeve_enum[key] = sleeves.enum_item(key, title, '')
    refresh_sleeves()
    glove_items = addon.gloves_items + [('glove_fingerless', "Fingerless", ""),
                                       ('glove_fullfinger', "Full Finger", ""), ('glove_hardknuckle', "Hard Knuckle", ""),
                                       ('glove_hardknuckle_black', "Hard Knuckle Black", "")]
    # Keep the original combined enum indices for saved scenes. The separate
    # equipment pickers restart numbering at zero and can be search-filtered.
    models = [(key, title, title, addon.item_icon('knives' if key.startswith('knife_') else 'weapons', key), i)
              for i, (key, title, _) in enumerate(addon.weapon_items + addon.knife_items)]
    CS2Viewmodel.__annotations__.update(
        model=EnumProperty(name="Model", items=models, default='rif1'),
        gloves=EnumProperty(name="Gloves", items=glove_items, default='glove_sporty'),
        sleeves=EnumProperty(name="Sleeves", items=_sleeve_choices, default=0))
    clips.register(CS2Viewmodel)
    fx.register(CS2Viewmodel)
    gloves.register()
    for cls in _classes:
        bpy.utils.register_class(cls)
    bpy.types.Scene.cs2_vm = PointerProperty(type=CS2Viewmodel)
    pose.register()
    motion.register()


def unregister():
    game_assets.SLEEVES = _original_sleeves
    motion.unregister()
    pose.unregister()
    del bpy.types.Scene.cs2_vm
    for cls in reversed(_classes):
        bpy.utils.unregister_class(cls)
    clips.unregister()
    fx.unregister()
    gloves.unregister()
