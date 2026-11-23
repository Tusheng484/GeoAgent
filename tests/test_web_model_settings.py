"""Loopback-only tests for ephemeral and Windows-remembered browser model settings."""

from contextlib import ExitStack
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from time import monotonic
import unittest
from unittest.mock import patch

from geopilot.agent.providers import ProviderConfigError, configure_api_model
from geopilot.web import LocalAgent, MAX_MODEL_BODY, make_server


KEY = "fake-key--do-not-log--only-local"
BAD_KEY = "fake-invalid-key--do-not-echo"
PROBE = "In a fictional study area, select land with slope strictly below 15 degrees, within 500 metres of major roads, and exclude existing developed land."
RESULT = {"action": "init", "slope": 15.0, "road": 500.0, "exclude_built": True}
LAYERS = {
    "layers": [],
    "working_crs": "EPSG:32650",
    "suggestions": {},
}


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
                    plan = RESULT if mode != "bad-schema" else {"unknown": BAD_KEY}
                    response = {"choices": [{"finish_reason": "stop", "message": {
                        "role": "assistant", "content": json.dumps(plan),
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

    def _app(self):
        service = LocalAgent(self.workspace, qgis_root=self.qgis)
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
