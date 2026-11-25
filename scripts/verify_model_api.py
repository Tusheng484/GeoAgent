"""Check a live OpenAI-compatible provider with GeoPilot's production transport."""

import argparse
from getpass import GetPassWarning, getpass
import json
import os
import re
from pathlib import Path
import sys
from time import monotonic
import warnings


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from geopilot.agent.model_intent import ModelIntentError, post_chat_completions
from geopilot.agent.providers import (
    ModelPlanner,
    OpenAIModelBackend,
    ProviderConfigError,
    ProviderError,
    api_model_planner,
    configure_api_model,
    probe_api_model,
    _wire,
)


WHU_BASE_URL = "https://maas.whu.edu.cn/v1"
WHU_DEFAULT_MODEL = "qwen-flash"


def check_basic_chat(config):
    body = json.dumps({
        "model": config.model,
        "messages": [{"role": "user", "content": "只回复 OK。"}],
        "stream": False,
    }).encode("utf-8")
    reply = post_chat_completions(config, body)
    try:
        content = json.loads(reply)["choices"][0]["message"]["content"]
        if isinstance(content, str) and content.strip():
            return
    except (ValueError, KeyError, IndexError, TypeError, RecursionError):
        pass
    raise ModelIntentError("HTTP 200，但常规对话没有返回可用文本。")


def check_revision(config):
    proposal = api_model_planner(config).propose("再排除距离河流100米以内的区域", has_baseline=True)
    if proposal != {"action": "apply", "river": 100.0}:
        raise ProviderError("河流修订方案与预期的 100 米排除范围不符。")



def check_result_interpretation(config, task, metrics, question, required_text, *, planner=None):
    output = (planner or api_model_planner(config)).describe_outcome(question, {
        "state": "guide", "action": "result", "result": {"task": task, "metrics": metrics},
    })
    if required_text not in output:
        raise ProviderError("模型没有选中问题要求的本机指标。", category="wrong_metric")


def run_checks(config):
    """Run independent, bounded probes without exposing response bodies or project metadata."""
    steps = (
        ("basic_chat", "普通对话", check_basic_chat),
        ("structured_plan", "GeoPilot 结构化选址", probe_api_model),
        ("river_100m", "GeoPilot 河流 100 米修订", check_revision),
        ("vector_result", "矢量结果解读（面积 900,000 m²）", lambda cfg: check_result_interpretation(cfg, *_VECTOR)),
        ("sentinel_result", "遥感结果解读（共同有效 9 / 12）", lambda cfg: check_result_interpretation(cfg, *_SENTINEL)),
    )
    return run_steps(config, steps)


def run_steps(config, steps):
    results, stop = [], None
    for name, label, check in steps:
        started = monotonic()
        row = {"case": name, "status": "pass"}
        if stop:
            row.update(status="skipped", category=stop)
        else:
            try:
                check(config)
            except (ModelIntentError, ProviderError) as exc:
                matched = re.fullmatch(r"模型接口返回 HTTP ([1-5]\d{2})", str(exc))
                status = exc.http_status if isinstance(exc, ProviderError) else int(matched[1]) if matched else None
                category = exc.category if isinstance(exc, ProviderError) else {
                    "模型接口请求超时": "timeout", "模型地址 DNS 解析失败": "dns",
                    "模型接口请求失败或超时": "transport",
                }.get(str(exc), "http" if status else "basic_chat")
                row.update(status="fail", category=category)
                if status is not None:
                    row["http_status"] = status
                if status in (401, 403, 429) or category in {"dns", "transport", "timeout"}:
                    stop = f"blocked_by_{status or category}"
        row["elapsed_ms"] = round((monotonic() - started) * 1000)
        details = " | " + row["category"] if "category" in row else ""
        if "http_status" in row:
            details += f" | HTTP {row['http_status']}"
        print(f"[{row['status'].upper()}] {label}{details}", flush=True)
        results.append(row)
    return results



_VECTOR = ("vector_plan", {"面积（m²）": 900_000, "要素数": 2},
           "只解读投影平面面积，不需要要素数。", "面积（m²）：900,000。")
_SENTINEL = ("sentinel_parcels", {"共同有效 / 研究区像元": "9 / 12", "未知像元": 3},
             "共同有效像元有多少？请同时说明分母。", "共同有效 / 研究区像元：9 / 12。")


