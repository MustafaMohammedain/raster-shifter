"""Verification tests for the Raster Shifter QGIS plugin (GDAL/OSR core + QGIS integration).

Run directly with QGIS Python:
    C:\\OSGeo4W\\bin\\python-qgis.bat tests\\test_qgis_plugin.py

Also safe under `python -m pytest tests` (automatically skipped if `osgeo.gdal` is absent).
"""

import configparser
import hashlib
import json
import math
import os
import sys
import tempfile

import numpy as np

try:
    from osgeo import gdal, osr
except ImportError:
    if "pytest" in sys.modules:
        import pytest

        pytest.skip("osgeo.gdal is only available in QGIS/GDAL Python", allow_module_level=True)
    raise

PLUGIN_PARENT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "qgis_plugin"))
if PLUGIN_PARENT not in sys.path:
    sys.path.insert(0, PLUGIN_PARENT)

from raster_shifter.core import tiffpatch  # noqa: E402
from raster_shifter.core.engine import (  # noqa: E402
    CancelledError,
    ShiftRequest,
    apply_plan,
    plan_shift,
    run_batch,
)
from raster_shifter.core.inspect import gt_to_affine6, inspect_raster, numpy_to_gdal_dtype, open_gdal  # noqa: E402
from raster_shifter.core.units import (  # noqa: E402
    east_metres_for_dlon,
    metres_to_degrees,
    north_metres_for_dlat,
    to_metres,
)

W = H = 300


def _srs_from_epsg(epsg_str):
    srs = osr.SpatialReference()
    code = int(epsg_str.split(":")[1])
    srs.ImportFromEPSG(code)
    srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    return srs


def make_raster(
    path,
    crs="EPSG:32640",
    dtype="float32",
    nodata=-9999.0,
    count=1,
    gt=None,
    compress="DEFLATE",
    data=None,
    overviews=False,
    bigtiff=False,
    tiled=True,
):
    path = str(path)
    if gt is None:
        gt = (600000.0, 0.5, 0.0, 2600000.0, 0.0, -0.5)
    rng = np.random.default_rng(0)
    if data is None:
        if np.issubdtype(np.dtype(dtype), np.integer):
            data = rng.integers(10, 200, size=(count, H, W)).astype(dtype)
        else:
            data = (rng.random((count, H, W)) * 100 + 400).astype(dtype)
        if nodata is not None:
            data[:, :20, :20] = nodata

    opts = ["TILED=YES", "BLOCKXSIZE=128", "BLOCKYSIZE=128"] if tiled else ["TILED=NO"]
    if compress:
        opts.append(f"COMPRESS={compress}")
    if bigtiff:
        opts.append("BIGTIFF=YES")

    drv = gdal.GetDriverByName("GTiff")
    ds = drv.Create(path, data.shape[2], data.shape[1], count, numpy_to_gdal_dtype(dtype), options=opts)
    assert ds is not None, gdal.GetLastErrorMsg()
    ds.SetGeoTransform(gt)
    if crs:
        ds.SetProjection(_srs_from_epsg(crs).ExportToWkt())
    for b in range(1, count + 1):
        band = ds.GetRasterBand(b)
        if nodata is not None:
            band.SetNoDataValue(float(nodata))
        band.WriteArray(data[b - 1])
    ds.FlushCache()
    if hasattr(ds, "Close"):
        ds.Close()
    ds = None
    if overviews:
        ds = gdal.Open(path, gdal.GA_Update)
        ds.BuildOverviews("AVERAGE" if np.issubdtype(np.dtype(dtype), np.floating) else "NEAREST", [2, 4])
        ds.FlushCache()
        if hasattr(ds, "Close"):
            ds.Close()
        ds = None
    return path


def sha(path):
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def pixel_hash(path):
    with open_gdal(path) as ds:
        arr = ds.ReadAsArray()
        return hashlib.sha256(arr.tobytes()).hexdigest()


def run_one(path, req, **kw):
    p = plan_shift(path, req, **kw)
    assert p["ok"], p["errors"]
    return p, apply_plan(p)


