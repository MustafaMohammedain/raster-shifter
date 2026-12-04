"""Plan and apply raster shifts using GDAL/OSR + NumPy (zero external dependencies).

Two ways of writing the output:
  patch   - GeoTIFF, no Z shift: copy the file byte for byte and overwrite only
            the georeferencing tags. Pixels, overviews, compression and COG
            layout are untouched.
  rewrite - anything else (Z shift, non-GeoTIFF input, georeferencing kept in
            sidecar files): read and write the pixels block by block.
"""

import contextlib
import datetime as _dt
import json
import logging
import math
import os
import shutil
import tempfile
from dataclasses import dataclass, asdict

import numpy as np
from osgeo import gdal

from . import __version__, tiffpatch
from .inspect import (
    affine6_to_gt,
    close_gdal,
    gt_to_affine6,
    inspect_raster,
    numpy_to_gdal_dtype,
    open_gdal,
)
from .units import (
    DEFAULT_UNIT,
    UNITS,
    east_metres_for_dlon,
    metres_to_degrees,
    north_metres_for_dlat,
    to_metres,
)

DEFAULT_SUFFIX = "_shifted"
GEO_WARN_M = 0.01          # warn when a degree shift drifts more than 1 cm across the raster
TAG_PREFIX = "RASTERSHIFT_"
_COPY_CHUNK = 8 * 1024 * 1024
_LOG = logging.getLogger(__name__)


class CancelledError(Exception):
    """Raised when the user cancels a running shift operation."""


@dataclass
class ShiftRequest:
    dx: float = 0.0          # east, in `unit`
    dy: float = 0.0          # north, in `unit`
    unit: str = DEFAULT_UNIT
    dz: float = 0.0          # added to every valid pixel value, as is

    def validate(self):
        if self.unit not in UNITS:
            raise ValueError(f"Unknown unit '{self.unit}'.")
        for k in ("dx", "dy", "dz"):
            v = float(getattr(self, k))
            if not math.isfinite(v):
                raise ValueError(f"{k} must be a finite number.")
            setattr(self, k, v)
        if self.dx == 0 and self.dy == 0 and self.dz == 0:
            raise ValueError("All shifts are zero; nothing to do.")


class _Overflow(Exception):
    pass


# --------------------------------------------------------------------------- plan

def output_path_for(path, out_dir=None, suffix=DEFAULT_SUFFIX):
    stem = os.path.splitext(os.path.basename(path))[0]
    folder = out_dir or os.path.dirname(os.path.abspath(path))
    return os.path.join(folder, f"{stem}{suffix}.tif")


def _is_int(dtype):
    return np.issubdtype(np.dtype(dtype), np.integer)


