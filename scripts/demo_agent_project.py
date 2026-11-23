"""Build a new portable QGIS project from GeoPilot's synthetic suitability fixture.

From the repository root, on Windows PowerShell:
    python -B scripts/demo_agent_project.py build/agent-demo --qgis-root D:/software/QGIS

Open the printed .qgz in QGIS. Keep it beside its five source files. If
the active Python already provides PyQGIS and gdal_translate is on PATH,
omit --qgis-root. Only the river centerline is exposed to the agent.
"""
from __future__ import annotations

import argparse
from contextlib import ExitStack
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING

REPOSITORY = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(REPOSITORY / "src"), str(REPOSITORY)]

if TYPE_CHECKING:
    from geopilot.tools.processing import ProcessingBackend

PROJECT_NAME = "geopilot-agent-demo.qgz"
# Bottom to top in the map. Keep the outline, roads and river above the DEM.
SOURCES = (
    ("dem", "dem.tif"),
    ("study_area", "study.geojson"),
    ("built_up", "built_up.geojson"),
    ("roads", "roads.geojson"),
    ("river_centerline", "river_centerline.geojson"),
)


def _write_project(directory: Path, crs_name: str) -> Path:
    from qgis.core import (
        Qgis, QgsCoordinateReferenceSystem, QgsFillSymbol, QgsLineSymbol, QgsProject,
        QgsRasterLayer, QgsReferencedRectangle, QgsVectorLayer,
    )

    path = directory / PROJECT_NAME
    project = QgsProject()
    project.setFileName(str(path))
    project.setTitle("GeoPilot Agent Demo (Synthetic)")
    project.setFilePathStorage(Qgis.FilePathType.Relative)

    crs = QgsCoordinateReferenceSystem(crs_name)
    if not crs.isValid():
        raise RuntimeError(f"Invalid project CRS: {crs_name}")
    project.setCrs(crs)

    for name, filename in SOURCES:
        source = str(directory / filename)
        if name == "dem":
            layer = QgsRasterLayer(source, name, "gdal")
        else:
            layer = QgsVectorLayer(source, name, "ogr")
        if not layer.isValid() or layer.crs().authid() != crs_name:
            raise RuntimeError(f"QGIS could not load {name!r} in {crs_name}")

        if name == "dem":
            layer.renderer().setOpacity(0.72)
        elif name == "study_area":
            layer.renderer().setSymbol(QgsFillSymbol.createSimple({
                "style": "no", "outline_color": "39,47,58,255", "outline_width": "0.45",
            }))
            extent = layer.extent()
            extent.scale(1.14)
            project.viewSettings().setDefaultViewExtent(QgsReferencedRectangle(extent, crs))
        elif name == "built_up":
            layer.renderer().setSymbol(QgsFillSymbol.createSimple({
                "color": "219,130,58,170", "outline_color": "145,63,28,255",
            }))
        else:
            color = "24,111,185,255" if name == "river_centerline" else "76,67,61,255"
            layer.renderer().setSymbol(QgsLineSymbol.createSimple({
                "line_color": color, "line_width": "0.6",
            }))
        project.addMapLayer(layer)

    if not project.write():
        raise RuntimeError(f"QGIS could not write {path}")
    project.clear()
    return path


def _verify_project(path: Path, crs: str) -> None:
    from qgis.core import QgsProject

    reopened = QgsProject()
    try:
        if not reopened.read(str(path)) or reopened.crs().authid() != crs:
            raise RuntimeError("Generated project could not be reopened in the expected CRS")
        layers = reopened.mapLayers().values()
        if (len(layers) != len(SOURCES)
                or {layer.name() for layer in layers} != {name for name, _ in SOURCES}
                or any(not layer.isValid() for layer in layers)):
            raise RuntimeError("Reopened project does not have the five valid demo layers")
    finally:
        reopened.clear()


