"""Loopback-only tests for ephemeral and Windows-remembered browser model settings."""

from contextlib import ExitStack
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
from time import monotonic
import unittest
from unittest.mock import patch

from geopilot.agent.dialogue import Dialogue
from geopilot.agent.providers import ProviderConfigError, configure_api_model
from geopilot.cli import main
from geopilot.web import LocalAgent, MAX_MODEL_BODY, make_server


KEY = "fake-key--do-not-log--only-local"
BAD_KEY = "fake-invalid-key--do-not-echo"
PROBE = "In a fictional study area, select land with slope strictly below 15 degrees, within 500 metres of major roads, and exclude existing developed land."
INIT_TEXT = "在研究区内找出坡度小于15度、距主要道路500米以内且排除现有建设用地的区域。"
REVISION_TEXT = "再排除距离河流100米以内的区域"
RESULT = {"action": "init", "slope": 15.0, "road": 500.0, "exclude_built": True}
LAYERS = {
    "layers": [],
    "working_crs": "EPSG:32650",
    "suggestions": {},
}


class WebWorkspaceTests(unittest.TestCase):
    def test_default_outputs_and_existing_model_location(self):
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            launcher, home = root / "agent", root / "home"
            launcher.mkdir()
            home.mkdir()
            custom = root / "custom-workspace"
            with (
                patch("geopilot.web.Path.cwd", return_value=launcher),
                patch("geopilot.web.Path.home", return_value=home),
                patch("geopilot.web.make_server") as server,
                patch("builtins.print"),
            ):
                server.return_value.__enter__.return_value.serve_forever.side_effect = KeyboardInterrupt
                for arguments, expected_workspace, expected_profile in (
                    ([], launcher / "outputs", home / "gp-agent" / ".model-profile"),
                    (["--workspace", str(custom)], custom, custom / ".model-profile"),
                ):
                    with self.subTest(arguments=arguments):
                        self.assertEqual(main(["serve", *arguments]), 0)
                        agent = server.call_args.args[1]
                        self.assertEqual(agent.workspace, expected_workspace)
                        self.assertTrue(agent.workspace.is_dir())
                        self.assertEqual(agent._model_store.directory, expected_profile)


