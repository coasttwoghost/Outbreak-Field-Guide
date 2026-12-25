#!/usr/bin/env python3
"""Character and enemy motions (animations) off the disc, for the 3D collision viewer.

Files in NETBIO00.DAT > romdata.afs (names per outbreak-research's animation page):
    PL<cc>_pc_000.bin   one survivor's own motions        pc_000.bin   motions all survivors share
    E<tt>_000.bin       an enemy type's motions

READ 11/19 off the bytes (no community notes cover the layout):
  file: u32 0, u32 kind, then {u32 count, u32 offset} per category, up to the first offset.
    Each category is an array of `count` u32 slots, each the file offset of a motion block or
    0xFFFFFFFF (empty).
  block: u32 0x80000002, u32 node count, u32 byte size, u32 has_extra, f32 extra (a speed-like
    number on travelling motions: 9.0, 11.0, 48.0 ...), then one group per node, in bone order.
  group: u32 0x80000000 | mask, u32 channel count, u32 byte size; mask bits 0x08 0x10 0x20 are
    rotation x y z, 0x40 0x80 0x100 translation x y z (none set = the node is not animated).
  channel: u32 0x80120000 | axis bit, u32 key count, u32 byte size, then keys of
    {s16 value, u16 frame, s16, s16} (the last two look like in/out slopes; small, often 0).
  Motions come as a lower half (10 nodes: bones 0-9, root travel on node 1, hip height on
    node 2) and an upper half (12 nodes: bones 10-21, spine to head), in neighbouring slots.

Units, settled 11/19 on the feet, not traced in code: rotation 4096 = 90 degrees, applied Z.Y.X
(R = Rz Ry Rx, x first), in the bone's own frame (bind rotations are zero); translation cm x 16.
Only that unit and order keep the planted ankle at its bind height (12-13 cm) through idle, walk,
run, tackle, stomp and aim on Kevin; the dying crawl lands at 7 cm, foot flat. Other units or
orders float or sink the feet by 5 to 50 cm. Float blocks (tag ...01) carry radians and cm.
Ids: motion id = 100 * category + slot // 5; slot % 5 is the part (0 lower, 1 upper, 2-4
variants). pc_000 cat 1 slots 0/5/10/15 = 100-103 idle, walk, backward walk, run; 115/120/125
= 123-125 the shotgun idle, walk and run, as outbreak-research's id list names them.

READ 11/20 off the bytes, both discs (Motion Lab, _reference/motion-lab/motion-lab.md):
  The header's u32 at +4 ("kind" above) is the STRIDE, the number of parts per motion: survivors
    5, zombie 2, e19 11, e42 8, e44 6 ...; category 0 always has exactly stride slots. So
    motion id = 100 * category + slot // stride and part = slot % stride. The "// 5" above holds
    for survivors only; the zombie's "motions with no upper half" (301 ...) were a stride of 2 read as 5.
  A part is a bone group: each AHI node's s32 at +0x44 (extract_models.py `bones`). A part's block
    starts at the group's first bone and drives consecutive bones from there. Survivors: 0 legs and
    hips (bones 0-9), 1 spine, arms, head (10-21), 2 face (22-27), 3 left hand (28-31), 4 right
    hand (32-35). Some upper-body blocks run 13 to 18 nodes, on into the face bones.
  Key kinds (channel tag >> 16): 0x8011 {s16 v, u16 f}; 0x8012 {s16 v, u16 f, s16 in, s16 out};
    0x8013 {u16 0, u16 1, then as 0x8012} (lead pair always (0, 1)); 0x8021 {f32 v, f32 f};
    0x8022 {f32 v, f32 f, f32 in, f32 out}. 0x8013 and 0x8021 appear only in the overlay sets.
  The slopes track the curve in value units per frame (r = 0.74 against central differences over
    106k keys of pc_000, scale about 1.1); which is in and which is out is assumed.
  Overlay sets pc_001 .. pc_082, pc_2xx, pc_777, pc_99x, plNN_pc_001 .. 014 / 777 / 99x and plNN_sm_*
    share pc_000's category layout. What loads each one is not known.

Output extracted_data/motions/<file stem>.json:
  {file, source, motions: [{cat, slot, nodes: n, extra, frames: last key frame,
     tracks: [[node, axis bit, [v, f, a, b, v, f, a, b, ...]], ...]}]}
--all output extracted_data/motions/all/<group>.json (pc, pl00 .. pl07, e00 .. e65): see main_all;
  tracks there carry a fourth element, the key kind.

    py _scripts/extract_motions.py          the four legacy files (collision viewer, Motion Lab v0.1)
    py _scripts/extract_motions.py --all    every motion file on both discs
"""
import os
import json, re, struct, sys
from pathlib import Path

