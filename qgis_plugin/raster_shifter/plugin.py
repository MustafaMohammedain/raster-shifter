"""Main QGIS plugin class registering the Plugins toolbar icon, Raster menu, and Processing provider."""

import os

from qgis.core import QgsApplication
from qgis.PyQt.QtGui import QIcon

try:
    from qgis.PyQt.QtGui import QAction
except ImportError:  # Qt5
    from qgis.PyQt.QtWidgets import QAction

from .core import APP_NAME
from .processing.provider import RasterShifterProvider

PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))


def plugin_icon():
    """Return the plugin QIcon (prefers SVG for crisp scaling, falls back to PNG)."""
    for fname in ("icon.svg", "icon.png"):
        path = os.path.join(PLUGIN_DIR, fname)
        if os.path.isfile(path):
            return QIcon(path)
    return QIcon()


class RasterShifterPlugin:
    """QGIS plugin controller for Raster Shifter."""

    def __init__(self, iface):
        self.iface = iface
        self.action = None
        self.dialog = None
        self.provider = None

    def initProcessing(self):
        self.provider = RasterShifterProvider()
        QgsApplication.processingRegistry().addProvider(self.provider)

    def initGui(self):
        self.initProcessing()

        self.action = QAction(plugin_icon(), APP_NAME, self.iface.mainWindow())
        self.action.setToolTip(f"{APP_NAME} — Shift rasters in X/Y or apply a Z offset")
        self.action.setStatusTip(
            "Open Raster Shifter to reposition rasters horizontally or offset single-band elevation values."
        )
        self.action.triggered.connect(self.run)

        # Plugins toolbar is visible by default in the upper QGIS toolbar region
        self.iface.addToolBarIcon(self.action)
        self.iface.addPluginToRasterMenu(APP_NAME, self.action)

    def unload(self):
        if self.dialog is not None:
            try:
                self.dialog.close()
                self.dialog.deleteLater()
            except RuntimeError:
                pass
            self.dialog = None

        if self.action is not None:
            self.iface.removeToolBarIcon(self.action)
            self.iface.removePluginRasterMenu(APP_NAME, self.action)
            try:
                self.action.deleteLater()
            except RuntimeError:
                pass
            self.action = None

        if self.provider is not None:
            QgsApplication.processingRegistry().removeProvider(self.provider)
            self.provider = None

    def run(self):
        from .ui.dialog import RasterShifterDialog

        if self.dialog is None:
            self.dialog = RasterShifterDialog(self.iface, parent=self.iface.mainWindow())
        if self.dialog.isMinimized():
            self.dialog.showNormal()
        else:
            self.dialog.show()
        self.dialog.raise_()
        self.dialog.activateWindow()
