# Raster Shifter for QGIS

Reposition rasters horizontally (**X/Y**) and optionally apply a constant vertical offset (**Z**) to single-band rasters such as DEMs.

For supported GeoTIFF and Cloud Optimized GeoTIFF (COG) files, X/Y-only shifts update internal georeferencing tags in place without resampling or touching pixel data, compression, overviews, or COG layout.

## How to Open

- **Upper Toolbar:** Click the **Raster Shifter** icon in the QGIS **Plugins** toolbar to open the interactive batch dialog.
- **Menu:** Open **Raster → Raster Shifter**.
- **Processing Toolbox:** Expand **Raster Shifter → Shift Raster** (`raster_shifter:shift_raster`) to run inside the Toolbox, Graphical Modeler, Batch Runner, or PyQGIS scripts.

## Key Features

- Batch processing for loaded QGIS raster layers, individual files, or entire folders.
- Live preview of shifted upper-left coordinates, CRS-converted offsets, processing method, and warnings before writing any files.
- Horizontal shifts (`dX` East +, `dY` North +) entered in metres, centimetres, millimetres, international feet, or US survey feet, automatically converted to each raster's CRS units (including ellipsoidal degrees for geographic CRSs).
- Optional vertical offset (`dZ`) for single-band rasters (e.g., DEMs), preserving NoData and NaN pixels untouched with automatic Float32 promotion on fractional offsets or integer overflow.
- Background execution with cancellation, optional auto-load into the QGIS map canvas, and JSON run logs.

## Requirements

- **QGIS 3.22 or newer** (compatible with QGIS 3.x and QGIS 4.x).
- **No external Python packages required** — uses QGIS's built-in GDAL, OSR, NumPy, and PyQt libraries.

## License

GNU General Public License v2.0 or later (`GPL-2.0-or-later`). See [LICENSE](LICENSE).
