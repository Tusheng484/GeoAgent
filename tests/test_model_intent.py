from dataclasses import replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from geopilot.agent.model_intent import (
    ConfirmedRoadClassification,
    IntentClarification,
    IntentModelConfig,
    ModelIntentError,
    OpenAICompatibleIntentAdapter,
    post_chat_completions,
)
from geopilot.agent.planner import ProjectContext, plan_suitability
from geopilot.domain.workflow import Dataset


CONFIG = IntentModelConfig("https://model.example/v1/chat/completions", "offline-fixture", "fake-test-token")
QUESTION = "在研究区内找出坡度小于15°、距离主要道路500米以内且排除现有建设用地的区域。"
PARAPHRASE = "别选已经建设的地块，只看研究区内离主干道不超过半公里、坡度不到十五度的地方。"
CLASSIFICATION = ConfirmedRoadClassification("roads_main", "kind", ("primary", "trunk"))
INTENT = {
    "task": "suitability",
    "slope_max_degrees_exclusive": 15,
    "roads_within_m": 500,
    "road_class_field": "kind",
    "primary_road_classes": ["primary", "trunk"],
    "exclude_existing_development": True,
}


def context(*, missing=None, extra=()):
    datasets = (
        Dataset("scope", "polygon", "private-asset-version", Path("C:/private/scope.gpkg"), "EPSG:32650", "study_area",
                ("private_unused_field",)),
        Dataset("roads_main", "line", "private-asset-version", Path("C:/private/roads.gpkg"), "EPSG:32650", "roads",
                ("kind", "name", "invalid;expression")),
        Dataset("elevation", "raster", "private-asset-version", Path("C:/private/dem.tif"), "EPSG:32650", "dem",
                vertical_unit="m", nodata=-98765),
        Dataset("existing", "polygon", "private-asset-version", Path("C:/private/existing.gpkg"), "EPSG:32650",
                "built_up"),
    )
    return ProjectContext(tuple(item for item in datasets if item.role != missing) + extra,
                          "EPSG:32650", Path("C:/private"))


def reply_content(content, *, finish_reason="stop", **message_metadata):
    return json.dumps({
        "choices": [{
            "message": {"role": "assistant", "content": content, **message_metadata},
            "finish_reason": finish_reason,
        }]
    }).encode("utf-8")


class MockTransport:
    def __init__(self, response):
        self.response = response if type(response) is bytes else reply_content(json.dumps(response))
        self.requests = []

    def __call__(self, config, request):
        self.requests.append((config, request))
        return self.response


