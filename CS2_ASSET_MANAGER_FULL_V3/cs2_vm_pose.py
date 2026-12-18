"""Editable hands over a Viewmodel's animation, using native Blender constraints."""

import re

import bpy
from bpy.props import EnumProperty, StringProperty

from . import cs2_vm_slots as slots


_OWNER = 'cs2_vm_pose_rig'
_PIN = 'cs2_vm_pose_pin'
_SOURCE = 'cs2_vm_pose_source'
_WEAPON_CTL = 'cs2_vm_pose_weapon'
_WEAPON_CON = 'VM • Weapon Offset'
_FOLLOW = 'VM • Hand Pose'
_SIDES = {'L': "Left", 'R': "Right"}
_FINGER = re.compile(r'finger_(thumb|index|middle|ring|pinky)_(\d+|meta)_([lr])', re.I)
_MIN_SPAN = .00001
_SPACES = (
    ('FREE', "Free", "Move independently of the weapon, in Viewmodel space"),
    ('WEAPON', "Weapon", "Follow a bone on this Viewmodel's weapon"),
    ('OBJECT', "Object", "Follow an independent scene object in world space"),
)


def _wrist(side):
    return f'Wrist.{side}'


def _key(side):
    return f'{_SIDES[side]} Attachment'


def _pin_key(side):
    return f'{_PIN}_{side}'


def _mechanism(name, side):
    return f'MCH {name}.{side}'


def rig_for(vm):
    """Return only the controls belonging to the current source rig."""
    rig = vm.root.get(_OWNER) if vm.root else None
    return rig if rig and rig.type == 'ARMATURE' and rig.parent == vm.rig else None


def _limbs(vm, controls):
    for part in vm.parts:
        obj = part.object
        if obj and obj.type == 'ARMATURE' and obj not in (vm.rig, controls):
            yield obj


def refresh(vm):
    """Connect new glove/sleeve followers after their entries in vm.parts change."""
    rig = rig_for(vm)
    if not rig:
        return
    outputs = {b[_SOURCE]: b.name for b in rig.data.bones if _SOURCE in b}
    for arm in _limbs(vm, rig):
        for bone in arm.pose.bones:
            for i, original in enumerate(bone.constraints):
                if (original.type not in {'COPY_TRANSFORMS', 'COPY_ROTATION'}
                        or original.target != vm.rig or original.subtarget not in outputs
                        or original.owner_space != 'POSE' or original.target_space != 'POSE'):
                    continue
                own = next((c for c in bone.constraints if c.name.startswith(_FOLLOW)
                            and c.type == original.type and c.target == rig), None)
                if not own:
                    own = bone.constraints.new(original.type)
                    own.name = _FOLLOW
                    bone.constraints.move(len(bone.constraints) - 1, i + 1)
                own.target, own.subtarget = rig, outputs[original.subtarget]
                own.owner_space = own.target_space = 'POSE'
                break


def clear(vm):
    """Remove this slot's controls and overrides before tearing down its parts."""
    rig = vm.root.get(_OWNER) if vm.root else None
    if not rig:
        return
    for arm in _limbs(vm, rig):
        for bone in arm.pose.bones:
            for con in list(bone.constraints):
                if con.type in {'COPY_TRANSFORMS', 'COPY_ROTATION'} and con.target == rig:
                    if con.name.startswith(_FOLLOW):
                        bone.constraints.remove(con)
    weapon = rig.get(_WEAPON_CTL)
    if weapon and rig.parent:
        for bone in rig.parent.pose.bones:
            for con in list(bone.constraints):
                if con.type == 'COPY_TRANSFORMS' and con.target == weapon and con.name.startswith(_WEAPON_CON):
                    bone.constraints.remove(con)
    owned = {rig, weapon, *(rig.get(_pin_key(side)) for side in _SIDES)}
    owned.discard(None)
    for i in reversed(range(len(vm.parts))):
        if vm.parts[i].object in owned:
            vm.parts.remove(i)
    del vm.root[_OWNER]
    data = rig.data
    bpy.data.batch_remove(ids=owned)
    if data and not data.users:
        bpy.data.armatures.remove(data)


