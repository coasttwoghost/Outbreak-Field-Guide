#!/usr/bin/env python3
"""Read the scenario archives straight off the ISOs. Nothing is unpacked to disk.

Replaces the old 1.1 GB copy in extracted_data/rdt/r0xx/ (written by the retired
extract_rdt.py). Every scenario's files live in NETBIO00.DAT > r0xx.afs, File 1
holding r001/002/028/035/041 and File 2 the other twelve.

    import disc
    disc.scenarios()                  ['001', '002', '006', ...]
    disc.names('001')                 every member name, as the disc spells it
    disc.glob('001', 'r001??00.rdt')  matching names, sorted, case-insensitive
    disc.read('001', 'r0010100.rdt')  bytes (KeyError if absent)
    disc.has('001', 'pit_s001.dat')
    disc.ordered('001', '*.sld')      matching names in the archive's stored order
    disc.use('us')                    switch to the USA retail discs (secondary; JP is default)
    disc.open_iso(2, 'us')            an iso9660.Iso for anything outside NETBIO00.DAT

    py disc.py [--region us] 001 '*.rdt'   list members from the shell

Names keep the disc's own case (R0010000.FOG, DEF01.NBD, r001_402.sld); lookups
ignore case and lists sort case-insensitively, as the Windows filesystem did for
the old copy, so outputs keep their order. Null AFS slots
(size 0 or 0xFFFFF801) are skipped, which matches what the old copy held.

Needs the `Game isos/` junction (see the project notes, "Where things are").
"""
import os
import fnmatch
import struct
from pathlib import Path

from iso9660 import Iso

ROOT = Path(os.environ.get('OB_ROOT') or Path(__file__).resolve().parent.parent)   # OB_ROOT: the bridge's 3D-pack workspace (pack3d.py)
# The JP fan-patched discs are the default and primary source for everything (project notes,
# "The discs"). The USA retail discs are secondary (user, 2026-12-04): backup, official
# names, comparison. Reach them with use('us') or iso_path(n, 'us'); never by default.
REGIONS = {
    'jp': {1: ROOT / 'Game isos' / 'Biohazard - Outbreak (Japan).iso',
           2: ROOT / 'Game isos' / 'Biohazard - Outbreak - File 2 (Japan).iso'},
    'us': {1: ROOT / 'Game isos' / 'Resident Evil - Outbreak (USA) (v2.00)' / 'Resident Evil - Outbreak (USA) (v2.00).iso',
           2: ROOT / 'Game isos' / 'Resident Evil - Outbreak - File #2 (USA)' / 'Resident Evil - Outbreak - File #2 (USA).iso'},
}
# OB_ISO1 / OB_ISO2 (pack3d.py, the packaged bridge): the player's own ISOs, wherever they are
for _n in (1, 2):
    if os.environ.get(f'OB_ISO{_n}'):
        REGIONS['jp'][_n] = Path(os.environ[f'OB_ISO{_n}'])
REGION = 'jp'
ISOS = REGIONS['jp']   # kept for older callers; always the JP pair


def use(region):
    """Switch every reader in this module to 'jp' (default) or 'us'. Clears the caches."""
    global REGION
    if region not in REGIONS:
        raise ValueError(f'region must be one of {sorted(REGIONS)}')
    if region != REGION:
        for iso in _isos.values():
            iso.close()
        _isos.clear(); _views.clear(); _tocs.clear()
        REGION = region


def iso_path(n, region=None):
    """Path of File n's ISO for a region (default: the current one, normally 'jp')."""
    return REGIONS[region or REGION][n]


def open_iso(n, region=None):
    """An iso9660.Iso for File n in a region, for reading anything outside NETBIO00.DAT."""
    return Iso(str(iso_path(n, region)))


# scenario -> disc (checked against the NETBIO00.DAT tables of contents, 2026-08-14)
SCENARIOS = {
    '001': 1, '002': 1, '028': 1, '035': 1, '041': 1,
    '006': 2, '010': 2, '015': 2, '026': 2, '040': 2,
    '020': 2, '021': 2, '022': 2, '023': 2, '027': 2, '029': 2, '030': 2,
}

_isos, _views, _tocs = {}, {}, {}


