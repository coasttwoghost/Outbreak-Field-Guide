#!/usr/bin/env python3
"""Room 3D models: every r<sc><room><var>.nbd on both discs, read straight off the ISO.

Decode #2 on _docs/disc-decode-inventory.md. Notes: _docs/room-models.md.

FILE  r<sc><room><var>.nbd in NETBIO00.DAT > r<sc>.afs. The same NBD chunk table as the
      character models (extract_models.py: 16-byte entries {tag[4], u32 offset, u32 size,
      u32 count}), but a room has no TEX chunk. It has:
        TID          u32 n, then n u32: the room's textures, as numbers into the scenario's
                     .sld files *in the archive's stored order* (disc.ordered). 1,007 of
                     1,016 material sizes checked 11/20 match that order; name order fails.
                     The other 9 are 256-pixel textures stored at 128.
        AMO + AHI    mesh set 0 (the room)
        AMO + AHI    mesh set 1 (497 of 500 rooms; see _docs/room-models.md)
      .sld = one LZSS-compressed TIM2 (tim2.decode_tex reads it as is).

AMO  The top level holds children by chunk type:
        2   the mesh list, one Mesh (type 4) per entry, children by data type:
              5  u32[] the mesh's material numbers;  6  u32 per strip, an index into 5
              7  positions f32 xyz, cm, in the mesh's node space
              8  normals;  10  uv f32 x2;  11  vertex colour f32 rgba, 0-255
              15 u32 (0x10000 on 55,448 of 56,552 meshes, absent on the rest)
              type 5 strip groups, as on the characters (u32 n, top bit flag, n indices)
        9   materials, one per child, 260 bytes: f32 rgba, f32 rgb + 1, f32 rgba, f32 20.0,
            u32 1, zeros, then the u32 texture slot (an index into the type 10 list).
            The child's data type is 18, 19, 20 or 21 (19 on 85%): unread, likely a draw mode.
        10  texture slots: u32 TID index, u32 width, u32 height
AHI  The node tree, as on the characters: per node s32 id, parent; scale @0x10, rotation
     @0x20 (radians, Rz Ry Rx), translation @0x30, s32 mesh @0x40, s32 group @0x44. Type 2
     nodes carry one mesh each, every mesh is placed exactly once (checked all 500 rooms).
     Positions placed through the tree land in the same world space as the collision
     (extracted_data/collision/, 1 = 1 cm, y up): J's Bar's floor is at y 0 with its
     normals up, its ceiling at 350-375 with normals down, and the plan sits on the
     collision floor.

    py _scripts/extract_room_models.py                 index of every room model
                                                         -> extracted_data/room-models/index.json
    py _scripts/extract_room_models.py --obj r0010100  one room as OBJ + MTL + PNG textures
                                                         -> _local/room-models/<file>/ (git-ignored)
    py _scripts/extract_room_models.py --obj r001      every room of a scenario
"""
import os
import collections
import json
import math
import re
import struct
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import disc  # noqa: E402
import tim2  # noqa: E402
from extract_models import mat3, mmul  # noqa: E402

ROOT = Path(os.environ.get('OB_ROOT') or Path(__file__).resolve().parent.parent)   # OB_ROOT: the bridge's 3D-pack workspace (pack3d.py)
OUT = ROOT / 'extracted_data' / 'room-models'
LOCAL = ROOT / '_local' / 'room-models'
ROOM = re.compile(r'r(\d{3})(\d{2})(\d{2})\.nbd$', re.I)


