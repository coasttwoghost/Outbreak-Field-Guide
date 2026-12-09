#!/usr/bin/env python3
"""File 2's item recolour table: objS##.mat, one per scenario, in File 2 NETBIO00.DAT > romdata.afs.

    py _scripts/extract_item_material_variants.py   -> extracted_data/item-material-variants.json

WHY IT EXISTS (DISC, read 2026-11-25)
  On File 2 an item id does not need its own mesh in OBJS##.NBD. Blue Herb 301 and Red Herb 302 have
  none: they are drawn with the Green Herb's mesh and different leaf colours. The link is objS##.mat.

  Loader, SLPM_656.92 (File 2 ELF):
    0x1d7900  scenario item-model load. Builds "%s\\objs%02d.mat" (string at 0x247540, with the folder
              "data\\rom\\tex\\it" at 0x247550), reads it to the buffer at *0x3137fc (0x1d3390) and, if
              anything was read, calls 0x1da1f0 on it.
    0x1da1f0  u32 count at file +0 -> 0x3adf60. Entries of 8 bytes from file +0x10:
                  +0 s16 item id   -> 0x3ae024 + 4i
                  +2 u8  model     -> 0x3ae026 + 4i   (index of a root in OBJS##.NBD, file order)
                  +3 u8  n         -> 0x3ae027 + 4i   (material overrides, 0 = draw the model as stored)
                  +4 u32 offset    -> n records of 32 bytes from the file start
              Per override j it allocates a new material (0x1b1090), copies the model's j-th material
              (19 words, the 76-byte records at 0x4c4290) and writes the record's two RGBA quads into
              it: record +0x00..0x0C -> material +0x24..0x30, record +0x10..0x1C -> +0x04..0x10.
              The new material numbers are kept at 0x3ae1a4 + 0x80*i (32 slots).
  Draw, BIN/0.DAT (submain, base 0x343000):
    0x345610  item object -> model: finds obj +0x36 (item id) in the 0x3ae024 table, obj +0x242 = model.
    0x345710  item id -> table row.
    0x345770  draws the model; when the row's n (0x3ae027) is non-zero it binds the row's override
              materials (GS register 0x3a + j via 0x1aefd0) instead of the model's own.
  File 2 BIN/2.DAT 0x564fa0 creates the item object and passes the item id straight to 0x345610.

  The two quads match the NBD's own material layout (AMO chunk 9 child, f32 from +0x0C: ambient rgba,
  diffuse rgba, specular rgba, power): End of the Road's (006) Green Herb (model 33, materials 46, 47) stores
  ambient 0.05 / diffuse 0.95 grey for the stem and ambient 0.05 / diffuse 0.5 1.0 0.5 for the leaves,
  and the Blue Herb row's override 0 repeats the stem exactly. So quad 0 = ambient, quad 1 = diffuse.
  Specular and power are not overridden (they stay the base model's).

CROSS-DISC
  File 1's ELF (SLPM_654.28) has the "objS%02d" name but no "objs%02d.mat" string, and File 1's
  romdata.afs holds no objS*.mat. File 1 ships separate 300/301/302 meshes instead.

Output: {scenario: {source, rows: [{item, name, model, model_item, own_mesh, overrides: [{ambient, diffuse}]}]}}
  model_item = the item id of the NBD root the row points at; own_mesh = that id equals the row's.
"""
import os
import json, struct, sys
from pathlib import Path

ROOT = Path(os.environ.get('OB_ROOT') or Path(__file__).resolve().parent.parent)   # OB_ROOT: the bridge's 3D-pack workspace (pack3d.py)
sys.path.insert(0, str(ROOT / '_scripts'))
import disc                      # noqa: E402
import extract_item_models as eim  # noqa: E402

OUT = ROOT / 'extracted_data' / 'item-material-variants.json'
NAMES = {int(k): v['name'] for k, v in json.loads(
    (ROOT / 'extracted_data/item-tables/item_names.json').read_text(encoding='utf-8')).items()}


def romdata(n):
    f = disc._netbio(n)
    top = {nm.lower(): o for nm, o, s in disc.parse_afs(f, 0)}
    return f, {nm.lower(): (nm, o, s) for nm, o, s in disc.parse_afs(f, top['romdata.afs'])}


def parse_mat(d):
    n = struct.unpack_from('<I', d, 0)[0]
    rows = []
    for i in range(n):
        iid, mdl, cnt, off = struct.unpack_from('<hBBI', d, 0x10 + 8 * i)
        ov = []
        for j in range(cnt):
            q = struct.unpack_from('<8f', d, off + 32 * j)
            ov.append({'ambient': [round(x, 4) for x in q[:4]], 'diffuse': [round(x, 4) for x in q[4:]],
                       'file_off': off + 32 * j})
        rows.append((iid, mdl, ov))
    return rows


def main():
    f2, ent2 = romdata(2)
    _, ent1 = romdata(1)
    f1_mats = sorted(v[0] for k, v in ent1.items() if k.startswith('objs') and k.endswith('.mat'))
    doc = {'_about': 'File 2 item recolour rows (objS##.mat, romdata.afs). See the script docstring.',
           'file1_objs_mat_files': f1_mats, 'scenarios': {}}
    for sid in disc.scenarios():
        key = f'objs{sid[1:]}.mat'
        if key not in ent2:
            continue
        nm, off, size = ent2[key]
        f2.seek(off)
        d = f2.read(size)
        nbd = disc.read(sid, f'OBJS{sid[1:]}.NBD')
        roots = [n for n in eim.ahi_roots(nbd) if n[1] == -1]
        groups = [n[2] for n in roots]
        rows = []
        for iid, mdl, ov in parse_mat(d):
            assert mdl < len(groups), (sid, iid, mdl, len(groups))
            if not ov:
                # a row with no override must point at the item's own mesh
                assert groups[mdl] == iid, (sid, iid, mdl, groups[mdl])
            rows.append({'item': iid, 'name': NAMES.get(iid), 'model': mdl, 'model_item': groups[mdl],
                         'own_mesh': groups[mdl] == iid, 'overrides': ov})
        # every NBD root is named by some row
        assert set(groups) <= {r['item'] for r in rows}, (sid, set(groups) - {r['item'] for r in rows})
        doc['scenarios'][sid] = {'source': f'File 2 disc, NETBIO00.DAT > romdata.afs > {nm} (abs 0x{off:X}, {size} B)',
                                 'nbd_roots': len(groups), 'rows': rows}
        extra = [r for r in rows if not r['own_mesh']]
        print(f'{sid}: {len(rows)} rows, {len(groups)} NBD roots, {len(extra)} borrow a mesh: '
              + ', '.join(f"{r['item']}<-{r['model_item']}" for r in extra))
    OUT.write_text(json.dumps(doc, indent=1), encoding='utf-8')
    print('File 1 objS*.mat files:', f1_mats or 'none')
    print('wrote', OUT)


if __name__ == '__main__':
    main()
