"""JSON CLI for the native online imagery tools."""

from dataclasses import asdict
import json
from pathlib import Path
import sys

from geopilot.tools import imagery


def register(commands):
    command = commands.add_parser("imagery", help="Search, retrieve and prepare public Sentinel-2 COGs")
    tools = command.add_subparsers(dest="imagery_command", required=True)
    search = tools.add_parser("search", help="Search Earth Search by region, dates and cloud cover")
    inspect = tools.add_parser("inspect", help="Read STAC metadata for one scene")
    download = tools.add_parser("download", help="Download selected full-scene COG bands")
    subset = tools.add_parser("subset", help="Read one band over a WGS84 region")
    prepare = tools.add_parser("prepare", help="Prepare one or two scenes and calculate indices and changes")
    load = tools.add_parser("load", help="Load local GeoTIFF results into a new QGIS project")
    for parser in (search, subset, prepare):
        parser.add_argument("--bbox", type=float, nargs=4, required=True, metavar=("WEST", "SOUTH", "EAST", "NORTH"))
    search.add_argument("--start", required=True)
    search.add_argument("--end", required=True)
    search.add_argument("--max-cloud", type=float, default=30)
    search.add_argument("--limit", type=int, default=8)
    for parser in (inspect, download, subset):
        parser.add_argument("scene")
    for parser in (download, subset, prepare, load):
        parser.add_argument("--output", type=Path, required=True)
    download.add_argument("bands", nargs="+", choices=tuple(imagery.BANDS))
    subset.add_argument("band", choices=tuple(imagery.BANDS))
    for parser in (subset, prepare, load):
        parser.add_argument("--qgis-root", type=Path)
    for parser in (subset, prepare):
        parser.add_argument("--source-dir", type=Path, help="Local directory containing downloaded <scene>/<band>.tif")
    prepare.add_argument("scenes", nargs="+")
    prepare.add_argument("--resolution", type=int, choices=(10, 20), default=10)
    prepare.add_argument("--qgis-project", action="store_true")
    load.add_argument("directory", type=Path)


def run(args):
    try:
        command = args.imagery_command
        if command == "search":
            result = [asdict(scene) for scene in imagery.search_imagery(args.bbox, args.start, args.end,
                                                                      args.max_cloud, limit=args.limit)]
        elif command == "inspect":
            result = asdict(imagery.inspect_imagery(args.scene))
        elif command == "download":
            result = imagery.download_bands(imagery.inspect_imagery(args.scene), args.bands, args.output)
        elif command == "subset":
            result = imagery.read_cog_subset(imagery.inspect_imagery(args.scene), args.band, args.bbox, args.output,
                                             qgis_root=args.qgis_root, source_dir=args.source_dir)
        elif command == "prepare":
            if not 1 <= len(args.scenes) <= 2:
                raise ValueError("请选择一景或两景 Sentinel-2 影像。")
            result = imagery.prepare_imagery([imagery.inspect_imagery(scene) for scene in args.scenes], args.bbox,
                                             args.output, resolution=args.resolution, qgis_root=args.qgis_root,
                                             source_dir=args.source_dir, qgis_project=args.qgis_project)
        else:
            result = imagery.load_to_qgis(args.directory, args.output, qgis_root=args.qgis_root)
        print(json.dumps(result, ensure_ascii=False, allow_nan=False, indent=2))
        return 0
    except (OSError, ValueError, RuntimeError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
