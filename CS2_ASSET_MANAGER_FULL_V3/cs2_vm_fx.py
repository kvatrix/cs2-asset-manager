"""Editable Blender shot cues. Native constraints, shape keys and simple drivers
keep playback deterministic on scrubs, in saved scenes and during rendering."""
import ctypes as ct
from functools import lru_cache
from pathlib import PurePosixPath

from . import cs2_native

import bpy
from bpy.app.handlers import persistent
from bpy.props import (BoolProperty, CollectionProperty, EnumProperty, FloatProperty, FloatVectorProperty,
                       IntProperty, PointerProperty, StringProperty)
from bpy_extras import view3d_utils
from mathutils import Vector

from . import cs2_vm_clips as clips
from . import cs2_vm_slots as slots


_native = None
_PALETTE = (
    ("Hot core", (1., .73, .36), 12.),
    ("Amber", (1., .165, .012), 5.),
    ("Glow", (1., .22, .025), 2.),
    ("Stone", (.12, .088, .065), 0.),
    ("Dust", (.44, .36, .29), 0.),
    ("Crimson", (.50, .007, .004), 0.),
    ("Carmine", (.19, .002, .004), 0.),
)
_STYLES = [('NONE', "None", "No impact particles", 0), ('SPARKS', "Sparks", "Bright flecks", 1),
           ('DUST', "Dust", "Stone fragments", 2), ('BLOOD', "Blood", "Stylized red droplets", 3)]
_FLASH_WINDOW = '-0.5<=t<1.5'
_FLASH_FALLOFF = 'max(0,1-0.65*max(t,0))'
_LOOK = ('style', 'size', 'flash_size', 'width', 'life', 'delay', 'flash', 'tracer',
         'light_enabled', 'light_power', 'light_color', 'light_radius')


class _Element(ct.Structure):
    _fields_ = [('start', (ct.c_float * 3) * 6), ('end', (ct.c_float * 3) * 6), ('material', ct.c_uint32)]


def _geometry(kind, seed):
    global _native
    if _native is None:
        lib = cs2_native.library('vm_fx.dll')
        fn = lib.vm_fx_geometry
        fn.argtypes = [ct.c_uint32, ct.c_uint32, ct.POINTER(_Element), ct.c_size_t]
        fn.restype = ct.c_size_t
        _native = fn
    count = _native(kind, seed, None, 0)
    elements = (_Element * count)()
    if not count or _native(kind, seed, elements, count) != count:
        raise ValueError("Invalid FX geometry")
    return elements


def _flame(tree, emission, layer):
    """Local coordinates keep the broken-up flame edge fixed to the flash."""
    nodes, link = tree.nodes, tree.links.new
    coords = nodes.new('ShaderNodeTexCoord')
    coords.location = (-1120, 0)
    noise = nodes.new('ShaderNodeTexNoise')
    noise.location = (-910, -190)
    noise.inputs['Scale'].default_value = 43.
    noise.inputs['Detail'].default_value = 3.
    link(coords.outputs['Object'], noise.inputs['Vector'])
    radius = nodes.new('ShaderNodeVectorMath')
    radius.operation = 'LENGTH'
    radius.location = (-910, 120)
    link(coords.outputs['Object'], radius.inputs[0])
    mask = nodes.new('ShaderNodeMath')
    mask.location = (-685, 110)
    mask.operation = 'MULTIPLY_ADD'
    link(radius.outputs['Value'], mask.inputs[0])
    mask.inputs[1].default_value = (4.4, 5.8, 7.8)[layer]
    link(noise.outputs['Fac'], mask.inputs[2])
    ramp = nodes.new('ShaderNodeValToRGB')
    ramp.location = (-490, 85)
    link(mask.outputs[0], ramp.inputs[0])
    stops = ramp.color_ramp.elements
    opacity = (.98, .7, .23)[layer]
    stops[0].position, stops[0].color = .38, (1., .86, .47, opacity)
    stops[1].color = (1., .045, .002, 0.)
    stops.new(.68).color = (1., .32, .03, opacity * .84)
    stops.new(.90).color = (1., .105, .004, opacity * .18)
    emission.location = (-165, -135)
    link(ramp.outputs['Color'], emission.inputs[0])
    transparent = nodes.new('ShaderNodeBsdfTransparent')
    transparent.location = (-165, 15)
    mix = nodes.new('ShaderNodeMixShader')
    mix.location = (40, 100)
    link(ramp.outputs['Alpha'], mix.inputs[0])
    link(transparent.outputs[0], mix.inputs[1])
    link(emission.outputs[0], mix.inputs[2])
    return mix


