"use strict";
const $ = (id) => document.getElementById(id);
const state = { token: "", session: "", proposal: null, busy: false, job: "", path: "", current: null, previous: null, modelConfig: "", modelExpires: 0, modelTimer: 0, startupModel: "rules", rememberAvailable: false, saved: null, sessionMode: "", taskForm: null, resume: "", project: false, latestSuitability: null, latestResult: null };
const roles = {
  study_area: "研究区", roads: "道路", dem: "数字高程模型（DEM）", built_up: "已建区", rivers: "河流中心线或水域面",
};
const transcript = $("transcript");
const threadScroll = $("thread-scroll");
const input = $("message-text");
const suggestions = [...document.querySelectorAll(".suggestion")];
const fields = $("binding-fields");
const numberFormat = new Intl.NumberFormat("zh-CN", { maximumFractionDigits: 3 });

function make(tag, cls, value) {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (value != null) node.textContent = String(value);
  return node;
}

function text(value) {
  if (typeof value === "string") return value;
  if (typeof value === "number" || typeof value === "boolean") return String(value);
  if (Array.isArray(value)) return value.map(text).filter(Boolean).join("、");
  if (value && typeof value === "object") return text(value.message || value.msg || value.detail || value.label || value.name || value.error);
  return "";
}

function replyText(data, fallback) {
  return [text(data.message) || fallback, text(data.assistant_note)].filter(Boolean).join("\n\n");
}

function tell(value, kind = "assistant") {
  $("welcome").hidden = true;
  const node = make("article", "message " + kind);
  const label = make("div", "message-label");
  if (kind !== "user") label.append(make("span", "chat-avatar", "G"));
  label.append(document.createTextNode(kind === "user" ? "你" : "GeoPilot"));
  node.append(label, make("div", "message-body", value));
  transcript.append(node);
  scrollThread();
  return node;
}

function scrollThread() {
  threadScroll.scrollTop = threadScroll.scrollHeight;
}

function insertReference(reference) {
  if (input.disabled) return;
  const existing = input.value.trimEnd();
  const next = (existing ? existing + " " : "") + reference;
  if (next.length <= input.maxLength) input.value = next;
  input.focus();
}

function flag(id, value, kind = "") {
  $(id).textContent = value;
  $(id).className = "panel-tag" + (kind ? " " + kind : "");
}

function openResults(open) {
  $("result-panel").hidden = !open;
  $("result-toggle").setAttribute("aria-expanded", String(open));
}

function controls() {
  const free = !!state.token && !state.busy && !state.job;
  const apiReady = $("model-mode").value !== "api" || (!!state.modelConfig && Date.now() < state.modelExpires);
  for (const id of ["load-project", "load-demo"]) $(id).disabled = !free || !apiReady;
  for (const id of ["qgis-root", "project-path", "model-mode", "model-endpoint", "model-name", "model-key", "test-model", "reset-model", "forget-model", "confirm-forget-model", "cancel-forget-model"]) $(id).disabled = !free;
  $("remember-controls").hidden = !state.rememberAvailable || !state.modelConfig || $("model-mode").value !== "api";
  $("remember-model").disabled = !free || !apiReady;
  $("remember-help").textContent = state.saved ?
    "保存后会替换此前配置，密钥由 Windows 为当前用户加密。" :
    "密钥会由 Windows 为当前用户加密保存，重启后可继续使用。";
  const enabled = free && !!state.session;
  for (const id of ["connect-qgis", "upload-files", "setup-qgis", "setup-model"]) $(id).disabled = !enabled;
  const modelMode = $("model-mode").value;
  $("activate-model").hidden = modelMode === "api" ? !state.modelConfig : modelMode !== "saved" || !state.saved;
  $("activate-model").disabled = !enabled || !apiReady;
  $("new-chat").disabled = !free;
  $("send-message").disabled = !enabled;
  input.disabled = !enabled;
  suggestions.forEach((node) => { node.disabled = !enabled; });
  const shortcuts = {
    "project-overview": state.project,
    "explain-result": !!state.latestResult,
    "review-proposal": !!state.proposal,
    "cancel-proposal": !!state.proposal,
  };
  for (const [id, visible] of Object.entries(shortcuts)) {
    $(id).hidden = !visible;
    $(id).disabled = !enabled;
  }
  $("quick-actions").hidden = !Object.values(shortcuts).some(Boolean);
  $("layer-list").querySelectorAll("button").forEach((node) => { node.disabled = !enabled; });
  $("binding-form").querySelectorAll("button, input, select").forEach((node) => { node.disabled = !enabled || !state.project; });
  state.taskForm?.querySelectorAll("button, input, select").forEach((node) => { node.disabled = !enabled; });
  if (state.proposal) {
    state.proposal.confirm.disabled = !enabled;
    state.proposal.revise.disabled = !enabled;
  }
  $("composer-note").textContent = state.job ? "正在本机执行，可以在任务完成后继续对话。" : "Ctrl + Enter 发送 · 方案确认后执行";
}

function busy(on) {
  state.busy = on;
  controls();
}

async function request(endpoint, body, timeout = 12000) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeout);
  try {
    const options = { signal: controller.signal, cache: "no-store", credentials: "same-origin" };
    if (body !== undefined) {
      options.method = "POST";
      options.headers = { "Content-Type": "application/json", "X-GeoPilot-Token": state.token };
      options.body = JSON.stringify(body);
    }
    const response = await fetch("/api/v1" + endpoint, options);
    const data = await response.json().catch(() => ({}));
    if (!response.ok || data.ok === false) {
      const error = new Error(text(data.message || data.detail || data.error) || "本机服务返回错误（" + response.status + "）");
      error.httpStatus = response.status;
      throw error;
    }
    return data;
  } catch (error) {
    if (error.name === "AbortError") throw new Error("本机服务响应超时");
    if (error instanceof TypeError) throw new Error("无法连接本机服务，请检查 GeoPilot 是否仍在运行");
    throw error;
  } finally {
    clearTimeout(timer);
  }
}

async function connect() {
  controls();
  try {
    const data = await request("/health");
    if (typeof data.token !== "string" || !data.token) throw new Error("本机服务未返回会话凭证");
    state.token = data.token;
    $("connection").classList.add("online");
    $("connection-text").textContent = "服务已连接";
    const config = data.config || data;
    if (typeof config.qgis_root === "string") $("qgis-root").value = config.qgis_root;
    if (typeof config.project === "string") $("project-path").value = config.project;
    const startup = config.startup_model || config.mode || config.model;
    if (startup === "api" || startup === "cli") {
      state.startupModel = startup;
      const option = $("startup-option");
      option.hidden = false;
      option.disabled = false;
      option.textContent = startup === "cli" ? "启动时配置的 CLI 模型" : "启动时配置的 API 模型";
    }
    if (config.demo === false || config.demo_available === false) {
      $("load-demo").hidden = true;
      $("project-status").textContent = "请输入 .qgz 或 .qgs 的本机绝对路径。";
    }
    state.rememberAvailable = data.remember_available === true;
    setSaved(data.saved_api);
    $("model-mode").value = state.saved ? "saved" : state.startupModel === "rules" ? "rules" : "startup";
    applyModelMode();
    await newChat();
  } catch (error) {
    $("connection").classList.add("offline");
    $("connection-text").textContent = "服务未连接";
    $("project-status").textContent = error.message + "。启动后请刷新页面。";
    $("project-status").classList.add("error");
  } finally {
    controls();
  }
}

function modelStatus(value, kind = "") {
  const node = $("model-status");
  node.textContent = value;
  node.className = "caption model-status" + (kind ? " " + kind : "");
}

function clearModelTest() {
  clearTimeout(state.modelTimer);
  state.modelConfig = "";
  state.modelExpires = 0;
  state.modelTimer = 0;
}

function setSaved(value) {
  state.saved = value && typeof value.endpoint === "string" && typeof value.model === "string" ?
    { endpoint: value.endpoint, model: value.model } : null;
  $("saved-option").hidden = !state.saved;
  $("saved-option").disabled = !state.saved;
  $("saved-model-endpoint").textContent = state.saved?.endpoint || "";
  $("saved-model-name").textContent = state.saved?.model || "";
}

function toggleForget(show, focus = true) {
  $("forget-panel").hidden = !show;
  $("forget-model").setAttribute("aria-expanded", String(show));
  if (focus) (show ? $("cancel-forget-model") : $("forget-model")).focus();
}

