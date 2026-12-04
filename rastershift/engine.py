"""Plan and apply raster shifts.

Two ways of writing the output:
  patch   - GeoTIFF, no Z shift: copy the file byte for byte and overwrite only
            the georeferencing tags. Pixels, overviews, compression and COG
            layout are untouched.
  rewrite - anything else (Z shift, non-GeoTIFF input, georeferencing kept in
            sidecar files): read and write the pixels block by block.
"""

import datetime as _dt
import json
import math
import os
import shutil
import tempfile
from dataclasses import dataclass, asdict

import numpy as np
import rasterio
import rasterio.shutil as rshutil
from affine import Affine
from rasterio.enums import Resampling
from rasterio.windows import Window

from . import __version__, tiffpatch
from .inspect import inspect_raster
from .units import (UNITS, DEFAULT_UNIT, to_metres, metres_to_degrees,
                    east_metres_for_dlon, north_metres_for_dlat)

DEFAULT_SUFFIX = "_shifted"
GEO_WARN_M = 0.01          # warn when a degree shift drifts more than 1 cm across the raster
TAG_PREFIX = "RASTERSHIFT_"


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


def plan_shift(path, req, out_dir=None, suffix=DEFAULT_SUFFIX, overwrite=False):
    """Work out exactly what will be done to `path`. Writes nothing."""
    req.validate()
    info = inspect_raster(path)
    p = {"input": info, "request": asdict(req), "warnings": [], "errors": [],
         "dx_crs": 0.0, "dy_crs": 0.0, "dz": req.dz}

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
            # how far the real ground shift drifts from the request across the raster
            drift = 0.0
            for lat in (max(lats), min(lats)):
                drift = max(drift,
                            abs(east_metres_for_dlon(dlon, lat, a, inv_f) - dx_m),
                            abs(north_metres_for_dlat(dlat, lat, a, inv_f) - dy_m))
            p["geo_center_lat"] = lat_c
            p["geo_drift_m"] = drift
            if drift > GEO_WARN_M:
                p["warnings"].append(
                    f"Geographic CRS: shift converted at latitude {lat_c:.4f}°. "
                    f"Across this raster the ground shift varies by up to {drift * 1000:.1f} mm.")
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
            p["warnings"].append(f"Input uses lossy {info['compression'].upper()} compression; "
                                 "output will use lossless DEFLATE.")
    p["out_dtype"] = out_dtype

    # ---- method
    if not req.dz and info["patchable"]:
        p["method"] = "patch"
    else:
        p["method"] = "rewrite"
        if not req.dz and info["patch_reason"]:
            p["warnings"].append(f"Pixels will be rewritten ({info['patch_reason']}); "
                                 "values are copied unchanged.")
        if not req.dz and info["lossy"]:
            p["warnings"].append(f"Input uses lossy {info['compression'].upper()} compression; "
                                 "output will use lossless DEFLATE to avoid recompression loss.")

    # ---- geometry preview
    t = Affine(*info["transform"])
    nt = Affine(t.a, t.b, t.c + p["dx_crs"], t.d, t.e, t.f + p["dy_crs"])
    p["new_transform"] = list(nt)[:6]
    p["new_corners"] = [(nt.c + nt.a * x + nt.b * y, nt.f + nt.d * x + nt.e * y)
                        for x, y in [(0, 0), (info["width"], 0),
                                     (info["width"], info["height"]), (0, info["height"])]]

    # ---- output
    out = output_path_for(path, out_dir, suffix)
    p["output"] = out
    if os.path.abspath(out) == os.path.abspath(path):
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


def _apply_patch(p, progress):
    src, out = p["input"]["path"], p["output"]
    progress(0.05, "Copying file")
    tmp = out + ".part"
    shutil.copyfile(src, tmp)
    try:
        progress(0.7, "Updating georeferencing tags")
        tiffpatch.patch_shift(tmp, p["dx_crs"], p["dy_crs"])
        if not p["input"]["is_cog"]:
            # A plain GeoTIFF can take extra metadata without layout concerns.
            with rasterio.open(tmp, "r+") as ds:
                ds.update_tags(**_stamp(p))
        with rasterio.open(tmp) as ds:
            got = list(ds.transform)[:6]
        if not _close(got, p["new_transform"]):
            raise tiffpatch.PatchError("Georeferencing read back does not match "
                                       "(the input may use a sidecar .aux.xml or world file).")
        os.replace(tmp, out)
    except Exception:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise
    return {"bytes_changed": "georeferencing tags only", "metadata_embedded": not p["input"]["is_cog"]}


