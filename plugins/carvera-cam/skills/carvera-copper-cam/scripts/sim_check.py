"""Check the toolpaths by Fusion's own simulation: its collisions, and the stock it leaves.

The API cannot run a simulation or read its stock, so this works with sim_ui.ps1,
which drives the simulation's window:

  simulate(args)     in Fusion: simulates one setup with the machine (Simulate with
                     Machine), with its Issues panel open for sim_ui.ps1 to read. A setup
                     simulated on its own starts from the whole stock.
  stop(args)         in Fusion: exits the simulation.
  export_part(args)  in Fusion: writes the machined body as an STL.
  compare(args)      anywhere: compares the stock sim_ui.ps1 saved with the part's STL.

compare is plain Python with no packages, so it runs inside Fusion (through runpy)
or outside it:

    python sim_check.py <part .stl> <stock .stl, one per setup> ...

Both files must be in the same frame and in mm: the simulation's Save Stock
writes the stock in the design's frame, and export_part() writes the part
there too.

A vertical ray through each column of a grid (pitch 0.05 mm by default) finds
where each mesh is solid along Z; the difference of the two is, per column,
the copper left that the part does not have ("left") and the copper cut away
that the part has ("overcut"). Columns that differ by more than `tol` group
into regions, reported largest first with their volume, area, deepest
difference, width, Z range and centre, in the design's frame (mm).

Only the part's footprint and `margin` round it are compared, so the stock
round an outline cut (which starts 3.175 mm out) stays out of it.
"""

import json
import math
import struct
import sys
from collections import deque


def read_stl(path):
    """Triangles of a binary or ASCII STL, as ((x, y, z), (x, y, z), (x, y, z))."""
    data = open(path, 'rb').read()
    if len(data) >= 84:
        n = struct.unpack_from('<I', data, 80)[0]
        if 84 + 50 * n == len(data):
            tris = []
            for k in range(n):
                f = struct.unpack_from('<12f', data, 84 + 50 * k)
                tris.append((f[3:6], f[6:9], f[9:12]))
            return tris
    pts = [tuple(float(v) for v in line.split()[1:4])
           for line in data.decode('ascii', 'replace').splitlines()
           if line.strip().startswith('vertex')]
    return [tuple(pts[i:i + 3]) for i in range(0, len(pts) - 2, 3)]


def write_stl(path, tris):
    """Write triangles as a binary STL (normals from the vertex order)."""
    with open(path, 'wb') as f:
        f.write(b'carvera-cam'.ljust(80, b' '))
        f.write(struct.pack('<I', len(tris)))
        for a, b, c in tris:
            u = [b[i] - a[i] for i in range(3)]
            v = [c[i] - a[i] for i in range(3)]
            n = (u[1] * v[2] - u[2] * v[1], u[2] * v[0] - u[0] * v[2], u[0] * v[1] - u[1] * v[0])
            ln = math.sqrt(sum(x * x for x in n)) or 1.0
            f.write(struct.pack('<12fH', *(x / ln for x in n), *a, *b, *c, 0))


