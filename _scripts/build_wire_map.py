#!/usr/bin/env python3
"""3D wire map v1.6: the collision wireframe on the Motion Lab's WebGL renderer, loading per level.

Successor of build_collision_proof.py (v1.0 - v1.5, one self-contained 7 MB page). The page is
now small and its data is a PACK of plain files beside it, so the same page and pack can be
served from disk, from the extras website and from the bridge on the player's PC. The page
loads the pack with <script> tags (so it opens from disk with no server), one level at a time:
the level's collision first, then only the figures that level places, then any survivor or
creature a feed names.

Inputs (all off the discs, nothing typed here):
    extracted_data/collision/<sc>.json          room collision (extract_collision.py)
    extracted_data/collision/room-geometry.json main floor per room
    extracted_data/spawn-positions.json         item spawn points
    extracted_data/room-cameras-nav.json        camera shots (.rdt s0) and AI waypoints (s15)
    extracted_data/door-graph.json              doors: where they are, where they go
    extracted_data/scripts/r<sc>.txt            ROOM_VARIANT_SET (0x5A), COLLISION_GROUP_ON/OFF (0xF0/0xF1)
    extracted_data/combat/enemy-placements.json which creature types each level places
    extracted_data/combat/enemy-type-names.json creature names
    _reference/motion-lab/data/                 models and motions, as the Motion Lab built them
                                                (run build_motion_lab.py first; git-ignored)
    _reference/collision/demo.replay.json       the DEMO clip (build_replays.py --clip)

Pack (written to _reference/collision/pack/, git-ignored, rebuilt by this script):
    index.js            WMP.index: levels (code, name, disc, file, bytes, creature types placed),
                        figures (key per survivor name and creature type, bytes per disc), names
    lv/<sc>.js          WMP.lv[sc]: one level (rooms, variants, walls/floors/doors/groups, item spots,
                        cameras, waypoints, doors)
    fig/<key>.<disc>.js WMP.fig[key.disc]: one figure: its default model, its motions (first
                        version of each id, as the lab lists them) and the motion blocks they use
    fig/<key>.<disc>.more.js  a survivor's other motions (overlay sets), loaded on first need
    fx/<sc>.js          WMP.fx[sc]: the scenario's weapon effects (11/30): models, keys, transparency tracks,
                        texture pages in fx/t/ (extract_effects.py; guide 3D VIEW "Game effects")
    it/<sc>.js          WMP.it[sc]: the level's item models (11/22): meshes with textures, item id -> [mesh, lift,
                        name], spawn point -> pose [yaw, tilt] (extract_item_models.py); 12/01: gun meshes carry j (joint
                        per vertex) and b (bind offsets), and the pack wp / wmd / wmdEv, the guns' moving parts
                        (extract_weapon_parts.py)
    demo.js             WMP.demo: the DEMO replay clip
Format notes and sizes: _reference/collision/collision.md ("Pack format").

    rm/<sc>/<stem>.js   WMP.rm[stem]: one room model (guide v15.07's ROOMS look), textures beside it in rm/<sc>/t/
                        (PNG; the bridge serves .js and .png under /wiremap/). Only with --room-models.

    py _scripts/build_wire_map.py [--ver 1.6] [--out _reference/collision/wire-map-v1.6.html]
                                  [--room-models [--sc 015,006] [--force]]
"""
import os
import json, re, sys, time
from collections import defaultdict
from pathlib import Path

ROOT = Path(os.environ.get('OB_ROOT') or Path(__file__).resolve().parent.parent)   # OB_ROOT: the bridge's 3D-pack workspace (pack3d.py)
XD = ROOT / 'extracted_data'
COL = XD / 'collision'
LAB = ROOT / '_reference' / 'motion-lab' / 'data'
HERE = ROOT / '_reference' / 'collision'
PACK = HERE / 'pack'
VER = sys.argv[sys.argv.index('--ver') + 1] if '--ver' in sys.argv else '1.6'
OUT = Path(sys.argv[sys.argv.index('--out') + 1]) if '--out' in sys.argv else HERE / f'wire-map-v{VER}.html'
TEMPLATE = Path(__file__).with_name('wire_map_template.html')
Q = 5  # coordinates stored in 5-unit (5 cm) steps, as v1.0 - v1.5

STORY = ['001', '002', '028', '035', '041', '040', '010', '015', '006', '026']   # r001..r010 order
GUIDE = {'001': 'r001', '002': 'r002', '028': 'r003', '035': 'r004', '041': 'r005',
         '040': 'r006', '010': 'r007', '015': 'r008', '006': 'r009', '026': 'r010'}
SURVIVORS = ['Kevin', 'Mark', 'Jim', 'George', 'David', 'Alyssa', 'Yoko', 'Cindy']   # P00 .. P07


def load(p):
    return json.loads(Path(p).read_text(encoding='utf-8'))


def q(vals):
    return [round(v / Q) for v in vals]


def put(path, ns, key, obj):
    """One pack file: a script that files obj under WMP[ns][key]."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f'(window.WMP=window.WMP||{{}}).{ns}=WMP.{ns}||{{}};WMP.{ns}[{json.dumps(key)}]='
                    + json.dumps(obj, separators=(',', ':'), ensure_ascii=False) + ';\n', encoding='utf-8', newline='\n')
    return path.stat().st_size


def lab(path):
    """A Motion Lab data file's object (they are `...MLD.x["key"]=<json>;`)."""
    t = path.read_text(encoding='utf-8')
    return json.loads(t[t.index(']=') + 2:].rstrip().rstrip(';'))


# ── collision: wire edges per subset of triangles (base, each door, each group)

def wire_edges(tris):
    """Edges used once, or shared by two triangles that do not lie in one plane (as extract_collision)."""
    seen = defaultdict(list)
    for t in tris:
        p = [tuple(t[1 + 3 * i:4 + 3 * i]) for i in range(3)]
        u = [p[1][k] - p[0][k] for k in range(3)]
        v = [p[2][k] - p[0][k] for k in range(3)]
        n = [u[1] * v[2] - u[2] * v[1], u[2] * v[0] - u[0] * v[2], u[0] * v[1] - u[1] * v[0]]
        ln = sum(x * x for x in n) ** .5 or 1
        n = [x / ln for x in n]
        for a, b in ((0, 1), (1, 2), (2, 0)):
            if p[a] != p[b]:
                seen[(min(p[a], p[b]), max(p[a], p[b]))].append(n)
    out = []
    for (a, b), ns in seen.items():
        if len(ns) == 2 and sum(x * y for x, y in zip(*ns)) > 0.999:
            continue
        out += [*a, *b]
    return out


def split(tris):
    """base / doors {n: tris} / groups {g: tris} / furniture by the triangle flags (_docs/collision-flags.md):
    kind = bits 0-7 (1 = a door's), door number = bits 24-27, group bits 28-31 (bit 28 + g = group g).
    Furniture (11/21 night): a wall triangle without class bit 17, which the flags doc finds only on the room's
    outer shell (J's Bar: shell 0x2F, counter, tables and barrels 0x29)."""
    base, doors, groups, furn = [], defaultdict(list), defaultdict(list), []
    for t in tris:
        f = t[0] & 0xFFFFFFFF
        gb = f >> 28
        if gb:
            for g in range(4):
                if gb >> g & 1:
                    groups[g].append(t)
        elif f & 0xFF == 1:
            doors[(f >> 24) & 15].append(t)
        elif (f >> 16) & 0xFF and not (f >> 17) & 1:
            furn.append(t)
        else:
            base.append(t)
    return base, doors, groups, furn


# ── the plan look (guide v15.07, user 11/22): walls cut at waist height like a floor plan, with a short rim

RIM = 100       # cm: the wall band kept, from the wall's foot up (waist height; the user's "The Sims with walls down")
FOOT = 40       # cm: a wall triangle counts as standing on a floor when its lowest corner is this close to one


def outline(tris, crease=0.94):
    """A floor's outline: edges used once, or shared by two triangles bent by more than about 20 degrees
    (a step, a ramp's lip). Fewer lines than wire_edges, which keeps every bend over 2.5 degrees."""
    seen = defaultdict(list)
    for t in tris:
        p = [tuple(t[1 + 3 * i:4 + 3 * i]) for i in range(3)]
        u = [p[1][k] - p[0][k] for k in range(3)]
        v = [p[2][k] - p[0][k] for k in range(3)]
        n = [u[1] * v[2] - u[2] * v[1], u[2] * v[0] - u[0] * v[2], u[0] * v[1] - u[1] * v[0]]
        ln = sum(x * x for x in n) ** .5 or 1
        n = [x / ln for x in n]
        for a, b in ((0, 1), (1, 2), (2, 0)):
            if p[a] != p[b]:
                seen[(min(p[a], p[b]), max(p[a], p[b]))].append(n)
    out = []
    for (a, b), ns in seen.items():
        if len(ns) == 2 and abs(sum(x * y for x, y in zip(*ns))) > crease:
            continue
        out += [*a, *b]
    return out


def clip_slab(poly, lo, hi):
    """Sutherland-Hodgman: the polygon's part with lo <= y <= hi."""
    for keep, y0 in ((lambda y: y >= lo, lo), (lambda y: y <= hi, hi)):
        out = []
        for i in range(len(poly)):
            a, b = poly[i - 1], poly[i]
            ia, ib = keep(a[1]), keep(b[1])
            if ib:
                if not ia:
                    t = (y0 - a[1]) / (b[1] - a[1])
                    out.append(tuple(a[k] + (b[k] - a[k]) * t for k in range(3)))
                out.append(b)
            elif ia:
                t = (y0 - a[1]) / (b[1] - a[1])
                out.append(tuple(a[k] + (b[k] - a[k]) * t for k in range(3)))
        poly = out
        if len(poly) < 3:
            return []
    return poly


