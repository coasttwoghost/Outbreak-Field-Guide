#!/usr/bin/env python3
"""Decode every room's collision geometry (the HITS files) for all 17 scenarios.

FOUND 2026-11-18. Each scenario's r0xx.afs (read off the ISO via disc.py) holds two files per room and room variant:

    g<sc><room><var>.bin   floor triangles  (the "ground")
    w<sc><room><var>.bin   wall triangles

e.g. g0010300.bin = scenario 001, room 03, variant 00. Room numbers are the
ones in room-names.json and rdt_rooms.json. Variants (00, 01, 02 ...) are
alternative states of the same room; what switches them is NOT decoded.

Both files share one layout, little-endian:

    +0x00  'HITS'
    +0x04  u32  file size
    +0x08  u32  grid cell width   (300 everywhere)
    +0x0C  u32  grid cell depth   (300 everywhere)
    +0x10  u32  nx  grid cells across
    +0x14  u32  nz  grid cells deep
    +0x18  i32  grid origin x
    +0x1C  i32  grid origin z
    +0x20  u32  32 (header length)
    +0x24  u32  triangle block offset, relative to +0x08
    +0x28  u32 * nx*nz  per-cell offsets (relative to +0x08) to a list of
                        triangle byte offsets, each list ending in -1. A spatial
                        index only: everything in it is derivable from the
                        triangles, so it is not written out.
    triangles, 56 bytes each:
        +0x00  u32      flags: bits 0-7 kind (1 = door), 16-23 who it stops, 24-27 the door
                        number, 28-31 a script-switched group (_docs/collision-flags.md, 11/21)
        +0x04  f32 * 9  three vertices, x y z (PS2 axes, y = height)
        +0x28  f32 * 3  plane normal
        +0x34  f32      plane distance

Units are the game's world units, the same as spawn-positions.json and the live
bridge positions (1 unit = 1 cm, 0.0328084 ft). Rooms in one scenario share one
world frame, so every room drops into place with no fitting.

EVIDENCE (disc-confirmed): 2,598 of 2,604 item spawn points in
spawn-positions.json lie on a floor triangle of their own room's g-file, at the
triangle's height (median gap 1 unit). The 6 that do not are listed by --check.

Output: extracted_data/collision/<sc>.json, one per scenario:
    rooms[].variants[].floor / .wall = {grid, tris, edges}
        tris  = [flags, x1,y1,z1, x2,y2,z2, x3,y3,z3]   (coords rounded to 1 unit)
        edges = [x1,y1,z1, x2,y2,z2]  the wireframe: each triangle edge used by
                only one triangle, or shared by two that are not coplanar.
                Diagonals inside a flat quad drop out, which is what makes a
                readable wire drawing.

Plus extracted_data/collision/room-geometry.json, the small per-room summary the
docs read (floor elevation, split levels, climb, plan area, extent): summarize().

    py _scripts/extract_collision.py            # write all scenarios
    py _scripts/extract_collision.py --check    # rerun the spawn-point anchor
"""
import os
import collections, glob, json, math, re, struct, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
import disc  # noqa: E402  scenario archives, read off the ISO

ROOT = Path(os.environ.get('OB_ROOT') or Path(__file__).resolve().parent.parent)   # OB_ROOT: the bridge's 3D-pack workspace (pack3d.py)
OUT = ROOT / 'extracted_data' / 'collision'
NAME = re.compile(r'^([gw])(\d{3})(\d{2})(\d{2})\.bin$', re.I)


