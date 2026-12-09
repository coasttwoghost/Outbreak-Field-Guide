"""Minimal PS2 TIM2 decoder (4/8-bit CLUT with CSM1 unswizzle, 32-bit). decode(bytes) -> [PIL.Image].

File 2's .tex files (and File 1's romdata *.tex) are MOMO archives of LZ-compressed TIM2s:
'MOMO', u32 count, then count x (u32 offset, u32 size). Each member is compressed as
16-bit units: a u16 control word, read MSB first, 0 = copy one literal u16, 1 = a back-reference
u16 t, distance t & 0x7ff and length t >> 11 (length 0 = the next u16 holds it), both in u16s.
Distance 0 ends the stream. A stream may
hold several TIM2 files back to back (romdata cockpit.tex). unlz() inflates one member; momo() lists the members.
"""
import struct
try:
    from PIL import Image
except ImportError:   # the packaged bridge (pack3d.py) carries no Pillow
    from minipil import Image


def unlz(d):
    p, out, n = 0, [], len(d)
    while p + 2 <= n:
        c = struct.unpack_from('<H', d, p)[0]; p += 2
        for b in range(15, -1, -1):
            if p + 2 > n:
                break
            v = struct.unpack_from('<H', d, p)[0]; p += 2
            if not (c >> b) & 1:
                out.append(v)
                continue
            dist, ln = v & 0x7ff, v >> 11
            if dist == 0:
                return struct.pack('<%dH' % len(out), *out)
            if ln == 0:
                ln = struct.unpack_from('<H', d, p)[0]; p += 2
            assert dist <= len(out), (dist, len(out))
            for _ in range(ln):
                out.append(out[-dist])
    return struct.pack('<%dH' % len(out), *out)


def momo(d):
    assert d[:4] == b'MOMO', d[:4]
    return [d[o:o + s] for o, s in struct.iter_unpack('<II', d[8:8 + 8 * struct.unpack_from('<I', d, 4)[0]])]


def decode_tex(d):
    """A .tex file (MOMO or a single compressed TIM2) -> [PIL.Image]."""
    out = []
    for x in (momo(d) if d[:4] == b'MOMO' else [d]):
        x = x if x[:4] == b'TIM2' else unlz(x)
        o = 0
        while x[o:o + 4] == b'TIM2':           # one stream can hold several TIM2 files back to back
            end = 0x80 if x[o + 5] else 0x10
            for _ in range(struct.unpack_from('<H', x, o + 6)[0]):
                end += struct.unpack_from('<I', x, o + end)[0]
            out += decode(x[o:o + end])
            o += end
        assert o == len(x), (o, len(x))
    return out


def decode(d):
    assert d[:4]==b'TIM2', d[:4]
    align=d[5]; n=struct.unpack_from('<H',d,6)[0]
    o=0x80 if align else 0x10
    out=[]
    for _ in range(n):
        tot,clut,img,hs,ncol,pf,mm,ct,it,w,h=struct.unpack_from('<IIIHHBBBBHH',d,o)
        px=d[o+hs:o+hs+img]; cl=d[o+hs+img:o+hs+img+clut]
        if it in (4,5):
            cbytes={1:2,2:3,3:4}[ct&0x3f]
            pal=[]
            for i in range(ncol):
                c=cl[i*cbytes:(i+1)*cbytes]
                if cbytes==4: r,g,b,a=c
                elif cbytes==3: r,g,b=c; a=0x80
                else:
                    v=c[0]|c[1]<<8; r=(v&31)<<3; g=(v>>5&31)<<3; b=(v>>10&31)<<3; a=0x80 if v&0x8000 else 0
                pal.append((r,g,b,min(255,a*2)))
            if it==5 and not (ct&0x80) and ncol==256:
                # CSM1 swizzle
                p2=pal[:]
                for i in range(256):
                    j=(i&~0x18)|((i&0x08)<<1)|((i&0x10)>>1); p2[i]=pal[j]
                pal=p2
            if it==5: idx=px[:w*h]
            else: idx=bytes(v for b in px[:w*h//2] for v in (b&15,b>>4))
            im=Image.new('RGBA',(w,h)); im.putdata([pal[i] for i in idx])
        elif it==3:
            im=Image.frombytes('RGBA',(w,h),px[:w*h*4])
            im=Image.merge('RGBA',[*im.split()[:3],im.split()[3].point(lambda a:min(255,a*2))])
        else:
            raise ValueError('img type %d'%it)
        out.append(im); o+=tot
    return out
if __name__=='__main__':
    import sys
    for f in sys.argv[1:]:
        ims=decode(open(f,'rb').read())
        for k,im in enumerate(ims): im.save(f+'.%d.png'%k); print(f,im.size)
