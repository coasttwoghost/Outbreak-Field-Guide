#!/usr/bin/env python3
"""The game's weapon effects, per scenario, off the disc: models, texture pages and keys (2026-11-30, game-effects).

Each scenario loads its own effect bank: EF##.NBD (the models, one AHI root per effect id, its children the
meshes; five or six 256x256 8-bit texture pages) and efdata##.bin (per effect id the random variants, per variant
the lifetime and per part the scale / rotation / translation keys; per NBD material a transparency track). Format
and evidence: _docs/weapon-effects-disc.md ("Sprites and models", "Effect keys", "Draw state"). Read straight from
the ISOs (disc.py); nothing is unpacked.

    py _scripts/extract_effects.py            -> extracted_data/effects/<sc>.json + extracted_data/effects/tex/p_<hash>.png

Only the effect ids the weapons, hits, explosions and the head burst spawn (WEAPON_FX) are written, with the meshes
and texture pages they use. Per scenario JSON:

    fx   {id: [variant, ...]}   variant = {life: frames (1/60 s), parts: [{mesh: index into meshes, ch: {channel: keys}}]}
         channel 0-2 scale x y z (x1.0), 3-5 rotation x y z (degrees), 6-8 translation x y z (cm); keys [[frame, value]],
         linear, clamped at both ends (DISC 0x5648E0)
    meshes [{p: [x y z cm ...], uv: [u v ...], f: [a b c ...], g: [[page, material, first triangle, triangles]]}]
    alpha  {material: [[frame, alpha]]}   alpha = 1 - value/16 (DISC 0x564560); a material without keys is opaque
    pages  [file name per texture page used (named by content hash, shared across scenarios), or null]

Part -> mesh: the part's child slot is the slot-th child of the effect's AHI root that carries a mesh, in file order
(INFERRED, checked by key-length agreement on the worked examples). Pages are RGBA with the PS2 alpha doubled
(0x80 = opaque).
"""
import hashlib, json, os, struct, sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = Path(os.environ.get('OB_ROOT') or HERE.parent)   # OB_ROOT: pack3d.py workspace
sys.path.insert(0, str(HERE))
import disc                      # noqa: E402
import extract_models as em      # noqa: E402
try:
    from PIL import Image
except ImportError:   # the packaged bridge (pack3d.py) carries no Pillow
    from minipil import Image

OUT = ROOT / 'extracted_data' / 'effects'

# What the weapon code spawns (weapon-effects-disc.md): muzzle 10-15, 17, 19; hits 0, 1, 42, 69, 102, 120, 121, 132;
# explosions 70, 75, 80; room hits 40, 43, 50; head burst 114, 115, floor splat 116, chunks 117; claymore 12 + 70.
WEAPON_FX = [0, 1, 10, 11, 12, 13, 14, 15, 17, 19, 40, 42, 43, 50, 69, 70, 75, 80, 96, 102, 114, 115, 116, 117,
             120, 121, 132, 143, 144,   # 143/144: the stun spark (guide v15.67, 2.DAT 0x5B22E0)
             41, 44, 45, 46, 47, 48, 49,   # the rest of the wall hits 40-49 (guide v15.74: drawn from the bridge's live `fx` rows)
             16, 22, 25, 65]   # guide v15.78: the Grenade Launcher's shot (12/11 EotR run, `fx` rows): burst trail 16, 65, shell 25, acid 22


def pages(d):
    ents = {d[k * 16:k * 16 + 3]: struct.unpack_from('<III', d, k * 16 + 4) for k in range(3)}
    off, _, count = ents[b'TEX']
    p, out = off, []
    for _ in range(count):
        n = struct.unpack_from('<I', d, p)[0]
        raw = em.lzss(d[p + 4:p + 4 + n])
        base = 128 if raw[5] == 1 else 16
        tot, cs, isz, hs, cc, fmt, mip, ct, it, w, h = struct.unpack_from('<IIIHHBBBBHH', raw, base)
        img = raw[base + hs:base + hs + isz]
        cl = raw[base + hs + isz:base + hs + isz + cs]
        pal = [tuple(cl[4 * i:4 * i + 4]) for i in range(cc)]
        if cc == 256 and not ct & 0x80:
            pal = [pal[(i & ~0x18) | ((i & 8) << 1) | ((i & 16) >> 1)] for i in range(256)]
        idx = img[:w * h] if it == 5 else bytes(x for b in img for x in (b & 15, b >> 4))[:w * h]
        im = Image.new('RGBA', (w, h))
        im.putdata([(r, g, b, min(255, a * 2)) for r, g, b, a in (pal[x] for x in idx)])
        out.append(im)
        p = (p + 4 + n + 3) & ~3
    return out


def forest(d):
    """effect id -> the meshes of its root's children, in file order (fx_export.ahi_forest)."""
    ents = {d[k * 16:k * 16 + 3]: struct.unpack_from('<III', d, k * 16 + 4) for k in range(3)}
    a_off, a_size, _ = ents[b'AHI']
    p, nodes = a_off, []
    while p + 12 <= a_off + a_size:
        t, c, s = struct.unpack_from('<III', d, p)
        if t in (0x40000001, 0x40000002, 0x40000003) and s >= 12:
            b = p + 12
            nid, par = struct.unpack_from('<2i', d, b)
            mesh, grp = struct.unpack_from('<2i', d, b + 0x40)
            nodes.append(dict(id=nid, parent=par, mesh=mesh, group=grp))
            p += s
        else:
            p += 4
    out = {}
    for r in (n for n in nodes if n['parent'] < 0):
        out[r['group']] = [k['mesh'] for k in nodes if k['parent'] == r['id'] and k['mesh'] >= 0]
    return out


def keys(d, B, off, n):
    return [struct.unpack_from('<hH', d, B + off + 4 * k) for k in range(n)]


