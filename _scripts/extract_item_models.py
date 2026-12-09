#!/usr/bin/env python3
"""Each scenario's item models off the disc, named by item, with how an item sits at its spawn point.

    py _scripts/extract_item_models.py            -> extracted_data/item-models.json
                                                     + extracted_data/models/items/tex/*.png
    py _scripts/check_item_models.py              the checks (floor, lean, named sizes; see _docs/item-models.md)

WHICH MESH IS WHICH ITEM (DISC, read 11/21, every scenario on both discs)
  Every scenario archive holds OBJS<sc>.NBD (the developers' path IT\\OBJS##). It parses with
  extract_models.parse. Its AHI skeleton is one small tree per item: a root node (parent -1) and one
  to three children. The root's +0x44 field (the "group" the character models use for motion parts)
  holds the item id, the same id as the spawn tables, item0xx.dat and item_names.json (0 Handgun,
  13 Hunting Rifle, 300 Green Herb, 14001 Elephant Key ...). The AMO holds exactly one mesh per root,
  in the same order, and each mesh's joint table is as long as its root has children (the Handgun's
  slide and parts: 3, a herb: 1). Both counts are asserted for all 17 scenarios. No AHI node carries
  a mesh index (+0x40 is -1 throughout), so the order is the link.

HOW AN ITEM SITS AT ITS SPAWN POINT (DISC, File 2 2.DAT; the same code found in File 1 GAME.BIN)
  item0xx.dat placement records (36 bytes, extract_spawn_positions.py) are read by 0x566110, which
  copies them into the 0x3C-byte item slots at 0x397B40:
      rec +0x04 x y z      -> slot +0x08      position (world units = cm, y up)
      rec +0x10 s16        -> slot +0x14      TILT
      rec +0x12 s16        -> slot +0x16      YAW
      rec +0x14 u8, +0x15 u8 -> slot +0x2C, +0x2D
      rec +0x16 u16        -> slot +0x2E
      rec +0x18 x2 y2 z2   -> slot +0x30
  The item object is built by 0x5653E0: position -> obj +0x200, slot +0x14 -> obj +0x220, slot +0x16 ->
  obj +0x21E; obj +0x21C is zeroed when the object is made (0x5650AC) and scale set to 1.0. The draw
  (0x5676A8) turns obj +0x21C, +0x21E, +0x220 into radians (u16 x 360/65536 degrees, 0x191D30) and
  hands them as (x, y, z) to 0x190250, which starts from identity and rotates about X, then Z, then Y.
  So an item has no X rotation; it is tilted about its own Z by TILT, then turned about Y by YAW.
  Scenario-placed slots are made by 0x5658D0 with slot +3 = 1, and for those the spawn raises the
  object by the item's LIFT (a float per item definition, the block's second table, -> 0x75CEF0):
  the distance from the model's origin to its underside (Green Herb 19.87 against its mesh's -20.1 cm
  bottom, First Aid Spray 10.73 against -10.9, Handgun 2.0 against -1.3).
  Slots made with slot +3 = 0 (0x566330, 0x566900; not the scenario's own placements, likely dropped
  items) instead look up a stand-up angle in a small table (File 2 0x730390, 4 columns; File 1
  0x6EF3A0, 7 columns), row = slot +0x2D, column = the item definition's +0x0C (0 small, 1 one-handed
  long, 2 two-handed long). A non-zero entry replaces the tilt and is not lifted; obj +0x218 then gets
  the per-kind length (the block's third table, column = definition +0x0D), which only places the
  pickup sparkle at the item's far end (0x566470). Written out under drop_stand; not needed for spawns.

SIGN CONVENTION (INFERRED, see _docs/item-models.md)
  world = (x, y + lift, z) + Ry(yaw) . Rz(tilt) . v   in ordinary right-handed matrices, Ry(a) mapping +z to
  (sin a, 0, cos a). These are libvu0's RotMatrixY / RotMatrixZ, and the same Ry the project's figures already
  use for facing (wire map, motions). Floor test: the Hunting Rifle, at its three leaning points on Wild Things
  (tilts -70, -75, -111 degrees), lands its butt 1.3 to 1.6 cm from the floor under this rule and 27 to 28 cm
  under it with the tilt negated. Yaw: at the 121 tilted points whose second point is 15 cm or more away, the
  upper end leans away from that point at 71, toward it at 30 (the other yaw sign: 41 / 42, no signal).
  Not explained: the pickup-sparkle formula (0x566470) reads as the opposite tilt sign. Wall-contact tests
  (collision and room models) were inconclusive.

Output extracted_data/item-models.json:
  meshes: {hash: {v: [x,y,z,...] mm model space, f: triangles, c: colour per triangle (opaque texels
           averaged, times the material tint), uv per vertex, m: material per triangle (index into mat),
           mat: [[png name in models/items/tex/ or null, [r,g,b] tint 0-1]], ext: [[minx,maxx],[miny,maxy],
           [minz,maxz]] cm, nodes: child bones' bind offsets}}
  scenarios: {sid: {level, file, items: {item_id: {name, mesh, lift, hold, kind, from?}},
              (from = the item whose mesh it borrows, recoloured: File 2 objS##.mat, see recolour())
              kind_len, points: [[yaw, tilt, b14, b15] | null per spawn point], open: [...]}}
  drop_stand: the two stand-up tables.
"""
import os
import hashlib, json, math, struct, sys
from pathlib import Path