def test_metadata_and_icon():
    root = os.path.join(PLUGIN_PARENT, "raster_shifter")
    meta_path = os.path.join(root, "metadata.txt")
    assert os.path.isfile(meta_path)
    cp = configparser.ConfigParser()
    cp.read(meta_path, encoding="utf-8")
    g = cp["general"]
    for key in (
        "name",
        "qgisMinimumVersion",
        "qgisMaximumVersion",
        "description",
        "version",
        "author",
        "email",
        "about",
        "icon",
        "homepage",
        "repository",
        "tracker",
        "license",
    ):
        assert g.get(key), f"Missing metadata key: {key}"
    assert os.path.isfile(os.path.join(root, g["icon"]))
    assert os.path.isfile(os.path.join(root, "icon.svg"))
    assert os.path.isfile(os.path.join(root, "README.md"))
    lic_path = os.path.join(root, "LICENSE")
    assert os.path.isfile(lic_path)
    with open(lic_path, encoding="utf-8") as f:
        lic_txt = f.read()
    assert len(lic_txt) > 1000 and "GNU GENERAL PUBLIC LICENSE" in lic_txt.upper()


def test_unit_factors():
    assert to_metres(1, "ft") == 0.3048
    assert math.isclose(to_metres(3937, "ftUS"), 1200)
    assert to_metres(250, "cm") == 2.5
    assert to_metres(5, "mm") == 0.005
    lat = 23.6
    dlon, dlat = metres_to_degrees(10.0, 10.0, lat)
    assert math.isclose(east_metres_for_dlon(dlon, lat), 10.0, rel_tol=1e-12)
    assert math.isclose(north_metres_for_dlat(dlat, lat), 10.0, rel_tol=1e-12)


def test_patch_shift_metres_and_pixels_untouched(tmp_path):
    # Non-COG GeoTIFF with overviews: embeds RASTERSHIFT_* metadata tags and preserves overviews
    src = make_raster(os.path.join(str(tmp_path), "a.tif"), overviews=True, tiled=False)
    p, r = run_one(src, ShiftRequest(dx=1.25, dy=-0.8))
    assert r["method"] == "patch"
    assert r["metadata_embedded"] is True
    with open_gdal(r["output"]) as ds:
        t = gt_to_affine6(ds.GetGeoTransform())
        assert math.isclose(t[2], 600001.25)
        assert math.isclose(t[5], 2599999.2)
        assert ds.GetRasterBand(1).GetOverviewCount() == 2
        assert ds.GetMetadata()["RASTERSHIFT_DX"] == "1.25"
    assert pixel_hash(src) == pixel_hash(r["output"])


def test_round_trip_restores_exact_transform(tmp_path):
    src = make_raster(os.path.join(str(tmp_path), "a.tif"))
    _, r1 = run_one(src, ShiftRequest(dx=3.7, dy=-12.05))
    _, r2 = run_one(r1["output"], ShiftRequest(dx=-3.7, dy=12.05))
    with open_gdal(src) as a, open_gdal(r2["output"]) as b:
        assert all(math.isclose(x, y, abs_tol=1e-9) for x, y in zip(a.GetGeoTransform(), b.GetGeoTransform()))


def test_feet_projected_crs(tmp_path):
    src = make_raster(
        os.path.join(str(tmp_path), "ny.tif"),
        crs="EPSG:2263",
        gt=(1000000.0, 1.0, 0.0, 200000.0, 0.0, -1.0),
    )
    p, r = run_one(src, ShiftRequest(dx=1.0, dy=0.0, unit="m"))
    assert math.isclose(p["dx_crs"], 3937 / 1200, rel_tol=1e-9)
    p2 = plan_shift(src, ShiftRequest(dx=1.0, unit="ftUS"), suffix="_b")
    assert math.isclose(p2["dx_crs"], 1.0, rel_tol=1e-9)


