"""Native NLA sequence, with independent layers for clips placed over the edit."""
from functools import lru_cache
from math import ceil, floor, isfinite

import bpy
from bpy.props import BoolProperty, CollectionProperty, EnumProperty, FloatProperty, IntProperty
from . import cs2_vm_slots as slots


TRACK = 'VM • Timeline'
LAYER = 'VM • Overlay '
PREFIX = 'firstperson_'
PRIMARY = ('draw', 'idle', 'reload', 'lookat01')
MIN_WINDOW = .001
PACK_VARIANT = '__pack_'
_pending_rows = {}
_timeline_windows = set()


def _key(action):
    return action.name.split('.')[0].removeprefix(PREFIX)


def _title(key):
    key = key.split(PACK_VARIANT, 1)[0]
    title = key.replace('lookat01', 'inspect').replace('lookat0', 'inspect ').replace('_', ' ').title()
    return title.replace('Csgo ', 'CS:GO · ')


def _label(key):
    return _title(key) if key.startswith('csgo_') else 'CS2 · ' + _title(key)


def _usable(key):
    return not key.endswith(('_additive', '_blend')) and not key.startswith('hide_')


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
                if _usable(key):
                    result[key] = (track, strip)
    return result


@lru_cache(None)
def _items(keys, names=()):
    # Blender retains references to the strings returned by dynamic enums.
    pack_names = dict(names)
    ordered = [k for k in PRIMARY if k in keys] + sorted(
        set(keys).difference(PRIMARY), key=lambda k: (k.startswith('csgo_'), k))
    return [(key, f"{_label(key)} · {pack_names[key]}" if key in pack_names else _label(key), PREFIX + key)
            for key in ordered] or [('NONE', "No clips", "")]


def _pack_names(files):
    """Keep local library names searchable without putting paths in actions."""
    names = {}
    seen = set()
    for key, source in files.items():
        base = key.split(PACK_VARIANT, 1)[0]
        if not source.fingerprint:
            continue
        name = source.path.stem
        if (base, name) in seen:
            name += f" · {source.path.parent.name}"
        if (base, name) in seen:
            name += f" · {source.fingerprint[:8]}"
        seen.add((base, name))
        names[key] = name
    return tuple(names.items())


def _catalog(vm):
    from . import cs2_maza
    sources = _sources(vm.rig)
    if 'idle' not in sources:
        return sources, {}, ''
    files, status = cs2_maza.catalog(vm.rig, sources)
    return sources, files, status


def _available_items(sources, files):
    return _items(tuple(sorted(sources.keys() | files.keys())), _pack_names(files))


def _choices(vm, context):
    sources, files, _ = _catalog(vm)
    return _available_items(sources, files)


def _saved_choice(vm, stored, is_set):
    key = vm.get('clip_key')
    if key is None and is_set:
        # 3.2 saved a plain enum index in the rig's original source ordering.
        original = _items(tuple(_sources(vm.rig)))
        if 0 <= stored < len(original):
            return original[stored][0]
    return key


def _get_choice(vm, stored, is_set):
    sources, files, _ = _catalog(vm)
    choices = _available_items(sources, files)
    key = _saved_choice(vm, stored, is_set)
    if key and PACK_VARIANT in key:
        base, _, fingerprint = key.partition(PACK_VARIANT)
        if base in files and files[base].fingerprint == fingerprint:
            key = base
    return next((i for i, item in enumerate(choices) if item[0] == key), 0)


def _set_choice(vm, value, stored, is_set):
    sources, files, _ = _catalog(vm)
    choices = _available_items(sources, files)
    if 0 <= value < len(choices):
        key = choices[value][0]
        if key in files and files[key].fingerprint and PACK_VARIANT not in key:
            key += PACK_VARIANT + files[key].fingerprint
        if key != _saved_choice(vm, stored, is_set):
            _reset_window(vm)
        vm['clip_key'] = key
    return value


def _fps(vm):
    render = vm.id_data.render
    return render.fps / render.fps_base


def _bounds(vm, key):
    sources, files, _ = _catalog(vm)
    if key in sources:
        return tuple(sources[key][1].action.frame_range)
    if key in files:
        return 0., files[key].duration * _fps(vm)
    return 0., 0.


def _window(bounds, start, end):
    lo, hi = bounds
    if hi <= lo:
        return lo, lo
    gap = min(MIN_WINDOW, hi - lo)
    start = max(lo, min(start, hi - gap))
    return start, min(hi, max(start + gap, end))


