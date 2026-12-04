import hashlib
import json
import math
import os
import sys

import numpy as np
import pytest
import rasterio
import rasterio.shutil as rshutil
from affine import Affine
from rasterio.transform import from_origin

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from rastershift import tiffpatch                                      # noqa: E402
from rastershift.engine import ShiftRequest, plan_shift, apply_plan, run_batch  # noqa: E402
from rastershift.inspect import inspect_raster                         # noqa: E402
from rastershift.units import (to_metres, metres_to_degrees,           # noqa: E402
                               east_metres_for_dlon, north_metres_for_dlat)
from rastershift.cli import main as cli_main                           # noqa: E402

W = H = 300


def make(path, crs="EPSG:32640", dtype="float32", nodata=-9999.0, count=1,
         transform=None, compress="deflate", data=None, overviews=False):
    t = transform or from_origin(600000.0, 2600000.0, 0.5, 0.5)
    rng = np.random.default_rng(0)
    if data is None:
        if np.issubdtype(np.dtype(dtype), np.integer):
            data = rng.integers(10, 200, size=(count, H, W)).astype(dtype)
        else:
            data = (rng.random((count, H, W)) * 100 + 400).astype(dtype)
        if nodata is not None:
            data[:, :20, :20] = nodata
    prof = dict(driver="GTiff", width=W, height=H, count=count, dtype=dtype, crs=crs,
                transform=t, nodata=nodata, tiled=True, blockxsize=128, blockysize=128)
    if compress:
        prof["compress"] = compress
    with rasterio.open(path, "w", **prof) as ds:
        ds.write(data)
        if overviews:
            ds.build_overviews([2, 4])
    return str(path)


def sha(path):
    return hashlib.sha256(open(path, "rb").read()).hexdigest()


def pixel_hash(path):
    with rasterio.open(path) as ds:
        return hashlib.sha256(ds.read().tobytes()).hexdigest()


def run(path, req, **kw):
    p = plan_shift(path, req, **kw)
    assert p["ok"], p["errors"]
    return p, apply_plan(p)


# ---------------------------------------------------------------- units

def test_unit_factors():
    assert to_metres(1, "ft") == 0.3048
    assert math.isclose(to_metres(3937, "ftUS"), 1200)
    assert to_metres(250, "cm") == 2.5
    assert to_metres(5, "mm") == 0.005


def test_degree_conversion_matches_geodesic():
    from pyproj import Geod
    g = Geod(ellps="WGS84")
    lat = 23.6
    dlon, dlat = metres_to_degrees(10.0, 10.0, lat)
    _, _, d_e = g.inv(58.0, lat, 58.0 + dlon, lat)
    _, _, d_n = g.inv(58.0, lat, 58.0, lat + dlat)
    assert abs(d_e - 10.0) < 1e-4 and abs(d_n - 10.0) < 1e-4
    assert math.isclose(east_metres_for_dlon(dlon, lat), 10.0, rel_tol=1e-12)
    assert math.isclose(north_metres_for_dlat(dlat, lat), 10.0, rel_tol=1e-12)


# ---------------------------------------------------------------- horizontal

def test_patch_shift_metres_and_pixels_untouched(tmp_path):
    src = make(tmp_path / "a.tif", overviews=True)
    p, r = run(src, ShiftRequest(dx=1.25, dy=-0.8))
    assert r["method"] == "patch"
    with rasterio.open(r["output"]) as ds:
        assert math.isclose(ds.transform.c, 600001.25)
        assert math.isclose(ds.transform.f, 2599999.2)
        assert ds.overviews(1) == [2, 4]
        assert ds.tags()["RASTERSHIFT_DX"] == "1.25"
    assert pixel_hash(src) == pixel_hash(r["output"])


def test_round_trip_restores_exact_transform(tmp_path):
    src = make(tmp_path / "a.tif")
    _, r1 = run(src, ShiftRequest(dx=3.7, dy=-12.05))
    _, r2 = run(r1["output"], ShiftRequest(dx=-3.7, dy=12.05))
    with rasterio.open(src) as a, rasterio.open(r2["output"]) as b:
        assert all(math.isclose(x, y, abs_tol=1e-9) for x, y in zip(a.transform, b.transform))


