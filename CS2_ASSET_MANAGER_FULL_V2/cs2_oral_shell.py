"""Keep an exported mouth bag attached across split glTF shading/UV vertices."""
from collections import defaultdict

import numpy as np


def matte_material():
    import bpy
    mat = next((m for m in bpy.data.materials if m.get("cs2_v23_matte")), None)
    if mat is None:
        mat = bpy.data.materials.new("CS2 Matte Mouth")
        mat["cs2_v23_matte"] = True
    mat.diffuse_color = (.038, .005, .009, 1.)
    mat.roughness = 1.
    mat.specular_intensity = 0.
    mat.use_nodes = True
    p = mat.node_tree.nodes.get("Principled BSDF")
    if p:
        p.inputs["Base Color"].default_value = mat.diffuse_color
        for name,value in (("Roughness",1.),("Specular IOR Level",0.),("Coat Weight",0.),
                           ("Metallic",0.),("Sheen Weight",0.)):
            p.inputs[name].default_value = value
    return mat


def native_bag(body, skel, frame, slots):
    """Find a recessed oral island whose entire boundary is sewn to the head.

    Match boundary *edges*, not near-coincident points: opposing lips in
    neutral pose are close but must never be welded to one another.
    """
    mesh = body.data
    keys = mesh.shape_keys
    if not frame or not slots:
        return None
    basis = keys.reference_key.data if keys else mesh.vertices
    origin, left, up, front, span = frame
    transform = skel.matrix_world.inverted_safe() @ body.matrix_world
    neighbors = defaultdict(set)
    use = defaultdict(int)
    for poly in mesh.polygons:
        if poly.material_index not in slots:
            continue
        for a, b in poly.edge_keys:
            neighbors[a].add(b)
            neighbors[b].add(a)
            use[a, b] += 1
    points = {}
    for i in neighbors:
        v = (transform @ basis[i].co - origin) / span
        points[i] = (v.dot(left), v.dot(up), v.dot(front))
    # Only candidate seam edges around the lips. Quantization is <1 micron.
    pos = {i: tuple(round(t, 5) for t in p) for i, p in points.items()}
    boundary = defaultdict(list)
    for (a, b), count in use.items():
        if count == 1:
            boundary[tuple(sorted((pos[a], pos[b])))].append((a, b))
    pending = set(neighbors)
    pieces = []
    while pending:
        seed = pending.pop()
        comp = {seed}
        todo = [seed]
        while todo:
            for j in neighbors[todo.pop()]:
                if j in pending:
                    pending.remove(j)
                    comp.add(j)
                    todo.append(j)
        if not 3 <= len(comp) <= 800:
            continue
        xs, zs, ys = zip(*(points[i] for i in comp))
        if (max(map(abs,xs))<.95 and min(zs)>-2. and max(zs)<-.37 and
                min(ys)>-1.55 and max(ys)-min(ys)>.045):
            pieces.append(comp)
        if not (min(xs) < -.17 and max(xs) > .17 and max(map(abs, xs)) < .87 and
                min(zs) > -1.85 and max(zs) < -.65 and max(ys)-min(ys) > .16):
            continue
        # Each boundary vertex must have one unambiguous counterpart outside.
        pins = defaultdict(set)
        complete = True
        for a in comp:
            for b in neighbors[a]:
                if a >= b or use[a, b] != 1:
                    continue
                matches = [(i,j) for i,j in boundary[tuple(sorted((pos[a],pos[b])))]
                           if i not in comp and j not in comp]
                if len(matches) != 1:
                    complete = False
                    break
                i,j = matches[0]
                if pos[i] != pos[a]:
                    i,j = j,i
                pins[a].add(i)
                pins[b].add(j)
            if not complete:
                break
        if not complete or len(pins) < 10 or any(len(ids) != 1 for ids in pins.values()):
            continue
        if min(ys) >= min(points[i][2] for i in pins)-.08:
            continue
        return comp, {i:next(iter(v)) for i,v in pins.items()}, neighbors
    # Source exports often split the cavity down its centre or split its rear
    # wall into a second UV island. A single piece then has no closed lip rim.
    from mathutils.bvhtree import BVHTree
    from mathutils import Vector
    verts=list(points)
    index={v:k for k,v in enumerate(verts)}
    polys=[[index[i] for i in p.vertices] for p in mesh.polygons if p.material_index in slots]
    if not pieces or not polys:
        return None
    tree=BVHTree.FromPolygons([points[i] for i in verts],polys)
    groups={}
    occult={}
    for n,comp in enumerate(pieces):
        for i in comp:
            x,z,y=points[i]
            hit=tree.ray_cast(Vector((x,z,3.)),Vector((0,0,-1.)),6.)[0]
            occult[i]=hit.z-y if hit else 0.
        if sum(occult[i]>.028 for i in comp)>=len(comp)*.77:
            groups.update((i,n) for i in comp)
    adjacent=defaultdict(set)
    for matches in boundary.values():
        gs={groups[a] for a,b in matches if a in groups}
        for g in gs:
            adjacent[g].update(gs-{g})
    todo=set(groups.values())
    while todo:
        g=todo.pop()
        group={g}
        stack=[g]
        while stack:
            more=adjacent[stack.pop()] & todo
            group.update(more); stack.extend(more); todo-=more
        comp=set().union(*(pieces[n] for n in group))
        if not 12<=len(comp)<=650:
            continue
        pairs=[]; pins={}; valid=True
        for a in comp:
            for b in neighbors[a]:
                if a>=b or use[a,b]!=1:
                    continue
                matches=[e for e in boundary[tuple(sorted((pos[a],pos[b])))] if e!=(a,b)]
                if len(matches)!=1:
                    valid=False;break
                i,j=matches[0]
                if pos[i]!=pos[a]:i,j=j,i
                for k,t in ((a,i),(b,j)):
                    if t in comp:pairs.append((k,t))
                    else:pins[k]=t
            if not valid:break
        if not valid or len(pins)<10:continue
        xs,zs,ys=zip(*(points[i] for i in pins))
        if min(xs)>-.17 or max(xs)<.17 or max(zs)-min(zs)>.46:continue
        if min(points[i][2] for i in comp)>=min(ys)-.08:continue
        for i,j in pairs:
            neighbors[i].add(j);neighbors[j].add(i)
        return comp,pins,neighbors
    return None