def _creation_options(info, out_dtype, has_dz):
    comp = info["compression"]
    if comp in ("none",):
        comp = None
    elif info["lossy"] or comp not in ("deflate", "lzw", "zstd", "lzma", "packbits", "lerc",
                                       "lerc_deflate", "lerc_zstd"):
        comp = "deflate"
    opts = {"tiled": True, "blockxsize": 256, "blockysize": 256, "BIGTIFF": "IF_SAFER"}
    bs = info.get("blocksize")
    if info["tiled"] and bs and bs[0] % 16 == 0 and bs[1] % 16 == 0:
        opts["blockysize"], opts["blockxsize"] = bs
    if comp:
        opts["compress"] = comp
        if comp in ("deflate", "lzw", "zstd", "lzma"):
            opts["predictor"] = 3 if np.issubdtype(np.dtype(out_dtype), np.floating) else 2
        if comp.startswith("lerc"):
            opts["MAX_Z_ERROR"] = 0
    if info["count"] > 1 and info.get("interleave") in ("pixel", "band"):
        opts["interleave"] = info["interleave"]
    return opts


def _write_pixels(p, dst_path, out_dtype, progress):
    info, dz = p["input"], p["dz"]
    nd = info["nodata"]
    lo = hi = None
    if _is_int(out_dtype):
        ii = np.iinfo(out_dtype)
        lo, hi = ii.min, ii.max
    collisions = 0
    opts = _creation_options(info, out_dtype, bool(dz))
    with rasterio.open(info["path"]) as src:
        profile = {
            "driver": "GTiff", "width": src.width, "height": src.height, "count": src.count,
            "dtype": out_dtype, "crs": src.crs, "transform": Affine(*p["new_transform"]),
            "nodata": nd, **opts,
        }
        with rasterio.open(dst_path, "w", **profile) as dst:
            windows = [w for _, w in dst.block_windows(1)]
            n = len(windows)
            for i, w in enumerate(windows):
                data = src.read(window=w)
                if dz:
                    work = data.astype("float64")
                    if nd is None:
                        valid = np.ones(work.shape, bool)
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
                dst.write(data, window=w)
                if i % 16 == 0 or i == n - 1:
                    progress(0.05 + 0.75 * (i + 1) / n, f"Writing pixels {i + 1}/{n} blocks")
            # carry over descriptive metadata
            dst.update_tags(**src.tags())
            dst.update_tags(**_stamp(p))
            for b in range(1, src.count + 1):
                if src.descriptions[b - 1]:
                    dst.set_band_description(b, src.descriptions[b - 1])
                if src.units and src.units[b - 1]:
                    dst.set_band_unit(b, src.units[b - 1])
                dst.update_tags(b, **src.tags(b))
            try:
                dst.colorinterp = src.colorinterp
            except Exception:
                pass
            try:
                dst.write_colormap(1, src.colormap(1))
            except Exception:
                pass
            if src.scales and any(s != 1 for s in src.scales):
                dst.scales = src.scales
            if src.offsets and any(o != 0 for o in src.offsets):
                dst.offsets = src.offsets
    return collisions


def _resampling_for(dtype):
    return Resampling.average if np.issubdtype(np.dtype(dtype), np.floating) else Resampling.nearest


