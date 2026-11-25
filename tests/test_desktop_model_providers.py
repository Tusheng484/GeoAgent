import json
import os
from pathlib import Path
import socket
import sys
import time
import unittest
from unittest.mock import patch

from geopilot.agent.model_intent import IntentModelConfig
from geopilot.agent.providers import (
    ModelPlanner, OpenAIModelBackend, ProviderConfigError, ProviderError, build_model_planner, configure_api_model,
)


def _envelope(content: str, **kwargs):
    return json.dumps({"choices": [{"finish_reason": "stop", "message": {
        "role": "assistant", "content": content, **kwargs,
    }}]}).encode()


class ModelPlannerTests(unittest.TestCase):
    def test_recognized_revisions_without_baseline_do_not_contact_provider(self):
        planner = ModelPlanner(lambda _: self.fail("revision cannot run without a baseline"))
        for text in ("再排除距离河流100米以内的区域", "把主要道路距离改为700米"):
            with self.subTest(text=text):
                proposal = planner.propose(text, has_baseline=False)
                self.assertIn("请先完成初始选址", proposal["question"])

    def test_valid_actions_are_normalized(self):
        init = ModelPlanner(lambda _: '{"action":"init","slope":15,"road":500,"exclude_built":true}')
        self.assertEqual(
            init.propose("坡度严格小于15度，距离主路不超过500米，排除已有建设用地", has_baseline=False),
            {"action": "init", "slope": 15.0, "road": 500.0, "exclude_built": True},
        )
        revised = ModelPlanner(lambda _: '{"action":"apply","river":100,"road":700}')
        self.assertEqual(
            revised.propose("排除距河流100米以内，主路距离改为700米", has_baseline=True),
            {"action": "apply", "river": 100.0, "road": 700.0},
        )

    def test_only_bounded_pending_clarification_turns_are_preserved(self):
        received = []
        replies = iter([
            '{"clarify":["river","river"]}',
            '{"clarify":["river"]}',
            '{"clarify":["river"]}',
            '{"clarify":["river"]}',
            '{"action":"apply","river":100}',
            '{"clarify":["road"]}',
            '{"clarify":["slope"]}',
            '{"clarify":["slope"]}',
        ])

        def backend(messages):
            received.append(json.loads(messages[1]["content"]))
            self.assertEqual([msg["role"] for msg in messages], ["system", "user"])
            return next(replies)

        planner = ModelPlanner(backend)
        self.assertEqual(planner.propose("继续排除河流周边", has_baseline=True),
                         {"question": "请明确要排除河流周边多远的范围及单位"})
        for text in ("以内", "远点", "排除附近", "100米"):
            planner.propose(text, has_baseline=True)
        self.assertEqual(received[3]["user_turns"], ["以内", "远点", "排除附近"])
        self.assertEqual(received[4]["user_turns"], ["远点", "排除附近", "100米"])
        planner.propose("修改道路距离", has_baseline=True)
        self.assertEqual(received[5]["user_turns"], ["修改道路距离"])
        planner.propose("新选址", has_baseline=False)
        self.assertEqual(received[6], {"has_baseline": False, "user_turns": ["新选址"]})
        planner.reset()
        planner.propose("新的问题", has_baseline=False)
        self.assertEqual(received[7]["user_turns"], ["新的问题"])

    def test_unsafe_user_input_never_reaches_transport(self):
        planner = ModelPlanner(lambda _: self.fail("should not contact provider"),
                               forbidden_text=("secret-test-value",))
        for unsafe in (
            r"D:\private\dem.tif", r"read \\server\file", "/tmp/config", r".\layers\line",
            "layers/site", "secret-test-value", "https://example.invalid/map", "token: Bearer AB123",
            "密码：abcd", '{"type":"FeatureCollection","features":[1]}', "def foo(): pass",
            "x" * 1201, "", "  ", "\x01", "\ud800",
        ):
            with self.subTest(unsafe=repr(unsafe)), self.assertRaises(ProviderError):
                planner.propose(unsafe, has_baseline=True)

    def test_model_accepts_gis_slash_notation_and_keeps_path_checks(self):
        sent = []
        planner = ModelPlanner(lambda messages: sent.append(json.loads(messages[1]["content"])) or '{"answer":"可比较"}')
        prompt = "请解释 B02/B03/B04/B08/B11/B12/SCL、NDVI/NDWI，比较 2023/2024；日期 2023-10-01/2023-10-31，单位 m/s。"
        self.assertEqual(planner.propose_vector((prompt,), {}, {})[0], {"answer": "可比较"})
        self.assertEqual(sent[0]["user_turns"], [prompt])
        for unsafe in ("Ｂ０４／Ｂ０８／private", "/B04/B08", "B04/B08.tif", "NDVI/NDWI/private",
                       "D：／private／data.tif", "B04/B08 https://private.example"):
            with self.subTest(unsafe=unsafe), self.assertRaises(ProviderError):
                planner.propose_vector((unsafe,), {}, {})
        self.assertEqual(len(sent), 1)

    def test_bad_or_baseline_mismatched_model_output_is_rejected(self):
        for raw in (
            '["apply"]', '{"action":"apply"}', '{"action":"apply","road":-5}',
            '{"action":"apply","road":0}', '{"action":"apply","river":true}',
            '{"action":"apply","road":"100"}', '{"action":"apply","road":1e999}',
            '{"action":"apply","road":NaN}', '{"action":"apply","road":100001}',
            '{"action":"apply","road":250,"road":300}',
            '{"action":"apply","road":500,"commands":["bad"]}',
            '{"action":"init","slope":15,"road":500,"exclude_built":true}',
            '{"question":"free-form output"}', '{"clarify":["not allowed"]}', '{"clarify":[]}',
            '{"clarify":["road"],"question":"free-form output"}', b"\x80",
            " " * 4096 + "{}",
        ):
            with self.subTest(raw=str(raw)[:70]), self.assertRaises(ProviderError) as ctx:
                ModelPlanner(lambda _: raw).propose("请修改道路距离", has_baseline=True)
            self.assertNotIn("commands", str(ctx.exception))
        for raw in (
            '{"action":"apply","road":500}',
            '{"action":"init","slope":91,"road":500,"exclude_built":true}',
            '{"action":"init","slope":15,"road":500,"exclude_built":false}',
        ):
            with self.subTest(raw=raw), self.assertRaises(ProviderError):
                ModelPlanner(lambda _: raw).propose("我要做选址", has_baseline=False)


