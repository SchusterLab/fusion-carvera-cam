"""Toolpaths for copper parts on SchusterLab's Makera Carvera, in Autodesk Fusion.

This module runs inside Fusion's Python interpreter (through the Fusion MCP
`script` feature or a Fusion script). It encodes the lab's CAM conventions,
learned from the parts in the project 2026-01-06_smpm-sample-package-6port:

- the Carvera 3-axis machine and the Carvera post, the latest versions in the
  Carvera Community's profiles repository on GitHub;
- the skill's tools, Makera's end mills, thread mills and chamfering bit and
  McMaster-Carr's drills, in assets/carvera-tools.json (tool_library.py builds
  it), each with the feed preset "Copper" (aluminum runs the same
  program at 200% override);
- a machining strategy chosen from the stock (see _strategy): the part cut out
  of larger stock and held by four tabs that a separate "_tabs" program cuts
  last, held by its own sides in the vise, or stock of its own size; a top
  setup, and a flipped bottom setup when the bottom has work.

Entry points, each taking one dict of arguments:

    analyze(args)   recognize the part's features and print them as JSON
    build(args)     create the setups, operations and NC programs
    generate(args)  generate the toolpaths and report errors and warnings

Lengths in args are millimetres. Fusion's internal unit is the centimetre.
"""

import itertools
import json
import math
import os
import re
import time
import tomllib
import urllib.request

import adsk.cam
import adsk.core
import adsk.fusion

SKILL_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..')
# The skill's tools, from Makera and McMaster-Carr; tool_library.py builds this file.
TOOLS_FILE = os.path.join(SKILL_DIR, 'assets', 'carvera-tools.json')
# The machine and post: the newest files on the Carvera Community's main
# branch, cached so that a build without network uses the last ones fetched.
COMMUNITY_API = ('https://api.github.com/repos/Carvera-Community/Carvera_Community_Profiles'
                 '/contents/CAM_Post_Processors/Fusion360-profiles?ref=main')
COMMUNITY_POST = 'Carvera.cps'
COMMUNITY_MACHINE = re.compile(r'Makera Carvera 3-axis Community Version ([\d.]+)\.f3d$')
CACHE_DIR = os.path.join(os.environ.get('LOCALAPPDATA') or os.path.expanduser('~'),
                         'carvera-cam', 'community')
# Fusion project that holds the machine's uploaded 3D model; see _model_urn().
MODEL_PROJECT = 'carvera-cam'
PRESET_NAMES = ('Copper',)
SETUP_TAG = '(carvera-cam)'

DRILL_3175 = '3.175*7.4mm Drill (1/8")'
DRILL_D = 3.175
# a hole is drilled by a library drill from DRILL_UNDER mm under its diameter to
# DRILL_OVER mm over it: a 3.2 mm clearance hole takes T1, as the lab drills kiutra-beam's
DRILL_UNDER = 0.03
DRILL_OVER = 0.05
ENDMILL = 'Spiral O Metal 3.175*12mm'
ENDMILL_D = 3.175
# The end cut that frees a part held by its sides goes through the whole stock:
# with the 3.175 end mill where its flute reaches, else with the 6 mm one
# (conventions.md, "Setups"). (description, diameter, flute length)
END_ENDMILLS = [(ENDMILL, ENDMILL_D, 12.0), ('Spiral O Metal 6*17mm DLC', 6.0, 17.0)]
END_BREAK = 0.5  # mm the end cut goes past the stock's bottom
SIDE_STEPOVER = 0.3  # mm between the full-depth passes of a side-milled end cut
# the end mill enters copper only down a drilled hole at least half its width,
# the drill's cone included (rule TH4)
ENTRY_CONE_D = ENDMILL_D / 2
# Smaller end mills, largest first: (description, diameter, flute length).
SMALL_ENDMILLS = [
    ('Spiral O Metal 2.5*12mm', 2.5, 12.0),
    ('Spiral O Metal 2*8mm', 2.0, 8.0),
    ('Spiral O Metal 1.5*6mm', 1.5, 6.0),
    ('Spiral O Metal 1*3mm', 1.0, 3.0),
]
# matched by prefix: Fusion reads the inch mark (″) in this name differently
CHAMFER = 'Chamfering Bit - 1/8'
# Sloped faces other than the chamfers: roughed by a 3D adaptive clearing with
# the 3.175 mm end mill, leaving SLOPE_ALLOWANCE (mm), then finished by parallel
# passes of a ball end mill, build's `ball` (mm), stepping over as shown, which
# leaves scallops about 3 um (3.175 mm) and 5 um (6 mm) high. The 6 mm one is
# sold as Makera's "Two Flute Ball Nose Bit for Metal - 6mm".
BALL_ENDMILLS = {'3.175': ('Makera Metal - 3.175*10mm', 0.2),
                 '6': ('Makera Ball Endmill Metal - 6*18mm', 0.35)}
SLOPE_ALLOWANCE = 0.2
# Tools with a 6 mm shank, which the Carvera's tool changer does not take: they
# go in by hand, so they get slots from T7 up (Tools.get), and each setup runs
# them together (_fewest_changes counts a change to or from one as MANUAL_CHANGE
# changes), as early as the operations they follow allow
SHANK_6MM = {END_ENDMILLS[1][0], BALL_ENDMILLS['6'][0]}
MANUAL_CHANGE = 100
SLOPE_ROUGH = {'boundaryMode': "'selection'", 'boundaryContainment': "'outside'",
               'boundaryOffset': '0mm', 'useStockToLeave': 'true', 'simpleStockToLeave': 'true',
               'stockToLeave': '%gmm' % SLOPE_ALLOWANCE, 'optimalLoad': '0.5mm',
               'maximumStepdown': '1mm'}
# The ball's passes are bounded by where it touches the slopes, not by its
# centre (Fusion's "Contact Point Boundary", boundaryConfineTool), so it cuts
# the slopes right out to their edges and never runs past them into a tab or
# the copper beyond. A centre boundary pulled in by the passes' overrun left a
# strip of copper up to 0.4 mm thick along the edges of the portaPLUTO
# midplate's slope, and containment 'outside' took the 6 mm ball 2.95 mm into a
# tab (TB1).
SLOPE_FINISH = {'boundaryMode': "'selection'", 'boundaryContainment': "'center'",
                'boundaryConfineTool': 'true', 'boundaryOffset': '0mm'}
# Tapped holes: the lab's pre-drilling and thread-milling recipe, per thread
# size, lives in references/threads.toml, which is read on every run.
THREADS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            '..', 'references', 'threads.toml')


def _load_threads(path=THREADS_FILE):
    with open(path, 'rb') as f:
        data = tomllib.load(f)
    common = {k: data.pop(k) for k in ('drill', 'thread')}
    return common, data


THREAD_COMMON, THREAD_RECIPES = _load_threads()
# name: (modelled diameter, tap drill or None to bore, thread mill, pitch)
THREADS = {name: (r['modelled_hole'], None if 'bore' in r else r['drill'],
                  r['thread_mill'], r['pitch'])
           for name, r in THREAD_RECIPES.items()}

EPS = 1e-4  # cm


# ---------------------------------------------------------------- helpers

def _app():
    return adsk.core.Application.get()


def mm(v_cm):
    return round(v_cm * 10.0, 4)


def _normal(face):
    ok, n = face.evaluator.getNormalAtPoint(face.pointOnFace)
    return n


def _other_face(edge, face):
    ids = getattr(face, 'ids', None) or {face.tempId}  # a _Joined floor: any of its faces
    for f in edge.faces:
        if f.tempId not in ids:
            return f
    return None


def _is_vertical_cylinder(face):
    g = face.geometry
    return isinstance(g, adsk.core.Cylinder) and abs(abs(g.axis.z) - 1.0) < 1e-6


def _is_concave_cylinder(face):
    """True when the material is outside the cylinder (a hole or an inside corner)."""
    g = face.geometry
    p = face.pointOnFace
    v = g.origin.vectorTo(p)
    a = g.axis.copy()
    a.normalize()
    a.scaleBy(v.dotProduct(a))
    v.subtract(a)
    return _normal(face).dotProduct(v) < 0


def _is_full_circle_face(face):
    """Whether the cylinder goes all the way round at one of its ends: a circular
    edge there, or arcs at one height that close the circle, where several faces
    meet that end (a hole opening into sloped walls, with a slot into its side)."""
    if any(isinstance(e.geometry, adsk.core.Circle3D) for e in face.edges):
        return True
    full = 2 * math.pi * face.geometry.radius
    for z in {round(z, 5) for z in _zrange(face)}:
        if abs(sum(e.length for e in _circle_edges(face, z)) - full) < 1e-4:
            return True
    return False


def _circle_edges(face, z):
    """The cylinder's circular edges and arcs at height z (cm)."""
    return [e for e in face.edges
            if isinstance(e.geometry, (adsk.core.Circle3D, adsk.core.Arc3D))
            and abs(e.geometry.center.z - z) < EPS]


def _zrange(entity):
    bb = entity.boundingBox
    return bb.minPoint.z, bb.maxPoint.z


def _set(params, name, expression):
    p = params.itemByName(name)
    if p is None:
        raise KeyError('no CAM parameter named %r' % name)
    try:
        p.expression = expression
    except RuntimeError as e:
        raise RuntimeError('%s = %s: %s' % (name, expression, e)) from None


def _try_set(params, name, expression):
    p = params.itemByName(name)
    if p is not None:
        p.expression = expression
        return True
    return False


def _design():
    # Not products.itemByProductType: once CAM has a machine, the document also
    # holds the machine's design (Spindle, Bed, ...) as a second Design product.
    return adsk.fusion.FusionDocument.cast(_app().activeDocument).design


def _cam(create=True):
    """The document's CAM product; with create false, None when it has none yet."""
    doc = _app().activeDocument
    try:
        cam = doc.products.itemByProductType('CAMProductType')
    except RuntimeError:
        cam = None
    if cam is None and not create:
        return None
    if cam is None:
        # activating the Manufacture workspace creates the CAM product; if it is
        # already active (say after a failed script), leave it and come back
        ws = _app().userInterface.workspaces
        if _app().userInterface.activeWorkspace.id == 'CAMEnvironment':
            ws.itemById('FusionSolidEnvironment').activate()
        ws.itemById('CAMEnvironment').activate()
        cam = doc.products.itemByProductType('CAMProductType')
    return adsk.cam.CAM.cast(cam)


def _find_body(args):
    design = _design()
    # each body with its path: its name in the root component, else '<occurrence path>/<name>'
    bodies = []
    for b in design.rootComponent.bRepBodies:
        bodies.append((b.name, b))
    for occ in design.rootComponent.allOccurrences:
        if occ.component.name.startswith(VISE_PREFIX) or \
                occ.component.name in (TABS_COMPONENT, FACES_COMPONENT, PART_COMPONENT):
            continue  # the vise, tabs, face patches or turned part an earlier build added
        for b in occ.bRepBodies:
            bodies.append((occ.fullPathName.replace('+', '/') + '/' + b.name, b))
    # a body an earlier build hid behind its turned copy still counts
    bodies = [(p, b) for p, b in bodies if b.isSolid and
              (b.isVisible or b.attributes.itemByName(*HIDDEN_ATTR) is not None)]
    name = args.get('body')
    if name:
        # by path first, so that a root body named like the bodies of inserted parts is found
        bodies = [(p, b) for p, b in bodies if p == name] or \
            [(p, b) for p, b in bodies if b.name == name]
    if len(bodies) != 1:
        raise RuntimeError('expected one visible solid body%s, found %s; pass args["body"]'
                           % (' named %r' % name if name else '', [p for p, _ in bodies]))
    return bodies[0][1]


# --------------------------------------------------------------- analysis

def _thread_faces(design):
    """Map face tempId -> thread name (e.g. 'M2') for tapped holes and thread features.

    The lab models tapped holes with the Hole command's Tapped type (not modeled),
    which leaves a plain hole at the minor diameter and stores the thread on the
    hole feature. A pattern or mirror of a tapped hole copies only its faces, so a
    cylinder made by a pattern takes the thread of a tapped hole of the same radius.
    """
    out = {}
    comps = [design.rootComponent] + [o.component for o in design.rootComponent.allOccurrences]
    for comp in comps:
        radii = []  # (radius in cm, thread) of this component's tapped holes
        for hf in comp.features.holeFeatures:
            try:
                if hf.holeTapType != adsk.fusion.HoleTapTypes.TappedHoleTapType:
                    continue
                name = hf.tappedHoleInfo.threadDesignation.split('x')[0]
                # the modelled (minor) diameter, which the copies match even
                # when the hole's own faces are gone, as when a mirror of the
                # body into a new one is followed by removing the original:
                # its sideFaces then fail with "InternalValidationError : xlBody"
                radii.append((hf.holeDiameter.value / 2, name))
            except Exception:
                continue
            try:
                for f in hf.sideFaces:
                    out[f.tempId] = name
            except Exception:
                pass
        if radii:
            fs = comp.features
            for coll in (fs.rectangularPatternFeatures, fs.circularPatternFeatures,
                         fs.pathPatternFeatures, fs.mirrorFeatures):
                for pf in coll:
                    try:
                        faces = list(pf.faces)
                    except Exception:
                        continue
                    for f in faces:
                        if f.geometry.surfaceType != adsk.core.SurfaceTypes.CylinderSurfaceType:
                            continue
                        for r, name in radii:
                            if abs(f.geometry.radius - r) < 1e-5:
                                out.setdefault(f.tempId, name)
                                break
        for tf in comp.features.threadFeatures:
            try:
                name = tf.threadInfo.threadDesignation.split('x')[0]
                for f in tf.faces:
                    out[f.tempId] = name
            except Exception:
                pass
    return out


def _end_open(hole, edge, at_top):
    """Is the hole open (not floored) at this circular end edge?"""
    other = _other_face(edge, hole)
    if other is None:
        return True
    g = other.geometry
    if isinstance(g, adsk.core.Plane):
        nz = _normal(other).z
        return nz > 0.5 if at_top else nz < -0.5
    if isinstance(g, adsk.core.Cone):
        # A chamfer or countersink widens away from the hole and keeps it open;
        # a drill point narrows and closes it.
        bb = other.boundingBox
        r = hole.geometry.radius
        wider = (bb.maxPoint.x - bb.minPoint.x) / 2 > r + EPS
        return wider
    return True


def _point_angle(hole, edge):
    """The included angle (degrees) of a drill point modelled at this closed end
    of the hole: a cone narrowing away from it. None if there is none."""
    other = _other_face(edge, hole)
    if other is None or not isinstance(other.geometry, adsk.core.Cone):
        return None
    bb = other.boundingBox
    if (bb.maxPoint.x - bb.minPoint.x) / 2 > hole.geometry.radius + EPS:
        return None  # a chamfer or countersink
    return math.degrees(2 * other.geometry.halfAngle)


def _hole_ends(h, top):
    """The hole's rim where the setup's tool enters it, as the loop of the flat
    face round it, and, for a blind hole, the face at its bottom."""
    face = h['face']
    z_in, z_far = (h['z1'], h['z0']) if top else (h['z0'], h['z1'])
    rim = bottom = None
    for e in face.edges:
        if not isinstance(e.geometry, adsk.core.Circle3D):
            continue
        other = _other_face(e, face)
        if other is None:
            continue
        z = mm(e.geometry.center.z)
        if abs(z - z_in) < 1e-3:
            rim = next((lp for lp in other.loops
                        if any(c.edge.tempId == e.tempId for c in lp.coEdges)), rim)
        elif abs(z - z_far) < 1e-3 and not h['through']:
            bottom = other
    return rim, bottom


def _is_groove(face):
    """Whether a concave full cylinder is the outer wall of a groove, not a hole:
    the floor at its closed end, facing into it, has something standing up in it,
    a wall rising from one of its inner loops (a counterbore's floor has the
    smaller hole falling away from it instead). The floor is then a pocket's,
    with that island in it."""
    z0, z1 = _zrange(face)
    zm = (z0 + z1) / 2
    for e in face.edges:
        if not isinstance(e.geometry, adsk.core.Circle3D):
            continue
        w = _other_face(e, face)
        if w is None or not isinstance(w.geometry, adsk.core.Plane) or abs(_normal(w).z) < 0.99:
            continue
        zc = e.geometry.center.z
        if (zm - zc) * _normal(w).z <= 0:
            continue  # the face round the hole's open end
        rising = {r.tempId for r in _rising_edges(w)}
        if any(not lp.isOuter and any(x.tempId in rising for x in lp.edges) for lp in w.loops):
            return True
    return False


def _classify_hole(face, ztop, zbot, threads):
    g = face.geometry
    z0, z1 = _zrange(face)
    top_edges, bot_edges = _circle_edges(face, z1), _circle_edges(face, z0)
    top_open = bool(top_edges) and _end_open(face, top_edges[0], True)
    bot_open = bool(bot_edges) and _end_open(face, bot_edges[0], False)
    side = 'top' if top_open else ('bottom' if bot_open else 'none')
    closed = bot_edges if top_open and not bot_open else top_edges if bot_open and not top_open else []
    # a hole that opens into a countersink or chamfer, a cone widening away from
    # it, starts where that cone does: at the face it is cut from, not in a floor
    # (Fusion's drills and bores still take the hole's top at the cylinder's end,
    # so their heights rise by 'rise' from it)
    rise = {'top': 0.0, 'bottom': 0.0}
    for edges, at_top in ((top_edges, True), (bot_edges, False)):
        other = _other_face(edges[0], face) if edges else None
        if other is not None and isinstance(other.geometry, adsk.core.Cone) and \
                _end_open(face, edges[0], at_top):
            c0, c1 = _zrange(other)
            if at_top:
                rise['top'], z1 = mm(max(0.0, c1 - z1)), max(z1, c1)
            else:
                rise['bottom'], z0 = mm(max(0.0, z0 - c0)), min(z0, c0)
    return {
        'face': face,
        'dia': mm(2 * g.radius),
        'z0': mm(z0), 'z1': mm(z1),
        'depth': mm(z1 - z0),
        'side': side,
        'through': top_open and bot_open,
        'x': mm(g.origin.x), 'y': mm(g.origin.y),
        'thread': threads.get(face.tempId),
        'point_angle': _point_angle(face, closed[0]) if closed else None,
        'rise': rise,
    }


def _is_vertical_plane(face):
    return isinstance(face.geometry, adsk.core.Plane) and abs(_normal(face).z) < 1e-6


CORNER_CUSP = 0.05  # mm: copper an end mill may leave in an obtuse inside corner


def _sharp_inside_corner(body, w1, w2, edge):
    """Two vertical walls, flat or curved, meeting at a vertical edge: None where the corner is not concave, or the walls are tangent; else the radius (mm) of the largest end mill that leaves no more than CORNER_CUSP of copper in it, which is 0 at a corner of 120 degrees or less.
    An end mill of radius r stands r (1 / sin(a / 2) - 1) off a corner of angle a."""
    g = edge.geometry
    mid = adsk.core.Point3D.create((g.startPoint.x + g.endPoint.x) / 2,
                                   (g.startPoint.y + g.endPoint.y) / 2,
                                   (g.startPoint.z + g.endPoint.z) / 2)

    def normal(w):
        if _is_vertical_plane(w):
            return _normal(w)
        ok, n = w.evaluator.getNormalAtPoint(mid)
        return n if ok else None
    n1, n2 = normal(w1), normal(w2)
    if n1 is None or n2 is None:
        return None
    if abs(n1.dotProduct(n2)) > 0.999:
        return None
    step = 0.002  # 20 um
    p = adsk.core.Point3D.create(mid.x + step * (n1.x - n2.x), mid.y + step * (n1.y - n2.y), mid.z)
    if body.pointContainment(p) != adsk.fusion.PointContainment.PointInsidePointContainment:
        return None
    a = math.pi - math.acos(max(-1.0, min(1.0, n1.dotProduct(n2))))  # the corner's angle
    if a <= math.radians(120):
        return 0.0
    return CORNER_CUSP / (1 / math.sin(a / 2) - 1)


def _floor_corner_radius(floor, upward, body):
    """Smallest inside-corner radius of the vertical walls around a floor face (mm).

    Returns 0.0 for a sharp inside corner and None when there are no inside corners.
    Where two walls meet at an obtuse angle, the corner counts as the radius of the largest end mill that cuts it to within CORNER_CUSP (_sharp_inside_corner).
    """
    rmin = None
    fz = floor.pointOnFace.z
    walls = []
    for e in floor.edges:
        w = _other_face(e, floor)
        if w is None:
            continue
        wz0, wz1 = _zrange(w)
        if not ((upward and wz1 > fz + EPS) or (not upward and wz0 < fz - EPS)):
            continue
        walls.append(w)
        if _is_vertical_cylinder(w) and not _is_full_circle_face(w) and _is_concave_cylinder(w):
            r = mm(w.geometry.radius)
            rmin = r if rmin is None else min(rmin, r)
    wall_ids = {w.tempId for w in walls}
    # two walls meeting at an angle, flat or curved: two R3 arcs that cross, as where a fillet meets a deeper wall's arc, leave copper at their corner too (on the portaPLUTO midplate's bottom, 0.3 mm^3 where they met at 153 degrees)
    vertical = lambda w: _is_vertical_plane(w) or _is_vertical_cylinder(w)
    for w in walls:
        if not vertical(w):
            continue
        for e in w.edges:
            g = e.geometry
            if not isinstance(g, adsk.core.Line3D) or abs(g.startPoint.z - g.endPoint.z) < EPS:
                continue
            o = _other_face(e, w)
            if o is not None and o.tempId in wall_ids and vertical(o):
                r = _sharp_inside_corner(body, w, o, e)
                if r == 0.0:
                    return 0.0
                if r is not None:
                    rmin = r if rmin is None else min(rmin, r)
    return rmin


def _loop_ring(lp):
    """XY polygon (cm) of a loop, walked in co-edge order."""
    ring = []
    for pc in _loop_pieces(lp):
        n = 2 if isinstance(pc['edge'].geometry, adsk.core.Line3D) else 24
        ring += [(p.x, p.y) for p in (_point_on(pc, pc['len'] * k / n) for k in range(n))]
    return ring


def _ring_area(ring):
    return abs(sum(x1 * y2 - x2 * y1 for (x1, y1), (x2, y2) in zip(ring, ring[1:] + ring[:1]))) / 2


_SILHOUETTES = {}  # body entityToken -> (loop, ring); keeps the temporary body alive


def _silhouette_loop(body):
    """The outer loop of the part's outline seen along Z, and its XY polygon (cm).

    The outline is the union of the body's sections over its whole height (_sections).
    A flat sloped face reaches furthest out at one of its ends, which lie at the heights that union takes, so it is the whole outline, also where a pocket open to the side notches every level face's loop at its own height.
    Returns (None, None) if Fusion cannot make the union.
    """
    # a temporary body, such as the turned copy analyze works on, has no entity
    # token: key on the body's box and the sum of its vertices instead, which
    # tells a body from a copy of it turned over in the same box
    bb = body.boundingBox
    vs = [v.geometry for v in body.vertices]
    key = tuple(round(v, 5) for v in bb.minPoint.asArray() + bb.maxPoint.asArray()) + \
        tuple(round(sum(getattr(p, c) for p in vs), 4) for c in 'xyz') + (body.faces.count,)
    if key in _SILHOUETTES:
        return _SILHOUETTES[key][1:]
    union = _sections(body, bb.minPoint.z, bb.maxPoint.z)
    if union is None or union.faces.count != 1:
        return None, None
    lp = [lp for lp in union.faces.item(0).loops if lp.isOuter][0]
    _SILHOUETTES[key] = (union, lp, _loop_ring(lp))
    return lp, _SILHOUETTES[key][2]


def _outline_loop(faces):
    """The part's outline: the outer loop of its silhouette seen along Z (see
    _silhouette_loop); failing that, the outer loop of the top or bottom face
    enclosing more area, or of any other level face of the body that encloses more.

    A pocket that opens to the side notches the loop of every level face at its
    height. A level face's loop then runs round the notch, inside the part at
    other heights, and the tool cutting between the tabs along it runs into the
    part, so the silhouette comes first. A part whose top and bottom faces are
    small pads standing proud of a plate has the plate's outline as its outline.
    """
    faces = list(faces)
    if faces:
        lp, ring = _silhouette_loop(faces[0].body)
        if lp is not None:
            return lp, ring
    best = None
    if faces:
        ids = {f.tempId for f in faces}
        faces += [f for f in faces[0].body.faces if f.tempId not in ids and
                  isinstance(f.geometry, adsk.core.Plane) and abs(_normal(f).z) > 0.99]
    for f in faces:
        for lp in f.loops:
            if lp.isOuter:
                ring = _loop_ring(lp)
                area = _ring_area(ring)
                if best is None or area > best[0] + 1e-6:
                    best = (area, lp, ring)
    return (best[1], best[2]) if best else (None, None)


def _outline_polygon(faces):
    """XY polygon (cm) of the part's outline."""
    return _outline_loop(faces)[1]


def _inside(poly, x, y):
    """Even-odd point-in-polygon test."""
    inside = False
    for (x1, y1), (x2, y2) in zip(poly, poly[1:] + poly[:1]):
        if (y1 > y) != (y2 > y) and x < x1 + (y - y1) * (x2 - x1) / (y2 - y1):
            inside = not inside
    return inside


def _opens_sideways(floor, outline):
    """Where an outer edge of the floor leads out of the part's outline, if anywhere.

    Returns (x, y, dx, dy) in cm: the edge's midpoint and the unit direction out
    of the part, or None.
    """
    fev = floor.evaluator
    z = floor.pointOnFace.z
    for lp in floor.loops:
        if not lp.isOuter:
            continue
        for e in lp.edges:
            ev = e.evaluator
            ok, t0, t1 = ev.getParameterExtents()
            tm = (t0 + t1) / 2
            ok, p = ev.getPointAtParameter(tm)
            ok, d = ev.getFirstDerivative(tm)
            n = math.hypot(d.x, d.y)
            if n < 1e-9:
                continue
            for sgn in (1, -1):
                qx, qy = p.x - sgn * d.y / n * 0.05, p.y + sgn * d.x / n * 0.05
                ok, uv = fev.getParameterAtPoint(adsk.core.Point3D.create(qx, qy, z))
                if ok and fev.isParameterOnFace(uv):
                    continue  # this side is the floor itself
                if not _inside(outline, qx, qy):
                    return (p.x, p.y, -sgn * d.y / n, sgn * d.x / n)
    return None


def _steps_down(floor, upward, hole_ids):
    """Does an outer edge of the floor meet a wall that continues below it (above, for the
    bottom side)?"""
    z = floor.pointOnFace.z
    for lp in floor.loops:
        if not lp.isOuter:
            continue
        for e in lp.edges:
            w = _other_face(e, floor)
            if w is None or w.tempId in hole_ids or abs(_normal(w).z) > 0.1:
                continue
            wz0, wz1 = _zrange(w)
            if (upward and wz0 < z - EPS) or (not upward and wz1 > z + EPS):
                return True
    return False


# the number of holding tabs: four, and eight on a part whose longer side is
# this long (mm) or more, such as the 78 x 130 mm portaPLUTO midplate; build's
# "tabs" sets it
TABS_8_FROM = 100.0


def _tab_count(a, requested=None):
    if requested:
        return int(requested)
    bb = a['body'].boundingBox
    longer = max(bb.maxPoint.x - bb.minPoint.x, bb.maxPoint.y - bb.minPoint.y) * 10
    return 8 if longer >= TABS_8_FROM - 1e-6 else 4


def _tab_points(a, width, n=None):
    """Points (x, y in cm) along the tabs the layout will place, `width` cm wide."""
    faces = [f for f in (a['top_face'], a['bottom_face']) if f is not None]
    if not faces:
        return []
    pieces = _clockwise(_loop_pieces(_outline_loop(faces)[0]))
    tabs = _place_tabs(pieces, width, n or _tab_count(a), _slope_boxes(a)) or {}
    return [_point_on(pieces[i], c + width * (k / 4 - 0.5))
            for i, cs in tabs.items() for c in cs for k in range(5)]


def _tab_height(a, band, overlap, requested=None, tab_points=None, lowest=False):
    """Model Z (mm) of the tab band's centre: the mid-plane unless a side opening
    is there, beside a tab. An opening counts when it comes within an end mill's
    width of a tab: the tab is the strip of stock that wide outside the outline.
    With tab_points None, every opening counts. With tab_points, a height clear
    of every opening still comes first: a pocket open to the side is entered
    from the outline cut beside it, which goes only down to the tab band, so a
    band clear of the openings only beside the tabs leaves the others' plunges
    in uncut stock. With lowest (one side, where the tab cut comes from the top
    too), the band sits on the part's bottom, or the lowest height above it
    clear of the openings."""
    if tab_points is not None and requested is None:
        every = _tab_height(a, band, overlap, None, None, lowest)
        if every[1]:
            return every
    ztop, zbot = a['ztop'], a['zbot']
    reach = ENDMILL_D / 10 + 0.05
    openings = []
    for f in a['floors']:
        if not f.get('side_open'):
            continue
        if tab_points is not None:
            bb = [lp for lp in f['face'].loops if lp.isOuter][0].boundingBox
            if not any(bb.minPoint.x - reach <= p.x <= bb.maxPoint.x + reach and
                       bb.minPoint.y - reach <= p.y <= bb.maxPoint.y + reach
                       for p in tab_points):
                continue
        openings.append((f['z'], ztop) if f['side'] == 'top' else (zbot, f['z']))

    def clear(zc):
        lo, hi = zc - band / 2, zc + band / 2
        return all(hi <= o_lo + 1e-6 or lo >= o_hi - 1e-6 for o_lo, o_hi in openings)

    if requested is not None:
        return requested, clear(requested), openings
    if lowest:
        lo, hi = zbot + band / 2, ztop - band / 2 - overlap
        for k in range(int((hi - lo) / 0.05) + 2):
            zc = lo + k * 0.05
            if zc <= hi + 1e-6 and clear(zc):
                return round(zc, 3), True, openings
        return round(lo, 3), False, openings
    mid = (ztop + zbot) / 2
    lo, hi = zbot + band / 2 + overlap, ztop - band / 2 - overlap
    for k in range(int((hi - lo) / 0.05) + 2):
        for zc in (mid + k * 0.05, mid - k * 0.05):
            if lo - 1e-6 <= zc <= hi + 1e-6 and clear(zc):
                return round(zc, 3), True, openings
    return mid, False, openings


def _join_floors(floors):
    """Pocket floors at one height that an opening the 3.175 end mill cannot
    enter separates, such as a groove a small end mill cuts: the end mill
    cuts them as one floor, running over the opening. A closed floor joined so to one floor open to the side is
    cut with that floor's passes, which start on the outline cut's path, so it
    needs no entry hole of its own; its loops along the opening, and the open
    floor's, are left out of the floor the passes cut (see _Joined). Sets
    'group' on the open floor ({'members': the closed floors, 'patched':
    (face tempId, loop index) of the loops left out}) and 'joined' (the open
    floor) on each closed one."""
    pockets = [f for f in floors if f['role'] == 'pocket']
    root = {id(f): f for f in pockets}

    def find(f):
        while root[id(f)] is not f:
            f = root[id(f)]
        return f
    patched = set()
    for g in pockets:
        if g['side_open']:
            continue
        walls = {w.tempId for e in g['face'].edges for w in [_other_face(e, g['face'])]
                 if w is not None}
        # the floors with a loop all of whose walls go down into g
        touch = {}
        for f in pockets:
            if f is g or f['side'] != g['side'] or f['depth'] >= g['depth'] - 1e-6:
                continue
            for i, lp in enumerate(f['face'].loops):
                ws = [_other_face(e, f['face']) for e in lp.edges]
                if ws and all(w is not None and w.tempId in walls for w in ws):
                    touch.setdefault(round(f['depth'], 4), []).append((f, i))
        touch = [fl for fl in touch.values() if len({id(f) for f, _ in fl}) > 1]
        if not touch or _pocket_entry(g['face'])[0] >= TOOL_R:
            continue  # nothing to join, or the end mill cuts the opening itself
        for fl in touch:
            for f, i in fl:
                patched.add((f['face'].tempId, i))
                root[id(find(f))] = find(fl[0][0])
    groups = {}
    for f in pockets:
        groups.setdefault(id(find(f)), []).append(f)
    for grp in groups.values():
        opens = [f for f in grp if f['side_open']]
        if len(grp) < 2 or len(opens) != 1:
            continue
        members = [f for f in grp if f is not opens[0]]
        if not all((f['face'].tempId, i) in patched
                   for f in members for i, lp in enumerate(f['face'].loops) if lp.isOuter):
            continue
        ids = {f['face'].tempId for f in grp}
        opens[0]['group'] = {'members': members, 'patched': {k for k in patched if k[0] in ids}}
        for f in members:
            f['joined'] = opens[0]


class _Joined:
    """An open floor and the closed floors joined to it (see _join_floors), as
    one floor face to the functions that find a floor's walls and islands and
    sketch its passes: the faces' loops but those along the openings, the
    open floor's outer loop the floor's outer loop."""

    def __init__(self, f):
        faces = [f['face']] + [g['face'] for g in f['group']['members']]
        patched = f['group']['patched']
        self.face = faces[0]
        self.ids = {g.tempId for g in faces}
        self.key = tuple(sorted(self.ids))
        self.loops = [lp for g in faces for i, lp in enumerate(g.loops)
                      if (g.tempId, i) not in patched]
        self.edges = [e for lp in self.loops for e in lp.edges]
        self.body = faces[0].body
        self.pointOnFace = faces[0].pointOnFace
        self.evaluator = faces[0].evaluator
        self.geometry = faces[0].geometry
        self.tempId = faces[0].tempId
        self.boundingBox = faces[0].boundingBox
        self.area = sum(g.area for g in faces)


def _floor_face(f):
    """What the floor's passes cut: its face, or with closed floors joined to
    it, a _Joined of them."""
    return _Joined(f) if f.get('group') else f['face']


def analyze_body(body, design=None, threads=None):
    design = design or _design()
    if threads is None:
        threads = _thread_faces(design)
    bb = body.boundingBox
    ztop, zbot = bb.maxPoint.z, bb.minPoint.z
    holes, floors = [], []
    hole_ids = set()

    for f in body.faces:
        if _is_vertical_cylinder(f) and _is_full_circle_face(f) and _is_concave_cylinder(f):
            if _is_groove(f):
                continue
            h = _classify_hole(f, ztop, zbot, threads)
            holes.append(h)
            hole_ids.add(f.tempId)

    top_face = bot_face = None
    for f in body.faces:
        if not isinstance(f.geometry, adsk.core.Plane):
            continue
        nz = _normal(f).z
        if abs(nz) < 0.99:
            continue
        others = [_other_face(e, f) for e in f.edges]
        if others and all(o is not None and o.tempId in hole_ids for o in others):
            continue  # floor of a hole or counterbore; the bore/drill handles it
        z = f.pointOnFace.z
        up = nz > 0
        depth = (ztop - z) if up else (z - zbot)
        entry = {
            'face': f,
            'side': 'top' if up else 'bottom',
            'z': mm(z),
            'depth': mm(depth),
            'area': round(f.area * 100, 2),
            'corner_radius': _floor_corner_radius(f, up, body),
            'role': 'face' if depth < EPS else 'pocket',
        }
        floors.append(entry)
        if up and depth < EPS and (top_face is None or f.area > top_face.area):
            top_face = f
        if not up and depth < EPS and (bot_face is None or f.area > bot_face.area):
            bot_face = f

    # pockets open to the side of the part: the tool reaches them sideways, so the
    # tabs must not sit at their height
    outline = _outline_polygon([f for f in (top_face, bot_face) if f is not None])
    for fl in floors:
        fl['opening'] = None
        if fl['role'] == 'pocket' and outline is not None:
            fl['opening'] = _opens_sideways(fl['face'], outline)
        fl['side_open'] = fl['opening'] is not None
        # a shelf: a floor that steps down into a deeper pocket inside the part;
        # Fusion pockets it as one region with the deeper pocket (see _make_layout)
        fl['shelf'] = fl['role'] == 'pocket' and not fl['side_open'] and \
            _steps_down(fl['face'], fl['side'] == 'top', hole_ids)

    chamfers, sloped = _slopes(body)
    _join_floors(floors)
    _widest_tools(body, floors)
    return {
        'body': body,
        'size': [mm(bb.maxPoint.x - bb.minPoint.x), mm(bb.maxPoint.y - bb.minPoint.y),
                 mm(ztop - zbot)],
        'ztop': mm(ztop), 'zbot': mm(zbot),
        'holes': holes, 'floors': floors, 'windows': _windows(body, holes, floors),
        'side_holes': _side_holes(body),
        'chamfers': chamfers, 'sloped_faces': sloped,
        'top_face': top_face, 'bottom_face': bot_face,
    }


GAP_FIT = 0.02  # mm: how much narrower than an end mill a gap it fits may measure


def _widest_tools(body, floors):
    """Give each pocket floor its `tool`: the width (mm) of the widest end mill of the library that fits every gap between two walls of the pocket down to that floor (_cut_whole, across), or 0.0 where none does.
    The pocket is the area the part leaves empty from its face down to the floor.
    The floor's `corner_radius` covers its corners."""
    pockets = [f for f in floors if f['role'] == 'pocket']
    if not pockets:
        return
    bb = body.boundingBox
    tb = adsk.fusion.TemporaryBRepManager.get()
    whole = _sections(body, bb.minPoint.z, bb.maxPoint.z)
    outline = _loop_face([l_ for l_ in whole.faces.item(0).loops if l_.isOuter][0]) \
        if whole is not None and whole.faces.count == 1 else None
    widths = [ENDMILL_D] + [t[1] for t in SMALL_ENDMILLS]
    for f in pockets:
        f['tool'] = ENDMILL_D
    if outline is None:
        return
    for side, d in sorted({(f['side'], round(f['depth'], 4)) for f in pockets}):
        lo, hi = ((bb.maxPoint.z - d / 10, bb.maxPoint.z) if side == 'top' else
                  (bb.minPoint.z, bb.minPoint.z + d / 10))
        copper = _sections(body, lo, hi)
        empty = tb.copy(outline)
        if copper is None or not tb.booleanOperation(
                empty, copper, adsk.fusion.BooleanTypes.DifferenceBooleanType):
            continue
        found = {}
        for f in pockets:
            if f['side'] != side or abs(f['depth'] - d) > 1e-4:
                continue
            k = next((k for k in range(empty.faces.count)
                      if _face_holds(empty.faces.item(k), f['face'].pointOnFace)), None)
            if k is None:
                continue
            if k not in found:
                g = empty.faces.item(k)
                walls = _Edges((), chains=_wall_chains(g, copper))
                found[k] = next((w for w in widths if _cut_whole(
                    g, [g], copper, walls, w / 20, GAP_FIT, across=True)), 0.0)
            f['tool'] = found[k]


def _wall_chains(face, copper):
    """The walls round a flat region, as polylines (cm), their curves sampled every 0.05 mm: the pieces of its loops with copper (a flat body) behind them.
    The rest of its edge lies on the part's outline, where nothing stands."""
    e, out = 0.002, []
    for lp in face.loops:
        for pc in _loop_pieces(lp):
            p, q = _point_on(pc, pc['len'] / 2 - min(1e-3, pc['len'] / 4)), \
                _point_on(pc, pc['len'] / 2 + min(1e-3, pc['len'] / 4))
            n = math.hypot(q.x - p.x, q.y - p.y) or 1.0
            m = _point_on(pc, pc['len'] / 2)
            nx, ny = -(q.y - p.y) / n, (q.x - p.x) / n
            if _on_any(copper, m.x + nx * e, m.y + ny * e) or \
                    _on_any(copper, m.x - nx * e, m.y - ny * e):
                k = 1 if isinstance(pc['edge'].geometry, adsk.core.Line3D) else                     max(8, int(pc['len'] / 0.005))
                out.append([(v.x, v.y) for v in (_point_on(pc, pc['len'] * i / k)
                                                 for i in range(k + 1))])
    return out


def _windows(body, holes, floors):
    """The openings through the part that are not round holes: the inner loops of its outline seen along Z, the union of its sections over its whole height (_sections).
    However the walls round an opening are built, of one face's loop or of several faces', straight or stepped, it is a window where the part is empty all the way through.
    Each has its `loop` and `face`, flat at z = 0 (of the temporary body `piece`), its smallest inside corner (_loop_corner_radius), and `under`: for each setup, how deep below that face of the part the window starts, at the floor of the pocket it opens in, or 0 at the face; `z` is that height seen from the top (mm)."""
    bb = body.boundingBox
    tb = adsk.fusion.TemporaryBRepManager.get()
    whole = _sections(body, bb.minPoint.z, bb.maxPoint.z)
    out = []
    for face in (whole.faces if whole is not None else []):
        for lp in face.loops:
            piece = None if lp.isOuter else _loop_face(lp)
            if piece is None or _is_hole(piece.faces.item(0), holes):
                continue
            f = piece.faces.item(0)
            out.append({'piece': piece, 'face': f, 'loop': [l_ for l_ in f.loops if l_.isOuter][0],
                        'corner_radius': _loop_corner_radius(f.loops.item(0)),
                        'under': {'top': 0.0, 'bottom': 0.0}})
    if not out:
        return out
    outline = _loop_face([l_ for l_ in whole.faces.item(0).loops if l_.isOuter][0]) \
        if whole.faces.count == 1 else None
    for side in ('top', 'bottom'):
        left = list(out)
        for d in sorted({round(f['depth'], 4) for f in floors
                         if f['side'] == side and f['role'] == 'pocket'}, reverse=True):
            if not left or outline is None:
                break
            lo, hi = ((bb.maxPoint.z - d / 10, bb.maxPoint.z) if side == 'top' else
                      (bb.minPoint.z, bb.minPoint.z + d / 10))
            empty = tb.copy(outline)
            copper = _sections(body, lo, hi)
            if copper is not None and not tb.booleanOperation(
                    empty, copper, adsk.fusion.BooleanTypes.DifferenceBooleanType):
                continue
            for w in list(left):
                # the deepest floor at which the empty area round the window is wider than the window: the pocket it opens in
                if any(_face_holds(g, w['face'].pointOnFace) and
                       g.area > w['face'].area * (1 + 1e-6) + 1e-8 for g in empty.faces):
                    w['under'][side] = d
                    left.remove(w)
    for w in out:
        w['z'] = round(mm(bb.maxPoint.z) - w['under']['top'], 4)
        w['depth'] = round(w['z'] - mm(bb.minPoint.z), 4)
    return out


def _loop_corner_radius(loop):
    """The smallest inside corner (mm) of the walls round an opening, for an end mill inside it: the radius of an arc that curves round the opening, 0 where two walls meet at 120 degrees or less or a wall is neither straight nor round, and at a wider angle the radius of the largest end mill that leaves no more than CORNER_CUSP there (_sharp_inside_corner); None with none."""
    pcs = _clockwise(_loop_pieces(loop))  # the opening on the right
    rmin = None

    def low(r):
        return r if rmin is None else min(rmin, r)

    def heading(pc, s):
        d = min(1e-3, pc['len'] / 4)
        p, q = _point_on(pc, max(0.0, s - d)), _point_on(pc, min(pc['len'], s + d))
        n = math.hypot(q.x - p.x, q.y - p.y) or 1.0
        return (q.x - p.x) / n, (q.y - p.y) / n
    for i, pc in enumerate(pcs):
        g = pc['edge'].geometry
        if isinstance(g, (adsk.core.Arc3D, adsk.core.Circle3D)):
            m = _point_on(pc, pc['len'] / 2)
            tx, ty = heading(pc, pc['len'] / 2)
            if (g.center.x - m.x) * ty - (g.center.y - m.y) * tx > 0:  # its centre on the right
                rmin = low(mm(g.radius))
        elif not isinstance(g, adsk.core.Line3D):
            return 0.0
        (ax, ay), (bx, by) = heading(pc, pc['len']), heading(pcs[(i + 1) % len(pcs)], 0.0)
        if ax * by - ay * bx > -0.02:
            continue  # the walls run on smoothly, or the corner points into the opening
        a = math.acos(max(-1.0, min(1.0, -(ax * bx + ay * by))))  # the corner's angle
        if a <= math.radians(120):
            return 0.0
        rmin = low(CORNER_CUSP / (1 / math.sin(a / 2) - 1))
    return rmin


def _side_holes(body):
    """Holes whose axis does not run along Z, such as holes into the part's sides:
    no tool reaches them from the top or the bottom. One entry per hole, at the
    middle of its axis, with the axis's direction."""
    out = {}
    for f in body.faces:
        g = f.geometry
        if not isinstance(g, adsk.core.Cylinder) or abs(g.axis.z) > 0.99 or                 not _is_concave_cylinder(f):
            continue
        a = g.axis.copy()
        a.normalize()
        # the face's extent along its axis, from points on its edges
        ts, o = [], g.origin
        for e in f.edges:
            for q in (e.startVertex, e.endVertex):
                if q is not None:
                    ts.append(o.vectorTo(q.geometry).dotProduct(a))
        if not ts:
            continue
        t = (min(ts) + max(ts)) / 2
        c = [o.x + a.x * t, o.y + a.y * t, o.z + a.z * t]
        key = (round(g.radius * 200), round(c[0] * 100), round(c[1] * 100), round(c[2] * 100))
        if key not in out:
            out[key] = {'dia': mm(2 * g.radius), 'at': [mm(v) for v in c],
                        'axis': [round(v, 3) for v in (a.x, a.y, a.z)]}
    return list(out.values())


def _slope_of(face):
    """A face's slope from level in degrees, for a flat face or a cone about Z
    neither level nor upright; else None."""
    g = face.geometry
    if isinstance(g, adsk.core.Plane):
        n = g.normal.copy()
        n.normalize()
        if 0.01 <= abs(n.z) <= 0.99:
            return math.degrees(math.acos(min(1.0, abs(n.z))))
    elif isinstance(g, adsk.core.Cone):
        ax = g.axis.copy()
        ax.normalize()
        if abs(ax.z) > 0.999 and 0.5 < math.degrees(g.halfAngle) < 89.5:
            return 90.0 - math.degrees(g.halfAngle)
    return None


def _is_level(face):
    g = face.geometry
    return isinstance(g, adsk.core.Plane) and abs(g.normal.z) > 0.99


def _is_upright(face, at):
    ok, n = face.evaluator.getNormalAtPoint(at)
    return ok and abs(n.z) < 0.01


def _slopes(body):
    """The sloped faces (see _slope_of) of the part, as (chamfers, others).

    A chamfer is a 45-degree face, flat or a cone about Z such as a countersink,
    that a level face meets along its edge on the side it faces (up for 'top',
    down for 'bottom') and upright walls along its far edge, no wider than the
    chamfering bit reaches (CHAMFER_REACH less its least tip offset): the
    chamfering bit cuts it. Each chamfer has its face, side, width (mm, as deep
    as it is wide) and its edges' tempIds. The others, which nothing cuts, have a
    point on them, their area and slope. A cone at a drill point meets no level
    face, so it is neither."""
    chamfers, others = [], []
    for f in body.faces:
        slope = _slope_of(f)
        if slope is None:
            continue
        g = f.geometry
        z0, z1 = _zrange(f)
        ok, n = f.evaluator.getNormalAtPoint(f.pointOnFace)
        side = 'top' if n.z > 0 else 'bottom'
        near, far = (z1, z0) if side == 'top' else (z0, z1)
        meets_level, far_upright, far_edges = False, True, 0
        for e in f.edges:
            other = [h for h in e.faces if h != f]
            if not other:
                continue
            ez0, ez1 = _zrange(e)
            if ez1 - ez0 > 1e-4:
                continue  # an edge down the slope, such as a corner between two chamfers
            if abs(ez0 - near) < 1e-4 and _is_level(other[0]):
                meets_level = True
            elif abs(ez0 - far) < 1e-4:
                far_edges += 1
                ok, t0, t1 = e.evaluator.getParameterExtents()
                ok, pt = e.evaluator.getPointAtParameter((t0 + t1) / 2)
                far_upright = far_upright and _is_upright(other[0], pt)
        if isinstance(g, adsk.core.Cone) and not meets_level:
            continue  # a drill point, cut by its drill
        width = mm(z1 - z0)
        if abs(slope - 45.0) <= CHAMFER_ANGLE_TOL and meets_level and far_edges and                 far_upright and width <= CHAMFER_REACH - CHAMFER_TIP_MIN + 1e-6:
            chamfers.append({'face': f, 'side': side, 'width': width,
                             'z0': mm(z0), 'z1': mm(z1),
                             'edges': {e.tempId for e in f.edges}})
            continue
        c = f.pointOnFace
        others.append({'at': [mm(c.x), mm(c.y), mm(c.z)], 'area_mm2': round(f.area * 100, 2),
                       'slope_deg': round(slope, 1), 'width_mm': width,
                       'face': f, 'side': side})
    return chamfers, others


def _tap_candidate(dia):
    for name, (d, _, _, _) in THREADS.items():
        if abs(dia - d) < 0.03:
            return name
    return None


def _strip(feat):
    return {k: v for k, v in feat.items()
            if k not in ('face', 'loop', 'body', 'opening', 'piece', 'group', 'joined')}


def _feature_counts(a):
    """Features machined from each face: pocket floors and blind holes. Through
    holes and windows are cut from either side, so they count for neither."""
    n = {'top': 0, 'bottom': 0}
    for f in a['floors']:
        if f['role'] == 'pocket':
            n[f['side']] += 1
    for h in a['holes']:
        if not h['through'] and h['side'] in n:
            n[h['side']] += 1
    return n


# The part's face to machine first, as the top: the design's axis whose positive or
# negative direction the part is turned to face up, as (rotation axis, angle) about
# the body's centre. '-Z' turns the part over about X; '+X' and '-X' turn it a
# quarter about Y, '+Y' and '-Y' a quarter about X.
TOPS = {'+Z': None, '-Z': ((1, 0, 0), math.pi),
        '+X': ((0, 1, 0), -math.pi / 2), '-X': ((0, 1, 0), math.pi / 2),
        '+Y': ((1, 0, 0), math.pi / 2), '-Y': ((1, 0, 0), -math.pi / 2)}


def _top_matrix(body, top):
    """The turn about the body's centre that brings the design's face `top` (a key
    of TOPS) up: for '-Z', half a turn about X, so the bottom face becomes the top."""
    m = adsk.core.Matrix3D.create()
    if TOPS[top] is None:
        return m
    axis, angle = TOPS[top]
    bb = body.boundingBox
    c = adsk.core.Point3D.create(*[(p + q) / 2 for p, q in
                                   zip(bb.minPoint.asArray(), bb.maxPoint.asArray())])
    m.setToRotation(angle, adsk.core.Vector3D.create(*axis), c)
    return m


def _turned_axes(top):
    """For each axis of the part turned so that `top` faces up, the design's axis it
    runs along: 'x', 'y' or 'z' (the sign is dropped)."""
    return {'+Z': 'xyz', '-Z': 'xyz', '+X': 'zyx', '-X': 'zyx',
            '+Y': 'xzy', '-Y': 'xzy'}[top]


def _quarter_matrix(body, sign=1):
    """A quarter turn about the Z axis through the body's centre: the part's X
    and Y swap, so that the side to grip lies across the vise's jaws. sign 1
    turns it anticlockwise seen from above, -1 clockwise, which puts the part's
    ends the other way round along the stock (build "quarter_turn")."""
    bb = body.boundingBox
    c = adsk.core.Point3D.create(*[(p + q) / 2 for p, q in
                                   zip(bb.minPoint.asArray(), bb.maxPoint.asArray())])
    m = adsk.core.Matrix3D.create()
    m.setToRotation(sign * math.pi / 2, adsk.core.Vector3D.create(0, 0, 1), c)
    return m


def _turned_threads(body, turned, m, threads):
    """The thread map of `turned` (body moved by m): each threaded face of body
    matched to the turned body's face on the same cylinder."""
    out = {}
    cyls = [f for f in turned.faces if isinstance(f.geometry, adsk.core.Cylinder)]
    for f in body.faces:
        name = threads.get(f.tempId)
        if name is None or not isinstance(f.geometry, adsk.core.Cylinder):
            continue
        g = f.geometry
        a = g.axis.copy()
        a.normalize()
        # the face's ends along its axis, from points on its edges, moved by m
        ts = [g.origin.vectorTo(q.geometry).dotProduct(a)
              for e in f.edges for q in (e.startVertex, e.endVertex) if q is not None]
        if not ts:
            continue
        ends = []
        for t in (min(ts), max(ts)):
            p = adsk.core.Point3D.create(g.origin.x + a.x * t, g.origin.y + a.y * t,
                                         g.origin.z + a.z * t)
            p.transformBy(m)
            ends.append(p)
        (x0, y0, z0), (x1, y1, z1) = [q.asArray() for q in ends]
        if math.hypot(x1 - x0, y1 - y0) > EPS:
            continue  # turned off Z: a hole into the side, which nothing cuts
        z0, z1 = min(z0, z1), max(z0, z1)
        for t in cyls:
            tz0, tz1 = _zrange(t)
            if abs(t.geometry.radius - g.radius) < EPS and                     math.hypot(t.geometry.origin.x - x0, t.geometry.origin.y - y0) < EPS and                     abs(tz0 - z0) < EPS and abs(tz1 - z1) < EPS:
                out[t.tempId] = name
    return out


def _top_arg(args):
    """args['top'], a key of TOPS, or None to choose."""
    if 'flip' in args:
        raise RuntimeError('"flip" is gone: pass "top": "-Z" to machine the bottom face first, '
                           'or "+Z" for the top')
    top = args.get('top')
    if top is not None:
        top = str(top).upper()
        if top in ('X', 'Y', 'Z'):
            top = '+' + top
        if top not in TOPS:
            raise RuntimeError('"top" must be one of %s' % ', '.join(TOPS))
    return top


def _machined_body(args, design, make, quarter=False):
    """The body the setups machine, its analysis, the design's face machined first
    as the top (a key of TOPS), and the feature counts per face.

    args['top'] names that face. Without it, the face with more features is
    machined first: when the design's bottom face has more (see _feature_counts),
    the part is turned over. With quarter, it is also
    given a quarter turn about Z, quarter (1 or -1) giving its
    direction (see _quarter_matrix). With make, a body in the
    root component of a parametric design is turned in place by a Move feature
    named TURN_FEATURE, which the next build deletes (_delete_previous), turning
    it back. Fusion's 2D chamfer fails with "an unexpected error" on every face
    when the setup's model is any copy of the body, made by a base feature or by
    Copy/Paste, so the setups must machine the design's own body. Any other body
    has the moved copy added to the design in PART_COMPONENT and the design's
    body hidden behind it (the next build shows it again), and is not deburred.
    Without make, the copy is a temporary body, for analyze. The counts are
    those of the turned part's top and bottom faces.
    """
    body = _find_body(args)
    turn = design.attributes.itemByName(*TURN_ATTR)
    if not make and turn is not None and \
            any(f.name == TURN_FEATURE for f in design.rootComponent.features.moveFeatures):
        # an earlier build turned the design's body in place: analyze the body as
        # designed, a temporary copy turned back
        back = adsk.core.Matrix3D.create()
        back.setWithArray(json.loads(turn.value))
        back.invert()
        tb = adsk.fusion.TemporaryBRepManager.get()
        body = tb.copy(body)
        tb.transform(body, back)
    top = _top_arg(args)
    if top is None:
        a = analyze_body(body, design)
        n = _feature_counts(a)
        top = '-Z' if n['bottom'] > n['top'] else '+Z'
        if top == '-Z':
            n = {'top': n['bottom'], 'bottom': n['top']}
    else:
        a = n = None
    if top == '+Z' and not quarter:
        if a is None:
            a = analyze_body(body, design)
            n = _feature_counts(a)
        return body, a, top, n
    m = _top_matrix(body, top)
    if quarter:
        m.transformBy(_quarter_matrix(body, quarter))
    tb = adsk.fusion.TemporaryBRepManager.get()
    temp = tb.copy(body)
    tb.transform(temp, m)
    threads = _thread_faces(design)
    root = design.rootComponent
    if make and body.assemblyContext is None and \
            design.designType == adsk.fusion.DesignTypes.ParametricDesignType:
        col = adsk.core.ObjectCollection.create()
        col.add(body)
        mi = root.features.moveFeatures.createInput2(col)
        mi.defineAsFreeMove(m)
        mv = root.features.moveFeatures.add(mi)
        mv.name = TURN_FEATURE
        # the turn, for analyze to undo while the body stays turned
        design.attributes.add(TURN_ATTR[0], TURN_ATTR[1], json.dumps(list(m.asArray())))
        turned = mv.bodies.item(0)
        # a move keeps every face's tempId, so the thread map still applies
        ta = analyze_body(turned, design, {k: v for k, v in threads.items()
                                           if any(f.tempId == k for f in turned.faces)})
        return turned, ta, top, _feature_counts(ta)
    if make:
        occ = root.occurrences.addNewComponent(adsk.core.Matrix3D.create())
        comp = occ.component
        comp.name = PART_COMPONENT
        if design.designType == adsk.fusion.DesignTypes.ParametricDesignType:
            bf = comp.features.baseFeatures.add()
            bf.startEdit()
            comp.bRepBodies.add(temp, bf)
            bf.finishEdit()
        else:
            comp.bRepBodies.add(temp)
        turned = occ.bRepBodies.item(0)  # in the root's context, as the setups need it
        turned.name = body.name + ' (%s)' % ' and '.join(
            w for w, on in (('turned over', top == '-Z'),
                            ('%s face up' % top, top not in ('+Z', '-Z')),
                            ('quarter-turned', quarter)) if on)
        body.attributes.add(HIDDEN_ATTR[0], HIDDEN_ATTR[1], '1')
        body.isLightBulbOn = False
    else:
        turned = temp
    ta = analyze_body(turned, design, _turned_threads(body, turned, m, threads))
    return turned, ta, top, _feature_counts(ta)


def analyze(args=None):
    """Print the recognized features of the part as JSON.

    When the part is to be turned over (see _machined_body), the features are
    those of the turned part: its top is the design's bottom face, and y and z
    are mirrored about the part's centre.
    """
    args = args or {}
    body, a, top, counts = _machined_body(args, _design(), False)
    groups = {}
    for h in a['holes']:
        key = (h['dia'], h['side'], h['through'], round(h['depth'], 2), h['thread'])
        g = groups.setdefault(key, dict(_strip(h), count=0, at=[]))
        g['count'] += 1
        g['at'].append([h['x'], h['y']])
        g['tap_candidate'] = h['thread'] or _tap_candidate(h['dia'])
    out = {
        'body': _find_body(args).name,
        'top': top,
        'turned_over': top == '-Z',
        'features_per_face': counts,
        'size_mm': a['size'],
        'ztop': a['ztop'], 'zbot': a['zbot'],
        'holes': list(groups.values()),
        'floors': [_strip(f) for f in a['floors']],
        'windows': [_strip(w) for w in a['windows']],
        'side_holes': a['side_holes'],
        'chamfers': [{k: v for k, v in _strip(c).items() if k != 'edges'} for c in a['chamfers']],
        'sloped_faces': [_strip(s) for s in a['sloped_faces']],
        'tab_z': _tab_height(a, min(1.0, 0.4 * a['size'][2]), min(0.5, 0.2 * a['size'][2]),
                             tab_points=_tab_points(a, 0.5))[0],
        # with one side: the tab band on the part's bottom (see _strategy)
        'tab_z_one_sided': _tab_height(a, min(1.0, 0.4 * a['size'][2]),
                                       min(0.5, 0.2 * a['size'][2]),
                                       tab_points=_tab_points(a, 0.5), lowest=True)[0],
        'has_top_face': a['top_face'] is not None,
        'has_bottom_face': a['bottom_face'] is not None,
    }
    print(json.dumps(out, indent=1))
    return out


# ------------------------------------------------------------- libraries

class Tools:
    """The skill's tools from TOOLS_FILE, numbered into Carvera ATC slots."""

    def __init__(self):
        with open(TOOLS_FILE, encoding='utf-8') as f:
            # escaped to ASCII: createFromJson garbles other characters, such as
            # the ″ in the chamfering bit's name
            lib = adsk.cam.ToolLibrary.createFromJson(json.dumps(json.load(f)))
        self.by_desc = {}
        for t in lib:
            self.by_desc.setdefault(t.parameters.itemByName('tool_description').value.value, t)
        self.slots = {}   # key -> (tool, preset)
        self.order = []

    def has(self, desc):
        return desc in self.by_desc

    def drills(self):
        """(description, diameter, flute length) of each drill, by diameter."""
        out = []
        for d, t in self.by_desc.items():
            p = t.parameters
            if p.itemByName('tool_type').value.value == 'drill':
                out.append((d, mm(p.itemByName('tool_diameter').value.value),
                            mm(p.itemByName('tool_fluteLength').value.value)))
        return sorted(out, key=lambda x: x[1])

    def tip_angle(self, desc):
        """A drill's point angle, included (degrees)."""
        x = self.by_desc[desc].parameters.itemByName('tool_tipAngle')
        angle = x.value.value if x is not None else 118.0
        return math.degrees(angle) if angle < 2 * math.pi + 1e-6 else angle

    def tip_length(self, desc):
        """How far a drill's point reaches below its full diameter (mm)."""
        p = self.by_desc[desc].parameters
        x = p.itemByName('tool_tipAngle')
        angle = x.value.value if x is not None else 118.0
        if angle < 2 * math.pi + 1e-6:  # radians
            angle = math.degrees(angle)
        return mm(p.itemByName('tool_diameter').value.value) / 2 / math.tan(math.radians(angle / 2))

    def get(self, desc, key=None):
        """Return (tool, preset) for a slot; `key` lets one tool fill two slots (T2/T3)."""
        key = key or desc
        if key in self.slots:
            return self.slots[key]
        src = self.by_desc.get(desc)
        if src is None:
            hits = [d for d in self.by_desc if d.startswith(desc)]
            if len(hits) != 1:
                raise RuntimeError('tool %r is not in %s' % (desc, TOOLS_FILE))
            src = self.by_desc[hits[0]]
        tool = adsk.cam.Tool.createFromJson(src.toJson())
        # T1-T3 are always the same three tools, so that a program without one
        # of them never calls another tool by its number (conventions.md, "Tool slots")
        fixed = {(DRILL_3175, DRILL_3175): 1, (ENDMILL, 'rough'): 2, (ENDMILL, 'finish'): 3}
        # without finishing passes (build's "finish": false) T3 is free, and
        # the other tools start there
        first = getattr(self, 'first_free', 4)
        shared = getattr(self, 'numbers', {})  # _shared_slots
        number = (fixed.get((desc, key)) or shared.get((desc, key)) or
                  shared.get((desc, None if key == desc else key)) or
                  first + sum(1 for n, _, _ in self.order if n >= first))
        if desc in SHANK_6MM:
            # the Carvera's tool changer takes the 1/8" shanks; a 6 mm shank goes
            # in by hand, so these come after its six slots and every slot taken
            # (_slot_order asks for them last)
            number = max([7] + [n + 1 for n, _, _ in self.order])
        tool.parameters.itemByName('tool_number').expression = str(number)
        preset = None
        for name in PRESET_NAMES:
            for i in range(tool.presets.count):
                if tool.presets.item(i).name == name:
                    preset = tool.presets.item(i)
                    break
            if preset:
                break
        self.slots[key] = (tool, preset)
        self.order.append((number, desc, preset.name if preset else None))
        return self.slots[key]


def _fetch_community(warnings):
    """Return local paths of the newest community post and 3-axis machine.

    Downloads only files whose git hash changed since the last fetch. Without
    network, falls back to the cached files, with a warning.
    """
    os.makedirs(CACHE_DIR, exist_ok=True)
    index_path = os.path.join(CACHE_DIR, 'index.json')
    try:
        with open(index_path, encoding='utf-8') as f:
            index = json.load(f)
    except (OSError, ValueError):
        index = {}
    try:
        req = urllib.request.Request(COMMUNITY_API, headers={'User-Agent': 'carvera-cam'})
        with urllib.request.urlopen(req, timeout=15) as r:
            listing = json.load(r)
        machines = [(tuple(int(n) for n in m.group(1).split('.')), e) for e in listing
                    for m in [COMMUNITY_MACHINE.match(e['name'])] if m]
        wanted = {'post': next(e for e in listing if e['name'] == COMMUNITY_POST),
                  'machine': max(machines, key=lambda x: x[0])[1]}
        for key, e in wanted.items():
            path = os.path.join(CACHE_DIR, e['name'])
            if index.get(key, {}).get('sha') != e['sha'] or not os.path.exists(path):
                with urllib.request.urlopen(e['download_url'], timeout=60) as r:
                    data = r.read()
                with open(path, 'wb') as f:
                    f.write(data)
            index[key] = {'name': e['name'], 'sha': e['sha']}
        with open(index_path, 'w', encoding='utf-8') as f:
            json.dump(index, f, indent=1)
    except Exception as e:  # offline, rate-limited, or the repository moved
        if not all(k in index for k in ('post', 'machine')):
            raise RuntimeError('cannot fetch the Carvera Community machine and post: %s' % e)
        warnings.append('could not reach the Carvera Community repository (%s); using the '
                        'machine and post fetched earlier' % e)
    out = {k: os.path.join(CACHE_DIR, index[k]['name']) for k in ('post', 'machine')}
    out['machine_sha'] = index['machine']['sha']
    return out


# The lab's machine model (Community Version 1.17-slab) differs from upstream in
# its bed: no wasteboard or anchors, the bed lowered 18 mm for x < 342 mm, where
# the fixture plate sits, and a construction point Point1 at the corner of that
# recess, which the setups attach the fixture plate to. _slab_model makes the
# same changes to the newest upstream model. Machine coordinates, mm.
SLAB_RECESS = ((-20.0, -20.0), (342.0, 230.0))
SLAB_BED_TOP = -3.175
SLAB_RECESS_FLOOR = -21.175
SLAB_POINT = (-15.0, -15.0, SLAB_RECESS_FLOOR)
SLAB_POINT_NAME = 'Point1'
SLAB_EDIT = 1  # bump when _slab_model changes, so the model is uploaded again


def _slab_model(path):
    """Write the upstream machine model with the lab's bed changes; returns its path."""
    out = os.path.splitext(path)[0] + '-slab.f3d'
    app = _app()
    keep = app.activeDocument
    im = app.importManager
    doc = im.importToNewDocument(im.createFusionArchiveImportOptions(path))
    try:
        design = adsk.fusion.FusionDocument.cast(doc).design
        root = design.rootComponent
        bed = next(o for o in root.occurrences if o.component.name == 'Bed')
        for o in list(bed.childOccurrences):
            o.deleteMe()
        body = max(bed.bRepBodies, key=lambda b: b.boundingBox.maxPoint.x - b.boundingBox.minPoint.x)
        if abs(body.boundingBox.maxPoint.z * 10 - SLAB_BED_TOP) > 0.01:
            raise RuntimeError('the upstream machine bed is no longer at z = %g mm' % SLAB_BED_TOP)
        pi = root.constructionPlanes.createInput()
        pi.setByOffset(root.xYConstructionPlane, adsk.core.ValueInput.createByReal(SLAB_BED_TOP / 10))
        plane = root.constructionPlanes.add(pi)
        sk = root.sketches.add(plane)
        (x0, y0), (x1, y1) = SLAB_RECESS
        sk.sketchCurves.sketchLines.addTwoPointRectangle(
            sk.modelToSketchSpace(adsk.core.Point3D.create(x0 / 10, y0 / 10, SLAB_BED_TOP / 10)),
            sk.modelToSketchSpace(adsk.core.Point3D.create(x1 / 10, y1 / 10, SLAB_BED_TOP / 10)))
        ei = root.features.extrudeFeatures.createInput(
            sk.profiles.item(0), adsk.fusion.FeatureOperations.CutFeatureOperation)
        ei.setDistanceExtent(False, adsk.core.ValueInput.createByReal((SLAB_RECESS_FLOOR - SLAB_BED_TOP) / 10))
        ei.participantBodies = [body]
        root.features.extrudeFeatures.add(ei)
        if abs(body.boundingBox.maxPoint.z * 10 - SLAB_BED_TOP) > 0.01 or not any(
                abs(v.geometry.z * 10 - SLAB_RECESS_FLOOR) < 1e-3 for v in body.vertices):
            raise RuntimeError('cutting the fixture recess into the machine bed failed')
        sk2 = root.sketches.add(root.xYConstructionPlane)
        sp = sk2.sketchPoints.add(adsk.core.Point3D.create(*[v / 10 for v in SLAB_POINT]))
        ci = root.constructionPoints.createInput()
        ci.setByPoint(sp)
        root.constructionPoints.add(ci).name = SLAB_POINT_NAME
        sk.isVisible = sk2.isVisible = plane.isLightBulbOn = False
        opts = design.exportManager.createFusionArchiveExportOptions(out)
        if not design.exportManager.execute(opts):
            raise RuntimeError('could not write %s' % out)
    finally:
        doc.close(False)
        keep.activate()
    return out


def _model_urn(path, sha, log):
    """Version URN of the machine's 3D model, uploaded to the user's Fusion hub.

    The community .f3d links its 3D model to a file in its author's hub, which
    other users cannot open, and Fusion then refuses the machine. So the .f3d,
    with the lab's bed (_slab_model), is uploaded once per hub and per upstream
    version, to the project MODEL_PROJECT.
    """
    data = _app().data
    hub = data.activeHub.id
    models_path = os.path.join(CACHE_DIR, 'models.json')
    try:
        with open(models_path, encoding='utf-8') as f:
            models = json.load(f)
    except (OSError, ValueError):
        models = {}
    sha = '%s+slab%d' % (sha, SLAB_EDIT)
    known = models.get(hub)
    if known and known['sha'] == sha:
        try:
            if data.findFileById(known['urn']) is not None:
                return known['urn']
        except RuntimeError:
            pass
    projects = data.dataProjects
    project = next((p for p in projects if p.name == MODEL_PROJECT), None) or projects.add(MODEL_PROJECT)
    future = project.rootFolder.uploadFile(_slab_model(path))
    t0 = time.time()
    while future.uploadState == adsk.core.UploadStates.UploadProcessing and time.time() - t0 < 40:
        adsk.doEvents()
        time.sleep(0.2)
    if future.uploadState != adsk.core.UploadStates.UploadFinished:
        raise RuntimeError('upload of the machine model did not finish')
    urn = future.dataFile.versionId
    models[hub] = {'sha': sha, 'urn': urn}
    with open(models_path, 'w', encoding='utf-8') as f:
        json.dump(models, f, indent=1)
    log.append('uploaded the machine model to the Fusion project %r' % MODEL_PROJECT)
    return urn


def _machine(community, log, warnings):
    """The community machine, with its 3D model in the user's hub when possible."""
    loc = adsk.cam.LibraryLocations.ExternalLibraryLocation
    machine = adsk.cam.Machine.createFromFile(loc, community['machine'])
    try:
        urn = _model_urn(community['machine'], community['machine_sha'], log)
    except Exception as e:
        warnings.append('the machine has no 3D model, so simulation does not check the tool '
                        'against the machine frame: %s' % e)
        machine.clearSimulationModel()
        return machine
    mch = os.path.join(CACHE_DIR, 'machine.mch')
    machine.save(loc, mch)
    with open(mch, encoding='utf-8') as f:
        d = json.load(f)
    d['fusion']['default']['model_urn'] = urn
    with open(mch, 'w', encoding='utf-8') as f:
        json.dump(d, f, indent=1)
    return adsk.cam.Machine.createFromFile(loc, mch)


def _post(path):
    with open(path, encoding='utf-8') as f:
        return adsk.cam.PostConfiguration.createFromContent(f.read())


# ------------------------------------------------------------ operations

class _Pending:
    """An operation _side_ops asked for, made later, in the order _run_order
    picks: what Builder.op takes, and where it cuts (see _footprint)."""

    def __init__(self, setup, strategy, tool_key, name, params, select, barrier):
        self.setup, self.strategy, self.tool_key = setup, strategy, tool_key
        self.name, self.params, self.select = name, params, select
        self.barrier = barrier or strategy == 'chamfer2d'
        self.area = None if self.barrier else _footprint(select, params)


class Builder:
    """Creates operations; with dry=True it only records which tools they need.
    With defer, op returns a _Pending, which make() creates."""

    def __init__(self, cam, tools, log, dry=False, outline=None):
        self.cam = cam
        self.tools = tools
        self.log = log
        self.dry = dry
        self.defer = False
        self.needed = []
        _FOOT['outline'] = outline

    def op(self, setup, strategy, tool_key, name, params, select=None, barrier=False):
        """barrier: the operation keeps its place among all the others, as a
        face, which sets the height the next ones start at, does."""
        desc, key = tool_key if isinstance(tool_key, tuple) else (tool_key, None)
        if self.dry:
            if (desc, key) not in self.needed:
                self.needed.append((desc, key))
            return None
        if self.defer:
            return _Pending(setup, strategy, (desc, key), name, params, select, barrier)
        return self.make(_Pending(setup, strategy, (desc, key), name, params, select, True))

    def make(self, p):
        """Create the operation p (a _Pending), last in its setup."""
        setup, strategy, (desc, key), name, params, select = (
            p.setup, p.strategy, p.tool_key, p.name, p.params, p.select)
        tool, preset = self.tools.get(desc, key)
        oi = setup.operations.createInput(strategy)
        oi.tool = tool
        if preset is not None:
            oi.toolPreset = preset
        oi.displayName = name
        modes = getattr(adsk.cam, 'AutomaticGenerationModes', None)
        skip = [getattr(modes, n) for n in dir(modes) if 'Skip' in n] if modes else []
        if skip:
            oi.generationMode = skip[0]
        _feed_height(oi.parameters)
        # The geometry, the selections and the heights taken from geometry (a
        # list is a height's reference: its mode and offset go with it), is set
        # on the operation once it is made: set on its input, Fusion 2706.1.14
        # crashed with an access violation at a height's reference or at an open
        # chain of sketch curves
        later = {k[:-len('ref')] for k, v in params.items() if isinstance(v, list)}
        # a 2D adaptive made from a pocket's parameters (_rough_with_6mm) has no
        # stepover or compensation of its own: those are left out
        put = _try_set if strategy == 'adaptive2d' else _set
        for k, v in params.items():
            if not any(k.startswith(h) for h in later):
                put(oi.parameters, k, v)
        op = setup.operations.add(oi)
        for k, v in params.items():
            if any(k.startswith(h) for h in later) and not isinstance(v, list):
                put(op.parameters, k, v)
        for k, v in params.items():
            if isinstance(v, list):
                op.parameters.itemByName(k).value.value = v
        if select:
            select(op.parameters)
        self.log.append('%s / %s [%s] T%s %s' % (setup.name, name, strategy,
                        tool.parameters.itemByName('tool_number').expression, desc))
        return op


# ------------------------------------------------------------ operation order
# Each operation's footprint: the cells of a grid in XY (FOOT_H cm rows, spans
# of x in each) where it cuts. Two operations whose footprints overlap keep the
# order _side_ops made them in, as the conventions set it (a pocket's entry hole
# before the pocket, the drills in a floor before its finishing pass, a rest
# pass after the cuts it follows); the others may change places, so that each
# tool cuts as much as it can before the next tool change.

FOOT_H = 0.025  # cm
_FOOT = {'outline': None}  # the part's outline (cm), for the outline cut's footprint


class _Rec:
    """Stands in for an operation's parameters, to record what a selector
    (see _sel_faces and the other _sel_ functions) selects: (parameter,
    entities) for each value set, and (parameter, kind, selection) for each
    curve selection made."""

    def __init__(self):
        self.values, self.curves = [], []

    def itemByName(self, name):
        rec = self

        class Sel:
            def __init__(self, kind):
                self.kind, self.inputGeometry = kind, []
                self.isOpen = False
                self.isSetupModelSelected = False

        class Sels:
            def __getattr__(self, attr):
                if attr.startswith('createNew'):
                    def make():
                        s = Sel(attr[len('createNew'):-len('Selection')])
                        rec.curves.append((name, s))
                        return s
                    return make
                raise AttributeError(attr)

        class Value:
            def getCurveSelections(self):
                return Sels()

            def applyCurveSelections(self, sels):
                pass

            def __setattr__(self, attr, v):
                if attr == 'value':
                    rec.values.append((name, list(v)))

        class Param:
            value = Value()
        return Param()


class _Area:
    """A footprint: {row: [(x0, x1), ...]}, rows FOOT_H cm apart."""

    def __init__(self):
        self.rows = {}

    def span(self, j, x0, x1):
        if x1 > x0:
            self.rows.setdefault(j, []).append((x0, x1))

    def disk(self, x, y, r):
        for j in range(int(math.floor((y - r) / FOOT_H)), int(math.ceil((y + r) / FOOT_H)) + 1):
            dy = j * FOOT_H - y
            if abs(dy) <= r:
                w = math.sqrt(r * r - dy * dy)
                self.span(j, x - w, x + w)

    def band(self, pts, r):
        """Within r of the polyline through pts."""
        for (x0, y0), (x1, y1) in zip(pts, pts[1:] + pts[-1:]):
            n = max(1, int(math.hypot(x1 - x0, y1 - y0) / (2 * FOOT_H)))
            for k in range(n):
                self.disk(x0 + (x1 - x0) * k / n, y0 + (y1 - y0) * k / n, r)

    def fill(self, rings):
        """Inside the rings, by the even-odd rule."""
        ys = [y for rg in rings for _, y in rg]
        if not ys:
            return
        for j in range(int(math.floor(min(ys) / FOOT_H)), int(math.ceil(max(ys) / FOOT_H)) + 1):
            y = j * FOOT_H
            xs = sorted(x1 + (y - y1) * (x2 - x1) / (y2 - y1)
                        for rg in rings for (x1, y1), (x2, y2) in zip(rg, rg[1:] + rg[:1])
                        if (y1 <= y < y2) or (y2 <= y < y1))
            for a_, b_ in zip(xs[::2], xs[1::2]):
                self.span(j, a_, b_)

    def merged(self):
        for j, sp in self.rows.items():
            sp.sort()
            out = [list(sp[0])]
            for a_, b_ in sp[1:]:
                if a_ <= out[-1][1]:
                    out[-1][1] = max(out[-1][1], b_)
                else:
                    out.append([a_, b_])
            self.rows[j] = [tuple(s) for s in out]
        return self

    def minus(self, other):
        for j, sp in list(self.rows.items()):
            for c0, c1 in other.rows.get(j, []):
                cut = []
                for a_, b_ in sp:
                    if b_ <= c0 or a_ >= c1:
                        cut.append((a_, b_))
                        continue
                    if a_ < c0:
                        cut.append((a_, c0))
                    if b_ > c1:
                        cut.append((c1, b_))
                sp = cut
            self.rows[j] = sp
        return self

    def meets(self, other):
        for j, sp in self.rows.items():
            for a_, b_ in other.rows.get(j, ()):
                for c0, c1 in sp:
                    if a_ < c1 - 1e-6 and c0 < b_ - 1e-6:
                        return True
        return False


def _curve_points(c):
    """(x, y) points (cm) along a sketch curve or B-rep edge, from its start."""
    if isinstance(c, adsk.fusion.BRepEdge):
        return _edge_points(c)
    ev = c.worldGeometry.evaluator
    ok, t0, t1 = ev.getParameterExtents()
    n = max(2, int(c.length / 0.02))
    return [(q.x, q.y) for q in (ev.getPointAtParameter(t0 + (t1 - t0) * k / n)[1]
                                 for k in range(n + 1))]


def _chain_rings(curves):
    """The closed rings (cm) the curves make, joined end to end; None where
    they do not close."""
    left = [_curve_points(c) for c in curves]
    left = [p for p in left if len(p) > 1]
    rings = []
    near = lambda p, q: math.hypot(p[0] - q[0], p[1] - q[1]) < 2e-4
    while left:
        ring = left.pop(0)
        while not near(ring[0], ring[-1]):
            k = next((k for k, p in enumerate(left) if near(p[0], ring[-1]) or near(p[-1], ring[-1])),
                     None)
            if k is None:
                return None
            p = left.pop(k)
            ring += p if near(p[0], ring[-1]) else p[::-1]
        rings.append(ring)
    return rings


def _footprint(select, params):
    """Where the operation cuts, as an _Area, from what its selector selects;
    None (it keeps its place among all the others) when that cannot be told."""
    rec = _Rec()
    try:
        if select is not None:
            select(rec)
    except Exception:
        return None
    area = _Area()
    off = params.get('compensationType') == "'off'"
    try:
        for name, ents in rec.values:
            if name.endswith('Height_ref'):
                continue  # where a height is measured, not what is cut
            for e in ents:
                if isinstance(e, adsk.fusion.SketchPoint):
                    g = e.worldGeometry
                    area.disk(g.x, g.y, 0.9 * TOOL_R)
                elif isinstance(e, adsk.fusion.BRepFace):
                    bb = e.boundingBox  # a hole's wall: the hole
                    r = max(bb.maxPoint.x - bb.minPoint.x, bb.maxPoint.y - bb.minPoint.y) / 2
                    area.disk((bb.minPoint.x + bb.maxPoint.x) / 2,
                              (bb.minPoint.y + bb.maxPoint.y) / 2, r)
                else:
                    return None
        for name, s in rec.curves:
            if name == 'stockContours':
                continue  # bounds the stock the pocket cuts, inside its pockets
            ents = list(s.inputGeometry)
            if s.kind == 'Silhouette':
                # the outline cut: the tool outside the outline
                ring = _FOOT['outline']
                if ring is None:
                    return None
                band = _Area()
                band.band(ring + ring[:1], 2 * TOOL_R)
                inner = _Area()
                inner.fill([ring])
                for j, sp in band.merged().minus(inner.merged()).rows.items():
                    for x0, x1 in sp:
                        area.span(j, x0, x1)
                continue
            if s.kind == 'Pocket' or (s.kind == 'FaceContour' and name == 'pockets'):
                # a floor: inside its outer loop, holes and islands too, so that a
                # drill in the floor counts as cutting where the floor's pocket does
                for f in ents:
                    area.fill([_loop_ring(lp) for lp in f.loops if lp.isOuter])
                continue
            if s.kind == 'FaceContour' and name == 'machiningBoundarySel':
                # a 3D operation's boundary (_sel_boundary): inside the faces'
                # outer loops, and out past them as far as a 6 mm tool reaches
                for f in ents:
                    rings = [_loop_ring(lp) for lp in f.loops if lp.isOuter]
                    area.fill(rings)
                    for r in rings:
                        area.band(r, 0.6)
                continue
            if s.kind == 'FaceContour':
                for f in ents:
                    for lp in f.loops:
                        area.band(_loop_ring(lp), 2 * TOOL_R)
                continue
            if s.kind == 'Sketch':
                # whole sketches (_sel_regions): inside their loops, or along them
                rings = _chain_rings([c for sk in ents for c in sk.sketchCurves])
                if rings is None:
                    return None
                if name == 'pockets':
                    area.fill(rings)
                else:
                    for r in rings:
                        area.band(r, 2 * TOOL_R)
                continue
            if s.kind == 'Chain' and name == 'pockets' and not s.isOpen:
                rings = _chain_rings(ents)
                if rings is None:
                    return None
                area.fill(rings)
                continue
            if s.kind == 'Chain':
                # the tool centre on the chain, or a radius to one side of it
                for c in ents:
                    area.band(_curve_points(c), TOOL_R if off else 2 * TOOL_R)
                continue
            return None
    except Exception:
        return None
    return area.merged() if area.rows else None


def _run_order(ops):
    """The _Pending ops (in the order the conventions give) in the order they
    run: each after every op before it whose footprint overlaps its own, and
    as few tool changes as that allows. While an op for the tool in the spindle
    can run, the next one does (that never costs a change); which tool comes
    next is searched for every way (_fewest_changes), ties going to the order
    that keeps ops nearest the conventions' order; a setup with too many ways
    to search falls back to a look-ahead of one tool."""
    n = len(ops)
    before = [0] * n  # bitmask of the ops each waits for
    for j in range(n):
        for i in range(j):
            a_, b_ = ops[i], ops[j]
            # an op moved early (_rough_with_6mm's hand-changed block) also
            # keeps every op after it waiting, so that it stays early rather
            # than giving way to a run that saves a change in the tool changer
            if a_.area is None or b_.area is None or a_.area.meets(b_.area) or                     getattr(a_, 'early', False):
                before[j] |= 1 << i
    order = _fewest_changes(before, [o.tool_key for o in ops])
    if order is not None:
        return [ops[j] for j in order]
    return _lookahead_order(ops)


def _manual(tool_key):
    """Whether a change to or from this tool is made by hand (SHANK_6MM)."""
    return tool_key is not None and tool_key[0] in SHANK_6MM


def _change_cost(cur, t):
    """What changing from tool `cur` to `t` costs the run order: 0 for none, 1
    for the tool changer, MANUAL_CHANGE when either goes in by hand, so that
    the tools put in by hand run in as few blocks as the operations allow."""
    if t == cur:
        return 0
    return MANUAL_CHANGE if _manual(t) or _manual(cur) else 1


def _fewest_changes(before, tool, budget=200000):
    """The order of ops 0..n-1 (op j after the ops in bitmask before[j]) with
    the fewest changes of `tool`, or None past `budget` states searched. Each
    step runs one tool for as long as it has ops that can run."""
    n = len(tool)
    full = (1 << n) - 1
    memo, count = {}, [0]

    def ready(done):
        return [j for j in range(n) if not done >> j & 1 and before[j] & ~done == 0]

    def run_tool(done, t):
        seq = []
        while True:
            js = [j for j in ready(done) if tool[j] == t]
            if not js:
                return done, seq
            done |= 1 << js[0]
            seq.append(js[0])

    def best(done, cur):
        if done == full:
            return 0, ()
        key = (done, cur)
        if key in memo:
            return memo[key]
        count[0] += 1
        if count[0] > budget:
            raise OverflowError
        out = None
        for t in dict.fromkeys(tool[j] for j in ready(done)):
            nd, seq = run_tool(done, t)
            c, rest = best(nd, t)
            cand = (c + _change_cost(cur, t), tuple(seq) + rest)
            if out is None or cand < out:
                out = cand
        memo[key] = out
        return out
    try:
        return list(best(0, None)[1])
    except (OverflowError, RecursionError):
        return None


def _lookahead_order(ops):
    """_run_order's fallback: the next tool is the one that, run as far as it
    goes and then the rest ordered greedily, leaves the fewest changes."""
    n = len(ops)
    after = [[] for _ in range(n)]  # the ops that wait for each
    waits = [0] * n  # how many ops each still waits for
    for j in range(n):
        for i in range(j):
            a_, b_ = ops[i], ops[j]
            if a_.area is None or b_.area is None or a_.area.meets(b_.area) or                     getattr(a_, 'early', False):  # as in _run_order
                after[i].append(j)
                waits[j] += 1
    tool = [o.tool_key for o in ops]

    def run(state, j):
        ready, waits_ = state
        ready.remove(j)
        for k in after[j]:
            waits_[k] -= 1
            if not waits_[k]:
                ready.append(k)
        ready.sort()

    def pick(ready, cur, first=None, waiting=None):
        same = [j for j in ready if tool[j] == cur]
        if same:
            return same[0]
        if _manual(cur) and first is None:
            # another tool put in by hand while the operator is at the machine
            same = [j for j in ready if _manual(tool[j])]
            if same:
                return same[0]
        if first is not None:
            return next(j for j in ready if tool[j] == first)
        # a tool all of whose ops left can run now, so that it is done with
        # for good, before one that will be back
        done_with = [j for j in ready if not any(tool[k] == tool[j] and waiting[k]
                                                 for k in range(n))]
        return (done_with or ready)[0]

    def rollout(state, cur, first):
        """The tool changes left, running `first` next and then greedily."""
        state = (list(state[0]), list(state[1]))
        k = 0
        while state[0]:
            j = pick(state[0], cur, first, state[1])
            first = None
            k += _change_cost(cur, tool[j])
            cur = tool[j]
            run(state, j)
        return k
    state = ([j for j in range(n) if not waits[j]], list(waits))
    cur, order = None, []
    while state[0]:
        ready = state[0]
        if any(tool[j] == cur for j in ready):
            j = pick(ready, cur)
        else:
            best = None
            for t in dict.fromkeys(tool[j] for j in ready):
                score = (rollout(state, cur, t), min(j for j in ready if tool[j] == t))
                if best is None or score < best[0]:
                    best = (score, t)
            j = pick(ready, cur, best[1])
        order.append(j)
        cur = tool[j]
        run(state, j)
    return [ops[j] for j in order]


def _sel_pocket(faces):
    def f(params):
        v = params.itemByName('pockets').value
        sels = v.getCurveSelections()
        for face in faces:
            s = sels.createNewPocketSelection()
            s.inputGeometry = [face]
        v.applyCurveSelections(sels)
    return f


def _sel_pocket_outline(face):
    """A pocket inside the face's outer loop, as a closed boundary."""
    def f(params):
        v = params.itemByName('pockets').value
        sels = v.getCurveSelections()
        s = sels.createNewFaceContourSelection()
        s.inputGeometry = [face]
        s.loopType = adsk.cam.LoopTypes.OnlyOutsideLoops
        s.sideType = adsk.cam.SideTypes.AlwaysInsideSideType
        v.applyCurveSelections(sels)
    return f


def _sel_silhouette():
    # The setup-model flag, not inputGeometry=[body]: a body silhouette comes out
    # empty in the flipped bottom setup.
    def f(params):
        v = params.itemByName('contours').value
        sels = v.getCurveSelections()
        s = sels.createNewSilhouetteSelection()
        s.isSetupModelSelected = True
        s.loopType = adsk.cam.LoopTypes.OnlyOutsideLoops
        s.sideType = adsk.cam.SideTypes.AlwaysOutsideSideType
        v.applyCurveSelections(sels)
    return f


def _sel_chains(loops, param='contours', bottom=False):
    # Inner loops of a floor, cut from the top with the tool inside them; with
    # bottom, cut by the bottom setup, which looks up from below, so that each
    # chain's sense, and so its side, is the other way round.
    # The API ignores a chain's side and takes it from its first edge's direction:
    # with compensation left, the tool is inside a chain running counter-clockwise
    # seen from +Z. An inner loop's coedges run clockwise seen from +Z on an
    # upward face, so the chain runs against the first coedge, and
    # counter-clockwise on a downward face (a window of a part turned over), so
    # the chain runs with it. A pocket on such a chain pockets inside it too.
    def f(params):
        v = params.itemByName(param).value
        sels = v.getCurveSelections()
        for loop in loops:
            s = sels.createNewChainSelection()
            s.inputGeometry = [c.edge for c in loop.coEdges]
            s.isOpen = False
            opposed = loop.coEdges.item(0).isOpposedToEdge
            s.isReverted = (not opposed if _normal(loop.face).z > 0 else opposed) != bottom
        v.applyCurveSelections(sels)
    return f


def _sel_open_lines(lines, reverted=False):
    """Open chains, one per sketch line, cut from its start to its end, or with `reverted` the other way, which puts the tool on the line's other side."""
    def f(params):
        v = params.itemByName('contours').value
        sels = v.getCurveSelections()
        for ln in lines:
            s = sels.createNewChainSelection()
            s.inputGeometry = [ln]
            s.isOpen = True
            s.isReverted = reverted
        v.applyCurveSelections(sels)
    return f


def _sel_face_contours(faces):
    def f(params):
        v = params.itemByName('contours').value
        sels = v.getCurveSelections()
        for face in faces:
            s = sels.createNewFaceContourSelection()
            s.inputGeometry = [face]
        v.applyCurveSelections(sels)
    return f


def _raw_edges(face, body, axes):
    """The edges of the face's outline that lie on the stock's own sides: straight
    edges at the body's extent along each of `axes` ('x', 'y'), where the stock
    fits the part. With the face not faced, no tool cuts them."""
    bb = body.boundingBox
    out = set()
    for loop in face.loops:
        if not loop.isOuter:
            continue
        for e in loop.edges:
            if not isinstance(e.geometry, adsk.core.Line3D):
                continue
            p, q = e.startVertex.geometry, e.endVertex.geometry
            for ax in axes:
                for v in (getattr(bb.minPoint, ax), getattr(bb.maxPoint, ax)):
                    if abs(getattr(p, ax) - v) < 1e-4 and abs(getattr(q, ax) - v) < 1e-4:
                        out.add(e.tempId)
    return out


def _add_deburr(sels, face, raw):
    """Add to `sels` the face's edges but those in `raw` (tempIds): the whole face
    when none are raw, else the loops and runs of loops between raw edges (see
    _add_edge_runs)."""
    if not raw:
        s = sels.createNewFaceContourSelection()
        s.inputGeometry = [face]
        return
    _add_edge_runs(sels, face, lambda ce: ce.edge.tempId not in raw)


def _into_face(face, pt, v):
    """The direction from pt, on an edge of the face, into the face: v (the face
    lies left of its co-edges, seen from its normal), or -v where a point just
    along v is off the face, as on a part turned over, whose faces' co-edges
    can run the other way round."""
    q = adsk.core.Point3D.create(pt.x + v.x * 0.001, pt.y + v.y * 0.001, pt.z + v.z * 0.001)
    ok, uv = face.evaluator.getParameterAtPoint(q)
    if ok and not face.evaluator.isParameterOnFace(uv):
        v = v.copy()
        v.scaleBy(-1)
    return v


def _falls_away(face, ce):
    """Does the wall at co-edge `ce` of the up-facing `face` fall away below it,
    making a convex edge with a burr to take off? A wall that rises from the
    face makes an inside corner, and a face in the same plane no edge at all."""
    e = ce.edge
    other = [g for g in e.faces if g != face]
    if not other:
        return False
    ev = e.evaluator
    ok, t0, t1 = ev.getParameterExtents()
    ok, pt = ev.getPointAtParameter((t0 + t1) / 2)
    ok, tan = ev.getFirstDerivative((t0 + t1) / 2)
    if ce.isOpposedToEdge:
        tan.scaleBy(-1)
    ok, n = face.evaluator.getNormalAtPoint(pt)
    into = _into_face(face, pt, n.crossProduct(tan))
    ok, nw = other[0].evaluator.getNormalAtPoint(pt)
    if not ok or abs(nw.dotProduct(n)) > 0.999:
        return False
    return nw.dotProduct(into) < -1e-6


# Where the chamfering bit's point goes, worked out from the part round each
# edge: a ray cast from points along the edge, at heights above and below the
# floor and in RAY_DIRS directions, finds the nearest copper. The bit's axis
# lies the point's offset plus its tip's radius out from the edge, over the drop
# (the cone meets the edge at the chamfer's foot), and the bit is a cone from its
# 0.1 mm point to its 3.175 mm body CHAMFER_REACH above it. The deeper the point,
# the farther out the axis and the lower the cone's top: the bit clears walls
# rising beside the edge better, and comes nearer the far side of a narrow drop.
# Each cut starts and ends with a lead (CHAMFER_OP's, perpendicular and a tenth
# of the bit's diameter long), which takes the axis that much farther out.
TIP_STEP = 0.02                                     # mm between the offsets tried
CHAMFER_LEAD = 3.175 * 0.1                          # mm
RAY_DIRS = 12
RAY_UP = (0.05, 0.3, 0.6, 0.9, 1.2, 1.5, 2.0, 3.0)  # mm above the floor
RAY_DOWN = (0.15, 0.4, 0.7, 1.0, 1.3, 1.6)          # mm below it
RAY_REACH = 3.5                                     # mm: copper farther off is clear


def _deburr_tip(faces, up, depth, hi, width, skip=frozenset(), frame=None):
    """The tip offset, in mm, for deburring the falling edges of `faces`, a pocket
    floor `depth` mm below the face, seen along `up` (the tool axis, away from
    the part): of the offsets from CHAMFER_TIP_MIN to `hi` (the most the floors,
    holes and tabs below allow), the deepest at which the bit keeps
    CHAMFER_CLEAR off the part at the most sample points, three along each edge;
    and the hole rims among the edges that it clears at no offset, as when a
    wall rises too near the rim for the bit's body: these count for nothing,
    and the deburr leaves them out (conventions.md, Operation order, step 11).
    With `frame`, the
    part's outline (cm) in window machining, the bit also keeps CHAMFER_CLEAR
    inside the outline cut's groove, one end mill wide: the stock beyond it is
    copper that no ray sees, since it is no body."""
    products = adsk.core.Application.get().activeDocument.products
    root = adsk.fusion.Design.cast(products.itemByProductType('DesignProductType')).rootComponent
    faces_only = adsk.fusion.BRepEntityTypes.BRepFaceEntityType
    tips = [hi - TIP_STEP * k for k in range(int((hi - CHAMFER_TIP_MIN) / TIP_STEP + 1e-9) + 1)]
    clears = []  # per edge: (edge, a hole's rim?, per sample: clear at each offset)
    ux, uy, uz = up.x, up.y, up.z
    for face in faces:
        for lp in face.loops:
            for ce in lp.coEdges:
                e = ce.edge
                if e.tempId in skip or not _falls_away(face, ce):
                    continue
                own = {g.tempId for g in e.faces}
                rim = not lp.isOuter and any(isinstance(g.geometry, adsk.core.Cylinder)
                                             for g in e.faces if g != face)
                clears.append((e, rim, []))
                ev = e.evaluator
                ok, p0, p1 = ev.getParameterExtents()
                for k in (1, 2, 3):
                    ok, pt = ev.getPointAtParameter(p0 + (p1 - p0) * k / 4)
                    ok, tan = ev.getFirstDerivative(p0 + (p1 - p0) * k / 4)
                    out = _into_face(face, pt, up.crossProduct(tan))
                    out.scaleBy(-1)
                    out.normalize()
                    side = up.crossProduct(out)
                    # the copper round the edge: (along out, along side, height) in mm
                    near = []
                    for h in [z for z in RAY_UP if z <= depth] + [-z for z in RAY_DOWN]:
                        o = adsk.core.Point3D.create(pt.x + out.x * 0.001 + ux * h / 10,
                                                     pt.y + out.y * 0.001 + uy * h / 10,
                                                     pt.z + out.z * 0.001 + uz * h / 10)
                        for j in range(RAY_DIRS):
                            a = 2 * math.pi * j / RAY_DIRS
                            d = adsk.core.Vector3D.create(
                                out.x * math.cos(a) + side.x * math.sin(a),
                                out.y * math.cos(a) + side.y * math.sin(a),
                                out.z * math.cos(a) + side.z * math.sin(a))
                            hits = adsk.core.ObjectCollection.create()
                            found = root.findBRepUsingRay(o, d, faces_only, -1, True, hits)
                            if not found.count or found.item(0).tempId in own:
                                continue  # nothing, or the edge's own wall, which the cone clears
                            q = hits.item(0)
                            r = q.distanceTo(o) * 10
                            if r < RAY_REACH:
                                near.append((r * math.cos(a), r * math.sin(a), h))
                    def in_groove(along):
                        # the bit, its axis `along` mm out from the edge, keeps
                        # CHAMFER_CLEAR off the stock beyond the outline cut
                        x, y = pt.x + out.x * along / 10, pt.y + out.y * along / 10
                        return ENDMILL_D - _outside_ring(frame, x, y) * 10 >= \
                            CHAMFER_R + CHAMFER_CLEAR
                    row = []
                    for t in tips:
                        # the axis, along out from the edge, in the cut and its leads
                        axes = [CHAMFER_TIP_R + t + CHAMFER_LEAD * f for f in (0, 0.5, 1)]
                        clear = not frame or all(in_groove(ax) for ax in axes)
                        for x, y, h in near:
                            z = h + t + width  # above the point
                            reach = min(CHAMFER_TIP_R + z, CHAMFER_R) + CHAMFER_CLEAR
                            if z > 0 and any(math.hypot(x - ax, y) < reach for ax in axes):
                                clear = False
                                break
                        row.append(clear)
                    clears[-1][2].append(row)
    left = [e for e, rim, rows in clears
            if rim and not any(all(r[i] for r in rows) for i in range(len(tips)))]
    score = [sum(r[i] for e, _, rows in clears if e not in left for r in rows)
             for i in range(len(tips))]
    if not any(score):
        return hi, left
    return tips[score.index(max(score))], left


def _add_falling_edges(sels, face, skip=frozenset()):
    """Add to `sels` the edges where walls fall away from `face` (see
    _falls_away), but those in `skip` (tempIds), as _add_edge_runs adds them."""
    _add_edge_runs(sels, face, lambda ce: ce.edge.tempId not in skip and _falls_away(face, ce))


def _add_edge_runs(sels, face, keep):
    """Add to `sels` the co-edges of `face` that `keep` passes: a loop whose edges
    all pass, as the face's contour (Fusion selects a face's outer loop, its inner
    loops or all of them), and each run of passing edges in a loop where others
    fail, as an open chain with the bit outside the part. The chain's side follows
    its first edge's direction seen along the tool axis: the outer loop's co-edges
    run counter-clockwise seen from the face's normal, which faces the tool, so the
    chain runs against them."""
    loops = [(lp, [bool(keep(ce)) for ce in lp.coEdges]) for lp in face.loops]
    outer = [fl for lp, fl in loops if lp.isOuter][0]
    inner = [fl for lp, fl in loops if not lp.isOuter]
    whole_outer = all(outer)
    whole_inner = bool(inner) and all(all(fl) for fl in inner)
    if whole_outer or whole_inner:
        s = sels.createNewFaceContourSelection()
        s.inputGeometry = [face]
        if whole_outer and (whole_inner or not inner):
            pass  # every loop
        elif whole_outer:
            s.loopType = adsk.cam.LoopTypes.OnlyOutsideLoops
        else:
            s.loopType = adsk.cam.LoopTypes.OnlyInsideLoops
    for lp, fl in loops:
        if all(fl) and (whole_inner if not lp.isOuter else True):
            continue  # in the face's contour
        ces = list(lp.coEdges)
        if all(fl):
            runs = [ces]  # a whole inner loop beside inner loops that rise: one open chain
        else:
            k0 = fl.index(False)
            runs, run = [], []
            for ce, ok in zip(ces[k0:] + ces[:k0], fl[k0:] + fl[:k0]):
                if ok:
                    run.append(ce)
                elif run:
                    runs.append(run)
                    run = []
            if run:
                runs.append(run)
        for run in runs:
            s = sels.createNewChainSelection()
            s.inputGeometry = [ce.edge for ce in run]
            s.isOpen = True
            s.isReverted = not run[0].isOpposedToEdge


def _has_falling_edges(face, skip=frozenset()):
    return any(ce.edge.tempId not in skip and _falls_away(face, ce)
               for lp in face.loops for ce in lp.coEdges)


def _sel_deburr_faces(faces, main=None, raw=(), skip=frozenset()):
    """The deburr's contours: the main face's edges but the raw ones (see
    _add_deburr) and those in `skip`, the edges of modelled chamfers, which have
    no burr, and the falling edges of each of `faces` but those in `skip`."""
    def f(params):
        v = params.itemByName('contours').value
        sels = v.getCurveSelections()
        if main is not None:
            _add_deburr(sels, main, set(raw) | set(skip))
        for face in faces:
            _add_falling_edges(sels, face, skip)
        v.applyCurveSelections(sels)
    return f


def _chamfer_edges(a, side=None):
    """The tempIds of the edges of the part's modelled chamfers (on `side`, or all)."""
    return set().union(*[c['edges'] for c in a['chamfers'] if side in (None, c['side'])])


def _sel_inner_contours(faces):
    """The faces' inner loops: the edges of the holes through them."""
    def f(params):
        v = params.itemByName('contours').value
        sels = v.getCurveSelections()
        for face in faces:
            s = sels.createNewFaceContourSelection()
            s.inputGeometry = [face]
            s.loopType = adsk.cam.LoopTypes.OnlyInsideLoops
        v.applyCurveSelections(sels)
    return f


def _sel_floor_outlines(faces):
    # a chain selection ignores its side type, and the contour then runs
    # outside the floor's edge; the face's outer loop with the tool inside does not
    def f(params):
        v = params.itemByName('contours').value
        sels = v.getCurveSelections()
        for face in faces:
            s = sels.createNewFaceContourSelection()
            s.inputGeometry = [face]
            s.loopType = adsk.cam.LoopTypes.OnlyOutsideLoops
            s.sideType = adsk.cam.SideTypes.AlwaysInsideSideType
        v.applyCurveSelections(sels)
    return f


def _open_walls(face):
    """The walls of a pocket open to the side: each run of the floor's outer loop
    along walls rising from it, as co-edges in loop order (the floor on their
    left seen from the open side), and how far the floor reaches from its walls (cm)."""
    rising = {e.tempId for e in _rising_edges(face)}
    ces = list([lp for lp in face.loops if lp.isOuter][0].coEdges)
    k0 = next((k for k, ce in enumerate(ces) if ce.edge.tempId not in rising), None)
    if k0 is None:
        return [], 0.0
    runs, run = [], []
    for ce in ces[k0:] + ces[:k0]:
        if ce.edge.tempId in rising:
            run.append(ce)
        elif run:
            runs.append(run)
            run = []
    if run:
        runs.append(run)
    walls = [q for e in face.edges if e.tempId in rising for q in _edge_points(e)]
    if not walls:
        # a floor every edge of which falls away, such as a ring outside a
        # groove: the passes run out from its inner loops (see _islands)
        walls = [q for ces in _islands(face) for ce in ces for q in _edge_points(ce.edge)]
    if not walls:
        return [], 0.0
    # the farthest any point of the floor lies from its walls: along its open
    # edges, and inside it, sampled every 0.5 mm (coarser on a large floor),
    # where a floor that widens away from its opening is widest
    pts = [q for e in face.edges if e.tempId not in rising for q in _edge_points(e)]
    rings = [(_loop_ring(lp), lp.isOuter) for lp in face.loops]
    outer = [r for r, o in rings if o][0]
    x0, x1 = min(x for x, _ in outer), max(x for x, _ in outer)
    y0, y1 = min(y for _, y in outer), max(y for _, y in outer)
    h = max(0.05, math.sqrt((x1 - x0) * (y1 - y0) / 4000))
    for i in range(int((x1 - x0) / h) + 1):
        for j in range(int((y1 - y0) / h) + 1):
            x, y = x0 + i * h, y0 + j * h
            if _inside(outer, x, y) and not any(_inside(r, x, y) for r, o in rings if not o):
                pts.append((x, y))
    few = walls[::5]  # every 0.5 mm: off the nearest wall by under 0.01 mm
    reach = max((min(math.hypot(x - u, y - v) for u, v in few) for x, y in pts), default=0.0)
    return runs, reach


def _bisect(test, lo, hi, n=40, first=None):
    """(lo, hi) narrowed n times round where test(x) stops being what it is
    at lo (`first`, when the caller knows it)."""
    first = test(lo) if first is None else first
    for _ in range(n):
        mid = (lo + hi) / 2
        lo, hi = (mid, hi) if test(mid) == first else (lo, mid)
    return lo, hi


def _islands(face):
    """The islands in a pocket's floor: each inner loop with a wall rising from
    the floor along any of its edges, as its co-edges in loop order, such as a
    boss. The passes round an island keep the tool off the whole loop. Where
    some of the loop's walls fall away instead, to a slot, a hole or a deeper
    pocket, as round a pad a slot cuts through, the island is the loop with
    each opening bridged by a line (see _patched_island): the passes run on
    over the openings, as if they were patched. A
    floor with no wall rising from it anywhere, such as a ring between a
    groove and the outline, has every inner loop as an island, so that passes
    run out from them."""
    rising = {e.tempId for e in _rising_edges(face)}
    inner = [lp for lp in face.loops if not lp.isOuter]
    if not rising:
        return [list(lp.coEdges) for lp in inner]
    out = []
    for lp in inner:
        up = [e.tempId in rising for e in lp.edges]
        if all(up):
            out.append(list(lp.coEdges))
        elif any(up):
            out.append(_patched_island(lp, rising) or list(lp.coEdges))
    return out


class _WireCoEdge:
    """A line across an opening in an island's loop (see _patched_island), as a
    co-edge to _draw_walls and _open_walls."""
    isOpposedToEdge = False

    def __init__(self, edge):
        self.edge = edge


def _patched_island(lp, rising):
    """An island loop lp, some of whose walls fall away, patched: its co-edges
    along walls rising from the floor (`rising`, tempIds), in loop order, with
    each run of the others between them, along the openings, replaced by a
    straight line across it, so that the island is the copper standing on the
    floor and the passes round it run on over the openings. None where such
    a line would leave the loop, over the floor."""
    ces = list(lp.coEdges)
    up = [ce.edge.tempId in rising for ce in ces]
    k0 = next(k for k in range(len(ces)) if up[k] and not up[k - 1])
    ces, up = ces[k0:] + ces[:k0], up[k0:] + up[:k0]

    def ends(ce):
        a_, b_ = ce.edge.startVertex.geometry, ce.edge.endVertex.geometry
        return (b_, a_) if ce.isOpposedToEdge else (a_, b_)
    ring = _loop_ring(lp)
    tbm = adsk.fusion.TemporaryBRepManager.get()
    out, i = [], 0
    while i < len(ces):
        if up[i]:
            out.append(ces[i])
            i += 1
            continue
        j = i
        while j < len(ces) and not up[j]:
            j += 1
        p, q = ends(ces[i - 1])[1], ends(ces[j % len(ces)])[0]
        if p.distanceTo(q) < 1e-6:
            i = j
            continue
        if not all(_inside(ring, p.x + (q.x - p.x) * t, p.y + (q.y - p.y) * t)
                   for t in (0.02 * k for k in range(1, 50))):
            return None
        wire, _ = tbm.createWireFromCurves([adsk.core.Line3D.create(p, q)])
        out.append(_WireCoEdge(wire.edges.item(0)))
        i = j
    return out


def _draw_walls(sk, run, closed=False):
    """The walls of `run` (co-edges) drawn into the sketch flat, joined end to
    end, as construction curves; with `closed`, the last joined to the first.
    Drawn, not projected: projecting an edge the sketch already holds gives
    nothing."""
    out, prev = [], None
    P = lambda p: adsk.core.Point3D.create(p.x, p.y, 0)

    def ends(ce):
        a_, b_ = ce.edge.startVertex.geometry, ce.edge.endVertex.geometry
        return (b_, a_) if ce.isOpposedToEdge else (a_, b_)
    for i, ce in enumerate(run):
        e = ce.edge
        a_, b_ = ends(ce)
        # the evaluator's direction need not be the edge's, so go by where the
        # neighbours meet it: the end it shares with the next wall is its far end
        if len(run) > 1:
            nb = run[(i + 1) % len(run)] if closed or i + 1 < len(run) else None
            if prev is not None:
                if P(b_).distanceTo(prev.geometry) < P(a_).distanceTo(prev.geometry):
                    a_, b_ = b_, a_
            elif nb is not None:
                n0, n1 = ends(nb)
                near = lambda p: min(p.distanceTo(n0), p.distanceTo(n1))
                if near(a_) < near(b_):
                    a_, b_ = b_, a_
        ok, t0, t1 = e.evaluator.getParameterExtents()
        ok, m = e.evaluator.getPointAtParameter((t0 + t1) / 2)
        start = prev if prev is not None else P(a_)
        end = P(b_)
        if closed and i == len(run) - 1 and out:
            first = out[0]
            end = min((first.startSketchPoint, first.endSketchPoint),
                      key=lambda q: q.geometry.distanceTo(P(b_)))
        if isinstance(e.geometry, adsk.core.Line3D):
            c = sk.sketchCurves.sketchLines.addByTwoPoints(start, end)
        elif isinstance(e.geometry, adsk.core.Arc3D):
            c = sk.sketchCurves.sketchArcs.addByThreePoints(start, P(m), end)
        elif isinstance(e.geometry, adsk.core.Circle3D):  # an island's whole loop
            c = sk.sketchCurves.sketchCircles.addByCenterRadius(
                P(e.geometry.center), e.geometry.radius)
            c.isConstruction = True
            out.append(c)
            continue
        else:
            pts = adsk.core.ObjectCollection.create()
            for x, y in _edge_points(e, reverse=ce.isOpposedToEdge):
                pts.add(adsk.core.Point3D.create(x, y, 0))
            c = sk.sketchCurves.sketchFittedSplines.add(pts)
        c.isConstruction = True
        # the end the next wall starts from
        prev = c.endSketchPoint if c.endSketchPoint.geometry.distanceTo(P(b_)) < 1e-5             else c.startSketchPoint
        out.append(c)
    return out


def _outside_ring(ring, x, y):
    """Distance (cm) from (x, y) outside the outline `ring`, negative inside."""
    dd = _ring_clearance((ring, [], None), x, y)
    return -dd if _inside(ring, x, y) else dd


ISLAND_GAP = 0.005  # cm left open where a pass round an island closes on itself


WHY = [None]  # why _island_passes last failed


class _IntoPart(Exception):
    """A pass round islands would run into the part (see _island_passes)."""


def _island_passes(sk, walls, d, ring, face):
    """One contour pass round the islands of a pocket open on every side (each
    island's walls drawn closed, see _draw_walls; `walls` a list of them): each
    island's walls offset `d` cm, sketched, and cut back to the outline cut's
    path, one tool radius outside the outline (`ring`), and where it goes
    inside another island's loop. There the two loops cross, and they join
    into one chain, so that no two passes cross: Fusion splits a contour
    where selected curves cross, and enters each piece anew.
    A chain that reaches the outline cut's path starts and ends there. One that
    closes on itself stops ISLAND_GAP short of its start, where an entry hole
    is drilled for it, since a line in from the outline would cross the passes
    farther out.

    Returns [(curves in the order the tool follows them, entry point (cm) or
    None)], or None (leaving nothing sketched) when an offset fails or makes
    something other than lines and arcs, or the loops do not join up."""
    q = face.pointOnFace
    made = []

    def fail(why):
        WHY[0] = why
        for c in made:
            if c.isValid:
                c.deleteMe()
        return None
    pts = lambda c: (c.startSketchPoint, c.endSketchPoint)
    near = lambda p, r: p.geometry.distanceTo(r.geometry) < 1e-5

    def point(c, t):
        return c.geometry.evaluator.getPointAtParameter(t)[1]
    loops = []  # per island: [(curve, the end the tool enters it at)]
    pinched = set()  # loops that pinched off, away from their island
    owner = []  # each loop's island
    for w_i, ws in enumerate(walls):
        coll = adsk.core.ObjectCollection.create()
        for c in ws:
            coll.add(c)
        try:
            curves = list(sk.offset(coll, adsk.core.Point3D.create(q.x, q.y, 0), d))
        except RuntimeError:
            return fail('the offset fails')
        made += curves
        # a whole circle becomes two arcs, so that the loop has ends to walk between
        if len(curves) == 1 and isinstance(curves[0], adsk.fusion.SketchCircle):
            g0 = curves[0].geometry
            cx, cy, r = g0.center.x, g0.center.y, g0.radius
            Q = lambda t: adsk.core.Point3D.create(cx + r * math.cos(t), cy + r * math.sin(t), 0)
            arcs = sk.sketchCurves.sketchArcs
            a1 = arcs.addByThreePoints(Q(0), Q(math.pi / 2), Q(math.pi))
            at = lambda c, p: min(pts(c), key=lambda s: s.geometry.distanceTo(p))
            a2 = arcs.addByThreePoints(at(a1, Q(math.pi)), Q(3 * math.pi / 2), at(a1, Q(0)))
            curves[0].deleteMe()
            curves = [a1, a2]
            made += curves
        if not all(isinstance(c, (adsk.fusion.SketchLine, adsk.fusion.SketchArc))
                   for c in curves):
            return fail('the offset is not lines and arcs')
        # one loop, or several where the offset pinches off, as round a run of
        # walls whose far side is a narrow opening
        left = list(curves)
        while left:
            loop, node = [], left[0].startSketchPoint
            while True:
                c = next((c for c in left if any(near(p, node) for p in pts(c))), None)
                if c is None:
                    break
                left.remove(c)
                a_, b_ = pts(c)
                loop.append((c, a_ if near(a_, node) else b_))
                node = b_ if near(a_, node) else a_
            if not loop or not near(node, loop[0][1]):
                return fail('the offset loop does not close')
            # walk clockwise round the island, so that loops meeting at a junction
            # run on one into the other, along the edge of the stock left
            ring_ = [p for c, a_ in loop for p in _walk_points(c, a_)]
            if sum(x1 * y2 - x2 * y1 for (x1, y1), (x2, y2) in zip(ring_, ring_[1:] + ring_[:1])) > 0:
                loop = [(c, pts(c)[1] if near(pts(c)[0], a_) else pts(c)[0])
                        for c, a_ in reversed(loop)]
            m0 = ws[0].geometry.evaluator
            ok, t0, t1 = m0.getParameterExtents()
            src = m0.getPointAtParameter((t0 + t1) / 2)[1]
            if not _inside(ring_, src.x, src.y):
                pinched.add(len(loops))
            loops.append(loop)
            owner.append(w_i)
    # each loop as a polygon: another loop is cut back where it goes inside,
    # so that two loops are cut at the points where they cross. (Fusion's
    # offset keeps the islands' corners sharp, so the loops are not the lines
    # at d from the walls.)
    polys = [[p for c, a_ in loop for p in _walk_points(c, a_)] for loop in loops]
    boxes = [(min(x for x, _ in pg), min(y for _, y in pg), max(x for x, _ in pg),
              max(y for _, y in pg)) for pg in polys]

    def in_other(i, x, y):  # a pinched-off loop bounds the stock from outside: not it
        return any(owner[j] != owner[i] and j not in pinched and bx[0] <= x <= bx[2] and
                   bx[1] <= y <= bx[3] and _inside(pg, x, y)
                   for j, (pg, bx) in enumerate(zip(polys, boxes)))
    body = face.body
    zf = q.z + (0.002 if _normal(face).z > 0 else -0.002)

    def in_part(c, t0, t1):
        # inside the part: the span lies within it, as a run's far side does,
        # and is dropped; a span partly inside would cut into the part
        ins = []
        ok, length = c.geometry.evaluator.getLengthAtParameter(min(t0, t1), max(t0, t1))
        n = max(2, int(length / 0.02))
        for j in range(n + 1):
            p = point(c, t0 + (t1 - t0) * j / n)
            ins.append(body.pointContainment(adsk.core.Point3D.create(p.x, p.y, zf)) ==
                       adsk.fusion.PointContainment.PointInsidePointContainment)
        if any(ins[1:-1]) and not all(ins[1:-1]):
            raise _IntoPart()
        return ins[n // 2]

    # each loop's stretches inside the outline cut's path and clear of the
    # other islands: (curve, entry point, exit point, t0, t1, what bounds the
    # start, what bounds the end), each bound 'curve' at the curve's own end,
    # else 'ring' or 'join'
    spans = []
    for i, loop in enumerate(loops):
        def bound(x, y):
            return 'ring' if _outside_ring(ring, x, y) - TOOL_R > -1e-4 else 'join'

        def ok_at(c, t):
            p = point(c, t)
            return _outside_ring(ring, p.x, p.y) - TOOL_R <= 0 and not in_other(i, p.x, p.y)

        def cross(c, t0, t1):
            return sum(_bisect(lambda t: ok_at(c, t), t0, t1)) / 2
        flat = []
        for c, a_ in loop:
            b_ = pts(c)[1] if near(pts(c)[0], a_) else pts(c)[0]
            ev = c.geometry.evaluator
            ta = ev.getParameterAtPoint(a_.geometry)[1]
            tb = ev.getParameterAtPoint(b_.geometry)[1]
            n = max(4, int(c.length / 0.01))
            ts = [ta + (tb - ta) * k / n for k in range(n + 1)]
            ins = [ok_at(c, t) for t in ts]
            k = 0
            while k <= n:
                if not ins[k]:
                    k += 1
                    continue
                j = k
                while j < n and ins[j + 1]:
                    j += 1
                t0 = ts[k] if k == 0 else cross(c, ts[k - 1], ts[k])
                t1 = ts[j] if j == n else cross(c, ts[j], ts[j + 1])
                try:
                    within = in_part(c, t0, t1)
                except _IntoPart:
                    return fail('the pass would run into the part')
                if not within:
                    p0, p1 = point(c, t0), point(c, t1)
                    flat.append((c, a_, b_, t0, t1,
                                 'curve' if k == 0 else bound(p0.x, p0.y),
                                 'curve' if j == n else bound(p1.x, p1.y)))
                k = j + 1
        spans.append(flat)
    # the pieces of each loop: runs of spans joined at the curves' ends
    pieces = []  # [spans], each piece's first span bounded at its start, last at its end
    closed = []  # loops wholly kept
    for i, flat in enumerate(spans):
        if len(flat) == len(loops[i]) and all(f[5] == f[6] == 'curve' for f in flat):
            closed.append(i)
            continue
        if not flat:
            continue
        k0 = next((k for k, f in enumerate(flat) if f[5] != 'curve'), None)
        if k0 is None:
            return fail('a loop is cut back but no piece starts')
        flat = flat[k0:] + flat[:k0]
        piece = []
        for f in flat:
            if piece and f[5] != 'curve':
                pieces.append(piece)
                piece = []
            piece.append(f)
            if f[6] != 'curve':
                pieces.append(piece)
                piece = []
        if piece:
            pieces.append(piece)
    # chain the pieces: one ending at a junction goes on into the piece of
    # another loop that starts there
    pos = lambda f, end: point(f[0], f[4] if end else f[3])
    starts = {k: pos(p[0], False) for k, p in enumerate(pieces)}
    chains, used = [], set()

    def follow(k):
        chain = [k]
        used.add(k)
        while pieces[chain[-1]][-1][6] == 'join':
            e = pos(pieces[chain[-1]][-1], True)
            nxt = min((j for j in starts if pieces[j][0][5] == 'join'),
                      key=lambda j: starts[j].distanceTo(e), default=None)
            if nxt is None or starts[nxt].distanceTo(e) > 1e-3:
                return None
            if nxt in used:
                return chain if nxt == chain[0] else None
            chain.append(nxt)
            used.add(nxt)
        return chain
    for k, p in enumerate(pieces):
        if k not in used and p[0][5] == 'ring':
            ch = follow(k)
            if ch is None:
                return fail('a junction finds no loop going on from it')
            chains.append((ch, False))
    for k in range(len(pieces)):
        if k not in used:
            ch = follow(k)
            if ch is None or pieces[ch[-1]][-1][6] != 'join':
                return fail('a chain through junctions does not close')
            chains.append((ch, True))  # closes on itself, through junctions only

    def redraw(c, t0, t1, pa, pb):
        A = pa if pa is not None else point(c, t0)
        B = pb if pb is not None else point(c, t1)
        ga = A.geometry if hasattr(A, 'geometry') else A
        gb = B.geometry if hasattr(B, 'geometry') else B
        if ga.distanceTo(gb) < 1e-5:  # a span too short to draw: the tool goes on from A
            return None
        m = point(c, (t0 + t1) / 2)
        # a short span of an arc is all but straight, and Fusion refuses an arc through it
        sag = abs((gb.x - ga.x) * (m.y - ga.y) - (gb.y - ga.y) * (m.x - ga.x)) / ga.distanceTo(gb)
        if isinstance(c, adsk.fusion.SketchLine) or sag < 1e-6:
            new = sk.sketchCurves.sketchLines.addByTwoPoints(A, B)
        else:
            new = sk.sketchCurves.sketchArcs.addByThreePoints(A, m, B)
        made.append(new)
        return new

    def gap_back(c, t0, t1):  # the parameter ISLAND_GAP before t1, from t0
        ok, length = c.geometry.evaluator.getLengthAtParameter(min(t0, t1), max(t0, t1))
        return t1 - (t1 - t0) * min(0.5, ISLAND_GAP / max(length, 1e-9))
    keep, out = set(), []
    for ch, loops_back in chains:
        spans_ = [f for k in ch for f in pieces[k]]
        path, prev = [], None
        for n_, (c, a_, b_, t0, t1, s0, s1) in enumerate(spans_):
            last = n_ == len(spans_) - 1
            whole = s0 == s1 == 'curve' and not (loops_back and last)
            if whole and prev is None or whole and near(prev, a_):
                path.append(c)
                keep.add(c.entityToken)
                prev = b_
                continue
            if loops_back and last:
                t1 = gap_back(c, t0, t1)
            pa = prev if prev is not None else (a_ if s0 == 'curve' else None)
            pb = b_ if s1 == 'curve' and not (loops_back and last) else None
            new = redraw(c, t0, t1, pa, pb)
            if new is None:
                continue
            path.append(new)
            prev = new.endSketchPoint if new.endSketchPoint.geometry.distanceTo(
                point(c, t1)) < 1e-5 else new.startSketchPoint
        out.append((path, point(spans_[0][0], spans_[0][3]) if loops_back else None))
    for i in closed:
        # wholly inside: enter at its vertex nearest the outline
        loop = loops[i]
        k0 = max(range(len(loop)), key=lambda k: _outside_ring(
            ring, loop[k][1].geometry.x, loop[k][1].geometry.y))
        order = loop[k0:] + loop[:k0]
        path = [c for c, _ in order[:-1]]
        keep.update(c.entityToken for c in path)
        c, a_ = order[-1]
        b_ = pts(c)[1] if near(pts(c)[0], a_) else pts(c)[0]
        ev = c.geometry.evaluator
        ta, tb = ev.getParameterAtPoint(a_.geometry)[1], ev.getParameterAtPoint(b_.geometry)[1]
        new = redraw(c, ta, gap_back(c, ta, tb), a_, None)
        if new is not None:
            path.append(new)
        out.append((path, order[0][1].geometry))
    for loop in loops:
        for c, _ in loop:
            if c.isValid and c.entityToken not in keep:
                c.deleteMe()
    out = [(p, e) for p, e in out if sum(c.length for c in p) > 1e-3]
    return out or fail('nothing is left')


def _path_ends(path, e=None):
    """The sketch points where the tool starts and ends a sketched path, its
    curves in the order the tool follows them; a one-curve path starts at the
    end nearest e, if given."""
    same = lambda p, q: p.geometry.distanceTo(q.geometry) < 1e-5
    ps = lambda c: (c.startSketchPoint, c.endSketchPoint)
    if len(path) == 1:
        a_, b_ = ps(path[0])
        if e is not None and b_.geometry.distanceTo(e) < a_.geometry.distanceTo(e):
            a_, b_ = b_, a_
        return a_, b_
    first = [p for p in ps(path[0]) if not any(same(p, q) for q in ps(path[1]))]
    last = [p for p in ps(path[-1]) if not any(same(p, q) for q in ps(path[-2]))]
    return (first or [ps(path[0])[0]])[0], (last or [ps(path[-1])[1]])[0]


def _split_path(sk, path, q):
    """Split an open sketched path at the point on it nearest q (cm): the
    curves before that point and after it, in the order the tool follows
    them, and the sketch point where they meet. The curve the point falls on
    is redrawn as two."""
    at = _path_ends(path)[0]
    best = None
    for i, c in enumerate(path):
        a_, b_ = c.startSketchPoint, c.endSketchPoint
        fwd = a_.geometry.distanceTo(at.geometry) < 1e-5
        ev = c.geometry.evaluator
        ok, t0, t1 = ev.getParameterExtents()
        n = max(4, int(c.length / 0.005))
        for k in range(n + 1):
            t = t0 + (t1 - t0) * k / n
            d = ev.getPointAtParameter(t)[1].distanceTo(q)
            if best is None or d < best[0]:
                best = (d, i, t, fwd)
        at = b_ if fwd else a_
    _, i, t, fwd = best
    c = path[i]
    ev = c.geometry.evaluator
    ok, t0, t1 = ev.getParameterExtents()
    a_, b_ = c.startSketchPoint, c.endSketchPoint
    P = lambda u: ev.getPointAtParameter(u)[1]
    first, last = (a_, b_) if fwd else (b_, a_)
    if P(t).distanceTo(first.geometry) < 1e-4:
        return path[:i], path[i:], first
    if P(t).distanceTo(last.geometry) < 1e-4:
        return path[:i + 1], path[i + 1:], last
    if isinstance(c, adsk.fusion.SketchLine):
        c1 = sk.sketchCurves.sketchLines.addByTwoPoints(a_, P(t))
        qp = c1.endSketchPoint
        c2 = sk.sketchCurves.sketchLines.addByTwoPoints(qp, b_)
    else:
        arcs = sk.sketchCurves.sketchArcs
        c1 = arcs.addByThreePoints(a_, P((t0 + t) / 2), P(t))
        qp = min((c1.startSketchPoint, c1.endSketchPoint),
                 key=lambda sp: sp.geometry.distanceTo(P(t)))
        c2 = arcs.addByThreePoints(qp, P((t + t1) / 2), b_)
    c.deleteMe()
    before, after = (c1, c2) if fwd else (c2, c1)
    return path[:i] + [before], [after] + path[i + 1:], qp


class _Seg:
    """A straight line between two points (cm), standing in for a sketch
    line in _too_near."""
    def __init__(self, a_, b_):
        self.geometry = adsk.core.Line3D.create(a_, b_)
        self.length = a_.distanceTo(b_)


def _samples(path, h=0.03):
    """(x, y) points (cm) every `h` cm or so along a sketched path."""
    out = []
    for c in path:
        ev = c.geometry.evaluator
        ok, t0, t1 = ev.getParameterExtents()
        n = max(2, int(c.length / h))
        out += [(q.x, q.y) for q in (ev.getPointAtParameter(t0 + (t1 - t0) * j / n)[1]
                                     for j in range(n + 1))]
    return out


def _reopen(sk, path, e, q):
    """Closed pass `path` (open ISLAND_GAP short of its start, entered near e)
    opened instead at its point nearest q (cm): from there all the way round
    to ISLAND_GAP short of that point, the old gap bridged. Returns the new
    path, its curves in the order followed."""
    s0, s1 = _path_ends(path, e)
    before, after, qp = _split_path(sk, path, q)
    if not before or not after:  # q is at the path's start or end
        return path
    new = after + [sk.sketchCurves.sketchLines.addByTwoPoints(s1, s0)] + before
    c = new[-1]
    ev = c.geometry.evaluator
    ok, t0, t1 = ev.getParameterExtents()
    if qp.geometry.distanceTo(ev.getPointAtParameter(t0)[1]) < 1e-5:
        t0, t1 = t1, t0
    ok, length = ev.getLengthAtParameter(min(t0, t1), max(t0, t1))
    if length <= ISLAND_GAP:
        c.deleteMe()
        return new[:-1]
    back = ev.getPointAtParameter(t1 - (t1 - t0) * ISLAND_GAP / length)[1]
    keep, drop, _ = _split_path(sk, new, back)
    for c in drop:
        c.deleteMe()
    return keep


def _crosses(a_, b_, polys):
    """Does the segment a_-b_ ((x, y), cm) cross any of the polylines? Not
    its last 0.003 cm at each end, where it meets the passes it joins: their
    polylines, sampled from arcs, sag that far off them."""
    L = math.hypot(b_[0] - a_[0], b_[1] - a_[1])
    if L < 0.007:
        return False
    ux, uy = (b_[0] - a_[0]) / L, (b_[1] - a_[1]) / L
    p0 = (a_[0] + ux * 0.003, a_[1] + uy * 0.003)
    p1 = (b_[0] - ux * 0.003, b_[1] - uy * 0.003)
    lo = (min(p0[0], p1[0]), min(p0[1], p1[1]))
    hi = (max(p0[0], p1[0]), max(p0[1], p1[1]))
    cr = lambda o, p, q: (p[0] - o[0]) * (q[1] - o[1]) - (p[1] - o[1]) * (q[0] - o[0])
    for pl in polys:
        for q0, q1 in zip(pl, pl[1:]):
            if max(q0[0], q1[0]) < lo[0] or min(q0[0], q1[0]) > hi[0] or \
                    max(q0[1], q1[1]) < lo[1] or min(q0[1], q1[1]) > hi[1]:
                continue
            if cr(p0, p1, q0) * cr(p0, p1, q1) < 0 and cr(q0, q1, p0) * cr(q0, q1, p1) < 0:
                return True
    return False


def _join_closed(sk, levels, step, rising, ring):
    """Join each closed pass round islands (see _island_passes) into a chain
    that starts on the outline cut's path, so that the end mill enters there
    rather than down a hole drilled in the floor: the tool
    cuts a pass farther out, then follows a line from it into the closed
    pass, which is opened where the line meets it, and goes round. Fusion
    orders the chains of a contour as it likes, so the pass farther out must
    be in the same chain. An open pass is split where it comes nearest the
    closed pass: the tool cuts it up to there, leads in and goes round, and
    the rest of it, reversed, is a chain of its own from the outline cut's
    path. The end of a closed pass leads on into the next closed pass in.
    A lead is at most two steps long, keeps a tool radius off the walls and
    crosses no pass: Fusion splits a contour where any of its curves cross.
    Only an open pass with both ends on the outline cut's path is split, as
    the rest of it starts at its far end. An open pass of the closed one's own
    offset, or one nearer the islands, is tried last, as for an island beside
    a run of walls, or a pass pinched off inside the walls.
    A closed pass that no chain reaches starts a chain of its own, entered
    down a hole drilled at its start. `levels` holds, for each pass offset k
    cut, k and the passes _island_passes made.

    Returns [(chain, entry)]: each chain's curves in the order followed, and
    for a chain that starts in the floor, its entry point (cm), else None."""
    on_ring = lambda sp: _outside_ring(ring, sp.geometry.x, sp.geometry.y) >= TOOL_R - 1e-3
    chains = [{'curves': p, 'tail': None, 'k': k,
               'open': all(on_ring(sp) for sp in _path_ends(p))}
              for k, got in levels for p, e in got if e is None]
    closed = sorted(((k, p, e) for k, got in levels for p, e in got if e is not None),
                    key=lambda kpe: -kpe[0])
    # join, each time, the closed pass with the shortest lead from a chain:
    # first from a pass farther out, or the end of a closed pass farther out;
    # last from one nearer the islands or of the same offset, as for an
    # island beside a run of walls, or a pass pinched off inside the walls
    while closed:
        # each curve on its own: a chain's curves run either way, and their
        # samples strung together would jump from one curve's end to the next's
        polys = [_samples([c], 0.02) for ch in chains for c in ch['curves']] + \
            [_samples([c], 0.02) for _, q, _ in closed for c in q]
        options = []

        def nearest(cands):
            # the shortest leads, ends at least 1 mm apart on the closed pass, so
            # that where the shortest crosses a pass, as where the leads into
            # passes round one round island all lie on one line, one beside it
            # may not
            out = []
            for c in sorted(cands):
                if c[0] > 2 * step + 1e-3 or len(out) == 6:
                    break
                if all(math.hypot(c[2][0] - o[2][0], c[2][1] - o[2][1]) > 0.1 for o in out):
                    out.append(c)
            return out
        for i_, (k, p, e) in enumerate(closed):
            pts = _samples(p)
            for ch in chains:
                if ch['tail'] is not None:
                    t = ch['tail'][0].geometry
                    for d, _, (x, y) in nearest((math.hypot(x - t.x, y - t.y), (t.x, t.y), (x, y))
                                                for x, y in pts):
                        options.append((ch['tail'][1] <= k, d, i_, ch, t,
                                        adsk.core.Point3D.create(x, y, 0)))
                elif ch['open'] and k - 2 <= ch['k'] <= k + 2:
                    near_ = _samples(ch['curves'], 0.05)
                    for d, a_, b_ in nearest(min((math.hypot(x - u, y - v), (u, v), (x, y))
                                                 for u, v in near_) for x, y in pts):
                        options.append((ch['k'] <= k, d, i_, ch, adsk.core.Point3D.create(*a_, 0),
                                        adsk.core.Point3D.create(*b_, 0)))
        joined = None
        for _, d, i_, ch, a_, b_ in sorted(options, key=lambda o: o[:2]):
            if d > 2 * step + 1e-3:
                continue
            if _too_near([[_Seg(a_, b_)]], rising, TOOL_R - 0.002) or                     _crosses((a_.x, a_.y), (b_.x, b_.y), polys):
                continue
            k, p, e = closed.pop(i_)
            q = _reopen(sk, p, e, b_)
            s0, s1 = _path_ends(q)
            if ch['tail'] is not None:
                link = sk.sketchCurves.sketchLines.addByTwoPoints(ch['tail'][0], s0)
                ch['curves'] = ch['curves'] + [link] + q
            else:
                before, after, qp = _split_path(sk, ch['curves'], a_)
                link = sk.sketchCurves.sketchLines.addByTwoPoints(qp, s0)
                ch['curves'] = before + [link] + q
                ch['open'] = False
                if after:
                    chains.append({'curves': list(reversed(after)), 'tail': None,
                                   'open': not before, 'k': ch['k']})
            ch['tail'] = (s1, k)
            joined = ch
            break
        if joined is None:  # none reached: the one farthest out starts a chain of its own
            k, p, e = closed.pop(0)
            chains.append({'curves': p, 'tail': (_path_ends(p, e)[1], k), 'open': False,
                           'k': k, 'entry': e})
    return [(ch['curves'], ch.get('entry')) for ch in chains]


def _run_island(sk, run, ring, face, far):
    """The walls of `run` drawn as an island: closed round the outside of the
    part, `far` cm beyond its outline, the way that leaves the floor outside.
    The passes round it then run along the walls and out to the outline cut's
    path, and its far side lies beyond that path, where they are cut back."""
    ws = _draw_walls(sk, run)
    a_, b_ = _path_ends(ws)
    X0, X1 = min(x for x, _ in ring) - far, max(x for x, _ in ring) + far
    Y0, Y1 = min(y for _, y in ring) - far, max(y for _, y in ring) + far
    corners = [(X0, Y0), (X1, Y0), (X1, Y1), (X0, Y1)]  # side k runs from corner k on

    rings = [(_loop_ring(lp), lp.isOuter) for lp in face.loops]
    outer = [r for r, o in rings if o][0]

    def on_floor(x, y):
        return _inside(outer, x, y) and not any(_inside(r, x, y) for r, o in rings if not o)

    def to_box(p):
        # straight out to the nearest side of the box that the line reaches
        # without crossing the floor: that point, and the side
        x, y = p.geometry.x, p.geometry.y
        for k in sorted(range(4), key=lambda k: (y - Y0, X1 - x, Y1 - y, x - X0)[k]):
            q = [(x, Y0), (X1, y), (x, Y1), (X0, y)][k]
            L = math.hypot(q[0] - x, q[1] - y)
            n = max(2, int(L / 0.02))
            # from 0.1 mm out: the run's end lies on the floor's edge
            if not any(on_floor(x + (q[0] - x) * j / n, y + (q[1] - y) * j / n)
                       for j in range(1, n + 1) if L * j / n > 0.01):
                return q, k
        return None, None
    (pa, ka), (pb, kb) = to_box(a_), to_box(b_)
    if pa is None or pb is None:
        for c in ws:
            c.deleteMe()
        return None

    def way(step_):  # the corners from b_'s side round to a_'s, one way or the other
        out, k = [], kb
        if ka == kb:  # the same side: straight along it, or all the way round
            (cx, cy), (dx, dy) = corners[kb], corners[(kb + 1) % 4]
            t = lambda p: (p[0] - cx) * (dx - cx) + (p[1] - cy) * (dy - cy)
            if (t(pa) < t(pb)) != (step_ == 1):
                return []
            return [corners[(kb + step_ * j + (1 if step_ == 1 else 0)) % 4] for j in range(4)]
        while k != ka:
            k = (k + step_) % 4
            out.append(corners[k] if step_ == 1 else corners[(k + 1) % 4])
        return out
    q = face.pointOnFace
    walls_pts, node = [], a_  # the walls as a polyline from a_ to b_
    for c in ws:
        walls_pts += _walk_points(c, node)
        sp, ep = c.startSketchPoint, c.endSketchPoint
        node = ep if sp.geometry.distanceTo(node.geometry) < 1e-5 else sp
    best = None
    for step_ in (1, -1):
        route = [pb] + way(step_) + [pa]
        if not _inside(walls_pts + route, q.x, q.y):
            best = route
            break
    if best is None:
        for c in ws:
            c.deleteMe()
        return None
    lines, node = [], b_
    for x, y in best:
        ln = sk.sketchCurves.sketchLines.addByTwoPoints(node, adsk.core.Point3D.create(x, y, 0))
        ln.isConstruction = True
        lines.append(ln)
        node = ln.endSketchPoint
    ln = sk.sketchCurves.sketchLines.addByTwoPoints(node, a_)
    ln.isConstruction = True
    return ws + lines + [ln]


def _island_chains(sk, face, n, ring, left_out):
    """The passes round the islands of a floor open to the side: n of them,
    the first a tool radius off the islands, each further one 0.6 x the end
    mill's diameter farther out (see _island_passes), joined into chains
    (see _join_closed). A floor with runs of walls along its sides as well
    has each run drawn as one more island, closed round the outside of the
    part (see _run_island), so that its passes and the islands' meet and join
    rather than cross. Each pass left out goes on `left_out` as (offset cm,
    why). Returns _join_closed's [(chain, entry)]."""
    step = 0.6 * ENDMILL_D / 10
    rising = [q for e in _rising_edges(face) for q in _edge_points(e)]
    over = _walls_over(face)
    walls = [_draw_walls(sk, run, True) for run in _islands(face)]
    far = TOOL_R + n * step + 0.2
    for run in _open_walls(face)[0]:
        w = _run_island(sk, run, ring, face, far)
        if w is None:
            left_out.append((TOOL_R, 'a run of walls cannot be closed round the part'))
        else:
            walls.append(w)
    levels = []
    for k in range(n):
        d = TOOL_R + k * step
        got = _island_passes(sk, walls, d, ring, face) if walls else None
        if got and _too_near([p for p, _ in got], over, TOOL_R - 0.002):
            for c in [c for p, _ in got for c in p]:
                if c.isValid:
                    c.deleteMe()
            got = False
        if not got:
            left_out.append((d, 'it would cut into a wall' if got is False else
                             WHY[0] if walls else 'the floor has no islands'))
            continue
        levels.append((k, got))
    # where a pass vanishes, the floor too narrow for it, the pass before it
    # can leave a strip uncut, up to 0.6 x the end mill's diameter less its
    # radius wide: a pass one tool radius beyond that one reaches it
    for k in _gap_levels(face, levels, rising, step):
        d = TOOL_R + k * step + TOOL_R - 0.001
        got = _island_passes(sk, walls, d, ring, face)
        if got and _too_near([p for p, _ in got], over, TOOL_R - 0.002):
            for c in [c for p, _ in got for c in p]:
                if c.isValid:
                    c.deleteMe()
            got = None
        if got:
            levels.append((k + 0.5, got))
    # where every pass closes round the islands short of the outline cut's
    # path, passes farther out until one reaches it, so that the chain enters
    # from there, not down a hole drilled in the floor
    k = n
    while levels and k < n + 4 and all(e is not None for _, got in levels for _, e in got):
        got = _island_passes(sk, walls, TOOL_R + k * step, ring, face)
        if got and _too_near([p for p, _ in got], over, TOOL_R - 0.002):
            for c in [c for p, _ in got for c in p]:
                if c.isValid:
                    c.deleteMe()
            got = None
        if got:
            levels.append((k, got))
        k += 1
    levels.sort(key=lambda kg: kg[0])
    for c in [c for ws in walls for c in ws]:
        if c.isValid:
            c.deleteMe()
    return _join_closed(sk, levels, step, over, ring)


def _gap_levels(face, levels, rising, step):
    """The offsets k after which the passes `levels` ([(k, [(path, entry)])])
    leave the floor uncut: the floor sampled every 0.2 mm (coarser on a large
    floor), a point uncut when it lies over a tool radius from every pass and
    from every wall (what lies nearer a wall is an inside corner, which a
    corners pass cuts); its distance from the walls gives k."""
    if not rising or not levels:
        return []
    rings = [(_loop_ring(lp), lp.isOuter) for lp in face.loops]
    outer = [r for r, o in rings if o][0]
    x0, x1 = min(x for x, _ in outer), max(x for x, _ in outer)
    y0, y1 = min(y for _, y in outer), max(y for _, y in outer)
    h = max(0.02, math.sqrt((x1 - x0) * (y1 - y0) / 20000))
    cut = _near_points([q for _, got in levels for p, _ in got for q in _samples(p, 0.01)],
                       TOOL_R)
    corner = _near_points(rising, TOOL_R + 0.002)
    few = rising[::5]
    ks = set()
    for i in range(int((x1 - x0) / h) + 1):
        for j in range(int((y1 - y0) / h) + 1):
            x, y = x0 + i * h, y0 + j * h
            if not _inside(outer, x, y) or any(_inside(r, x, y) for r, o in rings if not o)                     or corner(x, y) or cut(x, y):
                continue
            rho = min(math.hypot(x - u, y - v) for u, v in few)
            ks.add(max(0, int((rho - 2 * TOOL_R) // step)))
    return sorted(k for k in ks if any(k == k_ for k_, _ in levels))


def _walk_points(c, a_):
    """(x, y) points every 0.1 mm along sketch curve c, from its end a_ on, but for its last."""
    ev = c.geometry.evaluator
    ok, t0, t1 = ev.getParameterExtents()
    if c.startSketchPoint.geometry.distanceTo(a_.geometry) > 1e-5:
        t0, t1 = t1, t0
    n = max(2, int(c.length / 0.01))
    return [(p.x, p.y) for p in (ev.getPointAtParameter(t0 + (t1 - t0) * k / n)[1]
                                 for k in range(n))]


def _near_points(points, clear):
    """A test of whether (x, y) lies within `clear` cm of any of the points."""
    cell = max(clear, 0.01)
    grid = {}
    for x, y in points:
        grid.setdefault((math.floor(x / cell), math.floor(y / cell)), []).append((x, y))

    def near(x, y):
        i, j = math.floor(x / cell), math.floor(y / cell)
        return any(math.hypot(x - u, y - v) < clear for di in (-1, 0, 1) for dj in (-1, 0, 1)
                   for u, v in grid.get((i + di, j + dj), ()))
    return near


def _too_near(paths, walls, clear):
    """Does any of the paths (lists of sketch curves) come within `clear` cm of
    the wall points (x, y)?"""
    near = _near_points(walls, clear)
    for path in paths:
        for c in path:
            ev = c.geometry.evaluator
            ok, t0, t1 = ev.getParameterExtents()
            n = max(2, int(c.length / 0.01))
            for k in range(n + 1):
                q = ev.getPointAtParameter(t0 + (t1 - t0) * k / n)[1]
                if near(q.x, q.y):
                    return True
    return False


def _same_path(p, q, tol=1e-4):
    """True when two sketched paths run over the same points, either way round,
    within `tol` cm. Rounding the points instead would split a pair that lands
    on a rounding boundary, such as the two passes 1.5875 mm off the walls of a
    3.175 mm slot."""
    if len(p) != len(q):
        return False
    xy = lambda sp: (sp.geometry.x, sp.geometry.y)
    near = lambda a, b: abs(a[0] - b[0]) <= tol and abs(a[1] - b[1]) <= tol
    left = [(xy(c.startSketchPoint), xy(c.endSketchPoint)) for c in q]
    for c in p:
        s, e = xy(c.startSketchPoint), xy(c.endSketchPoint)
        k = next((i for i, (a, b) in enumerate(left) if (near(s, a) and near(e, b))
                  or (near(s, b) and near(e, a))), None)
        if k is None:
            return False
        left.pop(k)
    return True


def _simplify(pts, tol):
    """The polyline `pts` ((x, y), cm) with the points it can do without
    dropped, keeping it within `tol` cm of them (Douglas-Peucker)."""
    if len(pts) < 3:
        return list(pts)
    (x0, y0), (x1, y1) = pts[0], pts[-1]
    L = math.hypot(x1 - x0, y1 - y0)
    dev = [abs((x1 - x0) * (y - y0) - (y1 - y0) * (x - x0)) / L if L > 1e-12
           else math.hypot(x - x0, y - y0) for x, y in pts[1:-1]]
    k = max(range(len(dev)), key=lambda i: dev[i])
    if dev[k] <= tol:
        return [pts[0], pts[-1]]
    return _simplify(pts[:k + 2], tol)[:-1] + _simplify(pts[k + 1:], tol)


def _pass_path(sk, run, walls, d, ring, face, windows=()):
    """One contour pass along a pocket's open walls (`run`, co-edges, drawn as
    `walls`, see _draw_walls): the tool centre's path `d` cm off the walls,
    sketched, with a line at each end out to the outline cut's path, one tool
    radius outside the outline (`ring`); an end already beyond that path is cut
    back to it instead. One end may instead run on into a through window
    (`windows`, their rings), as a ledge open to the outside and to a window
    has it: until the tool is a radius inside the window, clear of the floor
    and of the window's walls. The tool then starts at the other end, where
    the outline cut has cleared the stock for its plunge. The path keeps a
    tool radius off every wall above the floor (see _walls_over): near an end
    it is cut back from that end instead, and where it strays past the
    outline cut's path between its ends it follows that path. The curves in
    the order the tool follows them, or None (leaving nothing sketched) when
    an end, run on 10 mm, meets neither."""
    q = face.pointOnFace
    coll = adsk.core.ObjectCollection.create()
    for c in walls:
        coll.add(c)
    try:
        curves = list(sk.offset(coll, adsk.core.Point3D.create(q.x, q.y, 0), d))
    except RuntimeError:
        return None
    for c in curves:
        c.isConstruction = False
    # chain the offset curves, from the end beside the run's start
    # the run's start, by the edge's vertices: its evaluator can run the other way
    s0 = (run[0].edge.endVertex if run[0].isOpposedToEdge else run[0].edge.startVertex).geometry
    pts = lambda c: (c.startSketchPoint, c.endSketchPoint)
    near = lambda p, r: p.geometry.distanceTo(r.geometry) < 1e-5
    ends = [p for c in curves for p in pts(c)
            if sum(1 for c2 in curves for p2 in pts(c2) if near(p, p2)) == 1]
    if len(ends) != 2:
        for c in curves:
            c.deleteMe()
        return None
    start = min(ends, key=lambda p: math.hypot(p.geometry.x - s0.x, p.geometry.y - s0.y))
    order, node, left = [], start, list(curves)
    while left:
        c = next((c for c in left if any(near(p, node) for p in pts(c))), None)
        if c is None:
            for c in curves:
                c.deleteMe()
            return None
        left.remove(c)
        order.append(c)
        a_, b_ = pts(c)
        node = b_ if near(a_, node) else a_
    stop = node

    def outside(x, y):  # distance outside the outline, negative inside
        dd = _ring_clearance((ring, [], None), x, y)
        return -dd if _inside(ring, x, y) else dd

    clear = _near_points(_walls_over(face), TOOL_R - 0.002)

    def seg_clear(a_, b_):  # the tool kept a radius off the walls from a_ to b_
        n = max(2, int(math.hypot(b_[0] - a_[0], b_[1] - a_[1]) / 0.005))
        return not any(clear(a_[0] + (b_[0] - a_[0]) * k / n, a_[1] + (b_[1] - a_[1]) * k / n)
                       for k in range(n + 1))

    def nearest(x, y):  # the outline's point nearest (x, y): (distance, x, y)
        best = None
        for (x1, y1), (x2, y2) in zip(ring, ring[1:] + ring[:1]):
            L2 = (x2 - x1) ** 2 + (y2 - y1) ** 2
            t = 0 if L2 < 1e-12 else max(0, min(1, ((x - x1) * (x2 - x1) + (y - y1) * (y2 - y1)) / L2))
            nx, ny = x1 + t * (x2 - x1), y1 + t * (y2 - y1)
            dd = math.hypot(x - nx, y - ny)
            if best is None or dd < best[0]:
                best = (dd, nx, ny)
        return best

    def straight_out(x, y):
        # from (x, y) straight out of the part, square to the outline nearest,
        # to the cut's path: the point, or None
        dd, nx, ny = nearest(x, y)
        if dd < 1e-6:
            return None
        sg = 1 if _inside(ring, x, y) else -1
        vx, vy = sg * (nx - x) / dd, sg * (ny - y) / dd
        L = sg * dd + TOOL_R  # to the cut's path, if the outline runs straight there
        return (x + L * vx, y + L * vy)

    def run_on(p, c):
        # from the end p of curve c, on along c's direction there to the cut's
        # path: the points the tool goes through, and whether it ends in a
        # window; False when p is on the path already or beyond it, None when
        # the line misses it within 10 mm. A wall that meets the outline at a
        # shallow angle, with a sliver of the part outside it, takes the line
        # too far: then it runs on only until the tool can turn straight out
        # of the part, a radius clear of every wall.
        ev = c.geometry.evaluator
        ok, t = ev.getParameterAtPoint(p.geometry)
        ok, v = ev.getFirstDerivative(t)
        n = math.hypot(v.x, v.y)
        ok, t0, t1 = ev.getParameterExtents()
        ok, m = ev.getPointAtParameter((t0 + t1) / 2)
        sg = 1 if (p.geometry.x - m.x) * v.x + (p.geometry.y - m.y) * v.y > 0 else -1
        ux, uy = sg * v.x / n, sg * v.y / n
        x0, y0 = p.geometry.x, p.geometry.y
        f = lambda L: outside(x0 + L * ux, y0 + L * uy) - TOOL_R
        if f(0) > -1e-4:
            return False

        def in_window(L):  # how far the tool is inside a window, less a radius
            x, y = x0 + L * ux, y0 + L * uy
            return max((_ring_clearance((w, [], None), x, y) - TOOL_R - 0.001
                        for w in windows if _inside(w, x, y)), default=-1.0)
        for g in (f, in_window):
            lo, hi, L = 0.0, None, 0.0
            while L < 1.0:
                L += 0.002
                if g(L) >= 0:
                    hi = L
                    break
                lo = L
            if hi is None:
                continue
            lo, hi = _bisect(lambda L: g(L) < 0, lo, hi, 30, True)
            q = adsk.core.Point3D.create(x0 + hi * ux, y0 + hi * uy, 0)
            # an end into a window must not first cross the outline cut's path
            if g is in_window and any(f(hi * k / 50) >= 0 for k in range(51)):
                return None
            if g is f and not seg_clear((x0, y0), (q.x, q.y)):
                break  # it would cut into a wall: turn out sooner
            return ([q], g is in_window)
        L = 0.0
        while L < 1.0:
            a_ = (x0 + L * ux, y0 + L * uy)
            if not seg_clear((x0, y0), a_):
                return None
            b_ = straight_out(*a_)
            if b_ is not None and abs(outside(*b_) - TOOL_R) < 1e-3 and seg_clear(a_, b_):
                P = lambda xy: adsk.core.Point3D.create(xy[0], xy[1], 0)
                return ([P(b_)] if L == 0 else [P(a_), P(b_)], False)
            L += 0.01
        return None

    def trim_back(end, chain):
        # an end beyond the cut's path: cut the chain back to where it crosses
        # the path, from that end; chain runs from that end inward. The new end
        # sketch point, or None when the chain never comes inside the path
        while chain:
            c = chain[0]
            ev = c.geometry.evaluator
            ok, t0, t1 = ev.getParameterExtents()
            ok, te = ev.getParameterAtPoint(end.geometry)
            tf = t1 if abs(te - t0) < abs(te - t1) else t0  # the far end's parameter
            g = lambda tt: (lambda q: outside(q.x, q.y) - TOOL_R)(ev.getPointAtParameter(tt)[1])
            ts = [te + (tf - te) * k / 200 for k in range(201)]
            k = next((k for k, tt in enumerate(ts) if g(tt) <= 0), None)
            if k is None:  # all of this curve lies beyond the path
                a_, b_ = pts(c)
                end = b_ if near(a_, end) else a_
                chain.pop(0)
                c.deleteMe()
                continue
            lo, hi = _bisect(lambda tt: g(tt) > 0, ts[k - 1], ts[k], 40, True)
            ok, q = ev.getPointAtParameter(hi)
            # redraw the curve from its far end to q (SketchCurve.split leaves
            # some curves whole, without an error)
            a_, b_ = pts(c)
            far = b_ if near(a_, end) else a_
            if isinstance(c, adsk.fusion.SketchLine):
                new = sk.sketchCurves.sketchLines.addByTwoPoints(far, q)
            elif isinstance(c, adsk.fusion.SketchArc):
                ok, m = ev.getPointAtParameter((hi + tf) / 2)
                new = sk.sketchCurves.sketchArcs.addByThreePoints(far, m, q)
            else:
                return None
            c.deleteMe()
            chain[0] = new
            a_, b_ = pts(new)
            return a_ if a_.geometry.distanceTo(q) < 1e-5 else b_
        return None

    made = []

    def fail():
        for c in list(order) + made:
            if c.isValid:
                c.deleteMe()
        return None

    # the walls offset can leave the floor: round the end of a wall standing
    # over a deeper pocket beside the floor, where the tool has room above
    # the floor but must keep off that pocket's own walls, and round the
    # outside of a corner where two walls meet, past the outline cut's path.
    # Where the path comes within a radius of the part near an end, it is cut
    # back from that end; where it strays past the outline cut's path between
    # its ends, it follows that path instead, which the outline cut has cleared
    walk, node = [], start  # (curve, parameter from, parameter to), in order
    for c in order:
        ev = c.geometry.evaluator
        ok, t0, t1 = ev.getParameterExtents()
        ok, tn = ev.getParameterAtPoint(node.geometry)
        walk.append((c, t0, t1) if abs(tn - t0) < abs(tn - t1) else (c, t1, t0))
        a_, b_ = pts(c)
        node = b_ if near(a_, node) else a_
    at = lambda i, t: walk[i][0].geometry.evaluator.getPointAtParameter(t)[1]
    smp = []  # (curve index, parameter, x, y) every 0.05 mm or so
    for i, (c, ta, tb) in enumerate(walk):
        n = max(4, int(c.length / 0.005))
        for k in range(0 if i == 0 else 1, n + 1):
            q = at(i, ta + (tb - ta) * k / n)
            smp.append((i, ta + (tb - ta) * k / n, q.x, q.y))
    bad = [clear(x, y) for _, _, x, y in smp]
    lo, hi, k = 0, len(smp) - 1, 0
    while k < len(smp):
        if not bad[k]:
            k += 1
            continue
        j = k
        while j + 1 < len(smp) and bad[j + 1]:
            j += 1
        if k <= len(smp) - 1 - j:  # nearer the start: cut back from there
            lo = max(lo, j + 1)
        else:
            hi = min(hi, k - 1)
        k = j + 1
    if hi - lo < 2:
        return fail()
    out_ = [outside(x, y) - TOOL_R > 1e-4 for _, _, x, y in smp]
    strays, k = [], lo
    while k <= hi and out_[k]:  # an end beyond the path: trim_back's
        k += 1
    while k <= hi:
        if not out_[k]:
            k += 1
            continue
        j = k
        while j + 1 <= hi and out_[j + 1]:
            j += 1
        if j == hi:
            break
        strays.append((k, j))
        k = j + 1
    if lo > 0 or hi < len(smp) - 1 or strays:
        def crossing(a, b):
            # where the path crosses the outline cut's path between samples
            # a and b = a + 1, one inside it and one beyond: (curve index,
            # parameter). Sample a may end the curve before b's
            i, tb = smp[b][0], smp[b][1]
            ta = smp[a][1] if smp[a][0] == i else walk[i][1]
            g = lambda t: (lambda q: outside(q.x, q.y) - TOOL_R)(at(i, t)) > 1e-4
            return i, sum(_bisect(g, ta, tb)) / 2

        def pull(x, y):  # (x, y) beyond the path, moved square onto it
            dd, nx, ny = nearest(x, y)
            return nx + (x - nx) * TOOL_R / dd, ny + (y - ny) * TOOL_R / dd
        pieces, pos = [], (smp[lo][0], smp[lo][1])
        for k, j in strays:
            e_in, e_out = crossing(k - 1, k), crossing(j, j + 1)
            pieces.append(('along', pos, e_in))
            qa, qb = at(*e_in), at(*e_out)
            route = _simplify([(qa.x, qa.y)] + [pull(x, y) for _, _, x, y in smp[k:j + 1]]
                              + [(qb.x, qb.y)], 0.0002)[1:-1]
            pieces.append(('route', qa, [adsk.core.Point3D.create(x, y, 0) for x, y in route] + [qb]))
            pos = e_out
        pieces.append(('along', pos, (smp[hi][0], smp[hi][1])))
        new, node = [], None
        for p in pieces:
            if p[0] == 'route':
                if node is None:
                    node = sk.sketchPoints.add(p[1])
                for q in p[2]:
                    if node.geometry.distanceTo(q) < 1e-5:
                        continue
                    ln = sk.sketchCurves.sketchLines.addByTwoPoints(node, q)
                    new.append(ln)
                    node = ln.endSketchPoint
                continue
            (i0, f0), (i1, f1) = p[1], p[2]
            for i in range(i0, i1 + 1):
                c, ta, tb = walk[i]
                fa, fb = (f0 if i == i0 else ta), (f1 if i == i1 else tb)
                A, B = at(i, fa), at(i, fb)
                if A.distanceTo(B) < 1e-5:
                    continue
                if isinstance(c, adsk.fusion.SketchLine):
                    nc = sk.sketchCurves.sketchLines.addByTwoPoints(node or A, B)
                elif isinstance(c, adsk.fusion.SketchArc):
                    nc = sk.sketchCurves.sketchArcs.addByThreePoints(node or A, at(i, (fa + fb) / 2), B)
                else:
                    for c_ in new:
                        c_.deleteMe()
                    return fail()
                new.append(nc)
                node = nc.endSketchPoint if nc.endSketchPoint.geometry.distanceTo(B) < 1e-5 \
                    else nc.startSketchPoint
        first = at(smp[lo][0], smp[lo][1])
        for c in order:
            c.deleteMe()
        order[:] = new
        if not new:
            return fail()
        a_, b_ = pts(new[0])
        start = min((a_, b_), key=lambda p: p.geometry.distanceTo(first))
        stop = node

    ends_out = []
    for which in (0, 1):
        chain = order if which == 0 else order[::-1]
        end = start if which == 0 else stop
        q = run_on(end, chain[0])
        if q is None:
            return fail()
        into_window = bool(q) and q[1]
        q = q and q[0]  # the points out from the end, the last on the path
        if q is False and outside(end.geometry.x, end.geometry.y) - TOOL_R > 1e-4:
            end = trim_back(end, chain)
            if end is None:
                return fail()
            if which == 0:
                order[:] = chain
            else:
                order[:] = chain[::-1]
        ends_out.append((end, q, into_window))
    (start, qa, wa), (stop, qb, wb) = ends_out
    if wa and wb:  # both ends in windows: nowhere cleared to plunge
        return fail()
    # a pass that still strays past the outline cut's path between its ends
    # would cut the stock round the part beyond what the outline cut clears
    if any(outside(x, y) - TOOL_R > 0.01 for x, y in _samples(order, 0.02)):
        return fail()
    path = list(order)
    for end, route, first in ((start, qa, True), (stop, qb, False)):
        node = end
        for q in route or []:
            ln = sk.sketchCurves.sketchLines.addByTwoPoints(node, q)
            made.append(ln)
            if first:
                path.insert(0, ln)
            else:
                path.append(ln)
            node = ln.endSketchPoint
    if wa:
        path.reverse()
    return path


def _sel_paths(paths):
    """Open chains of sketch curves, each cut from its first curve on."""
    def f(params):
        v = params.itemByName('contours').value
        sels = v.getCurveSelections()
        for curves in paths:
            s = sels.createNewChainSelection()
            s.inputGeometry = list(curves)
            s.isOpen = True
            # the chain runs along its first curve's own direction: reverted when
            # that curve starts where it meets the next one
            first = curves[0]
            nxt = curves[1] if len(curves) > 1 else None
            s.isReverted = nxt is not None and any(
                first.startSketchPoint.geometry.distanceTo(q.geometry) < 1e-5
                for q in (nxt.startSketchPoint, nxt.endSketchPoint))
        v.applyCurveSelections(sels)
    return f


REJECTED = []  # (parameter, point) pairs Fusion refused, reported by build()


def _sel_faces(param, faces):
    def f(params):
        if not faces:
            return  # Fusion refuses an empty list ("Do not have a valid body")
        v = params.itemByName(param).value
        try:
            v.value = list(faces)
        except RuntimeError:
            # keep what Fusion accepts, one at a time, and report the rest
            ok = []
            for e in faces:
                try:
                    v.value = ok + [e]
                    ok.append(e)
                except RuntimeError:
                    g = getattr(e, 'worldGeometry', None) or getattr(e, 'geometry', None)
                    REJECTED.append((param, None if g is None else
                                     (round(mm(g.x), 2), round(mm(g.y), 2), round(mm(g.z), 2))))
            if ok:
                v.value = ok
    return f


def _sel_boundary(faces):
    """A 3D operation's machining boundary: the outer loops of `faces`. Not a
    silhouette selection of the faces: Fusion took that for the silhouette of
    the whole part, and the ball ran over all of the portaPLUTO midplate."""
    def f(params):
        v = params.itemByName('machiningBoundarySel').value
        sels = v.getCurveSelections()
        s = sels.createNewFaceContourSelection()
        s.inputGeometry = list(faces)
        s.loopType = adsk.cam.LoopTypes.OnlyOutsideLoops
        v.applyCurveSelections(sels)
    return f


def _sel_pocket_regions(faces, regions, top, bounded=()):
    # Floors and closed chains go in one applyCurveSelections: a second apply on
    # the same parameter drops the pocket selections made by the first.
    # The API takes a chain's side from its first curve's direction seen along the
    # setup's tool axis: a clockwise chain pockets everything outside it, so
    # clockwise chains are reverted. A chain clockwise from +Z runs
    # counter-clockwise seen by the bottom setup.
    # A floor whose tempId is in `bounded`, one open to the side that no pass
    # cuts (see _make_layout), is pocketed inside its outer loop instead: a
    # pocket selection of such a floor takes some of its edges for open ones, and
    # on the portaPLUTO midplate it ran 0.5 mm onto the shelf beside one.
    def f(params):
        v = params.itemByName('pockets').value
        sels = v.getCurveSelections()
        for face in faces:
            if face.tempId in bounded:
                # with its islands, if it has any (an open floor the 6 mm end mill pockets, _make_layout)
                s = sels.createNewFaceContourSelection()
                s.inputGeometry = [face]
                s.loopType = (adsk.cam.LoopTypes.AllLoops if face.loops.count > 1
                              else adsk.cam.LoopTypes.OnlyOutsideLoops)
                s.sideType = adsk.cam.SideTypes.AlwaysInsideSideType
                continue
            s = sels.createNewPocketSelection()
            s.inputGeometry = [face]
        for r in regions:
            s = sels.createNewChainSelection()
            s.inputGeometry = list(r['curves'])
            s.isOpen = False
            s.isReverted = r['clockwise'] if top else not r['clockwise']
        v.applyCurveSelections(sels)
    return f


def _sel_outer_loop(face):
    """A pocket inside a floor's outer loop, over its islands."""
    def f(params):
        v = params.itemByName('pockets').value
        sels = v.getCurveSelections()
        c = sels.createNewFaceContourSelection()
        c.inputGeometry = [face]
        c.loopType = adsk.cam.LoopTypes.OnlyOutsideLoops
        c.sideType = adsk.cam.SideTypes.AlwaysInsideSideType
        v.applyCurveSelections(sels)
    return f


def _boss_base(face, floor_ids):
    """The pocket floor a boss stands on, for a floor that is a boss's top:
    one loop, every edge falling away to a wall whose foot is an inner loop of
    a pocket floor (`floor_ids`, tempIds); else None."""
    if face.loops.count != 1 or _rising_edges(face):
        return None
    for e in face.edges:
        w = _other_face(e, face)
        if w is None:
            continue
        for we in w.edges:
            if we.tempId == e.tempId:
                continue
            g = _other_face(we, w)
            if g is None or g.tempId not in floor_ids or g.tempId == face.tempId:
                continue
            for lp in g.loops:
                if not lp.isOuter and any(le.tempId == we.tempId for le in lp.edges):
                    return g
    return None


def _sel_stock_contours(regions, inner, faces, top):
    """Stock contours: the closed chains of `regions`, less the closed chains
    of `inner` and the outer loops of floor `faces` inside them. A pocket then
    cuts only where stock is left, and runs the tool over the rest only as far
    as its radius."""
    def f(params):
        v = params.itemByName('stockContours').value
        sels = v.getCurveSelections()
        for r in list(regions) + list(inner):
            s = sels.createNewChainSelection()
            s.inputGeometry = list(r['curves'])
            s.isOpen = False
            s.isReverted = r['clockwise'] if top else not r['clockwise']
        for face in faces:
            s = sels.createNewChainSelection()
            s.inputGeometry = [e for lp in face.loops if lp.isOuter for e in lp.edges]
            s.isOpen = False
        v.applyCurveSelections(sels)
    return f


def _both(*selectors):
    def f(params):
        for sel in selectors:
            if sel is not None:
                sel(params)
    return f


# ------------------------------------------------------------ parameters
# Values below are the lab's, read from its existing setups. Feeds and speeds
# come from the tool preset, not from here.

# Fusion rejects a pocket's entry hole unless the end mill has about 5 x the
# tolerance of room around it: 0.05 mm at the lab's 0.01 mm tolerance. A pocket
# with less room is cut by a contour along its wall instead (_make_layout).
POCKET_TOL = 0.01  # mm
POCKET = {
    'tolerance': '%gmm' % POCKET_TOL,
    'maximumStepover': 'tool_diameter * 0.6',
    # the preset's stepdown, as the lab's own pockets take it; a new 2D pocket
    # otherwise keeps a 0.2 mm default, use_tool_stepdown notwithstanding
    'maximumStepdown': 'tool_stepdown',
    'useStockToLeave': 'false',
    'doRamp': 'true',
    # copper is always entered at a pre-drilled hole, never by a helix or ramp
    'rampType': "'predrill'",
    'compensation': "'left'",
}
CONTOUR = {
    'tolerance': '0.01mm',
    'useStockToLeave': 'false',
    'doRamp': 'false',
    'compensation': "'left'",
    'numberOfFinishingStepovers': '2',
}
DRILL = {  # every drill op, entry holes included, pecks as threads.toml says
    'cycleType': "'%s'" % THREAD_COMMON['drill']['cycle'],
    'peckingDepth': '%gmm' % THREAD_COMMON['drill']['peck'],
    'accumulatedPeckingDepth': '%gmm' % THREAD_COMMON['drill']['accumulated_peck'],
    'chipBreakDistance': '%gmm' % THREAD_COMMON['drill']['chip_break'],
}
# The most a rough bore takes off the wall: two 0.3 mm passes, as the lab bores
# its 4.2 mm holes. A wider hole is pocketed, as the lab cuts its 7 mm holes: a
# 7 mm bore takes seven passes and four times as long.
BORE_MAX_RADIAL = 0.6
BORE = {
    'tolerance': '0.01mm',
    'direction': "'climb'",
    'doMultiplePasses': 'true',
}
THREAD = {
    'doMultiplePasses': 'true',
    # a helical lead-in starts below the bottom height and climbs to it; a flat
    # one stays at it
    'useHelicalLeads': 'false',
}
# The rough face leaves this much on the outer face, and the finishing face
# takes it off after every other cut but the deburr: facing leaves fewer burrs
# than side milling and thread milling. Until then every operation that starts
# at the face starts this much higher.
FACE_ALLOWANCE = 0.2
# The rough pocket leaves this much on its floors, as the rough face does; the
# finishing pocket takes it off in one pass.
POCKET_FLOOR_ALLOWANCE = 0.2
# The facing pockets face this far past the part's outline: the outline cut is
# one end mill wide outside it, and starts on the faced stock (_add_face_patches).
# The main entry is the outline cut's, one radius outside the outline, and Fusion
# wants about 5 x the pocket tolerance of room round an entry hole.
FACE_MARGIN = ENDMILL_D + 5 * POCKET_TOL
# Every operation rapids down to this far above its top height and feeds from
# there; the top height sits at the stock the operation starts on. Fusion's
# default, 5 mm, fed each entry and each drilled hole through 5 mm of air at the
# plunge or drill feed.
FEED_HEIGHT = 1.0  # mm


def _feed_height(params):
    if params.itemByName('feedHeight_offset') is not None:
        _set(params, 'feedHeight_mode', "'from top'")
        _set(params, 'feedHeight_offset', '%gmm' % FEED_HEIGHT)
    # Fusion raises the feed height to the ramp clearance height plus the
    # vertical lead-in radius (0.1 x the tool diameter) when they reach above it
    if params.itemByName('rampClearanceHeight') is not None:
        _set(params, 'rampClearanceHeight', '%gmm' % (FEED_HEIGHT / 2))


def _drill_ends(through):
    """Peck and breakthrough of a drill op, from threads.toml (the lab drills every hole alike)."""
    d = THREAD_COMMON['drill']
    brk = d['through_breakthrough'] if through else d['blind_breakthrough']
    return {'cycleType': "'%s'" % d['cycle'], 'peckingDepth': '%gmm' % d['peck'],
            'accumulatedPeckingDepth': '%gmm' % d['accumulated_peck'],
            'chipBreakDistance': '%gmm' % d['chip_break'], 'breakThroughDepth': '%gmm' % brk,
            'drillTipThroughBottom': 'true' if through else 'false'}


def _thread_passes(name):
    """The most radial passes the thread mill makes at threads.toml's stepover.

    The last pass runs the tool's centre on a helix of radius (modelled hole +
    pitch diameter offset - thread mill diameter) / 2, and each earlier pass one
    stepover further in; Fusion discards a pass whose radius would fall below zero.
    """
    r = THREAD_RECIPES[name]
    with open(TOOLS_FILE, encoding='utf-8') as f:
        tool = [t for t in json.load(f)['data'] if t.get('description') == r['thread_mill']][0]
    helix = (r['modelled_hole'] + r['pitch_diameter_offset'] - tool['geometry']['DC']) / 2
    return max(1, math.floor(helix / THREAD_COMMON['thread']['stepover'] + 1e-9) + 1)


def _thread_params(name, through, allow=0.0):
    """Thread-mill parameters for one thread size, from threads.toml; `allow` is
    the material still on the face above the hole top."""
    r, c = THREAD_RECIPES[name], THREAD_COMMON['thread']
    return dict(THREAD, direction="'%s'" % c['direction'], threadPitch='%gmm' % r['pitch'],
                pitchDiameterOffset='%gmm' % r['pitch_diameter_offset'],
                numberOfStepovers=str(_thread_passes(name)), stepover='%gmm' % c['stepover'],
                topHeight_offset='%gmm' % (c['top_offset'] + allow),
                bottomHeight_offset='%gmm' % (c['through_bottom_offset'] if through
                                              else c['blind_bottom_offset']))
CHAMFER_TIP_MAX = 0.5   # the chamfering bit's point below the chamfer, in mm, where there is room
CHAMFER_TIP_MIN = 0.1   # and at least this, so the point doesn't cut the edge
CHAMFER_CLEAR = 0.1     # the point kept this far above floors and the tabs
# A modelled chamfer: the chamfering bit's 45-degree cone (3.175 mm across, its
# point 0.1 mm across) reaches 1.5375 mm out from its point's edge, which must go
# at least CHAMFER_TIP_MIN below the chamfer, so the widest chamfer it cuts is
# 1.4375 mm; a slope within CHAMFER_ANGLE_TOL degrees of 45 counts.
CHAMFER_REACH = (3.175 - 0.1) / 2
CHAMFER_R, CHAMFER_TIP_R = 3.175 / 2, 0.1 / 2  # the bit's radius and its point's
CHAMFER_ANGLE_TOL = 0.5
# A modelled chamfer is cut this much deeper at each pass, the last pass the full
# chamfer: one pass the full width loads the bit's whole cone at once.
CHAMFER_STEPDOWN = 0.2
CHAMFER_OP = {
    'tolerance': '0.01mm',
    'chamferWidth': '0.1mm',
    'chamferTipOffset': '0.5mm',
    'chamferClearance': '0.1mm',
    'doLeadIn': 'true',
    'doLeadOut': 'true',
    'entry_radius': '0',
}


def _bottom_below_part_top(depth_mm, margin):
    """Bottom height at `depth_mm` below the part's top face (in this setup's view).

    Fusion has no "from model top" mode, so heights are measured from the stock
    top; the part sits centred in the stock's thickness, `margin` below its top.
    """
    return {'bottomHeight_mode': "'from stock top'",
            'bottomHeight_offset': '%.4fmm' % (-(margin + depth_mm))}


def _top_below_part_top(depth_mm, margin):
    return {'topHeight_mode': "'from stock top'",
            'topHeight_offset': '%.4fmm' % (-(margin + depth_mm))}


def _stage_plan(start, target, mill_end, reach):
    """Drill to `target` and mill to `mill_end` (depths, mm), drilling at most
    `reach` below the material the drill starts in: drill as deep as it
    reaches, mill down to there, drill on from the milled floor, and so on, as
    the lab does by hand. Returns ([('drill' or 'mill', top, bottom)], whether
    the drill reaches `target`)."""
    seq, d = [], start
    m = start
    while True:
        e = min(d + reach, target)
        seq.append(('drill', d, e))
        if e >= target - 1e-6:
            if mill_end > m + 1e-6:
                seq.append(('mill', m, mill_end))
            return seq, True
        me = min(e, mill_end)
        if me <= m + 1e-6:  # milled to the end, and the drill still falls short
            seq.pop()
            return seq, False
        seq.append(('mill', m, me))
        m = d = me


def _small_fits(radius, depth):
    """The small end mills no wider than 2 x radius (mm) that reach the depth."""
    return [t for t in SMALL_ENDMILLS if t[1] / 2 <= radius + 1e-3 and t[2] >= depth + 0.5]


def _small_choice(plan, fits):
    """The small end mill (desc, d) for a cut any of `fits` can make, or (None,
    None). The part uses as few small end mills as it can:
    build's first dry run collects every cut's `fits` in plan['small_needs'],
    _small_set picks the fewest end mills that serve them all, and each cut
    then takes the largest of those that fits it."""
    if not fits:
        return None, None
    needs = plan.get('small_needs')
    if needs is not None:
        needs.append(frozenset(t[0] for t in fits))
    chosen = plan.get('small_set')
    pool = [t for t in fits if chosen is None or t[0] in chosen] or fits
    t = max(pool, key=lambda t: t[1])
    return t[0], t[1]


def _small_set(needs):
    """The fewest small end mills such that each need (a set of end mills that
    would do) has one, the largest where there is a choice. Each need is a run
    of neighbours in SMALL_ENDMILLS (those narrow enough that reach deep
    enough), so taking, for the need whose widest end mill is narrowest, that
    end mill, and repeating, is the fewest."""
    order = {t[0]: t[1] for t in SMALL_ENDMILLS}
    chosen = set()
    for need in sorted(needs, key=lambda n: max(order[x] for x in n)):
        if not need & chosen:
            chosen.add(max(need, key=lambda x: order[x]))
    return chosen


# ------------------------------------------------------------- the vise
# The lab's fixture, from Saunders Machine Works' published models: the Carvera
# fixture plate (inch) and a Gen3 hobby mod vise (1/4") with two smooth insert
# bars, assembled as in the lab's design 2026-01-18_slab-fixture-3-axis (less
# its 4th-axis module). In fixture coordinates (mm) the plate spans x 0..357,
# y 0..240, z -17.78..0; the fixed jaw's insert bar faces -X at x = 242.93, the
# adjustable one faces +X at x = 186.72, both bars span y 124.64..220.14 and
# top out at z = 29.53. The lab grips the stock 4.3 mm deep with the jaws on the
# stock's Y edges, the fixed jaw on the back (+Y) edge, and attaches the plate's
# corner (0, 0, -17.78) to the Carvera's table.

SMW_URL = 'https://saundersmachineworks.com/cdn/shop/files/'
SMW_FILES = {'plate': 'Makera_Carvera_Fixture_Plate.step',
             'vise': 'Gen3_Hobby_Mod_Vise_Inch.step',
             'bar': 'S1822_Gen3_Smooth_Insert_Bar.step'}
# (file, bodies whose path contains this, turn about Z in degrees, shift in mm,
#  moves with the adjustable jaw), measured from the lab's fixture design.
# The vise's own file has the adjustable side where the lab's design has it.
SMW_PLACEMENTS = [
    ('plate', 'INCH Plate', 0, (2.0, 0.0, 1.27), False),
    ('vise', 'Fixed Side', -90, (280.354, 172.388, 0.0), False),
    ('vise', 'Adjustable Side', -90, (280.354, 172.388, 0.0), True),
    ('bar', '', 90, (249.283, 172.388, 29.528), False),
    ('bar', '', 90, (180.369, 172.388, 29.528), True),
]
FIXTURE_CACHE = os.path.join(os.path.dirname(CACHE_DIR), 'fixture')
FX_FIXED_FACE = 242.93
FX_ADJ_FACE = 186.72
FX_JAW_CENTRE = (124.64 + 220.14) / 2
FX_JAW_WIDTH = 220.14 - 124.64  # the insert bars' length, across the vise
FX_JAW_TOP = 29.53
FX_PLATE_CORNER = (0.0, 0.0, -17.78)
FX_MAX_OPENING = 210.0  # how far the lab's vise opens; build warns past it
GRIP = 4.3
# How close a tool may come to the vise (mm), radially and axially. On the
# portaPLUTO midplate, Fusion's default of 5 mm left copper by the bottom vise's
# insert bars, which grip the part's X faces. The tools stayed 5 mm below the
# bars, 1 mm short of a pocket floor that runs out to the part's side (16.9 mm3
# of copper), and the ball end mill kept off the slope by a bar's end (a patch
# up to 0.4 mm thick). At 1 mm both were cut, and the simulation found no
# collision with the vise.
FIXTURE_CLEARANCE = 1.0


def _step_bodies(path):
    """[(occurrence path, temporary body)] of a STEP file, via a throwaway document."""
    app = _app()
    keep = app.activeDocument
    im = app.importManager
    doc = im.importToNewDocument(im.createSTEPImportOptions(path))
    tb = adsk.fusion.TemporaryBRepManager.get()
    out = []
    try:
        root = adsk.fusion.FusionDocument.cast(doc).design.rootComponent
        out += [('', tb.copy(b)) for b in root.bRepBodies]
        for occ in root.allOccurrences:
            out += [(occ.fullPathName, tb.copy(b)) for b in occ.bRepBodies]
    finally:
        doc.close(False)
        keep.activate()
    return out


def _assemble_fixture():
    """Download the Saunders models and place them in fixture coordinates.

    Returns [(body, moves_with_jaw)]. Checks that the insert bars' faces land
    on FX_FIXED_FACE and FX_ADJ_FACE, in case Saunders changes a model.
    """
    os.makedirs(FIXTURE_CACHE, exist_ok=True)
    parts = {}
    for key, name in SMW_FILES.items():
        path = os.path.join(FIXTURE_CACHE, name)
        if not os.path.exists(path):
            req = urllib.request.Request(SMW_URL + name, headers={'User-Agent': 'carvera-cam'})
            with urllib.request.urlopen(req, timeout=60) as r:
                data = r.read()
            with open(path, 'wb') as f:
                f.write(data)
        parts[key] = _step_bodies(path)
    tb = adsk.fusion.TemporaryBRepManager.get()
    out = []
    for key, match, turn, shift, moves in SMW_PLACEMENTS:
        m = adsk.core.Matrix3D.create()
        m.setToRotation(math.radians(turn), adsk.core.Vector3D.create(0, 0, 1),
                        adsk.core.Point3D.create(0, 0, 0))
        t = adsk.core.Matrix3D.create()
        t.translation = adsk.core.Vector3D.create(*[v / 10 for v in shift])
        m.transformBy(t)
        for path, b in parts[key]:
            if match in path:
                c = tb.copy(b)
                tb.transform(c, m)
                out.append((c, moves))
    # the insert bars are the bodies that reach the jaws' top
    faces = {False: [], True: []}
    for c, moves in out:
        bb = c.boundingBox
        if abs(bb.maxPoint.z * 10 - FX_JAW_TOP) < 0.05:
            faces[moves].append(round((bb.maxPoint.x if moves else bb.minPoint.x) * 10, 3))
    if not (faces[False] and faces[True]
            and all(abs(x - FX_FIXED_FACE) < 0.05 for x in faces[False])
            and all(abs(x - FX_ADJ_FACE) < 0.05 for x in faces[True])):
        raise RuntimeError('the Saunders vise models no longer line up with the lab fixture '
                           '(jaw faces at %s); update SMW_PLACEMENTS' % faces)
    return out


def _fixture_bodies():
    """The fixture's bodies as temporary B-Reps in fixture coordinates: [(body, moves_with_jaw)].

    Assembled once from the Saunders models, then cached as an .smt file.
    """
    smt = os.path.join(FIXTURE_CACHE, 'fixture.smt')
    meta = os.path.join(FIXTURE_CACHE, 'fixture.json')
    key = json.dumps([SMW_FILES, SMW_PLACEMENTS])
    tb = adsk.fusion.TemporaryBRepManager.get()
    try:
        with open(meta, encoding='utf-8') as f:
            m = json.load(f)
        if m['key'] == key and os.path.exists(smt):
            bodies = tb.createFromFile(smt)
            if bodies.count == len(m['moves']):
                return [(bodies.item(i), mv) for i, mv in enumerate(m['moves'])]
    except (OSError, ValueError, KeyError, RuntimeError):
        pass
    out = _assemble_fixture()
    tb.exportToFile([c for c, _ in out], smt)
    with open(meta, 'w', encoding='utf-8') as f:
        json.dump({'key': key, 'moves': [mv for _, mv in out]}, f)
    return out


def _stock_box(body, stock):
    """The top setup's stock box in model coordinates, in cm: ((x0, y0, z0), (x1, y1, z1))."""
    bb = body.boundingBox
    lo, hi = bb.minPoint, bb.maxPoint
    sx, sy, sz = stock['x'] / 10, stock['y'] / 10, stock['z'] / 10
    # centred along X, set off an end (stock "end", see _stock_end), or placed
    # by x_mode and x_offset
    cx = (lo.x + hi.x) / 2
    if stock.get('x_end'):
        cx = (hi.x + stock['x_offset'] / 10 - sx / 2 if stock['x_end'] > 0
              else lo.x - stock['x_offset'] / 10 + sx / 2)
    elif stock.get('x_mode') == 'left':
        cx = lo.x - stock.get('x_offset', 10) / 10 + sx / 2
    elif stock.get('x_mode') == 'right':
        cx = hi.x + stock.get('x_offset', 10) / 10 - sx / 2
    if stock.get('y_mode', 'back') == 'back':
        y1 = hi.y + stock.get('y_offset', 10) / 10
        y0 = y1 - sy
    elif stock.get('y_mode') == 'front':
        y0 = lo.y - stock.get('y_offset', 10) / 10
        y1 = y0 + sy
    else:
        cy = (lo.y + hi.y) / 2
        y0, y1 = cy - sy / 2, cy + sy / 2
    z0 = lo.z - stock['bottom'] / 10
    return (cx - sx / 2, y0, z0), (cx + sx / 2, y1, z0 + sz)


def _vise_matrices_x(box, held_bottom, held_top):
    """Placements (fixed side, adjustable side) of the fixture for the bottom
    setup of snip-off tabs: the part cut free, held by its X faces (the
    jaws close along the model's X), turned 180 degrees about X through its
    centre, as the operator turns it. Otherwise as _vise_matrices."""
    (x0, y0, _), (x1, y1, _) = box
    cy = (y0 + y1) / 2
    grip = min(GRIP, (held_top - held_bottom) * 10 - 1.0) / 10
    # fixture X (towards the fixed jaw) -> +X, fixture Y -> +Y, Z -> Z
    origin = adsk.core.Point3D.create(x1 - FX_FIXED_FACE / 10, cy - FX_JAW_CENTRE / 10,
                                      held_bottom - (FX_JAW_TOP / 10 - grip))
    m = adsk.core.Matrix3D.create()
    m.setWithCoordinateSystem(origin, adsk.core.Vector3D.create(1, 0, 0),
                              adsk.core.Vector3D.create(0, 1, 0),
                              adsk.core.Vector3D.create(0, 0, 1))
    opening = (x1 - x0) * 10
    shift = adsk.core.Matrix3D.create()
    shift.translation = adsk.core.Vector3D.create(
        (FX_FIXED_FACE - opening - FX_ADJ_FACE) / 10, 0, 0)
    adj = shift.copy()
    adj.transformBy(m)
    flip = adsk.core.Matrix3D.create()
    flip.setToRotation(math.pi, adsk.core.Vector3D.create(1, 0, 0),
                       adsk.core.Point3D.create(0, cy, 0))
    m.transformBy(flip)
    adj.transformBy(flip)
    return m, adj


def _vise_matrices(box, held_bottom, held_top, flipped, jaw_x):
    """Placements (fixed side, adjustable side) of the fixture for one setup.

    held_bottom..held_top is the stock's Z extent in the setup's own upright
    frame. For the bottom setup that frame is the model turned 180 degrees about
    Y through the stock's centre, as the setup's WCS turns it: the stock turns
    about the jaws' axis, so its back edge stays on the fixed jaw. jaw_x is the
    jaws' centre along the stock in the top setup's frame, in cm (plan
    "stock_cx").
    """
    (x0, y0, _), (x1, y1, _) = box
    cx = (x0 + x1) / 2
    if flipped:  # the flip below mirrors X about the stock's centre, so the jaws
        jaw_x = 2 * cx - jaw_x  # grip the same stretch of the part in both setups
    grip = min(GRIP, (held_top - held_bottom) * 10 - 1.0) / 10
    # fixture X (towards the fixed jaw) -> +Y, fixture Y -> -X, Z -> Z
    origin = adsk.core.Point3D.create(jaw_x + FX_JAW_CENTRE / 10,
                                      y1 - FX_FIXED_FACE / 10,
                                      held_bottom - (FX_JAW_TOP / 10 - grip))
    m = adsk.core.Matrix3D.create()
    m.setWithCoordinateSystem(origin, adsk.core.Vector3D.create(0, 1, 0),
                              adsk.core.Vector3D.create(-1, 0, 0),
                              adsk.core.Vector3D.create(0, 0, 1))
    opening = (y1 - y0) * 10
    shift = adsk.core.Matrix3D.create()
    shift.translation = adsk.core.Vector3D.create(
        (FX_FIXED_FACE - opening - FX_ADJ_FACE) / 10, 0, 0)
    adj = shift.copy()
    adj.transformBy(m)
    if flipped:
        flip = adsk.core.Matrix3D.create()
        flip.setToRotation(math.pi, adsk.core.Vector3D.create(0, 1, 0),
                           adsk.core.Point3D.create(cx, 0, 0))
        m.transformBy(flip)
        adj.transformBy(flip)
    return m, adj


def _add_vise(design, name, bodies, fixed, adj):
    """Add the fixture as one component named `name`; returns (occurrence, table attach point)."""
    root = design.rootComponent
    occ = root.occurrences.addNewComponent(adsk.core.Matrix3D.create())
    comp = occ.component
    comp.name = name
    tb = adsk.fusion.TemporaryBRepManager.get()
    parametric = design.designType == adsk.fusion.DesignTypes.ParametricDesignType
    bf = comp.features.baseFeatures.add() if parametric else None
    if bf:
        bf.startEdit()
    try:
        for b, moves in bodies:
            c = tb.copy(b)
            tb.transform(c, adj if moves else fixed)
            comp.bRepBodies.add(c, bf) if bf else comp.bRepBodies.add(c)
    finally:
        if bf:
            bf.finishEdit()
    # the plate's corner is rounded, so the attach point is a construction
    # point there, as in the fixture design (Point1)
    corner = adsk.core.Point3D.create(*[v / 10 for v in FX_PLATE_CORNER])
    corner.transformBy(fixed)
    sk = comp.sketches.add(comp.xYConstructionPlane)
    sk.name = LAYOUT_SKETCH + ' table attach'
    sp = sk.sketchPoints.add(sk.modelToSketchSpace(corner))
    ci = comp.constructionPoints.createInput()
    ci.setByPoint(sp)
    cp = comp.constructionPoints.add(ci)
    cp.name = 'table attach'
    sk.isVisible = False
    return occ, cp.createForAssemblyContext(occ)


def _drill_tip(d):
    """Length (mm) of a 130 degree drill point of diameter d mm."""
    return d / 2 / math.tan(math.radians(65))


def _planned_cuts(a, plan, box):
    """Where each setup's cuts reach, for the check against the vise: per side,
    (what, (x0, y0, x1, y1), z) in model cm, the footprint of the tool's cutting
    end and the deepest Z it reaches: the lowest for the top setup, the highest
    for the bottom setup, whose tool comes from below. The footprints are
    boxes round the features, which is exact for the jaws, straight strips
    along the stock's X edges."""
    lay = plan['layout']
    bb = a['body'].boundingBox
    lo, hi = bb.minPoint, bb.maxPoint
    tab = plan['tab']
    band_top, band_bot = (tab['z'] + tab['band'] / 2) / 10, (tab['z'] - tab['band'] / 2) / 10
    ztop, zbot = a['ztop'] / 10, a['zbot'] / 10
    D = ENDMILL_D / 10
    # how far past the outline a pocket open to the side is cut: one end mill, or the 6 mm end mill's regions' reach (_free_reach)
    past = SLOT_REACH_6MM / 10 if plan.get('rough') == '6' else D
    deburr = (float(CHAMFER_OP['chamferWidth'][:-2]) + CHAMFER_TIP_MAX) / 10

    def ring(m):  # the part's footprint grown by m cm
        return (lo.x - m, lo.y - m, hi.x + m, hi.y + m)

    def circle(x, y, r):
        return (x - r, y - r, x + r, y + r)
    cuts = {'top': [], 'bottom': []}
    for side in ('top', 'bottom')[:plan['sides']]:
        top = side == 'top'
        margin = plan['margin_top'] if top else plan['margin_bottom']
        face = ztop if top else zbot
        if plan['face'] and margin > 1e-6:
            cuts[side].append(('the facing', ring(FACE_MARGIN / 10), face))
        if plan['chamfer']:
            cuts[side].append(('the deburr', ring(TOOL_R), face - deburr if top else face + deburr))
        if plan['outline'] and (top or not plan.get('snip')):
            cuts[side].append(('the outline cut', ring(D), band_top if top else band_bot))
        # the passes of a pocket open to the side run out to one tool radius
        # past the outline, and its deburr goes below its floor
        for f in a['floors']:
            if f['role'] == 'pocket' and f['side_open'] and f['side'] == side:
                ob = [lp for lp in f['face'].loops if lp.isOuter][0].boundingBox
                fz = f['z'] / 10
                if plan['chamfer']:
                    fz = fz - deburr if top else fz + deburr
                cuts[side].append(('the pocket open to the side at z=%g mm' % f['z'],
                                   (ob.minPoint.x - past, ob.minPoint.y - past,
                                    ob.maxPoint.x + past, ob.maxPoint.y + past), fz))
    for e in (lay['ends'] if plan.get('ends') else []):
        x0, y0, x1, y1 = e['box']
        De = _end_tool(plan)[1] / 10
        cuts['top'].append(("the cut at the part's end", (x0 - De, y0 - De / 2, x1 + De, y1 + De / 2),
                            box[0][2] - END_BREAK / 10))
    if plan.get('snip'):
        cuts['top'].append(('the outline cut through the stock',
                            ring(END_ENDMILLS[1][1] / 10), box[0][2]))
    elif plan['outline']:
        chain_bot = band_bot - tab['overlap'] / 10
        cuts['top'].append(('the outline between the tabs', ring(D), chain_bot))
        p = lay['entry'].geometry
        cuts['top'].append(('the entry hole', circle(p.x, p.y, DRILL_D / 20),
                            box[0][2] - (0.5 + _drill_tip(DRILL_D)) / 10))
    for w in a['windows']:
        wb = w['loop'].boundingBox
        cuts['top'].append(('a window', (wb.minPoint.x, wb.minPoint.y, wb.maxPoint.x,
                                         wb.maxPoint.y), zbot - 0.05))
    for h in a['holes']:
        if h['through'] and h['side'] == 'top':
            cuts['top'].append(('the %.2f mm hole at (%g, %g) mm' % (h['dia'], h['x'], h['y']),
                                circle(h['x'] / 10, h['y'] / 10, h['dia'] / 20),
                                zbot - (0.5 + _drill_tip(min(h['dia'], DRILL_D))) / 10))
    return cuts


def _vise_conflicts(cuts, vises, box):
    """The planned cuts (see _planned_cuts) whose tool would enter the vise:
    the jaws beside the stock, or their ledges under its Y edges, where a cut
    through the stock's bottom goes on into the jaw. Each cut is tested as a
    box from its footprint and deepest Z out past the stock's far side."""
    tb = adsk.fusion.TemporaryBRepManager.get()
    out = []
    reach = 5.0  # cm past the stock, for the tool's shank above the cut
    for side, items in cuts.items():
        occ = vises.get(side)
        if occ is None:
            continue
        bodies = list(occ.bRepBodies)
        for what, (x0, y0, x1, y1), z in items:
            z0, z1 = (z, box[1][2] + reach) if side == 'top' else (box[0][2] - reach, z)
            obb = adsk.core.OrientedBoundingBox3D.create(
                adsk.core.Point3D.create((x0 + x1) / 2, (y0 + y1) / 2, (z0 + z1) / 2),
                adsk.core.Vector3D.create(1, 0, 0), adsk.core.Vector3D.create(0, 1, 0),
                x1 - x0, y1 - y0, z1 - z0)
            for b in bodies:
                bb = b.boundingBox
                if bb.maxPoint.x < x0 or bb.minPoint.x > x1 or bb.maxPoint.y < y0 or \
                        bb.minPoint.y > y1 or bb.maxPoint.z < z0 or bb.minPoint.z > z1:
                    continue
                c = tb.copy(b)
                tb.booleanOperation(c, tb.createBox(obb), adsk.fusion.BooleanTypes.IntersectionBooleanType)
                if c.volume > 1e-6:
                    q = c.boundingBox
                    out.append('in the %s setup, %s would cut into the vise at model x %.1f..%.1f, '
                               'y %.1f..%.1f, z %.2f..%.2f mm'
                               % (side, what, q.minPoint.x * 10, q.maxPoint.x * 10,
                                  q.minPoint.y * 10, q.maxPoint.y * 10, q.minPoint.z * 10,
                                  q.maxPoint.z * 10))
                    break
    return out


# The stock box corner each setup's origin sits on, as in the lab's setups:
# corner 2 is the stock top's corner at the setup's +X and -Y. Box corners and
# the fixed box's sides follow the setup's axes, whose X is the model's Y.
WCS_CORNER = {True: 'top 2', False: 'top 2'}
STOCK_X_MODE = {'back': 'right', 'front': 'left', 'center': 'center'}
# and its Y the model's -X
STOCK_Y_MODE = {'left': 'back', 'right': 'front', 'center': 'center'}


def _machine_point(cam):
    """The machine model's table attach point (SLAB_POINT_NAME), in the CAM document."""
    croot = cam.designRootOccurrence.assemblyContext.sourceComponent
    found = []
    for occ in croot.occurrences:
        if not occ.name.startswith('Machines'):
            continue
        stack = list(occ.childOccurrences)
        while stack:
            o = stack.pop(0)
            for cp in o.component.constructionPoints:
                if cp.name == SLAB_POINT_NAME:
                    found.append(cp.createForAssemblyContext(o))
            stack += list(o.childOccurrences)
    return found[-1] if found else None


def _axis_line(design, d=(0, 1, 0)):
    """A sketch line along the model's +Y (or `d`): a setup's X axis (see _setup)."""
    root = design.rootComponent
    sk = root.sketches.add(root.xYConstructionPlane)
    sk.name = LAYOUT_SKETCH + ' axes'
    ln = sk.sketchCurves.sketchLines.addByTwoPoints(adsk.core.Point3D.create(0, 0, 0),
                                                    adsk.core.Point3D.create(*d))
    sk.isVisible = False
    return ln


def _setup(cam, name, body, machine, stock, top, x_axis, vise=None, warnings=None):
    """One setup. Its X axis is the model's +Y in both setups: the vise's
    jaws close along the Carvera's X axis and grip the stock's Y edges, so the
    part lies turned 90 degrees on the machine, as in the lab's setups."""
    si = cam.setups.createInput(adsk.cam.OperationTypes.MillingOperation)
    si.name = name
    si.models = [body]
    if machine is not None:
        si.machine = machine
    if vise is not None:
        si.fixtureEnabled = True
        si.fixtures = [vise[0]]
    setup = cam.setups.add(si)
    if vise is not None:
        for n in ('radialFixtureClearanceSetup', 'axialFixtureClearanceSetup'):
            _try_set(setup.parameters, n, '%gmm' % FIXTURE_CLEARANCE)
    try:  # the machine stays in the simulation, out of the way elsewhere
        setup.visibilityManager.machineVisible = False
        setup.visibilityManager.machineBaseVisible = False
    except AttributeError:
        pass
    p = setup.parameters
    _set(p, 'wcs_orientation_mode', "'axesZX'")
    p.itemByName('wcs_orientation_axisX').value.value = [x_axis]
    if vise is not None:
        # put the fixture plate's corner on the machine's table point, so
        # simulation checks the machine as well as the vise
        table = _machine_point(cam) if machine is not None and machine.hasSimulationModel else None
        if table is None:
            if warnings is not None and top:
                warnings.append('the machine model has no table point %r, so the setups are not '
                                'placed on the machine' % SLAB_POINT_NAME)
        else:
            _try_set(p, 'job_position', 'true')
            _try_set(p, 'job_positionReference_origin_mode', "'point'")
            p.itemByName('job_positionAttach').value.value = [table]
            p.itemByName('job_positionReference_origin_point').value.value = [vise[1]]
    if top:
        _set(p, 'job_stockMode', "'fixedbox'")
        # the box follows the setup's axes: its X is the model's Y
        _set(p, 'job_stockFixedX', '%gmm' % stock['y'])
        _set(p, 'job_stockFixedY', '%gmm' % stock['x'])
        _set(p, 'job_stockFixedZ', '%gmm' % stock['z'])
        _set(p, 'job_stockFixedXMode', "'%s'" % STOCK_X_MODE[stock.get('y_mode', 'back')])
        _set(p, 'job_stockFixedXOffset', '%gmm' % stock.get('y_offset', 10))
        end = stock.get('x_end')
        if end:
            # set off the model's +X or -X end (stock "end"); the setup's Y is
            # the model's -X, so the +X end is the box's front
            _set(p, 'job_stockFixedYMode', "'%s'" % ('front' if end > 0 else 'back'))
            _set(p, 'job_stockFixedYOffset', '%gmm' % stock['x_offset'])
        else:
            _set(p, 'job_stockFixedYMode', "'%s'" % STOCK_Y_MODE[stock.get('x_mode', 'center')])
            if stock.get('x_mode', 'center') != 'center':
                _set(p, 'job_stockFixedYOffset', '%gmm' % stock.get('x_offset', 10))
        _set(p, 'job_stockFixedZMode', "'bottom'")
        _set(p, 'job_stockFixedZOffset', '%gmm' % stock['bottom'])
        _set(p, 'wcs_origin_mode', "'stockPoint'")
        # with stock "end", the origin on the end the stock is set off, so that
        # the error in its length falls at the other end: `top 2` is at the
        # model's +X, `top 4` at its -X; else stock "origin"
        _set(p, 'wcs_origin_boxPoint', "'%s'" % (
            'top 4' if end and end < 0 else WCS_CORNER[True] if end
            else stock.get('origin', WCS_CORNER[True])))
    else:
        _set(p, 'job_stockMode', "'previoussetup'")
        # turned about the setup's X axis (the model's Y), as the operator
        # turns the stock in the vise: Z flips, X stays
        _set(p, 'wcs_orientation_flipZ', 'true')
        _set(p, 'wcs_origin_mode', "'stockPoint'")
        _set(p, 'wcs_origin_boxPoint', "'%s'" % WCS_CORNER[False])
    return setup


# ------------------------------------------------------- tabs and entries
# The tabs, the entry points and the corner chains, kept in a sketch that
# build() redraws every time (LAYOUT_SKETCH); see conventions.md, "Entry
# holes" and "Holding tabs".

LAYOUT_SKETCH = 'carvera-cam'
VISE_PREFIX = LAYOUT_SKETCH + ' vise '
TABS_COMPONENT = LAYOUT_SKETCH + ' tabs'
FACES_COMPONENT = LAYOUT_SKETCH + ' faces'
PART_COMPONENT = LAYOUT_SKETCH + ' part'  # the part's turned copy: turned over, a quarter turned, or both
TURN_FEATURE = LAYOUT_SKETCH + ' turn'  # the Move feature that turns the design's own body instead
TURN_ATTR = ('carvera-cam', 'turn')  # on the design: that feature's matrix, as JSON
HIDDEN_ATTR = ('carvera-cam', 'hidden')  # on the design's body while the turned copy stands in
TOOL_R = ENDMILL_D / 2 / 10  # cm
ENTRY_R = TOOL_R + 5 * POCKET_TOL / 10  # cm, the room a pocket's entry hole needs


def _flat(p):
    return adsk.core.Point3D.create(p.x, p.y, 0)


def _loop_pieces(loop):
    pieces = []
    for ce in loop.coEdges:
        e = ce.edge
        ev = e.evaluator
        ok, t0, t1 = ev.getParameterExtents()
        ok, length = ev.getLengthAtParameter(t0, t1)
        pieces.append({'edge': e, 'rev': ce.isOpposedToEdge, 'ev': ev, 't0': t0, 't1': t1,
                       'len': length})
    return pieces


def _point_on(pc, s):
    """Point at arc length s (cm) along the piece, in traversal direction."""
    se = min(max(pc['len'] - s if pc['rev'] else s, 0.0), pc['len'])
    if se < 1e-7:
        t = pc['t0']
    elif se > pc['len'] - 1e-7:
        t = pc['t1']
    else:
        ok, t = pc['ev'].getParameterAtLength(pc['t0'], se)
        if not ok:
            t = pc['t0'] + (pc['t1'] - pc['t0']) * se / pc['len']
    ok, p = pc['ev'].getPointAtParameter(t)
    return p


def _clockwise(pieces):
    """Reorder the pieces so the loop runs clockwise seen from +Z."""
    pts = []
    for pc in pieces:
        pts += [_point_on(pc, 0), _point_on(pc, pc['len'] / 2)]
    area = sum(p.x * q.y - q.x * p.y for p, q in zip(pts, pts[1:] + pts[:1]))
    if area > 0:  # counter-clockwise
        pieces = [dict(pc, rev=not pc['rev']) for pc in reversed(pieces)]
    return pieces


def _slope_boxes(a):
    """The XY boxes (cm) of the part's sloped faces, which no tab may come near."""
    out = []
    for f in a.get('sloped_faces') or []:
        bb = f['face'].boundingBox
        out.append((bb.minPoint.x, bb.minPoint.y, bb.maxPoint.x, bb.maxPoint.y))
    return out


def _place_tabs(pieces, width, n=4, avoid=()):
    """Arc-length centres of n tabs, at the middle of the longest lines and arcs,
    away from the XY boxes in `avoid` (cm) where there are enough edges: on the
    portaPLUTO midplate a tab on the corner a sloped face runs out at was cut
    2.5 mm into by the slope's passes (TB1)."""
    ok_types = (adsk.core.Line3D, adsk.core.Arc3D, adsk.core.Circle3D)
    cand = [i for i, pc in enumerate(pieces)
            if isinstance(pc['edge'].geometry, ok_types) and pc['len'] >= width + 0.1]
    pad = ENDMILL_D / 10 + width / 2

    def near(pc):
        bb = pc['edge'].boundingBox
        return any(bb.minPoint.x - pad < x1 and bb.maxPoint.x + pad > x0 and
                   bb.minPoint.y - pad < y1 and bb.maxPoint.y + pad > y0
                   for x0, y0, x1, y1 in avoid)
    clear = [i for i in cand if not near(pieces[i])]
    if len(clear) >= n:
        cand = clear

    def spans(i):
        """The stretches (arc length, cm) of piece i where a tab's centre is
        clear of the boxes in `avoid` and a half tab from the piece's ends."""
        pc = pieces[i]
        if not avoid or not near(pc):
            return [(width / 2, pc['len'] - width / 2)] if pc['len'] > width else []
        step = 0.02
        m = int(pc['len'] / step)
        free = []
        for k in range(m + 1):
            q = _point_on(pc, pc['len'] * k / m)
            free.append(not any(x0 - pad < q.x < x1 + pad and y0 - pad < q.y < y1 + pad
                                for x0, y0, x1, y1 in avoid))
        out, a = [], None
        for k, f in enumerate(free + [False]):
            t = pc['len'] * min(k, m) / m
            if f and a is None:
                a = t
            elif not f and a is not None:
                lo, hi = max(a, width / 2), min(t, pc['len'] - width / 2)
                if hi > lo:
                    out.append((lo, hi))
                a = None
        return out
    # a piece that runs past a sloped face takes tabs only on its stretches
    # clear of it: on the portaPLUTO midplate, with eight tabs, one went on the
    # long edge the slope runs out at, beside the slope, and the slope's
    # passes cut 3 mm into it (TB1)
    span = {i: spans(i) for i in cand}
    cand = [i for i in cand if span[i]]
    # the edges on the outline's bounding box, where both setups' outline cuts
    # run: on the portaPLUTO midplate eight tabs went onto the walls of a
    # notch cut into the part, which the bottom setup's outline cut does not
    # reach, and the tab cut rapided down into uncut stock there. Several tabs
    # share a long edge (below) where there are fewer such edges than tabs
    lo_x = min(pc['edge'].boundingBox.minPoint.x for pc in pieces)
    hi_x = max(pc['edge'].boundingBox.maxPoint.x for pc in pieces)
    lo_y = min(pc['edge'].boundingBox.minPoint.y for pc in pieces)
    hi_y = max(pc['edge'].boundingBox.maxPoint.y for pc in pieces)

    def outer(pc):
        bb = pc['edge'].boundingBox
        return isinstance(pc['edge'].geometry, adsk.core.Line3D) and (
            abs(bb.minPoint.x - lo_x) < 0.005 and abs(bb.maxPoint.x - lo_x) < 0.005 or
            abs(bb.minPoint.x - hi_x) < 0.005 and abs(bb.maxPoint.x - hi_x) < 0.005 or
            abs(bb.minPoint.y - lo_y) < 0.005 and abs(bb.maxPoint.y - lo_y) < 0.005 or
            abs(bb.minPoint.y - hi_y) < 0.005 and abs(bb.maxPoint.y - hi_y) < 0.005)
    edge = [i for i in cand if outer(pieces[i])]
    if edge and sum(pieces[i]['len'] // (width + 0.2) for i in edge) >= n:
        cand = edge
    tabs = {i: [] for i in range(len(pieces))}
    if not cand:
        return None
    # edges three tabs long or more, where there are enough of them: on the
    # portaPLUTO midplate eight tabs put two on a notch's 6 mm edges, between
    # arcs, and broke the chains of the outline cut between them there
    long_ = [i for i in cand if pieces[i]['len'] >= 3 * width]
    if len(long_) >= n:
        cand = long_
    if len(cand) >= n:
        # the n pieces spread most evenly round the loop, the longest of those:
        # the n longest alone can all lie on one side, as on an octagon whose
        # sides are about the same length
        start, s = [], 0.0
        for pc in pieces:
            start.append(s)
            s += pc['len']
        total = s
        mid = {i: start[i] + pieces[i]['len'] / 2 for i in cand}

        def score(sel):
            ps = sorted(mid[i] for i in sel)
            gap = min((ps[(k + 1) % n] - ps[k]) % total or total for k in range(n))
            # spacing within a tenth of the even spacing counts as even
            return round(gap / (total / n), 1), sum(pieces[i]['len'] for i in sel)
        pool = sorted(cand, key=lambda i: -pieces[i]['len'])[:20]
        for i in max(itertools.combinations(pool, n), key=score):
            mid_i = pieces[i]['len'] / 2
            lo, hi = min(span[i], key=lambda sp: 0 if sp[0] <= mid_i <= sp[1] else
                         min(abs(sp[0] - mid_i), abs(sp[1] - mid_i)))
            tabs[i].append(min(max(mid_i, lo), hi))
        return tabs
    usable = {i: sum(hi - lo for lo, hi in span[i]) + width for i in cand}
    total = sum(usable.values())
    for i in cand:
        k = max(1, round(n * usable[i] / total))
        k = max(1, min(k, int(usable[i] // (width + 0.2))))
        # k tabs spread evenly over the clear stretches, end to end
        run = sum(hi - lo for lo, hi in span[i])
        for j in range(k):
            t = run * (j + 0.5) / k if k > 1 or len(span[i]) > 1 else None
            if t is None:
                lo, hi = span[i][0]
                tabs[i].append(min(max(pieces[i]['len'] / 2, lo), hi))
                continue
            for lo, hi in span[i]:
                if t <= hi - lo:
                    tabs[i].append(lo + t)
                    break
                t -= hi - lo
    return tabs


def _sketch_curve(sk, pc, a, b):
    g = pc['edge'].geometry
    p0, p1 = _flat(_point_on(pc, a)), _flat(_point_on(pc, b))
    if isinstance(g, adsk.core.Line3D):
        return [sk.sketchCurves.sketchLines.addByTwoPoints(p0, p1)]
    if isinstance(g, adsk.core.Circle3D) and a < 1e-6 and b > pc['len'] - 1e-6:
        return [sk.sketchCurves.sketchCircles.addByCenterRadius(_flat(g.center), g.radius)]
    if isinstance(g, (adsk.core.Arc3D, adsk.core.Circle3D)):
        pm = _flat(_point_on(pc, (a + b) / 2))
        return [sk.sketchCurves.sketchArcs.addByThreePoints(p0, pm, p1)]
    if a < 1e-6 and b > pc['len'] - 1e-6:
        return list(sk.project(pc['edge']))
    raise RuntimeError('a tab landed on an edge that is neither a line nor an arc')


def _add_tabs(design, lay, tab):
    """Model the tabs in their own component: one body per tab, the strip of
    stock the outline cut leaves under it, one end mill wide outward from the
    outline, from the tab band's bottom to its top. Its two ends are concave,
    where the cut between the tabs stops with the end mill's centre one radius
    out from the tab's edge. Return the first tab's top and bottom faces (as
    seen from the root), which the cuts around the tabs take their heights from;
    Fusion reads a height from them when it is set, not when the tabs change."""
    root = design.rootComponent
    occ = root.occurrences.addNewComponent(adsk.core.Matrix3D.create())
    comp = occ.component
    comp.name = TABS_COMPONENT
    sk = comp.sketches.add(comp.xYConstructionPlane)
    sk.name = 'tab outlines'
    sk.isVisible = False
    lines, arcs = sk.sketchCurves.sketchLines, sk.sketchCurves.sketchArcs
    w = 2 * TOOL_R
    for t in lay['tabs']:
        d0 = t['dir']
        for c in t['curves']:
            ev = c.geometry.evaluator
            ok, t0, t1 = ev.getParameterExtents()
            pts, outs, ends = [], [], []
            for u in (t0, (t0 + t1) / 2, t1):
                ok, q = ev.getPointAtParameter(u)
                ok, der = ev.getFirstDerivative(u)
                backward = der.x * d0.x + der.y * d0.y < 0
                if backward:  # run along the tab, as the outline does
                    der = adsk.core.Vector3D.create(-der.x, -der.y, 0)
                n = math.hypot(der.x, der.y)
                # a clockwise loop has its outside on the left of the direction of travel
                pts.append(adsk.core.Point3D.create(q.x, q.y, 0))
                outs.append(adsk.core.Point3D.create(q.x - der.y / n * w, q.y + der.x / n * w, 0))
                # the end mill's centre where the cut beside the tab stops, and the
                # deepest point of the arc it leaves in the tab's end
                cx, cy = q.x - der.y / n * TOOL_R, q.y + der.x / n * TOOL_R
                # the arc bulges into the tab: forward at the end the tab starts from
                k = TOOL_R if (u == t0) != backward else -TOOL_R
                ends.append(adsk.core.Point3D.create(cx + der.x / n * k, cy + der.y / n * k, 0))
            if isinstance(c, adsk.fusion.SketchLine):
                lines.addByTwoPoints(pts[0], pts[2])
                lines.addByTwoPoints(outs[0], outs[2])
            else:
                arcs.addByThreePoints(pts[0], pts[1], pts[2])
                arcs.addByThreePoints(outs[0], outs[1], outs[2])
            arcs.addByThreePoints(pts[0], ends[0], outs[0])
            arcs.addByThreePoints(pts[2], ends[2], outs[2])
    profiles = adsk.core.ObjectCollection.create()
    for pr in sk.profiles:
        profiles.add(pr)
    ext = comp.features.extrudeFeatures
    ei = ext.createInput(profiles, adsk.fusion.FeatureOperations.NewBodyFeatureOperation)
    ei.startExtent = adsk.fusion.OffsetStartDefinition.create(
        adsk.core.ValueInput.createByReal((tab['z'] - tab['band'] / 2) / 10))
    ei.setDistanceExtent(False, adsk.core.ValueInput.createByReal(tab['band'] / 10))
    e = ext.add(ei)
    e.name = 'tabs'
    for k, body in enumerate(e.bodies):
        body.name = 'tab %d' % (k + 1)
    flat = [f for f in e.bodies.item(0).faces if isinstance(f.geometry, adsk.core.Plane)
            and abs(abs(f.geometry.normal.z) - 1) < 1e-6]
    return {'top': max(flat, key=lambda f: f.pointOnFace.z).createForAssemblyContext(occ),
            'bottom': min(flat, key=lambda f: f.pointOnFace.z).createForAssemblyContext(occ)}


def _add_face_patches(design, lay, a):
    """The faces the facing pockets select: in their own component, a planar
    patch filling the part's outline at its top and one at its bottom. The
    part's own outer faces have holes where the pockets, windows and holes
    open, and a pocket on them goes round those, leaving the stock above them
    uncut; the patches have none. The outline is the layout's, the larger of the
    top and bottom faces' outer loops, so a pocket open to the side is covered too.
    The patch reaches FACE_MARGIN past the outline, so that the face also clears
    the stock the outline cut comes down through, one end mill wide outside it.
    The finishing face runs after the outline cut has cleared that, so its
    patch is the outline itself.
    Return {'top': face, 'bottom': face, 'top finish': face, 'bottom finish':
    face} as seen from the root. The component is hidden."""
    root = design.rootComponent
    occ = root.occurrences.addNewComponent(adsk.core.Matrix3D.create())
    comp = occ.component
    comp.name = FACES_COMPONENT
    out = {}
    for side, z in (('top', a['ztop']), ('bottom', a['zbot'])):
        pi = comp.constructionPlanes.createInput()
        pi.setByOffset(comp.xYConstructionPlane, adsk.core.ValueInput.createByReal(z / 10))
        plane = comp.constructionPlanes.add(pi)
        plane.name = 'face ' + side
        sk = comp.sketches.add(plane)
        sk.name = 'face outline ' + side
        sk.isVisible = False
        curves = adsk.core.ObjectCollection.create()
        for pc in lay['outline']:
            for c in _sketch_curve(sk, pc, 0, pc['len']):
                curves.add(c)
        bb = sk.boundingBox
        away = adsk.core.Point3D.create(bb.maxPoint.x + 10, bb.maxPoint.y + 10, 0)
        sk.offset(curves, away, FACE_MARGIN / 10)
        for c in curves:
            c.isConstruction = True  # the patch is the offset loop's inside
        out[side] = _patch(comp, occ, sk, 'face ' + side)
        sk = comp.sketches.add(plane)
        sk.name = 'face outline ' + side + ' (finish)'
        sk.isVisible = False
        for pc in lay['outline']:
            _sketch_curve(sk, pc, 0, pc['len'])
        out[side + ' finish'] = _patch(comp, occ, sk, 'face ' + side + ' (finish)')
    occ.isLightBulbOn = False  # out of the way; the facing pockets still select the patches
    return out


def _patch(comp, occ, sk, name):
    """A planar patch body filling the sketch's largest profile; its face as
    seen from the root."""
    prof = max(sk.profiles, key=lambda pr: pr.areaProperties().area)
    patches = comp.features.patchFeatures
    e = patches.add(patches.createInput(prof, adsk.fusion.FeatureOperations.NewBodyFeatureOperation))
    e.name = name
    body = e.bodies.item(0)
    body.name = name
    return body.faces.item(0).createForAssemblyContext(occ)


def _at_tab(which, face, offset=0.0):
    """A top or bottom height at a tab face, `offset` mm along the setup's tool axis,
    and None, where a selector once set the face: Builder.make sets it, as a
    list, once the operation is made. ({}, None) without the tab bodies."""
    if face is None:
        return {}, None
    return {which + 'Height_mode': "'from point'", which + 'Height_offset': '%gmm' % offset,
            which + 'Height_ref': [face]}, None


def _direction(pc, a, b):
    d = min(0.001, (b - a) / 10)
    p, q = _point_on(pc, a), _point_on(pc, a + d)
    v = adsk.core.Vector3D.create(q.x - p.x, q.y - p.y, 0)
    v.normalize()
    return v


def _is_reverted(curve, start, direction):
    """Must the chain be reverted to run along `direction` from `start`?"""
    ev = curve.geometry.evaluator
    ok, t = ev.getParameterAtPoint(start)
    ok, der = ev.getFirstDerivative(t)
    return der.x * direction.x + der.y * direction.y < 0


def _thin(pts, n=240):
    step = max(1, len(pts) // n)
    return pts[::step]


def _most_open_point(inside, edge_pts, bbox, n=24):
    """Grid search, then a local refinement, for the point farthest from edge_pts."""
    edge_pts = _thin(edge_pts)
    x0, y0, x1, y1 = bbox
    w, h = x1 - x0, y1 - y0

    def clearance(x, y):
        if not inside(x, y):
            return -1.0
        return min(math.hypot(x - u, y - v) for u, v in edge_pts)

    best = (-1.0, 0.0, 0.0)
    for i in range(n + 1):
        for j in range(n + 1):
            x, y = x0 + w * i / n, y0 + h * j / n
            c = clearance(x, y)
            if c > best[0]:
                best = (c, x, y)
    bx, by = best[1], best[2]
    for i in range(-4, 5):
        for j in range(-4, 5):
            x, y = bx + w / n * i / 4, by + h / n * j / 4
            c = clearance(x, y)
            if c > best[0]:
                best = (c, x, y)
    return best


def _edge_points(e, reverse=False):
    """(x, y) points every 0.1 mm along an edge (strokes give a straight edge only its ends)."""
    ev = e.evaluator
    ok, t0, t1 = ev.getParameterExtents()
    n = max(2, int(e.length / 0.01))
    pts = []
    for k in range(n + 1):
        try:  # the end parameters can fall just outside the edge's range
            ok, q = ev.getPointAtParameter(min(max(t0 + (t1 - t0) * k / n, t0), t1))
        except RuntimeError:
            continue
        if ok:
            pts.append((q.x, q.y))
    # in the edge's own direction, from its start vertex: its evaluator, such as
    # an arc's, which runs counter-clockwise, can run the other way
    v0, v1 = e.startVertex.geometry, e.endVertex.geometry
    d = lambda v: math.hypot(pts[0][0] - v.x, pts[0][1] - v.y)
    if pts and v0.distanceTo(v1) > 1e-6 and d(v1) < d(v0):
        pts.reverse()
    return pts[::-1] if reverse else pts


def _on_contour(c, x, y, q):
    """A contour plunges on its own path, one tool radius from the wall, at the
    point nearest its entry position: move the entry from (x, y) toward the
    nearest wall point q until it is on that path. Every other wall stays at
    least a tool radius away, since it was at least c away."""
    k = (c - TOOL_R) / c
    return x + (q[0] - x) * k, y + (q[1] - y) * k


def _centroid(ring):
    """Area centroid of a closed XY polygon."""
    a = cx = cy = 0.0
    for (x0, y0), (x1, y1) in zip(ring, ring[1:] + ring[:1]):
        w = x0 * y1 - x1 * y0
        a, cx, cy = a + w, cx + (x0 + x1) * w, cy + (y0 + y1) * w
    if abs(a) < 1e-12:
        return None
    return cx / (3 * a), cy / (3 * a)


def _rising_edges(face):
    """The floor's edges along walls that rise from it toward the open side: the
    pocket's sides and its islands. Where the floor steps down into a deeper
    pocket, a hole or a window, the tool has room."""
    dz = 0.002 if _normal(face).z > 0 else -0.002
    out = []
    for e in face.edges:
        w = _other_face(e, face)
        if w is None:
            out.append(e)
            continue
        # a wall may rise from one stretch of floor and drop from another, so
        # look at it just above this edge's middle
        ev = e.evaluator
        ok, t0, t1 = ev.getParameterExtents()
        ok, m = ev.getPointAtParameter((t0 + t1) / 2)
        p = adsk.core.Point3D.create(m.x, m.y, m.z + dz)
        wev = w.evaluator
        ok, uv = wev.getParameterAtPoint(p)
        if ok and wev.isParameterOnFace(uv):
            ok, q = wev.getPointAtParameter(uv)
            if ok and q.distanceTo(p) < EPS:
                out.append(e)
    return out


_WALLS_OVER = {}


def _walls_over(face):
    """(x, y) points (cm) every 0.1 mm along the walls a tool cutting the floor
    must keep off: those rising from it, and every edge of the part above it
    (below, for a floor facing down). A pass that runs on past the floor, such
    as over a deeper pocket beside it, meets walls that do not stand on the
    floor itself, such as that pocket's walls where they rise past the floor."""
    key = getattr(face, 'key', face.tempId)
    if key in _WALLS_OVER:
        return _WALLS_OVER[key]
    up = _normal(face).z > 0
    zf = face.pointOnFace.z
    beyond = (lambda z: z > zf + 0.002) if up else (lambda z: z < zf - 0.002)
    pts = [q for e in _rising_edges(face) for q in _edge_points(e)]
    for e in face.body.edges:
        bb = e.boundingBox
        if not beyond(bb.maxPoint.z if up else bb.minPoint.z):
            continue
        if bb.maxPoint.x - bb.minPoint.x < 1e-4 and bb.maxPoint.y - bb.minPoint.y < 1e-4:
            pts.append((bb.minPoint.x, bb.minPoint.y))  # an edge along Z
            continue
        ev = e.evaluator
        ok, t0, t1 = ev.getParameterExtents()
        n = max(2, int(e.length / 0.01))
        for k in range(n + 1):
            try:
                ok, q = ev.getPointAtParameter(min(max(t0 + (t1 - t0) * k / n, t0), t1))
            except RuntimeError:
                continue
            if ok and beyond(q.z):
                pts.append((q.x, q.y))
    _WALLS_OVER[key] = pts
    return pts


def _column_clear(body, x, y, z, up, r):
    """Whether a tool of radius r (cm) standing at (x, y) clears the part all the
    way from z out to the part's face it comes in from: points round its edge,
    every 0.25 mm up, all outside the body. A floor's own walls are not the only
    ones a pocket's entry hole passes: walls of the pockets above the floor come
    nearer the hole in narrow parts."""
    bb = body.boundingBox
    z1 = bb.maxPoint.z if up else bb.minPoint.z
    n = max(1, int(abs(z1 - z) / 0.025))
    out = adsk.fusion.PointContainment.PointOutsidePointContainment
    for k in range(n + 1):
        zk = z + (z1 - z) * k / n + (0.001 if up else -0.001) * (k == 0)
        for j in range(16):
            t = 2 * math.pi * j / 16
            p = adsk.core.Point3D.create(x + r * math.cos(t), y + r * math.sin(t), zk)
            if body.pointContainment(p) != out:
                return False
    return True


def _pocket_entry(face):
    """The pocket's entry: its centre (the centre of the floor's outer loop, or else its centroid) where the end mill fits there clear of the walls rising from the floor, a deeper pocket, hole or window in the floor counting as open; else the point on the floor farthest from its edges (_exact_entry).
    Either must leave the end mill room all the way up (see _column_clear); where it does not, the room returned is 0."""
    c, x, y, q = _pocket_entry_point(face)
    if c >= TOOL_R and not _column_clear(face.body, x, y, face.pointOnFace.z,
                                         _normal(face).z > 0, TOOL_R - 0.0005):
        return 0.0, x, y, q
    return c, x, y, q


def _pocket_entry_point(face):
    bb = face.boundingBox
    z = face.pointOnFace.z
    fev = face.evaluator
    up = _normal(face).z > 0
    rising = _rising_edges(face)
    rising_ids = {e.tempId for e in rising}
    outer = [lp for lp in face.loops if lp.isOuter]
    if outer and rising:
        ring = _loop_ring(outer[0])
        drops = [_loop_ring(lp) for lp in face.loops if not lp.isOuter
                 and not any(e.tempId in rising_ids for e in lp.edges)]
        lb = outer[0].boundingBox
        mm_ = adsk.core.Application.get().measureManager
        for ctr in ((lb.minPoint.x + lb.maxPoint.x) / 2, (lb.minPoint.y + lb.maxPoint.y) / 2), \
                _centroid(ring):
            if ctr is None:
                continue
            x, y = ctr
            above = adsk.core.Point3D.create(x, y, z + (0.001 if up else -0.001))
            if face.body.pointContainment(above) != \
                    adsk.fusion.PointContainment.PointOutsidePointContainment:
                continue  # in the material: an island, or outside the pocket
            pt = adsk.core.Point3D.create(x, y, z)
            r = min((mm_.measureMinimumDistance(pt, e) for e in rising), key=lambda r: r.value)
            if r.value < ENTRY_R:
                continue
            # over this pocket: inside the floor's outline, over a hole or window in
            # it, or over a deeper pocket next to the floor
            if _inside(ring, x, y) or any(_inside(d, x, y) for d in drops) or \
                    min(mm_.measureMinimumDistance(pt, e).value for e in face.edges) < ENTRY_R:
                w = max((r.positionOne, r.positionTwo), key=lambda g: g.distanceTo(pt))
                return r.value, x, y, (w.x, w.y)

    def inside(x, y):
        ok, uv = fev.getParameterAtPoint(adsk.core.Point3D.create(x, y, z))
        return ok and fev.isParameterOnFace(uv)

    edges = [e for lp in face.loops for e in lp.edges]
    bbox = (bb.minPoint.x, bb.minPoint.y, bb.maxPoint.x, bb.maxPoint.y)
    best = _exact_entry(inside, edges, z, bbox)
    if best[0] < ROOM_6MM and rising and len(rising) < len(edges):
        # a floor with holes or deeper pockets in it, near those edges
        # everywhere: its entry goes where the walls rising from it are
        # farthest, at least the entry hole's room from every edge
        open_ = _exact_entry(inside, edges, z, bbox, rising)
        if open_[0] > best[0]:
            return open_
    return best


def _exact_entry(inside, edges, z, bbox, rising=None, n=40):
    """The point on the floor (inside) farthest from its edges, or, given `rising`, from those with at least ENTRY_R to every edge, as (that distance, x, y, the nearest point on those edges), all in cm; a distance of 0 where no point qualifies.
    It measures every distance on the edges over a grid of points and then round the best one: a search over sampled edge points, found 1.76 mm of room on a floor of the portaPLUTO midplate that has 6.85 mm."""
    mm_ = adsk.core.Application.get().measureManager
    far = rising or edges

    def room(x, y):
        if not inside(x, y):
            return -1.0, None
        pt = adsk.core.Point3D.create(x, y, z)
        if rising and min(mm_.measureMinimumDistance(pt, e).value for e in edges) < ENTRY_R:
            return -1.0, None
        r = min((mm_.measureMinimumDistance(pt, e) for e in far), key=lambda r: r.value)
        return r.value, r

    x0, y0, x1, y1 = bbox
    w, h = x1 - x0, y1 - y0
    best = (-1.0, x0, y0, None)
    for i in range(n + 1):
        for j in range(n + 1):
            x, y = x0 + w * i / n, y0 + h * j / n
            c, r = room(x, y)
            if c > best[0]:
                best = (c, x, y, r)
    for i in range(-4, 5):
        for j in range(-4, 5):
            x, y = best[1] + w / n * i / 4, best[2] + h / n * j / 4
            c, r = room(x, y)
            if c > best[0]:
                best = (c, x, y, r)
    c, x, y, r = best
    if r is None:
        return 0.0, x, y, None
    pt = adsk.core.Point3D.create(x, y, z)
    wpt = max((r.positionOne, r.positionTwo), key=lambda g: g.distanceTo(pt))
    return c, x, y, (wpt.x, wpt.y)


def _window_entry(loop):
    """The window's centre (of its box, else its centroid) where the end mill fits there, else the point inside the loop farthest from it: (its room, x, y, the nearest point of the loop), in cm."""
    ring = _dense_ring(loop)
    edges = _Edges((ring, []))
    bb = loop.boundingBox
    far = max(bb.maxPoint.x - bb.minPoint.x, bb.maxPoint.y - bb.minPoint.y)
    for ctr in ((bb.minPoint.x + bb.maxPoint.x) / 2, (bb.minPoint.y + bb.maxPoint.y) / 2), \
            _centroid(ring):
        if ctr is not None and _inside(ring, *ctr) and edges.near(ctr[0], ctr[1], far) >= ENTRY_R:
            return (edges.near(ctr[0], ctr[1], far), ctr[0], ctr[1],
                    edges.closest(ctr[0], ctr[1], far)[1:])
    c, x, y = _region_room((ring, []), edges)
    return c, x, y, (edges.closest(x, y, far)[1:] if c > 0 else None)


def _slot(face):
    """A straight slot floor too narrow for the 3.175 end mill, open at one end
    (the floor drops away there, into a deeper cut) and closed at the other:
    its small end mill (as wide as the slot), the centreline from just past the
    open end to the centre of the closed end's round, and those ends as (x, y)
    in cm. None for any other floor."""
    lines = sorted((e for e in face.edges if isinstance(e.geometry, adsk.core.Line3D)),
                   key=lambda e: -e.length)
    if len(lines) < 2:
        return None
    a0, a1 = lines[0].geometry.startPoint, lines[0].geometry.endPoint
    b0, b1 = lines[1].geometry.startPoint, lines[1].geometry.endPoint
    ux, uy = a1.x - a0.x, a1.y - a0.y
    n = math.hypot(ux, uy)
    vx, vy = b1.x - b0.x, b1.y - b0.y
    if n < EPS or abs(ux * vy - uy * vx) > 1e-3 * n * math.hypot(vx, vy):
        return None  # the longest two edges are not parallel
    ux, uy = ux / n, uy / n
    nx, ny = -uy, ux
    sa, sb = a0.x * nx + a0.y * ny, b0.x * nx + b0.y * ny
    width = abs(sa - sb)
    mid = (sa + sb) / 2
    tool = None
    for desc, d, flute in SMALL_ENDMILLS:
        if width - 0.002 <= d / 10 <= width + 1e-4:
            tool = (desc, d, flute)
    if tool is None:
        return None
    # the two ends along the slot: open where no wall rises from the floor
    rising = {e.tempId for e in _rising_edges(face)}
    ts, end_rising = [], {}
    for e in face.edges:
        pts = _edge_points(e)
        t = [x * ux + y * uy for x, y in pts]
        ts += t
        if isinstance(e.geometry, adsk.core.Line3D):
            g = e.geometry
            dx, dy = g.endPoint.x - g.startPoint.x, g.endPoint.y - g.startPoint.y
            if abs(dx * uy - dy * ux) < 1e-3 * math.hypot(dx, dy):
                continue  # a side of the slot
        end_rising.setdefault(sum(t) / len(t), []).append(e.tempId in rising)
    t0, t1 = min(ts), max(ts)
    closed = {k: any(v) for k, v in end_rising.items()}
    lo = any(c for t, c in closed.items() if t - t0 < (t1 - t0) / 2)
    hi = any(c for t, c in closed.items() if t - t0 >= (t1 - t0) / 2)
    if lo == hi:
        return None  # closed at both ends, or open at both
    r = tool[1] / 20
    t_open, t_end = (t0 - r - 0.03, t1 - r) if hi else (t1 + r + 0.03, t0 + r)
    at = lambda t: (mid * nx + t * ux, mid * ny + t * uy)
    return {'tool': tool, 'start': at(t_open), 'end': at(t_end)}


def _chamfer_edge_sketches(design, a):
    """For each of the part's modelled chamfers (a['chamfers']), its sharp edge: the
    chamfer's far edges, where it meets its walls, raised (or lowered, on the bottom)
    to the level face it meets, sketched in a sketch at that height. A 2D chamfer
    along that edge at width w cuts the chamfer's first w mm, so passes at growing
    widths cut it a layer at a time. Each curve comes with the chain direction that
    puts the bit on the open side: Fusion's 2D chamfer of a chain keeps the bit on
    the left of the chain's direction seen along the tool axis, and leaves out a
    pass that would cut the part."""
    root = design.rootComponent
    sketches, out = {}, []
    for c in a['chamfers']:
        f = c['face']
        near, far = (c['z1'], c['z0']) if c['side'] == 'top' else (c['z0'], c['z1'])
        key = round(near, 4)
        if key not in sketches:
            pi = root.constructionPlanes.createInput()
            pi.setByOffset(root.xYConstructionPlane, adsk.core.ValueInput.createByReal(near / 10))
            plane = root.constructionPlanes.add(pi)
            plane.name = LAYOUT_SKETCH + ' chamfer edges %g' % key
            plane.isLightBulbOn = False
            sk = root.sketches.add(plane)
            sk.name = LAYOUT_SKETCH + ' chamfer edges %g' % key
            sk.isVisible = False
            sketches[key] = sk
        sk = sketches[key]
        dz = (near - far) / 10

        def up(q):
            return sk.modelToSketchSpace(adsk.core.Point3D.create(q.x, q.y, q.z + dz))
        curves, reverted = [], []
        for e in f.edges:
            ez0, ez1 = _zrange(e)
            if ez1 - ez0 > 1e-4 or abs(ez0 * 10 - far) > 1e-3:
                continue
            g = e.geometry
            ok, t0, t1 = e.evaluator.getParameterExtents()
            if isinstance(g, adsk.core.Circle3D):
                cv = sk.sketchCurves.sketchCircles.addByCenterRadius(up(g.center), g.radius)
            elif isinstance(g, adsk.core.Arc3D):
                ok, mid = e.evaluator.getPointAtParameter((t0 + t1) / 2)
                cv = sk.sketchCurves.sketchArcs.addByThreePoints(
                    up(e.startVertex.geometry), up(mid), up(e.endVertex.geometry))
            else:
                cv = sk.sketchCurves.sketchLines.addByTwoPoints(
                    up(e.startVertex.geometry), up(e.endVertex.geometry))
            # the open side: the chamfer's normal, level, at the curve's start
            ev = cv.worldGeometry.evaluator  # in the model's axes, as the normal is
            ok, u0, u1 = ev.getParameterExtents()
            ok, start = ev.getPointAtParameter(u0)
            ok, der = ev.getFirstDerivative(u0)
            q = adsk.core.Point3D.create(start.x, start.y, far / 10)
            ok, q = f.evaluator.getPointAtParameter(f.evaluator.getParameterAtPoint(q)[1])
            ok, n = f.evaluator.getNormalAtPoint(q)
            left = der.x * n.y - der.y * n.x  # the open side seen from above
            # seen from below, as the bottom setup sees it, left and right swap
            reverted.append(left < 0 if c['side'] == 'top' else left > 0)
            curves.append(cv)
        out.append({'curves': curves, 'reverted': reverted})
    return out


def _sel_chamfer_edges(edges):
    """Each sketched chamfer edge (see _chamfer_edge_sketches) as an open chain."""
    def f(params):
        v = params.itemByName('contours').value
        sels = v.getCurveSelections()
        for e in edges:
            for cv, rev in zip(e['curves'], e['reverted']):
                s = sels.createNewChainSelection()
                s.inputGeometry = [cv]
                s.isOpen = True
                s.isReverted = rev
        v.applyCurveSelections(sels)
    return f


def _make_layout(design, a, plan, warnings):
    """Sketch the corner chains, tab segments and entry points; return them for the ops."""
    root = design.rootComponent
    width = plan['tab']['width'] / 10
    faces = [f for f in (a['top_face'], a['bottom_face']) if f is not None]
    if not faces:
        raise RuntimeError('the part has no flat top or bottom face to take its outline from')

    loop = _outline_loop(faces)[0]
    lb, bb = loop.boundingBox, a['body'].boundingBox
    if (lb.maxPoint.x - lb.minPoint.x) < (bb.maxPoint.x - bb.minPoint.x) - 0.005 or \
            (lb.maxPoint.y - lb.minPoint.y) < (bb.maxPoint.y - bb.minPoint.y) - 0.005:
        warnings.append('the part is wider than the outer loop of any of its level faces; '
                        'the tab chains follow the largest such loop, so check them')
    pieces = _clockwise(_loop_pieces(loop))
    if plan['outline']:
        tabs = _place_tabs(pieces, width, plan['tab']['count'], _slope_boxes(a))
        if tabs is None:
            raise RuntimeError('no straight or arc edge of the outline is long enough for a '
                               '%g mm tab' % plan['tab']['width'])
    else:
        tabs = {i: [] for i in range(len(pieces))}

    sk = root.sketches.add(root.xYConstructionPlane)
    sk.name = LAYOUT_SKETCH
    sk.isVisible = False
    segs = []  # (curves, is_tab, start point, direction)
    for i, pc in enumerate(pieces if plan['outline'] else []):
        pos = 0.0
        for c in sorted(tabs[i]):
            lo, hi = c - width / 2, c + width / 2
            if lo - pos > 1e-5:
                segs.append((_sketch_curve(sk, pc, pos, lo), False,
                             _flat(_point_on(pc, pos)), _direction(pc, pos, lo)))
            segs.append((_sketch_curve(sk, pc, lo, hi), True,
                         _flat(_point_on(pc, lo)), _direction(pc, lo, hi)))
            pos = hi
        if pc['len'] - pos > 1e-5:
            segs.append((_sketch_curve(sk, pc, pos, pc['len']), False,
                         _flat(_point_on(pc, pos)), _direction(pc, pos, pc['len'])))

    # corner chains: the runs of outline between tabs, each starting just after a tab
    chains, run = [], []
    if segs:
        first_tab = [k for k, sg in enumerate(segs) if sg[1]][0]
        for sg in segs[first_tab + 1:] + segs[:first_tab + 1]:
            if sg[1]:
                if run:
                    chains.append(run)
                run = []
            else:
                run.append(sg)

    def outside(pt, d):
        # a clockwise loop has its outside on the left of the direction of travel
        return adsk.core.Point3D.create(pt.x - d.y * TOOL_R, pt.y + d.x * TOOL_R, 0)

    corner = [{'curves': [c for sg in ch for c in sg[0]], 'start': ch[0][2], 'dir': ch[0][3],
               'entry': sk.sketchPoints.add(outside(ch[0][2], ch[0][3]))} for ch in chains]
    tab_chains = [{'curves': sg[0], 'start': sg[2], 'dir': sg[3]} for sg in segs if sg[1]]
    if corner:
        entry = corner[0]['entry']
    else:
        # no outline cut: the facing enters beside the part, where the stock
        # ends, one radius out from the middle of the longest edge running along
        # Y, away from the jaws, which grip the edges running along X
        def along_y(pc):
            d = _direction(pc, pc['len'] / 2, pc['len'])
            return abs(d.y) > 0.9, pc['len']
        pc = max(pieces, key=along_y)
        entry = sk.sketchPoints.add(outside(_flat(_point_on(pc, pc['len'] / 2)),
                                            _direction(pc, pc['len'] / 2, pc['len'])))
    ends = _end_chains(sk, a, pieces, plan) if plan.get('ends') else []
    # with the 6 mm end mill: the regions it clears, which the rest of the layout leaves alone
    levels = plan['levels'] = (_plan_levels(root, a, plan, warnings)
                               if plan.get('rough') == '6' else {'floors': set(), 'windows': set()})

    pocket_entries = {}
    # pocket floors open to the side some of whose passes build leaves out:
    # copper stays on them, which a deburr's bit would rub (_chamfer_ops)
    uncleared = set()
    narrow = set()  # closed pockets the end mill fits, too narrow for a pocket toolpath's entry
    angle = Tools().tip_angle(DRILL_3175)
    for f in a['floors']:
        if f['role'] != 'pocket' or f.get('joined'):
            continue  # a floor joined to one open to the side is cut from that one's passes
        he = None if f['opening'] else _hole_entry(f, a, angle)
        if he is not None:
            # at a hole in the floor, T1's point going on down the hole until its
            # cone meets the hole's edge: no dimple
            (x, y), i, below = he
            pocket_entries[f['face'].tempId] = {
                'point': sk.sketchPoints.add(adsk.core.Point3D.create(x, y, 0)),
                'side': f['side'], 'depth': f['depth'], 'drill': True, 'hole': i,
                'below': below}
            continue
        if f['opening']:
            # enter sideways, from the outline cut beside the opening; no drilling
            x, y, dx, dy = f['opening']
            off = TOOL_R + 0.002
            pocket_entries[f['face'].tempId] = {
                'point': sk.sketchPoints.add(adsk.core.Point3D.create(x + dx * off, y + dy * off, 0)),
                'side': f['side'], 'depth': f['depth'], 'drill': False}
            continue
        c, x, y, q = _pocket_entry(f['face'])
        if c >= ENTRY_R:
            pocket_entries[f['face'].tempId] = {
                'point': sk.sketchPoints.add(adsk.core.Point3D.create(x, y, 0)),
                'side': f['side'], 'depth': f['depth'], 'drill': True}
        elif c >= TOOL_R:
            # a pocket toolpath cannot enter there, but a contour along the wall can
            narrow.add(f['face'].tempId)
            x, y = _on_contour(c, x, y, q)
            pocket_entries[f['face'].tempId] = {
                'point': sk.sketchPoints.add(adsk.core.Point3D.create(x, y, 0)),
                'side': f['side'], 'depth': f['depth'], 'drill': True}
            warnings.append('pocket at z=%g mm leaves the end mill %.3f mm of room, too little '
                            'for a pocket toolpath to enter: a 2D contour cuts it, entering '
                            'through its entry hole' % (f['z'], (c - TOOL_R) * 10))
    # one entry per through window, drilled through the part from the top: at its
    # centre, where a pocket mills the window; or, with too little room there for a
    # pocket to enter, on the path of a contour that cuts it
    window_entries = []  # {'point', 'pocket': True for a pocket, False for a contour} or None
    window_sketches = []  # each window's loop, which its cuts select (_sel_regions)
    for i, w in enumerate(a['windows']):
        ws = root.sketches.add(root.xYConstructionPlane)
        ws.name = LAYOUT_SKETCH + ' window %d' % i
        ws.isVisible = False
        _draw_face(ws, w['face'])
        window_sketches.append({'sketch': ws})
        c, x, y, q = _window_entry(w['loop'])
        if c >= ENTRY_R:
            window_entries.append({'point': sk.sketchPoints.add(adsk.core.Point3D.create(x, y, 0)),
                                   'pocket': True})
        elif c >= TOOL_R:
            x, y = _on_contour(c, x, y, q)
            window_entries.append({'point': sk.sketchPoints.add(adsk.core.Point3D.create(x, y, 0)),
                                   'pocket': False})
        else:
            window_entries.append(None)
            warnings.append('window at z=%g mm is narrower than the end mill; it gets no '
                            'entry hole' % w['z'])
    # where the 6 mm end mill roughs, it cuts windows by a helix, and no hole is drilled in them
    shelves = _shelf_regions(root, a, sk, pocket_entries,
                             () if plan.get('rough') == '6' else window_entries)
    _merge_entries(pocket_entries)
    # no hole where the 6 mm end mill has emptied the column by then: the 3.175 mm end mill goes straight down there
    for e in pocket_entries.values():
        g = e['point'].geometry
        if e['drill'] and _emptied(levels, e['side'], g.x, g.y, e['depth'], TOOL_R):
            e['drill'] = False
    # a pocket entry on a window's through hole, on either side, enters there undrilled
    for we in window_entries:
        if we is None:
            continue
        wp = we['point'].geometry
        for e in pocket_entries.values():
            p = e['point'].geometry
            if e['drill'] and math.hypot(p.x - wp.x, p.y - wp.y) < 0.05:
                e['point'], e['drill'] = we['point'], False
    # slots the 3.175 end mill can't enter: a small end mill as wide as the slot
    # cuts along it from the open end, whose stock a deeper cut has cleared, and
    # then mills each shallower pocket the slot's closed end reaches into, entering
    # at that end
    slots = []
    for f in a['floors']:
        if f['role'] != 'pocket' or f['side_open']:
            continue
        sl = _slot(f['face'])
        if sl is None or sl['tool'][2] < f['depth'] + 0.5:
            continue
        (sx, sy), (ex, ey) = sl['start'], sl['end']
        line = sk.sketchCurves.sketchLines.addByTwoPoints(
            adsk.core.Point3D.create(sx, sy, 0), adsk.core.Point3D.create(ex, ey, 0))
        fed = []
        r = sl['tool'][1] / 20
        for g in a['floors']:
            if g is f or g['role'] != 'pocket' or g['side'] != f['side'] or \
                    g['depth'] >= f['depth'] - 1e-6:
                continue
            # a pocket the 3.175 enters by itself, or one open to the side, which
            # its passes cut, is not one the slot has to reach
            if g['side_open'] or g.get('joined') or g['face'].tempId in pocket_entries:
                continue
            gb = [lp for lp in g['face'].loops if lp.isOuter][0].boundingBox
            if not (gb.minPoint.x < ex < gb.maxPoint.x and gb.minPoint.y < ey < gb.maxPoint.y):
                continue
            pt = adsk.core.Point3D.create(ex, ey, g['face'].pointOnFace.z)
            mm_ = adsk.core.Application.get().measureManager
            if min(mm_.measureMinimumDistance(pt, e).value for e in g['face'].edges) <= r + 0.001:
                fed.append(g)
        slots.append({'floor': f, 'side': f['side'], 'tool': sl['tool'], 'line': line,
                      'end': line.endSketchPoint, 'fed': fed})
    # closed pockets with no room for the 3.175's entry hole and no slot into
    # them: a small end mill pockets each, entering down a hole drilled as wide
    # as itself at the point farthest from the walls; which
    # of the end mills that fit is chosen with the part's other small cuts (see
    # _small_choice)
    by_slot = {g['face'].tempId for sl in slots for g in [sl['floor']] + sl['fed']}
    small_pockets = {}
    for f in a['floors']:
        k = f['face'].tempId
        if f['role'] != 'pocket' or f['opening'] or k in pocket_entries or k in narrow \
                or k in by_slot or k in shelves or f.get('joined'):
            continue
        c, x, y, q = _pocket_entry(f['face'])
        up = _normal(f['face']).z > 0
        tools = [t for t in SMALL_ENDMILLS
                 if c >= t[1] / 20 + 5 * POCKET_TOL / 10 and t[2] >= f['depth'] + 0.5
                 and _column_clear(f['face'].body, x, y, f['face'].pointOnFace.z, up,
                                   t[1] / 20 - 0.0005)]
        if tools:
            small_pockets[k] = {'point': sk.sketchPoints.add(adsk.core.Point3D.create(x, y, 0)),
                                'side': f['side'], 'depth': f['depth'], 'tools': tools}
    # pockets open to the side, cut by contour passes along their walls, 0.6 x
    # the end mill's diameter apart (conventions.md, "Entry holes"); a pass it
    # cannot make is left out with a warning. Rule E4 cannot see a floor left
    # uncut, so _gap_levels adds a pass where the passes leave a strip.
    # The shapes tested: walls meeting the outline steeply or at a shallow
    # angle, islands with or without walls beside them, ledges open to a
    # window, and ledges beside a deeper pocket; look at the toolpaths of
    # others.
    ring = _loop_ring(loop)
    window_rings = [_loop_ring(w['loop']) for w in a['windows']]
    open_passes = {}
    closed_open = set()  # floors open to the side that no pass cuts, pocketed as closed ones
    a_floors = a['floors']
    step = 0.6 * ENDMILL_D / 10
    for f in a_floors:
        if f['role'] != 'pocket' or not f['side_open']:
            continue
        fc = _floor_face(f)
        if f['face'].tempId in levels['floors']:
            # the 6 mm end mill clears it, past its open side: no pass along its walls, and its finishing pass pockets it inside its outline, entering where it is most open
            c, x, y, _ = _pocket_entry(f['face'])
            pocket_entries[f['face'].tempId] = {
                'point': sk.sketchPoints.add(adsk.core.Point3D.create(x, y, 0)),
                'side': f['side'], 'depth': f['depth'], 'drill': False}
            closed_open.add(f['face'].tempId)
            open_passes[f['face'].tempId] = []
            continue
        runs, reach = _open_walls(fc)
        n = max(1, math.ceil((reach + 0.01 - 2 * TOOL_R) / step) + 1)
        # a pass must keep a tool radius off every wall above the floor, not
        # only its own (see _walls_over). A floor with islands is cut by passes round the
        # islands (see _island_chains), and round its runs of walls too, if
        # it has any, each pass that closes on itself entered from one
        # farther out. The passes run from the walls out.
        over = _walls_over(fc)
        islands = _islands(fc)
        passes = []  # (k, path)
        # a floor whose passes along its walls cannot all be made, such as
        # where a wall meets the outline at a shallow angle with a sliver of
        # the part outside it, has its runs drawn as islands instead, closed
        # round the part (see _run_island): an offset of an open run keeps
        # clear of the walls only square to them, not round the run's ends
        missed = []
        if runs and not islands:
            for run in runs:
                walls = _draw_walls(sk, run)
                for k in range(n):
                    d = TOOL_R + k * step
                    pth = _pass_path(sk, run, walls, d, ring, fc, window_rings)
                    if pth is not None and _too_near([pth], over, TOOL_R - 0.002):
                        for c in pth:
                            if c.isValid:
                                c.deleteMe()
                        missed.append('a pass %g mm off the walls of the pocket open to the '
                                      'side at z=%g mm would cut into another of its walls; '
                                      'it is left out, so check that pocket' % (mm(d), f['z']))
                    elif pth is None:
                        missed.append('a pass along the walls of the pocket open to the side '
                                      'at z=%g mm ends neither on the outline cut nor in a '
                                      'window; it is left out, so check that pocket' % f['z'])
                    elif any(_same_path(pth, q) for _, q in passes):
                        # a slot as wide as the end mill: the passes along its two
                        # walls are one line, which Fusion would chain into a closed
                        # contour of no area
                        for c in pth:
                            if c.isValid:
                                c.deleteMe()
                    else:
                        passes.append((k, pth))
                for c in walls:
                    if c.isValid:
                        c.deleteMe()
            if missed:
                for c in [c for _, pth in passes for c in pth]:
                    if c.isValid:
                        c.deleteMe()
                passes = []
        if islands or missed:
            left_out = []
            joined = _island_chains(sk, fc, n, ring, left_out)
            for d, why in left_out:
                warnings.append('the pass %g mm round the islands of the pocket open to the '
                                'side at z=%g mm is left out (%s), so check that pocket'
                                % (mm(d), f['z'], why))
            if left_out or missed:
                uncleared.add(f['face'].tempId)
            passes += [(0, pth) for pth, _ in joined]
            for j, e in enumerate(e for _, e in joined if e is not None):
                pocket_entries[(f['face'].tempId, 'island', j)] = {
                    'point': sk.sketchPoints.add(adsk.core.Point3D.create(e.x, e.y, 0)),
                    'side': f['side'], 'depth': f['depth'], 'drill': True}
        paths = [pth for k, pth in sorted(passes, key=lambda kp: kp[0])]
        if not paths:
            # no pass can be made: pocket the floor as a closed pocket instead,
            # entered down a hole drilled where it is most open, as long as the
            # end mill's entry fits there and nothing above it is in the way; it
            # is pocketed inside its outer loop (_sel_pocket_regions), so only a
            # floor with no inner loop, which that would pocket over
            c, x, y, _ = _pocket_entry(f['face'])
            up = _normal(f['face']).z > 0
            if f['face'].loops.count == 1 and c >= ENTRY_R and _column_clear(f['face'].body, x, y, f['face'].pointOnFace.z,
                                              up, TOOL_R - 0.0005):
                pocket_entries[f['face'].tempId] = {
                    'point': sk.sketchPoints.add(adsk.core.Point3D.create(x, y, 0)),
                    'side': f['side'], 'depth': f['depth'], 'drill': True}
                closed_open.add(f['face'].tempId)
                warnings.append('the pocket open to the side at z=%g mm has no walls to run '
                                'passes along: it is pocketed as a closed pocket instead, entered '
                                'down a hole at x, y = (%.2f, %.2f) mm, so check it'
                                % (f['z'], mm(x), mm(y)))
            else:
                warnings.append('the pocket open to the side at z=%g mm has no walls to run '
                                'passes along, so nothing cuts it' % f['z'])
        open_passes[f['face'].tempId] = paths
    # the holes' centres, where a pocket that cuts a hole enters (hole_pocket)
    hole_centres = {h['face'].tempId: sk.sketchPoints.add(adsk.core.Point3D.create(
                        h['x'] / 10, h['y'] / 10, 0)) for h in a['holes']}
    return {'sketch': sk, 'corner': corner, 'tabs': tab_chains, 'shelves': shelves,
            'entry': entry, 'hole_centres': hole_centres, 'ends': ends, 'pocket_entries': pocket_entries, 'narrow': narrow,
            'outline': pieces,
            'window_entries': window_entries, 'window_sketches': window_sketches, 'slots': slots,
            'uncleared': uncleared,
            'small_pockets': small_pockets, 'open_passes': open_passes,
            'closed_open': closed_open}


def _end_tool(plan):
    """(description, diameter mm) of the end cut's end mill (see _strategy)."""
    return next((t[0], t[1]) for t in END_ENDMILLS if t[0] == plan['end_tool'])


def _end_chains(sk, a, pieces, plan):
    """The cuts that free the ends of a part the vise holds by its sides (the
    sides the stock fits, along the design's X; see _strategy): the runs of the
    outline between those sides, sketched, each run on straight out past the
    stock's sides far enough that the end mill's edge starts and ends 1 mm
    clear of them, plus the stock's tolerance (stock "tol") (conventions.md,
    "Setups"). The outline must lie on the gripped
    sides wherever the jaws reach. Each chain's "side" is the most copper its
    end cut side-mills (plan "end_ref" at the end the stock is set off, or plan
    "end_stock"), or None where it slots through the stock."""
    bb = a['body'].boundingBox
    ylo, yhi = bb.minPoint.y, bb.maxPoint.y
    ends = lambda pc: (_flat(_point_on(pc, 0)), _flat(_point_on(pc, pc['len'])))

    def side_of(pc):  # the gripped side a straight piece lies on, or None
        if not isinstance(pc['edge'].geometry, adsk.core.Line3D):
            return None
        p, q = ends(pc)
        return next((y for y in (ylo, yhi) if abs(p.y - y) < 1e-4 and abs(q.y - y) < 1e-4), None)
    sides = [side_of(pc) for pc in pieces]
    cx = (bb.minPoint.x + bb.maxPoint.x) / 2
    jx = plan.get('stock_cx', cx)  # the vise is centred on the stock
    lo, hi = jx - FX_JAW_WIDTH / 20, jx + FX_JAW_WIDTH / 20
    for y in (ylo, yhi):
        spans = sorted(tuple(sorted((p.x, q.x))) for pc, sy in zip(pieces, sides) if sy == y
                       for p, q in [ends(pc)])
        reach = lo
        for x0, x1 in spans:
            if x0 <= reach + 1e-4:
                reach = max(reach, x1)
        if reach < hi - 1e-4:
            raise RuntimeError("the part's side at y = %g mm is not straight over the jaws' "
                               '%.1f mm width, so the vise cannot hold it there; give stock '
                               'larger than the part on every side' % (mm(y), FX_JAW_WIDTH))
    k0 = next(k for k, sy in enumerate(sides) if sy is not None)
    runs, run = [], []
    for i in list(range(k0, len(pieces))) + list(range(k0)):
        if sides[i] is not None:
            if run:
                runs.append(run)
            run = []
        else:
            run.append(i)
    if run:
        runs.append(run)
    off = (_end_tool(plan)[1] + 1 + plan['tol']) / 10  # cm: the tool's edge 1 mm clear of the stock
    out = []
    for run in runs:
        curves = [c for i in run for c in _sketch_curve(sk, pieces[i], 0, pieces[i]['len'])]
        first, last = pieces[run[0]], pieces[run[-1]]
        p0, p1 = ends(first)[0], ends(last)[1]

        def lead(p, pc, out):
            # straight out of the stock, so that the tool enters and leaves in
            # the air. An outline that leaves the side along a slanted line,
            # such as a chamfered corner, runs on along that line: the tool
            # then meets the stock's end wherever the stock's length puts it.
            # `out` is 1 where the run leaves along pc, -1 where it enters. A
            # line within 30 degrees of the side would run on too far along
            # it, and the run-on must stay off the jaws; failing either, it
            # runs on square to the side instead, as does a line square to it
            s = 1 if abs(p.y - yhi) < abs(p.y - ylo) else -1
            side = yhi if s > 0 else ylo
            g = pc['edge'].geometry
            if isinstance(g, adsk.core.Line3D):
                u = _direction(pc, 0, pc['len'])
                u = adsk.core.Vector3D.create(out * u.x, out * u.y, 0)
                if 0.5 <= u.y * s < 1 - 1e-6:
                    q = adsk.core.Point3D.create(p.x + u.x * off / (u.y * s), side + s * off, 0)
                    if not lo - off < q.x < hi + off:
                        return q, None, u
            # square to the side. An outline that starts with an arc centred
            # outside the stock, such as the step of squared stock, first runs
            # on round that arc's circle to where it is square to the side:
            # the run-on then meets the outline without a turn towards the
            # tool, which would keep the tool off the start of the outline
            ext = None
            if isinstance(g, adsk.core.Arc3D) and (g.center.y - side) * s > 1e-4:
                c, r = g.center, g.radius
                q = adsk.core.Point3D.create(c.x + (r if p.x > c.x else -r), c.y, 0)
                a_p, a_q = math.atan2(p.y - c.y, p.x - c.x), math.atan2(0, q.x - c.x)
                da = (a_q - a_p + math.pi) % (2 * math.pi) - math.pi  # the short way round
                m = adsk.core.Point3D.create(c.x + r * math.cos(a_p + da / 2),
                                             c.y + r * math.sin(a_p + da / 2), 0)
                ext = (q, m)
                p = q
            return adsk.core.Point3D.create(p.x, side + s * off, 0), ext, None
        lines = sk.sketchCurves.sketchLines
        arcs = sk.sketchCurves.sketchArcs
        (a0, e0, u0), (a1, e1, u1) = lead(p0, first, -1), lead(p1, last, 1)
        q0, q1 = e0[0] if e0 else p0, e1[0] if e1 else p1
        mid = sum(q.x for i in run for q in ends(pieces[i])) / (2 * len(run))
        ref = plan.get('end_ref')
        side_mm = ref[1] if ref and (mid > cx) == (ref[0] > 0) else plan.get('end_stock')
        # a side-milled end cut (see end_cut) plunges at the start of each
        # full-depth pass instead of entering the stock from the side at the
        # cutting feed: no run-on square to the side, so it starts where the
        # outline (or the run round its arc) is square to the side. A run-on
        # along a slanted line stays: it meets the stock at its corner
        plunge = side_mm is not None
        head = [arcs.addByThreePoints(e0[0], e0[1], p0)] if e0 else []
        tail = [arcs.addByThreePoints(p1, e1[1], e1[0])] if e1 else []
        if plunge and not u0:
            a0 = q0
        else:
            head = [lines.addByTwoPoints(a0, q0)] + head
        if plunge and not u1:
            a1 = q1
        else:
            tail = tail + [lines.addByTwoPoints(q1, a1)]
        if u0:
            d = adsk.core.Vector3D.create(-u0.x, -u0.y, 0)
        elif plunge and not e0:
            d = _direction(first, 0, first['len'])
        else:
            s0 = 1 if abs(p0.y - yhi) < abs(p0.y - ylo) else -1
            d = adsk.core.Vector3D.create(0, -s0, 0)
        xs = [a0.x, a1.x] + [q.x for i in run for q in ends(pieces[i])]
        out.append({'curves': head + curves + tail, 'start': a0, 'dir': d, 'side': side_mm,
                    'box': (min(xs), min(a0.y, a1.y), max(xs), max(a0.y, a1.y))})
    return out


def _profile_rings(profile):
    """(outer ring, [inner rings], outer loop) of a sketch profile, as XY polygons in cm."""
    outer, inner, outer_loop = None, [], None
    for lp in profile.profileLoops:
        pieces = []
        for pc in lp.profileCurves:
            ev = pc.geometry.evaluator
            ok, t0, t1 = ev.getParameterExtents()
            ok, pts = ev.getStrokes(t0, t1, 0.0005)
            pieces.append([(q.x, q.y) for q in pts])
        # profileCurves come in no particular order or direction: chain them end to end
        ring = pieces.pop(0) if pieces else []
        while pieces:
            ex, ey = ring[-1]
            k, rev = min(((k, rev) for k in range(len(pieces)) for rev in (False, True)),
                         key=lambda kr: math.hypot(pieces[kr[0]][-1 if kr[1] else 0][0] - ex,
                                                   pieces[kr[0]][-1 if kr[1] else 0][1] - ey))
            pc = pieces.pop(k)
            ring += pc[::-1] if rev else pc
        if lp.isOuter:
            outer, outer_loop = ring, lp
        else:
            inner.append(ring)
    return outer, inner, outer_loop


def _in_profile(rings, x, y):
    outer, inner, _ = rings
    return _inside(outer, x, y) and not any(_inside(r, x, y) for r in inner)


def _ring_clearance(rings, x, y):
    """Distance from (x, y) to the nearest side of a profile's rings."""
    best = None
    for r in [rings[0]] + rings[1]:
        for (x0, y0), (x1, y1) in zip(r, r[1:] + r[:1]):
            dx, dy = x1 - x0, y1 - y0
            t = 0.0 if dx == dy == 0 else \
                max(0.0, min(1.0, ((x - x0) * dx + (y - y0) * dy) / (dx * dx + dy * dy)))
            d = math.hypot(x - x0 - t * dx, y - y0 - t * dy)
            best = d if best is None else min(best, d)
    return best


def _shelf_regions(root, a, sk, pocket_entries, window_entries=()):
    """For each shelf floor, the pocket opening just above it, sketched as a closed chain.

    A shelf is pocketed with the deeper pocket it steps down into, as one region
    bounded by the walls above the shelf, the way the lab selects such pockets by
    hand. The region is entered at its centre, or its most open point if the end
    mill does not fit there; that lands in the deeper pocket and is drilled to the
    shelf's depth. A shelf the region reaches only through a gap narrower than the
    end mill is left out of the region when it has room for its own entry hole,
    which _make_layout gave it; else it gets no hole of its own, and the small
    end mill's rest machining comes in through the gap. Each region's 'keys'
    name its entries in pocket_entries.

    A region that takes in a window is entered at the window's entry hole instead, where the end mill has room there.
    That hole goes through the part, so it leaves no dimple in a floor, and the pocket needs no hole of its own.
    `window_entries` are the windows' entries whose holes T1 drills (_make_layout).
    """
    out = {}
    tools = Tools()
    t1_reach = next(d[2] for d in tools.drills() if d[0] == DRILL_3175) - 0.5 - tools.tip_length(DRILL_3175)
    by_level = {}
    for f in a['floors']:
        if f.get('shelf') and not f.get('joined'):
            by_level.setdefault((f['side'], f['z']), []).append(f)
    for (side, z), floors in by_level.items():
        dz = 0.0001 if side == 'top' else -0.0001  # 1 um into the opening
        pi = root.constructionPlanes.createInput()
        pi.setByOffset(root.xYConstructionPlane, adsk.core.ValueInput.createByReal(z / 10 + dz))
        plane = root.constructionPlanes.add(pi)
        plane.name = LAYOUT_SKETCH + ' z=%g' % z
        sec = root.sketches.add(plane)
        sec.name = LAYOUT_SKETCH + ' section z=%g' % z
        sec.isVisible = False
        sec.intersectWithSketchPlane([a['body']])
        # read every profile before adding to the layout sketch: a change to the
        # design invalidates the section's profile objects
        profiles = [(p, _profile_rings(p), p.areaProperties().area) for p in sec.profiles]
        regions = {}  # profile index -> (region, entry (x, y) or None)
        placed = []
        for f in floors:
            p0 = f['face'].pointOnFace
            hit = [(k, r) for k, (p, r, _) in enumerate(profiles)
                   if r[0] and _in_profile(r, p0.x, p0.y)]
            if not hit:
                continue
            k, rings = min(hit, key=lambda kr: profiles[kr[0]][2])
            if k not in regions:
                curves = [pc.sketchEntity for pc in rings[2].profileCurves]
                ctr = _centroid(rings[0])
                # the first stage of a window's entry hole is as deep as T1 reaches
                through = [] if f['depth'] > t1_reach + 1e-6 else [
                    (_ring_clearance(rings, g.x, g.y), (g.x, g.y))
                    for g in (we['point'].geometry for we in window_entries if we is not None)
                    if _in_profile(rings, g.x, g.y)]
                if through and max(through)[0] >= ENTRY_R:
                    pt = max(through)[1]
                elif ctr is not None and _in_profile(rings, *ctr) and \
                        _ring_clearance(rings, *ctr) >= ENTRY_R:
                    pt = ctr
                else:
                    xs, ys = [q[0] for q in rings[0]], [q[1] for q in rings[0]]
                    c, x, y = _most_open_point(lambda x, y: _in_profile(rings, x, y),
                                               rings[0] + [q for r in rings[1] for q in r],
                                               (min(xs), min(ys), max(xs), max(ys)))
                    pt = (x, y) if c >= ENTRY_R else None
                if pt is not None and not _column_clear(a['body'], pt[0], pt[1], z / 10,
                                                        side == 'top', TOOL_R - 0.0005):
                    pt = None  # the walls above the shelf close in on the hole
                # the ring starts along the first profile curve's own direction;
                # the chain starts along its sketch curve's
                r0 = rings[0]
                ccw = sum(r0[i - 1][0] * r0[i][1] - r0[i][0] * r0[i - 1][1]
                          for i in range(len(r0))) > 0
                pc0 = rings[2].profileCurves.item(0)
                ent = pc0.sketchEntity
                if hasattr(ent, 'startSketchPoint'):
                    s0 = ent.startSketchPoint.geometry
                    if math.hypot(s0.x - r0[0][0], s0.y - r0[0][1]) > 1e-4:
                        ccw = not ccw
                else:
                    # a closed sketch curve (a circle or an ellipse) has no start point:
                    # compare its direction at the ring's first point with the ring's first step
                    ev = ent.geometry.evaluator
                    ok, t = ev.getParameterAtPoint(adsk.core.Point3D.create(r0[0][0], r0[0][1], 0))
                    ok, d = ev.getFirstDerivative(t)
                    if d.x * (r0[1][0] - r0[0][0]) + d.y * (r0[1][1] - r0[0][1]) < 0:
                        ccw = not ccw
                regions[k] = ({'curves': curves, 'clockwise': not ccw, 'keys': [],
                               'rings': (rings[0], rings[1], None), 'side': side, 'z': z,
                               'face': f['face']}, pt,
                              _reaches(rings, pt, TOOL_R) if pt is not None else None)
            region, pt, reach = regions[k]
            # a shelf the end mill can reach from the region's entry only through
            # a gap narrower than itself, with room for its own entry hole: it
            # keeps that hole and its own pockets (conventions.md, "Entry holes")
            own = pocket_entries.get(f['face'].tempId)
            if reach is not None and own is not None and own['drill'] and \
                    not reach(own['point'].geometry.x, own['point'].geometry.y):
                continue
            out[f['face'].tempId] = region
            if pt is not None:
                placed.append((f, pt))
        points = {}
        for f, xy in placed:
            if xy not in points:
                points[xy] = sk.sketchPoints.add(adsk.core.Point3D.create(xy[0], xy[1], 0))
            pocket_entries[f['face'].tempId] = {
                'point': points[xy], 'side': side, 'depth': f['depth'], 'drill': True}
            out[f['face'].tempId]['keys'].append(f['face'].tempId)
    return out


def _reaches(rings, start, r, step=0.04):
    """A test of whether a tool of radius r (cm) at `start` (x, y) inside a
    profile's rings can move to (x, y) keeping r off them: a flood fill of
    tool centres on a grid `step` cm apart."""
    x0, y0 = start
    free = {}

    def ok(c):
        if c not in free:
            x, y = x0 + c[0] * step, y0 + c[1] * step
            free[c] = _in_profile(rings, x, y) and _ring_clearance(rings, x, y) >= r
        return free[c]
    seen, todo = {(0, 0)}, [(0, 0)]
    while todo:
        i, j = todo.pop()
        for c in ((i + 1, j), (i - 1, j), (i, j + 1), (i, j - 1)):
            if c not in seen and ok(c):
                seen.add(c)
                todo.append(c)

    def test(x, y):
        i, j = round((x - x0) / step), round((y - y0) / step)
        return any((i + di, j + dj) in seen for di in (-1, 0, 1) for dj in (-1, 0, 1))
    return test


def _enclosing(u, units, top, bottom):
    """The deepest shelf region among `units` that holds pocket unit `u` and
    whose floor lies between `top` and `bottom` (None: any depth below `top`),
    or None. A unit is (floor face or None, region or None, depth, ...)."""
    face = u[0] if u[0] is not None else u[1]['face']
    p = face.pointOnFace
    best = None
    for w in units:
        if w is u or w[1] is None or not top + 1e-6 < w[2] < u[2] - 1e-6:
            continue
        if bottom is not None and w[2] > bottom + 1e-6:
            continue
        if _inside(w[1]['rings'][0], p.x, p.y) and (best is None or w[2] > best[2]):
            best = w
    return best


def _hole_entry(f, a, angle):
    """A hole in closed pocket floor f to drill the pocket's entry hole at, so that
    it leaves no dimple: T1, as wide as the end mill, drilled at the hole's centre
    from the face to the floor and on down the hole until its cone, `angle`
    degrees, meets the hole's edge (or to a blind hole's bottom, if that comes
    first; all the way down a hole as wide as T1). The hole must be at least
    half the end mill wide (rule TH4: there the cone is the hole's width), with
    room for the pocket's entry round its centre (ENTRY_R from the walls rising
    from the floor) all the way up; of several, the one with the most room.
    Its centre (x, y, cm), its index in a['holes'] and how far below the floor
    T1's point goes (mm, or None to take the tip through the hole), or None."""
    top = f['side'] == 'top'
    face = f['face']
    walls = _rising_edges(face)
    mm_ = adsk.core.Application.get().measureManager
    best = None
    for i, h in enumerate(a['holes']):
        if h['side'] != f['side'] or h['dia'] < ENTRY_CONE_D - 1e-6:
            continue
        rim = _hole_ends(h, top)[0]
        if rim is None or rim.face.tempId != face.tempId:
            continue
        x, y = h['x'] / 10, h['y'] / 10
        p = adsk.core.Point3D.create(x, y, face.pointOnFace.z)
        room = min((mm_.measureMinimumDistance(p, e).value for e in walls), default=9.0)
        if room < ENTRY_R or not _column_clear(face.body, x, y, face.pointOnFace.z, top,
                                               TOOL_R - 0.0005):
            continue
        if h['dia'] >= DRILL_D - 1e-3:
            below = None if h['through'] else h['depth']
        else:
            below = h['dia'] / 2 / math.tan(math.radians(angle / 2))
            if not h['through']:
                below = min(below, h['depth'])
        if best is None or room > best[0]:
            best = (room, (x, y), i, below)
    return None if best is None else best[1:]


def _merge_entries(entries):
    """Entries within 0.5 mm of each other share one hole, drilled to the deepest floor."""
    clusters = []
    for e in entries.values():
        if not e['drill']:
            continue
        p = e['point'].geometry
        for cl in clusters:
            q = cl[0]['point'].geometry
            if cl[0]['side'] == e['side'] and math.hypot(p.x - q.x, p.y - q.y) < 0.05:
                cl.append(e)
                break
        else:
            clusters.append([e])
    for cl in clusters:
        keep = max(cl, key=lambda e: e['depth'])
        for e in cl:
            e['point'], e['depth'] = keep['point'], keep['depth']


def _sel_layout_chains(chains, top):
    """Chain selections that keep a left-compensated tool outside the outline.

    The API sets the tool side from the first curve's direction, so each chain
    is reverted where its first curve runs against the clockwise direction seen
    along the setup's tool axis.
    """
    def f(params):
        v = params.itemByName('contours').value
        sels = v.getCurveSelections()
        for ch in chains:
            s = sels.createNewChainSelection()
            s.inputGeometry = list(ch['curves'])
            s.isOpen = True
            d = ch['dir'] if top else adsk.core.Vector3D.create(-ch['dir'].x, -ch['dir'].y, 0)
            s.isReverted = _is_reverted(ch['curves'][0], ch['start'], d)
        v.applyCurveSelections(sels)
    return f


def _group(holes):
    """Group holes that one bore operation can share: same diameter, depth, ends."""
    groups = {}
    for h in holes:
        groups.setdefault((h['dia'], h['z0'], h['z1'], h['through']), []).append(h)
    return list(groups.values())


def _slot_order(needed):
    """The lab's slot order: T1 the 3.175 mm drill, T2/T3 the roughing and
    finishing end mill, then every other tool in the order the programs first
    use it (`needed` is in that order: the top setup's operations, then the
    bottom's)."""
    def rank(item):
        desc, key = item
        if desc == DRILL_3175 and key is None:
            return 0
        if desc == ENDMILL:
            return 1 if key == 'rough' else 2
        return 4 if desc in SHANK_6MM else 3
    return sorted(needed, key=rank)  # stable, so the rest keep their order of use


def _shared_slots(wanted, per_side, first):
    """{(desc, key): slot} for tools that share a slot between the setups, or {}
    when every 1/8" shank tool has a slot of its own in the tool changer's six
    (conventions.md, "Tool slots"). Otherwise a tool both setups use keeps a
    slot of its own, from `first` on; a tool only the top uses takes the next
    one, and a tool only the bottom uses takes, in order of use, the slots after
    the shared ones again, so the operator swaps those at the flip."""
    if len(per_side) < 2:
        return {}
    fixed = {(DRILL_3175, DRILL_3175), (DRILL_3175, None), (ENDMILL, 'rough'), (ENDMILL, 'finish')}
    small = [n for n in _slot_order(wanted) if n not in fixed and n[0] not in SHANK_6MM]
    if first + len(small) - 1 <= 6:
        return {}
    top, bottom = set(per_side[0]), set(per_side[1])
    both = [n for n in small if n in top and n in bottom]
    out = {n: first + i for i, n in enumerate(both)}
    for only in ([n for n in small if n not in bottom], [n for n in small if n not in top]):
        for i, n in enumerate(only):
            out[n] = first + len(both) + i
    return out


class _Side:
    """One setup's operations, made in the order conventions.md's "Operation
    order" gives; build then runs them in the order with the fewest tool
    changes (_run_order). Every height comes from the part's geometry (see
    at()), and every offset is one of the lab's fixed numbers, but for cuts
    deeper than T1 reaches, which go down in stages (_stage_plan). The stages
    are methods, which _side_ops calls in order; the state they share is in
    attributes."""

    def __init__(self, b, setup, a, side, plan, warnings):
        self.b, self.setup, self.a = b, setup, a
        self.side, self.plan, self.warnings = side, plan, warnings
        self.body = a['body']
        self.top = side == 'top'
        is_side = lambda f: f['side'] == side
        self.holes = [h for h in a['holes'] if is_side(h)]
        self.floors = [f for f in a['floors'] if is_side(f)]
        self.face = a['top_face'] if self.top else a['bottom_face']
        self.thickness = a['ztop'] - a['zbot']
        self.taps = plan['taps']
        self.tab = plan['tab']
        # stock above the part's face this setup machines: the top margin, or the bottom one
        self.m = plan['margin_top'] if self.top else plan['margin_bottom']
        self.ops = {'main': [], 'tabs': []}
        # faced only where the stock stands above the part's face
        self.facing = ([f for f in self.floors if f['role'] == 'face']
                       if plan['face'] and self.m > 1e-6 else [])
        # the material the rough face leaves on the face, until the finishing face
        self.allow = FACE_ALLOWANCE if self.facing else 0.0
        # the stock's highest point in this setup, in mm above the part's face: the
        # stock top until the first face, then the top of what the latest face left.
        # face_op updates it; the operations are made in the order they run.
        self.patch = (plan.get('face_patches') or {}).get(side)
        self.high = [self.m if self.facing else 0.0]
        # the part's face on the far side, where windows and through holes come out
        far_face = a['bottom_face'] if self.top else a['top_face']
        def through_part(which):
            if far_face is None:
                return (_bottom_below_part_top if which == 'bottom' else _top_below_part_top)(
                    self.thickness + 0.5, self.m)
            return self.at(which, far_face, -0.5)
        self.through_part = through_part
        # with the 6 mm end mill: this setup's level regions, and the floors and windows its passes cut, which get no rough pass here
        levels = plan.get('levels') or {}
        self.levels = levels.get(side, [])
        self.by_6mm = lambda f: f['face'].tempId in levels.get('floors', ())
        windows = levels.get('windows', ())

        def window_by_6mm(w):
            # one of its passes cuts the window through, or a region here has been cut over the window as deep as this setup cuts it
            if a['windows'].index(w) in windows:
                return True
            ring = _loop_ring(w['loop'])
            return any(r['fit'] and r['cut6'] is not None and
                       r['cut6'] >= self.window_depth - 1e-6 and
                       all(_within(r['rings'], x, y) for x, y in ring[::max(1, len(ring) // 12)])
                       for r in self.levels)
        self.window_by_6mm = window_by_6mm

    def _hole_plan(self):
        """Which tool cuts each hole: drill, bore, pocket or thread mill."""
        b, warnings, holes, thickness = self.b, self.warnings, self.holes, self.thickness
        # classify each hole: tapped, drilled, bored by the 3.175 mm end mill (or
        # pocketed, hole_pocket) or by a small end mill (_small_choice), as
        # conventions.md says; one no tool fits is skipped, with a warning
        self.drilled, self.bored, self.tapped = [], [], []
        self.drills = b.tools.drills()
        self.half = set()  # id() of the through holes drilled half from each side

        def half_drill(h):
            """The drill for a through hole that no tool cuts whole, drilled from both sides to HOLE_OVERLAP past its middle.
            Each setup drills no deeper than the drill reaches: its flute less 0.5 mm and its point."""
            if not h['through'] or self.plan['sides'] < 2:
                return None
            tip = (lambda d: 0.0) if b.dry else b.tools.tip_length
            fits = [d for d in self.drills
                    if h['dia'] - DRILL_UNDER - 1e-6 <= d[1] <= h['dia'] + DRILL_OVER
                    and d[2] - 0.5 - tip(d[0]) >= h['depth'] / 2 + HOLE_OVERLAP - 1e-6]
            return min(fits, key=lambda d: abs(d[1] - h['dia']))[0] if fits else None

        whole = lambda h: [d for d in self.drills
                           if h['dia'] - DRILL_UNDER - 1e-6 <= d[1] <= h['dia'] + DRILL_OVER
                           and d[2] >= h['depth'] + 0.5]
        if not self.top:
            # the other half of the holes the top setup drills to their middle
            for h in self.a['holes']:
                if h['side'] != 'top' or h['thread'] or self.taps.get('%g' % h['dia']) or whole(h) \
                        or h['dia'] > ENDMILL_D + 0.1 \
                        or _small_choice(self.plan, _small_fits(h['dia'] / 2 - 0.05, h['depth']))[0]:
                    continue
                d = half_drill(h)
                if d:
                    self.drilled.append((h, d))
                    self.half.add(id(h))
        halves = []
        for h in holes:
            t = h['thread'] or self.taps.get('%g' % h['dia'])
            if t:
                if t not in THREADS:
                    warnings.append('unknown thread %r on %.2f mm hole; skipped' % (t, h['dia']))
                    continue
                self.tapped.append((h, t))
                continue
            match = whole(h)
            if match:
                best = min(match, key=lambda d: abs(d[1] - h['dia']))  # the closest in diameter
                self.drilled.append((h, best[0]))
            elif h['dia'] > ENDMILL_D + 0.1:
                self.bored.append((h, (ENDMILL, 'rough'), (ENDMILL, 'finish')))
            else:
                em, d = _small_choice(self.plan, _small_fits(h['dia'] / 2 - 0.05, h['depth']))
                if em:
                    self.bored.append((h, (em, None), None))
                elif half_drill(h):
                    self.drilled.append((h, half_drill(h)))
                    self.half.add(id(h))
                    halves.append(h)
                else:
                    warnings.append('no tool for %.2f mm hole at (%g, %g); skipped'
                                    % (h['dia'], h['x'], h['y']))
        if halves and not b.dry:
            warnings.append('%d through hole%s deeper than the drill reaches: each setup drills '
                            'to %g mm past the middle, so the two halves meet as well as the '
                            'flipped part is aligned; at x, y = %s mm'
                            % (len(halves), ' is' if len(halves) == 1 else 's are', HOLE_OVERLAP,
                               ', '.join('(%g, %g)' % (h['x'], h['y']) for h in halves)))
        # taps with no matching drill (M4) are drilled, then bored to the modelled
        # diameter, as threads.toml says
        self.tap_bored = [(h, t) for h, t in self.tapped if THREADS[t][1] is None]
        # the holes the 3.175 mm end mill bores or pockets, which T1 pre-drills
        self.by_endmill = lambda h: (
            any(h is x for x, rough, _ in self.bored if rough[0] == ENDMILL)
            or any(h is x for x, _ in self.tap_bored))
        self.blind_cone = lambda: (b.tools.tip_length(DRILL_3175) * ENTRY_CONE_D / DRILL_D)
        sunk = [h for h in holes
                if not h['through'] and self.by_endmill(h) and self.hole_below(h) is None]
        if sunk and not b.dry:
            one = len(sunk) == 1
            warnings.append(
                'the %d blind hole%s the 3.175 mm end mill bores or pockets %s a cone-shaped '
                "dimple %g mm across and %.2f mm deep in %s, where T1's point goes below the "
                'floor so that the end mill plunges to the floor down a hole at least half its '
                'width; at x, y = %s mm'
                % (len(sunk), '' if one else 's', 'leaves' if one else 'leave', ENTRY_CONE_D,
                   self.blind_cone(), 'its floor' if one else 'their floors',
                   ', '.join('(%g, %g)' % (h['x'], h['y']) for h in sunk)))
            thin = [h['depth'] for h in sunk if thickness - h['depth'] < self.blind_cone() + 0.2]
            if thin:
                warnings.append("a blind hole's dimple comes within 0.2 mm of the part's other "
                                'face, or through it, under a hole %g mm deep' % max(thin))
        # T1 drills at most its flute length less 0.5 mm into the material it starts in, point and all; deeper holes go down in stages with the cut that uses them (_stage_plan).
        # Its point, which goes below the depth it drills at full width, counts: without it, the portaPLUTO midplate's window entry hole went 7.64 mm into the copper with a 7.4 mm flute
        self.reach = next(d[2] for d in self.drills if d[0] == DRILL_3175) - 0.5 - (
            b.tools.tip_length(DRILL_3175) if not b.dry else 0.0)

    def _entries(self):
        """The entry holes, the tab band's heights and the staged cuts."""
        a, b, setup, plan = self.a, self.b, self.setup, self.plan
        top, side, floors = self.top, self.side, self.floors
        warnings, m, tab = self.warnings, self.m, self.tab
        self.lay = plan['layout']
        self.band_top, self.band_bot = tab['z'] + tab['band'] / 2, tab['z'] - tab['band'] / 2
        # the cuts around the tabs take their heights from the modelled tabs' faces
        tab_faces = plan.get('tab_faces') or {}
        self.tab_top, self.tab_bottom = tab_faces.get('top'), tab_faces.get('bottom')
        self.chain_bot = self.band_bot - tab['overlap']
        stock_z = self.thickness + plan['margin_top'] + plan['margin_bottom']
        self.points = lambda pts: _sel_faces('holePoints', pts)
        entry_ops = {'holeMode': "'selection-points'", 'topHeight_mode': "'from stock top'",
                     'topHeight_offset': '0mm'}
        # T1 drills the main entry first, through the stock or in stages with the
        # outline, and every other hole once the end mill has cleared the stock above
        # it (later_drills; conventions.md, "Entry holes"); stock of the part's own
        # size has no outline cut, so no entry hole to drill
        self.outline_depth = {  # from the stock top
            True: plan['margin_top'] + a['ztop'] - self.band_top,
            False: plan['margin_bottom'] + self.band_bot - a['zbot']}
        self.entry_seq, through = _stage_plan(0, stock_z, self.outline_depth[True], self.reach)
        if not plan['outline']:
            self.entry_seq = []
        elif not top:
            if through:
                self.entry_seq = [('mill', 0, self.outline_depth[False])]
            else:
                depth = self.outline_depth[False]
                self.entry_seq, ok = _stage_plan(0, depth, depth, self.reach)
                if not ok:
                    warnings.append('the entry hole cannot be drilled to the outline depth')
        elif not through and plan['sides'] == 1:
            warnings.append('the entry hole cannot be drilled through the stock')
        self.staged_entry = sum(k == 'mill' for k, _, _ in self.entry_seq) > 1
        def entry_drill(s, e):
            params = dict(DRILL, **entry_ops, drillTipThroughBottom='true')
            params.update(self.top_at(s - m))
            if top and e >= stock_z - 1e-6:
                params.update(bottomHeight_mode="'from stock bottom'", bottomHeight_offset='0mm',
                              breakThroughDepth='0.5mm')
            else:
                params.update(bottomHeight_mode="'from stock top'",
                              bottomHeight_offset='%.4fmm' % -e, breakThroughDepth='0mm')
                face = self.tab_top if top else self.tab_bottom
                if abs(e - self.outline_depth[top]) < 1e-6 and face is not None:  # to the tab band
                    params.update(self.at('bottom', face))
            name = ('Entry hole %g to %g mm' % (round(s, 2), round(e, 2)) if self.staged_entry
                    else 'Entry hole')
            return b.op(setup, 'drill', DRILL_3175, name, params,
                        self.points([self.lay['entry']] if self.lay else []))
        self.entry_drill = entry_drill
        if plan.get('rough') == '6' and plan['outline']:
            # the 6 mm end mill ramps into the outline cut along it and into the
            # face by a helix: no entry hole (outline_6mm)
            self.entry_seq = [k for k in self.entry_seq if k[0] != 'drill']
        if self.entry_seq and self.entry_seq[0][0] == 'drill':
            self.ops['main'].append(self.entry_drill(*self.entry_seq[0][1:]))
            if plan['face'] and m > self.entry_seq[0][2] + 1e-6:
                warnings.append('the facing (%.1f mm) is deeper than the first stage of the '
                                'entry hole' % m)
            self.entry_seq = self.entry_seq[1:]
        self.side_entries = {}
        if self.lay:
            self.side_entries = {k: e for k, e in self.lay['pocket_entries'].items()
                                 if e['side'] == side}
        else:  # dry run: the entries are not sketched yet
            self.side_entries = {f['face'].tempId: {'point': None, 'depth': f['depth'],
                                                    'drill': not f['side_open']}
                                 for f in floors if f['role'] == 'pocket' and not f.get('joined')}
        # Pocket entries and pockets go down together in bands of the drill's
        # reach from the face: the entries are drilled as deep as the drill
        # reaches, the pockets cut down to there, and so on to the floors. A part
        # with no pocket deeper than the reach has one band.
        holes_in = []  # (entry point, floor depth), one per drilled hole
        for e in self.side_entries.values():
            if e['drill'] and (e['point'] is None or all(e['point'] is not q for q, _ in holes_in)):
                holes_in.append((e['point'], e['depth']))
        # entries at a hole in the floor (see _hole_entry): how far below the floor
        # T1's point goes there, None to take the tip through
        below_at = {id(e['point']): e['below'] for e in self.side_entries.values()
                    if e['drill'] and e.get('hole') is not None}
        # each entry hole's drill point goes below the pocket floor only until its
        # cone is half the end mill wide at the floor, as the end mill needs to
        # enter there (rule TH4); the rest of the cone is a dimple in the floor
        cone = b.tools.tip_length(DRILL_3175) * ENTRY_CONE_D / DRILL_D
        dimples = [(q, d) for q, d in holes_in if q is not None and id(q) not in below_at]
        if dimples:
            where = ', '.join('(%.2f, %.2f)' % (mm(q.geometry.x), mm(q.geometry.y))
                              for q, _ in dimples)
            one = len(dimples) == 1
            warnings.append('the %d pocket entry hole%s on the %s leave%s a cone-shaped dimple '
                            '%g mm across and %.2f mm deep in the pocket floor, so that the end '
                            'mill enters a hole at least half its width; at x, y = %s mm'
                            % (len(dimples), '' if one else 's', side, 's' if one else '',
                               ENTRY_CONE_D, cone, where))
            thin = [d for _, d in dimples if self.thickness - d < cone + 0.2]
            if thin:
                warnings.append('a pocket entry hole\'s dimple comes within 0.2 mm of the part\'s '
                                'other face, or through it, under a floor %g mm deep'
                                % max(thin))
        self.pocket_bands = []  # (top, bottom or None for the floors, [(point, drill bottom)])
        # a stage above the floor takes the drill's whole point below the depth it drills to, so it stops where the point ends no deeper than the dimple does
        tip = cone * DRILL_D / ENTRY_CONE_D
        stage = lambda p, d: d if below_at.get(id(p), cone) is None else d + below_at.get(id(p), cone) - tip
        t = -self.allow
        while True:
            bot = t + self.reach
            last = not any(d > bot + 1e-6 for _, d in holes_in)
            self.pocket_bands.append((t, None if last else bot,
                                      [(p, d if d <= bot + 1e-6 else min(bot, stage(p, d)))
                                       for p, d in holes_in if d > t + 1e-6]))
            if last:
                break
            t = bot
        self.staged_pockets = len(self.pocket_bands) > 1
        floor_at = {round(f['depth'], 3): f['face'] for f in floors if f['role'] == 'pocket'}
        def entry_drills(band):
            t, bot, holes = band
            by_depth = {}
            for p, d in holes:
                below = below_at.get(id(p), cone) if bot is None or d <= bot + 1e-6 else cone
                by_depth.setdefault((round(d, 3), below), []).append(p)
            out = []
            for (depth, below), pts in sorted(by_depth.items(), key=lambda kv: (
                    kv[0][0], -1 if kv[0][1] is None else kv[0][1])):
                # at a floor, the point goes only `cone` below it (see above), or at a
                # hole in the floor as far as the hole lets it; a stage of the drill's
                # reach above the floor takes the tip through
                params = dict(DRILL, holeMode="'selection-points'", breakThroughDepth='0mm',
                              drillTipThroughBottom='true', **self.top_at(t))
                floor = floor_at.get(depth)
                if floor is not None and below is None:
                    params.update(self.at('bottom', floor))
                elif floor is not None:
                    params.update(self.at('bottom', floor, -round(below, 3)),
                                  drillTipThroughBottom='false')
                else:
                    params.update(_bottom_below_part_top(depth, m))
                name = ('Pocket entry holes %g to %g mm' % (round(max(t, 0), 2), depth)
                        if self.staged_pockets else 'Pocket entry holes %g mm' % depth)
                out.append(b.op(setup, 'drill', self.drill_for(depth - t), name, params,
                                self.points(pts)))
            return out
        self.entry_drills = entry_drills
        # bores deeper than the drill reaches are pre-drilled in stages with their
        # rough bore, at the bore; the others are pre-drilled with the entries
        self.end_bored = [h for h, rough, _ in self.bored if rough[0] == ENDMILL]
        self.small_bored = [h for h, rough, _ in self.bored if rough[0] != ENDMILL]
        self.deep_bore = lambda h: h['depth'] > self.reach + 1e-6

    def _plan_cuts(self):
        """The pockets and windows to cut, and the end cut and rough face, which come first."""
        b, setup, ops, warnings, floors = self.b, self.setup, self.ops, self.warnings, self.floors
        top, lay, allow = self.top, self.lay, self.allow
        # holes whose rough bore would need more passes than the lab's are pocketed
        pocketed = lambda h: (h['dia'] - ENDMILL_D) / 2 > BORE_MAX_RADIAL + 1e-6
        self.floor_pre = []  # (hole, drill) pre-drilled after the rough pockets
        self.pockets = sorted([f for f in floors if f['role'] == 'pocket'],
                              key=lambda f: f['depth'])
        self.narrow = [f for f in self.pockets if lay and f['face'].tempId in lay['narrow']
                       and f['face'].tempId not in lay['shelves']]
        # a window deeper than T1 reaches, in a part with a bottom setup, is
        # milled from the top only as deep as T1 drills its entry hole there, and
        # from the bottom the rest, 0.5 mm into the top's cut, so that no stage
        # drills on down from a milled floor at the top
        split = self.split_windows()
        if self.plan.get('snip') and self.a['windows']:
            # snip-off tabs: the bottom setup holds the part by itself, so every
            # window is split, by the 3.175 mm end mill's reach: from the top as
            # deep as its flute reaches from the stock's top (0.5 mm short of
            # it), even below a shelf, and from the bottom the rest; T1 drills
            # each stage's entry (later_drills). On the portaPLUTO midplate,
            # cut whole from the top, it went 12.8 mm deep with a 12 mm flute
            reach = END_ENDMILLS[0][2] - 0.5 - self.plan['margin_top']
            self.windows = list(self.a['windows'])
            self.window_depth = (reach if top
                                 else self.thickness - reach + WINDOW_OVERLAP)
        elif split:
            self.windows = list(self.a['windows'])
            self.window_depth = (self.reach if top
                                 else self.thickness - self.reach + WINDOW_OVERLAP)
        else:
            self.windows = [w for w in self.a['windows']] if top else []
            self.window_depth = self.thickness + 0.5
        self.entry = [lay['entry']] if lay else []
        if self.plan.get('ends') and top:
            ops['main'].extend(self.end_cut('rough', 'true', ''))
        if self.facing:
            ops['main'].append(self.face_op('rough', 'true', '', allow))
        # floors the small end mills cut through slots (see below)
        self.slot_floors = {g['face'].tempId for sl in (lay['slots'] if lay else [])
                            if sl['side'] == self.side for g in [sl['floor']] + sl['fed']}
        self.passes = (('rough', 'true', ''), ('finish', 'false', ' (finish)'))
        def end_bores(which, multi, suffix):
            # the shallowest first, each rough cut just after its hole's pre-drill
            # when the hole opens in a floor: a hole under another one starts at that
            # one's floor, so that one is cut, and its floor made, before the drill
            # rapids down to it
            for hs in sorted(_group(self.end_bored),
                             key=lambda hs: self.depth_of(hs[0]['z1'] if top else hs[0]['z0'])):
                h = hs[0]
                if which == 'rough':
                    ops['main'] += self.pre_drills([(x, d) for x, d in self.floor_pre
                                                    if any(x is y for y in hs)], ' in floors')
                radial = max(0.1, (h['dia'] - ENDMILL_D) / 2)
                if pocketed(h):
                    cuts = self.hole_pocket(hs, multi, suffix, which)
                    if cuts is not None or b.dry:
                        ops['main'].extend(cuts or [])
                        continue
                # the finishing bore is a single pass at the wall; in a blind hole the
                # rough bore stops the floor allowance above the floor for it to take
                # off; a bore has no axial stock to leave
                params = dict(BORE, stepover='0.3mm',
                              numberOfStepovers=str(max(1, math.ceil(radial / 0.3))),
                              doMultiplePasses=multi)
                bottom = -0.5 if h['through'] else (
                    POCKET_FLOOR_ALLOWANCE if which == 'rough' else 0.0)
                self.staged_bore(hs, which, (ENDMILL, which), params,
                                 bottom, 'Bore %.2f%s' % (h['dia'], suffix))
        self.end_bores = end_bores
        pocket_floors = {f['face'].tempId for f in self.pockets}
        def in_floor(h):
            rim = _hole_ends(h, top)[0]
            return rim is not None and rim.face.tempId in pocket_floors
        def drill_ops(floor):
            """The drills (plain holes, then tap drills), grouped by tool, of the
        holes that open in a pocket floor (floor true) or of the others. Those in
        a floor are drilled before the finishing pockets, so that the finishing
        pass cleans up the burrs the drill leaves on the floor."""
            out = []
            by_drill = {}
            for h, desc in [(h, d) for h, d in self.drilled if in_floor(h) == floor]:
                by_drill.setdefault(desc, []).append(h)
            for h, t in [(h, t) for h, t in self.tapped if in_floor(h) == floor]:
                if THREADS[t][1]:
                    by_drill.setdefault(THREADS[t][1], []).append(h)
            for desc, hs in by_drill.items():
                kind = lambda h: 'half' if id(h) in self.half else h['through']
                for through in (True, False, 'half'):
                    sub = [h for h in hs if kind(h) == through]
                    if through == 'half':
                        # one operation per depth: each stops at full width HOLE_OVERLAP past its hole's middle
                        subs = {}
                        for h in sub:
                            mid = self.depth_of((h['z0'] + h['z1']) / 2)
                            subs.setdefault(round(mid + HOLE_OVERLAP, 3), []).append(h)
                        subs = sorted(subs.items())
                    else:
                        subs = [(None, sub)] if sub else []
                    for depth, sub in subs:
                        params = dict(DRILL, **_drill_ends(through is True), **self.from_hole_top(sub))
                        if floor:
                            # the floor still carries the rough pocket's allowance
                            params['topHeight_offset'] = '%gmm' % POCKET_FLOOR_ALLOWANCE
                        if through is False:
                            # full diameter to the bottom: the drill's point goes below it
                            params['drillTipThroughBottom'] = 'true'
                            self.blind_tip_warning(desc, sub)
                        if through == 'half':
                            params.update(_bottom_below_part_top(depth, self.m),
                                          drillTipThroughBottom='true')
                        op = b.op(
                            setup, 'drill', desc,
                            'Drill ' + desc.split('*')[0] + {True: '', False: ' (blind)',
                                                             'half': ' (half)'}[through],
                            params, _sel_faces('holeFaces', [h['face'] for h in sub]))
                        if op is not None and not floor:
                            op.on_face = True  # see _side_ops
                            op.holes = sub
                        out.append(op)
            return out
        self.drill_ops = drill_ops
        # closed pockets with no room for the 3.175's entry hole: a small end mill
        # pockets each, entering down a hole drilled as wide as itself
        # (conventions.md, Operation order, steps 4 and 5)
        small = {}  # end mill: [(floor, entry point)]
        self.small_tool = {}  # floor's tempId: (end mill, diameter)
        for f in self.pockets:
            sp = (lay or {}).get('small_pockets', {}).get(f['face'].tempId)
            if sp is None or sp['side'] != self.side:
                continue
            em, d = _small_choice(self.plan, sp['tools'])
            small.setdefault((em, d), []).append((f, sp['point']))
            self.small_tool[f['face'].tempId] = (em, d)
        used_drills = {desc for _, desc in self.drilled}
        def small_entry_drill(d, depth):
            """The drill for a small end mill's entry hole: one the part drills its
        holes with already, if one is up to 0.1 mm narrower than the end mill,
        else the library drill closest to the end mill's width, not wider."""
            fits = [x for x in self.drills
                    if d - 0.1 - 1e-6 <= x[1] <= d + 1e-6 and x[2] >= depth + 0.5]
            return min(fits, key=lambda x: (x[0] not in used_drills, d - x[1])) if fits else None
        def small_pockets(which):
            """The entry holes (which 'rough') or the pockets ('finish')."""
            out = []
            for (em, d), group in sorted(small.items(), key=lambda kv: -kv[0][1]):
                faces = [f['face'] for f, _ in group]
                pts = [p for _, p in group]
                if which == 'rough':
                    by_drill = {}
                    for f, p in group:
                        dr = small_entry_drill(d, f['depth'])
                        if dr is None:
                            warnings.append('no drill as wide as the %g mm end mill reaches the '
                                            'pocket floor at z=%g mm, so its entry hole is not '
                                            'drilled' % (d, f['z']))
                            continue
                        by_drill.setdefault((dr[0], dr[1], f['face'].tempId), (f, []))[1].append(p)
                    for (dr, dd, _), (f, ps) in by_drill.items():
                        cone = b.tools.tip_length(dr) * d / 2 / dd
                        params = dict(DRILL, holeMode="'selection-points'", breakThroughDepth='0mm',
                                      drillTipThroughBottom='false', **self.top_at(-allow))
                        params.update(self.at('bottom', f['face'], -round(cone, 3)))
                        out.append(b.op(setup, 'drill', dr, 'Small pocket entry holes %g' % dd,
                                        params, self.points(ps)))
                    if not b.dry:
                        where = ', '.join('(%.2f, %.2f)' % (mm(p.geometry.x), mm(p.geometry.y))
                                          for p in pts)
                        warnings.append('the %g mm end mill pockets %d pocket%s too narrow for '
                                        "the 3.175 mm end mill's entry hole, entering down holes "
                                        'drilled as wide as itself, which leave a dimple %g mm '
                                        'across in the floor; at x, y = %s mm'
                                        % (d, len(group), '' if len(group) == 1 else 's', d / 2,
                                           where))
                    continue
                params = dict(POCKET, doMultipleDepths='true', bottomHeight_mode="'from contour'",
                              **self.top_at(-allow))
                out.append(b.op(setup, 'pocket2d', em, 'Small pockets %g' % d, params,
                                _both(_sel_pocket(faces), _sel_faces('predrillPositions', pts))))
            return out
        self.small_pockets = small_pockets

    def _passes(self):
        """The rough and finishing passes: the outline, pockets, windows and bores,
        and the drills between them."""
        a, b, setup, ops, warnings = self.a, self.b, self.setup, self.ops, self.warnings
        plan, top, lay, m = self.plan, self.top, self.lay, self.m
        for which, multi, suffix in self.passes:
            tk = (ENDMILL, which)
            # outline: the top setup cuts down to the tab band, the bottom setup up to it
            bands = self.entry_seq if which == 'rough' else [('mill', 0, self.outline_depth[top])]
            # the 6 mm end mill finishes within its one operation (end_cut)
            if plan.get('ends') and top and which == 'finish' and plan['end_tool'] == ENDMILL:
                ops['main'].extend(self.end_cut(which, multi, suffix))
            if plan['outline'] and plan.get('rough') == '6' and which == 'rough':
                op = self.outline_6mm()
                if op is not None:
                    ops['main'].append(op)
                bands = []
            for kind, s, e in bands if plan['outline'] else []:
                if kind == 'drill':
                    ops['main'].append(self.entry_drill(s, e))
                    continue
                params = dict(CONTOUR, doMultipleDepths=multi, bottomHeight_mode="'from stock top'",
                              bottomHeight_offset='%.4fmm' % -e, **self.top_at(s - m))
                name = ('Outline %g to %g mm' % (round(s, 2), round(e, 2))
                        if self.staged_entry and which == 'rough' else 'Outline' + suffix)
                set_lo = None
                if abs(e - self.outline_depth[top]) < 1e-6:  # down to the tab band: the tabs' face
                    lo, set_lo = _at_tab('bottom', self.tab_top if top else self.tab_bottom)
                    params.update(lo)
                ops['main'].append(b.op(setup, 'contour2d', tk, name, params, _both(
                    _sel_silhouette(), _sel_faces('entryPositions', self.entry), set_lo)))
            if which == 'rough':
                ops['main'] += self.later_drills()
            if which == 'finish':
                self._slot_ops()
                ops['main'] += self.drill_ops(True)
                ops['main'] += self.small_pockets('finish')
            # the 6 mm end mill's floors get no rough pass here (_level_ops)
            pockets = [f for f in self.pockets if not (which == 'rough' and self.by_6mm(f))]
            if which == 'finish':
                done = self.open_finish(multi, suffix)
                pockets = [f for f in pockets if f['face'].tempId not in done]
            if pockets:
                shelves = lay['shelves'] if lay else {}
                # what a pocket op selects: the plain floors, and one chain per shelf
                # region, though several shelves share it; each with its depth and entry
                units = []  # (floor face or None, chain or None, depth, [entry points], side-open)
                # the tops of bosses standing in a deeper pocket's floor: not
                # pocketed inside their own outline, which leaves copper in each
                # of their rounded corners tighter than the end mill, full
                # height above the top (the portaPLUTO midplate), but by the
                # deeper pocket inside its outer loop down to the top, before
                # that pocket mills round the boss
                floor_ids = {f['face'].tempId for f in self.pockets}
                bosses = []  # (boss top floor, the floor it stands on, entry points)
                for f in pockets:
                    g = None if f in self.narrow or f.get('joined') or f['side_open'] \
                        else _boss_base(f['face'], floor_ids)
                    if g is not None:
                        e = self.side_entries.get(f['face'].tempId)
                        bosses.append((f, g, [e['point']] if e and e['point'] else []))
                boss_ids = {f['face'].tempId for f, _, _ in bosses}
                for f in pockets:
                    if f['face'].tempId in boss_ids:
                        continue
                    if f in self.narrow or f.get('joined'):
                        continue  # a joined floor: the open floor's passes cut it
                    e = self.side_entries.get(f['face'].tempId)
                    c = shelves.get(f['face'].tempId)
                    if c is None and f['face'].tempId in self.slot_floors:
                        continue  # too narrow for the 3.175: a small end mill cuts it, by its slot
                    if c is None:
                        # a floor open to the side that no pass cuts is pocketed as
                        # a closed one (see _make_layout)
                        is_open = f['side_open'] and not (
                            lay and f['face'].tempId in lay.get('closed_open', ()))
                        units.append((f['face'], None, f['depth'],
                                      [e['point']] if e and e['point'] else [], is_open))
                        if f['side_open'] and not is_open and lay and \
                                lay['open_passes'].get(f['face'].tempId):
                            # its passes along the walls too (see _make_layout)
                            units.append((f['face'], None, f['depth'], [], True))
                    elif all(c is not u[1] for u in units):
                        ents = self.side_entries
                        units.append((None, c, f['depth'],
                                      [ents[k]['point'] for k in c['keys']
                                       if k in ents and ents[k]['point']], False))
                has_entries = any(f['face'].tempId in self.side_entries for f in self.pockets
                                  if f not in self.narrow)
                if has_entries and lay:
                    # a closed pocket with no room anywhere for the end mill's entry
                    # hole: a predrill pocket refuses it, and it could not cut it anyway
                    for u in [u for u in units if not u[4] and not u[3]]:
                        units.remove(u)
                        if which == 'rough' and (u[0] is None
                                                 or u[0].tempId not in self.small_tool):
                            warnings.append('the pocket at z=%g mm has no room for the %g mm '
                                            "end mill's entry hole, nor for a small end mill's "
                                            'entry hole and pocket (the %g mm end mill needs %g '
                                            'mm of room round its entry), so no pocket cuts it; '
                                            "the small end mills' corner passes cut what they "
                                            'reach'
                                            % (mm(u[0].pointOnFace.z) if u[0] is not None else
                                               u[1]['z'], ENDMILL_D, SMALL_ENDMILLS[-1][1],
                                               SMALL_ENDMILLS[-1][1] / 2 + 5 * POCKET_TOL))
                has_open = any(u[4] for u in units) and not all(u[4] for u in units)
                bands = self.pocket_bands if which == 'rough' else [(-self.allow, None, [])]
                for k, band in enumerate(bands):
                    t, bot, _ = band
                    if k:
                        ops['main'] += self.entry_drills(band)
                    inside = [u for u in units if u[2] > t + 1e-6]
                    # the pockets this band reaches the floor of, then the deeper ones;
                    # the closed ones, entered at their holes, then those open to the side,
                    # which the end mill enters from the cut beside the opening
                    for floor, side_open in ((True, False), (True, True),
                                             (False, False), (False, True)):
                        us = [u for u in inside if (bot is None or u[2] <= bot + 1e-6) == floor
                              and u[4] == side_open]
                        if which == 'rough' and floor:
                            # a floor no deeper than the rough pass leaves on it: the
                            # rough pass would mill air
                            us = [u for u in us if u[2] > POCKET_FLOOR_ALLOWANCE + 1e-6]
                        if not us:
                            continue
                        params = dict(POCKET, doMultipleDepths=multi,
                                      rampType="'predrill'" if has_entries else "'plunge'",
                                      **self.top_at(t))
                        if floor:
                            params['bottomHeight_mode'] = "'from contour'"
                            if which == 'rough':
                                # the finishing pocket takes the last of the floor
                                params.update(useStockToLeave='true', simpleStockToLeave='false',
                                              stockToLeave='0mm',
                                              verticalStockToLeave='%gmm' % POCKET_FLOOR_ALLOWANCE)
                        else:
                            params.update(_bottom_below_part_top(bot, m))
                        name = ('Open pockets' if side_open and has_open else 'Pockets') + suffix
                        if self.staged_pockets and which == 'rough':
                            name += (' %g mm to the floors' % round(max(t, 0), 2) if floor
                                     else ' %g to %g mm' % (round(max(t, 0), 2), round(bot, 2)))
                        if floor and not side_open:
                            # one pass per floor and height, however many bosses of that height stand on the floor
                            tops = {}
                            for bf, g, ents in bosses:
                                in_band = bf['depth'] > t + 1e-6 and (
                                    bot is None or bf['depth'] <= bot + 1e-6)
                                if in_band:
                                    pts = tops.setdefault((g.tempId, round(bf['depth'], 3)),
                                                          (bf, g, []))[2]
                                    pts += [p for p in ents if all(p is not q for q in pts)]
                            for bf, g, ents in tops.values():
                                bp = dict(params, **self.at('bottom', bf['face']))
                                ops['main'].append(b.op(
                                    setup, 'pocket2d', tk,
                                    'Pockets to %g mm' % round(bf['depth'], 3) + suffix, bp,
                                    _both(_sel_outer_loop(g), _sel_faces('predrillPositions', ents))))
                        if side_open:
                            # Fusion picks where a pocket enters an open pocket, and it
                            # plunges with the tool's edge in uncut stock: contour passes
                            # along the walls instead, on the tool-centre paths sketched
                            # for them (see _make_layout), one operation per floor depth
                            by_depth = {}
                            for u in us:
                                by_depth.setdefault(round(u[2], 3), []).append(u)
                            for dep, grp in sorted(by_depth.items()):
                                if which == 'rough' and floor and \
                                        dep <= POCKET_FLOOR_ALLOWANCE + 1e-6:
                                    continue  # above the floor's allowance it would mill air
                                paths = [pth for u in grp
                                         for pth in (lay['open_passes'].get(u[0].tempId, [])
                                                     if lay else [])]
                                if not paths and lay:
                                    continue
                                cparams = dict(CONTOUR, doMultipleDepths=multi,
                                               compensationType="'off'", **self.top_at(t))
                                cparams.update({k: v for k, v in params.items() if k.startswith((
                                    'useStockToLeave', 'simpleStockToLeave', 'stockToLeave',
                                    'verticalStockToLeave'))})
                                if floor:
                                    cparams.update(self.at('bottom', grp[0][0]))
                                else:
                                    cparams.update({k: v for k, v in params.items()
                                                    if k.startswith('bottomHeight')})
                                nm = name if len(by_depth) == 1 else name + ' %g mm' % dep
                                q_ = b.op(setup, 'contour2d', tk, nm, cparams, _sel_paths(paths))
                                if isinstance(q_, _Pending):
                                    q_.open_floors = [u[0] for u in grp if u[0] is not None]
                                ops['main'].append(q_)
                            continue
                        # a region inside a shallower one is roughed from that one's rough
                        # floor, and its finishing pass leaves the deeper regions inside it
                        # out, with stock contours (conventions.md, "Entry holes")
                        groups = [(None, us, [])]  # (enclosing unit, units, units left out)
                        if which == 'rough' and floor:
                            groups = []
                            for u in us:
                                # the shelf region it lies in, or the depth (mm) the 6 mm end mill has cleared above it
                                w = _enclosing(u, inside, t, bot) or self.cleared_above(u, t)
                                g = next((g for g in groups if g[0] is w or g[0] == w), None)
                                if g is None:
                                    groups.append((w, [u], []))
                                else:
                                    g[1].append(u)
                            groups.sort(key=lambda g: -1 if g[0] is None else
                                        g[0] if isinstance(g[0], float) else g[0][2])
                        elif floor:
                            held = [(u, [w for w in inside if _enclosing(w, inside, t, bot) is u])
                                    for u in us if u[1] is not None]
                            held = [(u, ws) for u, ws in held if ws]
                            rest = [u for u in us if all(u is not h for h, _ in held)]
                            groups = [(u, [u], ws) for u, ws in sorted(held, key=lambda h: h[0][2])]
                            if rest:
                                groups.append((None, rest, []))
                        for parent, gu, out in groups:
                            gp, nm, sel = params, name, None
                            if out:
                                gp = dict(params, useStockContours='true')
                                nm = name + ' at %g mm' % round(parent[2], 2)
                                sel = _sel_stock_contours([parent[1]], [w[1] for w in out if w[1]],
                                                          [w[0] for w in out if not w[1]], top)
                            elif isinstance(parent, float):
                                gp = dict(params, **_top_below_part_top(
                                    parent - POCKET_FLOOR_ALLOWANCE, m))
                                nm = name + ' from %g mm' % round(parent, 2)
                            elif parent is not None:
                                gp = dict(params, **self.at('top', parent[1]['face'],
                                                            POCKET_FLOOR_ALLOWANCE))
                                nm = name + ' from %g mm' % round(parent[2], 2)
                            pts = []
                            for u in gu:
                                for p in u[3]:
                                    if all(p is not q for q in pts):
                                        pts.append(p)
                            ops['main'].append(b.op(setup, 'pocket2d', tk, nm, gp, _both(
                                _sel_pocket_regions([u[0] for u in gu if u[0] is not None],
                                                    [u[1] for u in gu if u[1] is not None], top,
                                                    lay.get('closed_open', ()) if lay else ()),
                                _sel_faces('predrillPositions', pts), sel)))
            if which == 'rough':
                ops['main'] += self.pre_drills(
                    [(h, d) for h, d in self.floor_pre if all(h is not x for x in self.end_bored)],
                    ' in floors')
                self.end_bores(which, multi, suffix)
            # tap holes bored to size: one light pass, plus a finishing pass in blind holes
            for hs in _group([h for h, _ in self.tap_bored]):
                h = hs[0]
                t = [t for x, t in self.tap_bored if x is h][0]
                bore = THREAD_RECIPES[t]['bore']
                if which == 'finish' and (h['through'] or not bore.get('blind_finish_pass')):
                    continue
                self.staged_bore(hs, which, (bore['end_mill'], which),
                                 dict(BORE, stepover='%gmm' % bore['stepover'],
                                 numberOfStepovers=str(bore['passes']), doMultiplePasses=multi),
                                 bore['through_bottom_offset'] if h['through'] else 0.0,
                                 'Bore %s %.3f%s' % (t, h['dia'], suffix))
            # pockets too narrow for a pocket toolpath to enter: a contour along the
            # wall, entering through the pocket's entry hole
            for f in self.narrow:
                params = dict(CONTOUR, doMultipleDepths=multi)
                params.update(self.top_at(0))
                params.update(self.at('bottom', f['face']))
                e = self.side_entries.get(f['face'].tempId)
                ops['main'].append(b.op(
                    setup, 'contour2d', tk, 'Narrow pocket' + suffix, params, _both(
                        _sel_floor_outlines([f['face']]),
                        _sel_faces('entryPositions', [e['point']] if e and e['point'] else []))))
            if which == 'rough':
                ops['main'] += self.small_pockets('rough')
            if self.windows:
                stage_drills = set()  # each stage's entry holes, drilled once for all windows
                for w in self.windows:
                    if which == 'rough' and self.window_by_6mm(w):
                        continue  # the 6 mm end mill's, and its rest pass's (_level_ops)
                    e = self.window_entry(w)
                    # from the floor of the pocket it opens in, which that pocket's cut has cleared it down to
                    start = self.top_at(w['under'][self.side])
                    stages = getattr(self, 'window_stages', [])
                    if which == 'rough' and (e is None or e['pocket']) and stages and \
                            (w['under'][self.side] < 1e-6 or (self.plan.get('snip') and top)):
                        # deeper than the drill reaches: pocket down to each stage's
                        # depth, then drill on from that floor (later_drills drilled
                        # the first stage)
                        for kind, s, d in stages:
                            if kind == 'drill':
                                if (s, d) not in stage_drills:
                                    stage_drills.add((s, d))
                                    ops['main'].append(self.window_drill(s, d))
                                continue
                            params = dict(POCKET, doMultipleDepths=multi)
                            params.update(start if s < 1e-6 else self.top_at(s))
                            params.update(self.through_part('bottom')
                                          if d >= self.thickness + 0.5 - 1e-6
                                          else _bottom_below_part_top(d, m))
                            ops['main'].append(b.op(
                                setup, 'pocket2d', tk, 'Window %g to %g mm%s'
                                % (round(s, 2), round(d, 2), suffix), params, _both(
                                    self.window_sel(w),
                                    _sel_faces('predrillPositions', [e['point']] if e else []))))
                    elif which == 'rough' and (e is None or e['pocket']):
                        # a pocket from the through hole at the window's centre; the
                        # finishing pass, with the middle cleared, a contour
                        params = dict(POCKET, doMultipleDepths=multi)
                        params.update(start)
                        params.update(self.through_part('bottom'))
                        ops['main'].append(b.op(
                            setup, 'pocket2d', tk, 'Window' + suffix, params, _both(
                                self.window_sel(w),
                                _sel_faces('predrillPositions', [e['point']] if e else []))))
                    else:
                        params = dict(CONTOUR, doMultipleDepths=multi)
                        params.update(start)
                        params.update(self.through_part('bottom'))
                        ops['main'].append(b.op(
                            setup, 'contour2d', tk, 'Window' + suffix, params, _both(
                                self.window_sel(w, 'contours'),
                                _sel_faces('entryPositions', [e['point']]) if e else None)))
            # top setup: the outline between the tabs, down through the tab band
            # (with the 6 mm end mill, its contour leaves Fusion's tabs instead)
            if top and plan['outline'] and plan.get('rough') != '6':
                params = dict(CONTOUR, doMultipleDepths=multi)
                params.update(_top_below_part_top(a['ztop'] - self.band_top, m))
                params.update(_bottom_below_part_top(a['ztop'] - self.chain_bot, m))
                hi, set_hi = _at_tab('top', self.tab_top)
                lo, set_lo = _at_tab('bottom', self.tab_bottom, -self.tab['overlap'])
                params.update(hi, **lo)
                corners = _sel_layout_chains(lay['corner'] if lay else [], True)
                ops['main'].append(b.op(setup, 'contour2d', tk, 'Outline between tabs' + suffix,
                                        params, _both(corners, set_hi, set_lo)))

    def _slot_ops(self):
        """Slots the 3.175 can't enter, cut along their centreline by an end mill as
        wide as the slot from the open end, and the pockets they reach, entered at
        the slot's closed end; one operation of each per tool. They come before the
        finishing pockets, which clean up their burrs (conventions.md, step 5)."""
        b, setup, ops, warnings, lay = self.b, self.setup, self.ops, self.warnings, self.lay
        slots = [sl for sl in (lay['slots'] if lay else []) if sl['side'] == self.side]
        by_tool = {}
        for sl in slots:
            by_tool.setdefault(sl['tool'], []).append(sl)
        slotted = set()
        for (em, d, _), sls in by_tool.items():
            params = dict(CONTOUR, doMultipleDepths='true', compensationType="'off'",
                          **self.top_at(0))
            params.update(self.at('bottom', sls[0]['floor']['face']))
            if any(abs(sl['floor']['depth'] - sls[0]['floor']['depth']) > 1e-6 for sl in sls):
                warnings.append('slots of one width at different depths; check the slot cut')
            ops['main'].append(b.op(setup, 'contour2d', em, 'Slots %g' % d, params,
                                    _sel_open_lines([sl['line'] for sl in sls])))
            fed = [g for sl in sls for g in sl['fed']]
            if fed:
                ops['main'].append(b.op(setup, 'pocket2d', em, 'Pockets through slots %g' % d, dict(
                    POCKET, doMultipleDepths='true', bottomHeight_mode="'from contour'",
                    **self.top_at(0)),
                    _both(_sel_pocket([g['face'] for g in fed]),
                          _sel_faces('predrillPositions', [sl['end'] for sl in sls if sl['fed']]))))
            slotted |= {sl['floor']['face'].tempId for sl in sls}
            slotted |= {g['face'].tempId for g in fed}
        self.slotted = slotted

    def _small_tool_ops(self):
        """The small end mills' pocket and window corners, and bores."""
        b, setup, ops, warnings, lay = self.b, self.setup, self.ops, self.warnings, self.lay
        slotted = self.slotted
        # corners the 3.175 can't reach, by rest machining with small end mills
        # (conventions.md, Operation order, step 6): one operation per end mill and
        # start height, those starting highest first, then one per window; a corner
        # tighter than the smallest end mill keeps its radius, with a warning, and a
        # floor inside a shelf region has its corner cut start at that region's floor
        shelves = lay['shelves'] if lay else {}
        regions = []
        for f in self.pockets:
            c = shelves.get(f['face'].tempId)
            if c is not None and all(c is not w[1] for w in regions):
                regions.append((None, c, f['depth']))
        def corner_top(f):
            """The enclosing shelf region (or None) and the corner cut's top height."""
            w = _enclosing((f['face'], None, f['depth']), regions, 0.0, None)
            return w, (self.at('top', w[1]['face']) if w else self.top_at(0))
        corners, gaps = {}, set()
        for f in self.pockets:
            if f['face'].tempId in slotted:
                continue
            r = f['corner_radius']
            # a gap between two walls narrower than the 3.175 mm end mill takes the end mill that fits it, as a corner that tight does (_widest_tools)
            gap = f.get('tool', ENDMILL_D) / 2
            smallest = SMALL_ENDMILLS[-1][1] / 2
            if gap < smallest and (r is None or r >= smallest):
                if f['z'] not in gaps:
                    gaps.add(f['z'])
                    warnings.append('pocket at z=%g mm has a gap between walls narrower than '
                                    'the %g mm end mill, the smallest in the library: the gap '
                                    'keeps its copper' % (f['z'], 2 * smallest))
            elif gap < ENDMILL_D / 2 - 1e-3 and (r is None or gap < r):
                r = gap
            if r is None or r >= ENDMILL_D / 2 - 1e-3:
                continue
            st = self.small_tool.get(f['face'].tempId)
            if st and st[1] / 2 <= r + 1e-3:
                continue  # its own small end mill's pocket reaches the corners
            if r < smallest:
                warnings.append('pocket at z=%g mm has sharp or R%.2f inside corners; the %g mm '
                                'end mill leaves R%g' % (f['z'], r, 2 * smallest, smallest))
            em, d = self.corner_tool(max(r, smallest), f['depth'])
            if not em:
                warnings.append('pocket at z=%g mm: corner radius %.2f mm needs a smaller tool '
                                'than the library has, or is deeper than its flute' % (f['z'], r))
                continue
            w, top_h = corner_top(f)
            corners.setdefault((em, d, w[2] if w else 0.0), (w, top_h, []))[2].append(f['face'])
        for (em, d, z), (w, top_h, faces) in sorted(corners.items(), key=lambda kv: kv[0][2]):
            name = 'Pocket corners %g' % d
            if w is not None:
                name += ' from %g mm' % round(z, 2)
            ops['main'].append(b.op(setup, 'pocket2d', em, name, dict(
                POCKET, doMultipleDepths='true', rampType="'plunge'", useRestMachining='true',
                bottomHeight_mode="'from contour'", **top_h),
                _sel_pocket(faces)))
        # windows' corners likewise, from the part's face (the shelf pockets above a
        # window leave the same corners) through the part
        for w in self.windows:
            r = w['corner_radius']
            if r is None or r >= ENDMILL_D / 2 - 1e-3:
                continue
            smallest = SMALL_ENDMILLS[-1][1] / 2
            if r < smallest:
                warnings.append('window has sharp or R%.2f inside corners; the %g mm end mill '
                                'leaves R%g' % (r, 2 * smallest, smallest))
            em, d = self.corner_tool(max(r, smallest), self.window_depth)
            if not em:
                warnings.append('window: corner radius %.2f mm needs a smaller tool than the '
                                'library has, or is deeper than its flute; the 3.175 end mill '
                                'leaves material in its corners' % r)
                continue
            params = dict(POCKET, doMultipleDepths='true', rampType="'plunge'",
                          useRestMachining='true', **self.top_at(0))
            params.update(self.through_part('bottom')
                          if self.window_depth >= self.thickness + 0.5 - 1e-6
                          else _bottom_below_part_top(self.window_depth, self.m))
            ops['main'].append(b.op(setup, 'pocket2d', em, 'Window corners %g' % d, params,
                                    self.window_sel(w)))
        small = {}
        for h, rough, _ in self.bored:
            if rough[0] != ENDMILL:
                small.setdefault(rough[0], []).append(h)
        for em, group in small.items():
            for hs in _group(group):
                params = dict(BORE, stepover='0.2mm', numberOfStepovers='2',
                              **self.from_hole_top(hs))
                params.update({'bottomHeight_offset': '-0.5mm' if hs[0]['through'] else '0mm'})
                ops['main'].append(b.op(setup, 'bore', em, 'Bore %.2f' % hs[0]['dia'], params,
                                        _sel_faces('circularFaces', [x['face'] for x in hs])))

    def _finish_ops(self):
        """The drills, thread mills, finishing bores and finishing face."""
        setup, ops = self.setup, self.ops
        # drills (plain holes, then tap drills) of the holes not in a pocket floor
        ops['main'] += self.drill_ops(False)
        # thread mills
        by_thread = {}
        for h, t in self.tapped:
            by_thread.setdefault(t, []).append(h)
        for t, all_hs in by_thread.items():
            for through in (True, False):
                hs = [h for h in all_hs if h['through'] == through]
                if hs:
                    ops['main'].append(self.b.op(
                        setup, 'thread', THREADS[t][2],
                        'Thread ' + t + ('' if through else ' (blind)'),
                        _thread_params(t, through, max(0.0, self.high[0]) + self.rise(hs)),
                        _sel_faces('circularFaces', [h['face'] for h in hs])))
        # the finishing bores after the drills and thread mills, to clean up the
        # burrs they leave on the bores' floors and edges; tap holes
        # bored to size keep theirs before the thread mill, which needs the final size
        self.end_bores('finish', 'false', ' (finish)')
        # the finishing face, after every cut that leaves burrs on the face
        if self.facing:
            ops['main'].append(self.face_op('finish', 'false', ' (finish)', 0))

    def _slope_ops(self):
        """The sloped faces facing this setup that the chamfering bit does not cut:
        a 3D adaptive clearing with the 3.175 mm end mill inside their silhouette,
        leaving SLOPE_ALLOWANCE, then parallel passes of the ball end mill
        (BALL_ENDMILLS, build's `ball`) over them (conventions.md, "Sloped faces")."""
        faces = [s['face'] for s in self.a['sloped_faces'] if s['side'] == self.side]
        if not faces:
            return
        b, setup, ops = self.b, self.setup, self.ops
        desc, stepover = BALL_ENDMILLS[self.plan['ball']]
        stepover = self.plan.get('ball_stepover') or stepover
        six = self.plan.get('rough') == '6'
        ops['main'].append(b.op(setup, 'adaptive', (ROUGH_6MM, None) if six else (ENDMILL, 'rough'),
                                'Slopes (rough)', dict(SLOPE_ROUGH, **(SLOPE_ROUGH_6MM if six else {})),
                                _sel_boundary(faces)))
        ops['main'].append(b.op(setup, 'parallel', desc, 'Slopes', dict(
            SLOPE_FINISH, stepover='%gmm' % stepover), _sel_boundary(faces)))

    def _chamfer_ops(self):
        """The modelled chamfers and the deburrs."""
        a, b, setup = self.a, self.b, self.setup
        ops, plan, warnings = self.ops, self.plan, self.warnings
        top, side, holes, floors, face = self.top, self.side, self.holes, self.floors, self.face
        # the modelled 45-degree chamfers facing this setup (see _slopes), by the
        # chamfering bit with its cone on the chamfer (Fusion's 2D chamfer of the
        # chamfer faces, its width and clearance 0), the point below the chamfer's
        # lower edge by as much as the floors and tabs below and the bit's reach allow
        # the tabs start at the outline, so an edge of the part comes within the
        # chamfering bit's reach of one only within its radius of the tab's points
        tab_near = _near_points([(q.x, q.y) for q in (_tab_points(a, plan['tab']['width'] / 10, plan['tab']['count'])
                                                      if plan['outline'] else [])],
                                3.175 / 20 + 0.02)
        def band_room(depth, edges=None):
            # mm from `depth` below the face down to the tab band, or None where the
            # band does not count: the chamfer lies past it, so the tabs are behind
            # it, or none of `edges` comes near a tab
            if not plan['outline']:
                return None
            near = a['ztop'] - self.band_top if top else self.band_bot - a['zbot']
            far = a['ztop'] - self.band_bot if top else self.band_top - a['zbot']
            if depth >= far - 1e-6:
                return None
            if edges is not None and not any(tab_near(x, y) for e in edges
                                             for x, y in _edge_points(e)):
                return None
            return max(0.0, near - depth)
        def chamfer_room(depth, edges=None):
            # mm from `depth` below the face down to the next floor, hole bottom or tab
            room = [f['depth'] - depth for f in floors
                    if f['role'] == 'pocket' and f['depth'] > depth + 1e-6]
            room += [h['depth'] - depth for h in holes
                     if not h['through'] and h['depth'] > depth + 1e-6]
            r = band_room(depth, edges)
            if r is not None:
                room.append(r)
            return min(room + [CHAMFER_TIP_MAX + CHAMFER_CLEAR])
        # every chamfer's edges, cut or not, are left out of the deburr: a cut one
        # has no burr, and one too close above a floor is left square anyway
        by_tip, chamfered = {}, _chamfer_edges(a, side)
        for c in a['chamfers']:
            if c['side'] != side:
                continue
            depth = a['ztop'] - c['z0'] if top else c['z1'] - a['zbot']
            tip = min(CHAMFER_TIP_MAX, chamfer_room(depth, list(c['face'].edges)) - CHAMFER_CLEAR,
                      CHAMFER_REACH - c['width'])
            if tip < CHAMFER_TIP_MIN - 1e-6:
                warnings.append('a %g mm chamfer on the %s with its lower edge %g mm deep has '
                                "a floor or the tabs too close below for the chamfering bit's "
                                'point: nothing cuts it' % (c['width'], side, round(depth, 3)))
                continue
            by_tip.setdefault(round(tip, 3), []).append(c)
        edges_of = (self.lay or {}).get('chamfer_edges') or []
        for k, (tip, cs) in enumerate(sorted(by_tip.items())):
            name = 'Chamfers' + (' %d' % (k + 1) if len(by_tip) > 1 else '')
            params = dict(CHAMFER_OP, chamferClearance='0mm', chamferTipOffset='%gmm' % tip)
            # the passes before the last, CHAMFER_STEPDOWN deeper each, along the sharp
            # edges sketched for them; a chamfer joins those narrower than itself
            widths = sorted({round(CHAMFER_STEPDOWN * j, 4) for c in cs for j in range(
                1, int(math.ceil(c['width'] / CHAMFER_STEPDOWN - 1e-6)))})
            for w in widths:
                es = [edges_of[a['chamfers'].index(c)] for c in cs
                      if c['width'] > w + 1e-6 and edges_of]
                if es:
                    ops['main'].append(b.op(setup, 'chamfer2d', CHAMFER, '%s (%g mm)' % (name, w),
                                            dict(params, chamferWidth='%gmm' % w),
                                            _sel_chamfer_edges(es)))
            # the last pass: the chamfer as modelled
            ops['main'].append(b.op(setup, 'chamfer2d', CHAMFER, name,
                                    dict(params, chamferWidth='0mm'),
                                    _sel_face_contours([c['face'] for c in cs])))
        # the deburrs: the face's edges, with those of the faces level with it, then
        # each pocket floor's falling edges (conventions.md, Operation order, step 11)
        if face is not None and plan['chamfer']:
            width = float(CHAMFER_OP['chamferWidth'][:-2])

            def chamfer_tip(depth, what, faces=None):
                # the most the point may go below a chamfer `depth` mm below the
                # face: room to the floors, blind hole bottoms and tabs below (the
                # tabs only for `faces` with a falling edge near one); for a pocket
                # floor's `faces`, as deep as the cone's top and, in a hole, Fusion's
                # leads allow (it refused 0.9 mm in a 2.2 mm hole), the offset
                # _deburr_tip then picks under it; for the face, CHAMFER_TIP_MAX
                inner = faces is not None
                ids = {g.tempId for g in faces or []}
                rims = [h for h in holes if (lambda r: r is not None and r.face.tempId in ids)(
                    _hole_ends(h, top)[0])]
                room = [f['depth'] - depth for f in floors
                        if f['role'] == 'pocket' and f['depth'] > depth + 1e-6]
                room += [h['depth'] - depth for h in holes
                         if not h['through'] and h['depth'] > depth + 1e-6]
                r = band_room(depth, None if faces is None else [
                    ce.edge for g in faces for lp in g.loops for ce in lp.coEdges
                    if _falls_away(g, ce)])
                if r is not None:
                    room.append(r)
                # the cone's top, where the bit's body starts, stays CHAMFER_CLEAR
                # above the floor, which the body reaches in over (rule DB3)
                most = CHAMFER_REACH - width - CHAMFER_CLEAR if inner else CHAMFER_TIP_MAX
                if inner:
                    most = min([most] + [h['dia'] / 2 - width - CHAMFER_CLEAR - 0.01 for h in rims])
                room.append(most + width + CHAMFER_CLEAR)
                tip = max(CHAMFER_TIP_MIN, min(most, min(room) - width - CHAMFER_CLEAR))
                if width + tip > min(room) - 0.02:
                    warnings.append('a floor or the tabs lie %.2f mm below %s, too close for a '
                                    '%g mm chamfer: the deburr leaves those edges out or cuts the '
                                    'tabs' % (min(room), what, width))
                return tip
            tip = chamfer_tip(0.0, 'the %s face' % side)
            # the stock's own sides, where it fits the part, are left as they are when
            # the face is not faced: no tool cuts them, so they have no burrs
            axes = [] if plan['outline'] or self.facing else ['y'] if plan['ends'] else ['x', 'y']
            raw = _raw_edges(face, self.body, axes) if axes else set()
            level = [f['face'] for f in floors if f['role'] == 'face' and f['face'] != face
                     and _has_falling_edges(f['face'], chamfered)]
            # the edges along modelled chamfers have no burr: the chamfer took it off
            if level or any(ce.edge.tempId not in raw and ce.edge.tempId not in chamfered
                            for lp in face.loops for ce in lp.coEdges):
                ops['main'].append(b.op(setup, 'chamfer2d', CHAMFER, 'Deburr', dict(
                    CHAMFER_OP, chamferTipOffset='%gmm' % round(tip, 3)),
                    _sel_deburr_faces(level, face, raw, chamfered)))
            by_depth = {}
            # a floor that keeps copper, where build leaves out some of the passes
            # of a pocket open to the side, is not deburred: on the portaPLUTO
            # midplate the bit's body rubbed that copper along nearly every edge
            # of the 3 mm floor (Stock+Shoulder in Fusion's simulation), which
            # check_cam's DB4 does not see
            uncleared = (self.lay or {}).get('uncleared', set())
            for f in floors:
                if f['face'].tempId in uncleared and _has_falling_edges(f['face'], chamfered):
                    warnings.append('the pocket floor %g mm deep, where passes of the pocket '
                                    'open to the side are left out, is not deburred: deburr '
                                    'its edges by hand' % round(f['depth'], 3))
                    continue
                if f['role'] == 'pocket' and _has_falling_edges(f['face'], chamfered):
                    by_depth.setdefault(round(f['depth'], 3), []).append(f['face'])
            frame = _FOOT['outline'] if plan['outline'] else None  # the stock round the part
            for dep, fs in sorted(by_depth.items()):
                t, left = _deburr_tip(fs, adsk.core.Vector3D.create(0, 0, 1 if top else -1), dep,
                                      chamfer_tip(dep, 'the pocket floor %g mm deep' % dep, fs),
                                      width, chamfered, frame)
                if left and not b.dry:
                    centre = lambda g: '(%.2f, %.2f)' % (mm(g.center.x), mm(g.center.y))
                    at_ = ', '.join(centre(e.geometry) if isinstance(e.geometry, adsk.core.Circle3D)
                                    else '?' for e in left)
                    one = len(left) == 1
                    warnings.append(
                        'the chamfering bit cannot reach the %s of %d hole%s in the pocket floor '
                        "%g mm deep: a wall beside %s is too near for the bit's body, so %s; at "
                        'x, y = %s mm' % ('rim' if one else 'rims', len(left), '' if one else 's',
                                          dep, 'it' if one else 'each',
                                          'it keeps its burr' if one else 'they keep their burrs',
                                          at_))
                skip = set(chamfered) | {e.tempId for e in left}
                if not any(_has_falling_edges(f, skip) for f in fs):
                    continue  # nothing left that the bit reaches
                ops['main'].append(b.op(
                    setup, 'chamfer2d', CHAMFER,
                    'Deburr pocket floors' + (' %g mm' % dep if len(by_depth) > 1 else ''),
                    dict(CHAMFER_OP, chamferTipOffset='%gmm' % round(t, 3)),
                    _sel_deburr_faces(fs, skip=skip)))
        # the edges of the holes under counterbores, at the counterbore's floor, which
        # the face's deburr does not reach; the point goes down the hole below
        if plan['chamfer']:
            width = float(CHAMFER_OP['chamferWidth'][:-2])
            by_tip = {}
            for h in holes:
                g = self.hole_below(h)
                if g is None:
                    continue
                fz = (h['z0'] if top else h['z1']) / 10  # cm
                floor = next((f for e in h['face'].edges for f in e.faces
                              if f != h['face'] and isinstance(f.geometry, adsk.core.Plane)
                              and abs(f.pointOnFace.z - fz) < 1e-4), None)
                if floor is None:
                    continue
                room = CHAMFER_TIP_MAX + width + CHAMFER_CLEAR if g['through'] else g['depth']
                tip = max(CHAMFER_TIP_MIN, min(CHAMFER_TIP_MAX, room - width - CHAMFER_CLEAR))
                by_tip.setdefault(round(tip, 3), []).append(floor)
            for tip, fl in sorted(by_tip.items()):
                ops['main'].append(b.op(setup, 'chamfer2d', CHAMFER, 'Deburr counterbores', dict(
                    CHAMFER_OP, chamferTipOffset='%gmm' % tip), _sel_inner_contours(fl)))

    def outline_6mm(self):
        """build's "rough": 6: the outline cut by the 6 mm end mill, one 2D
        contour per setup from the stock's top, ramping in along the contour
        (no entry hole). The top setup's goes 0.5 mm (the tab overlap) through
        the tab band and leaves Fusion's tabs, the band's height and the
        overlap tall, at the tabs' centres (_tab_points); the bottom setup's
        comes up to the band's lower face. The tabs hold the part in the stock
        after the bottom setup, and are cut by hand (the lab's own midplate
        program left Fusion's tabs in its outline contour)."""
        a, b, setup, plan, tab = self.a, self.b, self.setup, self.plan, self.tab
        top = self.top
        params = dict(CONTOUR, doMultipleDepths='true', maximumStepdown='%gmm' % OUTLINE_STEPDOWN_6MM,
                      doRamp='true',  # along the contour, at the ramp angle (a contour has no ramp type)
                      topHeight_mode="'from stock top'", topHeight_offset='0mm')
        if plan.get('snip'):
            # snip-off tabs: the top setup cuts down to the tab band here, and
            # through the stock at its end (outline_through); the bottom setup
            # holds the part, cut free, by itself
            if not top:
                return None
            params.update(self._to_band('bottom'))
            return b.op(setup, 'contour2d', (ROUGH_6MM, None), 'Outline (6 mm)', params,
                        _sel_silhouette())
        if top:
            lo, set_lo = _at_tab('bottom', self.tab_bottom, -tab['overlap'])
        else:
            lo, set_lo = _at_tab('bottom', self.tab_bottom)
        params.update(lo)
        sel = _sel_silhouette()
        if top and self.lay is not None and not b.dry:
            sk = self.lay['sketch']
            pts = _tab_points(a, tab['width'] / 10, tab['count'])
            centres = [sk.sketchPoints.add(adsk.core.Point3D.create(q.x, q.y, 0))
                       for q in pts[2::5]]
            params.update(group_tabs='true', tabShape="'rectangular'",
                          tabWidth='%gmm' % tab['width'],
                          tabHeight='%gmm' % (tab['band'] + tab['overlap']),
                          tabPositioning="'distance'", tabDistance='10000mm')
            sel = _both(sel, _sel_faces('tabPositions', centres))
        return b.op(setup, 'contour2d', (ROUGH_6MM, None), 'Outline (6 mm)', params,
                    _both(sel, set_lo))

    def outline_corners(self):
        """Snip-off tabs: the inside corners of the outline tighter than the 6 mm end mill, if it has any (_outline_corner_radius), cut by the 3.175 mm end mill's contour by rest machining from the 6 mm one's width and 0.5 mm, retracting between corners.
        They run before the deburrs: run after them, the deburr chamfered those corners while they still had the 6 mm end mill's radius, not the design's.
        The top setup's goes down to the tab band, where its 6 mm outline cut has opened the slot by then (and no deeper than the 3.175 mm end mill's flute reaches, 0.5 mm short of it); the bottom setup's, after the through cut, cuts the rest, 0.5 mm into what the top cut."""
        a, b, setup, plan = self.a, self.b, self.setup, self.plan
        r = _outline_corner_radius(a)
        if r is None or r >= END_ENDMILLS[1][1] / 2 - 1e-6:
            # no inside corner tighter than the 6 mm end mill, which cuts them all (the lab's rule: no 3.175 mm end mill where the 6 mm one fits; on the portaPLUTO midplate the corners are R3.2)
            return None
        reach = END_ENDMILLS[0][2] - 0.5
        stock_z = self.thickness + plan['margin_top'] + plan['margin_bottom']
        top_depth = min(reach, plan['margin_top'] + a['ztop'] - self.band_top)
        rest = stock_z - top_depth + 0.5
        depth = top_depth if self.top else min(reach, rest)
        if not self.top and rest > reach + 1e-6:
            self.warnings.append(
                'the outline\'s inside corners tighter than the 6 mm end mill are left '
                'uncut over %.2f mm of the stock\'s height, between what the top and '
                'bottom setups\' "Outline corners" reach' % (rest - reach))
        if depth <= 0:
            return None
        params = dict(CONTOUR, doMultipleDepths='true', useRestMachining='true',
                      restMaterialCutterDiameter='%gmm' % (END_ENDMILLS[1][1] + 0.5),
                      keepToolDown='false',
                      topHeight_mode="'from stock top'", topHeight_offset='0mm',
                      bottomHeight_mode="'from stock top'", bottomHeight_offset='%gmm' % -depth)
        return b.op(setup, 'contour2d', (ENDMILL, 'rough'), 'Outline corners', params,
                    _sel_silhouette(), barrier=True)

    def _to_band(self, which):
        """A top or bottom height at the tab band's top, from the stock's top:
        snip-off tabs have no modelled tabs (build)."""
        d = self.plan['margin_top'] + self.a['ztop'] - self.band_top
        return {which + 'Height_mode': "'from stock top'", which + 'Height_offset': '%.4fmm' % -d}

    def outline_through(self):
        """Snip-off tabs (build's plan "snip"): the top setup's last
        operation, the 6 mm end mill's outline cut on from the tab band through
        the stock, THROUGH_BREAK past its bottom face, leaving Fusion's tabs
        SNIP_TAB_HEIGHT tall (at most the stock left below the part), so
        that the bottom setup's facing takes their stubs off with it. Fusion places the tabs, at its default spacing (8 tool
        diameters), and the tabs are not modelled: they are below the part, so
        no cut of the part's goes near them. The operator snips the tabs, and
        the bottom setup holds the part by itself (_vise_matrices_x). It runs
        last, so that the part stays held by the stock's whole bottom half
        through the top setup's cuts."""
        b, setup, plan, tab = self.b, self.setup, self.plan, self.tab
        params = dict(CONTOUR, doMultipleDepths='true', maximumStepdown='%gmm' % OUTLINE_STEPDOWN_6MM,
                      doRamp='true',  # along the contour, at the ramp angle (a contour has no ramp type)
                      bottomHeight_mode="'from stock bottom'",
                      bottomHeight_offset='%gmm' % -THROUGH_BREAK,
                      group_tabs='true', tabShape="'rectangular'",
                      tabWidth='%gmm' % plan['snip_tab_width'],
                      # from the cut's bottom, SNIP_TAB_HEIGHT of the stock's
                      # bottom, at most the stock below the part
                      tabHeight='%gmm' % round(min(SNIP_TAB_HEIGHT, plan['margin_bottom'])
                                               + THROUGH_BREAK, 3))
        params.update(self._to_band('top'))
        return b.op(setup, 'contour2d', (ROUGH_6MM, None), 'Outline through (6 mm)', params,
                    _sel_silhouette(), barrier=True)

    def _tab_cut(self):
        """The tab cut, last and in its own NC program."""
        a, b, setup, ops = self.a, self.b, self.setup, self.ops
        top, lay, m, tab = self.top, self.lay, self.m, self.tab
        # the last setup: the tab cut, last and in its own NC program; from the
        # bottom with two sides, from the top with one
        if self.plan['outline'] and top == (self.plan['sides'] == 1) and \
                self.plan.get('rough') != '6':
            params = dict(CONTOUR, doMultipleDepths='true', maximumStepdown='0.2mm')
            if top:
                params.update(_top_below_part_top(a['ztop'] - self.band_top, m))
                params.update(_bottom_below_part_top(a['ztop'] - self.chain_bot, m))
            else:
                params.update(_top_below_part_top(self.band_bot - a['zbot'], m))
                params.update(_bottom_below_part_top(self.band_top + tab['overlap'] - a['zbot'], m))
            hi, set_hi = _at_tab('top', self.tab_top if top else self.tab_bottom)
            lo, set_lo = _at_tab('bottom', self.tab_bottom if top else self.tab_top,
                                 -tab['overlap'])
            params.update(hi, **lo)
            # the end mill is as wide as the outline cut's slot it goes down to
            # each tab in: at rapid it would rub the slot's walls, which Fusion's
            # simulation flags as a rapid move into stock (as for the tab entry
            # holes), so it feeds down from above the stock
            params.update(feedHeight_mode="'from stock top'", feedHeight_offset='1mm')
            ops['tabs'].append(b.op(setup, 'contour2d', (ENDMILL, 'rough'), 'Cut tabs', params,
                                    _both(_sel_layout_chains(lay['tabs'] if lay else [], top),
                                          set_hi, set_lo)))

    def open_finish(self, multi, suffix):
        """The finishing pass of each floor open to the side that the 6 mm end mill roughed, over the floor's level region: the region reaches past the open side, so the pass runs past that edge as the rough pass did.
        Inside the floor's own outline it would leave the floor's allowance in the corners where the walls meet the open side.
        Returns the floors' tempIds."""
        done, seen = set(), []
        for f in self.pockets:
            reg = next((r for r in self.levels if r['fit'] and f['face'].tempId in r['floors']),
                       None)
            if reg is None or not f['side_open']:
                continue
            done.add(f['face'].tempId)
            if any(reg is r for r in seen):
                continue  # one pass for the floors that share a region
            seen.append(reg)
            params = dict(POCKET, doMultipleDepths=multi, **self.top_at(-self.allow))
            params.update(self.at('bottom', f['face']))
            self.ops['main'].append(self.b.op(
                self.setup, 'pocket2d', (ENDMILL, 'finish'),
                'Open pockets %g mm%s' % (round(f['depth'], 3), suffix), params,
                _both(_sel_regions([reg]), _sel_faces('predrillPositions', [reg['open_point']]))))
        return done

    def cleared_above(self, u, t=0.0):
        """How deep (mm) the 6 mm end mill's regions are cut over pocket unit u (see _passes), a floor it leaves to the 3.175 mm end mill, when that is below `t`: the rough pass starts there.
        None with none."""
        face = u[0] if u[0] is not None else u[1]['face']
        p = face.pointOnFace
        cuts = [r['cut6'] for r in self.levels
                if r['fit'] and r['cut6'] is not None and t + 1e-6 < r['cut6'] < u[2] - 1e-6
                and _within(r['rings'], p.x, p.y)]
        return float(max(cuts)) if cuts else None

    def top_at(self, depth):
        """The top height of an operation starting `depth` mm below the part's
        face. One starting at the face or above it starts at the stock's highest
        point: after a face, that face's patch plus what the face left on it."""
        m = self.m
        if depth > 1e-6:  # a stage of a cut deeper than the drill reaches
            return _top_below_part_top(depth, m)
        if self.facing and self.high[0] >= m - 1e-6:  # not faced yet
            return {'topHeight_mode': "'from stock top'", 'topHeight_offset': '0mm'}
        ref = self.patch if self.patch is not None else self.face
        if ref is None:
            return _top_below_part_top(-self.high[0], m)
        return self.at('top', ref, self.high[0])

    def at(self, which, face, offset=0.0):
        """A top or bottom height at a face of the model, `offset` mm along the
        tool axis: heights come from geometry, and offsets only add the
        lab's fixed allowances (FACE_ALLOWANCE, the 0.5 mm breakthrough)."""
        return {which + 'Height_mode': "'from point'", which + 'Height_offset': '%gmm' % offset,
                which + 'Height_ref': [face]}

    def rise(self, hs):
        # mm from Fusion's hole top, the cylinder's end, up to a countersink's top
        return max([h['rise'][self.side] for h in hs] + [0.0])

    def from_hole_top(self, hs=()):
        return {'topHeight_offset': '%gmm' % (max(0.0, self.high[0]) + self.rise(hs))}

    def depth_of(self, z):
        return (self.a['ztop'] - z) if self.top else (z - self.a['zbot'])

    def hole_below(self, h):
        """The widest narrower hole that goes on down from a blind hole's floor, on
        its axis (the hole under a counterbore), or None."""
        if h['through']:
            return None
        floor = h['z0'] if self.top else h['z1']
        near = lambda u, v: abs(u - v) < 1e-3
        below = [g for g in self.a['holes'] if g['dia'] < h['dia'] - 1e-3
                 and near(g['x'], h['x']) and near(g['y'], h['y'])
                 and near(g['z1'] if self.top else g['z0'], floor)]
        return max(below, key=lambda g: g['dia']) if below else None

    def pre_drill_ends(self, h):
        """A bore pre-drill's ends, as conventions.md's Drill row gives them: over
        a narrower hole below (a counterbore), on until the cone meets that hole's
        edge; in a blind hole the 3.175 mm end mill cuts, blind_cone() below the
        floor (rule TH4); for a small end mill's bore, at the hole's bottom."""
        ends = _drill_ends(h['through'])
        g = self.hole_below(h)
        if g is None:
            if not h['through'] and self.by_endmill(h):
                return dict(ends, bottomHeight_offset='%gmm' % -round(self.blind_cone(), 3))
            return ends
        if g['dia'] >= ENDMILL_D - 1e-3:
            return dict(ends, drillTipThroughBottom='true')
        angle = 130.0 if self.b.dry else self.b.tools.tip_angle(DRILL_3175)
        point = g['dia'] / 2 / math.tan(math.radians(angle / 2))
        if not g['through']:
            point = min(point, g['depth'])
        return dict(ends, bottomHeight_offset='%gmm' % -round(point, 3))

    def drill_for(self, depth):
        if depth > self.reach + 1e-6:
            self.warnings.append('a %.1f mm hole is deeper than the %s reaches (%.1f mm)'
                                 % (depth, DRILL_3175, self.reach))
        return DRILL_3175

    def small_pre_drill(self, h):
        """The widest library drill no wider than the hole less DRILL_UNDER that
        reaches its depth, or None."""
        fits = [d for d in self.drills
                if d[1] <= h['dia'] - DRILL_UNDER + 1e-6 and d[2] >= h['depth'] + 0.5]
        return max(fits, key=lambda d: d[1])[0] if fits else None

    def later_drills(self):
        """T1 after the rough face and outline: tab entries from the tab band's
        top, which the outline has cut down to there, and pocket entries and
        bore pre-drills from the face, on the material left for its finish."""
        b, setup, warnings = self.b, self.setup, self.warnings
        lay, thickness = self.lay, self.thickness
        out = []
        if self.top and self.plan['outline'] and (lay is None or len(lay['corner']) > 1) and \
                self.plan.get('rough') != '6':
            depth = self.a['ztop'] - self.chain_bot
            params = dict(DRILL, holeMode="'selection-points'", breakThroughDepth='0mm',
                          drillTipThroughBottom='true')
            params.update(_top_below_part_top(self.a['ztop'] - self.band_top, self.m))
            params.update(_bottom_below_part_top(depth, self.m))
            hi, set_hi = _at_tab('top', self.tab_top)
            lo, set_lo = _at_tab('bottom', self.tab_bottom, -self.tab['overlap'])
            params.update(hi, **lo)
            # the drill is as wide as the outline cut's slot: it feeds down the
            # slot from above the stock, since at rapid it would rub the slot's
            # walls (Fusion's simulation flags that as a rapid move into stock)
            params.update(feedHeight_mode="'from stock top'", feedHeight_offset='1mm')
            entries = self.points([c['entry'] for c in lay['corner'][1:]] if lay else [])
            out.append(b.op(setup, 'drill', self.drill_for(self.band_top - self.chain_bot),
                            'Tab entry holes', params, _both(entries, set_hi, set_lo)))
        out += self.entry_drills(self.pocket_bands[0])
        # window entries, through the part, where the window contours enter; none for a window the 6 mm end mill cuts, by a helix
        pts = [e['point'] for e in (self.window_entry(w) for w in self.windows
                                    if not self.window_by_6mm(w)) if e is not None]
        # a window deeper than the drill reaches is drilled and pocketed in
        # stages, as the outline's entry is (_stage_plan): the first stage here,
        # the rest with the window's rough pocket (window_stages)
        self.window_stages = []
        if pts or (lay is None and self.windows):
            depth = self.window_depth
            seq, _ = _stage_plan(0, depth, depth, self.reach)
            if len(seq) > 2 or depth < thickness + 0.5 - 1e-6:
                self.window_stages = seq[1:]
                out.append(self.window_drill(*seq[0][1:]))
            else:
                params = dict(DRILL, holeMode="'selection-points'", breakThroughDepth='0mm',
                              drillTipThroughBottom='true', **self.top_at(0))
                params.update(self.through_part('bottom'))
                out.append(b.op(setup, 'drill', self.drill_for(thickness + 0.5),
                                'Window entry holes', params, self.points(pts)))
        # pre-drill every bore: T1 for those the 3.175 end mill bores, and for those
        # a small end mill bores, the widest drill that fits the hole, so that no
        # end mill enters solid copper (rule TH4)
        pre = [(h, DRILL_3175) for h in self.end_bored + [h for h, _ in self.tap_bored]
               if not self.deep_bore(h)]
        for h in self.small_bored:
            d = self.small_pre_drill(h)
            if d is None:
                warnings.append('no drill fits the %.2f mm hole at (%g, %g) and reaches its depth: '
                                'its bore enters solid copper' % (h['dia'], h['x'], h['y']))
            else:
                pre.append((h, d))
        # a hole in a pocket floor is pre-drilled once the pocket is roughed, just
        # before the bores: drilled now, from its top on the floor, the drill would
        # rapid down into the copper still over the floor
        in_floor = lambda h: self.depth_of(h['z1'] if self.top else h['z0']) > 1e-6
        self.floor_pre.extend((h, d) for h, d in pre if in_floor(h))
        return out + self.pre_drills([(h, d) for h, d in pre if not in_floor(h)])

    def pre_drills(self, pre, suffix=''):
        top, side = self.top, self.side
        groups = {}
        for h, d in pre:
            ends = self.pre_drill_ends(h)
            groups.setdefault((d, h['through'], tuple(sorted(ends.items())), h['rise'][side]),
                              (ends, []))[1].append(h)
        out = []
        # those starting nearest the face first: a hole under a counterbore starts
        # at the counterbore's floor, and its drill rapids down to there, through
        # the hole the counterbore's own pre-drill has drilled by then
        top_of = lambda hs: min(self.depth_of(h['z1'] if top else h['z0']) - h['rise'][side]
                                for h in hs)
        order = lambda kv: (kv[0][0] != DRILL_3175, kv[0][0], round(top_of(kv[1][1]), 3),
                            not kv[0][1])
        for (d, through, _, _), (ends, hs) in sorted(groups.items(), key=order):
            name = 'Pre-drill bores' if d == DRILL_3175 else 'Pre-drill bores %s' % d.split('*')[0]
            out.append(self.b.op(self.setup, 'drill',
                                 (self.drill_for(max(h['depth'] for h in hs))
                                  if d == DRILL_3175 else d),
                                 name + suffix + ('' if through else ' (blind)'),
                                 dict(DRILL, **ends, **self.from_hole_top(hs)),
                                 _sel_faces('holeFaces', [h['face'] for h in hs])))
        return out

    def split_windows(self):
        """Whether the windows are milled half from each side: with a bottom
        setup, when T1 cannot drill a window's entry through the part, and every
        window starts at the part's face, under no shelf, and is pocketed from its
        entry hole."""
        a, lay = self.a, self.lay
        if self.plan['sides'] < 2 or not a['windows'] or not lay or \
                self.thickness + 0.5 <= self.reach + 1e-6:
            return False
        for i, w in enumerate(a['windows']):
            e = lay['window_entries'][i]
            if e is None or not e['pocket'] or w['under']['top'] > 1e-6:
                return False
        return True

    def window_sel(self, w, param='pockets'):
        """The selection of window w's loop, with the tool inside it."""
        if not self.lay:
            return None
        return _sel_regions([self.lay['window_sketches'][self.a['windows'].index(w)]], param)

    def window_entry(self, w):
        return self.lay['window_entries'][self.a['windows'].index(w)] if self.lay else None

    def window_drill(self, s, e):
        """A stage of the window entry holes, from `s` to `e` mm below the part's
        face; the last stage goes through the part."""
        pts = [x['point'] for x in (self.window_entry(w) for w in self.windows
                                    if not self.window_by_6mm(w)) if x is not None]
        params = dict(DRILL, holeMode="'selection-points'", breakThroughDepth='0mm',
                      drillTipThroughBottom='true', **self.top_at(s))
        params.update(self.through_part('bottom') if e >= self.thickness + 0.5 - 1e-6
                      else _bottom_below_part_top(e, self.m))
        return self.b.op(self.setup, 'drill', DRILL_3175,
                         'Window entry holes %g to %g mm' % (round(s, 2), round(e, 2)),
                         params, self.points(pts))

    def face_op(self, which, multi, suffix, leave):
        params = dict(POCKET, doMultipleDepths=multi, bottomHeight_mode="'from contour'",
                      **self.top_at(-self.m))
        if leave:
            params.update(useStockToLeave='true', simpleStockToLeave='false',
                          stockToLeave='0mm', verticalStockToLeave='%gmm' % leave)
        # The patch over the face, not the face: see _add_face_patches. The rough
        # face selects the patch's edge, not the patch: nothing walls a selected
        # face in, so Fusion takes it for an open pocket and runs the tool past
        # its edge. The finishing face selects its patch, which stops at the
        # outline: the outline cut has cleared the stock past it, so the tool
        # may run past the edge, and it reaches the entry hole outside it.
        if which == 'finish' and self.plan.get('face_patches'):
            sel = _sel_pocket([self.plan['face_patches'][self.side + ' finish']])
        elif self.patch:
            sel = _sel_pocket_outline(self.patch)
        else:
            sel = _sel_pocket([f['face'] for f in self.facing])
        if which == 'rough' and self.plan.get('rough') == '6':
            # the 6 mm end mill's, by its load rule, entering by a helix
            op = self.b.op(self.setup, 'adaptive2d', (ROUGH_6MM, None), 'Face',
                           dict(params, **_adaptive(self.m), rampType="'helix'"), sel,
                           barrier=True)
        else:
            op = self.b.op(self.setup, 'pocket2d', (ENDMILL, which), 'Face' + suffix, params,
                           _both(sel, _sel_faces('predrillPositions', self.entry)),
                           barrier=True)
        self.high[0] = leave  # the face is now the stock's highest point
        return op

    def end_cut(self, which, multi, suffix):
        """The cut that frees the part's ends, when the vise holds it by its
        sides: through the whole stock from its top, starting and ending in the
        air past the stock's sides (see _end_chains), first of all, so that the
        facing enters at the end of the part through its groove. The rough cut
        is one operation, "Ends side-milled", for the ends it side-mills (each
        chain's "side"), then another for those it slots; the finishing pass is
        one operation."""
        chains = self.lay['ends'] if self.lay else []
        groups = {}
        for ch in chains:
            groups.setdefault(ch['side'] if which == 'rough' else None, []).append(ch)
        if not groups:  # the dry run, which needs only the tool
            groups = {self.plan.get('end_stock') if which == 'rough' else None: []}
        desc = _end_tool(self.plan)[0]
        # the 3.175 end mill roughs and finishes as two tools (T2, T3); the
        # 6 mm one finishes by repeating its last pass (nullPass, Fusion's
        # "Repeat Finishing Pass") in the same operation
        key = (ENDMILL, which) if desc == ENDMILL else (desc, None)
        out = []
        # side-milled first: a single-depth contour right after a multi-depth
        # one on the same tool reads as a finishing pass on the roughing end
        # mill (check_cam rule N6)
        for side, chs in sorted(groups.items(), key=lambda kv: kv[0] is None):
            params = dict(CONTOUR, doMultipleDepths=multi, topHeight_mode="'from stock top'",
                          topHeight_offset='0mm', bottomHeight_mode="'from stock bottom'",
                          bottomHeight_offset='%gmm' % -END_BREAK)
            if side is not None:
                # side-milled: full-depth passes SIDE_STEPOVER apart, outermost
                # first, so that the whole flute cuts, not only its tip
                params.update(doMultipleDepths='false', doMultipleFinishingPasses='true',
                              numberOfFinishingStepovers=str(max(1, math.ceil(side / SIDE_STEPOVER - 1e-6))),
                              finishingStepover='%gmm' % SIDE_STEPOVER)
            if desc != ENDMILL:
                params['nullPass'] = 'true'
            name = 'Ends side-milled' if side is not None and len(groups) > 1 else 'Ends'
            out.append(self.b.op(self.setup, 'contour2d', key, name + suffix, params,
                                 _sel_layout_chains(chs, True), barrier=True))
        return out

    def staged_bore(self, hs, which, tool, params, bottom_offset, name):
        """A bore op for the holes `hs`; a rough bore deeper than the drill
        reaches is pre-drilled and bored in stages (_stage_plan)."""
        h = hs[0]
        t0 = self.depth_of(h['z1'] if self.top else h['z0'])  # the hole's top, below the part's
        faces = [x['face'] for x in hs]
        seq = [('mill', 0, h['depth'])]
        if which == 'rough' and self.deep_bore(h):
            seq, _ = _stage_plan(0, h['depth'], h['depth'], self.reach)
        for kind, s, e in seq:
            if t0 > 1e-6 and s <= 0:
                # a hole in a floor: the rough pockets and bores leave 0.2 mm on
                # the floor, which the rough bore's entries would plunge through
                top_h = {'topHeight_mode': "'from hole top'", 'topHeight_offset': '%gmm' % (
                    POCKET_FLOOR_ALLOWANCE if which == 'rough' else 0.0)}
            else:
                top_h = self.top_at(t0 + s)
            last = e >= h['depth'] - 1e-6
            stage = '' if len(seq) == 1 else ' %g to %g mm' % (round(s, 2), round(e, 2))
            if kind == 'drill':
                p = dict(DRILL, **top_h)
                if last:
                    p.update(self.pre_drill_ends(h))
                else:
                    p.update(_bottom_below_part_top(t0 + e, self.m), breakThroughDepth='0mm',
                             drillTipThroughBottom='true')
                self.ops['main'].append(self.b.op(self.setup, 'drill', DRILL_3175,
                                        'Pre-drill ' + name[0].lower() + name[1:] + stage, p,
                                                  _sel_faces('holeFaces', faces)))
                continue
            p = dict(params, **top_h)
            if last:
                p['bottomHeight_offset'] = '%gmm' % bottom_offset
            else:
                p.update(_bottom_below_part_top(t0 + e, self.m))
            self.ops['main'].append(self.b.op(self.setup, 'bore', tool, name + stage, p,
                                    _sel_faces('circularFaces', faces)))

    def hole_pocket(self, hs, multi, suffix, which):
        """The cuts of holes too wide for the lab's bore, a pocket entered down
        the hole T1 pre-drilled at its centre, as the lab cuts its 7 mm holes:
        rough, leaving the floor allowance in a blind hole, then a finishing
        pocket. A rough
        cut deeper than the drill reaches is drilled and pocketed in stages
        (_stage_plan), as a deep bore is. None where the hole has no flat face
        round its rim or at its bottom for the pocket to select: it is bored."""
        b, setup, top = self.b, self.setup, self.top
        h = hs[0]
        t0 = self.depth_of(h['z1'] if top else h['z0'])
        rims, bottoms = zip(*(_hole_ends(x, top) for x in hs))
        centres = [(self.lay or {}).get('hole_centres', {}).get(x['face'].tempId) for x in hs]
        if None in rims or None in centres or (not h['through'] and None in bottoms):
            return None
        rough = which == 'rough'
        allow = POCKET_FLOOR_ALLOWANCE if rough else 0.0
        seq = [('mill', 0, h['depth'])]
        if rough and self.deep_bore(h):
            seq, _ = _stage_plan(0, h['depth'], h['depth'], self.reach)
        out = []
        for kind, s_, e in seq:
            last = e >= h['depth'] - 1e-6
            stage = '' if len(seq) == 1 else ' %g to %g mm' % (round(s_, 2), round(e, 2))
            name = 'Hole pocket %.2f%s%s' % (h['dia'], suffix, stage)
            if s_ <= 0:
                # a hole in a floor starts at that floor, where the rough pocket
                # left the allowance
                top_h = self.top_at(0) if t0 < 1e-6 else self.at('top', rims[0].face, allow)
            else:
                top_h = self.top_at(t0 + s_)
            if kind == 'drill':
                p = dict(DRILL, **top_h)
                if last:
                    p.update(self.pre_drill_ends(h))
                else:
                    p.update(_bottom_below_part_top(t0 + e, self.m), breakThroughDepth='0mm',
                             drillTipThroughBottom='true')
                out.append(b.op(setup, 'drill', DRILL_3175,
                                'Pre-drill ' + name[0].lower() + name[1:],
                                p, _sel_faces('holeFaces', [x['face'] for x in hs])))
                continue
            params = dict(POCKET, doMultipleDepths=multi, **top_h)
            if not last:
                params.update(_bottom_below_part_top(t0 + e, self.m))
            elif h['through']:
                params.update(self.through_part('bottom'))
            else:
                params.update(self.at('bottom', bottoms[0], allow))
            out.append(b.op(setup, 'pocket2d', (ENDMILL, which), name, params,
                            _both(_sel_chains(list(rims), 'pockets', not top),
                                  _sel_faces('predrillPositions', centres))))
        return out

    def blind_tip_warning(self, desc, hs):
        b, warnings = self.b, self.warnings
        if b.dry:
            return
        angle = b.tools.tip_angle(desc)
        # a hole whose modelled point matches the drill's is cut as modelled
        hs = [h for h in hs if h['point_angle'] is None or abs(h['point_angle'] - angle) > 0.5]
        if not hs:
            return
        tip = b.tools.tip_length(desc)
        name = desc.split('*')[0]
        model = ('Model the point in the design (in the Hole command, a %g° drill point) so '
                 'the design shows what is cut' % round(angle, 1))
        plain = [h for h in hs if h['point_angle'] is None]
        if plain:
            where = ', '.join('(%g, %g)' % (h['x'], h['y']) for h in plain)
            warnings.append('the %d blind %s mm hole%s drilled by the %s mm drill %s no modelled '
                            "point: drilled full diameter to the bottom, the drill's %g° point "
                            "goes %.2f mm deeper than the hole's bottom and leaves a cone there. "
                            '%s; at x, y = %s mm'
                            % (len(plain), name, '' if len(plain) == 1 else 's', name,
                               'has' if len(plain) == 1 else 'have', round(angle, 1), tip,
                               model, where))
        for h in hs:
            if h['point_angle'] is None:
                continue
            # how far the modelled point reaches below the hole's full diameter
            modelled = h['dia'] / 2 / math.tan(math.radians(h['point_angle'] / 2))
            if modelled < tip:
                what = 'goes %.2f mm deeper than the modelled point' % (tip - modelled)
            else:
                what = 'stops %.2f mm short of the modelled tip and leaves material there' % (
                    modelled - tip)
            warnings.append("the blind %s mm hole at x, y = (%g, %g) mm has a %g° point modelled, "
                            "but the %s mm drill's point is %g°: it %s. %s"
                            % (name, h['x'], h['y'], round(h['point_angle'], 1), name,
                               round(angle, 1), what, model))
        thin = [h['depth'] for h in hs if self.thickness - h['depth'] < tip + 0.2]
        if thin:
            warnings.append("a blind %s mm hole's drill point comes within 0.2 mm of the "
                            "part's other face, or through it, under a hole %g mm deep"
                            % (name, max(thin)))

    # small end mills: rest machining in pockets whose corners the 3.175 can't reach,
    # one operation per tool
    def corner_tool(self, r, depth):
        return _small_choice(self.plan, _small_fits(r, depth))


def _side_ops(b, setup, a, side, plan, warnings):
    """The operations of one setup, by stage (see _Side)."""
    s = _Side(b, setup, a, side, plan, warnings)
    s._hole_plan()
    s._entries()
    s._plan_cuts()
    s._passes()
    s._slope_ops()
    s._small_tool_ops()
    s._finish_ops()
    s._chamfer_ops()
    s._tab_cut()
    if plan.get('rough') == '6':
        _rough_with_6mm(b, s.ops, s)
    if not b.dry:
        # never drill into a surface that is not flat, nor drill more than the
        # hole needs: a drill whose holes all open in one full circle on a
        # level face keeps its place, since their openings stay flat; one with a
        # hole opening on a step, as on a pocket's edge, goes before the
        # 3.175 mm end mill's passes cut round it: just after the 6 mm end
        # mill's block, so that the collet is changed once, from 6 mm to
        # 3.175 mm, for both the drill and the 3.175 mm end mill (with no 6 mm
        # block, just after the face). All of a drill's holes go together, to
        # save its tool change. On the portaPLUTO midplate an M3 hole sat on a
        # 2 mm pocket's edge, half on the face and half on the pocket floor,
        # and was drilled after the 3.175 mm rest pass, on the step
        main = s.ops['main']
        face_z = a['ztop'] if s.top else a['zbot']
        for q in [q for q in main if getattr(q, 'on_face', False)]:
            uneven = [h for h in q.holes if _uneven_opening(h, s.top)]
            if not uneven:
                continue
            if any(abs(_rim_top(h, s.top) - face_z) > 1e-3 for h in uneven):
                warnings.append('%s: a hole opens on a step below the part face, so its '
                                'drill may enter on the step; check it' % q.name)
                continue
            if not any(o.name == 'Face' or (_manual(o.tool_key) and getattr(o, 'early', False))
                       for o in main):
                continue
            main.remove(q)
            face = next((i for i, o in enumerate(main) if o.name == 'Face'), None)
            six = [i for i, o in enumerate(main) if _manual(o.tool_key) and
                   getattr(o, 'early', False)]
            q.early = True
            main.insert(max(six + [face if face is not None else -1]) + 1, q)
    if plan.get('snip') and not b.dry:
        corners = s.outline_corners()
        main = s.ops['main']
        if corners is not None:
            # before the deburrs, so that they chamfer the corners at the
            # design's radius, not the 6 mm end mill's
            at = next((i for i, q in enumerate(main) if q.name.startswith('Deburr')), len(main))
            main.insert(at, corners)
        if s.top:
            main.append(s.outline_through())
    if not plan.get('finish', True) and not b.dry:
        # build's "finish": false: no finishing passes, which T3 makes; the rough
        # passes then cut to size (build sets the allowances to 0)
        s.ops['main'] = [p for p in s.ops['main'] if p.tool_key != (ENDMILL, 'finish')]
    return s.ops


# how far the bottom setup's cut of a window milled from both sides runs into
# the top setup's (mm)
WINDOW_OVERLAP = 0.5
# how far past its middle each setup drills a through hole drilled from both sides, at full width (mm)
HOLE_OVERLAP = 0.1

# ---------------------------------------------------- roughing with the 6 mm end mill
# build's "rough": 6 (conventions.md, "Roughing with the 6 mm end mill").

ROUGH_6MM = END_ENDMILLS[1][0]  # Spiral O Metal 6*17mm DLC
D6 = END_ENDMILLS[1][1]
# how far the snip-off tabs' outline cut goes past the stock's bottom (mm), so
# that it cuts through however the stock sits
THROUGH_BREAK = 0.5
# the snip-off tabs' width along the outline (mm): narrower than modelled tabs (5 mm), which a tab cut has to reach, since these are snipped by hand
SNIP_TAB_WIDTH = 3.0
# and their height (mm), up from the stock's bottom; the bottom setup's facing takes them off with the stock below the part
SNIP_TAB_HEIGHT = 1.0
# The load rule: the stepover times the depth of each level is at most ADAPTIVE_AREA_6MM (mm^2), the stepover stays between MIN_LOAD_6MM and MAX_LOAD_6MM (half the end mill's width), and a cut goes down in as few levels as that allows, each at most ADAPTIVE_STEPDOWN_6MM deep.
ADAPTIVE_AREA_6MM = 1.8
MIN_LOAD_6MM = 0.2
MAX_LOAD_6MM = 3.0
ADAPTIVE_STEPDOWN_6MM = ADAPTIVE_AREA_6MM / MIN_LOAD_6MM
# the slopes' rough clearing: a tenth of the end mill's width, 3 mm deep at most, with Fusion's fine stepdowns 1 mm apart; its tolerance is the stock model's accuracy, and at Fusion's 0.1 mm re-entries rapid into the floor
SLOPE_ROUGH_6MM = {'tolerance': '0.05mm', 'optimalLoad': '0.6mm', 'maximumStepdown': '3mm',
                   'fineStepdown': '1mm'}
# the outline contours (outline_6mm, outline_through): twice the preset's 0.3 mm, since a contour ramps a whole lap down to each depth and then cuts a lap there
OUTLINE_STEPDOWN_6MM = 0.6
# The 6 mm end mill enters by a helix, of Fusion's own diameter where there is room, and down to HELIX_MIN_6MM (mm) across in a narrower region; a region needs the end mill's radius and ROOM_6MM - D6 / 2 of room for it (cm).
ROOM_6MM = (D6 / 2 + 1.5) / 10
HELIX_MIN_6MM = 1.5
# how far past the part's edge a region reaches into the space beside the part (mm): the end mill's width and 0.2 mm, so that its centre has a way down there
SLOT_REACH_6MM = D6 + 0.2
# The 3.175 mm end mill's rest passes after it.
# Fusion's rest machining goes by an earlier tool's width, not by the stock: on floors from a tool 1.5 mm wider than the 6 mm end mill, whose adaptive clearing leaves out passages it would only just fit; in through openings from one 0.5 mm wider, retracting between the corners, since from the wider tool it recuts the whole wall.
REST_6MM = D6 + 1.5
REST_THROUGH_6MM = D6 + 0.5
ADAPTIVE_LOAD_3MM = 0.3
ADAPTIVE_STEPDOWN_3MM = 6


def _levels_6mm(span, step=None):
    """(stepdown, load), in mm, for the 6 mm end mill's adaptive clearing of a cut `span` mm deep from the pass's top height: the fewest equal levels no deeper than ADAPTIVE_STEPDOWN_6MM, at a load of ADAPTIVE_AREA_6MM over the depth the end mill is engaged at each level (the level, or `step` when that is less: a floor whose walls are lower than the span), from MIN_LOAD_6MM to MAX_LOAD_6MM.
    The stepdown has 5 um added, so that Fusion makes no sliver of a last level."""
    if span <= 0:
        return ADAPTIVE_STEPDOWN_6MM, MAX_LOAD_6MM
    n = max(1, math.ceil(span / ADAPTIVE_STEPDOWN_6MM - 1e-9))
    level = span / n
    ap = min(level, step) if step else level
    load = max(MIN_LOAD_6MM, min(MAX_LOAD_6MM, ADAPTIVE_AREA_6MM / ap))
    return round(level + 0.005, 3), round(load, 3)


def _adaptive(span, deep=None):
    """The 2D adaptive clearing's parameters for a pass `span` mm from its top to its bottom, of which the lowest `deep` mm are copper (_levels_6mm).
    Fusion's defaults are changed twice: a minimum cutting radius of a tenth of the tool leaves a thin wall standing in a corner barely wider than the tool, and its open-pocket detection takes an edge for open and comes in over it at rapid."""
    sd, load = _levels_6mm(span, deep)
    return {'tolerance': '%gmm' % POCKET_TOL, 'doMultipleDepths': 'true',
            'optimalLoad': '%gmm' % load, 'maximumStepdown': '%gmm' % sd,
            'minimumCuttingRadius': '0mm', 'pockets_detectOpenPockets': 'false'}


# The level regions.
# Fusion's 2D adaptive clearing knows nothing of the stock the operations before it left, so each pass is given the region it has to cut and the height the copper there starts at.
# One rule makes them all: at each depth the part has a floor at, the region is where the part is empty from its face down to that depth, and the pass cuts it from the depth the regions above it have been cut to.
# A shelf round a deeper pocket, a boss standing on a floor, a window under a pocket and a pocket open to the side need no rule of their own.

def _flat_copy(body, z):
    """Temporary body `body`, moved from height z to z = 0."""
    m = adsk.core.Matrix3D.create()
    m.translation = adsk.core.Vector3D.create(0, 0, -z)
    adsk.fusion.TemporaryBRepManager.get().transform(body, m)
    return body


def _sections(body, lo, hi):
    """Where the part has copper anywhere between heights lo and hi (cm), seen along Z: the union of its sections just inside lo and hi, just above and below each level face between them, and halfway between those heights, as a temporary body of flat faces at z = 0.
    A part with level floors changes its section only at those heights.
    None where there is none, or where Fusion cannot make the union."""
    tb = adsk.fusion.TemporaryBRepManager.get()
    zs = sorted({round(f.pointOnFace.z, 6) for f in body.faces
                 if isinstance(f.geometry, adsk.core.Plane) and abs(_normal(f).z) > 0.99})
    pts = sorted({lo + 1e-4, hi - 1e-4} |
                 {z + d for z in zs for d in (-1e-4, 1e-4) if lo + 1e-4 < z + d < hi - 1e-4})
    union = None
    # (never at a level face's own height, where the section is that face too)
    for z in pts + [(p + q) / 2 for p, q in zip(pts, pts[1:]) if q - p > 1e-3]:
        w = tb.planeIntersection(body, adsk.core.Plane.create(
            adsk.core.Point3D.create(0, 0, z), adsk.core.Vector3D.create(0, 0, 1)))
        try:
            f = tb.createFaceFromPlanarWires([w]) if w is not None else None
        except RuntimeError:  # a section Fusion cannot cover: the next height has it
            f = None
        if f is None:
            continue
        _flat_copy(f, z)
        if union is None:
            union = f
        elif not tb.booleanOperation(union, f, adsk.fusion.BooleanTypes.UnionBooleanType):
            return None
    return union


def _loop_face(loop, grow=0.0):
    """The area inside a loop of edges, moved out by `grow` cm with round corners, as a temporary flat face body at z = 0; None where Fusion cannot make it."""
    tb = adsk.fusion.TemporaryBRepManager.get()
    try:
        wire, _ = tb.createWireFromCurves([ce.edge.geometry for ce in loop.coEdges])
    except RuntimeError:
        return None
    if wire is None:
        return None
    _flat_copy(wire, loop.boundingBox.minPoint.z)
    base = tb.createFaceFromPlanarWires([wire])
    if grow <= 0 or base is None:
        return base
    best = None
    for sgn in (1, -1):  # the wire's sense decides which way is out
        try:
            ow = wire.wires.item(0).offsetPlanarWire(
                adsk.core.Vector3D.create(0, 0, 1), sgn * grow,
                adsk.fusion.OffsetCornerTypes.CircularOffsetCornerType)
            g = tb.createFaceFromPlanarWires([ow]) if ow is not None else None
        except RuntimeError:
            g = None
        if g is not None and (best is None or g.area > best.area):
            best = g
    return best if best is not None and best.area > base.area else None


def _face_holds(face, p):
    """Whether a planar face at z = 0 holds point p's (x, y)."""
    q = adsk.core.Point3D.create(p.x, p.y, 0)
    ok, prm = face.evaluator.getParameterAtPoint(q)
    return bool(ok and face.evaluator.isParameterOnFace(prm))


def _on_any(body, x, y):
    """Whether one of a flat temporary body's faces holds (x, y)."""
    p = adsk.core.Point3D.create(x, y, 0)
    return body is not None and any(_face_holds(f, p) for f in body.faces)


def _dense_ring(loop):
    """A loop as an XY polygon (cm), its curves sampled every 0.2 mm."""
    ring = []
    for pc in _loop_pieces(loop):
        n = 1 if isinstance(pc['edge'].geometry, adsk.core.Line3D) else \
            max(8, int(pc['len'] / 0.02))
        ring += [(p.x, p.y) for p in (_point_on(pc, pc['len'] * k / n) for k in range(n))]
    return ring


def _face_rings(face):
    """(outer ring, [inner rings]) of a flat face (_dense_ring)."""
    outer, inner = None, []
    for lp in face.loops:
        if lp.isOuter:
            outer = _dense_ring(lp)
        else:
            inner.append(_dense_ring(lp))
    return outer, inner


def _region_room(rings, edges):
    """The point of a region (its rings, and their _Edges) farthest from its edges: (that distance, x, y), in cm."""
    full = (rings[0], rings[1], None)
    xs, ys = [q[0] for q in rings[0]], [q[1] for q in rings[0]]
    x0, y0, w, h = min(xs), min(ys), max(xs) - min(xs), max(ys) - min(ys)
    reach = max(w, h)
    n = 36

    def room(x, y):
        return edges.near(x, y, reach) if _in_profile(full, x, y) else -1.0
    best = max((room(x0 + w * i / n, y0 + h * j / n), x0 + w * i / n, y0 + h * j / n)
               for i in range(n + 1) for j in range(n + 1))
    for i in range(-4, 5):
        for j in range(-4, 5):
            x, y = best[1] + w / n * i / 4, best[2] + h / n * j / 4
            c = room(x, y)
            if c > best[0]:
                best = (c, x, y)
    return best


class _Edges:
    """A region's edges (its rings, cm), indexed on a grid for distance queries."""

    def __init__(self, rings, cell=0.25, chains=()):
        self.cell, self.cells = cell, {}
        # a ring closes on itself; a chain is an open polyline
        spans = [zip(r, r[1:] + r[:1]) for r in ([rings[0]] + list(rings[1]) if rings else [])]
        for span in spans + [zip(c, c[1:]) for c in chains]:
            for (x0, y0), (x1, y1) in span:
                for i in range(int(math.floor(min(x0, x1) / cell)),
                               int(math.floor(max(x0, x1) / cell)) + 1):
                    for j in range(int(math.floor(min(y0, y1) / cell)),
                                   int(math.floor(max(y0, y1) / cell)) + 1):
                        self.cells.setdefault((i, j), []).append((x0, y0, x1, y1))

    def near(self, x, y, reach):
        """The distance from (x, y) to the nearest edge, or `reach` with none that near."""
        return self.closest(x, y, reach)[0]

    def closest(self, x, y, reach):
        """(distance, x, y) of the edges' point nearest (x, y) within `reach`; (reach, None, None) with none that near."""
        c, best, at = self.cell, reach, (None, None)
        for i in range(int(math.floor((x - reach) / c)), int(math.floor((x + reach) / c)) + 1):
            for j in range(int(math.floor((y - reach) / c)), int(math.floor((y + reach) / c)) + 1):
                for x0, y0, x1, y1 in self.cells.get((i, j), ()):
                    dx, dy = x1 - x0, y1 - y0
                    n2 = dx * dx + dy * dy
                    u = 0.0 if n2 == 0 else max(0.0, min(1.0, ((x - x0) * dx + (y - y0) * dy) / n2))
                    d = math.hypot(x - x0 - u * dx, y - y0 - u * dy)
                    if d < best:
                        best, at = d, (x0 + u * dx, y0 + u * dy)
        return (best,) + at


def _cut_whole(face, members, copper, edges, r, cusp=CORNER_CUSP, across=False):
    """Whether an end mill of radius r (cm) cuts a region whole: at every point of its walls, 0.5 mm apart, the end mill touching the wall there stands clear of the region's other edges, to within `cusp` mm.
    An inside corner tighter than the end mill fails, and so does a strip narrower than it.
    With `across`, only a gap between two walls fails, not a corner: an edge across the end mill from the wall it touches, within 60 degrees of straight across, or the end mill's centre in the copper.
    Only the walls of the empty pieces the region was grown from (`members`, flat faces) count, with copper (a flat body) behind them: in the space beside the part, where the region ends or runs along the part's outline, nothing is left to cut."""
    e = 0.002  # cm
    for lp in face.loops:
        for pc in _loop_pieces(lp):
            d = min(1e-3, pc['len'] / 4)

            def normal(s):  # the point at s, and the direction left of the piece there
                p, q = _point_on(pc, max(0.0, s - d)), _point_on(pc, min(pc['len'], s + d))
                n = math.hypot(q.x - p.x, q.y - p.y) or 1.0
                m = _point_on(pc, s)
                return m.x, m.y, -(q.y - p.y) / n, (q.x - p.x) / n
            x, y, nx, ny = normal(pc['len'] / 2)
            # the side the region lies on; a wall has one of the pieces on that side and copper on the other
            sgn = 1 if _face_holds(face, adsk.core.Point3D.create(x + nx * e, y + ny * e, 0)) else -1
            q = adsk.core.Point3D.create(x + sgn * nx * e, y + sgn * ny * e, 0)
            if not (any(_face_holds(m, q) for m in members) and
                    _on_any(copper, x - sgn * nx * e, y - sgn * ny * e)):
                continue
            n = max(1, int(pc['len'] / 0.05))
            for k in range(n + 1):
                x, y, nx, ny = normal(pc['len'] * k / n)
                cx, cy = x + sgn * nx * r, y + sgn * ny * r
                dist, qx, qy = edges.closest(cx, cy, r)
                if dist < r - cusp / 10 and (not across or (
                        (qx - cx) * sgn * nx + (qy - cy) * sgn * ny > 0.5 * dist)):
                    return False
                if across and _on_any(copper, cx, cy):
                    return False  # its centre is past the wall on the gap's far side
    return True


def _free_reach(plan, side, depth, a):
    """How far (mm) past the part's outline the space beside the part is empty when this setup's passes cut down to `depth` mm below its face: the slot the outline cut has left by then, as wide as the 6 mm end mill, down to the tab band; all round a part cut free (the bottom setup with snip-off tabs) and beside stock of the part's own size; the end cut's groove beside a part held by its sides.
    The regions reach that far, and 0.2 mm, past the part's edge, so that the end mill runs past an open side and comes in from there. 0 where copper stands beside the part."""
    if not plan['outline']:
        return (_end_tool(plan)[1] if plan.get('ends') else D6) + 0.2
    if plan.get('snip') and side == 'bottom':
        return SLOT_REACH_6MM
    tab = plan['tab']
    band = (a['ztop'] - (tab['z'] + tab['band'] / 2) if side == 'top'
            else tab['z'] - tab['band'] / 2 - a['zbot'])
    return SLOT_REACH_6MM if depth <= band + 1e-6 else 0.0


def _tool_limit(tool, plan, side):
    """How deep below the part's face an end mill (a row of END_ENDMILLS) cuts in this setup: its flute, less 0.5 mm, from the stock's top."""
    return tool[2] - 0.5 - (plan['margin_top'] if side == 'top' else plan['margin_bottom'])


def _through_cut(tool, a, plan, side):
    """How deep (mm below this setup's face) an end mill cuts the openings through the part in this setup, or None where it cuts none: from the top, THROUGH_BREAK past the part's far face where its flute reaches that far; else as deep as it reaches, and the bottom setup cuts the rest, WINDOW_OVERLAP into the top's cut."""
    thickness = a['ztop'] - a['zbot']
    full = thickness + THROUGH_BREAK
    top = min(full, _tool_limit(tool, plan, 'top'))
    if side == 'top':
        return top if top > 0 else None
    if plan['sides'] < 2 or top >= full - 1e-6:
        return None
    return min(thickness - top + WINDOW_OVERLAP, _tool_limit(tool, plan, 'bottom'))


def _is_hole(face, holes):
    """Whether a flat face lies within the disk of one of the part's round holes, which the drills and bores cut: the whole disk, or the piece of it where a hole breaks into a pocket or a wall."""
    ring = _face_rings(face)[0]
    return bool(ring) and any(
        all(math.hypot(x * 10 - h['x'], y * 10 - h['y']) < h['dia'] / 2 + 2e-3 for x, y in ring)
        for h in holes)


def _side_way_in(rings, edges, outline, free_windows, reach):
    """Where the 6 mm end mill comes down beside the part for a region (its rings, and their _Edges): a point of the region outside the part's outline (`outline`, a loop), half the reach (cm) out from the middle of the longest stretch of the outline with room for the end mill there, or the most open point of a window the top setup has cut through (`free_windows`, loops); (x, y) in cm, or None."""
    need = D6 / 20 + 0.005
    full = (rings[0], rings[1], None)
    oring = _loop_ring(outline)

    def fits(x, y):
        return edges.near(x, y, need) >= need and _in_profile(full, x, y)
    runs, run = [], []
    for pc in _loop_pieces(outline):
        n = max(1, int(pc['len'] / 0.1))
        for k in range(n):
            s = pc['len'] * (k + 0.5) / n
            d = min(1e-3, pc['len'] / 4)
            p, q, m = _point_on(pc, s - d), _point_on(pc, s + d), _point_on(pc, s)
            ln = math.hypot(q.x - p.x, q.y - p.y) or 1.0
            nx, ny = (q.y - p.y) / ln, -(q.x - p.x) / ln
            if _inside(oring, m.x + nx * 0.005, m.y + ny * 0.005):
                nx, ny = -nx, -ny
            c = (m.x + nx * reach / 2, m.y + ny * reach / 2)
            if fits(*c):
                run.append(c)
            elif run:
                runs.append(run)
                run = []
    if run:
        runs.append(run)
    if runs:
        best = max(runs, key=len)
        return best[len(best) // 2]
    for lp in free_windows:
        ring = _dense_ring(lp)
        c, x, y = _region_room((ring, []), _Edges((ring, [])))
        if c >= need and fits(x, y):
            return x, y
    return None


def _level_regions(a, plan, side, cut_windows=()):
    """The regions the 6 mm end mill clears in one setup, and the 3.175 mm end mill's rest passes after it, shallowest first; each a dict:

      face     the region, a temporary flat face at z = 0
      rings    its (outer ring, [inner rings]) (cm)
      depth    how deep the part is empty there, in mm below this setup's face;
               `through` for an opening through the part
      top      the depth the copper starts at: that of the deepest region
               above it that the 6 mm end mill cuts, or None at the stock's top
      cut6, cut3   how deep the 6 mm and the 3.175 mm end mills cut it here
               (their flutes' reach, or less for an opening cut from both
               sides); None where that tool makes no pass in this setup
      room     the most room the end mill has in it (cm), at `open` (x, y)
      entry    where the end mill comes in from beside the part, or None: a helix
      fit      whether the 6 mm end mill cuts it
      whole    whether the 6 mm end mill reaches all its walls (_cut_whole)
      floors   the pocket floors at its depth (tempIds); windows: the indices in
               a['windows'] of the openings through the part

    At each depth the part has a pocket floor at, the regions are the pieces of the area the part leaves empty from its face down to there, inside its outline.
    A piece that a deeper level has unchanged is left to that level, so that it is cut once, as deep as it goes.
    Where the space beside the part is empty (_free_reach), each piece reaches that far past the part's edge.
    The openings through the part are the last level; in the bottom setup, those the top setup has cut through (`cut_windows`, indices) count as space beside the part.
    The disks of round holes are left out."""
    body = a['body']
    bb = body.boundingBox
    top = side == 'top'
    tb = adsk.fusion.TemporaryBRepManager.get()
    DIFF = adsk.fusion.BooleanTypes.DifferenceBooleanType
    faces = [f for f in (a['top_face'], a['bottom_face']) if f is not None]
    outline = _outline_loop(faces)[0] if faces else None
    inside = _loop_face(outline) if outline is not None else None
    if inside is None:
        return []
    floors = [f for f in a['floors'] if f['side'] == side and f['role'] == 'pocket']
    thickness = a['ztop'] - a['zbot']
    six, small = END_ENDMILLS[1], END_ENDMILLS[0]
    levels = []  # (depth, through)
    for d in sorted({round(f['depth'], 4) for f in floors}):
        if d > POCKET_FLOOR_ALLOWANCE + 1e-6:
            levels.append((d, False))
    if a['windows'] and any(_through_cut(t, a, plan, side) for t in (six, small)):
        levels.append((thickness, True))
    free = [a['windows'][i]['loop'] for i in cut_windows] if not top else []
    made = []  # per level: (depth, through, copper, [pieces of empty area])
    for d, through in levels:
        lo, hi = ((bb.maxPoint.z - d / 10, bb.maxPoint.z) if top else
                  (bb.minPoint.z, bb.minPoint.z + d / 10))
        copper = _sections(body, lo, hi)
        empty = tb.copy(inside)
        ok = copper is None or tb.booleanOperation(empty, copper, DIFF)
        for lp in free if not through else []:
            w = _loop_face(lp)
            ok = ok and w is not None and tb.booleanOperation(empty, w, DIFF)
        if not ok:
            continue
        made.append((d, through, copper,
                     [f for f in empty.faces if not _is_hole(f, a['holes'])]))
    out = []
    for k, (d, through, copper, pieces) in enumerate(made):
        # a piece the next level has unchanged is cut there
        same = lambda f, g: abs(f.area - g.area) < 1e-6 + 1e-6 * f.area and \
            _face_holds(g, f.pointOnFace)
        pieces = [f for f in pieces
                  if not any(same(f, g) for _, _, _, later in made[k + 1:] for g in later)]
        if not pieces:
            continue
        reach = _free_reach(plan, side, d, a) / 10
        regions = [(f, [f]) for f in pieces]
        if reach > 0:
            grown = _grow_pieces(pieces, inside, outline, copper, reach)
            if grown is not None:
                regions = grown
        for face, members in regions:
            rings = _face_rings(face)
            edges = _Edges(rings)
            room, ox, oy = _region_room(rings, edges)
            entry = _side_way_in(rings, edges, outline, free, reach) if reach > 0 else None
            held = lambda p: _face_holds(face, p)
            if through:
                wins = [i for i, w in enumerate(a['windows'])
                        if _ring_clearance((rings[0], rings[1], None),
                                           *_loop_ring(w['loop'])[0]) < 2e-3]
                fls = []
                cut6, cut3 = (_through_cut(t, a, plan, side) for t in (six, small))
            else:
                wins = []
                fls = [f['face'].tempId for f in floors
                       if abs(f['depth'] - d) < 1e-3 and held(f['face'].pointOnFace)]
                cut6, cut3 = (min(d, _tool_limit(t, plan, side)) for t in (six, small))
            if not fls and not wins:
                continue  # over a slope or a hole only: their own passes cut it
            # the regions above it: those that hold its whole outline
            edge = rings[0][::max(1, len(rings[0]) // 12)]
            above = [r for r in out if r['fit'] and r['cut6'] is not None and
                     r['cut6'] < d - 1e-6 and all(_within(r['rings'], x, y) for x, y in edge)]
            out.append({
                'face': face, 'rings': rings, 'depth': d, 'through': through,
                'top': max((r['cut6'] for r in above), default=None),
                'cut6': cut6, 'cut3': cut3, 'room': room, 'open': (ox, oy), 'entry': entry,
                'fit': room >= ROOM_6MM or (entry is not None and room >= D6 / 20 + 0.02),
                'whole': _cut_whole(face, members, copper, edges, D6 / 20),
                'floors': fls, 'windows': wins})
    return out


def _within(rings, x, y):
    """Whether (x, y) lies in a region (its rings) or on its edge."""
    rg = (rings[0], rings[1], None)
    return _in_profile(rg, x, y) or _ring_clearance(rg, x, y) < 2e-3


def _grow_pieces(pieces, inside, outline, copper, reach):
    """The pieces of empty area (flat faces), each grown `reach` cm past the part's outline where the space beside the part is empty: the pieces moved out by that much, kept within that distance of the outline, less the copper.
    Pieces that the space joins come back as one region.
    Returns [(face, the pieces in it)], or None where Fusion cannot make them."""
    tb = adsk.fusion.TemporaryBRepManager.get()
    B = adsk.fusion.BooleanTypes
    bound = _loop_face(outline, reach)
    if bound is None:
        return None
    area = None
    for f in pieces:
        g = _loop_face([lp for lp in f.loops if lp.isOuter][0], reach)
        if g is None:
            return None
        if area is None:
            area = g
        elif not tb.booleanOperation(area, g, B.UnionBooleanType):
            return None
    if not tb.booleanOperation(area, bound, B.IntersectionBooleanType):
        return None
    if copper is not None and not tb.booleanOperation(area, copper, B.DifferenceBooleanType):
        return None
    out = []
    for f in area.faces:
        members = [p for p in pieces if _face_holds(f, p.pointOnFace)]
        if members:
            out.append((f, members))
    return out if sum(len(m) for _, m in out) == len(pieces) else None


def _draw_face(sk, face):
    """Draw a planar face's loops (lines, arcs, circles; anything else as a fitted spline) in sketch sk, end to end; the curves."""
    L, A = sk.sketchCurves.sketchLines, sk.sketchCurves.sketchArcs
    out = []
    for lp in face.loops:
        ring = []
        for ce in lp.coEdges:
            g = ce.edge.geometry
            if isinstance(g, adsk.core.Line3D):
                ring.append(L.addByTwoPoints(g.startPoint, g.endPoint))
            elif isinstance(g, adsk.core.Arc3D):
                ev = ce.edge.evaluator
                _, t0, t1 = ev.getParameterExtents()
                _, m = ev.getPointAtParameter((t0 + t1) / 2)
                ring.append(A.addByThreePoints(g.startPoint, m, g.endPoint))
            elif isinstance(g, adsk.core.Circle3D):
                ring.append(sk.sketchCurves.sketchCircles.addByCenterRadius(g.center, g.radius))
            else:
                ev = ce.edge.evaluator
                _, t0, t1 = ev.getParameterExtents()
                pc = adsk.core.ObjectCollection.create()
                for i in range(17):
                    pc.add(ev.getPointAtParameter(t0 + (t1 - t0) * i / 16)[1])
                ring.append(sk.sketchCurves.sketchFittedSplines.add(pc))
        ends = [p for c in ring if not isinstance(c, adsk.fusion.SketchCircle)
                for p in (c.startSketchPoint, c.endSketchPoint)]
        for i, p_ in enumerate(ends):
            for q_ in ends[i + 1:]:
                if p_.isValid and q_.isValid and p_ != q_ and \
                        p_.geometry.distanceTo(q_.geometry) < 1e-5:
                    p_.merge(q_)
        out += ring
    return out


def _plan_levels(root, a, plan, warnings):
    """build's "rough": 6: each setup's level regions (_level_regions), those the 6 mm end mill cuts drawn in sketches of their own, which its passes and the rest passes select whole, with the points they enter at.
    Returns {'top': regions, 'bottom': regions, 'floors': the tempIds of the pocket floors a 6 mm pass cuts, 'windows': the indices of the openings through the part one cuts}."""
    out = {'floors': set(), 'windows': set()}
    cut_through = []
    full = a['ztop'] - a['zbot'] + THROUGH_BREAK
    for side in ('top', 'bottom')[:plan['sides']]:
        regions = _level_regions(a, plan, side, cut_through)
        for k, r in enumerate(regions):
            if not r['fit']:
                continue
            if r['cut6'] is not None:
                out['floors'] |= set(r['floors'])
                out['windows'] |= set(r['windows'])
                if side == 'top' and r['through'] and r['cut6'] >= full - 1e-6:
                    cut_through += r['windows']
                if not r['through'] and r['cut6'] < r['depth'] - 1e-6:
                    warnings.append("the 6 mm end mill's flute reaches %g mm below the %s face, "
                                    'short of the pocket floor %g mm deep; the 3.175 mm end mill '
                                    'cuts what is left, if it reaches' % (
                                        round(r['cut6'], 2), side, r['depth']))
            sk = root.sketches.add(root.xYConstructionPlane)
            sk.name = LAYOUT_SKETCH + ' region %s %d' % (side, k)
            sk.isVisible = False
            _draw_face(sk, r['face'])
            P = lambda xy: sk.sketchPoints.add(adsk.core.Point3D.create(xy[0], xy[1], 0))
            r.update(sketch=sk, entry_point=P(r['entry']) if r['entry'] else None,
                     open_point=P(r['open']))
        out[side] = regions
    return out


def _emptied(levels, side, x, y, depth, r):
    """Whether the 6 mm end mill's passes in this setup leave a column of radius r (cm) at (x, y) empty down to `depth` mm: an entry there needs no hole."""
    for reg in levels.get(side, []):
        if reg['fit'] and reg['cut6'] is not None and reg['cut6'] >= depth - 1e-6:
            rg = (reg['rings'][0], reg['rings'][1], None)
            if _in_profile(rg, x, y) and _ring_clearance(rg, x, y) >= r:
                return True
    return False


def _sel_regions(regions, param='pockets'):
    """A selection of regions, each the whole of its sketch, with the tool inside: as pockets, so that the copper standing in a region is a hole in it, or as contours.
    Fusion pockets each region on its own, and one with no entry in it not at all.
    A whole sketch needs none of a chain's bookkeeping: the tool's side does not hang on which way its first curve was drawn, or on which setup looks at it."""
    def f(params):
        v = params.itemByName(param).value
        sels = v.getCurveSelections()
        s = sels.createNewSketchSelection()
        s.inputGeometry = [r['sketch'] for r in regions]
        s.loopType = adsk.cam.LoopTypes.AllLoops
        s.sideType = adsk.cam.SideTypes.AlwaysInsideSideType
        v.applyCurveSelections(sels)
    return f


def _level_ops(side):
    """The 6 mm end mill's passes on this setup's level regions and the 3.175 mm end mill's rest passes after them, as (_Pending, ...) lists in the order they run.
    Regions that start and end at the same heights and enter the same way share an operation."""
    m = side.m
    # the stock's top once the face is roughed, in mm above the part's face
    high = side.allow if side.facing else m

    def heights(r, cut):
        # where the copper starts, in mm above the part's face, and where the pass starts: there, or at the stock's top where it comes down beside the part, in space no earlier pass of this setup has cut
        copper = high if r['top'] is None else POCKET_FLOOR_ALLOWANCE - r['top']
        start = m if r['top'] is None and r['entry'] else copper
        floor = not r['through'] and cut >= r['depth'] - 1e-6
        return (start + cut, copper + cut), {
            'topHeight_mode': "'from stock top'", 'topHeight_offset': '%.4fmm' % (start - m),
            'bottomHeight_mode': "'from stock top'", 'bottomHeight_offset': '%.4fmm' % -(m + cut),
            # the finishing pass takes the last of a floor
            'useStockToLeave': 'true', 'simpleStockToLeave': 'false', 'stockToLeave': '0mm',
            'verticalStockToLeave': '%gmm' % (POCKET_FLOOR_ALLOWANCE if floor else 0.0)}

    def name(r, what):
        return ('Windows' if r['through'] else 'Pockets %g mm' % round(r['depth'], 3)) + what
    fit = [r for r in side.levels if r['fit']]
    groups = {}
    for r in fit:
        if r['cut6'] is not None:
            groups.setdefault((r['top'], r['cut6'], r['through'], r['entry'] is None), []).append(r)
    six = []
    for (_, cut, _, helix), regs in groups.items():
        (span, deep), hs = heights(regs[0], cut)
        params = dict(_adaptive(span, deep), **hs)
        select = _sel_regions(regs)
        if helix:
            dia = min(0.95 * D6, 2 * (min(r['room'] for r in regs) * 10 - D6 / 2 - 0.1))
            params.update(rampType="'helix'", helicalRampDiameter='%.3fmm' % max(HELIX_MIN_6MM, dia))
        else:
            # down beside the part, at a point with no hole
            params.update(rampType="'predrill'")
            select = _both(select, _sel_faces('predrillPositions', [r['entry_point'] for r in regs]))
        six.append(_Pending(side.setup, 'adaptive2d', (ROUGH_6MM, None), name(regs[0], ' (6 mm)'),
                            params, select, False))
    groups = {}
    for r in fit:
        # no rest pass where the 6 mm end mill reaches every wall
        if r['cut3'] is not None and not r['whole']:
            groups.setdefault((r['top'], r['cut3'], r['through']), []).append(r)
    rest = []
    for (_, cut, through), regs in groups.items():
        (span, deep), hs = heights(regs[0], cut)
        if through:
            # between corners it retracts, and so cannot enter at given points: it plunges into each corner from the opening beside it
            params = dict(POCKET, doMultipleDepths='true', useRestMachining='true',
                          restMaterialCutterDiameter='%gmm' % REST_THROUGH_6MM,
                          keepToolDown='false', rampType="'plunge'", **hs)
            strategy, select = 'pocket2d', _sel_regions(regs)
        else:
            # straight down where the 6 mm end mill has emptied the column
            params = dict(_adaptive(span, deep), optimalLoad='%gmm' % ADAPTIVE_LOAD_3MM,
                          maximumStepdown='%gmm' % ADAPTIVE_STEPDOWN_3MM,
                          useRestMachining='true', restMaterialCutterDiameter='%gmm' % REST_6MM,
                          rampType="'predrill'", **hs)
            strategy = 'adaptive2d'
            select = _both(_sel_regions(regs),
                           _sel_faces('predrillPositions', [r['open_point'] for r in regs]))
        rest.append(_Pending(side.setup, strategy, (ENDMILL, 'rough'), name(regs[0], ' (rest)'),
                             params, select, False))
    return six, rest


def _rough_with_6mm(b, ops, side):
    """build's "rough": 6: the 6 mm end mill's passes on the setup's level regions go in with its outline cut, face and slope clearing, which _Side made, as one block: every tool with a 6 mm shank goes in by hand, so the block runs early and in one piece (_run_order keeps an `early` operation ahead of those after it), the outline cut first, since the regions open onto its slot, then the face, then the regions from the shallowest down.
    The 3.175 mm end mill's rest passes follow the block."""
    if b.dry:  # the tools' slots
        b.op(None, 'adaptive2d', (ROUGH_6MM, None), 'rough (6 mm)', {})
        if any(r['fit'] and r['cut3'] is not None and not r['whole'] for r in side.levels):
            b.op(None, 'adaptive2d', (ENDMILL, 'rough'), 'rest', {})
        return
    six, rest = _level_ops(side)
    main = ops['main']
    manual = [p for p in main if _manual(p.tool_key)]
    first = [p for p in manual if p.name.startswith('Outline')] + [
        p for p in manual if p.name == 'Face']
    block = first + six + [p for p in manual if p not in first]
    for p in block:
        p.early = True
    # where the block goes: at its first operation's place, or, with none of _Side's in it, after the end cut
    at = min([main.index(p) for p in manual] or
             [1 + max([i for i, p in enumerate(main) if p.name.startswith('Ends')] or [-1])])
    ops['main'] = main[:at] + block + rest + [p for p in main[at:] if p not in manual]


def _outline_corner_radius(a):
    """The smallest inside corner (mm) of the part's outline seen along Z (_outline_loop): 0 at a sharp one, None with none."""
    faces = [f for f in (a['top_face'], a['bottom_face']) if f is not None]
    if not faces:
        return 0.0
    loop = _outline_loop(faces)[0]
    pcs = _clockwise(_loop_pieces(loop))
    ring = _loop_ring(loop)
    r = None

    def heading(pc, at):
        p0 = _point_on(pc, max(0.0, at - 1e-3))
        p1 = _point_on(pc, min(pc['len'], at + 1e-3))
        d = math.hypot(p1.x - p0.x, p1.y - p0.y)
        return (p1.x - p0.x) / d, (p1.y - p0.y) / d
    for i, pc in enumerate(pcs):
        g = pc['edge'].geometry
        if isinstance(g, (adsk.core.Arc3D, adsk.core.Circle3D)) and                 not _inside(ring, g.center.x, g.center.y):
            r = mm(g.radius) if r is None else min(r, mm(g.radius))
        elif not isinstance(g, (adsk.core.Line3D, adsk.core.Arc3D, adsk.core.Circle3D)):
            return 0.0
        nx = pcs[(i + 1) % len(pcs)]
        d0, d1 = heading(pc, pc['len']), heading(nx, 0.0)
        # clockwise, an inside corner turns left
        if d0[0] * d1[1] - d0[1] * d1[0] > 0.05:
            return 0.0
    return r


def _uneven_opening(h, top):
    """Whether hole h opens on this setup's side in anything but one full circle
    on one level face: on a pocket's edge or a step, where a drill started
    after the cuts round it would enter on a step and walk."""
    f = h['face']
    rim = _rim(h, top)
    if len(rim) != 1 or not isinstance(rim[0].geometry, adsk.core.Circle3D):
        return True
    other = _other_face(rim[0], f)
    return other is None or not isinstance(other.geometry, adsk.core.Plane) or \
        abs(abs(other.geometry.normal.z) - 1) > 1e-6


def _rim(h, top):
    """The edges of hole h's wall at its opening on this setup's side, those
    reaching the opening's level (mm)."""
    f = h['face']
    bbs = [e.boundingBox for e in f.edges]
    z = max(bb.maxPoint.z for bb in bbs) if top else min(bb.minPoint.z for bb in bbs)
    return [e for e in f.edges
            if abs((e.boundingBox.maxPoint.z if top else e.boundingBox.minPoint.z) - z) < 1e-4]


def _rim_top(h, top):
    """The level (mm) of the highest part of hole h's rim on this setup's side."""
    bbs = [e.boundingBox for e in h['face'].edges]
    return (max(bb.maxPoint.z for bb in bbs) if top else min(bb.minPoint.z for bb in bbs)) * 10


def _delete_previous(cam, design):
    for s in [s for s in cam.setups if s.name.endswith(SETUP_TAG)] if cam else []:
        s.deleteMe()
    for n in [n for n in cam.ncPrograms if SETUP_TAG in n.name] if cam else []:
        n.deleteMe()
    root = design.rootComponent
    for sk in [sk for sk in root.sketches if sk.name.startswith(LAYOUT_SKETCH)]:
        sk.deleteMe()
    for pl in [pl for pl in root.constructionPlanes if pl.name.startswith(LAYOUT_SKETCH)]:
        pl.deleteMe()
    for occ in [o for o in root.occurrences if o.component.name.startswith(VISE_PREFIX)
                or o.component.name in (TABS_COMPONENT, FACES_COMPONENT, PART_COMPONENT)]:
        occ.deleteMe()
    for bf in [f for f in root.features.baseFeatures if f.name == SNIPPED_STOCK]:
        bf.deleteMe()  # an earlier build's bottom stock (bottom_stock)
    for mv in [f for f in root.features.moveFeatures if f.name == TURN_FEATURE]:
        mv.deleteMe()  # turns the design's body back
    turn = design.attributes.itemByName(*TURN_ATTR)
    if turn is not None:
        turn.deleteMe()
    # what a build in the old recipe mode saved on the design
    attr = design.attributes.itemByName('carvera-cam', 'layout')
    if attr is not None:
        attr.deleteMe()
    for attr in design.findAttributes(*HIDDEN_ATTR):
        body = adsk.fusion.BRepBody.cast(attr.parent)
        attr.deleteMe()
        if body is not None:
            body.isLightBulbOn = True


def _user_prefix(args):
    """Who the programs are for, put first in their names: args["user"], else
    the initials of the Fusion account's name (conventions.md, "NC programs")."""
    user = args.get('user')
    if user is None:
        try:
            full = _app().currentUser.displayName or ''
        except Exception:
            full = ''
        user = ''.join(w[0] for w in full.split() if w[0].isalpha()).upper()
    user = re.sub(r'[^A-Za-z0-9-]+', '', str(user))
    if not user:
        raise RuntimeError('args["user"] is required: the initials or name to put first in the '
                           'names of the NC programs')
    return user


def _nc_program(cam, name, ops, post):
    ni = cam.ncPrograms.createInput()
    ni.displayName = name + ' ' + SETUP_TAG
    ni.operations = ops
    _try_set(ni.parameters, 'nc_program_name', "'%s'" % name)
    _try_set(ni.parameters, 'nc_program_filename', "'%s'" % name)
    nc = cam.ncPrograms.add(ni)
    if post is not None:
        nc.postConfiguration = post
    return nc


STOCK_FIT = 0.01  # mm: stock this close to the part's size is the part's size
MIN_FRAME = 3.0   # mm of stock left outside the outline cut in window machining


def _bottom_work(a):
    """What only a bottom setup can cut: pocket floors facing down, and holes open
    only at the bottom. Through holes and windows are cut from the top."""
    return ([f for f in a['floors'] if f['side'] == 'bottom' and f['role'] == 'pocket'],
            [h for h in a['holes'] if h['side'] == 'bottom'])


def _strategy(a, stock, sides, outline_d=ENDMILL_D):
    """How the stock is machined into the part.

    outline: the stock is larger than the part in both X and Y, by the outline cut
      (`outline_d` wide, its end mill) and MIN_FRAME on every side, so the part
      is cut out of it (window
      machining): an outline cut round the part, which leaves four tabs holding
      it, and a last program that cuts the tabs. Stock of the part's own X and Y
      size needs neither; its outline must then be the rectangle the stock is.
    ends: the stock is the part's size along the design's Y only (see
      _quarter_turn for X), and the part is longer than the jaws are wide: the
      vise holds the part by its sides, and an end cut frees its ends first,
      through the stock, with the first of END_ENDMILLS whose flute reaches
      (end_tool). Any other stock is refused.
    sides: 2, a top and a flipped bottom setup, when the bottom has features to
      cut or stock to face (stock["bottom"] above 0); else 1, the top setup
      alone, with the part on the stock's bottom. `sides` (1 or 2) overrides.
    """
    size = {'x': a['size'][0], 'y': a['size'][1]}
    for k, s in size.items():
        if stock[k] < s - STOCK_FIT:
            raise RuntimeError('the stock is %g mm along %s but the part is %g mm'
                               % (stock[k], k.upper(), s))
    fit = [k for k, s in size.items() if abs(stock[k] - s) <= STOCK_FIT]
    outline = not fit
    ends = fit == ['y']  # see _quarter_turn: a fit along X is turned to Y first
    if fit == ['x']:
        raise RuntimeError('the stock fits the part along X only; give the stock as the design '
                           'has it, so that build can turn the part')
    if ends:
        # held by its own sides, which the jaws grip; the cuts that free its ends
        # run outside the jaws only if the part is longer than they are wide
        if size['x'] <= FX_JAW_WIDTH + 1e-3:
            raise RuntimeError(
                'the stock fits the part along one side only, so the vise must hold the part '
                'by that side and its ends are cut free; the part is %g mm long that way, which '
                'must exceed the width of the jaws, %.1f mm, so that the end cuts run clear of them. '
                'Give stock larger than the part on every side, or of its own X and Y size'
                % (size['x'], FX_JAW_WIDTH))
        end_tool = next((t for t in END_ENDMILLS if t[2] >= stock['z'] + END_BREAK - 1e-6), None)
        if end_tool is None:
            raise RuntimeError('the end cut goes through the whole stock and %g mm past it, %g mm '
                               'deep, and no end mill reaches that far (the longest flute is %g '
                               'mm); give stock larger than the part on every side'
                               % (END_BREAK, stock['z'] + END_BREAK, END_ENDMILLS[-1][2]))
    elif len(fit) == 2:
        faces = [f for f in (a['top_face'], a['bottom_face']) if f is not None]
        ring = _outline_loop(faces)[1] if faces else None
        if ring is None or _ring_area(ring) * 100 < size['x'] * size['y'] * (1 - 1e-3):
            raise RuntimeError("the stock is the part's size, but the part's outline is not "
                               'the rectangle the stock is, so it still needs an outline cut: '
                               'give stock larger than the part, which is then cut out of it')
    else:
        # window machining: the outline cut, one end mill wide, must leave a frame of
        # stock round it on every side, to hold the part through its tabs and to
        # take the vise's grip
        y_off = stock.get('y_offset', 10)
        spare_y = stock['y'] - size['y']
        mode = stock.get('y_mode', 'back')
        spare_x = stock['x'] - size['x']
        x_off = stock.get('x_offset', 10)
        x_mode = stock.get('x_mode', 'center')
        margins = {'-X': x_off if x_mode == 'left' else spare_x - x_off if x_mode == 'right'
                   else spare_x / 2,
                   '+X': x_off if x_mode == 'right' else spare_x - x_off if x_mode == 'left'
                   else spare_x / 2,
                   '+Y': y_off if mode == 'back' else spare_y - y_off if mode == 'front'
                   else spare_y / 2,
                   '-Y': spare_y - y_off if mode == 'back' else y_off if mode == 'front'
                   else spare_y / 2}
        need = outline_d + MIN_FRAME
        short = ['%s %.2f mm' % (k, v) for k, v in margins.items() if v < need - 1e-3]
        if short:
            raise RuntimeError(
                'the stock must reach at least %.2f mm past the part on every side (the %g mm '
                'outline cut plus a %g mm frame of stock that holds the part through its tabs), '
                'or be of the part\'s own X and Y size; it reaches %s past it'
                % (need, outline_d, MIN_FRAME, ', '.join(short)))
    floors, holes = _bottom_work(a)
    # the design's chamfers on the bottom, which only a bottom setup cuts
    chamfers = [c for c in a.get('chamfers', []) if c['side'] == 'bottom']
    if sides is None:
        sides = 2 if floors or holes or chamfers or stock.get('bottom', 0) > 1e-3 else 1
    elif sides == 1 and (floors or holes):
        what = [('%d pocket floor%s' % (len(floors), 's' if len(floors) > 1 else '')) if floors
                else '', ('%d hole%s' % (len(holes), 's' if len(holes) > 1 else '')) if holes
                else '']
        raise RuntimeError('one side cannot cut the %s that open%s at the bottom; pass "sides": 2'
                           % (' and '.join(w for w in what if w),
                              's' if len(floors) + len(holes) == 1 else ''))
    elif sides not in (1, 2):
        raise RuntimeError('"sides" must be 1 or 2')
    return {'sides': sides, 'outline': outline, 'ends': ends,
            'end_tool': end_tool[0] if ends else None}


def _turned_size(body, top):
    """The part's size (mm) along X, Y and Z once turned so that `top` faces up."""
    bb = body.boundingBox
    size = dict(zip('xyz', (mm(q - p) for p, q in
                            zip(bb.minPoint.asArray(), bb.maxPoint.asArray()))))
    return [size[k] for k in _turned_axes(top)]


def _turned_stock(stock, top):
    """args['stock'], given in the design's axes, in the axes of the part turned so
    that `top` faces up; its other keys (y_mode, y_offset, bottom) are already in
    the turned part's axes."""
    out = dict(stock)
    for k, d in zip('xyz', _turned_axes(top)):
        out[k] = stock[d]
    return out


def _turned_tab_z(body, top, value, back=False):
    """args['tab_z'], given along the design's axis that `top` names, as the turned
    part's Z (mm); with back, the other way."""
    if top == '+Z':
        return value
    axis = 'xyz'.index(top[1].lower())
    bb = body.boundingBox
    p = [(u + v) / 2 for u, v in zip(bb.minPoint.asArray(), bb.maxPoint.asArray())]
    m = _top_matrix(body, top)
    if back:
        m.invert()
        p[2] = value / 10
    else:
        p[axis] = value / 10
    q = adsk.core.Point3D.create(*p)
    q.transformBy(m)
    return mm(q.z) if not back else mm(q.asArray()[axis])


def _stock_end(body, stock, top, quarter, a):
    """stock["end"], {"-Y": mm} in the design's axes, for stock held by its sides:
    the part's end, turned as build turns it, that the stock's end lies `mm`
    past, as {"x_end": +1 or -1, the turned part's X end, "x_offset": mm}. The
    WCS origin goes on that end of the stock (see _setup), so that the error in
    the stock's length falls at its other end, and the end cut side-mills that
    end when it is narrower than the end mill (see _end_chains)."""
    (k, v), = stock['end'].items()
    x_end = _turned_end(body, 'end', k, top, quarter)
    spare = stock['x'] - a['size'][0]
    if not -1e-6 <= v <= spare + 1e-6:
        raise RuntimeError('stock["end"] must be between 0 and %g mm, the stock longer than the '
                           'part' % round(spare, 3))
    return {'x_end': x_end, 'x_offset': v}


def _turned_end(body, key, k, top, quarter):
    """The turned part's X end (+1 or -1) that stock[key]'s end k ("-Y" and so
    on, in the design's axes) names, for stock held by its sides."""
    if k not in TOPS or k[1] == 'Z':
        raise RuntimeError('stock["%s"] must name one end, "+X", "-X", "+Y" or "-Y", in the '
                           "design's axes" % key)
    vec = adsk.core.Vector3D.create(*[(1 if k[0] == '+' else -1) * (k[1] == c) for c in 'XYZ'])
    m = _top_matrix(body, top)
    if quarter:
        m.transformBy(_quarter_matrix(body, quarter))
    vec.transformBy(m)
    if abs(vec.x) < 0.99:
        raise RuntimeError("stock[\"%s\"] must name one of the part's ends, which the end cut "
                           'frees, not a side the vise grips' % key)
    return 1 if vec.x > 0 else -1


def _stock_jaws(body, stock, top, quarter):
    """stock["jaws"], {"-Y": mm} in the design's axes, for stock held by its
    sides: the jaws' centre lies `mm` from the stock's middle towards that end
    of the stock, instead of on its middle, so that they grip a part whose
    sides are straight only off its middle. Returns the shift in mm along the
    turned part's X. The jaws must stay on the stock."""
    (k, v), = stock['jaws'].items()
    spare = (stock['x'] - FX_JAW_WIDTH) / 2
    if not -1e-6 <= v <= spare + 1e-6:
        raise RuntimeError('stock["jaws"] must be between 0 and %g mm, so that the %.1f mm jaws '
                           'stay on the stock' % (round(spare, 3), FX_JAW_WIDTH))
    return _turned_end(body, 'jaws', k, top, quarter) * v


def _quarter_sign(args):
    """The quarter turn's direction, 1 or -1, from build's "quarter_turn"
    (90, the default, or -90 degrees about Z, seen from above)."""
    t = args.get('quarter_turn', 90)
    if t not in (90, -90):
        raise RuntimeError('quarter_turn must be 90 or -90 (degrees about Z)')
    return 1 if t == 90 else -1


def _quarter_turn(body, stock, top='+Z'):
    """Must the part be turned a quarter about Z? When the stock fits the part
    along the turned part's X only, the vise must grip that side, and the jaws
    close along the setups' X axis, the turned part's Y (see _setup). `stock` is
    in the turned part's axes."""
    sx, sy, _ = _turned_size(body, top)
    fx = abs(stock['x'] - sx) <= STOCK_FIT
    fy = abs(stock['y'] - sy) <= STOCK_FIT
    return fx and not fy


def _rough(args, a):
    """The end mill that roughs, '3.175' or '6': build's "rough" where it is given.
    Else the 6 mm end mill roughs a part thicker than the 3.175 mm end mill's flute is long, and the 3.175 mm one roughs every other part."""
    if args.get('rough') is None:
        return '6' if a['ztop'] - a['zbot'] > END_ENDMILLS[0][2] + 1e-6 else '3.175'
    rough = '%g' % float(args['rough'])
    if rough not in ('3.175', '6'):
        raise RuntimeError('"rough" must be 3.175 or 6 (mm)')
    return rough


def _outline_d(args, a):
    """The width (mm) of the end mill that cuts the outline: the roughing end mill."""
    return D6 if _rough(args, a) == '6' else ENDMILL_D


def build(args):
    """Create setups, operations and NC programs for the part.

    args:
      body:      the body's name in the root component, or its path
                 '<occurrence>/<body>' (optional when the design has one visible body)
      top:       the design's face to machine first, as the top: "+Z", "-Z", "+X",
                 "-X", "+Y" or "-Y" (default: "-Z" when the bottom face has more
                 features than the top face, else "+Z"; see _machined_body). The
                 bottom setup machines the opposite face
      stock:     {"x": mm, "y": mm, "z": mm, "y_mode": "back", "y_offset": 10,
                  "x_mode": "center", "x_offset": 10,
                  "bottom": mm of stock below the part (default: centred with two
                  sides, 0 with one), "origin": the top setup's origin, a corner
                  of the stock box in the setup's axes (default "top 2")}; x, y and z
                  in the design's axes, so that with "top" along X the stock's x is
                  its thickness, while y_mode ("back", "front" or "center"),
                  x_mode ("left", "right" or "center"), their offsets (mm from
                  the part to the stock's edge on that side) and bottom are as the
                  part is machined. Stock of the part's
                  X and Y size, or of its size along one side for a part longer
                  than the jaws are wide, needs no outline cut or tabs (see
                  _strategy); build turns the part a quarter about Z when the
                  stock fits along the design's X only (see _quarter_turn).
                  For stock held by its sides, "end": {"-Y": mm} (the end in
                  the design's axes) puts the stock's end that far past the
                  part's end, instead of centring the part along the stock
                  (see _stock_end), and "jaws": {"-Y": mm} moves the
                  jaws' centre that far from the stock's middle towards that
                  end, for a part whose sides are straight only off its middle
                  (see _stock_jaws)
      quarter_turn: when build turns the part a quarter about Z (see
                _quarter_turn), the way it turns, 90 (default) or -90 degrees
                seen from above: -90 puts the part's ends the other way round
                along the stock, as to have its long overhang at the machine's
                front
      sides:    1 or 2 setups (default: 2 when the bottom has features to cut or
                 stock to face, else 1)
      taps:      {"1.6": "M2", ...} hole diameter (as analyze prints it) -> thread
      name:      program name prefix (default: document name)
      user:      the initials or name put before it, as "<user>_<name>_top"
                 (default: the initials of the Fusion account's name)
      face:      face the top and bottom from stock (default true)
      chamfer:   deburr the machined edges: the outer faces, the pocket floors
                 where walls fall away from them, and the holes under
                 counterbores (default true)
      tab_width: tab width along the outline in mm (default 5; 3 for snip-off
                 tabs, SNIP_TAB_WIDTH)
      ball_stepover: the ball end mill's stepover on sloped faces in mm
                 (default BALL_ENDMILLS': 0.2 mm for the 3.175 mm ball, 0.35 mm for
                 the 6 mm one); more leaves higher scallops in less time
      tabs:      the number of holding tabs (default 4, and 8 on a part whose
                 longer side is TABS_8_FROM, 100 mm, or more)
      tab_z:     the tab band's centre in mm, along the design's axis that "top"
                 names, Z by default (default: the mid-plane,
                 or the nearest height clear of pockets that open to the side)
      fixture:   model the vise and attach the setups to the machine table, for
                 collision checks (default true)
      rough:     the end mill that roughs, 3.175 or 6 (mm). Default: 6, ahead of
                 the 3.175 mm one, for a part thicker than the 3.175 mm end
                 mill's 12 mm flute, else 3.175 (see _rough)
      end_stock: the most copper, in mm, the end cut takes off outside the
                 outline, where that is less than the end mill's width, as in
                 square: the end cut then side-mills it at full depth
    """
    t0 = time.time()
    if args.get('mode', 'script') != 'script' or 'recipes' in args:
        raise RuntimeError('build has no recipe mode any more: it makes every operation itself')
    if 'stock' not in args:
        raise RuntimeError('args["stock"] is required: {"x":..,"y":..,"z":..} in mm')
    # a thread's pre-drill for this part only, in place of threads.toml's, such
    # as {"M2": "1.6*9.7mm Drill"}; this module is loaded afresh for every call,
    # so the change lasts for this build only
    library = Tools() if args.get('tap_drills') else None
    for name, drill in (args.get('tap_drills') or {}).items():
        if name not in THREADS or THREADS[name][1] is None:
            raise RuntimeError('tap_drills: %r is not a drilled thread (%s)' % (
                name, ', '.join(n for n, t in THREADS.items() if t[1])))
        if not library.has(drill):
            raise RuntimeError('tap_drills: no drill %r in the tool library' % drill)
        THREADS[name] = (THREADS[name][0], drill) + THREADS[name][2:]
        THREAD_RECIPES[name] = dict(THREAD_RECIPES[name], drill=drill)
    design = _design()
    # before reading the body: deleting an earlier build's sketches and vises
    # recomputes any feature added after them, which would leave stale faces
    # an earlier build's turn, which deleting it undoes: CAM then keeps the
    # body turned until it is reloaded, as after a turn (_reload_cam)
    turned_back = any(f.name == TURN_FEATURE
                      for f in design.rootComponent.features.moveFeatures)
    _delete_previous(_cam(create=False), design)
    # with the top chosen, the stock goes into the turned part's axes; without,
    # the part stays upright or is turned over, which keeps every axis
    top_face = _top_arg(args)
    if top_face is not None:
        args = dict(args, top=top_face, stock=_turned_stock(args['stock'], top_face))
    # check the stock against the part before making the CAM product: a script
    # that fails after activating the Manufacture workspace leaves the document
    # without a working workspace, so that every later build in it fails
    if not _cam(create=False):
        body0 = _find_body(args)
        stock0 = args['stock']
        q0 = _quarter_turn(body0, stock0, top_face or '+Z') and _quarter_sign(args)
        if q0:
            stock0 = dict(stock0, x=stock0['y'], y=stock0['x'])
        a0, top0 = _machined_body(args, design, False, q0)[1:3]
        if args.get('tab_z') is not None:
            # the band must lie in the part, as _tab_height takes it
            band0 = min(1.0, 0.4 * (a0['ztop'] - a0['zbot']))
            tz = _turned_tab_z(body0, top0, args['tab_z'])
            if not a0['zbot'] + band0 / 2 - 1e-6 <= tz <= a0['ztop'] - band0 / 2 + 1e-6:
                lo, hi = sorted(_turned_tab_z(body0, top0, z, back=True) for z in
                                (a0['zbot'] + band0 / 2, a0['ztop'] - band0 / 2))
                raise RuntimeError('tab_z %g mm puts the %g mm tab band outside the part: '
                                   "give it between %g and %g mm, along the design's %s axis"
                                   % (args['tab_z'], band0, round(lo, 3), round(hi, 3),
                                      top0[1]))
        if stock0['z'] < a0['ztop'] - a0['zbot'] - 1e-3:
            raise RuntimeError('stock is %g mm thick but the part is %g mm'
                               % (stock0['z'], a0['ztop'] - a0['zbot']))
        _strategy(a0, stock0, args.get('sides'), _outline_d(args, a0))
    cam = _cam()
    # a Part design holds one component, but the vise, tabs, face patches and
    # turned-over copy are components of their own; Fusion turns a Part with
    # bodies into a Hybrid design, which keeps its modelling
    was_part = False
    try:
        if design.designIntent == adsk.fusion.DesignIntentTypes.PartDesignIntentType:
            design.designIntent = adsk.fusion.DesignIntentTypes.HybridDesignIntentType
            was_part = True
    except AttributeError:  # Fusion before design intents
        pass
    if _quarter_turn(_find_body(args), args['stock'], top_face or '+Z'):
        quarter = _quarter_sign(args)
        args = dict(args, stock=dict(args['stock'], x=args['stock']['y'], y=args['stock']['x']))
    else:
        quarter = False
    body0 = _find_body(args)
    body, a, top_face, counts = _machined_body(args, design, True, quarter)
    flipped = top_face == '-Z'
    if args.get('tab_z') is not None:
        args = dict(args, tab_z=_turned_tab_z(body0, top_face, args['tab_z']))
    stock = args['stock']
    thickness = a['ztop'] - a['zbot']
    if stock['z'] < thickness - 1e-3:
        raise RuntimeError('stock is %g mm thick but the part is %g mm' % (stock['z'], thickness))
    log, warnings = [], []
    strategy = _strategy(a, stock, args.get('sides'), _outline_d(args, a))
    sides, outline = strategy['sides'], strategy['outline']
    ends = strategy['ends']
    if not outline:  # the stock fits the part across the jaws, so it sits where the part is
        stock = dict(stock, y_mode='back', y_offset=0)
    if stock.get('end'):
        if not ends:
            raise RuntimeError('stock["end"] places stock held by its sides along its length, '
                               'and this stock is not held by its sides')
        stock = dict(stock, **_stock_end(body0, stock, top_face, quarter, a))
    if stock.get('jaws'):
        if not ends:
            raise RuntimeError('stock["jaws"] moves the jaws along stock held by its sides, '
                               'and this stock is not held by its sides')
        stock = dict(stock, jaw_shift=_stock_jaws(body0, stock, top_face, quarter))
    # stock left below the part; centred by default. Moving the part up or down
    # shifts machining time between the top and bottom setups, and so when the
    # operator has to come back to flip the stock. One side: on the stock's bottom.
    spare = max(0.0, stock['z'] - thickness)  # stock as thick as the part is fine
    bottom = stock.get('bottom', spare / 2 if sides == 2 else 0.0)
    if not -1e-3 <= bottom <= spare + 1e-3:
        raise RuntimeError('stock["bottom"] must be between 0 and %g mm' % spare)
    if sides == 1 and bottom > 1e-3:
        raise RuntimeError('one side leaves the stock below the part uncut: stock["bottom"] '
                           'must be 0, or pass "sides": 2')
    bottom = min(max(bottom, 0.0), spare)
    stock = dict(stock, bottom=bottom)
    band = min(1.0, 0.4 * thickness)
    overlap = min(0.5, 0.2 * thickness)
    tab_width = args.get('tab_width', 5.0)
    n_tabs = _tab_count(a, args.get('tabs'))
    if tab_width < ENDMILL_D + 0.5:
        raise RuntimeError('tab_width must exceed the %g mm end mill by 0.5 mm' % ENDMILL_D)
    tab_z, tab_clear, openings = _tab_height(a, band, overlap, args.get('tab_z'),
                                             _tab_points(a, tab_width / 10, n_tabs)
                                             if outline else [],
                                             lowest=sides == 1)
    if was_part:
        warnings.append('the design was a Part design, which holds only one component; it is '
                        'now a Hybrid design, so that the vise, tabs and face patches can be '
                        'components. Saving the document keeps the change')
    if a['side_holes']:
        warnings.append('%d hole%s not along Z (%s mm across), such as holes into the '
                        "part's sides, which no tool reaches from the top or the bottom: "
                        'nothing cuts %s, so make %s by hand'
                        % (len(a['side_holes']), '' if len(a['side_holes']) == 1 else 's',
                           ', '.join(sorted({'%g' % h['dia'] for h in a['side_holes']})),
                           'it' if len(a['side_holes']) == 1 else 'them',
                           'it' if len(a['side_holes']) == 1 else 'them'))
    ball = '%g' % float(args.get('ball', 3.175))
    if ball not in BALL_ENDMILLS:
        raise RuntimeError('"ball" must be one of %s (mm)' % ', '.join(BALL_ENDMILLS))
    ball_stepover = float(args.get('ball_stepover') or BALL_ENDMILLS[ball][1])
    if not 0 < ball_stepover <= float(ball) / 2:
        raise RuntimeError('"ball_stepover" must be more than 0 and at most half the ball '
                           'end mill (%g mm)' % (float(ball) / 2))
    finish = bool(args.get('finish', True))
    if not finish:
        # no finishing passes (T3): the rough face and pockets leave nothing on
        # the faces and floors for them, and every height from the face is the
        # face's own; this module is loaded afresh for every call
        globals()['FACE_ALLOWANCE'] = globals()['POCKET_FLOOR_ALLOWANCE'] = 0.0
        warnings.append('no finishing passes: the rough passes cut the faces, floors and walls to '
                        'size, and T3 is free')
    rough = _rough(args, a)  # the 3.175 mm end mill only, or 6 as well
    if rough == '6':
        why = ('' if args.get('rough') is not None else
               'the part is %g mm thick, more than the %g mm flute of the 3.175 mm end mill: '
               % (round(thickness, 3), END_ENDMILLS[0][2]))
        warnings.append('%sthe 6 mm end mill (%s) roughs the outline, the face, the pockets, '
                        'the windows and the slopes first, and the 3.175 mm one then roughs '
                        'only what it left; each setup has a collet change to 6 mm and back%s'
                        % (why, ROUGH_6MM,
                           '' if args.get('rough') is not None else
                           ' (pass "rough": 3.175 to rough with the 3.175 mm end mill alone)'))
    cut = [f for f in a['sloped_faces'] if f['side'] == 'top' or sides == 2]
    if cut:
        r_ball = float(ball) / 2
        cusp = r_ball - math.sqrt(r_ball ** 2 - (ball_stepover / 2) ** 2)
        warnings.append('%d sloped face%s (%s mm2 in all, at %s degrees from level): roughed '
                        'by a 3D adaptive clearing with the %g mm end mill, leaving %g mm, and '
                        'finished by parallel passes of the %s, %g mm apart, which leave '
                        'scallops about %g um high ("Slopes (rough)" and "Slopes"); check '
                        'them in the simulation'
                        % (len(cut), '' if len(cut) == 1 else 's',
                           '%g' % round(sum(f['area_mm2'] for f in cut), 1),
                           ', '.join(sorted({'%g' % f['slope_deg'] for f in cut})),
                           END_ENDMILLS[1][1] if rough == '6' else ENDMILL_D, SLOPE_ALLOWANCE,
                           BALL_ENDMILLS[ball][0], ball_stepover, round(cusp * 1000)))
    sl = [f for f in a['sloped_faces'] if f not in cut]
    if sl:
        warnings.append('%d sloped face%s on the bottom (%s mm2 in all), which one setup does '
                        'not machine: nothing cuts %s; pass "sides": 2 to cut %s'
                        % (len(sl), '' if len(sl) == 1 else 's',
                           '%g' % round(sum(f['area_mm2'] for f in sl), 1),
                           'it' if len(sl) == 1 else 'them', 'it' if len(sl) == 1 else 'them'))
    under = [c for c in a['chamfers'] if c['side'] == 'bottom']
    if under and sides == 1:
        warnings.append('%d chamfer%s on the bottom face, which one setup does not machine: '
                        'nothing cuts %s; pass "sides": 2'
                        % (len(under), '' if len(under) == 1 else 's',
                           'it' if len(under) == 1 else 'them'))
    # snip-off tabs: with the 6 mm end mill and a bottom setup, the top setup
    # cuts the outline through the stock and leaves tabs in the stock below the
    # part, which the bottom setup faces off; build's "snip_tabs" (default true)
    snip = bool(args.get('snip_tabs', True)) and rough == '6' and sides == 2 and outline         and bottom >= 0.3 - 1e-6
    if snip:
        warnings.append('after the top program, snip the tabs left in the %g mm of stock under '
                        'the part (the top setup cuts the outline through the stock last), and '
                        "clamp the part by its X faces, the vise across the design's X, for the "
                        'bottom program; give the bottom setup the snipped part as its stock '
                        "(bottom_stock), and set its origin on the part's corner"
                        % round(bottom, 3))
    elif outline:
        warnings.append('before running the _tabs program, hot-glue the part to the stock '
                        'round it, so that the part stays put when the tab cut frees it')
    if outline and not tab_clear:
        warnings.append('the tab band at z=%g mm overlaps a pocket that opens to the side '
                        '(open over z %s mm); pass a clear tab_z' % (tab_z, openings))
    elif outline and openings and abs(tab_z - _tab_height(a, band, overlap, lowest=sides == 1,
                                                          tab_points=[])[0]) > 1e-6:
        warnings.append('tabs moved off the %s to z=%g mm, clear of the pockets that open to '
                        'the side (open over z %s mm)'
                        % ('mid-plane' if sides == 2 else "part's bottom", tab_z, openings))
    plan = {
        'margin_top': max(0.0, stock['z'] - thickness - bottom),
        'margin_bottom': bottom,
        'taps': {str(k): v for k, v in (args.get('taps') or {}).items()},
        'face': args.get('face', True),
        'chamfer': args.get('chamfer', True),
        'ball': ball,
        'ball_stepover': ball_stepover,
        'rough': rough,
        'finish': finish,
        'sides': sides,
        'outline': outline,
        'snip': snip,
        'ends': ends,
        'end_tool': strategy['end_tool'],
        'tol': stock.get('tol', 0.0),
        'end_stock': args.get('end_stock'),
        # the end the stock is set off (stock "end"): its X side, and the most
        # copper its end cut side-mills, or None when that is the end mill's
        # width or more and the end cut slots it as it does the other end
        'end_ref': (stock['x_end'], stock['x_offset'] + stock.get('tol', 0.0)
                    if stock['x_offset'] + stock.get('tol', 0.0) < _end_tool(
                        {'end_tool': strategy['end_tool']})[1] - 1e-6 else None)
        if stock.get('x_end') else None,
        # cm: the jaws' centre, the stock's middle unless stock "jaws" moves it
        'stock_cx': sum(p[0] for p in _stock_box(body, stock)) / 2 + stock.get('jaw_shift', 0) / 10,
        'tab': {'band': band, 'overlap': overlap, 'width': tab_width, 'z': tab_z,
                'count': n_tabs},
        # Fusion's tabs in the snip-off tabs' outline cut (outline_through)
        'snip_tab_width': args.get('tab_width', SNIP_TAB_WIDTH),
        'layout': None,
    }
    side_names = ('top', 'bottom')[:sides]
    tools = Tools()
    tools.first_free = 4 if finish else 3
    # the layout first, so that the dry run sees the slots and makes the same
    # choices as the real one
    plan['layout'] = _make_layout(design, a, plan, warnings)
    plan['layout']['chamfer_edges'] = _chamfer_edge_sketches(design, a)
    # dry run to learn which tools the part needs, then number them in slot order
    # a first dry run collects what each small end mill cut could be made
    # with, and the part takes the fewest small end mills that serve them
    # all (see _small_choice); a slot's end mill is as wide as the slot
    plan['small_needs'] = [frozenset([sl['tool'][0]]) for sl in plan['layout']['slots']]
    for side in side_names:
        _side_ops(Builder(cam, tools, [], dry=True), None, a, side, plan, [])
    plan['small_set'] = _small_set(plan.pop('small_needs'))
    per_side = []  # the tools each side uses, in order of use
    for side in side_names:
        dry = Builder(cam, tools, [], dry=True)
        _side_ops(dry, None, a, side, plan, [])
        per_side.append([n for n in dry.needed if plan.get('finish', True)
                         or n != (ENDMILL, 'finish')])
    wanted = list(dict.fromkeys(n for ns in per_side for n in ns))
    tools.numbers = _shared_slots(wanted, per_side, tools.first_free)
    if tools.numbers:
        # a slot that holds one tool in the top setup and another in the bottom
        # one: the operator must swap them at the flip, so it is a warning
        by_slot = {}
        for (d, k), n in tools.numbers.items():
            for side, needs in zip(('top', 'bottom'), per_side):
                if (d, k) in needs:
                    by_slot.setdefault(n, {})[side] = d
        swaps = [(n, v) for n, v in sorted(by_slot.items())
                 if 'top' in v and 'bottom' in v and v['top'] != v['bottom']]
        if swaps:
            warnings.append('tool numbers differ between the setups, so swap these tools at the '
                            'flip: ' + '; '.join('T%d is the %s in the top setup and the %s in the '
                                                 'bottom setup' % (n, v['top'], v['bottom'])
                                                 for n, v in swaps))
    for desc, key in _slot_order(wanted):
        tools.get(desc, key)
    b = Builder(cam, tools, log, outline=_outline_polygon(
        [f for f in (a['top_face'], a['bottom_face']) if f is not None]))
    b.defer = True
    community = _fetch_community(warnings)
    machine = _machine(community, log, warnings)
    post = _post(community['post'])
    log.append('machine %s, post %s' % (machine.description, post.description))
    name = _user_prefix(args) + '_' + (args.get('name') or _app().activeDocument.name)
    vises = [None, None]
    if args.get('fixture', True):
        box = _stock_box(body, stock)
        opening = stock['y']
        if opening > FX_MAX_OPENING:
            warnings.append('the stock is %g mm across the vise jaws; the vise opens to %g mm'
                            % (opening, FX_MAX_OPENING))
        fixture = _fixture_bodies()
        z0, ztop = box[0][2], a['ztop'] / 10
        vises = [_add_vise(design, VISE_PREFIX + 'top', fixture,
                           *_vise_matrices(box, z0, box[1][2], False, plan['stock_cx']))]
        if sides == 2 and plan.get('snip'):
            bb = body.boundingBox
            part_box = ((bb.minPoint.x, bb.minPoint.y, bb.minPoint.z - plan['margin_bottom'] / 10),
                        (bb.maxPoint.x, bb.maxPoint.y, bb.maxPoint.z))
            vises.append(_add_vise(design, VISE_PREFIX + 'bottom', fixture,
                                   *_vise_matrices_x(part_box, -ztop, -part_box[0][2])))
        elif sides == 2:
            vises.append(_add_vise(design, VISE_PREFIX + 'bottom', fixture,
                                   *_vise_matrices(box, -ztop, -z0, True, plan['stock_cx'])))
        for occ, _ in vises:  # out of the way; the setups still carry them as fixtures
            occ.isLightBulbOn = False
        vises += [None]
    # snip-off tabs are not modelled: Fusion leaves them below the part, and the
    # bottom setup's facing takes them off (outline_through)
    plan['tab_faces'] = (_add_tabs(design, plan['layout'], plan['tab'])
                         if outline and not plan.get('snip') else {})
    plan['face_patches'] = _add_face_patches(design, plan['layout'], a)
    if args.get('fixture', True):
        conflicts = _vise_conflicts(_planned_cuts(a, plan, box),
                                    {'top': vises[0][0], 'bottom': vises[1] and vises[1][0]}, box)
        if conflicts:
            raise RuntimeError(
                '; '.join(conflicts) + '. Move the part away from the jaws in larger stock '
                '(stock "y_offset", or wider stock), or, for a cut through the stock\'s bottom '
                'over a jaw, leave stock below the part ("sides": 2 and stock "bottom") so the '
                'cut ends in it' + ('. With snip-off tabs the bottom setup grips the part itself by '
                                    'its X faces: pass "snip_tabs": false to hold it by the stock '
                                    'round it instead' if plan.get('snip') else ''))
    x_axis = _axis_line(design)
    top = _setup(cam, 'Top ' + SETUP_TAG, body, machine, stock, True, x_axis, vises[0], warnings)
    def made(ops):  # each setup's operations, in the order they run (see _run_order)
        return {k: [b.make(p) for p in (_run_order(v) if k == 'main' else v)]
                for k, v in ops.items()}
    top_ops = made(_side_ops(b, top, a, 'top', plan, warnings))
    programs = [(name + '_top', top_ops['main'])]
    tab_ops = top_ops['tabs']
    if sides == 2:
        bottom = _setup(cam, 'Bottom ' + SETUP_TAG, body, machine, stock, False,
                        _axis_line(design, (1, 0, 0)) if plan.get('snip') else x_axis,
                        vises[1], warnings)
        bottom_ops = made(_side_ops(b, bottom, a, 'bottom', plan, warnings))
        programs.append((name + '_bottom', bottom_ops['main']))
        tab_ops = bottom_ops['tabs']
    if outline and tab_ops:
        programs.append((name + '_tabs', tab_ops))
    if args.get('create_nc_programs', True):
        for prog, ops in programs:
            _nc_program(cam, prog, ops, post)
    else:
        programs = []
    if flipped or turned_back:
        _reload_cam(log)
    unreached = [h for h in a['holes'] if h['side'] == 'none']
    for h in unreached:
        warnings.append('hole %.2f mm at (%g, %g) is closed at both ends; skipped'
                        % (h['dia'], h['x'], h['y']))
    for param, pt in REJECTED:
        warnings.append('Fusion refused the %s point at %s mm; that cut has no pre-drilled entry'
                        % (param, pt))
    if max((n for n, _, _ in tools.order), default=0) > 6:
        warnings.append('tools up to T%d: the Carvera ATC holds 6, so T7+ need manual changes'
                        % max(n for n, _, _ in tools.order))
    if sides == 1:
        log.insert(0, "one side: the part's bottom face is the stock's bottom, not faced, "
                      'and its edges and the holes and windows coming out there are not '
                      'deburred')
    if ends:
        log.insert(0, "the stock fits the part along its sides, which the vise grips: no tabs, "
                      "and the part's ends are cut free first, through the stock")
        if stock.get('x_end'):
            (k, v), = stock['end'].items()
            log.insert(1, "the stock's %s end is %g mm past the part's, and the origin is on "
                          'that end, so that any error in the stock\'s length falls at its other '
                          'end; %s' % (k, v, 'the end cut side-mills the %s end' % k
                                       if plan['end_ref'][1] is not None else
                                       'the end cut slots both ends'))
    elif not outline:
        log.insert(0, "the stock is the part's size: no outline cut and no tabs")
    where = ('turned in place by the Move feature "%s", which the next build deletes, '
             'turning it back' % TURN_FEATURE
             if any(f.name == TURN_FEATURE for f in design.rootComponent.features.moveFeatures)
             else 'hidden behind the turned copy in "%s", whose edges are not deburred'
             % PART_COMPONENT)
    if quarter:
        log.insert(0, "the part is turned a quarter about Z, so that the vise grips the sides "
                      "the stock fits: the design's X runs across the jaws; the design's body "
                      'is %s' % where)
    if flipped:
        log.insert(0, 'the part is turned over: the design\'s bottom face (%d features) is '
                      'machined first, as the top, and its top face (%d features) last; the '
                      'design\'s body is %s' % (counts['top'], counts['bottom'], where))
    elif top_face != '+Z':
        log.insert(0, 'the part is turned so that the design\'s %s face is machined first, '
                      'as the top (%d features), and its %s face last (%d features); the '
                      'design\'s body is %s'
                      % (top_face, counts['top'], {'+': '-', '-': '+'}[top_face[0]] + top_face[1],
                         counts['bottom'], where))
    print(json.dumps({
        'top': top_face,
        'turned_over': flipped,
        'quarter_turned': bool(quarter),
        'strategy': strategy,
        'tools': [{'T': n, 'tool': d, 'preset': p} for n, d, p in tools.order],
        'operations': log,
        'nc_programs': [prog for prog, _ in programs],
        'tabs': ({'snip': True, 'width_mm': plan['snip_tab_width'],
                  'height_mm': round(min(SNIP_TAB_HEIGHT, plan['margin_bottom']), 3),
                  'placed_by': "Fusion, every 8 tool diameters"} if plan.get('snip') else
                 {'z_mm': tab_z, 'band_mm': band, 'width_mm': tab_width,
                  'count': len(plan['layout']['tabs'])}) if outline else None,
        'pocket_entries': sum(1 for e in plan['layout']['pocket_entries'].values() if e['drill']),
        'warnings': warnings,
        'seconds': round(time.time() - t0, 1),
    }, indent=1))


SQUARE_NOTCH = 10.0   # mm of each gripped side, from the corner, cut to size
SQUARE_ROOM = 0.5     # mm: the step onto the raw side is this much rounder than the tool
SQUARE_CHAMFER = 0.5  # mm on the corners' upright edges


def square(args):
    """Square the corners of sawn stock, so that the operator can indicate to
    them after flipping it (conventions.md, "Squaring the stock"): make the
    squared stock as a body in a new document, then build it.

    args:
      stock: {"x": mm, "y": mm, "z": mm, "tol": mm}, the stock's nominal size
             and how far its X and Y may be off it, either way
      size:  {"x": mm, "y": mm}, the squared size
      clamp: "short" or "long", the edges the vise clamps (required: ask the user)
      notch: mm of each gripped side, from the corner, cut to size (default 10)
      name, user, chamfer (default false), fixture: as for build
    """
    stock, size = args['stock'], args['size']
    tol = stock.get('tol', 0.0)
    for k in 'xy':
        if not size[k] < stock[k] - tol - 1e-6:
            raise RuntimeError('the squared %s size, %g mm, must be under the smallest stock, %g '
                               'mm, so that every side is cut' % (k.upper(), size[k], stock[k] - tol))
    end_tool = next((t for t in END_ENDMILLS if t[2] >= stock['z'] + END_BREAK - 1e-6), None)
    if end_tool is None:
        raise RuntimeError('no end mill reaches %g mm through the %g mm stock'
                           % (stock['z'] + END_BREAK, stock['z']))
    for k in 'xy':
        side = (stock[k] + tol - size[k]) / 2
        if side > end_tool[1] + 1e-6:
            raise RuntimeError('up to %g mm comes off each %s side, more than the %g mm end mill '
                               'cuts in one pass' % (side, k.upper(), end_tool[1]))
    # the clamped edges stay as sawn in the middle; the cut runs round each
    # end and a notch's length onto them, and steps out to the raw side round
    # an arc the end mill fits. g is the axis across the jaws
    if args.get('clamp') not in ('short', 'long'):
        raise RuntimeError('args["clamp"] must be "short" or "long": the edges the vise clamps')
    shorter = 'y' if stock['y'] <= stock['x'] else 'x'
    g = shorter if args['clamp'] == 'long' else ('x' if shorter == 'y' else 'y')
    e = 'x' if g == 'y' else 'y'
    ha, hb, hn = size[e] / 2, size[g] / 2, stock[g] / 2
    d = hn - hb
    rc = end_tool[1] / 2 + SQUARE_ROOM
    w = math.sqrt(rc * rc - (rc - d) ** 2) if d < rc else rc  # the step's length along the side
    xr = ha - args.get('notch', SQUARE_NOTCH)  # where the raw side starts
    xc = xr + w  # where the cut side ends
    if ha - xc < SQUARE_CHAMFER + 1:
        raise RuntimeError('notch must be at least %g mm' % round(w + SQUARE_CHAMFER + 1, 2))
    if 2 * xr < FX_JAW_WIDTH + 1e-6:
        raise RuntimeError('the raw middle of the gripped sides, %g mm, must be longer than the '
                           "jaws are wide, %.1f mm: give a shorter notch" % (2 * xr, FX_JAW_WIDTH))

    def P(u, v):  # (along the ends, across the jaws) mm -> sketch point, cm
        x, y = (u, v) if g == 'y' else (v, u)
        return adsk.core.Point3D.create(x / 10, y / 10, 0)
    app = _app()
    app.documents.add(adsk.core.DocumentTypes.FusionDesignDocumentType)
    des = adsk.fusion.Design.cast(app.activeProduct)
    des.designType = adsk.fusion.DesignTypes.ParametricDesignType
    root = des.rootComponent
    sk = root.sketches.add(root.xYConstructionPlane)
    sk.name = 'squared stock'
    lines = sk.sketchCurves.sketchLines
    # each corner's run, from the end round the corner to the raw side:
    # the cut side, the arc up from it, and a line up to the raw side if the
    # arc does not reach it
    runs = []
    for su, sv in ((1, 1), (-1, 1), (-1, -1), (1, -1)):
        cu, cv = su * xc, sv * (hb + rc)
        pt = lambda ang: P(cu + su * rc * math.cos(ang), cv + sv * rc * math.sin(ang))
        a1 = math.atan2(d - rc, -w) if d < rc else -math.pi
        arc = sk.sketchCurves.sketchArcs.addByThreePoints(
            pt(-math.pi / 2), pt((-math.pi / 2 + a1) / 2), pt(a1))
        near = lambda q: min((arc.startSketchPoint, arc.endSketchPoint),
                             key=lambda p: p.geometry.distanceTo(q))
        low, high = near(P(su * xc, sv * hb)), near(P(su * (xc - w), sv * (hb + rc if d >= rc else hn)))
        if d >= rc:
            high = lines.addByTwoPoints(high, P(su * (xc - w), sv * hn)).endSketchPoint
        runs.append((low, high))
    corner = {(su, sv): sk.sketchPoints.add(P(su * ha, sv * hb))
              for su in (1, -1) for sv in (1, -1)}
    (l1, h1), (l2, h2), (l3, h3), (l4, h4) = runs
    for p0, p1 in [(corner[1, -1], corner[1, 1]), (corner[1, 1], l1), (h1, h2), (l2, corner[-1, 1]),
                   (corner[-1, 1], corner[-1, -1]), (corner[-1, -1], l3), (h3, h4),
                   (l4, corner[1, -1])]:
        lines.addByTwoPoints(p0, p1)
    prof = max(sk.profiles, key=lambda p: p.areaProperties().area)
    ext = root.features.extrudeFeatures.addSimple(
        prof, adsk.core.ValueInput.createByString('%g mm' % stock['z']),
        adsk.fusion.FeatureOperations.NewBodyFeatureOperation)
    body = ext.bodies.item(0)
    body.name = 'squared stock'
    edges = adsk.core.ObjectCollection.create()
    cx, cy = (ha, hb) if g == 'y' else (hb, ha)
    for ed in body.edges:
        q0, q1 = ed.startVertex.geometry, ed.endVertex.geometry
        if abs(q0.x - q1.x) < 1e-6 and abs(q0.y - q1.y) < 1e-6 and                 abs(abs(q0.x) * 10 - cx) < 1e-4 and abs(abs(q0.y) * 10 - cy) < 1e-4:
            edges.add(ed)
    ci = root.features.chamferFeatures.createInput2()
    ci.chamferEdgeSets.addEqualDistanceChamferEdgeSet(
        edges, adsk.core.ValueInput.createByString('%g mm' % SQUARE_CHAMFER), False)
    root.features.chamferFeatures.add(ci)
    name = args.get('name') or 'square-%gx%gx%g' % (size['x'], size['y'], stock['z'])
    keep = {k: v for k, v in args.items() if k not in ('stock', 'size', 'notch', 'clamp')}
    most = max((stock[k] + tol - size[k]) / 2 for k in 'xy')
    build(dict(keep, stock=dict(stock), name=name, chamfer=args.get('chamfer', False),
               end_stock=most))


def _wait(fut, budget):
    t0 = time.time()
    while not fut.isGenerationCompleted and time.time() - t0 < budget:
        adsk.doEvents()
        time.sleep(0.2)
    return fut.isGenerationCompleted


def _fit_thread_passes(cam, adjusted):
    """Lower a thread mill's pass count until Fusion stops discarding passes.

    A safety net: _thread_passes counts the passes Fusion should keep, so
    it should keep every one. If it does discard some, fewer
    passes give the same cut without the warning; generate() lists each change.
    """
    for s in cam.setups:
        if not s.name.endswith(SETUP_TAG):
            continue
        for o in s.allOperations:
            if o.strategy != 'thread':
                continue
            p = o.parameters.itemByName('numberOfStepovers')
            while 'passes were discarded' in (getattr(o, 'warning', '') or '') and int(p.value.value) > 1:
                p.expression = str(int(p.value.value) - 1)
                _wait(cam.generateToolpath(o), 20)
                adjusted.append('%s: %s passes' % (o.name, p.expression))


def _fit_predrill(cam, adjusted):
    """Move a pocket's entry 0.01 mm when Fusion finds it unusable.

    Fusion now and then refuses a pre-drill position that lies well inside the
    pocket, apparently when it falls exactly on some point of its own construction:
    of two mirror-image D-shaped windows, each entered at its centre, one cut and the
    other was "Drill position is unusable", and the same point moved 0.01 mm either
    way cut. The pocket then plunges 0.01 mm off its hole's centre, well within the
    0.02 mm that check_cam's rule E4 allows; generate() lists each change.
    """
    for s in cam.setups:
        if not s.name.endswith(SETUP_TAG):
            continue
        for o in s.allOperations:
            if o.strategy != 'pocket2d' or 'Drill position is unusable' not in (o.warning or ''):
                continue
            p = o.parameters.itemByName('predrillPositions')
            pts = list(p.value.value) if p else []
            if not pts or not all(isinstance(q, adsk.fusion.SketchPoint) for q in pts):
                continue
            for dx, dy in ((0.001, 0), (0, 0.001), (-0.001, 0), (0, -0.001)):
                moved = [q.parentSketch.sketchPoints.add(adsk.core.Point3D.create(
                    q.geometry.x + dx, q.geometry.y + dy, q.geometry.z)) for q in pts]
                p.value.value = moved
                _wait(cam.generateToolpath(o), 20)
                if 'Drill position is unusable' not in (o.warning or ''):
                    adjusted.append('%s: entry moved 0.01 mm, since Fusion found it unusable'
                                    % o.name)
                    break
                for q in moved:
                    q.deleteMe()
            else:
                p.value.value = pts
                _wait(cam.generateToolpath(o), 20)


def generate(args=None):
    """Generate toolpaths of this module's setups, within a time budget (args['budget'] s).

    args['limit'] caps how many operations one call starts, for stepping through
    a part whose generation might hang Fusion.

    Once every toolpath is valid, it posts every NC program build made, so that
    the files always match the toolpaths (conventions.md, "NC programs"), into
    args['folder'] if given, else each program's own output folder.
    """
    args = args or {}
    budget = args.get('budget', 50)
    cam = _cam()
    adjusted = []
    ops = adsk.core.ObjectCollection.create()
    # a toolpath an earlier call started is still being made: asking for it
    # again starts it over, so that a slow one, such as a 3D adaptive clearing
    # that takes its stock from the operations before it, never finishes. So
    # it waits for those, and asks for them again only when none finished
    # within the budget: Fusion has also left 13 toolpaths "generating" with
    # nothing running, for 8 min, until they were asked for again
    def busy():
        return [o for st in cam.setups if st.name.endswith(SETUP_TAG)
                for o in st.allOperations if o.isGenerating]
    before = len(busy())
    t0 = time.time()
    while time.time() - t0 < budget and busy():
        adsk.doEvents()
        time.sleep(0.2)
    left = busy()
    if left and len(left) < before:
        print(json.dumps({'status': 'running', 'generating': [o.name for o in left]}))
        return
    for s in cam.setups:
        if s.name.endswith(SETUP_TAG):
            for o in s.allOperations:
                if not o.isSuppressed and not (o.hasToolpath and o.isToolpathValid) and \
                        ops.count < args.get('limit', 10**6):
                    ops.add(o)
    if ops.count:
        fut = cam.generateToolpath(ops)
        if not _wait(fut, budget):
            print(json.dumps({'status': 'running', 'completed': fut.numberOfCompleted,
                              'of': fut.numberOfOperations}))
            return
    _fix_mirrored_drills(cam, adjusted)
    _fit_thread_passes(cam, adjusted)
    _fit_predrill(cam, adjusted)
    _drop_empty_ops(cam, adjusted)
    # a toolpath that the steps above put out of date, such as a 3D adaptive
    # clearing that takes its stock from the operations before it ("Slopes
    # (rough)") after _drop_empty_ops suppressed one of those, is made again
    stale = adsk.core.ObjectCollection.create()
    for s in cam.setups:
        if s.name.endswith(SETUP_TAG):
            for o in s.allOperations:
                if not o.isSuppressed and o.hasToolpath and not o.isToolpathValid:
                    stale.add(o)
    if stale.count:
        fut = cam.generateToolpath(stale)
        if not _wait(fut, budget):
            print(json.dumps({'status': 'running', 'completed': fut.numberOfCompleted,
                              'of': fut.numberOfOperations}))
            return
    if all(o.isSuppressed or (o.hasToolpath and o.isToolpathValid)
           for st in cam.setups if st.name.endswith(SETUP_TAG) for o in st.allOperations):
        _fit_deburrs(cam, adjusted)
    report = []
    pending = []
    for s in cam.setups:
        if not s.name.endswith(SETUP_TAG):
            continue
        for o in s.allOperations:
            if o.isSuppressed:
                continue
            if not (o.hasToolpath or o.hasError or o.hasWarning):
                pending.append(o.name)
                continue
            entry ={'setup': s.name, 'op': o.name, 'toolpath': o.hasToolpath and o.isToolpathValid}
            for attr in ('hasWarning', 'hasError'):
                entry[attr] = getattr(o, attr, None)
            for attr in ('warning', 'error'):
                msg = getattr(o, attr, None)
                if msg:
                    entry[attr] = msg
            try:
                entry['machining_time_s'] = round(cam.getMachiningTime(o, 1, 1, 1).machiningTime, 1)
            except Exception:
                pass
            report.append(entry)
    total = sum(e.get('machining_time_s', 0) for e in report)
    invalid = [e['op'] for e in report if not e['toolpath']]
    # a 6 mm pass _drop_empty_ops suppressed: its region is not roughed
    invalid += [o.name for s in cam.setups if s.name.endswith(SETUP_TAG) for o in s.allOperations
                if o.isSuppressed and o.strategy == 'adaptive2d' and
                _manual((_tool_desc(o), None))]
    # a setup can lose its model and fixture selections after build made it
    # (seen once, cause not found): its stock then sits off the machine's table,
    # and the simulation reports the stock and the tool in the frame throughout
    lost = [s.name for s in cam.setups if s.name.endswith(SETUP_TAG)
            and (s.models.count == 0 or (s.fixtureEnabled and s.fixtures.count == 0))]
    why = '; '.join(w for w in (
        'operations without a valid toolpath: ' + ', '.join(invalid) if invalid else '',
        'setups whose model or fixture selection is empty (build again): ' + ', '.join(lost)
        if lost else '') if w)
    posted = _post_programs(cam, args.get('folder')) if not pending and not why else []
    print(json.dumps({'status': 'done' if not pending else 'partial', 'adjusted': adjusted,
                      'machining_time_min': round(total / 60, 1), 'pending': pending,
                      'posted': posted,
                      'not_posted': why or None,
                      'operations': report}, indent=1))


def status(args=None):
    """Report how far generation has got, without changing anything: for each
    operation of this module's setups, whether Fusion is generating it (and how
    far, Fusion's progress), whether its toolpath is valid, its error and
    warning, and its machining time once valid. It returns at once, and it
    works from a read-only script, which Fusion runs even while a command or
    a toolpath keeps it busy, so poll it about every 10 s while toolpaths
    generate, rather than calling generate, which waits up to its budget.
    `idle` is true once nothing is generating: call generate then, to finish
    (its fix-ups and posting) or to start what is left."""
    cam = _cam(create=False)
    if cam is None:
        print(json.dumps({'idle': True, 'generating': [], 'invalid': [], 'errors': [],
                          'operations': [], 'note': 'the document has no CAM yet'}))
        return
    rows, busy = [], []
    for s in cam.setups:
        if not s.name.endswith(SETUP_TAG):
            continue
        for o in s.allOperations:
            if o.isSuppressed:
                continue
            row = {'setup': s.name, 'op': o.name, 'generating': o.isGenerating,
                   'toolpath': o.hasToolpath and o.isToolpathValid}
            if o.isGenerating:
                busy.append(o.name)
                try:
                    row['progress'] = o.generatingProgress
                except Exception:
                    pass
            for attr in ('error', 'warning'):
                msg = getattr(o, attr, None)
                if msg:
                    row[attr] = msg.strip()[:200]
            if row['toolpath'] and not o.isGenerating:
                try:
                    row['machining_time_min'] = round(
                        cam.getMachiningTime(o, 1, 1, 1).machiningTime / 60, 1)
                except Exception:
                    pass
            rows.append(row)
    print(json.dumps({'idle': not busy, 'generating': busy,
                      'invalid': [r['op'] for r in rows if not r['toolpath'] and not r['generating']],
                      'errors': [r['op'] for r in rows if r.get('error')],
                      'operations': rows if (args or {}).get('all') else
                      [r for r in rows if r['generating'] or r.get('error')]},
                     indent=1))


def _reload_cam(log):
    """Make CAM take up the body as build turned it over. Until the document
    is activated again, Fusion 2706.1.17 drilled the hole faces of a body the
    "carvera-cam turn" Move feature had turned where they were before the turn,
    mirrored across the part, and a thread mill skipped some of its holes, while
    the other operations followed the faces (portaPLUTO midplate); switching to
    another document and back made every operation follow them."""
    app = _app()
    doc = app.activeDocument
    tmp = app.documents.add(adsk.core.DocumentTypes.FusionDesignDocumentType)
    doc.activate()
    tmp.close(False)
    ws = app.userInterface.workspaces.itemById('CAMEnvironment')
    if ws is not None and app.userInterface.activeWorkspace.id != ws.id:
        ws.activate()
    log.append('switched to a new document and back, so that CAM takes up the turned body')


def _fix_mirrored_drills(cam, adjusted):
    """Drill at sketch points each drill that selects hole faces but does not
    drill where they are, and list it under `adjusted`. On a body build turned
    over (the "carvera-cam turn" Move feature), Fusion 2706.1.17 drilled some
    documents' hole faces where they were before the turn, mirrored across the
    part, while every other operation, and a drill at points, followed the
    faces (portaPLUTO midplate); a new drill on the same faces did the same.
    At points on the holes' tops, a height from the hole bottom becomes one
    from the hole top, less the hole's depth."""
    import runpy, tempfile
    ck = runpy.run_path(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'check_cam.py'))
    post = None
    design = adsk.fusion.Design.cast(_app().activeDocument.products.itemByProductType(
        'DesignProductType'))
    for s in cam.setups:
        if not s.name.endswith(SETUP_TAG):
            continue
        to_wcs = ck['_world_to_wcs'](s)
        zax = s.workCoordinateSystem.getAsCoordinateSystem()[3]
        for o in s.allOperations:
            if o.isSuppressed or o.strategy != 'drill' or not (o.hasToolpath and o.isToolpathValid):
                continue
            p = o.parameters
            if p.itemByName('holeMode').value.value != 'selection-faces':
                continue
            faces = [f for f in p.itemByName('holeFaces').value.value
                     if adsk.fusion.BRepFace.cast(f)]
            holes = []
            for f in faces:
                # its rims: circles, or arcs where a pocket's wall cuts it
                ends = [e.geometry for e in f.edges
                        if isinstance(e.geometry, (adsk.core.Circle3D, adsk.core.Arc3D))]
                if len(ends) < 2:
                    break
                ends.sort(key=lambda c: c.center.asVector().dotProduct(zax))
                top, bottom = ends[-1].center, ends[0].center
                holes.append((top, abs(top.vectorTo(bottom).dotProduct(zax)) * 10))
            if not holes or len(holes) != len(faces):
                continue
            if post is None:
                post = _post(_fetch_community([])['post'])
            text = ck['_post_setup'](cam, s, [o], post, tempfile.mkdtemp(prefix='carvera-drill-'))
            cut = [(m[4], m[5]) for _, ms in ck['parse_gcode'](text) for m in ms if m[0] != 0]
            want = [to_wcs(c.x * 10, c.y * 10, c.z * 10)[:2] for c, _ in holes]
            if all(any(math.hypot(x - u, y - v) < 0.05 for u, v in cut) for x, y in want):
                continue
            depth = max(dp for _, dp in holes)
            from_bottom = p.itemByName('bottomHeight_mode').value.value == 'from hole bottom'
            offset = mm(p.itemByName('bottomHeight_offset').value.value)
            sk = design.rootComponent.sketches.add(design.rootComponent.xYConstructionPlane)
            sk.name = LAYOUT_SKETCH + ' drill points'
            sk.isVisible = False
            pts = [sk.sketchPoints.add(sk.modelToSketchSpace(c)) for c, _ in holes]
            p.itemByName('holeMode').expression = "'selection-points'"
            p.itemByName('holePoints').value.value = pts
            if from_bottom:
                p.itemByName('bottomHeight_mode').expression = "'from hole top'"
                p.itemByName('bottomHeight_offset').expression = '%gmm' % round(offset - depth, 4)
            _wait(cam.generateToolpath(o), 30)
            adjusted.append('%s / %s: drilled at points on the holes\' tops, since Fusion drilled '
                            'its hole faces where they were before the part was turned over'
                            % (s.name, o.name))


def _fit_deburrs(cam, adjusted, rounds=3):
    """Drop from each deburr the edges along which the chamfering bit's body
    would run into stock the earlier cuts leave (check_cam's DB4), and generate
    it again; list each change under `adjusted`. Fusion keeps the body off the
    part's model, but not off copper the cuts leave where no end mill reaches,
    such as a gap narrower than the smallest end mill beside a wall: on the
    portaPLUTO midplate the body rubbed the copper in a 0.9 mm gap there
    (Stock+Shoulder in Fusion's simulation). Such an edge keeps its burr."""
    import runpy, tempfile
    ck = runpy.run_path(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'check_cam.py'))
    post = _post(_fetch_community([])['post'])
    for _ in range(rounds):
        changed = []
        swept = []  # the earlier setups' cuts, in the design's frame (as check_cam's)
        for s in cam.setups:
            if not s.name.endswith(SETUP_TAG) or                     s.operationType != adsk.cam.OperationTypes.MillingOperation:
                continue
            ops = [o for o in s.allOperations if not o.isSuppressed and o.hasToolpath
                   and o.isToolpathValid]
            if not ops:
                continue
            text = ck['_post_setup'](cam, s, ops, post, tempfile.mkdtemp(prefix='carvera-deburr-'))
            names = [ck['_norm'](o.name) for o in ops]
            by_op, i = {}, 0
            for name, moves in ck['parse_gcode'](text):
                if i < len(names) and name == names[i]:
                    by_op[i] = moves
                    i += 1
                elif i and (i - 1) in by_op:
                    by_op[i - 1] += moves
            to_wcs, tw = ck['_world_to_wcs'](s), ck['_wcs_to_world'](s)
            top = ck['_mm'](ck['_v'](s.parameters, 'stockZHigh', 0))
            box = [ck['_mm'](ck['_v'](s.parameters, n))
                   for n in ('stockXLow', 'stockXHigh', 'stockYLow', 'stockYHigh')]
            box = None if None in box else box
            other = []
            for ax, ay, az, bx, by, bz, cz, rm in swept:
                a, b, c = to_wcs(ax, ay, az), to_wcs(bx, by, bz), to_wcs(ax, ay, cz)
                other.append((a[0], a[1], b[0], b[1], min(a[2], c[2]), max(a[2], c[2]), rm))
            milled = []
            redo = []
            for k, o in enumerate(ops):
                cuts = [m for m in by_op.get(k, []) if m[0] != 0 and None not in m[1:]]
                t = ck['_tool'](o)
                if t['type'] == 'chamfer mill' and o.name.startswith('Deburr') and cuts:
                    hits = ck['_shoulder_hits'](cuts, dict(t, params=o.parameters), milled,
                                                top, other, box)
                    n = _drop_deburr_edges(o, [tw(x, y, zb) for x, y, zb, _ in hits])
                    if n:
                        redo.append(o)
                        changed.append("%s / %s: %d edge%s left out, where the chamfering bit's "
                                       'body would run into copper the cuts leave, which '
                                       'keep%s %s burr%s' % (s.name, o.name, n, '' if n == 1 else 's',
                                                            's' if n == 1 else '',
                                                            'its' if n == 1 else 'their',
                                                            '' if n == 1 else 's'))
                if t['type'] in ck['MILLING'] and cuts:
                    milled.append((cuts, t['d'] / 2, t['type'] == 'ball end mill'))
                if t['type'] in ck['MILLING'] and t['type'] != 'chamfer mill':
                    for m in cuts:
                        a = tw.coords(m[1], m[2], max(m[3], m[6]))
                        b = tw.coords(m[4], m[5], max(m[3], m[6]))
                        c = tw.coords(m[1], m[2], top)
                        swept.append(tuple(round(v * 10, 4) for v in a + b + (c[2],)) +
                                     (t['d'] / 2,))
            if redo:
                col = adsk.core.ObjectCollection.create()
                for o in redo:
                    col.add(o)
                _wait(cam.generateToolpath(col), 60)
        if not changed:
            return
        adjusted.extend(changed)
        _drop_empty_ops(cam, adjusted)  # a deburr left with nothing Fusion can follow


SNIPPED_STOCK = 'carvera-cam snipped part'


def bottom_stock(args):
    """Snip-off tabs: give the bottom setup the part as the top setup leaves
    it, cut out of the stock, as its stock.

    Fusion's simulation keeps the stock round the part, which the operator
    snips away, so the bottom setup cannot take the top setup's stock. Run the
    top setup's simulation on its own, save its stock (sim_ui.ps1 -Stl), and
    pass it here: it cuts the stock off at the part's box (sim_check's
    clip_to_part), imports what is left as a mesh body, hidden, and makes that
    the bottom setup's stock. Then generate() the bottom setup again, and
    simulate it on its own, which then starts from the part the top left.

    args: stl (the top setup's saved stock), out (where to write the cut
    stock, default beside stl), margin (mm, default 0.1)."""
    import runpy
    sc = runpy.run_path(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'sim_check.py'))
    design = _design()
    root = design.rootComponent
    body = _find_body({})
    bb = body.boundingBox
    out = args.get('out') or os.path.splitext(args['stl'])[0] + '_part.stl'
    res = sc['clip_to_part']({'stock': args['stl'], 'out': out,
                              'box': (bb.minPoint.x * 10, bb.minPoint.y * 10,
                                      bb.maxPoint.x * 10, bb.maxPoint.y * 10),
                              'margin': args.get('margin', 0.1)})
    # an earlier run's mesh, and its base feature: deleting the base feature left its mesh, and on the portaPLUTO midplate six runs left six meshes (carvera-cam snipped part, ... (5)), of which only the last was the stock
    for m in [m for m in root.meshBodies if m.name.startswith(SNIPPED_STOCK)]:
        m.deleteMe()
    for f in [f for f in root.features.baseFeatures if f.name.startswith(SNIPPED_STOCK)]:
        f.deleteMe()
    bf = root.features.baseFeatures.add()
    bf.name = SNIPPED_STOCK
    bf.startEdit()
    meshes = root.meshBodies.add(out, adsk.fusion.MeshUnits.MillimeterMeshUnit, bf)
    bf.finishEdit()
    mesh = meshes.item(0)
    mesh.name = SNIPPED_STOCK
    mesh.isLightBulbOn = False
    cam = _cam()
    setup = next(st for st in cam.setups if st.name == 'Bottom ' + SETUP_TAG)
    _set(setup.parameters, 'job_stockMode', "'solid'")
    setup.parameters.itemByName('job_stockSolid').value.value = [mesh]
    print(json.dumps(dict(res, setup=setup.name)))


def deburr_from_stock(args):
    """Leave out of the deburrs Fusion's simulation flags the edges beside
    copper the simulated stock keeps, and generate them again.

    _fit_deburrs goes by check_cam's model of the stock the cuts leave, which
    does not have all of it: on the portaPLUTO midplate a ledge 0.8 mm wide
    along a wall, which no end mill reaches, kept copper up to 2.5 mm high,
    and the deburr beside it rubbed it with the chamfering bit's body
    (Stock+Shoulder) after _fit_deburrs had found nothing there.

    args: compare, the path of sim_check.py's comparison of the stock all the
    setups leave with the part (JSON, in the design's frame); operations, a
    list of [setup name, operation name] of the deburrs whose simulation
    flags Stock+Shoulder; reach (mm, default 2.5: the bit's 3.175 mm body's
    radius and 0.9 mm), how near an edge a region of copper left comes for
    the edge to go; width (mm, default 3), the widest region that counts,
    which keeps out the scallops of a sloped face. Then run generate() to
    post the programs again."""
    rep = json.load(open(args['compare'], encoding='utf-8'))
    reach = float(args.get('reach', 2.5)) / 10
    regions = [r for r in rep['left'] if r['width_mm'] <= float(args.get('width', 3))
               and r['volume_mm3'] >= 0.2]
    cam = _cam()
    mm_ = _app().measureManager
    out = []
    redo = adsk.core.ObjectCollection.create()
    for sname, oname in args['operations']:
        s = cam.setups.itemByName(sname)
        o = next((q for q in s.allOperations if q.name == oname), None) if s else None
        if o is None:
            raise ValueError('no operation %r in %r' % (oname, sname))
        sels = o.parameters.itemByName('contours').value.getCurveSelections()
        edges = [e for i in range(sels.count) for e in sels.item(i).inputGeometry]
        points = []
        for r in regions:
            x0, y0, x1, y1 = (v / 10 for v in r['xy_extent_mm'])
            cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
            half = math.hypot(x1 - x0, y1 - y0) / 2
            best = None
            for e in edges:
                q = adsk.core.Point3D.create(cx, cy, e.boundingBox.minPoint.z)
                d = mm_.measureMinimumDistance(q, e).value
                if d <= half + reach and (best is None or d < best[0]):
                    best = (d, q)
            if best:
                points.append(best[1])
        n = _drop_deburr_edges(o, points)
        # only a toolpath the change put out of date: asked to generate one
        # that is still valid, Fusion opens a "No operation needs to be
        # generated" message box, which blocks every later call
        if n and not (o.hasToolpath and o.isToolpathValid):
            redo.add(o)
        out.append({'setup': sname, 'operation': oname, 'edges_left_out': n})
    if redo.count:
        _wait(cam.generateToolpath(redo), 60)
    print(json.dumps(out, indent=1))


def _drop_deburr_edges(op, points):
    """Leave out of a deburr's chains the edge nearest each of `points`
    (Point3D, cm), splitting a chain where an edge goes; the number left out."""
    if not points:
        return 0
    mm_ = adsk.core.Application.get().measureManager
    v = op.parameters.itemByName('contours').value
    sels = v.getCurveSelections()
    chains = []
    for i in range(sels.count):
        c = sels.item(i)
        if not c.objectType.endswith('ChainSelection'):
            return 0  # a kind of selection this does not edit
        geo = []
        for e in c.inputGeometry:
            if all(e.tempId != g.tempId for g in geo):
                geo.append(e)
        chains.append((geo, c.isOpen, c.isReverted))
    edges = [e for geo, _, _ in chains for e in geo]
    drop = set()
    for p in points:
        e = min(edges, key=lambda e: mm_.measureMinimumDistance(p, e).value)
        drop.add(e.tempId)
    sels.clear()
    for geo, is_open, rev in chains:
        if not is_open and any(e.tempId in drop for e in geo):
            k = next(j for j, e in enumerate(geo) if e.tempId in drop)
            geo = geo[k:] + geo[:k]  # a closed chain opens where an edge goes
        run = []
        for e in geo + [None]:
            if e is None or e.tempId in drop:
                if run:
                    s = sels.createNewChainSelection()
                    s.inputGeometry = run
                    s.isOpen = is_open or bool(drop & {g.tempId for g in geo})
                    s.isReverted = rev
                run = []
            else:
                run.append(e)
    if sels.count:
        v.applyCurveSelections(sels)
    else:
        op.isSuppressed = True  # every edge left out: nothing for it to deburr
    return len(drop)


def _drop_empty_ops(cam, adjusted):
    """Suppress each deburr, and each rest pass, Fusion found nothing to cut
    for, and list it under `adjusted`. A deburr selects whole pocket floors, and on a floor no tool
    reaches, such as a sliver left where a hole cuts a pocket's corner, Fusion's
    2D chamfer finds no edge it can follow and makes an empty toolpath; the floor
    has no burr to take off, and the empty operation would stop every program
    from being posted."""
    for s in cam.setups:
        if not s.name.endswith(SETUP_TAG):
            continue
        for o in s.allOperations:
            if o.isSuppressed:
                continue
            warn = (o.warning or '').lower()
            empty = 'no passes' in warn or 'empty' in warn
            if o.strategy == 'adaptive2d' and _manual((_tool_desc(o), None)) and empty:
                o.isSuppressed = True
                adjusted.append('%s / %s: suppressed, since Fusion found the 6 mm end mill no '
                                'way into its region: nothing roughs that region, so the '
                                'programs are not posted' % (s.name, o.name))
                continue
            if o.hasToolpath and o.isToolpathValid:
                continue
            if o.strategy == 'chamfer2d' and o.name.startswith('Deburr') and \
                    'Empty toolpath' in (o.warning or ''):
                o.isSuppressed = True
                adjusted.append('%s / %s: suppressed, since Fusion found no edge to deburr'
                                % (s.name, o.name))
            # a rest pass finds nothing to cut where the tools before it reached every corner, or where what they left is as narrow as its end mill
            elif o.strategy in ('pocket2d', 'adaptive2d') and \
                    _expr_true(o, 'useRestMachining') and empty:
                o.isSuppressed = True
                adjusted.append('%s / %s: suppressed, since Fusion found nothing for it '
                                'to cut: the tools before it left nothing, or the end mill '
                                'does not fit what they left, as in a gap of its own width '
                                '(the simulated stock shows which)' % (s.name, o.name))


def _tool_desc(o):
    return o.tool.parameters.itemByName('tool_description').value.value


def _expr_true(o, name):
    p = o.parameters.itemByName(name)
    return p is not None and p.expression.strip().lower() == 'true'


def _post_programs(cam, folder=None):
    """Post each NC program build made; returns the files written."""
    out = []
    for nc in cam.ncPrograms:
        if not nc.name.endswith(SETUP_TAG):
            continue
        p = nc.parameters
        if folder:
            _set(p, 'nc_program_output_folder', "'%s'" % folder.replace('\\', '/'))
        _try_set(p, 'nc_program_openInEditor', 'false')
        nc.postProcess(adsk.cam.NCProgramPostProcessOptions.create())
        where = p.itemByName('nc_program_output_folder').value.value
        name = p.itemByName('nc_program_filename').value.value
        out.append(os.path.join(where, name + '.cnc'))
    return out
