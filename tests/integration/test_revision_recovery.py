"""Opt-in Windows restart checks using isolated, synthetic QGIS revisions."""

import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from examples.suitability.generate import generate
from geopilot.execution.cache import sha256_file
from geopilot.tools.processing import ProcessingBackend


_REPO = Path(__file__).resolve().parents[2]
_QGIS_ENV = "GEOPILOT_M2_QGIS_ROOT"
_TASK = "recovery"
_INTERRUPTED = "interrupted isolated qgis_process before sending river-buffer input"
_LOST_RESPONSE_EXIT = 79

_KILL_PROCESSING_CHILD = """
import json
from pathlib import Path
import subprocess
import sys
from geopilot.cli import main

original_run = subprocess.run

def interrupt_river_buffer(command, **kwargs):
    if (Path(command[0]).name.lower() == "qgis_process.exe"
            and command[-2:] == ["native:buffer", "-"]
            and Path(json.loads(kwargs["input"])["inputs"]["OUTPUT"]).name == "river_buffer.gpkg"):
        # The exact offscreen native child belongs to this invocation. Keep
        # stdin open without sending the job, so it cannot finish before kill.
        with subprocess.Popen(
            command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            encoding=kwargs["encoding"], errors=kwargs["errors"], cwd=kwargs["cwd"], env=kwargs["env"],
        ) as child:
            if child.poll() is not None:
                raise AssertionError("native child exited before the injected interruption")
            child.kill()
            stdout, stderr = child.communicate(timeout=20)
        if not child.returncode:
            raise AssertionError("native child exited successfully despite the injected interruption")
        print("interrupted isolated qgis_process before sending river-buffer input", file=sys.stderr, flush=True)
        return subprocess.CompletedProcess(command, child.returncode, stdout, stderr)
    return original_run(command, **kwargs)

subprocess.run = interrupt_river_buffer
raise SystemExit(main())
"""

_LOSE_COMMITTED_RESPONSE = """
import os
from geopilot.cli import main
from geopilot import revision_cli

def exit_before_print(payload):
    # The real CLI invokes this only after execute_revision recorded V2
    # and a fresh read established the new active pointer.
    if (payload["revision"], payload["status"], payload["active_revision"]) != ("V2", "succeeded", "V2"):
        raise AssertionError("expected a successful, activated V2 before disconnecting")
    os._exit(79)

revision_cli._print = exit_before_print
raise SystemExit(main())
"""


@unittest.skipUnless(os.name == "nt" and os.environ.get(_QGIS_ENV),
                     f"set {_QGIS_ENV} to a local Windows QGIS LTR installation")