def _duplicate(bones, source, name, length, parent=None):
    bone = bones.new(name)
    bone.tail.y = length
    bone.matrix = source.matrix_local
    bone.parent = parent
    bone.use_deform = False
    return bone


def _side_spec(source, side):
    bones = {b.name.lower(): b for b in source.data.bones}
    hand = bones.get(f'hand_{side.lower()}')
    lower = bones.get(f'arm_lower_{side.lower()}')
    if not hand or not lower:
        raise ValueError(f"{_SIDES[side]} hand bones are missing")
    fingers = {}
    for bone in source.data.bones:
        match = _FINGER.fullmatch(bone.name)
        if match and match[3].upper() == side:
            segment = "Base" if match[2].lower() == 'meta' else str(int(match[2]) + 1)
            fingers[bone.name] = f'{match[1].title()} {segment}.{side}'
    if not fingers:
        raise ValueError(f"{_SIDES[side]} finger bones are missing")
    twists = [b for b in lower.children if b.name.lower().startswith(lower.name.lower() + '_twist')]
    return hand, lower, fingers, twists


def _forearm_vector(vm, hand, lower, posed):
    vector = hand.head_local - lower.head_local
    if vector.length >= _MIN_SPAN:
        return vector

    # Legacy knives store coincident arm and finger joints in the bind pose.
    # Recover the track direction in the forearm's rest basis; the driven
    # bones still use the original bind matrices and animate as before.
    elbow = posed[lower.name]
    forearm_basis = lower.matrix_local.to_3x3()
    vector = forearm_basis @ (elbow.matrix.to_3x3().inverted_safe() @ (posed[hand.name].head - elbow.head))
    if vector.length >= _MIN_SPAN:
        return vector

    # A source shown in Rest Position has no usable evaluated span either.
    # Its glove follower still has separated joints in the local bind pose.
    for arm in _limbs(vm, None):
        bones = {bone.name.lower(): bone for bone in arm.data.bones}
        wrist, elbow = bones.get(hand.name.lower()), bones.get(lower.name.lower())
        if wrist and elbow:
            local = elbow.matrix_local.to_3x3().inverted_safe() @ (wrist.head_local - elbow.head_local)
            vector = forearm_basis @ local
            if vector.length >= _MIN_SPAN:
                return vector
    raise ValueError(f"No usable forearm reference for {hand.name}")


def _edit_side(bones, source, side, spec, forearm):
    hand, lower, fingers, twists = spec
    size = max(forearm.length * .25, .001)
    for role in ('Wrist Source', 'Wrist Space'):
        _duplicate(bones, hand, _mechanism(role, side), size)
    wrist = _duplicate(bones, hand, _wrist(side), size, bones[_mechanism('Wrist Space', side)])

    for source_name, name in fingers.items():
        src = source.data.bones[source_name]
        child = next((b for b in src.children if b.name in fingers), None)
        neighbour = child or src.parent
        length = (src.head_local - neighbour.head_local).length if neighbour else 0
        _duplicate(bones, src, name, max(length, size * .2))
    for source_name, name in fingers.items():
        parent = source.data.bones[source_name].parent
        bones[name].parent = bones.get(fingers.get(parent.name, '')) if parent else None
        if bones[name].parent is None:
            bones[name].parent = wrist

    raw = _duplicate(bones, lower, _mechanism('Forearm Source', side), size)
    for role in ('Forearm Reference', 'Forearm Aim'):
        track = bones.new(_mechanism(role, side))
        track.head, track.tail = lower.head_local, lower.head_local + forearm
        track.parent = raw
        track.use_deform = False
    reference = bones[_mechanism('Forearm Reference', side)]
    aim = bones[_mechanism('Forearm Aim', side)]
    _duplicate(bones, lower, _mechanism('Forearm Offset', side), size, reference)
    output = _duplicate(bones, lower, lower.name, size, aim)
    for twist in twists:
        _duplicate(bones, twist, twist.name, size, output)


def _copy(bone, obj, name='', space='POSE', mix='REPLACE'):
    con = bone.constraints.new('COPY_TRANSFORMS')
    con.target, con.subtarget = obj, name
    con.owner_space = con.target_space = space
    con.mix_mode = mix
    return con