class APIBackendTests(unittest.TestCase):
    def test_api_connection_allows_slow_responses_and_identifies_timeouts(self):
        def connect(_host, *, port, timeout):
            self.assertIsNone(port)
            if timeout < 20:
                raise AssertionError("connection budget does not cover a 20-second response")
            return connection.return_value

        with patch("http.client.HTTPSConnection") as connection:
            connection.side_effect = connect
            connection.return_value.request.side_effect = TimeoutError("private socket details")
            config = configure_api_model("https://example.invalid/v1", "example-model", "")
            planner = ModelPlanner(OpenAIModelBackend(config))
            with self.assertRaisesRegex(ProviderError, "模型服务请求超时") as error:
                planner.propose("排除距河流100米以内的区域", has_baseline=True)
        self.assertNotIn("private socket details", str(error.exception))

    def test_dns_failure_is_distinct_and_does_not_expose_network_details(self):
        cfg = IntentModelConfig("https://example.invalid/v1/chat/completions", "example-model", "dummy-secret")
        planner = ModelPlanner(OpenAIModelBackend(cfg))
        with patch("http.client.HTTPSConnection") as connection:
            connection.return_value.request.side_effect = socket.gaierror(11001, "private DNS details")
            with self.assertRaisesRegex(ProviderError, "DNS") as error:
                planner.propose("排除距河流100米以内的区域", has_baseline=True)
        self.assertNotIn("private DNS details", str(error.exception))
        self.assertNotIn(cfg.api_key, str(error.exception))

    def test_reads_only_trusted_startup_values_without_a_request(self):
        environ = {
            "GEOPILOT_MODEL_ENDPOINT": "https://example.invalid/v1/chat/completions",
            "GEOPILOT_MODEL_NAME": "example-model",
            "GEOPILOT_MODEL_API_KEY": "dummy-secret",
        }
        with patch("http.client.HTTPSConnection") as connection:
            self.assertIsInstance(build_model_planner("api", environ=environ), ModelPlanner)
            self.assertIsNone(build_model_planner("rules", environ=environ))
            connection.assert_not_called()
        for endpoint in (
            "", "http://example.invalid/v1/chat/completions", "https://a:b@example.invalid/chat/completions",
            "https://example.invalid/v1/chat/completions?q=credential",
            "https://example.invalid/" + environ["GEOPILOT_MODEL_API_KEY"] + "/chat/completions",
        ):
            with self.subTest(endpoint=endpoint), self.assertRaises(ProviderConfigError):
                build_model_planner("api", environ={**environ, "GEOPILOT_MODEL_ENDPOINT": endpoint})
        with self.assertRaises(ProviderConfigError):
            build_model_planner("api", environ={**environ, "GEOPILOT_MODEL_TIMEOUT": "NaN"})
        with self.assertRaises(ProviderConfigError):
            build_model_planner("unknown", environ={})

    def test_api_envelope_contains_only_allowlisted_input(self):
        cfg = IntentModelConfig("https://example.invalid/v1/chat/completions", "example-model",
                                api_key="dummy-secret")
        observed = []

        def send(config, raw):
            observed.append((config, raw))
            return _envelope('{"action":"apply","river":100}')

        planner = ModelPlanner(OpenAIModelBackend(cfg, transport=send), forbidden_text=(cfg.api_key,))
        self.assertEqual(planner.propose("追加河流100米排除带", has_baseline=True),
                         {"action": "apply", "river": 100.0})
        config, raw = observed[0]
        self.assertIs(config, cfg)
        self.assertNotIn(b"dummy-secret", raw)
        payload = json.loads(raw)
        self.assertEqual(payload["model"], "example-model")
        self.assertEqual(payload["response_format"], {"type": "json_object"})
        self.assertIs(payload["stream"], False)
        self.assertEqual(json.loads(payload["messages"][1]["content"]), {
            "has_baseline": True, "user_turns": ["追加河流100米排除带"],
        })

    def test_bad_api_envelopes_are_rejected(self):
        config = IntentModelConfig("https://example.invalid/v1/chat/completions", "example-model")
        for response in (
            _envelope('{"action":"apply","river":100}', tool_calls=[{"name": "run"}]),
            _envelope('{"action":"apply","river":100}', refusal="example"),
            b'{"choices":[{"message":{"role":"assistant","content":"{}"},"finish_reason":"length"}]}',
            b'{"choices":[],"choices":[]}', b" " * 32_769,
        ):
            with self.subTest(response=response[:120]), self.assertRaises(ProviderError):
                ModelPlanner(OpenAIModelBackend(config, transport=lambda _, __: response)).propose(
                    "修改河流范围", has_baseline=True,
                )


