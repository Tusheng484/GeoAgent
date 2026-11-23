"""Loopback browser entry point for the versioned GeoPilot local agent."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
from pathlib import Path
from secrets import compare_digest, token_urlsafe
import subprocess
import sys
from threading import BoundedSemaphore, Lock, Timer
from time import monotonic
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from geopilot import __version__
from geopilot.tools.processing import ProcessingBackend

ASSETS = Path(__file__).with_name("web_assets")
ROLES = {"study_area": "研究区", "roads": "道路", "dem": "高程 DEM",
         "built_up": "已建区", "rivers": "河流"}
GEOMETRY = {"study_area": {"polygon"}, "roads": {"line"}, "dem": {"raster"},
            "built_up": {"polygon"}, "rivers": {"line", "polygon"}}
OPTION_KEYS = {"bindings", "dem_metres", "road_class_field", "primary_road_classes",
               "river_coverage", "tolerance_m2", "tolerance_source"}
MAX_BODY = 64 * 1024
MAX_MODEL_BODY = 12 * 1024
MODEL_TEST_TTL = 600
MAX_MODEL_TEST_CONFIGS = 16
MODEL_TEST_ROUTE = "/api/v1/model/test"
MODEL_SAVE_ROUTE = "/api/v1/model/save"
MODEL_FORGET_ROUTE = "/api/v1/model/forget"


def register(commands):
    cmd = commands.add_parser("serve", help="Run the local browser agent (127.0.0.1 only)")
    cmd.add_argument("--port", type=int, default=8765)
    cmd.add_argument("--workspace", type=Path, default=Path.home() / "gp-agent")
    cmd.add_argument("--qgis-root", type=Path)
    cmd.add_argument("--model", choices=("rules", "api", "cli"), default="rules")
    cmd.add_argument("--demo-generator", type=Path, help="Trusted GeoPilot example generator")
    cmd.add_argument("--open", action="store_true", help="Open the browser once listening")


def _path(value, *, directory=False):
    if not isinstance(value, (Path, str)) or not value or len(str(value)) > 1000 or ".." in Path(value).parts:
        raise ValueError("请选择本机文件或目录。")
    p = Path(value)
    if not p.is_absolute() or p.drive.startswith((chr(92) * 2, "//")):
        raise ValueError("只接受本机绝对路径。")
    p = p.resolve(strict=True)
    if p.drive.startswith((chr(92) * 2, "//")) or not (p.is_dir() if directory else p.is_file()):
        raise ValueError("本机路径不存在或类型不符。")
    return p


def _num(value, high, low=0, include_low=False):
    if type(value) not in (int, float) or not math.isfinite(value) or value > high or (
        value < low if include_low else value <= low
    ):
        raise ValueError("数值不在本工具支持范围。")
    return value


def _plan(raw, baseline):
    if not isinstance(raw, dict):
        raise ValueError("模型未返回有效方案。")
    if set(raw) == {"question"} and isinstance(raw["question"], str) and 0 < len(raw["question"]) <= 1600:
        return raw
    action = raw.get("action")
    keys = set(raw)
    if action == "init" and keys == {"action", "road", "slope", "exclude_built"} and raw["exclude_built"] is True:
        if baseline:
            return {"question": "本会话已有通过校验的版本。请描述需要修改的约束，或开启新会话重新选址。"}
        return {**raw, "slope": _num(raw["slope"], 90), "road": _num(raw["road"], 100_000)}
    if action == "apply" and keys <= {"action", "road", "river"} and len(keys) >= 2:
        if not baseline:
            return {"question": "请先完成并校验初选，再修改选址条件。"}
        return {key: _num(value, 100_000) if key != "action" else value for key, value in raw.items()}
    raise ValueError("当前版本只允许结构化选址、道路距离与河流排除修订。")


def _write(path, data):
    with path.open("x", encoding="utf-8") as handle:
        json.dump(data, handle, ensure_ascii=False, allow_nan=False)


def _subprocess(args, *, timeout):
    env = dict(os.environ, PYTHONUTF8="1", PROJ_NETWORK="OFF")
    for key in list(env):
        if key.startswith(("GEOPILOT_MODEL_", "PYTHONPATH", "PYTHONHOME")):
            env.pop(key)
    proc = subprocess.run([str(x) for x in args], capture_output=True, timeout=timeout,
                          encoding="utf-8", errors="replace", env=env, check=False)
    return proc


def _core_command():
    # Keep editable source launches usable outside installed wheel environments.
    src = Path(__file__).resolve().parents[1]
    start = "import runpy,sys;sys.path.insert(0,sys.argv.pop(1));runpy.run_module('geopilot',run_name='__main__')"
    return [sys.executable, "-I", "-B", "-X", "utf8", "-c", start, str(src)]


def _public_layers(inventory):
    return [{**{key: row.get(key) for key in ("id", "label", "geometry", "crs", "fields", "problem")},
             "source_name": Path(row["path"]).name if row.get("path") else None}
            for row in inventory["layers"]]


@dataclass
class Session:
    project: Path
    qgis: Path
    directory: Path
    inventory: dict
    planner: object
    demo: bool
    saved_generation: int | None = None
    lock: Lock = field(default_factory=Lock)
    drafts: dict | None = None
    proposal: dict | None = None
    jobs: dict = field(default_factory=dict)
    baseline: dict | None = None
    accepted_options: dict | None = None
    counter: int = 0
    busy: bool = False

    @property
    def workspace(self):
        return self.directory / "work"


@dataclass(repr=False)
class _TestedModel:
    config: object
    expires_at: float
    timer: Timer
    reserved: bool = False


class LocalAgent:
    def __init__(self, workspace, *, qgis_root=None, model="rules", demo_generator=None):
        from geopilot.agent.model_store import ModelStore
        from geopilot.agent.providers import build_model_planner

        self.workspace = workspace.resolve()
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.qgis_root = qgis_root
        self.model = model
        self.demo_generator = demo_generator
        self.token = token_urlsafe(32)
        self.sessions = {}
        self.lock = Lock()
        self._tested_models = {}
        self._model_test_slots = BoundedSemaphore(2)
        self._model_store = ModelStore(self.workspace / ".model-profile")
        self._model_store_lock = Lock()
        self._saved_generation = 0
        self.pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="geopilot")
        if model != "rules":
            build_model_planner(model)  # Check trusted configuration, no request is sent.

    def _drop_tested_model(self, config_id):
        # Called only while holding the service lock.
        model = self._tested_models.pop(config_id, None)
        if model is not None:
            model.timer.cancel()

    def _expire_tested_model(self, config_id):
        with self.lock:
            self._drop_tested_model(config_id)

    def _probe_model(self, config):
        from geopilot.agent.providers import ProviderError, probe_api_model

        if not self._model_test_slots.acquire(blocking=False):
            raise ProviderError("模型测试请求过多，请稍候重试。")
        try:
            probe_api_model(config)
        finally:
            self._model_test_slots.release()

    def test_model(self, body):
        from geopilot.agent.providers import ProviderConfigError, configure_api_model

        if set(body) == {"saved"} and body["saved"] is True:
            config, _ = self._load_saved_model()
            self._probe_model(config)
            return {"ok": True, "saved": True}
        if set(body) != {"endpoint", "model", "api_key"}:
            raise ProviderConfigError("模型测试需要 API 地址、模型名称和 API Key 字段。")
        config = configure_api_model(body["endpoint"], body["model"], body["api_key"])
        self._probe_model(config)
        with self.lock:
            now = monotonic()
            for key, model in tuple(self._tested_models.items()):
                if model.expires_at <= now:
                    self._drop_tested_model(key)
            if len(self._tested_models) >= MAX_MODEL_TEST_CONFIGS:
                oldest = next((key for key, model in self._tested_models.items() if not model.reserved), None)
                if oldest is None:
                    raise ProviderConfigError("待绑定的模型配置过多，请等待工程加载完成后再试。")
                self._drop_tested_model(oldest)
            config_id = token_urlsafe(32)
            timer = Timer(MODEL_TEST_TTL, self._expire_tested_model, args=(config_id,))
            timer.daemon = True
            self._tested_models[config_id] = _TestedModel(config, now + MODEL_TEST_TTL, timer)
            timer.start()
        return {"ok": True, "config_id": config_id, "expires_in": MODEL_TEST_TTL}

    def _invalidate_saved_sessions(self):
        # Caller holds the profile lock, then takes the session-index lock.
        self._saved_generation += 1
        with self.lock:
            for session in self.sessions.values():
                if session.saved_generation is not None:
                    # Results stay viewable, but cached provider credentials are dropped.
                    session.planner = None

    def model_health(self):
        with self._model_store_lock:
            available = self._model_store.available
            try:
                saved = self._model_store.describe() if available else None
            except (OSError, RuntimeError, ValueError):
                saved = None
        public = None
        if type(saved) is dict and type(saved.get("endpoint")) is str and type(saved.get("model")) is str:
            public = {"endpoint": saved["endpoint"], "model": saved["model"]}
        return {"startup_model": self.model, "remember_available": bool(available), "saved_api": public}

    def _load_saved_model(self):
        from geopilot.agent.providers import ProviderConfigError, configure_api_model

        with self._model_store_lock:
            if not self._model_store.available:
                raise ProviderConfigError("当前系统不支持安全保存 API Key，请使用单次 API 配置。")
            try:
                saved = self._model_store.load()
                if saved is None:
                    raise ProviderConfigError("尚未保存 API 配置，请先测试和保存。")
                config = configure_api_model(saved["endpoint"], saved["model"], saved["api_key"])
            except ProviderConfigError:
                raise
            except (OSError, RuntimeError, ValueError, KeyError, TypeError):
                raise ProviderConfigError("无法读取已保存的 API 配置，请忘记旧配置后重新测试。") from None
            return config, self._saved_generation

    def save_model(self, body):
        from geopilot.agent.providers import ProviderConfigError

        if set(body) != {"config_id"}:
            raise ProviderConfigError("请先测试 API 连接，再选择保存。")
        config_id = body["config_id"]
        with self._reserve_tested_model(config_id) as config:
            with self._model_store_lock:
                if not self._model_store.available:
                    raise ProviderConfigError("当前系统不支持安全保存 API Key，请使用单次 API 配置。")
                with self.lock:
                    tested = self._tested_models.get(config_id)
                    if tested is None or tested.expires_at <= monotonic():
                        self._drop_tested_model(config_id)
                        raise ProviderConfigError("API 连接测试已过期或已清除，请重新测试。")
                try:
                    self._model_store.save(config.endpoint, config.model, config.api_key or "")
                except (OSError, RuntimeError, ValueError):
                    raise ProviderConfigError("无法安全保存 API 配置，请检查工作区权限。") from None
                self._invalidate_saved_sessions()
                with self.lock:
                    self._drop_tested_model(config_id)
        return {"ok": True, "saved_api": {"endpoint": config.endpoint, "model": config.model}}

    def forget_model(self, body):
        from geopilot.agent.providers import ProviderConfigError

        if body:
            raise ProviderConfigError("忘记 API 配置不接受额外参数。")
        with self._model_store_lock:
            if not self._model_store.available:
                raise ProviderConfigError("当前系统未启用安全保存 API Key。")
            try:
                self._model_store.clear()
            except (OSError, RuntimeError, ValueError):
                raise ProviderConfigError("无法移除已保存的 API 配置，请检查工作区权限。") from None
            self._invalidate_saved_sessions()
            with self.lock:
                for key in tuple(self._tested_models):
                    self._drop_tested_model(key)
        return {"ok": True, "saved_api": None}

    @contextmanager
    def _reserve_tested_model(self, config_id):
        from geopilot.agent.providers import ProviderConfigError

        if (type(config_id) is not str or len(config_id) != 43 or not config_id.isascii() or
                not all(c.isalnum() or c in "-_" for c in config_id)):
            raise ProviderConfigError("请先测试 API 连接，再加载工程。")
        with self.lock:
            tested = self._tested_models.get(config_id)
            if tested is None or tested.expires_at <= monotonic():
                self._drop_tested_model(config_id)
                raise ProviderConfigError("API 连接测试已过期或已使用，请重新测试。")
            if tested.reserved:
                raise ProviderConfigError("此 API 配置正在使用，请稍候。")
            tested.reserved = True
        try:
            yield tested.config
        finally:
            with self.lock:
                tested.reserved = False

    def close(self):
        with self.lock:
            for key in tuple(self._tested_models):
                self._drop_tested_model(key)
        self.pool.shutdown(wait=True)

    def create(self, body):
        from geopilot.agent.dialogue import Dialogue
        from geopilot.agent.providers import api_model_planner, build_model_planner

        if set(body) - {"qgis_root", "project", "demo", "model", "config_id"}:
            raise ValueError("未知的会话参数。")
        chosen = body.get("model", "startup")
        if type(chosen) is not str or chosen not in {"rules", "api", "startup", "saved"}:
            raise ValueError("请选择本机规则、API 模型、已保存配置或启动时配置的模型。")
        if chosen == "api":
            config_id = body.get("config_id")
            with self._reserve_tested_model(config_id) as config:
                return self._create(body, api_model_planner(config), "api", config_id=config_id)
        if "config_id" in body:
            raise ValueError("仅单次 API 模型模式可以使用连接测试凭证。")
        if chosen == "saved":
            config, generation = self._load_saved_model()
            return self._create(body, api_model_planner(config), "saved", saved_generation=generation)
        effective = self.model if chosen == "startup" else "rules"
        return self._create(body, build_model_planner(effective) or Dialogue(), effective)

    def _create(self, body, planner, model_mode, *, config_id=None, saved_generation=None):
        from geopilot.agent.project_source import inspect_source

        qgis = _path(body.get("qgis_root") or self.qgis_root, directory=True)
        demo = body.get("demo", False)
        if type(demo) is not bool or (demo and body.get("project")):
            raise ValueError("请选择演示或一个已保存的工程。")
        with self.lock:
            if len(self.sessions) >= 64:
                raise ValueError("当前进程会话数已达上限，请重启本地服务。")
        versions = ProcessingBackend(qgis, timeout_seconds=15).versions()
        sid = uuid4().hex[:16]
        directory = self.workspace / sid
        project = None if demo else _path(body.get("project"))
        if project and (project.is_relative_to(self.workspace) or self.workspace == project.parent):
            raise ValueError("请将分析工作区与原始 QGIS 工程分开。")
        directory.mkdir(exist_ok=False)
        if demo:
            if self.demo_generator is None:
                raise ValueError("启动时未配置演示生成脚本，请选择一个已保存的 QGIS 工程。")
            project = directory / "demo" / "geopilot-agent-demo.qgz"
            generator = self.demo_generator.resolve(strict=True)
            env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1]), PYTHONUTF8="1")
            for name in tuple(env):
                if name.startswith("GEOPILOT_MODEL_"):
                    env.pop(name)
            p = subprocess.run([sys.executable, "-B", str(generator), str(project.parent),
                                "--qgis-root", str(qgis)], cwd=generator.parents[1],
                               capture_output=True, encoding="utf-8", errors="replace", timeout=90, env=env)
            if p.returncode or not project.is_file():
                raise RuntimeError((p.stderr or p.stdout or "演示工程生成失败。")[-1400:])
        inventory = inspect_source(project, qgis)
        state = Session(project, qgis, directory, inventory, planner, demo, saved_generation=saved_generation)
        with (self._model_store_lock if saved_generation is not None else nullcontext()):
            if saved_generation is not None and saved_generation != self._saved_generation:
                raise ValueError("已保存的模型配置已改变，请重新选择模型。")
            with self.lock:
                if len(self.sessions) >= 64:
                    raise ValueError("当前进程会话数已达上限，请重启本地服务。")
                if config_id is not None:
                    tested = self._tested_models.get(config_id)
                    if tested is None or tested.expires_at <= monotonic():
                        self._drop_tested_model(config_id)
                        raise ValueError("API 连接测试已过期，请重新测试。")
                    self._drop_tested_model(config_id)
                self.sessions[sid] = state
        return {"session_id": sid, "model_mode": model_mode, "layers": _public_layers(inventory),
                "bindings": inventory["suggestions"], "working_crs": inventory["working_crs"],
                "road_fields": next((row["fields"] for row in inventory["layers"]
                                     if row["id"] == inventory["suggestions"].get("roads")), []),
                "needs": [role for role in tuple(ROLES)[:4] if role not in inventory["suggestions"]],
                "demo": demo, "qgis_version": versions["qgis_processing"].splitlines()[0]}

    def session(self, sid):
        with self.lock:
            state = self.sessions.get(sid) if isinstance(sid, str) else None
        if state is None:
            raise ValueError("会话不存在，请重新连接工程。")
        return state

    def message(self, body):
        if set(body) - {"session_id", "text", "options"}:
            raise ValueError("未知的对话参数。")
        s = self.session(body.get("session_id"))
        prompt, opts = body.get("text", ""), body.get("options", {})
        if not isinstance(prompt, str) or len(prompt) > 2400 or not isinstance(opts, dict) or set(opts) - OPTION_KEYS:
            raise ValueError("对话文本或确认选项无效。")
        with s.lock:
            if s.busy:
                raise ValueError("当前分析仍在运行。")
            s.proposal = None
            if prompt.strip():
                if s.saved_generation is None:
                    planner = s.planner
                else:
                    with self._model_store_lock:
                        if s.saved_generation != self._saved_generation or s.planner is None:
                            raise ValueError("已保存的模型配置已改变，请重新加载工程选择模型。")
                        planner = s.planner
                s.drafts = None
                raw = _plan(planner.propose(prompt, has_baseline=s.baseline is not None), s.baseline)
                if "question" in raw:
                    return {"state": "clarify", "message": raw["question"]}
                s.drafts = raw
            if s.drafts is None:
                return {"state": "clarify", "message": "请输入 GIS 任务或说明要修改的约束。"}
            plan = s.drafts
            accepted = dict(s.accepted_options or {})
            accepted.update(opts)
            bindings = accepted.get("bindings", {})
            if not isinstance(bindings, dict) or set(bindings) - ROLES.keys():
                raise ValueError("图层绑定无效。")
            rows = {r["id"]: r for r in s.inventory["layers"]}
            required = tuple(ROLES)[:4] + (("rivers",) if "river" in plan else ())
            needs = []
            selected = {}
            for role, lid in bindings.items():
                if not lid:
                    continue
                row = rows.get(lid) if isinstance(lid, str) else None
                if row is None or row.get("problem") or row["geometry"] not in GEOMETRY[role]:
                    raise ValueError(f"{ROLES[role]}绑定不可用。")
                selected[role] = lid
            needs.extend(ROLES[role] for role in required if role not in selected)
            if len(set(selected.values())) != len(selected):
                raise ValueError("各业务角色必须使用不同的源图层。")
            if accepted.get("dem_metres") is not True:
                needs.append("确认 DEM 的高程单位为米")
            field = accepted.get("road_class_field")
            classes = accepted.get("primary_road_classes", [])
            if s.baseline:
                prior = s.accepted_options
                if any(selected.get(role) != prior["bindings"].get(role) for role in tuple(ROLES)[:4]):
                    raise ValueError("修订继承原始四个图层；更换研究区、道路、DEM 或已建区请开新会话。")
                field, classes = prior["road_class_field"], prior["primary_road_classes"]
            if (not isinstance(field, str) or field not in rows.get(selected.get("roads"), {}).get("fields", ())
                    or not isinstance(classes, list) or not 1 <= len(classes) <= 20
                    or any(not isinstance(x, str) or not 1 <= len(x.strip()) <= 120 for x in classes)):
                needs.append("确认道路分类字段和代表主要道路的值")
            if "river" in plan and opts.get("river_coverage") is not True:
                needs.append("确认河流数据覆盖研究区及完整缓冲范围")
            reason = accepted.get("tolerance_source", "合成基准" if s.demo else "")
            if not isinstance(reason, str) or not reason.strip() or len(reason) > 500:
                needs.append("填写面积检核容差依据")
            raw_tolerance = accepted.get("tolerance_m2", 0.01 if s.demo else None)
            if raw_tolerance is None or raw_tolerance == "":
                needs.append("填写面积检核容差（平方米）")
            if needs:
                return {"state": "clarify", "needs": needs, "message": "继续之前请确认：" + "；".join(needs) + "。"}
            tolerance = _num(raw_tolerance, 100_000, include_low=True)
            detail = {**plan, "parent": s.baseline["revision"] if s.baseline else None,
                      "working_crs": s.inventory["working_crs"],
                      "layers": {role: rows[lid]["label"] for role, lid in selected.items()},
                      "road_class_field": field, "primary_road_classes": classes, "tolerance_m2": tolerance, "tolerance_source": reason}
            opts = {"bindings": selected, "dem_metres": True, "road_class_field": field,
                    "primary_road_classes": classes, "tolerance_m2": tolerance, "tolerance_source": reason}
            if plan["action"] == "init":
                summary = f"初选：坡度小于 {plan['slope']:g}°，距主要道路不超过 {plan['road']:g} 米，排除已建区和无数据区。"
            else:
                summary = f"从 {detail['parent']} 修订，未提及的约束保持不变。"
                if "river" in plan:
                    geometry = rows[selected["rivers"]]["geometry"]
                    mode = "河流中心线" if geometry == "line" else "水域及外侧"
                    summary += f"排除{mode} {plan['river']:g} 米范围（{detail['layers']['rivers']}）。"
                if "road" in plan:
                    summary += f"主要道路距离调整为 {plan['road']:g} 米以内。"
            pid = uuid4().hex
            s.proposal = {"id": pid, "plan": plan, "options": opts}
            return {"state": "preview", "proposal_id": pid,
                    "message": summary + "请核对图层及口径后再执行。", "plan": detail}

    def execute(self, body):
        if set(body) != {"session_id", "proposal_id", "confirmation"} or body["confirmation"] is not True:
            raise ValueError("执行要求明确确认当前方案。")
        s = self.session(body["session_id"])
        with s.lock:
            if s.busy or s.proposal is None or s.proposal["id"] != body["proposal_id"]:
                raise ValueError("方案已过期、已执行或任务正在运行。")
            proposal, s.proposal = s.proposal, None
            s.busy = True
            s.counter += 1
            jid = uuid4().hex
            rev = f"V{s.counter}"
            s.jobs[jid] = {"state": "running", "message": f"正在运行 {rev}。"}
            self.pool.submit(self._run, s, jid, rev, proposal)
            return {"job_id": jid, "state": "running"}

    def job(self, sid, jid):
        s = self.session(sid)
        with s.lock:
            if jid not in s.jobs:
                raise ValueError("本会话中没有该任务。")
            return s.jobs[jid]

    def _run(self, session, jid, revision, proposal):
        try:
            result = self._execute_revision(session, revision, proposal)
        except Exception as exc:
            with session.lock:
                session.jobs[jid] = {"state": "failed", "message": str(exc)[:2200] or "分析失败。"}
                session.busy = False
            return
        with session.lock:
            session.baseline = result
            session.accepted_options = proposal["options"]
            session.drafts = None
            planner = session.planner
            if planner is not None:
                planner.reset()
            session.jobs[jid] = {"state": "succeeded",
                                 "message": f"{revision} 校验通过，候选面积 {result['area_m2']:,.2f} m²，复用 {result['reused']} 个节点。"
                                            + (f" 比上一版 {result['delta_m2']:+,.2f} m²。" if result["delta_m2"] is not None else ""),
                                 "result": result}
            session.busy = False

    def _execute_revision(self, s, rev, proposal):
        from geopilot.agent.project_source import prepare_source

        plan, opt = proposal["plan"], proposal["options"]
        args = _core_command() + ["revision", plan["action"], "--workspace", s.workspace,
               "--task", "suitability", "--revision", rev, "--qgis-root", s.qgis,
               "--tolerance-m2", opt["tolerance_m2"], "--tolerance-source",
               opt["tolerance_source"], "--activate"]
        context = None
        if plan["action"] == "init" or "river" in plan:
            context = prepare_source(s.project, opt["bindings"], s.qgis, dem_metres=True,
                                     confirmed=True, review_token=s.inventory["review_token"])
            args.extend(("--context", context))
        if plan["action"] == "init":
            intent = s.directory / f"intent-{rev}.json"
            _write(intent, {"task": "suitability", "slope_max_degrees_exclusive": plan["slope"],
                            "roads_within_m": plan["road"], "road_class_field": opt["road_class_field"],
                            "primary_road_classes": opt["primary_road_classes"],
                            "exclude_existing_development": True})
            args.extend(("--intent", intent))
        else:
            args.extend(("--parent", s.baseline["revision"]))
            if "river" in plan:
                args.extend(("--river-dataset", "rivers", "--river-distance-m", plan["river"],
                             "--confirm-river-coverage"))
            if "road" in plan:
                args.extend(("--roads-within-m", plan["road"]))
        try:
            p = _subprocess(args, timeout=600)
        finally:
            if context is not None:
                # This UUID-named sidecar was created exclusively for this run.
                try:
                    context.unlink(missing_ok=True)
                except OSError:
                    pass
        try:
            row = json.loads(p.stdout)
        except (ValueError, TypeError) as exc:
            raise RuntimeError((p.stderr or "计算没有返回可核对的运行清单。")[-1400:]) from exc
        if p.returncode or row.get("status") != "succeeded" or row.get("validation_passed") is not True:
            raise RuntimeError(str(row.get("error") or p.stderr or "空间校验未通过。")[-1400:])
        expected = s.workspace / "rt" / "runs" / row["run_id"]
        candidate = _candidate(row, expected)
        result = {"revision": row["revision"], "parent": row.get("parent_revision"),
                  "area_m2": row["candidate_area_m2"], "reused": row["node_counts"].get("reused", 0),
                  "delta_m2": row["candidate_area_m2"] - s.baseline["area_m2"] if s.baseline else None,
                  "candidate": str(candidate), "manifest": row["manifest"]}
        try:
            result["geojson"] = _geojson(s, candidate, rev)
        except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired):
            result["map_note"] = "网页预览未生成；可在 QGIS 中打开已验证 GeoPackage。"
        return result


def _candidate(row, expected):
    from geopilot.execution.cache import sha256_file

    if expected.resolve() != expected or not str(row["manifest"]) == str(expected / "run.json"):
        raise ValueError("运行清单不在本会话的工作区。")
    values = [f for f in row["outputs"].values() if isinstance(f, dict)
              and str(f.get("path", "")).endswith("candidate.gpkg")]
    if not values:
        values = [f for f in row["outputs"].values() if isinstance(f, dict)
                  and str(f.get("path", "")).endswith("candidates.gpkg")]
    if not values:
        values = [v for k, v in row["outputs"].items() if "candidate" in k
                  and isinstance(v, dict) and str(v.get("path", "")).endswith(".gpkg")]
    if len(values) != 1:
        raise ValueError("未找到唯一的已验证候选层。")
    entry = values[0]
    path = Path(entry["path"])
    if (not path.is_relative_to(expected) or path.resolve() != path or not path.is_file()
            or path.stat().st_size != entry["size"] or sha256_file(path) != entry["sha256"]):
        raise ValueError("候选层位置或哈希校验失败。")
    return path


def _geojson(s, candidate, rev):
    output = s.directory / f"map-{rev}.geojson"
    backend = ProcessingBackend(s.qgis, timeout_seconds=30)
    backend.executables["ogr2ogr"] = str(s.qgis / "bin" / "ogr2ogr.exe")
    backend._app(
        "ogr2ogr", ["-f", "GeoJSON", "-t_srs", "EPSG:4326", "-lco", "RFC7946=YES",
                    str(output), str(candidate)], directory=s.directory,
    )
    if output.stat().st_size > 2 * 1024 * 1024:
        raise ValueError("网页预览超过限制")
    doc = json.loads(output.read_text(encoding="utf-8"))
    if doc.get("type") != "FeatureCollection":
        raise ValueError("预览不是 GeoJSON 要素集合")
    return {"type": "FeatureCollection", "features": [
        {"type": "Feature", "geometry": f["geometry"], "properties": {}} for f in doc["features"]
    ]}


def _model_json_object(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise ValueError("duplicate JSON key")
        out[key] = value
    return out


def make_server(port, service):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def _ok_host(self):
            return self.headers.get("Host") == f"127.0.0.1:{self.server.server_port}"

        def _response(self, code, value, content_type="application/json; charset=utf-8"):
            payload = value if isinstance(value, bytes) else json.dumps(value, ensure_ascii=False, allow_nan=False).encode()
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Content-Security-Policy",
                             "default-src 'none'; style-src 'self'; script-src 'self'; connect-src 'self'; "
                             "img-src 'self' data:; base-uri 'none'; frame-ancestors 'none'; form-action 'none'")
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self):
            if not self._ok_host():
                return self._response(403, {"error": "Invalid Host"})
            url = urlsplit(self.path)
            files = {"/": ("index.html", "text/html"), "/index.html": ("index.html", "text/html"),
                     "/app.js": ("app.js", "application/javascript"), "/style.css": ("style.css", "text/css")}
            try:
                if url.path in files:
                    name, mime = files[url.path]
                    return self._response(200, (ASSETS / name).read_bytes(), mime + "; charset=utf-8")
                if url.path == "/api/v1/health":
                    return self._response(200, {"version": __version__, "mode": service.model, "model": service.model,
                                                "token": service.token, "qgis_root": str(service.qgis_root or ""),
                                                "demo": service.demo_generator is not None, **service.model_health()})
                if url.path == "/api/v1/job":
                    q = parse_qs(url.query)
                    return self._response(200, service.job(q.get("session_id", [""])[0], q.get("job_id", [""])[0]))
                self._response(404, {"error": "未找到该接口。"})
            except (OSError, ValueError, RuntimeError) as exc:
                self._response(400, {"error": str(exc)[:1600]})

        def do_POST(self):
            origin = f"http://127.0.0.1:{self.server.server_port}"
            nonce = self.headers.get("X-GeoPilot-Token", "")
            if (not self._ok_host() or self.headers.get("Origin") != origin
                    or self.headers.get("Sec-Fetch-Site") == "cross-site"
                    or not nonce.isascii() or not compare_digest(nonce, service.token)):
                return self._response(403, {"error": "拒绝不可信来源或令牌。"})
            if self.headers.get_content_type() != "application/json":
                return self._response(415, {"error": "需要 JSON 请求。"})
            model_actions = {MODEL_TEST_ROUTE: service.test_model, MODEL_SAVE_ROUTE: service.save_model,
                             MODEL_FORGET_ROUTE: service.forget_model}
            if self.path in model_actions:
                return self._post_model_settings(model_actions[self.path])
            actions = {"/api/v1/session": service.create, "/api/v1/message": service.message,
                       "/api/v1/execute": service.execute}
            if self.path not in actions:
                return self._response(404, {"error": "未找到该接口。"})
            try:
                n = int(self.headers.get("Content-Length", "0"))
                if not 0 < n <= MAX_BODY:
                    raise ValueError("输入体积超过限制或为空。")
                body = json.loads(self.rfile.read(n).decode("utf-8"))
                if not isinstance(body, dict):
                    raise ValueError("需要 JSON 对象。")
                return self._response(200, actions[self.path](body))
            except (OSError, ValueError, RuntimeError, TypeError, subprocess.TimeoutExpired) as exc:
                return self._response(400, {"error": str(exc)[:1600]})

        def _post_model_settings(self, action):
            from geopilot.agent.providers import ProviderConfigError, ProviderError

            try:
                lengths = self.headers.get_all("Content-Length", [])
                if len(lengths) != 1 or self.headers.get("Transfer-Encoding") is not None:
                    raise ValueError("invalid request length")
                n = int(lengths[0])
                if not 0 < n <= MAX_MODEL_BODY:
                    raise ValueError("invalid request length")
                self.connection.settimeout(5)
                raw = self.rfile.read(n)
                if len(raw) != n:
                    raise ValueError("incomplete request")
                body = json.loads(raw.decode("utf-8"), object_pairs_hook=_model_json_object)
                if type(body) is not dict:
                    raise ValueError("invalid request")
            except (OSError, ValueError, RecursionError):
                return self._response(400, {"error": "模型设置请求不是有效的 JSON，或超过体积限制。"})
            try:
                result = action(body)
            except (ProviderError, ProviderConfigError) as exc:
                return self._response(400, {"error": str(exc)})
            except (OSError, RuntimeError, TypeError, ValueError):
                return self._response(400, {"error": "模型设置暂不可用，请稍后重试。"})
            return self._response(200, result)

    return ThreadingHTTPServer(("127.0.0.1", port), Handler)


def run(args):
    try:
        if not 1024 <= args.port <= 65535:
            raise ValueError("端口应为 1024–65535。")
        service = LocalAgent(args.workspace, qgis_root=args.qgis_root, model=args.model,
                             demo_generator=args.demo_generator)
        try:
            with make_server(args.port, service) as server:
                url = f"http://127.0.0.1:{server.server_port}/"
                print(f"GeoPilot {__version__} | {url} | model: {args.model}", flush=True)
                if args.open:
                    import webbrowser
                    webbrowser.open(url)
                server.serve_forever()
        finally:
            service.close()
    except KeyboardInterrupt:
        return 0
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"GeoPilot: {exc}", file=sys.stderr)
        return 1

