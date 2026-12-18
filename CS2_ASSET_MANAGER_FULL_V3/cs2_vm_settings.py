"""Value-only Viewmodel clipboard. No references to scene data survive a copy."""
import bpy
from bpy.props import BoolProperty

from . import cs2_skins as skins, cs2_vm_slots as slots, cs2_viewmodel as view, game_assets


_clipboard = {}


class CS2VM_OT_copy_settings(bpy.types.Operator):
    """Copy the current values, including glove and skin wear, for another Viewmodel"""
    bl_idname = "cs2_vm.copy_settings"
    bl_label = "Copy Settings"

    @classmethod
    def poll(cls, context):
        vm = slots.active(context.scene)
        return bool(vm.root and vm.rig and vm.offset)

    def execute(self, context):
        vm = slots.active(context.scene)
        hands = view._hands(vm)
        data = dict(
            unlocked=vm.unlocked,
            placement={k: vm.root[k] for k, *_ in view.PLACEMENT},
            rotation=tuple(vm.offset.delta_rotation_euler),
            motion={k: getattr(vm, k) for k in ('enabled', *view.motion.PARAMS)},
            visibility={k: vm.root.get(k, False) for k in ('Hide Left', 'Hide Right')},
            hand_lock=bool(vm.root.get('Keep Same Hand')),
            sleeves=vm.sleeves,
            skin=(skins.skin_of(vm.rig), vm.rig.cs2_skin_wear, vm.rig.cs2_skin_seed),
        )
        data['placement']['Left Hand'] = vm.root['Left Hand']
        if hands:
            data['gloves'] = (view._glove_id(hands), hands.cs2_vm_glove_skin,
                              hands.cs2_vm_glove_wear, hands.cs2_vm_glove_seed)
        _clipboard.clear()
        _clipboard.update(data)
        self.report({'INFO'}, "Viewmodel settings copied")
        return {'FINISHED'}


def _hands(context, vm, old, settings):
    family, finish, wear, seed = settings
    if not old:
        raise ValueError("Missing hand mesh")
    if view._glove_id(old) != family:
        view.replace_gloves(context, vm, old, family, finish)
        old = view._hands(vm)
    elif old.cs2_vm_glove_skin != finish or (finish and not view.gloves._finish_slots(old)):
        view.gloves.apply(old, family, finish)
    vm.gloves, vm.glove_finish = family, finish
    old.cs2_vm_glove_wear, old.cs2_vm_glove_seed = wear, seed


def _skin(rig, settings):
    kit, wear, seed = settings
    if kit:
        entry = skins.catalog()['weapons'].get(skins.weapon_class(rig))
        if not entry or kit not in entry['kits']:
            raise ValueError("Incompatible model")
        if kit != skins.skin_of(rig):
            skins.apply_skin(rig, kit)
    elif skins.skin_of(rig):
        skins.remove_skin(rig)
    rig.cs2_skin_wear, rig.cs2_skin_seed = wear, seed


class CS2VM_OT_paste_settings(bpy.types.Operator):
    """Apply selected settings to this Viewmodel, keeping its camera, model and timeline"""
    bl_idname = "cs2_vm.paste_settings"
    bl_label = "Paste Settings"
    bl_options = {'UNDO'}

    placement: BoolProperty(name="Placement, FOV & Mirror", default=True, options={'SKIP_SAVE'})
    motion: BoolProperty(name="Motion", default=True, options={'SKIP_SAVE'})
    hands: BoolProperty(name="Gloves & Hand Visibility", default=True, options={'SKIP_SAVE'})
    sleeves: BoolProperty(name="Sleeves", default=True, options={'SKIP_SAVE'})
    skin: BoolProperty(name="Skin, Wear & Seed", default=True, options={'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        if not _clipboard:
            cls.poll_message_set("Copy settings from a Viewmodel first")
            return False
        vm = slots.active(context.scene)
        return bool(vm.root and vm.rig and vm.offset and context.mode == 'OBJECT')

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self, confirm_text="Paste")

    def draw(self, context):
        self.layout.prop(self, 'placement')
        if slots.active(context.scene).baked:
            self.layout.label(text="Motion is baked", icon='ACTION')
        else:
            self.layout.prop(self, 'motion')
        for key in ('hands', 'sleeves', 'skin'):
            self.layout.prop(self, key)

    @game_assets.deferred
    def execute(self, context):
        vm = slots.active(context.scene)
        data = _clipboard
        if not any((self.placement, self.motion and not vm.baked, self.hands, self.sleeves, self.skin)):
            self.report({'WARNING'}, "Select settings to paste")
            return {'CANCELLED'}
        mesh = view._hands(vm)
        gloves = data.get('gloves') if self.hands else None
        sleeves = data['sleeves']
        change = self.sleeves and sleeves != vm.sleeves
        # A cold Game import may yield and re-enter execute. Resolve all assets
        # before mutating anything so Esc always leaves the destination intact.
        skipped = []
        if gloves and mesh and view._glove_id(mesh) != gloves[0]:
            try:
                view._hands_path(gloves[0], None if gloves[0] == 'bare_arms' else view._rig_source(vm))
            except (OSError, ValueError, RuntimeError) as exc:
                skipped.append(f"Gloves: {exc}")
                gloves = None
        if change:
            try:
                view.refresh_sleeves(force=False)
                path = view._sleeve_path(sleeves, 'GAME' if vm.rig.get('cs2_game_item') else 'LOCAL')
            except (OSError, ValueError, RuntimeError) as exc:
                skipped.append(f"Sleeves: {exc}")
                change = False
        # A partial paste may need to unlock the target, but must never
        # clamp the group the artist excluded.
        paste_motion = self.motion and not vm.baked
        if self.placement and paste_motion:
            vm.unlocked = data['unlocked']
        elif data['unlocked'] and (self.placement or paste_motion):
            vm.unlocked = True
        if self.placement:
            vm.offset.delta_rotation_euler = data['rotation']
            for name, value in data['placement'].items():
                vm.root[name] = value
        if paste_motion:
            for name, value in data['motion'].items():
                setattr(vm, name, value)
        if self.hands:
            view._hand_lock(vm, data['hand_lock'])
            for name, value in data['visibility'].items():
                vm.root[name] = value
        vm.root.update_tag()
        if gloves:
            try:
                _hands(context, vm, mesh, gloves)
            except (OSError, ValueError, RuntimeError) as exc:
                skipped.append(f"Gloves: {exc}")
        if change:
            try:
                view._replace_sleeves(context, vm, path, sleeves)
                vm.sleeves = sleeves
            except (OSError, ValueError, RuntimeError) as exc:
                skipped.append(f"Sleeves: {exc}")
        if self.skin:
            try:
                _skin(vm.rig, data['skin'])
            except (OSError, ValueError, RuntimeError) as exc:
                skipped.append(f"Skin: {exc}")
        context.view_layer.update()
        if skipped:
            self.report({'WARNING'}, "Skipped: " + "; ".join(skipped))
        else:
            self.report({'INFO'}, "Viewmodel settings pasted")
        return {'FINISHED'}


def register():
    bpy.utils.register_class(CS2VM_OT_copy_settings)
    bpy.utils.register_class(CS2VM_OT_paste_settings)


def unregister():
    bpy.utils.unregister_class(CS2VM_OT_paste_settings)
    bpy.utils.unregister_class(CS2VM_OT_copy_settings)
    _clipboard.clear()