class ModelSettingsTests(unittest.TestCase):
    def setUp(self):
        context = self.enterContext(ExitStack())
        self.directory = Path(context.enter_context(TemporaryDirectory())).resolve()
        self.qgis = self.directory / "qgis"
        self.qgis.mkdir()
        self.project = self.directory / "sample.qgz"
        self.project.touch()
        self.upstream = []

        calls = self.upstream

        class ProviderHandler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                auth = self.headers.get("Authorization")
                calls.append((self.path, auth, payload))
                mode = payload["model"]
                status = 200
                if auth == f"Bearer {BAD_KEY}":
                    status = 401
                if mode == "missing-model":
                    status = 404
                if status != 200:
                    response = {"error": f"Upstream raw response must not escape: {BAD_KEY}"}
                else:
                    if "response_format" not in payload:
                        content = "OK"
                    else:
                        turn = json.loads(payload["messages"][1]["content"])
                        if mode == "bad-schema":
                            plan = {"unknown": BAD_KEY}
                        elif "verified_metrics" in turn and mode != "outcome-unavailable":
                            plan = {"metrics": ["metric_01"]}
                        elif "outcome" in turn:
                            plan = {"answer": "请核对两期影像和波段。"}
                        elif turn["has_baseline"]:
                            plan = {"action": "apply", "river": 100}
                        else:
                            plan = RESULT
                        content = json.dumps(plan)
                    response = {"choices": [{"finish_reason": "stop", "message": {
                        "role": "assistant", "content": content,
                    }}]}
                raw = json.dumps(response).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        provider = self._serve(ThreadingHTTPServer(("127.0.0.1", 0), ProviderHandler))
        self.endpoint = f"http://127.0.0.1:{provider.server_port}/v1"
        context.enter_context(patch("geopilot.web.ProcessingBackend.versions",
                                  return_value={"qgis_processing": "Synthetic QGIS"}))
        context.enter_context(patch("geopilot.agent.project_source.inspect_source", return_value=LAYERS))
        self.workspace = self.directory / "work"
        self.service, self.server = self._app()

    def _serve(self, server):
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.shutdown)
        return server

    def _app(self, *, model="rules"):
        service = LocalAgent(self.workspace, qgis_root=self.qgis, model=model)
        self.addCleanup(service.close)
        return service, self._serve(make_server(0, service))

    def request(self, path, body=None, *, server=None, headers=None, status=200, raw=None):
        server = server or self.server
        origin = f"http://127.0.0.1:{server.server_port}"
        connection = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        if body is None and raw is None:
            method, payload, overrides = "GET", None, {}
        else:
            method = "POST"
            payload = raw if raw is not None else json.dumps(body).encode("utf-8")
            overrides = {"Origin": origin, "Content-Type": "application/json",
                         "X-GeoPilot-Token": self.service.token if server is self.server else
                         self.request("/health", server=server)["token"]}
        overrides.update(headers or {})
        try:
            connection.request(method, "/api/v1" + path, body=payload, headers=overrides)
            with connection.getresponse() as response:
                data = json.loads(response.read())
                self.assertEqual(response.status, status, data)
                self.assertEqual(response.getheader("Cache-Control"), "no-store")
                self.assertNotIn(KEY, json.dumps(data))
                self.assertNotIn(BAD_KEY, json.dumps(data))
                return data
        finally:
            connection.close()

    def test_planning_and_metric_interpretation_are_tested_separately(self):
        for mode, expected in (("demo", "passed"), ("outcome-unavailable", "unavailable")):
            result = self.request("/model/test", {"endpoint": self.endpoint, "model": mode,
                                                   "api_key": KEY, "check_interpretation": True})
            self.assertTrue(result["ok"])
            self.assertEqual(result["interpretation"], expected)
            self.assertIn("config_id", result)
            plan, outcome = [json.loads(row[2]["messages"][1]["content"]) for row in self.upstream[-2:]]
            self.assertEqual(plan["user_turns"], [PROBE])
            self.assertEqual(outcome["verified_metrics"], {"metric_01": "面积（m²）"})

    def test_successful_probe_only_and_single_use(self):
        self.assertEqual(self.upstream, [])
        health = self.request("/health")
        self.assertEqual(health["startup_model"], "rules")
        self.assertIsNone(health["saved_api"])
        self.assertNotIn(self.endpoint, json.dumps(health))
        self.assertEqual(tuple(self.workspace.iterdir()), ())
        settings = self.request("/model/test", {"endpoint": self.endpoint, "model": "demo", "api_key": KEY})
        config_id = settings["config_id"]
        self.assertEqual(settings, {"ok": True, "config_id": config_id, "expires_in": 600})
        self.assertEqual(len(config_id), 43)
        path, auth, payload = self.upstream[0]
        self.assertEqual((path, auth), ("/v1/chat/completions", f"Bearer {KEY}"))
        self.assertEqual(json.loads(payload["messages"][1]["content"]),
                         {"has_baseline": False, "user_turns": [PROBE]})
        self.assertNotIn(KEY, json.dumps(payload))
        self.assertNotIn(config_id, json.dumps(self.request("/health")))
        self.assertEqual(tuple(self.workspace.iterdir()), ())
        self.assertFalse(self.service.sessions)

        self.request("/session", {"model": "api", "config_id": config_id,
                                  "project": str(self.directory / "missing.qgz")}, status=400)
        created = self.request("/session", {"model": "api", "config_id": config_id,
                                            "project": str(self.project)})
        self.assertEqual(created["model_mode"], "api")
        self.assertEqual(len(self.upstream), 1)
        self.assertFalse(self.service.session(created["session_id"]).jobs)
        self.request("/session", {"model": "api", "config_id": config_id,
                                  "project": str(self.project)}, status=400)
        self.assertEqual(len(self.upstream), 1)

    def test_startup_api_base_url_supports_reviewable_initial_and_revised_plans(self):
        bindings = {"study_area": "study", "roads": "roads", "dem": "dem",
                    "built_up": "development", "rivers": "river"}
        geometries = {"study": "polygon", "roads": "line", "dem": "raster",
                      "development": "polygon", "river": "line"}
        inventory = {**LAYERS, "suggestions": bindings, "layers": [
            {"id": name, "label": name, "geometry": geometry, "fields": ["class"], "problem": None}
            for name, geometry in geometries.items()
        ]}
        with patch.dict(os.environ, {"GEOPILOT_MODEL_ENDPOINT": self.endpoint + "/",
                                     "GEOPILOT_MODEL_NAME": "qwen-flash", "GEOPILOT_MODEL_API_KEY": KEY}), \
             patch("geopilot.agent.project_source.inspect_source", return_value=inventory):
            service, server = self._app(model="api")
            created = self.request("/session", {"model": "startup", "project": str(self.project)}, server=server)
        self.assertEqual(self.upstream, [])
        sid = created["session_id"]
        options = {"bindings": bindings, "dem_metres": True, "road_class_field": "class",
                   "primary_road_classes": ["primary"], "tolerance_m2": 0.01, "tolerance_source": "synthetic"}
        api_text = "做一个选址分析：坡面倾斜角达到15度就剔除，主干道的直线搜索半径封顶500米，保留尚未建设的地块。"
        self.assertIn("question", Dialogue().propose(api_text, has_baseline=False))
        initial = self.request("/message", {"session_id": sid, "text": api_text, "options": options}, server=server)
        self.assertEqual(initial["state"], "preview")
        self.assertEqual({field: initial["plan"][field] for field in RESULT}, RESULT)
        session = service.session(sid)
        # Seed a validated baseline to exercise the revision path without running QGIS.
        session.baseline = {"revision": "V1"}
        session.accepted_options = options
        revision = self.request("/message", {"session_id": sid, "text": REVISION_TEXT,
                                            "options": {"river_coverage": True}}, server=server)
        self.assertEqual(revision["state"], "preview")
        self.assertEqual((revision["plan"]["parent"], revision["plan"]["river"]), ("V1", 100))
        self.assertNotIn("road", revision["plan"])
        self.assertFalse(session.jobs)
        self.assertEqual(len(self.upstream), 2)
        for (path, auth, payload), text, baseline in zip(self.upstream, (api_text, REVISION_TEXT), (False, True)):
            self.assertEqual((path, auth), ("/v1/chat/completions", f"Bearer {KEY}"))
            self.assertEqual(payload["model"], "qwen-flash")
            self.assertEqual(json.loads(payload["messages"][1]["content"]),
                             {"has_baseline": baseline, "user_turns": [text]})
        remote = self.request("/message", {"session_id": sid, "text": "比较两期 NDVI 变化"}, server=server)
        self.assertEqual((remote["task"], remote["state"]), ("ndvi_change", "clarify"))
        self.assertEqual(remote["assistant_note"], "请核对两期影像和波段。")
        self.assertEqual(len(self.upstream), 3)
        turn = json.loads(self.upstream[-1][2]["messages"][1]["content"])
        self.assertEqual(turn["outcome"]["task"], "ndvi_change")

    def test_api_verification_script(self):
        script = Path(__file__).resolve().parents[1] / "scripts" / "verify_model_api.py"
        env = {**os.environ, "GEOPILOT_MODEL_API_KEY": KEY, "PYTHONUTF8": "1"}
        checked = subprocess.run([sys.executable, "-B", str(script), "--endpoint", self.endpoint,
                                  "--model", "qwen-flash"], env=env, capture_output=True,
                                 encoding="utf-8", timeout=10)
        self.assertEqual(checked.returncode, 0, checked.stderr or checked.stdout)
        self.assertEqual(checked.stdout.count("[PASS]"), 5)
        self.assertEqual(len(self.upstream), 5)
        for _, _, payload in self.upstream[-2:]:
            self.assertEqual(payload["response_format"], {"type": "json_object"})
            self.assertIn("JSON", payload["messages"][0]["content"])
        self.assertNotIn(KEY, checked.stdout + checked.stderr)

    def test_whu_verification_requires_the_documented_key(self):
        script = Path(__file__).resolve().parents[1] / "scripts" / "verify_model_api.py"
        env = {**os.environ, "GEOPILOT_MODEL_API_KEY": KEY, "PYTHONUTF8": "1"}
        env.pop("WHU_API_KEY", None)
        checked = subprocess.run([sys.executable, "-B", str(script), "--whu"], env=env, stdin=subprocess.DEVNULL,
                                 capture_output=True, encoding="utf-8", timeout=10)
        self.assertEqual(checked.returncode, 1, checked.stderr or checked.stdout)
        self.assertIn("WHU_API_KEY", checked.stdout)
        self.assertNotIn(KEY, checked.stdout + checked.stderr)

    def test_wrong_origin_bad_status_invalid_response_and_size_are_safe(self):
        valid = {"endpoint": self.endpoint, "model": "demo", "api_key": KEY}
        for headers in ({"Origin": "https://elsewhere.invalid"}, {"Host": "wrong.invalid"},
                        {"X-GeoPilot-Token": "wrong-token"}, {"Sec-Fetch-Site": "cross-site"}):
            # Rejection must happen on headers alone, without looking at a body.
            self.request("/model/test", raw=b"", headers=headers, status=403)
        self.request("/model/test", raw=b"", headers={"Content-Length": str(MAX_MODEL_BODY + 1)}, status=400)
        self.request("/model/test", raw=b'{"endpoint":"bad","endpoint":"repeated"}', status=400)
        self.request("/model/test", {**valid, "project": str(self.project)}, status=400)
        self.assertEqual(self.upstream, [])
        auth = self.request("/model/test", {**valid, "api_key": BAD_KEY}, status=400)
        self.assertIn("认证失败", auth["error"])
        missing = self.request("/model/test", {**valid, "model": "missing-model"}, status=400)
        self.assertIn("模型名称", missing["error"])
        invalid = self.request("/model/test", {**valid, "model": "bad-schema"}, status=400)
        self.assertIn("不支持", invalid["error"])
        self.assertFalse(self.service._tested_models)
        self.assertFalse(self.service.sessions)

    def test_expiration_and_limit(self):
        with patch("geopilot.web.MAX_MODEL_TEST_CONFIGS", 2):
            valid = {"endpoint": self.endpoint, "model": "demo", "api_key": KEY}
            ids = [self.request("/model/test", valid)["config_id"] for _ in range(3)]
            self.assertEqual(tuple(self.service._tested_models), tuple(ids[1:]))
            self.service._tested_models[ids[1]].expires_at = monotonic() - 1
            old = self.request("/session", {"model": "api", "config_id": ids[1],
                                            "project": str(self.project)}, status=400)
            self.assertIn("过期", old["error"])
            self.assertNotIn(ids[1], self.service._tested_models)

    def test_remember_restart_chat_and_forget(self):
        initial = self.request("/health")
        if not initial["remember_available"]:
            self.skipTest("Windows user-bound secure storage is required")
        settings = self.request("/model/test", {"endpoint": self.endpoint, "model": "demo", "api_key": KEY})
        saved = self.request("/model/save", {"config_id": settings["config_id"]})
        self.assertEqual(saved["saved_api"], {"endpoint": self.endpoint + "/chat/completions", "model": "demo"})
        self.assertEqual(len(self.upstream), 1)
        self.request("/model/save", {"config_id": settings["config_id"]}, status=400)
        files = [p for p in self.workspace.rglob("*") if p.is_file()]
        self.assertEqual(len(files), 1)
        self.assertNotIn(KEY.encode(), files[0].read_bytes())
        self.assertNotIn(KEY.encode("utf-16le"), files[0].read_bytes())

        second, server = self._app()
        self.assertEqual(self.request("/health", server=server)["saved_api"], saved["saved_api"])
        self.assertEqual(len(self.upstream), 1)
        created = self.request("/session", {"model": "saved", "project": str(self.project)}, server=server)
        self.assertEqual(created["model_mode"], "saved")
        self.assertEqual(len(self.upstream), 1)

        sid = created["session_id"]
        message = {"session_id": sid, "text": "Please select slope strictly under 15 degrees within 500 metres of major roads excluding built-up land."}
        outcome = self.request("/message", message, server=server)
        self.assertEqual(outcome["state"], "clarify")  # Synthetic intake intentionally has no bindings.
        self.assertFalse(second.session(sid).jobs)
        self.assertEqual(len(self.upstream), 2)
        self.assertEqual(len(self.upstream[-1][2]["messages"]), 2)
        self.assertNotIn(str(self.project), json.dumps(self.upstream[-1][2]))
        self.assertEqual(self.request("/model/forget", {}, server=server)["saved_api"], None)
        self.request("/message", message, status=400, server=server)
        self.assertEqual(len(self.upstream), 2)
        self.assertIsNone(self.request("/health", server=server)["saved_api"])
        self.assertFalse(files[0].exists())
        self.request("/session", {"model": "saved", "project": str(self.project)}, status=400, server=server)

    def test_manual_project_without_tolerance_returns_clarification(self):
        selected = {
            "study_area": "study", "roads": "roads", "dem": "dem", "built_up": "development",
        }
        geometries = {"study": "polygon", "roads": "line", "dem": "raster", "development": "polygon"}
        inventory = {
            **LAYERS, "suggestions": selected,
            "layers": [{"id": name, "label": name, "geometry": geometry, "fields": ["class"], "problem": None}
                       for name, geometry in geometries.items()],
        }
        with patch("geopilot.agent.project_source.inspect_source", return_value=inventory):
            created = self.request("/session", {"model": "rules", "project": str(self.project)})
        result = self.request("/message", {
            "session_id": created["session_id"],
            "text": "在研究区内找出坡度小于15°、距离主要道路500米以内且排除现有建设用地的区域。",
            "options": {"bindings": selected, "dem_metres": True, "road_class_field": "class",
                        "primary_road_classes": ["primary"], "tolerance_source": "synthetic"},
        })
        self.assertEqual(result["state"], "clarify")
        self.assertIn("填写面积检核容差（平方米）", result["needs"])

    def test_endpoint_normalization_and_safe_validation(self):
        for base, target in (("https://example.invalid", "https://example.invalid/v1/chat/completions"),
                             (self.endpoint + "/", self.endpoint + "/chat/completions"),
                             (self.endpoint + "/chat/completions", self.endpoint + "/chat/completions")):
            self.assertEqual(configure_api_model(base, "demo", "").endpoint, target)
        for bad in ("http://example.invalid/v1", "https://username:password@example.invalid/",
                    "https://example.invalid/v1?api_key=xyz", "https://example.invalid#token",
                    "https://example.invalid/" + KEY):
            with self.subTest(bad=bad), self.assertRaises(ProviderConfigError):
                configure_api_model(bad, "demo", KEY)


if __name__ == "__main__":
    unittest.main()