class ModelIntentTests(unittest.TestCase):
    def adapter(self, response):
        transport = MockTransport(response)
        return OpenAICompatibleIntentAdapter(CONFIG, transport=transport), transport

    def test_chinese_intent_and_paraphrase_have_same_typed_result(self):
        adapter, transport = self.adapter(INTENT)
        project = context()
        first = adapter.interpret(QUESTION, project, road_classification=CLASSIFICATION)
        second = adapter.interpret(PARAPHRASE, project, road_classification=CLASSIFICATION)
        self.assertEqual(first, second)
        self.assertEqual((15, 500), (first.slope_max_degrees_exclusive, first.roads_within_m))
        self.assertEqual(("primary", "trunk"), first.primary_road_classes)
        self.assertEqual(
            {"study_area": "scope", "roads": "roads_main", "dem": "elevation", "built_up": "existing"},
            dict(first.bindings),
        )
        for (config, body), expected_question in zip(transport.requests, (QUESTION, PARAPHRASE), strict=True):
            self.assertIs(config, CONFIG)
            request = json.loads(body)
            self.assertEqual({"type": "json_object"}, request["response_format"])
            self.assertIs(request["stream"], False)
            user_data = json.loads(request["messages"][1]["content"])
            self.assertEqual(expected_question, user_data["question"])
            self.assertEqual({
                "dataset_id": "roads_main", "field": "kind", "classes": ["primary", "trunk"],
            }, user_data["confirmed_road_classification"])
            self.assertEqual(
                {"id": "roads_main", "geometry": "line", "role": "roads", "fields": ["kind", "name"]},
                next(layer for layer in user_data["layers"] if layer["role"] == "roads"),
            )
            for value in ("C:/private", ".gpkg", "EPSG:32650", "-98765", "private-asset-version",
                          "private_unused_field", "invalid;expression", CONFIG.api_key):
                self.assertNotIn(value, body.decode("utf-8"))
        self.assertNotIn(CONFIG.api_key, repr(CONFIG))

    def test_adapter_results_compile_to_identical_suitability_workflows(self):
        adapter, _ = self.adapter(INTENT)
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            project = context()
            datasets = []
            for dataset in project.datasets:
                path = root / dataset.path.name
                path.write_bytes(b"planner-only fixture")
                datasets.append(replace(dataset, path=path))
            project = replace(project, datasets=tuple(datasets), source_root=root)
            workflows = [
                plan_suitability(adapter.interpret(question, project, road_classification=CLASSIFICATION), project)
                for question in (QUESTION, PARAPHRASE)
            ]
            self.assertEqual(*workflows)
            operations = {node.operation: node for node in workflows[0].topological_order()}
            self.assertEqual({"distance_m": 500}, dict(operations["buffer"].parameters))
            self.assertEqual({"max_degrees_exclusive": 15}, dict(operations["slope_mask_to_polygons"].parameters))

    def test_missing_and_ambiguous_layers_are_reported_without_a_request(self):
        adapter, transport = self.adapter(INTENT)
        with self.assertRaisesRegex(IntentClarification, "缺少DEM") as error:
            adapter.interpret(QUESTION, context(missing="dem"), road_classification=CLASSIFICATION)
        self.assertEqual(("dem",), error.exception.issues)
        extra_road = Dataset("roads_alt", "line", "v1", role="roads", fields=("kind",))
        project = context(extra=(extra_road,))
        with self.assertRaisesRegex(IntentClarification, "roads_alt、roads_main") as error:
            adapter.interpret(QUESTION, project, road_classification=CLASSIFICATION)
        self.assertEqual(("roads",), error.exception.issues)
        self.assertFalse(transport.requests)

        intent = adapter.interpret("道路使用roads_main。" + QUESTION, project, road_classification=CLASSIFICATION)
        self.assertEqual("roads_main", dict(intent.bindings)["roads"])
        self.assertNotIn(b"roads_alt", transport.requests[0][1])

    def test_missing_parameters_return_precise_issues_in_chinese(self):
        for response in ({"clarify": ["roads_within_m", "slope_max_degrees_exclusive"]},
                         {key: value for key, value in INTENT.items() if key != "roads_within_m"}):
            with self.subTest(response=response):
                adapter, _ = self.adapter(response)
                with self.assertRaisesRegex(IntentClarification, "最大距离和单位") as error:
                    adapter.interpret("在主要道路附近找坡缓的未建设地块。", context(),
                                      road_classification=CLASSIFICATION)
                self.assertIn("roads_within_m", error.exception.issues)
        adapter, _ = self.adapter({"clarify": ["unsupported"]})
        with self.assertRaisesRegex(IntentClarification, "只支持初版选址"):
            adapter.interpret(QUESTION + "再排除河流周边。", context(), road_classification=CLASSIFICATION)

    def test_model_cannot_guess_classification_or_bind_an_unlisted_id(self):
        adapter, _ = self.adapter(INTENT)
        with self.assertRaisesRegex(IntentClarification, "道路分类字段"):
            adapter.interpret(QUESTION, context())
        intent = adapter.interpret("主要道路为 kind 字段中的 primary 和 trunk。" + QUESTION, context())
        self.assertEqual(("primary", "trunk"), intent.primary_road_classes)
        with self.assertRaises(IntentClarification):
            adapter.interpret("主要道路为 kind 字段中的 aprimary 和 trunk。" + QUESTION, context())

        wrong_class, _ = self.adapter({**INTENT, "primary_road_classes": ["secondary"]})
        with self.assertRaisesRegex(IntentClarification, "道路分类字段"):
            wrong_class.interpret(QUESTION, context(), road_classification=CLASSIFICATION)
        wrong_binding, _ = self.adapter({**INTENT, "bindings": {"roads": "made_up"}})
        with self.assertRaisesRegex(IntentClarification, "roads_main") as error:
            wrong_binding.interpret(QUESTION, context(), road_classification=CLASSIFICATION)
        self.assertNotIn("made_up", str(error.exception))

    def test_model_cannot_return_invalid_values_or_operations(self):
        for response in (
            {**INTENT, "algorithm": "native:delete"},
            {**INTENT, "roads_within_m": "500"},
            {**INTENT, "slope_max_degrees_exclusive": True},
            {**INTENT, "slope_max_degrees_exclusive": float("nan")},
            {"clarify": ["invented"]},
            reply_content('{"task":"suitability","task":"suitability"}'),
            reply_content(json.dumps(INTENT), finish_reason="length"),
            reply_content(json.dumps(INTENT), tool_calls=[{"type": "function"}]),
            b"x" * 32_769,
        ):
            with self.subTest(response_type=type(response)):
                adapter, _ = self.adapter(response)
                with self.assertRaises(ModelIntentError):
                    adapter.interpret(QUESTION, context(), road_classification=CLASSIFICATION)

    def test_paths_and_endpoint_token_in_question_are_not_sent(self):
        adapter, transport = self.adapter(INTENT)
        for fragment in (r"C:\private\roads.gpkg", "/private/dem.tif", "inputs/roads.gpkg",
                         "https://private.example/geo", CONFIG.api_key):
            with self.subTest(fragment=fragment):
                with self.assertRaises(ModelIntentError) as error:
                    adapter.interpret(f"{QUESTION} {fragment}", context(), road_classification=CLASSIFICATION)
                self.assertNotIn(fragment, str(error.exception))
        self.assertFalse(transport.requests)


