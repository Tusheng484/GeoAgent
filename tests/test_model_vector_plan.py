"""Synthetic model tests; no calls to a real model service or private inputs."""
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from geopilot.agent import vector_plan
from geopilot.agent.providers import ModelPlanner, ProviderError
from geopilot.execution.scheduler import run_workflow
from geopilot.web import LocalAgent


COMPOUND = "给道路做 300 米缓冲，裁到研究区内，统计面积"


def step(name, tool, **inputs):
    return {"id": name, "operation": tool, "inputs": inputs,
            "params": {"distance_m": 300} if tool == "buffer" else {}}


def chain(roads="src_001", study="src_002"):
    return {"steps": [step("area", "summarize_area", input="clipped"),
                      step("clipped", "clip", input="zone", overlay=study),
                      step("zone", "buffer", input=roads)],
            "outputs": ["clipped", "area"]}


class VectorModelTests(TestCase):
    def setUp(self):
        temp = self.enterContext(TemporaryDirectory())
        self.root = Path(temp).resolve()
        self.project = self.root / "synthetic.qgz"
        self.project.touch()
        self.model_requests = []
        self.inventory = {
            "working_crs": "EPSG:32650", "review_token": "local-review-only",
            "suggestions": {"roads": "roads_long_id", "study_area": "study_long_id"},
            "layers": [
                self.layer("roads_long_id", "道路", "line", "internal-roads.geojson", "EPSG:4326"),
                self.layer("study_long_id", "研究区", "polygon", "internal-area.gpkg"),
                self.layer("built_long_id", "建成区域", "polygon", "internal-built.gpkg"),
                self.layer("other_long_id", "fake-secret", "polygon", "internal-other.gpkg"),
            ],
        }
        self.service = LocalAgent(self.root / "jobs", qgis_root=self.root)
        self.addCleanup(self.service.close)
        self.planner = ModelPlanner(self.backend, forbidden_text=("fake-secret",))
        self.response = chain()
        self.service.model = "cli"
        self.enterContext(patch("geopilot.agent.providers.build_model_planner", return_value=self.planner))
        self.enterContext(patch("geopilot.agent.project_source.inspect_source", return_value=self.inventory))
        self.enterContext(patch("geopilot.web.ProcessingBackend.versions",
                                return_value={"qgis_processing": "Synthetic QGIS"}))

    def layer(self, name, label, geometry, filename, crs="EPSG:32650"):
        path = self.root / filename
        path.touch()
        return {"id": name, "label": label, "geometry": geometry, "crs": crs,
                "path": str(path), "fields": ["sensitive-attribute"], "problem": None}

    def backend(self, messages):
        self.model_requests.append(json.loads(messages[1]["content"]))
        return json.dumps(self.response)

    def start(self):
        self.sid = self.service.create({"project": str(self.project)})["session_id"]

    def message(self, prompt=COMPOUND):
        return self.service.message({"session_id": self.sid, "text": prompt})

    def test_model_graph_has_real_dependencies_and_only_metadata_leaves_the_local_host(self):
        self.start()
        first = self.message()
        self.assertEqual(first["state"], "preview", first)
        plan = first["plan"]
        nodes = {node["id"]: node for node in plan["steps"]}
        self.assertEqual([node["operation"] for node in plan["steps"]], ["reproject", "buffer", "clip", "summarize_area"])
        self.assertTrue(nodes["prep_src_001"]["local_preparation"])
        self.assertEqual(nodes["zone"]["inputs"], {"input": "prep_src_001"})
        self.assertEqual(nodes["zone"]["params"], {"distance_m": 300})
        self.assertEqual(nodes["clipped"]["inputs"], {"input": "zone", "overlay": "src_002"})
        self.assertEqual(nodes["area"]["inputs"], {"input": "clipped"})
        self.assertEqual([out["id"] for out in plan["outputs"]], ["clipped", "area"])
        self.assertEqual([row["label"] for row in plan["evidence"]], ["道路", "研究区"])
        request = self.model_requests[-1]
        self.assertEqual(request["layers"][3]["label"], "src_004")
        wire = json.dumps(request, ensure_ascii=False)
        for secret in ("fake-secret", "local-review-only", "internal-roads.geojson", str(self.root),
                       "roads_long_id", "sensitive-attribute"):
            self.assertNotIn(secret, wire)
        self.assertFalse((self.service.session(self.sid).workspace / "tasks").exists())
        with self.assertRaisesRegex(ValueError, "明确确认"):
            self.service.execute({"session_id": self.sid, "proposal_id": first["proposal_id"], "confirmation": False})
        # Intersection cannot substitute for clip where overlapping masks may double count.
        self.response["steps"][1]["operation"] = "intersection"
        self.assertEqual(self.message()["state"], "clarify")
        second = self.message("给道路做 300 米缓冲，与研究区相交，统计面积")
        self.assertEqual(second["plan"]["steps"][-2]["operation"], "intersection")
        with self.assertRaisesRegex(ValueError, "过期"):
            self.service.execute({"session_id": self.sid, "proposal_id": first["proposal_id"], "confirmation": True})
        self.response = {"steps": [step("area", "summarize_area", input="src_003")], "outputs": ["area"]}
        third = self.message("我想知道建成区域有多大")
        self.assertEqual(self.model_requests[-1]["user_turns"][-1], "我想知道建成区域有多大")
        self.assertEqual([node["operation"] for node in third["plan"]["steps"]], ["summarize_area"])
        self.assertEqual(third["plan"]["evidence"][0]["id"], "src_003")

    def test_explicit_compound_requirements_reject_wrong_distance_missing_clip_area_or_scope(self):
        self.start()
        wrong_distance = chain()
        wrong_distance["steps"][2]["params"]["distance_m"] = 800
        only_buffer = {"steps": [step("zone", "buffer", input="src_001")], "outputs": ["zone"]}
        missing_area = {"steps": chain()["steps"][1:], "outputs": ["clipped"]}
        wrong_scope = chain(study="src_003")
        wrong_area = chain()
        wrong_area["steps"][0]["inputs"]["input"] = "zone"
        for graph, expected in ((wrong_distance, "800 米"), (only_buffer, "裁"),
                                (missing_area, "面积统计"), (wrong_scope, "其他裁剪范围"), (wrong_area, "面积统计")):
            with self.subTest(graph=graph):
                self.response = graph
                reply = self.message()
                self.assertEqual(reply["state"], "clarify", reply)
                self.assertIn(expected, reply["message"])
                self.assertIsNone(self.service.session(self.sid).proposal)

    def test_model_cannot_lose_compound_conditions_after_a_layer_clarification(self):
        self.start()
        self.response = {"clarify": "overlay"}
        self.assertEqual(self.message()["state"], "clarify")
        self.response = chain()
        self.response["steps"][2]["params"]["distance_m"] = 800
        for _ in range(4):
            reply = self.message("用 src_002")
            self.assertEqual(reply["state"], "clarify", reply)
            self.assertIn("800 米", reply["message"])
        self.response["steps"][2]["params"]["distance_m"] = 300
        self.assertEqual(self.message("用 src_002")["state"], "preview")

    def test_historical_refs_are_scoped_to_session_and_every_explicit_ref_is_used(self):
        self.start()
        session = self.service.session(self.sid)
        references = ("art_" + "a" * 24 + "_001", "art_" + "b" * 24 + "_001")
        for i, ref in enumerate(references):
            file = self.root / f"historical-{i}.gpkg"
            file.write_bytes(f"historical run {i}".encode())
            session.vector_history[ref] = vector_plan.Source(
                ref, "同名成果", "polygon", "EPSG:32650", file, "published",
                expected_sha256=hashlib.sha256(file.read_bytes()).hexdigest(),
            )
        request = "分别统计 " + " 和 ".join(references) + " 的面积"
        self.response = {"steps": [step("one", "summarize_area", input=references[0])], "outputs": ["one"]}
        rejected = self.message(request)
        self.assertEqual(rejected["state"], "clarify")
        # Same labels need not be disambiguated when the exact IDs are supplied.
        self.assertIn("遗漏", rejected["message"])
        self.response["steps"].append(step("two", "summarize_area", input=references[1]))
        self.response["outputs"].append("two")
        preview = self.message(request)
        self.assertEqual(preview["state"], "preview", preview)
        self.assertEqual({row["id"] for row in preview["plan"]["evidence"]}, set(references))
        self.assertNotIn("historical-0.gpkg", json.dumps(self.model_requests[-1]))
        session.vector_history[references[0]].path.write_bytes(b"changed")
        self.assertIn("已变更", self.message(request)["message"])
        self.start()
        captured = len(self.model_requests)
        missing = self.message(request)
        self.assertIn("本会话没有可用成果", missing["message"])
        self.assertEqual(len(self.model_requests), captured)

    def test_question_keeps_pending_plan_and_edit_replaces_it(self):
        self.start()
        preview = self.message()
        self.assertIn("300 米 → 方案 300 米", preview["plan"]["details"]["核对 · 缓冲距离"])
        question = self.message("UTM 是等积投影吗？")
        self.assertEqual(question["pending_proposal_id"], preview["proposal_id"])
        session = self.service.session(self.sid)
        self.assertEqual(session.proposal["id"], preview["proposal_id"])
        self.response = chain()
        self.response["steps"][2]["params"]["distance_m"] = 800
        next_plan = self.message("把缓冲距离改为 800 米")
        self.assertEqual(next_plan["state"], "preview")
        with self.assertRaisesRegex(ValueError, "过期"):
            self.service.execute({"session_id": self.sid, "proposal_id": preview["proposal_id"], "confirmation": True})

    def test_dangling_type_cycles_extra_ports_arbitrary_options_and_orphans_do_not_execute(self):
        self.start()
        cases = []
        for model_input in ("C:/outside.gpkg", "src_404", "area"):
            proposal = chain()
            proposal["steps"][1]["inputs"]["overlay"] = model_input
            cases.append(proposal)
        proposal = chain()
        proposal["steps"][1]["inputs"]["overlay"] = "src_001"  # line instead of polygon
        cases.append(proposal)
        proposal = chain()
        proposal["steps"][1]["params"]["output_path"] = "C:/output.gpkg"
        cases.append(proposal)
        proposal = chain()
        proposal["steps"][1]["operation"] = "native:execute-shell"
        cases.append(proposal)
        proposal = chain()
        proposal["steps"].append(step("unused", "buffer", input="src_001"))
        cases.append(proposal)
        proposal = chain()
        proposal["steps"][1]["inputs"]["extra"] = "src_002"
        cases.append(proposal)
        proposal = chain()
        proposal["steps"][2]["params"]["distance_m"] = True
        cases.append(proposal)
        for self.response in cases:
            with self.subTest(plan=self.response):
                result = self.message()
                self.assertEqual(result["state"], "clarify", result)
                self.assertNotIn("proposal_id", result)
                self.assertIsNone(self.service.session(self.sid).proposal)
        with self.assertRaises(ProviderError):
            self.message("缓冲 C:/private/file.gpkg")
        self.assertEqual(len(self.model_requests), len(cases) + 1)

    def test_unknown_model_reference_is_repaired_once_against_reviewed_layers(self):
        def backend(messages):
            request = json.loads(messages[1]["content"])
            self.model_requests.append(request)
            return json.dumps(chain() if request.get("correct_unknown_reference") else chain("src_404"))

        self.planner._backend = backend
        self.start()
        result = self.message()
        self.assertEqual(result["state"], "preview", result)
        self.assertEqual([row["id"] for row in result["plan"]["evidence"]], ["src_001", "src_002"])
        self.assertEqual(len(self.model_requests), 2)
        self.assertFalse(self.service.session(self.sid).jobs)

    def test_needs_a_specific_id_for_duplicate_names_and_supports_a_followup(self):
        self.inventory["layers"].append(self.layer("similar", "道路", "line", "other-roads.gpkg"))
        self.start()
        first = self.message()
        self.assertEqual(first["state"], "clarify", first)
        self.assertIn("同名", first["message"])
        self.assertEqual([row["id"] for row in first["candidates"] if row["label"] == "道路"],
                         ["src_001", "src_005"])
        self.response = chain("src_005")
        second = self.message("用 src_005")
        self.assertEqual(second["state"], "preview", second)
        self.assertEqual(self.model_requests[-1]["user_turns"], [COMPOUND, "用 src_005"])
        self.assertEqual(second["plan"]["evidence"][0]["id"], "src_002")
        self.assertEqual(second["plan"]["evidence"][1]["id"], "src_005")

    def test_scheduler_rejects_bytes_changed_after_ordinary_input_preview(self):
        self.start()
        preview = self.message()
        session = self.service.session(self.sid)
        pinned = {d.id: d.expected_sha256 for d in session.proposal["workflow"].datasets}
        self.assertEqual(pinned, {row["id"]: row["sha256"] for row in preview["plan"]["evidence"]})
        (self.root / "internal-roads.geojson").write_bytes(b"edited")
        backend = self.enterContext(patch("geopilot.web.ProcessingBackend")).return_value
        backend.versions.return_value = {}
        run = run_workflow(session.proposal["workflow"], self.root / "isolated", backend=backend)
        self.assertEqual(run.status, "failed", run)
        self.assertIn("artifact has changed", run.error)
        backend.execute.assert_not_called()

    def test_project_questions_reach_model_without_opening_a_workflow(self):
        self.inventory["layers"].append({**self.layer("scene", "春季影像", "raster", "private.tif"),
                                         "band_count": 2, "size": (100, 120), "pixel_size": (10, 10),
                                         "spectral_bands": {"B04": 1, "B08": 2},
                                         "dem_problem": "Not a DEM"})
        self.start()
        self.response = {"answer": "工程含线、面和双波段影像，可以分析道路覆盖和植被指数。"}
        first = self.message("解释这些道路和影像可以支持哪些分析")
        self.assertEqual((first["state"], first["message"]), ("guide", self.response["answer"]))
        reply = self.message("这两种波段有什么用？")
        self.assertEqual(reply["state"], "guide")
        request = self.model_requests[-1]
        self.assertEqual(len(request["user_turns"]), 2)
        self.assertEqual(request["rasters"][0]["spectral_bands"], {"B04": 1, "B08": 2})
        self.assertNotIn("private.tif", json.dumps(request))
        self.assertIsNone(self.service.session(self.sid).proposal)
        self.message("什么是 Sentinel-2 的 SCL？")
        self.assertEqual(self.model_requests[-1]["user_turns"][-1], "什么是 Sentinel-2 的 SCL？")

    def test_line_clip_preserves_input_geometry(self):
        self.start()
        self.response = {"steps": [step("inside", "clip", input="src_001", overlay="src_002")],
                         "outputs": ["inside"]}
        preview = self.message("仅保留研究区内的道路")
        self.assertEqual(preview["state"], "preview", preview)
        self.assertEqual(preview["plan"]["outputs"][0]["kind"], "line")

    def test_compound_workflow_clarifies_an_explicit_non_project_target_crs(self):
        self.start()
        self.response = {"steps": [step("inside", "clip", input="src_001", overlay="src_002")],
                         "outputs": ["inside"]}
        reply = self.message("用研究区裁剪道路，再将结果重投影为 EPSG:4326。")
        self.assertEqual(reply["state"], "clarify", reply)
        self.assertIn("EPSG:4326", reply["message"])
        self.assertIn("EPSG:32650", reply["message"])
        self.assertNotIn("proposal_id", reply)
        self.assertEqual(self.model_requests, [])

    def test_explicit_polygon_as_road_is_reviewed_by_the_model(self):
        self.start()
        self.response = {"clarify": "input", "question": "该图层是面。你要缓冲地块边界，还是选择道路线？"}
        result = self.message("把 src_003（建成区域）当作道路做 300 米缓冲")
        self.assertEqual(result["state"], "clarify", result)
        self.assertIn("还是选择道路线", result["message"])
        self.assertNotIn("proposal_id", result)
        self.assertEqual(self.model_requests[-1]["review_reason"], "road_geometry")

    def test_model_can_identify_a_supported_clause_without_substituting_the_requested_input(self):
        self.start()
        self.response = {"steps": [step("zone", "buffer", input="src_003")], "outputs": ["zone"]}
        rejected = self.message("把 src_003（建成区域）当作道路做 300 米缓冲")
        self.assertEqual(rejected["state"], "clarify", rejected)
        self.assertNotIn("proposal_id", rejected)
        polygon_request = "给 src_003 本身做 300 米缓冲"
        original = self.planner._backend

        def backend(messages):
            request = json.loads(messages[1]["content"])
            if "review_reason" in request:
                self.model_requests.append(request)
                return json.dumps({"request": polygon_request})
            return original(messages)

        self.planner._backend = backend
        result = self.message("不是把 src_003 当作道路做缓冲，" + polygon_request)
        self.assertEqual(result["state"], "preview", result)
        self.assertEqual(result["plan"]["evidence"][0]["geometry"], "polygon")
        self.assertEqual(self.model_requests[-1]["user_turns"], [polygon_request])

    def test_road_buffer_model_cannot_substitute_a_polygon(self):
        self.start()
        self.response = {"steps": [step("zone", "buffer", input="src_003")], "outputs": ["zone"]}
        result = self.message("给道路做 300 米缓冲")
        self.assertEqual(result["state"], "clarify", result)
        self.assertIn("线", result["message"])
        self.assertNotIn("proposal_id", result)

    def test_vector_revision_receives_the_previous_validated_graph(self):
        self.start()
        self.assertEqual(self.message()["state"], "preview")
        self.response = chain()
        self.response["steps"][2]["params"]["distance_m"] = 500
        revised = self.message("把缓冲距离改为 500 米")
        self.assertEqual(revised["state"], "preview", revised)
        previous = self.model_requests[-1]["previous_graph"]
        self.assertEqual(previous["outputs"], ["clipped", "area"])
        self.assertEqual(previous["steps"][2]["params"]["distance_m"], 300)
        self.assertIn(COMPOUND, self.model_requests[-1]["user_turns"])
        rejected = self.message("给道路做 300 米缓冲")
        self.assertEqual(rejected["state"], "clarify")
        self.assertIn("500 米", rejected["message"])
        self.assertIsNone(self.model_requests[-1].get("previous_graph"))

    def test_saved_or_startup_model_can_answer_before_project_is_loaded(self):
        self.sid = self.service.create({"standalone": True, "model": "startup"})["session_id"]
        self.response = {"answer": "空间索引按空间范围组织要素，加速空间查询。"}
        result = self.message("什么是空间索引？")
        self.assertEqual(result["message"], self.response["answer"])
        self.response = {"task": "project"}
        self.assertEqual(self.message("保留边界内的道路")["action"], "project")

    def test_refuses_prior_artifacts_without_user_reference_or_if_content_changed(self):
        self.start()
        prior = self.root / "published.gpkg"
        prior.write_bytes(b"verified original")
        digest = hashlib.sha256(prior.read_bytes()).hexdigest()
        session = self.service.session(self.sid)
        session.vector_artifacts = {
            "prev_001": vector_plan.Source("prev_001", "上次裁剪", "polygon", "EPSG:32650",
                                           prior, digest, expected_sha256=digest),
        }
        self.response = {"steps": [step("report", "summarize_area", input="prev_001")], "outputs": ["report"]}
        denied = self.message("统计建成区域面积")
        self.assertEqual(denied["state"], "clarify", denied)
        self.assertNotIn("prev_001", json.dumps(self.model_requests[-1]))
        ready = self.message("统计上次结果的面积")
        self.assertEqual(ready["state"], "preview", ready)
        self.assertEqual(ready["plan"]["evidence"][0]["origin"], "上次成果")
        prior.write_bytes(b"tampered")
        backend = self.enterContext(patch("geopilot.web.ProcessingBackend")).return_value
        backend.versions.return_value = {}
        run = run_workflow(session.proposal["workflow"], self.root / "isolated", backend=backend)
        self.assertEqual(run.status, "failed", run)
        self.assertIn("artifact has changed", run.error)
        backend.execute.assert_not_called()