def scale_of(cid, v):
    if cid <= 2 or 6 <= cid <= 8:
        return round(v / 16, 4)
    return round(v * 4 * 360 / 65536, 3)


def scenario(sc, event=False, ids=None, models_from=None):
    """event=True (12/19, cutscene audit row 14): the scenario's event-effect bank, DEF##.NBD + defdat##.bin, the bank the
    cutscenes' ev3 keys spawn from (every id they use is there, DISC); same format. Written to effects/event/<sc>.json
    with `ids` (default: every id the bank holds). models_from (12/23, off by default): read the models from that
    scenario's bank instead (Hellfire 002 has defdat02.bin and no DEF02.NBD; DEF01.NBD holds a root for every id its
    scenes call, but whether the game loads it there is not traced: File 1 0x1d4480 builds def%02d of the scenario and
    the retail path 0x1d1310 / 0x1d0960 is unread)."""
    nbd = disc.read(models_from or sc, f'{"DEF" if event else "EF"}{(models_from or sc)[1:]}.NBD')
    dat = disc.read(sc, f'{"defdat" if event else "efdata"}{sc[1:]}.bin')
    model = em.parse(nbd)
    fo = forest(nbd)
    pg = pages(nbd)
    B = 0x400
    mtab = struct.unpack_from('<I', dat, B + 4)[0]
    nmat = struct.unpack_from('<H', dat, B + 0x0E)[0]
    fx, meshes, mesh_ix, mats, used_pages = {}, [], {}, set(), set()

    def mesh(mi):
        if mi in mesh_ix:
            return mesh_ix[mi]
        m = model['meshes'][mi]
        nt = len(m['f']) // 3
        order = sorted(range(nt), key=lambda t: (m['tx'][t], m['mid'][t]))
        f, g = [], []
        for t in order:
            key = (m['tx'][t], m['mid'][t])
            if not g or (g[-1][0], g[-1][1]) != key:
                g.append([key[0], key[1], len(f) // 3, 0])
            g[-1][3] += 1
            f += m['f'][3 * t:3 * t + 3]
        for x in g:
            used_pages.add(x[0]); mats.add(x[1])
        meshes.append(dict(p=[round(v / 10, 2) for v in m['v']], uv=[round(x, 5) for x in m['uv']], f=f, g=g))
        mesh_ix[mi] = len(meshes) - 1
        return mesh_ix[mi]

    if event and ids is None:
        ids = [i for i in range(0x200) if dat[0x200 + i] not in (0, 255)]
    for eid in (ids if event else WEAPON_FX):
        first, count = dat[eid], dat[0x200 + eid]
        if not count or eid not in fo:
            continue
        kids = fo[eid]
        variants = []
        for r in range(first, first + count):
            po, _, _, nparts, _, _, life = struct.unpack_from('<IIIHHHH', dat, B + r * 0x14)
            parts = []
            for i in range(nparts):
                co, pe, slot, _, nch = struct.unpack_from('<IBBBB', dat, B + po + 8 * i)
                if slot >= len(kids):
                    parts.append(dict(mesh=None, ch={})); continue
                ch = {}
                for c in range(nch):
                    ko, kc, cid = struct.unpack_from('<IHH', dat, B + co + 8 * c)
                    if cid > 8:
                        continue
                    ch[str(cid)] = [[f, scale_of(cid, v)] for v, f in keys(dat, B, ko, kc)]
                parts.append(dict(mesh=mesh(kids[slot]), ch=ch))
            variants.append(dict(life=life, parts=parts))
        fx[str(eid)] = variants
    alpha = {}
    for m in sorted(mats):
        if m >= nmat:
            continue
        o, c, cid = struct.unpack_from('<IHH', dat, B + mtab + 8 * m)
        if c:
            alpha[str(m)] = [[f, round(1 - v / 16, 4)] for v, f in keys(dat, B, o, c)]
    (OUT / 'tex').mkdir(parents=True, exist_ok=True)
    names = []
    for k, im in enumerate(pg):
        if k in used_pages:   # named by content: most scenarios share their pages, so each is stored once
            h = hashlib.sha1(im.tobytes()).hexdigest()[:12]
            fn = f'p_{h}.png'
            if not (OUT / 'tex' / fn).is_file():
                im.save(OUT / 'tex' / fn, optimize=True)
            names.append(fn)
        else:
            names.append(None)
    doc = dict(_what=(f'Event effects of scenario {sc}: DEF{sc[1:]}.NBD + defdat{sc[1:]}.bin. ' if event else
                      f'Weapon effects of scenario {sc}: NETBIO00.DAT > r{sc}.afs > EF{sc[1:]}.NBD + efdata{sc[1:]}.bin. ')
                     + 'Built by _scripts/extract_effects.py; format in its docstring.',
               sc=sc, fx=fx, meshes=meshes, alpha=alpha, pages=names)
    dst = OUT / 'event' if event else OUT
    dst.mkdir(parents=True, exist_ok=True)
    (dst / f'{sc}.json').write_text(json.dumps(doc, separators=(',', ':')), encoding='utf-8')
    return doc


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    only = sys.argv[1].split(',') if len(sys.argv) > 1 else disc.scenarios()
    for sc in only:
        doc = scenario(sc)
        n = (OUT / f'{sc}.json').stat().st_size
        tex = sum((OUT / 'tex' / x).stat().st_size for x in doc['pages'] if x)
        print(f'{sc}: {len(doc["fx"])} effects ({",".join(sorted(doc["fx"], key=int))}), {len(doc["meshes"])} meshes, '
              f'{len(doc["alpha"])} alpha tracks, data {n / 1e3:.0f} KB, pages {tex / 1e3:.0f} KB')


if __name__ == '__main__':
    main()