def _material(index, flame=False):
    name, color, strength = _PALETTE[index]
    key = "VM FX • " + ("Flame " if flame else "") + name
    mat = bpy.data.materials.get(key)
    if mat and mat.get('vm_fx_palette'):
        return mat
    mat = bpy.data.materials.new(key)
    mat['vm_fx_palette'] = True
    mat.diffuse_color = (*color, 1.)
    mat.use_nodes = True
    tree = mat.node_tree
    nodes = tree.nodes
    shader = nodes['Principled BSDF']
    if not strength:
        shader.inputs['Base Color'].default_value = (*color, 1.)
        shader.inputs['Roughness'].default_value = .38 if index >= 5 else .9
        return mat
    nodes.remove(shader)
    emission = nodes.new('ShaderNodeEmission')
    emission.inputs[0].default_value = (*color, 1.)
    emission.inputs[1].default_value = strength
    output = nodes['Material Output']
    if flame:
        emission = _flame(tree, emission, index)
    elif index == 2:
        mix = nodes.new('ShaderNodeMixShader')
        mix.inputs[0].default_value = .135
        transparent = nodes.new('ShaderNodeBsdfTransparent')
        transparent.location = (-240, 180)
        emission.location = (-240, 0)
        tree.links.new(transparent.outputs[0], mix.inputs[1])
        tree.links.new(emission.outputs[0], mix.inputs[2])
        emission = mix
    tree.links.new(emission.outputs[0], output.inputs['Surface'])
    return mat


def _refresh(self, context):
    # Hidden guides otherwise keep an old evaluated copy until the next object edit.
    self.id_data.update_tag()


class CS2VMShotSettings(bpy.types.PropertyGroup):
    clock: PointerProperty(type=bpy.types.Object)
    flash: BoolProperty(name="Muzzle Flash", default=True, options=set(), update=_refresh)
    tracer: BoolProperty(name="Tracer", default=True, options=set(), update=_refresh)
    style: EnumProperty(name="Impact", items=_STYLES, default='SPARKS', options=set(), update=_refresh)
    start: IntProperty(name="Frame", min=-1048574, max=1048574, options=set(), update=_refresh)
    offset: IntProperty(name="Frame Offset", min=-10000, max=10000, options=set(), update=_refresh)
    delay: IntProperty(name="Impact Delay", min=0, max=120, default=0, options=set(), update=_refresh,
                       description="Frames between the flash and the first impact particles")
    life: IntProperty(name="Particle Frames", min=2, max=240, default=9, options=set(), update=_refresh)
    size: FloatProperty(name="Impact Size", min=.01, soft_max=4., default=1., options=set(), update=_refresh)
    flash_size: FloatProperty(name="Flash Size", min=.01, soft_max=3., default=.82, options=set(), update=_refresh)
    width: FloatProperty(name="Tracer Width", min=.01, soft_max=4., default=1., options=set(), update=_refresh)
    light_enabled: BoolProperty(name="Muzzle Light", default=True, options=set(), update=_refresh,
                                description="Light the scene during this muzzle flash")
    light_power: FloatProperty(name="Power (W)", min=0., soft_max=100., default=24., options=set(), update=_refresh)
    light_color: FloatVectorProperty(name="Color", subtype='COLOR', size=3, min=0., max=1.,
                                     default=(1., .38, .08), options=set(), update=_refresh)
    light_radius: FloatProperty(name="Radius (m)", min=0., soft_max=.5, default=.08, options=set(), update=_refresh)


class CS2VMShotPart(bpy.types.PropertyGroup):
    obj: PointerProperty(type=bpy.types.Object)


