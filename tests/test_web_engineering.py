from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from geopilot.web import LocalAgent


class EngineeringConversationTest(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.agent = LocalAgent(self.root / "jobs", qgis_root=self.root)
        self.addCleanup(self.agent.close)
        self.sid = self.agent.create({"standalone": True})["session_id"]

    def send(self, text="", options=None):
        return self.agent.message({"session_id": self.sid, "text": text, "options": options or {}})

    def test_routes_without_project_and_asks_for_spectral_inputs(self):
        self.assertEqual(self.send("你能做什么")["state"], "guide")
        self.assertEqual(self.send("做道路缓冲")["action"], "project")
        response = self.send("比较两期影像的 NDVI 变化")
        self.assertEqual(response["task"], "ndvi_change")
        self.assertEqual({field["key"] for field in response["fields"]},
                         {"path_a", "path_b", "red_a", "nir_a", "red_b", "nir_b", "threshold", "mask_confirmed"})

    def test_unsupported_remote_method_does_not_fall_through_to_ndvi(self):
        response = self.send("用 NDVI 自动提取城市扩张")
        self.assertEqual(response["state"], "guide")
        self.assertNotIn("proposal_id", response)

    def test_single_scene_ndvi_has_no_second_scene_or_change_threshold(self):
        response = self.send("为一景影像计算 NDVI")
        self.assertEqual(response["task"], "ndvi")
        self.assertEqual({field["key"] for field in response["fields"]},
                         {"path_a", "red_a", "nir_a", "mask_confirmed"})

    def test_buffer_clarifies_distance_keeps_layer_and_requires_confirmation(self):
        road = self.root / "roads.geojson"
        road.write_text("{}", encoding="utf-8")
        session = self.agent.session(self.sid)
        session.project = self.root / "project.qgz"
        session.inventory = {"working_crs": "EPSG:32650", "layers": [
            {"id": "roads", "label": "道路", "geometry": "line", "path": str(road), "crs": "EPSG:32650"}
        ]}
        self.assertEqual(self.send("做道路缓冲")["state"], "clarify")
        self.assertEqual(self.send(options={"task_fields": {"input": "roads"}})["state"], "clarify")
        response = self.send("0.5 公里")
        self.assertEqual(response["state"], "preview")
        self.assertEqual(dict(self.agent.session(self.sid).proposal["workflow"].nodes[-1].parameters),
                         {"distance_m": 500.0})
        self.assertEqual(response["plan"]["details"]["输入图层"], "道路")
        with self.assertRaises(ValueError):
            self.agent.execute({"session_id": self.sid, "proposal_id": response["proposal_id"], "confirmation": False})
        self.assertEqual(self.send("取消")["state"], "guide")
        with self.assertRaises(ValueError):
            self.agent.execute({"session_id": self.sid, "proposal_id": response["proposal_id"], "confirmation": True})

    def test_buffer_can_resolve_an_exact_named_layer_and_apply_a_followup(self):
        road = self.root / "roads.geojson"
        road.write_text("{}", encoding="utf-8")
        session = self.agent.session(self.sid)
        session.project = self.root / "project.qgz"
        session.inventory = {"working_crs": "EPSG:32650", "layers": [
            {"id": "roads", "label": "工程道路", "geometry": "line", "path": str(road), "crs": "EPSG:32650"}
        ]}
        response = self.send("给「工程道路」做 100 米缓冲")
        self.assertEqual(response["state"], "preview")
        adjusted = self.send("改成 0.8 公里")
        self.assertEqual(adjusted["plan"]["details"]["缓冲距离"], "800 米")

    def test_remote_preview_records_physical_grid_and_rejects_misalignment(self):
        for name in ("a.tif", "b.tif"):
            (self.root / name).write_bytes(b"local")
        self.send("做双期 NDVI 分析，阈值 0.25")
        options = {"task_fields": {"path_a": str(self.root / "a.tif"), "path_b": str(self.root / "b.tif"),
                                   "red_a": 1, "nir_a": 2, "red_b": 2, "nir_b": 1, "mask_confirmed": True}}
        bands = [{"band": 1, "scale": 0.01, "offset": -0.1, "noDataValue": 0}, {"band": 2}]
        scene = {"bands": bands, "size": [10, 10], "geoTransform": [0, 10, 0, 0, 0, -10]}
        with patch("geopilot.tools.processing.ProcessingBackend.__init__", return_value=None), patch(
            "geopilot.tools.processing.ProcessingBackend.inspect_working_crs"
        ), patch("geopilot.tools.processing.ProcessingBackend._crs", return_value={"id": {"authority": "EPSG", "code": 32650}}), patch(
            "geopilot.tools.processing.ProcessingBackend._spectral_info",
            side_effect=[scene, {**scene, "size": [11, 10]}, scene, scene],
        ):
            invalid = self.send(options=options)
            self.assertEqual(invalid["state"], "clarify")
            self.assertIn("网格", invalid["message"])
            response = self.send(options=options)
        self.assertEqual(response["state"], "preview")
        self.assertIn("0.25", response["plan"]["details"]["变化阈值"])
        self.assertIn("10 × 10", response["plan"]["details"]["像元网格"])
        self.assertIn("比例 0.01", response["plan"]["details"]["A 期红光"])
