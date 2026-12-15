"""Use the imported glTF tracks as a library and one native NLA track as the edit."""
from functools import lru_cache
from math import ceil

import bpy
from bpy.props import EnumProperty, IntProperty


TRACK = 'VM • Timeline'
PREFIX = 'firstperson_'
PRIMARY = ('draw', 'idle', 'reload', 'lookat01')


def _key(action):
    return action.name.split('.')[0].removeprefix(PREFIX)


def _title(key):
    return key.replace('lookat01', 'inspect').replace('lookat0', 'inspect ').replace('_', ' ').title()


def _sources(rig):
    """Always use this rig's slots, including when several actions have .001 suffixes."""
    ad = rig.animation_data if rig else None
    result = {}
    if ad:
        for track in ad.nla_tracks:
            if track.name == TRACK or not track.name.startswith(PREFIX):
                continue
            for strip in track.strips:
                if not strip.action or not strip.action.name.startswith(PREFIX):
                    continue
                key = _key(strip.action)
                if not key.endswith(('_additive', '_blend')) and not key.startswith('hide_'):
                    result[key] = (track, strip)
    return result


@lru_cache(None)
def _items(keys):
    # Blender retains references to the enum strings.
    ordered = [k for k in PRIMARY if k in keys] + sorted(set(keys).difference(PRIMARY))
    return [(key, _title(key), PREFIX + key) for key in ordered] or [('NONE', "No clips", "")]


def _choices(vm, context):
    return _items(tuple(_sources(vm.rig)))


def _length(vm):
    if vm.get('clip_length', 0):
        return vm['clip_length']
    source = _sources(vm.rig).get(vm.clip)
    if not source:
        return 1
    start, end = source[1].action.frame_range
    if end - start < 1:
        render = vm.id_data.render
        return max(1, round(2 * render.fps / render.fps_base))
    return round(end - start)


def _duration(vm, value):
    vm['clip_length'] = value


def _reset_duration(vm, context):
    vm['clip_length'] = 0


def reset(vm):
    vm.property_unset('clip')
    vm.clip_index = 0
    vm['clip_length'] = 0


def _next(scene, track):
    if track and track.strips:
        return max(scene.frame_current, ceil(track.strips[-1].frame_end))
    return scene.frame_current


def _ranges(track):
    return [(strip.frame_start, strip.frame_end) for strip in track.strips]


def _place(track, ranges):
    # Setting an action range, repeat or scale can move *all* neighbouring
    # strips in Blender. Restore the desired bounds only after those writes.
    for strip, (start, end) in zip(track.strips, ranges):
        strip.frame_start_raw = start
        strip.frame_end_raw = end


def _size(strip, frames):
    span = strip.action_frame_end - strip.action_frame_start
    if span <= 0:
        strip.action_frame_end = strip.action_frame_start + 1
        span = 1
    # A single-key hold uses Blender's one-frame strip. Animated idle/loop
    # clips should repeat at their native rate rather than play in slow motion.
    key = _key(strip.action)
    loop = key.startswith('idle') or key.endswith('_loop')
    repeat = frames / span if loop and frames > span else 1.0
    strip.repeat = min(1000., max(repeat, ceil(frames / (span * 1000.))))
    strip.scale = frames / (span * strip.repeat)
    strip.frame_end_raw = strip.frame_start + frames


def _swap(track, index):
    first, second = track.strips[index], track.strips[index+1]
    ranges = _ranges(track)
    (start, middle), (next_start, end) = ranges[index:index+2]
    pivot = start + (end - next_start)
    ranges[index:index+2] = [(start, pivot), (pivot + (next_start - middle), end)]

    def content(strip):
        return (strip.action, strip.action_slot, strip.action_frame_start, strip.action_frame_end,
                strip.repeat, strip.scale, strip.use_reverse, strip.mute)
    a, b = content(first), content(second)
    # Keep the unique strip names with their actions: shot cue drivers
    # reference these names, including for repeated instances of Shoot1.
    first_name, second_name = first.name, second.name
    first.name = "VM • Swap"
    second.name = first_name
    first.name = second_name
    for strip, state in ((first, b), (second, a)):
        (strip.action, strip.action_slot, strip.action_frame_start, strip.action_frame_end,
         strip.repeat, strip.scale, strip.use_reverse, strip.mute) = state
    _place(track, ranges)