def _clip_half(tris, axis, value, keep_below):
    """The closed mesh `tris` cut by the plane coordinate[axis] = value, the
    side below it (keep_below) or above it kept, and the cut capped, so that
    the mesh stays closed."""
    eps = 1e-9
    sign = 1.0 if keep_below else -1.0

    def d(p):  # > 0 on the side cut away
        return sign * (p[axis] - value)

    def cross(p, q):
        dp, dq = d(p), d(q)
        t = dp / (dp - dq)
        return tuple(p[i] + (q[i] - p[i]) * t for i in range(3))
    out, segs = [], []
    for tri in tris:
        ds = [d(p) for p in tri]
        if all(x <= eps for x in ds):
            out.append(tri)
            continue
        if all(x > -eps for x in ds):
            continue
        poly, cut = [], []
        for i in range(3):
            p, q = tri[i], tri[(i + 1) % 3]
            if d(p) <= eps:
                poly.append(p)
            if (d(p) <= eps) != (d(q) <= eps):
                x = cross(p, q)
                poly.append(x)
                cut.append(x)
        for k in range(1, len(poly) - 1):
            out.append((poly[0], poly[k], poly[k + 1]))
        if len(cut) == 2:
            segs.append((cut[0], cut[1]))
    # the caps: chain the cut segments into loops and fan each from its centre
    key = lambda p: tuple(round(v, 5) for v in p)
    nxt = {}
    for p, q in segs:
        nxt.setdefault(key(p), []).append(q)
        nxt.setdefault(key(q), []).append(p)
    used = set()
    for p0, q0 in segs:
        if (key(p0), key(q0)) in used:
            continue
        loop, prev, cur = [p0], p0, q0
        used.add((key(p0), key(q0))); used.add((key(q0), key(p0)))
        while key(cur) != key(p0) and len(loop) < 100000:
            loop.append(cur)
            cands = [r for r in nxt.get(key(cur), []) if (key(cur), key(r)) not in used]
            if not cands:
                break
            r = cands[0]
            used.add((key(cur), key(r))); used.add((key(r), key(cur)))
            prev, cur = cur, r
        if len(loop) < 3:
            continue
        c = tuple(sum(p[i] for p in loop) / len(loop) for i in range(3))
        fan = [(c, loop[k], loop[(k + 1) % len(loop)]) for k in range(len(loop))]
        # facing the side cut away
        area = [0.0, 0.0, 0.0]
        for a_, b_, c_ in fan:
            u = [b_[i] - a_[i] for i in range(3)]
            v = [c_[i] - a_[i] for i in range(3)]
            area[0] += u[1] * v[2] - u[2] * v[1]
            area[1] += u[2] * v[0] - u[0] * v[2]
            area[2] += u[0] * v[1] - u[1] * v[0]
        if area[axis] * sign < 0:
            fan = [(a_, c_, b_) for a_, b_, c_ in fan]
        out += fan
    return out


def _components(tris):
    """The mesh's connected pieces (triangles sharing a vertex)."""
    key = lambda p: tuple(round(v, 5) for v in p)
    parent = {}

    def find(x):
        while parent.setdefault(x, x) != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x
    for t in tris:
        ks = [key(p) for p in t]
        for k in ks[1:]:
            ra, rb = find(ks[0]), find(k)
            if ra != rb:
                parent[ra] = rb
    groups = {}
    for t in tris:
        groups.setdefault(find(key(t[0])), []).append(t)
    return list(groups.values())


def clip_to_part(args):
    """The stock a setup's simulation saved, cut off at the part's box: the
    part as the operator takes it out of the stock by snipping its tabs.

    args: stock (STL path, mm, the design's frame), out (STL path), box
    (x0, y0, x1, y1 in mm: the part's footprint), margin (mm, default 0.1:
    how far out the tabs are cut). It cuts the stock by the box's four sides,
    caps the cuts, keeps the largest piece, and prints its volume."""
    tris = read_stl(args['stock'])
    x0, y0, x1, y1 = args['box']
    m = float(args.get('margin', 0.1))
    for axis, value, below in ((0, x0 - m, False), (0, x1 + m, True),
                               (1, y0 - m, False), (1, y1 + m, True)):
        tris = _clip_half(tris, axis, value, below)
    pieces = sorted(_components(tris), key=lambda c: -abs(volume(c)))
    write_stl(args['out'], pieces[0])
    res = {'out': args['out'], 'triangles': len(pieces[0]),
           'volume_mm3': round(volume(pieces[0]), 1),
           'pieces_dropped': len(pieces) - 1,
           'bbox_mm': [round(v, 3) for v in sum(bounds(pieces[0]), ())]}
    print(json.dumps(res))
    return res


def bounds(tris):
    xs = [p[0] for t in tris for p in t]
    ys = [p[1] for t in tris for p in t]
    zs = [p[2] for t in tris for p in t]
    return (min(xs), min(ys), min(zs)), (max(xs), max(ys), max(zs))


