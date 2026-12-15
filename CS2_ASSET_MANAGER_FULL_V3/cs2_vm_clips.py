"""Native NLA sequence, with independent layers for clips placed over the edit."""
from functools import lru_cache
from math import ceil

import bpy
from bpy.props import BoolProperty, CollectionProperty, EnumProperty, IntProperty
from . import cs2_vm_slots as slots


TRACK = 'VM • Timeline'
LAYER = 'VM • Overlay '
PREFIX = 'firstperson_'
PRIMARY = ('draw', 'idle', 'reload', 'lookat01')


def _key(action):
    return action.name.split('.')[0].removeprefix(PREFIX)


def _title(key):
    title = key.replace('lookat01', 'inspect').replace('lookat0', 'inspect ').replace('_', ' ').title()
    return title.replace('Csgo ', 'CS:GO · ')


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
    # Additional libraries can appear after import. Keep existing enum indices.
    ordered = [k for k in PRIMARY if k in keys] + sorted(
        set(keys).difference(PRIMARY), key=lambda k: (k.startswith('csgo_'), k))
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
    vm.clip_rows.clear()
    vm['clip_length'] = 0


def _entries(vm):
    ad = vm.rig.animation_data if vm.rig else None
    if not ad:
        return []
    # Stable ties: the higher (later) NLA layer is drawn after the lower one.
    return sorted(((t, s) for t in ad.nla_tracks
                   if t.name == TRACK or (t.name.startswith(LAYER) and t.name[len(LAYER):].isdigit())
                   for s in t.strips), key=lambda entry: entry[1].frame_start)


def timeline_strips(vm):
    """All placed clips, including overlays, for consumers of strip names/paths."""
    return [s for _, s in _entries(vm)]


def _next(scene, entries):
    return max([scene.frame_current] + [ceil(s.frame_end) for _, s in entries])


def _layer(ad, above=None):
    # Unlike strip names, NLA track names are not uniquified by RNA.
    names = set(ad.nla_tracks.keys())
    number = 1
    while f'{LAYER}{number:03}' in names:
        number += 1
    track = ad.nla_tracks.new(prev=above) if above else ad.nla_tracks.new()
    track.name = f'{LAYER}{number:03}'
    return track


def _blend(strip, fade_in, fade_out):
    # Short inserts must still reach full weight on at least one sampled frame.
    span = strip.frame_end - strip.frame_start
    factor = min(1., span / max(1., fade_in + fade_out))
    incoming = min(max(0, round(fade_in * factor)), max(0, int(span) - 1))
    strip.use_auto_blend = False
    strip.blend_in = strip.blend_out = 0
    strip.blend_in = incoming
    strip.blend_out = min(span - incoming, round(fade_out * factor))


def _ranges(track):
    return [(strip.frame_start, strip.frame_end) for strip in track.strips]


def _place(track, ranges):
    # Setting an action range, repeat or scale can move *all* neighbouring
    # strips in Blender. Restore the desired bounds only after those writes.
    for strip, (start, end) in zip(track.strips, ranges):
        _move(strip, start, end)


def _move(strip, start, end):
    # Never transiently collapse the strip: Blender would clear both ramps.
    if start > strip.frame_start:
        strip.frame_end_raw = end
        strip.frame_start_raw = start
    else:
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


def _content(strip):
    if strip.fcurves or strip.modifiers or strip.use_auto_blend:
        raise ValueError("Move strips with custom controls or modifiers in the NLA Editor")
    return (strip.action, strip.action_slot, strip.action_frame_start, strip.action_frame_end,
            strip.repeat, strip.scale, strip.use_reverse, strip.mute, strip.blend_type,
            strip.extrapolation, strip.use_sync_length, strip.blend_in, strip.blend_out)


def _apply(strip, state):
    (strip.action, strip.action_slot, first, last, repeat, scale, strip.use_reverse,
     strip.mute, strip.blend_type, strip.extrapolation, strip.use_sync_length, _, _) = state
    strip.action_frame_start = min(first, strip.action_frame_start)
    strip.action_frame_end = last
    strip.action_frame_start = first
    strip.repeat, strip.scale = repeat, scale


