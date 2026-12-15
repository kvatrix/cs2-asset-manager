"""Fit the lip contact line in face coordinates; distinguish touching skin by mesh connectivity."""
from bisect import bisect_right
from collections import defaultdict
from heapq import heapify, heappop, heappush
from math import cos, exp, sin

from mathutils import Vector
from mathutils.bvhtree import BVHTree


def smooth(a, b, x):
    t = max(0., min(1., (x-a)/(b-a)))
    return t*t*(3.-2.*t)


def distances(graph, seeds):
    dist = {i: 0. for i in seeds}
    q = [(0., i) for i in seeds]
    heapify(q)
    while q:
        d, i = heappop(q)
        if d > dist[i]:
            continue
        for j, length in graph[i]:
            new = d + length
            if new < dist.get(j, 100.):
                dist[j] = new
                heappush(q, (new, j))
    return dist


def welded_path(pts, graph, cols, line):
    """Monotone chain of existing outer-surface edges in the contact groove."""
    lo,hi=cols[0][0],cols[-1][0]
    band={}
    for i,(x,z,y) in pts.items():
        if lo-.06<x<hi+.06:
            h,d=line(x)
            if abs(z-h)<.060 and abs(y-d)<.115:
                band[i]=abs(z-h)*9.+abs(y-d)*1.2
    lefts=[i for i in band if abs(pts[i][0]-lo)<.09]
    rights={i for i in band if abs(pts[i][0]-hi)<.09}
    q=[(abs(pts[i][0]-lo)*2.+band[i]*.1,i) for i in lefts]
    heapify(q)
    best={i:d for d,i in q}
    parent={}
    while q:
        d,i=heappop(q)
        if d>best[i]:continue
        if i in rights:
            chain=[i]
            while i in parent:
                i=parent[i]
                chain.append(i)
            return chain[::-1] if len(chain)>=7 else []
        for j,w in graph[i]:
            if j not in band or pts[j][0]<=pts[i][0]+.0001:continue
            nd=d+w*(.05+band[j]+band[i])
            if nd<best.get(j,100.):
                parent[j]=i
                best[j]=nd
                heappush(q,(nd,j))
    return []


