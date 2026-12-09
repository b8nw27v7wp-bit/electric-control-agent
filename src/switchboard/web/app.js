const state = {
  sessionId: null,
  provider: null,
  model: null,
  providers: [],
  pending: [],
  mockDevice: null,
  deviceSpecs: {},
  openSpecs: new Set(),
  token: localStorage.getItem("switchboard.token") || "",
};

const $ = (id) => document.getElementById(id);

async function api(path, options = {}) {
  const headers = { "Content-Type": "application/json" };
  if (state.token) headers.Authorization = `Bearer ${state.token}`;
  const response = await fetch(path, {
    ...options,
    headers: { ...headers, ...(options.headers || {}) },
  });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    const detail = typeof data.detail === "string" ? data.detail : JSON.stringify(data);
    throw new Error(detail || `HTTP ${response.status}`);
  }
  return data;
}

function fmtValue(value) {
  if (value === null || value === undefined) return "—";
  if (typeof value === "boolean") return value ? "开" : "关";
  if (typeof value === "number") {
    if (Number.isInteger(value)) return String(value);
    return String(Number(value.toFixed(3)));
  }
  return String(value);
}

function addMessage(role, text) {
  const box = $("messages");
  const empty = box.querySelector(".empty");
  if (empty) empty.remove();
  const item = document.createElement("div");
  item.className = `msg ${role}`;
  const who = document.createElement("div");
  who.className = "who";
  who.textContent = role === "user" ? "你" : role === "error" ? "错误" : "switchboard";
  const body = document.createElement("div");
  body.className = "text";
  body.textContent = text;
  item.append(who, body);
  box.append(item);
  box.scrollTop = box.scrollHeight;
}

function toast(text, bad = false) {
  const node = $("toast");
  node.textContent = text;
  node.className = `toast${bad ? " bad" : ""}`;
  clearTimeout(toast._timer);
  toast._timer = setTimeout(() => node.classList.add("hidden"), 2600);
}

function banner(text) {
  const node = $("banner");
  if (!text) {
    node.classList.add("hidden");
    return;
  }
  node.textContent = text;
  node.classList.remove("hidden");
}

function setConn(text, ok) {
  const node = $("conn");
  node.textContent = text;
  node.className = `chip ${ok ? "chip-ok" : "chip-bad"}`;
}

// --------------------------------------------------------------------------- //
// 模型
// --------------------------------------------------------------------------- //

async function loadModels() {
  const data = await api("/api/models");
  state.providers = data.providers;
  const select = $("provider");
  select.innerHTML = "";
  for (const item of data.providers) {
    const option = document.createElement("option");
    option.value = item.name;
    option.textContent = item.name;
    select.append(option);
  }
  const first = state.providers.find((item) => item.name === data.default) || state.providers[0];
  if (first) {
    state.provider = first.name;
    state.model = first.model;
    select.value = first.name;
    updateModelLabel();
  }
  select.onchange = () => {
    const picked = state.providers.find((item) => item.name === select.value);
    state.provider = select.value;
    state.model = picked ? picked.model : null;
    state.sessionId = null;
    updateModelLabel();
    addMessage("assistant", `已切换到 ${state.provider}/${state.model}，下一条消息会新开会话。`);
  };
}

function updateModelLabel() {
  const picked = state.providers.find((item) => item.name === state.provider);
  const key = picked ? (picked.key_set ? "" : "（未设置 key）") : "";
  $("model-name").textContent = state.model ? `${state.model}${key}` : "";
}

// --------------------------------------------------------------------------- //
// 状态
// --------------------------------------------------------------------------- //

function pointRow(point) {
  const row = document.createElement("div");
  row.className = "point";

  const name = document.createElement("span");
  name.className = "name";
  name.textContent = point.label;

  const value = document.createElement("span");
  value.className = "value";
  value.textContent = `${fmtValue(point.value)}${point.unit ? ` ${point.unit}` : ""}`;

  const quality = document.createElement("span");
  const label = point.quality || "unknown";
  quality.className = `q q-${label}${label === "good" ? " q-none" : ""}`;
  quality.textContent = label === "good" ? "" : label;

  row.append(name, value, quality);
  return row;
}

