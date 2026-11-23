"""Opt-in real QGIS Qt → QProcess → GeoPilot CLI revision smoke test."""

from dataclasses import replace
import os
from pathlib import Path
from tempfile import TemporaryDirectory, mkdtemp
import unittest

from apps.qgis_plugin import run_bridge


@unittest.skipUnless(
    run_bridge.QProcess is not None and all(
        os.environ.get(name) for name in (
            "GEOPILOT_BRIDGE_QGIS_ROOT", "GEOPILOT_BRIDGE_PYTHON", "GEOPILOT_BRIDGE_CONTEXT",
        )
    ),
    "requires QGIS Qt and explicit bridge interpreter, QGIS root and synthetic context",
)
class RealQgisRunBridgeTests(unittest.TestCase):
    def test_real_cli_v1_v2_v3_are_nonblocking_and_inspectable(self):
        from qgis.PyQt.QtCore import QCoreApplication, QEventLoop, QTimer

        self.application = QCoreApplication.instance() or QCoreApplication([])
        retained = os.environ.get("GEOPILOT_BRIDGE_EVIDENCE_ROOT")
        if retained:
            workspace = Path(mkdtemp(prefix="bridge-", dir=retained)).resolve()
        else:
            temporary = TemporaryDirectory(prefix="bridge-")
            self.addCleanup(temporary.cleanup)
            workspace = Path(temporary.name).resolve()
        context = Path(os.environ["GEOPILOT_BRIDGE_CONTEXT"]).resolve()
        root = Path(os.environ["GEOPILOT_BRIDGE_QGIS_ROOT"]).resolve()
        interpreter = Path(os.environ["GEOPILOT_BRIDGE_PYTHON"]).resolve()
        runner = run_bridge.RevisionJobRunner(self.application)
        self.assertFalse(runner.can_cancel)
        stages = []
        runner.status_changed.connect(stages.append)

        def execute(job):
            loop, results, beats = QEventLoop(), [], []
            guard = QTimer(loop)
            guard.setSingleShot(True)
            guard.timeout.connect(loop.quit)
            beat = QTimer(loop)
            beat.timeout.connect(lambda: beats.append(True))

            def complete(result):
                results.append(result)
                loop.quit()

            runner.finished.connect(complete)
            runner.start(job)
            self.assertTrue(runner.busy)
            with self.assertRaisesRegex(ValueError, "already running"):
                runner.start(job)
            guard.start(180_000)
            beat.start(10)
            loop.exec_()
            guard.stop()
            beat.stop()
            runner.finished.disconnect(complete)
            self.assertEqual(len(results), 1, "QProcess did not return a completion signal")
            self.assertTrue(beats, "The Qt event loop did not observe a heartbeat during the child process")
            self.assertFalse(runner.busy)
            return results[0]

        initial = run_bridge.RevisionJob(
            action="init", python_executable=interpreter, runtime_source=Path(__file__).resolve().parents[2] / "src",
            workspace=workspace, task_id="bridge", revision_id="V1", context=context,
            intent=context.with_name("intent.json"), qgis_root=root, tolerance_m2=0.01,
            tolerance_source="Synthetic projected fixture", activate=True,
        )
        v1 = execute(initial)
        v2 = execute(replace(
            initial, action="apply", revision_id="V2", parent_revision_id="V1", intent=None,
            river_dataset="river_centerline", confirm_river_coverage=True,
        ))
        v3 = execute(replace(
            initial, action="apply", revision_id="V3", parent_revision_id="V2", context=None, intent=None,
            roads_within_m=800, sort_area="descending",
        ))
        history = execute(replace(initial, action="history"))
        self.assertTrue(history.ok, history.error)
        self.assertIsNone(history.manifest)
        self.assertEqual(history.payload["active_revision"], "V3")
        self.assertEqual([row["revision"] for row in history.payload["revisions"]], ["V1", "V2", "V3"])
        for result, area, reused in ((v1, 670_000, 0), (v2, 470_000, 7), (v3, 570_000, 4)):
            self.assertTrue(result.ok, result.error)
            self.assertTrue(result.manifest.is_file())
            self.assertAlmostEqual(result.payload["candidate_area_m2"], area, places=2)
            self.assertEqual(result.payload["node_counts"].get("reused", 0), reused)
        self.assertEqual(stages, ["starting", "running", "succeeded"] * 4)
        print(f"QProcess V1/V2/V3 and history passed; retained workspace {workspace}")
