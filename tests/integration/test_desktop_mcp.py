"""Opt-in Windows integration test with an isolated QGIS Desktop profile."""

import asyncio
from hashlib import sha256
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

from geopilot.tools.desktop_mcp import DesktopMcpError, check_desktop_socket, open_desktop
from scripts.qgis_smoke import verify_river_exclusion, windows_qgis_env


# QGIS executes this script in its main thread after opening the application.
_START_FIXTURE = """
import json
import os
from pathlib import Path
import sys
import traceback

from osgeo import gdal, osr
from qgis.core import Qgis, QgsCoordinateReferenceSystem, QgsProject, QgsVectorLayer
from qgis.utils import iface

directory = Path(os.environ["GEOPILOT_M0_DIRECTORY"])
try:
    sys.path.insert(0, os.environ["GEOPILOT_M0_PLUGIN_PARENT"])
    from qgis_mcp_plugin.server import QgisMCPServer

    project = QgsProject.instance()
    project.setTitle("GeoPilot M0 fixture")
    project.setCrs(QgsCoordinateReferenceSystem("EPSG:32650"))
    for filename in ("candidate", "river"):
        layer = QgsVectorLayer(str(directory / (filename + ".geojson")), filename, "ogr")
        if not layer.isValid():
            raise RuntimeError("Unable to load fixture layer " + filename)
        project.addMapLayer(layer)

    for index in range(50):
        layer = QgsVectorLayer("Point?crs=epsg:32650&field=label:string(32)", f"sample {index}", "memory")
        project.addMapLayer(layer)
    project.setFileName(str(directory / "desktop.qgz"))
    if not project.write():
        raise RuntimeError("Unable to save QGIS fixture project")

    server = QgisMCPServer(host="127.0.0.1", port=int(os.environ["QGIS_MCP_PORT"]), iface=iface)
    if not server.start():
        raise RuntimeError(server.start_error)
    report = {
        "qgis": Qgis.QGIS_VERSION,
        "gdal": gdal.VersionInfo("RELEASE_NAME"),
        "proj": [osr.GetPROJVersionMajor(), osr.GetPROJVersionMinor(), osr.GetPROJVersionMicro()],
        "pid": os.getpid(),
    }
    temporary = directory / "desktop-starting.json"
    temporary.write_text(json.dumps(report), encoding="utf-8")
    temporary.replace(directory / "desktop-ready.json")
except Exception:
    (directory / "desktop-error.txt").write_text(traceback.format_exc(), encoding="utf-8")
"""


def _digest(path: Path) -> str:
    return sha256(path.read_bytes()).hexdigest()


def _available_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _wait_for_desktop(process: subprocess.Popen, directory: Path) -> dict:
    ready = directory / "desktop-ready.json"
    error = directory / "desktop-error.txt"
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        if ready.exists():
            return json.loads(ready.read_text(encoding="utf-8"))
        if error.exists():
            raise RuntimeError(error.read_text(encoding="utf-8"))
        if process.poll() is not None:
            raise RuntimeError(f"QGIS Desktop exited with {process.returncode}")
        time.sleep(0.2)
    raise RuntimeError("QGIS Desktop did not start its test MCP plugin within 45 seconds")


@unittest.skipUnless(os.name == "nt" and os.environ.get("GEOPILOT_M0_QGIS_ROOT"),
                     "Set GEOPILOT_M0_QGIS_ROOT to run the QGIS Desktop integration test")