function pointSpecList(spec) {
  const details = document.createElement("details");
  details.className = "pointspec";
  // refreshState 每秒重建卡片；展开状态存在 state 里，重建后恢复。
  details.open = state.openSpecs.has(spec.id);
  details.addEventListener("toggle", () => {
    if (details.open) state.openSpecs.add(spec.id);
    else state.openSpecs.delete(spec.id);
  });
  const summary = document.createElement("summary");
  summary.textContent = "点表（只读）";
  details.append(summary);

  const head = document.createElement("div");
  head.className = "pointspec-meta muted";
  head.textContent = `${spec.transport} · word_order=${spec.word_order} · ${
    spec.exclusive_write ? "独占写入" : "非独占写入"
  }`;
  details.append(head);

  const grid = document.createElement("div");
  grid.className = "pointspec-grid";
  for (const point of spec.points) {
    const row = document.createElement("div");
    row.className = "pointspec-row";
    const scope =
      point.min !== null || point.max !== null
        ? ` · 范围 ${point.min ?? "-"}..${point.max ?? "-"}`
        : "";
    row.textContent =
      `${point.name} · ${point.kind} · ${point.dtype} · 地址 ${point.address}` +
      `（${point.register_count} 字）· ${point.writable ? "可写" : "只读"}${scope}`;
    grid.append(row);
  }
  details.append(grid);
  return details;
}

function deviceCard(device, spec) {
  const card = document.createElement("div");
  card.className = "device";

  const head = document.createElement("div");
  head.className = "device-head";

  const titleBox = document.createElement("div");
  const title = document.createElement("div");
  title.className = "device-title";
  title.textContent = device.name;
  const meta = document.createElement("div");
  meta.className = "device-meta";
  meta.textContent = `${device.id} · ${device.transport} · ${device.connected ? "已连接" : "未连接"}`;
  titleBox.append(title, meta);

  const actions = document.createElement("div");
  actions.className = "device-actions";
  if (device.mock) {
    const button = document.createElement("button");
    button.className = "ghost";
    button.textContent = "模拟控制";
    button.onclick = () => openMock(device);
    actions.append(button);
  }

  head.append(titleBox, actions);
  card.append(head);

  const points = document.createElement("div");
  for (const point of device.points) points.append(pointRow(point));
  card.append(points);
  if (spec) card.append(pointSpecList(spec));
  return card;
}

async function loadDeviceSpecs() {
  const data = await api("/api/devices");
  state.deviceSpecs = Object.fromEntries(data.devices.map((item) => [item.id, item]));
}

let stateBusy = false;
async function refreshState() {
  if (stateBusy) return;
  stateBusy = true;
  try {
    const data = await api("/api/state");
    setConn("已连接", true);
    const box = $("devices");
    box.innerHTML = "";
    for (const device of data.devices) box.append(deviceCard(device, state.deviceSpecs[device.id]));
    const poller = data.poller;
    $("poll-info").textContent = poller
      ? `刷新 ${poller.interval_s}s · ${poller.running ? "运行中" : "已停止"}`
      : "按需刷新";
    banner(
      data.audit_degraded
        ? `审计降级：${data.audit_error || "落盘端未接受记录"}（操作仍会执行）`
        : ""
    );
  } catch (error) {
    setConn("连接失败", false);
    banner(`无法读取状态：${error.message}`);
  } finally {
    stateBusy = false;
  }
}

// --------------------------------------------------------------------------- //
// 审计
// --------------------------------------------------------------------------- //

function auditRow(record) {
  const row = document.createElement("div");
  row.className = "audit-row";

  const time = document.createElement("span");
  time.className = "t";
  time.textContent = new Date(record.ts).toLocaleTimeString("zh-CN", { hour12: false });

  const what = document.createElement("span");
  what.className = "what";
  what.textContent = `${record.device}.${record.point} ${fmtValue(record.requested)}`;

  const why = document.createElement("span");
  why.className = "why";
  const cause = record.rule_id ? `${record.rule_id} · ${record.reason}` : record.reason;
  why.textContent = record.decision_reason
    ? `${cause}（判定：${record.decision_reason}）`
    : cause;

  const status = document.createElement("span");
  status.className = `status-${record.status}`;
  status.textContent = record.status;

  row.append(time, what, why, status);
  return row;
}

async function refreshAudit() {
  try {
    const data = await api("/api/audit?limit=30");
    const box = $("audit");
    box.innerHTML = "";
    const records = [...data.records].reverse();
    if (!records.length) {
      box.textContent = "暂无记录";
      box.className = "audit-list muted";
      return;
    }
    box.className = "audit-list";
    for (const record of records) box.append(auditRow(record));
    $("audit-info").textContent = `${records.length} 条 · 最新在上`;
  } catch (error) {
    $("audit-info").textContent = `读取失败：${error.message}`;
  }
}