def parse_room(d):
    """-> {tid: [...], sets: [{meshes, materials, slots, nodes, placed}]}.

    placed: [(node id, mesh index, 3x3 matrix, translation)], the mesh's world transform."""
    hdr = lambda o: struct.unpack_from('<HHII', d, o)  # noqa: E731

    def kids(o):
        sz = hdr(o)[3]; p, out = o + 12, []
        while p + 12 <= o + sz:
            c = hdr(p)
            if c[3] < 12 or p + c[3] > o + sz:
                break
            out.append((p, c)); p += c[3]
        return out

    def strips(o):
        sz = hdr(o)[3]; p, out = o + 12, []
        while p + 4 <= o + sz:
            n = struct.unpack_from('<I', d, p)[0] & 0x7FFFFFFF
            if not n or p + 4 + 4 * n > o + sz:
                break
            out.append(struct.unpack_from(f'<{n}I', d, p + 4)); p += 4 + 4 * n
        return out

    ents = [struct.unpack_from('<4sIII', d, i * 16) for i in range(8)]
    assert ents[0][0][:3] == b'TID', ents[0][0]
    o = ents[0][1]
    tid = list(struct.unpack_from(f'<{struct.unpack_from("<I", d, o)[0]}I', d, o + 4))
    sets = []
    for i in range(1, 7):
        if ents[i][0][:3] != b'AMO' or ents[i + 1][0][:3] != b'AHI':
            continue
        mo, ao, asz = ents[i][1], ents[i + 1][1], ents[i + 1][2]
        top = {c[0]: p for p, c in kids(mo)}
        meshes = []
        for mp, _ in kids(top[2]):
            m = dict(pos=[], nrm=[], uv=[], col=[], strips=[], mats=[], smat=[])
            for cp, (ct, dt, cnt, _) in kids(mp):
                if ct == 5:
                    for sp, _ in kids(cp):
                        m['strips'] += strips(sp)
                elif dt == 7:
                    m['pos'] = [struct.unpack_from('<3f', d, cp + 12 + 12 * k) for k in range(cnt)]
                elif dt == 8:
                    m['nrm'] = [struct.unpack_from('<3f', d, cp + 12 + 12 * k) for k in range(cnt)]
                elif dt == 10:
                    m['uv'] = [struct.unpack_from('<2f', d, cp + 12 + 8 * k) for k in range(cnt)]
                elif dt == 11:
                    m['col'] = [struct.unpack_from('<4f', d, cp + 12 + 16 * k) for k in range(cnt)]
                elif dt == 5:
                    m['mats'] = list(struct.unpack_from(f'<{cnt}I', d, cp + 12))
                elif dt == 6:
                    m['smat'] = list(struct.unpack_from(f'<{cnt}I', d, cp + 12))
            meshes.append(m)
        materials = []
        for p, c in (kids(top[9]) if 9 in top else []):
            f = struct.unpack_from('<13f', d, p + 12)
            materials.append(dict(kind=c[1], diffuse=f[0:4], f2=f[4:8], f3=f[8:12], power=f[12],
                                  slot=struct.unpack_from('<I', d, p + c[3] - 4)[0]))
        slots = [struct.unpack_from('<3I', d, p + 12) for p, _ in (kids(top[10]) if 10 in top else [])]
        nodes, p = {}, ao
        while p + 12 <= ao + asz:
            t, _, s = struct.unpack_from('<III', d, p)
            if t >> 28 == 4 and s >= 12:
                b = p + 12
                nid, par = struct.unpack_from('<2i', d, b)
                nodes[nid] = dict(type=t & 0xFF, par=par, s=struct.unpack_from('<3f', d, b + 0x10),
                                  r=struct.unpack_from('<3f', d, b + 0x20), t=struct.unpack_from('<3f', d, b + 0x30),
                                  mesh=struct.unpack_from('<i', d, b + 0x40)[0], group=struct.unpack_from('<i', d, b + 0x44)[0])
                p += s
            else:
                p += 4
        W = {}

        def world(k):
            if k not in W:
                n = nodes[k]
                R = mat3(n['r']); R = [R[q] * n['s'][q % 3] for q in range(9)]
                if n['par'] in nodes:
                    PR, PT = world(n['par'])
                    W[k] = (mmul(PR, R), [PT[q] + sum(PR[3 * q + j] * n['t'][j] for j in range(3)) for q in range(3)])
                else:
                    W[k] = (R, list(n['t']))
            return W[k]
        placed = []
        for k, n in sorted(nodes.items()):
            if 0 <= n['mesh'] < len(meshes):
                R, T = world(k)
                placed.append((k, n['mesh'], R, T))
        sets.append(dict(meshes=meshes, materials=materials, slots=slots, nodes=nodes, placed=placed))
    return dict(tid=tid, sets=sets)