def volume(tris):
    v = 0.0
    for a, b, c in tris:
        v += (a[0] * (b[1] * c[2] - b[2] * c[1]) - a[1] * (b[0] * c[2] - b[2] * c[0])
              + a[2] * (b[0] * c[1] - b[1] * c[0]))
    return v / 6


class Grid:
    # Column centres sit off the round numbers by an irrational fraction of the
    # pitch, so that no ray runs exactly through a mesh edge or vertex.
    def __init__(self, x0, y0, nx, ny, h):
        self.x0 = x0 + h * (0.5 + 0.0137 * math.sqrt(2))
        self.y0 = y0 + h * (0.5 + 0.0119 * math.sqrt(3))
        self.nx, self.ny, self.h = nx, ny, h

    def centre(self, i, j):
        return self.x0 + i * self.h, self.y0 + j * self.h


def column_hits(tris, g):
    """{(i, j): sorted Z where the ray up column (i, j) crosses the mesh}."""
    hits = {}
    for a, b, c in tris:
        d = (b[0] - a[0]) * (c[1] - a[1]) - (c[0] - a[0]) * (b[1] - a[1])
        if abs(d) < 1e-12:
            continue  # a wall: vertical rays miss it
        lo_i = max(0, math.ceil((min(a[0], b[0], c[0]) - g.x0) / g.h))
        hi_i = min(g.nx - 1, math.floor((max(a[0], b[0], c[0]) - g.x0) / g.h))
        lo_j = max(0, math.ceil((min(a[1], b[1], c[1]) - g.y0) / g.h))
        hi_j = min(g.ny - 1, math.floor((max(a[1], b[1], c[1]) - g.y0) / g.h))
        for i in range(lo_i, hi_i + 1):
            x = g.x0 + i * g.h
            for j in range(lo_j, hi_j + 1):
                y = g.y0 + j * g.h
                u = ((b[0] - x) * (c[1] - y) - (c[0] - x) * (b[1] - y)) / d
                v = ((c[0] - x) * (a[1] - y) - (a[0] - x) * (c[1] - y)) / d
                w = 1 - u - v
                if u < 0 or v < 0 or w < 0:
                    continue
                hits.setdefault((i, j), []).append(u * a[2] + v * b[2] + w * c[2])
    for z in hits.values():
        z.sort()
    return hits


def intervals(zs):
    """Solid spans along a column; None when the ray crossed the mesh an odd number of times."""
    if len(zs) % 2:
        return None
    return [(zs[k], zs[k + 1]) for k in range(0, len(zs), 2) if zs[k + 1] > zs[k]]


def minus(a, b):
    """Spans of a not in b."""
    out = []
    for lo, hi in a:
        cur = lo
        for blo, bhi in b:
            if bhi <= cur or blo >= hi:
                continue
            if blo > cur:
                out.append((cur, blo))
            cur = max(cur, bhi)
            if cur >= hi:
                break
        if cur < hi:
            out.append((cur, hi))
    return out


def intersect(a, b):
    """Spans in both a and b."""
    out = []
    for lo, hi in a:
        for blo, bhi in b:
            l, u = max(lo, blo), min(hi, bhi)
            if u > l:
                out.append((l, u))
    out.sort()
    return out