class ModelTransportTests(unittest.TestCase):
    def test_endpoint_validation_prevents_plain_http_to_non_loopback_and_inline_credentials(self):
        for endpoint in (
            "http://model.example/v1/chat/completions", "https://name:password@model.example/v1/chat/completions",
            "https://model.example/v1/chat/completions?token=secret",
            "https://model.example/v1/chat/completions#secret", "https://model.example/v1",
            "http://127.0.0.1.evil.example/v1/chat/completions",
        ):
            with self.subTest(endpoint=endpoint):
                with self.assertRaises(ValueError):
                    IntentModelConfig(endpoint, "model")
        IntentModelConfig("http://127.0.0.1:8000/v1/chat/completions", "model")
        IntentModelConfig("http://[::1]:8000/v1/chat/completions", "model")

    @patch("geopilot.agent.model_intent.http.client.HTTPSConnection")
    def test_transport_posts_only_to_configured_destination_and_does_not_follow_redirects(self, constructor):
        response = constructor.return_value.getresponse.return_value.__enter__.return_value
        response.status = 302
        with self.assertRaisesRegex(ModelIntentError, "HTTP 302"):
            post_chat_completions(CONFIG, b"{}")
        constructor.assert_called_once_with("model.example", port=None, timeout=15.0)
        call = constructor.return_value.request.call_args
        self.assertEqual(("POST", "/v1/chat/completions"), call.args)
        self.assertEqual("Bearer fake-test-token", call.kwargs["headers"]["Authorization"])
        self.assertEqual(1, constructor.return_value.request.call_count)
        response.read.assert_not_called()
        constructor.return_value.close.assert_called_once()

    @patch("geopilot.agent.model_intent.http.client.HTTPSConnection")
    def test_transport_bounds_response_and_does_not_echo_network_errors(self, constructor):
        response = constructor.return_value.getresponse.return_value.__enter__.return_value
        response.status = 200
        response.getheader.return_value = "identity"
        response.read.return_value = b"x" * 32_769
        with self.assertRaisesRegex(ModelIntentError, "大小上限"):
            post_chat_completions(CONFIG, b"{}")
        response.read.assert_called_once_with(32_769)

        constructor.return_value.request.side_effect = TimeoutError(f"private value: {CONFIG.api_key}")
        with self.assertRaisesRegex(ModelIntentError, "超时") as error:
            post_chat_completions(CONFIG, b"{}")
        self.assertNotIn(CONFIG.api_key, str(error.exception))


if __name__ == "__main__":
    unittest.main()