def floor_index(floors, cell=200):
    """Floor triangles by grid cell (cm), each with its x/z box and mean height, for finding the floor beside a wall."""
    grid = defaultdict(list)
    for t in floors:
        xs, zs, ys = (t[1], t[4], t[7]), (t[3], t[6], t[9]), (t[2], t[5], t[8])
        rec = (min(xs) - NEAR, max(xs) + NEAR, min(zs) - NEAR, max(zs) + NEAR, sum(ys) / 3)
        for gx in range(int((min(xs) - NEAR) // cell), int((max(xs) + NEAR) // cell) + 1):
            for gz in range(int((min(zs) - NEAR) // cell), int((max(zs) + NEAR) // cell) + 1):
                grid[(gx, gz)].append(rec)
    return grid, cell


NEAR = 60       # cm: a floor triangle this close (on the plan) to a wall counts as the floor beside it


def rim(walls, fidx):
    """Walls as a plan: each wall triangle cut to the RIM cm above the floor beside it. Returns (band triangles flat
    [x,y,z]*3, top lines flat [x,y,z]*2): the band is the short wall, the top line its cut edge (a full wall's cut at
    RIM, a low wall's or counter's own top). Collision walls run on below the floor (the Desperate Times Main Hall's
    from 1.5 to 2 m under it), so the floor is the one beside the wall on the plan: of the floor triangles within
    NEAR of the wall's corners or middle, the highest the wall rises at least 20 cm above. A wall with none (a soffit,
    the top of a tall wall over a lower floor's ceiling) is left out."""
    grid, cell = fidx
    band, top = [], []
    for t in walls:
        p = [tuple(t[1 + 3 * i:4 + 3 * i]) for i in range(3)]
        y0, y1 = min(c[1] for c in p), max(c[1] for c in p)
        if y1 - y0 < 1:
            continue
        pts = p + [tuple(sum(c[k] for c in p) / 3 for k in range(3))]
        best = None
        for x, _, z in pts:
            for r in grid.get((int(x // cell), int(z // cell)), ()):
                if r[0] <= x <= r[1] and r[2] <= z <= r[3] and y0 - FOOT <= r[4] <= y1 - 20 and (best is None or r[4] > best):
                    best = r[4]
        if best is None:
            continue
        poly = clip_slab(p, best, best + RIM)
        if len(poly) < 3 or max(c[1] for c in poly) - min(c[1] for c in poly) < 20:
            continue
        for i in range(1, len(poly) - 1):
            band += [*poly[0], *poly[i], *poly[i + 1]]
        ym = max(c[1] for c in poly)
        for i in range(len(poly)):
            a, b = poly[i - 1], poly[i]
            if a[1] >= ym - 1 and b[1] >= ym - 1 and (a[0], a[2]) != (b[0], b[2]):
                top += [*a, *b]
    return band, top


# ── the rooms look (guide v15.07): the game's own textured room models (decode #2, _docs/room-models.md)

_RMI = None


def model_of(sc, no, var):
    """The room model's file stem for a collision room variant, or None (extracted_data/room-models/index.json)."""
    global _RMI
    if _RMI is None:
        p = XD / 'room-models' / 'index.json'
        _RMI = load(p)['scenarios'] if p.is_file() else {}
    stem = f'r{sc}{no:02d}{var:02d}'
    return stem if stem + '.nbd' in ((_RMI.get(sc) or {}).get('rooms') or {}) else None


def see_through(me):
    """v1.8 (guide v15.19): a mesh drawn see-through, by its vertex alpha (type 11 +12, 255 = solid). Shadow, dirt and
    smoke layers lie over a solid base with alpha fading to 0 at their edges (Desperate Times rooftop r0150800, End of
    the Road r0065300); drawn solid they paint the base black. See _docs/room-models.md "Draw modes"."""
    # cached on the mesh: the callers ask once per triangle (12/10: 135 s of a 157 s room build on scenario 010)
    v = me.get('_st')
    if v is None:
        v = me['_st'] = any(c[3] < 254.5 for c in me['col'])
    return v


_DS = None


def unlit_meshes(stem):
    """v1.9 (guide v15.22): {(set, mesh)} of the room model's UNLIT meshes: draw-state word 5 = 0 (7% of room meshes;
    extract_room_draw_states.py, DISC). The game halves their vertex colour (255 = full) and lights the rest through
    VU1 with the camera's ambient (.FOG +0x10). A group's fifth field is 1 for lit. _docs/room-fog-lights.md."""
    global _DS
    if _DS is None:
        p = XD / 'room-models' / 'draw-states.json'
        _DS = load(p)['rooms'] if p.is_file() else {}
    out = set()
    for si, st in enumerate(_DS.get(stem) or []):
        for key, ms in st.items():
            if key != 'none' and int(key.split(',')[4]) == 0:
                out.update((si, m) for m in ms)
    return out


def additive_meshes(stem):
    """v3.0 (guide v15.98): {(set, mesh)} the game ADDS to the picture: draw-state word 12 = 1. DISC (File 2): the mesh
    block's w11 | w12 << 4 is kept on the draw record (0x1d9a84) and 0.DAT 0x347ce0 sends it to render state 0x5e; the
    ALPHA writer 0x197a10 makes 0x32 the GS ALPHA 0x44 (Cs As + Cd (1 - As)) and 0x12 the additive 0x48 (Cs As + Cd).
    Group field 4 (blend) is 2 for these."""
    unlit_meshes(stem)   # loads _DS
    return {(si, m) for si, st in enumerate(_DS.get(stem) or []) for key, ms in st.items()
            if key != 'none' and int(key.split(',')[11]) == 1 for m in ms}


_ANIM = None
ANIM_CH = {'alpha': 'a', 'red': 'r', 'green': 'g', 'blue': 'b', 'uv_offset_u': 'u', 'uv_offset_v': 'v',
           'uv_scale_u': 'su', 'uv_scale_v': 'sv', 'uv_rotate': 'ur'}

COL_CH = ('alpha', 'red', 'green', 'blue')   # v2.9: the static tracks carried (room_anim)
XF_CH = {'scale_x': 'sx', 'scale_y': 'sy', 'scale_z': 'sz', 'rot_x': 'rx', 'rot_y': 'ry', 'rot_z': 'rz',
         'pos_x': 'px', 'pos_y': 'py', 'pos_z': 'pz'}


def _packed(t):
    """v2.9: the draw (0.DAT 0x345ac0 @0x345ca8..0x345e14, DISC) turns alpha, R, G, B into int(v * 255) with no clamp
    and packs them A << 24 | R << 16 | G << 8 | B, so a value over 1.0 spills its high bits into the next byte up
    (Wild Things' colour scale 8.0: R G B 2040 -> bytes 255, 255, 248). Where every colour/alpha value is a constant
    and one is out of 0..1, the pack carries the bytes the game ends up with; animated values are only clamped."""
    ch = {q[0]: q for q in t if q[0] in 'argb'}
    out = any(not 0 <= k[1] <= 1 for q in ch.values() for k in q[2])
    if not out:
        return
    if all(q[1] == 0 and len(q[2]) == 1 for q in ch.values()):
        v = {c: ch[c][2][0][1] if c in ch else 1.0 for c in 'argb'}
        w = 0
        for c, sh in (('a', 24), ('r', 16), ('g', 8), ('b', 0)):
            w |= (int(v[c] * 255) << sh) & 0xffffffff
        for c, sh in (('a', 24), ('r', 16), ('g', 8), ('b', 0)):
            byte = (w >> sh) & 0xff
            if c in ch:
                ch[c][2] = [[0, round(byte / 255, 4)]]
            elif byte != 255:
                t.append([c, 0, [[0, round(byte / 255, 4)]]])
    else:
        for q in ch.values():
            q[2] = [[k[0], min(1.0, max(0.0, k[1]))] for k in q[2]]


def room_anim(sc, stem):
    """v2.3 (guide v15.64, fidelity-gaps.md #10): {set-1 mesh: animation} from the room's effect file
    (extract_room_effect_anim.py, DISC; record i drives set-1 mesh i). Each: t = [[channel, loop ticks, [[tick, value],
    ...]], ...] for the colour and texture channels (alpha, r g b 0-1; UV offset in texture widths, UV scale, UV rotation
    in degrees), fb = [cols, rows, ticks a frame, start delay] for a flip-book. v2.5 (guide v15.66): x = the mesh
    transform tracks [[channel, loop, keys]] (sx sy sz scale, rx ry rz degrees, px py pz cm), placed in the node's
    frame by nw (added in the room loop). Not carried: the camera-driven UV offset (constant under a fixed camera)."""
    global _ANIM
    if _ANIM is None:
        p = XD / 'room-models' / 'room-effect-anim.json'
        _ANIM = load(p)['rooms'] if p.is_file() else {}
    out = {}
    for e in (_ANIM.get(f'{sc}/e{stem[1:]}.bin') or {}).get('effects') or []:
        m = (e.get('set1_mesh') or {}).get('mesh')
        if m is None:
            continue
        a = {}
        t = [[ANIM_CH[x['channel']], x['loop_ticks'], [[k[0], round(k[1], 4)] for k in x['keys']]]
             for x in e.get('tracks') or [] if x.get('animated') and x['channel'] in ANIM_CH]
        # v2.9 (12/22; 2.DAT update 0x546a70 @0x546c1c, tracks 0x563d20 table 0x751430, DISC): every frame the game
        # starts alpha and R G B at 1.0, applies the tracks, then multiplies alpha by the record's +0x20 and R G B by
        # +0x24. So a one-key (static) alpha or colour track is a constant the game applies, and the scales apply to
        # every record: carried as one-key tracks [ch, 0, [[0, v]]] (the guide's anTrack reads one key as a constant),
        # the scales folded into the keys. Before v2.9 only animated tracks were carried (2,072 static colour/alpha
        # tracks != 1.0 dropped, e.g. BFP's eye record alpha 0.0). Not for Desperate Times' gas records: the guide
        # applies their static alpha 0.784 itself (v15.68, glAn), so carrying it would apply it twice.
        gas = sc == '015' and 'r015_702.sld' in ((e.get('set1_mesh') or {}).get('textures') or [])
        if not gas:
            t += [[ANIM_CH[x['channel']], 0, [[0, round(x['keys'][0][1], 4)]]]
                  for x in e.get('tracks') or [] if not x.get('animated') and x['keys'] and x['channel'] in COL_CH
                  and abs(x['keys'][0][1] - 1.0) > 1e-6]
        for ch, sk in (('a', 'alpha_scale'), ('r', 'colour_scale'), ('g', 'colour_scale'), ('b', 'colour_scale')):
            k = e.get(sk)
            if k is None:
                continue
            tr = next((q for q in t if q[0] == ch), None)
            if tr is None:
                t.append([ch, 0, [[0, round(k, 4)]]])
            else:
                tr[2] = [[q[0], round(q[1] * k, 4) + 0.0] for q in tr[2]]
        _packed(t)
        if t:
            a['t'] = t
        x = [[XF_CH[k['channel']], k['loop_ticks'], [[q[0], round(q[1], 4)] for q in k['keys']]]
             for k in e.get('tracks') or [] if k.get('animated') and k['channel'] in XF_CH]
        if x:
            a['x'] = x
        f = e.get('flipbook')
        if f:
            a['fb'] = [f['cols'], f['rows'], f['ticks_per_frame'], f['start_delay_ticks']]
        # v2.6 (guide v15.68): Desperate Times' gas. Level task 3 (2.DAT 0x6FADD0, table 0x74EEB0, 15 rooms) fades exactly
        # the records using r015_702.sld toward the room's gas flag (DISC, 12/10 trace). gas = 1; eye = 1 for the
        # billboard ones (flag 0x10) whose node sits at the origin: the shell and domes hung on the camera (INFERRED).
        sm = e.get('set1_mesh') or {}
        if sc == '015' and 'r015_702.sld' in (sm.get('textures') or []):
            a['gas'] = 1
        # v2.8 (guide v15.70; 2.DAT spawn 0x546530, update 0x546a70, draw 0x345f48, DISC 12/10): record flag 0x10 pins
        # the mesh to the camera eye (node pose dropped, keyed scale/rotation kept); flag 1 turns it to face the eye
        # (bb 1: Ry(yaw) Rx(-pitch), node pose dropped; flags 1+2, bb 2: about y only, node pose kept); flag 4 (not with
        # 0x10) offsets the UV by the camera angle, cu = [Fu, Fv].
        fl = e.get('flags', 0)
        if fl & 0x10:
            a['eye'] = 1
        elif fl & 1:
            a['bb'] = 2 if fl & 2 else 1
        cu = e.get('camera_uv')
        if cu and not fl & 0x10:
            a['cu'] = [cu['u_factor'], cu['v_factor']]
        if a:
            out[m] = a
    return out


def fogless_meshes(stem):
    """v2.1 (guide v15.59, 12/09): {(set, mesh)} drawn with fog off: draw-state word 8 = 1 (3,580 of 55,448 room
    meshes). DISC: the packet builder ORs FGE into PRIM only when the mesh's flags & 0x18000 == 0x8000, and w8 = 1
    clears 0x8000 (File 2 0x18a220-0x18a448; the no-fog VU program 0x19). _reference/collision/fidelity-gaps.md #5."""
    unlit_meshes(stem)
    out = set()
    for si, st in enumerate(_DS.get(stem) or []):
        for key, ms in st.items():
            if key != 'none' and int(key.split(',')[7]) == 1:
                out.update((si, m) for m in ms)
    return out


_CN = None


def cam_masks(stem):
    """v2.1 (guide v15.59, 12/09): per camera n of this room variant, the set-0 meshes it does not draw. DISC: each
    camera's 128-bit mask (.rdt section 0 +0xE4) is copied at the cut into bit 0 of every room-model slot's state
    byte (2.DAT 0x595124-0x59518c), and the draw gate (BIN/0.DAT 0x345424) skips a slot whose bit 0 is clear; slot =
    the set-0 mesh index (ELF 0x1d96e8 counts AMO chunk 2). Slot k is byte k >> 3, bit k & 7 of the stored mask.
    753 of 3,069 cameras hide at least one mesh; most sit behind or at the lens (a locker door in Underbelly's Break
    room hides from the in-locker cameras). _reference/collision/fidelity-gaps.md #6."""
    global _CN
    if _CN is None:
        f = XD / 'room-cameras-nav.json'
        _CN = load(f)['scenarios'] if f.is_file() else {}
    r = (_CN.get(stem[1:4]) or {}).get(stem + '.rdt') or {}
    out = {}
    for n, c in enumerate(r.get('cameras') or []):
        b = bytes.fromhex(c.get('mask') or '')
        hid = [k for k in range(len(b) * 8) if not (b[k >> 3] >> (k & 7)) & 1]
        if hid:
            out[n] = hid
    return out


_CO = None


def cam_ops(sc, no, var):
    """v2.1 (guide v15.59, 12/09): the room scripts' camera switches (extract_camera_ops.py, DISC handlers 0x10-0x15)
    for one room variant: ({camera n: on/off ops}, [[conds, n forced / -1 released]])."""
    global _CO
    if _CO is None:
        f = XD / 'scripts' / 'camera-ops.json'
        _CO = load(f)['scenarios'] if f.is_file() else {}
    r = (_CO.get(sc) or {}).get(f'{no:02d}{var:02d}') or {}
    return r.get('cams') or {}, r.get('force') or []


def prop_faces(pts, tris):
    """v1.9 (guide v15.24): per triangle, True when its welded piece is a prop (under 2.5 m on every axis). The game
    leaves out the faces of a prop its fixed cameras never see (End of the Road's mailbox and newspaper box, r0065300:
    absent on the disc, _docs/room-models.md "Faces the game never built"); the guide can draw these pieces from both
    sides. Walls, floors and ceilings are bigger pieces and keep the one-sided draw that drops the near walls."""
    key = [(round(p[0] / 2), round(p[1] / 2), round(p[2] / 2)) for p in pts]
    par = {}

    def find(x):
        par.setdefault(x, x)
        while par[x] != x:
            par[x] = par[par[x]]; x = par[x]
        return x
    for _, a, b, c in tris:
        ra = find(key[a]); par[find(key[b])] = ra; par[find(key[c])] = ra
    lo, hi = {}, {}
    for i, p in enumerate(pts):
        r = find(key[i])
        lo[r] = [min(u, v) for u, v in zip(lo.get(r, p), p)]; hi[r] = [max(u, v) for u, v in zip(hi.get(r, p), p)]
    return [max(h - l for h, l in zip(hi[find(key[a])], lo[find(key[a])])) < 250 for _, a, _, _ in tris]


_RS = None   # extracted_data/scripts/room-states.json, per scenario (extract_room_states.py)


def room_states():
    global _RS
    if _RS is None:
        f = XD / 'scripts' / 'room-states.json'
        _RS = load(f)['scenarios'] if f.is_file() else {}
    return _RS


def room_models(scs):
    """pack/rm/<sc>/<stem>.js (WMP.rm[stem]) for every room model of the scenarios, and the scenario's textures once
    each as pack/rm/<sc>/t/<name>.png. Positions in pack steps (cm / Q), f32; uv f32; baked vertex colour u8 (128 =
    full); triangles grouped by texture, wound so the game's normals face out (extract_room_models.triangles), so
    the guide can cull the faces turned from the camera: the near walls and the ceiling drop away. Slow (a few
    seconds a room); skips a room whose file is already there unless --force."""
    import base64, io, struct
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import extract_room_models as erm, disc, tim2
    force = '--force' in sys.argv
    # v1.7 (11/25): the pieces the game moves (door leaves, push boxes, type 6/7 room objects such as drawers) leave the
    # merged room mesh and go out as movers, each in its node's local space with what rebuilds its world matrix:
    # parent rotation (pr, 3x3 with scale), Euler r (R = Rz Ry Rx, extract_models.mat3), node scale s, world
    # translation t (pack steps). Door swings add to r[1] (the game adds the curve to the leaf's yaw, 0x690680).
    # Which mesh slots: extracted_data/room-objects.json (extract_room_objects.py, disc-verified).
    ro = load(XD / 'room-objects.json') if (XD / 'room-objects.json').is_file() else {'scenarios': {}}
    room_states()
    for sc in scs:
        rooms = sorted(((_RMI or {}).get(sc) or {}).get('rooms') or {})
        if not rooms:
            model_of(sc, 0, 0)
            rooms = sorted((_RMI.get(sc) or {}).get('rooms') or {})
        out = PACK / 'rm' / sc
        (out / 't').mkdir(parents=True, exist_ok=True)
        sld, t0, n = None, time.time(), 0
        for fn in rooms:
            stem = fn[:-4]
            dst = out / f'{stem}.js'
            if dst.is_file() and not force:
                continue
            if sld is None:
                sld = erm.scenario_textures(sc)
            name = next((x for x in disc.names(sc) if x.lower() == fn), fn)
            r = erm.parse_room(disc.read(sc, name))
            pos, uv, col, groups, texi = [], [], [], defaultdict(list), {}
            rr = ((ro['scenarios'].get(sc) or {}).get('rooms') or {}).get(stem[4:8]) or {}
            unlit = unlit_meshes(stem)
            adds = additive_meshes(stem)
            nofog = fogless_meshes(stem)
            hideable = {k for ks in cam_masks(stem).values() for k in ks}
            anim = room_anim(sc, stem)
            if len(r['sets']) > 1:   # v2.5: a moving mesh's node frame, world rotation (9) + position (3, pack units)
                for nid, mi, R, T in r['sets'][1]['placed']:
                    if mi in anim and any(k in anim[mi] for k in ('x', 'eye', 'bb', 'cu')):
                        anim[mi]['nw'] = [round(c, 5) for c in R] + [round(c / Q, 3) for c in T]
            mvk = {}
            for dd in rr.get('doors') or []:
                if dd.get('slot') is not None:
                    mvk[dd['slot']] = dict(k='door', id=dd['door'], mech=dd.get('mechanism'), style=dd.get('style'))
            for pp in rr.get('props') or []:
                if pp.get('slot') is not None:
                    mvk.setdefault(pp['slot'], dict(k='prop', id=pp['prop']))
            for oo in rr.get('objects') or []:
                if oo.get('slot') is not None:
                    mvk.setdefault(oo['slot'], dict(k='obj', id=oo['id'], kind=oo.get('kind'), sub=oo.get('sub')))
            # v1.10 (guide v15.46, 12/02): room-model pieces the room scripts show, hide or pose by flag
            # (extract_room_states.py: 0xB0 show, 0xB1 hide, 0xB4 pose preset) leave the merged mesh too, carrying
            # their ops, so the guide can draw the room before or after the event (EotR's rooftop gap sheet).
            rs = (((_RS or {}).get(sc) or {}).get('rooms') or {})
            for ln, M in ((rs.get(stem[4:8]) or rs.get(stem[4:6] + '00') or {}).get('models') or {}).items():
                if M.get('slot') is None or not M.get('ops'):
                    continue
                e = mvk.setdefault(M['slot'], dict(k='model', id=int(ln)))
                e.update(lm=int(ln), ops=M['ops'])
            movers = []
            for si_, st in enumerate(r['sets']):
                for nid, mi, R, T in st['placed']:
                    me = st['meshes'][mi]
                    if si_ == 0 and mi in mvk:
                        nd = st['nodes'][nid]
                        if nd['par'] in st['nodes']:
                            par = next((PR for k2, _, PR, _ in st['placed'] if k2 == nd['par']), None)
                            if par is None:   # an unmeshed parent: walk its chain
                                par, k2 = [1, 0, 0, 0, 1, 0, 0, 0, 1], nd['par']
                                chain = []
                                while k2 in st['nodes']:
                                    chain.append(st['nodes'][k2]); k2 = st['nodes'][k2]['par']
                                for n2 in reversed(chain):
                                    R2 = erm.mat3(n2['r']); R2 = [R2[q] * n2['s'][q % 3] for q in range(9)]
                                    par = erm.mmul(par, R2)
                        else:
                            par = [1, 0, 0, 0, 1, 0, 0, 0, 1]
                        mp, mu, mc, mg = [], [], [], defaultdict(list)
                        for k, pv in enumerate(me['pos']):
                            mp += [c / Q for c in pv]
                            u = me['uv'][k] if k < len(me['uv']) else (0, 0)
                            mu += [u[0], u[1]]
                            c = me['col'][k] if k < len(me['col']) else (128, 128, 128, 128)
                            mc += [max(0, min(255, int(c[j]))) for j in range(4)]
                        for si, a, b, c in erm.triangles(me):
                            mat = erm.material_of(me, si)
                            tex = erm.texture_name(r, st, mat, sld)
                            glow = mat is not None and mat < len(st['materials']) and st['materials'][mat]['kind'] == 18
                            mg[(tex or '', glow, (2 if (si_, mi) in adds else see_through(me)), (si_, mi) not in unlit, (si_, mi) in nofog)] += [a, b, c]
                        movers.append(dict(mvk[mi], slot=mi, pr=[round(x, 6) for x in par], r=[round(x, 6) for x in nd['r']],
                                           s=[round(x, 6) for x in nd['s']], t=[round(x / Q, 3) for x in T], pos=mp, uv=mu, col=mc, g=mg))
                        continue
                    base = len(pos) // 3
                    for k, p in enumerate(me['pos']):
                        pos += [c / Q for c in erm.xf(R, T, p)]
                        u = me['uv'][k] if k < len(me['uv']) else (0, 0)
                        uv += [u[0], u[1]]
                        c = me['col'][k] if k < len(me['col']) else (128, 128, 128, 128)
                        col += [max(0, min(255, int(c[j]))) for j in range(4)]
                    tris = list(erm.triangles(me))
                    props = prop_faces([erm.xf(R, T, p) for p in me['pos']], tris)
                    for (si, a, b, c), pf in zip(tris, props):
                        mat = erm.material_of(me, si)
                        tex = erm.texture_name(r, st, mat, sld)
                        glow = mat is not None and mat < len(st['materials']) and st['materials'][mat]['kind'] == 18
                        hm = mi if si_ == 0 and mi in hideable else -1   # v2.1: a mesh some camera hides keeps its own group
                        # v2.1: a see-through mesh keeps its own groups, in the disc's mesh order (dicts keep insertion
                        # order), so the guide's see-through pass draws them in the game's order (fidelity-gaps.md #8)
                        so = (si_, mi) if see_through(me) or (si_, mi) in adds else None
                        an = mi if si_ == 1 and mi in anim else -1   # v2.3: an animated set-1 mesh keeps its own group
                        groups[(tex or '', glow, (2 if (si_, mi) in adds else see_through(me)), (si_, mi) not in unlit, pf, (si_, mi) in nofog, hm, so, an)] += [base + a, base + b, base + c]
            for tex, *_ in list(groups) + [kk for m_ in movers for kk in m_['g']]:
                if tex and tex not in texi:
                    png = out / 't' / (re.sub(r'[^A-Za-z0-9_.-]', '_', tex) + '.png')
                    if not png.is_file():
                        try:
                            im = tim2.decode_tex(disc.read(sc, tex))[0]
                        except ValueError as e:   # a TIM2 kind tim2.py does not read yet (img type 2): drawn grey
                            print(f'    {sc} {tex}: {e}, drawn grey')
                            texi[tex] = None
                            continue
                        buf = io.BytesIO()
                        im.save(buf, 'PNG')
                        png.write_bytes(buf.getvalue())
                    texi[tex] = f'rm/{sc}/t/{png.name}'
            nv = len(pos) // 3
            fmt = '<%dH' if nv < 65536 else '<%dI'
            b64 = lambda f, a: base64.b64encode(struct.pack(f % len(a), *a)).decode()
            mv = []
            for m_ in movers:
                n_ = len(m_['pos']) // 3
                mv.append({k: m_[k] for k in m_ if k not in ('pos', 'uv', 'col', 'g')} | dict(
                    nv=n_, pos=b64('<%df', m_['pos']), uv=b64('<%df', m_['uv']), col=base64.b64encode(bytes(m_['col'])).decode(),
                    groups=[[texi.get(t), b64('<%dH', ix), 1 if g else 0, 2 if b_ == 2 else 1 if b_ else 0, 1 if l_ else 0, 0, 1 if nf else 0] for (t, g, b_, l_, nf), ix in m_['g'].items()]))
            put(dst, 'rm', stem, dict(bm=1, nv=nv, pos=b64('<%df', pos), uv=b64('<%df', uv), col=base64.b64encode(bytes(col)).decode(),
                                      u32=nv >= 65536, groups=[[texi.get(t), b64(fmt, ix), 1 if g else 0, 2 if b_ == 2 else 1 if b_ else 0, 1 if l_ else 0, 1 if pf else 0, 1 if nf else 0, hm, an] for (t, g, b_, l_, pf, nf, hm, _so, an), ix in groups.items()],
                                      **({'mv': mv} if mv else {}),
                                      **({'an': {str(k): v for k, v in anim.items()}} if anim else {})))
            n += 1
        print(f'  room models {sc}: {n} written, {len(rooms)} in all ({time.time() - t0:.0f} s)')


_FOG = None


def fog_of(sc, no, var):
    """v1.9 (guide v15.22): the room variant's .FOG records (extract_room_fog.py, DISC), one per camera index:
    [near, far (pack steps), fog r g b, ambient r g b] or 0 for a record that changes nothing (on = 0). None when
    the variant has no .FOG file or only a version the loader skips. Layout: _docs/room-fog-lights.md."""
    global _FOG
    if _FOG is None:
        p = XD / 'room-models' / 'fog-lights.json'
        _FOG = load(p)['scenarios'] if p.is_file() else {}
    e = (_FOG.get(sc) or {}).get(f'r{sc}{no:02d}{var:02d}') or {}
    # v2.5 (12/12, no guide change: the page reads the pack): the .rdt section 13 table ('fog'), the copy the game uses (LIVE: a red section 13
    # with the .FOG file untouched came up red, toward-file3.md gap 7). A variant with no .rdt of its own keeps its
    # .FOG file ('fog_file'): which table those get is untested.
    e = e.get('fog') or e.get('fog_file') or {}
    recs = e.get('records') or []
    # v2.2 (guide v15.63, figure lighting, fidelity-gaps.md #3): + figure ambient (.FOG +0x14), the camera's
    # directional light diffuse A (+0x24) and fill B (+0x34), 0-1, its two angles (+0x54/+0x58, 0x10000 a turn), the
    # camera-direction flag (+0x5C bit 0), the shadow kind word (+0x1A) and the projected shadow's darkness (+0x18).
    # Indices 8-10 ambient, 11-13 A, 14-16 B, 17-18 angles, 19 flag, 20 shadow kind, 21 darkness, 22-23 the projected
    # shadow's light angles (+0x1C/+0x20, 2.DAT 0x68DB10; v2.4, guide v15.65). Older pages read 0-7.
    return [[round(x['near'] / Q, 1), round(x['far'] / Q, 1), *x['fog'], *x['amb'], *x.get('amb2', [128, 128, 128]),
             *[round(c, 3) for c in x['light0'][0][:3]], *[round(c, 3) for c in x['light0'][1][:3]],
             *x.get('dir', [0, 0]), x.get('dcam', 0), x.get('shadow', 0), x.get('sdark', 0), *x.get('ang', [0, 0])]
            if x['on'] else 0 for x in recs] or None


def lig_of(sc, no, var):
    """v2.2 (guide v15.63): the room variant's light table (v2.6: .rdt section 11, else .LIG) set 0, the set every room script selects (op 0x20, DISC), for the
    figure lights: [x, y, z (cm, as on disc), radius (cm), falloff, A r g b, B r g b] each, lights with falloff <= 0
    skipped as the loader does (0x68d870). fidelity-gaps.md #3."""
    fog_of(sc, no, var)
    # v2.6 (12/12, no guide change): the .rdt section 11 table ('lig'), the copy the game uses (LIVE: a red section 11
    # light 0 was the live light table, the .LIG file untouched; toward-file3.md gap 7). A variant with no .rdt of its
    # own keeps its .LIG file ('lig_file'), untested, as the fog does.
    e = (_FOG.get(sc) or {}).get(f'r{sc}{no:02d}{var:02d}') or {}
    e = e.get('lig') or e.get('lig_file') or {}
    sets = e.get('sets') or []
    if not sets:
        return None
    out = [[*x['pos'], x['r'], x['k'], *[round(c, 3) for c in x['a']], *[round(c, 3) for c in x['b']]]
           for x in sets[0].get('lights') or [] if x.get('k', 0) > 0]
    return out or None


def scripts(sc):
    """Per room: variants a script sets (ROOM_VARIANT_SET room, variant), groups its scripts switch."""
    p = XD / 'scripts' / f'r{sc}.txt'
    vset, grp, disc = defaultdict(set), defaultdict(set), None
    if not p.is_file():
        return vset, grp, disc
    room = None
    for line in p.read_text(encoding='utf-8').splitlines():
        if line.startswith('# r') and 'File ' in line:
            m = re.search(r'File (\d) disc', line)
            disc = m.group(1) if m else None
        if line.startswith('## '):
            m = re.match(r'## ROOM (\d+) variant', line)
            room = int(m.group(1)) if m else None
            continue
        m = re.search(r'ROOM_VARIANT_SET\((\d+), (\d+)', line)
        if m:
            vset[int(m.group(1))].add(int(m.group(2)))
        m = re.search(r'COLLISION_GROUP_(ON|OFF)\((\d+)\)', line)
        if m and room is not None:
            grp[room].add(int(m.group(2)))
    return vset, grp, disc


def cams_nav(cn, sc):
    """Per room: cameras and waypoints per variant, from the .rdt sections."""
    cams, nav = defaultdict(list), defaultdict(list)
    for name, r in (cn['scenarios'].get(sc) or {}).items():
        no, var = r['room'], r['variant']
        for i, c in enumerate(r.get('cameras') or []):
            z = c.get('zone') or {}
            ok = lambda p: p is not None and len(p) == 3 and all(isinstance(x, (int, float)) and x == x for x in p)
            # v2.0 (guide v15.29, 11/30): the eye is rail point 2 and the look-at rail point 4 at the rail's start (the
            # camera code, _docs/game-cameras.md). Until v1.9 the type-8 curve middle points (+0x104 / +0x110) stood in
            # for them, with their unset axes read as "free"
            rl = c.get('rails')
            eye, tgt = (rl[2], rl[4]) if rl else (c.get('eye'), c.get('target'))
            rec = dict(n=i, var=var, type=c.get('type'), ang=c.get('angles'),
                       xz=[q(p) for p in z.get('xz', [])], y=q(z.get('y', [0, 0])))
            if c.get('fog') is not None:
                fq = lambda p: [None if x is None else round(x / Q, 1) for x in p] if p and len(p) == 3 else None
                rec['fog'], rec['fe'], rec['ft'] = c['fog'], fq(eye), fq(tgt)
            if ok(eye) and ok(tgt) and z.get('xz'):
                cx = sum(p[0] for p in z['xz']) / len(z['xz'])
                cz = sum(p[1] for p in z['xz']) / len(z['xz'])
                if ((eye[0] - cx) ** 2 + (eye[2] - cz) ** 2) ** .5 < 4000:
                    rec['eye'], rec['tgt'] = q(eye), q(tgt)
            if rl:
                # v2.0: the game camera, for the guide's Game camera mode. t type, p priority, ax rail axes, fov and roll
                # at the rail's start and end, b the zone's 8 corners, r the 8 rail points, c the type-8 curve middles
                # (pack units, 5 cm), ch [segment, previous, next] of a type-8 chain
                fz = lambda p: [round(x / Q, 1) for x in p]
                cv = c.get('curve') or [None, None]
                rec['gc'] = dict(t=c['type'], p=c['prio'] & 0xFF, ax=c['axes'], fov=c['angles'], roll=c['roll'],
                                 b=[fz(p) for p in c['box']], r=[fz(p) for p in rl],
                                 c=[fz(p) if p and None not in p else None for p in cv] if c['type'] == 8 else None,
                                 ch=c['chain'] if c['type'] == 8 else None)
                # v2.1 (guide v15.59): hm the set-0 meshes this camera does not draw (cam_masks), on / fo the room
                # scripts' switches for it (cam_ops; evRun format: on starts on, fo starts not forced)
                b = bytes.fromhex(c.get('mask') or '')
                hm = [k for k in range(len(b) * 8) if not (b[k >> 3] >> (k & 7)) & 1]
                if hm:
                    rec['gc']['hm'] = hm
                cops, force = cam_ops(sc, no, var)
                if cops.get(str(i)):
                    rec['gc']['on'] = cops[str(i)]
                fo = [[cd, 1 if n_ == i else 0] for cd, n_ in force if n_ in (i, -1)]
                if any(v for _, v in fo):
                    rec['gc']['fo'] = fo
            cams[no].append(rec)
        if r.get('navigation') and not any(n['var'] == var for n in nav[no]):
            nav[no].append(dict(var=var, p=[q(w['pos']) for w in r['navigation']],
                                l=[w.get('links') or [] for w in r['navigation']]))
    return cams, nav


def level(sc, sp, geo, cn, dg, placements):
    d = load(COL / f'{sc}.json')
    vset, grp, disc = scripts(sc)
    cams, nav = cams_nav(cn, sc)
    doors_at = (dg['scenarios'].get(sc) or {}).get('rooms', {})
    rooms = []
    for r in d['rooms']:
        vs = []
        for v in r['variants']:
            fb, fd, fg, ff = split(v.get('floor', {}).get('tris', []))
            wb, wd, wg, wf = split(v.get('wall', {}).get('tris', []))
            # floors have no shell/furniture split, and kind 1 on a floor is not a door (collision-flags.md: 6,158
            # such floor triangles, mostly nowhere near a door), so a floor's "door" triangles stay floor
            fb = fb + ff + [t for k in fd for t in fd[k]]
            g = {}
            for k in sorted(set(fg) | set(wg)):
                g[k] = q(wire_edges(fg.get(k, []) + wg.get(k, [])))
            dd = {k: q(wire_edges(wd[k])) for k in sorted(wd)}
            # the plan look: floor outline, shell and furniture as short walls, doors and groups as their cut lines
            fys = floor_index(v.get('floor', {}).get('tris', []))
            sb, st = rim(wb, fys)
            fb2, ft = rim(wf, fys)
            dc = rim([t for k in wd for t in wd[k]], fys)[1]
            gc = rim([t for k in wg for t in wg[k]], fys)[1]
            # v1.11 (guide v15.47, 12/03): each script group's cut lines apart, with the ops that switch the group on
            # (0xF0) and off (0xF1), so the guide leaves out a group the room's events have switched off (EotR rooftop:
            # group 1 off once flag 42 is set). gc stays, whole, for older guides.
            gcg = {k: q(rim(wg[k], fys)[1]) for k in sorted(wg)}
            rsr = ((room_states().get(sc) or {}).get('rooms') or {})
            cg = ((rsr.get(f"{r['no']:02d}{int(v['var']):02d}") or rsr.get(f"{r['no']:02d}00") or {}).get('coll') or {})
            cg = {k: o for k, o in cg.items() if int(k) in set(fg) | set(wg)}
            vs.append(dict(var=int(v['var']), f=q(wire_edges(fb)), w=q(wire_edges(wb)), fu=q(wire_edges(wf)), d=dd, g=g,
                           ol=q(outline(fb + [t for k in fg for t in fg[k]])), sb=q(sb), st=q(st), fb=q(fb2), ft=q(ft),
                           dc=q(dc), gc=q(gc), m=model_of(sc, r['no'], int(v['var'])),
                           **({'gcg': {str(k): x for k, x in gcg.items() if x}, 'cg': cg} if cg else {}),
                           **({'fog': fg_} if (fg_ := fog_of(sc, r['no'], int(v['var']))) else {}),
                           **({'lig': lg_} if (lg_ := lig_of(sc, r['no'], int(v['var']))) else {})))
        ys = [t[i] for t in r['variants'][0].get('floor', {}).get('tris', []) for i in (2, 5, 8)]
        gt = q([c for v in r['variants'] for t in v.get('floor', {}).get('tris', []) for c in t[1:]])
        df = next((x['floor'] for x in geo.get(sc, {}).get('rooms', []) if x['no'] == r['no']), None)
        doors = [[x.get('door'), x.get('kind'), x.get('to_room'), *q([x.get('x', 0), x.get('y', 0), x.get('z', 0)])]
                 for x in doors_at.get(str(r['no']), [])]
        rooms.append(dict(no=r['no'], name=r['name'] or f'Room {r["no"]}', fy=[min(ys), max(ys)] if ys else None,
                          df=round(df / Q) if df is not None else None, v=vs, g=gt, doors=doors,
                          cams=cams.get(r['no'], []), nav=nav.get(r['no'], []),
                          vset=sorted(vset.get(r['no'], [])), grp=sorted(grp.get(r['no'], [])),
                          # v1.10: the level script's ROOM_VARIANT_SET rules for this room, [[conds, variant]]
                          **({'vr': vr} if (vr := ((room_states().get(sc) or {}).get('variants') or {}).get(str(r['no']))) else {})))
    pts = [[*q([p['x'], p['y'], p['z']]), p['room_no'], p.get('pt')]   # pt: the spawn-point index the bridge's item ledger uses (home)
           for p in sp.get(sc, {}).get('points', []) if p and p.get('room_no') is not None]
    pl = placements['scenarios'].get(f'r{sc}', {})
    types = sorted({e['type'] for mode in (pl.get('modes') or {}).values() for s in mode
                    for e in s.get('enemies', []) if not e.get('prop')})
    return dict(sc=sc, code=GUIDE.get(sc, 'VS'), name=d['level'] or sc, story=sc in STORY,
                disc=disc or '2', rooms=rooms, pts=pts, types=types)


# ── items (11/22): the game's own item models (extract_item_models.py, _docs/item-models.md)

def item_pack(sc, im, tex_dir, disc='2'):
    """One level's item models: meshes (with their textures as data URIs), per item id its mesh and lift,
    per spawn point its pose [yaw, tilt] (s16, 65536 = 360 degrees). DISC; the rotation signs INFERRED."""
    import base64
    S = (im.get('scenarios') or {}).get(sc)
    if not S:
        return None
    uri = {}
    def tex(name):
        if not name:
            return None
        if name not in uri:
            f = tex_dir / name
            uri[name] = 'data:image/png;base64,' + base64.b64encode(f.read_bytes()).decode() if f.is_file() else None
        return uri[name]
    items, meshes = {}, {}
    for iid, it in S['items'].items():
        mk = it.get('mesh')
        if not mk or mk not in im['meshes']:
            continue
        items[iid] = [mk, it.get('lift') or 0, it.get('name')]
        if mk not in meshes:
            m = im['meshes'][mk]
            meshes[mk] = dict(v=m['v'], f=m['f'], c=m['c'], uv=rnd(m.get('uv') or []), m=m.get('m') or [],
                              mat=[[tex(x[0]), x[1]] for x in (m.get('mat') or [])])
            if m.get('j'):   # 12/01: per-vertex joint and each joint's bind offset (cm), for the guns' moving parts
                meshes[mk].update(j=m['j'], b=m.get('nodes') or [])
    pose = [[p[0], p[1]] if p else None for p in S.get('points') or []]
    out = dict(items=items, meshes=meshes, pose=pose)
    # 12/01 (guide v15.30): the guns' moving parts, DISC (extract_weapon_parts.py): wp = item id -> wp##.wmd number,
    # wmd = number -> slots (the tracks), wmdEv = upper motion id -> [frame, action, condition]
    wpp = XD / 'combat' / 'weapon-parts.json'
    D = (load(wpp)['discs'].get(str(disc)) if wpp.is_file() else None) or {}
    use = {iid: D['items'][iid] for iid in items if iid in D.get('items', {})}
    if use:
        out.update(wp=use, wmd={str(w): D['files'][str(w)] for w in sorted(set(use.values()))}, wmdEv=D['events'])
    return out


def fx_pack(sc):
    """One scenario's weapon effects (11/30, game-effects): extracted_data/effects/<sc>.json as WMP.fx[sc], its texture
    pages copied once each to pack/fx/t/ (shared across scenarios, named by content). DISC; extract_effects.py."""
    import shutil
    src = XD / 'effects' / f'{sc}.json'
    if not src.is_file():
        return None
    d = load(src)
    t = PACK / 'fx' / 't'
    t.mkdir(parents=True, exist_ok=True)
    for name in d['pages']:
        if name and not (t / name).is_file():
            shutil.copyfile(XD / 'effects' / 'tex' / name, t / name)
    d['pages'] = [f'fx/t/{x}' if x else None for x in d['pages']]
    d.pop('_what', None)
    return d


# ── figures: the lab's default model and the first version of each motion id

def rnd(x):
    """Floats to 4 decimals (radians and cm: far below what shows), to keep the pack small."""
    # 12/10: one pass per list, recursing only into lists (67 M calls -> a few k; output identical)
    t = type(x)
    if t is float:
        return round(x, 4)
    if t is list:
        return [round(y, 4) if type(y) is float else rnd(y) if type(y) is list else y for y in x]
    if isinstance(x, float):
        return round(x, 4)
    if isinstance(x, list):
        return [rnd(y) for y in x]
    return x


def seen_ids():
    """Survivor motion ids seen in recorded play (any survivor, check_motion_seen.py; REPORTED, File 2)."""
    p = XD / 'motions' / 'seen-in-play.json'
    out = set()
    if p.is_file():
        for k, v in load(p)['types'].items():
            if ':pc:' in k:
                out |= {int(i) for i in v['ids']}
    return out


def model_data(mk):
    """One Motion Lab model as the pack carries it, or None."""
    mp = LAB / 'm' / f'{mk}.js'
    if not mp.is_file():
        return None
    raw = lab(mp)
    # v1.6 (11/21 night): uv, tx and the textures (data URIs, as the lab has them) for the guide's textured look
    return dict(height=raw.get('height'), bones=raw['bones'], tex=raw.get('tex') or [],
                meshes=[{k: (rnd(v) if k == 'uv' else v) for k, v in s.items() if k in ('v', 'f', 'w4', 'c', 'shift', 'local', 'uv', 'tx')}
                        for s in raw['meshes']])


def variant_of(mk):
    """e33_01 / e33_01.f1 -> 1: the NBD's variant number, the disc placement's appearance variant (+0x03).
    12/10 (guide v15.62): p05_02 -> 2 too, a survivor's costume (player record +0xBD0 / +0xBBC, DISC; fidelity-gaps.md #1)."""
    m = re.match(r'^[ep]\d\d_(\d\d)', mk)
    return int(m.group(1)) if m else None


def variants(f, disc, base):
    """{variant: model} for a creature's other models with the base model's skeleton (11/29: the Stalker is
    E33_00 and every lioness E33_01; the roster's +0x03 names which one a placement uses)."""
    dd = f['discs'].get(disc) or {}
    out = {}
    nb = len(base['bones'])
    for m in (dd.get('models') or [])[1:]:
        va = variant_of(m['key'])
        if va is None or va in out:
            continue
        md = model_data(m['key'])
        if md and len(md['bones']) == nb:
            out[va] = md
    return out


def nyx_glow(disc, data):
    """Nyx's core glow (guide v15.69, fidelity-gaps.md #10; DISC, 12/10 trace): while the core lives, 0x70F5E0 rewrites
    the ambient colour of material 4 of E44_00 (record model+0x10; 60 faces of mesh 3, the heart's inside on node 50) as
    grey 0.05 + 0.25 x opening + max(0.2 sin(phase), -0.05), the phase stepping 2 pi / 60 a frame. -> {m: mesh, f: [face
    numbers in the figure's own face order]}, or None when the model's faces do not line up."""
    import extract_models as em
    import disc as _disc
    try:
        f = _disc._netbio(int(disc))
    except Exception:
        return None
    top = {n: (o, s) for n, o, s in _disc.parse_afs(f, 0)}
    ents = {n.upper(): (o, s) for n, o, s in _disc.parse_afs(f, top['romdata.afs'][0])}
    if 'E44_00.NBD' not in ents:
        return None
    o, s = ents['E44_00.NBD']
    f.seek(o)
    m = em.parse(f.read(s))
    for mi, me in enumerate(m['meshes']):
        mids = me.get('mid') or []
        fs = [i for i, x in enumerate(mids) if x == 4]
        if fs and mi < len(data['meshes']) and len(data['meshes'][mi]['f']) == len(me['f']):
            return {'m': mi, 'f': fs}
    return None


def figure(f, disc, seen):
    """(core, more): core = default model + the motions play runs most; more = every other id (survivors only).
    A survivor's core is its own plNN_pc_000 and any id seen in recorded play (any survivor); the page
    loads `more` the first time a feed asks for an id the core lacks."""
    dd = f['discs'].get(disc)
    # 11/29: a creature with a model and no motion file still gets a figure, drawn in its bind pose: the End of the
    # Road claymore (type 54, E54_00.NBD; the enemy model table gives it no motion set) was left out of the pack
    if not dd or not dd['models'] or (not dd['motions'] and f['kind'] != 'creature'):
        return None, None
    mk = dd['models'][0]['key']
    model = model_data(mk)
    if model is None:
        return None, None
    groups = {}
    sets = {'core': dict(mot=[], blocks=[], bix={}), 'more': dict(mot=[], blocks=[], bix={})}
    core_files = {f'pl{f["key"][1:]}_pc_000.bin'}
    held = {}
    for m in dd['motions']:
        ver = m[1][0]
        hk = None
        if f['kind'] == 'survivor' and m[0] < 100:
            # ids 1-99 are the "Held by" motions, one table per grabber: epNN_tbl.bin holds them for creature
            # type NN (the e## figures). 11/24 test run: Alyssa's crow hold 51 runs 186 frames and wraps at 184
            # to loop start 88, as ep05 (Crow) has it; zombie 53/54/56/59 and dog 52/58 fit ep01 / ep02 the same way.
            hm = re.match(r'ep(\d+)_tbl\.bin$', ver[1])
            if not hm:
                continue
            hk = int(hm.group(1))
        S = sets['core' if f['kind'] != 'survivor' or ((ver[1] in core_files or m[0] in seen) and hk is None) else 'more']
        parts = []
        for part, g, bi in ver[4]:
            if g not in groups:
                gp = LAB / 'a' / f'{g}.js'
                groups[g] = lab(gp)['blocks'] if gp.is_file() else None
            if not groups[g] or bi >= len(groups[g]):
                continue
            k = (g, bi)
            if k not in S['bix']:
                S['bix'][k] = len(S['blocks'])
                S['blocks'].append(rnd(groups[g][bi]))
            parts.append([part, S['bix'][k]])
        if parts:
            if hk is not None:
                held.setdefault(str(hk), []).append([m[0], ver[2], ver[3], parts])
            else:
                S['mot'].append([m[0], ver[2], ver[3], parts])
    core = dict(key=f['key'], name=f['name'], kind=f['kind'], model=mk, data=model,
                mot=sets['core']['mot'], blocks=sets['core']['blocks'], more=bool(sets['more']['mot'] or held))
    more = dict(mot=sets['more']['mot'], blocks=sets['more']['blocks'], held=held) if sets['more']['mot'] or held else None
    return core, more


# ── NPCs (12/02): the scenario NPCs the bridge reads from their own pool (`n` rows, _docs/npc-entities.md)
#
# An NPC is drawn from three pieces, composed by the page (guide_3d.js, npcFig):
#   fig/nNN.<disc>.js   its model, N<id>.NBD (extract_models.py --npc -> extracted_data/models/extra/nNN[.f1].json;
#                       the 36-bone survivor skeleton), model only. Id = the NPC id (entity +0xBC8, master table).
#   fig/npc.<disc>.js   the generic motions every NPC shares: pc_777.bin (ids 100+), and the grabbed motions ids 1-99
#                       per grabber type from epNN_tbl.bin, as the survivors have them (held).
#   fig/rnSS.<disc>.js  scenario SS's own NPC motions, rnSS_tbl.bin (ids 1600+), DISC: the loader 0x1D8A50 loads it
#                       to 0x4A9C30, the NPC record's +0x51C bank.
# Why pc_777 (RECORDING + DISC lengths, 12/02): the raw NPC pool in five recordings (11/28-29, 12/02) gives each motion
# block's length; for the men every low id matches pc_777.bin (10 of 10 on File 2: 100 = 126 frames, 101 = 142, 373 = 120
# ...), and no survivor's own set does (George 100 = 100, Alyssa 100 = 200). Every 16xx id recorded is in its level's
# rn table. Women (one recorded, End of the Road's 55): 7 of 12 match pc_777; her 100/101/107/137/140 differ and no File 2
# motion file has those lengths (INFERRED: the female bank +0x518 takes them from a file not found yet), so a woman's
# idle and walk are pc_777's, close but not hers.
NPX = XD / 'models' / 'extra'
NPC_MAP = {'2': 'pc_777.bin', '1': 'pc_777.bin'}
# 12/02 (user: the rooftop officer stutters reloading): pc_777 carries no armed motions (reload 837/838, the aim and
# reload uppers 400-403 ...), so an armed NPC fell to the speed guess. Ids pc_777 lacks come from the overlay sets
# (pc_001 ... pc_999): 837/838/839 and 400-403 are one identical block in all ~100 of them, and the officer's
# recorded lengths match (837 = 36, 838 = 64, 401 = 20, 403 = 36). pc_014 (File 2) / pc_001 (File 1) stand for them.
NPC_FILL = {'2': 'pc_014.bin', '1': 'pc_001.bin'}


def blk(b):
    """An extracted_data/motions/all block as the pack stores one: [nodes, float, frames, tracks]."""
    return rnd([b['nodes'], 1 if b['float'] else 0, b['frames'], b['tracks']])


def mot_rows(g, fk, keep, blocks, bix):
    """Motions of one motion file -> pack rows [id, frames, loop, [[part, block], ...]] (ids filtered by keep)."""
    f = g['files'][fk]
    st = f['stride']
    per = {}
    for cat, slot, bi in f['slots']:
        per.setdefault(100 * cat + slot // st, {})[slot % st] = bi
    out = []
    for mid in sorted(per):
        if not keep(mid):
            continue
        parts = []
        for p, bi in sorted(per[mid].items()):
            if bi not in bix:
                bix[bi] = len(blocks)
                blocks.append(blk(g['blocks'][bi]))
            parts.append([p, bix[bi]])
        bs = [g['blocks'][bi] for bi in per[mid].values()]
        frames = max(b['frames'] for b in bs)
        loop = frames > 0 and all(t[2][0] == t[2][-4] for b in bs for t in b['tracks'])
        out.append([mid, frames, 1 if loop else 0, parts])
    return out


def npc_model(nid, disc):
    """An NPC's model as the pack carries it (model_data's shape), or None."""
    # extract_models' index names, per file, the discs it is on (nNN when both discs hold the same bytes, nNN.f1 for a
    # File 1 copy that differs)
    ix = npc_model.ix = getattr(npc_model, 'ix', None) or load(NPX / 'index.json')
    key = next((k for k in (f'n{nid:02d}', f'n{nid:02d}.f1') if k in ix and disc in ix[k]['discs']), None)
    p = NPX / f'{key}.json' if key else None
    if not p or not p.is_file():
        return None
    import base64
    d = load(p)
    tex = [('data:image/png;base64,' + base64.b64encode((NPX / 'tex' / t).read_bytes()).decode()) if t else None
           for t in d.get('tex', [])]
    return dict(height=d.get('height'), bones=d['bones'], tex=tex,
                meshes=[{k: (rnd(v) if k == 'uv' else v) for k, v in s.items() if k in ('v', 'f', 'w4', 'c', 'shift', 'local', 'uv', 'tx')}
                        for s in d['meshes']])


def npc_pack():
    """Write the NPC pieces; return the index entry {models, scale, female, motions, rn}."""
    ent = load(XD / 'npc-entities.json')['files']
    MA = XD / 'motions' / 'all'
    pc, out = load(MA / 'pc.json'), dict(models={}, scale={}, female={}, motions={}, rn={})
    eps = {int(p.stem[2:]): load(p) for p in MA.glob('ep[0-9][0-9].json')}
    for disc in ('1', '2'):
        if f'{disc}:{NPC_MAP[disc]}' not in pc['files']:   # pack3d.py: the player has only the other disc
            continue
        master = ent[disc]['master']
        # the shared generic motions + the grabbed tables
        blocks, bix = [], {}
        mot = mot_rows(pc, f'{disc}:{NPC_MAP[disc]}', lambda i: i >= 100, blocks, bix)
        have = {m[0] for m in mot}
        mot += mot_rows(pc, f'{disc}:{NPC_FILL[disc]}', lambda i: i >= 100 and i not in have, blocks, bix)
        held = {}
        for t, g in sorted(eps.items()):
            fk = f'{disc}:ep{t:02d}_tbl.bin'
            if fk not in g['files']:
                continue
            ebix = {}
            rows = mot_rows(g, fk, lambda i: 0 < i < 100, blocks, ebix)   # separate block numbering per source file
            if rows:
                held[str(t)] = rows
        out['motions'][disc] = put(PACK / 'fig' / f'npc.{disc}.js', 'fig', f'npc.{disc}',
                                   dict(key='npc', kind='survivor', mot=mot, blocks=blocks, held=held, source=NPC_MAP[disc]))
        # the scenarios' own NPC tables
        for p in sorted(MA.glob('rn[0-9][0-9].json')):
            g = load(p)
            fk = f'{disc}:{p.stem}_tbl.bin'
            if fk not in g['files'] or not g['files'][fk]['slots']:
                continue
            b2 = []
            rows = mot_rows(g, fk, lambda i: i > 0, b2, {})
            sc = f'{int(p.stem[2:]):03d}'
            out['rn'].setdefault(disc, {})[sc] = put(PACK / 'fig' / f'{p.stem}.{disc}.js', 'fig', f'{p.stem}.{disc}',
                                                    dict(key=p.stem, mot=rows, blocks=b2))
        # every NPC model on this disc, model only
        for nid, row in enumerate(master):
            md = npc_model(nid, disc)
            if not md:
                continue
            out['models'].setdefault(disc, {})[str(nid)] = put(PACK / 'fig' / f'n{nid:02d}.{disc}.js', 'fig', f'n{nid:02d}.{disc}',
                                                              dict(key=f'n{nid:02d}', kind='npc', data=md, mot=[], blocks=[], more=False))
            out['scale'].setdefault(disc, {})[str(nid)] = row['scale']
            out['female'].setdefault(disc, {})[str(nid)] = row['female']
    print(f"  NPCs: {sum(len(v) for v in out['models'].values())} models, generic {out['motions']}, "
          f"rn tables {sorted((d, s) for d, v in out['rn'].items() for s in v)}")
    return out


def npc_only():
    """--npc-only: write the NPC pieces and add them to the existing pack index, nothing else rebuilt."""
    p = PACK / 'index.js'
    t = p.read_text(encoding='utf-8')
    index = json.loads(t[t.index(']=') + 2:].rstrip().rstrip(';'))
    index['npc'] = npc_pack()
    index['built'] = int(time.time())
    put(p, 'index', 'v1', index)
    print(f'updated {p.relative_to(ROOT)} (built {index["built"]})')


def main():
    if '--npc-only' in sys.argv:
        return npc_only()
    if not (LAB / 'index.js').is_file():
        sys.exit('Motion Lab data missing: run py _scripts/build_motion_lab.py first')
    idx = lab(LAB / 'index.js')
    sp = load(XD / 'spawn-positions.json')
    geo = load(COL / 'room-geometry.json')['scenarios']
    cn = load(XD / 'room-cameras-nav.json')
    dg = load(XD / 'door-graph.json')
    placements = load(XD / 'combat' / 'enemy-placements.json')
    tn = load(XD / 'combat' / 'enemy-type-names.json')['types']
    names = {int(k): v['name'] for k, v in tn.items() if v.get('name')}
    imp = XD / 'item-models.json'
    im = load(imp) if imp.is_file() else None   # extract_item_models.py

    files = sorted(COL.glob('[0-9][0-9][0-9].json'),
                   key=lambda p: (p.stem not in STORY, STORY.index(p.stem) if p.stem in STORY else p.stem))
    levels = []
    for fp in files:
        L = level(fp.stem, sp, geo, cn, dg, placements)
        n = put(PACK / 'lv' / f'{L["sc"]}.js', 'lv', L['sc'], L)
        IT = item_pack(L['sc'], im, XD / 'models' / 'items' / 'tex', L['disc']) if im else None
        it_n = put(PACK / 'it' / f'{L["sc"]}.js', 'it', L['sc'], IT) if IT else 0
        FXD = fx_pack(L['sc'])
        fx_n = put(PACK / 'fx' / f'{L["sc"]}.js', 'fx', L['sc'], FXD) if FXD else 0
        levels.append(dict(sc=L['sc'], code=L['code'], name=L['name'], story=L['story'], disc=L['disc'],
                           file=f'lv/{L["sc"]}.js', bytes=n, types=L['types'], items=f'it/{L["sc"]}.js' if it_n else None, item_bytes=it_n,
                           fx=f'fx/{L["sc"]}.js' if fx_n else None, fx_bytes=fx_n))
        print(f'  level {L["sc"]} {L["name"]:<24} {n / 1e6:5.2f} MB, items {it_n / 1e6:5.2f} MB')

    figs, by_name, by_type, seen = {}, {}, {}, seen_ids()
    # 11/29: the game's own enemy model table (extract_enemy_model_table.py, DISC): per type and appearance variant,
    # which model it draws and at what scale (Gigabyte is E18_00 at 3.0, the hyena 1.2, a zombie 1.03)
    emt = XD / 'models' / 'enemy-model-table.json'
    emt = load(emt)['discs'] if emt.is_file() else {}
    for f in idx['figures']:
        if f['kind'] not in ('survivor', 'creature'):
            continue   # NPCs: no feed names them yet (follow-up)
        for disc in ('1', '2'):
            F, X = figure(f, disc, seen)
            if not F:
                continue
            if f['key'] == 'e44':   # v2.7 (guide v15.69): Nyx's core glow faces
                gw = nyx_glow(disc, F['data'])
                if gw:
                    F['glow'] = gw
            n = put(PACK / 'fig' / f'{f["key"]}.{disc}.js', 'fig', f'{f["key"]}.{disc}', F)
            e = figs.setdefault(f['key'], dict(name=f['name'], kind=f['kind'], bytes={}, mot={}, more={}))
            e['bytes'][disc] = n
            if f['kind'] == 'creature':
                # 11/29: the other appearance variants, model only; the page draws them on this figure's motions
                e.setdefault('base', {})[disc] = variant_of(F['model'])
                rows = ((emt.get(disc) or {}).get('types') or {}).get(str(int(f['key'][1:]))) or []
                vm = {str(r['variant']): int(r['model'][4:6]) for r in rows
                      if r['model'] and re.match(r'^E\d\d_\d\d$', r['model']) and r['model'][1:3] == f['key'][1:3]}
                sc = {str(r['variant']): round(r['scale'], 3) for r in rows if abs(r['scale'] - 1) > 1e-3}
                if vm:
                    e.setdefault('vmap', {})[disc] = vm
                if sc:
                    e.setdefault('scale', {})[disc] = sc
                for va, md in sorted(variants(f, disc, F['data']).items()):
                    vb = put(PACK / 'fig' / f'{f["key"]}.{disc}.v{va:02d}.js', 'fig', f'{f["key"]}.{disc}.v{va:02d}',
                             dict(key=f['key'], kind=f['kind'], data=md, mot=[], blocks=[], more=False))
                    e.setdefault('vars', {}).setdefault(disc, {})[str(va)] = vb
            if f['kind'] == 'survivor':
                # 12/10 (guide v15.62): each other costume, model only, drawn on the survivor's own motions (the page
                # picks it from the bridge's player "costume"); the same files and loader as a creature's variants
                for va, md in sorted(variants(f, disc, F['data']).items()):
                    vb = put(PACK / 'fig' / f'{f["key"]}.{disc}.v{va:02d}.js', 'fig', f'{f["key"]}.{disc}.v{va:02d}',
                             dict(key=f['key'], kind=f['kind'], data=md, mot=[], blocks=[], more=False))
                    e.setdefault('vars', {}).setdefault(disc, {})[str(va)] = vb
            e['mot'][disc] = len(F['mot'])
            if X:
                e['more'][disc] = put(PACK / 'fig' / f'{f["key"]}.{disc}.more.js', 'fig', f'{f["key"]}.{disc}.more', X)
                e['mot'][disc] += len(X['mot'])
        if f['key'] in figs:
            if f['kind'] == 'survivor':
                by_name[SURVIVORS[int(f['key'][1:])].lower()] = f['key']
            else:
                by_type[int(f['key'][1:])] = f['key']
    for k, e in figs.items():
        print(f'  figure {k:<4} {str(e["name"]):<18} ' + '  '.join(f'F{d} {b / 1e6:5.2f} MB' + (f' (+{e["more"][d] / 1e6:.1f} more)' if d in e['more'] else '') for d, b in sorted(e['bytes'].items())))

    demo = HERE / 'demo.replay.json'
    demo_n = put(PACK / 'demo.js', 'demo', 'v1', load(demo)) if demo.is_file() else 0
    for L in levels:   # what loading the level with its placed creatures costs
        L['fig_bytes'] = sum(figs[by_type[t]]['bytes'].get(L['disc'], 0) for t in L['types'] if t in by_type)
    # v2.4 (guide v15.65, fidelity-gaps.md #11): the shadow proxies (extract_shadow_proxies.py, DISC), per disc and file
    shp = XD / 'models' / 'shadow-proxies.json'
    index = dict(v=1, ver=VER, q=Q, built=int(time.time()), levels=levels, figs=figs,
                 **({'shadow': load(shp)} if shp.is_file() else {}),
                 byName=by_name, byType=by_type, types=names, demo='demo.js' if demo_n else None, npc=npc_pack())
    put(PACK / 'index.js', 'index', 'v1', index)
    if '--pack-only' not in sys.argv:   # --pack-only: the bridge's 3D pack (pack3d.py) has no page, only the pack
        page = TEMPLATE.read_text(encoding='utf-8').replace('__VER__', VER).replace('__BUILD__', str(index['built']))
        OUT.write_text(page, encoding='utf-8', newline='\n')
    (PACK / 'README.txt').write_text('Generated by _scripts/build_wire_map.py. Do not edit; rerun the builder.\n'
                                     'Format: _reference/collision/collision.md, "Pack format".\n', encoding='utf-8')
    report = dict(ver=VER, levels=[{k: L[k] for k in ('sc', 'name', 'disc', 'bytes', 'item_bytes', 'fx_bytes', 'fig_bytes', 'types')} for L in levels],
                  figures={k: {'bytes': e['bytes'], 'more_bytes': e['more'], 'motions': e['mot']} for k, e in figs.items()}, demo_bytes=demo_n,
                  page_bytes=OUT.stat().st_size if OUT.is_file() else 0)
    (HERE / 'wire-map-sizes.json').write_text(json.dumps(report, indent=1), encoding='utf-8', newline='\n')
    if '--room-models' in sys.argv:   # the rooms look's models: slow, and only rooms not yet in the pack
        want = sys.argv[sys.argv.index('--sc') + 1].split(',') if '--sc' in sys.argv else [L['sc'] for L in levels]
        room_models(want)
    tot = sum(p.stat().st_size for p in PACK.rglob('*') if p.is_file())
    print(f'wrote {OUT.name if OUT.is_file() else "no page"} and pack/ ({tot / 1e6:.1f} MB, '
          f'{sum(1 for p in PACK.rglob("*") if p.is_file())} files)')


if __name__ == '__main__':
    main()
