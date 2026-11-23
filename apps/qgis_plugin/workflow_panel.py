"""Native controls for local, versioned suitability runs."""

from collections import Counter
import json
from pathlib import Path
import re
import sys

from qgis.PyQt.QtCore import Qt, pyqtSignal
from qgis.PyQt.QtWidgets import (
    QCheckBox, QComboBox, QDoubleSpinBox, QFileDialog, QFormLayout, QGroupBox, QHBoxLayout,
    QLabel, QLineEdit, QPushButton, QScrollArea, QVBoxLayout, QWidget,
)
from qgis.core import QgsApplication, QgsProject

from .manifest import ArtifactError, inspect_run
from .run_bridge import RevisionJob, RevisionJobRunner


def _label(text=""):
    label = QLabel(text)
    label.setTextFormat(Qt.PlainText)
    label.setWordWrap(True)
    return label


def _combo(*pairs):
    combo = QComboBox()
    for label, value in pairs:
        combo.addItem(label, value)
    return combo


def _spin(value, minimum=0.01, decimals=2):
    spin = QDoubleSpinBox()
    spin.setDecimals(decimals)
    spin.setRange(minimum, 100_000)
    spin.setValue(value)
    return spin


def _windows_qgis_root():
    """Infer the installed local QGIS root, not its editable profile."""
    if sys.platform == "win32":
        prefix = Path(QgsApplication.prefixPath())
        for path in (prefix, *prefix.parents):
            if (path / "apps/qgis-ltr/bin/qgis_process.exe").is_file():
                return path
    return None


def _python_path(qgis_root):
    if qgis_root is not None:
        options = sorted((qgis_root / "apps").glob("Python3*/python.exe"))
        if len(options) == 1:
            return options[0]
    executable = Path(sys.executable)
    return executable if executable.name.lower().startswith("python") and executable.is_file() else None


def _field(parent, name, *, folder=False, initial=None):
    wrapper = QWidget(parent)
    layout = QHBoxLayout(wrapper)
    layout.setContentsMargins(0, 0, 0, 0)
    text = QLineEdit(str(initial) if initial else "")
    pick = QPushButton("Browse…")
    layout.addWidget(text)
    layout.addWidget(pick)

    def browse():
        current = text.text()
        if folder:
            picked = QFileDialog.getExistingDirectory(parent, name, current)
        else:
            file_filter = "JSON (*.json)" if name.endswith("JSON") else "Python executables (*.exe);;All files (*)"
            picked, _ = QFileDialog.getOpenFileName(parent, name, current, file_filter)
        if picked:
            text.setText(picked)
            text.editingFinished.emit()

    pick.clicked.connect(browse)
    return wrapper, text


def _local_path(text, label, *, optional=False, kind="file"):
    if optional and not text.strip():
        return None
    path = Path(text.strip())
    if not path.is_absolute() or path.drive.startswith("\\\\"):
        raise ValueError(f"Select a local {label}.")
    resolved = path.resolve()
    if kind == "file" and not resolved.is_file():
        raise ValueError(f"Select an existing {label}.")
    if kind == "directory" and not resolved.is_dir():
        raise ValueError(f"Select an existing {label}.")
    return resolved


def _river_bindings(path):
    with path.open("rb") as stream:
        raw = stream.read(512 * 1024 + 1)
    if len(raw) > 512 * 1024:
        raise ValueError("The context exceeds the 512 KiB form preview limit")
    data = json.loads(raw.decode("utf-8-sig"))
    rows = data.get("datasets") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        raise ValueError("The context has no dataset list")
    counts = Counter(
        row.get("id") for row in rows
        if isinstance(row, dict) and isinstance(row.get("id"), str)
    )
    return [
        (row["id"], row["geometry"]) for row in rows
        if isinstance(row, dict) and isinstance(row.get("id"), str)
        and re.fullmatch(r"[A-Za-z0-9_-]{1,100}", row["id"])
        and counts[row["id"]] == 1 and row.get("role") in ("river", "rivers")
        and row.get("geometry") in ("line", "polygon")
    ]


