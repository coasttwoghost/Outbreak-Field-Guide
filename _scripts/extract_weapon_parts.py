#!/usr/bin/env python3
"""The guns' moving parts off both discs: wp##.wmd keyframe tracks, which item plays which file, and which
motions start which action. For the 3D VIEW (guide v15.30) and the reference manual.

    py _scripts/extract_weapon_parts.py      -> extracted_data/combat/weapon-parts.json

Write-up: _docs/held-weapons.md, "Moving parts". Everything here is DISC unless the note says otherwise.

THE FILE (NETBIO00.DAT > romdata.afs > wp##.wmd; the game reads data/rom/motion/weapon/wp%02d.wmd)
  +0x00 10 x u32 slot offsets (from the file start), slot = 2 x action + sex (0 male, 1 female, record +0xBB1):
        slots 0/1 fire, 2/3 action 1, 4/5 action 2, 6/7 action 3, 8/9 fire with the gun now empty.
  slot -> 6 x u32 part offsets (0 = the part is not in this action and keeps its pose)
  part -> 6 x {u32 key offset, u32 key count}: tx ty tz (cm) rx ry rz (radians), item space
  key  -> {f32 value, s32 time}; time in the player's clock, +2 per pass (1/60 s, as the effect player)
  Loader ELF 0x6905D0 (File 2), buffer 0x75A880 + slot * 0x800. Item definition +0x0E names the file.

THE START (0x68FF20 File 2, 0x682090 File 1; rec, action)
  action 0: slot 0/1, or 8/9 when the equipped instance's count (+0x24) is 0. The shot (0x631EE0) spends the
  round (0x1B84B0) before it calls this, so the shot that empties the gun plays the empty slot.
  action 1, 2, 3: slots 2/3, 4/5, 6/7. A zero slot offset: nothing starts, parts keep their pose.
  Starting zeroes the clock (obj +0x10) and the per-part done masks (obj +0x38..+0x3D).

THE PLAYER (0x6900C0 File 2, per item object, each pass)
  per part with a non-zero offset whose done mask is not 0x3F: per channel, value 0; if its done bit is clear
  and it has keys, value = eval(keys, clock), and the bit is set when the clock has reached the last key.
  eval (0x690520): first key with clock < key time; none: the last key's value (done); the first: its value;
  else linear between it and the one before. Part matrix (obj +0x40 + part * 0x40) = Rz . Ry . Rx (0x190080)
  with the translation channels as its translation (0x18FE10). Clock += 2. All six parts 0x3F: running off.
  A finished channel reads 0 while its part's other channels run on (the value is reset before the check).
  While a player holds the item the part matrices stay as last built; on the ground they reset to the rest.

WHICH PART IS WHICH (INFERRED, strong): part p moves the vertices weighted to joint p of the item mesh's
  joint table (the root's p-th child). Checked by shape on every gun: Handgun part 2 is the 19 cm top piece at
  barrel height (the slide), Magnum Revolver part 2 the cylinder, Shotgun part 1 the forend, Grenade Launcher
  part 1 the barrel ahead of the hinge, Hunting Rifle part 1 the bolt.

THE MOTION EVENTS (male 0x56B640 / female 0x570430 File 2; 0x5661B8 / 0x56A43C File 1): a motion id on the
  upper body, at a frame, calls 0x56B480 (File 1 0x566090) with an argument through the jump table at 0x7515F0:
  2 -> action 1, 3 -> action 2, 4 -> action 3, 5 -> action 0 only while record +0xBBC & 0x100000 (File 1
  +0xBA4; what sets it: OPEN). Read with _local/weapon_re/motion_events.py (capstone over the ELF + overlay);
  both sexes carry the same list on both discs. Frames that the scanner left blank are a zero in the branch's
  delay slot (move a0, zero), checked by hand at each site.
"""
import os
import json
import struct
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import disc  # noqa: E402
from disc import parse_afs  # noqa: E402
from iso9660 import Iso  # noqa: E402
import extract_item_models as eim  # noqa: E402

ROOT = Path(os.environ.get('OB_ROOT') or Path(__file__).resolve().parent.parent)   # OB_ROOT: the bridge's 3D-pack workspace (pack3d.py)
OUT = ROOT / 'extracted_data' / 'combat' / 'weapon-parts.json'