class CS2VMShot(bpy.types.PropertyGroup):
    target: PointerProperty(type=bpy.types.Object)
    parts: CollectionProperty(type=CS2VMShotPart)
    strip: StringProperty(options=set())
    light: PointerProperty(type=bpy.types.Object)


def _drive(owner, path, index, expression, target, variables):
    from .cs2_viewmodel import _drive as bind
    args = [(var, target.cs2_shot.clock, prop) if prop == '["age"]' else (var, target, 'cs2_shot.' + prop)
            for var, prop in variables.items()]
    bind(owner, path, index, expression, args)


def _object(vm, shot, title, data=None):
    obj = bpy.data.objects.new("FX • " + title, data)
    shot.parts.add().obj = obj
    vm.fx_collection.objects.link(obj)
    obj.hide_select = data is not None
    return obj


def _mesh(vm, shot, kind, seed, title):
    pieces = _geometry(kind, seed)
    verts = [tuple(v) for p in pieces for v in p.start]
    faces = []
    for base in range(0, len(verts), 6):
        for j in range(4):
            a, b = base + 2 + j, base + 2 + (j + 1) % 4
            faces.extend(((base, b, a), (base + 1, a, b)))
    mesh = bpy.data.meshes.new("FX • " + title)
    obj = _object(vm, shot, title, mesh)
    mesh.from_pydata(verts, [], faces)
    palette = sorted({p.material for p in pieces})
    for index in palette:
        mesh.materials.append(_material(index, flame=kind == 0))
    mesh.polygons.foreach_set('material_index', [palette.index(p.material) for p in pieces for _ in range(8)])
    if kind >= 4:
        mesh.shade_smooth()
    mesh.update()
    obj.visible_shadow = False
    if kind:
        obj.shape_key_add(name="Basis")
        key = obj.shape_key_add(name="Travel")
        key.data.foreach_set('co', [x for p in pieces for v in p.end for x in v])
        if kind == 1:
            # The basis spans the entire guide. Animate both ends separately:
            # a delayed streak must not touch the surface before the cue.
            travel = obj.shape_key_add(name="Head", from_mix=False)
            travel.data.foreach_set('co', [axis for x,y,z in verts for axis in (x, y*.28, z)])
            args = {'t':'["age"]', 'd':'delay'}
            _drive(travel, 'value', -1, 'max(0,1-max(0,t)/d) if d>0 else 0', shot.target, args)
            expr = 'min(1,max(0,t/max(1,d)))'
        else:
            expr = 'min(1,max(0,(t-d)/life))'
            args = {'t':'["age"]', 'd':'delay', 'life':'life'}
        _drive(key, 'value', -1, expr, shot.target, args)
    return obj


def _visible(obj, target, condition, **args):
    for prop in ('hide_viewport', 'hide_render'):
        _drive(obj, prop, -1, f'not ({condition})', target, {'t':'["age"]', **args})


def _anchor(obj, target, bone=''):
    con = obj.constraints.new('COPY_LOCATION')
    con.target, con.subtarget = target, bone
    con.head_tail = 0.


@lru_cache(maxsize=1)
def _model_archive(path):
    from . import cs2_gamedata as gd
    return gd.VPK(path, {'vmdl_c'})


@lru_cache(maxsize=64)
def _attachments(archive, resource):
    from . import cs2_gamedata as gd
    if resource not in archive.entries:
        # Some cached imports only recorded the model basename.
        name = '/' + PurePosixPath(resource).name
        resource = next((path for path in archive.entries
                         if path.startswith('weapons/models/') and path.endswith(name)), None)
    if not resource:
        return {}
    raw = archive.read(resource)
    mesh = gd.resource_blocks(raw).get('MDAT')
    if not mesh:
        return {}
    offset, size = mesh
    return {entry['key']: entry['value'] for entry in gd.read_kv3(raw[offset:offset+size]).get('m_attachments', ())
            if entry['key'] in {'muzzle_flash', 'muzzle_flash2'} and entry['value']['m_nInfluences'] == 1}


