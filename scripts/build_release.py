"""Assemble local release artifacts from an explicit source allowlist."""
import argparse
import configparser
import hashlib
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from package_qgis_plugin import package_plugin


ROOT = Path(__file__).resolve().parents[1]


def package_portable(root: Path, output: Path) -> Path:
    """A ZIP with the whole browser runtime, and no machine data or secrets."""
    fixed = ["launch_agent.cmd", "START_HERE.md", "docs/browser-agent-guide.md",
             "docs/browser-agent-design.md", "docs/browser-agent-acceptance.md", "docs/remote-sensing.md",
             "docs/sentinel-parcel-acceptance-fixture.md",
             "scripts/demo_agent_project.py", "scripts/demo_remote_sensing.py", "scripts/verify_model_api.py",
             "scripts/demo_sentinel_parcels.py", "examples/suitability/generate.py"]
    paths = [root / rel for rel in fixed]
    paths.extend(p for p in (root / "src/geopilot").rglob("*")
                 if p.is_file() and p.suffix in {".py", ".html", ".css", ".js"}
                 and "__pycache__" not in p.parts)
    if any(not p.is_file() or p.resolve() != p for p in paths):
        raise ValueError("Portable release contains missing or indirect paths")
    with ZipFile(output, "x", compression=ZIP_DEFLATED, compresslevel=9) as archive:
        for p in sorted(paths):
            entry = ZipInfo(p.relative_to(root).as_posix(), (1980, 1, 1, 0, 0, 0))
            entry.external_attr = 0o100644 << 16
            archive.writestr(entry, p.read_bytes(), compress_type=ZIP_DEFLATED, compresslevel=9)
    with ZipFile(output) as archive:
        if archive.testzip() is not None or set(archive.namelist()) != {p.relative_to(root).as_posix() for p in paths}:
            raise ValueError("Portable release integrity check failed")
    return output


def build_release(root: Path, destination: Path) -> None:
    root = root.resolve(strict=True)
    destination = destination.absolute()
    if destination.exists() or destination.is_symlink() or not destination.parent.is_dir():
        raise ValueError("Choose a new output directory inside an existing directory")
    core = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    module = (root / "src/geopilot/__init__.py").read_text(encoding="utf-8")
    metadata = configparser.ConfigParser(interpolation=None)
    metadata.read_string((root / "apps/qgis_plugin/metadata.txt").read_text(encoding="utf-8"))
    if (not re.fullmatch(r"\d+\.\d+\.\d+", core)
            or not re.search(rf'^__version__ = "{re.escape(core)}"$', module, re.MULTILINE)
            or metadata["general"]["version"] != core):
        raise ValueError("Core, CLI and QGIS plugin versions must agree")
    # Stage only source, never reuse setuptools' previous build output.
    with tempfile.TemporaryDirectory(prefix=".geopilot-release-", dir=destination.parent) as tmp:
        stage = Path(tmp)
        source = stage / "source"
        output = stage / "release"
        source.mkdir()
        output.mkdir()
        for filename in ("README.md", "pyproject.toml"):
            shutil.copyfile(root / filename, source / filename)
        shutil.copytree(root / "src/geopilot", source / "src/geopilot",
                        ignore=shutil.ignore_patterns("__pycache__", "*.py[cod]", "*.egg-info"))
        env = dict(os.environ, SOURCE_DATE_EPOCH="315532800", PYTHONHASHSEED="0")
        # Use the already-installed PEP 517 backend directly. In particular, avoid
        # pip's deeply nested temporary wheel cache on Windows.
        subprocess.run([sys.executable, "-I", "-c",
                        "from setuptools.build_meta import build_wheel; import sys; build_wheel(sys.argv[1])",
                        str(output)], cwd=source, check=True, env=env)
        wheel = output / f"geopilot-{core}-py3-none-any.whl"
        with ZipFile(wheel) as archive:
            names = set(archive.namelist())
            if (archive.testzip() is not None or not {
                "geopilot/cli.py", "geopilot/remote_sensing_cli.py",
                "geopilot/imagery_cli.py", "geopilot/tools/imagery.py", "geopilot/agent/imagery_plan.py",
                "geopilot/remote_sensing/_imagery_worker.py",
                "geopilot/web.py", "geopilot/web_assets/index.html",
                "geopilot/web_assets/app.js", "geopilot/web_assets/style.css",
                "geopilot/agent/dialogue.py", "geopilot/agent/providers.py", "geopilot/agent/model_store.py",
                "geopilot/agent/project_source.py", "geopilot/agent/engineering.py",
                f"geopilot-{core}.dist-info/METADATA",
            }.issubset(names)):
                raise ValueError("Wheel is incomplete or corrupt")
        plugin = package_plugin(root / "apps/qgis_plugin", output / f"GeoPilot-QGIS-{core}.zip")
        bundle = package_portable(root, output / f"GeoPilot-Portable-{core}.zip")
        with (output / "SHA256SUMS.txt").open("x", encoding="utf-8", newline="\n") as sums:
            for artifact in sorted((wheel, plugin, bundle)):
                sums.write(f"{hashlib.sha256(artifact.read_bytes()).hexdigest()}  {artifact.name}\n")
        # mkdir prevents overwriting an existing release, including on Windows.
        destination.mkdir()
        for artifact in output.iterdir():
            artifact.rename(destination / artifact.name)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        build_release(ROOT, args.output)
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError, configparser.Error) as exc:
        parser.exit(1, f"{exc}\n")
    print(args.output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

