#!/usr/bin/env python3
""""Dorothy", Flashback's plant boss, as Motion Lab figures cut from the Intensive care unit's room model.

Why a room model: enemy type 51 is the boss's HP and hit box, and its only model, E51_00, is a 1 m
wooden crate with no motions. The bulb the players fight is drawn by the room itself: the ICU
(r026 room 16) ships three room variants, and the plant is part of each (_docs/dorothy.md).

    variant 00  r0261600.nbd  the closed bulb                 before the fight (inferred)
    variant 01  r0261601.nbd  the bulb with its slit open     set by r026.evb 0x1988 with cutscene 42
                                                              and enemy group 8: the fight (disc)
    variant 02  r0261602.nbd  burst open, tendrils out        not set by the level script (a second
                                                              handler, _docs/collision-flags.md);
                                                              after the fight (inferred)

The plant is picked out of each room model by its textures (checked by eye 12/08 on the renders in
_local/dorothy/): the bulb skins r026_050/051/052 (closed), 116 (slit), 117/118/119 (burst), the
seeds inside (902), the strands (120), the floor roots (060) and the stalk into the ceiling (066);
plus, from the vine texture 067, only the pieces over 1 m in every direction (the burst state's
tendrils; the thin 067 pieces are the room's hanging vines). Nothing else of the room is kept.

Output: extracted_data/models/all/r02616NN.json in the shape extract_models.py writes (v in mm, one
root bone, per-face texture index into `tex`, textures as PNG in models/all/tex/ named by hash), so
build_motion_lab.py and the hero renderer read them like any creature model. Origin: the bulb's
centre on the room floor (x 8991, z 5743, floor y -500 cm), so the figure stands at 0.

The disc has no motion for the bulb. What moves in play is the room swapping variants.

    py _scripts/extract_dorothy_figure.py
"""
import hashlib
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import disc  # noqa: E402
import tim2  # noqa: E402
from extract_room_models import parse_room, triangles, material_of, texture_name, scenario_textures, xf  # noqa: E402

ROOT = Path(os.environ.get('OB_ROOT') or Path(__file__).resolve().parent.parent)   # OB_ROOT: the bridge's 3D-pack workspace (pack3d.py)
ALL = ROOT / 'extracted_data' / 'models' / 'all'
SID = '026'
VARIANTS = ['r0261600.nbd', 'r0261601.nbd', 'r0261602.nbd']
PLANT = {f'r026_{n}.sld' for n in ('050', '051', '052', '116', '117', '118', '119', '120', '902', '060', '066')}
VINE = 'r026_067.sld'
ORIGIN = (8991.0, -500.0, 5743.0)   # bulb mesh centre (x, z) on the ICU floor (door hinge y -500)


def save_png(im):
    """The texture as a PNG in models/all/tex/, named by the hash of its pixels; returns the name."""
    raw = im.tobytes()
    name = hashlib.md5(raw + repr(im.size).encode()).hexdigest()[:16] + '.png'
    p = ALL / 'tex' / name
    if not p.exists():
        im.save(p, optimize=True)
    return name


def figure(fn, sld, texcache):
    r = parse_room(disc.read(SID, fn))
    tex, txi = [], {}
    meshes, kept = [], []
    for si, st in enumerate(r['sets']):
        for node, mi, R, T in st['placed']:
            me = st['meshes'][mi]
            tris = list(triangles(me))
            names = {texture_name(r, st, material_of(me, s), sld) for s, *_ in tris}
            P = [xf(R, T, v) for v in me['pos']]
            lo = [min(p[q] for p in P) for q in range(3)]; hi = [max(p[q] for p in P) for q in range(3)]
            size = [hi[q] - lo[q] for q in range(3)]
            if not names or None in names or len(tris) < 3:     # r0261600 set 0 mesh 1: a 2-triangle decal off to the side
                continue
            if not (names <= PLANT or (names == {VINE} and min(size) > 100)):
                continue
            kept.append((si, mi, len(tris), sorted(n[5:8] for n in names)))
            v = [round((p[q] - ORIGIN[q]) * 10) for p in P for q in range(3)]
            uv = [round(x, 4) for q in (me['uv'] or [(0.0, 0.0)] * len(P)) for x in q]
            f, txs, cols = [], [], []
            for s, a, b, c in tris:
                name = texture_name(r, st, material_of(me, s), sld)
                if name not in txi:
                    if name not in texcache:
                        texcache[name] = save_png(tim2.decode_tex(disc.read(SID, name))[0].convert('RGBA'))
                    txi[name] = len(tex); tex.append(texcache[name])
                f += [a, b, c]; txs.append(txi[name])
                col = [sum(me['col'][k][j] for k in (a, b, c)) / 3 for j in range(3)] if me['col'] else [128] * 3
                cols.append(sum(min(255, round(col[j])) << (16 - 8 * j) for j in range(3)))
            n = len(P)
            meshes.append({'v': v, 'w': [0, 255, -1, 0] * n, 'f': f, 'c': cols, 'uv': uv, 'tx': txs,
                           'w4': [[0, 255]] * n})
    ys = [m['v'][i + 1] for m in meshes for i in range(0, len(m['v']), 3)]
    key = fn[:-4].lower()
    doc = {'key': key, 'source': f'File 2 disc, NETBIO00.DAT > r026.afs > {fn} (Intensive care unit room model, '
                                 f'the plant pieces only)',
           'height': round(max(ys) / 10, 1), 'bones': [[0, -1, 0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 1.0, 1.0, 1.0]],
           'nodes': [[0, -1, 0.0, 0.0, 0.0]], 'meshes': meshes, 'tex': tex}
    (ALL / f'{key}.json').write_text(json.dumps(doc, separators=(',', ':')), encoding='utf-8', newline='\n')
    print(f'{key}: {len(meshes)} pieces, {sum(len(m["f"]) // 3 for m in meshes)} triangles, '
          f'{len(tex)} textures, {doc["height"]} cm tall')
    for k in kept:
        print('   set %d mesh %d  %d tri  %s' % k)


def main():
    (ALL / 'tex').mkdir(parents=True, exist_ok=True)
    sld, cache = scenario_textures(SID), {}
    for fn in VARIANTS:
        figure(fn, sld, cache)


if __name__ == '__main__':
    main()