def regions(cells, h, tol):
    """Group columns whose difference exceeds tol, each with its size and place."""
    keep = {k: v for k, v in cells.items() if sum(hi - lo for lo, hi in v) > tol}
    seen, out = set(), []
    for start in keep:
        if start in seen:
            continue
        seen.add(start)
        group, queue = [], deque([start])
        while queue:
            i, j = queue.popleft()
            group.append((i, j))
            for n in ((i + 1, j), (i - 1, j), (i, j + 1), (i, j - 1)):
                if n in keep and n not in seen:
                    seen.add(n)
                    queue.append(n)
        # Width: twice the largest number of steps from a column to the region's edge.
        gset = set(group)
        dist = {}
        queue = deque()
        for i, j in group:
            if any(n not in gset for n in ((i + 1, j), (i - 1, j), (i, j + 1), (i, j - 1))):
                dist[(i, j)] = 1
                queue.append((i, j))
        while queue:
            i, j = queue.popleft()
            for n in ((i + 1, j), (i - 1, j), (i, j + 1), (i, j - 1)):
                if n in gset and n not in dist:
                    dist[n] = dist[(i, j)] + 1
                    queue.append(n)
        depth = [sum(hi - lo for lo, hi in keep[c]) for c in group]
        zlo = min(lo for c in group for lo, _ in keep[c])
        zhi = max(hi for c in group for _, hi in keep[c])
        out.append({'cells': group, 'volume': sum(depth) * h * h, 'area': len(group) * h * h,
                    'depth': max(depth), 'width': (2 * max(dist.values()) - 1) * h,
                    'z': (zlo, zhi)})
    out.sort(key=lambda r: -r['volume'])
    return out


def _near(cols, n):
    """The columns within n steps (sideways or diagonally) of a column in cols."""
    seen = set(cols)
    edge = list(seen)
    for _ in range(n):
        nxt = []
        for i, j in edge:
            for di in (-1, 0, 1):
                for dj in (-1, 0, 1):
                    k = (i + di, j + dj)
                    if k not in seen:
                        seen.add(k)
                        nxt.append(k)
        edge = nxt
    return seen