def xf(R, T, v):
    return [T[q] + R[3 * q] * v[0] + R[3 * q + 1] * v[1] + R[3 * q + 2] * v[2] for q in range(3)]


def triangles(m):
    """(strip index, a, b, c) for every non-degenerate triangle, wound so the game's normals
    face out (the strip's own alternation is not trusted, as on the characters)."""
    pos, nrm = m['pos'], m['nrm']
    for si, s in enumerate(m['strips']):
        for a in range(len(s) - 2):
            t = s[a:a + 3]
            if len(set(t)) < 3:
                continue
            A, B, C = (pos[k] for k in t)
            e1 = [B[q] - A[q] for q in range(3)]; e2 = [C[q] - A[q] for q in range(3)]
            fn = (e1[1] * e2[2] - e1[2] * e2[1], e1[2] * e2[0] - e1[0] * e2[2], e1[0] * e2[1] - e1[1] * e2[0])
            vn = [sum(nrm[k][j] for k in t) for j in range(3)] if nrm else fn
            yield (si, *t) if sum(fn[j] * vn[j] for j in range(3)) >= 0 else (si, t[0], t[2], t[1])


def material_of(m, si):
    """The strip's material number (into the set's materials), or None."""
    if si < len(m['smat']) and m['smat'][si] < len(m['mats']):
        return m['mats'][m['smat'][si]]
    return m['mats'][0] if len(m['mats']) == 1 else None


def scenario_textures(sid):
    return disc.ordered(sid, '*.sld')


def texture_name(r, st, mat, sld):
    """The .sld file a material draws with, or None."""
    if mat is None or mat >= len(st['materials']):
        return None
    slot = st['materials'][mat]['slot']
    if slot >= len(st['slots']):
        return None
    ti = st['slots'][slot][0]
    return sld[r['tid'][ti]] if ti < len(r['tid']) and r['tid'][ti] < len(sld) else None


def index():
    OUT.mkdir(parents=True, exist_ok=True)
    doc = {'generated_by': '_scripts/extract_room_models.py', 'units': 'cm, y up, the collision world space',
           'note': 'Geometry is read from the ISO on demand (--obj); this index only describes it.',
           'scenarios': {}}
    tot = collections.Counter()
    for sid in disc.scenarios():
        sld = scenario_textures(sid)
        rooms = {}
        for fn in disc.glob(sid, 'r*.nbd'):
            m = ROOM.match(fn)
            if not m:
                continue
            r = parse_room(disc.read(sid, fn))
            assert all(t < len(sld) for t in r['tid']), (sid, fn, 'texture number past the .sld list')
            rec = {'room': int(m.group(2)), 'variant': int(m.group(3)), 'textures': len(r['tid']), 'sets': []}
            for st in r['sets']:
                pts, ntri, nomat = [], 0, 0
                for _, mi, R, T in st['placed']:
                    me = st['meshes'][mi]
                    pts += [xf(R, T, v) for v in me['pos']]
                    for si, *_ in triangles(me):
                        ntri += 1
                        if texture_name(r, st, material_of(me, si), sld) is None:
                            nomat += 1
                bb = [[round(min(p[q] for p in pts)), round(max(p[q] for p in pts))] for q in range(3)] if pts else None
                rec['sets'].append({'meshes': len(st['meshes']), 'vertices': len(pts), 'triangles': ntri,
                                    'untextured_triangles': nomat, 'materials': len(st['materials']),
                                    'material_kinds': dict(collections.Counter(str(x['kind']) for x in st['materials'])),
                                    'bounds': bb})
                tot['triangles'] += ntri; tot['untextured'] += nomat
            rooms[fn] = rec; tot['rooms'] += 1
        doc['scenarios'][sid] = {'disc': disc.SCENARIOS[sid], 'sld_textures': len(sld), 'rooms': rooms}
        print(f'r{sid}: {len(rooms):3} room models, {len(sld):5} .sld textures')
    doc['totals'] = dict(tot)
    (OUT / 'index.json').write_text(json.dumps(doc, indent=1), encoding='utf-8', newline='\n')
    print(dict(tot))


