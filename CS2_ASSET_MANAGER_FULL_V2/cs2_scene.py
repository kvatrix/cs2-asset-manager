"""Scene light presets of the add-on.

Preview Scene: the user's thumbnail setup (its 111.blend, records
17.10): the light comes from a Sky Texture world with its sun disc, a big holdout plane under
the character bounces it, EEVEE with soft shadows and fast GI, AgX, transparent film.

Game Light: the lighting of a CS2 map read from the game files. The map's light_environment
gives the sun (colour, brightness, angles, disc size) and the sky light; its master
post_processing_volume points at a .vpost with the tonemapper (on the maps checked it is
linear up to a white point: Hable curve with no shoulder and a tiny linear part), bloom and a
colour-correction LUT (identity on Dust2 and Mirage). In Blender: a sun lamp, a sky / ground
bounce world, the 'Standard' view transform with exposure -log2(white point) and optionally
the bloom in the compositor."""
import math
import os

import bpy
from mathutils import Vector

from . import cs2_anim as anim
from . import cs2_gamedata as gd

PREVIEW_WORLD = "CS2 Preview Sky"
GAME_WORLD = "CS2 Game Ambient"
FLOOR = "CS2 Bounce Floor"
SUN = "CS2 Sun"
PREVIEW_SKY = {
    "sky_type": 'MULTIPLE_SCATTERING', "sun_disc": True, "sun_size": math.radians(60.045), "sun_intensity": 1.0,
    "sun_elevation": math.radians(54.1), "sun_rotation": math.radians(618.5), "altitude": 100.0,
    "air_density": 1.0, "aerosol_density": 12.0, "ozone_density": 1.0,
}
PREVIEW_BACKGROUND = 0.08
FLOOR_SIZE = 33.48


def srgb_to_linear(c):
    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


def color255(values):
    return tuple(srgb_to_linear(max(0.0, min(255.0, float(v))) / 255.0) for v in list(values)[:3])


def character_ground():
    """Where the selected character stands (its feet), else the 3D cursor."""
    context = bpy.context
    try:
        rig, skeleton = anim.find_character(context)
    except Exception:  # noqa: BLE001
        skeleton = None
    if skeleton is not None:
        root = rig if rig is not None else skeleton
        p = root.matrix_world.translation.copy()
        try:
            pose = anim.skeleton_pose_now(context, skeleton, ('pelvis',))
            pelvis = skeleton.matrix_world @ pose['pelvis'].translation
            p.x, p.y = pelvis.x, pelvis.y
        except Exception:  # noqa: BLE001
            pass
        return p
    return context.scene.cursor.location.copy()


def ensure_floor(context, location):
    """A big plane under the character that bounces the light and stays out of the picture
    (holdout), like the one in the thumbnail project."""
    ob = bpy.data.objects.get(FLOOR)
    if ob is None or ob.type != 'MESH':
        h = FLOOR_SIZE / 2
        me = bpy.data.meshes.new(FLOOR)
        me.from_pydata([(-h, -h, 0), (h, -h, 0), (h, h, 0), (-h, h, 0)], [], [(0, 1, 2, 3)])
        ob = bpy.data.objects.new(FLOOR, me)
    if ob.name not in context.scene.collection.all_objects:
        context.scene.collection.objects.link(ob)
    ob.location = (location.x, location.y, location.z)
    ob.is_holdout = True
    ob.hide_render = False
    return ob


def apply_eevee_settings(scene):
    e = scene.eevee
    for attr, value in (("taa_render_samples", 64), ("use_shadows", True), ("shadow_ray_count", 1),
                        ("shadow_step_count", 6), ("use_fast_gi", True), ("fast_gi_method", 'GLOBAL_ILLUMINATION'),
                        ("use_raytracing", False)):
        if hasattr(e, attr):
            try:
                setattr(e, attr, value)
            except (TypeError, ValueError):
                pass


class CS2_OT_preview_scene(bpy.types.Operator):
    """Light the scene like the thumbnail project: sky world with its sun, a big bouncing
    floor (holdout, invisible in the render), EEVEE, AgX, transparent background"""
    bl_idname = "cs2_scene.preview"
    bl_label = "Preview Scene"
    bl_options = {'REGISTER', 'UNDO'}

    world: bpy.props.BoolProperty(name="Sky Light (World)", default=True)
    floor: bpy.props.BoolProperty(name="Bounce Floor", default=True)
    render: bpy.props.BoolProperty(name="Render Settings", default=True,
                                   description="EEVEE, 64 samples, fast GI, AgX, transparent film, 1920x1080 at 200%")

    def execute(self, context):
        done = setup_preview(context, self.world, self.floor, self.render)
        self.report({'INFO'}, "Preview scene: " + ", ".join(done) + ".")
        return {'FINISHED'}