class DesktopMcpIntegration(unittest.TestCase):
    def test_live_desktop(self) -> None:
        root = Path(os.environ["GEOPILOT_M0_QGIS_ROOT"]).resolve(strict=True)
        plugin_parent = Path(os.environ["GEOPILOT_M0_PLUGIN_PARENT"]).resolve(strict=True)
        if not (plugin_parent / "qgis_mcp_plugin" / "metadata.txt").is_file():
            self.fail("GEOPILOT_M0_PLUGIN_PARENT must contain qgis_mcp_plugin")
        command = json.loads(os.environ.get("GEOPILOT_M0_SERVER_COMMAND", '["qgis-mcp-server"]'))
        with TemporaryDirectory(prefix="geopilot-m0-") as temp:
            directory = Path(temp).resolve()
            env = windows_qgis_env(root)
            artifact, area, epsg = verify_river_exclusion(
                directory, str(root / "apps/qgis-ltr/bin/qgis_process.exe"),
                str(root / "bin/ogrinfo.exe"), env,
            )
            token = secrets.token_urlsafe(32)
            client_env = {"QGIS_MCP_PORT": str(_available_port()), "QGIS_MCP_TOKEN": token}
            desktop_env = {
                **env, **client_env,
                "PYTHONHOME": str(root / "apps/Python312"),
                "PYTHONPATH": str(root / "apps/qgis-ltr/python"),
                "QGIS_CUSTOM_CONFIG_PATH": str(directory / "desktop-config"),
                "GEOPILOT_M0_DIRECTORY": str(directory),
                "GEOPILOT_M0_PLUGIN_PARENT": str(plugin_parent),
            }
            startup = directory / "load_fixture.py"
            startup.write_text(_START_FIXTURE, encoding="utf-8")
            profiles = directory / "profiles"
            profiles.mkdir()
            log_path = directory / "desktop.log"
            with log_path.open("wb") as log:
                process = subprocess.Popen(
                    [str(root / "bin/qgis-ltr-bin.exe"), "--nologo", "--noplugins",
                     "--profiles-path", str(profiles), "--profile", "geopilot-m0",
                     "--code", str(startup)],
                    cwd=directory, env=desktop_env, stdout=log, stderr=subprocess.STDOUT,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
                try:
                    versions = _wait_for_desktop(process, directory)
                    self.assertEqual(versions["pid"], process.pid)
                    with patch.dict(os.environ, client_env):
                        check_desktop_socket()
                        asyncio.run(self._wrong_token(command))
                        asyncio.run(self._exercise(command, directory, artifact))
                except Exception:
                    sys.stderr.write(log_path.read_text(encoding="utf-8", errors="replace"))
                    raise
                finally:
                    if process.poll() is None:
                        process.terminate()
                        process.wait(timeout=10)
            print(f"QGIS {versions['qgis']}, GDAL {versions['gdal']}, "
                  f"PROJ {'.'.join(map(str, versions['proj']))}")
            print("Wrong token rejected. All source files and the saved project passed the SHA-256 check.")
            print(f"Three desktop publication cycles passed, {area:.2f} m², EPSG:{epsg}")

    async def _wrong_token(self, command: list[str]) -> None:
        messages = []
        with patch.dict(os.environ, {"QGIS_MCP_TOKEN": secrets.token_urlsafe(32)}):
            try:
                async with open_desktop(command):
                    self.fail("QGIS accepted the wrong token")
            except* DesktopMcpError as errors:
                messages.append(str(errors))
                pending = list(errors.exceptions)
                while pending:
                    error = pending.pop()
                    if isinstance(error, BaseExceptionGroup):
                        pending.extend(error.exceptions)
                    else:
                        messages.append(str(error))
        self.assertRegex(" ".join(messages).lower(), r"authenticat|token")

    async def _exercise(self, command: list[str], directory: Path, artifact: Path) -> None:
        project_path = directory / "desktop.qgz"
        inputs = [directory / "candidate.geojson", directory / "river.geojson", project_path, artifact]
        original = [_digest(path) for path in inputs]
        publication = {
            "artifact_root": directory, "verified_sha256": original[-1],
            "expected_project": project_path, "confirmed": True,
        }
        async with open_desktop(command) as desktop:
            observed_ids = set()
            for cycle in range(3):
                project = await desktop.inspect_project()
                self.assertEqual(Path(project.filename).resolve(), project_path)
                self.assertEqual(project.title, "GeoPilot M0 fixture")
                self.assertEqual(project.crs, "EPSG:32650")
                self.assertEqual(project.layer_count, 52 + cycle)
                layers = await desktop.list_layers()
                self.assertEqual(len(layers), 52 + cycle)
                by_name = {layer.name: layer for layer in layers}
                self.assertEqual(by_name["river"].geometry_type, 1)
                self.assertEqual(Path(by_name["river"].source).resolve(), inputs[1])
                self.assertEqual(by_name["candidate"].crs, "EPSG:32650")
                self.assertEqual(next(iter(by_name["sample 49"].fields)).name, "label")
                if cycle == 0:
                    with self.assertRaisesRegex(DesktopMcpError, "confirmation"):
                        await desktop.publish_layer(artifact, "Unconfirmed", **{**publication, "confirmed": False})
                    with self.assertRaisesRegex(DesktopMcpError, "verified artifact"):
                        await desktop.publish_layer(artifact, "Unverified", **{**publication, "verified_sha256": "0" * 64})
                    with self.assertRaisesRegex(DesktopMcpError, "confirmed project"):
                        await desktop.publish_layer(artifact, "Wrong project", **{
                            **publication, "expected_project": directory / "another.qgz",
                        })
                name = f"River exclusion {cycle + 1}"
                layer_id = await desktop.publish_layer(artifact, name, **publication)
                self.assertNotIn(layer_id, observed_ids)
                observed_ids.add(layer_id)

            layers = await desktop.list_layers()
            self.assertEqual(len(layers), 55)
            results = [layer for layer in layers if layer.id in observed_ids]
            self.assertEqual({layer.name for layer in results}, {f"River exclusion {n}" for n in range(1, 4)})
            for layer in results:
                self.assertTrue(layer.is_valid)
                self.assertEqual(layer.crs, "EPSG:32650")
                self.assertEqual(layer.geometry_type, 2)
                self.assertEqual(Path(layer.source.split("|", 1)[0]).resolve(), artifact)
        self.assertEqual([_digest(path) for path in inputs], original)


if __name__ == "__main__":
    unittest.main()
