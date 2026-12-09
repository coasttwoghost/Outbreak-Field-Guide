#!/usr/bin/env python3
"""RETIRED 2026-11-20. Kept only so `from extract_rdt import parse_afs` still works.

This script used to copy every scenario archive (r0xx.afs) out of the ISOs into
extracted_data/rdt/r0xx/, about 1.1 GB, and hunt that copy for the spawn-point to
room link. Both jobs are done another way now:

  * reading: `_scripts/disc.py` reads any scenario file straight off the ISO
    (disc.read / disc.glob / disc.members). No local copy is kept; the project
    rule is no bulk disc rips (project notes, hard constraints).
  * the room link: found in item0xx.dat, `extract_point_rooms.py`.

The old dumper and its --scan heuristics are in git history (last full version
before this commit) if they are ever wanted again.
"""
from disc import parse_afs  # noqa: F401  re-exported for older extractors

if __name__ == '__main__':
    raise SystemExit(__doc__)