class QgisRevisionRecoveryTests(unittest.TestCase):
    def setUp(self):
        fixture = TemporaryDirectory(prefix="gpr-")
        self.addCleanup(fixture.cleanup)
        root = Path(fixture.name).resolve()
        self.qgis_root = Path(os.environ[_QGIS_ENV]).resolve()
        self.workspace = root / "work"
        self.runs = self.workspace / "rt" / "runs"
        self.env = {
            **os.environ,
            "PYTHONPATH": str(_REPO / "src"),
            "PYTHONIOENCODING": "utf-8",
            "PYTHONDONTWRITEBYTECODE": "1",
            "QGIS_CUSTOM_CONFIG_PATH": str(root / "qgis-profile"),
        }
        self.context = generate(root / "data", ProcessingBackend(self.qgis_root))
        start = self._cli(
            "init", "--revision", "V1", "--context", str(self.context),
            "--intent", str(self.context.with_name("intent.json")), *self._run_options(),
        )
        self.baseline = self._successful(start)
        self.assertEqual(self.baseline["active_revision"], "V1")
        self._check_outputs(self.baseline, 670_000)

    def _run_options(self):
        return (
            "--activate", "--qgis-root", str(self.qgis_root), "--timeout-seconds", "60",
            "--tolerance-m2", "0.01", "--tolerance-source", "Synthetic projected grid in metres",
        )

    def _cli(self, action, *args, injection=None):
        entrypoint = ("-m", "geopilot") if injection is None else ("-c", injection)
        return subprocess.run(
            [sys.executable, *entrypoint, "revision", action, "--workspace", str(self.workspace),
             "--task", _TASK, *args],
            cwd=_REPO, env=self.env, capture_output=True, encoding="utf-8", timeout=300, check=False,
        )

    def _apply(self, revision, *, injection=None):
        return self._cli(
            "apply", "--revision", revision, "--parent", "V1", "--context", str(self.context),
            "--river-dataset", "river_centerline", "--confirm-river-coverage", *self._run_options(),
            injection=injection,
        )

    def _successful(self, result):
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        return json.loads(result.stdout)

    def _history(self, active, expected_revisions):
        history = self._successful(self._cli("history"))
        self.assertEqual(history["task"], _TASK)
        self.assertEqual(history["active_revision"], active)
        self.assertEqual([(item["revision"], item["status"]) for item in history["revisions"]], expected_revisions)
        return {item["revision"]: item for item in history["revisions"]}

    def _run_ids(self):
        return {path.name for path in self.runs.iterdir() if path.is_dir()}

    def _check_outputs(self, revision, expected_area):
        self.assertTrue(revision["validation_passed"])
        self.assertAlmostEqual(revision["candidate_area_m2"], expected_area, places=2)
        self.assertEqual(set(revision["outputs"]), {"validate_candidates", "area_summary"})
        for item in revision["outputs"].values():
            path = Path(item["path"])
            self.assertEqual(path.parent, self.runs / revision["run_id"])
            self.assertEqual(sha256_file(path), item["sha256"])

    def test_killed_native_processing_child_does_not_replace_active_revision(self):
        interrupted = self._apply("V2", injection=_KILL_PROCESSING_CHILD)
        self.assertEqual(interrupted.returncode, 1, interrupted.stderr + interrupted.stdout)
        self.assertIn(_INTERRUPTED, interrupted.stderr)
        failed = json.loads(interrupted.stdout)
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["active_revision"], "V1")
        self.assertEqual(failed["parent_revision"], "V1")
        self.assertEqual(failed["outputs"], {})
        self.assertIsNone(failed["validation_passed"])
        self.assertIn("river_buffer: qgis_process exited with", failed["error"])
        manifest = json.loads(Path(failed["manifest"]).read_text(encoding="utf-8"))
        nodes = {item["node_id"]: item for item in manifest["nodes"]}
        self.assertEqual(nodes["river_buffer"]["status"], "failed")
        self.assertIsNone(nodes["river_buffer"]["artifact"])
        self.assertEqual(nodes["exclude_rivers"]["status"], "skipped")
        self.assertEqual(nodes["validate_candidates"]["status"], "skipped")

        history = self._history("V1", [("V1", "succeeded"), ("V2", "failed")])
        self.assertEqual(history["V1"]["outputs"], self.baseline["outputs"])
        self.assertEqual(history["V2"]["run_id"], failed["run_id"])
        self.assertEqual(history["V2"]["outputs"], {})
        self._check_outputs(history["V1"], 670_000)

        retry = self._successful(self._apply("V2-retry"))
        self.assertEqual(retry["active_revision"], "V2-retry")
        self.assertEqual(retry["parent_revision"], "V1")
        self.assertNotEqual(retry["run_id"], failed["run_id"])
        self._check_outputs(retry, 470_000)
        history = self._history("V2-retry", [("V1", "succeeded"), ("V2", "failed"), ("V2-retry", "succeeded")])
        self.assertEqual(self._run_ids(), {item["run_id"] for item in history.values()})
        self._check_outputs(history["V1"], 670_000)

    def test_lost_post_commit_response_is_recoverable_from_fresh_history(self):
        lost = self._apply("V2", injection=_LOSE_COMMITTED_RESPONSE)
        self.assertEqual(lost.returncode, _LOST_RESPONSE_EXIT, lost.stderr + lost.stdout)
        self.assertEqual(lost.stdout, "")

        history = self._history("V2", [("V1", "succeeded"), ("V2", "succeeded")])
        self.assertEqual(history["V2"]["parent_revision"], "V1")
        self.assertEqual(history["V1"]["outputs"], self.baseline["outputs"])
        self._check_outputs(history["V1"], 670_000)
        self._check_outputs(history["V2"], 470_000)
        committed_runs = {item["run_id"] for item in history.values()}
        self.assertEqual(self._run_ids(), committed_runs)

        duplicate = self._apply("V2")
        self.assertEqual(duplicate.returncode, 1, duplicate.stderr + duplicate.stdout)
        self.assertIn("Revision 'V2' already exists", duplicate.stderr)
        self.assertEqual(self._history("V2", [("V1", "succeeded"), ("V2", "succeeded")]), history)
        self.assertEqual(self._run_ids(), committed_runs)
        self._check_outputs(history["V2"], 470_000)
