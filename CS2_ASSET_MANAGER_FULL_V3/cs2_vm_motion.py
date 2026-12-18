"""Blender camera sampling, live preview and action baking for the viewmodel."""
import ctypes as ct
from math import ceil
from . import cs2_native

import bpy
from bpy.app.handlers import persistent
from . import cs2_vm_slots as slots
from bpy_extras.anim_utils import animdata_get_channelbag_for_assigned_slot
from mathutils import Euler, Matrix, Quaternion, Vector


PARAMS = ('bob_amount', 'bob_speed', 'sway', 'inertia', 'breathing', 'landing')
_native = None
_baking = False
_history = {}


def solver():
    global _native
    if _native is None:
        lib = cs2_native.library('vm_motion.dll')
        fn = lib.vm_motion_mode
        ptr = ct.POINTER(ct.c_double)
        fn.argtypes = [ptr, ct.c_size_t, ct.c_double, ct.c_double, ptr, ptr, ct.c_int]
        fn.restype = ct.c_int
        _native = fn
    return _native


def _sample(matrix, units):
    return (*tuple(matrix.translation * units), *tuple(matrix.to_quaternion()))


def _transform_reader(obj):
    """Reconstruct ordinary object keys without changing scene time during scrubbing."""
    ad = obj.animation_data
    if obj.constraints or (obj.parent and obj.parent_type != 'OBJECT'):
        return None
    if not ad:
        return lambda frame: obj.matrix_basis
    if ad.drivers or (ad.use_nla and any(not t.mute for t in ad.nla_tracks)):
        return None
    if not ad.action:
        return lambda frame: obj.matrix_basis
    bag = animdata_get_channelbag_for_assigned_slot(ad)
    if not bag or ad.action_blend_type != 'REPLACE' or ad.action_influence != 1.0:
        return None
    mode = obj.rotation_mode
    rot = {'QUATERNION': 'rotation_quaternion', 'AXIS_ANGLE': 'rotation_axis_angle'}.get(mode, 'rotation_euler')
    d_rot = 'delta_rotation_quaternion' if mode == 'QUATERNION' else 'delta_rotation_euler'
    base = {key: tuple(getattr(obj, key)) for key in ('location', 'scale', rot, 'delta_location', 'delta_scale', d_rot)}
    curves = [(fc.data_path, fc.array_index, fc) for fc in bag.fcurves
              if fc.data_path in base and not fc.mute and not (fc.group and fc.group.mute)]

    def read(frame):
        values = {k: list(v) for k, v in base.items()}
        for key, index, curve in curves:
            values[key][index] = curve.evaluate(frame)
        if mode == 'QUATERNION':
            q = Quaternion(values[d_rot]).normalized() @ Quaternion(values[rot]).normalized()
        elif mode == 'AXIS_ANGLE':
            q = Quaternion(values[rot][1:], values[rot][0])
        else:
            q = Euler(values[d_rot], mode).to_quaternion() @ Euler(values[rot], mode).to_quaternion()
        loc = Vector(values['location']) + Vector(values['delta_location'])
        scale = Vector(values['scale']) * Vector(values['delta_scale'])
        return Matrix.LocRotScale(loc, q, scale)
    return read


def _camera_reader(camera):
    chain = []
    obj = camera
    while obj:
        read = _transform_reader(obj)
        if read is None:
            return None
        chain.append((obj.matrix_parent_inverse.copy() if obj.parent else Matrix.Identity(4), read))
        obj = obj.parent

    def world(frame):
        result = Matrix.Identity(4)
        for inverse, read in reversed(chain):
            result = result @ inverse @ read(frame)
        return result
    return world


def _solve(vm, frames, fps, frame, units):
    if not vm.enabled:
        return (0.,) * 6
    buf = (ct.c_double * (7 * len(frames)))(*(v for row in frames for v in row))
    six = ct.c_double * 6
    params = six(*(getattr(vm, name) for name in PARAMS))
    out = six()
    if not solver()(buf, len(frames), 1.0 / fps, frame / fps, params, out, vm.unlocked):
        raise ValueError("Invalid camera transform or frame rate")
    return tuple(x / units for x in out[:3]) + tuple(out[3:])


def _timing(scene):
    fps = scene.render.fps / scene.render.fps_base
    return fps, min(65535, ceil(fps * 0.4)), scene.unit_settings.scale_length