def _muzzle(vm, strip):
    rig = vm.rig
    key = clips._key(strip.action) if strip and strip.action else ''
    left = 'shoot_left' in key
    if 'muzzle' in rig.pose.bones:
        return ('muzzle2' if left and 'muzzle2' in rig.pose.bones else 'muzzle'), None

    # Game GLTFs omit attachment nodes. The VMDL stores this point in the
    # animated bone's local space, with inches for the offset.
    from . import game_assets
    path = game_assets.archive()
    if not path:
        raise ValueError("Set the CS2 Game Folder to locate the muzzle attachment")
    resource = rig.get('cs2_game_resource') or rig.name
    resource = resource.split('.vmdl_c')[0] + '.vmdl_c'
    attachments = _attachments(_model_archive(path), resource)
    primary = attachments.get('muzzle_flash')
    secondary = attachments.get('muzzle_flash2')
    if primary and secondary:
        # Dual pistols use different bones; suppressors use a second point
        # farther along the same bone, for the default attached model.
        same_bone = primary['m_influenceNames'][0] == secondary['m_influenceNames'][0]
        if left or (same_bone and 'unsil' not in key):
            primary = secondary
    if primary:
        bone = primary['m_influenceNames'][0]
        if bone in rig.pose.bones:
            return bone, Vector(primary['m_vInfluenceOffsets'][0]) * .0254
    raise ValueError("This model has no supported muzzle attachment")


def _light_drivers(vm, shot, light):
    point, lamp = shot.target, light.data
    condition = f'on and lit and p>0 and {_FLASH_WINDOW}'
    args = {'on': 'flash', 'lit': 'light_enabled', 'p': 'light_power'}
    _visible(light, point, condition, **args)
    _drive(lamp, 'energy', -1, f'p*{_FLASH_FALLOFF} if {condition} else 0',
           point, {'t': '["age"]', **args})
    for channel in range(3):
        _drive(lamp, 'color', channel, 'c', point, {'c': f'light_color[{channel}]'})
    from .cs2_viewmodel import _drive as bind
    bind(lamp, 'shadow_soft_size', -1, 'radius/units',
         [('radius', point, 'cs2_shot.light_radius'), ('units', vm.id_data, 'unit_settings.scale_length')])
    shot.light = light


def _build(vm, shot, seed, bone, offset):
    point = shot.target
    units = vm.id_data.unit_settings.scale_length
    anchor = vm.rig
    if offset is not None:
        anchor = _object(vm, shot, "Muzzle")
        anchor.hide_select = True
        anchor.hide_viewport = True
        anchor.hide_render = True
        anchor.location = offset / units
        con = anchor.constraints.new('COPY_TRANSFORMS')
        con.target, con.subtarget = vm.rig, bone
        con.mix_mode = 'BEFORE_FULL'
        bone = ''
    flash = _mesh(vm, shot, 0, seed, "Flash")
    _anchor(flash, anchor, bone)
    con = flash.constraints.new('DAMPED_TRACK')
    con.target, con.track_axis = point, 'TRACK_Y'
    _visible(flash, point, f'on and {_FLASH_WINDOW}', on='flash')
    for axis in range(3):
        _drive(flash, 'scale', axis, f's*{_FLASH_FALLOFF}/{units}', point, {'s':'flash_size', 't':'["age"]'})
    light = _object(vm, shot, "Muzzle Light", bpy.data.lights.new("FX • Muzzle Light", 'POINT'))
    _anchor(light, anchor, bone)
    _light_drivers(vm, shot, light)
    tracer = _mesh(vm, shot, 1, seed, "Tracer")
    _anchor(tracer, anchor, bone)
    stretch = tracer.constraints.new('STRETCH_TO')
    stretch.target, stretch.volume, stretch.rest_length = point, 'NO_VOLUME', 1.
    for axis in (0, 2):
        _drive(tracer, 'scale', axis, f'w/{units}', point, {'w':'width'})
    _visible(tracer, point, 'on and -0.5<=t<d+0.5', on='tracer', d='delay')
    for _, title, _, index in _STYLES[1:]:
        cloud = _mesh(vm, shot, index + 1, seed, title)
        cloud.constraints.new('COPY_ROTATION').target = point
        _visible(cloud, point, f'mode=={index} and d-0.5<=t<d+life', mode='style', d='delay', life='life')
        for axis in range(3):
            _drive(cloud, 'scale', axis, f's/{units}', point, {'s':'size'})
        # Down in world space even on a tilted surface.
        drop = cloud.constraints.new('COPY_LOCATION')
        drop.target = point
        drop.use_offset = True
        _drive(cloud, 'location', 2, f'-0.21*s*min(1,max(0,(t-d)/life))**2/{units}', point,
               {'s':'size', 't':'["age"]', 'd':'delay', 'life':'life'})


