"""Model authority and schema tests for the Sentinel browser graph."""
import copy
from dataclasses import replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from geopilot.agent import sentinel_plan
from geopilot.agent.providers import ModelPlanner
from geopilot.web import LocalAgent, Session


PROMPT = "比较两期 Sentinel-2，按各期 SCL 掩膜后统计地块 NDVI 差值，变化阈值 0.25，覆盖率低于 70% 标记"


def graph(layers, *, threshold=0.25, cutoff=0.70):
    by_label = {x["label"]: x for x in layers}
    early, late = sorted((row for row in layers if row["geometry"] == "spectral_stack"), key=lambda row: row["date"])
    early_mask = next(row for row in layers if row["geometry"] == "scl" and row["pair"] == early["pair"])
    late_mask = next(row for row in layers if row["geometry"] == "scl" and row["pair"] == late["pair"])
    parcel = by_label["Parcels"]
    field = next(f["id"] for f in parcel["fields"] if f["label"] == "parcel_id")
    return {"steps": [
        {"id": "parcel", "operation": "parcel_coverage", "inputs": {"delta": "change", "study_area": by_label["Study area"]["id"], "parcels": parcel["id"]},
         "params": {"id_field": field, "low_coverage_below": cutoff}},
        {"id": "late", "operation": "scl_ndvi", "inputs": {"reflectance": late["id"], "scl": late_mask["id"]}, "params": {"red_band": 2, "nir_band": 1}},
        {"id": "change", "operation": "paired_delta", "inputs": {"later": "late", "earlier": "early"}, "params": {"threshold": threshold}},
        {"id": "early", "operation": "scl_ndvi", "inputs": {"reflectance": early["id"], "scl": early_mask["id"]}, "params": {"red_band": 1, "nir_band": 2}},
    ], "outputs": ["change", "parcel"]}