def _draft_window(vm, bounds):
    lo, hi = bounds
    return _window(bounds, vm.get('clip_source_in_value', lo), vm.get('clip_source_out_value', hi))


def _trim(vm, index):
    return _draft_window(vm, _bounds(vm, vm.clip))[index]


def _set_trim(vm, index, value):
    bounds = _bounds(vm, vm.clip)
    first, last = _draft_window(vm, bounds)
    if index == 0:
        vm['clip_source_in_value'] = max(bounds[0], min(value, last - MIN_WINDOW))
    else:
        vm['clip_source_out_value'] = min(bounds[1], max(value, first + MIN_WINDOW))


def _native_length(vm, window):
    start, end = window
    return max(1, round(end - start)) if end > start else max(1, round(2 * _fps(vm)))


def _length(vm):
    key = vm.clip
    if key == 'NONE':
        return 1
    bounds = _bounds(vm, key)
    return vm.get('clip_length') or _native_length(vm, _draft_window(vm, bounds))


def _duration(vm, value):
    vm['clip_length'] = value


def _reset_duration(vm):
    vm['clip_length'] = 0


def _reset_window(vm):
    for key in ('clip_source_in_value', 'clip_source_out_value', 'clip_length'):
        if key in vm:
            del vm[key]


def reset(vm):
    vm.property_unset('clip')
    if 'clip_key' in vm:
        del vm['clip_key']
    vm.clip_index = 0
    vm.clip_rows.clear()
    _reset_window(vm)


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
    key = _key(strip.action).split(PACK_VARIANT, 1)[0].removeprefix('csgo_')
    loop = key.startswith('idle') or key.endswith('_loop')
    repeat = frames / span if loop and frames > span else 1.0
    strip.repeat = min(1000., max(repeat, ceil(frames / (span * 1000.))))
    strip.scale = frames / (span * strip.repeat)
    strip.frame_end_raw = strip.frame_start + frames


def _set_window(strip, window):
    start, end = window
    strip.use_sync_length = False
    # Blender clamps each endpoint against the other. Write the outside edge first.
    strip.action_frame_start = min(start, strip.action_frame_start)
    strip.action_frame_end = end if end > start else start + 1
    strip.action_frame_start = start


def _content(strip):
    if strip.fcurves or strip.modifiers or strip.use_auto_blend:
        raise ValueError("Move strips with custom controls or modifiers in the NLA Editor")
    return (strip.action, strip.action_slot, strip.action_frame_start, strip.action_frame_end,
            strip.repeat, strip.scale, strip.use_reverse, strip.mute, strip.blend_type,
            strip.extrapolation, strip.use_sync_length, strip.blend_in, strip.blend_out)


def _apply(strip, state):
    (strip.action, strip.action_slot, first, last, repeat, scale, strip.use_reverse,
     strip.mute, strip.blend_type, strip.extrapolation, strip.use_sync_length, _, _) = state
    sync = strip.use_sync_length
    _set_window(strip, (first, last))
    strip.repeat, strip.scale = repeat, scale
    strip.use_sync_length = sync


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
    if not isfinite(start) or not isfinite(end) or start < -1048574 or end > 1048574:
        raise ValueError("Clip exceeds the Blender timeline")


def _collides(track, index, start, end, ripple):
    return ((index > 0 and start < track.strips[index-1].frame_end) or
            (not ripple and index+1 < len(track.strips) and end > track.strips[index+1].frame_start))


def _retime(vm, track, strip, start, frames, ripple, fades, window=None):
    end = start + frames
    _check_range(start, end)
    index = track.strips.find(strip.name)
    ranges = _ranges(track)
    delta = end - strip.frame_end
    if window is not None and strip.use_animated_time:
        raise ValueError("Edit animated strip time in the NLA Editor")
    if _collides(track, index, start, end, ripple):
        # A colliding placement is independent: don't shift its old neighbours.
        track, strip = _lift(vm, track, strip)
        index, ranges = 0, [(start, end)]
    elif ripple:
        ranges[index+1:] = [(a + delta, b + delta) for a, b in ranges[index+1:]]
        for a, b in ranges[index+1:]:
            _check_range(a, b)
    ranges[index] = (start, end)
    if window is not None:
        _set_window(strip, window)
    if window is not None or abs(frames - (strip.frame_end - strip.frame_start)) > .0001:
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


