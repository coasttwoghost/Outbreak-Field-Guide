"""The few Pillow calls the 3D-pack extractors make, in plain Python (zlib + struct), for the packaged bridge.

The bridge exe builds the guide's 3D pack from the player's own ISO (pack3d.py, distribution plan task 5) and must
stay small, so it carries no Pillow. The extractors import Pillow when it is there (the repo, unchanged output) and
fall back to this module when it is not:

    try:
        from PIL import Image
    except ImportError:
        from minipil import Image

Covered: Image.new / frombytes ('RGBA' or 'P'), putdata, putpalette, info['transparency'], split / point / merge
(tim2.py's alpha doubling), tobytes, width / height / size, save (PNG, to a path or a file object; optimize and
transparency accepted), and Image.open(...).convert('RGBA').getdata() for PNGs this module or Pillow wrote (8-bit
grey, RGB, RGBA, palette, grey-alpha; no interlace). The pixels come out the same as Pillow's; the PNG bytes do not
(Pillow's optimize picks other filters), so compare decoded pixels, not files.
"""
import struct
import zlib

__all__ = ['Image']


def _chunk(kind, data):
    return struct.pack('>I', len(data)) + kind + data + struct.pack('>I', zlib.crc32(kind + data) & 0xFFFFFFFF)


class _Img:
    def __init__(self, mode, size, data=None):
        if mode not in ('RGBA', 'P', 'L'):
            raise ValueError(f'minipil: mode {mode} not supported')
        self.mode, self.size = mode, (int(size[0]), int(size[1]))
        n = self.size[0] * self.size[1] * (4 if mode == 'RGBA' else 1)
        self._px = bytearray(data[:n]) if data is not None else bytearray(n)
        if len(self._px) < n:
            self._px.extend(bytes(n - len(self._px)))
        self._pal = None
        self.info = {}

    width = property(lambda s: s.size[0])
    height = property(lambda s: s.size[1])

    # ── filling
    def putdata(self, seq):
        if self.mode == 'RGBA':
            b = bytearray()
            for p in seq:
                b += bytes(p) if len(p) == 4 else bytes((*p, 255))
        else:
            b = bytearray(seq)
        self._px[:len(b)] = b

    def putpalette(self, pal):
        self._pal = bytes(pal[:768])

    def tobytes(self):
        return bytes(self._px)

    # ── tim2.py: Image.merge('RGBA', [*im.split()[:3], im.split()[3].point(f)])
    def split(self):
        if self.mode != 'RGBA':
            return (self,)
        return tuple(_Img('L', self.size, self._px[k::4]) for k in range(4))

    def point(self, f):
        lut = bytes(max(0, min(255, int(f(i)))) for i in range(256))
        return _Img(self.mode, self.size, self._px.translate(lut))

    # ── reading back (extract_item_models.rgba_textures)
    def convert(self, mode):
        if mode != 'RGBA':
            raise ValueError('minipil: convert to RGBA only')
        if self.mode == 'RGBA':
            return self
        out = _Img('RGBA', self.size)
        if self.mode == 'L':
            out._px[0::4] = out._px[1::4] = out._px[2::4] = self._px
            out._px[3::4] = b'\xff' * (len(self._px))
            return out
        pal = self._pal or bytes(768)
        tr = self.info.get('transparency') or b''
        if isinstance(tr, int):
            tr = bytes(255 if i != tr else 0 for i in range(256))
        lut = [bytes((pal[3 * i], pal[3 * i + 1], pal[3 * i + 2], tr[i] if i < len(tr) else 255)) for i in range(256)]
        out._px = bytearray(b''.join(lut[i] for i in self._px))
        return out

    def getdata(self):
        if self.mode == 'RGBA':
            p = self._px
            return [tuple(p[i:i + 4]) for i in range(0, len(p), 4)]
        return list(self._px)

    get_flattened_data = getdata

    # ── writing
    def save(self, fp, format=None, optimize=False, transparency=None, **_):
        w, h = self.size
        if self.mode == 'RGBA':
            ct, bpp = 6, 4
        elif self.mode == 'P':
            ct, bpp = 3, 1
        else:
            ct, bpp = 0, 1
        stride = w * bpp
        raw = bytearray()
        px = self._px
        for y in range(h):
            raw.append(0)
            raw += px[y * stride:(y + 1) * stride]
        out = b'\x89PNG\r\n\x1a\n' + _chunk(b'IHDR', struct.pack('>IIBBBBB', w, h, 8, ct, 0, 0, 0))
        if self.mode == 'P':
            out += _chunk(b'PLTE', self._pal or bytes(768))
            tr = transparency if transparency is not None else self.info.get('transparency')
            if tr:
                out += _chunk(b'tRNS', bytes(tr).rstrip(b'\xff') or b'\xff')
        out += _chunk(b'IDAT', zlib.compress(bytes(raw), 9 if optimize else 6)) + _chunk(b'IEND', b'')
        if hasattr(fp, 'write'):
            fp.write(out)
        else:
            with open(fp, 'wb') as f:
                f.write(out)