@persistent
def clear_history(*_args):
    _history.clear()


@persistent
def preview(scene, depsgraph=None):
    for vm in slots.instances(scene):
        _preview(scene, vm, depsgraph)


def _preview(scene, vm, depsgraph):
    if _baking or not vm.motion or not vm.root or not vm.bound or vm.baked:
        return
    camera = vm.bound
    fps, count, units = _timing(scene)
    frame = scene.frame_current + scene.frame_subframe
    current = camera.evaluated_get(depsgraph) if depsgraph else camera
    sample = _sample(current.matrix_world, units)
    read = _camera_reader(camera) if vm.enabled else None
    if read:
        # Direct F-Curves give the same pose on a jump as on sequential playback.
        frames = [_sample(read(frame - i), units) for i in range(count, 0, -1)
                  if frame - i >= scene.frame_start]
        frames.append(sample)
    else:
        # Constraints, drivers, bone parents and NLA must use the evaluated graph.
        # Never call frame_set recursively from a frame-change callback.
        key = (scene.session_uid, camera.session_uid, fps, units)
        cache = _history.setdefault(key, {})
        cache[frame] = sample
        frames = [sample]
        for i in range(1, count + 1):
            if frame - i not in cache or frame - i < scene.frame_start:
                break
            frames.append(cache[frame - i])
        frames.reverse()
        if len(cache) > max(2048, count * 2):
            _history[key] = {f: row for f, row in cache.items() if abs(frame - f) <= count}
    try:
        pose = _solve(vm, frames, fps, frame, units)
    except (OSError, AttributeError, ValueError):
        return
    vm.motion.location = pose[:3]
    vm.motion.rotation_euler = pose[3:]


def update_preview(self, context):
    if context and self.id_data == context.scene:
        preview(context.scene)


def _write_action(obj, start, poses):
    ad = obj.animation_data_create()
    if ad.action:
        raise ValueError("VM Motion already has an action; move it to the NLA first")
    action = bpy.data.actions.new("Viewmodel • Camera Motion")
    try:
        ad.action = action
        for channel in range(6):
            name = 'location' if channel < 3 else 'rotation_euler'
            fc = action.fcurve_ensure_for_datablock(obj, name, index=channel % 3)
            fc.keyframe_points.add(len(poses))
            fc.keyframe_points.foreach_set("co", [v for i, p in enumerate(poses) for v in (start + i, p[channel])])
            for point in fc.keyframe_points:
                point.interpolation = 'LINEAR'
            fc.update()
    except Exception:
        ad.action = None
        bpy.data.actions.remove(action)
        raise
    return action


def bake(context):
    """Sample Blender's evaluated camera once per frame, even for complex rigs."""
    global _baking
    scene = context.scene
    vm = slots.active(scene)
    old = scene.frame_current, scene.frame_subframe
    fps, count, units = _timing(scene)
    start, end = scene.frame_start, scene.frame_end
    frames, poses = [], []
    wm = context.window_manager
    solver()
    wm.progress_begin(0, end - start + 1)
    _baking = True
    try:
        for frame in range(start, end + 1):
            scene.frame_set(frame)
            camera = vm.bound.evaluated_get(context.evaluated_depsgraph_get())
            frames.append(_sample(camera.matrix_world, units))
            if len(frames) > count + 1:
                frames.pop(0)
            poses.append(_solve(vm, frames, fps, frame, units))
            wm.progress_update(frame - start + 1)
        vm.baked = _write_action(vm.motion, start, poses)
    finally:
        _baking = False
        wm.progress_end()
        scene.frame_set(old[0], subframe=old[1])


def resume(scene):
    vm = slots.active(scene)
    action = vm.baked
    ad = vm.motion.animation_data
    if ad and ad.action == action:
        ad.action = None
    vm.baked = None
    if action and action.users == 0:
        bpy.data.actions.remove(action)
    clear_history()
    preview(scene)


HOOKS = (('frame_change_post', preview), ('load_post', clear_history),
         ('undo_post', clear_history), ('redo_post', clear_history))


def register():
    for name, callback in HOOKS:
        handlers = getattr(bpy.app.handlers, name)
        if callback not in handlers:
            handlers.append(callback)


def unregister():
    for name, callback in HOOKS:
        handlers = getattr(bpy.app.handlers, name)
        if callback in handlers:
            handlers.remove(callback)
    clear_history()