def plan_shift(path, req, out_dir=None, suffix=DEFAULT_SUFFIX, overwrite=False, output_path=None):
    """Work out exactly what will be done to `path`. Writes nothing."""
    req.validate()
    info = inspect_raster(path)
    p = {
        "input": info,
        "request": asdict(req),
        "warnings": [],
        "errors": [],
        "dx_crs": 0.0,
        "dy_crs": 0.0,
        "dz": req.dz,
    }

    # ---- horizontal
    if req.dx or req.dy:
        if not info["has_georef"]:
            p["errors"].append("Raster has no georeferencing to shift.")
        elif info["crs"] is None:
            p["errors"].append("Raster has no CRS, so the shift units cannot be interpreted.")
        elif info["geographic"]:
            dx_m, dy_m = to_metres(req.dx, req.unit), to_metres(req.dy, req.unit)
            a, inv_f = info["ellipsoid_a"], info["ellipsoid_inv_f"]
            lats = [c[1] for c in info["corners"]]
            lat_c = (max(lats) + min(lats)) / 2.0
            dlon, dlat = metres_to_degrees(dx_m, dy_m, lat_c, a, inv_f)
            p["dx_crs"], p["dy_crs"] = dlon, dlat
            drift = 0.0
            for lat in (max(lats), min(lats)):
                drift = max(
                    drift,
                    abs(east_metres_for_dlon(dlon, lat, a, inv_f) - dx_m),
                    abs(north_metres_for_dlat(dlat, lat, a, inv_f) - dy_m),
                )
            p["geo_center_lat"] = lat_c
            p["geo_drift_m"] = drift
            if drift > GEO_WARN_M:
                p["warnings"].append(
                    f"Geographic CRS: shift converted at latitude {lat_c:.4f}°. "
                    f"Across this raster the ground shift varies by up to {drift * 1000:.1f} mm."
                )
        else:
            fac = info["unit_factor"]
            if not fac:
                p["errors"].append("Could not read the CRS linear unit.")
            else:
                p["dx_crs"] = to_metres(req.dx, req.unit) / fac
                p["dy_crs"] = to_metres(req.dy, req.unit) / fac

    # ---- vertical
    out_dtype = info["dtype"]
    if req.dz:
        if info["count"] != 1:
            p["errors"].append(f"Z shift needs a single-band raster; this one has {info['count']} bands.")
        elif _is_int(out_dtype) and not float(req.dz).is_integer():
            out_dtype = "float32"
            p["warnings"].append(f"{info['dtype']} cannot hold a fractional Z shift; output will be float32.")
        if info["lossy"]:
            p["warnings"].append(
                f"Input uses lossy {info['compression'].upper()} compression; "
                "output will use lossless DEFLATE."
            )
    p["out_dtype"] = out_dtype

    # ---- method
    if not req.dz and info["patchable"]:
        p["method"] = "patch"
    else:
        p["method"] = "rewrite"
        if not req.dz and info["patch_reason"]:
            p["warnings"].append(
                f"Pixels will be rewritten ({info['patch_reason']}); values are copied unchanged."
            )
        if not req.dz and info["lossy"]:
            p["warnings"].append(
                f"Input uses lossy {info['compression'].upper()} compression; "
                "output will use lossless DEFLATE to avoid recompression loss."
            )

    # ---- geometry preview
    a, b, c, d, e, f = info["transform"]
    nc, nf = c + p["dx_crs"], f + p["dy_crs"]
    p["new_transform"] = [a, b, nc, d, e, nf]
    p["new_corners"] = [
        (nc + a * x + b * y, nf + d * x + e * y)
        for x, y in [(0, 0), (info["width"], 0), (info["width"], info["height"]), (0, info["height"])]
    ]

    # ---- output
    out = os.path.abspath(output_path) if output_path else output_path_for(path, out_dir, suffix)
    p["output"] = out
    if os.path.normcase(os.path.abspath(out)) == os.path.normcase(os.path.abspath(path)):
        p["errors"].append("Output would overwrite the input; change the suffix or folder.")
    elif os.path.exists(out) and not overwrite:
        p["errors"].append(f"Output already exists: {os.path.basename(out)}")
    p["ok"] = not p["errors"]
    return p


# --------------------------------------------------------------------------- apply

def _stamp(p):
    r = p["request"]
    return {
        TAG_PREFIX + "DX": repr(r["dx"]),
        TAG_PREFIX + "DY": repr(r["dy"]),
        TAG_PREFIX + "UNIT": r["unit"],
        TAG_PREFIX + "DX_CRS": repr(p["dx_crs"]),
        TAG_PREFIX + "DY_CRS": repr(p["dy_crs"]),
        TAG_PREFIX + "DZ": repr(r["dz"]),
        TAG_PREFIX + "SOURCE": p["input"]["name"],
        TAG_PREFIX + "DATE": _dt.datetime.now().isoformat(timespec="seconds"),
        TAG_PREFIX + "VERSION": __version__,
    }


def _close(a, b, tol=1e-9):
    return all(abs(x - y) <= tol * max(1.0, abs(x), abs(y)) for x, y in zip(a, b))


def _copy_with_cancel(src, dst, progress, cancel_check):
    total = os.path.getsize(src) or 1
    copied = 0
    with open(src, "rb") as fin, open(dst, "wb") as fout:
        while True:
            if cancel_check():
                raise CancelledError("Cancelled by user.")
            chunk = fin.read(_COPY_CHUNK)
            if not chunk:
                break
            fout.write(chunk)
            copied += len(chunk)
            progress(0.05 + 0.60 * min(1.0, copied / total), "Copying file")