ROOT = Path(os.environ.get('OB_ROOT') or Path(__file__).resolve().parent.parent)   # OB_ROOT: the bridge's 3D-pack workspace (pack3d.py)
sys.path.insert(0, str(ROOT / '_scripts'))
from iso9660 import Iso          # noqa: E402
from extract_rdt import parse_afs  # noqa: E402
import disc as _disc               # noqa: E402

ISO = _disc.iso_path(2, 'jp')
OUT = ROOT / 'extracted_data' / 'motions'
WANT = ['PL05_pc_000.bin', 'PL00_pc_000.bin', 'pc_000.bin', 'E01_000.bin']


LEADS = set()   # 0x8013 key lead pairs seen


def parse(d):
    first = struct.unpack_from('<I', d, 12)[0]
    cats = [struct.unpack_from('<II', d, 8 + 8 * i) for i in range((first - 8) // 8)]
    out = []
    for ci, (cnt, off) in enumerate(cats):
        for si in range(cnt):
            b = struct.unpack_from('<I', d, off + 4 * si)[0]
            if b == 0xFFFFFFFF:
                continue
            tag, n, size, hx = struct.unpack_from('<4I', d, b)
            assert tag in (0x80000001, 0x80000002), hex(tag)
            extra = struct.unpack_from('<f', d, b + 16)[0] if hx else None
            p, tracks, last = b + 20, [], 0
            for node in range(n):
                gt, gc, gs = struct.unpack_from('<3I', d, p)
                q = p + 12
                for _ in range(gc):
                    ct, cc, cs = struct.unpack_from('<3I', d, q)
                    # key layouts by tag: 0x8011 {s16 value, u16 frame}; 0x8012 adds two s16 slopes;
                    # 0x8022 {f32 value, frame, slope, slope} (float blocks). Stored as [v, f, a, b].
                    kind = ct >> 16
                    if kind == 0x8022:
                        assert cs == 12 + 16 * cc, (hex(ct), cc, cs)
                        keys = [round(x, 5) for k in range(cc) for x in struct.unpack_from('<4f', d, q + 12 + 16 * k)]
                        keys[1::4] = [int(x) for x in keys[1::4]]
                    elif kind == 0x8021:
                        # {f32 value, f32 frame}, no slopes (float blocks in the overlay sets)
                        assert cs == 12 + 8 * cc, (hex(ct), cc, cs)
                        keys = []
                        for k in range(cc):
                            v, fr = struct.unpack_from('<2f', d, q + 12 + 8 * k)
                            keys += [round(v, 5), int(fr) if fr.is_integer() else round(fr, 3), 0, 0]
                    elif kind == 0x8013:
                        # {u16 0, u16 1, s16 value, u16 frame, s16 slope, s16 slope}; the lead pair is
                        # (0, 1) on every key read so far (checked below), meaning unknown
                        assert cs == 12 + 12 * cc, (hex(ct), cc, cs)
                        keys = []
                        for k in range(cc):
                            lead = struct.unpack_from('<HH', d, q + 12 + 12 * k)
                            LEADS.add(lead)
                            keys += struct.unpack_from('<hHhh', d, q + 16 + 12 * k)
                    elif kind == 0x8011:
                        assert cs == 12 + 4 * cc, (hex(ct), cc, cs)
                        keys = [x for k in range(cc) for x in struct.unpack_from('<hH', d, q + 12 + 4 * k) + (0, 0)]
                    else:
                        assert kind == 0x8012 and cs == 12 + 8 * cc, (hex(ct), cc, cs)
                        keys = [x for k in range(cc) for x in struct.unpack_from('<hHhh', d, q + 12 + 8 * k)]
                    last = max(last, keys[-3])
                    tracks.append([node, ct & 0x1FF, keys, kind]); q += cs   # kind dropped from the legacy files
                assert q == p + gs
                p += gs
            assert p == b + size, 'block size mismatch'
            out.append({'cat': ci, 'slot': si, 'nodes': n, 'float': tag == 0x80000001, 'extra': round(extra, 3) if extra is not None else None,
                        'frames': last, 'tracks': tracks})
    return out


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    with Iso(str(ISO)) as iso:
        f = iso.opener('NETBIO00.DAT')
        top = {n: (o, s) for n, o, s in parse_afs(f, 0)}
        ents = {n.lower(): (n, o, s) for n, o, s in parse_afs(f, top['romdata.afs'][0])}
        for want in WANT:
            name, o, s = ents[want.lower()]; f.seek(o)
            mot = parse(f.read(s))
            for m in mot:
                m["tracks"] = [t[:3] for t in m["tracks"]]
            doc = {'file': name, 'source': f'File 2 disc, NETBIO00.DAT > romdata.afs > {name}', 'motions': mot}
            p = OUT / (Path(name).stem.lower() + '.json')
            p.write_text(json.dumps(doc, separators=(',', ':')), encoding='utf-8', newline='\n')
            print(f'{name:<16} {len(mot):>4} motion halves  {p.stat().st_size // 1000} KB')


ISOS = [(str(n), _disc.iso_path(n, 'jp')) for n in (2, 1) if _disc.iso_path(n, 'jp').is_file()]   # pack3d: one file is enough
ALL = OUT / 'all'
PICK = re.compile(r'(pc_\d+|pl\d\d_((pc|sm)_\d+|tbl)|e\d\d_(\d+|tbl)|ep\d\d_tbl|rn\d\d_tbl)\.bin$', re.I)   # plNN_tbl: File 1 only
# epTT_tbl (added 11/21, Motion Lab v1.3): the survivor's side of enemy type TT's grabs and holds, ids 1-99.
# Evidence: in the 11/20 recordings every player motion id below 100 has an epTT block of the same length,
# and runs while an enemy of type TT is on its matching attack id (zombie 403 <-> player 11/54/61 every
# sample). See _reference/motion-lab/motion-lab.md.
SP = re.compile(r'sp_\d+\.bin$', re.I)
# sp_NNN (added 12/23, --sp): File 2's base survivor set for scenario NNN, what pc_000 is on File 1 (loader 0x1D88C0,
# _docs/audits/survivor-motion-banks-2026-12-23.md). Kept out of all/, which other builders read whole.
# rnSS_tbl (added 11/21, Motion Lab v1.4): the NPC motions of scenario SS (see extract_npc_sets.py).


def group_of(name):
    """pc (shared survivor motions), pl00 .. pl07 (one survivor's own), e00 .. e65 (an enemy type),
    ep00 .. ep64 (a survivor held by enemy type NN), rn00 .. rn41 (scenario NN's NPCs)."""
    n = name.lower()
    return n[:2] if n.startswith(('pc_', 'sp_')) else n[:4] if n.startswith(('pl', 'ep', 'rn')) else n[:3]


def main_all(pick=PICK, out=ALL):
    """Every motion file on both discs -> motions/all/<group>.json, each distinct block stored once.

    {group, files: {"<disc>:<file>": {stride, cats: [count per category], slots: [[cat, slot, block], ...]}},
     blocks: [{nodes, float, extra, frames, tracks}, ...]}
    stride is the file header's u32 at +4: the parts per motion (survivors 5, zombie 2, e19 11 ...),
    and cat 0 always has that many slots. Motion id = 100 * cat + slot // stride, part = slot % stride.
    Blocks are shared across files and discs when every track is identical; 103,801 survivor
    blocks on the two discs come down to 1,727."""
    out.mkdir(parents=True, exist_ok=True)
    groups = {}
    for disc, iso_path in ISOS:
        with Iso(str(iso_path)) as iso:
            f = iso.opener('NETBIO00.DAT')
            top = {n: (o, s) for n, o, s in parse_afs(f, 0)}
            for fn, o, s in parse_afs(f, top['romdata.afs'][0]):
                if not pick.match(fn):
                    continue
                f.seek(o); d = f.read(s)
                g = groups.setdefault(group_of(fn), {'files': {}, 'blocks': [], 'seen': {}})
                fk = f'{disc}:{fn.lower()}'
                if fk in g['files']:
                    continue                    # File 1 lists e01_tbl, e22_tbl ... twice
                stride = struct.unpack_from('<I', d, 4)[0]
                first = struct.unpack_from('<I', d, 12)[0]
                cats = [struct.unpack_from('<I', d, 8 + 8 * i)[0] for i in range((first - 8) // 8)]
                slots = []
                for m in parse(d):
                    body = {k: m[k] for k in ('nodes', 'float', 'extra', 'frames', 'tracks')}
                    h = json.dumps(body, separators=(',', ':'))
                    if h not in g['seen']:
                        g['seen'][h] = len(g['blocks']); g['blocks'].append(body)
                    slots.append([m['cat'], m['slot'], g['seen'][h]])
                g['files'][fk] = {'stride': stride, 'cats': cats, 'slots': slots}
    tot = 0
    for name, g in sorted(groups.items()):
        doc = {'group': name, 'source': 'NETBIO00.DAT > romdata.afs, both discs (key "<disc>:<file>")',
               'files': g['files'], 'blocks': g['blocks']}
        p = out / f'{name}.json'
        p.write_text(json.dumps(doc, separators=(',', ':')), encoding='utf-8', newline='\n')
        tot += p.stat().st_size
        print(f'{name:<5} {len(g["files"]):>3} files {sum(len(x["slots"]) for x in g["files"].values()):>6} blocks '
              f'{len(g["blocks"]):>5} distinct  {p.stat().st_size // 1000} KB')
    print(f'{tot // 1000000} MB in {len(groups)} groups; 0x8013 lead pairs seen: {sorted(LEADS)}')


def main_sp():
    """--sp: File 2's sp_NNN files -> motions/sp.json. Nearly every block is one all/pc.json already holds, so a slot
    whose block is there is written as -(pc block + 1), and only the new blocks are stored. Needs --all first."""
    main_all(SP, OUT)
    p = OUT / 'sp.json'
    d, pc = (json.loads(x.read_text(encoding='utf-8')) for x in (p, ALL / 'pc.json'))
    at = {json.dumps(b): i for i, b in enumerate(pc['blocks'])}
    new, to = [], {}
    for i, b in enumerate(d['blocks']):
        k = at.get(json.dumps(b))
        if k is None:
            to[i] = len(new); new.append(b)
        else:
            to[i] = -(k + 1)
    for f in d['files'].values():
        f['slots'] = [[c, s, to[b]] for c, s, b in f['slots']]
    d.update(source="NETBIO00.DAT > romdata.afs, File 2; a slot's block -(n+1) is block n of all/pc.json",
             pc_blocks=len(pc['blocks']), blocks=new)
    p.write_text(json.dumps(d, separators=(',', ':')), encoding='utf-8', newline='\n')
    print(f'sp.json: {len(new)} blocks of its own, {p.stat().st_size // 1000} KB')


if __name__ == '__main__':
    main_sp() if '--sp' in sys.argv else main_all() if '--all' in sys.argv else main()