def test_geographic_crs_and_drift_warning(tmp_path):
    small = make_raster(
        os.path.join(str(tmp_path), "g.tif"),
        crs="EPSG:4326",
        gt=(58.0, 0.0001, 0.0, 23.7, 0.0, -0.0001),
    )
    p, r = run_one(small, ShiftRequest(dx=2.0, dy=1.0))
    assert p["dx_crs"] > 0 and p["dy_crs"] > 0
    assert not any("varies" in w for w in p["warnings"])

    big = make_raster(
        os.path.join(str(tmp_path), "gbig.tif"),
        crs="EPSG:4326",
        gt=(50.0, 0.05, 0.0, 30.0, 0.0, -0.05),
    )
    pb = plan_shift(big, ShiftRequest(dx=100.0))
    assert any("varies" in w for w in pb["warnings"])


def test_rotated_transform_shifts_origin_only(tmp_path):
    gt = (600000.0, 0.5, 0.1, 2600000.0, 0.1, -0.5)
    src = make_raster(os.path.join(str(tmp_path), "rot.tif"), gt=gt)
    _, r = run_one(src, ShiftRequest(dx=10, dy=5))
    with open_gdal(r["output"]) as ds:
        nt = gt_to_affine6(ds.GetGeoTransform())
    assert math.isclose(nt[2], 600010) and math.isclose(nt[5], 2600005)
    assert (nt[0], nt[1], nt[3], nt[4]) == (0.5, 0.1, 0.1, -0.5)


def test_cog_patch_changes_only_georef_bytes(tmp_path):
    plain = make_raster(os.path.join(str(tmp_path), "p.tif"))
    cog = os.path.join(str(tmp_path), "c.tif")
    ds = gdal.Translate(cog, plain, format="COG", creationOptions=["COMPRESS=DEFLATE"])
    assert ds is not None
    if hasattr(ds, "Close"):
        ds.Close()
    ds = None
    _, r = run_one(cog, ShiftRequest(dx=1.0, dy=1.0))
    with open(cog, "rb") as fa, open(r["output"], "rb") as fb:
        a, b = fa.read(), fb.read()
    assert len(a) == len(b)
    diff = sum(1 for x, y in zip(a, b) if x != y)
    assert 0 < diff <= 48
    with open_gdal(r["output"]) as ds:
        assert ds.GetMetadata("IMAGE_STRUCTURE").get("LAYOUT") == "COG"
        assert math.isclose(gt_to_affine6(ds.GetGeoTransform())[2], 600001.0)


def test_non_geotiff_falls_back_to_rewrite(tmp_path):
    src = make_raster(os.path.join(str(tmp_path), "a.tif"))
    img = os.path.join(str(tmp_path), "a.img")
    ds = gdal.Translate(img, src, format="HFA")
    assert ds is not None
    if hasattr(ds, "Close"):
        ds.Close()
    ds = None
    _, r = run_one(img, ShiftRequest(dx=1))
    assert r["method"] == "rewrite"
    assert pixel_hash(img) == pixel_hash(r["output"])


def test_multiband_rgb_patch_and_dz_rejected(tmp_path):
    src = make_raster(os.path.join(str(tmp_path), "rgb.tif"), dtype="uint8", count=3, nodata=None)
    _, r = run_one(src, ShiftRequest(dx=0.3, dy=0.3))
    assert r["method"] == "patch"
    assert pixel_hash(src) == pixel_hash(r["output"])
    p = plan_shift(src, ShiftRequest(dz=1))
    assert not p["ok"]


