"""GeoPilot local workflow control and read-only A/B map comparison."""

from pathlib import Path

from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtWidgets import (
    QDockWidget, QFileDialog, QLabel, QMessageBox, QPushButton, QTabWidget, QVBoxLayout, QWidget,
)
from qgis.core import (
    QgsApplication, QgsFillSymbol, QgsProject, QgsProviderRegistry, QgsSingleSymbolRenderer,
    QgsTask, QgsVectorLayer, QgsWkbTypes,
)

from .manifest import ArtifactError, compare_runs, inspect_run, verify_candidate
from .workflow_panel import WorkflowPanel


def _check_candidates(task, selected):
    return tuple(verify_candidate(preview, task.isCanceled) for _, preview in selected)


def _label():
    label = QLabel()
    label.setTextFormat(Qt.PlainText)
    label.setWordWrap(True)
    return label


def _run_text(preview, role):
    if preview is None:
        return f"{role}: no run selected."
    lines = [
        f"{role}: {preview.run_id}",
        f"Run status: {preview.run_status}",
        f"Spatial validation: {preview.quality_status}",
    ]
    if preview.area_m2 is not None:
        lines.append(f"Candidate footprint: {preview.area_m2:,.2f} m²")
    if preview.candidate is not None:
        count = f"{preview.feature_count:,}" if preview.feature_count is not None else "unavailable"
        lines.extend((f"Candidate features: {count}", f"Map artifact: {preview.candidate.path.name}"))
    if preview.detail:
        lines.append(preview.detail)
    return "\n".join(lines)


def _delta(area, count):
    text = f"B − A: {area:+,.2f} m²".replace("-", "−")
    if count is not None:
        noun = "feature" if abs(count) == 1 else "features"
        return text + f", {count:+,} {noun}".replace("-", "−")
    return text + ", feature delta unavailable"


