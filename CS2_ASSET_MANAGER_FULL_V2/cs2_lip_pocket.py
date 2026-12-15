"""A continuous cup from upper lip to lower lip, skinned with the source head."""
from collections import defaultdict
from mathutils import Vector
from mathutils.geometry import barycentric_transform
from mathutils.bvhtree import BVHTree


def recessed_faces(mesh,slots,polys,tree,pts,cols,line):
    """Only interior triangles hidden under the lip skin at rest. The replacement
    pocket takes their place; skin-atlas fragments must not stretch across it."""
    hidden=[]
    for p in mesh.polygons:
        if p.material_index not in slots or not all(i in pts for i in p.vertices):
            continue
        points=[Vector(pts[i]) for i in p.vertices]
        mid=sum(points,Vector())/len(points)
        x,z,d=mid
        h,depth=line(x)
        if not cols[0][0]-.065<x<cols[-1][0]+.065 or not -.32<z-h<.28 or not .035<depth-d<1.18:
            continue
        # Multiple samples *inside* each triangle, from front and obliquely.
        # If any sample is a visible surface, preserve the entire triangle.
        safe=True
        for v in points:
            sample=mid.lerp(v,.66)
            for dx in (-.52,0.,.52):
                view=Vector((dx,.05,1.)).normalized()
                hit=tree.ray_cast(sample+view*3.,-view,5.)[0]
                if hit is None or (hit-sample).dot(view)<.028:
                    safe=False;break
            if not safe:break
        if safe:hidden.append(p.index)
    return hidden


def clear_inner_web(body,indices):
    """Hide obsolete inner polygons on opening, without editing the source topology."""
    import bpy
    from .cs2_face import PREFIX
    if not indices or any(m.get('cs2_v23_inner_web') for m in body.modifiers if m.type=='NODES'):
        return
    attr=body.data.attributes.new("CS2 Replaced Oral Faces",'BOOLEAN','FACE')
    for i in indices:attr.data[i].value=True
    ng=bpy.data.node_groups.new("CS2 Mouth Interior Mask",'GeometryNodeTree')
    for io in ('INPUT','OUTPUT'):
        ng.interface.new_socket(name="Geometry",in_out=io,socket_type='NodeSocketGeometry')
    jaw=ng.interface.new_socket(name="Jaw Open",in_out='INPUT',socket_type='NodeSocketFloat')
    src=ng.nodes.new('NodeGroupInput');out=ng.nodes.new('NodeGroupOutput')
    named=ng.nodes.new('GeometryNodeInputNamedAttribute');named.data_type='BOOLEAN'
    named.inputs['Name'].default_value=attr.name
    test=ng.nodes.new('ShaderNodeMath');test.operation='GREATER_THAN';test.inputs[1].default_value=.0001
    combine=ng.nodes.new('FunctionNodeBooleanMath');combine.operation='AND'
    delete=ng.nodes.new('GeometryNodeDeleteGeometry');delete.domain='FACE'
    link=ng.links.new
    link(src.outputs['Geometry'],delete.inputs['Geometry']);link(src.outputs['Jaw Open'],test.inputs[0])
    link(named.outputs['Attribute'],combine.inputs[0]);link(test.outputs[0],combine.inputs[1])
    link(combine.outputs[0],delete.inputs['Selection']);link(delete.outputs['Geometry'],out.inputs['Geometry'])
    mod=body.modifiers.new("CS2 Inner Mouth Mask",'NODES');mod.node_group=ng;mod['cs2_v23_inner_web']=True
    split=next((i for i,m in enumerate(body.modifiers) if m.type=='NODES' and m.name.startswith('CS2 Lip Opening')),-1)
    body.modifiers.move(len(body.modifiers)-1,split+1)
    drv=mod.driver_add('["'+jaw.identifier+'"]').driver
    drv.type='AVERAGE';t=drv.variables.new().targets[0];t.id_type='KEY';t.id=body.data.shape_keys
    t.data_path=body.data.shape_keys.key_blocks[PREFIX+'Jaw Open'].path_from_id("value")


def rim_samples(tree, polys, pts, basis, cols, line, axes, cut_chain, cut):
    u,l,f=axes
    if cut:
        # The modifier splits this exact chain. The lower copy gets a
        # per-corner offset in addition to the body's regular Jaw Open key.
        ordered=cut_chain
        return [(basis[i].co.copy(),[(i,1.)],sign,i if sign==-1 else None)
                for sign,row in ((1,ordered),(-1,ordered[-2:0:-1])) for i in row]
    # Bind just inside the two actual lip surfaces. The overlap at the
    # opening covers irregular triangulation and sub-pixel UV splits.
    hi,lo=cols[-1][0]+.045,cols[0][0]-.045
    rows=[[],[]]
    unit=[Vector((1,0,0)),Vector((0,1,0)),Vector((0,0,1))]
    for n in range(31):
        x=lo+(hi-lo)*n/30
        z,_=line(x)
        pair=[]
        for sign in (1,-1):
            hit,_,k,_=tree.ray_cast(Vector((x,z+sign*.047,3.)),Vector((0,0,-1)),5.)
            if hit is None:break
            tri=polys[k]
            if len(tri)!=3:break
            w=barycentric_transform(hit,*(Vector(pts[i]) for i in tri),*unit)
            weights=list(zip(tri,w))
            co=sum((basis[i].co*a for i,a in weights),Vector())-.028*f
            pair.append((co,weights,sign,None))
        if len(pair)==2:
            for row,sample in zip(rows,pair):row.append(sample)
    return rows[0]+rows[1][::-1] if len(rows[0])>=7 else []