def test_feet_projected_crs(tmp_path):
    src = make(tmp_path / "ny.tif", crs="EPSG:2263",
               transform=from_origin(1000000.0, 200000.0, 1.0, 1.0))
    p, r = run(src, ShiftRequest(dx=1.0, dy=0.0, unit="m"))
    assert math.isclose(p["dx_crs"], 3937 / 1200, rel_tol=1e-12)   # 1 m in US survey feet
    p2 = plan_shift(src, ShiftRequest(dx=1.0, unit="ftUS"), suffix="_b")
    assert math.isclose(p2["dx_crs"], 1.0, rel_tol=1e-12)


def test_geographic_crs_and_drift_warning(tmp_path):
    small = make(tmp_path / "g.tif", crs="EPSG:4326",
                 transform=from_origin(58.0, 23.7, 0.0001, 0.0001))
    p, r = run(small, ShiftRequest(dx=2.0, dy=1.0))
    assert p["dx_crs"] > 0 and p["dy_crs"] > 0
    assert not any("varies" in w for w in p["warnings"])
    big = make(tmp_path / "gbig.tif", crs="EPSG:4326",
               transform=from_origin(50.0, 30.0, 0.05, 0.05))   # 15 degrees tall
    pb = plan_shift(big, ShiftRequest(dx=100.0))
    assert any("varies" in w for w in pb["warnings"])


def test_rotated_transform_shifts_origin_only(tmp_path):
    t = Affine(0.5, 0.1, 600000.0, 0.1, -0.5, 2600000.0)
    src = make(tmp_path / "rot.tif", transform=t)
    _, r = run(src, ShiftRequest(dx=10, dy=5))
    with rasterio.open(r["output"]) as ds:
        nt = ds.transform
    assert math.isclose(nt.c, 600010) and math.isclose(nt.f, 2600005)
    assert (nt.a, nt.b, nt.d, nt.e) == (0.5, 0.1, 0.1, -0.5)


def test_cog_patch_changes_only_georef_bytes(tmp_path):
    plain = make(tmp_path / "p.tif")
    cog = str(tmp_path / "c.tif")
    rshutil.copy(plain, cog, driver="COG", compress="deflate")
    _, r = run(cog, ShiftRequest(dx=1.0, dy=1.0))
    a, b = open(cog, "rb").read(), open(r["output"], "rb").read()
    assert len(a) == len(b)
    diff = sum(1 for x, y in zip(a, b) if x != y)
    assert 0 < diff <= 48            # only the tiepoint doubles changed
    with rasterio.open(r["output"]) as ds:
        assert ds.tags(ns="IMAGE_STRUCTURE").get("LAYOUT") == "COG"
        assert math.isclose(ds.transform.c, 600001.0)


def test_non_geotiff_falls_back_to_rewrite(tmp_path):
    src = make(tmp_path / "a.tif")
    img = str(tmp_path / "a.img")
    rshutil.copy(src, img, driver="HFA")
    p, r = run(img, ShiftRequest(dx=1))
    assert r["method"] == "rewrite"
    assert pixel_hash(img) == pixel_hash(r["output"])


def test_multiband_rgb_patch(tmp_path):
    src = make(tmp_path / "rgb.tif", dtype="uint8", count=3, nodata=None)
    _, r = run(src, ShiftRequest(dx=0.3, dy=0.3))
    assert r["method"] == "patch"
    assert pixel_hash(src) == pixel_hash(r["output"])


# ---------------------------------------------------------------- vertical

def test_dz_keeps_nodata_and_adds_exactly(tmp_path):
    src = make(tmp_path / "dem.tif")
    _, r = run(src, ShiftRequest(dz=1.5))
    with rasterio.open(src) as a, rasterio.open(r["output"]) as b:
        x, y = a.read(1), b.read(1)
        assert b.nodata == -9999.0
        m = x == -9999.0
        assert np.array_equal(m, y == -9999.0)
        assert np.allclose(y[~m], x[~m] + np.float32(1.5), atol=1e-4)
        assert b.tags()["RASTERSHIFT_DZ"] == "1.5"


def test_dz_and_xy_together(tmp_path):
    src = make(tmp_path / "dem.tif")
    _, r = run(src, ShiftRequest(dx=2, dy=2, dz=-10))
    with rasterio.open(r["output"]) as b:
        assert math.isclose(b.transform.c, 600002)
    assert r["method"] == "rewrite"


def test_int_dem_fractional_dz_promotes(tmp_path):
    src = make(tmp_path / "i.tif", dtype="int16", nodata=-32768)
    p, r = run(src, ShiftRequest(dz=0.35))
    assert p["out_dtype"] == "float32"
    with rasterio.open(r["output"]) as b:
        assert b.dtypes[0] == "float32"
        y = b.read(1)
        assert np.all(y[:20, :20] == -32768)


