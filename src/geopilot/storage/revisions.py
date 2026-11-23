"""Append-only workflow history and explicit active-revision selection."""

from collections.abc import Mapping
from contextlib import closing
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
from typing import Literal


RevisionStatus = Literal["succeeded", "failed", "cancelled"]
_PAYLOAD_FIELDS = ("workflow", "input_snapshot", "input_fingerprints", "run_manifest", "impact", "quality_report")
_SCHEMA_VERSION = 1
_SCHEMA = """
CREATE TABLE IF NOT EXISTS revisions (
    ordinal INTEGER PRIMARY KEY,
    task_id TEXT NOT NULL,
    revision_id TEXT NOT NULL,
    parent_revision_id TEXT,
    run_id TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('succeeded', 'failed', 'cancelled')),
    error TEXT,
    created_at TEXT NOT NULL,
    payload TEXT NOT NULL,
    UNIQUE (task_id, revision_id),
    UNIQUE (task_id, run_id),
    FOREIGN KEY (task_id, parent_revision_id) REFERENCES revisions (task_id, revision_id)
);
CREATE TABLE IF NOT EXISTS active_revisions (
    task_id TEXT PRIMARY KEY,
    revision_id TEXT NOT NULL,
    FOREIGN KEY (task_id, revision_id) REFERENCES revisions (task_id, revision_id)
);
"""


@dataclass(frozen=True, kw_only=True)
class WorkflowRevision:
    task_id: str
    revision_id: str
    parent_revision_id: str | None
    workflow: Mapping[str, object]
    input_snapshot: Mapping[str, object]
    input_fingerprints: Mapping[str, str]
    run_id: str
    status: RevisionStatus
    run_manifest: Mapping[str, object]
    impact: Mapping[str, object] = field(default_factory=dict)
    quality_report: Mapping[str, object] = field(default_factory=dict)
    error: str | None = None
    created_at: str | None = None


class RevisionStore:
    """Store immutable run snapshots in SQLite; output paths are run-owned.

    The caller owns staging, validation and artifact publication. Only activate
    a successful revision after its results pass the required checks.
    """

    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as connection:
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if version not in (0, _SCHEMA_VERSION):
                raise ValueError(f"Unsupported revision store schema version: {version}")
            if version == 0:
                connection.executescript(f"BEGIN IMMEDIATE; {_SCHEMA} PRAGMA user_version = {_SCHEMA_VERSION}; COMMIT;")

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    @staticmethod
    def _read(row: sqlite3.Row) -> WorkflowRevision:
        return WorkflowRevision(
            task_id=row["task_id"], revision_id=row["revision_id"], parent_revision_id=row["parent_revision_id"],
            run_id=row["run_id"], status=row["status"], error=row["error"], created_at=row["created_at"],
            **json.loads(row["payload"]),
        )

    @staticmethod
    def _find(connection: sqlite3.Connection, task_id: str, revision_id: str) -> sqlite3.Row | None:
        return connection.execute(
            "SELECT * FROM revisions WHERE task_id = ? AND revision_id = ?", (task_id, revision_id),
        ).fetchone()

    @staticmethod
    def _set_active(connection: sqlite3.Connection, task_id: str, revision_id: str) -> None:
        connection.execute(
            """INSERT INTO active_revisions (task_id, revision_id) VALUES (?, ?)
               ON CONFLICT (task_id) DO UPDATE SET revision_id = excluded.revision_id""",
            (task_id, revision_id),
        )

    def record(self, revision: WorkflowRevision, *, activate: bool = False) -> WorkflowRevision:
        """Append a run; duplicate IDs, non-existent parents and overwrites are rejected."""
        for value in (revision.task_id, revision.revision_id, revision.run_id):
            if not isinstance(value, str) or not value.strip():
                raise ValueError("Task, revision and run IDs are required")
        if revision.status not in ("succeeded", "failed", "cancelled"):
            raise ValueError(f"Unrecognized revision status: {revision.status}")
        if activate and revision.status != "succeeded":
            raise ValueError("Only successful revisions can become active")
        if revision.parent_revision_id == revision.revision_id:
            raise ValueError("A revision cannot be its own parent")
        payload = json.dumps(
            {name: dict(getattr(revision, name)) for name in _PAYLOAD_FIELDS},
            ensure_ascii=False, sort_keys=True, allow_nan=False,
        )
        created_at = datetime.now(timezone.utc).isoformat()
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            if revision.parent_revision_id is not None and self._find(
                connection, revision.task_id, revision.parent_revision_id,
            ) is None:
                raise ValueError(f"Parent revision {revision.parent_revision_id!r} not found in task {revision.task_id!r}")
            try:
                connection.execute(
                    """INSERT INTO revisions
                       (task_id, revision_id, parent_revision_id, run_id, status, error, created_at, payload)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (revision.task_id, revision.revision_id, revision.parent_revision_id,
                     revision.run_id, revision.status, revision.error, created_at, payload),
                )
            except sqlite3.IntegrityError as error:
                raise ValueError("Revision or run ID already exists in this task") from error
            if activate:
                self._set_active(connection, revision.task_id, revision.revision_id)
        return replace(revision, created_at=created_at, **json.loads(payload))

    def get(self, task_id: str, revision_id: str) -> WorkflowRevision | None:
        with closing(self._connect()) as connection:
            row = self._find(connection, task_id, revision_id)
            return self._read(row) if row is not None else None

    def list(self, task_id: str) -> tuple[WorkflowRevision, ...]:
        with closing(self._connect()) as connection:
            return tuple(self._read(row) for row in connection.execute(
                "SELECT * FROM revisions WHERE task_id = ? ORDER BY ordinal", (task_id,),
            ))

    def active(self, task_id: str) -> WorkflowRevision | None:
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT r.* FROM active_revisions a JOIN revisions r USING (task_id, revision_id) WHERE a.task_id = ?",
                (task_id,),
            ).fetchone()
            return self._read(row) if row is not None else None

    def set_active(self, task_id: str, revision_id: str) -> None:
        """Switch or roll back the pointer without changing recorded revisions."""
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            row = self._find(connection, task_id, revision_id)
            if row is None:
                raise KeyError(revision_id)
            if row["status"] != "succeeded":
                raise ValueError("Only successful revisions can become active")
            self._set_active(connection, task_id, revision_id)

    def lineage(self, task_id: str, revision_id: str) -> tuple[WorkflowRevision, ...]:
        """Read the ancestor chain in root-to-leaf order."""
        revisions = []
        with closing(self._connect()) as connection:
            cursor = revision_id
            while cursor is not None:
                row = self._find(connection, task_id, cursor)
                if row is None:
                    raise KeyError(cursor)
                revisions.append(self._read(row))
                cursor = row["parent_revision_id"]
        return tuple(reversed(revisions))