function applyModelMode() {
  clearModelTest();
  $("model-key").value = "";
  const selected = $("model-mode").value;
  $("model-form").hidden = selected !== "api";
  $("saved-model").hidden = selected !== "saved" || !state.saved;
  toggleForget(false, false);
  if (selected === "saved") {
    modelStatus("使用 Windows 加密保存的密钥。选址与多步分析任务文字会发给此模型，多步分析还会提供有限的图层元数据。");
  } else if (selected === "startup") {
    modelStatus(state.startupModel === "cli" ?
      "选址指令会交给启动时配置的 CLI；是否联网由该工具决定。" :
      "选址与多步分析任务会发给启动时配置的 API 模型，多步分析还会提供有限的图层元数据。");
  } else if (selected === "api") {
    modelStatus("测试连接后，可把模型应用到当前对话。");
  } else {
    modelStatus("无需密钥或联网；支持下方示例中的选址与修订指令。");
  }
  controls();
}

function apiEndpoint(value) {
  const url = new URL(value);
  const loopback = ["127.0.0.1", "localhost", "[::1]"].includes(url.hostname.toLowerCase());
  if ((url.protocol !== "https:" && !(url.protocol === "http:" && loopback)) ||
      url.username || url.password || url.search || url.hash) {
    throw new Error("使用 HTTPS 或本机回环 HTTP 地址；请勿在地址里填写账号、参数或片段。");
  }
  return url.href;
}

async function testModel() {
  if (state.busy || state.job || !state.token || $("model-mode").value !== "api") return;
  const model = $("model-name").value.trim();
  const keyInput = $("model-key");
  const apiKey = keyInput.value.trim();
  keyInput.value = "";
  clearModelTest();
  let endpoint;
  try {
    endpoint = apiEndpoint($("model-endpoint").value.trim());
  } catch (error) {
    modelStatus(error instanceof TypeError ? "请输入完整 API 地址；重新测试时需重新填写密钥。" : error.message, "error");
    controls();
    return;
  }
  if (!model) {
    modelStatus("请输入提供方支持的模型名称。", "error");
    controls();
    return;
  }
  busy(true);
  modelStatus("正在向你填写的地址发送测试…");
  try {
    const data = await request("/model/test", { endpoint, model, api_key: apiKey, check_interpretation: true }, 120000);
    if (data.ok !== true || typeof data.config_id !== "string" || !data.config_id) throw new Error("missing-config");
    const seconds = Math.max(1, Math.min(600, Number(data.expires_in) || 600));
    state.modelConfig = data.config_id;
    state.modelExpires = Date.now() + seconds * 1000;
    state.modelTimer = setTimeout(() => {
      clearModelTest();
      modelStatus("测试已过期。新建 API 会话前请重新测试。");
      controls();
    }, seconds * 1000);
    const outcome = data.interpretation === "passed" ? "指标解读测试通过。" :
      data.interpretation === "unavailable" ? "模型解读不可用，仍可查看本机结果。" : "";
    modelStatus("规划测试通过。" + outcome + "请在 " + Math.ceil(seconds / 60) + " 分钟内应用到当前对话，或保存配置。", "success");
  } catch (error) {
    // Display only locally defined, exact service errors; never reflect provider response text.
    const safe = new Set([
      "模型服务认证失败，请检查 API Key 和访问权限。",
      "模型服务域名无法解析（DNS），请检查 API 地址和当前网络能否解析该域名。",
      "模型服务请求超时，请稍后重试。",
      "无法连接模型服务或请求超时，请检查地址和网络。",
      "模型服务未接受请求，请检查接口地址、模型名称及 JSON 输出支持。",
      "模型服务达到请求或用量限制，请稍后再试。",
      "模型服务暂时不可用，请稍后再试。",
      "模型没有返回预期的结构化测试方案，请检查模型的 JSON 输出能力。",
      "模型接口没有返回完整的 JSON 答复",
      "模型没有返回有效的 JSON 对象",
      "模型返回了不支持的操作或字段",
      "本机服务响应超时",
      "无法连接本机服务，请检查 GeoPilot 是否仍在运行",
    ]);
    const detail = safe.has(error.message) ? error.message.replace(/。$/, "") : "请检查地址、模型名称、密钥权限和网络";
    modelStatus("测试未通过：" + detail + "。若需要密钥，请重新填写后测试。", "error");
  } finally {
    busy(false);
  }
}

async function rememberModel() {
  if (state.busy || state.job || !state.rememberAvailable || !state.modelConfig ||
      Date.now() >= state.modelExpires || $("model-mode").value !== "api") return;
  busy(true);
  modelStatus("正在保存已测试的配置…");
  try {
    const data = await request("/model/save", { config_id: state.modelConfig });
    setSaved(data.saved_api);
    if (data.ok !== true || !state.saved) throw new Error("missing-saved");
    $("model-form").reset();
    $("model-mode").value = "saved";
    applyModelMode();
    modelStatus("已保存。下次打开会自动选用此配置，无需重新填写密钥。", "success");
  } catch {
    modelStatus("未能保存配置。请检查本机配置目录是否可写，或重新测试后重试。", "error");
  } finally {
    busy(false);
  }
}

async function activateModel() {
  if (!state.session || state.busy || state.job) return;
  const saved = $("model-mode").value === "saved";
  busy(true);
  try {
    const data = await request("/activate-model", { session_id: state.session,
      ...(saved ? { saved: true } : { config_id: state.modelConfig }) });
    state.sessionMode = data.model_mode;
    if (!saved) clearModelTest();
    $("service-mode").textContent = modelLabel(data.model_mode);
    retire("已切换模型，请重新生成方案。");
    state.taskForm?.remove();
    state.taskForm = null;
    modelStatus("当前对话已启用 API 模型。", "success");
    $("model-settings").open = false;
    tell("模型已接入。你可以描述想比较的地点和年份，或上传空间数据后说出分析目标。");
  } catch (error) {
    modelStatus(error.message, "error");
  } finally {
    busy(false);
  }
}

async function connectQgis() {
  if (!state.session || state.busy || state.job) return;
  const status = $("project-status");
  busy(true);
  try {
    const data = await request("/connect-qgis", { session_id: state.session, qgis_root: $("qgis-root").value.trim() }, 60000);
    status.textContent = "已连接 " + data.version + "。可以上传数据、查询公开影像或加载工程。";
    status.classList.remove("error");
    $("project-label").textContent = state.project ? "已连接" : "QGIS 已连接";
  } catch (error) {
    status.textContent = error.message;
    status.classList.add("error");
  } finally {
    busy(false);
  }
}

async function importFiles(files) {
  if (!state.session || state.busy || state.job || !files.length) return;
  const root = $("qgis-root").value.trim();
  if (!root) {
    showProjectSettings();
    tell("请先连接本地 QGIS，再选择要上传的数据。");
    return;
  }
  if (files.length > 20 || files.some((file) => file.size < 1 || file.size > 256 * 1024 * 1024) ||
      files.reduce((size, file) => size + file.size, 0) > 1024 ** 3) {
    tell("最多选择 20 份非空文件，单文件 256 MiB，合计 1 GiB。", "error");
    return;
  }
  busy(true);
  flag("chat-state", "导入数据中", "working");
  try {
    const ids = [];
    for (const file of files) {
      const query = new URLSearchParams({ session_id: state.session, name: file.name });
      const response = await fetch("/api/v1/upload?" + query, { method: "POST", body: file,
        headers: { "Content-Type": "application/octet-stream", "X-GeoPilot-Token": state.token },
        signal: AbortSignal.timeout(120000) });
      const data = await response.json();
      if (!response.ok || typeof data.upload_id !== "string") throw new Error(data.error || "文件上传失败。");
      ids.push(data.upload_id);
    }
    const data = await request("/attach-uploads", { session_id: state.session, upload_ids: ids, qgis_root: root }, 120000);
    retire("已加载本批数据，请重新生成方案。");
    state.project = true;
    state.taskForm?.remove();
    state.taskForm = null;
    state.resume = "";
    clearResult();
    renderLayers(data);
    renderBindings(data);
    $("project-label").textContent = "已导入数据";
    $("project-layers").open = true;
    const usable = data.layers.filter((layer) => !layer.problem).length;
    tell(`已导入 ${files.length} 份文件，核验通过 ${usable}/${data.layers.length} 个图层（${data.working_crs}）。请描述要分析的内容。`);
    flag("chat-state", "可发送指令", "active");
  } catch (error) {
    tell(error.message, "error");
    flag("chat-state", "导入失败", "error");
  } finally {
    busy(false);
  }
}

