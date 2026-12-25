#!/usr/bin/env python3
"""Character and enemy models off the disc, for the 3D collision viewer.

Models live in NETBIO00.DAT > romdata.afs as
    P<cc>_<vv>.nbd    survivors (cc: 00 Kevin ... 05 Alyssa ...; vv: costume)
    E<tt>_<vv>.NBD    enemies (tt: the enemy type id, as the placement records)
An NBD opens on 16-byte entries {char type[4], u32 offset, u32 size, u32 count}:
TEX (TIM2 textures), AMO (meshes), AHI (bone hierarchy), SDW (shadow).

Layout from Fothsid's community notes (ImHex pattern outbreak_nbd.pat, 2023, and
AMO.h, 2020; credited in _reference/sources/credits.json), checked against the bytes:

  AMO chunk header: u16 type, u16 dataType, u32 count, u32 size (children are walked
  by size). Model(1) > ModelList(2) > Mesh(4), and each Mesh holds
    type 5      strip groups: strips are u32 n (masked 0x7FFFFFFF) + u32 index[n]
    data 0x07   positions, f32 x y z, centimetres, y up, the model in bind pose
    data 0x08   normals;  0x0A uv f32 x2;  0x0B colour f32 x4
    data 0x0C   weights per vertex: u32 count, then {u32 joint, f32 weight 0-100}
    data 0x10   joint table: weight joint -> AHI node id
    data 0x05   the mesh's material list (u32 each); data 0x06 one u32 per strip, an index
                into it. Material n draws with the NBD's texture n (checked by eye on renders).
  TEX: per texture a u32 compressed length, then LZSS over 16-bit words (Fothsid's
    OutbreakLZSSDecoder.cpp, 2020): a flag word covers 16 items, MSB first; 0 = copy one
    word, 1 = a mode word, length mode>>11 (0: the next word is the length), distance
    mode&0x7FF words back (0: write zeros). Out comes a TIM2: 8-bit indexed, 256-colour
    RGBA32 palette in the PS2's CSM1 order (entries 8-15 and 16-23 of each 32 swapped).
  AHI: u32 type, count, size headers; nodes are 0x4000000x records whose body is
    s32 id, parent, child, next; vec4 scale @0x10, rotation @0x20, translation @0x30
    (relative to the parent); s32 mesh @0x40, group @0x44.

CHECKED 11/19 on P05_00 (Alyssa), P00_00 (Kevin), E01_00 (zombie): every strip
index in range; Alyssa stands 172.7 cm, Kevin 173.4, the zombie 175.6, all in
T-pose with bind rotations of zero, hips 110 cm up, legs 41 + 40 cm.

Output extracted_data/models/<key>.json:
  {key, name, source, height, nodes: [[id, parent, x, y, z], ...] (bind position,
   model space), meshes: [{v: [x,y,z,...] (mm), e: [a,b,...] unique edges,
   w: [j0, w0, j1, w1, ...] per vertex (two strongest joints, node ids, weights /255),
   f: [a,b,c,...] triangles, wound so the game's own normals face out,
   c: [0xRRGGBB, ...] one colour per triangle, the texture averaged at its corners and
      centre (uv wraps), for the look sheet's "game colours" style}]}

    py _scripts/extract_models.py          the collision viewer's three figures (alyssa, kevin, zombie)
    py _scripts/extract_models.py --all    every survivor and enemy model, both discs -> models/all/

ADDED 11/20 (Motion Lab, textured look): in --all output each mesh also has uv (per vertex, wraps), tx (texture
per triangle, from the strip's material), w4 (up to four {joint, weight/255} per vertex; 'w' keeps the top two),
'local' where the mesh is stored in its bone's space (rigid_local), and the model has tex: one PNG per NBD
texture in models/all/tex/ (indexed, alpha doubled from the PS2's 0x80 = opaque), named by content hash.
ADDED 11/20 (Motion Lab): bones: [[id, parent, group, tx ty tz (local), rx ry rz (bind, radians),
sx sy sz], ...]. group is the AHI node's +0x44 and is the motion part the bone belongs to (see
extract_motions.py). Bind rotations are no longer assumed zero; nodes keeps the bind position in
model space, now with the parent's rotation applied (identical for the zero-rotation figures).
"""
import os
import hashlib, json, math, re, struct, sys
from pathlib import Path

