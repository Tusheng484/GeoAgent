"""Narrow worker transport for the installed GDAL/NumPy runtime."""

import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory


class RasterProcessingError(RuntimeError):
    """A local raster request could not be safely processed."""


def imagery_request(request, qgis_root, *, timeout, pyqgis=False):
    executable, dll = sys.executable, []
    source = Path(__file__).resolve().parents[2]
    env = {**os.environ, "PYTHONPATH": str(source), "PYTHONIOENCODING": "utf-8", "PYTHONNOUSERSITE": "1"}
    if qgis_root is not None:
        root = Path(qgis_root).resolve(strict=True)
        executable, bin_dir, env = qgis_python(root)
        dll = [str(bin_dir)]
        if pyqgis:
            qgis, qt = root / "apps" / "qgis-ltr", root / "apps" / "Qt5"
            windows = Path(os.environ["SystemRoot"])
            env.update(QGIS_PREFIX_PATH=qgis.as_posix(),
                       QT_PLUGIN_PATH=os.pathsep.join(map(str, (qt / "plugins", qgis / "qtplugins"))),
                       PYTHONPATH=os.pathsep.join(map(str, (source, qgis / "python"))),
                       PATH=os.pathsep.join(map(str, (qgis / "bin", qt / "bin", bin_dir,
                                                     windows / "System32", windows, windows / "System32" / "WBem"))))
            dll.extend(map(str, (qgis / "bin", qt / "bin")))
    for key in tuple(env):
        if key.startswith("GEOPILOT_MODEL_") or key == "PYTHONHOME":
            env.pop(key)
    with TemporaryDirectory(prefix="gp-imagery-") as profile:
        if pyqgis:
            env.update(QT_QPA_PLATFORM="offscreen", QGIS_CUSTOM_CONFIG_PATH=profile)
        try:
            reply = subprocess.run([str(executable), "-B", "-m", "geopilot.remote_sensing._imagery_worker", *dll],
                                   input=json.dumps(request, allow_nan=False), capture_output=True,
                                   encoding="utf-8", errors="replace", timeout=timeout, env=env, check=False)
        except subprocess.TimeoutExpired as exc:
            raise RasterProcessingError(f"影像操作超过 {timeout} 秒。") from exc
    if reply.returncode:
        raise RasterProcessingError(reply.stderr.strip()[-1200:] or f"影像进程退出，代码 {reply.returncode}。")
    try:
        response = json.loads(reply.stdout)
    except json.JSONDecodeError as exc:
        raise RasterProcessingError("影像进程未返回有效结果。") from exc
    if response.get("success") is not True:
        raise RasterProcessingError(response.get("error", "影像处理失败。"))
    return response["result"]


def qgis_python(root: Path) -> tuple[Path, Path, dict[str, str]]:
    root = root.resolve()
    candidates = [
        candidate for candidate in (root / "apps").glob("Python3*/python.exe")
        if all((candidate.parent / "Lib" / "site-packages" / name).is_dir() for name in ("osgeo", "numpy"))
    ]
    bin_dir = root / "bin"
    if len(candidates) != 1 or not bin_dir.is_dir():
        raise RasterProcessingError("Expected one installed QGIS Python with GDAL and NumPy under the QGIS root")
    env = {
        **os.environ, "PATH": os.pathsep.join((str(bin_dir), os.environ.get("PATH", ""))),
        "PYTHONPATH": str(Path(__file__).resolve().parents[2]), "PYTHONIOENCODING": "utf-8",
        "PYTHONNOUSERSITE": "1", "PROJ_NETWORK": "OFF", "GDAL_PAM_ENABLED": "NO",
        "GDAL_DISABLE_READDIR_ON_OPEN": "EMPTY_DIR",
        "PROJ_DATA": str(root / "share" / "proj"), "GDAL_DATA": str(root / "apps" / "gdal" / "share" / "gdal"),
    }
    env.pop("PYTHONHOME", None)
    return candidates[0], bin_dir, env


def dispatch(request: dict, qgis_root: Path | None, timeout: float) -> None:
    if qgis_root is None:
        # Do not change the caller's GDAL configuration outside the duration of the
        # kernel operation; a QGIS root also provides subprocess isolation and timeout.
        try:
            from ._worker import run
            run(request)
        except ImportError as exc:
            raise RasterProcessingError("This Python requires GDAL and NumPy; provide the installed QGIS root") from exc
        except (OSError, ValueError, RuntimeError) as exc:
            raise RasterProcessingError(str(exc)) from exc
        return
    executable, bin_dir, env = qgis_python(qgis_root)
    try:
        result = subprocess.run(
            [str(executable), "-B", "-m", "geopilot.remote_sensing._worker", str(bin_dir)],
            input=json.dumps(request, allow_nan=False), capture_output=True,
            encoding="utf-8", errors="replace", env=env, timeout=timeout, shell=False, check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise RasterProcessingError(f"Raster operation timed out after {timeout:g} seconds") from exc
    except OSError as exc:
        raise RasterProcessingError("Unable to start installed QGIS Python") from exc
    if result.returncode:
        raise RasterProcessingError(result.stderr.strip()[-1500:] or f"QGIS Python exited {result.returncode}")
    try:
        response = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise RasterProcessingError("QGIS worker did not return a valid response") from exc
    if response.get("success") is not True:
        raise RasterProcessingError(str(response.get("error", "Raster worker failed")))