def test_dz_nodata_nan_promotion_overflow_cog_overviews(tmp_path):
    tmp_dir = str(tmp_path)
    src = make_raster(os.path.join(tmp_dir, "dem.tif"), overviews=True)
    _, r = run_one(src, ShiftRequest(dx=2, dy=2, dz=1.5))
    assert r["method"] == "rewrite"
    with open_gdal(src) as a, open_gdal(r["output"]) as b:
        x, y = a.GetRasterBand(1).ReadAsArray(), b.GetRasterBand(1).ReadAsArray()
        assert b.GetRasterBand(1).GetNoDataValue() == -9999.0
        assert math.isclose(gt_to_affine6(b.GetGeoTransform())[2], 600002.0)
        m = x == -9999.0
        assert np.array_equal(m, y == -9999.0)
        assert np.allclose(y[~m], x[~m] + np.float32(1.5), atol=1e-4)
        assert b.GetMetadata()["RASTERSHIFT_DZ"] == "1.5"
        assert b.GetRasterBand(1).GetOverviewCount() == 2

    src_i = make_raster(os.path.join(tmp_dir, "i.tif"), dtype="int16", nodata=-32768)
    pi, ri = run_one(src_i, ShiftRequest(dz=0.35))
    assert pi["out_dtype"] == "float32"
    with open_gdal(ri["output"]) as b:
        assert b.GetRasterBand(1).DataType == gdal.GDT_Float32
        y = b.GetRasterBand(1).ReadAsArray()
        assert np.all(y[:20, :20] == -32768)

    data = np.full((1, H, W), 250, dtype="uint8")
    src_u = make_raster(os.path.join(tmp_dir, "u.tif"), dtype="uint8", nodata=0, data=data)
    _, ru = run_one(src_u, ShiftRequest(dz=10))
    assert ru["out_dtype"] == "float32" and "promoted" in ru
    with open_gdal(ru["output"]) as b:
        assert np.all(b.GetRasterBand(1).ReadAsArray() == 260)

    src_n = make_raster(os.path.join(tmp_dir, "n.tif"), nodata=float("nan"))
    _, rn = run_one(src_n, ShiftRequest(dz=1))
    with open_gdal(src_n) as a, open_gdal(rn["output"]) as b:
        assert np.array_equal(np.isnan(a.GetRasterBand(1).ReadAsArray()), np.isnan(b.GetRasterBand(1).ReadAsArray()))

    cog = os.path.join(tmp_dir, "c.tif")
    ds = gdal.Translate(cog, src, format="COG", creationOptions=["COMPRESS=DEFLATE"])
    if hasattr(ds, "Close"):
        ds.Close()
    ds = None
    _, rc = run_one(cog, ShiftRequest(dz=2))
    with open_gdal(rc["output"]) as b:
        assert b.GetMetadata("IMAGE_STRUCTURE").get("LAYOUT") == "COG"
        assert b.GetMetadata()["RASTERSHIFT_DZ"] == "2.0"


def test_safety_batch_cancel_and_bigtiff(tmp_path):
    tmp_dir = str(tmp_path)
    src = make_raster(os.path.join(tmp_dir, "a.tif"))
    before = sha(src)
    run_one(src, ShiftRequest(dx=1))
    assert sha(src) == before

    p = plan_shift(src, ShiftRequest(dx=1))
    assert not p["ok"] and "exists" in p["errors"][0]
    assert plan_shift(src, ShiftRequest(dx=1), overwrite=True)["ok"]

    bad = os.path.join(tmp_dir, "bad.tif")
    with open(bad, "w", encoding="utf-8") as f:
        f.write("not a raster")
    out_dir = os.path.join(tmp_dir, "out")
    os.makedirs(out_dir, exist_ok=True)
    results, log = run_batch([src, bad], ShiftRequest(dx=1), out_dir=out_dir)
    assert [r["status"] for r in results] == ["done", "failed"]
    with open(log, encoding="utf-8") as f:
        assert json.load(f)["request"]["dx"] == 1

    p_cancel = plan_shift(src, ShiftRequest(dz=1), out_dir=out_dir, suffix="_cancel")
    try:
        apply_plan(p_cancel, cancel_check=lambda: True)
        raise AssertionError("Expected CancelledError")
    except CancelledError:
        assert not os.path.exists(p_cancel["output"])

    big = make_raster(
        os.path.join(tmp_dir, "big.tif"),
        dtype="uint8",
        nodata=None,
        gt=(1.0, 1.0, 0.0, 2.0, 0.0, -1.0),
        data=np.zeros((1, 10, 10), "uint8"),
        bigtiff=True,
    )
    tiffpatch.patch_shift(big, 5, 5)
    with open_gdal(big) as ds:
        t = gt_to_affine6(ds.GetGeoTransform())
        assert (t[2], t[5]) == (6.0, 7.0)