def _shot_frame(shot, vm):
    if shot.strip:
        strip = next((s for s in clips.timeline_strips(vm) if s.name == shot.strip), None)
        if strip:
            return round(strip.frame_start) + shot.target.cs2_shot.offset
    return shot.target.cs2_shot.start


def _surface(context, origin, direction, fallback):
    """Pick only scene geometry; the camera overlay and other cues are not scenery."""
    skip = set()
    for vm in slots.instances(context.scene):
        skip.update(p.object for p in vm.parts)
        skip.update(p.obj for shot in vm.shots for p in shot.parts)
    depsgraph = context.evaluated_depsgraph_get()
    best = float('inf')
    point, normal = origin + direction * fallback, -direction
    for instance in depsgraph.object_instances:
        obj = instance.object
        if obj.type != 'MESH' or obj.original in skip or not instance.show_self or obj.hide_render:
            continue
        mat = instance.matrix_world.copy()
        inv = mat.inverted_safe()
        hit, co, no, _ = obj.ray_cast(inv @ origin, inv.to_3x3() @ direction)
        if hit:
            world = mat @ co
            distance = (world - origin).length
            if distance < best:
                point, best = world, distance
                normal = (inv.to_3x3().transposed() @ no).normalized()
                if normal.dot(direction) > 0:
                    normal.negate()
    return point, normal


def _place(target, point, normal):
    target.location = point
    target.rotation_euler = normal.to_track_quat('Z', 'Y').to_euler()


def _center(context, vm, target, start):
    scene = context.scene
    old = scene.frame_current, scene.frame_subframe
    try:
        if old != (start, 0.):
            scene.frame_set(start)
        cam = vm.bound.evaluated_get(context.evaluated_depsgraph_get())
        origin = cam.matrix_world.translation.copy()
        middle = sum(cam.data.view_frame(scene=scene), Vector()) * .25
        direction = (cam.matrix_world.to_quaternion() @ middle).normalized()
        _place(target, *_surface(context, origin, direction, 6. / scene.unit_settings.scale_length))
    finally:
        if old != (start, 0.):
            scene.frame_set(old[0], subframe=old[1])


def _remove(vm, index):
    shot = vm.shots[index]
    objects = {p.obj for p in shot.parts if p.obj}
    data = {obj.data for obj in objects if obj.data}
    vm.shots.remove(index)
    if objects:
        bpy.data.batch_remove(ids=list(objects))
    unused = [item for item in data if not item.users]
    if unused:
        bpy.data.batch_remove(ids=unused)
    vm.shot_index = max(0, min(vm.shot_index - int(index < vm.shot_index), len(vm.shots) - 1))
    if not vm.shots and vm.fx_collection and not vm.fx_collection.objects and not vm.fx_collection.children:
        bpy.data.collections.remove(vm.fx_collection)


def clear(vm):
    for index in reversed(range(len(vm.shots))):
        _remove(vm, index)
    vm.fx_collection = None


def available(vm):
    rig = vm.rig
    return bool(rig and rig.type == 'ARMATURE' and vm.bound and vm.collection and (
        'muzzle' in rig.pose.bones or
        (rig.get('cs2_game_item') and any(name in rig.pose.bones for name in ('weapon_offset', 'weapon_r'))
         and any(is_shoot(key) for key in clips._sources(rig)))))


def is_shoot(key):
    return key.removeprefix('csgo_').startswith(('shoot', 'ironsight_shoot'))


