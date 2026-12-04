"""Read what Raster Shifter needs to know about a raster using GDAL/OSR."""

import logging
import os
from contextlib import contextmanager

import numpy as np
from osgeo import gdal, gdal_array, osr

from . import tiffpatch
from .units import WGS84_A, WGS84_INV_F

LOSSY_COMPRESSION = {"jpeg", "webp", "jxl"}
SUPPORTED_EXT = (".tif", ".tiff", ".gtif", ".img", ".vrt", ".jp2", ".dem", ".asc", ".bil", ".nc")
_LOG = logging.getLogger(__name__)

_GDAL_TO_DTYPE = {
    gdal.GDT_Byte: "uint8",
    gdal.GDT_UInt16: "uint16",
    gdal.GDT_Int16: "int16",
    gdal.GDT_UInt32: "uint32",
    gdal.GDT_Int32: "int32",
    gdal.GDT_Float32: "float32",
    gdal.GDT_Float64: "float64",
}
for _attr, _name in (
    ("GDT_Int8", "int8"),
    ("GDT_UInt64", "uint64"),
    ("GDT_Int64", "int64"),
):
    if hasattr(gdal, _attr):
        _GDAL_TO_DTYPE[getattr(gdal, _attr)] = _name

DTYPE_TO_GDAL = {v: k for k, v in _GDAL_TO_DTYPE.items()}


def gdal_dtype_name(gdal_type):
    """Return the NumPy dtype name (e.g. 'float32') for a GDAL data type constant."""
    name = _GDAL_TO_DTYPE.get(gdal_type)
    if name is not None:
        return name
    np_code = gdal_array.GDALTypeCodeToNumericTypeCode(gdal_type)
    if np_code is not None:
        return np.dtype(np_code).name
    return gdal.GetDataTypeName(gdal_type).lower()


def numpy_to_gdal_dtype(dtype_name):
    """Return the GDAL data type constant for a NumPy dtype name."""
    norm = np.dtype(dtype_name).name
    if norm in DTYPE_TO_GDAL:
        return DTYPE_TO_GDAL[norm]
    code = gdal_array.NumericTypeCodeToGDALTypeCode(np.dtype(norm).type)
    if code is None:
        raise ValueError(f"Unsupported GDAL data type: {dtype_name}")
    return code


def close_gdal(ds):
    """Immediately close and release a GDAL dataset handle (safe on GDAL 3.x and 4.x)."""
    if ds is not None:
        if hasattr(ds, "Close"):
            ds.Close()


@contextmanager
def open_gdal(path, access=gdal.GA_ReadOnly):
    """Open a GDAL dataset and guarantee its handle is released on exit."""
    ds = None
    try:
        ds = gdal.Open(path, access)
    except RuntimeError as exc:
        raise RuntimeError(str(exc)) from exc
    if ds is None:
        msg = gdal.GetLastErrorMsg() or f"Could not open raster: {path}"
        raise RuntimeError(msg)
    try:
        yield ds
    finally:
        close_gdal(ds)
        ds = None


def gt_to_affine6(gt):
    """Convert GDAL GeoTransform (c, a, b, f, d, e) to Affine6 [a, b, c, d, e, f]."""
    return [float(gt[1]), float(gt[2]), float(gt[0]),
            float(gt[4]), float(gt[5]), float(gt[3])]


def affine6_to_gt(t):
    """Convert Affine6 [a, b, c, d, e, f] to GDAL GeoTransform (c, a, b, f, d, e)."""
    return (float(t[2]), float(t[0]), float(t[1]),
            float(t[5]), float(t[3]), float(t[4]))


def _corners(t, width, height):
    a, b, c, d, e, f = t
    pts = [(0, 0), (width, 0), (width, height), (0, height)]
    return [(c + a * x + b * y, f + d * x + e * y) for x, y in pts]


def _read_srs(ds):
    srs = None
    if hasattr(ds, "GetSpatialRef"):
        srs = ds.GetSpatialRef()
    if srs is None:
        wkt = ds.GetProjection()
        if wkt:
            srs = osr.SpatialReference()
            srs.ImportFromWkt(wkt)
    if srs is None or not srs.ExportToWkt():
        return None
    return srs


def _ellipsoid(srs):
    try:
        a = srs.GetSemiMajor()
        inv_f = srs.GetInvFlattening()
        name = srs.GetAttrValue("SPHEROID", 0) or "WGS 84 (assumed)"
        if a and a > 0:
            return float(a), float(inv_f or 0.0), name
    except (RuntimeError, ValueError, TypeError) as exc:
        _LOG.debug("Falling back to WGS 84 ellipsoid: %s", exc)
    return WGS84_A, WGS84_INV_F, "WGS 84 (assumed)"