def install(body,skel,recipe):
    import bpy
    from .cs2_face import PREFIX
    from .cs2_oral_shell import matte_material
    rim,axes,cut,hidden=recipe
    if not rim:return False
    u,l,f=axes
    # Old grid liners have free left/right and bottom edges. Replace only
    # tagged helpers and only after the new skinned cup has been built.
    old=[o for o in body.children if o.get("cs2_v2_mouth_interior")]
    n=len(rim)
    center=sum((r[0] for r in rim),Vector())/n
    rings=((1.,0.,0.),(.97,.09,.05),(.86,.24,.10),(.57,.39,.075))
    coords=[center+(co-center)*radius-depth*f+sign*lift*u
            for radius,depth,lift in rings for co,weights,sign,idx in rim]
    coords.append(center-.49*f)
    faces=[]
    for row in range(len(rings)-1):
        for i in range(n):
            j=(i+1)%n
            faces.append((row*n+i,row*n+j,(row+1)*n+j,(row+1)*n+i))
    last=(len(rings)-1)*n
    faces.extend((last+i,last+(i+1)%n,len(coords)-1) for i in range(n))
    a,b,c=(coords[i] for i in faces[-1])
    if (b-a).cross(c-a).dot(f)<0:faces=[face[::-1] for face in faces]
    mesh=bpy.data.meshes.new("CS2 Lip Pocket")
    mesh.from_pydata(coords,[],faces)
    mesh.update()
    obj=bpy.data.objects.new("Mouth Interior",mesh)
    body.users_collection[0].objects.link(obj)
    obj.parent=body
    obj["cs2_v2_mouth_interior"]=True
    obj["cs2_v23_pocket"]=True
    obj.hide_select=True
    mesh.materials.append(matte_material())
    for p in mesh.polygons:p.use_smooth=True
    # Interpolate the original armature weights; do not double-parent to a bone.
    bone_names=set(skel.data.bones.keys())
    bindings=[]
    group_ids={}
    for _,samples,_,_ in rim:
        weights=defaultdict(float)
        for i,w in samples:
            for vg in body.data.vertices[i].groups:
                name=body.vertex_groups[vg.group].name
                if name in bone_names:weights[name]+=vg.weight*w
        bindings.append(weights or {"head_0":1.})
    average=defaultdict(float)
    for w in bindings:
        for name,influence in w.items():average[name]+=influence/n
    for v,weights in enumerate(bindings*len(rings)+[average]):
        for name,influence in weights.items():
            if name not in group_ids:group_ids[name]=obj.vertex_groups.new(name=name)
            group_ids[name].add([v],max(0.,min(1.,influence)),'REPLACE')
    arm=obj.modifiers.new("Follow Head",'ARMATURE')
    arm.object=skel
    extra={}
    if cut:
        for k,vec in cut[1].items():
            i=body.data.loops[k].vertex_index
            if i not in extra or vec.length_squared>extra[i].length_squared:extra[i]=vec
    src=body.data.shape_keys
    obj.shape_key_add(name="Basis",from_mix=False)
    for key in list(src.key_blocks)[1:]:
        deltas=[]
        for _,samples,_,idx in rim:
            delta=sum(((key.data[i].co-key.relative_key.data[i].co)*w for i,w in samples),Vector())
            if key.name==PREFIX+"Jaw Open" and idx in extra:delta+=extra[idx]
            deltas.append(delta)
        if max(v.length_squared for v in deltas)<1.e-16:continue
        mean=sum(deltas,Vector())/n
        target=obj.shape_key_add(name=key.name,from_mix=False)
        target.slider_min,target.slider_max=key.slider_min,key.slider_max
        for row,(radius,_,_) in enumerate(rings):
            for i,delta in enumerate(deltas):target.data[row*n+i].co+=mean.lerp(delta,radius)
        target.data[len(coords)-1].co+=mean
        drv=target.driver_add("value").driver
        drv.type='AVERAGE'
        var=drv.variables.new()
        var.targets[0].id_type='KEY'
        var.targets[0].id=src
        var.targets[0].data_path=key.path_from_id("value")
    clear_inner_web(body,hidden)
    for o in old:
        data=o.data
        bpy.data.objects.remove(o,do_unlink=True)
        if not data.users:bpy.data.meshes.remove(data)
    return True
