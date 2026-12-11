const $ = (id) => document.getElementById(id);

const ICON_SEND = `
  <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2"
       stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
    <path d="M12 19V5M6 11l6-6 6 6"/>
  </svg>`;

const ICON_PAUSE = `
  <svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true">
    <rect x="7" y="6" width="3.6" height="12" rx="1.3"/>
    <rect x="13.4" y="6" width="3.6" height="12" rx="1.3"/>
  </svg>`;

const STATUS_TEXT = {
  applied: "已执行",
  rejected: "已拒绝",
  failed: "失败",
  verify_mismatch: "回读不符",
  confirm_pending: "待确认",
};

const QUALITY_TEXT = {
  good: "",
  stale: "过期",
  unknown: "未知",
  error: "失败",
  bad: "异常",
};

const state = {
  sessionId: null,
  provider: null,
  model: null,
  providers: [],
  scenes: {},
  pending: [],
  mockDevice: null,
  sending: false,
  abort: null,
  confirmBusy: false,
  threadStarted: false,
  stateSig: "",
  auditKey: "",
};

const pointRefs = new Map();
const reduceMotion = window.matchMedia("(prefers-reduced-motion: reduce)");

// --------------------------------------------------------------------------- //
// 基础
// --------------------------------------------------------------------------- //