ROOT = Path(os.environ.get('OB_ROOT') or Path(__file__).resolve().parent.parent)   # OB_ROOT: the bridge's 3D-pack workspace (pack3d.py)
sys.path.insert(0, str(ROOT / '_scripts'))
import disc                      # noqa: E402
import extract_models as em      # noqa: E402
from iso9660 import Iso          # noqa: E402

OUT = ROOT / 'extracted_data' / 'item-models.json'
TEX = ROOT / 'extracted_data' / 'models' / 'items' / 'tex'
NAMES = {int(k): v['name'] for k, v in json.loads(
    (ROOT / 'extracted_data/item-tables/item_names.json').read_text(encoding='utf-8')).items()}
SPAWN = json.loads((ROOT / 'extracted_data/spawn-positions.json').read_text(encoding='utf-8'))
LEVELS = {'001': 'Outbreak', '002': 'Hellfire', '028': 'The Hive', '035': 'Below Freezing Point',
          '041': 'Decisions, Decisions', '006': 'End of the Road', '010': 'Underbelly', '015': 'Desperate Times',
          '026': 'Flashback', '040': 'Wild Things', '020': 'Training Grounds', '021': 'Showdown 1',
          '022': 'Showdown 2', '023': 'Showdown 3', '027': 'Elimination 3', '029': 'Elimination 1',
          '030': 'Elimination 2'}
ISO1 = disc.iso_path(1, 'jp')
ISO2 = disc.iso_path(2, 'jp')
# stand-up tables (runtime address, load base, columns), see the docstring
DROP = {'File 1': ('PROG/GAME.BIN', ISO1, 0x6EF3A0, 0x540000, 7),
        'File 2': ('BIN/2.DAT', ISO2, 0x730390, 0x543000, 4)}
COLS = 3   # definition +0x0C only takes 0, 1, 2 (checked over all 17 item0xx.dat)


def ahi_roots(d):
    """AHI nodes as (id, parent, group) in file order; roots are parent -1."""
    a_off, a_size, _ = struct.unpack_from('<III', d, 2 * 16 + 4)
    p, out = a_off, []
    while p + 12 <= a_off + a_size:
        t, c, s = struct.unpack_from('<III', d, p)
        if t in (0x40000001, 0x40000002, 0x40000003) and s >= 12:
            nid, par = struct.unpack_from('<2i', d, p + 12)
            mesh, grp = struct.unpack_from('<2i', d, p + 12 + 0x40)
            tr = struct.unpack_from('<3f', d, p + 12 + 0x30)
            out.append((nid, par, grp, mesh, tr)); p += s
        else:
            p += 4
    return out