def test_qgis_integration_if_available(tmp_path):
    try:
        from qgis.core import (
            QgsApplication,
            QgsProcessingContext,
            QgsProcessingFeedback,
            QgsRasterLayer,
        )
    except ImportError:
        print("SKIP QGIS integration tests (qgis.core not in this Python)")
        return

    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    qgs = QgsApplication([], False)
    qgs.initQgis()
    try:
        from raster_shifter import classFactory
        from raster_shifter.processing.algorithm import ShiftRasterAlgorithm
        from raster_shifter.processing.provider import RasterShifterProvider
        from raster_shifter.ui.dialog import RasterShifterDialog

        prov = RasterShifterProvider()
        prov.loadAlgorithms()
        assert len(prov.algorithms()) == 1
        assert prov.id() == "raster_shifter"

        src = make_raster(os.path.join(str(tmp_path), "proc_in.tif"))
        out = os.path.join(str(tmp_path), "proc_out.tif")
        layer = QgsRasterLayer(src, "proc_in")
        assert layer.isValid()

        alg = ShiftRasterAlgorithm()
        alg.initAlgorithm()
        assert alg.displayName() == "Shift Raster"
        assert alg.group() == ""
        assert "Parameters" in alg.shortHelpString()
        assert not alg.icon().isNull()

        # Verify upper Plugins toolbar + Raster menu registration and cleanup
        class _DummyIface:
            def __init__(self):
                self.toolbar_actions = []
                self.raster_menu_actions = []

            def mainWindow(self):
                return None

            def addToolBarIcon(self, action):
                self.toolbar_actions.append(action)

            def removeToolBarIcon(self, action):
                self.toolbar_actions.remove(action)

            def addPluginToRasterMenu(self, name, action):
                self.raster_menu_actions.append((name, action))

            def removePluginRasterMenu(self, name, action):
                self.raster_menu_actions.remove((name, action))

        dummy_iface = _DummyIface()
        plugin = classFactory(dummy_iface)
        plugin.initGui()
        assert len(dummy_iface.toolbar_actions) == 1
        assert len(dummy_iface.raster_menu_actions) == 1
        assert not dummy_iface.toolbar_actions[0].icon().isNull()
        plugin.unload()
        assert dummy_iface.toolbar_actions == []
        assert dummy_iface.raster_menu_actions == []

        ctx = QgsProcessingContext()
        fb = QgsProcessingFeedback()
        res = alg.processAlgorithm(
            {alg.INPUT: layer, alg.DX: 2.5, alg.DY: -1.5, alg.UNIT: 0, alg.DZ: 0.0, alg.OUTPUT: out},
            ctx,
            fb,
        )
        assert res[alg.OUTPUT] == out
        assert os.path.isfile(out)
        with open_gdal(out) as ds:
            t = gt_to_affine6(ds.GetGeoTransform())
            assert math.isclose(t[2], 600002.5)
            assert math.isclose(t[5], 2599998.5)

        dlg = RasterShifterDialog(iface=None)
        dlg._add_paths([src])
        dlg.edit_dx.setText("1.5")
        dlg._refresh_preview()
        assert len(dlg._plans) == 1 and dlg._plans[0]["ok"]
        assert dlg.btn_run.isEnabled()
        dlg.close()
        assert callable(classFactory)
        print("OK   QGIS integration (Provider + Algorithm + Qt Dialog + classFactory)")
    finally:
        qgs.exitQgis()


def main():
    tests = [
        test_metadata_and_icon,
        test_unit_factors,
        test_patch_shift_metres_and_pixels_untouched,
        test_round_trip_restores_exact_transform,
        test_feet_projected_crs,
        test_geographic_crs_and_drift_warning,
        test_rotated_transform_shifts_origin_only,
        test_cog_patch_changes_only_georef_bytes,
        test_non_geotiff_falls_back_to_rewrite,
        test_multiband_rgb_patch_and_dz_rejected,
        test_dz_nodata_nan_promotion_overflow_cog_overviews,
        test_safety_batch_cancel_and_bigtiff,
        test_qgis_integration_if_available,
    ]
    for fn in tests:
        with tempfile.TemporaryDirectory(prefix="rs_qgis_test_") as td:
            if fn.__code__.co_argcount:
                fn(td)
            else:
                fn()
        print(f"PASS {fn.__name__}")
    print(f"\nAll {len(tests)} test groups passed!")


if __name__ == "__main__":
    main()