def run_diagnostics(config):
    """Compare identical synthetic payloads with one request change at a time."""
    def capture(case, variant):
        def check(cfg):
            def transport(connection, raw):
                if variant != "keyword":
                    body = json.loads(raw)
                    prompt = body["messages"][0]["content"]
                    suffix = " Output JSON."
                    if not prompt.endswith(suffix):
                        raise ProviderError("生产提示已调整，需更新历史基线。", category="baseline_changed")
                    body["messages"][0]["content"] = prompt.removesuffix(suffix)
                    if variant == "no_format":
                        del body["response_format"]
                    raw = _wire(body)
                return post_chat_completions(connection, raw)
            planner = ModelPlanner(OpenAIModelBackend(cfg, transport=transport), forbidden_text=(cfg.api_key,))
            check_result_interpretation(cfg, *case, planner=planner)
        return check

    return run_steps(config, (
        ("vector_original", "矢量原请求（基线）", capture(_VECTOR, "original")),
        ("vector_keyword", "矢量仅增加 JSON 提示", capture(_VECTOR, "keyword")),
        ("vector_no_format", "矢量仅移除 response_format", capture(_VECTOR, "no_format")),
        ("sentinel_original", "遥感原请求（基线）", capture(_SENTINEL, "original")),
        ("sentinel_keyword", "遥感仅增加 JSON 提示", capture(_SENTINEL, "keyword")),
    ))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    destination = parser.add_mutually_exclusive_group(required=True)
    destination.add_argument("--endpoint", help="Base URL or full chat-completions URL")
    destination.add_argument("--whu", action="store_true", help="Use WHU MaaS with WHU_API_KEY")
    parser.add_argument("--model", help="Model identifier (default for --whu: qwen-flash)")
    parser.add_argument("--key-env", help="Override the environment variable holding the API key")
    parser.add_argument("--manual-key", action="store_true", help="Ignore environment keys and read hidden terminal input")
    parser.add_argument("--report", type=Path, help="Write a new JSON report without credentials, URLs or model responses")
    parser.add_argument("--diagnose", action="store_true", help="Compare the original result request, JSON wording and format flag")
    args = parser.parse_args()
    if args.report and (args.report.exists() or not args.report.parent.is_dir()):
        parser.error("--report requires a new file in an existing directory")
    if not args.whu and args.model is None:
        parser.error("--model is required with --endpoint")
    endpoint = WHU_BASE_URL if args.whu else args.endpoint
    model = WHU_DEFAULT_MODEL if args.whu and args.model is None else args.model
    key_env = args.key_env or ("WHU_API_KEY" if args.whu else "GEOPILOT_MODEL_API_KEY")
    api_key = None if args.manual_key else os.environ.get(key_env)
    interactive = sys.stdin.isatty() and sys.stderr.isatty()
    if args.manual_key and not interactive:
        print("[FAIL] 配置 | 请在本机交互式 PowerShell 或终端中运行此命令。", flush=True)
        return 1
    if not api_key and interactive:
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("error", GetPassWarning)
                api_key = getpass(f"{key_env}（输入不会显示）: ")
        except GetPassWarning:
            print(f"[FAIL] 配置 | 当前终端无法隐藏输入，请设置 {key_env}。", flush=True)
            return 1
        except (EOFError, KeyboardInterrupt):
            print("[FAIL] 配置 | 密钥输入已取消。", flush=True)
            return 1
    if not api_key:
        print(f"[FAIL] 配置 | 未找到 {key_env}，请设置该环境变量或在交互终端运行。", flush=True)
        return 1
    try:
        config = configure_api_model(endpoint, model, api_key)
    except ProviderConfigError as exc:
        print(f"[FAIL] 读取连接配置 | {exc}", flush=True)
        return 1

    results = run_diagnostics(config) if args.diagnose else run_checks(config)
    if args.report:
        try:
            with args.report.open("x", encoding="utf-8") as report:
                json.dump({"mode": "live_api_diagnostic" if args.diagnose else "live_api_synthetic", "results": results}, report, ensure_ascii=False, indent=2)
                report.write("\n")
        except OSError:
            print("[FAIL] 无法写入新报告文件。", flush=True)
            return 1
    if args.diagnose:
        primary = {"vector_keyword", "sentinel_keyword"}
        return int(any(row["status"] != "pass" for row in results if row["case"] in primary))
    return int(any(row["status"] != "pass" for row in results))


if __name__ == "__main__":
    raise SystemExit(main())