def _apply_patch(p, progress, cancel_check):
    src, out = p["input"]["path"], p["output"]
    out_dir = os.path.dirname(out)
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
    tmp = out + ".part"
    try:
        progress(0.05, "Copying file")
        _copy_with_cancel(src, tmp, progress, cancel_check)
        if cancel_check():
            raise CancelledError("Cancelled by user.")
        progress(0.70, "Updating georeferencing tags")
        tiffpatch.patch_shift(tmp, p["dx_crs"], p["dy_crs"])
        if not p["input"]["is_cog"]:
            # A plain GeoTIFF can take extra metadata without layout concerns.
            with open_gdal(tmp, gdal.GA_Update) as ds:
                meta = dict(ds.GetMetadata() or {})
                meta.update(_stamp(p))
                ds.SetMetadata(meta)
                ds.FlushCache()
            ds = None
        with open_gdal(tmp, gdal.GA_ReadOnly) as ds:
            gt = ds.GetGeoTransform(can_return_null=True)
            if gt is None:
                raise tiffpatch.PatchError("Patched file has no readable geotransform.")
            got = gt_to_affine6(gt)
        ds = None
        if not _close(got, p["new_transform"]):
            raise tiffpatch.PatchError(
                "Georeferencing read back does not match "
                "(the input may use a sidecar .aux.xml or world file)."
            )
        os.replace(tmp, out)
    except Exception:
        if os.path.exists(tmp):
            with contextlib.suppress(OSError):
                os.remove(tmp)
        raise
    return {"bytes_changed": "georeferencing tags only", "metadata_embedded": not p["input"]["is_cog"]}


def _creation_options(info, out_dtype):
    comp = info["compression"]
    if comp in ("none", ""):
        comp = None
    elif info["lossy"] or comp not in (
        "deflate", "lzw", "zstd", "lzma", "packbits", "lerc", "lerc_deflate", "lerc_zstd"
    ):
        comp = "deflate"

    opts = {"TILED": "YES", "BLOCKXSIZE": 256, "BLOCKYSIZE": 256, "BIGTIFF": "IF_SAFER"}
    bs = info.get("blocksize")
    if info["tiled"] and bs and bs[0] % 16 == 0 and bs[1] % 16 == 0:
        opts["BLOCKYSIZE"], opts["BLOCKXSIZE"] = bs
    if comp:
        opts["COMPRESS"] = comp.upper()
        if comp in ("deflate", "lzw", "zstd", "lzma"):
            opts["PREDICTOR"] = 3 if np.issubdtype(np.dtype(out_dtype), np.floating) else 2
        if comp.startswith("lerc"):
            opts["MAX_Z_ERROR"] = 0
    if info["count"] > 1 and info.get("interleave") in ("pixel", "band"):
        opts["INTERLEAVE"] = info["interleave"].upper()
    return opts


def _opts_list(opts_dict):
    return [f"{k}={v}" for k, v in opts_dict.items()]