def test_int_overflow_promotes(tmp_path):
    data = np.full((1, H, W), 250, dtype="uint8")
    src = make(tmp_path / "u.tif", dtype="uint8", nodata=0, data=data)
    _, r = run(src, ShiftRequest(dz=10))
    assert r["out_dtype"] == "float32" and "promoted" in r
    with rasterio.open(r["output"]) as b:
        assert np.all(b.read(1) == 260)


def test_nan_nodata(tmp_path):
    src = make(tmp_path / "n.tif", nodata=float("nan"))
    _, r = run(src, ShiftRequest(dz=1))
    with rasterio.open(src) as a, rasterio.open(r["output"]) as b:
        assert np.array_equal(np.isnan(a.read(1)), np.isnan(b.read(1)))


def test_dz_on_multiband_is_rejected(tmp_path):
    src = make(tmp_path / "rgb.tif", dtype="uint8", count=3, nodata=None)
    p = plan_shift(src, ShiftRequest(dz=1))
    assert not p["ok"]


def test_dz_on_cog_keeps_cog(tmp_path):
    plain = make(tmp_path / "p.tif")
    cog = str(tmp_path / "c.tif")
    rshutil.copy(plain, cog, driver="COG", compress="deflate")
    _, r = run(cog, ShiftRequest(dz=2))
    with rasterio.open(r["output"]) as b:
        assert b.tags(ns="IMAGE_STRUCTURE").get("LAYOUT") == "COG"
        assert b.tags()["RASTERSHIFT_DZ"] == "2.0"


def test_overviews_rebuilt_after_dz(tmp_path):
    src = make(tmp_path / "o.tif", overviews=True)
    _, r = run(src, ShiftRequest(dz=5))
    with rasterio.open(r["output"]) as b:
        assert b.overviews(1) == [2, 4]


# ---------------------------------------------------------------- safety / batch

def test_never_overwrites_without_flag(tmp_path):
    src = make(tmp_path / "a.tif")
    run(src, ShiftRequest(dx=1))
    p = plan_shift(src, ShiftRequest(dx=1))
    assert not p["ok"] and "exists" in p["errors"][0]
    assert plan_shift(src, ShiftRequest(dx=1), overwrite=True)["ok"]


def test_input_never_modified(tmp_path):
    src = make(tmp_path / "a.tif")
    before = sha(src)
    run(src, ShiftRequest(dx=1, dy=1))
    run(src, ShiftRequest(dz=1), suffix="_z")
    assert sha(src) == before


def test_zero_shift_rejected():
    with pytest.raises(ValueError):
        ShiftRequest().validate()


def test_batch_writes_log_and_survives_bad_file(tmp_path):
    good = make(tmp_path / "a.tif")
    bad = tmp_path / "bad.tif"
    bad.write_text("not a raster")
    out = tmp_path / "out"
    out.mkdir()
    results, log = run_batch([good, str(bad)], ShiftRequest(dx=1), out_dir=str(out))
    assert [r["status"] for r in results] == ["done", "failed"]
    data = json.load(open(log))
    assert data["request"]["dx"] == 1


def test_cli_dry_run_writes_nothing(tmp_path, capsys):
    src = make(tmp_path / "a.tif")
    code = cli_main([src, "--dx", "1", "--dry-run"])
    assert code == 0
    assert not os.path.exists(str(tmp_path / "a_shifted.tif"))
    assert "patch" in capsys.readouterr().out


def test_cli_run(tmp_path):
    src = make(tmp_path / "a.tif")
    assert cli_main([src, "--dx", "100", "--unit", "cm", "--no-log"]) == 0
    with rasterio.open(str(tmp_path / "a_shifted.tif")) as ds:
        assert math.isclose(ds.transform.c, 600001.0)


def test_tiepoint_finder_on_bigtiff(tmp_path):
    src = str(tmp_path / "big.tif")
    with rasterio.open(src, "w", driver="GTiff", width=10, height=10, count=1, dtype="uint8",
                       crs="EPSG:32640", transform=from_origin(1, 2, 1, 1), BIGTIFF="YES") as ds:
        ds.write(np.zeros((1, 10, 10), "uint8"))
    tiffpatch.patch_shift(src, 5, 5)
    with rasterio.open(src) as ds:
        assert (ds.transform.c, ds.transform.f) == (6, 7)
