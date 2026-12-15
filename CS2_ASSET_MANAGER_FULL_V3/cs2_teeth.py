"""Fit two dental arches to the rig's actual lip opening in neutral and open poses."""
from collections import defaultdict
from math import cos, sin, pi, copysign

import bpy
from mathutils import Vector
from mathutils.bvhtree import BVHTree

TAG = "cs2_v24_teeth"
SHOW = "cs2_show_teeth"
SCALE = "cs2_teeth_scale"
BRIGHTNESS = "cs2_enamel_brightness"
TUNED = "cs2_v25_teeth"

# Point order of the generated dental mesh: two arches, six crowns per
# side (six 16-point rings per crown), followed by a 39-ring gingival strip.
ARCH_POINTS = 12*6*16 + 39*8


def existing(body):
    return next((obj for obj in body.children if obj.get(TAG)), None)


def lip_edges(body):
    """Read the fitted rim rather than estimating the mouth from the head dimensions."""
    pocket = next((o for o in body.children if o.get("cs2_v23_pocket")), None)
    if pocket:
        n = (len(pocket.data.vertices)-1)//4
        return pocket, [(i,(i+1)%n) for i in range(n)]
    slots = {i for i,m in enumerate(body.data.materials) if m and m.get("cs2_v23_matte")}
    if not slots:
        return body, []
    basis = body.data.shape_keys.reference_key.data
    use = defaultdict(list)
    for poly in body.data.polygons:
        if poly.material_index in slots:
            for a,b in poly.edge_keys:
                pair = tuple(sorted(tuple(round(t,5) for t in basis[i].co) for i in (a,b)))
                use[pair].append((a,b))
    return body, [edges[0] for edges in use.values() if len(edges)==1]


def material(role, color):
    mat = next((m for m in bpy.data.materials if m.get("cs2_v24_dental_material")==role), None)
    if mat is None:
        mat = bpy.data.materials.new("CS2 Dental " + role)
        mat["cs2_v24_dental_material"] = role
        mat.diffuse_color = (*color,1.)
        mat.roughness = 1.
        mat.specular_intensity = 0.
        mat.use_nodes = True
        p = mat.node_tree.nodes.get("Principled BSDF")
        p.inputs["Base Color"].default_value = mat.diffuse_color
        p.inputs["Roughness"].default_value = 1.
        p.inputs["Specular IOR Level"].default_value = 0.
    return mat