def seal_native_bag(body, bag):
    """Copy rim motion exactly, then extend it smoothly into the existing bag.

    Only the inner island's generated key coordinates change. The source lip,
    custom timing, topology, native expressions and texture coordinates survive.
    """
    from .cs2_face import PREFIX
    if not bag:
        return False
    comp, pins, neighbors = bag
    keys = body.data.shape_keys
    jaw = keys.key_blocks.get(PREFIX+"Jaw Open")
    if jaw is None:
        return False
    basis = keys.reference_key.data
    interior = sorted(comp - pins.keys())
    order = {i:n for n,i in enumerate(interior)}
    rim = sorted(pins)
    col = {i:n for n,i in enumerate(rim)}
    # Inverse edge length weights preserve light tessellation and irregular rings.
    mat = np.zeros((len(interior),len(interior)))
    rhs = np.zeros((len(interior),len(rim)))
    for row,i in enumerate(interior):
        for j in neighbors[i]:
            w = 1. / max(1.e-9, (basis[i].co-basis[j].co).length)
            mat[row,row] += w
            if j in order:
                mat[row,order[j]] -= w
            else:
                rhs[row,col[j]] += w
    extension = np.linalg.solve(mat,rhs) if interior else rhs
    for name in ("Jaw Open","Smile L","Smile R"):
        key = keys.key_blocks.get(PREFIX+name)
        if key is None:
            continue
        offsets = np.array([key.data[pins[i]].co-basis[pins[i]].co for i in rim])
        for i in rim:
            key.data[i].co = key.data[pins[i]].co + (basis[i].co-basis[pins[i]].co)
        for i,delta in zip(interior,extension @ offsets):
            key.data[i].co = np.asarray(basis[i].co) + delta
    # The stock bag shares the face atlas and was never meant to be exposed
    # in a wide-open pose. Keep the original lip material right up to the rim.
    mat = matte_material()
    if mat.name not in body.data.materials:
        body.data.materials.append(mat)
    slot = body.data.materials.find(mat.name)
    for poly in body.data.polygons:
        if poly.vertices[0] in comp:
            poly.material_index = slot
    keys.update_tag()
    body.data.update()
    return True


def repair(body, skel, frame):
    from .cs2_face import PREFIX, skin_slots
    keys = body.data.shape_keys
    if keys is None or PREFIX+"Jaw Open" not in keys.key_blocks:
        return False
    if any(m.type == 'NODES' and m.name.startswith("CS2 Lip Opening") for m in body.modifiers):
        return False
    bag = native_bag(body, skel, frame, skin_slots(body.data))
    if not bag:
        return False
    if body.data.users > 1:
        body.data = body.data.copy()
    if not seal_native_bag(body, bag):
        return False
    import bpy
    for old in list(body.children):
        if old.type == 'MESH' and old.get("cs2_v2_mouth_interior"):
            # Only this character's generated V2.1 backing sheet.
            data = old.data
            bpy.data.objects.remove(old, do_unlink=True)
            if not data.users:
                bpy.data.meshes.remove(data)
    return True