class GeoPilotDock(QDockWidget):
    def __init__(self, parent=None, *, runner=None):
        super().__init__("GeoPilot", parent)
        self.setObjectName("GeoPilotRunInspector")
        self.setAttribute(Qt.WA_DeleteOnClose, False)
        self.project = QgsProject.instance()
        self.preview = None
        self.other = None
        self.task = None
        self.project_epoch = 0
        self.disposed = False

        body = QWidget(self)
        main_layout = QVBoxLayout(body)
        self.project_label = _label()
        main_layout.addWidget(self.project_label)
        self.tabs = QTabWidget()
        main_layout.addWidget(self.tabs)
        self.workflow_panel = WorkflowPanel(runner=runner)
        self.tabs.addTab(self.workflow_panel, "Workflow")
        self.comparison_panel = QWidget()
        self.tabs.addTab(self.comparison_panel, "Map comparison")
        layout = QVBoxLayout(self.comparison_panel)
        self.run_label, self.other_label = _label(), _label()
        self.comparison_label, self.message_label = _label(), _label()
        self.open_button = QPushButton("Open baseline A…")
        self.open_other_button = QPushButton("Open comparison B…")
        self.load_button = QPushButton("Load validated A…")
        self.load_both_button = QPushButton("Load validated A and B…")
        for widget in (
            self.open_button, self.run_label, self.open_other_button,
            self.other_label, self.comparison_label, self.load_button, self.load_both_button, self.message_label,
        ):
            layout.addWidget(widget)
        layout.addStretch()
        self.setWidget(body)

        self.workflow_panel.preview_requested.connect(self._show_workflow_preview)
        self.open_button.clicked.connect(self._pick_manifest)
        self.open_other_button.clicked.connect(lambda: self._pick_manifest(comparison=True))
        self.load_button.clicked.connect(self._request_load)
        self.load_both_button.clicked.connect(lambda: self._request_load(both=True))
        self.project.fileNameChanged.connect(self._project_changed)
        self.project.cleared.connect(self._project_changed)
        self.project.titleChanged.connect(self._refresh_project)
        self.project.layersAdded.connect(self._refresh_project)
        self.project.layersRemoved.connect(self._refresh_project)
        self._refresh_project()
        self._refresh_run()

    def _refresh_project(self, *_):
        title = self.project.title() or Path(self.project.fileName()).name or "Untitled"
        self.project_label.setText(f"QGIS project: {title}\nMap layers: {self.project.count()}")

    def _project_changed(self, *_):
        self.project_epoch += 1
        self._refresh_project()

    def _refresh_run(self):
        idle = not self.disposed and self.task is None
        self.load_button.setEnabled(idle and bool(self.preview and self.preview.can_load))
        self.open_button.setEnabled(idle)
        self.open_other_button.setEnabled(idle)
        self.run_label.setText(_run_text(self.preview, "A"))
        self.other_label.setText(_run_text(self.other, "B"))
        self.load_both_button.setEnabled(False)
        self.comparison_label.clear()
        if self.preview is not None and self.other is not None:
            try:
                differences = compare_runs(self.preview, self.other)
            except ArtifactError as error:
                self.comparison_label.setText(str(error))
            else:
                self.comparison_label.setText(_delta(differences.area_delta_m2, differences.feature_delta))
                self.load_both_button.setEnabled(idle)

    def _show_workflow_preview(self, path, comparison):
        if not self.disposed:
            if self.task is not None:
                self.workflow_panel.status_label.setText("Wait for the current map verification, then select the preview again.")
                return
            self.open_manifest(path, comparison=comparison)
            self.tabs.setCurrentWidget(self.comparison_panel)

    def _pick_manifest(self, *, comparison=False):
        role = "B" if comparison else "A"
        name, _ = QFileDialog.getOpenFileName(
            self, f"Open GeoPilot run {role}", "", "JSON manifests (*.json)",
        )
        if name:
            self.open_manifest(Path(name), comparison=comparison)

    def open_manifest(self, path: Path, *, comparison=False):
        if self.task is not None or self.disposed:
            return
        try:
            preview = inspect_run(path)
            self.message_label.clear()
        except (ArtifactError, OSError, ValueError, RecursionError) as error:
            preview = None
            self.message_label.setText(f"Could not open run: {error}")
        if comparison:
            self.other = preview
        else:
            self.preview = preview
        self._refresh_run()

    def _request_load(self, *, both=False):
        if self.disposed or self.task is not None or self.preview is None or not self.preview.can_load:
            return
        selected = (("A", self.preview),)
        if both:
            if self.other is None:
                return
            try:
                compare_runs(self.preview, self.other)
            except ArtifactError as error:
                self.message_label.setText(str(error))
                return
            selected += (("B", self.other),)

        epoch = self.project_epoch
        names = " and ".join(f"{role} ({preview.run_id})" for role, preview in selected)
        answer = QMessageBox.question(
            self, "Load GeoPilot candidates?",
            f"Verify and add {names} as read-only layers to this QGIS project?",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        )
        if answer != QMessageBox.Yes or epoch != self.project_epoch or self.disposed:
            return

        def finished(exception, result=None):
            if self.disposed:
                return
            self.task = None
            self._refresh_run()
            if exception is not None:
                self.message_label.setText(f"Not loaded: {exception}")
            elif not result or epoch != self.project_epoch:
                self.message_label.setText("Not loaded: the project changed or verification was cancelled.")
            else:
                self._add_candidates(result, selected)

        self.message_label.setText("Verifying candidate files…")
        self.task = QgsTask.fromFunction("Verify GeoPilot map artifacts", _check_candidates,
                                         on_finished=finished, selected=selected)
        QgsApplication.taskManager().addTask(self.task)
        self._refresh_run()

    def _add_candidates(self, results, selected):
        layers = []
        for result, (role, preview) in zip(results, selected, strict=True):
            if not result.still_matches():
                self.message_label.setText(f"Not loaded: candidate {role} changed after verification.")
                return
            source = QgsProviderRegistry.instance().encodeUri("ogr", {"path": str(result.path)})
            options = QgsVectorLayer.LayerOptions(self.project.transformContext(), False)
            options.forceReadOnly = True
            options.loadAllStoredStyles = False
            layer = QgsVectorLayer(source, f"GeoPilot {role} ({preview.run_id})", "ogr", options)
            if (
                not layer.isValid() or layer.geometryType() != QgsWkbTypes.PolygonGeometry
                or layer.crs().authid() != result.working_crs
            ):
                self.message_label.setText(f"Not loaded: candidate {role} is not a polygon GeoPackage in the run CRS.")
                return
            if preview.feature_count is not None and layer.featureCount() != preview.feature_count:
                self.message_label.setText(f"Not loaded: candidate {role} does not match its reported feature count.")
                return
            layer.setReadOnly(True)
            fill, outline = ("28,111,162,48", "28,111,162,255") if role == "A" else (
                "221,109,24,48", "221,109,24,255",
            )
            symbol = QgsFillSymbol.createSimple({"color": fill, "outline_color": outline})
            layer.setRenderer(QgsSingleSymbolRenderer(symbol))
            layers.append(layer)
        if not all(result.still_matches() for result in results):
            self.message_label.setText("Not loaded: a verified candidate changed.")
            return
        self.project.addMapLayers(layers)
        self.message_label.setText(f"Added {len(layers)} read-only candidate layer(s). The project was not saved.")

    def dispose(self):
        if self.disposed:
            return
        self.disposed = True
        if self.task is not None:
            self.task.cancel()
        for signal, slot in (
            (self.project.fileNameChanged, self._project_changed), (self.project.cleared, self._project_changed),
            (self.project.titleChanged, self._refresh_project), (self.project.layersAdded, self._refresh_project),
            (self.project.layersRemoved, self._refresh_project),
        ):
            signal.disconnect(slot)