def _link_clock(vm, point, strip):
    from .cs2_viewmodel import _drive as bind
    path = strip.path_from_id()
    bind(point.cs2_shot.clock, '["age"]', -1, 'frame-start-shift if not (muted or off) else -10000000',
         [('start', vm.rig, path + '.frame_start'), ('shift', point, 'cs2_shot.offset'),
          ('muted', vm.rig, path + '.mute'), ('off', vm.rig, path.split('.strips[')[0] + '.mute')])


def add(context, strip=None, *, vm=None):
    scene = context.scene
    if vm is None:
        vm = (next((item for item in slots.instances(scene) if item.rig == strip.id_data), None)
              if strip else slots.active(scene))
    if vm is None or vm.id_data != scene or (strip and strip.id_data != vm.rig):
        raise ValueError("Shoot clip does not belong to this Viewmodel")
    if not available(vm):
        raise ValueError("This rig has no flash anchor")
    bone, offset = _muzzle(vm, strip)
    start = round(strip.frame_start) if strip else scene.frame_current
    previous = selected(vm)
    source = previous.target.cs2_shot if previous and previous.target else None
    if not vm.fx_collection:
        vm.fx_collection = bpy.data.collections.new("VM • Shot FX")
        vm.collection.children.link(vm.fx_collection)
    shot = vm.shots.add()
    try:
        point = shot.target = _object(vm, shot, "Impact Point")
        point.empty_display_type = 'SPHERE'
        point.empty_display_size = .048 / scene.unit_settings.scale_length
        point.show_in_front = True
        cfg = point.cs2_shot
        cfg.start = start
        if source:
            for name in _LOOK:
                setattr(cfg, name, getattr(source, name))
        _center(context, vm, point, start)
        # A separate clock avoids a dependency on the guide's own parameters.
        clock = cfg.clock = _object(vm, shot, "Clock")
        clock.empty_display_size = .001
        clock['age'] = 0.
        if strip:
            shot.strip = strip.name
            _link_clock(vm, point, strip)
        else:
            _drive(clock, '["age"]', -1, 'frame-start', point, {'start':'start'})
        _build(vm, shot, (start * 97 + len(vm.shots)) & 0xffffffff, bone, offset)
        vm.shot_index = len(vm.shots) - 1
        scene.frame_end = max(scene.frame_end, start + cfg.delay + cfg.life)
        context.view_layer.update()
        point.hide_set(True)
        clock.hide_set(True)
    except Exception:
        _remove(vm, len(vm.shots)-1)
        raise


def selected(vm):
    return vm.shots[vm.shot_index] if vm.shot_index < len(vm.shots) else None


def remove_linked(vm, name):
    for i in reversed(range(len(vm.shots))):
        if vm.shots[i].strip == name:
            _remove(vm, i)


def _sync(context):
    vm = slots.active(context.scene)
    wanted = {s.name:s for s in clips.timeline_strips(vm) if s.action and is_shoot(clips._key(s.action))}
    for i in reversed(range(len(vm.shots))):
        shot = vm.shots[i]
        if shot.strip:
            if shot.target and shot.target.cs2_shot.clock and shot.strip in wanted:
                # Dragging a strip to a different layer in Blender's NLA editor
                # changes its RNA path. Preserve the cue and its edited light.
                _link_clock(vm, shot.target, wanted.pop(shot.strip))
            else:
                _remove(vm, i)
    for strip in wanted.values():
        add(context, strip, vm=vm)