def _swap(track, index):
    first, second = track.strips[index], track.strips[index+1]
    ranges = _ranges(track)
    (start, middle), (next_start, end) = ranges[index:index+2]
    pivot = start + (end - next_start)
    ranges[index:index+2] = [(start, pivot), (pivot + (next_start - middle), end)]

    a, b = _content(first), _content(second)
    # Keep the unique strip names with their actions: shot cue drivers
    # reference these names, including for repeated instances of Shoot1.
    first_name, second_name = first.name, second.name
    first.name = "VM • Swap"
    second.name = first_name
    first.name = second_name
    _apply(first, b)
    _apply(second, a)
    _place(track, ranges)
    _blend(first, *b[-2:])
    _blend(second, *a[-2:])


def _relink(vm, old_path, strip):
    """Keep clip clocks attached after a strip changes tracks."""
    new_path = strip.path_from_id()
    paths = {old_path + field: new_path + field for field in ('.frame_start', '.mute')}
    paths[old_path.split('.strips[')[0] + '.mute'] = new_path.split('.strips[')[0] + '.mute'
    for shot in vm.shots:
        if shot.strip != strip.name or not shot.target:
            continue
        clock = shot.target.cs2_shot.clock
        if not clock or not clock.animation_data:
            continue
        for curve in clock.animation_data.drivers:
            for var in curve.driver.variables:
                for target in var.targets:
                    if target.id == vm.rig and target.data_path in paths:
                        target.data_path = paths[target.data_path]


def _lift(vm, track, strip, above=None):
    """Move a colliding strip to its own layer. RNA has no cross-track move."""
    ad = vm.rig.animation_data
    state = _content(strip)
    name = strip.name
    old_path = strip.path_from_id()
    layer = _layer(ad, above)
    try:
        copy = layer.strips.new(name, round(strip.frame_start), strip.action)
        _apply(copy, state)
        _move(copy, strip.frame_start, strip.frame_end)
        _blend(copy, *state[-2:])
        layer.mute = track.mute
    except Exception:
        ad.nla_tracks.remove(layer)
        raise
    track.strips.remove(strip)
    if track.name != TRACK and not track.strips:
        ad.nla_tracks.remove(track)
    copy.name = name
    _relink(vm, old_path, copy)
    return layer, copy


def _check_range(start, end):
    if start < -1048574 or end > 1048574:
        raise ValueError("Clip exceeds the Blender timeline")


def _collides(track, index, start, end, ripple):
    return ((index > 0 and start < track.strips[index-1].frame_end) or
            (not ripple and index+1 < len(track.strips) and end > track.strips[index+1].frame_start))


def _retime(vm, track, strip, start, frames, ripple, fades):
    end = start + frames
    _check_range(start, end)
    index = track.strips.find(strip.name)
    ranges = _ranges(track)
    delta = end - strip.frame_end
    if _collides(track, index, start, end, ripple):
        # A colliding placement is independent: don't shift its old neighbours.
        track, strip = _lift(vm, track, strip)
        index, ranges = 0, [(start, end)]
    elif ripple:
        ranges[index+1:] = [(a + delta, b + delta) for a, b in ranges[index+1:]]
        for a, b in ranges[index+1:]:
            _check_range(a, b)
    ranges[index] = (start, end)
    if abs(frames - (strip.frame_end - strip.frame_start)) > .0001:
        _size(strip, frames)
    _place(track, ranges)
    if fades is not None:
        _blend(strip, *fades)


def _reorder(vm, first, second):
    (track, a), (other, b) = first, second
    if track == other:
        _swap(track, track.strips.find(a.name))
    elif a.frame_start == b.frame_start:
        _lift(vm, track, a, above=other)
    else:
        # Across layers, exchange cue positions; each clip keeps its own length.
        start, later = a.frame_start, b.frame_start
        moves = ((track, a, later, a.frame_end - start), (other, b, start, b.frame_end - later))
        # Validate both moves before changing either strip.
        for lane, strip, frame, length in moves:
            _check_range(frame, frame + length)
            if _collides(lane, lane.strips.find(strip.name), frame, frame + length, False):
                _content(strip)
        for lane, strip, frame, length in moves:
            _retime(vm, lane, strip, frame, length, False, None)