// --------------------------------------------------------------------------- //
// 场景
// --------------------------------------------------------------------------- //

async function loadScenes() {
  const scenes = await api("/api/scenes");
  const box = $("scenes");
  box.innerHTML = "";
  for (const [name, scene] of Object.entries(scenes)) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "scene";
    button.textContent = scene.label;
    button.title = scene.description || name;
    button.onclick = async () => {
      try {
        const result = await api(`/api/scenes/${encodeURIComponent(name)}`, { method: "POST" });
        addMessage(result.ok ? "assistant" : "error", result.summary);
        refreshState();
        refreshAudit();
      } catch (error) {
        addMessage("error", error.message);
      }
    };
    box.append(button);
  }
}

// --------------------------------------------------------------------------- //
// 确认
// --------------------------------------------------------------------------- //

function openConfirm(pending) {
  state.pending = pending;
  const body = document.createElement("div");
  const intro = document.createElement("p");
  intro.textContent = "以下操作需要人工确认。确认前请核对点位和目标值：";
  body.append(intro);
  const list = document.createElement("ul");
  for (const item of pending) {
    const entry = document.createElement("li");
    entry.textContent = `${item.device}.${item.point} → ${fmtValue(item.requested)}（${item.reason || item.rule_id || "策略要求"}）`;
    list.append(entry);
  }
  body.append(list);
  openModal("需要二次确认", body, "确认执行", async () => {
    for (const item of pending) {
      try {
        const result = await api("/api/confirm", {
          method: "POST",
          body: JSON.stringify({ token: item.token }),
        });
        const receipt = result.receipt;
        addMessage(
          receipt.status === "applied" ? "assistant" : "error",
          `${receipt.device}.${receipt.point}：${receipt.status}${receipt.detail ? ` · ${receipt.detail}` : ""}`
        );
      } catch (error) {
        addMessage("error", `确认失败：${error.message}`);
      }
    }
    closeModal();
    refreshState();
    refreshAudit();
  });
}

// --------------------------------------------------------------------------- //
// 模态框
// --------------------------------------------------------------------------- //

function openModal(title, body, okText, onOk) {
  $("modal-title").textContent = title;
  const container = $("modal-body");
  container.innerHTML = "";
  container.append(body);
  const ok = $("modal-ok");
  ok.textContent = okText;
  ok.onclick = onOk;
  $("modal").classList.remove("hidden");
}

function closeModal() {
  $("modal").classList.add("hidden");
  state.mockDevice = null;
}

// --------------------------------------------------------------------------- //
// 虚拟设备控制
// --------------------------------------------------------------------------- //

async function openMock(device) {
  state.mockDevice = device;
  const body = document.createElement("div");

  const status = document.createElement("p");
  status.className = "muted";
  status.textContent = "读取中…";
  body.append(status);

  const row = document.createElement("div");
  row.className = "form-row";
  const label = document.createElement("label");
  label.textContent = "点位";
  const select = document.createElement("select");
  const writable = device.points.filter((point) => point.writable);
  for (const point of writable) {
    const option = document.createElement("option");
    option.value = point.name;
    option.textContent = `${point.label}（${point.kind}）`;
    select.append(option);
  }
  row.append(label, select);

  const valueRow = document.createElement("div");
  valueRow.className = "form-row";
  const valueLabel = document.createElement("label");
  valueLabel.textContent = "值";
  const input = document.createElement("input");
  input.placeholder = "true/false 或数字";
  valueRow.append(valueLabel, input);

  const seed = document.createElement("button");
  seed.type = "button";
  seed.textContent = "写入初值";
  seed.onclick = async () => {
    const point = writable.find((item) => item.name === select.value);
    if (!point) return;
    let value;
    const raw = input.value.trim();
    if (point.kind === "coil" || point.kind === "discrete_input") {
      value = ["1", "true", "on", "开", "是"].includes(raw.toLowerCase());
    } else {
      value = Number(raw);
      if (Number.isNaN(value)) {
        toast("请输入数字", true);
        return;
      }
    }
    try {
      await api("/api/mock/seed", {
        method: "POST",
        body: JSON.stringify({ device: device.id, point: point.name, value }),
      });
      toast("初值已写入");
      refreshState();
    } catch (error) {
      toast(error.message, true);
    }
  };

  const faults = document.createElement("div");
  faults.className = "faults";

  const offline = document.createElement("button");
  offline.type = "button";
  offline.className = "ghost";
  offline.textContent = "切换离线";
  offline.onclick = async () => {
    const current = await api(`/api/mock/${device.id}`);
    await api("/api/mock/fault", {
      method: "POST",
      body: JSON.stringify({
        device: device.id,
        mode: "offline",
        enabled: !current.offline,
      }),
    });
    toast(current.offline ? "设备已恢复" : "设备已标为离线");
    refreshMock(device, status);
    refreshState();
  };

  const noReadback = document.createElement("button");
  noReadback.type = "button";
  noReadback.className = "ghost";
  noReadback.textContent = "下一次写回读不变";
  noReadback.onclick = async () => {
    await api("/api/mock/fault", {
      method: "POST",
      body: JSON.stringify({
        device: device.id,
        mode: "fail_next_write",
        enabled: true,
      }),
    });
    toast("下一次写入会成功但回读不变");
    refreshMock(device, status);
  };

  const exception = document.createElement("button");
  exception.type = "button";
  exception.className = "ghost";
  exception.textContent = "切换从站异常码";
  exception.onclick = async () => {
    const current = await api(`/api/mock/${device.id}`);
    await api("/api/mock/fault", {
      method: "POST",
      body: JSON.stringify({
        device: device.id,
        mode: "exception_code",
        enabled: current.exception_code === null,
        code: 2,
      }),
    });
    toast(current.exception_code === null ? "已注入异常码 2" : "异常码已清除");
    refreshMock(device, status);
    refreshState();
  };

  faults.append(offline, noReadback, exception);
  body.append(row, valueRow, seed, faults);
  openModal(`模拟控制 · ${device.name}`, body, "关闭", () => closeModal());
  refreshMock(device, status);
}