def _paeth(a, b, c):
    p = a + b - c
    pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
    return a if pa <= pb and pa <= pc else b if pb <= pc else c


def _open(fp):
    data = fp.read() if hasattr(fp, 'read') else open(fp, 'rb').read()
    if data[:8] != b'\x89PNG\r\n\x1a\n':
        raise ValueError('minipil: not a PNG')
    o, idat, pal, trns = 8, bytearray(), None, None
    while o < len(data):
        n, kind = struct.unpack_from('>I4s', data, o)
        body = data[o + 8:o + 8 + n]
        if kind == b'IHDR':
            w, h, depth, ct, _, _, lace = struct.unpack('>IIBBBBB', body)
        elif kind == b'PLTE':
            pal = body
        elif kind == b'tRNS':
            trns = body
        elif kind == b'IDAT':
            idat += body
        o += 12 + n
    if depth != 8 or lace:
        raise ValueError('minipil: 8-bit, non-interlaced PNGs only')
    bpp = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}[ct]
    raw, stride = zlib.decompress(bytes(idat)), w * bpp
    rows, prev, i = [], bytearray(stride), 0
    for _ in range(h):
        ft, line = raw[i], bytearray(raw[i + 1:i + 1 + stride]); i += 1 + stride
        for x in range(stride):
            a = line[x - bpp] if x >= bpp else 0
            b = prev[x]
            c = prev[x - bpp] if x >= bpp else 0
            if ft == 1:
                line[x] = (line[x] + a) & 255
            elif ft == 2:
                line[x] = (line[x] + b) & 255
            elif ft == 3:
                line[x] = (line[x] + ((a + b) >> 1)) & 255
            elif ft == 4:
                line[x] = (line[x] + _paeth(a, b, c)) & 255
        rows.append(line); prev = line
    px = b''.join(rows)
    if ct == 3:
        im = _Img('P', (w, h), px)
        im._pal = bytes(pal) + bytes(768 - len(pal))
        if trns:
            im.info['transparency'] = bytes(trns)
        return im
    if ct == 0:
        return _Img('L', (w, h), px)
    out = _Img('RGBA', (w, h))
    q = out._px
    if ct == 6:
        q[:] = px
    elif ct == 2:
        q[0::4], q[1::4], q[2::4], q[3::4] = px[0::3], px[1::3], px[2::3], b'\xff' * (w * h)
    else:   # grey + alpha
        q[0::4] = q[1::4] = q[2::4] = px[0::2]
        q[3::4] = px[1::2]
    return out


class Image:
    """The module-level names the extractors use (Image.new, Image.frombytes, Image.merge, Image.open)."""
    @staticmethod
    def new(mode, size, color=None):
        return _Img(mode, size)

    @staticmethod
    def frombytes(mode, size, data):
        return _Img(mode, size, data)

    @staticmethod
    def merge(mode, bands):
        if mode != 'RGBA' or len(bands) != 4:
            raise ValueError('minipil: merge RGBA only')
        out = _Img('RGBA', bands[0].size)
        for k, b in enumerate(bands):
            out._px[k::4] = b._px
        return out

    open = staticmethod(_open)