def _write_pixels(p, dst_path, out_dtype, progress, cancel_check):
    info, dz = p["input"], p["dz"]
    nd = info["nodata"]
    lo = hi = None
    if _is_int(out_dtype):
        ii = np.iinfo(out_dtype)
        lo, hi = ii.min, ii.max

    collisions = 0
    opts = _creation_options(info, out_dtype)
    gdal_dt = numpy_to_gdal_dtype(out_dtype)
    driver = gdal.GetDriverByName("GTiff")
    if driver is None:
        raise RuntimeError("GDAL GTiff driver is unavailable.")

    with open_gdal(info["path"], gdal.GA_ReadOnly) as src:
        dst = None
        try:
            dst = driver.Create(
                dst_path,
                src.RasterXSize,
                src.RasterYSize,
                src.RasterCount,
                gdal_dt,
                options=_opts_list(opts),
            )
            if dst is None:
                raise RuntimeError(gdal.GetLastErrorMsg() or f"Could not create {dst_path}")

            dst.SetGeoTransform(affine6_to_gt(p["new_transform"]))
            proj = src.GetProjection()
            if proj:
                dst.SetProjection(proj)

            for b in range(1, src.RasterCount + 1):
                dst_band = dst.GetRasterBand(b)
                if nd is not None:
                    dst_band.SetNoDataValue(float(nd))

            bx, by = dst.GetRasterBand(1).GetBlockSize()
            bx = bx or 256
            by = by or 256
            width, height = src.RasterXSize, src.RasterYSize

            windows = [
                (xoff, yoff, min(bx, width - xoff), min(by, height - yoff))
                for yoff in range(0, height, by)
                for xoff in range(0, width, bx)
            ]
            n = len(windows)
            count = src.RasterCount

            for i, (xoff, yoff, wx, wy) in enumerate(windows):
                if cancel_check():
                    raise CancelledError("Cancelled by user.")

                data = src.ReadAsArray(xoff, yoff, wx, wy)
                if data is None:
                    raise RuntimeError(gdal.GetLastErrorMsg() or "Failed reading raster block.")
                if count == 1 and data.ndim == 2:
                    data = data[np.newaxis, :, :]

                if dz:
                    work = data.astype("float64")
                    if nd is None:
                        valid = np.ones(work.shape, dtype=bool)
                    elif isinstance(nd, float) and math.isnan(nd):
                        valid = ~np.isnan(work)
                    else:
                        valid = work != nd
                    if np.issubdtype(work.dtype, np.floating):
                        valid &= ~np.isnan(work)
                    work[valid] += dz
                    if lo is not None and valid.any():
                        v = work[valid]
                        if v.min() < lo or v.max() > hi:
                            raise _Overflow()
                    if nd is not None and not (isinstance(nd, float) and math.isnan(nd)):
                        collisions += int(np.count_nonzero(work[valid] == nd))
                    data = work.astype(out_dtype)
                elif data.dtype != np.dtype(out_dtype):
                    data = data.astype(out_dtype)

                for b in range(1, count + 1):
                    dst.GetRasterBand(b).WriteArray(data[b - 1], xoff, yoff)

                if i % 16 == 0 or i == n - 1:
                    progress(0.05 + 0.75 * (i + 1) / n, f"Writing pixels {i + 1}/{n} blocks")

            # Carry over descriptive metadata + stamp
            meta = dict(src.GetMetadata() or {})
            meta.update(_stamp(p))
            dst.SetMetadata(meta)

            for b in range(1, count + 1):
                sb = src.GetRasterBand(b)
                db = dst.GetRasterBand(b)
                desc = sb.GetDescription()
                if desc:
                    db.SetDescription(desc)
                unit_type = sb.GetUnitType()
                if unit_type:
                    db.SetUnitType(unit_type)
                bmeta = sb.GetMetadata()
                if bmeta:
                    db.SetMetadata(bmeta)
                try:
                    ci = sb.GetColorInterpretation()
                    if ci is not None:
                        db.SetColorInterpretation(ci)
                except (RuntimeError, ValueError, TypeError) as exc:
                    _LOG.debug("Skipping color interpretation on band %d: %s", b, exc)
                try:
                    ct = sb.GetColorTable()
                    if ct is not None:
                        db.SetColorTable(ct)
                except (RuntimeError, ValueError, TypeError) as exc:
                    _LOG.debug("Skipping color table on band %d: %s", b, exc)
                scale = sb.GetScale()
                if scale is not None and scale != 1.0:
                    db.SetScale(scale)
                offset = sb.GetOffset()
                if offset is not None and offset != 0.0:
                    db.SetOffset(offset)

            dst.FlushCache()
        finally:
            close_gdal(dst)
            dst = None
    return collisions


def _resampling_name(dtype):
    return "AVERAGE" if np.issubdtype(np.dtype(dtype), np.floating) else "NEAREST"