async function forgetModel() {
  if (state.busy || state.job || !state.saved || $("forget-panel").hidden) return;
  busy(true);
  try {
    const data = await request("/model/forget", {});
    if (data.ok !== true) throw new Error("forget-failed");
    setSaved(null);
    $("model-mode").value = "rules";
    applyModelMode();
    if (state.sessionMode === "saved") {
      state.session = "";
      state.sessionMode = "";
      state.project = false;
      state.taskForm?.remove();
      state.taskForm = null;
      retire("已忘记此方案使用的 API 配置。请重新加载工程。");
      flag("chat-state", "请重新加载工程", "working");
      $("service-mode").textContent = "本地运行";
      $("project-label").textContent = "需重新连接";
      $("project-layers").hidden = true;
      $("project-status").textContent = "已禁用使用旧 API 的会话。请重新加载工程。";
      $("model-settings").open = false;
      showProjectSettings();
    }
    modelStatus("已忘记保存的 API 配置，当前选择为离线规则。", "success");
  } catch {
    modelStatus("未能移除保存的配置，请稍后再试。", "error");
  } finally {
    busy(false);
    if (!state.saved) $("model-mode").focus();
  }
}

function layerItems(data) {
  return Array.isArray(data.layers) ? data.layers.filter((layer) => layer && typeof layer === "object") : [];
}

function renderLayers(data) {
  const layers = layerItems(data);
  const list = $("layer-list");
  $("project-layers").hidden = false;
  $("layer-count").textContent = String(layers.length);
  list.replaceChildren();
  if (!layers.length) list.append(make("li", "caption", "没有可列出的工程图层。"));
  for (const layer of layers) {
    const row = make("li");
    const line = make("span", "layer-name");
    const label = text(layer.label || layer.name || layer.id) || "未命名图层";
    line.append(make("i", "layer-dot" + (layer.problem ? " problem" : "")), document.createTextNode(label));
    row.append(line);
    const pixel = Array.isArray(layer.pixel_size) && layer.pixel_size.length === 2 ?
      "像元 " + layer.pixel_size.join(" × ") + "（图层坐标单位）" : "";
    const details = [text(layer.source_name), text(layer.geometry), text(layer.crs), text(layer.vector_id),
      layer.band_count ? layer.band_count + " 波段" : "", Object.keys(layer.spectral_bands || {}).join(" / "),
      text(layer.acquisition_date), pixel, text(layer.problem)].filter(Boolean);
    if (details.length) row.append(make("span", "caption layer-details", details.join(" · ")));
    if (/^src_\d+$/.test(layer.vector_id || "")) {
      const use = make("button", "button button-secondary layer-reference", "引用图层");
      use.type = "button";
      use.setAttribute("aria-label", "引用图层 " + label);
      use.addEventListener("click", () => {
        insertReference(state.sessionMode === "rules" ? "「" + label + "」" : layer.vector_id);
      });
      row.append(use);
    }
    list.append(row);
  }
}

function addField(id, caption, tag = "input", options = {}) {
  const node = make(tag);
  node.id = id;
  Object.assign(node, options);
  const label = make("label", node.type === "checkbox" ? "binding-check" : "");
  label.htmlFor = id;
  if (node.type === "checkbox") {
    label.append(node, document.createTextNode(caption));
    fields.append(label);
  } else {
    label.textContent = caption;
    fields.append(label, node);
  }
  return node;
}

function addOption(select, value, caption) {
  const option = make("option", "", caption);
  option.value = value;
  select.append(option);
}

function renderBindings(data) {
  fields.replaceChildren();
  const layers = layerItems(data);
  const bindings = data.bindings || {};
  const defaults = data.options || {};
  for (const [role, caption] of Object.entries(roles)) {
    const select = addField("binding-" + role, caption, "select");
    addOption(select, "", "未绑定");
    const compatible = { study_area: /polygon|面/i, built_up: /polygon|面/i, rivers: /line|polygon|线|面/i, roads: /line|线/i, dem: /raster|栅格/i }[role];
    const available = layers.filter((layer) => typeof layer.id === "string" && !layer.problem
      && (role !== "dem" || !layer.dem_problem));
    const candidates = available.filter((layer) => compatible.test(text(layer.geometry)));
    const bound = typeof bindings[role] === "string" ? bindings[role] : bindings[role]?.id;
    for (const layer of candidates) {
      const base = text(layer.label || layer.name || layer.id);
      const duplicate = available.filter((item) => text(item.label || item.name || item.id) === base).length > 1;
      const source = text(layer.source_name);
      const extra = [source, duplicate ? text(layer.geometry) + " #" + layer.id.slice(-7) : ""].filter(Boolean).join(" · ");
      addOption(select, layer.id, extra ? base + " — " + extra : base);
    }
    select.value = [...select.options].some((option) => option.value === bound) ? bound : "";
  }
  const roadField = addField("road-class-field", "主要道路分级字段", "select");
  const roadClasses = addField("road-classes", "主要道路类别值", "input", { placeholder: "例如：primary, trunk", autocomplete: "off" });
  const fillRoadFields = (prefill = "") => {
    const id = $("binding-roads").value;
    const road = layers.find((layer) => layer.id === id);
    const items = road?.fields || data.road_fields?.[id] || (id === bindings.roads ? data.road_fields : []) || [];
    const names = Array.isArray(items) ? [...new Set(items.map((field) => text(field?.name ?? field)).filter(Boolean))] : [];
    roadField.replaceChildren();
    addOption(roadField, "", "请选择字段");
    for (const name of names) addOption(roadField, name, name);
    if (typeof prefill === "string" && prefill && !names.includes(prefill)) addOption(roadField, prefill, prefill);
    roadField.value = prefill;
  };
  fillRoadFields(defaults.road_class_field || data.road_class_field || "");
  const defaultClasses = defaults.primary_road_classes || data.primary_road_classes;
  if (Array.isArray(defaultClasses)) roadClasses.value = defaultClasses.join(", ");
  $("binding-roads").addEventListener("change", () => {
    fillRoadFields();
    roadClasses.value = "";
  });
  addField("dem-metres", "确认 DEM 的高程单位为米", "input", { type: "checkbox", checked: defaults.dem_metres === true });
  addField("river-coverage", "确认河流数据覆盖研究区以及所需缓冲范围", "input", { type: "checkbox", checked: defaults.river_coverage === true });
  const tolerance = addField("tolerance", "面积校验容差（m²）", "input", { type: "number", min: "0", step: "any", placeholder: "按源数据精度填写" });
  if (typeof defaults.tolerance_m2 === "number") tolerance.value = String(defaults.tolerance_m2);
  addField("tolerance-source", "容差依据", "input", { placeholder: "例如：数据精度说明", value: text(defaults.tolerance_source), autocomplete: "off" });
  $("bindings").hidden = false;
  $("bindings").open = false;
}

function collectOptions() {
  const options = { bindings: {} };
  for (const role of Object.keys(roles)) {
    const selected = $("binding-" + role)?.value;
    if (selected) options.bindings[role] = selected;
  }
  if ($("dem-metres")?.checked) options.dem_metres = true;
  if ($("river-coverage")?.checked) options.river_coverage = true;
  if ($("road-class-field")?.value) options.road_class_field = $("road-class-field").value;
  const classes = ($("road-classes")?.value || "").split(/[,，、;；\n]+/).map((s) => s.trim()).filter(Boolean);
  if (classes.length) options.primary_road_classes = [...new Set(classes)];
  const tolerance = $("tolerance")?.value;
  if (tolerance && Number.isFinite(Number(tolerance)) && Number(tolerance) >= 0) options.tolerance_m2 = Number(tolerance);
  const source = $("tolerance-source")?.value.trim();
  if (source) options.tolerance_source = source;
  return options;
}
function retire(reason) {
  if (!state.proposal) return;
  state.proposal.confirm.disabled = true;
  state.proposal.revise.disabled = true;
  state.proposal.status.textContent = reason;
  state.proposal = null;
}

function clearResult() {
  state.current = null;
  state.previous = null;
  state.latestSuitability = state.latestResult = null;
  $("map-filter").hidden = true;
  state.path = "";
  for (const id of ["metric-area", "metric-count"]) $(id).textContent = "—";
  for (const id of ["compare-panel", "candidate-path", "copy-path", "file-actions"]) $(id).hidden = true;
  $("candidate-path").textContent = "";
  $("result-note").textContent = "如需查看完整空间属性，请在 QGIS 中打开成果文件。";
  $("result-title").textContent = "成果";
  $("task-result").replaceChildren();
  $("task-result").hidden = $("suitability-result").hidden = true;
  $("result-toggle").hidden = true;
  $("revision-suggestions").hidden = true;
  openResults(false);
  flag("result-state", "暂无成果");
  emptyMap("等待分析成果", "执行选址后，在此查看候选区预览");
}

