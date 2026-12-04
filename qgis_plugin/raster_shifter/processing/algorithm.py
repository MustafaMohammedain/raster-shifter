"""QGIS Processing algorithm for Raster Shifter (Toolbox, Modeler, Batch, PyQGIS)."""

import os

from qgis.core import (
    QgsProcessingAlgorithm,
    QgsProcessingException,
    QgsProcessingParameterEnum,
    QgsProcessingParameterNumber,
    QgsProcessingParameterRasterDestination,
    QgsProcessingParameterRasterLayer,
)
from qgis.PyQt.QtGui import QIcon

from ..core.engine import CancelledError, ShiftRequest, apply_plan, plan_shift
from ..core.units import UNITS

_PLUGIN_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_UNIT_KEYS = list(UNITS.keys())
_UNIT_LABELS = [f"{UNITS[k][0]} ({k})" for k in _UNIT_KEYS]


class ShiftRasterAlgorithm(QgsProcessingAlgorithm):
    """Reposition a raster in X/Y (losslessly for GeoTIFF & COG) and/or apply a constant Z offset."""

    INPUT = "INPUT"
    DX = "DX"
    DY = "DY"
    UNIT = "UNIT"
    DZ = "DZ"
    OUTPUT = "OUTPUT"

    def createInstance(self):
        return ShiftRasterAlgorithm()

    def name(self):
        return "shift_raster"

    def displayName(self):
        return "Shift Raster"

    def group(self):
        return ""

    def groupId(self):
        return ""

    def icon(self):
        for fname in ("icon.svg", "icon.png"):
            p = os.path.join(_PLUGIN_DIR, fname)
            if os.path.isfile(p):
                return QIcon(p)
        return super().icon()

    def shortHelpString(self):
        return (
            "<p>Repositions a raster horizontally (<b>X/Y</b>) and optionally applies a constant "
            "vertical offset (<b>Z</b>) to single-band elevation data such as DEMs.</p>"
            "<h3>Parameters</h3>"
            "<ul>"
            "<li><b>Horizontal shift (X / Y):</b> Moves the raster east/west (positive X = east) "
            "and north/south (positive Y = north). Values are converted automatically from your "
            "chosen distance unit into the raster's CRS units (metres, feet, or ellipsoidal degrees).</li>"
            "<li><b>Vertical offset (Z):</b> Adds a constant value to every valid cell in a single-band "
            "raster, in the raster's native data units. NoData and NaN cells remain untouched.</li>"
            "</ul>"
            "<h3>How files are processed</h3>"
            "<ul>"
            "<li><b>Lossless X/Y shift:</b> For GeoTIFF and Cloud Optimized GeoTIFF (COG) inputs "
            "with Z = 0, only the internal georeferencing tags are updated — pixels, compression, "
            "overviews, and COG layout stay byte-for-byte identical.</li>"
            "<li><b>Rewrite mode:</b> When a Z offset is applied, or when the input is not a GeoTIFF "
            "(or uses sidecar georeferencing), a new GeoTIFF/COG is written block by block while "
            "preserving compression, tiling, and overviews.</li>"
            "</ul>"
        )

    def initAlgorithm(self, config=None):
        self.addParameter(
            QgsProcessingParameterRasterLayer(self.INPUT, "Input raster layer")
        )
        self.addParameter(
            QgsProcessingParameterNumber(
                self.DX,
                "Horizontal shift X (East +, West -)",
                type=QgsProcessingParameterNumber.Type.Double,
                defaultValue=0.0,
            )
        )
        self.addParameter(
            QgsProcessingParameterNumber(
                self.DY,
                "Horizontal shift Y (North +, South -)",
                type=QgsProcessingParameterNumber.Type.Double,
                defaultValue=0.0,
            )
        )
        self.addParameter(
            QgsProcessingParameterEnum(
                self.UNIT,
                "Horizontal shift unit",
                options=_UNIT_LABELS,
                defaultValue=0,
            )
        )
        self.addParameter(
            QgsProcessingParameterNumber(
                self.DZ,
                "Vertical offset Z (single-band / DEM only)",
                type=QgsProcessingParameterNumber.Type.Double,
                defaultValue=0.0,
            )
        )
        self.addParameter(
            QgsProcessingParameterRasterDestination(
                self.OUTPUT,
                "Shifted raster",
            )
        )

    def processAlgorithm(self, parameters, context, feedback):
        layer = self.parameterAsRasterLayer(parameters, self.INPUT, context)
        if layer is None or not layer.isValid():
            raise QgsProcessingException("Invalid input raster layer.")
        if layer.providerType() != "gdal":
            raise QgsProcessingException(
                f"Input layer provider '{layer.providerType()}' is not supported; "
                "only local file-backed GDAL rasters can be shifted."
            )

        src_path = layer.source().split("|")[0]
        if not src_path or not os.path.isfile(src_path):
            raise QgsProcessingException(f"Input raster is not a local file: {src_path}")

        dx = self.parameterAsDouble(parameters, self.DX, context)
        dy = self.parameterAsDouble(parameters, self.DY, context)
        unit_idx = self.parameterAsEnum(parameters, self.UNIT, context)
        unit = _UNIT_KEYS[unit_idx] if 0 <= unit_idx < len(_UNIT_KEYS) else _UNIT_KEYS[0]
        dz = self.parameterAsDouble(parameters, self.DZ, context)
        out_path = self.parameterAsOutputLayer(parameters, self.OUTPUT, context)

        if not out_path:
            raise QgsProcessingException("No output raster path specified.")
        if not out_path.lower().endswith((".tif", ".tiff")):
            out_path = os.path.splitext(out_path)[0] + ".tif"

        req = ShiftRequest(dx=dx, dy=dy, unit=unit, dz=dz)
        try:
            req.validate()
            plan = plan_shift(src_path, req, overwrite=True, output_path=out_path)
        except Exception as exc:
            raise QgsProcessingException(str(exc)) from exc

        if not plan["ok"]:
            raise QgsProcessingException("; ".join(plan["errors"]))

        feedback.pushInfo(
            f"Method: {plan['method']} | "
            f"dX_crs={plan['dx_crs']:.10g}, dY_crs={plan['dy_crs']:.10g} | dZ={plan['dz']:.10g}"
        )
        for warning in plan["warnings"]:
            feedback.pushWarning(warning)

        def _prog(frac, msg):
            feedback.setProgress(int(max(0.0, min(100.0, frac * 100.0))))
            if msg:
                feedback.setProgressText(msg)

        try:
            result = apply_plan(plan, progress=_prog, cancel_check=feedback.isCanceled)
        except CancelledError:
            feedback.pushInfo("Operation cancelled by user.")
            return {self.OUTPUT: None}
        except Exception as exc:
            raise QgsProcessingException(str(exc)) from exc

        for warning in result.get("warnings", []):
            if warning not in plan["warnings"]:
                feedback.pushWarning(warning)
        for key in ("promoted", "nodata_collisions"):
            if result.get(key):
                feedback.pushWarning(result[key])

        feedback.pushInfo(f"Written ({result['method']}): {result['output']}")
        return {self.OUTPUT: result["output"]}