def read_hits(path):
    d = path.read_bytes()
    if d[:4] != b'HITS':
        raise ValueError(f'{path.name}: no HITS magic')
    size, cw, cd, nx, nz, ox, oz, hdr, tri_off = struct.unpack_from('<IIIIIiiII', d, 4)
    if size != len(d):
        raise ValueError(f'{path.name}: size field {size} != file {len(d)}')
    base = tri_off + 8
    if (len(d) - base) % 56:
        raise ValueError(f'{path.name}: triangle block not a multiple of 56')
    tris = []
    for i in range((len(d) - base) // 56):
        r = struct.unpack_from('<I13f', d, base + i * 56)
        tris.append((r[0], r[1:10], r[10:13]))
    grid = dict(cell=[cw, cd], n=[nx, nz], origin=[ox, oz])
    return grid, tris


def wire_edges(tris):
    """Edges used once, or shared by two triangles with different normals."""
    seen = collections.defaultdict(list)
    for _, v, n in tris:
        pts = [tuple(round(c) for c in v[i:i + 3]) for i in (0, 3, 6)]
        for a, b in ((0, 1), (1, 2), (2, 0)):
            p, q = pts[a], pts[b]
            if p == q:
                continue
            seen[(min(p, q), max(p, q))].append(n)
    out = []
    for (p, q), ns in seen.items():
        if len(ns) == 2 and sum(x * y for x, y in zip(*ns)) > 0.999:
            continue
        out.append([*p, *q])
    return out


def room_names(sc):
    f = ROOT / 'extracted_data' / 'room-names.json'
    d = json.loads(f.read_text(encoding='utf-8')).get(sc, {})
    return d.get('level'), {r['no']: r.get('en') or r.get('jp') for r in d.get('rooms', [])}


def build(sc):
    level, names = room_names(sc)
    rooms = collections.defaultdict(dict)
    flags = {'floor': collections.Counter(), 'wall': collections.Counter()}
    for p in disc.members(sc):
        m = NAME.match(p.name)
        if not m or m.group(2) != sc:
            continue
        kind = 'floor' if m.group(1).lower() == 'g' else 'wall'
        room, var = int(m.group(3)), m.group(4)
        grid, tris = read_hits(p)
        flags[kind].update(f'0x{t[0]:x}' for t in tris)
        rooms[room].setdefault(var, {})[kind] = dict(
            file=p.name, grid=grid,
            tris=[[t[0], *(round(c) for c in t[1])] for t in tris],
            edges=wire_edges(tris))
    return dict(
        scenario=sc, level=level,
        source='r%s.afs g/w HITS files, read off the ISO; decoded by _scripts/extract_collision.py' % sc,
        units='game world units (1 = 1 cm), PS2 axes, y = height',
        flag_histogram={k: dict(v.most_common()) for k, v in flags.items()},
        rooms=[dict(no=no, name=names.get(no),
                    variants=[dict(var=var, **kinds) for var, kinds in sorted(vs.items())])
               for no, vs in sorted(rooms.items())])


def check():
    """Every item spawn point should stand on a floor triangle of its room."""
    sp = json.loads((ROOT / 'extracted_data' / 'spawn-positions.json').read_text(encoding='utf-8'))
    tot = hit = 0; gaps = []; misses = []
    for sc, v in sp.items():
        if sc.startswith('_') or not (OUT / f'{sc}.json').is_file():   # pack3d.py: one disc only
            continue
        col = json.loads((OUT / f'{sc}.json').read_text(encoding='utf-8'))
        floors = {r['no']: [t for var in r['variants'] if 'floor' in var for t in var['floor']['tris']]
                  for r in col['rooms']}
        for p in v['points']:
            if not p or p.get('room_no') not in floors:
                continue
            tot += 1; best = None
            for t in floors[p['room_no']]:
                y = height_at(p['x'], p['z'], t[1:])
                if y is not None and (best is None or abs(y - p['y']) < abs(best - p['y'])):
                    best = y
            if best is None:
                misses.append(f"{sc} pt {p['pt']} room {p['room_no']}")
            else:
                hit += 1; gaps.append(abs(p['y'] - best))
    gaps.sort()
    print(f'{hit} of {tot} spawn points on a floor triangle of their room ({100 * hit / tot:.1f}%), '
          f'median height gap {gaps[len(gaps) // 2]:.0f} units')
    for m in misses:
        print('  off the floor:', m)


def height_at(px, pz, v):
    x1, y1, z1, x2, y2, z2, x3, y3, z3 = v
    den = (z2 - z3) * (x1 - x3) + (x3 - x2) * (z1 - z3)
    if abs(den) < 1e-6:
        return None
    a = ((z2 - z3) * (px - x3) + (x3 - x2) * (pz - z3)) / den
    b = ((z3 - z1) * (px - x3) + (x1 - x3) * (pz - z3)) / den
    c = 1 - a - b
    if min(a, b, c) < -1e-3:
        return None
    return a * y1 + b * y2 + c * y3


FLAT = 0.98      # a floor triangle whose normal is this close to straight up is flat
BIN = 10         # elevations grouped to 10 units (4 in) when finding a room's floors


def tri_geom(v):
    x1, y1, z1, x2, y2, z2, x3, y3, z3 = v
    ux, uy, uz = x2 - x1, y2 - y1, z2 - z1
    wx, wy, wz = x3 - x1, y3 - y1, z3 - z1
    nx, ny, nz = uy * wz - uz * wy, uz * wx - ux * wz, ux * wy - uy * wx
    full = math.sqrt(nx * nx + ny * ny + nz * nz) or 1.0
    return abs(ny) / 2, abs(ny) / full, (y1 + y2 + y3) / 3     # plan area, |normal.y|, centroid height


def summarize(room):
    """One room's shape in numbers, off its first (default) variant's floor.

    floor   the elevation holding the most flat floor (the room's own floor level)
    levels  every flat elevation holding at least 10% of the flat floor (split levels,
            landings, a stage), lowest first
    lo/hi   lowest and highest floor point; hi - lo is the climb inside the room
    area    floor area in plan, square units; slope = share of it that is not flat
    w/d     plan extent across x and z
    """
    v = room['variants'][0]
    tris = v.get('floor', {}).get('tris', [])
    if not tris:
        return None
    flat = collections.Counter(); area = sloped = 0.0
    for t in tris:
        a, ny, yc = tri_geom(t[1:])
        area += a
        if ny >= FLAT:
            flat[round(yc / BIN) * BIN] += a
        else:
            sloped += a
    ys = [t[i] for t in tris for i in (2, 5, 8)]
    xs = [t[i] for t in tris for i in (1, 4, 7)]
    zs = [t[i] for t in tris for i in (3, 6, 9)]
    tot = sum(flat.values()) or 1.0
    # merge bins within 30 units (a 1-ft step is the same floor), area-weighted
    merged = []
    for y in sorted(flat):
        if merged and y - merged[-1][2] <= 30:
            m = merged[-1]; m[1] += flat[y]; m[2] = y
            if flat[y] > m[3]: m[0], m[3] = y, flat[y]
        else:
            merged.append([y, flat[y], y, flat[y]])          # [best y, area, last y, best area]
    levels = [round(m[0]) for m in merged if m[1] >= 0.10 * tot]
    floor = round(max(merged, key=lambda m: m[1])[0]) if merged else round(sorted(ys)[len(ys) // 2])
    return dict(floor=floor, levels=levels or [floor], lo=round(min(ys)), hi=round(max(ys)),
                area=round(area), slope=round(sloped / area, 2) if area else 0,
                w=round(max(xs) - min(xs)), d=round(max(zs) - min(zs)), variants=len(room['variants']))


def write_geometry(all_data):
    out = dict(_about='Per-room floor elevation, levels, climb, plan area and extent, off the disc collision '
                      '(first variant). Units: game units, 1 = 1 cm, y up; 0 is the scenario\'s own datum. '
                      'Built by _scripts/extract_collision.py.',
               units='cm', scenarios={})
    for sc, data in all_data.items():
        rooms = []
        for r in data['rooms']:
            s = summarize(r)
            if s:
                rooms.append(dict(no=r['no'], name=r['name'], **s))
        fl = [r['floor'] for r in rooms]
        out['scenarios'][sc] = dict(level=data['level'], lowest=min(fl), highest=max(fl), rooms=rooms)
    (OUT / 'room-geometry.json').write_text(json.dumps(out, indent=1, ensure_ascii=False) + '\n',
                                            encoding='utf-8', newline='\n')


def main():
    if '--check' in sys.argv:
        return check()
    OUT.mkdir(parents=True, exist_ok=True)
    built = {}
    for sc in disc.scenarios():
        data = build(sc)
        if not data['rooms']:
            continue
        built[sc] = data
        (OUT / f'{sc}.json').write_text(json.dumps(data, separators=(',', ':'), ensure_ascii=False),
                                        encoding='utf-8', newline='\n')
        nt = sum(len(v[k]['tris']) for r in data['rooms'] for v in r['variants'] for k in ('floor', 'wall') if k in v)
        ne = sum(len(v[k]['edges']) for r in data['rooms'] for v in r['variants'] for k in ('floor', 'wall') if k in v)
        print(f'{sc} {data["level"] or "?":<28} rooms {len(data["rooms"]):>3}  tris {nt:>6}  wire edges {ne:>6}')
    write_geometry(built)
    print('wrote extracted_data/collision/room-geometry.json')
    check()


if __name__ == '__main__':
    main()