def compare(args):
    """Compare simulated-stock STLs with a part STL; prints and returns a JSON report.

    args: stock (a path, or a list of paths: the stock each setup's own simulation left, whose intersection is what all of them leave, since each only removes copper), part (path), pitch (mm, default 0.05), tol (mm, default 0.02: smaller differences along Z are the simulation's own accuracy), margin (mm round the part's footprint, default 1), min_volume (mm3, default 0.001) and min_width (mm, default 0.1: a region one column wide is where the two meshes facet a wall differently), below either of which a region is only counted, max_regions (default 40), and sliver_dz (mm, default 0.1), the spacing of the slices that find the slivers on the walls (_wall_slivers): every sliver taller than that, and sliver_tol (mm, default 0.08), the thinnest sliver reported: the stock Fusion's simulation saves is flat facets, which stand up to 0.07 mm inside a curved wall the toolpath cuts true (on the portaPLUTO midplate, R3 and R5 corners whose posted toolpath came within 0.014 mm).

    'slivers' lists the copper thinner than min_width, which the regions leave out: a skin on a wall, and a fin standing clear of every wall, as at a pocket's open edge; except where it lies in a listed 'left' region.
    """
    paths = args['stock'] if isinstance(args['stock'], (list, tuple)) else [args['stock']]
    stocks, part = [read_stl(p) for p in paths], read_stl(args['part'])
    h = float(args.get('pitch', 0.05))
    tol = float(args.get('tol', 0.02))
    margin = float(args.get('margin', 1.0))
    (px0, py0, pz0), (px1, py1, pz1) = bounds(part)
    (sx0, sy0, sz0), (sx1, sy1, sz1) = bounds([t for st in stocks for t in st])
    x0, y0 = px0 - margin, py0 - margin
    g = Grid(x0, y0, int(math.ceil((px1 - px0 + 2 * margin) / h)),
             int(math.ceil((py1 - py0 + 2 * margin) / h)), h)
    ph, shs = column_hits(part, g), [column_hits(st, g) for st in stocks]
    # Only columns within the margin of the part's footprint, not its whole bounding
    # box: past the outline cut, the stock round a part that is not a rectangle is left
    # by design.
    near = _near(ph, int(round(margin / h)))
    left, over, odd = {}, {}, 0
    for key in near:
        a = intervals(ph.get(key, []))
        bs = [intervals(sh.get(key, [])) for sh in shs]
        if a is None or None in bs:
            odd += 1
            continue
        b = bs[0]
        for other in bs[1:]:
            b = intersect(b, other)
        lft, ovr = minus(b, a), minus(a, b)
        if lft:
            left[key] = lft
        if ovr:
            over[key] = ovr
    min_volume = float(args.get('min_volume', 0.001))
    min_width = float(args.get('min_width', 0.1))
    max_regions = int(args.get('max_regions', 40))
    report = {
        'pitch_mm': h, 'tol_mm': tol, 'margin_mm': margin, 'min_width_mm': min_width,
        'part_volume_mm3': round(volume(part), 3),
        'stock_volumes_mm3': [round(volume(st), 3) for st in stocks],
        'part_bbox_mm': [round(v, 3) for v in (px0, py0, pz0, px1, py1, pz1)],
        'stock_bbox_mm': [round(v, 3) for v in (sx0, sy0, sz0, sx1, sy1, sz1)],
        'columns_skipped': odd,
    }
    for name, cells in (('left', left), ('overcut', over)):
        rs = regions(cells, h, tol)
        big = [r for r in rs if r['volume'] >= min_volume and r['width'] >= min_width - 1e-9]
        report[name + '_volume_mm3'] = round(sum(r['volume'] for r in rs), 4)
        report[name + '_small_regions'] = len(rs) - len(big)
        report[name + '_small_volume_mm3'] = round(sum(r['volume'] for r in rs) - sum(r['volume'] for r in big), 4)
        report[name] = []
        for r in big[:max_regions]:
            xs = [g.centre(i, j)[0] for i, j in r['cells']]
            ys = [g.centre(i, j)[1] for i, j in r['cells']]
            report[name].append({
                'volume_mm3': round(r['volume'], 4), 'area_mm2': round(r['area'], 4),
                'depth_mm': round(r['depth'], 3), 'width_mm': round(r['width'], 3),
                'z_mm': [round(r['z'][0], 3), round(r['z'][1], 3)],
                'centre_mm': [round(sum(xs) / len(xs), 2), round(sum(ys) / len(ys), 2)],
                'xy_extent_mm': [round(min(xs), 2), round(min(ys), 2), round(max(xs), 2), round(max(ys), 2)],
            })
        report[name + '_more_regions'] = max(0, len(big) - max_regions)
    # slivers on the walls: of the stock all the setups leave, so with several stocks only where each of them keeps the copper
    dz = float(args.get('sliver_dz', 0.1))
    stol = float(args.get('sliver_tol', 0.08))
    def air(x, y, z):
        # within the margin of the part's footprint, and outside the part at z
        key = (int(round((x - g.x0) / h)), int(round((y - g.y0) / h)))
        a = intervals(ph.get(key, [])) if key in near else None
        return a is not None and not any(lo - tol <= z <= hi + tol for lo, hi in a)
    per = [_wall_slivers(part, st, dz, h, stol, max(stol, min_width) + h, 0.5, air) for st in stocks]

    def overlaps(a, b, pad=0.1):
        return not (a[2] + pad < b[0] or b[2] + pad < a[0] or a[3] + pad < b[1] or b[3] + pad < a[1])
    slivers = [r for r in per[0]
               if all(any(overlaps(r['xy_extent_mm'], q['xy_extent_mm']) and
                          r['z_mm'][0] < q['z_mm'][1] and q['z_mm'][0] < r['z_mm'][1] for q in other)
                      for other in per[1:])
               and not any(overlaps(r['xy_extent_mm'], q['xy_extent_mm']) for q in report['left'])]
    report['sliver_dz_mm'], report['sliver_tol_mm'] = dz, stol
    report['slivers_volume_mm3'] = round(sum(r['volume_mm3'] for r in slivers), 4)
    report['slivers'] = slivers[:max_regions]
    report['slivers_more'] = max(0, len(slivers) - max_regions)
    print(json.dumps(report, indent=1))
    return report