def _apply_rewrite(p, progress):
    info, out = p["input"], p["output"]
    out_dtype = p["out_dtype"]
    tmpdir = tempfile.mkdtemp(prefix="rastershift_", dir=os.path.dirname(out) or None)
    tmp = os.path.join(tmpdir, "stage.tif")
    notes = {}
    try:
        try:
            collisions = _write_pixels(p, tmp, out_dtype, progress)
        except _Overflow:
            out_dtype = "float32"
            notes["promoted"] = f"Values went outside {info['dtype']} range; output written as float32."
            progress(0.05, "Range overflow, retrying as float32")
            collisions = _write_pixels(p, tmp, out_dtype, progress)
        if collisions:
            notes["nodata_collisions"] = (f"{collisions} shifted pixels now equal the NoData value "
                                          f"({info['nodata']}) and will read as NoData.")
        rs = _resampling_for(out_dtype)
        if info["is_cog"]:
            progress(0.85, "Writing Cloud Optimized GeoTIFF")
            opts = _creation_options(info, out_dtype, bool(p["dz"]))
            cog = {"driver": "COG", "BIGTIFF": "IF_SAFER",
                   "OVERVIEW_RESAMPLING": rs.name.upper(),
                   "BLOCKSIZE": opts.get("blockxsize", 512)}
            if "compress" in opts:
                cog["compress"] = opts["compress"]
                if "predictor" in opts:
                    cog["predictor"] = "YES"
                if "MAX_Z_ERROR" in opts:
                    cog["MAX_Z_ERROR"] = 0
            final = os.path.join(tmpdir, "final.tif")
            rshutil.copy(tmp, final, **cog)
        else:
            final = tmp
            if info["overviews"]:
                progress(0.85, "Building overviews")
                with rasterio.open(final, "r+") as ds:
                    ds.build_overviews(info["overviews"], rs)
                    ds.update_tags(ns="rio_overview", resampling=rs.name)
        progress(0.95, "Finalising")
        os.replace(final, out)
        notes["out_dtype"] = out_dtype
        return notes
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def apply_plan(p, progress=None):
    """Execute a plan from plan_shift(). Returns a result dict."""
    progress = progress or (lambda f, m: None)
    if not p.get("ok"):
        raise ValueError("; ".join(p["errors"]) or "Plan is not valid.")
    method = p["method"]
    if method == "patch":
        try:
            notes = _apply_patch(p, progress)
        except tiffpatch.PatchError as e:
            # Fall back to the pixel path; it reads georeferencing the way GDAL does.
            method = "rewrite"
            p["warnings"].append(f"Tag patch not possible ({e}); pixels rewritten instead.")
            notes = _apply_rewrite(p, progress)
    else:
        notes = _apply_rewrite(p, progress)
    progress(1.0, "Done")
    return {"input": p["input"]["path"], "output": p["output"], "method": method,
            "dx_crs": p["dx_crs"], "dy_crs": p["dy_crs"], "dz": p["dz"],
            "warnings": p["warnings"], **notes}


# --------------------------------------------------------------------------- batch

def run_batch(paths, req, out_dir=None, suffix=DEFAULT_SUFFIX, overwrite=False,
              progress=None, write_log=True):
    """Plan and apply a shift to every path. Never stops on one file's failure."""
    progress = progress or (lambda i, n, f, m: None)
    results = []
    n = len(paths)
    for i, path in enumerate(paths):
        name = os.path.basename(path)
        try:
            p = plan_shift(path, req, out_dir, suffix, overwrite)
            if not p["ok"]:
                results.append({"input": path, "status": "skipped", "errors": p["errors"]})
                continue
            r = apply_plan(p, lambda f, m: progress(i, n, f, f"{name}: {m}"))
            r["status"] = "done"
            results.append(r)
        except Exception as e:
            results.append({"input": path, "status": "failed", "errors": [str(e)]})
    log_path = None
    if write_log and results:
        folder = out_dir or os.path.dirname(os.path.abspath(paths[0]))
        stamp = _dt.datetime.now().strftime("%Y%m%d_%H%M%S")
        log_path = os.path.join(folder, f"rastershift_log_{stamp}.json")
        try:
            with open(log_path, "w", encoding="utf-8") as f:
                json.dump({"tool": "Raster Shifter", "version": __version__,
                           "request": asdict(req), "results": results}, f, indent=2, default=str)
        except OSError:
            log_path = None
    return results, log_path