def _generate(directory: Path, backend: ProcessingBackend) -> Path:
    from qgis.core import QgsApplication

    from examples.suitability.generate import CRS, generate

    if directory.exists() or directory.is_symlink():
        raise FileExistsError(f"directory already exists: {directory}")
    directory.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".geopilot-agent-demo-", dir=directory.parent) as temp:
        stage = Path(temp)
        profile = stage / "qgis-profile"
        profile.mkdir()
        os.environ["QGIS_CUSTOM_CONFIG_PATH"] = str(profile)

        synthetic = stage / "synthetic"
        generate(synthetic, backend)
        package = stage / "package"
        package.mkdir()
        for _, filename in SOURCES:
            shutil.copyfile(synthetic / filename, package / filename)

        if prefix := os.environ.get("QGIS_PREFIX_PATH"):
            QgsApplication.setPrefixPath(prefix, True)
        app = QgsApplication([], False, str(profile))
        app.initQgis()
        try:
            # Release all project and layer wrappers before shutting down PyQGIS.
            _verify_project(_write_project(package, CRS), CRS)
        finally:
            app.exitQgis()

        # Reserve a new destination without replacing any existing file or directory.
        directory.mkdir(exist_ok=False)
        for filename in [*(filename for _, filename in SOURCES), PROJECT_NAME]:
            with (package / filename).open("rb") as source, (directory / filename).open("xb") as target:
                shutil.copyfileobj(source, target)

    return directory / PROJECT_NAME


def _launch_windows(qgis_root: Path, directory: Path) -> None:
    from geopilot.remote_sensing._runtime import qgis_python
    from geopilot.tools.processing import ProcessingBackend

    backend = ProcessingBackend(qgis_root)
    executable, _, env = qgis_python(qgis_root)
    # Inherited MSYS2/conda DLLs can override the QGIS copies at import time.
    windows = Path(os.environ["SystemRoot"])
    env["PATH"] = os.pathsep.join(map(str, (
        qgis_root / "apps" / "qgis-ltr" / "bin", qgis_root / "apps" / "Qt5" / "bin",
        qgis_root / "bin", windows / "System32", windows, windows / "System32" / "WBem",
    )))
    for key in ("QT_QPA_PLATFORM", "QGIS_PREFIX_PATH", "QT_PLUGIN_PATH"):
        env[key] = backend.env[key]
    env["PYTHONPATH"] = str(qgis_root / "apps" / "qgis-ltr" / "python")
    subprocess.run(
        [str(executable), "-B", str(Path(__file__).resolve()), str(directory),
         "--qgis-root", str(qgis_root), "--_native"],
        env=env, check=True, timeout=120,
    )


def _run_native(directory: Path, qgis_root: Path | None) -> Path:
    with ExitStack() as runtime:
        if qgis_root is not None and os.name == "nt":
            for path in (qgis_root / "bin", qgis_root / "apps" / "qgis-ltr" / "bin",
                         qgis_root / "apps" / "Qt5" / "bin"):
                runtime.enter_context(os.add_dll_directory(str(path)))

        # Windows QGIS Python needs its DLL directories even for sqlite3.
        from geopilot.tools.processing import ProcessingBackend

        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        os.environ["PROJ_NETWORK"] = "OFF"
        os.environ["GDAL_PAM_ENABLED"] = "NO"
        return _generate(directory, ProcessingBackend(qgis_root))


def generate_project(directory: Path, qgis_root: Path | None = None) -> Path:
    """Generate a project in a new directory and return its .qgz path."""
    directory = directory.absolute()
    if directory.exists() or directory.is_symlink():
        raise FileExistsError(f"directory already exists: {directory}")
    directory = directory.resolve()
    if qgis_root is not None:
        _launch_windows(qgis_root.resolve(), directory)
        project = directory / PROJECT_NAME
        if not project.is_file():
            raise RuntimeError(f"QGIS Python did not create {project}")
        return project
    return _run_native(directory, None)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("directory", type=Path, help="a new directory for the .qgz and five source files")
    parser.add_argument("--qgis-root", type=Path, help="local Windows QGIS LTR installation root")
    parser.add_argument("--_native", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    try:
        if args._native:
            if args.qgis_root is None:
                parser.error("--_native requires --qgis-root")
            _run_native(args.directory.resolve(), args.qgis_root.resolve())
        else:
            print(generate_project(args.directory, args.qgis_root))
    except ImportError as error:
        parser.exit(1, f"Demo project not generated: PyQGIS is required: {error}\n")
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        parser.exit(1, f"Demo project not generated: {error}\n")


if __name__ == "__main__":
    main()