def _add(vm, ad, start, frames, fades):
    library = _sources(vm.rig)
    if vm.clip not in library or 'idle' not in library:
        raise ValueError("Select an available first-person clip")
    idle_track, idle = library['idle']
    if ad.action and ad.action != idle.action:
        raise ValueError("Stash the active rig action in the NLA before adding clips")
    source = library[vm.clip][1]
    _check_range(start, start + frames)
    base = ad.nla_tracks.get(TRACK)
    if not base:
        base = ad.nla_tracks.new()
        base.name = TRACK
    track = _layer(ad) if fades is not None else base
    strip = None
    try:
        strip = track.strips.new(_title(vm.clip), start, source.action)
        strip.action_slot = source.action_slot
        strip.name = _title(vm.clip)
        strip.extrapolation = 'NOTHING'
        _size(strip, frames)
        if fades is not None:
            _blend(strip, *fades)
    except Exception:
        if track != base:
            ad.nla_tracks.remove(track)
        elif strip:
            track.strips.remove(strip)
        if not base.strips and not _entries(vm):
            ad.nla_tracks.remove(base)
        raise
    # An active action overrides NLA strips. Keep idle as the base for gaps.
    ad.action = None
    ad.use_nla = True
    idle_track.mute = False
    track.mute = False
    return strip


def _selected(vm):
    strips = timeline_strips(vm)
    return strips[vm.clip_index] if vm.clip_index < len(strips) else None