# upper-body motion id -> [frame, wmd action, condition]; see the docstring
EVENTS = {
    '2': {'397': [0, 1, None], '398': [0, 2, None], '403': [34, 0, 'rec+0xBBC & 0x100000'],
          '423': [0, 3, None], '475': [0, 1, None], '479': [0, 2, None], '480': [0, 3, None], '499': [0, 3, None]},
    '1': {'397': [0, 1, None], '398': [0, 2, None], '403': [34, 0, 'rec+0xBA4 & 0x100000'],
          '422': [0, 1, None], '475': [0, 1, None]},
}
EVENT_SITES = {
    '2': {'male': '0x56B640', 'female': '0x570430', 'start': '0x56B480', 'table': '0x7515F0', 'action': '0x68FF20',
          'player': '0x6900C0', 'eval': '0x690520', 'shot': '0x631EE0'},
    '1': {'male': '0x5661B8', 'female': '0x56A43C', 'start': '0x566090', 'table': '0x7099A0', 'action': '0x682090'},
}


def read_wmd(d):
    """10 slots, each None or 6 parts, each None or 6 channels of [[value, time], ...]. A slot is kept only if
    every offset in it lands inside the file (wp00's header runs into its key data)."""
    n = len(d)
    hdr = struct.unpack_from('<10I', d, 0)
    slots, bad = [], []
    for si, so in enumerate(hdr):
        if not so:
            slots.append(None)
            continue
        ok = so + 24 <= n
        parts = []
        if ok:
            for po in struct.unpack_from('<6I', d, so):
                if not po:
                    parts.append(None)
                    continue
                if po + 48 > n:
                    ok = False
                    break
                ch = []
                for c in range(6):
                    ko, kc = struct.unpack_from('<2I', d, po + 8 * c)
                    if kc and (ko + 8 * kc > n or kc > 64):
                        ok = False
                        break
                    ch.append([[round(v, 5), t] for v, t in (struct.unpack_from('<fi', d, ko + 8 * k) for k in range(kc))]
                              if kc and ko else [])
                if not ok:
                    break
                parts.append(ch)
        if ok and all(p is None or all(all(k[1] >= 0 for k in c) for c in p) for p in parts):
            slots.append(parts)
        else:
            slots.append(None)
            bad.append(si)
    return slots, bad


def main():
    out = {'_what': "The guns' moving parts: wp##.wmd keyframe tracks per disc, the item each plays on, and the motions "
                    'that start them. Script _scripts/extract_weapon_parts.py, write-up _docs/held-weapons.md.',
           '_format': {'files': 'wp number -> slots[10] (2 x action + sex; 8/9 = fire with the gun empty) -> null | '
                                'parts[6] -> null | channels[6] (tx ty tz cm, rx ry rz rad) -> [[value, time 1/60 s], ...]',
                       'items': 'item id -> wp number (item definition +0x0E), only items whose file exists',
                       'events': 'upper motion id -> [frame, action, condition]',
                       'part': 'part p = joint p of the item mesh (extracted_data/item-models.json mesh j)'},
           'sites': EVENT_SITES, 'discs': {}}
    for n, iso_path in disc.ISOS.items():
        if not Path(iso_path).is_file():   # pack3d.py: a player with one of the two discs
            continue
        files, bad = {}, {}
        with Iso(str(iso_path)) as iso:
            f = iso.opener('NETBIO00.DAT')
            top = {a: (o, s) for a, o, s in parse_afs(f, 0)}
            for name, o, s in parse_afs(f, top['romdata.afs'][0]):
                if not name.lower().endswith('.wmd'):
                    continue
                f.seek(o)
                slots, b = read_wmd(f.read(s))
                wp = int(name[2:4])
                files[str(wp)] = slots
                if b:
                    bad[str(wp)] = b
        items, other = {}, {}
        for sid in disc.scenarios():
            if disc.SCENARIOS[sid] != n:
                continue
            _, defs, _ = eim.item_block(disc.read(sid, f'item{sid}.dat'))
            for iid, df in defs.items():
                wp = df['wp']
                if str(wp) not in files or not wp:
                    continue
                if str(iid) in items and items[str(iid)] != wp:
                    other.setdefault(str(iid), []).append([sid, wp])
                items[str(iid)] = wp
        assert not other, other
        out['discs'][str(n)] = {'files': files, 'unreadable_slots': bad, 'items': dict(sorted(items.items(), key=lambda x: int(x[0]))),
                                'events': EVENTS[str(n)]}
        print(f'File {n}: {len(files)} files, items {items}, unreadable {bad}')
    OUT.write_text(json.dumps(out, indent=1), encoding='utf-8')
    print('wrote', OUT)


if __name__ == '__main__':
    main()