def _add(vm, ad, start, frames, fades, window):
    from . import cs2_maza
    library, files, _ = _catalog(vm)
    key = vm.clip
    if (key not in library and key not in files) or 'idle' not in library:
        raise ValueError("Select an available first-person clip")
    idle_track, idle = library['idle']
    if ad.action and ad.action != idle.action:
        raise ValueError("Stash the active rig action in the NLA before adding clips")
    _check_range(start, start + frames)
    if key in library:
        source = library[key][1]
        action, slot = source.action, source.action_slot
    else:
        action, slot = cs2_maza.action(vm.rig, key, files[key], _fps(vm))
    base = ad.nla_tracks.get(TRACK)
    track = None
    strip = None
    try:
        if fades is None and not base:
            base = ad.nla_tracks.new()
            base.name = TRACK
        track = _layer(ad) if fades is not None else base
        strip = track.strips.new(_title(key), floor(start), action)
        strip.action_slot = slot
        strip.name = _title(key)
        strip.extrapolation = 'NOTHING'
        _set_window(strip, _window(tuple(action.frame_range), *window))
        _size(strip, frames)
        _move(strip, start, start + frames)
        if fades is not None:
            _blend(strip, *fades)
    except Exception:
        if track and track != base:
            ad.nla_tracks.remove(track)
        elif strip:
            track.strips.remove(strip)
        if base and not base.strips and not _entries(vm):
            ad.nla_tracks.remove(base)
        if key not in library and not action.users:
            bpy.data.actions.remove(action)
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


def _editors(context, scene):
    windows = list(context.window_manager.windows)
    _timeline_windows.intersection_update(w.as_pointer() for w in windows)
    for window in windows:
        if window.scene == scene and window.as_pointer() in _timeline_windows and len(window.screen.areas) == 1:
            area = window.screen.areas[0]
            if area.type == 'NLA_EDITOR':
                yield window, area


def follow_instance(context, vm):
    """Only retarget windows created by Open Timeline, not the artist's workspace."""
    if not _timeline_windows or not vm.rig:
        return
    for window, area in _editors(context, vm.id_data):
        sheet = area.spaces.active.dopesheet
        if sheet.filter_collection != vm.collection:
            sheet.filter_collection = vm.collection
            area.tag_redraw()


def _show_nla(context, vm, track, strip):
    screen = context.screen
    window = context.window
    area = next((a for a in screen.areas if a.type == 'NLA_EDITOR'), None) if screen else None
    if not area:
        window, area = next(_editors(context, vm.id_data), (None, None))
    if not area:
        if not context.area or not bpy.ops.screen.area_dupli.poll():
            raise ValueError("Open the timeline from the Viewmodel panel")
        # A stock Timeline is only a few rows high. Duplicate the current
        # editor into a native window and leave the workspace layout intact.
        windows = list(context.window_manager.windows)
        bpy.ops.screen.area_dupli('INVOKE_DEFAULT')
        window = next((w for w in context.window_manager.windows if w not in windows), None)
        if not window:
            raise ValueError("Could not open the NLA Editor")
        area = window.screen.areas[0]
        area.type = 'NLA_EDITOR'
        _timeline_windows.add(window.as_pointer())
    sheet = area.spaces.active.dopesheet
    # Viewmodel control rigs are normally hidden in the viewport.
    sheet.show_hidden = True
    sheet.show_only_selected = False
    sheet.show_missing_nla = False
    sheet.filter_collection = getattr(vm, 'collection', None)
    sheet.use_filter_invert = False
    sheet.use_multi_word_filter = False
    sheet.filter_text = 'VM • '
    if strip:
        for _, item in _entries(vm):
            item.select = item == strip
        vm.rig.animation_data.nla_tracks.active = track
    region = next(r for r in area.regions if r.type == 'WINDOW')
    with context.temp_override(window=window, area=area, region=region):
        if bpy.ops.nla.view_all.poll():
            bpy.ops.nla.view_all()
    area.tag_redraw()


def _number(value):
    return f"{value:.2f}".rstrip('0').rstrip('.')


def _source_summary(layout, bounds, window):
    lo, hi = bounds
    if hi <= lo:
        layout.label(text=f"Source · pose at {_number(lo)}", icon='ACTION')
        return
    layout.label(text=f"Source · {_number(lo)}–{_number(hi)} ({_number(hi - lo)} fr)", icon='ACTION')
    if any(abs(a - b) >= .005 for a, b in zip(bounds, window)):
        layout.label(text=f"Selection · {_number(window[1] - window[0])} fr", icon='BLANK1')