async function newChat() {
  if (!state.token || state.busy || state.job) return;
  busy(true);
  try {
    const selected = $("model-mode").value;
    const model = ["saved", "startup"].includes(selected) ? selected : "rules";
    const root = $("qgis-root").value.trim();
    const data = await request("/session", { standalone: true, model, ...(root ? { qgis_root: root } : {}) });
    state.session = data.session_id;
    state.lastAnalysisIntent = "";
    state.sessionMode = data.model_mode;
    state.project = false;
    state.proposal = null;
    state.resume = "";
    state.taskForm = null;
    transcript.replaceChildren();
    $("welcome").hidden = false;
    $("service-mode").textContent = modelLabel(data.model_mode);
    $("project-label").textContent = "未连接";
    $("project-layers").hidden = $("bindings").hidden = true;
    $("project-settings").open = false;
    input.value = "";
    clearResult();
    flag("chat-state", "可发送", "active");
  } catch (error) {
    tell(error.message, "error");
    flag("chat-state", "会话不可用", "error");
  } finally {
    busy(false);
  }
}

function modelLabel(mode) {
  return { rules: "离线规则", saved: "已保存的 API", api: "API 模型", cli: "启动 CLI" }[mode] || "本地运行";
}

async function loadProject(demo) {
  if (!state.token || state.busy || state.job) return;
  const status = $("project-status");
  const qgisRoot = $("qgis-root").value.trim();
  const project = $("project-path").value.trim();
  const model = $("model-mode").value;
  if (model === "api" && (!state.modelConfig || Date.now() >= state.modelExpires)) {
    clearModelTest();
    modelStatus("请先测试 API 连接。", "error");
    controls();
    return;
  }
  if (!demo && !project) {
    status.textContent = "请输入 .qgz 或 .qgs 的本机绝对路径。";
    status.classList.add("error");
    $("project-path").focus();
    return;
  }
  status.classList.remove("error");
  status.textContent = demo ? "正在准备内置示例…" : "正在读取 QGIS 工程图层…";
  busy(true);
  let ready = false;
  try {
    const payload = demo ? { demo: true, model } : { project, model };
    if (model === "api") payload.config_id = state.modelConfig;
    if (qgisRoot) payload.qgis_root = qgisRoot;
    const data = await request("/session", payload, 120000);
    if (typeof data.session_id !== "string" || !data.session_id) throw new Error("本机服务未返回工程会话");
    state.session = data.session_id;
    state.lastAnalysisIntent = "";
    state.project = true;
    state.sessionMode = data.model_mode || model;
    const usedModel = model === "api" ? "自定义 API" : modelLabel(state.sessionMode);
    $("service-mode").textContent = usedModel;
    if (model === "api") {
      clearModelTest();
      modelStatus("当前工程已启用 API。加载另一工程前需重新填写密钥并测试。", "success");
    }
    state.proposal = null;
    input.value = "";
    state.taskForm?.remove();
    state.taskForm = null;
    clearResult();
    renderLayers(data);
    renderBindings(data);
    status.textContent = (demo ? "已打开合成数据示例" : "已加载本机工程") + " · " + usedModel;
    $("project-label").textContent = demo ? "合成示例" : "已连接";
    $("project-settings").open = false;
    tell(demo ? "已加载合成工程。可以了解图层，也可以直接描述要完成的空间分析。" :
      "已读取工程图层。可以先了解手头的数据，或直接告诉我想分析什么。");
    flag("chat-state", "可发送指令", "active");
    ready = true;
  } catch (error) {
    status.textContent = error.message;
    status.classList.add("error");
    if (model === "api" && /配置.*(?:失效|过期|不存在)|重新测试|config/i.test(error.message)) {
      clearModelTest();
      modelStatus("API 配置不可用。请重新填写密钥并测试。", "error");
    }
  } finally {
    busy(false);
    if (ready && state.resume) {
      const pending = state.resume;
      state.resume = "";
      await sendMessage(pending, "resume");
    } else if (ready) input.focus();
  }
}

const planLabels = {
  action: "操作", parent: "父版本", revision: "版本", slope_lt_deg: "坡度上限（°）",
  slope: "坡度上限（°）", road: "主要道路距离（m）", river: "河流排除距离（m）",
  working_crs: "工作坐标系", road_class_field: "主要道路分级字段",
  primary_road_classes: "主要道路类别", tolerance_m2: "面积校验容差（m²）", tolerance_source: "容差依据",
  max_slope_deg: "坡度上限（°）", slope_deg: "坡度上限（°）", slope_max_deg: "坡度上限（°）",
  road_max_m: "主要道路距离（m）", road_distance_m: "主要道路距离（m）",
  river_buffer_m: "河流排除距离（m）", river_exclusion_m: "河流排除距离（m）",
  exclude_built_up: "排除已建区", exclude_built: "排除已建区", exclude_nodata: "排除无数据区",
  rank_by: "排序", sort: "排序", ranking: "排序",
};
const planValues = {
  baseline: "初次选址", revise: "修订选址", revision: "修订选址", initial: "初次选址", init: "初次选址", apply: "修订选址",
  suitability: "多条件选址", area_desc: "面积从大到小", largest_area_first: "面积从大到小",
};

function renderAoi(card, aoi) {
  const bbox = aoi?.bbox;
  const valid = (v) => Array.isArray(v) && v.length === 4 && v.every(Number.isFinite) &&
    v[0] >= -180 && v[2] <= 180 && v[1] >= -90 && v[3] <= 90 && v[0] < v[2] && v[1] < v[3];
  if (aoi?.crs !== "EPSG:4326" || !valid(bbox)) return;
  const [w, s, e, n] = bbox;
  const scenes = (Array.isArray(aoi.catalog_extents) ? aoi.catalog_extents : []).slice(0, 2)
    .filter((scene) => ["A", "B"].includes(scene?.period) && valid(scene.bbox));
  const all = [bbox, ...scenes.map((scene) => scene.bbox)];
  const west = Math.min(...all.map((b) => b[0])), east = Math.max(...all.map((b) => b[2]));
  const south = Math.min(...all.map((b) => b[1])), north = Math.max(...all.map((b) => b[3]));
  const dx = Math.max(0.01, Math.cos((north + south) * Math.PI / 360));
  const scale = Math.min(270 / ((east - west) * dx), 98 / (north - south));
  if (!Number.isFinite(scale)) return;
  function shape([left, bottom, right, top]) {
    return {x: 180 + (left - (west + east) / 2) * dx * scale,
      y: 68 - (top - (south + north) / 2) * scale, width: (right - left) * dx * scale,
      height: (top - bottom) * scale};
  }
  const ns = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(ns, "svg");
  svg.setAttribute("viewBox", "0 0 360 136");
  svg.setAttribute("width", "100%");
  svg.setAttribute("height", "144");
  svg.setAttribute("role", "img");
  svg.setAttribute("aria-label", "正北朝上的 WGS84 研究范围矩形示意");
  function draw(name, attrs) {
    const el = document.createElementNS(ns, name);
    for (const [key, value] of Object.entries(attrs)) el.setAttribute(key, value);
    svg.append(el);
  }
  for (let gx = 20; gx < 360; gx += 32) draw("line", {x1: gx, x2: gx, y1: 8, y2: 126, stroke: "currentColor", opacity: 0.15});
  for (let gy = 16; gy < 136; gy += 22) draw("line", {x1: 10, x2: 350, y1: gy, y2: gy, stroke: "currentColor", opacity: 0.15});
  for (const scene of scenes) {
    draw("rect", {...shape(scene.bbox), fill: "none", stroke: scene.period === "A" ? "#4365b4" : "#945831",
      "stroke-width": 2, "stroke-dasharray": scene.period === "A" ? "8 4" : "2 4"});
  }
  const region = shape(bbox);
  draw("rect", {...region, fill: "#168c82", "fill-opacity": 0.27, stroke: "#168c82", "stroke-width": 2});
  if (Math.min(region.width, region.height) < 3) {
    draw("circle", {cx: region.x + region.width / 2, cy: region.y + region.height / 2, r: 3, fill: "#168c82"});
  }
  const figure = make("figure", "aoi-preview");
  const legend = scenes.length ? "；虚线为目录标注的场景外包矩形（A 蓝长线，B 棕短线），不代表有效像元覆盖" : "";
  figure.append(svg, make("figcaption", "caption",
    "绿色研究区 · 西 " + w + "° / 南 " + s + "° / 东 " + e + "° / 北 " + n + "°。WGS84，北向上，无底图" + legend + "。"));
  card.append(figure);
}

