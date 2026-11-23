"""Launch the local GeoPilot revision CLI without blocking the QGIS GUI."""

from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import re
from typing import Literal

try:
    from qgis.PyQt.QtCore import QCoreApplication, QObject, QProcess, QProcessEnvironment, pyqtSignal
except ImportError:
    QProcess = None


_RUN_ID = re.compile(r"[0-9a-f]{32}")
_STATUS = {"succeeded", "failed", "cancelled"}
_BOOTSTRAP = "import runpy,sys; sys.path.insert(0,sys.argv.pop(1)); runpy.run_module('geopilot',run_name='__main__')"
_MAX_STDOUT = 8 * 1024 * 1024
_MAX_STDERR = 8192


@dataclass(frozen=True, kw_only=True)
class RevisionJob:
    action: Literal["init", "apply", "history"]
    python_executable: Path
    workspace: Path
    task_id: str
    runtime_source: Path | None = None
    revision_id: str | None = None
    parent_revision_id: str | None = None
    context: Path | None = None
    intent: Path | None = None
    qgis_root: Path | None = None
    tolerance_m2: float | None = None
    tolerance_source: str | None = None
    timeout_seconds: float = 120
    activate: bool = False
    no_cache: bool = False
    river_dataset: str | None = None
    river_distance_m: float | None = None
    confirm_river_coverage: bool = False
    remove_river: bool = False
    roads_within_m: float | None = None
    sort_area: Literal["default", "descending"] | None = None


@dataclass(frozen=True)
class JobResult:
    ok: bool
    manifest: Path | None
    payload: dict | None
    error: str | None
    exit_code: int | None


def _path(path: Path | None, label: str, *, kind: str) -> Path:
    if not isinstance(path, Path) or not path.is_absolute() or str(path).startswith(("//", "\\\\")):
        raise ValueError(f"Select an absolute local {label} path")
    try:
        result = path.resolve()
        if str(result).startswith(("//", "\\\\")):
            raise ValueError(f"Select a local {label} path")
        if kind == "file" and not result.is_file():
            raise ValueError(f"{label.capitalize()} file does not exist: {result}")
        if (kind == "directory" or (kind == "workspace" and result.exists())) and not result.is_dir():
            raise ValueError(f"{label.capitalize()} must be a local folder")
    except OSError as error:
        raise ValueError(f"Cannot access selected {label}: {error}") from error
    return result


def _text(value: str | None, label: str, *, max_length: int = 128) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > max_length or "\0" in value:
        raise ValueError(f"Provide a valid {label}")
    return value


def _number(value: float | None, label: str, *, allow_zero=False, limit=math.inf) -> str:
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0 or (value == 0 and not allow_zero) or value > limit:
        raise ValueError(f"Provide a finite permitted {label}")
    return str(value)


def _json_input(path: Path | None, label: str, workspace: Path) -> Path:
    result = _path(path, label, kind="file")
    if result.suffix.lower() != ".json":
        raise ValueError(f"Select a JSON file for {label}")
    if result.parent == workspace or result.is_relative_to(workspace / "rt") or result.is_relative_to(workspace / "src"):
        raise ValueError("Choose a workspace separate from source inputs")
    return result