def _overviews(band, width, height):
    count = band.GetOverviewCount()
    if not count:
        return []
    factors = []
    for i in range(count):
        ov = band.GetOverview(i)
        if ov is not None and ov.XSize > 0 and ov.YSize > 0:
            fx = round(width / ov.XSize)
            fy = round(height / ov.YSize)
            factors.append(max(2, max(fx, fy)))
    return factors


def inspect_raster(path):
    """Return a plain dict describing `path`. Raises on unreadable files."""
    abs_path = os.path.abspath(path)
    info = {"path": abs_path, "name": os.path.basename(abs_path)}

    with open_gdal(abs_path, gdal.GA_ReadOnly) as ds:
        width = ds.RasterXSize
        height = ds.RasterYSize
        count = ds.RasterCount
        if count < 1:
            raise RuntimeError("Raster contains no bands.")

        driver_obj = ds.GetDriver()
        driver = driver_obj.ShortName if driver_obj is not None else "Unknown"

        gt = ds.GetGeoTransform(can_return_null=True)
        if gt is None:
            has_georef = False
            t = [1.0, 0.0, 0.0, 0.0, 1.0, 0.0]
        else:
            has_georef = tuple(gt) != (0.0, 1.0, 0.0, 0.0, 0.0, 1.0)
            t = gt_to_affine6(gt)

        dtypes = [gdal_dtype_name(ds.GetRasterBand(i).DataType) for i in range(1, count + 1)]
        band1 = ds.GetRasterBand(1)
        nodata = band1.GetNoDataValue()

        struct = ds.GetMetadata("IMAGE_STRUCTURE") or {}
        comp = (struct.get("COMPRESSION") or "none").strip().lower()
        lossy = (comp in LOSSY_COMPRESSION) or ("jpeg" in comp)
        is_cog = struct.get("LAYOUT", "").upper() == "COG"

        bx, by = band1.GetBlockSize()
        tiled = bool(
            (bx > 0 and by > 0)
            and ((bx != width) or (bx == by and bx >= 64 and bx % 16 == 0))
        )
        blocksize = (by, bx) if (bx > 0 and by > 0) else None
        interleave = (struct.get("INTERLEAVE") or "").strip().lower() or None

        info.update(
            driver=driver,
            width=width,
            height=height,
            count=count,
            dtype=dtypes[0],
            dtypes=dtypes,
            nodata=nodata,
            transform=t,
            res=(abs(t[0]), abs(t[4])),
            rotated=bool(t[1] or t[3]),
            has_georef=has_georef,
            compression=comp,
            lossy=lossy,
            is_cog=is_cog,
            tiled=tiled,
            blocksize=blocksize,
            interleave=interleave,
            overviews=_overviews(band1, width, height),
            corners=_corners(t, width, height),
            size_bytes=os.path.getsize(abs_path) if os.path.isfile(abs_path) else None,
        )

        srs = _read_srs(ds)
        if srs is None:
            info.update(crs=None, crs_name="None", geographic=False, unit_name=None, unit_factor=None)
        else:
            auth_name = srs.GetAuthorityName(None)
            auth_code = srs.GetAuthorityCode(None)
            crs_str = f"{auth_name}:{auth_code}" if (auth_name and auth_code) else (srs.GetName() or srs.ExportToWkt())
            crs_name = srs.GetName() or crs_str
            geographic = bool(srs.IsGeographic())
            info.update(crs=crs_str, crs_name=crs_name, geographic=geographic)
            if geographic:
                a, inv_f, ell = _ellipsoid(srs)
                info.update(
                    unit_name="degree",
                    unit_factor=None,
                    ellipsoid=ell,
                    ellipsoid_a=a,
                    ellipsoid_inv_f=inv_f,
                )
            else:
                try:
                    uname = srs.GetLinearUnitsName()
                    ufac = float(srs.GetLinearUnits())
                    if not (ufac > 0):
                        uname, ufac = None, None
                except Exception:
                    uname, ufac = None, None
                info.update(unit_name=uname, unit_factor=ufac)

    # Can the lossless in-place tag patch be used?
    patchable, reason = False, ""
    if info["driver"] != "GTiff":
        reason = f"{info['driver']} is not a GeoTIFF"
    else:
        try:
            g = tiffpatch.find_georef(abs_path)
            if g is None:
                reason = "georeferencing is not stored inside the TIFF"
            else:
                patchable = True
        except tiffpatch.PatchError as exc:
            reason = str(exc)
    info["patchable"] = patchable
    info["patch_reason"] = reason
    return info
