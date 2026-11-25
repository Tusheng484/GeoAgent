"""GeoPilot workflow contracts and runtime."""
import os
from pathlib import Path
import sys

__version__ = "1.4.0"

# QGIS's bundled Python uses native DLLs beside QGIS, not inside Python/DLLs.
# On Windows Python 3.8+ the PATH alone does not resolve extension dependencies.
# Accept only the directory inferred from the interpreter's installation.
_qgis_dlls = None
if os.name == "nt":
    _python = Path(sys.executable).resolve().parent
    if _python.parent.name.lower() == "apps" and _python.name.lower().startswith("python3"):
        _root = _python.parent.parent
        if (_root / "apps/qgis-ltr/bin/qgis_process.exe").is_file():
            _qgis_dlls = os.add_dll_directory(str((_root / "bin").resolve()))

