<p align="center">
  <img src="qgis_plugin/raster_shifter/icon.svg" alt="Raster Shifter" width="84" height="84">
</p>

<h1 align="center">Raster Shifter</h1>

<p align="center">
  Reposition rasters horizontally (<strong>X/Y</strong>) without resampling GeoTIFF/COG pixel data, and apply constant vertical offsets (<strong>Z</strong>) to single-band DEMs.
</p>

<p align="center">
  <img src="https://img.shields.io/badge/QGIS-3.22%2B%20%7C%204.x-589632?logo=qgis&logoColor=white" alt="QGIS 3.22+ and 4.x">
  <img src="https://img.shields.io/badge/Plugin%20Deps-Zero%20External-2563eb" alt="Zero external dependencies">
  <img src="https://img.shields.io/badge/Python-3.10%2B-3776ab?logo=python&logoColor=white" alt="Python 3.10+">
  <img src="https://img.shields.io/badge/License-GPL--2.0--or--later-crimson" alt="GPL-2.0-or-later">
</p>

---

**Raster Shifter** is available in three forms from a single repository:

1. **QGIS Plugin** (QGIS 3.22+ and QGIS 4.x) — zero external dependencies, toolbar dialog + Processing Toolbox algorithm.
2. **Standalone Desktop App** — local web UI (`Raster Shifter.pyw`).
3. **Command-Line Tool** — scriptable batch runner (`python -m rastershift`).

## Features

- **Lossless X/Y shifting for GeoTIFF & COG:** Updates only internal georeferencing tags in place. Pixels, compression, internal overviews, and Cloud Optimized GeoTIFF layout stay byte-for-byte identical.
- **Automatic CRS unit conversion:** Enter `dX` (east +) and `dY` (north +) in metres (`m`), centimetres (`cm`), millimetres (`mm`), international feet (`ft`), or US survey feet (`ftUS`). Offsets convert automatically into each raster's native CRS units — including ellipsoidal metre-to-degree conversion for geographic CRSs.
- **Vertical elevation offset (`dZ`):** Adds a constant offset to all valid pixels of a single-band raster (such as a DEM) while leaving `NoData` and `NaN` untouched. Integer rasters promote automatically to `Float32` on fractional offsets or overflow.
- **Safe by default:** Source files are never modified. Outputs receive a configurable suffix (default `_shifted`), existing files are protected unless *Overwrite* is ticked, and every run previews exact coordinates and warnings before writing.
- **Batch execution & traceability:** Process multiple layers, files, or folders at once, cancel running jobs in QGIS, and write JSON run logs alongside outputs.

---

## Use in QGIS

The QGIS plugin uses only the GDAL, OSR, NumPy, and PyQt libraries bundled with QGIS — **no extra Python packages are required**.

### Launch

- **Upper Toolbar Icon:** Click the **Raster Shifter** icon in the QGIS **Plugins** toolbar (visible by default in the upper toolbar area) to open the interactive batch dialog.
- **Menu:** Open **Raster → Raster Shifter**.
- **Processing Toolbox:** Expand **Raster Shifter → Shift Raster** (`raster_shifter:shift_raster`) to use the tool in the Processing Toolbox, Graphical Modeler, Batch Runner, or PyQGIS scripts.

### Install

- **From QGIS Plugin Manager** *(once published)*: **Plugins → Manage and Install Plugins…**, search **Raster Shifter**, and click **Install Plugin**.
- **From a local ZIP:** **Plugins → Manage and Install Plugins… → Install from ZIP**, choose `dist/raster_shifter.zip`, and click **Install Plugin**.
- **Build & install from source:**

```bash
# Build dist/raster_shifter.zip
python tools/build_qgis_plugin.py

# Build and install directly into detected local QGIS profile(s)
python tools/build_qgis_plugin.py --install
```

---

## Standalone Desktop App & CLI

Requires **Python 3.10+**.

```bash
pip install -r requirements.txt
pip install pywebview   # optional: opens in a native window instead of your browser
```

### Desktop App

Double-click `Raster Shifter.pyw`, or launch from a terminal:

```bash
python "Raster Shifter.pyw"
```

Add raster files or a folder, set `dX` / `dY` and horizontal unit (and optional `dZ`), review the coordinate & method preview, and click **Shift rasters**.

### Command-Line Interface

