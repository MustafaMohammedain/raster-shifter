"""QGIS Processing provider for Raster Shifter."""

import os

from qgis.core import QgsProcessingProvider
from qgis.PyQt.QtGui import QIcon

from ..core import APP_NAME, __version__
from .algorithm import ShiftRasterAlgorithm

_PLUGIN_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class RasterShifterProvider(QgsProcessingProvider):
    """Registers Raster Shifter algorithms in the QGIS Processing Toolbox."""

    def id(self):
        return "raster_shifter"

    def name(self):
        return APP_NAME

    def longName(self):
        return f"{APP_NAME} ({__version__})"

    def icon(self):
        for fname in ("icon.svg", "icon.png"):
            p = os.path.join(_PLUGIN_DIR, fname)
            if os.path.isfile(p):
                return QIcon(p)
        return super().icon()

    def loadAlgorithms(self):
        self.addAlgorithm(ShiftRasterAlgorithm())
