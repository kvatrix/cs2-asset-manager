"""Separate the actual face from props sharing its material atlas."""
from collections import defaultdict


def brow_skin(body, skel, frame, slots):
    mesh = body.data
    basis = mesh.shape_keys.reference_key.data if mesh.shape_keys else mesh.vertices
    graph = defaultdict(set)
    for p in mesh.polygons:
        if p.material_index in slots:
            for a,b in p.edge_keys:
                graph[a].add(b)
                graph[b].add(a)
    # Do not weld islands for this search. Some CS2 lenses and frames share
    # an entire perimeter of positions with the surrounding head/mask.
    origin,left,up,front,span = frame
    to_arm = skel.matrix_world.inverted_safe() @ body.matrix_world
    pending = set(graph)
    best = set()
    best_score = 0
    while pending:
        seed = pending.pop()
        queue = [seed]
        comp = {seed}
        while queue:
            for j in graph[queue.pop()]:
                if j in pending:
                    comp.add(j)
                    queue.append(j)
                    pending.remove(j)
        if len(comp) < 45:
            continue
        nose = cheeks = forehead = 0
        for i in comp:
            v = (to_arm @ basis[i].co-origin)/span
            x,z,d = abs(v.dot(left)),v.dot(up),v.dot(front)
            nose += x < .31 and -.85 < z < -.34 and d > .28
            cheeks += .24 < x < .98 and -.96 < z < -.48 and d > -.02
            forehead += x < .94 and .08 < z < .62 and d > -.14
        if nose >= 3 and cheeks >= 3 and forehead >= 3:
            score = min(nose,60)*min(cheeks,80)*min(forehead,80)
            if score > best_score:
                best, best_score = comp, score
    fixed = {tuple(basis[i].co) for i in graph if i not in best}
    return {i for i in best if tuple(basis[i].co) not in fixed}


def isolate_brows(body, skel, frame, slots):
    from .cs2_face import PREFIX
    keys = body.data.shape_keys
    if not frame or not keys:
        return
    allowed = brow_skin(body,skel,frame,slots)
    for side in ('L','R'):
        key = keys.key_blocks.get(PREFIX+'Brow '+side)
        if key:
            ref = key.relative_key.data
            for i in set(range(len(ref)))-allowed:
                key.data[i].co = ref[i].co
    keys.update_tag()
