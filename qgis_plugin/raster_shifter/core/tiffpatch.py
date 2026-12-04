"""Lossless GeoTIFF shift by patching georeferencing tags in place.

The georeferencing of a GeoTIFF lives in one of two tags of the first IFD:
  ModelTiepointTag       (33922): sets of (I, J, K, X, Y, Z) doubles
  ModelTransformationTag (34264): 4x4 matrix of doubles, translation at [3], [7]
Both are fixed-size arrays of doubles, so a shift only changes their values,
never their size. Overwriting those bytes keeps every other byte of the file,
including pixel data, overviews, metadata and the COG layout, identical.
"""

import struct

TAG_TIEPOINT = 33922
TAG_PIXELSCALE = 33550
TAG_TRANSFORM = 34264
TYPE_DOUBLE = 12


class PatchError(Exception):
    pass


def _read_ifd_entries(f, endian, big):
    """Yield (tag, type, count, value_offset_position, value_or_offset, inline) for IFD 0."""
    f.seek(0)
    head = f.read(16)
    if big:
        ifd_off = struct.unpack(endian + "Q", head[8:16])[0]
        f.seek(ifd_off)
        n = struct.unpack(endian + "Q", f.read(8))[0]
        entry_size, cnt_fmt, off_fmt, inline = 20, "Q", "Q", 8
    else:
        ifd_off = struct.unpack(endian + "I", head[4:8])[0]
        f.seek(ifd_off)
        n = struct.unpack(endian + "H", f.read(2))[0]
        entry_size, cnt_fmt, off_fmt, inline = 12, "I", "I", 4
    if n > 10000:
        raise PatchError("Unreasonable IFD entry count; file may be damaged.")
    base = f.tell()
    raw = f.read(n * entry_size)
    for i in range(n):
        e = raw[i * entry_size:(i + 1) * entry_size]
        tag, typ = struct.unpack(endian + "HH", e[0:4])
        if big:
            count = struct.unpack(endian + cnt_fmt, e[4:12])[0]
            value_pos = base + i * entry_size + 12
            value = struct.unpack(endian + off_fmt, e[12:20])[0]
        else:
            count = struct.unpack(endian + cnt_fmt, e[4:8])[0]
            value_pos = base + i * entry_size + 8
            value = struct.unpack(endian + off_fmt, e[8:12])[0]
        yield tag, typ, count, value_pos, value, inline


def _header(f):
    f.seek(0)
    h = f.read(4)
    if h[:2] == b"II":
        endian = "<"
    elif h[:2] == b"MM":
        endian = ">"
    else:
        raise PatchError("Not a TIFF file.")
    magic = struct.unpack(endian + "H", h[2:4])[0]
    if magic == 42:
        return endian, False
    if magic == 43:
        return endian, True
    raise PatchError("Not a TIFF file.")


def find_georef(path):
    """Return a description of the internal georeferencing tags, or None if absent."""
    with open(path, "rb") as f:
        endian, big = _header(f)
        found = {}
        for tag, typ, count, value_pos, value, inline in _read_ifd_entries(f, endian, big):
            if tag in (TAG_TIEPOINT, TAG_TRANSFORM, TAG_PIXELSCALE):
                if typ != TYPE_DOUBLE:
                    raise PatchError(f"Tag {tag} is not stored as doubles.")
                nbytes = count * 8
                data_pos = value_pos if nbytes <= inline else value
                f.seek(data_pos)
                vals = list(struct.unpack(endian + "d" * count, f.read(nbytes)))
                found[tag] = {"pos": data_pos, "count": count, "values": vals}
        if TAG_TRANSFORM in found:
            if found[TAG_TRANSFORM]["count"] != 16:
                raise PatchError("ModelTransformationTag does not hold 16 values.")
            return {"kind": "transform", "endian": endian, **found[TAG_TRANSFORM]}
        if TAG_TIEPOINT in found:
            if found[TAG_TIEPOINT]["count"] % 6 != 0:
                raise PatchError("ModelTiepointTag length is not a multiple of 6.")
            return {"kind": "tiepoint", "endian": endian, **found[TAG_TIEPOINT]}
        return None


def patch_shift(path, dx, dy):
    """Add (dx, dy), in CRS units, to the internal georeferencing of `path` in place.

    Returns the number of bytes changed. Raises PatchError if the file has no
    internal georeferencing tags that can be shifted this way.
    """
    info = find_georef(path)
    if info is None:
        raise PatchError("No internal GeoTIFF georeferencing tags found.")
    vals = list(info["values"])
    if info["kind"] == "transform":
        vals[3] += dx
        vals[7] += dy
    else:
        for i in range(0, len(vals), 6):
            vals[i + 3] += dx
            vals[i + 4] += dy
    packed = struct.pack(info["endian"] + "d" * len(vals), *vals)
    with open(path, "r+b") as f:
        f.seek(info["pos"])
        f.write(packed)
    return len(packed)
