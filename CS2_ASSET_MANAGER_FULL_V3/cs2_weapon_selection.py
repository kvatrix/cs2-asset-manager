"""Resolve the world weapon and character independently of Blender selection order."""
import bpy

from . import cs2_vm_slots


def viewmodel(scene, obj):
    return any(vm.rig == obj for vm in cs2_vm_slots.instances(scene))


def _selection(context):
    selected = list(context.selected_objects)
    active = context.active_object
    if active and (active in selected or context.mode == 'POSE'):
        yield active
    yield from (o for o in selected if o != active)


def candidates(context, *, scene_fallback=False):
    from . import cs2_anim as anim
    weapons, agents = {}, {}
    active = context.active_object
    active_weapon = active_agent = None
    for obj in _selection(context):
        weapon = anim.weapon_root(obj)
        if weapon:
            if not viewmodel(context.scene, weapon):
                weapons[weapon.name] = weapon
                if obj == active:
                    active_weapon = weapon
            continue
        pair = anim.find_character(context, obj)
        if pair[1]:
            agents[pair[1].name] = pair
            if obj == active:
                active_agent = pair
    if active_weapon:
        weapons = {active_weapon.name: active_weapon}
    elif len(weapons) > 1:
        # A box selection can include both an agent's current gun and its replacement.
        free = {name: w for name, w in weapons.items() if not w.get(anim.WEAPON_KEY)}
        if free:
            weapons = free
    if active_agent:
        agents = {active_agent[1].name: active_agent}
    if not agents and len(weapons) == 1:
        weapon = next(iter(weapons.values()))
        if weapon.parent and weapon.get(anim.WEAPON_KEY):
            pair = anim.find_character(context, weapon.parent)
            if pair[1]:
                agents[pair[1].name] = pair
    if scene_fallback and (not agents or not weapons):
        need_agents, need_weapons = not agents, not weapons
        for obj in context.visible_objects:
            if need_weapons:
                w = anim.weapon_root(obj)
                if w and not w.get(anim.WEAPON_KEY) and not viewmodel(context.scene, w):
                    weapons[w.name] = w
            if need_agents and obj.type in {'ARMATURE', 'MESH'} and not anim.weapon_root(obj):
                pair = anim.find_character(context, obj)
                if pair[1]:
                    agents[pair[1].name] = pair
        if not weapons and len(agents) == 1:
            for w in anim.held_weapons(next(iter(agents.values()))[1]):
                weapons[w.name] = w
    return weapons, agents


def unique(options, name='', default=None):
    if name:
        return options.get(name, default)
    return next(iter(options.values())) if len(options) == 1 else default


def character(context):
    _, agents = candidates(context)
    return unique(agents, default=(None, None))


def select(context, obj, pose=False):
    if not obj or obj.name not in context.view_layer.objects or not obj.visible_get():
        return
    if context.mode == 'POSE' and obj == context.active_object:
        return
    if context.mode != 'OBJECT':
        bpy.ops.object.mode_set(mode='OBJECT')
    for old in context.selected_objects:
        old.select_set(False)
    obj.select_set(True)
    context.view_layer.objects.active = obj
    if pose and obj.type == 'ARMATURE':
        bpy.ops.object.mode_set(mode='POSE')


# Blender borrows the strings from dynamic enum callbacks.
_choices = {}


def _items(context, kind):
    if not context:
        return []
    choices = candidates(context, scene_fallback=True)[kind]
    rows = []
    for name in sorted(choices):
        obj = context.scene.objects.get(name)
        if obj:
            label = name.split('/')[-1].replace('.vmdl_c', '')
            rows.append((name, label, name, obj.session_uid))
    _choices[kind] = rows
    return rows


def weapon_items(self, context):
    return _items(context, 0)


def agent_items(self, context):
    return _items(context, 1)