def item_block(d):
    """The item-definition block inside item0xx.dat: {3, count, n_combo, n_kind, offsets...}."""
    for o in range(0, len(d) - 32, 4):
        v, c, n2, n1, a, b, e, f = struct.unpack_from('<8I', d, o)
        if v == 3 and 0 < c < 300 and a == 0x20 and b == 0x20 + 24 * c:
            defs = {}
            for i in range(c):
                r = d[o + a + 24 * i:o + a + 24 * i + 24]
                iid = struct.unpack_from('<H', r, 0x12)[0]
                defs[iid] = {'hold': r[0x0C], 'kind': r[0x0D], 'wp': r[0x0E], 'atk': r[0x0F],
                             'lift': round(struct.unpack_from('<f', d, o + b + 4 * i)[0], 2)}
            kl = [round(x, 2) for x in struct.unpack_from(f'<{n1}f', d, o + e)] if e else []
            return o, defs, kl
    raise ValueError('no item-definition block')


def drop_tables():
    out = {}
    for disc_name, (path, iso, addr, base, cols) in DROP.items():
        if not Path(iso).is_file():   # pack3d.py: a player with one of the two discs
            continue
        with Iso(str(iso)) as i:
            d = i.read(path)
        rows = [[x & 0xFFFF for x in struct.unpack_from(f'<{cols}I', d, addr - base + 4 * cols * r)[:COLS]]
                for r in range(8)]
        out[disc_name] = {'source': f'{path} at runtime 0x{addr:X}', 'rows': rows}
    return out


JOINTS = {True: 0, False: 0}


def amo_lists(d):
    """The AMO's material list (chunk type 9) and texture-reference list (chunk type 10), one child each per
    material. DISC 11/21: a type-10 child opens with u32 texture number, then the texture's width and height;
    a type-9 child holds f32 colours from +0x0C: ambient rgba, diffuse rgba, specular rgba, then power.
    The item files carry 48-99 materials over 11-16 textures (Wild Things 78 over 14), so a material id is
    not a texture number here; on the character models the type-10 list is the identity, which is why
    extract_models could take 'material n = texture n'. Returns (texture per material, diffuse rgb per
    material)."""
    hdr = lambda o: struct.unpack_from('<HHII', d, o)
    o = struct.unpack_from('<I', d, 16 + 4)[0]
    p, out = o + 12, {}
    while p + 12 <= o + hdr(o)[3]:
        c = hdr(p)
        if c[0] in (9, 10):
            q, lst = p + 12, []
            while q + 12 <= p + c[3]:
                lst.append(q); q += hdr(q)[3]
            out[c[0]] = lst
        p += c[3]
    # DISC 11/25 (both ELFs, File 1 0x1d578c / File 2 0x1d951c `lw a1,0x100(s2)`): a material picks its texture
    # through a slot number at material data +0x100 into the type-10 list; several materials can share a slot,
    # so indexing type 10 by material id drifts (File 1 Blue Herb drew from the box sheet). See mips-re-notes.
    tex10 = [struct.unpack_from('<I', d, q + 12)[0] for q in out[10]]
    refs = [tex10[struct.unpack_from('<I', d, q + 12 + 0x100)[0]] for q in out[9]]
    tint = [struct.unpack_from('<3f', d, q + 12 + 16) for q in out[9]]
    return refs, tint


def tex_refs(d):
    return amo_lists(d)[0]


def sample(pix, t, u, v):
    w, h, px = pix[t]
    return px[int((v % 1.0) * h) % h * w + int((u % 1.0) * w) % w]