class CS2VM_OT_fx(bpy.types.Operator):
    bl_idname = "cs2_vm.fx"
    bl_label = "Edit Shot FX"
    bl_options = {'UNDO'}
    command: EnumProperty(items=[
        ('ADD', "Add Shot", "Add an independent cue at the playhead"),
        ('SYNC', "Sync Shoot Clips", "Add missing cues to Shoot clips and remove stale clip links"),
        ('REMOVE', "Remove Shot FX", "Remove this cue without deleting its animation"),
        ('JUMP', "Go to Shot", "Go to the flash frame"),
        ('HIT', "Go to Impact", "Go to the first particle frame"),
        ('CURSOR', "To Cursor", "Place this impact at the 3D cursor"),
        ('CENTER', "Center", "Pick the center of the camera at the flash frame"),
        ('SELECT', "Select Point", "Select the impact guide to move, rotate or animate it")])

    @classmethod
    def description(cls, context, properties):
        return cls.bl_rna.properties['command'].enum_items[properties.command].description

    def execute(self, context):
        scene = context.scene
        vm = slots.active(scene)
        shot = selected(vm)
        cmd = self.command
        try:
            if cmd == 'ADD':
                add(context)
            elif cmd == 'SYNC':
                _sync(context)
            elif not shot:
                return {'CANCELLED'}
            elif cmd == 'REMOVE':
                _remove(vm, vm.shot_index)
            elif not shot.target:
                raise ValueError("Impact guide missing. Remove this cue or sync clips")
            elif cmd in {'JUMP', 'HIT'}:
                scene.frame_set(_shot_frame(shot, vm) + (shot.target.cs2_shot.delay if cmd == 'HIT' else 0))
            elif cmd == 'CURSOR':
                shot.target.location = scene.cursor.location
            elif cmd == 'CENTER':
                _center(context, vm, shot.target, _shot_frame(shot, vm))
            elif cmd == 'SELECT':
                if context.mode != 'OBJECT':
                    raise ValueError("Switch to Object Mode to select the guide")
                bpy.ops.object.select_all(action='DESELECT')
                shot.target.hide_set(False)
                shot.target.select_set(True)
                context.view_layer.objects.active = shot.target
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class CS2VM_OT_pick_impact(bpy.types.Operator):
    bl_idname = "cs2_vm.pick_impact"
    bl_label = "Pick Impact"
    bl_description = "Click a surface in the 3D View. In empty space keep the current guide depth"
    bl_options = {'UNDO', 'BLOCKING'}

    def invoke(self, context, event):
        shot = selected(slots.active(context.scene))
        if not shot or not shot.target or context.area.type != 'VIEW_3D':
            return {'CANCELLED'}
        self.uid = shot.target.session_uid
        context.window.cursor_modal_set('CROSSHAIR')
        context.workspace.status_text_set("Pick impact  •  Left click: place   Esc / right click: cancel")
        context.window_manager.modal_handler_add(self)
        return {'RUNNING_MODAL'}

    def cancel(self, context):
        context.workspace.status_text_set(None)
        context.window.cursor_modal_restore()

    def modal(self, context, event):
        if event.type in {'ESC', 'RIGHTMOUSE', 'WINDOW_DEACTIVATE'}:
            self.cancel(context)
            return {'CANCELLED'}
        if event.type != 'LEFTMOUSE' or event.value != 'PRESS':
            return {'RUNNING_MODAL'}
        try:
            shot = selected(slots.active(context.scene))
            if not shot or not shot.target or shot.target.session_uid != self.uid:
                return {'CANCELLED'}
            region = next(r for r in context.area.regions if r.type == 'WINDOW')
            xy = event.mouse_x - region.x, event.mouse_y - region.y
            if not (0 <= xy[0] < region.width and 0 <= xy[1] < region.height):
                return {'CANCELLED'}
            rv = context.space_data.region_3d
            origin = view3d_utils.region_2d_to_origin_3d(region, rv, xy)
            direction = view3d_utils.region_2d_to_vector_3d(region, rv, xy)
            depth = (shot.target.matrix_world.translation - origin).length
            _place(shot.target, *_surface(context, origin, direction, depth))
            return {'FINISHED'}
        finally:
            self.cancel(context)


