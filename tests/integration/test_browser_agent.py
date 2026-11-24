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
        code, _, raw = self._request("POST", f"/api/v1/{action}", json.dumps(body).encode("utf-8"), headers)
        data = json.loads(raw)
        self.assertEqual(code, status, data)
        return data

    def _wait_for_job(self, sid, jid):
        query = urlencode({"session_id": sid, "job_id": jid})
        end = monotonic() + 240
        while monotonic() < end:
            row = self._get_json(f"/api/v1/job?{query}")
            if row["state"] != "running":
                self.assertEqual(row["state"], "succeeded", row.get("message"))
                return row["result"]
            sleep(0.25)
        self.fail("GeoPilot did not finish the local job")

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
                self._post("session", {"demo": True}, status=403, overrides=overrides)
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