class WorkflowPanel(QWidget):
    preview_requested = pyqtSignal(object, bool)

    def __init__(self, parent=None, *, runner=None):
        super().__init__(parent)
        self.runner = runner if runner is not None else RevisionJobRunner(self)
        self.pending = None
        self.rows = {}

        outer = QVBoxLayout(self)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        outer.addWidget(scroll)
        self.form = QWidget()
        layout = QVBoxLayout(self.form)
        scroll.setWidget(self.form)
        layout.addWidget(_label("Run local, structured suitability jobs. Choose trusted files and a separate output workspace."))

        job_group = QGroupBox("Task and inputs")
        job_form = QFormLayout(job_group)
        self.mode = _combo(("Start baseline", "init"), ("Revise an existing run", "apply"))
        self.task_field = QLineEdit("suitability")
        self.revision_field = QLineEdit("V1")
        job_form.addRow("Action", self.mode)
        job_form.addRow("Task ID", self.task_field)
        job_form.addRow("New revision ID", self.revision_field)
        for row, name, attr, folder in (
            ("Workspace", "Choose output workspace", "workspace_field", True),
            ("Context", "Select context JSON", "context_field", False),
            ("Baseline intent", "Select structured intent JSON", "intent_field", False),
        ):
            wrapper, field = _field(job_group, name, folder=folder)
            setattr(self, attr, field)
            job_form.addRow(row, wrapper)
        self.bind_project_button = QPushButton("Bind from current QGIS project…")
        self.bind_project_button.clicked.connect(self._bind_project)
        job_form.addRow(self.bind_project_button)
        layout.addWidget(job_group)

        self.revise_panel = QGroupBox("Changes from parent")
        edit_form = QFormLayout(self.revise_panel)
        self.parent = _combo(("Refresh history or run a baseline", None))
        self.river_action = _combo(("Keep parent setting", None), ("Set river exclusion", "set"), ("Remove river exclusion", "remove"))
        self.river_dataset = _combo(("Choose an explicit river dataset", None))
        self.river_distance = _spin(100)
        self.coverage = QCheckBox("I verified coverage through the study area and the full buffer margin")
        self.river_note = _label()
        self.edit_roads = QCheckBox("Set a new distance to primary roads")
        self.road_distance = _spin(800)
        self.sort_area = _combo(("Keep parent order", None), ("Default order", "default"), ("Largest area first", "descending"))
        for text, widget in (
            ("Parent revision", self.parent), ("River", self.river_action), ("River dataset", self.river_dataset),
            ("River distance (m)", self.river_distance), ("", self.river_note), ("", self.coverage),
            ("", self.edit_roads), ("Road distance (m)", self.road_distance), ("Area summary order", self.sort_area),
        ):
            edit_form.addRow(text, widget)
        layout.addWidget(self.revise_panel)

        runtime_group = QGroupBox("Local runtime and quality")
        runtime_form = QFormLayout(runtime_group)
        qgis_root = _windows_qgis_root()
        source = Path(__file__).resolve().parents[2] / "src"
        initial_source = source if (source / "geopilot/__main__.py").is_file() else None
        for row, name, attr, folder, initial in (
            ("Python", "Select a trusted local Python executable", "python_field", False, _python_path(qgis_root)),
            ("GeoPilot src", "Select the trusted GeoPilot checkout src folder", "runtime_field", True, initial_source),
            ("QGIS root", "Select the local QGIS installation", "qgis_field", True, qgis_root),
        ):
            wrapper, field = _field(runtime_group, name, folder=folder, initial=initial)
            setattr(self, attr, field)
            runtime_form.addRow(row, wrapper)
        self.runtime_field.setPlaceholderText("Optional if GeoPilot is installed in the selected Python")
        self.qgis_field.setPlaceholderText("Optional if GIS tools and GDAL bindings are installed on PATH")
        self.tolerance = _spin(0.01, minimum=0, decimals=5)
        self.tolerance_source = QLineEdit()
        self.tolerance_source.setPlaceholderText("Explain the precision or method behind this area tolerance")
        self.activate = QCheckBox("Mark the validated result active in this workspace")
        runtime_form.addRow("Area tolerance (m²)", self.tolerance)
        runtime_form.addRow("Tolerance reason", self.tolerance_source)
        runtime_form.addRow(self.activate)
        layout.addWidget(runtime_group)

        self.run_button = QPushButton("Run suitability job")
        layout.addWidget(self.run_button)
        history_group = QGroupBox("Revision history and results")
        history_form = QFormLayout(history_group)
        self.history_button = QPushButton("Refresh task history")
        self.result_history = _combo(("No recorded revisions", None))
        self.active_label = _label("Active revision: unknown")
        self.result_label = _label()
        self.preview_a, self.preview_b = QPushButton("View as baseline A"), QPushButton("View as comparison B")
        history_form.addRow(self.history_button)
        history_form.addRow(self.active_label)
        history_form.addRow("Recorded revision", self.result_history)
        history_form.addRow(self.result_label)
        history_form.addRow(self.preview_a, self.preview_b)
        layout.addWidget(history_group)
        layout.addStretch()
        self.status_label = _label("Ready. No job has been submitted.")
        outer.addWidget(self.status_label)

        self.workspace_field.textChanged.connect(self._reset_history)
        self.task_field.textChanged.connect(self._reset_history)
        self.mode.currentIndexChanged.connect(self._field_state)
        self.mode.currentIndexChanged.connect(self._scope_changed)
        self.context_field.textChanged.connect(self._clear_rivers)
        self.context_field.editingFinished.connect(self._refresh_rivers)
        self.river_action.currentIndexChanged.connect(self._river_action_changed)
        self.river_dataset.currentIndexChanged.connect(self._scope_changed)
        self.river_distance.valueChanged.connect(self._scope_changed)
        self.parent.currentIndexChanged.connect(self._scope_changed)
        self.edit_roads.toggled.connect(self._field_state)
        self.run_button.clicked.connect(self._submit_run)
        self.history_button.clicked.connect(lambda: self._submit("history"))
        self.result_history.currentIndexChanged.connect(self._refresh_result)
        self.preview_a.clicked.connect(lambda: self._preview(False))
        self.preview_b.clicked.connect(lambda: self._preview(True))
        self.runner.status_changed.connect(self._runner_status)
        self.runner.finished.connect(self._completed)
        self._field_state()
        self._refresh_result()

    def _bind_project(self):
        from .intake_dialog import IntakeDialog

        try:
            dialog = IntakeDialog(QgsProject.instance(), self)
        except (OSError, ValueError) as exc:
            self.status_label.setText(f"Project binding unavailable: {exc}")
            return
        try:
            if dialog.exec() and dialog.result_path is not None:
                self.context_field.setText(str(dialog.result_path))
                self._refresh_rivers()
                self.status_label.setText(f"Context prepared from the QGIS project: {dialog.result_path.name}")
        finally:
            dialog.deleteLater()

    def _field_state(self, *_):
        revise = self.mode.currentData() == "apply"
        set_river = revise and self.river_action.currentData() == "set"
        self.revise_panel.setVisible(revise)
        self.intent_field.setEnabled(not revise)
        for widget in (self.river_dataset, self.river_distance, self.coverage):
            widget.setEnabled(set_river)
        self.road_distance.setEnabled(revise and self.edit_roads.isChecked())

    def _scope_changed(self, *_):
        self.coverage.setChecked(False)
        geometry = self.river_dataset.currentData(Qt.UserRole + 1)
        notes = {
            "line": "Distance is measured from the mapped centreline.",
            "polygon": "The exclusion includes the mapped water surface and the outward buffer.",
        }
        self.river_note.setText(notes.get(geometry, ""))

    def _clear_rivers(self, *_):
        self.river_dataset.clear()
        self.river_dataset.addItem("Choose an explicit river dataset", None)
        self._scope_changed()

    def _refresh_rivers(self):
        previous = self.river_dataset.currentData()
        self._clear_rivers()
        if not self.context_field.text().strip():
            return
        try:
            path = _local_path(self.context_field.text(), "context JSON")
            for identifier, geometry in _river_bindings(path):
                self.river_dataset.addItem(f"{identifier} ({geometry})", identifier)
                self.river_dataset.setItemData(self.river_dataset.count() - 1, geometry, Qt.UserRole + 1)
            self.river_dataset.setCurrentIndex(max(0, self.river_dataset.findData(previous)))
        except (OSError, ValueError, RecursionError) as exc:
            self.river_note.setText(f"Cannot preview river bindings: {exc}")

    def _river_action_changed(self, *_):
        if self.river_action.currentData() == "set":
            self._refresh_rivers()
        self._scope_changed()
        self._field_state()

    def _reset_history(self, *_):
        self.rows.clear()
        self.active_label.setText("Active revision: unknown")
        self._fill_history()

    def _fill_history(self, *, preferred=None):
        old_parent = preferred or self.parent.currentData()
        old_result = preferred or self.result_history.currentData()
        for combo in (self.parent, self.result_history):
            combo.clear()
            combo.addItem("Choose a recorded revision", None)
        for revision, row in self.rows.items():
            if row.get("status") == "succeeded" and row.get("validation_passed") is True:
                self.parent.addItem(revision, revision)
            self.result_history.addItem(f"{revision} · {row.get('status', 'unknown')}", revision)
        self.parent.setCurrentIndex(max(0, self.parent.findData(old_parent)))
        self.result_history.setCurrentIndex(max(0, self.result_history.findData(old_result)))
        self._refresh_result()

    def _new_job(self, action):
        params = dict(
            action=action,
            python_executable=_local_path(self.python_field.text(), "Python executable"),
            runtime_source=_local_path(self.runtime_field.text(), "GeoPilot src folder", optional=True, kind="directory"),
            workspace=_local_path(self.workspace_field.text(), "output workspace", kind="workspace"),
            task_id=self.task_field.text().strip(),
        )
        if not params["task_id"]:
            raise ValueError("Enter a task ID.")
        if action == "history":
            return RevisionJob(**params)
        params.update(
            qgis_root=_local_path(self.qgis_field.text(), "QGIS installation", optional=True, kind="directory"),
            revision_id=self.revision_field.text().strip(), tolerance_m2=self.tolerance.value(),
            tolerance_source=self.tolerance_source.text().strip(), activate=self.activate.isChecked(),
        )
        if not params["revision_id"] or not params["tolerance_source"]:
            raise ValueError("Enter a new revision ID and explain the area tolerance.")
        if params["revision_id"] in self.rows:
            raise ValueError("Choose a new revision ID for this task.")
        if action == "init":
            params["context"] = _local_path(self.context_field.text(), "context JSON")
            params["intent"] = _local_path(self.intent_field.text(), "structured intent JSON")
        else:
            parent = params["parent_revision_id"] = self.parent.currentData()
            if not parent:
                raise ValueError("Choose a validated parent from the task history.")
            river = self.river_action.currentData()
            if river == "set":
                dataset = self.river_dataset.currentData()
                if not dataset:
                    raise ValueError("Choose a river layer from the selected context.")
                if not self.coverage.isChecked():
                    raise ValueError("Confirm river coverage for the selected layer and distance.")
                params.update(
                    context=_local_path(self.context_field.text(), "river context JSON"), river_dataset=dataset,
                    river_distance_m=self.river_distance.value(), confirm_river_coverage=True,
                )
            elif river == "remove":
                params["remove_river"] = True
            if self.edit_roads.isChecked():
                params["roads_within_m"] = self.road_distance.value()
            sort = self.sort_area.currentData()
            if sort is not None:
                params["sort_area"] = sort
            if river is None and not self.edit_roads.isChecked() and sort is None:
                raise ValueError("Select at least one river, road distance or area sort change.")
        return RevisionJob(**params)

    def _submit_run(self):
        self._submit(self.mode.currentData())

    def _submit(self, action):
        if self.pending is not None or self.runner.busy:
            return
        try:
            job = self._new_job(action)
            self.pending = job
            self.form.setEnabled(False)
            self.status_label.setText("Starting local GeoPilot job…")
            self.runner.start(job)
        except (OSError, RuntimeError, ValueError) as exc:
            self.pending = None
            self.form.setEnabled(True)
            self.status_label.setText(f"Could not start: {exc}")

    def _runner_status(self, status):
        if self.pending is not None and status in ("starting", "running"):
            text = "Reading local revision history…" if self.pending.action == "history" else (
                f"Running {self.pending.revision_id} in local QGIS Processing…"
            )
            self.status_label.setText(text)

    def _completed(self, result):
        job, self.pending = self.pending, None
        self.form.setEnabled(True)
        if job is None:
            return
        payload = result.payload if isinstance(result.payload, dict) else {}
        if job.action == "history":
            if result.ok and isinstance(payload.get("revisions"), list):
                self.rows = {}
                for row in payload["revisions"]:
                    self._remember(row)
                self._set_active(payload)
                self._fill_history()
                self.status_label.setText(f"Loaded {len(self.rows)} revision record(s).")
            else:
                self.status_label.setText(f"History unavailable: {result.error or 'invalid result'}")
            return
        if result.manifest is not None:
            payload = {**payload, "manifest": str(result.manifest)}
        self._remember(payload)
        self._set_active(payload)
        if not result.ok or payload.get("status") != "succeeded" or payload.get("validation_passed") is not True:
            self._fill_history()
            self.status_label.setText(f"Run did not pass: {result.error or payload.get('error') or 'no verified result'}")
            return
        revision = payload.get("revision", job.revision_id)
        self._fill_history(preferred=revision)
        self.mode.setCurrentIndex(self.mode.findData("apply"))
        self.river_action.setCurrentIndex(0)
        self.sort_area.setCurrentIndex(0)
        self.edit_roads.setChecked(False)
        self.coverage.setChecked(False)
        next_id = self._next_revision(revision)
        self.revision_field.setText(next_id)
        self.status_label.setText(f"{revision} validated. {self._statistics(payload)}")

    def _remember(self, row):
        if isinstance(row, dict) and isinstance(row.get("revision"), str) and row["revision"]:
            self.rows[row["revision"]] = row

    def _set_active(self, payload):
        if "active_revision" in payload:
            self.active_label.setText(f"Active revision: {payload['active_revision'] or 'none'}")

    def _next_revision(self, revision):
        match = re.fullmatch(r"V([1-9][0-9]{0,7})", revision)
        if match is None:
            return ""
        number = int(match[1]) + 1
        while f"V{number}" in self.rows:
            number += 1
        return f"V{number}"

    @staticmethod
    def _statistics(row):
        items = []
        area = row.get("candidate_area_m2")
        if type(area) in (float, int) and area >= 0:
            items.append(f"{area:,.2f} m²")
        counts = row.get("node_counts")
        if isinstance(counts, dict):
            items.append(f"{counts.get('reused', 0)} reused")
        return " · ".join(items)

    def _manifest(self, row):
        try:
            run_id = row.get("run_id")
            if (
                row.get("status") != "succeeded" or row.get("validation_passed") is not True
                or not isinstance(run_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", run_id)
                or not isinstance(row.get("manifest"), str)
            ):
                return None
            workspace = _local_path(self.workspace_field.text(), "output workspace", kind="workspace")
            expected = workspace / "rt" / "runs" / run_id / "run.json"
            path = Path(row["manifest"])
            if path == expected and path.is_file() and path.resolve() == path:
                return path
        except (OSError, ValueError):
            pass
        return None

    def _refresh_result(self, *_):
        row = self.rows.get(self.result_history.currentData(), {})
        permitted = self._manifest(row) is not None
        self.preview_a.setEnabled(permitted)
        self.preview_b.setEnabled(permitted)
        items = []
        if row:
            items.append(f"Parent: {row.get('parent_revision') or 'none'}")
            if row.get("error"):
                items.append(str(row["error"])[:500])
            else:
                items.append(self._statistics(row))
        self.result_label.setText("\n".join(item for item in items if item))

    def _preview(self, comparison):
        row = self.rows.get(self.result_history.currentData(), {})
        path = self._manifest(row)
        if path is None:
            return
        try:
            preview = inspect_run(path)
            if not preview.can_load or preview.run_id != row["run_id"]:
                raise ArtifactError("The recorded manifest does not provide a verified candidate")
            self.preview_requested.emit(path, comparison)
        except (OSError, ValueError, RecursionError) as exc:
            self.status_label.setText(f"Could not preview: {exc}")