```bash
# Shift a GeoTIFF 0.85 m east and 1.2 m south (lossless)
python -m rastershift "D:\data\dem.tif" --dx 0.85 --dy -1.2

# Shift an entire folder using US survey feet into a separate output directory
python -m rastershift "D:\data\tiles" --dx 3 --unit ftUS --out-dir "D:\out"

# Preview a +0.35 vertical DEM offset without writing files
python -m rastershift "D:\data\dem.tif" --dz 0.35 --dry-run
```

| Flag | Description |
|---|---|
| `--dx`, `--dy` | Horizontal shift (`+` east / north, `-` west / south) |
| `--unit` | Horizontal distance unit: `m` (default), `cm`, `mm`, `ft`, `ftUS` |
| `--dz` | Constant added to valid pixel values (single-band rasters only) |
| `--out-dir` | Output directory (default: next to each input file) |
| `--suffix` | Output filename suffix (default: `_shifted`) |
| `--overwrite` | Allow replacing existing output files |
| `--dry-run` | Preview planned shifts, coordinates, and warnings without writing |
| `--no-log` | Skip writing the `rastershift_log_*.json` run summary |

---

## How It Works

| Input & Requested Shift | Method | Behavior |
|---|---|---|
| GeoTIFF or COG with internal georeferencing, X/Y only (`dZ = 0`) | **Lossless patch** | Copies the file byte-for-byte and patches only the GeoTIFF tiepoint / transformation tags in place. Pixels, compression, overviews, and COG layout remain untouched. |
| Non-zero `dZ`, non-GeoTIFF input (`.img`, `.vrt`, `.jp2`, etc.), or sidecar georeferencing | **Block rewrite** | Streams pixels block by block to a new GeoTIFF/COG, preserving compression, predictor, tiling, and overviews. |

### CRS & Vertical Offset Notes

- **Projected CRS:** Shifts are divided by the CRS linear unit factor (metres, international feet, or US survey feet).
- **Geographic CRS (degrees):** Metres are converted to degrees on the raster's ellipsoid at the raster's centre latitude. Because longitude ground distance varies with latitude, the preview measures edge drift and warns whenever it exceeds `1 cm`.
- **Vertical offset (`dZ`):** Applied directly in the raster's stored value units. `NoData` and `NaN` cells are never altered; fractional offsets or integer overflow trigger automatic `Float32` promotion; multi-band rasters (e.g., RGB imagery) are rejected for `dZ`.

### Traceability & Scope Limits

- Rewritten and non-COG patched GeoTIFFs record `RASTERSHIFT_DX`, `_DY`, `_UNIT`, `_DX_CRS`, `_DY_CRS`, `_DZ`, `_SOURCE`, `_DATE`, and `_VERSION` tags. Lossless COGs omit extra tags to keep their byte layout valid.
- Each batch run writes `rastershift_log_<date>_<time>.json` in the output folder unless disabled.
- **Not included:** spatially varying shifts (geoid grids / datum transformations), rotation or scaling, and copying external sidecar files (`.aux.xml`, `.tfw`).

---

## Project Layout

```text
Raster Shifter/
├── LICENSE                         # GNU GPL v2.0
├── README.md
├── Raster Shifter.pyw              # Desktop app launcher
├── requirements.txt                # Standalone app / CLI dependencies
├── qgis_plugin/
│   └── raster_shifter/             # Zero-dependency QGIS plugin (GDAL/OSR + PyQt)
│       ├── core/                   # Engine, lossless TIFF patcher, CRS unit math
│       ├── processing/             # Processing Toolbox provider & "Shift Raster" algorithm
│       ├── ui/                     # Native Qt5/Qt6 interactive batch dialog
│       ├── icon.svg / icon.png     # Plugin icons
│       ├── metadata.txt            # QGIS plugin metadata
│       ├── LICENSE                 # GNU GPL v2.0
│       └── README.md               # Bundled plugin documentation
├── rastershift/                    # Standalone desktop web UI & CLI (rasterio + pyproj)
│   └── web/                        # Local web UI assets
├── tools/
│   └── build_qgis_plugin.py        # Validates & builds dist/raster_shifter.zip
└── tests/
    ├── test_rastershift.py         # Standalone test suite
    └── test_qgis_plugin.py         # QGIS plugin (GDAL/OSR + QGIS) test suite
```

## Running Tests

```bash
# Standalone suite
python -m pytest tests

# QGIS plugin suite (Windows OSGeo4W example)
C:\OSGeo4W\bin\python-qgis.bat tests\test_qgis_plugin.py
```

## License

Licensed under the **GNU General Public License v2.0 or later** (`GPL-2.0-or-later`). See [LICENSE](LICENSE).