def _attachment_driver(rig, con, side):
    con.name = "Attachment"
    prop = _key(side)
    rig[prop] = 0.0
    rig.id_properties_ui(prop).update(min=0., max=1., default=0.,
                                     description="Blend from the CS2 animation to the bound space")
    driver = con.driver_add("influence").driver
    variable = driver.variables.new()
    variable.name = 'weight'
    variable.targets[0].id = rig
    variable.targets[0].data_path = f'["{prop}"]'
    driver.expression = 'weight'


def _guard_stretch(rig, con, elbow, wrist):
    # A collapsed source pose would make the reference frame singular.
    # Bypass both stretches until the two animated joints separate again.
    driver = con.driver_add("influence").driver
    variable = driver.variables.new()
    variable.name = 'span'
    variable.type = 'LOC_DIFF'
    for target, bone in zip(variable.targets, (elbow, wrist)):
        target.id = rig
        target.bone_target = bone.name
    driver.expression = 'span >= 0.00001'


def _wire_side(rig, pin, source, side, spec):
    bones = rig.pose.bones
    hand, lower, fingers, twists = spec
    raw_wrist = bones[_mechanism('Wrist Source', side)]
    _copy(raw_wrist, source, hand.name)
    space = bones[_mechanism('Wrist Space', side)]
    _copy(space, rig, raw_wrist.name)
    _attachment_driver(rig, _copy(space, pin, space='WORLD'), side)
    wrist = bones[_wrist(side)]
    wrist.bone[_SOURCE] = hand.name
    wrist.rotation_mode = 'XYZ'
    wrist.lock_scale = (True,) * 3

    for source_name, name in fingers.items():
        joint = bones[name]
        joint.bone[_SOURCE] = source_name
        joint.rotation_mode = 'XYZ'
        joint.lock_location = joint.lock_scale = (True,) * 3
        _copy(joint, source, source_name, 'LOCAL', 'BEFORE_FULL')

    raw = bones[_mechanism('Forearm Source', side)]
    _copy(raw, source, lower.name)
    collapsed_bind = (hand.head_local - lower.head_local).length < _MIN_SPAN
    for role, target in (('Forearm Reference', raw_wrist), ('Forearm Aim', wrist)):
        track = bones[_mechanism(role, side)]
        con = track.constraints.new('STRETCH_TO')
        con.target, con.subtarget = rig, target.name
        con.owner_space = con.target_space = 'POSE'
        con.rest_length = track.bone.length
        con.volume = 'NO_VOLUME'
        con.keep_axis = 'SWING_Y'
        if collapsed_bind:
            _guard_stretch(rig, con, raw, raw_wrist)

    # Express the source joint in the animated forearm frame, then carry
    # that offset into the frame aimed at the edited wrist. When both
    # targets coincide the two frames cancel, including the imported roll.
    offset = bones[_mechanism('Forearm Offset', side)]
    _copy(offset, source, lower.name)
    output = bones[lower.name]
    output.bone[_SOURCE] = lower.name
    _copy(output, rig, offset.name, 'LOCAL')
    for twist in twists:
        joint = bones[twist.name]
        joint.bone[_SOURCE] = twist.name
        _copy(joint, source, twist.name, 'LOCAL')


def _restore_selection(context, active, selected):
    for obj in context.selected_objects:
        obj.select_set(False)
    for obj in selected:
        obj.select_set(True)
    context.view_layer.objects.active = active


def _weapon_bone(source):
    names = {b.name.lower(): b.name for b in source.data.bones}
    return next((names[k] for k in ('weapon_offset', 'weapon_hand_r', 'weapon_hand_l') if k in names), '')


