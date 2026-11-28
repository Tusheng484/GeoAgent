"""Loopback HTTP acceptance tests; set GEOPILOT_QGIS_ROOT to use real QGIS."""

from contextlib import closing
import hashlib
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Thread
from time import monotonic, sleep
from unittest import TestCase, skipUnless
from unittest.mock import patch
from urllib.parse import urlencode

from geopilot.web import LocalAgent, make_server


GENERATOR = Path(__file__).resolve().parents[2] / "scripts" / "demo_agent_project.py"
BASELINE = "在研究区内找出坡度小于15°、距离主要道路500米以内且排除现有建设用地的区域。"
RIVER = "再排除距离河流100米以内的区域"
BASE_ROLES = ("study_area", "roads", "dem", "built_up")


def _sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


@skipUnless(os.environ.get("GEOPILOT_QGIS_ROOT"), "Set GEOPILOT_QGIS_ROOT to run browser-agent acceptance")
class BrowserAgentAcceptance(TestCase):
    def setUp(self):
        # Keep the Windows runtime/cache paths within the local installation’s limit.
        temp = TemporaryDirectory(prefix="gpweb-", dir=Path.home() if os.name == "nt" else None)
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.qgis = Path(os.environ["GEOPILOT_QGIS_ROOT"]).resolve(strict=True)
        self.workspace = self.root / "jobs"
        profile = self.root / "qgis-profile"
        profile.mkdir()
        env = patch.dict(os.environ, {"QGIS_CUSTOM_CONFIG_PATH": str(profile), "PROJ_NETWORK": "OFF"})
        env.start()
        self.addCleanup(env.stop)
        self.service = LocalAgent(self.workspace, qgis_root=self.qgis, demo_generator=GENERATOR)
        self.server = make_server(0, self.service)
        self.thread = Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop_server)
        self.origin = f"http://127.0.0.1:{self.server.server_port}"
        health = self._get_json("/api/v1/health")
        self.assertEqual(health["mode"], "rules")
        self.assertIs(health["demo"], True)
        self.token = health["token"]

    def _stop_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self.service.pool.shutdown(wait=True, cancel_futures=True)

    def _request(self, method, path, data=None, headers=None):
        conn = HTTPConnection("127.0.0.1", self.server.server_port, timeout=120)
        try:
            conn.request(method, path, data, headers or {})
            response = conn.getresponse()
            return response.status, response.headers, response.read()
        finally:
            conn.close()

    def _get_json(self, path):
        status, _, raw = self._request("GET", path)
        data = json.loads(raw)
        self.assertEqual(status, 200, data)
        return data

    def _post(self, action, body, *, status=200, overrides=None):
        headers = {"Content-Type": "application/json", "Origin": self.origin, "X-GeoPilot-Token": self.token}
        for key, value in (overrides or {}).items():
            if value is None:
                headers.pop(key, None)
            else:
                headers[key] = value
        payload = json.dumps(body).encode("utf-8") if body is not None else b""
        code, _, raw = self._request("POST", f"/api/v1/{action}", payload, headers)
        data = json.loads(raw)
        self.assertEqual(code, status, data)
        return data

    def _wait_for_job(self, sid, jid, *, expected="succeeded"):
        query = urlencode({"session_id": sid, "job_id": jid})
        end = monotonic() + 240
        while monotonic() < end:
            row = self._get_json(f"/api/v1/job?{query}")
            if row["state"] != "running":
                self.assertEqual(row["state"], expected, row.get("message"))
                return row["result"] if expected == "succeeded" else row
            sleep(0.25)
        self.fail("GeoPilot did not finish the local job")

    def test_uploaded_batch_is_planned_from_metadata_and_processed_locally(self):
        from geopilot.agent.providers import ModelPlanner

        sid = self._post("session", {"standalone": True})["session_id"]
        session = self.service.session(sid)
        seen = []

        def model(messages):
            metadata = json.loads(messages[1]["content"])
            seen.append(metadata)
            if "outcome" in metadata:
                return "invalid model result"
            road = next(layer["id"] for layer in metadata["layers"] if layer["geometry"] == "line")
            return json.dumps({"steps": [{"id": "zone", "operation": "buffer", "inputs": {"input": road},
                                          "params": {"distance_m": 300}}], "outputs": ["zone"]})

        session.planner, session.model_enabled = ModelPlanner(model), True
        sources = {"道路.geojson": {"type": "LineString", "coordinates": [[114.37, 30.53], [114.40, 30.56]]},
                   "研究区.geojson": {"type": "Polygon", "coordinates": [[[114.36, 30.52], [114.41, 30.52],
                                                                          [114.41, 30.57], [114.36, 30.57], [114.36, 30.52]]]}}
        ids = []
        for name, geometry in sources.items():
            body = json.dumps({"type": "FeatureCollection", "features": [{"type": "Feature", "geometry": geometry,
                                "properties": {"label": "private-row-value"}}]}).encode()
            query = urlencode({"session_id": sid, "name": name})
            headers = {"Content-Type": "application/octet-stream", "Origin": self.origin, "X-GeoPilot-Token": self.token}
            code, _, raw = self._request("POST", "/api/v1/upload?" + query, body, headers)
            self.assertEqual(code, 200, raw)
            ids.append(json.loads(raw)["upload_id"])
        imported = self._post("attach-uploads", {"session_id": sid, "upload_ids": ids})
        self.assertEqual(imported["working_crs"], "EPSG:32650")
        self.assertEqual({(row["geometry"], row["problem"]) for row in imported["layers"]}, {("line", None), ("polygon", None)})
        preview = self._post("message", {"session_id": sid, "text": "给上传的道路做 300 米缓冲"})
        self.assertEqual(preview["state"], "preview", preview)
        self.assertEqual({row["label"] for row in seen[0]["layers"]}, {"道路", "研究区"})
        self.assertNotIn("private-row-value", json.dumps(seen))
        self.assertNotIn(str(self.workspace), json.dumps(seen, ensure_ascii=False))
        job = self._post("execute", {"session_id": sid, "proposal_id": preview["proposal_id"], "confirmation": True})
        result = self._wait_for_job(sid, job["job_id"])
        self.assertEqual(result["task"], "vector_plan")
        completed = self.service.job(sid, job["job_id"])
        self.assertIn("已保存面图层", completed["message"])
        self.assertFalse(any("outcome" in request for request in seen))
        fallback = self._post("message", {"session_id": sid, "text": "解释上次结果"})
        self.assertIn("没有可供解读的数值", fallback["assistant_note"])
        self.assertFalse(any("outcome" in request for request in seen))
        self.assertEqual(fallback["result"], result)
        self.assertEqual(fallback["message"], completed["message"])
        self.assertNotIn("private-row-value", json.dumps(seen))
        self.assertNotIn(str(self.workspace), json.dumps(seen, ensure_ascii=False))
        self.assertTrue(any(Path(row["path"]).suffix == ".gpkg" and Path(row["path"]).is_file() for row in result["artifacts"]))

    def test_mocked_model_composes_a_real_qgis_chain_and_reuses_prior_geometry(self):
        from geopilot.agent.providers import ModelPlanner, OpenAIModelBackend, configure_api_model
        from tests.test_model_vector_plan import COMPOUND, chain, step

        requests = []

        def model(config, body):
            self.assertEqual(config.endpoint, "http://127.0.0.1:1/v1/chat/completions")
            wire = json.loads(body)
            self.assertEqual(wire["response_format"], {"type": "json_object"})
            self.assertEqual(wire["model"], "synthetic-planner")
            request = json.loads(wire["messages"][1]["content"])
            requests.append(request)
            if "outcome" in request:
                graph = {"answer": "可在成果面板核对几何与面积。"}
            elif request["user_turns"][-1] in {COMPOUND, COMPOUND.replace("300", "200")}:
                handles = {layer["label"]: layer["id"] for layer in request["layers"]}
                graph = chain(handles["roads"], handles["study_area"])
                graph["steps"][2]["params"]["distance_m"] = 200 if "200" in request["user_turns"][-1] else 300
            elif (historical := [row["id"] for row in request["layers"] if row["id"].startswith("art_")]):
                graph = {"steps": [step("old_area", "summarize_area", input=historical[0])], "outputs": ["old_area"]}
            else:
                self.assertTrue(any(row.get("previous_result") for row in request["layers"]))
                graph = {"steps": [step("reuse_area", "summarize_area", input="prev_001")],
                         "outputs": ["reuse_area"]}
            return json.dumps({"choices": [{"finish_reason": "stop", "message": {
                "role": "assistant", "content": json.dumps(graph),
            }}]}).encode("utf-8")

        self.service.model = "api"
        config = configure_api_model("http://127.0.0.1:1/v1", "synthetic-planner", "")
        planner = ModelPlanner(OpenAIModelBackend(config, transport=model))
        with patch("geopilot.agent.providers.build_model_planner", return_value=planner):
            sid = self._post("session", {"demo": True})["session_id"]
        session = self.service.session(sid)
        original = {p: _sha(p) for p in session.project.parent.iterdir() if p.is_file()}
        preview = self._post("message", {"session_id": sid, "text": COMPOUND})
        self.assertEqual(preview["state"], "preview", preview)
        self.assertFalse((session.workspace / "tasks").exists())
        self.assertEqual([row["operation"] for row in preview["plan"]["steps"] if not row["local_preparation"]],
                         ["buffer", "clip", "summarize_area"])
        self.assertEqual({row["label"] for row in preview["plan"]["evidence"]}, {"roads", "study_area"})
        self.assertEqual([row["id"] for row in preview["plan"]["outputs"]], ["clipped", "area"])
        self.assertNotIn("roads.geojson", json.dumps(requests[0]))
        self.assertNotIn("prev_001", json.dumps(requests[0]))
        guide = self._post("message", {"session_id": sid, "text": "UTM 是等积投影吗？"})
        self.assertEqual(guide["state"], "guide")
        self.assertEqual(guide["pending_proposal_id"], preview["proposal_id"])
        body = {"session_id": sid, "proposal_id": preview["proposal_id"], "confirmation": True}
        self._post("execute", {**body, "confirmation": False}, status=400)
        task = self._post("execute", body)
        self._post("execute", body, status=400)
        result = self._wait_for_job(sid, task["job_id"])
        # Synthetic roads cover x=500300..501450 after dissolve; clip to
        # x=500000..501200 across a 1000 m high study area -> 900,000 m².
        self.assertAlmostEqual(result["metrics"]["area · 面积（m²）"], 900_000, places=4)
        paths = {row.get("step_id", row["label"]): Path(row["path"]) for row in result["artifacts"]}
        self.assertTrue(paths["clipped"].is_file())
        self.assertEqual(paths["clipped"].suffix, ".gpkg")
        confirmed = json.loads(paths["已确认方案与输入证据"].read_text(encoding="utf-8"))
        self.assertEqual(confirmed["steps"], preview["plan"]["steps"])
        self.assertEqual(confirmed["evidence"], preview["plan"]["evidence"])
        manifest = json.loads(paths["运行清单"].read_text(encoding="utf-8"))
        self.assertEqual([row["status"] for row in manifest["nodes"]], ["succeeded"] * 5)
        self.assertEqual(original, {p: _sha(p) for p in original})

        another = self._post("message", {"session_id": sid, "text": "统计上次裁剪结果的面积"})
        self.assertEqual(another["state"], "preview", another)
        self.assertEqual(another["plan"]["evidence"][0]["id"], "prev_001")
        result2 = self._wait_for_job(sid, self._post("execute", {
            "session_id": sid, "proposal_id": another["proposal_id"], "confirmation": True,
        })["job_id"])
        self.assertAlmostEqual(result2["metrics"]["reuse_area · 面积（m²）"], 900_000, places=4)
        self.assertEqual(_sha(paths["clipped"]), next(row["sha256"] for row in result["artifacts"]
                                                      if row.get("step_id") == "clipped"))

        replay = self._post("message", {"session_id": sid, "text": COMPOUND})
        replayed = self._wait_for_job(sid, self._post("execute", {
            "session_id": sid, "proposal_id": replay["proposal_id"], "confirmation": True,
        })["job_id"])
        self.assertEqual(replayed["reused"], 5)
        self.assertNotEqual(replayed["artifacts"][0]["path"], str(paths["clipped"]))
        old_id = next(row["reference_id"] for row in result["artifacts"] if row.get("step_id") == "clipped")
        narrower = self._post("message", {"session_id": sid, "text": COMPOUND.replace("300", "200")})
        latest = self._wait_for_job(sid, self._post("execute", {
            "session_id": sid, "proposal_id": narrower["proposal_id"], "confirmation": True,
        })["job_id"])
        new_id = next(row["reference_id"] for row in latest["artifacts"] if row.get("step_id") == "clipped")
        self.assertLess(latest["metrics"]["area · 面积（m²）"], 900_000)
        self.assertNotEqual(old_id, new_id)
        self.assertNotEqual(session.vector_history[old_id].expected_sha256, session.vector_history[new_id].expected_sha256)
        self.assertEqual(confirmed["artifact_references"][0]["reference_id"], old_id)
        pending = self._post("message", {"session_id": sid, "text": COMPOUND})
        with patch.object(self.service, "_execute_engineering", side_effect=TimeoutError("tool timed out")):
            failed_job = self._post("execute", {"session_id": sid, "proposal_id": pending["proposal_id"],
                                               "confirmation": True})
            failed = self._wait_for_job(sid, failed_job["job_id"], expected="failed")
        self.assertEqual(failed["recovery"]["code"], "temporary")
        historic = self._post("message", {"session_id": sid, "text": f"统计 {old_id} 的面积"})
        self.assertEqual(historic["state"], "preview", historic)
        self.assertEqual(historic["plan"]["evidence"][0]["id"], old_id)
        self.assertNotIn(new_id, json.dumps(requests[-1]))
        calculated = self._wait_for_job(sid, self._post("execute", {
            "session_id": sid, "proposal_id": historic["proposal_id"], "confirmation": True,
        })["job_id"])
        self.assertAlmostEqual(calculated["metrics"]["old_area · 面积（m²）"], 900_000, places=4)

        stale = self._post("message", {"session_id": sid, "text": COMPOUND})
        road = session.project.parent / "roads.geojson"
        road.write_bytes(road.read_bytes() + b"\n")
        failed = self._wait_for_job(sid, self._post("execute", {
            "session_id": sid, "proposal_id": stale["proposal_id"], "confirmation": True,
        })["job_id"], expected="failed")
        self.assertIn("已变更", failed["message"])
        runs = session.workspace / "tasks" / "runs"
        self.assertEqual(len(list(runs.glob("*/*/run.json"))), 5)
        self.assertEqual(len(list((runs / "summarize-area").glob("*/statistics/area_statistics.json"))), 2)
        self.assertEqual(len(list((runs / "vector-chain").glob("*/statistics/area_statistics.json"))), 3)

    def test_model_sentinel_parcels_real_qgis_stale_gate_and_cutoff_reuse(self):
        import csv
        import subprocess
        import sys
        from geopilot.agent.providers import ModelPlanner
        from tests.test_model_sentinel_plan import PROMPT, graph

        fixture = self.root / "sentinel-sample"
        generator = GENERATOR.with_name("demo_sentinel_parcels.py")
        generated = subprocess.run([sys.executable, "-B", str(generator), str(fixture),
                                    "--qgis-root", str(self.qgis)], capture_output=True, encoding="utf-8",
                                   errors="replace", check=False, timeout=120)
        self.assertEqual(generated.returncode, 0, generated.stderr)
        source_files = {path: _sha(path) for path in fixture.iterdir() if path.is_file()}
        requests = []

        def model(messages):
            request = json.loads(messages[1]["content"])
            requests.append(request)
            if "outcome" in request:
                return json.dumps({"metrics": ["metric_01"]} if "result" in request["outcome"]
                                  else {"answer": "可在当前卡片核对地块覆盖口径。"})
            if request.get("recent_result"):
                return json.dumps({"answer": "覆盖率以共同有效像元为分子。"})
            cutoff = 0.50 if request["user_turns"][-1].startswith("把") else 0.70
            return json.dumps(graph(request["layers"], cutoff=cutoff))

        self.service.model = "api"
        with patch("geopilot.agent.providers.build_model_planner", return_value=ModelPlanner(model)):
            sid = self._post("session", {"project": str(fixture / "project.qgs"), "model": "startup"})["session_id"]
        session = self.service.session(sid)
        body = {"session_id": sid, "text": PROMPT}
        preview = self._post("message", body)
        self.assertEqual(preview["state"], "preview", preview)
        self.assertEqual([step["id"] for step in preview["plan"]["steps"]], ["early", "late", "change", "parcel"])
        self.assertIn("同一 GDAL", preview["plan"]["details"]["执行边界"])
        self.assertFalse((session.workspace / "sentinel-runs").exists())
        self.assertEqual(len(preview["plan"]["evidence"]), 6)
        for leak in ("scene_a.tif", "study_area.gpkg", "synthetic_early", "affine", "source_sha256"):
            self.assertNotIn(leak, json.dumps(requests[0]))
        execute = {"session_id": sid, "proposal_id": preview["proposal_id"], "confirmation": True}
        self._post("execute", {**execute, "confirmation": False}, status=400)
        job = self._post("execute", execute)
        self._post("execute", execute, status=400)
        result = self._wait_for_job(sid, job["job_id"])
        analysis = result["parcel_analysis"]
        self.assertEqual(result["metrics"]["低覆盖地块 / 可评估地块"], "1 / 2")
        self.assertEqual(result["metrics"]["无格网支持地块"], 0)
        self.assertEqual((analysis["aoi"]["joint_valid"], analysis["aoi"]["unknown"], analysis["outside_aoi"]), (9, 3, 4))
        self.assertEqual(analysis["aoi"]["class_counts"], {"decrease": 1, "stable": 5, "increase": 3})
        self.assertAlmostEqual(analysis["aoi"]["mean_delta"], 1/12)
        north, south = analysis["parcels"]
        self.assertEqual((north["id"], north["coverage"], north["low_coverage"], north["mean_delta"]), ("N", 0.50, True, 0))
        self.assertEqual((south["id"], south["coverage"], south["low_coverage"], south["mean_delta"]), ("S", 1.00, False, 0.125))
        files = {item["label"]: Path(item["path"]) for item in result["artifacts"]}
        self.assertTrue(all(path.is_file() for path in files.values()))
        self.assertEqual(files["地块覆盖 CSV"].with_suffix(".json"), files["地块覆盖与变化 JSON"])
        self.assertRegex(files["地块覆盖 CSV"].parent.name, r"^\d{8}T\d{6}Z-\d{8}-\d{8}-ndvi-parcels-")
        with files["地块覆盖 CSV"].open(encoding="utf-8-sig", newline="") as stream:
            self.assertEqual([row["parcel_id"] for row in csv.DictReader(stream)], ["N", "S"])
        first_delta = _sha(files["NDVI 差值 GeoTIFF"])
        self.assertEqual(source_files, {path: _sha(path) for path in source_files})

        answer = self._post("message", {"session_id": sid, "text": "解释一下刚才的结果"})
        self.assertEqual(answer["state"], "guide")
        self.assertEqual(answer["interpretation_status"], "verified_metrics")
        recent = requests[-1]["outcome"]["result"]
        self.assertEqual(recent["parcel_coverage"], {"total": 2, "assessed": 2, "below_cutoff": 1, "no_grid": 0})
        self.assertEqual(recent["pixel_classes"], {"increase": 3, "stable": 5, "decrease": 1})
        terse = self._post("message", {"session_id": sid, "text": "那覆盖率是多少？"})
        self.assertEqual(terse["state"], "guide")
        self.assertEqual(requests[-1]["outcome"]["result"], recent)
        self.assertEqual(self._post("message", {"session_id": sid, "text": "取消"})["action"], "cancel")

        request_count = len(requests)
        revise = self._post("message", {"session_id": sid, "text": "将覆盖阈值从 70% 改为 50%，其他条件保持不变。"})
        self.assertEqual(revise["state"], "preview", revise)
        self.assertIn("沿用", revise["plan"]["details"]["执行边界"])
        self.assertEqual(len(requests), request_count + 1)
        self.assertEqual(requests[-1]["outcome"]["state"], "preview")
        self.assertIn("assistant_note", revise)
        self.assertEqual(revise["plan"]["details"]["低覆盖标记"], "共同有效比例 < 50.0%")
        revised = self._wait_for_job(sid, self._post("execute", {
            "session_id": sid, "proposal_id": revise["proposal_id"], "confirmation": True,
        })["job_id"])
        self.assertIs(revised["parcel_analysis"]["cutoff_reused"], True)
        self.assertIs(revised["parcel_analysis"]["parcels"][0]["low_coverage"], False)
        self.assertEqual(_sha(Path(revised["artifacts"][0]["path"])), first_delta)
        self.assertIn("coverage-revision", Path(revised["artifacts"][0]["path"]).parent.name)

        stale = self._post("message", body)
        changed = fixture / "scene_a.tif"
        changed.write_bytes(changed.read_bytes() + b"\n")
        failed = self._wait_for_job(sid, self._post("execute", {
            "session_id": sid, "proposal_id": stale["proposal_id"], "confirmation": True,
        })["job_id"], expected="failed")
        self.assertIn("changed after review", failed["message"])
        self.assertEqual(len(list((session.workspace / "sentinel-runs").iterdir())), 2)

    def test_preview_and_run_ndvi_demo_without_a_project(self):
        sid = self._post("session", {"standalone": True})["session_id"]
        prompt = "比较两期影像的 NDVI 变化"
        result = self._post("message", {"session_id": sid, "text": prompt})
        self.assertEqual(result["state"], "clarify")
        preview = self._post("message", {"session_id": sid, "options": {"remote_demo": True}})
        self.assertEqual(preview["state"], "preview", preview)
        self.assertIn("4 × 4", preview["plan"]["details"]["像元网格"])
        payload = {"session_id": sid, "proposal_id": preview["proposal_id"], "confirmation": True}
        result = self._wait_for_job(sid, self._post("execute", payload)["job_id"])
        self.assertEqual(result["quality"]["common_valid_pixels"], 12)
        self.assertEqual(result["quality"]["unknown_pixels"], 4)
        self.assertEqual(result["quality"]["class_counts"], {"decrease": 3, "stable": 6, "increase": 3})
        self.assertTrue(all(Path(item["path"]).is_file() for item in result["artifacts"]))
        recalled = self._post("message", {"session_id": sid, "text": "查看上次结果"})
        self.assertEqual(recalled["result"], result)
        self._post("message", {"session_id": sid, "text": "计算单景 NDVI"})
        preview = self._post("message", {"session_id": sid, "options": {"remote_demo": True}})
        self.assertEqual(preview["state"], "preview", preview)
        payload = {"session_id": sid, "proposal_id": preview["proposal_id"], "confirmation": True}
        result = self._wait_for_job(sid, self._post("execute", payload)["job_id"])
        self.assertEqual(result["metrics"], {"有效像元": 14, "无效像元": 2})
        self.assertEqual(len(result["artifacts"]), 2)

    def test_project_dialogue_runs_registered_engineering_tasks(self):
        project = self._post("session", {"demo": True})
        sid = project["session_id"]
        for prompt, values, task, suffix in (
            ("做 30 米缓冲", {"input": project["bindings"]["roads"]}, "buffer", ".gpkg"),
            ("裁剪地块", {"input": project["bindings"]["study_area"],
                      "overlay": project["bindings"]["built_up"]}, "clip", ".gpkg"),
            ("做多边形相交", {"input": project["bindings"]["study_area"],
                          "overlay": project["bindings"]["built_up"]}, "intersection", ".gpkg"),
            ("做多边形差集", {"input": project["bindings"]["study_area"],
                          "overlay": project["bindings"]["built_up"]}, "difference", ".gpkg"),
            ("把道路重投影", {"input": project["bindings"]["roads"]}, "reproject", ".gpkg"),
            ("生成坡度栅格", {"input": project["bindings"]["dem"], "metres": True}, "slope", ".tif"),
            ("统计多边形面积", {"input": project["bindings"]["study_area"]}, "summarize_area", ".json"),
        ):
            with self.subTest(task=task):
                response = self._post("message", {"session_id": sid, "text": prompt})
                self.assertEqual(response["state"], "clarify")
                preview = self._post("message", {"session_id": sid, "options": {"task_fields": values}})
                self.assertEqual(preview["state"], "preview", preview)
                payload = {"session_id": sid, "proposal_id": preview["proposal_id"], "confirmation": True}
                result = self._wait_for_job(sid, self._post("execute", payload)["job_id"])
                self.assertEqual(result["task"], task)
                self.assertTrue(any(Path(item["path"]).suffix == suffix and Path(item["path"]).is_file()
                                    for item in result["artifacts"]))
        self.assertIsNone(self.service.session(sid).baseline)

    def _assert_result(self, result, *, revision, parent, area, reused, delta):
        self.assertEqual((result["revision"], result["parent"]), (revision, parent))
        self.assertAlmostEqual(result["area_m2"], area, delta=0.01)
        self.assertEqual(result["reused"], reused)
        if delta is None:
            self.assertIsNone(result["delta_m2"])
        else:
            self.assertAlmostEqual(result["delta_m2"], delta, delta=0.01)
        candidate = Path(result["candidate"])
        manifest = Path(result["manifest"])
        self.assertTrue(candidate.is_file() and candidate.is_relative_to(self.workspace), candidate)
        self.assertTrue(manifest.is_file() and manifest.is_relative_to(self.workspace), manifest)
        with closing(sqlite3.connect(candidate.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
            self.assertEqual(db.execute("SELECT srs_id FROM gpkg_geometry_columns").fetchall(), [(32650,)])
        self.assertIn("geojson", result, result.get("map_note"))
        geojson = result["geojson"]
        self.assertEqual(geojson["type"], "FeatureCollection")
        self.assertGreaterEqual(len(geojson["features"]), 1)
        for feature in geojson["features"]:
            self.assertEqual(feature["properties"], {})
            geometry = feature["geometry"]
            self.assertIn(geometry["type"], ("Polygon", "MultiPolygon"))
            coords = geometry["coordinates"]
            if geometry["type"] == "MultiPolygon":
                coords = coords[0]
            lon, lat = coords[0][0][:2]
            self.assertTrue(116 < lon < 118 and 29 < lat < 32, "map must be lon-lat, not projected metres")
        return geojson

    def test_frontend_assets_are_served_from_the_same_host(self):
        status, headers, index = self._request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers["Content-Type"])
        self.assertIn("connect-src 'self'", headers["Content-Security-Policy"])
        self.assertEqual(headers["X-Frame-Options"], "DENY")
        self.assertIn(b"app.js", index)
        for shortcut in (b"project-overview", b"explain-result", b"review-proposal", b"cancel-proposal"):
            self.assertIn(b'id="' + shortcut + b'"', index)
        self.assertEqual(self._request("GET", "/app.js")[0], 200)
        self.assertEqual(self._request("GET", "/style.css")[0], 200)

    def test_same_origin_write_boundary(self):
        self.assertEqual(self._request("GET", "/api/v1/health", headers={"Host": "unrelated.example"})[0], 403)
        for overrides in (
            {"Origin": "https://unrelated.example"},
            {"Origin": None},
            {"Host": "unrelated.example"},
            {"X-GeoPilot-Token": None},
            {"X-GeoPilot-Token": "wrong"},
        ):
            with self.subTest(overrides=overrides):
                # Header authorization runs before parsing a body. An empty payload isolates this
                # gate from the Windows reset race when a body is sent after rejection.
                self._post("session", None, status=403, overrides=overrides)
        self.assertEqual(tuple(self.workspace.iterdir()), (), "rejected writes created session state")

    def test_two_chinese_rounds_read_only_source_and_bounded_approvals(self):
        from scripts.demo_agent_project import SOURCES, generate_project

        project = generate_project(self.root / "source-project", self.qgis)
        protected = (project, *(project.parent / filename for _, filename in SOURCES))
        source_before = {path: _sha(path) for path in protected}
        session = self._post("session", {"project": str(project)})
        sid = session["session_id"]
        self.assertIs(session["demo"], False)
        self.assertEqual(session["working_crs"], "EPSG:32650")
        self.assertIn("road_class", session["road_fields"])
        self.assertEqual(session["needs"], [])
        self.assertEqual(len(session["layers"]), 5)
        self.assertTrue(all("path" not in layer for layer in session["layers"]))
        bindings = {role: session["bindings"][role] for role in BASE_ROLES}
        river_layer = next(layer for layer in session["layers"] if layer["label"] == "river_centerline")
        self.assertEqual(river_layer["geometry"], "line")

        def message(text="", options=None):
            return self._post("message", {"session_id": sid, "text": text, "options": options or {}})

        def confirmation(pid, accepted=True, status=200):
            return self._post("execute", {"session_id": sid, "proposal_id": pid, "confirmation": accepted},
                              status=status)

        premature = message(RIVER)
        self.assertEqual(premature["state"], "clarify")
        self.assertNotIn("proposal_id", premature)
        missing = message(BASELINE, {"bindings": bindings})
        self.assertEqual(missing["state"], "clarify")
        self.assertTrue(any("DEM" in item for item in missing["needs"]))
        self.assertTrue(any("分类" in item for item in missing["needs"]))
        self.assertTrue(any("容差" in item for item in missing["needs"]))
        self.assertNotIn("proposal_id", missing)

        options = {"bindings": bindings, "dem_metres": True, "road_class_field": "road_class",
                   "primary_road_classes": ["primary"], "tolerance_m2": 0.01, "tolerance_source": "合成米制网格"}
        first = message(options=options)
        self.assertEqual(first["state"], "preview", first)
        self.assertEqual({k: first["plan"][k] for k in ("action", "slope", "road", "exclude_built", "working_crs")},
                         {"action": "init", "slope": 15, "road": 500, "exclude_built": True,
                          "working_crs": "EPSG:32650"})
        self.assertIsNone(first["plan"]["parent"])
        second = message(options=options)
        self.assertEqual(second["state"], "preview")
        self.assertNotEqual(first["proposal_id"], second["proposal_id"])
        confirmation(first["proposal_id"], status=400)
        confirmation(second["proposal_id"], accepted=False, status=400)
        job = confirmation(second["proposal_id"])
        confirmation(second["proposal_id"], status=400)
        original = self._wait_for_job(sid, job["job_id"])
        map_a = self._assert_result(original, revision="V1", parent=None, area=670_000, reused=0, delta=None)
        confirmation(second["proposal_id"], status=400)

        missing_river = message(RIVER)
        self.assertEqual(missing_river["state"], "clarify")
        self.assertTrue(any("河流" == item for item in missing_river["needs"]))
        self.assertTrue(any("覆盖" in item for item in missing_river["needs"]))
        bound = {"bindings": {**bindings, "rivers": river_layer["id"]}}
        no_coverage = message(options=bound)
        self.assertEqual(no_coverage["state"], "clarify")
        self.assertEqual(no_coverage["needs"], ["确认河流数据覆盖研究区及完整缓冲范围"])
        revision = message(options={**bound, "river_coverage": True})
        self.assertEqual(revision["state"], "preview", revision)
        self.assertEqual((revision["plan"]["action"], revision["plan"]["parent"], revision["plan"]["river"],
                          revision["plan"]["working_crs"]), ("apply", "V1", 100, "EPSG:32650"))
        self.assertIn("河流中心线", revision["message"])
        self.assertNotIn("road", revision["plan"], "a river-only revision must not rewrite the inherited road condition")
        revised_job = confirmation(revision["proposal_id"])
        self.assertNotEqual(job["job_id"], revised_job["job_id"])
        revised = self._wait_for_job(sid, revised_job["job_id"])
        map_b = self._assert_result(revised, revision="V2", parent="V1", area=470_000, reused=7, delta=-200_000)
        self.assertNotEqual(map_a, map_b)
        confirmation(revision["proposal_id"], status=400)
        self.assertEqual({path: _sha(path) for path in protected}, source_before)
        self.assertEqual(set(project.parent.iterdir()), set(protected),
                         "temporary context and all outputs should be removed from the original project directory")