def export_part(args):
    """In Fusion: write a body as a binary STL in mm, in the design's frame.

    args: path; deviation (mm, default 0.005: how far the mesh may stand off the faces);
    body (name, or '<occurrence>/<body>'), default the machined body: the
    copy in the 'carvera-cam part' component when build turned the part over, else the
    one visible solid body in the root component.
    """
    import adsk.core
    import adsk.fusion
    app = adsk.core.Application.get()
    des = adsk.fusion.Design.cast(app.activeDocument.products.itemByProductType('DesignProductType'))
    root = des.rootComponent
    body = None
    name = args.get('body')
    if name and '/' in name:
        occ, bname = name.split('/', 1)
        body = root.allOccurrences.itemByName(occ) and root.allOccurrences.itemByName(occ).bRepBodies.itemByName(bname)
    elif name:
        body = root.bRepBodies.itemByName(name)
    else:
        for occ in root.allOccurrences:
            if occ.component.name == 'carvera-cam part':
                body = next((b for b in occ.bRepBodies if b.isSolid), None)
        if body is None:
            solids = [b for b in root.bRepBodies if b.isSolid and b.isVisible]
            if len(solids) != 1:
                raise ValueError('pass body: %d visible solid bodies in the root' % len(solids))
            body = solids[0]
    if body is None:
        raise ValueError('no body %r' % name)
    em = des.exportManager
    o = em.createSTLExportOptions(body, args['path'])
    # Fusion's preset refinements scale with the body's size: High gave a 120 x 30 mm plate
    # 932 triangles, and the comparison then found full-depth rings of overcut round its
    # 3.4 mm holes that a mesh bound to 0.005 mm does not show.
    o.meshRefinement = adsk.fusion.MeshRefinementSettings.MeshRefinementCustom
    o.surfaceDeviation = float(args.get('deviation', 0.005)) / 10  # mm -> cm
    o.normalDeviation = math.radians(5)
    o.isBinaryFormat = True
    o.unitType = adsk.fusion.DistanceUnits.MillimeterDistanceUnits
    if not em.execute(o):
        raise RuntimeError('STL export failed')
    print(json.dumps({'body': body.name, 'path': args['path'], 'volume_mm3': round(body.volume * 1000, 3)}))


SIM_COMMANDS = ('IronMachineSimulation', 'IronSimulation')


def _cam():
    import adsk.cam
    import adsk.core
    app = adsk.core.Application.get()
    return app.userInterface, adsk.cam.CAM.cast(app.activeDocument.products.itemByProductType('CAMProductType'))


def simulate(args):
    """In Fusion: start Simulate with Machine on one setup, with its Issues panel open.

    args: setup (its name), or "all" for every setup together; operations (optional), names of some of a setup's operations to simulate alone, from the uncut stock, to find where an issue starts or what the stock is like before an operation; deburrs (default true), false to leave out the deburrs (2D chamfers named "Deburr..."), whose chamfers the part's model does not have, so that the stock compared with it shows every sliver they would cut away (simulation.md, "Before the deburrs").
    Read the issues one setup at a time: with several selected, Fusion warns that their work offsets differ and reports collisions with the fixture that the setups' own simulations do not have.
    Save the stock from all the setups together, which leaves the part they cut between them; ignore that simulation's issues, which only the collision checks get wrong.
    With a simulation open, Fusion refuses this script (it is not read-only): stop() that one first, in a call of its own.
    The simulation opens after the script returns; sim_ui.ps1 then reads it.
    """
    ui, cam = _cam()
    if args['setup'] == 'all':
        setups = list(cam.setups)
    else:
        setups = [cam.setups.itemByName(args['setup'])]
        if setups[0] is None:
            raise ValueError('no setup %r; setups: %s' % (args['setup'], [s.name for s in cam.setups]))
    ops = [o for s in setups for o in s.allOperations if not o.isSuppressed]
    names = args.get('operations')
    if names:
        missing = [n for n in names if n not in [o.name for o in ops]]
        if missing:
            raise ValueError('no operations %s in %s' % (missing, args['setup']))
        ops = [o for o in ops if o.name in names]
    deburrs = args.get('deburrs', True)
    if not deburrs:
        ops = [o for o in ops if not (o.strategy == 'chamfer2d' and o.name.startswith('Deburr'))]
    bad = [o.name for o in ops if not o.isToolpathValid]
    if bad:
        raise RuntimeError('generate these toolpaths first: %s' % bad)
    # Started from another workspace, as after the document is reopened in
    # Design, the command reports itself active but never opens its window
    ws = ui.workspaces.itemById('CAMEnvironment')
    if ui.activeWorkspace.id != ws.id:
        ws.activate()
    ui.activeSelections.clear()
    for x in ops if names or not deburrs else setups:
        ui.activeSelections.add(x)
    ui.commandDefinitions.itemById(SIM_COMMANDS[0]).execute()
    ui.commandDefinitions.itemById('SimulationIssues').execute()
    # An operation Fusion generated but found nothing to cut has no toolpath; the
    # simulation passes over it.
    print(json.dumps({'simulating': [s.name for s in setups],
                      'operations': len(ops),
                      'empty': [o.name for o in ops if not o.hasToolpath]}))