class CS2VM_OT_clip(bpy.types.Operator):
    bl_idname = "cs2_vm.clip"
    bl_label = "Edit Viewmodel Clip"
    bl_options = {'UNDO'}
    command: EnumProperty(items=[
        ('ADD', "Append", "Start at the playhead or the end of the last clip, whichever is later"),
        ('EDIT', "Timing", "Set start, duration and fades; overlapping clips can use their own layer"),
        ('JUMP', "Go to Clip", "Move the playhead to the first frame"),
        ('UP', "Move Earlier", "Swap with the previous clip"),
        ('DOWN', "Move Later", "Swap with the next clip"),
        ('REMOVE', "Remove Clip", "Close the gap on this track only and keep the original action"),
        ('AUTO', "Original Duration", "Restore the source duration or two seconds for a static pose"),
        ('INSERT', "Insert Clip", "Place above existing clips at the playhead or a chosen frame"),
        ('REFRESH', "Refresh List", "Update the list after adding or removing strips in the NLA Editor")])
    start: IntProperty(name="Start", min=-1048574, max=1048574)
    frames: IntProperty(name="Frames", min=1, max=100000)
    blend_in: IntProperty(name="Blend In", min=0, max=100000, default=4,
                          description="Frames to fade in from the underlying animation; zero for a cut")
    blend_out: IntProperty(name="Blend Out", min=0, max=100000, default=4,
                           description="Frames to return to the underlying animation; short fades fit the clip")
    ripple: BoolProperty(name="Shift Following Clips", default=True,
                         description="Shift later clips on this track unless the start overlaps an earlier clip")

    @classmethod
    def description(cls, context, properties):
        return properties.bl_rna.properties['command'].enum_items[properties.command].description

    def invoke(self, context, event):
        scene = context.scene
        vm = slots.active(scene)
        if self.command == 'INSERT':
            self.start = scene.frame_current
            self.frames = vm.clip_frames
            return context.window_manager.invoke_props_dialog(self, title="Insert " + _title(vm.clip))
        if self.command == 'EDIT':
            strip = _selected(vm)
            if not strip:
                return {'CANCELLED'}
            self.start = round(strip.frame_start)
            self.frames = round(strip.frame_end - strip.frame_start)
            self.blend_in = round(strip.blend_in)
            self.blend_out = round(strip.blend_out)
            return context.window_manager.invoke_props_dialog(self, title=strip.name)
        return self.execute(context)

    def draw(self, context):
        self.layout.prop(self, "start")
        self.layout.prop(self, "frames")
        self.layout.prop(self, "blend_in")
        self.layout.prop(self, "blend_out")
        if self.command == 'EDIT':
            vm = slots.active(context.scene)
            entries = _entries(vm)
            if vm.clip_index < len(entries):
                track, strip = entries[vm.clip_index]
                if strip != track.strips[-1]:
                    self.layout.prop(self, "ripple")

    def execute(self, context):
        from . import cs2_vm_fx as fx
        scene = context.scene
        vm = slots.active(scene)
        ad = vm.rig.animation_data if vm.rig else None
        if not ad or ad.use_tweak_mode:
            self.report({'ERROR'}, "Select a viewmodel and exit NLA Tweak Mode")
            return {'CANCELLED'}
        entries = _entries(vm)
        i, cmd = vm.clip_index, self.command
        track, strip = entries[i] if i < len(entries) else (None, None)
        if cmd == 'AUTO':
            _reset_duration(vm, context)
            return {'FINISHED'}
        if cmd == 'JUMP' and strip:
            scene.frame_set(round(strip.frame_start))
            return {'FINISHED'}
        if cmd == 'REFRESH':
            _sync_rows(vm, entries)
            vm.clip_index = max(0, min(i, len(entries) - 1))
            return {'FINISHED'}
        if cmd == 'ADD':
            track = ad.nla_tracks.get(TRACK)
        j = i + (1 if cmd == 'DOWN' else -1)
        tracks = [track] if cmd != 'INSERT' else []
        if cmd in {'UP', 'DOWN'} and 0 <= j < len(entries):
            tracks.append(entries[j][0])
        if any(t and (t.lock or any(s.type != 'CLIP' or not s.action for s in t.strips)) for t in tracks):
            self.report({'ERROR'}, "Unlock VM Timeline and edit transitions or meta strips in the NLA Editor")
            return {'CANCELLED'}
        selected = strip.name if strip else None
        provided = self.properties.is_property_set
        try:
            if cmd == 'ADD':
                selected = _add(vm, ad, _next(scene, entries), vm.clip_frames, None).name
            elif cmd == 'INSERT':
                start = self.start if provided('start') else scene.frame_current
                frames = self.frames if provided('frames') else vm.clip_frames
                selected = _add(vm, ad, start, frames, (self.blend_in, self.blend_out)).name
            elif not strip:
                return {'CANCELLED'}
            elif cmd == 'EDIT':
                start = self.start if provided('start') else strip.frame_start
                frames = self.frames if provided('frames') else strip.frame_end - strip.frame_start
                fades = (self.blend_in if provided('blend_in') else strip.blend_in,
                         self.blend_out if provided('blend_out') else strip.blend_out)
                _retime(vm, track, strip, start, frames, self.ripple, fades)
            elif cmd in {'UP', 'DOWN'}:
                if not 0 <= j < len(entries):
                    return {'CANCELLED'}
                _reorder(vm, entries[min(i, j)], entries[max(i, j)])
            elif cmd == 'REMOVE':
                fx.remove_linked(vm, strip.name)
                delta = strip.frame_start - strip.frame_end
                ranges = _ranges(track)
                index = track.strips.find(strip.name)
                track.strips.remove(strip)
                _place(track, ranges[:index] + [(a + delta, b + delta) for a, b in ranges[index+1:]])
                if not track.strips and track.name != TRACK:
                    ad.nla_tracks.remove(track)
            entries = _entries(vm)
            _sync_rows(vm, entries)
            vm.clip_index = next((k for k, (_, s) in enumerate(entries) if s.name == selected),
                                 max(0, min(i, len(entries) - 1)))
            if entries:
                scene.frame_end = max(scene.frame_end, ceil(max(s.frame_end for _, s in entries)))
            else:
                base = ad.nla_tracks.get(TRACK)
                if base:
                    ad.nla_tracks.remove(base)
                idle = _sources(vm.rig).get('idle')
                if idle and not ad.action:
                    idle[0].mute = True
                    ad.action = idle[1].action
                    ad.action_slot = idle[1].action_slot
            vm.rig.update_tag(refresh={'TIME'})
            scene.frame_set(scene.frame_current, subframe=scene.frame_subframe)
            if cmd in {'ADD', 'INSERT'} and vm.auto_fx and fx.is_shoot(vm.clip) and fx.available(vm):
                try:
                    fx.add(context, _selected(vm))
                except Exception as exc:
                    self.report({'WARNING'}, f"Clip added without FX: {exc}")
        except (ValueError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class CS2VMClipRow(bpy.types.PropertyGroup):
    """UIList needs one RNA collection. Only the row count is cached, never timing."""


def _sync_rows(vm, entries):
    count = len(entries) if any(t.name != TRACK for t, _ in entries) else 0
    while len(vm.clip_rows) < count:
        vm.clip_rows.add()
    while len(vm.clip_rows) > count:
        vm.clip_rows.remove(len(vm.clip_rows) - 1)


class CS2VM_UL_clips(bpy.types.UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        overlay = False
        if isinstance(item, CS2VMClipRow):
            track, item = _entries(active_data)[index]
            overlay = track.name != TRACK
        row = layout.row(align=True)
        row.label(text=_title(_key(item.action)) if item.action else item.name,
                  icon='NLA' if overlay else 'NONE')
        row.label(text=f"{round(item.frame_start)} – {round(item.frame_end) - 1}")


def _button(layout, cmd, icon, title="", enabled=True):
    row = layout.row(align=True)
    row.enabled = enabled
    row.operator("cs2_vm.clip", text=title, icon=icon).command = cmd


def draw(layout, context):
    from . import cs2_maza, cs2_vm_fx as fx
    scene = context.scene
    vm = slots.active(scene)
    ad = vm.rig.animation_data
    if not ad or not _sources(vm.rig):
        layout.label(text="No first-person clips", icon='INFO')
        return
    entries = _entries(vm)
    cs2_maza.draw(layout, context)
    layout.prop(vm, 'clip')
    row = layout.row(align=True)
    row.prop(vm, 'clip_frames')
    _button(row, 'AUTO', 'LOOP_BACK')
    if fx.available(vm) and fx.is_shoot(vm.clip):
        layout.prop(vm, 'auto_fx')
    _button(layout, 'ADD', 'ADD', f"Append at Frame {_next(scene, entries)}")
    _button(layout, 'INSERT', 'NLA', f"Insert at Frame {scene.frame_current}…")
    if entries:
        if all(t.name == TRACK for t, _ in entries):
            data, prop = entries[0][0], 'strips'
        elif len(vm.clip_rows) == len(entries):
            data, prop = vm, 'clip_rows'
        else:
            _button(layout, 'REFRESH', 'FILE_REFRESH', "Refresh Clip List")
            return
        layout.template_list("CS2VM_UL_clips", "", data, prop, vm, "clip_index", rows=3)
        i = vm.clip_index
        valid = i < len(entries)
        row = layout.row(align=True)
        _button(row, 'JUMP', 'PLAY', enabled=valid)
        _button(row, 'EDIT', 'TIME', "Timing", valid)
        _button(row, 'UP', 'TRIA_UP', enabled=valid and i > 0)
        _button(row, 'DOWN', 'TRIA_DOWN', enabled=valid and i < len(entries) - 1)
        _button(row, 'REMOVE', 'X', enabled=valid)


def register(vm_type):
    bpy.utils.register_class(CS2VMClipRow)
    vm_type.__annotations__.update(
        clip=EnumProperty(name="Clip", items=_choices, update=_reset_duration, options=set()),
        clip_index=IntProperty(min=0, options=set()),
        clip_rows=CollectionProperty(type=CS2VMClipRow),
        clip_frames=IntProperty(name="Frames", min=1, max=100000, get=_length, set=_duration, options=set()))
    bpy.utils.register_class(CS2VM_OT_clip)
    bpy.utils.register_class(CS2VM_UL_clips)


def unregister():
    bpy.utils.unregister_class(CS2VM_UL_clips)
    bpy.utils.unregister_class(CS2VM_OT_clip)
    bpy.utils.unregister_class(CS2VMClipRow)
