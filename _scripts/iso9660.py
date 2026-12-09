#!/usr/bin/env python3
"""Minimal read-only ISO9660 reader, so disc work can run straight off the .iso
files instead of needing them mounted to a drive letter.

Only what this project needs: walk the primary volume descriptor's directory
tree, and read a file's bytes out of the image. No Joliet, no Rock Ridge, no
extents past the first (PS2 discs here don't use multi-extent files).

Usage as a library:
    from iso9660 import Iso
    with Iso(r'...\\Biohazard - Outbreak (Japan).iso') as iso:
        for path, size in iso.walk():
            print(path, size)
        data = iso.read('NETBIO00.DAT')

Usage from the shell:
    python iso9660.py <image> [--ls] [--cat PATH] [--out FILE]
"""
import struct
import sys

SECTOR = 2048


class Iso:
    def __init__(self, path):
        self.f = open(path, 'rb')
        # Volume descriptors start at sector 16; take the first primary (type 1).
        for lba in range(16, 32):
            d = self._sector(lba)
            if d[1:6] != b'CD001':
                break
            if d[0] == 1:
                self.root = self._parse_record(d, 156)
                break
            if d[0] == 255:
                break
        else:
            raise ValueError('no primary volume descriptor')
        if not hasattr(self, 'root'):
            raise ValueError('no primary volume descriptor')

    def close(self):
        self.f.close()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()

    def _sector(self, lba, count=1):
        self.f.seek(lba * SECTOR)
        return self.f.read(SECTOR * count)

    @staticmethod
    def _parse_record(buf, off):
        """Decode one directory record at buf[off:]. Returns None on a
        zero-length record (= pad to the end of the sector)."""
        length = buf[off]
        if length == 0:
            return None
        lba = struct.unpack_from('<I', buf, off + 2)[0]
        size = struct.unpack_from('<I', buf, off + 10)[0]
        flags = buf[off + 25]
        nlen = buf[off + 32]
        name = buf[off + 33:off + 33 + nlen]
        # ISO9660 identifiers carry a ';1' version suffix; '\x00'/'\x01' are . and ..
        if name == b'\x00':
            name = '.'
        elif name == b'\x01':
            name = '..'
        else:
            name = name.decode('latin-1').split(';')[0]
        return {'name': name, 'lba': lba, 'size': size,
                'dir': bool(flags & 0x02), 'len': length}

    def listdir(self, rec):
        """Directory records inside the directory `rec`, excluding . and .."""
        buf = self._sector(rec['lba'], max(1, (rec['size'] + SECTOR - 1) // SECTOR))
        out, off = [], 0
        while off < rec['size']:
            if off % SECTOR > SECTOR - 33:
                off += SECTOR - (off % SECTOR)
                continue
            r = self._parse_record(buf, off)
            if r is None:
                off += SECTOR - (off % SECTOR)
                continue
            off += r['len']
            if r['name'] not in ('.', '..'):
                out.append(r)
        return out

    def walk(self, rec=None, prefix=''):
        """Yield (path, size) for every file in the image, directories first."""
        for r in self.listdir(rec or self.root):
            path = prefix + r['name']
            if r['dir']:
                yield from self.walk(r, path + '/')
            else:
                yield path, r['size']

    def find(self, path):
        """Look up a '/'-separated path (case-insensitive). Returns the record."""
        rec = self.root
        for part in path.strip('/').split('/'):
            for r in self.listdir(rec):
                if r['name'].upper() == part.upper():
                    rec = r
                    break
            else:
                raise FileNotFoundError(path)
        return rec

    def read(self, path):
        rec = self.find(path)
        self.f.seek(rec['lba'] * SECTOR)
        return self.f.read(rec['size'])

    def read_at(self, path, offset, length):
        """Read a slice of a file without pulling the whole thing into memory —
        NETBIO00.DAT is gigabytes."""
        rec = self.find(path)
        if offset >= rec['size']:
            return b''
        length = min(length, rec['size'] - offset)
        self.f.seek(rec['lba'] * SECTOR + offset)
        return self.f.read(length)

    def opener(self, path):
        """A file-like view of one file in the image, for code that wants to
        seek/read an archive in place (parse_afs et al)."""
        return _FileView(self.f, self.find(path))


class _FileView:
    def __init__(self, f, rec):
        self.f = f
        self.base = rec['lba'] * SECTOR
        self.size = rec['size']
        self.pos = 0

    def seek(self, off, whence=0):
        if whence == 0:
            self.pos = off
        elif whence == 1:
            self.pos += off
        else:
            self.pos = self.size + off
        return self.pos

    def tell(self):
        return self.pos

    def read(self, n=-1):
        if n < 0:
            n = self.size - self.pos
        n = max(0, min(n, self.size - self.pos))
        self.f.seek(self.base + self.pos)
        d = self.f.read(n)
        self.pos += len(d)
        return d


def main():
    args = sys.argv[1:]
    if not args:
        print(__doc__)
        return 1
    image = args[0]
    with Iso(image) as iso:
        if '--ls' in args or len(args) == 1:
            for path, size in iso.walk():
                print('%10d  %s' % (size, path))
        if '--cat' in args:
            path = args[args.index('--cat') + 1]
            data = iso.read(path)
            if '--out' in args:
                out = args[args.index('--out') + 1]
                with open(out, 'wb') as o:
                    o.write(data)
                print('wrote %d bytes -> %s' % (len(data), out))
            else:
                sys.stdout.buffer.write(data)
    return 0


if __name__ == '__main__':
    sys.exit(main())
