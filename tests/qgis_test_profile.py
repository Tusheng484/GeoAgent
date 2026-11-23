"""Keep one isolated PyQGIS application for all native widget tests."""

import atexit
from tempfile import TemporaryDirectory

_application = None
_profile = None


def isolated_qgis_application():
    from qgis.core import QgsApplication

    global _application, _profile
    if _application is None:
        pending = QgsApplication.instance()
        if pending is not None:
            raise RuntimeError("A non-isolated Qt application already exists in this test process")
        _profile = TemporaryDirectory(prefix="gp-unittest-profile-")
        _application = QgsApplication([], True, _profile.name)
        _application.setQuitOnLastWindowClosed(False)
        _application.initQgis()
        atexit.register(_shutdown)
    return _application


def _shutdown():
    from qgis.core import QgsProject

    QgsProject.instance().clear()
    _application.processEvents()
    _application.exitQgis()
    _profile.cleanup()

