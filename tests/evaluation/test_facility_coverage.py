"""T02: run installed QGIS against a known road/facility feature-set oracle."""

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from examples.suitability.generate import CRS, line, vector
from geopilot.tools.processing import ProcessingBackend

X, Y = 500000, 3400000
DISTANCE = 100
FACILITIES = {
    "centerline": (X, Y),
    "inside_west": (X - 75, Y),
    "inside_east": (X + 99, Y),
    "west_boundary": (X - 100, Y),
    "east_boundary": (X + 100, Y),
    "cap_boundary": (X, Y + 300),
    "outside_one_metre": (X + 101, Y),
    "outside_road_cap": (X, Y + 301),
    "near_secondary_only": (X + 1020, Y),
}
EXPECTED = ["centerline", "inside_west", "inside_east", "west_boundary", "east_boundary", "cap_boundary"]


@unittest.skipUnless(os.environ.get("GEOPILOT_QGIS_ROOT"), "Set GEOPILOT_QGIS_ROOT for the actual QGIS check")
class FacilityCoverageQgisTests(unittest.TestCase):
    def test_primary_road_buffer_covers_exact_fixture_facility_ids(self):
        backend = ProcessingBackend(Path(os.environ["GEOPILOT_QGIS_ROOT"]))
        with TemporaryDirectory(prefix="gp-t02-") as temporary:
            directory = Path(temporary).resolve()
            roads = directory / "roads.geojson"
            facilities = directory / "facilities.geojson"
            selected = directory / "main_roads.gpkg"
            buffer = directory / "road_buffer.gpkg"
            covered = directory / "covered.gpkg"
            vector(roads,
                   (line(X, Y - 200, Y + 200), {"road_id": "main", "road_class": "primary"}),
                   (line(X + 1000, Y - 200, Y + 200), {"road_id": "local", "road_class": "secondary"}))
            vector(facilities, *(
                ({"type": "Point", "coordinates": [x, y]}, {"facility_id": facility_id})
                for facility_id, (x, y) in FACILITIES.items()
            ))
            before = (roads.read_bytes(), facilities.read_bytes())

            backend._processing("native:extractbyexpression", selected, INPUT=str(roads),
                                EXPRESSION='"road_class" = \'primary\'')
            backend._processing("native:buffer", buffer, INPUT=str(selected), DISTANCE=DISTANCE, DISSOLVE=True,
                                SEGMENTS=64)
            # The point-in-buffer operation is a benchmark-only QGIS call, not a
            # new operation in GeoPilot's executable planner allowlist.
            backend._app("qgis_process",
                         ["--skip-loading-plugins", "--no-python", "run", "native:extractbylocation", "-"],
                         stdin=json.dumps({"inputs": {
                             "INPUT": str(facilities), "INTERSECT": str(buffer),
                             "PREDICATE": [0], "OUTPUT": str(covered),
                         }}), directory=directory)

            with closing(sqlite3.connect(selected.as_uri() + "?mode=ro", uri=True)) as connection:
                self.assertEqual(connection.execute("SELECT road_id FROM main_roads").fetchall(), [("main",)])
            with closing(sqlite3.connect(covered.as_uri() + "?mode=ro", uri=True)) as connection:
                actual = [row[0] for row in connection.execute("SELECT facility_id FROM covered")]
            self.assertCountEqual(actual, EXPECTED)
            self.assertEqual(backend._epsg(backend._crs(str(covered), directory)), CRS)
            self.assertEqual((roads.read_bytes(), facilities.read_bytes()), before)
            print(f"T02 ({CRS}, {DISTANCE} m): {len(actual)}/{len(FACILITIES)} facilities covered: "
                  + ", ".join(sorted(actual)))