def _append(scene, vm, ad, track, library):
    if vm.clip not in library or 'idle' not in library:
        raise ValueError("Select an available first-person clip")
    idle_track, idle = library['idle']
    if ad.action and ad.action != idle.action:
        raise ValueError("Stash the active rig action in the NLA before adding clips")
    source = library[vm.clip][1]
    start = _next(scene, track)
    frames = vm.clip_frames
    if start + frames > 1048574:
        raise ValueError("Clip exceeds the Blender timeline")
    new = track is None
    if new:
        track = ad.nla_tracks.new()
        track.name = TRACK
    strip = None
    try:
        strip = track.strips.new(_title(vm.clip), start, source.action)
        strip.action_slot = source.action_slot
        strip.name = _title(vm.clip)
        strip.extrapolation = 'NOTHING'
        _size(strip, frames)
    except Exception:
        if new:
            ad.nla_tracks.remove(track)
        elif strip:
            track.strips.remove(strip)
        raise
    # An active action overrides NLA strips. Keep idle as the base for gaps.
    ad.action = None
    ad.use_nla = True
    idle_track.mute = False
    track.mute = False
    vm.clip_index = len(track.strips) - 1
    return track


def _selected(vm):
    ad = vm.rig.animation_data if vm.rig else None
    track = ad.nla_tracks.get(TRACK) if ad else None
    if track and 0 <= vm.clip_index < len(track.strips):
        return track.strips[vm.clip_index]
    return None