ROOT = Path(os.environ.get('OB_ROOT') or Path(__file__).resolve().parent.parent)   # OB_ROOT: the bridge's 3D-pack workspace (pack3d.py)
sys.path.insert(0, str(ROOT / '_scripts'))
from iso9660 import Iso          # noqa: E402
from extract_rdt import parse_afs  # noqa: E402
import disc as _disc               # noqa: E402

ISO = _disc.iso_path(2, 'jp')
OUT = ROOT / 'extracted_data' / 'models'
WANT = {'P05_00.nbd': ('alyssa', 'Alyssa Ashcroft, default outfit'),
        'P00_00.nbd': ('kevin', 'Kevin Ryman, default outfit'),
        'E01_00.NBD': ('zombie', 'Zombie (type 1, variant 0)')}


def lzss(b):
    w = struct.unpack(f'<{len(b) // 2}H', b[:len(b) // 2 * 2]); i, out = 0, []
    while i < len(w):
        flag = w[i]; i += 1
        for _ in range(16):
            if i >= len(w):
                break
            if flag & 0x8000:
                mode = w[i]; i += 1; n, off = mode >> 11, mode & 0x7FF
                if n == 0:
                    n = w[i]; i += 1
                if off == 0:
                    out += [0] * n
                else:
                    for _ in range(n):
                        out.append(out[-off])
            else:
                out.append(w[i]); i += 1
            flag = (flag << 1) & 0xFFFF
    return struct.pack(f'<{len(out)}H', *out)


TEX_NOTES = []   # textures that could not be read, per parse (cleared by parse)


def textures(d, off, count):
    """Each TEX entry -> (w, h, rgb rows as a list of (r,g,b)).

    TIM2 file header byte 5 is the alignment: 0 puts the picture header at +16, 1 at +128
    (read 11/20 on P00_02 and E16_00, File 2, whose pictures start at +128). Picture types:
    5 = 8-bit indexed (256-colour palette, CSM1 order), 4 = 4-bit indexed (16 colours, low
    nibble first), 3 = 32-bit and 2 = 24-bit direct. A texture of any other kind is drawn grey
    and noted in TEX_NOTES, so one odd texture never loses the model."""
    out, p = [], off
    for ti in range(count):
        n = struct.unpack_from('<I', d, p)[0]
        raw = lzss(d[p + 4:p + 4 + n]); p = (p + 4 + n + 3) & ~3
        try:
            assert raw[:4] == b'TIM2', 'not TIM2'
            base = 128 if raw[5] == 1 else 16
            tot, cs, isz, hs, cc, fmt, mip, ct, it, w, h = struct.unpack_from('<IIIHHBBBBHH', raw, base)
            img = raw[base + hs:base + hs + isz]; cl = raw[base + hs + isz:base + hs + isz + cs]
            if it in (4, 5):
                bpc = {3: 4, 2: 3}.get(ct & 0x3F)
                assert bpc and cc in (16, 256), ('palette', ct, cc)
                pal = [tuple(cl[bpc * i:bpc * i + 3]) for i in range(cc)]
                if cc == 256 and not ct & 0x80:   # CSM1 swizzle
                    pal = [pal[(i & ~0x18) | ((i & 8) << 1) | ((i & 16) >> 1)] for i in range(256)]
                idx = img if it == 5 else [x for b in img for x in (b & 15, b >> 4)]
                px = [pal[x] for x in idx[:w * h]]
            elif it in (2, 3):
                st = 3 if it == 2 else 4
                px = [tuple(img[st * i:st * i + 3]) for i in range(w * h)]
            else:
                raise AssertionError(('picture type', it))
            assert len(px) == w * h, 'short picture'
            out.append((w, h, px))
        except (AssertionError, struct.error) as e:
            TEX_NOTES.append(f'texture {ti}: {e}')
            out.append((1, 1, [(128, 128, 128)]))
    return out


TEX_OUT = None   # set by main_all: where tex_png writes the PNGs
# --tex-fallback0 (12/23, off by default): a texture number past the model's own pictures (the stand-in NPC files
# N08 = N33 = N37 = N57 = N60 = N61, HN80, prop OBJ02_05_A_00 name texture 1 and carry one picture) is drawn with
# picture 0, whose sheet their UVs fit. DISC: the game asks its texture table for id base + n (File 2 0x1d3c40, base
# 0x1000 + 8 x slot set at 0x5bfad4), misses, and falls back to id 0xFF0 (0x1d3cb0), a slot the .tm2 list loader
# (0x1d4b50) fills by name; which picture sits there in a real run is not read. Off, they keep the grey default.
TEX_FALLBACK0 = '--tex-fallback0' in sys.argv


def tex_png(d):
    """The NBD's textures as indexed PNGs (palette + alpha) in models/all/tex/, returned as file names.
    PS2 alpha 0x80 is opaque, so alpha is doubled and clamped. Needs Pillow. Pictures are kept exactly
    (256 colours in, 256 out); nothing is resampled."""
    try:
        from PIL import Image
    except ImportError:   # the packaged bridge (pack3d.py) carries no Pillow
        from minipil import Image
    ents = {struct.unpack_from('<4s', d, i * 16)[0][:3]: struct.unpack_from('<III', d, i * 16 + 4) for i in range(4)}
    off, _, count = ents[b'TEX']; p, out = off, []
    for ti in range(count):
        n = struct.unpack_from('<I', d, p)[0]
        raw = lzss(d[p + 4:p + 4 + n]); p = (p + 4 + n + 3) & ~3
        name = None
        try:
            base = 128 if raw[5] == 1 else 16
            tot, cs, isz, hs, cc, fmt, mip, ct, it, w, h = struct.unpack_from('<IIIHHBBBBHH', raw, base)
            img = raw[base + hs:base + hs + isz]; cl = raw[base + hs + isz:base + hs + isz + cs]
            if it in (4, 5) and (ct & 0x3F) == 3:
                pal = [tuple(cl[4 * i:4 * i + 4]) for i in range(cc)]
                if cc == 256 and not ct & 0x80:
                    pal = [pal[(i & ~0x18) | ((i & 8) << 1) | ((i & 16) >> 1)] for i in range(256)]
                idx = bytes(img[:w * h]) if it == 5 else bytes(x for b in img for x in (b & 15, b >> 4))[:w * h]
                im = Image.frombytes('P', (w, h), idx)
                im.putpalette([c for q in pal for c in q[:3]] + [0] * (768 - 3 * len(pal)))
                alpha = [min(255, q[3] * 2) for q in pal]
                if min(alpha) < 255:
                    im.info['transparency'] = bytes(alpha)
                name = f'{hashlib.md5(raw).hexdigest()[:16]}.png'
                if TEX_OUT is not None and not (TEX_OUT / name).exists():
                    im.save(TEX_OUT / name, optimize=True, transparency=im.info.get('transparency'))
            elif it in (2, 3):
                # 12/23 (cutscene props, Outbreak OBJ23_00_A..H): direct colour, 32-bit RGBA (type 3) or 24-bit RGB
                # (type 2), as textures() reads them. Returned None before, so those props drew flat grey. Alpha
                # doubled like the palettes' (0x80 opaque); 24-bit pictures are opaque
                st = 4 if it == 3 else 3
                px = bytearray()
                for i in range(w * h):
                    q = img[st * i:st * i + st]
                    px += bytes((q[0], q[1], q[2], min(255, q[3] * 2) if st == 4 else 255))
                im = Image.frombytes('RGBA', (w, h), bytes(px))
                name = f'{hashlib.md5(raw).hexdigest()[:16]}.png'
                if TEX_OUT is not None and not (TEX_OUT / name).exists():
                    im.save(TEX_OUT / name, optimize=True)
        except (AssertionError, struct.error):
            pass
        out.append(name)
    return out


# Single-bone meshes stored away from where they belong, by model file stem: (dx, dy, dz) in cm to apply.
# INFERRED 11/20, Giant Wasp E06_00 (both discs, identical): meshes 1-4 are the wing blades (they carry
# the texture's full veined wings; the body mesh's pieces on the same wing bones carry only the narrow
# wing-root strip), and they sit exactly 40.0 cm straight above their bones' hinge (y 68.5 / 68.3 against
# 28.5), with x and z starting at the root. The File 2 gallery's CG render of the wasp (pri_g050) shows
# the wings joined at the thorax. Shifted down 40 they lie over the roots and flap from the hinge. How
# the game itself closes the 40 cm is not found (nothing in the AMO or AHI data, no motion moves the bone).
RIGID_SHIFT = {'e06_00': (0, -40.0, 0)}


def rigid_shift(doc, stem):
    shift = RIGID_SHIFT.get(stem)
    if not shift:
        return
    W = {n[0]: n[2:] for n in doc['nodes']}
    for me in doc['meshes']:
        js = set(me['w'][0::2]) - {-1}
        if len(js) == 1 and me['v']:
            b = W.get(next(iter(js)))
            if b and min(me['v'][1::3]) / 10 - b[1] > 35:
                me['shift'] = list(shift)


def rigid_local(doc):
    """Mark meshes stored in their bone's own space. INFERRED 11/20: on the Giant Moth (E09) every
    single-bone mesh is centred on the origin (within 7 cm) while its bone sits 24 to 70 cm away; drawn
    in model space they land on the floor. Rule: one bone, vertex centroid within 10 cm of the origin,
    bone more than 15 cm from it. Over all 344 models it catches the moth's 23 meshes and nothing else.
    No flag for this was found in the AMO or AHI data."""
    W = {n[0]: n[2:] for n in doc['nodes']}
    for me in doc['meshes']:
        js = set(me['w'][0::2]) - {-1}
        if len(js) != 1 or not me['v']:
            continue
        b = W.get(next(iter(js))); n = len(me['v']) // 3
        c = [sum(me['v'][3 * i + q] for i in range(n)) / n / 10 for q in range(3)]
        if b and math.hypot(*c) < 10 and math.hypot(*b) > 15:
            me['local'] = 1


# 12/11 (survivor-faces, DISC both files, mips-re-notes.md "2026-12-11"): mesh 1 of every survivor P<cc>_<vv> and
# in-play NPC N<id> model is a part the game switches off. An entity holds one draw byte per mesh at +0xF4 + i; the
# draw routine (File 2 0x346970, File 1 0x3435F0) skips a mesh whose byte is 0. Survivor setup sets them all, then
# clears +0xF5 (File 2 0x63F4D8, File 1 0x638CB8); NPC setup clears it too (0x6629A8 / 0x651AD0). On survivors it is
# the zombie-eye overlay: an eye strip on the head bone sampling two pale-iris eye patches in texture 0. Only the
# zombie phase draws it: eye state 3 (0x5A6CD0, File 1 0x5A6630) sets +0xF5 = 1 and holds the lids open, called each
# frame while +0xBB8 & 0x20 (File 1 +0xBA0 & 0x80). No flag in the NBD marks it; the game goes by the index. So it
# leaves 'meshes' (every product draws those: Motion Lab, scene player, the 3D pack) and goes to 'zmeshes', which
# a viewer draws only in its zombie mode. The high-detail cutscene rigs (HP##) are built differently and keep theirs.
HIDDEN_MESH = re.compile(r'^(p\d\d_\d\d|n\d+)$')


def split_zombie(doc, stem):
    if HIDDEN_MESH.match(stem) and len(doc['meshes']) > 1:
        doc['zmeshes'] = [doc['meshes'].pop(1)]


def mat3(r):
    """Rotation (radians x, y, z) as R = Rz Ry Rx, the order the motions settled on (11/19)."""
    cx, sx, cy, sy, cz, sz = math.cos(r[0]), math.sin(r[0]), math.cos(r[1]), math.sin(r[1]), math.cos(r[2]), math.sin(r[2])
    return [cz * cy, cz * sy * sx - sz * cx, cz * sy * cx + sz * sx,
            sz * cy, sz * sy * sx + cz * cx, sz * sy * cx - cz * sx,
            -sy, cy * sx, cy * cx]


def mmul(a, b):
    return [sum(a[3 * i + k] * b[3 * k + j] for k in range(3)) for i in range(3) for j in range(3)]


def parse(d):
    TEX_NOTES.clear()
    ents = {}
    for i in range(7):
        tag = struct.unpack_from('<4s', d, i * 16)[0]
        if tag[:3] not in (b'TEX', b'AMO', b'AHI', b'SDW'):
            continue                     # unused slots hold zeros, and on some files other bytes
        ents[tag[:3]] = struct.unpack_from('<III', d, i * 16 + 4)
    hdr = lambda o: struct.unpack_from('<HHII', d, o)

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

    # skeleton
    a_off, a_size, _ = ents[b'AHI']
    nodes, p = {}, a_off
    while p + 12 <= a_off + a_size:
        t, c, s = struct.unpack_from('<III', d, p)
        if t in (0x40000001, 0x40000002, 0x40000003) and s >= 12:
            b = p + 12
            nid, par = struct.unpack_from('<2i', d, b)
            nodes[nid] = (par, struct.unpack_from('<3f', d, b + 0x30), struct.unpack_from('<3f', d, b + 0x20),
                          struct.unpack_from('<3f', d, b + 0x10), struct.unpack_from('<i', d, b + 0x44)[0])
            p += s
        else:
            p += 4
    # bind pose in model space: child = parent + parent rotation x local translation. Most skeletons
    # have zero bind rotations, where this is a plain sum; some enemies (E03, E05, E28, E39, E44 ...)
    # carry rotations, mostly on end bones. Vertices are stored in model space either way (11/20:
    # median vertex-to-bone distance unchanged by applying them).
    world, wrot = {}, {}

    def wpos(i):
        if i not in world:
            par, t, r, _, _ = nodes[i]
            if par in nodes:
                pp, pr = wpos(par), wrot[par]
                world[i] = tuple(pp[k] + sum(pr[3 * k + j] * t[j] for j in range(3)) for k in range(3))
                wrot[i] = mmul(pr, mat3(r))
            else:
                world[i] = tuple(t); wrot[i] = mat3(r)
        return world[i]
    for i in nodes:
        wpos(i)

    tex = textures(d, ents[b'TEX'][0], ents[b'TEX'][2])

    def sample(t, u, v):
        w, h, px = tex[min(t, len(tex) - 1)]
        return px[int((v % 1.0) * h) % h * w + int((u % 1.0) * w) % w]

    meshes = []
    m_off = ents[b'AMO'][0]
    # material -> texture (DISC 11/25, both ELFs: File 1 0x1d578c / File 2 0x1d951c `lw a1,0x100(s2)`): a material
    # (AMO type-9 child) holds at data +0x100 a slot into the type-10 list, whose child holds the texture number.
    # Several materials can share a slot, so 'material n = texture n' is wrong wherever the lists differ in length
    # (54 of 362 character/enemy models). Falls back to the material id where a list is missing.
    lists = {c[0]: [q for q, _ in kids(p)] for p, c in kids(m_off) if c[0] in (9, 10)}
    mtex = {}
    if 9 in lists and 10 in lists:
        t10 = [struct.unpack_from('<I', d, q + 12)[0] for q in lists[10]]
        for i, q in enumerate(lists[9]):
            sl = struct.unpack_from('<I', d, q + 12 + 0x100)[0]
            if sl < len(t10):
                mtex[i] = t10[sl]
    for p, c in kids(m_off):
        if c[0] != 2:
            continue
        for mp, mc in kids(p):
            if mc[0] != 4:
                continue
            pos, st, wts, table, nrm, uv, mats, smat, vcol = [], [], [], [], [], [], [0], [], []
            for cp, cc in kids(mp):
                ct, dt, cnt, sz = cc
                if ct == 5:
                    for sp, _ in kids(cp):
                        st += strips(sp)
                elif dt == 7:
                    pos = [struct.unpack_from('<3f', d, cp + 12 + 12 * i) for i in range(cnt)]
                elif dt == 8:
                    nrm = [struct.unpack_from('<3f', d, cp + 12 + 12 * i) for i in range(cnt)]
                elif dt == 0x0A:
                    uv = [struct.unpack_from('<2f', d, cp + 12 + 8 * i) for i in range(cnt)]
                # data 0x0B (vertex colour, f32 x4) is (0, 0, 0, 255) on every model checked 11/20: unused
                elif dt == 5:
                    mats = list(struct.unpack_from(f'<{cnt}I', d, cp + 12))
                elif dt == 6:
                    smat = list(struct.unpack_from(f'<{cnt}I', d, cp + 12))
                elif dt == 0x10:
                    table = list(struct.unpack_from(f'<{cnt}I', d, cp + 12))
                elif dt == 0x0C:
                    q = cp + 12
                    for _ in range(cnt):
                        n = struct.unpack_from('<I', d, q)[0]; q += 4
                        pairs = [struct.unpack_from('<If', d, q + 8 * k) for k in range(n)]; q += 8 * n
                        wts.append(pairs)
            edges, faces, cols, txs, mids = set(), [], [], [], []
            for si, s in enumerate(st):
                mid = mats[smat[si]] if si < len(smat) and smat[si] < len(mats) else 0
                tx = mtex.get(mid, mid)
                if TEX_FALLBACK0 and tx >= len(tex):
                    tx = 0
                for a in range(len(s) - 2):
                    tri = s[a:a + 3]
                    if len(set(tri)) < 3:
                        continue
                    for u, v in ((tri[0], tri[1]), (tri[1], tri[2]), (tri[2], tri[0])):
                        edges.add((min(u, v), max(u, v)))
                    A, B, C = (pos[k] for k in tri)
                    e1 = [B[k] - A[k] for k in range(3)]; e2 = [C[k] - A[k] for k in range(3)]
                    fn = (e1[1] * e2[2] - e1[2] * e2[1], e1[2] * e2[0] - e1[0] * e2[2], e1[0] * e2[1] - e1[1] * e2[0])
                    vn = [sum(nrm[k][j] for k in tri) for j in range(3)] if nrm else fn
                    faces += list(tri) if sum(fn[j] * vn[j] for j in range(3)) >= 0 else [tri[0], tri[2], tri[1]]
                    txs.append(tx); mids.append(mid)
                    if uv:
                        pts = [uv[k] for k in tri]
                        pts.append((sum(q[0] for q in pts) / 3, sum(q[1] for q in pts) / 3))
                        rgb = [sample(tx, *q) for q in pts]
                        cols.append(sum(round(sum(c[j] for c in rgb) / 4) << (16 - 8 * j) for j in range(3)))
                    else:
                        cols.append(0x808080)
            w, w4 = [], []
            for pairs in wts:
                top4 = sorted(pairs, key=lambda x: -x[1])[:4]
                t4 = sum(x[1] for x in top4) or 1.0
                w4.append([x for j, wt in top4 for x in (table[j] if j < len(table) else -1, round(255 * wt / t4))])
                top = sorted(pairs, key=lambda x: -x[1])[:2] + [(None, 0.0)] * 2
                tot = sum(x[1] for x in top[:2]) or 1.0
                for j, wt in top[:2]:
                    w += [table[j] if j is not None and j < len(table) else -1, round(255 * wt / tot)]
            meshes.append({'v': [round(c * 10) for v in pos for c in v], 'e': [i for e in sorted(edges) for i in e], 'w': w,
                           'f': faces, 'c': cols, 'table': table,
                           # added 11/20 for the Motion Lab's textured look
                           'uv': [round(x, 4) for q in uv for x in q], 'tx': txs, 'w4': w4,
                           'mid': mids})   # 11/25: tx = texture number, mid = the AMO material id
    return {'nodes': [[i, nodes[i][0], *[round(c, 2) for c in world[i]]] for i in sorted(nodes)], 'meshes': meshes,
            'bones': [[i, nodes[i][0], nodes[i][4], *[round(c, 3) for c in nodes[i][1]], *[round(c, 5) for c in nodes[i][2]],
                       *[round(c, 4) for c in nodes[i][3]]] for i in sorted(nodes)]}


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    with Iso(str(ISO)) as iso:
        f = iso.opener('NETBIO00.DAT')
        top = {n: (o, s) for n, o, s in parse_afs(f, 0)}
        ents = {n: (o, s) for n, o, s in parse_afs(f, top['romdata.afs'][0])}
        for fn, (key, name) in WANT.items():
            o, s = ents[fn]; f.seek(o)
            m = parse(f.read(s))
            m['meshes'] = [{k: x[k] for k in ('v', 'e', 'w', 'f', 'c', 'table')} for x in m['meshes']]   # the collision viewer's keys
            split_zombie(m, fn.split('.')[0].lower())   # 12/11: kevin/alyssa lose the zombie-eye strip too
            ys = [m['meshes'][k]['v'][i + 1] for k in range(len(m['meshes'])) for i in range(0, len(m['meshes'][k]['v']), 3)]
            doc = {'key': key, 'name': name, 'source': f'File 2 disc, NETBIO00.DAT > romdata.afs > {fn}',
                   'height': round(max(ys) / 10, 1), **m}
            (OUT / f'{key}.json').write_text(json.dumps(doc, separators=(',', ':')), encoding='utf-8', newline='\n')
            nv = sum(len(x['v']) // 3 for x in m['meshes']); ne = sum(len(x['e']) // 2 for x in m['meshes'])
            print(f'{key:<7} {fn:<11} {len(m["nodes"]):>3} bones {len(m["meshes"])} meshes {nv:>5} vertices {ne:>5} edges '
                  f'height {doc["height"]} cm  {(OUT / (key + ".json")).stat().st_size // 1000} KB')


ISOS = [(str(n), _disc.iso_path(n, 'jp')) for n in (2, 1) if _disc.iso_path(n, 'jp').is_file()]   # pack3d: one file is enough
ALL = OUT / 'all'
PICK = re.compile(r'(P\d\d_\d\d|E\d\d_\d\d)\.nbd$', re.I)
# --npc (11/21, Motion Lab v1.4): the in-play NPC models N## / N1## / N2## into models/extra/ instead,
# git-ignored (regenerated; the high-detail and NPC families together add about 300 MB).
if '--npc' in sys.argv:
    PICK = re.compile(r'N\d+\.nbd$', re.I)
    ALL = OUT / 'extra'
# --hd (11/21, scene player v1.0): the high-detail cutscene rigs HP## / HN## / HE##_##, to models/extra/hd/.
if '--hd' in sys.argv:
    PICK = re.compile(r'(HP\d\d|HN\d+|HE\d\d_\d\d)\.nbd$', re.I)
    ALL = OUT / 'extra' / 'hd'


def main_all():
    """Every survivor (Pcc_vv) and enemy (Ett_vv) model on both discs -> models/all/<key>.json.

    Key is the file stem in lower case (p05_01, e01_00). File 2's copy is the one written; a File 1
    file with the same name and different bytes is written as <key>.f1.json. index.json lists every
    file with its discs, bone count and what failed. Edges and the joint table are left out (the
    Motion Lab rebuilds edges from the faces)."""
    global TEX_OUT
    ALL.mkdir(parents=True, exist_ok=True)
    TEX_OUT = ALL / 'tex'; TEX_OUT.mkdir(exist_ok=True)
    index, got = {}, {}
    for disc, iso_path in ISOS:
        with Iso(str(iso_path)) as iso:
            f = iso.opener('NETBIO00.DAT')
            top = {n: (o, s) for n, o, s in parse_afs(f, 0)}
            for fn, o, s in parse_afs(f, top['romdata.afs'][0]):
                if not PICK.match(fn):
                    continue
                f.seek(o); d = f.read(s); h = hashlib.md5(d).hexdigest()
                stem = fn.rsplit('.', 1)[0].lower()
                if stem in got and got[stem] == h:
                    index[stem]['discs'].append(disc); continue
                key = stem if stem not in got else stem + '.f' + disc
                got.setdefault(stem, h)
                rec = {'file': fn, 'discs': [disc]}
                try:
                    m = parse(d)
                except Exception as e:   # noqa: BLE001  (record it, keep going)
                    rec['error'] = f'{type(e).__name__}: {e}'; index[key] = rec; continue
                ys = [x['v'][i + 1] for x in m['meshes'] for i in range(0, len(x['v']), 3)]
                doc = {'key': key, 'source': f'File {disc} disc, NETBIO00.DAT > romdata.afs > {fn}',
                       'height': round(max(ys) / 10, 1) if ys else 0, 'bones': m['bones'], 'nodes': m['nodes'],
                       'meshes': [{k: x[k] for k in ('v', 'w', 'f', 'c', 'uv', 'tx', 'w4')} for x in m['meshes']]}
                rigid_local(doc)
                rigid_shift(doc, key.split('.')[0])
                split_zombie(doc, key.split('.')[0])
                doc['tex'] = tex_png(d)
                if TEX_NOTES:
                    doc['tex_notes'] = list(TEX_NOTES); rec['tex_notes'] = list(TEX_NOTES)
                (ALL / f'{key}.json').write_text(json.dumps(doc, separators=(',', ':')), encoding='utf-8', newline='\n')
                rec.update(bones=len(m['bones']), meshes=len(doc['meshes']), zmeshes=len(doc.get('zmeshes', [])), vertices=len(ys), height=doc['height'],
                           rotated_bind=any(any(abs(c) > 1e-6 for c in b[6:9]) for b in m['bones']),
                           scaled=any(any(abs(c - 1) > 1e-4 for c in b[9:12]) for b in m['bones']))
                index[key] = rec
    (ALL / 'index.json').write_text(json.dumps(index, indent=1), encoding='utf-8', newline='\n')
    bad = {k: v for k, v in index.items() if 'error' in v}
    print(f'{len(index)} models, {len(bad)} failed, {sum(1 for v in index.values() if "tex_notes" in v)} with a grey texture')
    for k, v in bad.items():
        print('  FAIL', k, v['error'])


if __name__ == '__main__':
    main_all() if ('--all' in sys.argv or '--npc' in sys.argv or '--hd' in sys.argv) else main()