def stop(args):
    """In Fusion: exit the simulation, if one is open."""
    ui, _ = _cam()
    was = ui.activeCommand
    if was in SIM_COMMANDS:
        ui.commandDefinitions.itemById('SimulationStop').execute()
    print(json.dumps({'stopped': was in SIM_COMMANDS}))


def _section(tris, z):
    """The mesh cut at height z: [(x0, y0, x1, y1, nx, ny)], each segment with its triangle's outward normal in the plane (unit), from the vertex order."""
    out = []
    for a, b, c in tris:
        pts = []
        for p, q in ((a, b), (b, c), (c, a)):
            if (p[2] - z) * (q[2] - z) < 0:
                u = (z - p[2]) / (q[2] - p[2])
                pts.append((p[0] + u * (q[0] - p[0]), p[1] + u * (q[1] - p[1])))
        if len(pts) != 2:
            continue
        ux, uy, uz = b[0] - a[0], b[1] - a[1], b[2] - a[2]
        vx, vy, vz = c[0] - a[0], c[1] - a[1], c[2] - a[2]
        nx, ny = uy * vz - uz * vy, uz * vx - ux * vz
        k = math.hypot(nx, ny)
        if k < 1e-12:
            continue
        out.append((pts[0][0], pts[0][1], pts[1][0], pts[1][1], nx / k, ny / k))
    return out