def _picker_choices(self, context):
    return _choices(slots.active(context.scene), context)


class CS2VM_OT_choose_clip(bpy.types.Operator):
    """Search the compatible CS2 and local CS:GO source clips"""
    bl_idname = "cs2_vm.choose_clip"
    bl_label = "Choose Viewmodel Clip"
    bl_options = {'UNDO'}
    bl_property = 'choice'
    choice: EnumProperty(items=_picker_choices)

    def invoke(self, context, event):
        context.window_manager.invoke_search_popup(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        vm = slots.active(context.scene)
        if self.choice not in {key for key, _, _ in _choices(vm, context)} or self.choice == 'NONE':
            return {'CANCELLED'}
        vm.clip = self.choice
        return {'FINISHED'}


class CS2VM_OT_clip(bpy.types.Operator):
    bl_idname = "cs2_vm.clip"
    bl_label = "Edit Viewmodel Clip"
    bl_options = {'UNDO'}
    command: EnumProperty(items=[
        ('ADD', "Append", "Start at the playhead or the end of the last clip, whichever is later"),
        ('EDIT', "Timing", "Edit source In/Out, timeline start, length and fades"),
        ('JUMP', "Go to Clip", "Move the playhead to the first frame"),
        ('UP', "Move Earlier", "Swap with the previous clip"),
        ('DOWN', "Move Later", "Swap with the next clip"),
        ('REMOVE', "Remove Clip", "Close the gap on this track only and keep the original action"),
        ('AUTO', "Original Duration", "Restore the source duration or two seconds for a static pose"),
        ('INSERT', "Insert Clip", "Place above existing clips at the playhead or a chosen frame"),
        ('FULL_SOURCE', "Full Source", "Restore the selected source's original In and Out frames"),
        ('NLA', "Open Timeline", "Show the viewmodel and selected strip in Blender’s NLA Editor"),
        ('REFRESH', "Refresh List", "Update the list after adding or removing strips in the NLA Editor")])
    start: FloatProperty(name="Timeline Start", min=-1048574, max=1048574, precision=2)
    frames: FloatProperty(name="Timeline Length", min=1, max=100000, precision=2,
                          description="Duration in timeline frames, independent of source In and Out")
    source_in: FloatProperty(name="Source In", min=-1048574, max=1048574, precision=2,
                             description="First action frame to play")
    source_out: FloatProperty(name="Source Out", min=-1048574, max=1048574, precision=2,
                              description="Last action frame in the source range")
    match_source: BoolProperty(name="Match Source Length",
                               description="Use the selected source span to set the timeline length")
    blend_in: FloatProperty(name="Blend In", min=0, max=100000, default=4, precision=2,
                          description="Frames to fade in from the underlying animation; zero for a cut")
    blend_out: FloatProperty(name="Blend Out", min=0, max=100000, default=4, precision=2,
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
            self.source_in, self.source_out = _draft_window(vm, _bounds(vm, vm.clip))
            self.match_source = not vm.get('clip_length')
            return context.window_manager.invoke_props_dialog(self, title="Insert " + _label(vm.clip))
        if self.command == 'EDIT':
            strip = _selected(vm)
            if not strip or not strip.action:
                return {'CANCELLED'}
            self.start = strip.frame_start
            self.frames = strip.frame_end - strip.frame_start
            bounds = tuple(strip.action.frame_range)
            self.source_in, self.source_out = _window(bounds, strip.action_frame_start, strip.action_frame_end)
            self.blend_in, self.blend_out = strip.blend_in, strip.blend_out
            return context.window_manager.invoke_props_dialog(self, title=strip.name)
        return self.execute(context)

    def draw(self, context):
        layout = self.layout
        vm = slots.active(context.scene)
        strip = _selected(vm) if self.command == 'EDIT' else None
        bounds = tuple(strip.action.frame_range) if strip and strip.action else _bounds(vm, vm.clip)
        window = _window(bounds, self.source_in, self.source_out)
        source = layout.column(align=True)
        _source_summary(source, bounds, window)
        if bounds[1] > bounds[0]:
            controls = source.column(align=True)
            controls.enabled = not strip or not strip.use_animated_time
            controls.prop(self, "source_in")
            controls.prop(self, "source_out")
        layout.separator()
        timing = layout.column(align=True)
        timing.prop(self, "start")
        timing.prop(self, "match_source")
        duration = _native_length(vm, window) if self.match_source else self.frames
        if self.match_source:
            timing.label(text=f"Timeline Length · {_number(duration)} fr")
        else:
            timing.prop(self, "frames")
        timing.label(text=f"Timeline End · {_number(self.start + duration)}")
        fades = layout.column(align=True)
        fades.prop(self, "blend_in")
        fades.prop(self, "blend_out")
        if self.command == 'EDIT':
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
            _reset_duration(vm)
            return {'FINISHED'}
        if cmd == 'FULL_SOURCE':
            for key in ('clip_source_in_value', 'clip_source_out_value'):
                if key in vm:
                    del vm[key]
            return {'FINISHED'}
        if cmd == 'JUMP' and strip:
            frame = floor(strip.frame_start)
            scene.frame_set(frame, subframe=strip.frame_start - frame)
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
            if cmd == 'NLA':
                _show_nla(context, vm, track, strip)
                return {'FINISHED'}
            if cmd == 'ADD':
                bounds = _bounds(vm, vm.clip)
                selected = _add(vm, ad, _next(scene, entries), vm.clip_frames, None,
                                _draft_window(vm, bounds)).name
            elif cmd == 'INSERT':
                start = self.start if provided('start') else scene.frame_current
                bounds = _bounds(vm, vm.clip)
                first, last = _draft_window(vm, bounds)
                window = _window(bounds, self.source_in if provided('source_in') else first,
                                 self.source_out if provided('source_out') else last)
                frames = self.frames if provided('frames') else vm.get('clip_length', 0)
                if self.match_source or not frames:
                    frames = _native_length(vm, window)
                selected = _add(vm, ad, start, frames, (self.blend_in, self.blend_out), window).name
            elif not strip:
                return {'CANCELLED'}
            elif cmd == 'EDIT':
                start = self.start if provided('start') else strip.frame_start
                frames = self.frames if provided('frames') else strip.frame_end - strip.frame_start
                fades = (self.blend_in if provided('blend_in') else strip.blend_in,
                         self.blend_out if provided('blend_out') else strip.blend_out)
                bounds = tuple(strip.action.frame_range)
                previous = _window(bounds, strip.action_frame_start, strip.action_frame_end)
                window = _window(bounds, self.source_in if provided('source_in') else previous[0],
                                 self.source_out if provided('source_out') else previous[1])
                if self.match_source:
                    frames = _native_length(vm, window)
                changed = any(abs(a - b) > .0001 for a, b in zip(previous, window))
                _retime(vm, track, strip, start, frames, self.ripple, fades, window if changed else None)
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


def _update_rows():
    pending = tuple(_pending_rows.values())
    _pending_rows.clear()
    for scene, path in pending:
        try:
            vm = scene.path_resolve(path)
        except (ReferenceError, ValueError):
            continue
        entries = _entries(vm)
        _sync_rows(vm, entries)
        vm.clip_index = min(vm.clip_index, max(0, len(entries) - 1))
    for window in bpy.context.window_manager.windows:
        for area in window.screen.areas:
            if area.type == 'VIEW_3D':
                area.tag_redraw()


def _queue_row_update(vm):
    # Native NLA edits can create or remove a strip without calling our
    # operator. RNA writes are disallowed from Panel.draw and UIList.draw_item.
    scene, path = vm.id_data, vm.path_from_id()
    _pending_rows[scene.session_uid, path] = (scene, path)
    if not bpy.app.timers.is_registered(_update_rows):
        bpy.app.timers.register(_update_rows)


class CS2VM_UL_clips(bpy.types.UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        overlay = False
        if isinstance(item, CS2VMClipRow):
            track, item = _entries(active_data)[index]
            overlay = track.name != TRACK
        row = layout.row(align=True)
        label = item.name
        if item.action and item.action.name.startswith(PREFIX):
            label = _label(_key(item.action))
        row.label(text=label, icon='NLA' if overlay else 'BLANK1')
        bounds = row.row()
        bounds.alignment = 'RIGHT'
        bounds.label(text=f"{_number(item.frame_start)}–{_number(item.frame_end)}")


def _button(layout, cmd, icon, title="", enabled=True):
    row = layout.row(align=True)
    row.enabled = enabled
    row.operator("cs2_vm.clip", text=title, icon=icon).command = cmd


def draw(layout, context):
    from . import cs2_vm_fx as fx
    scene = context.scene
    vm = slots.active(scene)
    ad = vm.rig.animation_data if vm.rig else None
    if not ad:
        layout.label(text="No first-person clips", icon='INFO')
        return
    sources, _, status = _catalog(vm)
    entries = _entries(vm)
    key = vm.clip
    if sources and 'idle' in sources and key != 'NONE':
        layout.operator("cs2_vm.choose_clip", text=_label(key), icon='VIEWZOOM')
        if status:
            layout.label(text=status, icon='INFO')
        bounds = _bounds(vm, key)
        window = _draft_window(vm, bounds)
        source = layout.column(align=True)
        _source_summary(source, bounds, window)
        if bounds[1] > bounds[0]:
            source.prop(vm, 'clip_source_in')
            row = source.row(align=True)
            row.prop(vm, 'clip_source_out')
            _button(row, 'FULL_SOURCE', 'LOOP_BACK')
        row = layout.row(align=True)
        row.prop(vm, 'clip_frames')
        _button(row, 'AUTO', 'LOOP_BACK')
        if fx.available(vm) and fx.is_shoot(key):
            layout.prop(vm, 'auto_fx')
        _button(layout, 'ADD', 'ADD', f"Append at Frame {_next(scene, entries)}")
        _button(layout, 'INSERT', 'NLA', f"Insert at Frame {scene.frame_current}…")
    else:
        layout.label(text="No first-person clips", icon='INFO')
    if entries or sources:
        _button(layout, 'NLA', 'NLA', "Open Timeline")
    only_base = all(t.name == TRACK for t, _ in entries)
    if only_base and vm.clip_rows:
        _queue_row_update(vm)
    if entries:
        if only_base:
            data, prop = entries[0][0], 'strips'
        elif len(vm.clip_rows) == len(entries):
            data, prop = vm, 'clip_rows'
        else:
            _queue_row_update(vm)
            layout.label(text="Updating Timeline", icon='TIME')
            return
        layout.template_list("CS2VM_UL_clips", "", data, prop, vm, "clip_index", rows=3)
        i = vm.clip_index
        valid = i < len(entries)
        editable = valid and entries[i][1].action is not None
        row = layout.row(align=True)
        _button(row, 'JUMP', 'PLAY', enabled=valid)
        _button(row, 'EDIT', 'TIME', "Timing", editable)
        _button(row, 'UP', 'TRIA_UP', enabled=valid and i > 0)
        _button(row, 'DOWN', 'TRIA_DOWN', enabled=valid and i < len(entries) - 1)
        _button(row, 'REMOVE', 'X', enabled=valid)


def register(vm_type):
    bpy.utils.register_class(CS2VMClipRow)
    vm_type.__annotations__.update(
        clip=EnumProperty(name="Clip", items=_choices, get_transform=_get_choice, set_transform=_set_choice,
                          options=set()),
        clip_index=IntProperty(min=0, options=set()),
        clip_rows=CollectionProperty(type=CS2VMClipRow),
        clip_frames=IntProperty(name="Timeline Length", min=1, max=100000, get=_length, set=_duration,
                                options=set(), description="Duration in timeline frames"),
        clip_source_in=FloatProperty(name="Source In", min=-1048574, max=1048574, precision=2,
                                     get=lambda vm: _trim(vm, 0), set=lambda vm, value: _set_trim(vm, 0, value),
                                     options=set()),
        clip_source_out=FloatProperty(name="Source Out", min=-1048574, max=1048574, precision=2,
                                      get=lambda vm: _trim(vm, 1), set=lambda vm, value: _set_trim(vm, 1, value),
                                      options=set()))
    bpy.utils.register_class(CS2VM_OT_choose_clip)
    bpy.utils.register_class(CS2VM_OT_clip)
    bpy.utils.register_class(CS2VM_UL_clips)


def unregister():
    if bpy.app.timers.is_registered(_update_rows):
        bpy.app.timers.unregister(_update_rows)
    _pending_rows.clear()
    _timeline_windows.clear()
    bpy.utils.unregister_class(CS2VM_UL_clips)
    bpy.utils.unregister_class(CS2VM_OT_clip)
    bpy.utils.unregister_class(CS2VM_OT_choose_clip)
    bpy.utils.unregister_class(CS2VMClipRow)