def setup_preview(context, world=True, floor=True, render=True, sun_threshold=10.0):
    """The Preview Scene setup; returns what was done. sun_threshold: EEVEE makes a shadowing sun
    of the sky's sun disc only above it (10, Blender's default: no character shadow here)."""
    scene = context.scene
    done = []
    if world:
        w = bpy.data.worlds.get(PREVIEW_WORLD) or bpy.data.worlds.new(PREVIEW_WORLD)
        w.use_nodes = True
        nt = w.node_tree
        nt.nodes.clear()
        out = nt.nodes.new('ShaderNodeOutputWorld')
        out.location = (300, 0)
        bg = nt.nodes.new('ShaderNodeBackground')
        bg.location = (100, 0)
        bg.inputs['Strength'].default_value = PREVIEW_BACKGROUND
        sky = nt.nodes.new('ShaderNodeTexSky')
        sky.location = (-200, 0)
        for attr, value in PREVIEW_SKY.items():
            if hasattr(sky, attr):
                setattr(sky, attr, value)
        nt.links.new(sky.outputs['Color'], bg.inputs['Color'])
        nt.links.new(bg.outputs['Background'], out.inputs['Surface'])
        if hasattr(w, "sun_threshold"):
            w.sun_threshold = sun_threshold
            w.use_sun_shadow = True
        scene.world = w
        done.append("sky")
    if floor:
        ensure_floor(context, character_ground())
        done.append("floor")
    if render:
        scene.render.engine = 'BLENDER_EEVEE'
        apply_eevee_settings(scene)
        scene.view_settings.view_transform = 'AgX'
        scene.view_settings.look = 'None'
        scene.view_settings.exposure = 0.0
        scene.view_settings.gamma = 1.0
        scene.render.film_transparent = True
        scene.render.resolution_x, scene.render.resolution_y = 1920, 1080
        scene.render.resolution_percentage = 200
        done.append("render settings")
    return done


# ----------------------------------------------------------------------------------------------
# Preview Scene with the character's shadow in the alpha channel (EEVEE)
# ----------------------------------------------------------------------------------------------
# EEVEE has no shadow catcher (Object > Shadow Catcher is Cycles only: the plane rendered opaque,
# checked 06.11 on 5.0). The catcher plane here measures its own diffuse light (Shader to RGB)
# and turns the missing light into black with alpha: alpha = (1 - light / unshadowed light) *
# strength. The unshadowed light is the same over the whole plane (sun + sky on an open floor), so
# it is measured once: a tiny render of the plane alone, from above.

CATCHER = "CS2 Shadow Catcher"
CATCHER_MAT = "CS2 Shadow Catcher"
CATCHER_LIFT = 0.0005          # above the bounce floor, 0.5 mm: no z-fighting, no visible gap


def catcher_material():
    mat = bpy.data.materials.get(CATCHER_MAT) or bpy.data.materials.new(CATCHER_MAT)
    mat.use_nodes = True
    nt = mat.node_tree
    keep = {}
    for name in ("CS2 Reference", "CS2 Strength"):
        n = nt.nodes.get(name)
        if n is not None:
            keep[name] = n.outputs[0].default_value
    nt.nodes.clear()

    def node(kind, loc, name=None, **inputs):
        n = nt.nodes.new(kind)
        n.location = loc
        if name:
            n.name = n.label = name
        for k, v in inputs.items():
            n.inputs[k].default_value = v
        return n

    diffuse = node('ShaderNodeBsdfDiffuse', (-1000, 0), Color=(1.0, 1.0, 1.0, 1.0))
    to_rgb = node('ShaderNodeShaderToRGB', (-800, 0))
    bw = node('ShaderNodeRGBToBW', (-600, 0))
    ref = node('ShaderNodeValue', (-600, -200), "CS2 Reference")
    ref.outputs[0].default_value = keep.get("CS2 Reference", 1.0)
    strength = node('ShaderNodeValue', (-400, -200), "CS2 Strength")
    strength.outputs[0].default_value = keep.get("CS2 Strength", 1.0)
    ratio = node('ShaderNodeMath', (-400, 0))
    ratio.operation = 'DIVIDE'
    shadow = node('ShaderNodeMath', (-200, 0))
    shadow.operation = 'SUBTRACT'
    shadow.use_clamp = True
    shadow.inputs[0].default_value = 1.0
    alpha = node('ShaderNodeMath', (0, 0), "CS2 Alpha")
    alpha.operation = 'MULTIPLY'
    alpha.use_clamp = True
    clear = node('ShaderNodeBsdfTransparent', (0, 200))
    black = node('ShaderNodeEmission', (0, -200), Color=(0.0, 0.0, 0.0, 1.0), Strength=0.0)
    mix = node('ShaderNodeMixShader', (200, 0), "CS2 Mix")
    measure = node('ShaderNodeEmission', (200, -300), "CS2 Measure")
    out = node('ShaderNodeOutputMaterial', (400, 0))
    link = nt.links.new
    link(diffuse.outputs[0], to_rgb.inputs[0])
    link(to_rgb.outputs['Color'], bw.inputs[0])
    link(bw.outputs[0], ratio.inputs[0])
    link(ref.outputs[0], ratio.inputs[1])
    link(ratio.outputs[0], shadow.inputs[1])
    link(shadow.outputs[0], alpha.inputs[0])
    link(strength.outputs[0], alpha.inputs[1])
    link(alpha.outputs[0], mix.inputs['Fac'])
    link(clear.outputs[0], mix.inputs[1])
    link(black.outputs[0], mix.inputs[2])
    link(to_rgb.outputs['Color'], measure.inputs['Color'])
    link(mix.outputs[0], out.inputs['Surface'])
    for attr, value in (("surface_render_method", 'BLENDED'), ("use_transparent_shadow", True), ("blend_method", 'BLEND')):
        if hasattr(mat, attr):
            try:
                setattr(mat, attr, value)
            except (TypeError, ValueError):
                pass
    return mat


