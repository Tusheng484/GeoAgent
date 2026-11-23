"""Build a local, reproducible QGIS plugin archive without installing it."""
import argparse
import configparser
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo


PLUGIN_ID = "geopilot_desktop"
BASE_FILES = {
    "__init__.py", "dock_widget.py", "manifest.py", "metadata.txt",
    "intake_dialog.py", "project_intake.py", "run_bridge.py", "workflow_panel.py",
}


def package_plugin(source: Path, output: Path) -> Path:
    source = source.resolve(strict=True)
    if not source.is_dir():
        raise ValueError("Plugin source must be a directory")
    sources = {
        item.name: item for item in source.iterdir()
        if item.name == "metadata.txt" or (item.suffix == ".py" and not item.name.startswith("."))
    }
    missing = BASE_FILES - sources.keys()
    if missing:
        raise ValueError("Missing plugin files: " + ", ".join(sorted(missing)))
    for name, item in sources.items():
        if not item.is_file() or item.is_symlink() or item.resolve(strict=True).parent != source:
            raise ValueError(f"Unsafe plugin file: {name}")
    settings = configparser.ConfigParser(interpolation=None)
    settings.read_string(sources["metadata.txt"].read_text(encoding="utf-8-sig"))
    for field in ("name", "version", "qgisMinimumVersion"):
        if not settings.get("general", field, fallback="").strip():
            raise ValueError(f"Plugin metadata does not declare {field}")
    output = output.absolute()
    if output.suffix.lower() != ".zip" or not output.parent.is_dir():
        raise ValueError("Choose a .zip in an existing output directory")
    payloads = {name: item.read_bytes() for name, item in sources.items()}
    with ZipFile(output, "x", compression=ZIP_DEFLATED, compresslevel=9) as archive:
        for name, payload in sorted(payloads.items()):
            entry = ZipInfo(f"{PLUGIN_ID}/{name}", date_time=(1980, 1, 1, 0, 0, 0))
            entry.create_system = 3
            entry.external_attr = 0o100644 << 16
            archive.writestr(entry, payload, compress_type=ZIP_DEFLATED, compresslevel=9)
    with ZipFile(output) as archive:
        expected = [f"{PLUGIN_ID}/{name}" for name in sorted(payloads)]
        if archive.namelist() != expected or archive.testzip() is not None:
            raise RuntimeError("Plugin archive integrity check failed")
    return output


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path, help="New .zip path")
    args = parser.parse_args(argv)
    try:
        print(package_plugin(Path(__file__).resolve().parents[1] / "apps/qgis_plugin", args.output))
    except (OSError, ValueError, RuntimeError, configparser.Error) as exc:
        parser.exit(1, f"{exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())