def fit(mesh, basis, ids, slots, transform, frame, axes, liners, has_native=None):
    origin, left, up, front, span = frame
    u, l, f = axes
    pts = {}
    for i in ids:
        v = (transform @ basis[i].co-origin)/span
        x, z, y = v.dot(left), v.dot(up), v.dot(front)
        if abs(x)<1.5 and -2.65<z<-.40 and y>-1.6:
            pts[i] = (x, z, y)
    indices = list(pts)
    imap = {j:i for i,j in enumerate(indices)}
    polys = [p.vertices[:] for p in mesh.polygons if p.material_index in slots and
             all(i in pts for i in p.vertices)]
    if not polys:
        return {}
    tree = BVHTree.FromPolygons([pts[i] for i in indices], [[imap[i] for i in p] for p in polys])
    down = Vector((0.,0.,-1.))

    def profile(x):
        depths = []
        for j in range(105):
            z = -1.60+j*.01
            p = tree.ray_cast(Vector((x,z,3.)), down, 5.)[0]
            depths.append(p.z if p else -1.6)
        return depths

    def scores(d):
        # The lip contact is a narrow recess with BOTH upper and lower vermilion in front.
        return [min(max(d[max(0,j-8):j] or [d[j]]), max(d[j+1:j+9] or [d[j]]))-depth
                for j,depth in enumerate(d)]

    probes = [scores(profile(x)) for x in (-.09,0.,.09)]
    # On both ST6 generalist exports the moustache/nose crease is deeper
    # than the lip contact. The lips themselves are welded near z=-1.09.
    generalist=any("ctm_st6_generalist_head" in mesh.materials[s].name.lower() for s in slots)
    best = max(range(39,63) if generalist else range(20,82), key=lambda j: sum(max(s[j-2:j+3]) for s in probes)
               - .12*abs(-1.60+j*.01+1.06))
    if min(max(s[best-3:best+4]) for s in probes)<.018:
        return {}
    cols = []
    for direction in (-1,1):
        branch = []
        last = best
        quiet = 0
        for k in range(26):
            x = direction*k*.025
            d = profile(x)
            s = scores(d)
            j = max(range(max(8,last-4), min(len(d)-8,last+5)),
                    key=lambda j:s[j]-.004*abs(j-last))
            quiet = quiet+1 if s[j]<.014 else 0
            if quiet>=2 and k>=11:
                branch=branch[:-1]
                break
            branch.append((x,-1.60+j*.01, max(d[max(0,j-5):j+6])))
            last=j
        cols += branch if direction==-1 else branch[1:]
    cols.sort()
    xs=[c[0] for c in cols]

    def line(x):
        i=max(1,min(len(cols)-1,bisect_right(xs,x)))
        a,b=cols[i-1:i+1]
        t=max(0.,min(1.,(x-a[0])/(b[0]-a[0])))
        return a[1]+t*(b[1]-a[1]), a[2]+t*(b[2]-a[2])

    # Seeds are on the *outside* of each lip. A short path through air does
    # not count: propagate along edges into the rolled-in underside of each lip.
    graph=defaultdict(list)
    upper,lower=[],[]
    for i,(x,z,y) in pts.items():
        h,surface=line(x)
        dz=z-h
        if xs[0]-.14<x<xs[-1]+.14 and y>surface-.14 and .035<abs(dz)<.36:
            (upper if dz>0 else lower).append(i)
    if not upper or not lower:
        return {}
    for e in mesh.edges:
        a,b=e.vertices
        if a in pts and b in pts:
            length=sum((v-w)**2 for v,w in zip(pts[a],pts[b]))**.5
            graph[a].append((b,length))
            graph[b].append((a,length))
    du,dl=distances(graph,upper),distances(graph,lower)
    out={k:[] for k in ('Jaw Open','Smile L','Smile R')}
    # Rotate around a transverse hinge behind the mouth. Both lips begin
    # coincident in many exports; a Z-only weight would stretch the seam.
    hinge_z=line(0.)[0]+.45
    hinge_y=line(0.)[1]-1.43
    angle=.225
    moved={}
    for i,(x,z,y) in pts.items():
        side=1 if x>=0 else -1
        corner=cols[-1] if side==1 else cols[0]
        h,surface=line(x)
        width=abs(corner[0])
        dx,dz=abs(x)-width,z-h
        lateral=smooth(-.10,.23,dx)
        g=smooth(.13,-.16,dz)
        if i in du or i in dl:
            lip=smooth(-.047,.047,du.get(i,10)-dl.get(i,10))
            mix=(1.-lateral)*(1.-smooth(.16,.41,abs(dz)))
            g=g*(1.-mix)+lip*mix
        else:
            g=smooth(.05,-.05,dz)
        # Both lips share the corner. Blend their motion there, instead of
        # pulling the ends of the lower lip down into a rectangular opening.
        corner_mix=smooth(.46,1.,abs(x)/max(.2,width))*(1.-smooth(.07,.38,abs(dz)))
        g=g*(1.-corner_mix)+smooth(.22,-.16,dz)*.65*corner_mix
        g*= (1.-smooth(.70,1.25,abs(x)))*(1.-smooth(-1.79,-2.57,z))*smooth(-1.5,-.55,y)
        if g>.001:
            dy=(cos(angle)-1.)*(y-hinge_y)+sin(angle)*(z-hinge_z)
            dh=-sin(angle)*(y-hinge_y)+(cos(angle)-1.)*(z-hinge_z)
            out['Jaw Open'].append((i,g*(dh*u+dy*f)))
            moved[i]=(x,z+g*dh,y+g*dy)
        # Commissure travels up, slightly out and back. The cheek rises
        # with it; the central lip, nose and chin remain close to neutral.
        near=exp(-(dx/.29)**2-((z-corner[1])/.25)**2)
        cheek=exp(-((dx-.18)/.36)**2-((z-corner[1]-.22)/.31)**2)
        w=smooth(.02,max(.23,width*.84),abs(x))*smooth(surface-.48,surface-.10,y)
        lift=w*(.118*near+.045*cheek)
        if lift>.001:
            out['Smile L' if side==1 else 'Smile R'].append(
                (i,lift*u+w*(.066*near+.021*cheek)*side*l-w*(.048*near+.019*cheek)*f))
    # Reject a welded/painted mouth rather than publishing another chin stretch.
    opened=BVHTree.FromPolygons([moved.get(i,pts[i]) for i in indices], [[imap[i] for i in p] for p in polys])
    depths=[]
    for x in (-.16,0.,.16):
        h,depth=line(x)
        for step in (.07,.11,.15):
            ray=Vector((x,h-step,3.))
            p=opened.ray_cast(ray,down,5.)[0]
            old=tree.ray_cast(ray,down,5.)[0]
            if old:
                depths.append(old.z-(p.z if p else -2.))
    cut=None
    chain=[]
    # On a welded face the skin itself can retreat by ~0.18 eye spans.
    # Distinguish that small, nearly uniform depth change from an aperture.
    shallow=bool(depths) and max(depths)<.225
    if (generalist or shallow or len(depths)<6 or sum(v>.14 for v in depths)<5) and not (has_native and has_native()):
        chain=welded_path(pts,graph,cols,line) if liners is not None else []
        if chain:
            edges={tuple(sorted(e)):n for n,e in enumerate(edge.vertices[:] for edge in mesh.edges)}
            seam={tuple(sorted(pair)) for pair in zip(chain,chain[1:])}
            counts=defaultdict(int)
            for p in polys:
                for pair in zip(p,p[1:]+p[:1]):
                    edge=tuple(sorted(pair))
                    if edge in seam:counts[edge]+=1
            if any(counts[e]!=2 for e in seam):
                chain=[]
        if not chain:
            if generalist or len(depths)<6 or sum(v>.14 for v in depths)<5:
                out.pop('Jaw Open')
        else:
            # Distinct CORNER offsets survive Split Edges, which converts the
            # welded rim into two independent point sets only during evaluation.
            rim=set(chain[1:-1])
            xmin,xmax=pts[chain[0]][0],pts[chain[-1]][0]
            cx=[pts[i][0] for i in chain]
            def seam_height(x):
                j=max(1,min(len(cx)-1,bisect_right(cx,x)))
                t=max(0.,min(1.,(x-cx[j-1])/(cx[j]-cx[j-1])))
                return pts[chain[j-1]][1]*(1.-t)+pts[chain[j]][1]*t
            def jaw_delta(i):
                _,z,y=pts[i]
                return (((cos(angle)-1.)*(z-hinge_z)-sin(angle)*(y-hinge_y))*u+
                        ((cos(angle)-1.)*(y-hinge_y)+sin(angle)*(z-hinge_z))*f)
            def corner_share(i):
                x=pts[i][0]
                return smooth(.48,1.,abs(x)/(xmax if x>=0. else -xmin))
            jaw=dict(out['Jaw Open'])
            for i,(x,z,y) in pts.items():
                dz=z-seam_height(x)
                if xmin<=x<=xmax and abs(dz)<.25 and abs(y-line(x)[1])<.23:
                    c=corner_share(i)
                    w=(float(dz<0.)*(1.-c)+.32*c) if i not in rim else .32*c
                    t=1.-smooth(.10,.25,abs(dz))
                    jaw[i]=jaw.get(i,Vector((0,0,0)))*(1.-t)+jaw_delta(i)*(w*t)
            loops={}
            for p in mesh.polygons:
                verts=p.vertices[:]
                if not rim.intersection(verts) or not all(i in pts for i in verts):continue
                offset=sum(pts[i][1]-seam_height(pts[i][0]) for i in verts)
                if offset<0:
                    for idx,i in zip(p.loop_indices,verts):
                        if i in rim:loops[idx]=jaw_delta(i)*(1.-corner_share(i))
            if not loops:
                out.pop('Jaw Open')
            else:
                out['Jaw Open']=list(jaw.items())
                cut=([edges[e] for e in seam],loops)
    if liners is not None and 'Jaw Open' in out:
        from .cs2_lip_pocket import rim_samples, recessed_faces
        rim=rim_samples(tree,polys,pts,basis,cols,line,axes,chain,cut)
        liners.append((rim,axes,cut,recessed_faces(mesh,slots,polys,tree,pts,cols,line)))
    return out