def ensure_catcher(context, location):
    ob = bpy.data.objects.get(CATCHER)
    if ob is None or ob.type != 'MESH':
        h = FLOOR_SIZE / 2
        me = bpy.data.meshes.new(CATCHER)
        me.from_pydata([(-h, -h, 0), (h, -h, 0), (h, h, 0), (-h, h, 0)], [], [(0, 1, 2, 3)])
        ob = bpy.data.objects.new(CATCHER, me)
    if ob.name not in context.scene.collection.all_objects:
        context.scene.collection.objects.link(ob)
    ob.location = (location.x, location.y, location.z + CATCHER_LIFT)
    ob.data.materials.clear()
    ob.data.materials.append(catcher_material())
    ob.is_holdout = False
    ob.hide_render = False
    # it only receives: no shadow of its own, nothing bounces off it
    for attr in ("visible_shadow", "visible_diffuse", "visible_glossy", "visible_transmission", "visible_volume_scatter"):
        if hasattr(ob, attr):
            setattr(ob, attr, False)
    for attr in ("hide_probe_volume", "hide_probe_sphere", "hide_probe_plane"):
        if hasattr(ob, attr):
            setattr(ob, attr, True)
    return ob


def measure_unshadowed(context, catcher):
    """Diffuse light on the catcher with nothing over it: a 16x16 EEVEE render of the plane
    alone from above, read as linear EXR."""
    import tempfile
    scene = context.scene
    r = scene.render
    nt = catcher.active_material.node_tree
    out = next(n for n in nt.nodes if n.type == 'OUTPUT_MATERIAL')
    cam_data = bpy.data.cameras.new("CS2 Measure")
    cam_data.type = 'ORTHO'
    cam_data.ortho_scale = 1.0
    cam = bpy.data.objects.new("CS2 Measure", cam_data)
    scene.collection.objects.link(cam)
    cam.location = catcher.matrix_world.translation + Vector((0.0, 0.0, 2.0))
    saved = dict(camera=scene.camera, x=r.resolution_x, y=r.resolution_y, pct=r.resolution_percentage,
                 path=r.filepath, fmt=r.image_settings.file_format, mode=r.image_settings.color_mode,
                 depth=r.image_settings.color_depth, comp=r.use_compositing, seq=r.use_sequencer,
                 samples=getattr(scene.eevee, "taa_render_samples", 16))
    hidden = [o for o in scene.objects if o is not catcher and o.type != 'LIGHT' and not o.hide_render]
    path = os.path.join(tempfile.gettempdir(), "cs2_shadow_reference.exr")
    try:
        for o in hidden:
            o.hide_render = True
        nt.links.new(nt.nodes["CS2 Measure"].outputs[0], out.inputs['Surface'])
        scene.camera = cam
        r.resolution_x = r.resolution_y = 16
        r.resolution_percentage = 100
        r.use_compositing = r.use_sequencer = False
        r.image_settings.file_format = 'OPEN_EXR'
        r.image_settings.color_mode = 'RGBA'
        r.image_settings.color_depth = '32'
        scene.eevee.taa_render_samples = 16
        r.filepath = path
        bpy.ops.render.render(write_still=True)
        img = bpy.data.images.load(path, check_existing=False)
        px = list(img.pixels[:])
        bpy.data.images.remove(img)
        values = [0.2126 * px[i] + 0.7152 * px[i + 1] + 0.0722 * px[i + 2] for i in range(0, len(px), 4)]
        values.sort()
        return values[len(values) // 2] if values else 0.0
    finally:
        nt.links.new(nt.nodes["CS2 Mix"].outputs[0], out.inputs['Surface'])
        for o in hidden:
            o.hide_render = False
        scene.camera = saved["camera"]
        r.resolution_x, r.resolution_y, r.resolution_percentage = saved["x"], saved["y"], saved["pct"]
        r.filepath = saved["path"]
        r.image_settings.file_format = saved["fmt"]
        r.image_settings.color_mode = saved["mode"]
        r.image_settings.color_depth = saved["depth"]
        r.use_compositing, r.use_sequencer = saved["comp"], saved["seq"]
        scene.eevee.taa_render_samples = saved["samples"]
        bpy.data.objects.remove(cam)
        bpy.data.cameras.remove(cam_data)
        try:
            os.remove(path)
        except OSError:
            pass


def soft_sun_shadow(scene, sun_size):
    """Shadow softness from the sun's size, like Cycles: EEVEE gives the sun it takes from the
    sky its own angle (World > Sun > Angle, ~0.5 deg by default: a hard shadow under a 60 deg
    disc). The sky's disc gets the same size, so Cycles would render the same shadow. Jittered
    shadows make the penumbra real instead of a blur (records 06.11: 60 deg with jitter came
    close to the Cycles shadow catcher)."""
    w = scene.world
    if w is None:
        return
    if w.use_nodes and w.node_tree is not None:
        for n in w.node_tree.nodes:
            if n.type == 'TEX_SKY' and hasattr(n, "sun_size"):
                n.sun_size = sun_size
    for attr, value in (("sun_angle", sun_size), ("use_sun_shadow", True), ("use_sun_shadow_jitter", True)):
        if hasattr(w, attr):
            setattr(w, attr, value)
    e = scene.eevee
    for attr, value in (("shadow_ray_count", 2), ("shadow_step_count", 12)):
        if hasattr(e, attr):
            setattr(e, attr, value)


class CS2_OT_preview_scene_shadow(bpy.types.Operator):
    """Preview Scene for compositing: the same light, and the character's shadow on the floor goes
    into the alpha channel (black with alpha, the floor itself transparent) - EEVEE"""
    bl_idname = "cs2_scene.preview_shadow"
    bl_label = "Preview Scene (Shadow Alpha)"
    bl_options = {'REGISTER', 'UNDO'}

    world: bpy.props.BoolProperty(name="Sky Light (World)", default=True)
    sun_threshold: bpy.props.FloatProperty(
        name="Sun Threshold", default=1.0, min=0.01, max=10.0,
        description="The sky's sun casts the shadow only above this brightness (World > Sun > Threshold): "
                    "lower is a darker, sharper shadow (10 = like Preview Scene, almost no shadow)")
    strength: bpy.props.FloatProperty(name="Shadow Strength", default=1.0, min=0.0, max=2.0,
                                      description="Opacity of the shadow in the alpha channel")
    sun_size: bpy.props.FloatProperty(
        name="Sun Size", subtype='ANGLE', default=PREVIEW_SKY["sun_size"], min=0.0, max=math.radians(90.0),
        description="Angular diameter of the sky's sun disc: the shadow gets as soft as in Cycles "
                    "(sets the Sky Texture's Sun Size and the world's EEVEE sun angle together)")

    def execute(self, context):
        scene = context.scene
        done = setup_preview(context, self.world, True, True, self.sun_threshold)
        soft_sun_shadow(scene, self.sun_size)
        ground = character_ground()
        catcher = ensure_catcher(context, ground)
        ref = measure_unshadowed(context, catcher)
        nodes = catcher.active_material.node_tree.nodes
        nodes["CS2 Reference"].outputs[0].default_value = max(ref, 1e-4)
        nodes["CS2 Strength"].outputs[0].default_value = self.strength
        scene.render.film_transparent = True
        if ref <= 1e-4:
            self.report({'WARNING'}, "No light reaches the floor: the shadow catcher stays clear.")
            return {'FINISHED'}
        self.report({'INFO'}, "Preview scene: " + ", ".join(done) + f", shadow in alpha (floor light {ref:.3f}).")
        return {'FINISHED'}


# ----------------------------------------------------------------------------------------------
# Map lighting from the game files
# ----------------------------------------------------------------------------------------------

_maps = {"list": None}
_lighting = {}


def maps_folder():
    try:
        vpk_path = gd.find_game_vpk(getattr(anim.prefs(), "cs2_game_path", ""))
    except Exception:  # noqa: BLE001
        return ""
    return os.path.join(os.path.dirname(vpk_path), "maps") if vpk_path else ""


def pack_maps():
    """Maps whose entity lump is in the game data pack (a PC without CS2), else []."""
    try:
        game = full_game_vpk()
    except Exception:  # noqa: BLE001
        return []
    return sorted(n.split('/')[1] for n in game.entries
                  if n.startswith("maps/") and n.endswith("/entities/default_ents.vents_c"))


def map_items(self, context):
    if _maps["list"] is None:
        folder = maps_folder()
        names = []
        if folder and os.path.isdir(folder):
            for f in sorted(os.listdir(folder)):
                if f.endswith(".vpk") and f.startswith(("de_", "cs_", "ar_")) and "_vanity" not in f and "_dir" not in f:
                    names.append(f[:-4])
        else:
            names = pack_maps()
        _maps["list"] = [(n, n, "") for n in names] or [('NONE', "(CS2 maps not found)", "")]
    return _maps["list"]


def full_game_vpk():
    """pak01 listing the .vpost files (the add-on's cached one keeps only the animation files)."""
    if _maps.get("pak01") is None:
        _maps["pak01"] = gd.VPK(anim.game_vpk_path(), {'vpost_c', 'vents_c'})
    return _maps["pak01"]


def map_lighting(name):
    """Sun, sky and post-processing of a map: read once from its .vpk (and pak01 for the
    .vpost)."""
    hit = _lighting.get(name)
    if hit is not None:
        return hit
    folder = maps_folder()
    path = os.path.join(folder, name + ".vpk")
    # no maps folder: the game data pack keeps the entity lumps of the maps
    vpk = gd.VPK(path) if os.path.isfile(path) else full_game_vpk()
    lump = "maps/%s/entities/default_ents.vents_c" % name
    if lump not in vpk.entries:
        raise RuntimeError("no entities in " + name)
    data = gd.resource_data(vpk.read(lump))
    kv = data if isinstance(data, dict) else gd.read_kv3(data)
    sun, post, sky = None, None, None
    for e in kv.get("m_entityKeyValues", []):
        values = e.get("keyValues3Data") or {}
        if not isinstance(values, dict):
            continue
        values = values.get("values", values)
        cls = values.get("classname")
        if cls == "light_environment" and sun is None:
            sun = values
        elif cls == "post_processing_volume" and (post is None or values.get("master")):
            post = values
        elif cls == "env_sky" and sky is None:
            sky = values
    if sun is None:
        raise RuntimeError(name + " has no light_environment")
    out = {
        "color": color255(sun.get("color", (255, 255, 255))),
        "brightness": float(sun.get("brightness", 1.0)) * float(sun.get("brightnessscale", 1.0) or 1.0),
        "pitch": float(sun.get("angles", (50, 0, 0))[0]),
        "yaw": float(sun.get("angles", (50, 0, 0))[1]),
        "disc": float(sun.get("angulardiameter", 0.5) or 0.5),
        "sky_color": color255(sun.get("skycolor", (200, 220, 255))),
        "sky_intensity": float(sun.get("skyintensity", 1.0)),
        "bounce": float(sun.get("bouncescale", 1.0) or 1.0),
        "white_point": 1.0, "bloom_threshold": 0.0, "bloom_strength": 0.0,
        "exposure": 1.0,
    }
    if post is not None:
        lo, hi = float(post.get("minexposure", 1.0)), float(post.get("maxexposure", 1.0))
        out["exposure"] = (lo + hi) / 2 if post.get("enableexposure") else 1.0
        vpost = post.get("postprocessing", "")
        if vpost:
            try:
                game = full_game_vpk()
                path = vpost + "_c"
                d = gd.resource_data(game.read(path)) if path in game.entries else None
                d = d if isinstance(d, dict) or d is None else gd.read_kv3(d)
                if d and d.get("m_bHasTonemapParams"):
                    tm = d["m_toneMapParams"]
                    out["white_point"] = float(tm.get("m_flWhitePoint", 1.0)) or 1.0
                    out["exposure_bias"] = float(tm.get("m_flExposureBias", 0.0))
                    out["curve"] = tuple(float(tm.get(k, v)) for k, v in (
                        ("m_flShoulderStrength", 0.0), ("m_flLinearStrength", 0.001), ("m_flLinearAngle", 0.001),
                        ("m_flToeStrength", 1.0), ("m_flToeNum", 1.0), ("m_flToeDenom", 1.0)))
                if d and d.get("m_bHasBloomParams"):
                    bp = d["m_bloomParams"]
                    out["bloom_threshold"] = float(bp.get("m_flBloomThreshold", 1.0))
                    out["bloom_strength"] = float(bp.get("m_flScreenBloomStrength", 0.0)) + float(bp.get("m_flBloomStrength", 0.0))
            except Exception as exc:  # noqa: BLE001 - the light still works without it
                print("CS2 post-processing of", name, exc)
    _lighting[name] = out
    return out


def camera_axes(scene):
    """Horizontal forward and left of the active camera (the agents face -Y: +Y by default)."""
    cam = scene.camera
    f = Vector((0, 1, 0))
    if cam is not None:
        d = cam.matrix_world.to_3x3() @ Vector((0, 0, -1))
        d.z = 0
        if d.length > 1e-6:
            f = d.normalized()
    return f, Vector((0, 0, 1)).cross(f)


def game_world(lighting, ground_albedo):
    """Sky above the horizon, sunlit ground below (the bounce the map's light probes give)."""
    w = bpy.data.worlds.get(GAME_WORLD) or bpy.data.worlds.new(GAME_WORLD)
    w.use_nodes = True
    nt = w.node_tree
    nt.nodes.clear()
    sky = tuple(c * lighting["sky_intensity"] for c in lighting["sky_color"])
    sun_ground = lighting["brightness"] * max(0.0, math.sin(math.radians(lighting["pitch"])))
    ground = tuple((s * sun_ground + k) * a * lighting["bounce"] / math.pi
                   for s, k, a in zip(lighting["color"], sky, ground_albedo))
    coords = nt.nodes.new('ShaderNodeTexCoord')
    coords.location = (-800, 0)
    sep = nt.nodes.new('ShaderNodeSeparateXYZ')
    sep.location = (-600, 0)
    ramp = nt.nodes.new('ShaderNodeMapRange')
    ramp.location = (-400, 0)
    ramp.inputs['From Min'].default_value = -0.15
    ramp.inputs['From Max'].default_value = 0.15
    mix = nt.nodes.new('ShaderNodeMix')
    mix.data_type = 'RGBA'
    mix.location = (-150, 0)
    mix.inputs[6].default_value = ground + (1.0,)
    mix.inputs[7].default_value = sky + (1.0,)
    bg = nt.nodes.new('ShaderNodeBackground')
    bg.location = (100, 0)
    out = nt.nodes.new('ShaderNodeOutputWorld')
    out.location = (300, 0)
    nt.links.new(coords.outputs['Generated'], sep.inputs['Vector'])
    nt.links.new(sep.outputs['Z'], ramp.inputs['Value'])
    nt.links.new(ramp.outputs['Result'], mix.inputs['Factor'])
    nt.links.new(mix.outputs[2], bg.inputs['Color'])
    nt.links.new(bg.outputs['Background'], out.inputs['Surface'])
    return w


def hable(x, curve):
    a, b, c, d, e, f = curve
    return (x * (a * x + c * b) + d * e) / (x * (a * x + b) + d * f) - e / f


def game_compositor(scene, lighting, exposure, bloom):
    """The map's tonemapper in the compositor: Source 2 uses Hable's curve
    ((x(Ax+CB)+DE) / (x(Ax+B)+DF) - E/F) / f(W) on the exposed HDR colour - with no shoulder
    and a tiny linear part (Dust2, Mirage) it is x / W. Bloom goes before it, in HDR.
    Only when the scene has no compositor of its own; returns False then."""
    current = getattr(scene, "compositing_node_group", None)
    if current is not None and current.name != "CS2 Game Look":
        return False
    tree = bpy.data.node_groups.get("CS2 Game Look") or bpy.data.node_groups.new("CS2 Game Look", 'CompositorNodeTree')
    tree.nodes.clear()
    if not any(i.item_type == 'SOCKET' and i.in_out == 'OUTPUT' for i in tree.interface.items_tree):
        tree.interface.new_socket("Image", in_out='OUTPUT', socket_type='NodeSocketColor')
    nodes, links = tree.nodes, tree.links
    rl = nodes.new('CompositorNodeRLayers')
    rl.location = (-1400, 0)
    image = rl.outputs['Image']
    if bloom and lighting["bloom_strength"] > 0:
        glare = nodes.new('CompositorNodeGlare')
        glare.location = (-1200, 0)
        for attr, value in (("glare_type", 'BLOOM'), ("quality", 'HIGH')):
            if hasattr(glare, attr):
                setattr(glare, attr, value)
        for name, choices in (("Type", ('BLOOM', 'Bloom')), ("Quality", ('HIGH', 'High'))):   # 5.0: menu sockets
            if name in glare.inputs:
                for choice in choices:
                    try:
                        glare.inputs[name].default_value = choice
                        break
                    except (TypeError, ValueError):
                        pass
        for name, value in (("Threshold", lighting["bloom_threshold"]), ("Strength", lighting["bloom_strength"])):
            if name in glare.inputs:
                glare.inputs[name].default_value = value
        if hasattr(glare, "threshold"):
            glare.threshold = lighting["bloom_threshold"]
        if hasattr(glare, "mix"):
            glare.mix = lighting["bloom_strength"] * 2 - 1
        links.new(image, glare.inputs['Image'])
        image = glare.outputs['Image']
    curve = lighting.get("curve", (0.0, 0.001, 0.001, 1.0, 1.0, 1.0))
    a, b, c, d, e, f = curve
    norm = 1.0 / hable(lighting["white_point"], curve)
    sep = nodes.new('CompositorNodeSeparateColor')
    sep.location = (-1000, 0)
    comb = nodes.new('CompositorNodeCombineColor')
    comb.location = (600, 0)
    links.new(image, sep.inputs['Image'])

    def math_node(op, x, y=None, z=None, loc=(0, 0), clamp=False):
        n = nodes.new('ShaderNodeMath')              # 5.0: the shared Math node
        n.operation = op
        n.location = loc
        n.use_clamp = clamp
        for i, v in enumerate((x, y, z)):
            if v is None:
                continue
            if isinstance(v, (int, float)):
                n.inputs[i].default_value = v
            else:
                links.new(v, n.inputs[i])
        return n.outputs[0]

    for k, ch in enumerate(("Red", "Green", "Blue")):
        y0 = 300 - k * 300
        x = math_node('MULTIPLY', sep.outputs[ch], exposure, loc=(-800, y0))
        n1 = math_node('MULTIPLY_ADD', x, a, c * b, loc=(-600, y0 + 60))
        num = math_node('MULTIPLY_ADD', x, n1, d * e, loc=(-400, y0 + 60))
        d1 = math_node('MULTIPLY_ADD', x, a, b, loc=(-600, y0 - 60))
        den = math_node('MULTIPLY_ADD', x, d1, d * f, loc=(-400, y0 - 60))
        q = math_node('DIVIDE', num, den, loc=(-200, y0))
        r = math_node('SUBTRACT', q, e / f, loc=(0, y0))
        out = math_node('MULTIPLY', r, norm, loc=(200, y0), clamp=True)
        links.new(out, comb.inputs[ch])
    links.new(sep.outputs['Alpha'], comb.inputs['Alpha'])
    gout = nodes.new('NodeGroupOutput')
    gout.location = (800, 0)
    links.new(comb.outputs['Image'], gout.inputs[0])
    scene.compositing_node_group = tree
    scene.render.use_compositing = True
    return True


class CS2_OT_game_light(bpy.types.Operator):
    """Light the scene like the chosen CS2 map: its sun, sky and tonemapping from the game files"""
    bl_idname = "cs2_scene.game_light"
    bl_label = "Game Light"
    bl_options = {'REGISTER', 'UNDO'}

    sun_azimuth: bpy.props.FloatProperty(
        name="Sun Side", default=35.0, min=-180.0, max=180.0, subtype='NONE',
        description="Where the sun is, seen from the camera: 0 behind the camera, 90 on its left, -90 on its right, 180 in front")
    use_view_yaw: bpy.props.BoolProperty(
        name="Use In-Game View Angle", default=False,
        description="Put the sun where it is on the map for the screenshot's view direction (yaw of 'getpos' / setang in the console)")
    view_yaw: bpy.props.FloatProperty(name="View Yaw", default=0.0, description="setang <pitch> <YAW> <roll> of the screenshot")
    ground_albedo: bpy.props.FloatVectorProperty(
        name="Ground Colour", subtype='COLOR', size=3, min=0.0, max=1.0, default=(0.36, 0.29, 0.22),
        description="Colour of the ground around the character: it lights the character from below")
    floor: bpy.props.BoolProperty(name="Bounce Floor", default=False,
                                  description="The holdout floor of Preview Scene (the world already bounces the ground light)")
    tonemap: bpy.props.BoolProperty(name="Map Tonemapping (Compositor)", default=True,
                                    description="The map's tonemap curve as compositor nodes (only if the scene has no compositor of its own)")
    bloom: bpy.props.BoolProperty(name="Bloom", default=True, description="The map's bloom, with the tonemapping")

    def execute(self, context):
        scene = context.scene
        name = scene.cs2_game_map
        try:
            lighting = map_lighting(name)
        except Exception as exc:  # noqa: BLE001
            self.report({'ERROR'}, f"Could not read the light of {name}: {exc}")
            return {'CANCELLED'}
        # sun: colour and brightness of the map; Blender's sun strength lights a white diffuse
        # surface to the same value Source 2's brightness does
        lamp = bpy.data.objects.get(SUN)
        if lamp is None or lamp.type != 'LIGHT' or lamp.data.type != 'SUN':
            data = bpy.data.lights.new(SUN, 'SUN')
            lamp = bpy.data.objects.new(SUN, data)
        if lamp.name not in scene.collection.all_objects:
            scene.collection.objects.link(lamp)
        light = lamp.data
        light.color = lighting["color"]
        light.energy = lighting["brightness"]
        light.angle = math.radians(lighting["disc"])
        light.use_shadow = True
        pitch = math.radians(lighting["pitch"])
        f, left = camera_axes(scene)
        if self.use_view_yaw:
            yaw = math.radians(lighting["yaw"] - self.view_yaw)          # light direction in the view's frame
            horizontal = f * math.cos(yaw) + left * math.sin(yaw)
        else:
            a = math.radians(self.sun_azimuth)
            horizontal = f * math.cos(a) - left * math.sin(a)
        travel = horizontal.normalized() * math.cos(pitch) - Vector((0, 0, 1)) * math.sin(pitch)
        lamp.rotation_mode = 'QUATERNION'
        lamp.rotation_quaternion = travel.to_track_quat('-Z', 'Y')
        ground = character_ground()
        lamp.location = ground - travel * 4.0
        scene.world = game_world(lighting, tuple(self.ground_albedo))
        # tonemapping: the map's curve in the compositor, then plain sRGB out
        exposure = lighting["exposure"] * 2.0 ** lighting.get("exposure_bias", 0.0)
        scene.view_settings.view_transform = 'Standard'
        scene.view_settings.look = 'None'
        scene.view_settings.gamma = 1.0
        if self.tonemap and game_compositor(scene, lighting, exposure, self.bloom):
            scene.view_settings.exposure = 0.0
            tone = "tonemap in the compositor"
            # show it in the Rendered viewport too (the compositor only runs in renders otherwise)
            for window in context.window_manager.windows:
                for area in window.screen.areas:
                    if area.type == 'VIEW_3D':
                        shading = area.spaces.active.shading
                        if hasattr(shading, "use_compositor"):
                            shading.use_compositor = 'CAMERA'
        else:
            # no compositor: the linear part of the curve as an exposure
            scene.view_settings.exposure = math.log2(exposure) - math.log2(lighting["white_point"])
            tone = "exposure only" + (" (the scene has its own compositor)" if self.tonemap else "")
        apply_eevee_settings(scene)
        if self.floor:
            ensure_floor(context, ground)
        else:
            floor = bpy.data.objects.get(FLOOR)
            if floor is not None:
                floor.hide_render = True
        self.report({'INFO'}, f"{name}: sun {lighting['brightness']:.2f} at {lighting['pitch']:.0f} deg, "
                              f"white point {lighting['white_point']:.2f}, {tone}.")
        return {'FINISHED'}


class VIEW3D_PT_cs2_scene(bpy.types.Panel):
    bl_label = "Scene Light (CS2)"
    bl_idname = "VIEW3D_PT_cs2_scene"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "CS2 Asset Manager"
    bl_order = 5

    def draw(self, context):
        layout = self.layout
        col = layout.column(align=True)
        col.scale_y = 1.3
        col.operator(CS2_OT_preview_scene.bl_idname, icon='WORLD')
        col.operator(CS2_OT_preview_scene_shadow.bl_idname, text="Preview Scene (Shadow Alpha)", icon='SHADING_RENDERED')
        box = layout.box()
        box.prop(context.scene, "cs2_game_map", text="Map")
        row = box.row()
        row.scale_y = 1.3
        row.operator(CS2_OT_game_light.bl_idname, icon='LIGHT_SUN')


classes = (CS2_OT_preview_scene, CS2_OT_preview_scene_shadow, CS2_OT_game_light, VIEW3D_PT_cs2_scene)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)
    bpy.types.Scene.cs2_game_map = bpy.props.EnumProperty(name="Map", items=map_items,
                                                          description="CS2 map whose sun, sky and tonemapping Game Light uses")


def unregister():
    del bpy.types.Scene.cs2_game_map
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