def build_command(job: RevisionJob) -> tuple[str, list[str]]:
    """Build an executable and a literal argv array, never a shell command."""
    if job.action not in ("init", "apply", "history"):
        raise ValueError("Unknown revision action")
    target = _path(job.python_executable, "trusted Python executable", kind="file")
    # A venv interpreter can be a symlink; execute the selected path rather
    # than its resolved base interpreter so Python retains the venv.
    interpreter = job.python_executable
    if (os.name == "nt" and interpreter.suffix.lower() != ".exe") or not os.access(target, os.X_OK):
        raise ValueError("Select a trusted Python executable, not a shell script or batch file")
    work = _path(job.workspace, "revision workspace", kind="workspace")
    args = ["-I", "-X", "utf8", "-B"]
    if job.runtime_source is None:
        args.extend(("-m", "geopilot"))
    else:
        runtime = _path(job.runtime_source, "trusted GeoPilot source", kind="directory")
        if not all((runtime / "geopilot" / filename).is_file() for filename in ("__main__.py", "revision_cli.py")):
            raise ValueError("Select a trusted GeoPilot src folder, or use an interpreter with GeoPilot installed")
        if work == runtime or work.is_relative_to(runtime / "geopilot"):
            raise ValueError("Choose a workspace outside the GeoPilot code")
        args.extend(("-c", _BOOTSTRAP, str(runtime)))
    args.extend(("revision", job.action, "--workspace=" + str(work), "--task=" + _text(job.task_id, "task ID")))
    if job.action == "history":
        return str(interpreter), args

    if any(type(value) is not bool for value in (job.activate, job.no_cache, job.remove_river, job.confirm_river_coverage)):
        raise ValueError("Revision options must be boolean")
    args.extend((
        "--revision=" + _text(job.revision_id, "revision ID"),
        "--tolerance-m2=" + _number(job.tolerance_m2, "area tolerance", allow_zero=True),
        "--tolerance-source=" + _text(job.tolerance_source, "tolerance reason", max_length=1024),
        "--timeout-seconds=" + _number(job.timeout_seconds, "processing timeout"),
    ))
    if job.qgis_root is not None:
        qgis_root = _path(job.qgis_root, "QGIS installation", kind="directory")
        if work.is_relative_to(qgis_root):
            raise ValueError("Choose a workspace outside the QGIS installation")
        args.append("--qgis-root=" + str(qgis_root))
    if job.activate:
        args.append("--activate")
    if job.no_cache:
        args.append("--no-cache")
    if job.action == "init":
        if (job.parent_revision_id is not None or job.river_dataset is not None or job.remove_river
                or job.river_distance_m is not None or job.confirm_river_coverage or job.roads_within_m is not None
                or job.sort_area is not None):
            raise ValueError("Use a revision patch to edit a parent")
        args.extend(("--context=" + str(_json_input(job.context, "context", work)),
                     "--intent=" + str(_json_input(job.intent, "intent", work))))
        return str(interpreter), args

    if job.intent is not None:
        raise ValueError("Use structured edit fields for a revision patch")
    parent = _text(job.parent_revision_id, "parent revision ID")
    if job.revision_id == parent:
        raise ValueError("Choose a new revision ID distinct from its parent")
    args.append("--parent=" + parent)
    if job.river_dataset is not None:
        if job.remove_river or not job.confirm_river_coverage:
            raise ValueError("Adding river exclusion requires explicit coverage confirmation and cannot also remove it")
        args.extend(("--context=" + str(_json_input(job.context, "river context", work)),
                     "--river-dataset=" + _text(job.river_dataset, "river dataset ID"), "--confirm-river-coverage"))
        if job.river_distance_m is not None:
            args.append("--river-distance-m=" + _number(job.river_distance_m, "river distance", limit=100_000))
    elif job.context is not None or job.river_distance_m is not None or job.confirm_river_coverage:
        raise ValueError("Provide an exact river dataset ID for river context, distance or coverage")
    if job.remove_river:
        args.append("--remove-river")
    if job.roads_within_m is not None:
        args.append("--roads-within-m=" + _number(job.roads_within_m, "road distance", limit=100_000))
    if job.sort_area is not None:
        if job.sort_area not in ("default", "descending"):
            raise ValueError("Invalid area sort order")
        args.append("--sort-area=" + job.sort_area)
    if not (job.river_dataset is not None or job.remove_river or job.roads_within_m is not None or job.sort_area is not None):
        raise ValueError("Select a river, road distance, or area sort edit")
    return str(interpreter), args


def _result_path(row: dict, workspace: Path, *, verify_present: bool) -> Path:
    run_id = row.get("run_id")
    if not isinstance(run_id, str) or not _RUN_ID.fullmatch(run_id):
        raise ValueError("Invalid run ID in the revision response")
    raw = row.get("manifest")
    expected = workspace / "rt" / "runs" / run_id / "run.json"
    if not isinstance(raw, str) or Path(raw) != expected or expected.resolve() != expected:
        raise ValueError("Revision manifest is outside its expected run workspace")
    if verify_present and not expected.is_file():
        raise ValueError("Revision manifest is missing")
    return expected


def _reject_constant(raw):
    raise ValueError(f"Invalid JSON number: {raw}")


def decode_result(job: RevisionJob, exit_code: int, stdout: bytes, stderr: bytes) -> JobResult:
    """Interpret the versioned CLI response without trusting arbitrary paths."""
    detail = stderr.decode("utf-8", errors="replace").strip()[-_MAX_STDERR:]
    try:
        if len(stdout) > _MAX_STDOUT:
            raise ValueError("GeoPilot output exceeded the response limit")
        payload = json.loads(stdout.decode("utf-8"), parse_constant=_reject_constant)
        if not isinstance(payload, dict) or payload.get("task") != job.task_id:
            raise ValueError("GeoPilot response does not match the requested task")
        workspace = job.workspace.resolve()
        if job.action == "history":
            rows = payload.get("revisions")
            if not isinstance(rows, list) or exit_code:
                raise ValueError("GeoPilot did not return a successful history response")
            for row in rows:
                if not isinstance(row, dict) or not isinstance(row.get("revision"), str) or row.get("status") not in _STATUS:
                    raise ValueError("Invalid entry in GeoPilot revision history")
                _result_path(row, workspace, verify_present=False)
            return JobResult(True, None, payload, None, exit_code)

        status = payload.get("status")
        if (payload.get("revision"), payload.get("parent_revision")) != (job.revision_id, job.parent_revision_id):
            raise ValueError("GeoPilot response does not match the requested revision and parent")
        if status not in _STATUS or (exit_code == 0) != (status == "succeeded"):
            raise ValueError("GeoPilot status does not match the process exit code")
        manifest = _result_path(payload, workspace, verify_present=(status == "succeeded"))
        if status == "succeeded":
            if payload.get("validation_passed") is not True:
                raise ValueError("GeoPilot did not report successful spatial validation")
            if job.activate and payload.get("active_revision") != job.revision_id:
                raise ValueError("GeoPilot did not confirm the requested active revision")
            return JobResult(True, manifest, payload, None, exit_code)
        message = payload.get("error") or detail or f"GeoPilot revision {status}"
        return JobResult(False, manifest if manifest.is_file() else None, payload, str(message), exit_code)
    except (OSError, ValueError, TypeError, RecursionError) as exc:
        return JobResult(False, None, None, detail or str(exc), exit_code)