function showPreview(data, intent = "") {
  const id = data.proposal_id;
  if (typeof id !== "string" || !id) {
    tell("本机服务没有返回可确认的方案编号。请重新发送指令。", "error");
    flag("chat-state", "方案无效", "error");
    return;
  }
  const card = make("div", "proposal-card");
  card.append(make("h3", "", data.title || "执行前核对"));
  const rows = make("ul");
  for (const [label, value] of Object.entries(data.plan?.details || {})) {
    rows.append(make("li", "", label + " · " + text(value)));
  }
  for (const [key, val] of Object.entries(data.plan || {})) {
    if (!Object.hasOwn(planLabels, key) || val == null || (typeof val === "object" && !Array.isArray(val))) continue;
    const value = typeof val === "boolean" ? (val ? "是" : "否") : (Object.hasOwn(planValues, val) ? planValues[val] : text(val));
    if (value) rows.append(make("li", "", planLabels[key] + "：" + value));
  }
  for (const [role, layer] of Object.entries(data.plan?.layers || {})) {
    if (!Object.hasOwn(roles, role)) continue;
    const select = $("binding-" + role);
    const option = select?.selectedOptions[0];
    const display = option?.value ? option.textContent : text(layer);
    if (display) rows.append(make("li", "", roles[role] + "图层：" + display));
  }
  if (rows.childNodes.length) card.append(rows);
  renderAoi(card, data.plan?.aoi);
  renderVectorPlan(card, data.plan);
  const buttons = make("div", "proposal-actions");
  const confirm = make("button", "button button-primary", "确认并执行");
  const revise = make("button", "button button-secondary", data.fields ? "调整参数" : "继续修改");
  confirm.type = revise.type = "button";
  buttons.append(confirm, revise);
  const status = make("p", "caption proposal-status", "仅在确认后执行。");
  card.append(buttons, status);
  transcript.append(card);
  scrollThread();
  state.proposal = { id, card, confirm, revise, status, intent };
  confirm.addEventListener("click", () => execute(id));
  revise.addEventListener("click", () => {
    if (state.busy || state.proposal?.id !== id) return;
    retire("已关闭此预览。请输入修改后的条件。");
    flag("chat-state", "等待修改", "working");
    if (data.fields) renderTaskForm(data);
    else input.focus();
    controls();
  });
  flag("chat-state", "等待确认", "working");
}

function renderVectorPlan(card, plan) {
  if (!plan || !Array.isArray(plan.steps)) return;
  const kind = { line: "线", polygon: "面", spectral_stack: "B04/B08 光谱栈", scl: "SCL 掩膜", json: "JSON 报告" };
  const ports = { input: "输入", overlay: "叠加范围", reflectance: "光谱", scl: "SCL",
    earlier: "早期", later: "晚期", delta: "差值", study_area: "研究区", parcels: "地块" };
  const sources = make("ul");
  const names = new Map();
  for (const row of plan.evidence || []) {
    names.set(row.id, row.label);
    sources.append(make("li", "", [row.label + "（" + row.id + "）", kind[row.geometry], row.crs, row.origin].join(" · ")));
  }
  const steps = make("ol");
  for (const step of plan.steps) {
    const inputs = Object.entries(step.inputs).map(([port, id]) =>
      (ports[port] || port) + "：" + (names.get(id) || id) + "（" + id + "）");
    const item = make("li");
    item.append(make("strong", "", step.title + "（" + step.id + "）"),
      make("p", "caption", inputs.join("；") + "。 " + step.why + "。"));
    steps.append(item);
    names.set(step.id, step.title);
  }
  const deliverables = make("ul");
  for (const row of plan.outputs || []) {
    const format = row.kind === "json" ? "JSON 报告" : row.kind === "raster" ? "GeoTIFF" : "GeoPackage";
    deliverables.append(make("li", "", (names.get(row.id) || row.label) + "（" + row.id + "） · " + format));
  }
  const spatialSeries = plan.outputs?.some((row) => row.kind === "raster");
  deliverables.append(make("li", "", spatialSeries ? "地块覆盖 CSV、已确认方案与输入证据" : "已确认方案与输入证据、运行清单"));
  card.append(make("h4", "", "已读取的输入"), sources,
    make("h4", "", "步骤与依赖"), steps, make("h4", "", "将生成的成果"), deliverables);
}

function renderTaskForm(data) {
  state.taskForm?.remove();
  const form = make("form", "task-form proposal-card");
  form.append(make("h3", "", data.title || "补充任务参数"));
  const grid = make("div", "task-fields");
  for (const field of data.fields || []) {
    const label = make("label", "task-field task-" + field.type);
    const control = make(field.type === "select" ? "select" : "input");
    control.name = field.key;
    if (field.type === "checkbox") {
      control.type = "checkbox";
      control.checked = field.value === true;
      label.append(control, make("span", "", field.label));
    } else {
      label.append(make("span", "", field.label), control);
      if (field.type === "select") {
        addOption(control, "", "请选择");
        for (const choice of field.choices || []) addOption(control, choice.value, choice.label + " · " + choice.source);
      } else if (field.type === "number") {
        control.type = "number";
        control.min = field.min;
        if (field.max != null) control.max = field.max;
        control.step = field.step || "any";
      } else {
        control.spellcheck = false;
        control.maxLength = 1000;
        control.autocomplete = "off";
      }
      control.value = field.value ?? "";
    }
    if (field.origin) label.append(make("small", "caption", field.origin));
    grid.append(label);
  }
  form.append(grid);
  const actions = make("div", "proposal-actions");
  const submit = make("button", "button button-primary", data.submit_label || "生成方案");
  submit.type = "submit";
  actions.append(submit);
  if (data.demo) {
    const demo = make("button", "button button-secondary", "用合成影像体验");
    demo.type = "button";
    demo.addEventListener("click", () => sendMessage("", "remote-demo"));
    actions.append(demo);
  }
  form.append(actions);
  form.addEventListener("submit", (event) => { event.preventDefault(); sendMessage("", "task"); });
  state.taskForm = form;
  transcript.append(form);
  scrollThread();
}

function collectTaskFields() {
  if (!state.taskForm) return {};
  return Object.fromEntries([...state.taskForm.elements].filter((field) => field.name).map((field) => [
    field.name, field.type === "checkbox" ? field.checked :
      field.type === "number" ? (field.value === "" ? null : Number(field.value)) : field.value.trim(),
  ]));
}