def _weapon_control(context, vm, rig, owned):
    source = vm.rig
    name = _weapon_bone(source)
    if not name or not vm.offset:
        return None
    bone = source.pose.bones[name]
    context.view_layer.update()
    depsgraph = context.evaluated_depsgraph_get()
    active = source.evaluated_get(depsgraph)
    pivot = active.matrix_world @ active.pose.bones[name].matrix
    parent = vm.offset.evaluated_get(depsgraph).matrix_world
    obj = bpy.data.objects.new(_WEAPON_CON, None)
    owned.append(obj)
    rig[_WEAPON_CTL] = obj
    vm.collection.objects.link(obj)
    obj.parent = vm.offset
    # Local channels start at zero; the parent inverse places the handle at
    # the current weapon pivot without introducing a dependency on that bone.
    obj.matrix_parent_inverse = parent.inverted_safe() @ pivot
    obj.empty_display_type = 'ARROWS'
    obj.empty_display_size = rig.data.bones[_wrist('R')].length
    obj.show_in_front = True
    obj.lock_scale = (True,) * 3
    con = _copy(bone, obj, space='LOCAL', mix='AFTER_FULL')
    con.name = _WEAPON_CON


def build(context, vm):
    """Create one independent pose rig. The CS2 animation data is read-only."""
    rig = rig_for(vm)
    if rig:
        return rig
    if context.mode != 'OBJECT' or not (vm.root and vm.rig and vm.collection):
        raise ValueError("Switch to Object Mode and import a Viewmodel")
    source = vm.rig
    specs = {side: _side_spec(source, side) for side in _SIDES}
    posed = source.evaluated_get(context.evaluated_depsgraph_get()).pose.bones
    forearms = {side: _forearm_vector(vm, hand, lower, posed)
                for side, (hand, lower, _, _) in specs.items()}
    active, selected = context.view_layer.objects.active, list(context.selected_objects)
    data = bpy.data.armatures.new("VM • Hand Pose")
    rig = bpy.data.objects.new(data.name, data)
    data.display_type = 'STICK'
    rig.show_in_front = True
    owned = [rig]
    try:
        vm.collection.objects.link(rig)
        rig.parent = source
        _restore_selection(context, rig, [rig])
        bpy.ops.object.mode_set(mode='EDIT')
        try:
            for side, spec in specs.items():
                _edit_side(data.edit_bones, source, side, spec, forearms[side])
        finally:
            bpy.ops.object.mode_set(mode='OBJECT')
        for side, title in _SIDES.items():
            pin = bpy.data.objects.new(f'VM • {title} Hand Attachment', None)
            owned.append(pin)
            vm.collection.objects.link(pin)
            pin.hide_set(True)
            pin.hide_render = True
            pin[_PIN] = True
            rig[_pin_key(side)] = pin
            _wire_side(rig, pin, source, side, specs[side])
        for side, title in _SIDES.items():
            group = data.collections.new(f'{title} Hand')
            for name in (_wrist(side), *specs[side][2].values()):
                group.assign(data.bones[name])
                data.bones[name].color.palette = 'THEME04'
        for bone in data.bones:
            if bone.name.startswith('MCH ') or bone.name.lower().startswith('arm_'):
                bone.hide = True
        vm.root[_OWNER] = rig
        _weapon_control(context, vm, rig, owned)
        for obj in owned:
            vm.parts.add().object = obj
        refresh(vm)
    except Exception:
        if vm.root.get(_OWNER) == rig:
            clear(vm)
        else:
            bpy.data.batch_remove(ids=owned)
            if not data.users:
                bpy.data.armatures.remove(data)
        raise
    finally:
        _restore_selection(context, active, selected)
    return rig


