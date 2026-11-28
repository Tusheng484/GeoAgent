"""Loopback browser entry point for the versioned GeoPilot local agent."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
import csv
from dataclasses import dataclass, field, replace
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import math
import os
from pathlib import Path
import re
from secrets import compare_digest, token_urlsafe
import shutil
import subprocess
import sys
from threading import BoundedSemaphore, Lock, Timer
from time import monotonic
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from geopilot import __version__
from geopilot.agent import engineering, gis_knowledge, imagery_plan, sentinel_plan, vector_plan
from geopilot.agent.providers import ProviderError
from geopilot.execution.scheduler import dated_run_name
from geopilot.tools.processing import ProcessingBackend
from geopilot.tools.registry import VECTOR

ASSETS = Path(__file__).with_name("web_assets")
LOGGER = logging.getLogger(__name__)
ROLES = {"study_area": "研究区", "roads": "道路", "dem": "高程 DEM",
         "built_up": "已建区", "rivers": "河流"}
GEOMETRY = {"study_area": {"polygon"}, "roads": {"line"}, "dem": {"raster"},
            "built_up": {"polygon"}, "rivers": {"line", "polygon"}}
OPTION_KEYS = {"bindings", "dem_metres", "road_class_field", "primary_road_classes",
               "river_coverage", "tolerance_m2", "tolerance_source"}
MAX_BODY = 64 * 1024
MAX_UPLOAD = 256 * 1024 * 1024
MAX_UPLOADS = 20
MAX_MODEL_BODY = 12 * 1024
MODEL_TEST_TTL = 600
MAX_MODEL_TEST_CONFIGS = 16
MODEL_TEST_ROUTE = "/api/v1/model/test"
MODEL_SAVE_ROUTE = "/api/v1/model/save"
MODEL_FORGET_ROUTE = "/api/v1/model/forget"


def register(commands):
    cmd = commands.add_parser("serve", help="Run the local browser agent (127.0.0.1 only)")
    cmd.add_argument("--port", type=int, default=8765)
    cmd.add_argument("--workspace", type=Path, help="Local results workspace (default: ./outputs)")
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
             **{key: row[key] for key in ("band_count", "size", "pixel_size", "spectral_bands", "acquisition_date",
                                         "dem_problem") if key in row},
             "source_name": Path(row["path"]).name if row.get("path") else None,
             "vector_id": f"src_{i:03d}" if row.get("geometry") in VECTOR and not row.get("problem") else None}
            for i, row in enumerate(inventory["layers"], 1)]


@dataclass
class Session:
    project: Path | None
    qgis: Path | None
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
    task_dialogue: engineering.EngineeringDialogue = field(default_factory=engineering.EngineeringDialogue)
    last_result: dict | None = None
    remote_sample: dict | None = None
    vector_turns: tuple[str, ...] = ()
    vector_graph: dict | None = None
    vector_artifacts: dict = field(default_factory=dict)
    vector_history: dict = field(default_factory=dict)
    model_enabled: bool = False
    sentinel_turns: tuple[str, ...] = ()
    sentinel_graph: dict | None = None
    sentinel_baseline: dict | None = None
    imagery_state: dict = field(default_factory=dict)
    imagery_qgis: Path | None = None
    uploads: dict = field(default_factory=dict)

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
    def __init__(self, workspace, *, qgis_root=None, model="rules", demo_generator=None, model_profile_dir=None):
        from geopilot.agent.model_store import ModelStore
        from geopilot.agent.providers import build_model_planner

        self.workspace = workspace.resolve()
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.qgis_root = qgis_root
        self.model = model
        self.demo_generator = demo_generator
        sample = demo_generator.with_name("demo_remote_sensing.py") if demo_generator else None
        self.remote_demo_generator = sample if sample and sample.is_file() else None
        self.token = token_urlsafe(32)
        self.sessions = {}
        self.lock = Lock()
        self._tested_models = {}
        self._model_test_slots = BoundedSemaphore(2)
        self._model_store = ModelStore(model_profile_dir or self.workspace / ".model-profile")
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

    def _probe_model(self, config, *, check_interpretation=False):
        from geopilot.agent.providers import ProviderError, probe_api_model, probe_api_interpretation

        if not self._model_test_slots.acquire(blocking=False):
            raise ProviderError("模型测试请求过多，请稍候重试。")
        try:
            probe_api_model(config)
            return probe_api_interpretation(config) if check_interpretation else None
        finally:
            self._model_test_slots.release()

    def test_model(self, body):
        from geopilot.agent.providers import ProviderConfigError, configure_api_model

        check_interpretation = body.get("check_interpretation", False)
        if type(check_interpretation) is not bool:
            raise ProviderConfigError("解读测试选项必须为布尔值。")
        body = {key: value for key, value in body.items() if key != "check_interpretation"}
        if set(body) == {"saved"} and body["saved"] is True:
            config, _ = self._load_saved_model()
            status = self._probe_model(config, check_interpretation=check_interpretation)
            return {"ok": True, "saved": True, **({"interpretation": status} if status else {})}
        if set(body) != {"endpoint", "model", "api_key"}:
            raise ProviderConfigError("模型测试需要 API 地址、模型名称和 API Key 字段。")
        config = configure_api_model(body["endpoint"], body["model"], body["api_key"])
        status = self._probe_model(config, check_interpretation=check_interpretation)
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
        return {"ok": True, "config_id": config_id, "expires_in": MODEL_TEST_TTL,
                **({"interpretation": status} if status else {})}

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

        standalone = "standalone" in body
        allowed = {"standalone"} if standalone else {"project", "demo"}
        if (set(body) - (allowed | {"qgis_root", "model", "config_id"}) or
                (standalone and body["standalone"] is not True)):
            raise ValueError("未知的会话参数。")
        chosen = body.get("model", "rules" if standalone else "startup")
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

        standalone = body.get("standalone") is True
        root = body.get("qgis_root") or self.qgis_root
        qgis = _path(root, directory=True) if root or not standalone else None
        demo = body.get("demo", False)
        if type(demo) is not bool or (demo and body.get("project")):
            raise ValueError("请选择演示或一个已保存的工程。")
        with self.lock:
            if len(self.sessions) >= 64:
                raise ValueError("当前进程会话数已达上限，请重启本地服务。")
        versions = None if standalone else ProcessingBackend(qgis, timeout_seconds=15).versions()
        sid = uuid4().hex[:16]
        directory = self.workspace / sid
        project = None if demo or standalone else _path(body.get("project"))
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
        inventory = {} if standalone else inspect_source(project, qgis)
        state = Session(project, qgis, directory, inventory, planner, demo, saved_generation=saved_generation,
                        model_enabled=model_mode in {"api", "saved", "cli"})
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
        if standalone:
            return {"session_id": sid, "model_mode": model_mode}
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

    def upload(self, sid, name, length, stream):
        from tempfile import TemporaryDirectory

        s = self.session(sid)
        if (not 0 < length <= MAX_UPLOAD or not name or len(name) > 160 or
                any(char in name for char in '/\\|:<>"?*') or not name.isprintable()):
            raise ValueError("请选择不超过 256 MiB 的本机空间数据文件。")
        suffix = Path(name).suffix.lower()
        if suffix not in {".geojson", ".gpkg", ".tif", ".tiff"}:
            raise ValueError("支持 GeoJSON、单图层 GeoPackage 和 GeoTIFF。")
        with s.lock:
            if s.busy or len(s.uploads) >= MAX_UPLOADS or sum(row[2] for row in s.uploads.values()) + length > 1024**3:
                raise ValueError("当前任务正在运行，或会话文件已达到 20 项 / 1 GiB 上限。")
            directory = s.directory / "uploaded"
            directory.mkdir(exist_ok=True)
            handle = uuid4().hex
            path = directory / (handle + suffix)
            with TemporaryDirectory(prefix=".upload-", dir=directory) as tmp:
                staged = Path(tmp) / "data"
                with staged.open("xb") as target:
                    remaining = length
                    while remaining:
                        block = stream.read(min(1024 * 1024, remaining))
                        if not block:
                            raise ValueError("上传中断，请重新选择文件。")
                        target.write(block)
                        remaining -= len(block)
                staged.rename(path)
            s.uploads[handle] = (path, Path(name).stem, length)
        return {"upload_id": handle}

    def attach_uploads(self, body):
        from geopilot.agent.project_source import inspect_source
        from geopilot.remote_sensing._runtime import imagery_request

        if set(body) - {"session_id", "upload_ids", "qgis_root"}:
            raise ValueError("批量导入参数无效。")
        s, handles = self.session(body.get("session_id")), body.get("upload_ids")
        if (not isinstance(handles, list) or not 1 <= len(handles) <= MAX_UPLOADS or
                not all(isinstance(handle, str) for handle in handles) or len(set(handles)) != len(handles)):
            raise ValueError("请选择 1–20 份不同的数据文件。")
        with s.lock:
            if s.busy or any(handle not in s.uploads for handle in handles):
                raise ValueError("文件不在当前会话，或当前分析仍在运行。")
            qgis = _path(body.get("qgis_root") or s.qgis, directory=True)
            project = s.directory / f"uploaded-{uuid4().hex[:10]}.qgz"
            entries = [{"path": str(s.uploads[handle][0]), "label": s.uploads[handle][1]} for handle in handles]
            imagery_request({"operation": "project", "layers": entries, "output": str(project), "uploaded": True},
                            qgis, timeout=60, pyqgis=True)
            inventory = inspect_source(project, qgis)
            if all(row.get("problem") for row in inventory["layers"]):
                raise ValueError("无法复核本批数据的 CRS、格式或空间图层，请检查文件。")
            s.project, s.inventory, s.qgis, s.demo = project, inventory, qgis, False
            s.baseline = s.proposal = s.drafts = s.last_result = s.accepted_options = s.sentinel_baseline = None
            s.vector_turns, s.sentinel_turns, s.sentinel_graph, s.vector_artifacts = (), (), None, {}
            s.vector_history.clear()
            s.vector_graph = None
            s.imagery_state.clear()
            s.task_dialogue.reset()
            if s.planner is not None:
                s.planner.reset()
            bindings = inventory["suggestions"]
            return {"layers": _public_layers(inventory), "bindings": bindings, "working_crs": inventory["working_crs"],
                    "road_fields": next((row["fields"] for row in inventory["layers"] if row["id"] == bindings.get("roads")), []),
                    "project": str(project)}

    def connect_qgis(self, body):
        if set(body) != {"session_id", "qgis_root"}:
            raise ValueError("请选择本机 QGIS 安装目录。")
        s = self.session(body["session_id"])
        qgis = _path(body["qgis_root"] or self.qgis_root, directory=True)
        with s.lock:
            if s.busy or (s.project and s.qgis != qgis):
                raise ValueError("请在当前任务结束后或新对话中更换 QGIS 安装目录。")
            versions = ProcessingBackend(qgis, timeout_seconds=15).versions()
            if s.qgis != qgis:
                s.proposal = None
            s.qgis = qgis
        return {"version": versions["qgis_processing"].splitlines()[0]}

    def activate_model(self, body):
        from geopilot.agent.providers import api_model_planner

        if set(body) not in ({"session_id", "config_id"}, {"session_id", "saved"}):
            raise ValueError("请选择已测试或已保存的 API 配置。")
        s = self.session(body["session_id"])
        if body.get("saved") is True:
            config, generation = self._load_saved_model()
            with s.lock:
                with self._model_store_lock:
                    if generation != self._saved_generation:
                        raise ValueError("保存的配置已改变，请重试。")
                    self._replace_planner(s, api_model_planner(config), generation)
            return {"model_mode": "saved"}
        config_id = body.get("config_id")
        with self._reserve_tested_model(config_id) as config:
            with s.lock:
                with self.lock:
                    current = self._tested_models.get(config_id)
                    if current is None or current.expires_at <= monotonic():
                        raise ValueError("API 连接测试已过期，请重新测试。")
                    self._replace_planner(s, api_model_planner(config), None)
                    self._drop_tested_model(config_id)
        return {"model_mode": "api"}

    @staticmethod
    def _replace_planner(s, planner, generation):
        if s.busy:
            raise ValueError("当前分析仍在运行。")
        s.planner, s.saved_generation, s.model_enabled = planner, generation, True
        s.vector_turns, s.sentinel_turns, s.sentinel_graph = (), (), None
        s.vector_graph = None
        s.imagery_state.clear()
        s.task_dialogue.reset()
        s.proposal = s.drafts = None

    def open_imagery_project(self, body):
        if set(body) != {"session_id"}:
            raise ValueError("请选择当前影像成果。")
        s = self.session(body["session_id"])
        with s.lock:
            result = (s.last_result or {}).get("result", {})
            if s.busy or result.get("task") != imagery_plan.TASK:
                raise ValueError("当前没有可打开的影像工程。")
            artifact = Path(result["artifacts"][0]["path"])
            if (artifact.name != "imagery.qgz" or not artifact.is_relative_to(s.workspace / "imagery")
                    or not artifact.is_file() or artifact.resolve() != artifact):
                raise ValueError("影像工程已移动或无法打开。")
            qgis = s.imagery_qgis
            app = qgis / "bin" / "qgis-ltr-bin.exe"
            backend = ProcessingBackend(qgis)
            env = dict(backend.env)
            env.pop("QT_QPA_PLATFORM", None)
            for key in tuple(env):
                if key.startswith("GEOPILOT_MODEL_") or key in {"PYTHONHOME", "PYTHONPATH"}:
                    env.pop(key)
            subprocess.Popen([str(app), "--noplugins", "--project", str(artifact)], env=env, cwd=artifact.parent)
        return {"ok": True}

    def message(self, body):
        if set(body) - {"session_id", "text", "options"}:
            raise ValueError("未知的对话参数。")
        s = self.session(body.get("session_id"))
        prompt, opts = body.get("text", ""), body.get("options", {})
        if (not isinstance(prompt, str) or len(prompt) > 2400 or not isinstance(opts, dict)
                or set(opts) - (OPTION_KEYS | {"task_fields", "remote_demo"})):
            raise ValueError("对话文本或确认选项无效。")
        with s.lock:
            if s.busy:
                raise ValueError("当前分析仍在运行。")
            pending_id = s.proposal["id"] if s.proposal else None
            explanation = s.model_enabled and engineering.wants_explanation(prompt)
            kind, _ = engineering.route(prompt)
            result_question = s.last_result is not None and (
                vector_plan.result_question(prompt.strip())
                or (explanation and vector_plan.refers_to_previous(prompt)))
            if kind == "result" or result_question:
                if s.last_result is not None:
                    reply = {"state": "guide", "action": "result", "message": s.last_result["message"],
                             "result": s.last_result["result"], "pending_proposal_id": pending_id}
                    return (self._describe_reply(s, prompt, reply)
                            if result_question or explanation or prompt.strip().startswith("复核") else reply)
                message = ("There is no completed result in this session." if prompt.isascii()
                           else "当前对话还没有已完成的成果。")
                return {"state": "guide", "message": message,
                        "pending_proposal_id": pending_id}
            if answer := gis_knowledge.answer(prompt):
                return {"state": "guide", "message": answer, "pending_proposal_id": pending_id}
            if kind in {"guide", "inventory", "vector_guide"}:
                reply = self._engineering_message(s, prompt, opts)
                return {**reply, "pending_proposal_id": pending_id}
            if explanation and kind is None:
                prior_turns, prior_graph = s.vector_turns, s.vector_graph
                try:
                    reply = self._vector_message(s, prompt, opts, explanation=True)
                finally:
                    if pending_id is not None:
                        s.vector_turns, s.vector_graph = prior_turns, prior_graph
                if reply is not None:
                    return {**reply, "pending_proposal_id": pending_id}
            s.proposal = None
            if kind == "cancel":
                s.sentinel_turns, s.sentinel_graph = (), None
                s.vector_turns, s.vector_graph = (), None
                s.imagery_state.clear()
                return self._describe_reply(s, prompt, self._engineering_message(s, prompt, opts))

            if not explanation and (conflict := engineering.reprojection_conflict(prompt, s.inventory.get("working_crs"))):
                return {"state": "clarify", "message": conflict}
            if not explanation and (issue := self._intent_issue(s, prompt, kind)):
                if not s.model_enabled:
                    s.task_dialogue.reset()
                    s.drafts = None
                    return {"state": "clarify", "message": issue[1]}
                reviewed = self._review_intent(s, prompt, issue)
                if isinstance(reviewed, dict):
                    return reviewed
                prompt = reviewed
                kind, _ = engineering.route(prompt)
            online_form = s.imagery_state and not prompt.strip() and "task_fields" in opts
            online_followup = (s.imagery_state and prompt.strip() and kind is None
                               and imagery_plan.answers_pending(prompt, s.imagery_state))
            if not explanation and sentinel_plan.claims_local_scl(prompt):
                # Explicit local SCL cannot fall back to any no-SCL workflow.
                s.imagery_state.clear()
                return self._sentinel_message(s, prompt)
            if not explanation and (imagery_plan.route(prompt) or online_form or online_followup):
                return self._imagery_message(s, prompt.strip(), opts.get("task_fields", {}))
            if prompt.strip() and not explanation:
                s.imagery_state.clear()
            resolved = None if explanation else self._sentinel_message(s, prompt)
            if resolved is not None:
                return resolved
            resolved = self._vector_message(s, prompt, opts, explanation=explanation)
            if resolved is not None:
                return resolved
            resolved = self._engineering_message(s, prompt, opts)
            if resolved is not None:
                return self._describe_reply(s, prompt, resolved)
            if prompt.strip():
                planner = self._session_planner(s)
                s.drafts = None
                raw = _plan(planner.propose(prompt, has_baseline=s.baseline is not None), s.baseline)
                if "question" in raw:
                    return {"state": "clarify", "message": raw["question"]}
                s.drafts = raw
            if s.drafts is None:
                return self._describe_reply(s, prompt, {"state": "clarify", "message": "请输入 GIS 任务或说明要修改的约束。"})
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
                if (row is None or row.get("problem") or row["geometry"] not in GEOMETRY[role]
                        or (role == "dem" and row.get("dem_problem"))):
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
                reply = {"state": "clarify", "needs": needs, "message": "继续之前请确认：" + "；".join(needs) + "。"}
                return reply if prompt.strip() else self._describe_reply(s, prompt, reply, task="suitability")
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
            reply = {"state": "preview", "proposal_id": pid,
                     "message": summary + "请核对图层及口径后再执行。", "plan": detail}
            return reply if prompt.strip() else self._describe_reply(s, prompt, reply, task="suitability")

    @staticmethod
    def _intent_issue(s, prompt, kind):
        if issue := engineering.unsupported_execution(prompt):
            return "analysis_scope", issue
        if s.project and kind in {"buffer", "ambiguous", "unsupported_remote"}:
            sources = vector_plan.reviewed_sources(s.inventory)
            if vector_plan.refers_to_previous(prompt):
                sources.update(s.vector_artifacts)
            try:
                vector_plan.road_buffer_request(prompt, sources)
            except ValueError as error:
                return "road_geometry", str(error)
        return None

    def _review_intent(self, s, prompt, issue):
        reason, message = issue
        sources = vector_plan.reviewed_sources(s.inventory) if s.project else {}
        active_task = s.task_dialogue.kind
        if s.sentinel_turns:
            active_task = sentinel_plan.TASK
        elif s.vector_graph:
            active_task = vector_plan.TASK
        try:
            result, _ = self._session_planner(s).propose_vector(
                (prompt.strip(),), s.inventory, sources, active_task=active_task, review_reason=reason,
            )
        except ValueError:
            return {"state": "clarify", "message": message}
        if reason != "analysis_scope" and set(result) == {"answer"}:
            return {"state": "guide", "message": result["answer"]}
        if (reason != "analysis_scope" and set(result) == {"clarify", "question"} and isinstance(result["clarify"], str)
                and result["clarify"] in vector_plan.QUESTIONS):
            return {"state": "clarify", "message": result["question"]}
        if set(result) == {"request"} and isinstance(result["request"], str):
            requested = result["request"].strip()
            complete_scope = re.search(rf"(?:^|[，,。；;！!\n])\s*{re.escape(requested)}\s*(?=$|[，,。；;！!\n])", prompt)
            kind, _ = engineering.route(requested)
            executable = kind in engineering.TASKS or kind in {"ambiguous", "suitability"}
            if (requested and complete_scope and not requested.endswith(("?", "？"))
                    and (executable or sentinel_plan.route(requested) or imagery_plan.route(requested))
                    and not self._intent_issue(s, requested, kind) and not engineering.wants_explanation(requested)
                    and not re.match(r"^(?:请\s*)?(?:先\s*)?(?:不(?:要|用|必|需|做|是)|别|无需|禁止|可否|是否|能否"
                                     r"|(?:do not|don't|never|no need|can (?:i|we|you))\b)", requested, re.I)):
                return requested
        return {"state": "clarify", "message": message}

    def _describe_reply(self, s, prompt, reply, *, task=None):
        if not s.model_enabled:
            return reply
        outcome = {"state": reply["state"], **{key: reply[key] for key in ("task", "action") if key in reply}}
        if task is not None:
            outcome.setdefault("task", task)
        if reply.get("fields"):
            outcome["fields"] = [item["key"] for item in reply["fields"]]
        if "needs" in reply:
            outcome["needs_count"] = len(reply["needs"])
        if "result" in reply:
            outcome["result"] = self._result_context(reply["result"])
        started = monotonic()
        try:
            reply["assistant_note"] = self._session_planner(s).describe_outcome(prompt, outcome)
            if "result" in outcome:
                reply["interpretation_status"] = "verified_metrics"
        except ValueError as exc:
            category, status = (exc.category, exc.http_status) if isinstance(exc, ProviderError) else ("configuration", None)
            LOGGER.warning("Model outcome note unavailable: state=%s task=%s category=%s http_status=%s elapsed_ms=%d",
                           outcome["state"], outcome.get("task") or outcome.get("result", {}).get("task"),
                           category, status, (monotonic() - started) * 1000)
            if reply.get("action") == "result":
                reply["interpretation_status"] = "local_fallback"
                reply["message"] += "\n模型解读未通过，以上数值来自本机运行。"
                reply["starters"] = [{"label": "重试模型解读", "prompt": "解释上次结果"}]
        return reply

    @staticmethod
    def _result_context(result):
        recent = {"task": result.get("task", "suitability"), "metrics": result.get("metrics", {}),
                  **{key: result[key] for key in ("area_m2", "delta_m2") if key in result}}
        if result.get("task") == "ndvi_change":
            quality = result.get("quality", {})
            recent["quality"] = {key: quality[key] for key in (
                "status", "threshold", "pixel_count", "common_valid_pixels", "common_valid_fraction",
                "unknown_pixels", "class_counts",
            ) if key in quality}
        if result.get("task") == sentinel_plan.TASK:
            summary = result["parcel_analysis"]
            recent.update({key: summary[key] for key in ("threshold", "cutoff")})
            recent["parcel_coverage"] = {"total": summary["parcel_count"], "assessed": summary["assessed_count"],
                                         "below_cutoff": summary["low_coverage_count"],
                                         "no_grid": summary["no_grid_count"]}
            recent["pixel_classes"] = summary["aoi"]["class_counts"]
        return recent

    def _session_planner(self, s):
        if s.saved_generation is None:
            return s.planner
        with self._model_store_lock:
            if s.saved_generation != self._saved_generation or s.planner is None:
                raise ValueError("已保存的模型配置已改变，请重新选择模型。")
            return s.planner

    def _imagery_message(self, session, text, fields):
        if not isinstance(fields, dict):
            raise ValueError("影像任务参数无效。")
        planner = self._session_planner(session) if session.model_enabled else None
        response, plan = imagery_plan.plan(session.imagery_state, text, fields, session.qgis, planner)
        session.task_dialogue.reset()
        session.sentinel_turns, session.sentinel_graph = (), None
        session.vector_turns, session.vector_graph, session.drafts = (), None, None
        if plan:
            plan["qgis"] = _path(plan["qgis"], directory=True)
            pid = uuid4().hex
            session.proposal = {"id": pid, "task": imagery_plan.TASK, **plan}
            response["proposal_id"] = pid
            session.imagery_state["pending"] = False
        return response if text else self._describe_reply(session, text, response)

    def _sentinel_message(self, s, prompt):
        from geopilot.remote_sensing._runtime import RasterProcessingError

        kind, _ = engineering.route(prompt)
        claimed = sentinel_plan.claims_local_scl(prompt)
        explicit = (kind in {None, "ndvi_change", "remote_choice"} and sentinel_plan.route(prompt)
                    or (claimed and bool(sentinel_plan._FIELD_STATS.search(prompt.casefold()))))
        missing_scope = not explicit and claimed
        baseline = s.sentinel_baseline
        prior_graph = s.sentinel_graph
        local_edit = None
        if not explicit and not missing_scope and kind in {None, "ndvi_change"}:
            if not s.sentinel_turns and baseline and (s.last_result or {}).get("result", {}).get("task") == sentinel_plan.TASK:
                prior_graph = baseline["plan"].graph
            if prior_graph is not None or s.sentinel_turns:
                local_edit = sentinel_plan.revise_parameter(prior_graph, prompt)
        followup = local_edit is not None or (not explicit and not missing_scope and kind in {None, "ndvi_change"} and
                                               bool(s.sentinel_turns) and sentinel_plan.followup(prompt))
        if not (explicit or followup or missing_scope):
            if prompt.strip() and kind not in {"result", "guide", "inventory"}:
                s.sentinel_turns, s.sentinel_graph = (), None
            return None
        if s.project is None:
            return self._describe_reply(s, prompt, {"state": "clarify", "action": "project",
                                        "message": "请加载包含两期本地光谱/SCL、研究区和地块的 QGIS 工程，并选择分析模型。"},
                                        task=sentinel_plan.TASK)
        if not s.model_enabled:
            return {"state": "clarify", "action": "project",
                    "message": "此工具链由模型组装。请在工程设置选择已保存 API、自定义 API 或启动模型，并重新加载同一工程。"}
        planner = self._session_planner(s)
        if explicit or missing_scope:
            s.sentinel_turns = ()
            s.sentinel_graph = None
        s.task_dialogue.reset()
        s.vector_turns, s.vector_graph, s.drafts = (), None, None
        turns = (*s.sentinel_turns, prompt.strip()) if followup else (prompt.strip(),)
        if len(turns) > 3:
            turns = (turns[0], *turns[-2:])
        assets, omitted, project_sig = sentinel_plan.catalog(s.project, s.inventory, s.qgis)
        local_rows = sentinel_plan.evidence(assets, local=True)
        extra = {"candidates": local_rows[:40], "excluded": omitted}
        s.sentinel_turns = turns
        try:
            requirements = sentinel_plan.explicit_requirements(turns, assets)
        except ValueError as error:
            return {"state": "clarify", "message": str(error), **extra}
        if missing_scope:
            return {"state": "clarify", "message": "已保留各期 SCL 掩膜要求。请指定研究区和地块图层，"
                    "以便统计共同覆盖率；不会自动改用内部掩膜或 NoData。", **extra}
        if problem := sentinel_plan.missing(assets):
            return self._describe_reply(s, prompt, {"state": "clarify", "message": problem, **extra}, task=sentinel_plan.TASK)
        previous = prior_graph if followup else None
        response = local_edit
        if response is None:
            response = planner.propose_sentinel(turns, assets, previous, baseline["qa"] if followup and baseline else None)
        s.sentinel_turns = turns
        if set(response) == {"clarify"} and type(response["clarify"]) is str and response["clarify"] in sentinel_plan.QUESTIONS:
            issue = response["clarify"]
            if issue in {"aoi", "parcels"}:
                extra["candidates"] = [row for row in local_rows if row["geometry"] == "polygon"]
            elif issue == "scenes":
                extra["candidates"] = [row for row in local_rows if row["geometry"] != "polygon"]
            reply = {"state": "clarify", "message": sentinel_plan.QUESTIONS[issue], **extra}
            return reply if local_edit is None else self._describe_reply(s, prompt, reply, task=sentinel_plan.TASK)
        try:
            plan = sentinel_plan.compile_plan(response, assets)
            checks = sentinel_plan.check_requirements(plan, assets, requirements)
            review = sentinel_plan.review(plan, assets, s.qgis)
        except (OSError, ValueError, RasterProcessingError) as error:
            message = str(error)[:500]
            if any(word in message.lower() for word in ("same grid", "coarser grid", "must match", "reflectance crs", "fully covered")):
                message = ("所选图层的 CRS、共同网格或研究区覆盖不满足契约。"
                           "请在本机准备同一米制投影与完全对齐的 B04/B08 GeoTIFF；SCL 必须同格或严格对齐的 2 倍粗格。"
                           "然后重新加载工程。校验详情：" + message)
            reply = {"state": "clarify", "message": message, **extra}
            return reply if local_edit is None else self._describe_reply(s, prompt, reply, task=sentinel_plan.TASK)
        s.sentinel_graph = plan.graph
        same_inputs = baseline and baseline["review"]["source_sha256"] == review["source_sha256"]
        reuse = bool(same_inputs and baseline["plan"].a == plan.a and baseline["plan"].b == plan.b
                     and baseline["plan"].aoi == plan.aoi and baseline["plan"].parcels == plan.parcels
                     and baseline["plan"].id_field == plan.id_field and baseline["plan"].threshold == plan.threshold
                     and baseline["plan"].cutoff != plan.cutoff)
        confirmed = sentinel_plan.preview(plan, assets, review, reuse=reuse)
        confirmed["details"].update(checks)
        if local_edit is not None:
            confirmed["details"]["方案来源"] = "继承上一个已校验的方案，按本轮指令更新阈值"
        pid = uuid4().hex
        s.proposal = {"id": pid, "task": sentinel_plan.TASK, "plan": plan, "qgis": s.qgis, "review": review,
                      "project_signature": project_sig, "sentinel_preview": confirmed, "reuse_baseline": baseline if reuse else None}
        reply = {"state": "preview", "task": sentinel_plan.TASK, "title": sentinel_plan.TITLE,
                 "proposal_id": pid, "plan": confirmed,
                 "message": "已核验两期影像、各期 SCL 与研究区/地块。请检查依赖、差值方向和覆盖率口径再执行。"}
        return reply if local_edit is None else self._describe_reply(s, prompt, reply)

    def _vector_message(self, s, prompt, options, *, explanation=False):
        if not prompt.strip() or not s.model_enabled or options.get("remote_demo"):
            return None
        kind, normalized = engineering.route(prompt)
        model_tasks = {*vector_plan.VECTOR_OPS, None, "ambiguous", "slope", "unsupported_remote"}
        if not explanation and (kind not in model_tasks or (s.project is None and kind in vector_plan.VECTOR_OPS)):
            if kind not in {"result", "guide", "inventory", "vector_guide", "remote_choice"}:
                s.vector_turns, s.vector_graph = (), None
            return None
        planner = self._session_planner(s)
        sources = vector_plan.reviewed_sources(s.inventory) if s.project else {}
        follow_up = explanation or vector_plan.follows_previous(normalized, sources)
        if not follow_up:
            s.vector_graph = None
        turns = (*s.vector_turns, prompt.strip()) if follow_up else (prompt.strip(),)
        if len(turns) > 3:
            turns = (turns[0], *turns[-2:])
        recent = None
        refers_to_previous = any(vector_plan.refers_to_previous(turn) for turn in turns)
        explicit_references = tuple(dict.fromkeys(ref for turn in turns for ref in vector_plan.artifact_references(turn)))
        unavailable = [ref for ref in explicit_references if ref not in s.vector_history]
        if unavailable:
            return {"state": "clarify", "message": "本会话没有可用成果：" + "、".join(unavailable)
                    + "。请从本会话的成果卡片选择编号。"}
        sources.update({ref: s.vector_history[ref] for ref in explicit_references})
        if refers_to_previous:
            sources.update(s.vector_artifacts)
        if (refers_to_previous and not explicit_references or explanation) and s.last_result:
            recent = self._result_context(s.last_result["result"])
        compiled, compile_error = None, None
        for correction in (False, True):
            response, labels = planner.propose_vector(turns, s.inventory, sources, recent_result=recent,
                                                      active_task=s.task_dialogue.kind,
                                                      previous_graph=s.vector_graph,
                                                      correct_unknown_reference=correction)
            if explanation or not sources or "steps" not in response:
                break
            if refers_to_previous and not (s.vector_artifacts or explicit_references):
                return {"state": "clarify", "message": "本轮还没有可以参与矢量解算的上次成果。请先生成矢量文件，或指定一个工程图层。"}
            try:
                compiled = vector_plan.compile_plan(response, s.inventory["working_crs"], sources,
                                                    turns=turns, visible_labels=labels)
            except vector_plan.UnknownGraphReference as error:
                if not correction:
                    continue
                compile_error = error
            except ValueError as error:
                compile_error = error
            break
        s.vector_turns = turns
        if (not explanation and sources and vector_plan.requires_buffer(prompt) and "steps" not in response
                and not (set(response) <= {"clarify", "question"} and "clarify" in response)):
            return {"state": "clarify", "message": "本轮明确要求了缓冲距离，模型没有给出对应的矢量方案。请核对图层后重试。"}
        if set(response) == {"answer"}:
            return {"state": "guide", "message": response["answer"]}
        if (set(response) in ({"clarify"}, {"clarify", "question"}) and type(response["clarify"]) is str
                and response["clarify"] in vector_plan.QUESTIONS):
            issue = response["clarify"]
            return {"state": "clarify", "message": response.get("question", vector_plan.QUESTIONS[issue]),
                    "candidates": vector_plan.candidates(sources, polygons_only=issue == "overlay")
                    if issue in {"input", "overlay", "ambiguous"} else []}
        if explanation:
            return {"state": "clarify", "message": "你想了解数据特征、分析原理，还是在 QGIS 中操作的方法？"}
        task = response.get("task")
        if s.project is None and (task in ("project", "slope", "suitability") or "steps" in response):
            return {"state": "clarify", "action": "project", "message": "这项分析需要工程图层。请加载本地 QGIS 工程或打开合成工程。"}
        if set(response) == {"task"} and task in vector_plan.SPECIAL_TASKS:
            if task == imagery_plan.TASK:
                return self._imagery_message(s, prompt, {})
            if task == "sentinel_parcels":
                return {"state": "clarify", "message": sentinel_plan.QUESTIONS["unsupported"]}
            if task == "suitability":
                s.task_dialogue.reset()
                return None
            return self._engineering_message(s, prompt, options, requested=task)
        if set(response) == {"task", "input"} and task == "slope" and type(response["input"]) is str:
            row = vector_plan.reviewed_rasters(s.inventory).get(response["input"])
            if row is not None and not row.get("dem_problem"):
                return self._engineering_message(s, prompt, options, requested=task, model_input=row["id"])
        if set(response) == {"task", "scenes"} and task in engineering.REMOTE_TASKS:
            ids, raster_sources = response["scenes"], vector_plan.reviewed_rasters(s.inventory)
            count = 2 if task == "ndvi_change" else 1
            if (isinstance(ids, list) and len(ids) == count and all(type(i) is str and i in raster_sources for i in ids)
                    and len(set(ids)) == count):
                return self._engineering_message(s, prompt, options, requested=task,
                                                 model_scenes=[raster_sources[i] for i in ids])
        try:
            if compile_error is not None:
                raise compile_error
            if not sources:
                raise ValueError("当前工程没有可用于矢量解算的点、线或面图层。")
            if compiled is None:
                raise ValueError("请明确要处理的图层、分析步骤和期望成果。")
            workflow, preview = compiled
            if not set(explicit_references) <= {source.id for source in workflow.datasets}:
                raise ValueError("方案遗漏了明确引用的历史成果，请按成果编号重新规划。")
            vector_plan.verify_distance_revision(s.vector_graph, response, prompt)
            if any(vector_plan.road_buffer_request(turn, sources) for turn in reversed(turns)):
                vector_plan.check_road_buffer(preview)
            preview["details"].update(vector_plan.task_checks(turns, preview, sources))
            workflow = vector_plan.bind_confirmed_sources(workflow, sources, preview)
        except ValueError as error:
            return {"state": "clarify", "message": str(error)[:1000],
                    "candidates": vector_plan.candidates(sources)}
        s.task_dialogue.reset()
        s.drafts = None
        s.vector_graph = response
        pid = uuid4().hex
        s.proposal = {"id": pid, "task": vector_plan.TASK, "workflow": workflow, "qgis": s.qgis,
                      "vector_preview": preview}
        return {"state": "preview", "task": vector_plan.TASK, "title": vector_plan.TITLE,
                "proposal_id": pid, "message": "已检查工程并生成矢量方案。请核对图层、步骤依赖和成果，再确认执行。",
                "plan": preview}

    @staticmethod
    def _bind_spectral_metadata(task, values, inventory, model_scenes):
        count = 2 if task == "ndvi_change" else 1
        rows = model_scenes or [row for row in vector_plan.reviewed_rasters(inventory).values()
                                 if {"B04", "B08"} <= row.get("spectral_bands", {}).keys()]
        if len(rows) != count or not all({"B04", "B08"} <= row.get("spectral_bands", {}).keys() for row in rows):
            return
        if count == 2:
            dates = [row.get("acquisition_date") for row in rows]
            if all(dates) and dates[0] != dates[1]:
                rows = sorted(rows, key=lambda row: row["acquisition_date"])
            elif not model_scenes:
                return
            values.setdefault("threshold", 0.2)
        for period, row in zip(("a", "b"), rows):
            path_key = f"path_{period}"
            if not values.get(path_key) or values[path_key] == row["path"]:
                if not values.get(path_key):
                    values[path_key] = row["path"]
                values.setdefault(f"red_{period}", row["spectral_bands"]["B04"])
                values.setdefault(f"nir_{period}", row["spectral_bands"]["B08"])

    def _engineering_message(self, s, prompt, options, *, requested=None, model_input=None, model_scenes=None):
        kind, normalized = engineering.route(prompt)
        if requested:
            kind = requested
        dialogue = s.task_dialogue
        if kind == "cancel":
            dialogue.reset()
            s.drafts = None
            if s.planner is not None:
                s.planner.reset()
            return {"state": "guide", "action": "cancel", "message": "已取消本轮方案。可以描述下一项任务。"}
        if kind == "guide":
            return engineering.guide(engineering.GUIDE, (("矢量工具", "矢量工具"), ("遥感影像", "遥感任务"),
                                                        ("DEM 坡度", "从 DEM 生成坡度栅格")))
        if kind == "vector_guide":
            return engineering.guide("选择一项矢量操作，或直接说出数据、分析目标和要求。", engineering.VECTOR_STARTERS)
        if kind == "result":
            if s.last_result is None:
                return {"state": "guide", "message": "当前对话还没有已完成的成果。"}
            return {"state": "guide", "action": "result", "message": s.last_result["message"],
                    "result": s.last_result["result"]}
        if kind in {"unsupported_remote", "remote_choice"}:
            return engineering.clarify_remote_method()
        if kind == "ambiguous":
            if s.project is None:
                return {"state": "clarify", "action": "project", "message": "这项分析需要先加载 QGIS 工程；复合矢量分析需要选择模型。"}
            return {"state": "guide", "message": "多步矢量分析可在工程设置中选择 API 或启动模型后执行。本地规则模式一次处理一个工具。"}
        if kind == "suitability":
            dialogue.reset()
        task = kind or dialogue.kind
        if task not in engineering.REMOTE_TASKS and s.project is None:
            if task in engineering.TASKS or task == "suitability":
                return {"state": "clarify", "action": "project", "message": "这项任务需要已保存的 QGIS 工程。请打开工程或合成示例，系统会保留这条指令。"}
            return {"state": "guide", "message": engineering.GUIDE}
        if kind == "inventory":
            return engineering.overview(s.inventory, prompt)
        if task not in engineering.TASKS:
            return None
        s.drafts = None
        if kind and kind != dialogue.kind and s.planner is not None:
            s.planner.reset()
        provided = options.get("task_fields", {})
        if kind and dialogue.kind and kind != dialogue.kind:
            provided = {}
        road_buffer = False
        if kind == "buffer":
            try:
                road_buffer = vector_plan.road_buffer_request(normalized, vector_plan.reviewed_sources(s.inventory))
            except ValueError as error:
                return {"state": "clarify", "message": str(error)}
        draft = engineering.EngineeringDialogue(dialogue.kind, dict(dialogue.values), dialogue.road_buffer)
        issue = draft.update(kind, normalized, provided, s.inventory, road_buffer=road_buffer)
        if model_input and not provided.get("input"):
            draft.values["input"] = model_input
        if task in engineering.REMOTE_TASKS and s.project and (kind or model_scenes):
            self._bind_spectral_metadata(task, draft.values, s.inventory, model_scenes)
        form = draft.form(s.inventory, s.qgis is None, self.remote_demo_generator is not None)
        s.task_dialogue = dialogue = draft
        if options.get("remote_demo") is True and task in engineering.REMOTE_TASKS:
            qgis_path = dialogue.values.get("qgis_root") or s.qgis
            if not qgis_path:
                issue = "请先填写 QGIS 安装目录，再载入合成影像。"
            else:
                sample = self._remote_demo(s, _path(qgis_path, directory=True))
                demo_fields = sample if task == "ndvi_change" else {
                    key: sample[key] for key in ("path_a", "red_a", "nir_a", "mask_confirmed")
                }
                dialogue.values.update(demo_fields)
                issue = None
                form = dialogue.form(s.inventory, s.qgis is None, self.remote_demo_generator is not None)
        issue = issue or dialogue.missing(form["fields"])
        if issue:
            if kind == "ndvi_change":
                issue += (" 本表使用影像内掩膜或 NoData。若要使用各期 SCL 并汇总地块，请输入"
                          "「按各期 SCL 掩膜比较两期 NDVI，并统计地块覆盖率」。")
            return {**form, "state": "clarify", "message": issue}
        try:
            if task in engineering.REMOTE_TASKS:
                from geopilot.agent.project_source import _snapshot

                qgis = _path(dialogue.values.get("qgis_root") or s.qgis, directory=True)
                path_fields = ("path_a", "path_b") if task == "ndvi_change" else ("path_a",)
                paths = [_path(dialogue.values[field].strip()) for field in path_fields]
                stamps = {path: _snapshot(path, raster=True) for path in paths}
                workflow, details = engineering.plan_remote(dialogue.values, paths, qgis)
                if any(_snapshot(path, raster=True) != stamp for path, stamp in stamps.items()):
                    raise ValueError("影像在检查期间发生变化，请重新生成方案。")
            else:
                workflow, details = engineering.plan_engineering(task, dialogue.values, s.inventory)
                qgis, stamps = s.qgis, None
        except (OSError, RuntimeError, ValueError) as error:
            return {**form, "state": "clarify", "message": str(error)[:1200]}
        pid = uuid4().hex
        s.proposal = {"id": pid, "task": task, "workflow": workflow, "qgis": qgis, "stamps": stamps}
        return {**form, "state": "preview", "proposal_id": pid,
                "message": f"已生成「{form['title']}」方案。请核对输入、处理口径和成果类型。",
                "plan": {"details": details}}

    def _remote_demo(self, s, qgis):
        if self.remote_demo_generator is None:
            raise ValueError("当前服务未配置合成影像示例。")
        if s.remote_sample is not None:
            return s.remote_sample
        directory = s.directory / ("ndvi-demo-" + uuid4().hex[:6])
        env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1]), PYTHONUTF8="1")
        for name in tuple(env):
            if name.startswith("GEOPILOT_MODEL_"):
                env.pop(name)
        proc = subprocess.run([sys.executable, "-B", str(self.remote_demo_generator), str(directory),
                               "--qgis-root", str(qgis)], capture_output=True, encoding="utf-8",
                              errors="replace", timeout=90, env=env)
        if proc.returncode:
            raise RuntimeError((proc.stderr or "合成影像生成失败。")[-1200:])
        sample = json.loads((directory / "intent.json").read_text(encoding="utf-8"))
        s.remote_sample = {"path_a": str(directory / "scene_a.tif"), "path_b": str(directory / "scene_b.tif"),
                           "red_a": sample["scene_a"]["red_band"], "nir_a": sample["scene_a"]["nir_band"],
                           "red_b": sample["scene_b"]["red_band"], "nir_b": sample["scene_b"]["nir_band"],
                           "threshold": sample["threshold"], "mask_confirmed": True}
        return s.remote_sample

    def execute(self, body):
        if set(body) != {"session_id", "proposal_id", "confirmation"} or body["confirmation"] is not True:
            raise ValueError("执行要求明确确认当前方案。")
        s = self.session(body["session_id"])
        with s.lock:
            if s.busy or s.proposal is None or s.proposal["id"] != body["proposal_id"]:
                raise ValueError("方案已过期、已执行或任务正在运行。")
            proposal, s.proposal = s.proposal, None
            s.busy = True
            if "workflow" not in proposal and proposal.get("task") not in {sentinel_plan.TASK, imagery_plan.TASK}:
                s.counter += 1
            jid = uuid4().hex
            rev = f"V{s.counter}"
            if proposal.get("task") == sentinel_plan.TASK:
                title = sentinel_plan.TITLE
            elif proposal.get("task") == imagery_plan.TASK:
                title = imagery_plan.TITLE
            elif proposal.get("task") == vector_plan.TASK:
                title = vector_plan.TITLE
            else:
                title = engineering.TASKS[proposal["task"]] if "workflow" in proposal else rev
            s.jobs[jid] = {"state": "running", "message": f"正在运行 {title}。"}
            self.pool.submit(self._run, s, jid, rev, proposal)
            return {"job_id": jid, "state": "running"}

    def job(self, sid, jid):
        s = self.session(sid)
        with s.lock:
            if jid not in s.jobs:
                raise ValueError("本会话中没有该任务。")
            return s.jobs[jid]

    @staticmethod
    def _failure_recovery(error, *, online=False):
        message = str(error).casefold()
        if any(token in message for token in ("已变更", "has changed", "changed since", "stale", "digest mismatch")):
            return ({"code": "stale", "action": "replan", "label": "重新检查影像条件",
                     "guidance": "重新核对场景与范围，再生成新方案。"} if online else
                    {"code": "stale", "action": "project", "label": "打开工程设置",
                     "guidance": "原确认已失效，请重新加载工程。若改动的是历史成果，应重新生成该成果。"})
        if isinstance(error, (TimeoutError, subprocess.TimeoutExpired)) or any(
            token in message for token in ("timed out", "timeout", "超时", "http 429", "temporarily unavailable")
        ):
            return {"code": "temporary", "action": "replan", "label": "恢复上次指令",
                    "guidance": "可能是超时或临时服务故障。检查工具或网络后重新生成并确认方案。"}
        if isinstance(error, PermissionError) or any(
            token in message for token in ("permission denied", "access is denied", "no space", "磁盘空间", "拒绝访问",
                                            "qgis_process not found", "qml not found", "qgis ltr 安装目录")
        ):
            return {"code": "environment", "action": "project", "label": "打开工程设置",
                    "guidance": "检查 QGIS 路径、输出目录权限和可用磁盘空间。"}
        return {"code": "analysis", "action": "replan", "label": "恢复上次指令",
                "guidance": "核对日志、输入和参数，再生成新方案；不会重复执行旧方案。"}

    def _run(self, session, jid, revision, proposal):
        sentinel = proposal.get("task") == sentinel_plan.TASK
        online = proposal.get("task") == imagery_plan.TASK
        general = "workflow" in proposal or sentinel or online
        try:
            if sentinel:
                result, message = self._execute_sentinel(session, jid, proposal)
            elif online:
                result, message = self._execute_imagery(session, jid, proposal)
            elif general:
                result, message = self._execute_engineering(session, proposal)
            else:
                result = self._execute_revision(session, revision, proposal)
                message = f"{revision} 校验通过，候选面积 {result['area_m2']:,.2f} m²，复用 {result['reused']} 个节点。"
                if result["delta_m2"] is not None:
                    message += f" 比上一版 {result['delta_m2']:+,.2f} m²。"
        except Exception as exc:
            reply = {"state": "failed", "message": str(exc)[:2200] or "分析失败。",
                     "recovery": self._failure_recovery(exc, online=online)}
            with session.lock:
                session.jobs[jid] = reply
                if proposal.get("reuse_rejected"):
                    session.sentinel_baseline = None
                session.busy = False
            return
        reply = {"state": "succeeded", "message": message, "result": result}
        with session.lock:
            if not general:
                session.baseline = result
                session.accepted_options = proposal["options"]
                session.drafts = None
                if session.planner is not None:
                    session.planner.reset()
            if proposal.get("task") == vector_plan.TASK:
                published = proposal.get("published_vectors", {})
                if published:
                    session.vector_artifacts = published
                    for entry in result["artifacts"]:
                        if ref := entry.get("reference_id"):
                            source = published[entry["reuse_id"]]
                            session.vector_history[ref] = replace(source, handle=ref, label=entry["label"])
                    # Keep recent handles in memory; immutable local snapshots remain on disk.
                    while len(session.vector_history) > 128:
                        session.vector_history.pop(next(iter(session.vector_history)))
                    if any(source.id.startswith(("prev_", "art_")) for source in proposal["workflow"].datasets):
                        session.vector_turns, session.vector_graph = (), None
            if sentinel:
                session.sentinel_baseline = proposal["sentinel_result"]
            if online:
                session.imagery_qgis = proposal["qgis"]
            session.last_result = session.jobs[jid] = reply
            session.busy = False

    @staticmethod
    def _execute_imagery(session, jid, proposal):
        from geopilot.tools import imagery

        output = session.workspace / "imagery" / dated_run_name(jid)
        report = imagery.prepare_imagery(proposal["scenes"], proposal["bbox"], output,
                                         resolution=proposal["resolution"], qgis_root=proposal["qgis"], qgis_project=True)
        metrics = {f"{name.upper()} 共同有效像元": f"{row['paired_pixels']:,} / {report['aoi_pixels']:,}"
                   for name, row in report["changes"].items()}
        metrics.update({f"{name.upper()} 平均变化": f"{row['mean_b_minus_a']:+.4f}"
                        for name, row in report["changes"].items() if row["mean_b_minus_a"] is not None})
        artifacts = [{"label": label, "path": str(output / name)} for name, label in
                     [("imagery.qgz", "QGIS 影像工程"), ("imagery.json", "场景、网格与覆盖报告"),
                      *((name, name.removesuffix(".tif")) for name in report["files"])]]
        message = f"已处理 {len(report['scenes'])} 期影像，成果与 QGIS 工程已保存。"
        if report["changes"] and all(row["status"] == "no_valid_overlap" for row in report["changes"].values()):
            message += "两期没有共同有效观测，无法估计变化。"
        return {"task": imagery_plan.TASK, "title": imagery_plan.TITLE, "metrics": metrics,
                "artifacts": artifacts, "reused": 0}, message

    def _execute_sentinel(self, session, jid, proposal):
        from geopilot.agent.project_source import _read_project
        from geopilot.remote_sensing.sentinel_parcels import (
            SentinelReuseUnavailable, reuse_sentinel_cutoff, run_sentinel_parcels,
        )

        _, stamp, digest = _read_project(session.project)
        if (stamp, digest) != proposal["project_signature"]:
            raise ValueError("已保存工程在预览后发生变化，请重新加载并检查。")
        plan, review, baseline = proposal["plan"], proposal["review"], proposal["reuse_baseline"]
        parent = session.workspace / "sentinel-runs"
        parent.mkdir(parents=True, exist_ok=True)
        if parent.resolve() != parent:
            raise ValueError("Sentinel 成果目录不是规范的本机路径。")
        dates = "-".join(review["scenes"][period]["acquired_at"][:10].replace("-", "") for period in ("a", "b"))
        label = f"{dates}-{'coverage-revision' if baseline else 'ndvi-parcels'}"
        output = parent / dated_run_name(f"{label}-{jid}")
        kwargs = {"review_token": review["review_token"], "parcel_id_field": plan.id_field,
                  "threshold": plan.threshold, "low_coverage_below": plan.cutoff}
        if baseline:
            try:
                files = reuse_sentinel_cutoff(plan.a, plan.b, plan.aoi, plan.parcels, output,
                                              baseline=baseline["files"],
                                              baseline_statistics_sha256=baseline["files"].statistics_sha256, **kwargs)
            except SentinelReuseUnavailable:
                proposal["reuse_rejected"] = True
                raise ValueError("上次成果无法再校验。本轮未发布；请重新生成一个完整计算方案。") from None
        else:
            files = run_sentinel_parcels(plan.a, plan.b, plan.aoi, plan.parcels, output, qgis_root=proposal["qgis"], **kwargs)
        report_bytes = files.statistics.read_bytes()
        if sha256(report_bytes).hexdigest() != files.statistics_sha256:
            raise ValueError("成果报告已变化，未采用其中的统计。请重新运行。")
        report = json.loads(report_bytes)
        aoi, parcels = report["aoi"], report["parcels"]
        summary = {"status": aoi["status"], "total": aoi["total"], "joint_valid": aoi["joint_valid"],
                   "unknown": aoi["unknown"], "coverage": aoi["coverage"], "parcel_count": len(parcels),
                   "low_coverage_count": sum(row["low_coverage"] is True for row in parcels.values()),
                   "no_grid_count": sum(row["status"] == "no_grid_support" for row in parcels.values())}
        summary["assessed_count"] = summary["parcel_count"] - summary["no_grid_count"]
        proposal["sentinel_result"] = {"files": files, "plan": plan, "review": review, "qa": summary}
        local_table = files.statistics.with_suffix(".csv")
        columns = ("total", "a_valid", "b_valid", "joint_valid", "unknown", "coverage", "mean_a_paired",
                   "mean_b_paired", "mean_delta", "low_coverage", "status")
        with local_table.open("x", encoding="utf-8-sig", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(("parcel_id", *columns, "decrease", "stable", "increase"))
            for ident, row in parcels.items():
                excel_safe = "'" + ident if ident.lstrip().startswith(("=", "+", "-", "@")) else ident
                writer.writerow((excel_safe, *(row[key] for key in columns),
                                 *(row["class_counts"][key] for key in ("decrease", "stable", "increase"))))
        approved = output / "confirmed-plan.json"
        _write(approved, {"schema_version": 1, "run_id": jid, "review": review, **proposal["sentinel_preview"],
                          "execution": "coverage_cutoff_only" if baseline else "fused_gdal_windows",
                          "reuse": report.get("reuse")})
        items = [{"id": ident, **row} for ident, row in list(parcels.items())[:100]]
        metrics = {"共同有效 / 研究区像元": f"{aoi['joint_valid']} / {aoi['total']}",
                   "共同覆盖率": f"{aoi['coverage']:.1%}", "未知像元": aoi["unknown"],
                   "低覆盖地块 / 可评估地块": f"{summary['low_coverage_count']} / {summary['assessed_count']}",
                   "无格网支持地块": summary["no_grid_count"]}
        if aoi["mean_delta"] is not None:
            metrics["研究区平均 ΔNDVI"] = aoi["mean_delta"]
        artifacts = [{"label": label, "path": str(path)} for label, path in (
            ("NDVI 差值 GeoTIFF", files.delta), ("地块覆盖与变化 JSON", files.statistics),
            ("地块覆盖 CSV", local_table), ("已确认方案与输入证据", approved))]
        result = {"task": sentinel_plan.TASK, "title": sentinel_plan.TITLE, "metrics": metrics,
                  "artifacts": artifacts, "parcel_analysis": {**summary, "aoi": aoi, "parcels": items,
                  "outside_aoi": report["outside_aoi"], "threshold": plan.threshold, "cutoff": plan.cutoff,
                  "cutoff_reused": bool(baseline)}}
        prefix = (f"已复用已核验差值，按 {plan.cutoff:.1%} 的覆盖阈值更新低覆盖标记。"
                  if baseline else "双期 NDVI 和地块覆盖统计已完成。")
        if aoi["status"] == "no_valid_overlap":
            return result, prefix + "研究区内没有两期共同有效观测，不能判断变化。"
        message = (prefix + f"研究区共同覆盖 {aoi['coverage']:.1%}。"
                   f"{summary['assessed_count']} 个可评估地块中，{summary['low_coverage_count']} 个低于覆盖阈值。")
        if summary["no_grid_count"]:
            message += f"另有 {summary['no_grid_count']} 个地块不含格网像元中心，无法计算覆盖率。"
        return result, message

    def _execute_engineering(self, session, proposal):
        from geopilot.agent.project_source import _snapshot, inspect_source
        from geopilot.execution.cache import NodeCache
        from geopilot.execution.scheduler import run_workflow

        task, qgis = proposal["task"], proposal["qgis"]
        title = vector_plan.TITLE if task == vector_plan.TASK else engineering.TASKS[task]
        if task in engineering.REMOTE_TASKS:
            if any(_snapshot(path, raster=True) != stamp for path, stamp in proposal["stamps"].items()):
                raise ValueError("影像自方案检查后已变更，请重新生成方案。")
        elif inspect_source(session.project, qgis)["review_token"] != session.inventory["review_token"]:
            raise ValueError("工程或输入图层自载入后已变更，请重新加载工程。")
        work = session.workspace / "tasks"
        backend = ProcessingBackend(qgis)
        group = task
        if task == vector_plan.TASK:
            operations = [step["operation"] for step in proposal["vector_preview"]["steps"]
                          if not step["local_preparation"]]
            group = operations[0] if len(operations) == 1 else "vector-chain"
        run = run_workflow(proposal["workflow"], work, backend=backend, cache=NodeCache(work / "cache"),
                           run_group=group.replace("_", "-"))
        if run.status != "succeeded":
            raise RuntimeError(f"{run.error or '分析失败'}。运行清单：{run.manifest}")
        if task == vector_plan.TASK:
            result, message, published = self._vector_result(run, session.directory, proposal["vector_preview"],
                                                              proposal["workflow"].working_crs)
            proposal["published_vectors"] = published
            return result, message
        labels = {"ndvi_a": "A 期 NDVI", "ndvi_b": "B 期 NDVI", "ndvi_delta": "NDVI 差值",
                  "ndvi_classes": "变化分级", "ndvi_statistics": "质量与统计报告"}
        artifacts = [{"label": labels.get(name, title), "path": str(artifact.path)}
                     for name, artifact in run.outputs.items()]
        artifacts.append({"label": "运行清单", "path": str(run.manifest)})
        result = {"task": task, "title": title, "artifacts": artifacts,
                  "reused": sum(node.status == "reused" for node in run.nodes)}
        message = f"「{title}」已完成。"
        if task == "ndvi_change":
            report = json.loads(run.outputs["ndvi_statistics"].path.read_text(encoding="utf-8"))
            result["quality"] = {key: report[key] for key in ("status", "threshold", "pixel_count", "common_valid_pixels",
                                                             "common_valid_fraction", "unknown_pixels", "class_counts",
                                                             "scene_a", "scene_b", "qa")}
            if report["status"] == "no_valid_overlap":
                message += "两期没有共同有效观测，无法判断 NDVI 变化。"
            else:
                message += (f"共同有效观测 {report['common_valid_pixels']:,}/{report['pixel_count']:,} "
                            f"像元（{report['common_valid_fraction']:.1%}）。变化统计以共同有效像元为分母。")
        elif task == "ndvi":
            path = run.outputs[task].path
            info = backend._json(backend._app("gdalinfo", ["-json", str(path)], directory=path.parent).stdout, "gdalinfo")
            report = json.loads(info["metadata"][""]["GEOPILOT_DIAGNOSTICS"])
            valid, total = report["valid_pixels"], report["total_pixels"]
            result["metrics"] = {"有效像元": valid, "无效像元": total - valid}
            message += f"有效观测 {valid:,}/{total:,} 像元。" if valid else "该影像没有有效观测。"
        elif task == "summarize_area":
            report = json.loads(run.outputs[task].path.read_text(encoding="utf-8"))
            result["metrics"] = {"面积（m²）": report["area_m2"], "要素": report["feature_count"]}
            message += f"共 {report['feature_count']:,} 个要素，投影平面面积合计 {report['area_m2']:,.2f} m²。"
        return result, message

    @staticmethod
    def _vector_result(run, directory, preview, working_crs):
        from hashlib import sha256
        from geopilot.execution.cache import sha256_file

        prefix = sha256(run.run_id.encode("utf-8")).hexdigest()[:24]
        artifacts, metrics, published, area_summaries = [], {}, {}, []
        for i, row in enumerate(preview["outputs"], 1):
            artifact = run.outputs[row["id"]]
            entry = {"label": row["label"], "path": str(artifact.path), "kind": artifact.kind,
                     "sha256": artifact.sha256, "step_id": row["id"]}
            if artifact.kind in VECTOR:
                handle = f"prev_{i:03d}"
                entry["reuse_id"] = handle
                entry["reference_id"] = f"art_{prefix}_{i:03d}"
                # Keep a separate hash-checked copy outside the run workspace. The
                # scheduler never accepts its active run or cache tree as input.
                snapshot = directory / "published-vectors" / run.run_id / (handle + ".gpkg")
                snapshot.parent.mkdir(parents=True, exist_ok=True)
                if snapshot.parent.resolve() != snapshot.parent:
                    raise ValueError("成果复用目录不是规范的本机路径。")
                with artifact.path.open("rb") as source, snapshot.open("xb") as target:
                    shutil.copyfileobj(source, target, length=1024 * 1024)
                if sha256_file(snapshot) != artifact.sha256:
                    raise RuntimeError("刚生成的矢量成果发生变化，无法保存为可复用输入。")
                published[handle] = vector_plan.Source(handle, "上次矢量成果 · " + row["label"], artifact.kind,
                                                       working_crs, snapshot, artifact.sha256,
                                                       expected_sha256=artifact.sha256)
            artifacts.append(entry)
            if artifact.kind == "json":
                report = json.loads(artifact.path.read_text(encoding="utf-8"))
                metrics.update({f"{row['id']} · 面积（m²）": report["area_m2"],
                                f"{row['id']} · 要素数": report["feature_count"]})
                area_summaries.append(f"「{row['label']}」统计 {report['feature_count']:,} 个要素，"
                                      f"投影平面面积合计 {report['area_m2']:,.2f} m²。")
        confirmed = run.manifest.with_name("confirmed-plan.json")
        refs = [{key: entry[key] for key in ("reference_id", "step_id", "sha256")}
                for entry in artifacts if "reference_id" in entry]
        _write(confirmed, {"schema_version": 1, "run_id": run.run_id, **preview, "artifact_references": refs})
        artifacts.append({"label": "已确认方案与输入证据", "path": str(confirmed)})
        artifacts.append({"label": "运行清单", "path": str(run.manifest)})
        reused = sum(node.status == "reused" for node in run.nodes)
        result = {"task": vector_plan.TASK, "title": vector_plan.TITLE, "artifacts": artifacts, "run_id": run.run_id,
                  "metrics": metrics, "reused": reused}
        message = f"矢量工具链已完成，共 {len(run.outputs)} 项分析成果，复用 {reused} 个已校验节点。"
        if area_summaries:
            message += "".join(area_summaries)
        elif any(source.geometry == "polygon" for source in published.values()):
            message += "已保存面图层。需要面积和要素数时，可对上次成果运行面积统计。"
        return result, message, published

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
            if urlsplit(self.path).path == "/api/v1/upload":
                return self._post_upload()
            if self.headers.get_content_type() != "application/json":
                return self._response(415, {"error": "需要 JSON 请求。"})
            model_actions = {MODEL_TEST_ROUTE: service.test_model, MODEL_SAVE_ROUTE: service.save_model,
                             MODEL_FORGET_ROUTE: service.forget_model}
            if self.path in model_actions:
                return self._post_model_settings(model_actions[self.path])
            actions = {"/api/v1/session": service.create, "/api/v1/message": service.message,
                       "/api/v1/execute": service.execute, "/api/v1/attach-uploads": service.attach_uploads,
                       "/api/v1/connect-qgis": service.connect_qgis, "/api/v1/activate-model": service.activate_model,
                       "/api/v1/open-imagery": service.open_imagery_project}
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

        def _post_upload(self):
            self.close_connection = True
            try:
                lengths = self.headers.get_all("Content-Length", [])
                if (self.headers.get_content_type() != "application/octet-stream" or len(lengths) != 1 or
                        self.headers.get("Transfer-Encoding") is not None):
                    raise ValueError("需要带长度的文件上传。")
                self.connection.settimeout(30)
                query = parse_qs(urlsplit(self.path).query, max_num_fields=2)
                if set(query) != {"session_id", "name"}:
                    raise ValueError("上传需要会话编号和文件名。")
                result = service.upload(query["session_id"][0], query["name"][0], int(lengths[0]), self.rfile)
                return self._response(200, result)
            except (OSError, ValueError) as exc:
                return self._response(400, {"error": str(exc)[:800]})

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
        workspace = args.workspace
        model_profile_dir = None
        if workspace is None:
            workspace = Path.cwd() / "outputs"
            model_profile_dir = (Path.home() / "gp-agent").resolve() / ".model-profile"
        service = LocalAgent(workspace, qgis_root=args.qgis_root, model=args.model,
                             demo_generator=args.demo_generator, model_profile_dir=model_profile_dir)
        try:
            with make_server(args.port, service) as server:
                url = f"http://127.0.0.1:{server.server_port}/"
                print(f"GeoPilot {__version__} | {url} | model: {args.model}", flush=True)
                print(f"成果工作区 {service.workspace}", flush=True)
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

