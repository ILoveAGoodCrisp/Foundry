"""Minimal, dependency-free (numpy + zlib) TIFF reader/writer for blend maps.

Why not let Blender load/save the TIFF?
Blend maps are *channel packed*: the alpha channel is the 4th material weight,
not transparency.  Any premultiply / unpremultiply step in an image pipeline
silently destroys RGB wherever alpha is 0.  Reading and writing the bytes
ourselves guarantees every channel round-trips exactly.

Supported for reading: 8-bit, 1/3/4+ samples, chunky or planar, strips or
tiles, compression none / LZW / PackBits / Deflate, predictor 1 or 2.
Writing: uncompressed 8-bit RGBA, chunky, strips, ExtraSamples = 0
(unspecified), which is how Photoshop writes an RGB image with an alpha
channel, so Photoshop reopens it as an alpha channel rather than as
transparency.

All arrays use TIFF row order (row 0 = top of the image).
"""

import struct
import zlib

import numpy as np


class TiffError(Exception):
    pass


_TYPE_SIZES = {1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 6: 1, 7: 1, 8: 2, 9: 4, 10: 8, 11: 4, 12: 8, 16: 8}
_TYPE_FMT = {1: "B", 3: "H", 4: "I", 6: "b", 8: "h", 9: "i", 16: "Q", 11: "f", 12: "d"}


# ----------------------------------------------------------------------------
# decompression
# ----------------------------------------------------------------------------

def _lzw_decode(data):
    """TIFF flavour LZW (MSB-first, early change, 9-12 bit codes)."""
    out = bytearray()
    table = [bytes((i,)) for i in range(256)] + [b"", b""]
    code_len = 9
    bitbuf = 0
    bitcnt = 0
    prev = None
    append = table.append
    n = len(data)
    pos = 0
    while True:
        while bitcnt < code_len:
            if pos >= n:
                return bytes(out)
            bitbuf = (bitbuf << 8) | data[pos]
            pos += 1
            bitcnt += 8
        bitcnt -= code_len
        code = (bitbuf >> bitcnt) & ((1 << code_len) - 1)
        bitbuf &= (1 << bitcnt) - 1

        if code == 256:  # clear
            del table[258:]
            code_len = 9
            prev = None
            continue
        if code == 257:  # end of information
            break
        if prev is None:
            entry = table[code]
            out += entry
            prev = entry
            continue
        if code < len(table):
            entry = table[code]
            append(prev + entry[:1])
        else:
            entry = prev + prev[:1]
            append(entry)
        out += entry
        prev = entry
        nt = len(table)
        if nt == 511:
            code_len = 10
        elif nt == 1023:
            code_len = 11
        elif nt == 2047:
            code_len = 12
    return bytes(out)


def _packbits_decode(data):
    out = bytearray()
    i = 0
    n = len(data)
    while i < n:
        h = data[i]
        i += 1
        if h < 128:
            out += data[i:i + h + 1]
            i += h + 1
        elif h > 128:
            out += bytes((data[i],)) * (257 - h)
            i += 1
    return bytes(out)


def _decompress(raw, compression):
    if compression == 1:
        return raw
    if compression == 5:
        return _lzw_decode(raw)
    if compression in (8, 32946):
        return zlib.decompress(raw)
    if compression == 32773:
        return _packbits_decode(raw)
    raise TiffError("Unsupported TIFF compression type %d" % compression)


# ----------------------------------------------------------------------------
# reading
# ----------------------------------------------------------------------------

def _read_ifd(buf, offset, bo):
    (count,) = struct.unpack_from(bo + "H", buf, offset)
    tags = {}
    for i in range(count):
        e = offset + 2 + i * 12
        tag, typ, cnt = struct.unpack_from(bo + "HHI", buf, e)
        size = _TYPE_SIZES.get(typ, 1) * cnt
        voff = e + 8 if size <= 4 else struct.unpack_from(bo + "I", buf, e + 8)[0]
        if typ in _TYPE_FMT:
            vals = struct.unpack_from(bo + _TYPE_FMT[typ] * cnt, buf, voff)
        elif typ in (5, 10):
            fmt = "I" if typ == 5 else "i"
            r = struct.unpack_from(bo + fmt * (2 * cnt), buf, voff)
            vals = tuple(r[j] / r[j + 1] if r[j + 1] else 0.0 for j in range(0, len(r), 2))
        else:
            vals = buf[voff:voff + size]
        tags[tag] = vals
    return tags