def export_obj(sid, fn, dest=None):
    """One room as OBJ (with per-vertex colours, the 'v x y z r g b' extension Blender and
    MeshLab read) + MTL + PNG textures. Centimetres become metres. Set 1 goes in its own groups."""
    dest = dest or LOCAL / fn.rsplit('.', 1)[0]
    dest.mkdir(parents=True, exist_ok=True)
    r = parse_room(disc.read(sid, fn)); sld = scenario_textures(sid)
    v, vt, vn, out, used = [], [], [], collections.defaultdict(list), {}
    nbase = 0

    def face_ref(a, t, n):
        return f'{a}/{t}/{n}' if t and n else f'{a}//{n}' if n else f'{a}/{t}' if t else f'{a}'
    for si_set, st in enumerate(r['sets']):
        for nid, mi, R, T in st['placed']:
            me = st['meshes'][mi]
            base, tbase = len(v), len(vt)
            for k, p in enumerate(me['pos']):
                c = me['col'][k] if k < len(me['col']) else (128, 128, 128, 255)
                v.append((*[x / 100 for x in xf(R, T, p)], *[min(1.0, c[q] / 128) for q in range(3)]))
            for k, n in enumerate(me['nrm']):
                w = [R[3 * q] * n[0] + R[3 * q + 1] * n[1] + R[3 * q + 2] * n[2] for q in range(3)]
                L = math.sqrt(sum(x * x for x in w)) or 1.0
                vn.append([x / L for x in w])
            vt += [(u, 1 - t) for u, t in me['uv']]
            for si, a, b, c in triangles(me):
                tex = texture_name(r, st, material_of(me, si), sld)
                if tex:
                    used[tex] = None
                key = (si_set, tex or 'none')
                f = [k + 1 for k in (a, b, c)]
                out[key].append(' '.join(face_ref(base + k, tbase + k if me['uv'] else None,
                                                  nbase + k if me['nrm'] else None) for k in f))
            nbase += len(me['nrm'])
    for tex in used:
        im = tim2.decode_tex(disc.read(sid, tex))[0]
        im.save(dest / (tex.rsplit('.', 1)[0] + '.png'))
    stem = fn.rsplit('.', 1)[0]
    with open(dest / f'{stem}.mtl', 'w', encoding='utf-8', newline='\n') as f:
        for tex in list(used) + ['none']:
            name = tex.rsplit('.', 1)[0]
            f.write(f'newmtl {name}\nKd 1 1 1\n')
            if tex != 'none':
                f.write(f'map_Kd {name}.png\nmap_d {name}.png\n')
            f.write('\n')
    with open(dest / f'{stem}.obj', 'w', encoding='utf-8', newline='\n') as f:
        f.write(f'# {disc.source(sid, fn)}\n# metres, y up; set 0 = the room, set 1 = the second mesh set\nmtllib {stem}.mtl\n')
        f.writelines(f'v {x:.4f} {y:.4f} {z:.4f} {r_:.3f} {g:.3f} {b:.3f}\n' for x, y, z, r_, g, b in v)
        f.writelines(f'vt {u:.5f} {t:.5f}\n' for u, t in vt)
        f.writelines(f'vn {x:.4f} {y:.4f} {z:.4f}\n' for x, y, z in vn)
        for (s, tex), faces in sorted(out.items()):
            f.write(f'g set{s}_{tex.rsplit(".", 1)[0]}\nusemtl {tex.rsplit(".", 1)[0]}\n')
            f.writelines(f'f {x}\n' for x in faces)
    print(f'{fn}: {len(v)} vertices, {sum(len(x) for x in out.values())} triangles, {len(used)} textures -> {dest}')
    return dest


def main():
    if '--obj' in sys.argv:
        want = sys.argv[sys.argv.index('--obj') + 1].lower()
        sid = want[1:4]
        names = [n for n in disc.glob(sid, 'r*.nbd') if n.lower().startswith(want)]
        assert names, f'no room model matches {want}'
        for n in names:
            export_obj(sid, n)
    else:
        index()


if __name__ == '__main__':
    main()
