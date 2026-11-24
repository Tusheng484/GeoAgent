"""Check a live OpenAI-compatible provider with GeoPilot's production transport."""

import argparse
from getpass import GetPassWarning, getpass
import json
import os
from pathlib import Path
import sys
import warnings


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from geopilot.agent.model_intent import ModelIntentError, post_chat_completions
from geopilot.agent.providers import (
    ProviderConfigError,
    ProviderError,
    api_model_planner,
    configure_api_model,
    probe_api_model,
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    destination = parser.add_mutually_exclusive_group(required=True)
    destination.add_argument("--endpoint", help="Base URL or full chat-completions URL")
    destination.add_argument("--whu", action="store_true", help="Use WHU MaaS with WHU_API_KEY")
    parser.add_argument("--model", help="Model identifier (default for --whu: qwen-flash)")
    parser.add_argument("--key-env", help="Override the environment variable holding the API key")
    args = parser.parse_args()
    if not args.whu and args.model is None:
        parser.error("--model is required with --endpoint")
    endpoint = WHU_BASE_URL if args.whu else args.endpoint
    model = WHU_DEFAULT_MODEL if args.whu and args.model is None else args.model
    key_env = args.key_env or ("WHU_API_KEY" if args.whu else "GEOPILOT_MODEL_API_KEY")
    api_key = os.environ.get(key_env)
    if not api_key and sys.stdin.isatty() and sys.stderr.isatty():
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

    steps = (
        ("普通对话", check_basic_chat),
        ("GeoPilot 结构化选址", probe_api_model),
        ("GeoPilot 河流 100 米修订", check_revision),
    )
    for label, check in steps:
        try:
            check(config)
        except (ModelIntentError, ProviderError) as exc:
            print(f"[FAIL] {label} | {exc}", flush=True)
            return 1
        print(f"[PASS] {label}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