def read_tiff(path):
    """Return (pixels uint8 [H, W, C], info dict). Row 0 is the TOP row."""
    with open(path, "rb") as f:
        buf = f.read()
    if buf[:2] == b"II":
        bo = "<"
    elif buf[:2] == b"MM":
        bo = ">"
    else:
        raise TiffError("Not a TIFF file")
    magic, ifd_off = struct.unpack_from(bo + "HI", buf, 2)
    if magic != 42:
        raise TiffError("BigTIFF / unknown TIFF variant is not supported")
    t = _read_ifd(buf, ifd_off, bo)

    w = t[256][0]
    h = t[257][0]
    spp = t.get(277, (1,))[0]
    bps = t.get(258, (8,))
    if any(b != 8 for b in bps):
        raise TiffError("Only 8 bits per channel textures are supported (found %s)" % (bps,))
    comp = t.get(259, (1,))[0]
    planar = t.get(284, (1,))[0]
    predictor = t.get(317, (1,))[0]
    photometric = t.get(262, (2,))[0]

    tiled = 322 in t
    if tiled:
        tw, th = t[322][0], t[323][0]
        offsets, counts = t[324], t[325]
    else:
        rps = t.get(278, (h,))[0]
        rps = min(rps, h)
        offsets, counts = t[273], t[279]

    planes = spp if planar == 2 else 1
    cpp = 1 if planar == 2 else spp  # channels per chunk
    out = np.zeros((planes, h, w, cpp), dtype=np.uint8)

    def decode(idx, ch_w, ch_h):
        raw = _decompress(buf[offsets[idx]:offsets[idx] + counts[idx]], comp)
        need = ch_w * ch_h * cpp
        arr = np.frombuffer(raw, dtype=np.uint8)
        if arr.size < need:
            arr = np.concatenate([arr, np.zeros(need - arr.size, np.uint8)])
        arr = arr[:need].reshape(ch_h, ch_w, cpp)
        if predictor == 2:
            arr = np.cumsum(arr, axis=1, dtype=np.uint8)
        return arr

    if tiled:
        across = (w + tw - 1) // tw
        down = (h + th - 1) // th
        per_plane = across * down
        for p in range(planes):
            for ty in range(down):
                for tx in range(across):
                    tile = decode(p * per_plane + ty * across + tx, tw, th)
                    y0, x0 = ty * th, tx * tw
                    y1, x1 = min(y0 + th, h), min(x0 + tw, w)
                    out[p, y0:y1, x0:x1] = tile[:y1 - y0, :x1 - x0]
    else:
        strips_per_plane = (h + rps - 1) // rps
        for p in range(planes):
            for s in range(strips_per_plane):
                y0 = s * rps
                rows = min(rps, h - y0)
                out[p, y0:y0 + rows] = decode(p * strips_per_plane + s, w, rows)

    if planar == 2:
        img = np.ascontiguousarray(np.moveaxis(out[:, :, :, 0], 0, -1))
    else:
        img = out[0]

    if photometric in (0, 1):  # greyscale
        if photometric == 0:
            img[..., 0] = 255 - img[..., 0]
        grey = img[..., :1]
        rest = img[..., 1:]
        img = np.concatenate([grey, grey, grey, rest], axis=-1)
    elif photometric != 2:
        raise TiffError("Unsupported TIFF photometric interpretation %d" % photometric)

    info = {"width": w, "height": h, "channels": img.shape[-1], "compression": comp}
    return img, info


SLOW_COMPRESSION = {5, 32773}   # LZW and PackBits are decoded in Python (Deflate uses zlib)


def read_header(path):
    """The first image's layout without decoding it: dict(width, height, spp, bps, compression,
    photometric, extra) or None if the file isn't a TIFF this module reads."""
    try:
        with open(path, "rb") as f:
            buf = f.read(1 << 16)
        bo = {b"II": "<", b"MM": ">"}.get(buf[:2])
        if bo is None:
            return None
        magic, ifd_off = struct.unpack_from(bo + "HI", buf, 2)
        if magic != 42:
            return None
        if ifd_off + 2 > len(buf):
            with open(path, "rb") as f:
                buf = f.read()
        t = _read_ifd(buf, ifd_off, bo)
        return dict(width=t[256][0], height=t[257][0], spp=t.get(277, (1,))[0], bps=tuple(t.get(258, (8,))),
                    compression=t.get(259, (1,))[0], photometric=t.get(262, (2,))[0],
                    extra=tuple(t.get(338, ())))
    except Exception:  # noqa: BLE001
        return None


PHOTOSHOP_LAYERS_TAG = 37724   # ImageSourceData: Photoshop's layers, next to the flattened image