class CS2VM_UL_shots(bpy.types.UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        if not item.target:
            layout.label(text="Missing guide", icon='ERROR')
            return
        row = layout.row(align=True)
        row.label(text=f"{_shot_frame(item, data)}   {item.strip or 'Manual'}")
        row.label(text=item.target.cs2_shot.style.title())


def _button(layout, cmd, icon, label=""):
    layout.operator("cs2_vm.fx", text=label, icon=icon).command = cmd


def draw(layout, context):
    scene = context.scene
    vm = slots.active(scene)
    row = layout.row(align=True)
    _button(row, 'ADD', 'ADD', f"Shot at {scene.frame_current}")
    _button(row, 'SYNC', 'FILE_REFRESH', "Sync Clips")
    if not vm.shots:
        return
    layout.template_list("CS2VM_UL_shots", "", vm, "shots", vm, "shot_index", rows=2)
    shot = selected(vm)
    if not shot:
        return
    row = layout.row(align=True)
    if shot.target:
        _button(row, 'JUMP', 'PLAY', "Shot")
        _button(row, 'HIT', 'KEYFRAME', "Impact")
    _button(row, 'REMOVE', 'X')
    if not shot.target:
        return
    cfg = shot.target.cs2_shot
    row = layout.row(align=True)
    row.prop(cfg, 'flash', toggle=True)
    row.prop(cfg, 'tracer', toggle=True)
    if shot.light:
        row = layout.row()
        row.enabled = cfg.flash
        row.prop(cfg, 'light_enabled')
        if cfg.flash and cfg.light_enabled:
            header, light = layout.panel("cs2_vm_fx_light", default_closed=True)
            header.label(text="Light Settings")
            if light:
                light.use_property_split = True
                light.prop(cfg, 'light_power')
                light.prop(cfg, 'light_color')
                light.prop(cfg, 'light_radius')
    layout.prop(cfg, 'style')
    row = layout.row(align=True)
    row.operator("cs2_vm.pick_impact", icon='EYEDROPPER')
    _button(row, 'CURSOR', 'PIVOT_CURSOR', "Cursor")
    _button(row, 'CENTER', 'CAMERA_DATA')
    _button(layout, 'SELECT', 'EMPTY_AXIS', "Select Impact Point")
    header, body = layout.panel("cs2_vm_fx_timing", default_closed=True)
    header.label(text="Timing & Size")
    if body:
        body.prop(cfg, 'offset' if shot.strip else 'start')
        body.prop(cfg, 'delay')
        if cfg.flash:
            body.prop(cfg, 'flash_size')
        if cfg.tracer:
            body.prop(cfg, 'width')
        if cfg.style != 'NONE':
            body.prop(cfg, 'life')
            body.prop(cfg, 'size')


_classes = (CS2VMShotSettings, CS2VMShotPart, CS2VMShot, CS2VM_OT_fx, CS2VM_OT_pick_impact, CS2VM_UL_shots)


@persistent
def _upgrade_lights(_file=None):
    if not hasattr(bpy.types.Scene, 'cs2_vm'):
        return
    for scene in bpy.data.scenes:
        if not scene.is_editable:
            continue
        for vm in slots.instances(scene):
            for shot in vm.shots:
                if shot.light or not shot.target or not shot.target.is_editable or not shot.target.cs2_shot.clock:
                    continue
                light = next((part.obj for part in shot.parts if part.obj and part.obj.type == 'LIGHT'
                              and part.obj.is_editable and part.obj.data.is_editable
                              and part.obj.data.type == 'POINT'), None)
                if not light:
                    continue
                cfg = shot.target.cs2_shot
                # Retain the former fixed light's look in existing projects.
                cfg.light_power = 4. * cfg.flash_size ** 2
                cfg.light_color = light.data.color
                cfg.light_radius = light.data.shadow_soft_size * scene.unit_settings.scale_length
                _light_drivers(vm, shot, light)


def register(vm_type):
    for cls in _classes:
        bpy.utils.register_class(cls)
    bpy.types.Object.cs2_shot = PointerProperty(type=CS2VMShotSettings)
    vm_type.__annotations__.update(
        auto_fx=BoolProperty(name="Auto Shot FX", default=True, options=set(),
                             description="Create an editable cue when appending a Shoot clip"),
        fx_collection=PointerProperty(type=bpy.types.Collection),
        shots=CollectionProperty(type=CS2VMShot),
        shot_index=IntProperty(min=0, options=set()))
    bpy.app.handlers.load_post.append(_upgrade_lights)
    bpy.app.timers.register(_upgrade_lights)


def unregister():
    if bpy.app.timers.is_registered(_upgrade_lights):
        bpy.app.timers.unregister(_upgrade_lights)
    bpy.app.handlers.load_post.remove(_upgrade_lights)
    _attachments.cache_clear()
    _model_archive.cache_clear()
    del bpy.types.Object.cs2_shot
    for cls in reversed(_classes):
        bpy.utils.unregister_class(cls)