def bind(context, vm, side, space, target=None, bone=''):
    """Bind the chosen side at the current frame while keeping its current pose."""
    rig = rig_for(vm)
    if not rig:
        raise ValueError("Build the hand pose rig first")
    if space == 'WEAPON':
        target = vm.rig
        bone = bone or _weapon_bone(target)
        if bone not in target.pose.bones:
            raise ValueError("Choose a weapon bone")
    elif space == 'FREE':
        target, bone = vm.rig, ''
    elif space == 'OBJECT':
        bone = ''
        if not target or target.name not in context.scene.objects:
            raise ValueError("Choose an object in this scene")
        owned = {part.object for part in vm.parts if part.object}
        if (target in owned or any(target in obj.children_recursive for obj in owned)
                or target.get(_PIN) or (target.type == 'ARMATURE' and _wrist('L') in target.pose.bones)):
            raise ValueError("Choose an independent object outside the Viewmodel")
    else:
        raise ValueError("Unknown hand attachment space")
    pin = rig.get(_pin_key(side))
    if not pin:
        raise ValueError("Attachment missing. Rebuild the hand pose rig")
    context.view_layer.update()
    depsgraph = context.evaluated_depsgraph_get()
    evaluated = rig.evaluated_get(depsgraph)
    anchor = evaluated.matrix_world @ evaluated.pose.bones[_mechanism('Wrist Space', side)].matrix
    evaluated_target = target.evaluated_get(depsgraph)
    target_matrix = evaluated_target.matrix_world
    if bone:
        target_matrix = target_matrix @ evaluated_target.pose.bones[bone].matrix
    try:
        inverse = target_matrix.inverted()
    except ValueError:
        raise ValueError("The attachment target has a zero scale") from None
    con = pin.constraints.get("Hand Attachment") or pin.constraints.new('CHILD_OF')
    con.name = "Hand Attachment"
    con.target, con.subtarget = target, bone
    con.inverse_matrix = inverse @ anchor
    con.set_inverse_pending = False
    pin[_PIN] = space
    rig[_key(side)] = 1.0
    rig.update_tag()
    context.view_layer.update()


def _select(context, rig):
    if rig.name not in context.view_layer.objects:
        raise ValueError("Show the Viewmodel collection before editing its controls")
    if context.mode == 'POSE' and context.active_object == rig:
        return
    if context.mode != 'OBJECT':
        raise ValueError("Switch to Object Mode before selecting another rig")
    rig.hide_set(False)
    _restore_selection(context, rig, [rig])
    bpy.ops.object.mode_set(mode='POSE')