async function refreshMock(device, statusNode) {
  try {
    const data = await api(`/api/mock/${device.id}`);
    const parts = [
      data.offline ? "离线" : "在线",
      data.fail_next_write ? "下一次回读不变" : null,
      data.exception_code ? `异常码 ${data.exception_code}` : null,
      `${data.writes} 次写入`,
    ].filter(Boolean);
    statusNode.textContent = parts.join(" · ");
  } catch (error) {
    statusNode.textContent = error.message;
  }
}

// --------------------------------------------------------------------------- //
// 对话与急停
// --------------------------------------------------------------------------- //

async function sendChat(text) {
  const content = text.trim();
  if (!content) return;
  addMessage("user", content);
  $("chat-input").value = "";
  try {
    const result = await api("/api/chat", {
      method: "POST",
      body: JSON.stringify({
        message: content,
        session_id: state.sessionId,
        provider: state.provider,
      }),
    });
    state.sessionId = result.session_id;
    state.model = result.model;
    updateModelLabel();
    addMessage("assistant", result.reply);
    if (result.reset) toast("已切换到新会话");
    if (result.pending && result.pending.length) openConfirm(result.pending);
    refreshState();
    refreshAudit();
  } catch (error) {
    addMessage("error", error.message);
  }
}

async function estop() {
  try {
    const result = await api("/api/estop", { method: "POST" });
    toast(`已急停：${result.count} 个回路断开`);
    addMessage("assistant", `急停已执行，断开 ${result.count} 个可写输出。`);
    refreshState();
    refreshAudit();
  } catch (error) {
    toast(`急停失败：${error.message}`, true);
  }
}

// --------------------------------------------------------------------------- //
// 启动
// --------------------------------------------------------------------------- //

$("chat-form").onsubmit = (event) => {
  event.preventDefault();
  sendChat($("chat-input").value);
};
$("estop").onclick = estop;
$("token").value = state.token;
$("token").oninput = (event) => {
  state.token = event.target.value.trim();
  if (state.token) localStorage.setItem("switchboard.token", state.token);
  else localStorage.removeItem("switchboard.token");
};
$("modal-cancel").onclick = closeModal;
$("new-session").onclick = () => {
  state.sessionId = null;
  $("messages").innerHTML = '<div class="empty">已开始新会话。</div>';
  toast("下一条消息会创建新会话");
};

(async function init() {
  try {
    await Promise.all([loadModels(), loadScenes(), loadDeviceSpecs()]);
    await refreshState();
    await refreshAudit();
  } catch (error) {
    setConn("连接失败", false);
    banner(`初始化失败：${error.message}`);
  }
  setInterval(refreshState, 1000);
  setInterval(refreshAudit, 4000);
})();
