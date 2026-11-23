"""Native dialog for explicit, reviewable role binding from the open project."""

from pathlib import Path

from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QFileDialog, QFormLayout, QHBoxLayout, QLabel,
    QPlainTextEdit, QPushButton, QVBoxLayout, QWidget,
)
from qgis.core import QgsApplication, QgsTask

from .project_intake import ROLE_GEOMETRIES, inspect_project, preview_binding, write_context


_ROLE_LABELS = {
    "study_area": "Study area",
    "roads": "Roads",
    "dem": "DEM",
    "built_up": "Existing development",
    "rivers": "River (optional)",
}


def _review(task, inventory, selected, dem_metres):
    return preview_binding(inventory, selected, dem_metres=dem_metres, cancelled=task.isCanceled)


def _description(row):
    parts = [row.label, row.provider, row.geometry or "unknown geometry", row.crs or "unknown CRS"]
    if row.band_count is not None:
        parts.extend((f"{row.band_count} band(s)", f"NoData {row.nodata}"))
    if row.fields:
        parts.append("fields: " + ", ".join(row.fields))
    return " | ".join(parts)


class IntakeDialog(QDialog):
    """Choose exact roles, inspect raw metadata asynchronously, then save."""

    def __init__(self, project, parent=None):
        super().__init__(parent)
        self.setWindowTitle("GeoPilot · Bind saved QGIS project layers")
        self.resize(680, 590)
        self.project = project
        self.inventory = inspect_project(project)
        self.preview = None
        self.task = None
        self.result_path = None
        self._closed = False

        layout = QVBoxLayout(self)
        explainer = QLabel(
            "Select exact analytical roles. The preview checks the stored files, not layer names. "
            "Save the context in a folder containing all selected sources. No project is saved or changed."
        )
        explainer.setTextFormat(Qt.PlainText)
        explainer.setWordWrap(True)
        layout.addWidget(explainer)

        self.form = QWidget()
        form = QFormLayout(self.form)
        self.roles = {}
        for role, geometries in ROLE_GEOMETRIES.items():
            combo = self.roles[role] = QComboBox()
            combo.addItem("No river binding" if role == "rivers" else "Choose a layer", None)
            for row in self.inventory.layers:
                if row.problem is None and row.geometry in geometries and (
                    role != "roads" or bool(row.fields)
                ):
                    # Include the filename because QGIS allows duplicate display names.
                    combo.addItem(f"{row.label} ({row.path.name}) · {row.crs}", row.layer_id)
            combo.currentIndexChanged.connect(self._invalidate)
            form.addRow(_ROLE_LABELS[role], combo)
        self.dem_metres = QCheckBox("I confirm the selected DEM stores elevations in metres")
        self.dem_metres.toggled.connect(self._invalidate)
        form.addRow(self.dem_metres)
        layout.addWidget(self.form)

        self.details = QPlainTextEdit()
        self.details.setReadOnly(True)
        layout.addWidget(self.details)
        self.status = QLabel()
        self.status.setTextFormat(Qt.PlainText)
        self.status.setWordWrap(True)
        layout.addWidget(self.status)

        self.confirm = QCheckBox("I reviewed and confirm these role-to-file bindings")
        self.confirm.toggled.connect(self._update_buttons)
        layout.addWidget(self.confirm)
        buttons = QHBoxLayout()
        self.review_button = QPushButton("Review selected layers")
        self.save_button = QPushButton("Save context JSON…")
        cancel = QPushButton("Cancel")
        for button in (self.review_button, self.save_button, cancel):
            buttons.addWidget(button)
        layout.addLayout(buttons)
        self.review_button.clicked.connect(self._request_review)
        self.save_button.clicked.connect(self._save)
        cancel.clicked.connect(self.reject)
        self.finished.connect(self._stop)
        self._invalidate()

    def _inventory_text(self):
        lines = [f"Working CRS: {self.inventory.working_crs}", "Available project layers:"]
        for row in self.inventory.layers:
            details = _description(row)
            if row.problem:
                details += f"\n  Unavailable: {row.problem}"
            lines.append(f"• {details}")
        return "\n".join(lines)

    def _invalidate(self, *_):
        self.preview = None
        self.confirm.setChecked(False)
        self.details.setPlainText(self._inventory_text())
        self.status.setText("Choose each required role, then review the binding.")
        self._update_buttons()

    def _update_buttons(self, *_):
        idle = self.task is None and not self._closed
        self.form.setEnabled(idle)
        self.review_button.setEnabled(idle)
        self.confirm.setEnabled(idle and self.preview is not None)
        self.save_button.setEnabled(idle and self.preview is not None and self.confirm.isChecked())

    def _request_review(self):
        if self.task is not None or self._closed:
            return
        selected = {role: combo.currentData() for role, combo in self.roles.items() if combo.currentData()}
        try:
            current = inspect_project(self.project)
        except (OSError, ValueError) as exc:
            self.status.setText(str(exc))
            return
        if current != self.inventory:
            self._invalidate()
            self.status.setText("The project changed. Close and reopen the binding dialog before reviewing.")
            return
        self.preview = None
        self.confirm.setChecked(False)

        def complete(exception, result=None):
            if self._closed:
                return
            self.task = None
            if exception is not None:
                self.status.setText(str(exception))
            elif result is not None:
                self.preview = result
                lines = [f"Working CRS: {result.working_crs}", "Reviewed role-to-source bindings:"]
                for item in result.bindings:
                    row = item.evidence
                    lines.append(f"{_ROLE_LABELS[item.role]} → {_description(row)}\n  {row.path}")
                    if item.vertical_unit:
                        lines.append(f"  Elevations in metres; source NoData {item.nodata}")
                self.details.setPlainText("\n".join(lines))
                self.status.setText("Review the listed files and confirm before saving a standalone context.")
            self._update_buttons()

        self.task = QgsTask.fromFunction(
            "Review GeoPilot project bindings", _review, on_finished=complete,
            inventory=self.inventory, selected=selected, dem_metres=self.dem_metres.isChecked(),
        )
        self.status.setText("Checking selected stored files…")
        self._update_buttons()
        QgsApplication.taskManager().addTask(self.task)

    def _save(self):
        if self.preview is None or not self.confirm.isChecked() or self.task is not None or self._closed:
            return
        default = self.preview.project_path.with_name("geopilot-context.json")
        filename, _ = QFileDialog.getSaveFileName(
            self, "Save a new GeoPilot context", str(default), "JSON (*.json)",
            options=QFileDialog.DontConfirmOverwrite,
        )
        if not filename:
            return
        try:
            self.result_path = write_context(self.project, self.preview, Path(filename), confirmed=True)
        except (OSError, ValueError) as exc:
            self.status.setText(str(exc))
            return
        self.accept()

    def _stop(self, *_):
        self._closed = True
        if self.task is not None:
            self.task.cancel()

