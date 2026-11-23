"""Generate small, wholly synthetic, metre-grid suitability validation inputs."""

import argparse
import json
from pathlib import Path

from geopilot.tools.processing import ProcessingBackend

EPSG = 32650
CRS = f"EPSG:{EPSG}"
NODATA = -9999


def rect(x0, y0, x1, y1):
    return {"type": "Polygon", "coordinates": [[[x0, y0], [x1, y0], [x1, y1], [x0, y1], [x0, y0]]]}


def line(x, y0, y1):
    return {"type": "LineString", "coordinates": [[x, y0], [x, y1]]}


def write_json(path: Path, data: object) -> None:
    with path.open("x", encoding="utf-8") as stream:
        json.dump(data, stream, indent=2, ensure_ascii=False, allow_nan=False)
        stream.write("\n")


def vector(path: Path, *features: tuple[dict, dict]) -> None:
    write_json(path, {"type": "FeatureCollection",
                      "crs": {"type": "name", "properties": {"name": CRS}},
                      "features": [{"type": "Feature", "geometry": geometry, "properties": properties}
                                   for geometry, properties in features]})


def raster(directory: Path, basename: str, rows: list[list[float]], backend: ProcessingBackend) -> Path:
    # AAIGrid is an inspectable deterministic source; the runtime consumes the GeoTIFF snapshot.
    ascii_path = directory / (basename + ".asc")
    height, width = len(rows), len(rows[0])
    with ascii_path.open("x", encoding="ascii") as stream:
        stream.write(f"ncols {width}\nnrows {height}\nxllcorner 499800\nyllcorner 3399800\n"
                     f"cellsize 100\nnodata_value {NODATA}\n")
        for row in rows:
            stream.write(" ".join(map(str, row)) + "\n")
    tif = directory / (basename + ".tif")
    backend._app("gdal_translate", ["-of", "GTiff", "-ot", "Float32", "-a_srs", CRS,
                                    str(ascii_path), str(tif)], directory=directory)
    return tif


def generate(directory: Path, backend: ProcessingBackend) -> Path:
    directory = directory.resolve()
    directory.mkdir(parents=True, exist_ok=False)
    vector(directory / "study.geojson", (rect(500000, 3400000, 501200, 3401000), {}))
    vector(directory / "roads.geojson",
           (line(500600, 3399700, 3401300), {"road_class": "primary"}),
           (line(501150, 3399700, 3401300), {"road_class": "secondary"}))
    vector(directory / "built_up.geojson", (rect(500200, 3400600, 500300, 3400800), {}))
    vector(directory / "river_centerline.geojson", (line(500500, 3399700, 3401300), {}))
    vector(directory / "river_surface.geojson", (rect(500450, 3399700, 500550, 3401300), {}))
    grid = [[max(0, column - 10) * 100 for column in range(16)] for _ in range(14)]
    grid[7][5] = NODATA
    raster(directory, "dem", grid, backend)
    raster(directory, "threshold_probes", [[0.0, 14.999, 15.0, 15.001, NODATA, 89.0]], backend)

    def source(name, geometry, suffix, role=None, **metadata):
        return {"id": name, "geometry": geometry, "version": "synthetic-1",
                "path": name + suffix, "crs": CRS, "role": role or name, **metadata}

    context = directory / "context.json"
    write_json(context, {"working_crs": CRS, "datasets": [
        source("study", "polygon", ".geojson", role="study_area"),
        source("roads", "line", ".geojson", fields=["road_class"]),
        source("dem", "raster", ".tif", vertical_unit="m", nodata=NODATA),
        source("built_up", "polygon", ".geojson"),
        source("river_centerline", "line", ".geojson", role="rivers"),
        source("river_surface", "polygon", ".geojson", role="rivers"),
    ]})
    write_json(directory / "intent.json", {
        "task": "suitability", "slope_max_degrees_exclusive": 15, "roads_within_m": 500,
        "road_class_field": "road_class", "primary_road_classes": ["primary"],
        "exclude_existing_development": True,
    })
    return context


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="a new directory to receive local synthetic inputs")
    parser.add_argument("--qgis-root", type=Path)
    args = parser.parse_args()
    print(generate(args.directory, ProcessingBackend(args.qgis_root)))


if __name__ == "__main__":
    main()

