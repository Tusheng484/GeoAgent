from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import subprocess
import sys
import unittest

from apps.qgis_plugin.run_bridge import RevisionJob, build_command, decode_result


class QgisRunBridgeTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.workspace = self.root / "workspace; literal"
        data = self.root / "inputs"
        data.mkdir()
        context, intent = data / "context.json", data / "intent.json"
        context.touch()
        intent.touch()
        self.job = RevisionJob(
            action="init", python_executable=Path(sys.executable), workspace=self.workspace, task_id="exact-task",
            revision_id="V1", context=context, intent=intent, tolerance_m2=0.01, tolerance_source="test",
            runtime_source=Path(__file__).resolve().parents[1] / "src",
        )
        self.run_id = "1" * 32
        self.manifest = self.workspace / "rt" / "runs" / self.run_id / "run.json"
        self.manifest.parent.mkdir(parents=True)
        self.manifest.write_text("{}", encoding="utf-8")
        self.payload = {
            "task": "exact-task", "revision": "V1", "parent_revision": None, "status": "succeeded",
            "run_id": self.run_id, "manifest": str(self.manifest), "validation_passed": True,
        }

    def test_build_launches_exact_program_and_keeps_hostile_values_as_single_arguments(self):
        job = replace(self.job, task_id="--activate", tolerance_source="local QA; echo unintended")
        program, args = build_command(job)
        self.assertEqual(Path(program), Path(sys.executable).resolve())
        self.assertEqual(args[:3], ["-I", "-X", "utf8"])
        self.assertIn("--task=--activate", args)
        self.assertNotIn("--activate", args)
        self.assertIn("--tolerance-source=local QA; echo unintended", args)
        # Verify the checkout bootstrap passes actual arguments to argparse.
        process = subprocess.run([program, *args], capture_output=True, encoding="utf-8", check=False)
        self.assertEqual(process.returncode, 1)
        self.assertIn("Invalid JSON object", process.stderr)

    def test_rejects_bad_path_and_unconfirmed_or_empty_patch(self):
        apply = replace(self.job, action="apply", revision_id="V2", parent_revision_id="V1", intent=None,
                        river_dataset="river-lines")
        for job in (
            replace(self.job, python_executable=Path("python")),
            replace(self.job, workspace=self.job.context.parent),
            replace(self.job, tolerance_m2=float("nan")),
            replace(self.job, context=self.job.context.with_suffix(".bat")),
            apply,
            replace(apply, context=None, river_dataset=None),
            replace(apply, confirm_river_coverage=True, river_distance_m=0),
        ):
            with self.subTest(job=job), self.assertRaises(ValueError):
                build_command(job)

    def decode(self, payload, exit_code=0):
        return decode_result(self.job, exit_code, json.dumps(payload).encode(), b"")

    def test_result_verifies_identity_status_active_workspace_and_failure(self):
        success = self.decode(self.payload)
        self.assertTrue(success.ok)
        self.assertEqual(success.manifest, self.manifest)
        for bad in (
            {"run_id": "../unrelated"},
            {"manifest": str(self.job.context)},
            {"task": "different"},
            {"parent_revision": "V0"},
            {"validation_passed": False},
        ):
            with self.subTest(bad=bad):
                result = self.decode(self.payload | bad)
                self.assertFalse(result.ok)
                self.assertIsNone(result.manifest)
        cli_failure = self.decode(self.payload | {"status": "failed", "error": "QA failed"}, exit_code=1)
        self.assertFalse(cli_failure.ok)
        self.assertEqual(cli_failure.error, "QA failed")
        self.assertEqual(cli_failure.manifest, self.manifest)
        unparseable = decode_result(self.job, 1, b"not JSON", b"No validated parent revision")
        self.assertFalse(unparseable.ok)
        self.assertIn("No validated parent", unparseable.error)
