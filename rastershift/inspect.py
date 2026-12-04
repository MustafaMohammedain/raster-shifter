"""Read what the shifter needs to know about a raster."""

import os

import rasterio

from . import tiffpatch
from .units import WGS84_A, WGS84_INV_F

LOSSY_COMPRESSION = {"jpeg", "webp", "jxl"}
SUPPORTED_EXT = (".tif", ".tiff", ".gtif", ".img", ".vrt", ".jp2", ".dem", ".asc", ".bil", ".nc")


def _ellipsoid(crs):
    try:
        from pyproj import CRS as PCRS
        e = PCRS.from_wkt(crs.to_wkt()).ellipsoid
        if e is not None and e.semi_major_metre:
            return e.semi_major_metre, (e.inverse_flattening or 0.0), e.name
    except Exception:
        pass
    return WGS84_A, WGS84_INV_F, "WGS 84 (assumed)"


def _corners(t, width, height):
    pts = [(0, 0), (width, 0), (width, height), (0, height)]
    return [(t.c + t.a * x + t.b * y, t.f + t.d * x + t.e * y) for x, y in pts]


def inspect_raster(path):
    """Return a plain dict describing `path`. Raises on unreadable files."""
    info = {"path": os.path.abspath(path), "name": os.path.basename(path)}
    with rasterio.open(path) as ds:
        t = ds.transform
        struct = ds.tags(ns="IMAGE_STRUCTURE")
        comp = ds.compression.value.lower() if ds.compression else "none"
        info.update(
            driver=ds.driver,
            width=ds.width,
            height=ds.height,
            count=ds.count,
            dtype=ds.dtypes[0],
            dtypes=list(ds.dtypes),
            nodata=ds.nodata,
            transform=list(t)[:6],
            res=(abs(t.a), abs(t.e)),
            rotated=bool(t.b or t.d),
            has_georef=not t.is_identity,
            compression=comp,
            lossy=comp in LOSSY_COMPRESSION,
            is_cog=struct.get("LAYOUT", "").upper() == "COG",
            tiled=bool(ds.profile.get("tiled", False)),
            blocksize=ds.block_shapes[0] if ds.block_shapes else None,
            interleave=(ds.interleaving.value.lower() if ds.interleaving else None),
            overviews=ds.overviews(1),
            corners=_corners(t, ds.width, ds.height),
            size_bytes=os.path.getsize(path) if os.path.isfile(path) else None,
        )
        crs = ds.crs
        if crs is None:
            info.update(crs=None, crs_name="None", geographic=False, unit_name=None, unit_factor=None)
        else:
            name = crs.to_string()
            try:
                from pyproj import CRS as PCRS
                name = PCRS.from_wkt(crs.to_wkt()).name
            except Exception:
                pass
            info.update(crs=crs.to_string(), crs_name=name, geographic=bool(crs.is_geographic))
            if crs.is_geographic:
                a, inv_f, ell = _ellipsoid(crs)
                info.update(unit_name="degree", unit_factor=None,
                            ellipsoid=ell, ellipsoid_a=a, ellipsoid_inv_f=inv_f)
            else:
                try:
                    uname, ufac = crs.linear_units_factor
                except Exception:
                    uname, ufac = None, None
                info.update(unit_name=uname, unit_factor=ufac)

    # Can the lossless in-place tag patch be used?
    patchable, reason = False, ""
    if info["driver"] != "GTiff":
        reason = f"{info['driver']} is not a GeoTIFF"
    else:
        try:
            g = tiffpatch.find_georef(path)
            if g is None:
                reason = "georeferencing is not stored inside the TIFF"
            else:
                patchable = True
        except tiffpatch.PatchError as e:
            reason = str(e)
    info["patchable"] = patchable
    info["patch_reason"] = reason
    return info