class CS2VM_OT_clip(bpy.types.Operator):
    bl_idname = "cs2_vm.clip"
    bl_label = "Edit Viewmodel Clip"
    bl_options = {'UNDO'}
    command: EnumProperty(items=[
        ('ADD', "Append", "Start at the playhead or the end of the last clip, whichever is later"),
        ('EDIT', "Timing", "Move or resize this clip and shift the following clips"),
        ('JUMP', "Go to Clip", "Move the playhead to the first frame"),
        ('UP', "Move Earlier", "Swap with the previous clip"),
        ('DOWN', "Move Later", "Swap with the next clip"),
        ('REMOVE', "Remove Clip", "Close the gap and keep the original action in the library"),
        ('AUTO', "Original Duration", "Restore the source duration or two seconds for a static pose")])
    start: IntProperty(name="Start", min=-1048574, max=1048574)
    frames: IntProperty(name="Frames", min=1, max=100000)

    @classmethod
    def description(cls, context, properties):
        return cls.bl_rna.properties['command'].enum_items[properties.command].description

    def invoke(self, context, event):
        if self.command == 'EDIT':
            strip = _selected(context.scene.cs2_vm)
            if not strip:
                return {'CANCELLED'}
            self.start = round(strip.frame_start)
            self.frames = round(strip.frame_end - strip.frame_start)
            return context.window_manager.invoke_props_dialog(self)
        return self.execute(context)

    def draw(self, context):
        self.layout.prop(self, "start")
        self.layout.prop(self, "frames")

    def execute(self, context):
        from . import cs2_vm_fx as fx
        scene = context.scene
        vm = scene.cs2_vm
        ad = vm.rig.animation_data if vm.rig else None
        if not ad or ad.use_tweak_mode:
            self.report({'ERROR'}, "Select a viewmodel and exit NLA Tweak Mode")
            return {'CANCELLED'}
        track = ad.nla_tracks.get(TRACK)
        i, cmd = vm.clip_index, self.command
        strip = _selected(vm)
        if cmd == 'AUTO':
            _reset_duration(vm, context)
            return {'FINISHED'}
        if cmd == 'JUMP' and strip:
            scene.frame_set(round(strip.frame_start))
            return {'FINISHED'}
        if track and (track.lock or any(s.type != 'CLIP' for s in track.strips)):
            self.report({'ERROR'}, "Unlock VM Timeline and edit transitions or meta strips in the NLA Editor")
            return {'CANCELLED'}
        try:
            if cmd == 'ADD':
                track = _append(scene, vm, ad, track, _sources(vm.rig))
            elif not strip:
                return {'CANCELLED'}
            elif cmd == 'EDIT':
                if i and self.start < track.strips[i-1].frame_end - 0.0001:
                    raise ValueError("Start overlaps the previous clip")
                delta = self.start + self.frames - strip.frame_end
                if track.strips[-1].frame_end + delta > 1048574:
                    raise ValueError("Clip exceeds the Blender timeline")
                ranges = _ranges(track)
                ranges[i] = (self.start, self.start + self.frames)
                ranges[i+1:] = [(a + delta, b + delta) for a, b in ranges[i+1:]]
                _size(strip, self.frames)
                _place(track, ranges)
            elif cmd in {'UP', 'DOWN'}:
                j = i + (1 if cmd == 'DOWN' else -1)
                if not 0 <= j < len(track.strips):
                    return {'CANCELLED'}
                _swap(track, min(i, j))
                vm.clip_index = j
            elif cmd == 'REMOVE':
                fx.remove_linked(vm, strip.name)
                delta = strip.frame_start - strip.frame_end
                ranges = _ranges(track)
                track.strips.remove(strip)
                _place(track, ranges[:i] + [(a + delta, b + delta) for a, b in ranges[i+1:]])
                vm.clip_index = max(0, min(i, len(track.strips) - 1))
                if not track.strips:
                    ad.nla_tracks.remove(track)
                    track = None
                    idle = _sources(vm.rig).get('idle')
                    if idle and not ad.action:
                        idle[0].mute = True
                        ad.action = idle[1].action
                        ad.action_slot = idle[1].action_slot
            if track and track.strips and track.strips[-1].frame_end > scene.frame_end:
                scene.frame_end = ceil(track.strips[-1].frame_end)
            vm.rig.update_tag(refresh={'TIME'})
            scene.frame_set(scene.frame_current, subframe=scene.frame_subframe)
            if cmd == 'ADD' and vm.auto_fx and fx.is_shoot(vm.clip) and fx.available(vm):
                try:
                    fx.add(context, _selected(vm))
                except Exception as exc:
                    self.report({'WARNING'}, f"Clip added without FX: {exc}")
        except (ValueError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class CS2VM_UL_clips(bpy.types.UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        row = layout.row(align=True)
        row.label(text=_title(_key(item.action)) if item.action else item.name)
        row.label(text=f"{round(item.frame_start)} – {round(item.frame_end) - 1}")


def _button(layout, cmd, icon, title="", enabled=True):
    row = layout.row(align=True)
    row.enabled = enabled
    row.operator("cs2_vm.clip", text=title, icon=icon).command = cmd


def draw(layout, context):
    from . import cs2_vm_fx as fx
    scene = context.scene
    vm = scene.cs2_vm
    ad = vm.rig.animation_data
    if not ad or not _sources(vm.rig):
        layout.label(text="No first-person clips", icon='INFO')
        return
    track = ad.nla_tracks.get(TRACK)
    layout.prop(vm, 'clip')
    row = layout.row(align=True)
    row.prop(vm, 'clip_frames')
    _button(row, 'AUTO', 'LOOP_BACK')
    if fx.available(vm) and fx.is_shoot(vm.clip):
        layout.prop(vm, 'auto_fx')
    _button(layout, 'ADD', 'ADD', f"Append at Frame {_next(scene, track)}")
    if track and track.strips:
        layout.template_list("CS2VM_UL_clips", "", track, "strips", vm, "clip_index", rows=3)
        i = vm.clip_index
        valid = bool(_selected(vm))
        row = layout.row(align=True)
        _button(row, 'JUMP', 'PLAY', enabled=valid)
        _button(row, 'EDIT', 'TIME', "Timing", valid)
        _button(row, 'UP', 'TRIA_UP', enabled=valid and i > 0)
        _button(row, 'DOWN', 'TRIA_DOWN', enabled=valid and i < len(track.strips) - 1)
        _button(row, 'REMOVE', 'X', enabled=valid)


def register(vm_type):
    vm_type.__annotations__.update(
        clip=EnumProperty(name="Clip", items=_choices, update=_reset_duration, options=set()),
        clip_index=IntProperty(min=0, options=set()),
        clip_frames=IntProperty(name="Frames", min=1, max=100000, get=_length, set=_duration, options=set()))
    bpy.utils.register_class(CS2VM_OT_clip)
    bpy.utils.register_class(CS2VM_UL_clips)


def unregister():
    bpy.utils.unregister_class(CS2VM_UL_clips)
    bpy.utils.unregister_class(CS2VM_OT_clip)