class CS2VM_OT_hand_pose(bpy.types.Operator):
    bl_idname = "cs2_vm.hand_pose"
    bl_label = "Hand Pose Rig"
    bl_options = {'UNDO'}

    command: EnumProperty(items=(
        ('BUILD', "Build", ""), ('SELECT', "Select Controls", ""),
        ('WEAPON', "Select Weapon Offset", ""), ('REMOVE', "Remove", ""),
    ))

    @classmethod
    def description(cls, context, properties):
        return {
            'BUILD': "Build keyframeable wrist and finger controls over the CS2 animation",
            'SELECT': "Select the hand controls in Pose Mode",
            'WEAPON': "Select the keyframeable offset at the weapon's setup position",
            'REMOVE': "Remove the pose controls and return the hands to the CS2 animation",
        }[properties.command]

    def invoke(self, context, event):
        if self.command == 'REMOVE':
            return context.window_manager.invoke_confirm(self, event)
        return self.execute(context)

    def execute(self, context):
        vm = slots.active(context.scene)
        try:
            rig = rig_for(vm)
            if self.command == 'BUILD':
                _select(context, build(context, vm))
            elif self.command == 'SELECT' and rig:
                _select(context, rig)
            elif self.command == 'WEAPON' and rig and rig.get(_WEAPON_CTL):
                weapon = rig[_WEAPON_CTL]
                if weapon.name not in context.view_layer.objects:
                    raise ValueError("Show the Viewmodel collection before editing its controls")
                if context.mode == 'POSE' and context.active_object == rig:
                    bpy.ops.object.mode_set(mode='OBJECT')
                if context.mode != 'OBJECT':
                    raise ValueError("Switch to Object Mode before selecting the weapon offset")
                weapon.hide_set(False)
                _restore_selection(context, weapon, [weapon])
            elif self.command == 'REMOVE' and rig:
                if context.mode == 'POSE' and context.active_object == rig:
                    bpy.ops.object.mode_set(mode='OBJECT')
                if context.mode != 'OBJECT':
                    raise ValueError("Switch to Object Mode before removing the controls")
                clear(vm)
        except (ValueError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class CS2VM_OT_hand_attachment(bpy.types.Operator):
    """Bind this wrist without changing its current position or any CS2 clip"""
    bl_idname = "cs2_vm.hand_attachment"
    bl_label = "Bind Hand"
    bl_options = {'UNDO'}

    side: EnumProperty(items=[(side, title, "") for side, title in _SIDES.items()])
    space: EnumProperty(name="Space", items=_SPACES)
    target: StringProperty(name="Object")
    bone: StringProperty(name="Bone")

    def invoke(self, context, event):
        vm = slots.active(context.scene)
        rig = rig_for(vm)
        if not rig:
            return {'CANCELLED'}
        pin = rig.get(_pin_key(self.side))
        if not pin:
            self.report({'ERROR'}, "Attachment missing. Rebuild the hand pose rig")
            return {'CANCELLED'}
        con = pin.constraints.get("Hand Attachment")
        self.space = pin[_PIN] if con else 'WEAPON'
        self.target = con.target.name if con and con.target and self.space == 'OBJECT' else ''
        self.bone = con.subtarget if con and self.space == 'WEAPON' else _weapon_bone(vm.rig)
        return context.window_manager.invoke_props_dialog(self, title=f'Bind {_SIDES[self.side]} Hand')

    def draw(self, context):
        self.layout.prop(self, "space", expand=True)
        if self.space == 'OBJECT':
            self.layout.prop_search(self, "target", context.scene, "objects")
        elif self.space == 'WEAPON':
            vm = slots.active(context.scene)
            if vm.rig:
                self.layout.prop_search(self, "bone", vm.rig.data, "bones")

    def execute(self, context):
        try:
            bind(context, slots.active(context.scene), self.side, self.space,
                 context.scene.objects.get(self.target), self.bone)
        except (ValueError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


def _button(layout, command, text, icon):
    layout.operator("cs2_vm.hand_pose", text=text, icon=icon).command = command


def draw(layout, context, vm):
    if not vm.rig:
        return
    header, body = layout.panel("cs2_vm_hand_pose", default_closed=True)
    header.label(text="Hand Pose")
    if not body:
        return
    rig = rig_for(vm)
    if not rig:
        row = body.row()
        row.enabled = context.mode == 'OBJECT'
        _button(row, 'BUILD', "Build Pose Rig", 'ARMATURE_DATA')
        return
    actions = body.row(align=True)
    _button(actions, 'SELECT', "Select Controls", 'POSE_HLT')
    _button(actions, 'REMOVE', "Remove Pose Rig", 'TRASH')
    weapon = rig.get(_WEAPON_CTL)
    if weapon:
        header, settings = body.panel("cs2_vm_weapon_pose", default_closed=True)
        header.label(text="Weapon Offset")
        if settings:
            _button(settings, 'WEAPON', "Select Weapon Offset", 'OBJECT_DATA')
            settings.prop(weapon, "location", text="Location")
            settings.prop(weapon, "rotation_euler", text="Rotation")
    for side, title in _SIDES.items():
        header, hand = body.panel(f"cs2_vm_hand_pose_{side}", default_closed=True)
        header.label(text=title + " Hand")
        if not hand:
            continue
        pin = rig.get(_pin_key(side))
        con = pin.constraints.get("Hand Attachment") if pin else None
        if not pin or (con and not con.target):
            hand.label(text="Attachment target missing", icon='ERROR')
        mode = next((title for mode, title, _ in _SPACES if pin and pin.get(_PIN) == mode), "Animation")
        hand.operator("cs2_vm.hand_attachment", text=f"Bind: {mode}", icon='CONSTRAINT').side = side
        row = hand.row()
        row.enabled = bool(con and con.target)
        row.prop(rig, f'["{_key(side)}"]', text="Attachment", slider=True)
        collection = rig.data.collections.get(title + " Hand")
        if collection:
            hand.prop(collection, "is_visible", text="Viewport Controls")
        wrist = rig.pose.bones[_wrist(side)]
        hand.prop(wrist, "location", text="Wrist Location")
        hand.prop(wrist, "rotation_euler", text="Wrist Rotation")
        joint = context.active_pose_bone if context.active_object == rig else None
        if joint and joint != wrist and joint.name.endswith('.' + side) and _SOURCE in joint.bone:
            hand.prop(joint, "rotation_euler", text=joint.name)


_CLASSES = (CS2VM_OT_hand_pose, CS2VM_OT_hand_attachment)


def register():
    for cls in _CLASSES:
        bpy.utils.register_class(cls)


def unregister():
    for cls in reversed(_CLASSES):
        bpy.utils.unregister_class(cls)