def parse_afs(f, base):
    """[(name, absolute offset, size)] for an AFS at `base` in file-like `f`."""
    f.seek(base)
    if f.read(4)[:3] != b'AFS':
        raise ValueError('not AFS at 0x%x' % base)
    count = struct.unpack('<I', f.read(4))[0]
    entries = [struct.unpack('<II', f.read(8)) for _ in range(count)]
    name_off, name_size = struct.unpack('<II', f.read(8))
    names = [None] * count
    if name_off and name_size >= count * 48:
        f.seek(base + name_off)
        for i in range(count):
            names[i] = f.read(48)[:32].split(b'\0')[0].decode('ascii', 'replace')
    return [(names[i] or f'entry{i:04d}', base + o, s) for i, (o, s) in enumerate(entries)]


def _netbio(n):
    if n not in _views:
        _isos[n] = Iso(str(iso_path(n)))
        _views[n] = _isos[n].opener('NETBIO00.DAT')
    return _views[n]


def _toc(sid):
    if sid not in _tocs:
        if sid not in SCENARIOS:
            raise KeyError(f'unknown scenario {sid!r}')
        f = _netbio(SCENARIOS[sid])
        top = {n.lower(): o for n, o, s in parse_afs(f, 0)}
        toc = {}
        for name, off, size in parse_afs(f, top[f'r{sid}.afs']):
            if size and size != 0xFFFFF801:
                toc.setdefault(name.lower(), (name, off, size))
        _tocs[sid] = toc
    return _tocs[sid]


def scenarios():
    # OB_DISCS (pack3d.py): the player has only some of the discs, e.g. '2'
    have = os.environ.get('OB_DISCS')
    if have:
        return sorted(s for s, n in SCENARIOS.items() if str(n) in have.split(','))
    return sorted(SCENARIOS)


def names(sid):
    return sorted((v[0] for v in _toc(sid).values()), key=str.lower)


def has(sid, name):
    return name.lower() in _toc(sid)


def glob(sid, pattern):
    p = pattern.lower()
    return sorted((v[0] for k, v in _toc(sid).items() if fnmatch.fnmatchcase(k, p)), key=str.lower)


def ordered(sid, pattern='*'):
    """Matching names in the archive's own stored order (not sorted). Room models number their
    textures by position among the scenario's .sld files in this order."""
    p = pattern.lower()
    return [v[0] for k, v in _toc(sid).items() if fnmatch.fnmatchcase(k, p)]


def read(sid, name):
    _, off, size = _toc(sid)[name.lower()]
    f = _netbio(SCENARIOS[sid])
    f.seek(off)
    return f.read(size)


class Member:
    """One scenario-archive file, shaped enough like a Path for the old readers:
    .name, .stem, .suffix, .exists(), .read_bytes(), .size, sorting by name."""

    def __init__(self, sid, name):
        self.sid = sid
        ent = _toc(sid).get(name.lower())
        self.name = ent[0] if ent else name
        self.size = ent[2] if ent else 0
        self._ok = ent is not None

    stem = property(lambda s: s.name.rsplit('.', 1)[0])
    suffix = property(lambda s: '.' + s.name.rsplit('.', 1)[1] if '.' in s.name else '')

    def exists(self):
        return self._ok

    def read_bytes(self):
        return read(self.sid, self.name)

    def __lt__(self, other):
        return (self.sid, self.name.lower()) < (other.sid, other.name.lower())

    def __repr__(self):
        return f'disc.Member({self.sid!r}, {self.name!r})'


def member(sid, name):
    return Member(sid, name)


def members(sid, pattern='*'):
    return [Member(sid, n) for n in glob(sid, pattern)]


def source(sid, name):
    """Provenance string for output files."""
    tag = '' if REGION == 'jp' else ' (USA release)'
    return f'File {SCENARIOS[sid]} disc{tag}, NETBIO00.DAT > r{sid}.afs > {name}'


if __name__ == '__main__':
    import argparse
    ap = argparse.ArgumentParser(description='List or dump scenario archive members.')
    ap.add_argument('--region', choices=sorted(REGIONS), default='jp')
    ap.add_argument('sid', nargs='?', help='scenario id, e.g. 001; omit to list scenarios')
    ap.add_argument('pattern', nargs='?', default='*')
    a = ap.parse_args()
    use(a.region)
    if not a.sid:
        print(' '.join(scenarios()))
    else:
        for n in glob(a.sid, a.pattern):
            print(f'{_toc(a.sid)[n.lower()][2]:>10}  {n}')
