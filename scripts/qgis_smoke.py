"""Verify a 100 m river exclusion with QGIS Processing and synthetic data."""

import argparse
from contextlib import closing
import json
import math
import os
from pathlib import Path
import sqlite3
import subprocess
from tempfile import TemporaryDirectory


def run_processing(executable: str, env: dict[str, str], algorithm: str, **inputs: object) -> None:
    result = subprocess.run(
        [executable, "--skip-loading-plugins", "--no-python", "run", algorithm, "-"],
        input=json.dumps({"inputs": inputs}),
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        env=env,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(f"{algorithm} exited with {result.returncode}\n{result.stderr}\n{result.stdout}")
    output = Path(str(inputs["OUTPUT"]))
    if not output.is_file():
        raise RuntimeError(f"{algorithm} did not create {output.name}")


def write_fixture(path: Path, geometry_type: str, coordinates: list) -> bytes:
    content = json.dumps({
        "type": "FeatureCollection",
        "crs": {"type": "name", "properties": {"name": "EPSG:32650"}},
        "features": [{
            "type": "Feature",
            "properties": {},
            "geometry": {"type": geometry_type, "coordinates": coordinates},
        }],
    }).encode("utf-8")
    path.write_bytes(content)
    return content


def windows_qgis_env(root: Path) -> dict[str, str]:
    root = root.resolve()
    qgis = root / "apps" / "qgis-ltr"
    env = os.environ.copy()
    env["QT_QPA_PLATFORM"] = "offscreen"
    env["QGIS_PREFIX_PATH"] = qgis.as_posix()
    env["QT_PLUGIN_PATH"] = os.pathsep.join(map(str, [qgis / "qtplugins", root / "apps" / "Qt5" / "plugins"]))
    runtime_paths = [qgis / "bin", root / "apps" / "Qt5" / "bin", root / "bin"]
    env["PATH"] = os.pathsep.join([*map(str, runtime_paths), env.get("PATH", "")])
    return env


def verify_river_exclusion(
    directory: Path, executable: str, ogrinfo: str, env: dict[str, str],
) -> tuple[Path, float, int]:
    env = {**env, "QGIS_CUSTOM_CONFIG_PATH": str(directory / "processing-profile")}
    candidate = directory / "candidate.geojson"
    river = directory / "river.geojson"
    buffer = directory / "river_buffer.gpkg"
    remaining = directory / "remaining.gpkg"
    overlap = directory / "overlap.gpkg"

    candidate_bytes = write_fixture(candidate, "Polygon", [[
        [500000, 3400000], [501000, 3400000], [501000, 3401000],
        [500000, 3401000], [500000, 3400000],
    ]])
    river_bytes = write_fixture(river, "LineString", [[500500, 3399900], [500500, 3401100]])
    run_processing(executable, env, "native:buffer", INPUT=str(river), DISTANCE=100,
                   DISSOLVE=True, OUTPUT=str(buffer))
    run_processing(executable, env, "native:difference", INPUT=str(candidate),
                   OVERLAY=str(buffer), OUTPUT=str(remaining))
    run_processing(executable, env, "native:intersection", INPUT=str(remaining),
                   OVERLAY=str(buffer), OUTPUT=str(overlap))
    measurement = subprocess.run(
        [ogrinfo, "-ro", "-json", "-features", "-dialect", "SQLite", "-sql",
         "SELECT SUM(ST_Area(geom)) AS area FROM remaining", str(remaining)],
        capture_output=True,
        encoding="utf-8",
        timeout=60,
        env=env,
        check=True,
    )
    area = json.loads(measurement.stdout)["layers"][0]["features"][0]["properties"]["area"]
    with closing(sqlite3.connect(remaining)) as db:
        (srs_id,) = db.execute("SELECT srs_id FROM gpkg_geometry_columns").fetchone()
    with closing(sqlite3.connect(overlap)) as db:
        (overlap_count,) = db.execute("SELECT COUNT(*) FROM overlap").fetchone()

    if area is None or not math.isclose(area, 800_000, rel_tol=0, abs_tol=0.01):
        raise RuntimeError(f"Unexpected candidate area: {area!r} m²")
    if srs_id != 32650 or overlap_count:
        raise RuntimeError(f"Unexpected output CRS or overlap: EPSG:{srs_id}, {overlap_count} features")
    if candidate.read_bytes() != candidate_bytes or river.read_bytes() != river_bytes:
        raise RuntimeError("Fixture source data was modified")
    return remaining, area, srs_id


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--qgis-root", type=Path, help="Windows installation directory of QGIS LTR")
    args = parser.parse_args()
    env = {**os.environ, "QT_QPA_PLATFORM": "offscreen"}
    executable = "qgis_process"
    ogrinfo = "ogrinfo"
    if args.qgis_root:
        root = args.qgis_root.resolve()
        executable = str(root / "apps" / "qgis-ltr" / "bin" / "qgis_process.exe")
        ogrinfo = str(root / "bin" / "ogrinfo.exe")
        if not Path(executable).is_file():
            parser.error(f"QGIS Processing executable was not found at {executable}")
        env = windows_qgis_env(root)

    with TemporaryDirectory(prefix="geopilot-qgis-") as tmp:
        _, area, srs_id = verify_river_exclusion(Path(tmp), executable, ogrinfo, env)
        print(f"QGIS smoke passed: candidate area {area:.2f} m², no polygon overlap, EPSG:{srs_id}")


if __name__ == "__main__":
    main()