class CLIBackendTests(unittest.TestCase):
    def build(self, script, *args, seconds="5"):
        return build_model_planner("cli", environ={
            "GEOPILOT_MODEL_CLI_EXECUTABLE": str(Path(sys.executable).resolve()),
            "GEOPILOT_MODEL_CLI_ARGS": json.dumps(["-c", script, *args]),
            "GEOPILOT_MODEL_TIMEOUT": seconds,
        })

    def test_trusted_python_child_gets_json_stdin_and_literal_argv_without_secrets(self):
        child = (
            'import json, os, sys; '
            'raw = json.load(sys.stdin.buffer); assert sys.argv[1] == "spaces ; && | < >"; '
            'assert "GEOPILOT_MODEL_API_KEY" not in os.environ and "TEST_CLI_PRIVATE" not in os.environ; '
            'turn = json.loads(raw["messages"][1]["content"]); '
            'assert turn == {"has_baseline": True, "user_turns": ["河流改为100米"]}; '
            'print(json.dumps({"action": "apply", "river": 100}))'
        )
        with patch.dict(os.environ, {"GEOPILOT_MODEL_API_KEY": "dummy-secret", "TEST_CLI_PRIVATE": "private"}):
            planner = self.build(child, "spaces ; && | < >")
            self.assertEqual(planner.propose("河流改为100米", has_baseline=True),
                             {"action": "apply", "river": 100.0})

    def test_cli_has_no_startup_side_effect_and_rejects_untrusted_form(self):
        with patch("subprocess.Popen") as spawn:
            self.assertIsInstance(self.build("pass"), ModelPlanner)
            spawn.assert_not_called()
        for values in (
            {"GEOPILOT_MODEL_CLI_EXECUTABLE": "python"},
            {"GEOPILOT_MODEL_CLI_EXECUTABLE": str(Path.home() / "missing-cli.exe")},
            {"GEOPILOT_MODEL_CLI_EXECUTABLE": sys.executable, "GEOPILOT_MODEL_CLI_ARGS": '{"bad":"object"}'},
            {"GEOPILOT_MODEL_CLI_EXECUTABLE": sys.executable, "GEOPILOT_MODEL_CLI_ARGS": '["bad\\u0000arg"]'},
        ):
            with self.subTest(values=values), self.assertRaises(ProviderConfigError):
                build_model_planner("cli", environ=values)

    def test_cli_bounds_response_and_timeout_and_never_echoes_stderr(self):
        cases = (
            ("import sys; sys.stdin.buffer.read(); sys.stdout.write('x' * 1000000)", "5", "大小上限"),
            ("import sys; sys.stdin.buffer.read(); print('private stdout'); "
             "print('private stderr', file=sys.stderr); sys.exit(2)", "5", "执行失败"),
            ("import time; time.sleep(5)", "0.15", "超时"),
        )
        for code, seconds, message in cases:
            with self.subTest(code=code):
                start = time.monotonic()
                with self.assertRaisesRegex(ProviderError, message) as ctx:
                    self.build(code, seconds=seconds).propose("排除河流100米", has_baseline=True)
                self.assertNotIn("private", str(ctx.exception))
                self.assertLess(time.monotonic() - start, 4)


if __name__ == "__main__":
    unittest.main()