async function sendMessage(raw, source = "text") {
  if (!state.session || state.busy || state.job) return;
  const intent = raw.trim();
  if (!intent && source === "text") return;
  const options = state.project ? collectOptions() : {};
  if (state.taskForm) options.task_fields = collectTaskFields();
  if (source === "remote-demo") options.remote_demo = true;
  if (source !== "resume") {
    tell(intent || (source === "remote-demo" ? "使用合成影像" : "已补充任务信息"), "user");
    if (intent && source !== "shortcut") input.value = "";
  }
  flag("chat-state", "整理中", "working");
  busy(true);
  try {
    const data = await request("/message", { session_id: state.session, text: intent, options }, 120000);
    if (state.proposal && data.pending_proposal_id !== state.proposal.id) {
      retire(data.action === "cancel" ? "此方案已取消。" : "已由后续指令替代。");
    }
    if (!data.pending_proposal_id && (data.state !== "guide" || data.action === "cancel")) {
      state.taskForm?.remove();
      state.taskForm = null;
    }
    if (data.action !== "project") state.resume = "";
    if (data.state === "clarify") {
      flag("chat-state", "需要补充", "working");
      tell(replyText(data, "请补充分析所需的信息。"));
      if (data.action === "project") {
        state.resume = intent;
        const attach = make("button", "button button-secondary", "设置本地工程");
        attach.type = "button";
        attach.addEventListener("click", showProjectSettings);
        transcript.append(attach);
      } else if (data.candidates?.length || data.excluded?.length) {
        const details = make("details", "proposal-card");
        details.open = true;
        details.append(make("summary", "", "核对本地检查的图层名称和编号"));
        const list = make("ul");
        const labels = { point: "点", line: "线", polygon: "面", spectral_stack: "B04/B08 光谱栈", scl: "SCL" };
        for (const row of data.candidates || []) {
          const why = [row.label + "（" + row.id + "）", labels[row.geometry], row.crs, row.date].filter(Boolean);
          if (row.fields?.length) why.push(row.fields.map((field) => field.label + "（" + field.id + "）").join("、"));
          list.append(make("li", "", why.join(" · ")));
        }
        for (const row of data.excluded || []) {
          list.append(make("li", "caption", row.label + "（" + row.id + "）：未入选，" + row.reason));
        }
        details.append(list);
        transcript.append(details);
        $("project-layers").open = true;
      } else if (data.fields) {
        if (intent) state.lastAnalysisIntent = intent;
        renderTaskForm(data);
      } else if (state.project && data.needs?.length) {
        $("project-layers").open = $("bindings").open = true;
        const bind = make("button", "button button-secondary", "前往图层绑定");
        bind.type = "button";
        bind.addEventListener("click", () => $("bindings").querySelector("summary").focus());
        transcript.append(bind);
      }
    } else if (data.state === "preview") {
      tell(replyText(data, "请核对下面的执行方案。"));
      showPreview(data, intent || state.lastAnalysisIntent || "");
      if (intent) state.lastAnalysisIntent = intent;
    } else {
      tell(replyText(data, "请描述要完成的任务。"));
      if (data.starters?.length) {
        const choices = make("div", "guide-actions");
        for (const item of data.starters) {
          const button = make("button", "button button-secondary", item.label);
          button.type = "button";
          button.addEventListener("click", () => sendMessage(item.prompt));
          choices.append(button);
        }
        transcript.append(choices);
      }
      if (data.action === "layers") $("project-layers").open = true;
      if (data.action === "result" && state.latestResult) presentResult(state.latestResult);
      if (state.taskForm) transcript.append(state.taskForm);
      flag("chat-state", state.proposal ? "等待确认" : "可发送指令", state.proposal ? "working" : "active");
    }
  } catch (error) {
    tell(error.message, "error");
    flag("chat-state", "发送失败", "error");
    if (intent && source !== "shortcut") input.value = intent;
  } finally {
    busy(false);
    if (source === "text" && !state.taskForm && !state.proposal) input.focus();
    scrollThread();
  }
}

function showProjectSettings() {
  $("project-settings").open = true;
  $("project-path").focus();
}

async function execute(id) {
  if (!state.session || state.busy || state.job || state.proposal?.id !== id) return;
  const proposal = state.proposal;
  busy(true);
  flag("chat-state", "正在提交", "working");
  try {
    const data = await request("/execute", { session_id: state.session, proposal_id: id, confirmation: true }, 30000);
    if (typeof data.job_id !== "string" || !data.job_id) throw new Error("本机服务没有返回任务编号");
    state.job = data.job_id;
    retire("已确认，任务已提交。");
    flag("chat-state", "QGIS 执行中", "working");
    flag("result-state", "计算中", "working");
    tell(text(data.message) || "已提交本机 QGIS，正在计算。");
  } catch (error) {
    proposal.status.textContent = "提交未获确认，请核对错误后重试。";
    tell(error.message, "error");
    flag("chat-state", "提交失败", "error");
  } finally {
    busy(false);
  }
  if (state.job) watchJob(state.job, proposal.intent);
}

