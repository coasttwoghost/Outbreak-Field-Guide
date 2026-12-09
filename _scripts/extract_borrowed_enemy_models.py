#!/usr/bin/env python3
"""Give the enemy types that borrow another type's model a model file of their own name.

The game finds an enemy's model through its type table (extract_enemy_model_table.py ->
extracted_data/models/enemy-model-table.json), not by the type number. Three rows point at
another type's file, and two of those types have no E<type>_<variant>.NBD at all:

    File 2  type 64 (Gigabyte)  v0 -> E18_00 (Giga Bite) at scale 3.0
    both    type 30             v0 -> E29_01             at scale 1.0
    File 2  type 41             v4 -> E42_00             (type 41 has its own files; left alone)

For each borrowed row with no model file of its own name, this copies the borrowed model's
JSON in models/all/ to e<TT>_<VV>.json (".f1" when File 1's copy differs), adds the
fields `borrowed_from` and `game_scale`, and adds the entry to models/all/index.json. The
geometry is not scaled: the motion blocks carry unscaled translations, and the game applies the
scale to the whole figure (record +8). build_motion_lab.py then lists the model under the type.

Run after extract_models.py --all (which rewrites index.json) and extract_enemy_model_table.py:
    py _scripts/extract_borrowed_enemy_models.py
"""
import json
import os
from pathlib import Path

ROOT = Path(os.environ.get('OB_ROOT') or Path(__file__).resolve().parent.parent)   # OB_ROOT: the bridge's 3D-pack workspace (pack3d.py)
ALL = ROOT / 'extracted_data' / 'models' / 'all'
TABLE = ROOT / 'extracted_data' / 'models' / 'enemy-model-table.json'


def main():
    table = json.loads(TABLE.read_text(encoding='utf-8'))
    index = json.loads((ALL / 'index.json').read_text(encoding='utf-8'))
    have = {(d, k.split('.')[0]) for k, r in index.items() if 'error' not in r and not r.get('borrowed_from')
            for d in r['discs']}
    src_key = {(d, k.split('.')[0]): k for k, r in index.items() if 'error' not in r and not r.get('borrowed_from')
               for d in r['discs']}
    made = {}   # dest stem -> {source key: [discs]}
    for disc in ('2', '1'):   # File 2 first: its copy takes the plain key, as extract_models.py does
        for t, rows in table['discs'][disc]['types'].items():
            for r in rows:
                m = r['model']
                if not m or not m.startswith('E') or int(m[1:3]) == int(t):
                    continue
                dest = f"e{int(t):02d}_{r['variant']:02d}"
                if any(d == disc and k.startswith(f"e{int(t):02d}_") for d, k in have):
                    continue          # the type has model files of its own (type 41's v4); not a gap
                src = src_key.get((disc, m.lower()))
                if not src:
                    print(f'  skip File {disc} type {t} v{r["variant"]}: {m} not in models/all')
                    continue
                made.setdefault(dest, {}).setdefault(src, {'discs': [], 'scale': r['scale'], 'at': r['at']})['discs'].append(disc)
    for dest, by_src in made.items():
        for i, (src, info) in enumerate(by_src.items()):
            key = dest if i == 0 else f"{dest}.f{info['discs'][0]}"
            doc = json.loads((ALL / f'{src}.json').read_text(encoding='utf-8'))
            doc['key'] = key
            doc['borrowed_from'] = src.split('.')[0].upper()
            doc['game_scale'] = info['scale']
            doc['source'] = (doc['source'] + f" (the game draws enemy type {int(dest[1:3])} with this model at "
                             f"scale {info['scale']}: submain type table row {info['at']}, "
                             f"extract_enemy_model_table.py)")
            (ALL / f'{key}.json').write_text(json.dumps(doc, separators=(',', ':')), encoding='utf-8', newline='\n')
            rec = dict(index[src]); rec['discs'] = info['discs']
            rec.update(borrowed_from=doc['borrowed_from'], game_scale=info['scale'])
            index[key] = rec
            print(f"{key}: {doc['borrowed_from']} x{info['scale']} (File {', '.join(info['discs'])})")
    (ALL / 'index.json').write_text(json.dumps(index, indent=1), encoding='utf-8', newline='\n')


if __name__ == '__main__':
    main()
