"""QGIS plugin entry point for Raster Shifter."""


def classFactory(iface):
    """Instantiate the Raster Shifter QGIS plugin."""
    from .plugin import RasterShifterPlugin

    return RasterShifterPlugin(iface)