async function api(path, options = {}) {
  const response = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...options,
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

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function toast(text, bad = false) {
  const node = $("toast");
  node.textContent = text;
  node.className = `toast${bad ? " bad" : ""}`;
  clearTimeout(toast._timer);
  toast._timer = setTimeout(() => node.classList.add("hidden"), 2600);
}

function setBanner(text) {
  const node = $("banner");
  if (!text) {
    node.classList.add("hidden");
    node.textContent = "";
    return;
  }
  node.textContent = text;
  node.classList.remove("hidden");
}

function setConn(text, ok) {
  const node = $("conn");
  node.className = `conn ${ok ? "conn-ok" : "conn-bad"}`;
  node.querySelector(".conn-text").textContent = text;
}

function scrollThread() {
  const box = $("thread");
  requestAnimationFrame(() => {
    box.scrollTo({
      top: box.scrollHeight,
      behavior: reduceMotion.matches ? "auto" : "smooth",
    });
  });
}

// --------------------------------------------------------------------------- //
// 消息流
// --------------------------------------------------------------------------- //

function addMessage(role, text) {
  const inner = $("thread-inner");
  const intro = inner.querySelector(".intro");
  if (intro) intro.remove();
  state.threadStarted = true;

  const turn = el("article", `turn turn-${role}`);

  if (role === "user") {
    turn.append(el("div", "bubble", text));
  } else if (role === "note") {
    turn.append(el("div", "note", text));
  } else {
    const body = el("div", "turn-body");
    if (role === "error") body.append(el("div", "turn-tag", "没有执行"));
    body.append(el("div", "turn-text", text));
    turn.append(body);
  }

  inner.append(turn);
  scrollThread();
}

function addNote(text) {
  addMessage("note", text);
}

function setThinking(on) {
  const inner = $("thread-inner");
  const existing = inner.querySelector(".turn-thinking");
  if (on && !existing) {
    const turn = el("article", "turn turn-assistant turn-thinking");
    const dots = el("div", "dots");
    dots.append(el("span"), el("span"), el("span"));
    turn.append(dots);
    inner.append(turn);
    scrollThread();
  } else if (!on && existing) {
    existing.remove();
  }
}

function renderIntro() {
  const inner = $("thread-inner");
  inner.innerHTML = "";
  state.threadStarted = false;

  const intro = el("div", "intro");
  const title = el("h1", "intro-title", "今天想动哪个回路？");
  const text = el(
    "p",
    "intro-text",
    "直接说一句话。写操作会先过策略检查，执行后回读核对，每一次写入都进审计。"
  );
  intro.append(title, text);
  inner.append(intro);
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
  const first =
    state.providers.find((item) => item.name === data.default) || state.providers[0];
  if (first) {
    state.provider = first.name;
    state.model = first.model;
    select.value = first.name;
    updateModelNote();
  }
  select.onchange = () => {
    const picked = state.providers.find((item) => item.name === select.value);
    state.provider = select.value;
    state.model = picked ? picked.model : null;
    state.sessionId = null;
    updateModelNote();
    addNote(`已切换到 ${state.provider} / ${state.model}，下一条消息会新开会话。`);
  };
}

function updateModelNote() {
  const picked = state.providers.find((item) => item.name === state.provider);
  const parts = [];
  if (state.model && state.model !== state.provider) parts.push(state.model);
  if (picked && !picked.key_set) parts.push("未设置 key");
  $("model-name").textContent = parts.join(" · ");
}

// --------------------------------------------------------------------------- //
// 设备状态
// --------------------------------------------------------------------------- //

function deviceSignature(devices) {
  return JSON.stringify(
    devices.map((device) => [
      device.id,
      device.connected,
      device.points.map((point) => [point.name, point.label, point.writable, point.unit]),
    ])
  );
}

function renderDevices(devices) {
  const box = $("devices");
  const sig = deviceSignature(devices);

  if (sig !== state.stateSig) {
    state.stateSig = sig;
    pointRefs.clear();
    box.innerHTML = "";

    if (!devices.length) {
      box.append(el("p", "menu-empty", "没有配置设备。"));
    }

    for (const device of devices) {
      const card = el("article", "device");

      const head = el("div", "device-head");
      const titles = el("div", "");
      titles.append(el("div", "device-name", device.name));
      titles.append(el("div", "device-meta", `${device.id} · ${device.transport}`));

      const tools = el("div", "device-tools");
      const devState = el("span", `dev-state${device.connected ? "" : " is-down"}`);
      devState.append(el("span", "lamp"), el("span", "", device.connected ? "在线" : "未连接"));
      tools.append(devState);
      if (device.mock) {
        const mock = el("button", "link-btn", "模拟控制");
        mock.type = "button";
        mock.onclick = () => openMock(device);
        tools.append(mock);
      }

      head.append(titles, tools);
      card.append(head);

      const points = el("div", "points");
      for (const point of device.points) {
        const row = el("div", "point");
        row.append(el("span", "point-name", point.label));

        const reading = el("span", "point-reading");
        const value = el("span", "point-value", "—");
        const unit = el("span", "point-unit", point.unit || "");
        const quality = el("span", "point-quality hidden");
        reading.append(value, unit, quality);
        row.append(reading);
        points.append(row);

        pointRefs.set(`${device.id}/${point.name}`, { value, unit, quality });
      }
      card.append(points);
      box.append(card);
    }
  }

  for (const device of devices) {
    for (const point of device.points) {
      const refs = pointRefs.get(`${device.id}/${point.name}`);
      if (!refs) continue;
      refs.value.textContent = fmtValue(point.value);
      refs.unit.textContent = point.unit || "";

      const quality = point.quality || "unknown";
      refs.quality.className = `point-quality q-${quality}${quality === "good" ? " hidden" : ""}`;
      refs.quality.textContent = QUALITY_TEXT[quality] ?? quality;
      refs.quality.title =
        point.seconds_ago !== null && point.seconds_ago !== undefined
          ? `${quality} · ${Math.max(0, Math.round(point.seconds_ago))} 秒前`
          : quality;
    }
  }
}

// --------------------------------------------------------------------------- //
// 运行概览：负载趋势与回路热力
// --------------------------------------------------------------------------- //

const TREND_LIMIT = 120;
const trendHistory = [];
let trendKey = null;

const HEAT_WINDOW = 120;
const HEAT_COLS = 24;
const HEAT_BUCKET = HEAT_WINDOW / HEAT_COLS;
const heatHistory = new Map();
const heatRows = [];
let heatSig = "";
let dimmerRef = null;

function pickTrendPoint(devices) {
  const numeric = [];
  for (const device of devices) {
    for (const point of device.points) {
      if (typeof point.value === "number") numeric.push({ device, point });
    }
  }
  return (
    numeric.find(({ point }) => point.name === "power_total") ||
    numeric.find(({ point }) => point.unit === "kW") ||
    numeric.find(({ point }) => point.writable && point.unit === "%") ||
    numeric[0] ||
    null
  );
}

function updateTrend(devices) {
  const target = pickTrendPoint(devices);
  if (!target) return;

  const { point } = target;
  const key = `${target.device.id}/${point.name}`;
  if (key !== trendKey) {
    trendKey = key;
    trendHistory.length = 0;
  }
  if (typeof point.value === "number") {
    trendHistory.push(point.value);
    if (trendHistory.length > TREND_LIMIT) trendHistory.shift();
  }

  const samples = trendHistory.length;
  $("trend-label").textContent = point.label;
  $("trend-unit").textContent = point.unit || "";
  $("trend-value").textContent = fmtValue(point.value);
  $("trend-range").textContent =
    samples >= 2 ? `峰值 ${fmtValue(Math.max(...trendHistory))}` : "";
  $("trend-window").textContent = samples >= TREND_LIMIT ? "最近 2 分钟" : `最近 ${samples} 秒`;
  $("trend-from").textContent = samples >= TREND_LIMIT ? "2 分钟前" : `${samples} 秒前`;

  renderTrendChart();
}

function renderTrendChart() {
  const svg = $("trend-chart");
  const values = trendHistory;
  const W = 360;
  const H = 96;
  const inset = 3;
  const padY = 9;

  if (!values.length) {
    svg.innerHTML = "";
    return;
  }

  let lo = Math.min(...values);
  let hi = Math.max(...values);
  const delta = hi - lo;
  if (delta < 0.000001) {
    const pad = Math.max(Math.abs(hi) * 0.2, 0.5);
    lo -= pad;
    hi += pad;
  } else {
    const pad = delta * 0.18;
    lo -= pad;
    hi += pad;
  }

  const span = Math.max(values.length - 1, 1);
  const step = (W - inset * 2) / span;
  const x = (index) => (values.length === 1 ? W - inset : inset + index * step);
  const y = (value) => padY + ((hi - value) / (hi - lo)) * (H - padY * 2);

  const coords = values.map((value, index) => `${x(index).toFixed(2)},${y(value).toFixed(2)}`);
  const line = `M ${coords.join(" L ")}`;
  const area = `${line} L ${x(values.length - 1).toFixed(2)},${H} L ${x(0).toFixed(2)},${H} Z`;

  const grid = [0.33, 0.5, 0.67]
    .map(
      (f) =>
        `<line x1="0" y1="${(H * f).toFixed(1)}" x2="${W}" y2="${(H * f).toFixed(1)}" stroke="#f1efe9" stroke-width="1"/>`
    )
    .join("");

  const lastX = x(values.length - 1).toFixed(2);
  const lastY = y(values[values.length - 1]).toFixed(2);

  svg.innerHTML = `
    ${grid}
    <path d="${area}" fill="rgba(47, 92, 196, 0.10)"/>
    <path d="${line}" fill="none" stroke="#2f5cc4" stroke-width="1.8"
          stroke-linejoin="round" stroke-linecap="round"/>
    <circle cx="${lastX}" cy="${lastY}" r="3.2" fill="#2f5cc4"/>
  `;
}

function updateHeatmap(devices) {
  const grid = $("heatmap");
  const dimmerBox = $("dimmer");

  let board = null;
  let best = 0;
  for (const device of devices) {
    const coils = device.points.filter((point) => point.kind === "coil").length;
    if (coils > best) {
      best = coils;
      board = device;
    }
  }
  if (!board || best < 2) {
    grid.classList.add("hidden");
    dimmerBox.classList.add("hidden");
    return;
  }
  grid.classList.remove("hidden");
  dimmerBox.classList.remove("hidden");

  const coils = board.points.filter((point) => point.kind === "coil").slice(0, 8);
  const dimmer = board.points.find((point) => point.writable && point.unit === "%");
  const sig = `${board.id}|${coils.map((point) => point.name).join(",")}|${dimmer ? dimmer.name : ""}`;

  if (sig !== heatSig) {
    heatSig = sig;
    heatRows.length = 0;
    grid.innerHTML = "";
    dimmerBox.innerHTML = "";
    dimmerRef = null;

    coils.forEach((point, index) => {
      const row = el("div", "heat-row");
      row.title = point.label;
      const cells = el("div", "heat-cells");
      const cellNodes = [];
      for (let c = 0; c < HEAT_COLS; c += 1) {
        const cell = el("span", "heat-cell lv0");
        cells.append(cell);
        cellNodes.push(cell);
      }
      const state = el("span", "heat-state", "—");
      row.append(el("span", "heat-label", String(index + 1)), cells, state);
      grid.append(row);

      heatRows.push({ name: point.name, label: point.label, cells: cellNodes, state });
      if (!heatHistory.has(point.name)) heatHistory.set(point.name, []);
    });

    if (dimmer) {
      const row = el("div", "dimmer-row");
      const bar = el("div", "dimmer-bar");
      const fill = el("div", "dimmer-fill");
      bar.append(fill);
      const val = el("span", "dimmer-val", "—");
      row.append(el("span", "dimmer-name", dimmer.label), bar, val);
      dimmerBox.append(row);
      dimmerRef = { name: dimmer.name, fill, val };
    }
  }

  const byName = new Map(board.points.map((point) => [point.name, point]));
  let samples = 0;

  for (const row of heatRows) {
    const point = byName.get(row.name);
    const value = point ? point.value : null;
    const sample = value === true ? 1 : value === false ? 0 : null;

    const history = heatHistory.get(row.name);
    history.push(sample);
    if (history.length > HEAT_WINDOW) history.shift();
    samples = Math.max(samples, history.length);

    const start = HEAT_WINDOW - history.length;
    for (let c = 0; c < HEAT_COLS; c += 1) {
      let on = 0;
      let known = 0;
      for (let k = 0; k < HEAT_BUCKET; k += 1) {
        const pos = c * HEAT_BUCKET + k;
        if (pos < start) continue;
        const entry = history[pos - start];
        if (entry === null) continue;
        known += 1;
        on += entry;
      }
      let level = 0;
      if (known > 0 && on > 0) {
        const ratio = on / known;
        level = ratio >= 0.99 ? 4 : ratio >= 0.66 ? 3 : ratio >= 0.33 ? 2 : 1;
      }
      const className = `heat-cell lv${level}`;
      if (row.cells[c].className !== className) row.cells[c].className = className;
    }

    const on = value === true;
    row.state.textContent = value === null || value === undefined ? "—" : on ? "开" : "关";
    row.state.classList.toggle("is-on", on);
    row.state.title = `${row.label} · ${on ? "开" : "关"}`;
  }

  $("heat-window").textContent =
    samples >= HEAT_WINDOW ? "最近 2 分钟" : `最近 ${Math.max(samples, 0)} 秒`;

  if (dimmerRef) {
    const point = byName.get(dimmerRef.name);
    const value = point ? point.value : null;
    const percent = typeof value === "number" ? Math.max(0, Math.min(100, value)) : 0;
    dimmerRef.fill.style.width = `${percent}%`;
    dimmerRef.val.textContent = typeof value === "number" ? `${fmtValue(value)}%` : "—";
  }
}

let stateBusy = false;
async function refreshState() {
  if (stateBusy) return;
  stateBusy = true;
  try {
    const data = await api("/api/state");
    setConn("已连接", true);
    renderDevices(data.devices);
    updateTrend(data.devices);
    updateHeatmap(data.devices);

    const poller = data.poller;
    $("poll-info").textContent = poller
      ? `${poller.interval_s}s 刷新${poller.running ? "" : " · 已暂停"}`
      : "按需刷新";

    setBanner(
      data.audit_degraded
        ? `审计降级：${data.audit_error || "落盘端未接受记录"}，操作仍会执行。`
        : ""
    );
  } catch (error) {
    setConn("连接中断", false);
    setBanner(`无法读取状态：${error.message}`);
  } finally {
    stateBusy = false;
  }
}

// --------------------------------------------------------------------------- //
// 审计
// --------------------------------------------------------------------------- //

function auditRow(record) {
  const row = el("div", "audit-row");

  const when = new Date(record.ts);
  const time = el(
    "span",
    "audit-time",
    Number.isNaN(when.getTime())
      ? "--:--:--"
      : when.toLocaleTimeString("zh-CN", { hour12: false })
  );

  const main = el("div", "audit-main");
  main.append(el("div", "audit-action", `${record.device}.${record.point} → ${fmtValue(record.requested)}`));
  const why = record.rule_id ? `${record.rule_id} · ${record.reason}` : record.reason;
  if (why) main.append(el("div", "audit-why", why));
  row.title = `${record.device}.${record.point} → ${fmtValue(record.requested)}${why ? `\n${why}` : ""}`;

  const status = el(
    "span",
    `audit-status st-${record.status}`,
    STATUS_TEXT[record.status] ?? record.status
  );
  if (record.status === "applied") {
    status.textContent = "";
    status.classList.add("is-dot");
    status.title = "已执行";
  }

  row.append(time, main, status);
  return row;
}

function renderAudit(records) {
  const key = records
    .map((r) => `${r.ts}|${r.device}|${r.point}|${r.status}|${r.requested}`)
    .join(";");
  if (key === state.auditKey) return;
  state.auditKey = key;

  const box = $("audit");
  box.innerHTML = "";
  $("audit-info").textContent = records.length ? `${records.length} 条` : "";

  if (!records.length) {
    box.className = "audit audit-empty";
    box.textContent = "还没有写入记录";
    return;
  }
  box.className = "audit";
  for (const record of records) box.append(auditRow(record));
}

async function refreshAudit() {
  try {
    const data = await api("/api/audit?limit=30");
    renderAudit([...data.records].reverse());
  } catch (error) {
    $("audit-info").textContent = `读取失败`;
  }
}

// --------------------------------------------------------------------------- //
// 场景
// --------------------------------------------------------------------------- //

async function loadScenes() {
  state.scenes = await api("/api/scenes");
  renderSceneSwitch();
  if (!state.threadStarted) renderIntro();
}

function renderSceneSwitch() {
  const box = $("scene-switch");
  const entries = Object.entries(state.scenes);
  box.innerHTML = "";
  $("rail-scenes").classList.toggle("hidden", !entries.length);

  for (const [name, scene] of entries) {
    const button = el("button", "scene-chip", scene.label || name);
    button.type = "button";
    button.title = scene.description || name;
    button.onclick = () => runScene(name);
    box.append(button);
  }
}

async function runScene(name) {
  try {
    const result = await api(`/api/scenes/${encodeURIComponent(name)}`, { method: "POST" });
    addMessage(result.ok ? "assistant" : "error", result.summary);
    refreshState();
    refreshAudit();
  } catch (error) {
    addMessage("error", error.message);
  }
}

// --------------------------------------------------------------------------- //
// 确认
// --------------------------------------------------------------------------- //

function openConfirm(pending) {
  state.pending = pending;
  const body = el("div", "");
  body.append(el("p", "", "以下操作需要人工确认。确认前请核对点位与目标值。"));

  const list = el("div", "confirm-list");
  for (const item of pending) {
    const row = el("div", "confirm-row");
    const side = el("div", "confirm-side");
    side.append(
      el("div", "confirm-value", `设为 ${fmtValue(item.requested)}`),
      el("div", "confirm-why", item.reason || item.rule_id || "策略要求")
    );
    row.append(el("div", "confirm-target", `${item.device}.${item.point}`), side);
    list.append(row);
  }
  body.append(list);

  openModal("需要二次确认", body, "确认执行", confirmPending);
}

async function confirmPending() {
  if (state.confirmBusy) return;
  state.confirmBusy = true;
  const ok = $("modal-ok");
  const cancel = $("modal-cancel");
  ok.disabled = true;
  ok.textContent = "执行中…";
  cancel.disabled = true;

  try {
    for (const item of state.pending) {
      try {
        const result = await api("/api/confirm", {
          method: "POST",
          body: JSON.stringify({ token: item.token }),
        });
        const receipt = result.receipt;
        const label = STATUS_TEXT[receipt.status] ?? receipt.status;
        const detail = receipt.detail ? `（${receipt.detail}）` : "";
        addMessage(
          receipt.status === "applied" ? "assistant" : "error",
          `${receipt.device}.${receipt.point}：${label}${detail}`
        );
      } catch (error) {
        addMessage("error", `确认失败：${error.message}`);
      }
    }
    state.pending = [];
  } finally {
    state.confirmBusy = false;
    ok.disabled = false;
    ok.textContent = "确认执行";
    cancel.disabled = false;
    closeModal();
    refreshState();
    refreshAudit();
  }
}

// --------------------------------------------------------------------------- //
// 弹窗
// --------------------------------------------------------------------------- //

let lastFocus = null;

function openModal(title, body, okText, onOk, { cancel = true, primary = true } = {}) {
  lastFocus = document.activeElement;
  $("modal-title").textContent = title;
  const container = $("modal-body");
  container.innerHTML = "";
  container.append(body);
  $("modal-cancel").classList.toggle("hidden", !cancel);
  const ok = $("modal-ok");
  ok.className = primary ? "btn-primary" : "btn-ghost";
  ok.textContent = okText;
  ok.disabled = false;
  ok.onclick = onOk;
  $("modal").classList.remove("hidden");
  window.setTimeout(() => ok.focus(), 0);
}

function closeModal() {
  $("modal").classList.add("hidden");
  state.mockDevice = null;
  if (lastFocus && typeof lastFocus.focus === "function") lastFocus.focus();
  lastFocus = null;
}

// --------------------------------------------------------------------------- //
// 虚拟设备
// --------------------------------------------------------------------------- //

async function openMock(device) {
  state.mockDevice = device;
  const body = el("div", "");

  const status = el("p", "modal-note", "读取中…");
  body.append(status);

  const row = el("div", "form-row");
  const label = el("label", "", "点位");
  const select = el("select");
  const writable = device.points.filter((point) => point.writable);
  for (const point of writable) {
    const option = document.createElement("option");
    option.value = point.name;
    option.textContent = `${point.label}（${point.kind}）`;
    select.append(option);
  }
  row.append(label, select);

  const valueRow = el("div", "form-row");
  valueRow.append(el("label", "", "值"));
  const input = document.createElement("input");
  input.placeholder = "true / false 或数字";
  valueRow.append(input);

  const seed = el("button", "btn-ghost", "写入初值");
  seed.type = "button";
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

  const faults = el("div", "faults");

  const offline = el("button", "btn-ghost", "切换离线");
  offline.type = "button";
  offline.onclick = async () => {
    try {
      const current = await api(`/api/mock/${device.id}`);
      await api("/api/mock/fault", {
        method: "POST",
        body: JSON.stringify({ device: device.id, mode: "offline", enabled: !current.offline }),
      });
      toast(current.offline ? "设备已恢复" : "设备已标为离线");
      refreshMock(device, status);
      refreshState();
    } catch (error) {
      toast(error.message, true);
    }
  };

  const noReadback = el("button", "btn-ghost", "下一次回读不变");
  noReadback.type = "button";
  noReadback.onclick = async () => {
    try {
      await api("/api/mock/fault", {
        method: "POST",
        body: JSON.stringify({ device: device.id, mode: "fail_next_write", enabled: true }),
      });
      toast("下一次写入会成功但回读不变");
      refreshMock(device, status);
    } catch (error) {
      toast(error.message, true);
    }
  };

  const exception = el("button", "btn-ghost", "切换从站异常码");
  exception.type = "button";
  exception.onclick = async () => {
    try {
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
    } catch (error) {
      toast(error.message, true);
    }
  };

  faults.append(offline, noReadback, exception);
  body.append(row, valueRow, seed, faults);

  openModal(`模拟控制 · ${device.name}`, body, "关闭", closeModal, {
    cancel: false,
    primary: false,
  });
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
// 对话
// --------------------------------------------------------------------------- //

function updateComposer() {
  const input = $("chat-input");
  input.style.height = "auto";
  input.style.height = `${Math.min(input.scrollHeight, 160)}px`;

  const button = $("send-btn");
  const mode = state.sending ? "pause" : "send";
  if (button.dataset.mode !== mode) {
    button.dataset.mode = mode;
    button.innerHTML = state.sending ? ICON_PAUSE : ICON_SEND;
    button.classList.toggle("is-pause", state.sending);
    button.setAttribute("aria-label", state.sending ? "暂停" : "发送");
    button.title = state.sending ? "暂停等待回复" : "";
  }
  button.disabled = !state.sending && !input.value.trim();
}

function pauseChat() {
  if (state.abort) state.abort.abort();
}

async function sendChat(text) {
  const content = text.trim();
  if (!content || state.sending) return;

  addMessage("user", content);
  const input = $("chat-input");
  input.value = "";
  updateComposer();

  const controller = new AbortController();
  state.abort = controller;
  state.sending = true;
  updateComposer();
  setThinking(true);

  try {
    const result = await api("/api/chat", {
      method: "POST",
      signal: controller.signal,
      body: JSON.stringify({
        message: content,
        session_id: state.sessionId,
        provider: state.provider,
      }),
    });
    setThinking(false);
    state.sessionId = result.session_id;
    state.model = result.model;
    updateModelNote();
    if (result.reset) addNote("已切换到新会话。");
    addMessage("assistant", result.reply);
    if (result.pending && result.pending.length) openConfirm(result.pending);
    refreshState();
    refreshAudit();
  } catch (error) {
    setThinking(false);
    if (error.name === "AbortError") {
      addNote("已暂停等待回复；已发出的指令仍会按服务端流程完成。");
    } else {
      addMessage("error", error.message);
    }
  } finally {
    state.abort = null;
    state.sending = false;
    updateComposer();
    input.focus();
  }
}

// --------------------------------------------------------------------------- //
// 现场面板
// --------------------------------------------------------------------------- //

const isNarrow = () => window.matchMedia("(max-width: 1240px)").matches;

function updateSiteButton() {
  const mobile = isNarrow();
  const mobileOpen = document.body.classList.contains("site-mobile-open");
  const collapsed = document.body.classList.contains("site-collapsed");
  const expanded = mobile ? mobileOpen : !collapsed;
  $("site-btn").setAttribute("aria-expanded", String(expanded));
  $("site-btn").title = mobile ? "关闭现场面板" : collapsed ? "展开现场" : "收起现场";
  $("site-open").setAttribute("aria-expanded", String(mobile && mobileOpen));
}

function toggleSite() {
  if (isNarrow()) {
    document.body.classList.toggle("site-mobile-open");
  } else {
    document.body.classList.toggle("site-collapsed");
  }
  updateSiteButton();
}

function closeSite() {
  if (isNarrow()) document.body.classList.remove("site-mobile-open");
  else document.body.classList.add("site-collapsed");
  updateSiteButton();
}

// --------------------------------------------------------------------------- //
// 启动
// --------------------------------------------------------------------------- //

function wire() {
  $("chat-form").addEventListener("submit", (event) => {
    event.preventDefault();
    if (state.sending) {
      pauseChat();
      return;
    }
    sendChat($("chat-input").value);
  });

  $("chat-input").addEventListener("input", updateComposer);
  $("chat-input").addEventListener("keydown", (event) => {
    if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
      event.preventDefault();
      sendChat($("chat-input").value);
    }
  });

  $("new-chat").onclick = () => {
    state.sessionId = null;
    renderIntro();
    toast("新会话已就绪");
  };

  $("site-btn").onclick = toggleSite;
  $("site-open").onclick = () => {
    document.body.classList.add("site-mobile-open");
    updateSiteButton();
  };
  $("site-close").onclick = closeSite;
  $("site-backdrop").onclick = () => {
    document.body.classList.remove("site-mobile-open");
    updateSiteButton();
  };
  $("modal-cancel").onclick = () => {
    if (!state.confirmBusy) closeModal();
  };

  document.addEventListener("keydown", (event) => {
    if (event.key !== "Escape") return;
    if (!$("modal").classList.contains("hidden")) {
      if (!state.confirmBusy) closeModal();
      return;
    }
    if (document.body.classList.contains("site-mobile-open")) {
      document.body.classList.remove("site-mobile-open");
      updateSiteButton();
    }
  });

  window.addEventListener("resize", () => {
    document.body.classList.remove("site-mobile-open");
    updateSiteButton();
  });

  updateSiteButton();
  updateComposer();
}

(async function init() {
  wire();
  renderIntro();
  try {
    await loadModels();
    await loadScenes();
    await refreshState();
    await refreshAudit();
  } catch (error) {
    setConn("连接中断", false);
    setBanner(`初始化失败：${error.message}`);
  }
  setInterval(() => {
    if (!document.hidden) refreshState();
  }, 1000);
  setInterval(() => {
    if (!document.hidden) refreshAudit();
  }, 4000);
})();