if QProcess is not None:
    _active_jobs = set()

    class RevisionJobRunner(QObject):
        """One asynchronous CLI job. Cancellation is intentionally unsupported."""

        status_changed = pyqtSignal(str)
        finished = pyqtSignal(object)
        can_cancel = False

        def __init__(self, parent=None):
            super().__init__(parent)
            self._process = None
            self._job = None
            self._stdout = bytearray()
            self._stderr = bytearray()
            self._overflow = False

        @property
        def busy(self):
            return self._process is not None

        def start(self, job: RevisionJob) -> None:
            if self.busy:
                raise ValueError("Another GeoPilot job is already running")
            app = QCoreApplication.instance()
            if app is None:
                raise ValueError("QGIS application is not running")
            program, args = build_command(job)
            key = (job.workspace.resolve(), job.task_id)
            if key in _active_jobs:
                raise ValueError("This local task already has a job running")
            # The job can complete after its dock closes. Do not kill only the
            # parent process: QGIS/GDAL child tools may still be writing files.
            process = QProcess(app)
            env = QProcessEnvironment.systemEnvironment()
            for name in ("PYTHONHOME", "PYTHONPATH", "PYTHONSTARTUP", "QGIS_CUSTOM_CONFIG_PATH"):
                env.remove(name)
            process.setProcessEnvironment(env)
            process.setProgram(program)
            process.setArguments(args)
            process.setWorkingDirectory(str(Path(program).parent))
            process.setProcessChannelMode(QProcess.SeparateChannels)
            self._process, self._job = process, job
            self._stdout.clear()
            self._stderr.clear()
            self._overflow = False
            _active_jobs.add(key)

            def release(*_):
                _active_jobs.discard(key)
                process.deleteLater()

            process.readyReadStandardOutput.connect(self._read_stdout)
            process.readyReadStandardError.connect(self._read_stderr)
            process.started.connect(self._running)
            process.finished.connect(release)
            process.finished.connect(self._finished)
            process.errorOccurred.connect(
                lambda error: release() if error == QProcess.FailedToStart else None
            )
            process.errorOccurred.connect(self._process_error)
            self.status_changed.emit("starting")
            process.start()
            process.closeWriteChannel()

        def _running(self):
            self.status_changed.emit("running")

        def _read_stdout(self):
            data = bytes(self._process.readAllStandardOutput()) if self._process is not None else b""
            if len(self._stdout) + len(data) > _MAX_STDOUT:
                self._overflow = True
            elif not self._overflow:
                self._stdout.extend(data)

        def _read_stderr(self):
            if self._process is not None:
                self._stderr.extend(bytes(self._process.readAllStandardError()))
                del self._stderr[:-_MAX_STDERR]

        def _process_error(self, error):
            if self._process is not None and error == QProcess.FailedToStart:
                self._complete(JobResult(False, None, None, self._process.errorString(), None))

        def _finished(self, exit_code, exit_status):
            self._read_stdout()
            self._read_stderr()
            if exit_status != QProcess.NormalExit:
                result = JobResult(False, None, None, "The GeoPilot process exited unexpectedly", exit_code)
            elif self._overflow:
                result = JobResult(False, None, None, "GeoPilot output exceeded the response limit", exit_code)
            else:
                result = decode_result(self._job, exit_code, bytes(self._stdout), bytes(self._stderr))
            self._complete(result)

        def _complete(self, result):
            self._process, self._job = None, None
            self.status_changed.emit("succeeded" if result.ok else "failed")
            self.finished.emit(result)
else:
    class RevisionJobRunner:
        can_cancel = False

        def __init__(self, parent=None):
            raise RuntimeError("The GeoPilot process bridge requires the QGIS Qt runtime")