def add_lining(body, skel, board, recipe):
    from .cs2_lip_pocket import install
    cut=recipe[2]
    if cut and not any(m.type=='NODES' and m.name.startswith("CS2 Lip Opening") for m in body.modifiers):
        add_seam_modifier(body,board,*cut)
    return install(body,skel,recipe)


def add_seam_modifier(body, board, edges, loops):
    import bpy
    mesh=body.data
    ea=mesh.attributes.new("CS2 Lip Seam",'BOOLEAN','EDGE')
    ename=ea.name
    for e in edges:ea.data[e].value=True
    ca=mesh.attributes.new("CS2 Lower Lip Offset",'FLOAT_VECTOR','CORNER')
    for i,v in loops.items():ca.data[i].vector=v
    ng=bpy.data.node_groups.new("CS2 Lip Opening",'GeometryNodeTree')
    for direction in ('INPUT','OUTPUT'):
        ng.interface.new_socket(name="Geometry",in_out=direction,socket_type='NodeSocketGeometry')
    value=ng.interface.new_socket(name="Jaw Open",in_out='INPUT',socket_type='NodeSocketFloat')
    value.min_value,value.max_value=0.,1.
    nodes=ng.nodes
    link=ng.links.new
    src=nodes.new('NodeGroupInput')
    dst=nodes.new('NodeGroupOutput')
    split=nodes.new('GeometryNodeSplitEdges')
    edge=nodes.new('GeometryNodeInputNamedAttribute')
    edge.data_type='BOOLEAN'
    edge.inputs['Name'].default_value=ename
    link(src.outputs['Geometry'],split.inputs['Mesh'])
    link(edge.outputs['Attribute'],split.inputs['Selection'])
    field=nodes.new('GeometryNodeInputNamedAttribute')
    field.data_type='FLOAT_VECTOR'
    field.inputs['Name'].default_value=ca.name
    scale=nodes.new('ShaderNodeVectorMath')
    scale.operation='SCALE'
    link(field.outputs['Attribute'],scale.inputs[0])
    link(src.outputs['Jaw Open'],scale.inputs['Scale'])
    move=nodes.new('GeometryNodeSetPosition')
    link(split.outputs['Mesh'],move.inputs['Geometry'])
    link(scale.outputs['Vector'],move.inputs['Offset'])
    switch=nodes.new('GeometryNodeSwitch')
    switch.input_type='GEOMETRY'
    link(src.outputs['Geometry'],switch.inputs['False'])
    link(move.outputs['Geometry'],switch.inputs['True'])
    link(switch.outputs['Output'],dst.inputs['Geometry'])
    # Use a compare, not an implicit float-to-bool conversion (threshold may be 0.5).
    threshold=nodes.new('ShaderNodeMath')
    threshold.operation='GREATER_THAN'
    threshold.inputs[1].default_value=0.
    link(src.outputs['Jaw Open'],threshold.inputs[0])
    link(threshold.outputs[0],switch.inputs['Switch'])
    mod=body.modifiers.new("CS2 Lip Opening",'NODES')
    mod.node_group=ng
    body.modifiers.move(len(body.modifiers)-1,0)
    drv=mod.driver_add('["'+value.identifier+'"]').driver
    var=drv.variables.new()
    var.name="amount"
    var.targets[0].id=board
    var.targets[0].data_path=board.pose.bones["Jaw Open"].path_from_id("location")+"[1]"
    drv.expression="min(max(amount,0.0),1.0)"