function delay(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

async function watchJob(job, intent = "") {
  if (state.job !== job) return;
  const query = new URLSearchParams({ session_id: state.session, job_id: job });
  let errors = 0;
  let lastError = "";
  for (;;) {
    await delay(errors ? 2700 : 1000);
    if (state.job !== job) return;
    let data;
    try {
      data = await request("/job?" + query.toString());
      errors = 0;
    } catch (error) {
      errors += 1;
      lastError = error.message;
      if (errors < 4) continue;
      break;
    }
    if (data.state === "running" || data.state === "queued") continue;
    if (data.state === "succeeded") {
      state.job = "";
      flag("chat-state", "可继续对话", "active");
      const done = tell(replyText(data, "任务完成。"));
      const resultLink = make("button", "button button-secondary result-jump", "查看成果");
      resultLink.type = "button";
      const result = data.result || {};
      const view = { result, message: data.message, prior: state.latestSuitability };
      if (!result.task) state.latestSuitability = result;
      state.latestResult = view;
      resultLink.addEventListener("click", () => { presentResult(view); revealResults(); });
      done.append(resultLink);
      if (!result.task) $("revision-suggestions").hidden = false;
      presentResult(view);
      scrollThread();
      controls();
      return;
    }
    if (data.state === "failed") {
      state.job = "";
      flag("chat-state", "执行失败", "error");
      flag("result-state", "本轮未完成", "error");
      const note = tell(replyText(data, text(data.error) || "本轮没有生成可用成果。请检查参数后再试。"), "error");
      const recovery = data.recovery || {};
      if (recovery.guidance) note.append(make("p", "caption", recovery.guidance));
      if (recovery.action === "project" || (recovery.action === "replan" && intent)) {
        const next = make("button", "button button-secondary", recovery.action === "project" ?
          "打开工程设置" : "恢复上次指令");
        next.type = "button";
        const sid = state.session;
        next.addEventListener("click", () => {
          if (sid !== state.session || state.busy || state.job) return;
          if (recovery.action === "project") showProjectSettings();
          else { input.value = intent; input.focus(); }
        });
        note.append(next);
      }
      controls();
      return;
    }
    lastError = "收到未知任务状态";
    break;
  }
  flag("chat-state", "查询暂未完成", "working");
  flag("result-state", "等待状态", "working");
  const card = tell(lastError + "。任务可能仍在运行，可继续查询。", "error");
  const retry = make("button", "button button-secondary", "继续查询");
  retry.type = "button";
  retry.addEventListener("click", () => {
    retry.remove();
    flag("chat-state", "正在查询", "working");
    watchJob(job, intent);
  }, { once: true });
  card.append(retry);
  scrollThread();
}

function revealResults(focus = true) {
  openResults(true);
  if (focus) $("result-title").scrollIntoView({ block: "nearest" });
}

function presentResult({ result, message, prior }) {
  $("result-toggle").hidden = false;
  $("task-result").hidden = !result.task;
  $("suitability-result").hidden = !!result.task;
  if (result.task) showTaskResult(result);
  else {
    $("result-title").textContent = "选址成果";
    showResult(result, message, prior);
  }
  revealResults(false);
}

function showTaskResult(result) {
  $("result-title").textContent = result.title;
  flag("result-state", (result.quality?.status || result.parcel_analysis?.status) === "no_valid_overlap" ?
    "无共同观测" : "执行完成", "active");
  const panel = $("task-result");
  panel.replaceChildren();
  const metrics = { ...result.metrics };
  if (result.quality) {
    const quality = result.quality;
    metrics["共同有效 / 总像元"] = quality.common_valid_pixels + " / " + quality.pixel_count;
    metrics["共同覆盖率"] = numberFormat.format(quality.common_valid_fraction * 100) + "%";
    metrics["未知像元"] = quality.unknown_pixels;
    if (quality.status !== "no_valid_overlap") {
      for (const [name, label] of Object.entries({ decrease: "减少", stable: "稳定", increase: "增加" })) {
        const count = quality.class_counts[name];
        metrics[label] = numberFormat.format(count) + " · " + numberFormat.format(count / quality.common_valid_pixels * 100) + "%";
      }
    }
  }
  const grid = make("div", "metrics");
  for (const [key, value] of Object.entries(metrics)) {
    const cell = make("div", "metric");
    cell.append(make("span", "", key), make("strong", "", typeof value === "number" ? numberFormat.format(value) : value));
    grid.append(cell);
  }
  if (grid.childElementCount) panel.append(grid);
  if (result.quality) {
    const quality = result.quality;
    panel.append(make("p", "caption", "增减按共同有效像元统计，代表植被指数变化。"));
    const diagnostics = make("details", "qa-details");
    diagnostics.append(make("summary", "", "观测与质量检查"));
    diagnostics.append(make("p", "caption",
      "A 期有效 " + numberFormat.format(quality.scene_a.valid_pixels) +
      " · B 期有效 " + numberFormat.format(quality.scene_b.valid_pixels) +
      " · 变化阈值 ±" + numberFormat.format(quality.threshold)));
    if (quality.qa.passed) diagnostics.append(make("p", "caption", "网格、共同有效掩膜、差值和分级均已校验。"));
    panel.append(diagnostics);
  }
  if (result.parcel_analysis) renderParcelCoverage(panel, result.parcel_analysis);
  if (result.task === "online_imagery") {
    const open = make("button", "button button-primary", "在 QGIS 打开影像工程");
    open.type = "button";
    open.addEventListener("click", async () => {
      open.disabled = true;
      try {
        await request("/open-imagery", { session_id: state.session });
        open.textContent = "已启动 QGIS";
      } catch (error) {
        tell(error.message, "error");
      } finally {
        open.disabled = false;
      }
    });
    panel.append(open);
  }
  if (result.task === "vector_plan") {
    const reusable = (result.artifacts || []).filter((artifact) => artifact.reuse_id);
    if (reusable.length) panel.append(make("p", "caption",
      "最近成果可用简称：" + reusable.map((artifact) =>
        artifact.label + "（" + artifact.step_id + " / " + artifact.reuse_id + "）").join("；")
        + "。跨轮请用下方「引用此成果」。"));
    panel.append(make("p", "caption", "复用已校验节点：" + (result.reused || 0)));
  }
  const list = make("ul", "artifact-list");
  for (const artifact of result.artifacts || []) {
    const row = make("li");
    const path = make("code", "", artifact.path);
    if (/^art_[a-f0-9]{24}_\d{3}$/.test(artifact.reference_id || "")) {
      const use = make("button", "button button-secondary", "引用此成果");
      use.type = "button";
      use.title = artifact.reference_id;
      use.addEventListener("click", () => insertReference(artifact.reference_id));
      row.append(use);
    }
    const copy = make("button", "button button-secondary", "复制路径");
    copy.type = "button";
    copy.setAttribute("aria-label", "复制" + artifact.label + "路径");
    copy.addEventListener("click", async () => {
      try {
        await navigator.clipboard.writeText(artifact.path);
        copy.textContent = "已复制";
      } catch {
        const range = document.createRange();
        range.selectNodeContents(path);
        const selection = window.getSelection();
        selection.removeAllRanges();
        selection.addRange(range);
      }
    });
    row.append(make("strong", "", artifact.label), copy, path);
    list.append(row);
  }
  panel.append(list);
}

function renderParcelCoverage(panel, analysis) {
  const aoi = analysis.aoi;
  const count = aoi.class_counts;
  const formatPercent = (value) => value == null ? "无像元" : numberFormat.format(value * 100) + "%";
  panel.append(make("h3", "", "研究区观测质量"),
    make("p", "caption", "早期有效 " + aoi.a_valid + " · 晚期有效 " + aoi.b_valid +
      " · 研究区外 " + analysis.outside_aoi + " · 增加 / 稳定 / 减少 " + [count.increase, count.stable, count.decrease].join(" / ")),
    make("p", "caption", "仅使用研究区内两期均有效的像元。未知不代表零变化；NDVI 变化不能直接推出地类变化。"));
  if (analysis.cutoff_reused) panel.append(make("p", "caption", "仅更新覆盖标记，沿用已核验的 NDVI 差值。"));
  const group = make("details", "qa-details");
  group.open = true;
  group.append(make("summary", "", "地块覆盖与配对平均差值（" + analysis.parcel_count + " 个）"));
  const list = make("ul", "parcel-coverage-list");
  for (const row of analysis.parcels || []) {
    const item = make("li");
    const status = row.status === "no_grid_support" ? "不含共同网格的像元中心" :
      row.status === "no_valid_overlap" ? "无共同有效观测" : row.low_coverage ? "低覆盖" : "通过覆盖阈值";
    const details = row.joint_valid + " / " + row.total + " · " + formatPercent(row.coverage) + " · " + status +
      (row.mean_delta == null ? "" : " · 平均 ΔNDVI " + numberFormat.format(row.mean_delta));
    item.append(make("strong", "", row.id), make("span", "caption", details));
    if (row.coverage != null) {
      const bar = make("progress");
      bar.max = 1;
      bar.value = row.coverage;
      bar.setAttribute("aria-label", row.id + " 的共同有效覆盖率");
      item.append(bar);
    }
    list.append(item);
  }
  group.append(list);
  if (analysis.parcel_count > analysis.parcels.length) group.append(make("p", "caption", "这里只展示前 100 个地块，完整结果请看 CSV 或 JSON。"));
  panel.append(group);
}

function numeric(value) {
  if (typeof value === "number" && Number.isFinite(value)) return value;
  if (typeof value === "string" && value.trim() && Number.isFinite(Number(value))) return Number(value);
  return null;
}

function showResult(result, message, prior) {
  const area = numeric(result.area_m2 ?? result.candidate_area_m2);
  const count = numeric(result.feature_count ?? result.count ?? result.candidate_count)
    ?? (Array.isArray(result.geojson?.features) ? result.geojson.features.length : null);
  const revision = text(result.revision || result.version);
  state.previous = prior && { area: numeric(prior.area_m2), revision: text(prior.revision), geo: prior.geojson || null };
  state.current = { area, revision, geo: result.geojson || null, mapNote: text(result.map_note) };
  const oldArea = state.previous?.area ?? null;
  const delta = numeric(result.delta_m2) ?? (area !== null && oldArea !== null ? area - oldArea : null);
  $("metric-area").textContent = area === null ? "—" : numberFormat.format(area) + " m²";
  $("metric-count").textContent = count === null ? "—" : numberFormat.format(count);
  $("compare-panel").hidden = delta === null;
  if (delta !== null) {
    const prior = oldArea ?? (area === null ? null : area - delta);
    const previousRev = state.previous?.revision || text(result.parent);
    $("prior-label").textContent = previousRev ? "上版 · " + previousRev : "上版";
    $("current-label").textContent = revision ? "本版 · " + revision : "本版";
    $("prior-area").textContent = prior === null ? "—" : numberFormat.format(prior) + " m²";
    $("current-area").textContent = area === null ? "—" : numberFormat.format(area) + " m²";
    const pct = prior && prior > 0 ? "（" + numberFormat.format(Math.abs(delta / prior * 100)) + "%）" : "";
    $("comparison").textContent = delta === 0 ? "候选面积无变化" :
      "较上版" + (delta > 0 ? "增加 " : "减少 ") + numberFormat.format(Math.abs(delta)) + " m²" + pct;
  }
  flag("result-state", revision || "分析完成", "active");
  const reused = Array.isArray(result.reused) ? result.reused.length : numeric(result.reused);
  const detail = [
    revision ? "版本 " + revision : "",
    reused !== null ? "复用 " + numberFormat.format(reused) + " 个计算节点" : "",
  ].filter(Boolean).join(" · ");
  $("result-note").textContent = detail || text(message) || "分析完成。";
  state.path = text(result.candidate?.path || result.candidate_path || result.candidate);
  $("candidate-path").textContent = state.path;
  for (const id of ["candidate-path", "copy-path", "file-actions"]) $(id).hidden = !state.path;
  const canCompare = !!state.current.geo && !!state.previous?.geo;
  $("map-filter").hidden = !canCompare;
  $("map-mode").value = canCompare ? "overlay" : "current";
  drawMap();
}
const map = $("result-map");
const mapShapes = $("map-shapes");
const svg = "http://www.w3.org/2000/svg";
let camera = [0, 0, 640, 400];
let drag = null;
function fitMap() {
  camera = [0, 0, 640, 400];
  map.setAttribute("viewBox", camera.join(" "));
}

function emptyMap(title, subtitle) {
  $("map-empty-title").textContent = title;
  $("map-empty-body").textContent = subtitle;
  $("map-empty").hidden = false;
  for (const id of ["result-map", "map-tools", "map-chip"]) $(id).toggleAttribute("hidden", true);
  mapShapes.replaceChildren();
  fitMap();
}

function drawMap() {
  if (!state.current?.geo) {
    emptyMap("暂无地图预览", state.current?.mapNote || "可在 QGIS 中打开候选成果查看完整几何");
    return;
  }
  const view = $("map-mode").value;
  $("map-key-previous").hidden = view === "current";
  $("map-key-current").hidden = view === "previous";
  $("map-current-label").textContent = state.current.revision ? "本版 · " + state.current.revision : "本版";
  $("map-previous-label").textContent = state.previous?.revision ? "上版 · " + state.previous.revision : "上版";
  renderMap(state.current.geo, state.previous?.geo, view);
}

function renderMap(data, previous, view) {
  const paths = [];
  let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
  let budget = 140000;
  let layer = "current";
  function group(lines, closed) {
    if (!Array.isArray(lines) || budget < 0) return;
    const rings = [];
    for (const line of lines) {
      if (!Array.isArray(line)) continue;
      const points = [];
      for (const point of line) {
        if (--budget < 0) return;
        if (!Array.isArray(point) || !Number.isFinite(point[0]) || !Number.isFinite(point[1])) continue;
        points.push([point[0], point[1]]);
      }
      if (points.length < (closed ? 3 : 2)) continue;
      for (const [x, y] of points) {
        minX = Math.min(minX, x); minY = Math.min(minY, y);
        maxX = Math.max(maxX, x); maxY = Math.max(maxY, y);
      }
      rings.push(points);
    }
    if (rings.length) paths.push({ rings, closed, layer });
  }
  function visit(geo, depth = 0) {
    if (!geo || depth > 8 || --budget < 0) return;
    const c = geo.coordinates;
    switch (geo.type) {
      case "FeatureCollection":
      case "GeometryCollection": {
        const items = geo.features || geo.geometries;
        if (Array.isArray(items)) for (const item of items) {
          if (budget < 0) break;
          visit(item, depth + 1);
        }
        break;
      }
      case "Feature": visit(geo.geometry, depth + 1); break;
      case "Polygon": group(c, true); break;
      case "MultiPolygon":
        if (Array.isArray(c)) for (const polygon of c) {
          if (budget < 0) break;
          group(polygon, true);
        }
        break;
      case "LineString": group([c], false); break;
      case "MultiLineString": group(c, false); break;
    }
  }
  if (previous && typeof previous === "object") {
    layer = "previous";
    visit(previous);
  }
  layer = "current";
  visit(data);
  if (budget < 0 && previous && view !== "previous") {
    $("map-mode").value = "current";
    $("map-filter").hidden = true;
    renderMap(data, null, "current");
    $("map-key-current").hidden = false;
    $("map-key-previous").hidden = true;
    return;
  }
  if (budget < 0) {
    emptyMap("几何过于复杂", "请在 QGIS 中打开候选成果查看完整几何");
    return;
  }
  const visible = paths.filter((entry) => view === "overlay" || entry.layer === view);
  if (!visible.length) {
    emptyMap("没有可绘制的候选区", "请查看候选面积、要素数或完整成果");
    return;
  }
  // Local equirectangular display; source coordinates remain unchanged.
  const wgs84 = minX >= -180 && maxX <= 180 && minY >= -90 && maxY <= 90;
  const aspect = wgs84 ? Math.max(.025, Math.cos((minY + maxY) * Math.PI / 360)) : 1;
  const width = (maxX - minX) * aspect, height = maxY - minY;
  const scale = (width || height) ? Math.min(584 / (width || Number.EPSILON), 342 / (height || Number.EPSILON)) : 1;
  const x0 = (640 - width * scale) / 2, y0 = (400 - height * scale) / 2;
  const project = ([x, y]) => (x0 + (x - minX) * aspect * scale).toFixed(2) + "," + (y0 + (maxY - y) * scale).toFixed(2);
  const fragment = document.createDocumentFragment();
  for (const { rings, closed, layer: version } of visible) {
    const path = document.createElementNS(svg, "path");
    path.setAttribute("d", rings.map((ring) => "M" + ring.map(project).join("L") + (closed ? "Z" : "")).join(" "));
    path.setAttribute("class", "map-shape map-" + version + (closed ? "" : " map-line"));
    fragment.append(path);
  }
  mapShapes.replaceChildren(fragment);
  $("map-empty").hidden = true;
  for (const id of ["result-map", "map-tools", "map-chip"]) $(id).toggleAttribute("hidden", false);
  fitMap();
}

function zoom(scale) {
  const [x, y, w, h] = camera;
  const ratio = Math.min(2, Math.max(.08, w / 640 * scale));
  const nextW = 640 * ratio, nextH = 400 * ratio;
  camera = [x + (w - nextW) / 2, y + (h - nextH) / 2, nextW, nextH];
  map.setAttribute("viewBox", camera.join(" "));
}

$("map-mode").addEventListener("change", drawMap);
$("zoom-in").addEventListener("click", () => zoom(.76));
$("zoom-out").addEventListener("click", () => zoom(1 / .76));
$("fit-map").addEventListener("click", fitMap);
map.addEventListener("pointerdown", (event) => {
  if (event.button !== 0 || drag) return;
  drag = { id: event.pointerId, x: event.clientX, y: event.clientY };
  map.classList.add("dragging");
  map.setPointerCapture(event.pointerId);
});
map.addEventListener("pointermove", (event) => {
  if (drag?.id !== event.pointerId) return;
  const rect = map.getBoundingClientRect();
  const factor = Math.max(camera[2] / rect.width, camera[3] / rect.height);
  camera[0] -= (event.clientX - drag.x) * factor;
  camera[1] -= (event.clientY - drag.y) * factor;
  drag.x = event.clientX;
  drag.y = event.clientY;
  map.setAttribute("viewBox", camera.join(" "));
});
for (const type of ["pointerup", "pointercancel", "lostpointercapture"]) {
  map.addEventListener(type, (event) => {
    if (drag?.id === event.pointerId) {
      drag = null;
      map.classList.remove("dragging");
    }
  });
}
$("copy-path").addEventListener("click", async () => {
  if (!state.path) return;
  try {
    await navigator.clipboard.writeText(state.path);
    $("copy-path").textContent = "已复制";
  } catch {
    $("copy-path").textContent = "请手动复制";
    const selection = window.getSelection();
    if (selection) {
      const range = document.createRange();
      range.selectNodeContents($("candidate-path"));
      selection.removeAllRanges();
      selection.addRange(range);
    }
  }
  setTimeout(() => { $("copy-path").textContent = "复制成果路径"; }, 2000);
});
$("project-form").addEventListener("submit", (event) => {
  event.preventDefault();
  loadProject(false);
});
$("load-demo").addEventListener("click", () => loadProject(true));
$("connect-qgis").addEventListener("click", connectQgis);
$("activate-model").addEventListener("click", activateModel);
$("setup-qgis").addEventListener("click", () => {
  $("project-settings").open = true;
  $("qgis-root").focus();
});
$("setup-model").addEventListener("click", () => {
  $("model-settings").open = true;
  if (!state.saved && state.startupModel === "rules") {
    $("model-mode").value = "api";
    applyModelMode();
  }
  $("model-mode").focus();
});
$("upload-files").addEventListener("click", () => $("data-files").click());
$("data-files").addEventListener("change", (event) => {
  const files = [...event.target.files];
  event.target.value = "";
  importFiles(files);
});
$("binding-form").addEventListener("submit", (event) => {
  event.preventDefault();
  sendMessage("", "bindings");
});
$("message-form").addEventListener("submit", (event) => {
  event.preventDefault();
  sendMessage(input.value);
});
input.addEventListener("keydown", (event) => {
  if (event.key === "Enter" && event.ctrlKey && !event.isComposing) {
    event.preventDefault();
    $("message-form").requestSubmit();
  }
});
for (const button of suggestions) {
  button.addEventListener("click", () => {
    const prompt = button.dataset.prompt || button.dataset.suitabilityPrompt || "";
    if (button.classList.contains("catalog-link")) {
      sendMessage(prompt);
      return;
    }
    input.value = prompt;
    input.focus();
  });
}
$("new-chat").addEventListener("click", () => { newChat(); });
$("project-overview").addEventListener("click", () => sendMessage("描述这个工程里的图层", "shortcut"));
$("explain-result").addEventListener("click", () => sendMessage("解释最近成果", "shortcut"));
$("cancel-proposal").addEventListener("click", () => sendMessage("取消", "shortcut"));
$("review-proposal").addEventListener("click", () => {
  const proposal = state.proposal;
  if (!proposal) return;
  proposal.card.scrollIntoView({ block: "nearest" });
  proposal.confirm.focus();
});
$("result-toggle").addEventListener("click", () => {
  if ($("result-panel").hidden) revealResults();
  else openResults(false);
});
$("model-mode").addEventListener("change", applyModelMode);
$("remember-model").addEventListener("click", rememberModel);
$("forget-model").addEventListener("click", () => toggleForget($("forget-panel").hidden));
$("confirm-forget-model").addEventListener("click", forgetModel);
$("cancel-forget-model").addEventListener("click", () => toggleForget(false));
$("model-form").addEventListener("submit", (event) => { event.preventDefault(); testModel(); });
$("reset-model").addEventListener("click", () => {
  $("model-form").reset();
  applyModelMode();
  $("model-endpoint").focus();
});
for (const id of ["model-endpoint", "model-name", "model-key"]) {
  $(id).addEventListener("input", () => {
    if (!state.modelConfig) return;
    clearModelTest();
    modelStatus("配置已修改，请重新测试。");
    controls();
  });
}
connect();