def fit_arches(body, skel, frame, key_name):
    from .cs2_face import skin_slots
    source,edges = lip_edges(body)
    if not edges or not frame:
        return
    keys = source.data.shape_keys
    opened = keys.key_blocks.get(key_name) if keys else None
    if opened is None:
        return
    origin,left,up,front,span = frame
    arm_inv = skel.matrix_world.inverted_safe()
    body_to_arm = arm_inv @ body.matrix_world
    # A pocket created in this same undo step need not have an evaluated
    # matrix_world yet. Its mesh is parented in the body's local frame.
    rim_to_arm = (body_to_arm @ source.matrix_parent_inverse @ source.matrix_basis
                  if source.parent == body else body_to_arm)
    arm_to_body = body_to_arm.inverted_safe()

    # Coordinates here are lateral, vertical, anterior, in interocular spans.
    def coords(v, matrix):
        q = (matrix @ v-origin)/span
        return Vector((q.dot(left),q.dot(up),q.dot(front)))

    indices = {i for edge in edges for i in edge}
    rim = {i:coords(keys.reference_key.data[i].co,rim_to_arm) for i in indices}
    full = {i:coords(opened.data[i].co,rim_to_arm) for i in indices}
    xmin,xmax = min(q.x for q in rim.values()),max(q.x for q in rim.values())
    cx = (xmin+xmax)*.5
    width = (xmax-xmin)*.5
    if width < .14:
        return

    def section(x):
        x = max(xmin+.001,min(xmax-.001,x))
        points = []
        for a,b in edges:
            xa,xb = rim[a].x,rim[b].x
            if abs(xb-xa)>1.e-7 and min(xa,xb)<=x<=max(xa,xb):
                t = (x-xa)/(xb-xa)
                points.append((rim[a].lerp(rim[b],t),full[a].lerp(full[b],t)))
        if not points:
            i = min(indices,key=lambda j:abs(rim[j].x-x))
            points = [(rim[i],full[i])]
        top = max(points,key=lambda p:p[1].y)
        bottom = min(points,key=lambda p:p[1].y)
        return (top[0].y+bottom[0].y)*.5, (top[0].z+bottom[0].z)*.5, top[1].y,bottom[1].y

    slots = skin_slots(body.data)
    polys = [p.vertices[:] for p in body.data.polygons if p.material_index in slots]
    if not polys:
        return
    skin_ids = sorted({i for p in polys for i in p})
    lookup = {i:j for j,i in enumerate(skin_ids)}
    base = body.data.shape_keys.reference_key.data
    skin = BVHTree.FromPolygons([coords(base[i].co,body_to_arm) for i in skin_ids],
                                [[lookup[i] for i in p] for p in polys])
    def lip_depth(x):
        h,d,_,_ = section(x)
        depths = []
        for dz in (.065,.10,-.08,-.12):
            hit = skin.ray_cast(Vector((x,h+dz,3.)),Vector((0,0,-1)),5.)[0]
            if hit is not None:
                depths.append(hit.z)
        return sorted(depths)[(len(depths)-1)//2] if depths else d

    h,_,top,bottom = section(cx)
    # The UV boundary can run far under the lips. On a native mouth bag,
    # measure the visible opening itself in the authored Jaw Open shape.
    inner_depth = None
    if source == body:
        matte = {i for i,mat in enumerate(body.data.materials) if mat and mat.get("cs2_v23_matte")}
        visible = [p for p in body.data.polygons if p.material_index in slots|matte]
        verts_used = sorted({i for p in visible for i in p.vertices})
        remap = {i:j for j,i in enumerate(verts_used)}
        open_skin = BVHTree.FromPolygons([coords(opened.data[i].co,body_to_arm) for i in verts_used],
                                        [[remap[i] for i in p.vertices] for p in visible])
        runs = []
        for dx in (-.10,0.,.10):
            run = []; longest = []
            for k in range(125):
                z = -.66-k*.01
                p,_,idx,_ = open_skin.ray_cast(Vector((cx+dx,z,3.)),Vector((0,0,-1)),5.)
                if p is not None and visible[idx].material_index in matte:
                    run.append(p)
                    if len(run)>len(longest): longest=run
                else: run=[]
            if len(longest)>=6:runs.append(longest)
        if runs:
            top = sorted(r[0].y for r in runs)[len(runs)//2]
            bottom = sorted(r[-1].y for r in runs)[len(runs)//2]
            h = top
            inner_depth = max(r[len(r)//2].z for r in runs)
    depth = lip_depth(cx)
    gape = min(.42,max(.16,top-bottom))
    # Average across the incisors so an asymmetric UV seam cannot twist a row.
    upper_edge = top - min(.090,gape*.28)
    radius = max(.30,min(.45,width*.89+.015))
    angle = .225
    hz,hd = h+.45,depth-1.43
    verts,opened_verts,faces,mats = [],[],[],[]
    rest = []

    def vertex(x,z,d,lower):
        rest.append((x,z,d))
        return len(rest)-1

    def face(idx,slot):
        faces.append(idx)
        mats.append(slot)

    for lower in (False,True):
        rx = radius*(.92 if lower else 1.)
        rd = max(.54,1.55*rx)
        # Leave an overjet: the upper and lower incisors overlap vertically
        # at rest, with the lower biting edge behind the upper edge.
        inset = .144 if lower else .091
        if inner_depth is not None and depth-inner_depth < .37:
            inset = .10 if lower else .062
        center_d = depth-inset
        for sign in (-1.,1.):
            for t in (.56,.78,1.,1.24):
                outer_d = lip_depth(cx+rx*sin(t)*sign)
                rd = max(rd,min(.96,(depth-outer_d)/(1.-cos(t))))
        lower_edge = (bottom+min(.085,gape*.22)-hz+sin(angle)*(center_d-hd))/cos(angle)+hz
        lower_edge = max(h-.028,min(h+.10,lower_edge))
        def arch(t):
            x = cx + rx*sin(t)
            d = center_d-rd*(1.-cos(t))
            return Vector((x,d))

        breaks = (0.,.236,.442,.655,.89,1.16,1.47)
        for side in (-1,1):
            for k,(a,b) in enumerate(zip(breaks,breaks[1:])):
                t = (a+b)*.5*side
                mid = arch(t)
                tangent = (arch(t+.012)-arch(t-.012)).normalized()
                normal = Vector((-tangent.y,tangent.x))
                # Individual cervical taper, rounded line angles and a thinner
                # incisal edge; premolars have a deeper occlusal table.
                w = (arch(side*b)-arch(side*a)).length*.50
                thick = (.033,.037,.047,.056,.065,.07)[k]*(.89 if lower else 1.)
                height = (.142,.131,.148,.127,.124,.121)[k]*(.87 if lower else 1.)
                tip = (lower_edge if lower else upper_edge) + (.010 if lower else -.010)*(k==2)
                tip += (.010 if not lower else -.010)*(k==1) + .012*(1.-cos(t))
                start = len(rest)
                seg = 16
                layers = ((0.,.76,.34),(.075,.94,.54),(.23,1.,.89),(.57,.99,1.),(.84,.89,.93),(1.,.70,.73))
                for frac,sx,sd in layers:
                    for j in range(seg):
                        az = 2*pi*j/seg
                        tx = copysign(abs(cos(az))**.58,cos(az))
                        fd = copysign(abs(sin(az))**.67,sin(az))
                        v = mid + tangent*(tx*w*sx) + normal*(fd*thick*sd-.018*frac)
                        bevel = (1.-frac)**4 * abs(tx)**2 * (.026 if k==2 else .009)
                        z = tip + (-1 if lower else 1)*(frac*height+bevel)
                        vertex(v.x,z,v.y,lower)
                # Orientation follows the handedness of the face frame.
                def crown(poly):
                    face(tuple(reversed(poly)) if lower else tuple(poly),0)
                for row in range(len(layers)-1):
                    for j in range(seg):
                        n = (j+1)%seg
                        i = start+row*seg
                        crown((i+j,i+n,i+n+seg,i+j+seg))
                crown(range(start+seg-1,start-1,-1))
                crown(range(start+(len(layers)-1)*seg,start+len(layers)*seg))
        # Continuous narrow gingival margin, recessed behind the crowns.
        start = len(rest)
        for j in range(39):
            t = -1.49+2.98*j/38
            mid = arch(t)
            axis = (arch(t+.012)-arch(t-.012)).normalized()
            n = Vector((-axis.y,axis.x))
            root = (lower_edge-.129 if lower else upper_edge+.145)
            for k in range(8):
                az = 2*pi*k/8
                v = mid + n*(.039*cos(az)-.028)
                vertex(v.x,root+.042*sin(az),v.y,lower)
        for j in range(38):
            for k in range(8):
                i = start+8*j; b = (k+1)%8
                face((i+k,i+b,i+b+8,i+k+8),1)
        face(tuple(range(start+7,start-1,-1)),1)
        face(tuple(range(start+38*8,start+39*8)),1)
        # Seat the *whole row* inside the closed lip/cheek envelope. An
        # individual crown has width and thickness beyond its arch centre.
        # Ignore rays through a genuine slit that only hit the back of the head.
        row = rest[len(verts):]
        setback = 0.
        for x,z,d in row:
            hit = skin.ray_cast(Vector((x,z,3.)),Vector((0,0,-1)),5.)[0]
            if hit and hit.z > section(x)[1]-.28:
                setback = max(setback,d+.028-hit.z)
        for x,z,d in row:
            d -= min(setback,.24)
            dz,dd = z-hz,d-hd
            oz,od = (hz+cos(angle)*dz-sin(angle)*dd,hd+cos(angle)*dd+sin(angle)*dz) if lower else (z,d)
            for arr,height,forward in ((verts,z,d),(opened_verts,oz,od)):
                arr.append(arm_to_body @ (origin+span*(left*x+up*height+front*forward)))
    if left.cross(front).dot(up)*arm_to_body.to_3x3().determinant()<0:
        faces = [poly[::-1] for poly in faces]
    clearance = None
    if inner_depth is not None and depth-inner_depth < .36:
        # Some stock mouth bags stretch a front wall directly across the
        # bite. Recess only unpinned interior points, and only with teeth on.
        used = {i for p in body.data.polygons if p.material_index in matte for i in p.vertices}
        rim_positions = {tuple(round(t,5) for t in base[i].co) for i in indices}
        free = [i for i in used if tuple(round(t,5) for t in base[i].co) not in rim_positions]
        amount = min(.66,max(.18,(.48-depth+inner_depth)*1.7))
        if free:
            clearance = free,arm_to_body.to_3x3() @ (-front*span*amount)
    return verts,opened_verts,faces,mats,clearance


def socket_clearance(body,skel,jaw,recipe):
    if not recipe or any(m.type=='NODES' and m.get("cs2_v24_dental_space") for m in body.modifiers):
        return
    indices,offset = recipe
    attr = body.data.attributes.new("CS2 Dental Interior",'BOOLEAN','POINT')
    for i in indices:
        attr.data[i].value = True
    tree = bpy.data.node_groups.new("CS2 Dental Clearance",'GeometryNodeTree')
    for io in ('INPUT','OUTPUT'):
        tree.interface.new_socket(name="Geometry",in_out=io,socket_type='NodeSocketGeometry')
    socket = tree.interface.new_socket(name="Opening",in_out='INPUT',socket_type='NodeSocketFloat')
    src = tree.nodes.new('NodeGroupInput'); out = tree.nodes.new('NodeGroupOutput')
    select = tree.nodes.new('GeometryNodeInputNamedAttribute')
    select.data_type = 'BOOLEAN'; select.inputs['Name'].default_value = attr.name
    scale = tree.nodes.new('ShaderNodeVectorMath')
    scale.operation = 'SCALE'; scale.inputs[0].default_value = offset
    move = tree.nodes.new('GeometryNodeSetPosition')
    link = tree.links.new
    link(src.outputs['Geometry'],move.inputs['Geometry'])
    link(src.outputs['Opening'],scale.inputs['Scale'])
    link(select.outputs['Attribute'],move.inputs['Selection'])
    link(scale.outputs['Vector'],move.inputs['Offset'])
    link(move.outputs['Geometry'],out.inputs['Geometry'])
    mod = body.modifiers.new("CS2 Dental Clearance",'NODES')
    mod.node_group = tree; mod["cs2_v24_dental_space"] = True
    body.modifiers.move(len(body.modifiers)-1,0)
    drv = mod.driver_add('["'+socket.identifier+'"]').driver
    for name,typ,owner,path in (("opening",'KEY',body.data.shape_keys,jaw.path_from_id("value")),
                                ("visible",'OBJECT',skel,'["'+SHOW+'"]')):
        v = drv.variables.new(); v.name = name
        t = v.targets[0]; t.id_type = typ; t.id = owner; t.data_path = path
    drv.expression = "opening * visible"


def _prop_driver(owner, path, index, skel, prop, multiplier=None):
    fc = owner.driver_add(path) if index is None else owner.driver_add(path,index)
    drv = fc.driver
    while drv.variables:
        drv.variables.remove(drv.variables[0])
    var = drv.variables.new()
    var.name = "amount"
    var.targets[0].id = skel
    var.targets[0].data_path = '["'+prop+'"]'
    if multiplier is None:
        drv.type = 'AVERAGE'
    else:
        drv.type = 'SCRIPTED'
        drv.expression = f"{multiplier} * amount"


def personal_enamel(obj, skel):
    """Object-linked so the original and Duplicate Character can differ."""
    slot = obj.material_slots[0]
    mat = slot.material.copy() if slot.material else bpy.data.materials.new("CS2 Enamel")
    mat.name = "CS2 Enamel • " + skel.name.rsplit('/',1)[-1]
    slot.link = 'OBJECT'
    slot.material = mat
    mat.use_nodes = True
    shader = next((n for n in mat.node_tree.nodes if n.type=='BSDF_PRINCIPLED'),None)
    for i,c in enumerate((.63,.54,.425)):
        _prop_driver(mat,"diffuse_color",i,skel,BRIGHTNESS,c)
        if shader:
            _prop_driver(shader.inputs["Base Color"],"default_value",i,skel,BRIGHTNESS,c)


def _scale_group():
    tree = next((g for g in bpy.data.node_groups if g.get("cs2_v25_arch_scale")),None)
    if tree:
        return tree
    tree = bpy.data.node_groups.new("CS2 Dental Scale",'GeometryNodeTree')
    tree["cs2_v25_arch_scale"] = True
    for io in ('INPUT','OUTPUT'):
        tree.interface.new_socket(name="Geometry",in_out=io,socket_type='NodeSocketGeometry')
    socket = tree.interface.new_socket(name="Scale",in_out='INPUT',socket_type='NodeSocketFloat')
    socket.default_value = 1.
    src = tree.nodes.new('NodeGroupInput'); out = tree.nodes.new('NodeGroupOutput')
    pos = tree.nodes.new('GeometryNodeInputPosition')
    index = tree.nodes.new('GeometryNodeInputIndex')
    lower = tree.nodes.new('ShaderNodeMath'); lower.operation='GREATER_THAN'
    lower.inputs[1].default_value=ARCH_POINTS-.5
    pick = tree.nodes.new('GeometryNodeSwitch'); pick.input_type='INT'
    # Sample the midline gum attachment in the *current* jaw pose. Scaling
    # the object transform instead would use the character's object origin.
    midline = 12*6*16 + 19*8
    pick.inputs['False'].default_value = midline
    pick.inputs['True'].default_value = ARCH_POINTS + midline
    pivot = tree.nodes.new('GeometryNodeSampleIndex')
    pivot.data_type='FLOAT_VECTOR'; pivot.domain='POINT'
    rel = tree.nodes.new('ShaderNodeVectorMath'); rel.operation='SUBTRACT'
    factor = tree.nodes.new('ShaderNodeMath'); factor.operation='SUBTRACT'
    factor.inputs[1].default_value = 1.
    offset = tree.nodes.new('ShaderNodeVectorMath'); offset.operation='SCALE'
    move = tree.nodes.new('GeometryNodeSetPosition')
    link = tree.links.new
    link(index.outputs[0],lower.inputs[0]);link(lower.outputs[0],pick.inputs['Switch'])
    link(src.outputs['Geometry'],pivot.inputs['Geometry']);link(pos.outputs[0],pivot.inputs['Value'])
    link(pick.outputs['Output'],pivot.inputs['Index'])
    link(pos.outputs[0],rel.inputs[0]);link(pivot.outputs['Value'],rel.inputs[1])
    link(src.outputs['Scale'],factor.inputs[0]);link(factor.outputs[0],offset.inputs['Scale'])
    link(rel.outputs['Vector'],offset.inputs[0]);link(offset.outputs['Vector'],move.inputs['Offset'])
    link(src.outputs['Geometry'],move.inputs['Geometry']);link(move.outputs['Geometry'],out.inputs['Geometry'])
    return tree


def tune(obj, skel, frame):
    """Apply the same small vertical correction to new and legacy generated crowns."""
    if obj.get(TUNED):
        return True
    mesh = obj.data
    if (not frame or len(mesh.vertices)!=2*ARCH_POINTS or not mesh.shape_keys
            or "Lower Jaw" not in mesh.shape_keys.key_blocks or not obj.material_slots):
        return False
    if mesh.users>1:
        mesh = obj.data = mesh.copy()
    _,_,up,front,span = frame
    # The parent body and the rest dental mesh use the same bind space.
    # matrix_local can still be stale immediately after linking an object.
    rest_world = obj.parent.matrix_world @ obj.matrix_parent_inverse @ obj.matrix_basis
    to_local = (rest_world.inverted_safe() @ skel.matrix_world).to_3x3()
    vertical = to_local @ (span*up)
    opened_vertical = to_local @ (span*(up*cos(.225)+front*sin(.225)))
    keys = mesh.shape_keys
    fractions = (0.,.075,.23,.57,.84,1.)
    breaks = (0.,.236,.442,.655,.89,1.16,1.47)
    # Only soften the tip line, tapering the edit to zero at the gum.
    # Use a delta rather than rebuilding vertices or replacing artist keys.
    for lower in (False,True):
        sign = -1. if lower else 1.
        for crown in range(12):
            k = crown % 6
            t = (breaks[k]+breaks[k+1])*.5
            shift = sign*(.006*(k==2)-.006*(k==1))-.006*(1.-cos(t))
            for row,frac in enumerate(fractions[:-1]):
                first = int(lower)*ARCH_POINTS+crown*96+row*16
                # Ease the taper at the biting edge, closing the little V
                # gaps without moving the centres or widening the gumline.
                widths = [(key,(key.data[first].co-key.data[first+8].co)*.5) for key in keys.key_blocks]
                for j in range(16):
                    x = cos(j*2*pi/16)
                    tx = copysign(abs(x)**.58,x)
                    dz = shift*(1.-frac)-sign*(1.-frac)**4*tx*tx*(.012 if k==2 else .0035)
                    for key,width in widths:
                        axis = opened_vertical if lower and key.name=="Lower Jaw" else vertical
                        key.data[first+j].co += dz*axis+width*(.035*tx*(1.-frac)**3)
    # Keep Basis and the mesh's stored rest positions consistent.
    for v,p in zip(mesh.vertices,keys.reference_key.data):
        v.co = p.co
    keys.update_tag()
    if SCALE not in skel:
        skel[SCALE] = 1.
        skel.id_properties_ui(SCALE).update(min=.70,max=1.25,default=1.,precision=2,
                                           description="Size both dental arches about their gumline")
    if BRIGHTNESS not in skel:
        skel[BRIGHTNESS] = .64
        skel.id_properties_ui(BRIGHTNESS).update(min=.20,max=1.20,default=.64,precision=2,
                                                description="Adjust enamel brightness without changing the gums")
    skel.update_tag()
    bpy.context.view_layer.update()
    tree = _scale_group()
    mod = obj.modifiers.new("Teeth Scale",'NODES')
    mod.node_group = tree
    obj.modifiers.move(len(obj.modifiers)-1,0)
    socket = tree.interface.items_tree['Scale']
    _prop_driver(mod,'["'+socket.identifier+'"]',None,skel,SCALE)
    personal_enamel(obj,skel)
    obj[TUNED] = True
    return True


def ensure(body, skel, frame):
    from .cs2_face import PREFIX
    found = existing(body)
    if found:
        return found if tune(found,skel,frame) else None
    keys = body.data.shape_keys
    jaw = keys.key_blocks.get(PREFIX+"Jaw Open") if keys else None
    if not jaw:
        return None
    result = fit_arches(body,skel,frame,jaw.name)
    if not result:
        return None
    verts,opened,faces,materials,clearance = result
    mesh = bpy.data.meshes.new("CS2 Dental Arches")
    mesh.from_pydata(verts,[],faces)
    mesh.update()
    obj = bpy.data.objects.new("CS2 Teeth",mesh)
    body.users_collection[0].objects.link(obj)
    obj.parent = body
    obj[TAG] = True
    obj.hide_select = True
    mesh.materials.append(material("Enamel",(.63,.55,.45)))
    mesh.materials.append(material("Gingiva",(.16,.051,.05)))
    for p,slot in zip(mesh.polygons,materials):
        p.material_index = slot
        p.use_smooth = True
    head = obj.vertex_groups.new(name='head_0')
    head.add(list(range(len(verts))),1.,'REPLACE')
    arm = obj.modifiers.new("Follow Head",'ARMATURE')
    arm.object = skel
    obj.shape_key_add(name="Basis",from_mix=False)
    key = obj.shape_key_add(name="Lower Jaw",from_mix=False)
    for v,co in zip(key.data,opened):
        v.co = co
    drv = key.driver_add("value").driver
    drv.type = 'AVERAGE'
    t = drv.variables.new().targets[0]
    t.id_type = 'KEY'; t.id = keys; t.data_path = jaw.path_from_id("value")
    if SHOW not in skel:
        skel[SHOW] = True
        skel.id_properties_ui(SHOW).update(description="Show this agent's teeth in the viewport and render")
        # Blender 5 can evaluate the first driver against a stale armature
        # copy without this newly-created ID property, and mark it invalid.
        skel.update_tag()
        bpy.context.view_layer.update()
    # An inverted full-weight mask produces an empty mesh in both evaluation
    # modes, without disabling evaluation of the visibility driver itself.
    mask = obj.modifiers.new("Show Teeth",'MASK')
    mask.vertex_group = head.name
    drv = mask.driver_add("invert_vertex_group").driver
    var = drv.variables.new(); var.name = "visible"
    var.targets[0].id = skel; var.targets[0].data_path = '["'+SHOW+'"]'
    drv.expression = "1.0 - visible"
    socket_clearance(body,skel,jaw,clearance)
    tune(obj,skel,frame)
    return obj