def _apply_rewrite(p, progress, cancel_check):
    info, out = p["input"], p["output"]
    out_dtype = p["out_dtype"]
    out_dir = os.path.dirname(out)
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
    tmpdir = tempfile.mkdtemp(prefix="rastershift_", dir=out_dir or None)
    tmp = os.path.join(tmpdir, "stage.tif")
    notes = {}
    try:
        try:
            collisions = _write_pixels(p, tmp, out_dtype, progress, cancel_check)
        except _Overflow:
            out_dtype = "float32"
            notes["promoted"] = f"Values went outside {info['dtype']} range; output written as float32."
            progress(0.05, "Range overflow, retrying as float32")
            collisions = _write_pixels(p, tmp, out_dtype, progress, cancel_check)

        if cancel_check():
            raise CancelledError("Cancelled by user.")

        if collisions:
            notes["nodata_collisions"] = (
                f"{collisions} shifted pixels now equal the NoData value "
                f"({info['nodata']}) and will read as NoData."
            )

        rs_name = _resampling_name(out_dtype)
        if info["is_cog"]:
            progress(0.85, "Writing Cloud Optimized GeoTIFF")
            opts = _creation_options(info, out_dtype)
            cog_opts = [
                "BIGTIFF=IF_SAFER",
                f"OVERVIEW_RESAMPLING={rs_name}",
                f"BLOCKSIZE={opts.get('BLOCKXSIZE', 512)}",
            ]
            if "COMPRESS" in opts:
                cog_opts.append(f"COMPRESS={opts['COMPRESS']}")
                if "PREDICTOR" in opts:
                    cog_opts.append("PREDICTOR=YES")
                if "MAX_Z_ERROR" in opts:
                    cog_opts.append("MAX_Z_ERROR=0")
            final = os.path.join(tmpdir, "final.tif")
            cog_ds = None
            try:
                cog_ds = gdal.Translate(final, tmp, format="COG", creationOptions=cog_opts)
                if cog_ds is None:
                    raise RuntimeError(gdal.GetLastErrorMsg() or "Failed to write COG output.")
                cog_ds.FlushCache()
            finally:
                close_gdal(cog_ds)
                cog_ds = None
        else:
            final = tmp
            if info["overviews"]:
                progress(0.85, "Building overviews")
                with open_gdal(final, gdal.GA_Update) as ds:
                    res = ds.BuildOverviews(rs_name, info["overviews"])
                    if res != 0:
                        raise RuntimeError(gdal.GetLastErrorMsg() or "Failed building overviews.")
                    ds.FlushCache()
                ds = None

        if cancel_check():
            raise CancelledError("Cancelled by user.")

        progress(0.95, "Finalising")
        os.replace(final, out)
        notes["out_dtype"] = out_dtype
        return notes
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def apply_plan(p, progress=None, cancel_check=None):
    """Execute a plan from plan_shift(). Returns a result dict."""
    progress = progress or (lambda f, m: None)
    cancel_check = cancel_check or (lambda: False)
    if not p.get("ok"):
        raise ValueError("; ".join(p["errors"]) or "Plan is not valid.")
    method = p["method"]
    if method == "patch":
        try:
            notes = _apply_patch(p, progress, cancel_check)
        except tiffpatch.PatchError as exc:
            method = "rewrite"
            p["warnings"].append(f"Tag patch not possible ({exc}); pixels rewritten instead.")
            notes = _apply_rewrite(p, progress, cancel_check)
    else:
        notes = _apply_rewrite(p, progress, cancel_check)
    progress(1.0, "Done")
    return {
        "input": p["input"]["path"],
        "output": p["output"],
        "method": method,
        "dx_crs": p["dx_crs"],
        "dy_crs": p["dy_crs"],
        "dz": p["dz"],
        "warnings": p["warnings"],
        **notes,
    }


# --------------------------------------------------------------------------- batch

def run_batch(paths, req, out_dir=None, suffix=DEFAULT_SUFFIX, overwrite=False,
              progress=None, write_log=True, cancel_check=None):
    """Plan and apply a shift to every path. Never stops on one file's failure."""
    progress = progress or (lambda i, n, f, m: None)
    cancel_check = cancel_check or (lambda: False)
    results = []
    n = len(paths)
    for i, path in enumerate(paths):
        if cancel_check():
            results.append({"input": path, "status": "cancelled", "errors": ["Cancelled by user."]})
            continue
        name = os.path.basename(path)
        try:
            p = plan_shift(path, req, out_dir, suffix, overwrite)
            if not p["ok"]:
                results.append({"input": path, "status": "skipped", "errors": p["errors"]})
                continue
            r = apply_plan(p, lambda f, m: progress(i, n, f, f"{name}: {m}"), cancel_check=cancel_check)
            r["status"] = "done"
            results.append(r)
        except CancelledError:
            results.append({"input": path, "status": "cancelled", "errors": ["Cancelled by user."]})
        except Exception as exc:
            results.append({"input": path, "status": "failed", "errors": [str(exc)]})

    log_path = None
    if write_log and results:
        folder = out_dir or os.path.dirname(os.path.abspath(paths[0]))
        stamp = _dt.datetime.now().strftime("%Y%m%d_%H%M%S")
        log_path = os.path.join(folder, f"rastershift_log_{stamp}.json")
        try:
            with open(log_path, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "tool": "Raster Shifter",
                        "version": __version__,
                        "request": asdict(req),
                        "results": results,
                    },
                    f,
                    indent=2,
                    default=str,
                )
        except OSError:
            log_path = None
    return results, log_path