def _wall_slivers(part, stock, dz, step, tol, reach, cell, air=None):
    """Copper left thinner than compare()'s grid can show: its vertical rays
    find such copper only as strips one column wide, which it counts as the
    meshes' faceting. This cuts the part and the stock at heights `dz` apart
    and walks the stock's outline every `step`. Two kinds of sliver show:
    - a skin on a wall: the stock's outline stands off the part's outline into
      the air by more than `tol` (the simulated stock's accuracy on a curved
      wall) and up to `reach` (wider is a region compare() lists);
    - a fin: the stock's outline stands farther than `reach` from every wall
      of the part at that height, where air(x, y, z) says the part has none,
      and the stock is no thicker than `reach` across there. A pass that stops
      at a pocket's open edge leaves such a fin along the edge.
    Slices dz apart meet every sliver taller than dz.
    On the portaPLUTO midplate the 6 mm end mill left a skin 0.04 to 0.07 mm
    thick in R3 corners, its own radius, the whole height of the cut.
    Returns the slivers, each with its thickness (max and mean), its height
    range, its footprint and an estimate of its volume, largest first."""
    (_, _, z0), (_, _, z1) = bounds(part)
    zs, z = [], z0 + dz * 0.5 + 0.0071
    while z < z1:
        zs.append(z)
        z += dz
    pts = []
    for z in zs:
        P = _section(part, z)
        if not P:
            continue
        buckets = {}
        for s in P:
            for i in range(int(math.floor(min(s[0], s[2]) / reach)) - 1,
                           int(math.floor(max(s[0], s[2]) / reach)) + 2):
                for j in range(int(math.floor(min(s[1], s[3]) / reach)) - 1,
                               int(math.floor(max(s[1], s[3]) / reach)) + 2):
                    buckets.setdefault((i, j), []).append(s)
        S = _section(stock, z)
        sb = {}
        for s in S if air is not None else ():
            for i in range(int(math.floor(min(s[0], s[2]) / reach)) - 1,
                           int(math.floor(max(s[0], s[2]) / reach)) + 2):
                for j in range(int(math.floor(min(s[1], s[3]) / reach)) - 1,
                               int(math.floor(max(s[1], s[3]) / reach)) + 2):
                    sb.setdefault((i, j), []).append(s)

        def across(x, y, nx, ny):
            # how thick the stock is at (x, y) on its outline, along its inward normal; None beyond `reach`
            best = None
            for s in sb.get((int(math.floor(x / reach)), int(math.floor(y / reach))), ()):
                ex, ey = s[2] - s[0], s[3] - s[1]
                den = nx * ey - ny * ex
                if abs(den) < 1e-12:
                    continue
                k = ((s[0] - x) * ey - (s[1] - y) * ex) / -den
                u = ((s[0] - x) * ny - (s[1] - y) * nx) / den
                if 1e-6 < k <= reach and -1e-9 <= u <= 1 + 1e-9 and (best is None or k < best):
                    best = k
            return best
        for x0, y0, x1, y1, snx, sny in S:
            n = max(1, int(math.hypot(x1 - x0, y1 - y0) / step))
            for k in range(n):
                t = (k + 0.5) / n
                x, y = x0 + (x1 - x0) * t, y0 + (y1 - y0) * t
                best = None
                for s in buckets.get((int(math.floor(x / reach)), int(math.floor(y / reach))), ()):
                    ex, ey = s[2] - s[0], s[3] - s[1]
                    L2 = ex * ex + ey * ey
                    u = 0.0 if L2 < 1e-18 else max(0.0, min(1.0, ((x - s[0]) * ex + (y - s[1]) * ey) / L2))
                    qx, qy = s[0] + u * ex, s[1] + u * ey
                    d = math.hypot(x - qx, y - qy)
                    if best is None or d < best[0]:
                        best = (d, (x - qx) * s[4] + (y - qy) * s[5])
                # outside the part's wall, by its outward normal: copper left
                if best is not None and tol < best[0] <= reach and best[1] > 0:
                    pts.append((x, y, z, best[0], 1.0))
                elif air is not None and (best is None or best[0] > reach) and air(x, y, z):
                    # a fin: both its faces are walked, so each counts half
                    thick = across(x, y, snx, sny)
                    if thick is not None:
                        pts.append((x, y, z, thick, 0.5))
    cells = {}
    for p in pts:
        cells.setdefault((int(math.floor(p[0] / cell)), int(math.floor(p[1] / cell))), []).append(p)
    seen, regs = set(), []
    for c0 in cells:
        if c0 in seen:
            continue
        stack, grp = [c0], []
        seen.add(c0)
        while stack:
            c = stack.pop()
            grp.extend(cells[c])
            for di in (-1, 0, 1):
                for dj in (-1, 0, 1):
                    nb = (c[0] + di, c[1] + dj)
                    if nb in cells and nb not in seen:
                        seen.add(nb)
                        stack.append(nb)
        ds = [p[3] for p in grp]
        regs.append({'thickness_max_mm': round(max(ds), 3),
                     'thickness_mean_mm': round(sum(ds) / len(ds), 3),
                     'z_mm': [round(min(p[2] for p in grp) - dz / 2, 2),
                              round(max(p[2] for p in grp) + dz / 2, 2)],
                     'xy_extent_mm': [round(min(p[0] for p in grp), 2), round(min(p[1] for p in grp), 2),
                                      round(max(p[0] for p in grp), 2), round(max(p[1] for p in grp), 2)],
                     'volume_mm3': round(sum(p[3] * p[4] for p in grp) * step * dz, 4)})
    regs.sort(key=lambda r: -r['volume_mm3'])
    return regs


if __name__ == '__main__':
    if len(sys.argv) < 3:
        sys.exit('usage: python sim_check.py <part .stl> <stock .stl> [<stock .stl> ...]')
    compare({'part': sys.argv[1], 'stock': sys.argv[2:]})
