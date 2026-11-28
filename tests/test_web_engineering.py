import json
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

    def test_online_imagery_search_selects_catalog_ids_before_confirming(self):
        from geopilot.tools.imagery import Scene

        early = Scene("early", "2023-10-16T03:08:32Z", 1, 32650, {}, (114, 30, 115, 31))
        late = Scene("late", "2024-10-15T03:08:32Z", 2, 32650, {})
        form = self.send("搜索武汉东湖 2023 和 2024 年 10 月 Sentinel-2 影像，云量低于 20%，比较 NDWI/NDVI")
        self.assertEqual(form["state"], "clarify")
        fields = {field["key"]: field.get("value") for field in form["fields"]}
        self.assertEqual(fields["start_a"], "2023-10-01")
        self.assertEqual(fields["end_b"], "2024-10-31")
        with patch("geopilot.tools.imagery.search_imagery", side_effect=([early], [late])) as search:
            choice = self.send(options={"task_fields": fields})
        self.assertEqual(search.call_count, 2)
        self.assertEqual(choice["state"], "clarify")
        selected = {field["key"]: field.get("value") for field in choice["fields"]}
        with patch("geopilot.tools.imagery.prepare_imagery") as prepare:
            forged = self.send(options={"task_fields": {**selected, "scene_a": "external"}})
            self.assertEqual(forged["state"], "clarify")
            preview = self.send(options={"task_fields": selected})
            self.assertEqual(preview["state"], "preview")
            self.assertIn("early", preview["plan"]["details"]["A 期"])
            self.assertEqual(preview["plan"]["aoi"]["crs"], "EPSG:4326")
            session = self.agent.session(self.sid)
            self.assertEqual(preview["plan"]["aoi"]["bbox"], list(session.proposal["bbox"]))
            self.assertEqual(preview["plan"]["aoi"]["catalog_extents"], [{"period": "A", "bbox": [114, 30, 115, 31]}])
            with self.assertRaises(ValueError):
                self.agent.execute({"session_id": self.sid, "proposal_id": preview["proposal_id"], "confirmation": False})
            prepare.assert_not_called()

    def test_model_place_and_years_build_a_reviewable_plan_without_manual_inputs(self):
        from geopilot.agent.providers import ModelPlanner
        from geopilot.tools.imagery import Scene

        session = self.agent.session(self.sid)
        session.model_enabled = True
        session.planner = ModelPlanner(lambda _: '{"place":"武汉市东湖","years":[2024,2023],"month":10}')
        early = Scene("S2A_T50RKU_20231001T010000_L2A", "2023-10-01T01:00:00Z", 1, 32650, {})
        late = Scene("S2A_T50RKU_20241001T010000_L2A", "2024-10-01T01:00:00Z", 2, 32650, {})
        with patch("geopilot.tools.imagery.search_imagery", side_effect=([early], [late])) as search:
            result = self.send("看看武汉东湖 2023 年和 2024 年 10 月的植被变化")
        self.assertEqual(result["state"], "preview", result)
        self.assertEqual(search.call_args_list[0].args[1:3], ("2023-10-01", "2023-10-31"))
        self.assertEqual(search.call_args_list[1].args[1:3], ("2024-10-01", "2024-10-31"))
        self.assertIn(late.id, result["plan"]["details"]["B 期"])

    def test_year_only_comparison_does_not_query_until_scope_and_window_reviewed(self):
        from geopilot.agent.providers import ModelPlanner

        session = self.agent.session(self.sid)
        session.model_enabled = True
        session.planner = ModelPlanner(lambda _: '{"place":"武汉东湖","years":[2023,2024],"month":10}')
        with patch("geopilot.tools.imagery.search_imagery") as search:
            reply = self.send("比较武汉东湖 2023 和 2024 年的变化")
            self.assertEqual(reply["state"], "clarify")
            self.assertIn("不能由两景推断整年变化", reply["message"])
            origins = {field["key"]: field["origin"] for field in reply["fields"]}
            self.assertEqual(origins["start_a"], "候选同月窗口，待确认")
            self.assertEqual(origins["bbox"], "内置参考矩形，非实际湖界")
            self.assertIn("无法", self.send("比较武汉东湖 2023 和 2024 的年度统计")["message"])
            search.assert_not_called()

    def test_online_search_keeps_explicit_dates_resolution_and_cloud(self):
        from geopilot.agent.providers import ModelPlanner
        from geopilot.tools.imagery import Scene

        session = self.agent.session(self.sid)
        session.model_enabled = True
        session.planner = ModelPlanner(lambda _: (
            '{"bbox":[-122.167,47.638,-122.1645,47.64],"years":[2024],"month":7,"cloud":30}'
        ))
        scene = Scene("early", "2024-07-13T19:14:29Z", 2, 32610, {})
        with patch("geopilot.tools.imagery.search_imagery", return_value=[scene]) as search:
            response = self.send(
                "请搜索 WGS84 -122.1670, 47.6380, -122.1645, 47.6400 "
                "2024-07-12 至 2024-07-15 的公开 Sentinel-2 影像，"
                "场景云量不超过 35%，目标分辨率 20 米。"
            )

        self.assertEqual(response["state"], "preview", response)
        search.assert_called_once_with((-122.167, 47.638, -122.1645, 47.64), "2024-07-12", "2024-07-15", 35)
        self.assertEqual(session.proposal["resolution"], 20)
        with patch("geopilot.tools.imagery.search_imagery", return_value=[scene]) as search:
            response = self.send("把云量上限调整到 25%，其他条件保持不变。")
        self.assertEqual(response["state"], "preview", response)
        search.assert_called_once_with((-122.167, 47.638, -122.1645, 47.64), "2024-07-12", "2024-07-15", 25)
        self.assertEqual(session.proposal["resolution"], 20)

    def test_online_search_clarifies_invalid_conditions_before_catalog(self):
        from geopilot.agent.providers import ModelPlanner

        session = self.agent.session(self.sid)
        session.model_enabled = True
        session.planner = ModelPlanner(lambda _: '{"place":"武汉东湖","years":[2024],"month":10,"cloud":100}')
        prefix = "搜索武汉东湖公开 Sentinel-2 影像，"
        for detail, expected in (
            ("2024 年 10 月，云量不超过 150%。", "0–100"),
            ("2024 年 10 月，分辨率 5 米。", "10 米或 20 米"),
            ("2022、2023 和 2024 年 10 月。", "两个年份"),
            ("2024-02-30 至 2024-03-01。", "日期"),
        ):
            with self.subTest(detail=detail), patch("geopilot.tools.imagery.search_imagery") as search:
                response = self.send(prefix + detail)
                self.assertEqual(response["state"], "clarify", response)
                self.assertIn(expected, response["message"])
                self.assertNotIn("proposal_id", response)
                search.assert_not_called()

    def test_online_search_preserves_two_separately_specified_months(self):
        from geopilot.agent.providers import ModelPlanner
        from geopilot.tools.imagery import Scene

        session = self.agent.session(self.sid)
        session.model_enabled = True
        session.planner = ModelPlanner(lambda _: (
            '{"place":"武汉东湖","bbox":[114.34,30.52,114.44,30.59],"years":[2024],"month":7}'
        ))
        early = Scene("early", "2024-07-13T19:14:29Z", 2, 32610, {})
        late = Scene("late", "2024-08-29T19:07:49Z", 1, 32610, {})
        for prompt in ("搜索武汉东湖 Sentinel-2 影像，比较 2024 年 7 月和 2024 年 8 月。",
                       "搜索武汉东湖 Sentinel-2 影像，比较 2024 年 7 月和 8 月。",
                       "Search Sentinel-2 imagery over Wuhan East Lake for July and August 2024."):
            with self.subTest(prompt=prompt), patch("geopilot.tools.imagery.search_imagery",
                                                    side_effect=([early], [late])) as search:
                response = self.send(prompt)
                self.assertEqual(response["state"], "preview", response)
                self.assertEqual([call.args[1:3] for call in search.call_args_list],
                                 [("2024-07-01", "2024-07-31"), ("2024-08-01", "2024-08-31")])

    def test_unsupported_remote_method_does_not_fall_through_to_ndvi(self):
        response = self.send("用 NDVI 自动提取城市扩张")
        self.assertEqual(response["state"], "clarify")
        self.assertNotIn("proposal_id", response)
        quoted_destination = self.send("比较两期 NDVI 并回写到「地块」")
        self.assertIn("源图层只读", quoted_destination["message"])
        self.assertNotIn("fields", quoted_destination)

    def test_area_question_has_verified_facts_without_model(self):
        reply = self.send("UTM 和高斯-克吕格是等积投影吗？QGIS 的 $area 和 area($geometry) 有什么区别？")
        self.assertEqual(reply["state"], "guide")
        answer = reply["message"]
        for expected in ("UTM 和高斯-克吕格", "等角", "Albers", "项目椭球", "面积单位", "未设椭球", "几何自身 CRS"):
            self.assertIn(expected, answer)
        self.assertNotIn("proposal_id", reply)
        self.assertIn("conformal Transverse Mercator", self.send("What is Gauss–Krüger?")["message"])
        combined = self.send("计算活动图层的面积，并解释 QGIS $area 和 area($geometry) 的区别？")
        self.assertEqual(combined["action"], "project")

    def test_angular_coordinates_area_question_has_a_bilingual_reference(self):
        english = self.send("Why can't I calculate square metres directly from EPSG:4326 coordinates?")
        self.assertEqual(english["state"], "guide")
        self.assertIn("angular", english["message"])
        self.assertIn("ellipsoidal", english["message"])
        chinese = self.send("为什么不能直接用 EPSG:4326 的经纬度计算平方米面积？")
        self.assertIn("米制投影", chinese["message"])

    def test_project_description_uses_observed_raster_and_vector_metadata(self):
        session = self.agent.session(self.sid)
        session.project = self.root / "project.qgz"
        session.inventory = {
            "working_crs": "EPSG:32610",
            "working_crs_metre": True,
            "layers": [
                {"label": "parcels", "geometry": "polygon", "crs": "EPSG:32610", "fields": ["PIN"]},
                {"label": "scene_a", "geometry": "raster", "crs": "EPSG:32610", "band_count": 2,
                 "pixel_size": [10.0, 10.0], "size": [28, 28], "acquisition_date": "2024-07-13",
                 "spectral_bands": {"B04": 1, "B08": 2}},
            ],
        }
        session.proposal = {"id": "pending"}
        for prompt in ("请描述一下这个数据的特征。", "解释一下这个工程里的图层。", "Describe the project layers."):
            with self.subTest(prompt=prompt):
                reply = self.send(prompt)
                self.assertEqual(reply.get("action"), "layers", reply)
                self.assertEqual(reply.get("pending_proposal_id"), "pending")
                for fact in ("EPSG:32610", "parcels", "PIN", "scene_a", "2024-07-13", "B04", "B08", "10"):
                    self.assertIn(fact, reply["message"])

    def test_interpretation_of_absent_result_preserves_the_pending_plan(self):
        session = self.agent.session(self.sid)
        session.proposal = {"id": "pending"}
        for prompt in ("Please interpret the NDVI result from this project.", "解释刚才的 NDVI 结果。"):
            with self.subTest(prompt=prompt):
                reply = self.send(prompt)
                self.assertEqual(reply["state"], "guide")
                self.assertTrue("no completed result" in reply["message"] or "还没有已完成的成果" in reply["message"])
                self.assertEqual(reply.get("pending_proposal_id"), "pending")
                self.assertEqual(session.proposal["id"], "pending")

    def test_last_result_survives_provider_failure_and_can_be_explained_again(self):
        from geopilot.agent.providers import ModelPlanner, OpenAIModelBackend, configure_api_model
        from geopilot.agent.model_intent import ModelIntentError

        session = self.agent.session(self.sid)
        config = configure_api_model("https://example.test", "mock", "secret-value")
        requests = []

        def transport(_, payload):
            requests.append(json.loads(payload))
            if len(requests) == 1:
                raise ModelIntentError("模型接口返回 HTTP 429")
            return json.dumps({"choices": [{"finish_reason": "stop", "message": {
                "role": "assistant", "content": '{"metrics":["metric_01"]}',
            }}]}).encode()

        session.model_enabled = True
        session.planner = ModelPlanner(OpenAIModelBackend(config, transport), forbidden_text=("secret-value",))
        result = {"task": "ndvi_change", "quality": {"common_valid_pixels": 12, "pixel_count": 16},
                  "artifacts": [{"path": str(self.root / "private.tif")}]}
        with patch.object(self.agent, "_execute_engineering", return_value=(result, "共同有效观测 12/16 像元。")):
            self.agent._run(session, "job", None, {"task": "ndvi_change", "workflow": object()})
        completed = self.agent.job(self.sid, "job")
        self.assertEqual(completed["state"], "succeeded")
        self.assertFalse(requests)
        with self.assertLogs("geopilot.web", level="WARNING") as logs:
            fallback = self.send("解释上次结果")
        self.assertIn("http_status=429", logs.output[0])
        self.assertNotIn("secret-value", logs.output[0])
        self.assertEqual(fallback["result"], result)
        self.assertIn("12/16", fallback["message"])
        self.assertNotIn("assistant_note", fallback)
        self.assertEqual(fallback["starters"][0]["prompt"], "解释上次结果")
        retry = self.send("解释上次结果")
        self.assertEqual(retry["interpretation_status"], "verified_metrics")
        self.assertIn("12 / 16", retry["assistant_note"])
        payload = requests[-1]
        self.assertEqual(payload["response_format"], {"type": "json_object"})
        self.assertIn("JSON", payload["messages"][0]["content"])
        sent = payload["messages"][1]["content"]
        self.assertNotIn("private.tif", sent)
        self.assertEqual(json.loads(sent)["outcome"]["result"]["quality"]["common_valid_pixels"], 12)

    def test_execution_failure_preserves_result_and_requires_a_fresh_plan(self):
        session = self.agent.session(self.sid)
        session.last_result = {"result": {"metrics": {"面积": 30}}, "message": "上次结果"}
        original = session.last_result
        for exc, code, action in (
            (ValueError("输入自载入后已变更"), "stale", "project"),
            (TimeoutError("timed out"), "temporary", "replan"),
            (PermissionError("Access is denied"), "environment", "project"),
            (ValueError("invalid geometry"), "analysis", "replan"),
        ):
            with self.subTest(code=code), patch.object(self.agent, "_execute_engineering", side_effect=exc):
                session.busy = True
                self.agent._run(session, "failed", None, {"task": "ndvi_change", "workflow": object()})
                result = self.agent.job(self.sid, "failed")
                self.assertEqual(result["state"], "failed")
                self.assertEqual((result["recovery"]["code"], result["recovery"]["action"]), (code, action))
                self.assertIs(session.last_result, original)
                self.assertFalse(session.busy)
                self.assertIsNone(session.proposal)

    def test_model_cannot_replace_an_area_number_with_prose_or_unknown_reference(self):
        from geopilot.agent.providers import ModelPlanner

        session = self.agent.session(self.sid)
        session.model_enabled = True
        session.last_result = {"result": {"task": "vector_plan", "metrics": {"area · 面积（m²）": 900_000}},
                               "message": "统计面积为 900,000 m²。"}
        for response in ({"answer": "统计面积为 800000 平方米"}, {"metrics": ["metric_99"]},
                         {"metrics": ["metric_01"], "answer": "800000"}):
            session.planner = ModelPlanner(lambda _: json.dumps(response))
            with self.assertLogs("geopilot.web", level="WARNING"):
                reply = self.send("解释上次结果")
            self.assertEqual(reply["interpretation_status"], "local_fallback")
            self.assertIn("900,000", reply["message"])
            self.assertNotIn("800000", repr(reply))
        session.planner = ModelPlanner(lambda _: '{"metrics":["metric_01"]}')
        reply = self.send("解释上次结果")
        self.assertIn("900,000", reply["assistant_note"])

    def test_model_participates_in_form_and_cancel_replies_without_seeing_form_values(self):
        from geopilot.agent.providers import ModelPlanner

        requests = []

        def model(messages):
            self.assertIn("Output JSON.", messages[0]["content"])
            request = json.loads(messages[1]["content"])
            requests.append(request)
            return json.dumps({"answer": "这是根据当前状态给出的说明。"})

        session = self.agent.session(self.sid)
        session.model_enabled = True
        session.planner = ModelPlanner(model)
        form = self.send("比较两期 NDVI 变化")
        self.assertEqual(form["assistant_note"], "这是根据当前状态给出的说明。")
        private_path = str(self.root / "private.tif")
        edit = self.send(options={"task_fields": {"path_a": private_path}})
        self.assertIn("assistant_note", edit)
        cancelled = self.send("取消")
        self.assertEqual(cancelled["action"], "cancel")
        self.assertIn("assistant_note", cancelled)
        self.assertEqual([r["outcome"]["state"] for r in requests], ["clarify", "clarify", "guide"])
        self.assertNotIn("private.tif", json.dumps(requests))

    def test_model_can_resolve_urban_growth_context_without_overriding_an_explicit_negation(self):
        from geopilot.agent.providers import ModelPlanner

        session = self.agent.session(self.sid)
        session.model_enabled = True
        clause = "只比较两期 NDVI"

        def model(messages):
            request = json.loads(messages[1]["content"])
            return json.dumps({"request": clause} if "review_reason" in request else {"answer": "请核对影像掩膜。"})

        session.planner = ModelPlanner(model)
        self.assertEqual(self.send("先不做城市扩张提取，" + clause)["task"], "ndvi_change")
        clause = "不要比较两期 NDVI"
        declined = self.send("城市扩张提取先搁置，" + clause)
        self.assertNotIn("task", declined)
        self.assertNotIn("proposal_id", declined)
        clause = "比较两期 NDVI 可以吗"
        question = self.send("我在调研城市扩张，" + clause + "？")
        self.assertNotIn("task", question)
        self.assertNotIn("proposal_id", question)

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