def has_photoshop_layers(path):
    """Does this TIFF carry Photoshop layer data?  Only the tag directory is read.  Our writer
    saves just the flattened RGBA, so writing over such a file drops its layers."""
    try:
        with open(path, "rb") as f:
            head = f.read(8)
            bo = {b"II": "<", b"MM": ">"}.get(head[:2])
            if bo is None or len(head) < 8:
                return False
            magic, ifd_off = struct.unpack_from(bo + "HI", head, 2)
            if magic != 42:
                return False
            f.seek(ifd_off)
            raw = f.read(2)
            if len(raw) < 2:
                return False
            (count,) = struct.unpack_from(bo + "H", raw)
            entries = f.read(12 * count)
        return any(struct.unpack_from(bo + "H", entries, 12 * i)[0] == PHOTOSHOP_LAYERS_TAG
                   for i in range(len(entries) // 12))
    except OSError:
        return False


def rgba_channels(header):
    """How many of R, G, B, A the file really has once greyscale is expanded (alpha missing: 3)."""
    spp = header["spp"]
    return min(4, spp + 2) if header["photometric"] in (0, 1) else min(4, spp)


def read_tiff_rgba(path):
    """Return uint8 [H, W, 4]; missing alpha becomes 0 (no 4th material)."""
    img, info = read_tiff(path)
    c = img.shape[-1]
    if c >= 4:
        return np.ascontiguousarray(img[..., :4]), info
    rgba = np.zeros(img.shape[:2] + (4,), np.uint8)
    rgba[..., :c] = img
    return rgba, info


# ----------------------------------------------------------------------------
# writing
# ----------------------------------------------------------------------------

def write_tiff_rgba(path, rgba):
    """Write uint8 [H, W, 4] (row 0 = top) as an uncompressed RGBA TIFF."""
    rgba = np.ascontiguousarray(rgba, dtype=np.uint8)
    h, w, c = rgba.shape
    if c != 4:
        raise TiffError("write_tiff_rgba expects 4 channels")
    row_bytes = w * 4
    rps = max(1, min(h, 65536 // row_bytes))
    nstrips = (h + rps - 1) // rps

    pixel_data = rgba.tobytes()
    header_size = 8
    entries = []  # (tag, type, count, value_bytes)

    def short(v):
        return struct.pack("<" + "H" * len(v), *v)

    def long(v):
        return struct.pack("<" + "I" * len(v), *v)

    strip_counts = [min(rps, h - i * rps) * row_bytes for i in range(nstrips)]

    tags = [
        (256, 4, [w]),
        (257, 4, [h]),
        (258, 3, [8, 8, 8, 8]),
        (259, 3, [1]),
        (262, 3, [2]),
        (273, 4, None),  # strip offsets, filled in later
        (277, 3, [4]),
        (278, 4, [rps]),
        (279, 4, strip_counts),
        (282, 5, [(72, 1)]),
        (283, 5, [(72, 1)]),
        (284, 3, [1]),
        (296, 3, [2]),
        (338, 3, [0]),  # ExtraSamples: unspecified (an alpha *channel*, not transparency)
    ]

    n = len(tags)
    ifd_size = 2 + n * 12 + 4
    extra_off = header_size + ifd_size
    # lay out out-of-line values
    extra = bytearray()
    layout = {}
    for tag, typ, vals in tags:
        if tag == 273:
            data_len = 4 * nstrips
        elif typ == 5:
            data_len = 8 * len(vals)
        else:
            data_len = (2 if typ == 3 else 4) * len(vals)
        if data_len > 4:
            layout[tag] = extra_off + len(extra)
            extra += b"\0" * data_len
            if len(extra) % 2:
                extra += b"\0"
    pixel_off = extra_off + len(extra)
    strip_offsets = [pixel_off + i * rps * row_bytes for i in range(nstrips)]

    ifd = bytearray(struct.pack("<H", n))
    for tag, typ, vals in tags:
        if tag == 273:
            vals = strip_offsets
        if typ == 5:
            payload = b"".join(struct.pack("<II", a, b) for a, b in vals)
            count = len(vals)
        elif typ == 3:
            payload = short(vals)
            count = len(vals)
        else:
            payload = long(vals)
            count = len(vals)
        if tag in layout:
            off = layout[tag] - extra_off
            extra[off:off + len(payload)] = payload
            ifd += struct.pack("<HHII", tag, typ, count, layout[tag])
        else:
            ifd += struct.pack("<HHI", tag, typ, count) + payload.ljust(4, b"\0")
    ifd += struct.pack("<I", 0)

    with open(path, "wb") as f:
        f.write(b"II" + struct.pack("<HI", 42, header_size))
        f.write(ifd)
        f.write(extra)
        f.write(pixel_data)