# barycentric points sampled per triangle for its colour
BARY = [(1, 0, 0), (0, 1, 0), (0, 0, 1), (1 / 3, 1 / 3, 1 / 3), (.6, .2, .2), (.2, .6, .2), (.2, .2, .6),
        (.5, .5, 0), (0, .5, .5), (.5, 0, .5)]


def rgba_textures(names):
    try:
        from PIL import Image
    except ImportError:   # the packaged bridge (pack3d.py) carries no Pillow
        from minipil import Image
    out = []
    for n in names:
        if not n:
            out.append(None); continue
        im = Image.open(TEX / n).convert('RGBA')
        out.append((im.width, im.height, list(im.get_flattened_data()) if hasattr(im, 'get_flattened_data') else list(im.getdata())))
    return out


def s16(u):
    return u - 65536 if u >= 32768 else u


def recolour(sid, built, meshes, items, opened, defs):
    """File 2 only: items drawn with another item's mesh and their own colours (objS##.mat in romdata.afs;
    DISC 11/25, see extract_item_material_variants.py). Blue Herb 301 and Red Herb 302 are the Green Herb
    mesh with new leaf colours. Override j replaces the mesh's j-th material (taken in material-id order;
    INFERRED, exact for the herbs, whose override 0 repeats the stem). Only the diffuse colour is used,
    normalised the same way as a stored material."""
    import extract_item_material_variants as imv
    if disc.SCENARIOS[sid] != 2:
        return
    _, ent = imv.romdata(2)
    key = f'objs{sid[1:]}.mat'
    if key not in ent:
        return
    nm, off, size = ent[key]
    f = disc._netbio(2)
    f.seek(off)
    for iid, mdl, ov in imv.parse_mat(f.read(size)):
        grp, h, rec, raw = built[mdl]
        if grp == iid or str(iid) in items or iid not in NAMES:
            continue
        tints = [m[1] for m in rec['mat']]
        for j, o in enumerate(ov[:len(tints)]):
            d = o['diffuse'][:3]; mx = max(d) or 1
            tints[j] = [round(x / mx, 3) for x in d]
        if len(ov) > len(tints):
            opened.append({'item': iid, 'name': NAMES[iid], 'why': f'{len(ov)} colour overrides for a {len(tints)}-material mesh: extra ignored'})
        if tints != [m[1] for m in rec['mat']]:
            new = dict(rec, mat=[[m[0], tints[i]] for i, m in enumerate(rec['mat'])])
            new['c'] = [0x9A9A9A if r is None else sum(min(255, round(r[q] * tints[rec['m'][ti]][q])) << (16 - 8 * q) for q in range(3))
                        for ti, r in enumerate(raw)]
            h = hashlib.md5(json.dumps(new, separators=(',', ':')).encode()).hexdigest()[:12]
            meshes.setdefault(h, new)
        df = defs.get(iid)
        items[str(iid)] = {'name': NAMES[iid], 'mesh': h, 'from': grp,
                           **({'lift': df['lift'], 'hold': df['hold'], 'kind': df['kind']} if df else
                              {'lift': None, 'note': 'no definition record in this scenario'})}