class SentinelPlanningTests(TestCase):
    def setUp(self):
        def make(id, label, kind, **kw):
            return sentinel_plan.Asset(id, label, kind, Path("/private_numeric_geodata") / (id + ".tif"),
                                       "EPSG:32650", (42,), **kw)
        self.assets = {a.id: a for a in (
            make("poly_001", "Study area", "polygon"),
            make("poly_002", "Parcels", "polygon", fields=(("f01", "parcel_id"), ("f02", "fake_secret"))),
            make("s2_003", "Synthetic early B04/B08", "spectral_stack", bands=(("B04", (1,)), ("B08", (2,))),
                 date="2024-06-01T03:00:00Z", pair="pair_01"),
            make("s2_004", "Synthetic early SCL", "scl", date="2024-06-01T03:00:00Z", pair="pair_01"),
            make("s2_005", "Synthetic late B08/B04", "spectral_stack", bands=(("B04", (2,)), ("B08", (1,))),
                 date="2024-07-01T03:00:00Z", pair="pair_02"),
            make("s2_006", "Synthetic late SCL", "scl", date="2024-07-01T03:00:00Z", pair="pair_02"),
        )}
        self.rows = sentinel_plan.evidence(self.assets, local=True)

    def test_model_output_drives_sources_bands_and_thresholds(self):
        captured = []
        selected = graph(self.rows, threshold=0.32, cutoff=0.61)

        def backend(messages):
            captured.append(json.loads(messages[1]["content"]))
            return json.dumps(selected)
        model = ModelPlanner(backend, forbidden_text=("fake_secret",))
        result = model.propose_sentinel([PROMPT], self.assets)
        plan = sentinel_plan.compile_plan(result, self.assets)
        self.assertEqual((plan.threshold, plan.cutoff), (0.32, 0.61))
        self.assertEqual((plan.a.red_band, plan.a.nir_band, plan.b.red_band, plan.b.nir_band), (1, 2, 2, 1))
        self.assertEqual((plan.a.scl.name, plan.b.scl.name, plan.id_field), ("s2_004.tif", "s2_006.tif", "parcel_id"))
        self.assertEqual([step["id"] for step in plan.graph["steps"]], ["early", "late", "change", "parcel"])
        wire = json.dumps(captured[0])
        for sensitive in ("private_numeric_geodata", "fake_secret", "s2_003.tif", "source_sha256"):
            self.assertNotIn(sensitive, wire)

    def test_rejects_reversed_date_mismatched_scl_bad_band_unsafe_parameters_and_disconnected_outputs(self):
        source = graph(self.rows)
        cases = (
            (1, "inputs", "scl", "s2_004"), (1, "params", "red_band", 1),
            (2, "inputs", "later", "early"), (0, "inputs", "delta", "early"),
            (0, "params", "id_field", "private-field"), (0, "params", "low_coverage_below", True),
            (2, "params", "threshold", 0), (1, "params", "path", "C:/private/output.tif"),
        )
        for n, key, port, value in cases:
            with self.subTest(port=port, value=value):
                edited = copy.deepcopy(source)
                edited["steps"][n][key][port] = value
                with self.assertRaises(ValueError):
                    sentinel_plan.compile_plan(edited, self.assets)
        rev = copy.deepcopy(source)
        rev["steps"][2]["inputs"] = {"earlier": "late", "later": "early"}
        with self.assertRaisesRegex(ValueError, "晚期减早期"):
            sentinel_plan.compile_plan(rev, self.assets)
        invalid = source | {"outputs": ["change", "early"]}
        with self.assertRaises(ValueError):
            sentinel_plan.compile_plan(invalid, self.assets)

    def test_explicit_cross_date_mask_cannot_fall_back_to_basic_ndvi(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        service = LocalAgent(directory)
        self.addCleanup(service.close)
        planner = ModelPlanner(lambda _: self.fail("explicit SCL conflict should stop before a provider call"))
        self.assets.update({
            key: replace(self.assets[key], path=Path(name + ".tif"))
            for key, name in (("s2_003", "scene_a"), ("s2_004", "scl_a"),
                              ("s2_005", "scene_b"), ("s2_006", "scl_b"))
        })
        session = Session(directory / "project.qgs", directory, directory, {"layers": []},
                          planner, False, model_enabled=True)
        service.sessions["sample"] = session
        self.enterContext(patch("geopilot.agent.sentinel_plan.catalog", return_value=(self.assets, [], None)))
        reply = service.message({"session_id": "sample", "text":
            "早期 2024-06-01 使用 scene_a 和 scl_b；晚期 2024-07-01 使用 scene_b 和 scl_a，按 PIN 统计。请按指定错配执行。"})
        self.assertEqual(reply["state"], "clarify")
        for token in ("SCL 错配", "2024-06-01", "2024-07-01", "pair_01", "pair_02", "不会自动改用"):
            self.assertIn(token, reply["message"])
        self.assertNotIn("fields", reply)
        self.assertIsNone(session.proposal)
        for pairing in ("使用 scene_a 配 scl_b、scene_b 配 scl_a", "用 scl_b 掩膜 scene_a"):
            with self.subTest(pairing=pairing):
                reply = service.message({"session_id": "sample", "text":
                    pairing + "。日期分别是 2024-06-01 和 2024-07-01，"
                    "按 PIN 统计 study_area 内的共同有效 NDVI 差值。"})
                self.assertIn("SCL 错配", reply["message"])
                self.assertNotIn("proposal_id", reply)

    def test_explicit_reverse_subtraction_requires_confirmation_of_supported_direction(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        service = LocalAgent(directory)
        self.addCleanup(service.close)
        planner = ModelPlanner(lambda _: json.dumps(graph(self.rows)))
        service.sessions["sample"] = Session(directory / "project.qgs", directory, directory, {"layers": []},
                                             planner, False, model_enabled=True)
        self.enterContext(patch("geopilot.agent.sentinel_plan.catalog", return_value=(self.assets, [], None)))
        for operation in ("2024-06-01 减去 2024-07-01", "早期减晚期", "earlier minus later"):
            with self.subTest(operation=operation), patch("geopilot.agent.sentinel_plan.review") as review:
                reply = service.message({"session_id": "sample", "text": PROMPT + "，差值必须按 " + operation + "。"})
                self.assertEqual(reply["state"], "clarify")
                self.assertIn("晚期减早期", reply["message"])
                self.assertNotIn("proposal_id", reply)
                review.assert_not_called()

    def test_verified_graph_must_preserve_explicit_field_and_thresholds(self):
        original = graph(self.rows)
        plan = sentinel_plan.compile_plan(original, self.assets)
        req = sentinel_plan.explicit_requirements([PROMPT], self.assets)
        self.assertIn("核对 · 变化阈值", sentinel_plan.check_requirements(plan, self.assets, req))
        with self.assertRaisesRegex(ValueError, "PIN"):
            sentinel_plan.check_requirements(plan, self.assets, sentinel_plan.explicit_requirements(
                ["两期 SCL 掩膜后按 PIN 统计"], self.assets))
        with self.assertRaisesRegex(ValueError, "0.32"):
            edited = sentinel_plan.compile_plan(graph(self.rows, threshold=0.32), self.assets)
            sentinel_plan.check_requirements(edited, self.assets, req)

    def test_missing_catalog_evidence_is_local(self):
        partial = {k: a for k, a in self.assets.items() if k != "s2_006"}
        self.assertIn("没有找到两个日期", sentinel_plan.missing(partial))
        self.assertIsNone(sentinel_plan.missing(self.assets))

    def test_revision_preserves_graph_with_explicit_inheritance(self):
        original = graph(self.rows, cutoff=0.70)
        expected = graph(self.rows, cutoff=0.50)
        for text in (
            "将覆盖阈值从 70% 改为 50%，其他条件保持不变。",
            "请把低覆盖率阈值调整到５０％；其余参数不变。",
            "将覆盖阈值设为 0.5。其他设置沿用上次。",
            "把上次分析的低覆盖率阈值由 70% 调低到 50%，其他设置保持原样。",
        ):
            with self.subTest(text=text):
                self.assertEqual(sentinel_plan.revise_parameter(original, text), expected)
                self.assertTrue(sentinel_plan.followup(text))
        self.assertEqual(original, graph(self.rows, cutoff=0.70))
        self.assertIsNone(sentinel_plan.revise_parameter(original, "将覆盖阈值设为 0.5，另外把研究区换掉。"))

    def test_unsupported_ndvi_request_cannot_revise_an_earlier_plan(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        service = LocalAgent(directory)
        self.addCleanup(service.close)
        requests = []

        def model(messages):
            requests.append(json.loads(messages[1]["content"]))
            return json.dumps({"clarify": "unsupported", "question": "城市扩张需要地类分类。你想了解 QGIS 中的分类步骤吗？"})

        planner = ModelPlanner(model)
        project = directory / "project.qgs"
        session = Session(project, directory, directory, {"layers": []}, planner, False, model_enabled=True)
        session.sentinel_turns = (PROMPT,)
        session.sentinel_graph = graph(self.rows, cutoff=0.50)
        session.proposal = {"id": "old-plan"}
        service.sessions["sample"] = session
        catalog = self.enterContext(patch("geopilot.agent.sentinel_plan.catalog",
                                          return_value=(self.assets, [], None)))
        result = service.message({"session_id": "sample",
                                  "text": "用 NDVI 自动提取城市扩张并直接更新工程中的地块数据"})
        self.assertNotIn("proposal_id", result)
        self.assertIn("城市扩张", result["message"])
        self.assertIn("源图层只读", result["message"])
        self.assertIn("分类", result["message"])
        self.assertIn("另存", result["message"])
        self.assertEqual(requests[0]["active_task"], sentinel_plan.TASK)
        self.assertIsNone(session.proposal)
        catalog.assert_not_called()
        planner._backend = lambda _: '{"task":"sentinel_parcels"}'
        rejected = service.message({"session_id": "sample",
                                    "text": "用 NDVI 自动提取城市扩张并直接更新工程中的地块数据"})
        self.assertEqual(rejected["state"], "clarify")
        self.assertIsNone(session.proposal)
        catalog.assert_not_called()
        planner._backend = lambda _: "malformed reply"
        fallback = service.message({"session_id": "sample",
                                    "text": "用 NDVI 自动提取城市扩张并回写到地块属性"})
        self.assertIn("源图层只读", fallback["message"])
        self.assertIn("多波段", fallback["message"])
        self.assertNotIn("proposal_id", fallback)
