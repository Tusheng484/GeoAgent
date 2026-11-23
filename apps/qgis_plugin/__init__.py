"""QGIS plugin entry point."""

def classFactory(iface):  # QGIS plugin convention
    from qgis.PyQt.QtCore import Qt
    from .dock_widget import GeoPilotDock

    class GeoPilotPlugin:
        def __init__(self, iface):
            self.iface = iface
            self.dock = None

        def initGui(self):
            if self.dock is None:
                self.dock = GeoPilotDock(self.iface.mainWindow())
                self.iface.addDockWidget(Qt.RightDockWidgetArea, self.dock)
                self.dock.show()

        def unload(self):
            if self.dock is not None:
                self.dock.dispose()
                self.iface.removeDockWidget(self.dock)
                self.dock.deleteLater()
                self.dock = None

    return GeoPilotPlugin(iface)