def main():
    TEX.mkdir(parents=True, exist_ok=True)
    em.TEX_OUT = TEX
    meshes, scen = {}, {}
    for sid in disc.scenarios():
        name = f'OBJS{sid[1:]}.NBD'
        d = disc.read(sid, name)
        m = em.parse(d)
        tex = em.tex_png(d)
        t_off, _, t_count = struct.unpack_from('<III', d, 4)
        pix = rgba_textures(tex)
        refs, tint = amo_lists(d)
        assert max(refs) < t_count, (sid, 'texture reference out of range')
        nodes = ahi_roots(d)
        roots = [n for n in nodes if n[1] == -1]
        kids = {}
        cur = None
        for n in nodes:
            if n[1] == -1:
                cur = n[0]; kids[cur] = []
            else:
                kids[cur].append(n)
        assert len(roots) == len(m['meshes']), (sid, len(roots), len(m['meshes']))
        assert all(n[3] == -1 for n in nodes), (sid, 'a node carries a mesh index')
        _, defs, kind_len = item_block(disc.read(sid, f'item{sid}.dat'))
        items, opened, built = {}, [], []
        for k, (nid, _, grp, _, _) in enumerate(roots):
            me = m['meshes'][k]
            # joints used never exceed the root's children (an unweighted mesh has an empty table)
            assert len(me['table']) <= len(kids[nid]), (sid, grp, len(me['table']), len(kids[nid]))
            JOINTS[len(me['table']) == len(kids[nid])] += 1
            # me['mid'] holds material ids: texture refs[mat], colour = texture x the material's diffuse tint,
            # normalised so its brightest channel is 1 (most materials are a neutral 0.95 grey; the herb leaves
            # are 0.5 1.0 0.5 over a grey leaf picture). INFERRED 11/21 from renders.
            mats = sorted(set(me['mid']))
            loc = {t: i for i, t in enumerate(mats)}
            v, uv = me['v'], me['uv']
            mat_out, cols, unres, raw = [], [], [], []
            for t in mats:
                if t < len(refs):
                    tn = tint[t]; mx = max(tn) or 1
                    mat_out.append([tex[refs[t]], [round(x / mx, 3) for x in tn]])
                else:
                    mat_out.append([None, [1, 1, 1]]); unres.append(t)
            for ti, t in enumerate(me['mid']):
                tri = me['f'][3 * ti:3 * ti + 3]
                if t >= len(refs) or not uv or pix[refs[t]] is None:
                    cols.append(0x9A9A9A); raw.append(None); continue
                acc, n, allc = [0, 0, 0], 0, [0, 0, 0]
                for b3 in BARY:
                    u = sum(b3[j] * uv[2 * tri[j]] for j in range(3)); w = sum(b3[j] * uv[2 * tri[j] + 1] for j in range(3))
                    c = sample(pix, refs[t], u, w)
                    allc = [allc[j] + c[j] for j in range(3)]
                    if c[3] >= 128:
                        acc = [acc[j] + c[j] for j in range(3)]; n += 1
                rgb = [x / n for x in acc] if n else [x / len(BARY) for x in allc]
                raw.append(rgb)
                tn = mat_out[loc[t]][1]
                cols.append(sum(min(255, round(rgb[j] * tn[j])) << (16 - 8 * j) for j in range(3)))
            rec = {'v': v, 'f': me['f'], 'c': cols, 'uv': uv, 'm': [loc[t] for t in me['mid']], 'mat': mat_out,
                   'ext': [[round(min(v[q::3]) / 10, 1), round(max(v[q::3]) / 10, 1)] for q in range(3)],
                   'nodes': [[round(c, 2) for c in n[4]] for n in kids[nid]]}
            h = hashlib.md5(json.dumps(rec, separators=(',', ':')).encode()).hexdigest()[:12]
            # 12/01 (guide v15.30, the guns' moving parts): per vertex its strongest joint, as an index into the mesh's
            # joint table (= the root's child, whose bind offset is nodes[j]). Only for meshes with more than one joint.
            # Added after the hash, so mesh keys stay what they were. wp##.wmd part p moves joint p
            # (extract_weapon_parts.py; INFERRED, strong: shapes and pivots, _docs/held-weapons.md "Moving parts").
            T = me['table']
            if len(T) > 1 and me['w']:
                rec['j'] = [T.index(me['w'][4 * i]) if me['w'][4 * i] in T else 0 for i in range(len(v) // 3)]
            meshes.setdefault(h, rec)
            built.append((grp, h, rec, raw))
            if grp not in NAMES:
                opened.append({'mesh': h, 'group': grp, 'why': 'group is not a known item id'})
                continue
            df = defs.get(grp)
            if unres:
                opened.append({'mesh': h, 'item': grp, 'name': NAMES[grp],
                               'why': f'materials {unres} run past the {len(refs)}-entry material list: drawn untextured grey'})
            items[str(grp)] = {'name': NAMES[grp], 'mesh': h,
                               **({'lift': df['lift'], 'hold': df['hold'], 'kind': df['kind']} if df else
                                  {'lift': None, 'note': 'no definition record in this scenario'})}
        recolour(sid, built, meshes, items, opened, defs)
        pts = []
        for q in SPAWN[sid]['points']:
            if not q:
                pts.append(None); continue
            f1, f2 = q['flags']
            pts.append([s16(f1 >> 16), s16(f1 & 0xFFFF), f2 & 0xFF, (f2 >> 8) & 0xFF])
        scen[sid] = {'level': LEVELS[sid], 'file': disc.source(sid, name), 'items': items,
                     'kind_len': kind_len, 'points': pts, 'open': opened}
        print(f'{sid} {LEVELS[sid]:<22} {len(items):>3} items  {len(opened)} open')
    doc = {
        '_what': 'Each scenario\'s item models (OBJS<sc>.NBD) named by item id, and how an item sits at its spawn point.',
        '_source': 'Both discs. Scenario archives (OBJS<sc>.NBD, item<sc>.dat); File 2 BIN/2.DAT and File 1 PROG/GAME.BIN for the code. '
                   'Script _scripts/extract_item_models.py; write-up _docs/item-models.md.',
        '_evidence': {
            'mesh_to_item': 'DISC. AHI root node +0x44 = item id; one mesh per root in the same order; joint table length = root children; asserted on all 17 scenarios.',
            'yaw_tilt': 'DISC. Placement +0x12 = yaw, +0x10 = tilt about the model Z, no X rotation, order X then Z then Y (0x566110, 0x5653E0, 0x5676A8, 0x190250).',
            'lift': 'DISC. Scenario-placed items are raised by the per-item lift (item-definition block second table, 0x75CEF0).',
            'sign': 'INFERRED. libvu0 matrix convention, the same Ry the figures use; the rifle floor test (3 of 3 points within 2 cm) fixes the tilt sign. The sparkle formula disagrees and is unexplained.',
            'second_point': 'OPEN. x2 y2 z2 and +0x16 are copied with the slot; no reader found. y2 is a floor height wherever checked, and leaning items lean away from it: INFERRED to be the approach side.',
            'b14_b15': 'PARTLY. +0x15 is the row of the stand-up table, used only for slots the scenario did not place; +0x14 has no reader found.'},
        'orient': {
            'units': 'world units are cm, y up; mesh v is mm in model space; angles are signed 16-bit, 65536 = 360 degrees',
            'rule': 'world = (x, y + lift, z) + Ry(yaw) . Rz(tilt) . v_cm, with Ry(a) = [[cos a, 0, sin a], [0, 1, 0], [-sin a, 0, cos a]] '
                    'and Rz(a) = [[cos a, -sin a, 0], [sin a, cos a, 0], [0, 0, 1]]. points[pt] = [yaw, tilt, b14, b15]; x y z from spawn-positions.json.',
            'three_js': 'mesh.position.set(x, y + lift, z); mesh.rotation.order = "YZX"; mesh.rotation.set(0, yaw*2*PI/65536, tilt*2*PI/65536) (game axes; flip z on screen as the wire map does)',
            'spawn_only': 'Scenario-placed items always use the record tilt and the lift. drop_stand applies only to slots the scenario did not place.'},
        'drop_stand': drop_tables(),
        'meshes': meshes,
        'scenarios': scen}
    OUT.write_text(json.dumps(doc, separators=(',', ':')), encoding='utf-8', newline='\n')
    print('joint table = children:', JOINTS)
    print(f'{len(meshes)} distinct meshes, {OUT.stat().st_size // 1000} KB, {len(list(TEX.glob("*.png")))} textures')


if __name__ == '__main__':
    main()
