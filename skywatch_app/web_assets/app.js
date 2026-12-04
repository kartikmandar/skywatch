"use strict";

const $ = (id) => document.getElementById(id);
const apiPrefix = "/api/v1";
const hostedDashboard = location.protocol === "https:";
const state = {
  siteId: "",
  sites: [],
  view: "tonight",
  demo: null,
  runs: new Map(),
  reports: new Map(),
  weeks: new Map(),
  weekTargets: new Map(),
  messages: new Map(),
  jobs: new Set(),
  draft: {},
  editing: null,
  skylineDirty: false,
  rigPresets: [],
  rigPresetsDirty: false,
  historySelection: null,
  review: null,
  reviewDate: "",
  reviewRequest: 0,
};
const views = new Set(["tonight", "bedtime", "week", "review", "history", "sites"]);
const fragments = new URLSearchParams(location.hash.slice(1));
let session = sessionStorage.getItem("skywatch-session") || "";
if (fragments.has("session")) {
  session = fragments.get("session");
  sessionStorage.setItem("skywatch-session", session);
  history.replaceState(null, "", location.pathname + location.search + "#tonight");
}

function node(tag, className = "", value = null) {
  const item = document.createElement(tag);
  if (className) item.className = className;
  if (value !== null) item.textContent = String(value);
  return item;
}

function status(id, value = "", tone = "") {
  const item = $(id);
  item.hidden = !value;
  item.className = "notice" + (tone ? " notice-" + tone : "");
  item.textContent = value;
}

function activeSite() {
  return state.sites.find((site) => site.site_id === state.siteId);
}

async function api(path, options = {}) {
  const endpoint = path.startsWith(apiPrefix + "/") ? path : apiPrefix + path;
  const url = new URL(endpoint, location.origin);
  if (url.origin !== location.origin || !url.pathname.startsWith(apiPrefix + "/")) {
    throw new Error("The requested resource is outside the Sky Watch server.");
  }
  const headers = {};
  if (session) headers.Authorization = "Bearer " + session;
  if (options.body !== undefined) headers["Content-Type"] = "application/json";
  const response = await fetch(url, {
    method: options.method || "GET",
    headers,
    body: options.body === undefined ? undefined : JSON.stringify(options.body),
    cache: "no-store",
  });
  if (!response.ok) {
    const error = await response.json().catch(() => null);
    throw new Error(typeof error?.detail === "string" ? error.detail : "Sky Watch returned HTTP " + response.status + ".");
  }
  return options.blob ? response.blob() : response.json();
}

function sitePath(siteId) {
  return "/sites/" + encodeURIComponent(siteId);
}

function dateValue(value) {
  if (typeof value !== "string") return new Date(NaN);
  return new Date(value.replace(" ", "T").replace(/(\.\d{3})\d+(?=[+-]|Z|$)/, "$1"));
}

function localTime(value, zone, options = {}) {
  const date = dateValue(value);
  if (!Number.isFinite(date.getTime())) return "Unknown";
  const settings = { hour: "2-digit", minute: "2-digit", hourCycle: "h23", ...options };
  try {
    return new Intl.DateTimeFormat("en-GB", { ...settings, timeZone: zone }).format(date);
  } catch {
    return new Intl.DateTimeFormat("en-GB", { ...settings, timeZone: "UTC" }).format(date) + " UTC";
  }
}

function observingDate(value, short = false) {
  if (!value) return "Date unavailable";
  const date = new Date(value + "T12:00:00Z");
  if (!Number.isFinite(date.getTime())) return String(value);
  return new Intl.DateTimeFormat("en-GB", {
    weekday: short ? "short" : "long", day: "numeric", month: short ? "short" : "long",
    ...(short ? {} : { year: "numeric" }), timeZone: "UTC",
  }).format(date);
}

function localDay(value, zone) {
  return localTime(value, zone, { year: "numeric", month: "2-digit", day: "2-digit" }).split(",")[0];
}

function windowLabel(interval, zone, dates = false) {
  if (!Array.isArray(interval) || interval.length < 2) return "No eligible window";
  const [start, end] = interval;
  const nextDay = dates && localDay(start, zone) !== localDay(end, zone);
  return localTime(start, zone) + "–" + localTime(end, zone, nextDay ? { day: "numeric", month: "short" } : {});
}

function duration(interval) {
  if (!Array.isArray(interval) || interval.length < 2) return "";
  const minutes = Math.round((dateValue(interval[1]) - dateValue(interval[0])) / 60000);
  if (!Number.isFinite(minutes) || minutes < 0) return "";
  const hours = Math.floor(minutes / 60);
  const leftover = minutes % 60;
  return [hours ? hours + " h" : "", leftover || !hours ? leftover + " min" : ""].filter(Boolean).join(" ");
}

function titleCase(value) {
  if (!value) return "";
  const text = value.toLowerCase();
  return text[0].toUpperCase() + text.slice(1);
}

function empty(container, title, explanation, showSetup = false) {
  const panel = node("div", "panel empty");
  panel.append(node("h2", "", title), node("p", "", explanation));
  if (showSetup) {
    const link = node("a", "button primary", "Add observing site");
    link.href = "#sites";
    panel.append(link);
  }
  container.replaceChildren(panel);
}

function appendInline(parent, text) {
  const pattern = /\*\*([^*]+)\*\*|\[([^\]]+)\]\(([^\s)]+)\)|`([^`]+)`/g;
  let previous = 0;
  for (const match of text.matchAll(pattern)) {
    parent.append(document.createTextNode(text.slice(previous, match.index)));
    const [, bold, label, href, code] = match;
    if (bold) {
      parent.append(node("strong", "", bold));
    } else if (code) {
      parent.append(node("code", "", code));
    } else {
      const url = URL.canParse(href) ? new URL(href) : null;
      if (url && ["https:", "http:"].includes(url.protocol)) {
        const link = node("a", "", label);
        link.href = url.href;
        link.target = "_blank";
        link.rel = "noopener noreferrer";
        parent.append(link);
      } else {
        parent.append(document.createTextNode(label));
      }
    }
    previous = match.index + match[0].length;
  }
  parent.append(document.createTextNode(text.slice(previous)));
  return parent;
}

function markdownEvidence(markdown, hasHourly) {
  const container = node("div", "report-evidence");
  let list = null;
  let pipeRows = [];
  let hourly = false;
  const flushTable = () => {
    if (pipeRows.length > 1) {
      const [columns, ...rows] = pipeRows;
      container.append(table("Report table", columns, rows));
    }
    pipeRows = [];
  };
  for (const original of String(markdown || "").split(/\r?\n/)) {
    const line = original.trim();
    if (line.startsWith("<details>")) {
      hourly = true;
      list = null;
      continue;
    }
    if (line.startsWith("</details>")) {
      hourly = false;
      continue;
    }
    if (hourly && hasHourly) continue;
    if (line.startsWith("|") && line.endsWith("|")) {
      const cells = line.slice(1, -1).split("|").map((cell) => cell.trim());
      if (!cells.every((cell) => /^:?-{3,}:?$/.test(cell))) pipeRows.push(cells);
      list = null;
      continue;
    }
    flushTable();
    if (!line || line.startsWith("![") || line.startsWith("# ")) {
      list = null;
      continue;
    }
    if (line.startsWith("- ")) {
      if (!list) {
        list = node("ul");
        container.append(list);
      }
      list.append(appendInline(node("li"), line.slice(2)));
    } else {
      list = null;
      const heading = line.match(/^#{2,6}\s+(.+)/);
      container.append(appendInline(node(heading ? "h3" : "p"), heading ? heading[1] : line));
    }
  }
  flushTable();
  return container;
}

async function loadImage(path, image, failure) {
  try {
    const data = await api(path, { blob: true });
    if (!image.isConnected) return;
    if (!["image/png", "image/svg+xml", "image/jpeg"].includes(data.type)) throw new Error("The server did not return an image.");
    const url = URL.createObjectURL(data);
    image.addEventListener("load", () => URL.revokeObjectURL(url), { once: true });
    image.addEventListener("error", () => {
      URL.revokeObjectURL(url);
      image.hidden = true;
      failure("The image could not be displayed.");
    }, { once: true });
    image.src = url;
    image.hidden = false;
  } catch (error) {
    failure(error.message);
  }
}

function saveDownload(data, filename) {
  const url = URL.createObjectURL(data);
  const anchor = node("a");
  anchor.href = url;
  anchor.download = filename;
  document.body.append(anchor);
  anchor.click();
  anchor.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}

async function download(path, filename, notice, button) {
  button.disabled = true;
  try {
    saveDownload(await api(path, { blob: true }), filename);
  } catch (error) {
    status(notice, error.message, "error");
  } finally {
    button.disabled = false;
  }
}

function downloadButton(label, path, filename, notice) {
  const button = node("button", "button", label);
  button.type = "button";
  button.addEventListener("click", () => download(path, filename, notice, button));
  return button;
}

function table(title, columns, rows) {
  const wrapper = node("div", "table-wrap");
  wrapper.setAttribute("role", "region");
  wrapper.setAttribute("aria-label", title);
  wrapper.tabIndex = 0;
  const grid = node("table");
  grid.setAttribute("aria-label", title);
  const head = node("thead");
  const headlines = node("tr");
  for (const label of columns) {
    const heading = node("th", "", label);
    heading.scope = "col";
    headlines.append(heading);
  }
  head.append(headlines);
  const body = node("tbody");
  for (const row of rows) {
    const tr = node("tr");
    for (const value of row) {
      const cell = node("td");
      if (value instanceof Node) cell.append(value);
      else cell.textContent = value;
      tr.append(cell);
    }
    body.append(tr);
  }
  grid.append(head, body);
  wrapper.append(grid);
  return wrapper;
}

function percentMap(values) {
  const entries = Object.entries(values || {});
  if (!entries.length) return "Unavailable";
  return entries.map(([name, value]) => name + " " + (Number.isFinite(value) ? Math.round(value) + "%" : "unknown")).join(" · ");
}

function hourlyTable(assessment, zone) {
  const models = assessment.weather_models || {};
  const rows = assessment.hourly.map((hour) => {
    const timeLabel = node("div", "tight", windowLabel([hour.start, hour.end], zone));
    if (hour.partial) {
      timeLabel.append(node("div", "partial", "Partial exposure"));
      timeLabel.append(node("small", "", windowLabel([hour.exposed_start, hour.exposed_end], zone)));
    }
    const rain = Object.entries(models).map(([id, name]) =>
      name + " " + (Number.isFinite(hour.rain?.[id]) ? hour.rain[id].toFixed(1) + " mm" : "unknown")).join(" · ");
    return [
      timeLabel,
      rain || "Unknown",
      percentMap(hour.ensemble_rain_pct),
      ["total", "low", "mid", "high"].map((layer) =>
        Number.isFinite(hour.clouds?.[layer]) ? hour.clouds[layer] + "%" : "unknown").join(" / "),
      Number.isFinite(hour.clear_models) && Object.keys(models).length ? hour.clear_models + "/" + Object.keys(models).length : "Unknown",
      Number.isFinite(hour.gust) ? hour.gust + " km/h" : "Unknown",
      (hour.reasons || []).join(" · ") || "No hourly flags",
    ];
  });
  return table("Hourly forecast", ["Full forecast hour", "Rain by model", "Ensemble rain chance",
    "Cloud: total / low / mid / high", "Models within cloud limits", "Gust", "Flags"], rows);
}

const rainStatuses = {
  unavailable: "Rain verification unavailable",
  clear: "No rain detected in covered area",
  wet_detection: "Rain or radar echoes detected",
  incomplete_coverage: "Radar coverage incomplete",
  stale: "Radar data stale",
};

function lazyDetails(label, className, path, render, { reload = false } = {}) {
  const details = node("details", className);
  const body = node("div", "optional-details");
  const message = node("p", "subtle");
  message.setAttribute("role", "status");
  details.append(node("summary", "", label), message, body);
  let loading = false;
  let loaded = false;
  details.addEventListener("toggle", async () => {
    if (!details.open || loading || loaded) return;
    loading = true;
    message.textContent = "Loading…";
    if (reload) body.replaceChildren();
    try {
      body.replaceChildren(render(await api(path)));
      message.textContent = "";
      loaded = !reload;
    } catch (error) {
      message.textContent = error.message;
    } finally {
      loading = false;
    }
  });
  return details;
}

function renderAdvisory(data, zone) {
  const content = node("div", "advisory-result");
  const local = (timestamp) => localTime(timestamp, zone, { day: "numeric", month: "short" });
  const received = data.origin === "saved" ? ["Saved with forecast", data.forecast_generated_utc]
    : data.origin === "current" ? ["Requested", data.requested_utc] : null;
  if (received) content.append(node("p", "subtle", received[0] + " · " + local(received[1])));
  if (data.detail) content.append(node("p", "subtle", data.detail));
  if (data.status !== "available" && data.status !== "partial") return content;
  if (data.kind === "directional_cloud") {
    const directional = data.directional;
    const layers = ["low", "mid", "high"];
    const modelRange = (entry) => {
      const values = Object.values(entry?.models || {}).filter(Number.isFinite);
      if (!values.length) return entry?.status === "layer_below_observer" ? "Below site" : "—";
      const low = Math.round(Math.min(...values));
      const high = Math.round(Math.max(...values));
      return (low === high ? low : low + "–" + high) + "%" + (entry.status === "overhead" ? " overhead" : "");
    };
    content.append(node("p", "target-note", "Open-Meteo cloud ranges along this target’s line of sight."));
    const labels = layers.map((name) => name[0].toUpperCase() + name.slice(1));
    content.append(table("Cloud along target direction", ["Time", ...labels], directional.rows.map((row) => [
      local(row.valid_utc), ...layers.map((layer) => modelRange(row.layers?.[layer])),
    ])));
  } else {
    const quality = [
      ["7timer", [["seeing_arcsec", "Seeing (″)"], ["extinction_mag_per_airmass", "Extinction (mag/airmass)"]]],
      ["cams", [["aod_550nm", "Aerosol optical depth"]]],
    ];
    for (const [key, fields] of quality) {
      const series = data.series?.[key];
      if (!series?.rows?.length) continue;
      content.append(node("h3", "", series.source));
      const timestamps = [series.init_utc && "Model run " + local(series.init_utc),
        series.retrieved_utc && "Retrieved " + local(series.retrieved_utc)].filter(Boolean);
      if (timestamps.length) content.append(node("p", "target-note", timestamps.join(" · ")));
      const values = (value) => Array.isArray(value) ? value.join("–") : Number.isFinite(value) ? String(value) : "—";
      const rows = series.rows.map((row) => [local(row.valid_utc), ...fields.map(([name]) => values(row[name]))]);
      content.append(table(series.source, ["Time", ...fields.map(([, label]) => label)], rows));
    }
  }
  return content;
}

function advisoryControl(label, path, zone, render = renderAdvisory) {
  const panel = node("div", "advisory-control");
  const button = node("button", "button ghost", label);
  button.type = "button";
  const note = node("p", "target-note");
  note.setAttribute("role", "status");
  const result = node("div");
  panel.append(button, note, result);
  button.addEventListener("click", async () => {
    button.disabled = true;
    note.textContent = "Checking…";
    try {
      result.replaceChildren(render(await api(path, { method: "POST" }), zone));
      note.textContent = "";
    } catch (error) {
      note.textContent = error.message;
    } finally {
      button.disabled = false;
    }
  });
  return panel;
}

function renderCloudModels(data, zone) {
  const content = node("div", "advisory-result");
  if (data.detail) content.append(node("p", "subtle", data.detail));
  if (!data.rows?.length) return content;
  const models = (data.models || []).filter((model) => model.status !== "not_requested");
  const series = [data.baseline?.label || "Saved forecast", ...models.map((model) => model.label)];
  const time = (value) => localTime(value, zone, { day: "numeric", month: "short" });
  const percent = (value) => Number.isFinite(value) ? Math.round(value) + "%" : "—";
  const values = (row) => [row.baseline, ...models.map((model) => row.models?.[model.id])];
  const rows = data.rows.map((row) => [time(row.valid_utc), ...values(row).map((cloud) => percent(cloud?.total))]);
  content.append(table("Total cloud cover", ["Forecast hour", ...series], rows));
  const details = node("details", "table-disclosure");
  const layers = data.rows.map((row) => [time(row.valid_utc), ...values(row).map((cloud) =>
    ["low", "mid", "high"].map((layer) => percent(cloud?.[layer])).join(" / "))]);
  details.append(node("summary", "", "Cloud layers and sources"),
    table("Low / middle / high clouds", ["Forecast hour", ...series], layers));
  if (data.forecast_generated_utc) details.append(node("p", "target-note", "Saved forecast · " + time(data.forecast_generated_utc)));
  for (const model of models) {
    const coverage = model.status === "unavailable" ? "Unavailable"
      : model.covered_hours + "/" + model.expected_hours + " hours";
    const fetched = model.requested_utc && (model.cached ? "Cached " : "Retrieved ") + time(model.requested_utc);
    const line = node("p", "target-note");
    const source = [model.centre, model.delivery, coverage, fetched].filter(Boolean).join(" · ");
    const label = node("a", "", model.label);
    label.href = model.docs_url;
    label.target = "_blank";
    label.rel = "noopener noreferrer";
    line.append(label, " · " + source);
    details.append(line);
    if (model.method) details.append(node("p", "target-note", model.method));
  }
  content.append(details);
  return content;
}

function pushKeyBytes(key) {
  const encoded = key.replace(/-/g, "+").replace(/_/g, "/");
  return Uint8Array.from(atob(encoded + "=".repeat((4 - encoded.length % 4) % 4)), (value) => value.charCodeAt(0));
}

function renderWeatherAlerts(report, zone, siteId) {
  const path = sitePath(siteId) + "/weather-alerts";
  const panel = node("details", "report-disclosure");
  const body = node("div", "disclosure-body");
  const line = node("p", "subtle");
  const note = node("p", "field-help");
  note.setAttribute("role", "status");
  const prepare = node("button", "button", "Set up alerts on this device");
  const enable = node("button", "button primary", "Allow and start alerts");
  const stop = node("button", "button ghost", "Stop alerts");
  for (const button of [prepare, enable, stop]) {
    button.type = "button";
    button.hidden = true;
  }
  const actions = node("div", "toolbar");
  actions.append(prepare, enable, stop);
  body.append(line, actions, note);
  panel.append(node("summary", "", "Live weather alerts"), body);
  let registration, key, existing, current;
  let busy = false;
  const end = dateValue(report.exposure?.[1]).getTime();
  const signals = {
    rain_detected: "Onsite rain detected.",
    rain_nearby: "Nearby rain detected by radar.",
    controller_hold: "Onsite controller reported unsafe conditions.",
    weather_evidence_lost: "The onsite weather signal was lost.",
  };
  function paint() {
    if (!current) return;
    const active = ["waiting", "armed"].includes(current.status) && current.push_subscribed;
    const eligible = current.available && Date.now() < end;
    const fallback = current.available ? "Alerts cover the exposure in this saved forecast."
      : "Phone alerts are unavailable on this server.";
    line.textContent = active
      ? "Alerts on through " + localTime(current.exposure_end_utc, zone, { day: "numeric", month: "short", timeZoneName: "short" })
      : Date.now() >= end ? "This exposure has ended." : fallback;
    const alert = current.last_alert;
    if (alert?.message) {
      line.append(" Last alert " + localTime(alert.created_utc, zone, { day: "numeric", month: "short" })
        + " · " + alert.message);
    }
    else if (signals[current.signal]) line.append(" " + signals[current.signal]);
    prepare.hidden = !eligible || Boolean(registration);
    enable.hidden = !eligible || !registration;
    stop.hidden = !active;
    for (const button of [prepare, enable, stop]) button.disabled = busy;
  }
  async function refresh() {
    try {
      current = await api(path);
      paint();
    } catch (error) {
      note.textContent = error.message;
    }
  }
  panel.addEventListener("toggle", () => { if (panel.open) refresh(); });
  prepare.addEventListener("click", async () => {
    if (busy) return;
    busy = true;
    paint();
    note.textContent = "Preparing this device…";
    try {
      if (!window.isSecureContext || !navigator.serviceWorker || !window.PushManager) {
        throw new Error("On iPhone, add Sky Watch to your Home Screen and open it there to enable notifications.");
      }
      const { public_key: encodedKey } = await api("/push-key", { method: "POST" });
      key = pushKeyBytes(encodedKey);
      await navigator.serviceWorker.register("/skywatch-worker.js");
      const ready = await navigator.serviceWorker.ready;
      existing = await ready.pushManager.getSubscription();
      if (existing?.options.applicationServerKey) {
        const old = new Uint8Array(existing.options.applicationServerKey);
        if (old.length !== key.length || old.some((byte, index) => byte !== key[index])) {
          await existing.unsubscribe();
          existing = null;
        }
      }
      registration = ready;
      note.textContent = "Starting alerts uses this device for the selected exposure.";
    } catch (error) {
      note.textContent = error.message;
    } finally {
      busy = false;
      paint();
      if (registration && !enable.hidden) enable.focus();
    }
  });
  enable.addEventListener("click", async () => {
    if (busy || !registration) return;
    busy = true;
    paint();
    try {
      // Safari requires subscribe to be called directly from the user gesture.
      existing ||= await registration.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: key });
      current = await api(path, { method: "POST", body: { run_id: report.id, subscription: existing.toJSON() } });
      registration = null;
      note.textContent = "Alerts started on this device.";
    } catch (error) {
      note.textContent = error.message;
    } finally {
      busy = false;
      paint();
    }
  });
  stop.addEventListener("click", async () => {
    if (busy) return;
    busy = true;
    paint();
    try {
      current = await api(path + "/stop", { method: "POST" });
      registration = null;
      note.textContent = "Alerts stopped.";
    } catch (error) {
      note.textContent = error.message;
    } finally {
      busy = false;
      paint();
    }
  });
  return panel;
}

const trackSeries = [
  ["altitude_deg", "Target altitude", "#e8c48a", []],
  ["min_altitude_deg", "Horizon limit", "#b6b9ad", [8, 4]],
  ["max_altitude_deg", "Ceiling", "#b6b9ad", [2, 4]],
  ["moon_altitude_deg", "Moon altitude", "#b8d5b8", [11, 5, 3, 5]],
];

function targetTrack(detail, zone) {
  const points = detail.track;
  const canvas = node("canvas", "target-track");
  canvas.width = 720;
  canvas.height = 195;
  canvas.setAttribute("role", "img");
  canvas.setAttribute("aria-label", "Target altitude, site limits, and Moon altitude over the selected window");
  const context = canvas.getContext("2d");
  const start = dateValue(points[0].time).getTime();
  const span = dateValue(points.at(-1).time).getTime() - start;
  if (!context || span <= 0) return null;
  const left = 44;
  const right = canvas.width - 12;
  const bottom = canvas.height - 15;
  const y = (altitude) => bottom - (bottom - 14) * Math.max(0, Math.min(90, altitude)) / 90;
  context.font = "15px system-ui";
  context.fillStyle = "#b6b9ad";
  for (const altitude of [0, 30, 60, 90]) {
    context.strokeStyle = "#383b36";
    context.beginPath();
    context.moveTo(left, y(altitude));
    context.lineTo(right, y(altitude));
    context.stroke();
    context.fillText(altitude + "°", 6, y(altitude) + 5);
  }
  const legend = node("div", "target-track-legend");
  for (const [key, label, colour, dash] of trackSeries) {
    if (key === "moon_altitude_deg" && !points.some((point) => Number.isFinite(point[key]) && point[key] >= 0)) continue;
    if (!points.some((point) => Number.isFinite(point[key]))) continue;
    context.strokeStyle = colour;
    context.lineWidth = 2.5;
    context.setLineDash(dash);
    context.beginPath();
    let drawing = false;
    for (const point of points) {
      const altitude = point[key];
      if (!Number.isFinite(altitude) || (key === "moon_altitude_deg" && altitude < 0)) {
        drawing = false;
        continue;
      }
      const x = left + (right - left) * (dateValue(point.time).getTime() - start) / span;
      if (drawing) context.lineTo(x, y(altitude));
      else context.moveTo(x, y(altitude));
      drawing = true;
    }
    context.stroke();
    legend.append(node("span", "track-series " + key, label));
  }
  const times = node("div", "track-ends");
  times.append(node("span", "", localTime(detail.window.start, zone)), node("span", "", localTime(detail.window.end, zone)));
  const figure = node("div", "target-figure");
  figure.append(canvas, times, legend);
  return figure;
}

function renderTargetDetail(detail, zone) {
  const content = node("div", "target-geometry");
  const points = detail.track || [];
  const angle = (value) => Number.isFinite(value) ? Math.round(value) + "°" : "—";
  if (detail.peak) {
    content.append(node("p", "", "Peak " + angle(detail.peak.altitude_deg) + " at " + localTime(detail.peak.time, zone)));
  }
  if (points.length > 1) {
    const figure = targetTrack(detail, zone);
    if (figure) content.append(figure);
    const values = node("details", "table-disclosure");
    const rows = points.map((point) => [localTime(point.time, zone), angle(point.altitude_deg), angle(point.azimuth_deg),
      angle(point.min_altitude_deg), angle(point.max_altitude_deg), angle(point.moon_altitude_deg), angle(point.moon_separation_deg)]);
    values.append(node("summary", "", "Track values"), table("Target track", ["Time", "Altitude", "Azimuth", "Horizon limit",
      "Ceiling", "Moon altitude", "Moon separation"], rows));
    content.append(values);
  } else {
    content.append(node("p", "subtle", "This report has no saved track geometry."));
  }
  const frame = detail.framing?.single_frame;
  if (frame) {
    const size = frame.width_deg.toFixed(2) + "° × " + frame.height_deg.toFixed(2) + "°";
    const scale = Number.isFinite(frame.pixel_scale_arcsec) ? " · " + frame.pixel_scale_arcsec.toFixed(2) + "″/pixel" : "";
    const position = detail.framing.position_angle_deg ? " · " + angle(detail.framing.position_angle_deg) + " PA" : "";
    content.append(node("p", "", "Field of view " + size + scale + position));
    const preview = detail.framing.preview;
    if (preview?.url?.startsWith("https://alasky.cds.unistra.fr/")) {
      const link = node("a", "", "Open DSS framing preview");
      link.href = preview.url;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      const description = node("p", "target-note", preview.credit);
      content.append(link, description);
    }
  }
  return content;
}

function targetList(rows, zone, report = null) {
  const list = node("ul", "target-list");
  for (const [index, row] of rows.entries()) {
    const item = node("li");
    const line = node("div", "target-line");
    const label = row.label && row.label !== row.target ? row.label : row.target || "Target";
    line.append(node("strong", "", label), node("span", "target-window", windowLabel([row.start, row.end], zone)));
    item.append(line);
    if (report) {
      const conditions = [];
      if (Number.isFinite(row.min_altitude) && Number.isFinite(row.max_altitude)) {
        conditions.push(Math.round(row.min_altitude) + "°–" + Math.round(row.max_altitude) + "° altitude");
      }
      conditions.push(row.moon_up ? "Moon up" : "Moon down");
      if (Number.isFinite(row.min_moon_separation)) {
        conditions.push(Math.round(row.min_moon_separation) + "° from Moon");
      }
      item.append(node("p", "target-note", conditions.join(" · ")));
      if (report.report_url?.endsWith("/report")) {
        const path = report.report_url.replace(/\/report$/, "/targets/" + index);
        item.append(lazyDetails("Track and framing", "target-detail", path, (detail) => {
          const targetZone = detail.timezone || zone;
          const geometry = renderTargetDetail(detail, targetZone);
          if (report.report_url.includes("/runs/")) geometry.append(advisoryControl("Check directional cloud", path + "/directional-cloud", targetZone));
          return geometry;
        }));
      }
    }
    list.append(item);
  }
  return list;
}

function renderTargetSearch(result, zone) {
  const content = node("div", "target-search-result");
  content.append(node("h3", "", result.target.label));
  const windows = result.windows || [];
  if (!windows.length) {
    const labels = {
      archive_unavailable: "This saved forecast has insufficient data for a target search.",
      no_weather_windows: "This forecast has no eligible weather windows.",
      no_eligible_windows: "This target has no usable interval in the saved forecast.",
    };
    content.append(node("p", "subtle", labels[result.status] || "No eligible target window."));
    return content;
  }
  for (const [index, detail] of windows.entries()) {
    const row = node("details", "target-detail");
    row.open = index === 0;
    row.append(node("summary", "", windowLabel([detail.window.start, detail.window.end], zone, true)),
      renderTargetDetail({ ...detail, framing: result.framing }, zone));
    content.append(row);
  }
  return content;
}

function targetSearch(report, zone) {
  const path = report.report_url.replace(/\/report$/, "/target-search");
  const details = node("details", "target-disclosure");
  const form = node("form", "target-search");
  const label = node("label", "", "Target name, catalogue ID, or J2000 coordinates");
  const controls = node("span", "inline-field");
  const input = node("input");
  input.placeholder = "M 42";
  input.required = true;
  input.maxLength = 220;
  label.append(controls);
  controls.append(input);
  const button = node("button", "button", "Check window");
  button.type = "submit";
  const help = node("p", "field-help", "Custom format · Name, RA, Dec, optional broadband or emission");
  const notice = node("p", "target-note");
  notice.setAttribute("role", "status");
  const result = node("div");
  form.append(label, button, help, notice, result);
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const choice = input.value.trim();
    if (!choice) return;
    button.disabled = true;
    notice.textContent = "Checking the saved forecast…";
    result.replaceChildren();
    try {
      const query = new URLSearchParams({ [choice.includes(",") ? "coordinates" : "name"]: choice });
      const data = await api(path + "?" + query);
      result.append(renderTargetSearch(data, data.timezone || zone));
      notice.textContent = "";
    } catch (error) {
      notice.textContent = error.message;
    } finally {
      button.disabled = false;
    }
  });
  details.append(node("summary", "", "Check another target"), form);
  return details;
}

function nightTimeline(assessment, zone) {
  const window = assessment.best_weather_window;
  const darkness = assessment.darkness;
  const hours = assessment.hourly || [];
  const first = hours[0];
  const last = hours.at(-1);
  const start = dateValue(first?.exposed_start || first?.start || darkness?.[0] || window?.[0]).getTime();
  const end = dateValue(last?.exposed_end || last?.end || darkness?.[1] || window?.[1]).getTime();
  const span = end - start;
  if (!Number.isFinite(span) || span <= 0) return null;

  const track = node("div", "night-track");
  track.setAttribute("aria-hidden", "true");
  for (const [interval, name] of [[darkness, "darkness"], [window, "imaging"]]) {
    const left = Math.max(start, dateValue(interval?.[0]).getTime());
    const right = Math.min(end, dateValue(interval?.[1]).getTime());
    if (!(left < right)) continue;
    const band = node("span", "track-band track-" + name);
    band.style.left = (100 * (left - start) / span) + "%";
    band.style.width = (100 * (right - left) / span) + "%";
    track.append(band);
  }
  const ends = node("div", "track-ends");
  ends.append(node("span", "", localTime(new Date(start).toISOString(), zone)),
    node("span", "", localTime(new Date(end).toISOString(), zone)));
  const captions = node("div", "track-captions");
  const darknessLabel = darkness ? "Dark " + windowLabel(darkness, zone)
    : darkness === null ? "No astronomical darkness" : "Darkness unavailable";
  captions.append(node("span", "track-key", darknessLabel));
  if (window) captions.append(node("span", "track-key track-key-imaging", "Imaging"));
  const timeline = node("div", "night-timeline");
  timeline.append(track, ends, captions);
  return timeline;
}

function weatherDetails(report, assessment, zone, notice) {
  const hourly = Array.isArray(assessment.hourly) && assessment.hourly.length > 0;
  const details = node("details", "report-disclosure");
  details.append(node("summary", "", "Hourly weather"));
  const body = node("div", "disclosure-body");
  if (assessment.ensemble_rain_pct) {
    body.append(node("p", "subtle", "Rain over the exposure · " + percentMap(assessment.ensemble_rain_pct)));
  }
  const readings = hourly ? node("details", "table-disclosure") : null;
  if (report.chart_url) {
    const image = node("img", "chart");
    image.alt = "Hourly rain, precipitation, clouds, humidity, and temperature above the dew point";
    image.hidden = true;
    const chartError = node("p", "field-help");
    body.append(image, chartError);
    let chartRequested = false;
    details.addEventListener("toggle", () => {
      if (!details.open || chartRequested) return;
      chartRequested = true;
      chartError.textContent = "";
      loadImage(report.chart_url, image, (error) => {
        chartRequested = false;
        chartError.textContent = error;
        if (readings) readings.open = true;
      });
    });
  }
  if (readings) {
    readings.open = !report.chart_url;
    readings.append(node("summary", "", "Hourly values"), hourlyTable(assessment, zone));
    body.append(readings);
  } else {
    body.append(node("p", "subtle", "See the full report for available hourly data."));
  }
  if (report.report_url?.includes("/runs/")) {
    const path = report.report_url.replace(/\/report$/, "");
    body.append(advisoryControl("Compare cloud forecasts", path + "/cloud-models", zone, renderCloudModels),
      advisoryControl("Check seeing and transparency", path + "/sky-quality", zone));
  }
  details.append(body);

  const sources = node("details", "report-disclosure");
  const sourceBody = node("div", "disclosure-body");
  const exports = node("div", "toolbar report-downloads");
  if (report.report_url) exports.append(downloadButton("Download report", report.report_url, report.id + ".md", notice));
  if (report.chart_url) exports.append(downloadButton("Download chart", report.chart_url, report.id + ".png", notice));
  if (exports.childElementCount) sourceBody.append(exports);
  sourceBody.append(markdownEvidence(report.markdown, hourly));
  sources.append(node("summary", "", "Sources and full report"), sourceBody);
  return [details, sources];
}

const liveRadar = new WeakMap();
let radarExpiryTimer;

function checkBedtimeEvidence() {
  window.clearTimeout(radarExpiryTimer);
  if (state.view !== "bedtime") return;
  const equipment = $("night-result").querySelector(".equipment-summary");
  const view = liveRadar.get(equipment);
  if (!view) return;
  const { evidence, zone, headline, rain, reason, decision, savedReason, savedRain } = view;
  const now = Date.now();
  const end = dateValue(evidence?.exposure_end_utc).getTime();
  const starts = dateValue(evidence?.exposure_start_utc).getTime();
  const expires = dateValue(evidence?.valid_until_utc).getTime();
  const knownExpiry = evidence?.status === "known" && Number.isFinite(end) && Number.isFinite(expires) && expires <= end;
  const stateName = now >= end ? "ended" : !knownExpiry ? "unknown"
    : now > expires ? "expired" : "current";
  if (view.stateName !== stateName) {
    view.stateName = stateName;
    equipment.classList.toggle("ok", stateName === "current");
    equipment.classList.toggle("warn", stateName !== "current");
    headline.textContent = stateName === "current" ? titleCase(decision) : "Recheck before leaving it out";
    reason.textContent = stateName === "current" ? savedReason : "Run a fresh bedtime check.";
    if (stateName === "current") {
      const time = localTime(evidence.valid_until_utc, zone, { timeZoneName: "short" });
      rain.textContent = expires < starts ? "Radar check expires before setup at " + time : "Radar checked through " + time;
    } else {
      rain.textContent = { ended: "Saved exposure has ended", expired: "Radar check expired", unknown: "Radar expiry unavailable" }[stateName] || savedRain;
    }
  }
  if (stateName === "current") radarExpiryTimer = window.setTimeout(checkBedtimeEvidence, Math.max(0, Math.min(end, expires + 1) - now));
}

function captureMinutes(seconds) {
  return Number.isFinite(seconds) ? new Intl.NumberFormat("en-GB", { maximumFractionDigits: 1 }).format(seconds / 60) + " min" : "—";
}

function renderCapturePlan(plan) {
  const content = node("div", "capture-plan");
  content.append(node("p", "target-note", "Attended imaging only. Check current conditions before setup."));
  if (!plan.blocks?.length) {
    content.append(node("p", "subtle", "No remaining capture goal fits this forecast."));
    return content;
  }
  const zone = plan.timezone || "UTC";
  const rows = plan.blocks.map((block) => [block.target, block.filter, windowLabel([block.start_utc, block.end_utc], zone, true),
    block.subs + " × " + block.sub_seconds + " s", captureMinutes(block.integration_seconds)]);
  content.append(table("Capture plan", ["Target", "Filter", "Window", "Exposures", "Integration"], rows));
  const button = node("button", "button", "Download plan CSV");
  button.type = "button";
  button.addEventListener("click", () => saveDownload(new Blob([plan.csv], { type: "text/csv" }), "sky-watch-" + plan.night + ".csv"));
  content.append(button);
  return content;
}

function renderReport(container, report, notice, archived = false) {
  const assessment = report.assessment || {};
  const zone = report.timezone || "UTC";
  const window = assessment.best_weather_window;
  const isBedtime = report.mode === "bedtime";
  const decision = assessment.outdoor_call || "Assessment unavailable";
  const overview = node("section", "night-overview" + (isBedtime ? " bedtime-overview" : ""));
  overview.setAttribute("aria-label", "Forecast summary");

  const imaging = node("div", "imaging-summary");
  imaging.append(node("p", "section-label", "Imaging window"),
    node("h2", "window-time", window ? windowLabel(window, zone) : window === null ? "No usable window" : "Window unavailable"));
  const length = duration(window);
  if (length) {
    const format = { hour: undefined, minute: undefined, weekday: "short", day: "numeric", month: "short" };
    const startDay = localTime(window[0], zone, format);
    const endDay = localTime(window[1], zone, format);
    const days = startDay === endDay ? startDay : startDay + "–" + endDay;
    const attended = decision.startsWith("BRING") || decision.startsWith("ATTENDED");
    imaging.append(node("p", "subtle", length + " · " + days + (attended ? " · Attended" : "")));
  }
  const comparison = assessment.bedtime_comparison;
  if (isBedtime && comparison) {
    const before = comparison.earlier_window;
    const after = comparison.latest_window;
    const changed = Boolean(before) !== Boolean(after) || (before && after && before.some((stamp, index) =>
      dateValue(stamp).getTime() !== dateValue(after[index]).getTime()));
    if (changed) {
      const note = before && after ? "Afternoon forecast · " + windowLabel(before, zone, true)
        : after ? "Window opened since the afternoon forecast." : "The afternoon window no longer qualifies.";
      imaging.append(node("p", "target-note", note));
    }
  }

  const tone = decision.startsWith("KEEP") ? "bad" : decision.startsWith("LOWER") ? "ok" : "warn";
  const equipment = node("div", "equipment-summary " + tone);
  const headline = node("h2", "equipment-decision", titleCase(decision));
  equipment.append(node("p", "section-label", "Leave the scope out?"), headline);
  const rainLimitExceeded = assessment.exposure_flags?.some((flag) => flag.startsWith("whole-window ensemble rain chance exceeds"));
  const reason = assessment.explanation?.replace(
    "The full exposure window failed the weather checks. Consider only the attended window below.",
    rainLimitExceeded ? "Rain chance exceeds the overnight limit." : "Weather limits failed before retrieval.",
  );
  const reasonLine = node("p", "equipment-reason", reason);
  if (reason && !decision.startsWith("ATTENDED")) equipment.append(reasonLine);
  const rain = node("p", "rain-status", rainStatuses[assessment.rain_verification] || "Rain verification unknown");
  equipment.append(rain);
  if (!archived && isBedtime && decision.startsWith("LOWER")) {
    if (!reasonLine.parentNode) equipment.insertBefore(reasonLine, rain);
    equipment.setAttribute("aria-live", "polite");
    liveRadar.set(equipment, { evidence: assessment.equipment_evidence, zone, headline, rain,
      reason: reasonLine, decision, savedReason: reason, savedRain: rain.textContent });
  }

  overview.append(...(isBedtime ? [equipment, imaging] : [imaging, equipment]));
  const timeline = nightTimeline(assessment, zone);
  if (timeline) overview.append(timeline);

  const targets = node("section", "report-targets");
  targets.append(node("h2", "", "Targets"));
  const rows = Array.isArray(assessment.target_windows) ? assessment.target_windows : null;
  if (rows?.length) {
    const preferred = new Set();
    const top = rows.filter((row) => {
      if (preferred.has(row.target)) return false;
      preferred.add(row.target);
      return true;
    });
    const featured = top.slice(0, 3);
    targets.append(targetList(featured, zone));
    const details = node("details", "target-disclosure");
    const label = rows.length > featured.length ? "All target windows" : "Target details";
    details.append(node("summary", "", label), targetList(rows, zone, report));
    targets.append(details);
  } else {
    targets.append(node("p", "subtle", rows ? "No target meets the settings." : "Target notes are in the full report."));
  }
  if (report.report_url?.endsWith("/report")) targets.append(targetSearch(report, zone));

  const evidence = node("section", "report-details");
  evidence.setAttribute("aria-label", "Detailed forecast");
  evidence.append(...weatherDetails(report, assessment, zone, notice));
  if (report.report_url?.includes("/runs/")) {
    const path = report.report_url.replace(/\/report$/, "/capture-plan");
    evidence.append(lazyDetails("Draft capture plan", "report-disclosure", path, renderCapturePlan));
    if (!archived && hostedDashboard && state.siteId && Array.isArray(report.exposure)) {
      evidence.prepend(renderWeatherAlerts(report, zone, state.siteId));
    }
  }
  const sections = [];
  if (archived) {
    const issued = localTime(report.generated_utc, zone, { timeZoneName: "short" });
    sections.push(node("p", "archive-meta", observingDate(report.night) + " · " + (isBedtime ? "Bedtime" : "Afternoon") + " · Issued " + issued));
  }
  container.replaceChildren(...sections, overview, targets, evidence);
  if (!archived) checkBedtimeEvidence();
}

function modeKey(siteId, mode) {
  return siteId + "/" + mode;
}

function viewMode() {
  return state.view === "bedtime" ? "bedtime" : "report";
}

function resetBedtimeChecks() {
  $("manual-checks").value = "pending";
  $("can-retrieve").checked = false;
}

function modeNotice(mode) {
  return mode === "week" ? "week-status" : "night-status";
}

function paintMessage(mode) {
  const message = state.messages.get(modeKey(state.siteId, mode)) || [];
  status(modeNotice(mode), ...message);
}

function paintNight() {
  const mode = viewMode();
  const site = activeSite();
  const report = site ? state.reports.get(modeKey(site.site_id, mode)) : state.demo;
  $("night-title").textContent = mode === "bedtime" ? "Bedtime" : "Tonight";
  $("night-subtitle").textContent = report && site ? observingDate(report.night, true) + " · Issued "
    + localTime(report.generated_utc, report.timezone, { timeZoneName: "short" })
    : site ? site.timezone : "Offline demo · Synthetic forecast";
  $("night-refresh").hidden = !site;
  const refreshing = state.jobs.has(modeKey(state.siteId, mode));
  $("night-refresh").disabled = refreshing;
  $("night-refresh").textContent = refreshing ? "Refreshing…" : mode === "bedtime" ? "Run bedtime check" : "Refresh forecast";
  $("night-setup").hidden = Boolean(site);
  $("bedtime-controls").hidden = !site || mode !== "bedtime";
  paintMessage(mode);
  const output = $("night-result");
  if (!report) {
    if (site) {
      empty(output, mode === "bedtime" ? "No bedtime report selected" : "No forecast selected",
        "Run a forecast to see imaging windows and weather evidence for " + site.location + ".");
    } else {
      empty(output, "Offline demo", "The sample uses synthetic weather and does not contact a weather provider.");
    }
  } else if (mode === "bedtime" && !site) {
    empty(output, "Bedtime refresh", "Select an observing site to run a bedtime refresh. The offline demo is available under Tonight.");
  } else if (output.dataset.report !== modeKey(site?.site_id || "demo", report.id)) {
    renderReport(output, report, "night-status");
    output.dataset.report = modeKey(site?.site_id || "demo", report.id);
    return;
  } else {
    return;
  }
  delete output.dataset.report;
}

function paintWeek() {
  const site = activeSite();
  const week = site && state.weeks.get(site.site_id);
  const targetDetails = $("week-target-details");
  targetDetails.hidden = !site;
  if (targetDetails.dataset.site !== (site?.site_id || "")) {
    targetDetails.dataset.site = site?.site_id || "";
    $("week-target").value = state.weekTargets.get(site?.site_id) || "";
    targetDetails.open = Boolean($("week-target").value);
  }
  $("week-context").textContent = site ? "Times in " + site.timezone : "";
  $("week-refresh").hidden = !site;
  $("week-refresh").disabled = state.jobs.has(modeKey(state.siteId, "week"));
  $("week-refresh").textContent = $("week-refresh").disabled ? "Refreshing…" : "Run week forecast";
  $("week-download").hidden = !week?.calendar_url;
  $("week-calendar-details").hidden = !week?.calendar_url;
  paintMessage("week");
  const output = $("week-result");
  if (!week) {
    empty(output, site ? "No week forecast yet" : "Select an observing site",
      site ? "Run a week forecast to compare candidate imaging windows." : "The offline demo shows a single synthetic night. A saved site can request a seven-night forecast.", !site);
    return;
  }
  const panel = node("section", "week-forecast");
  if (week.selected_target) panel.append(node("h2", "week-selection", week.selected_target));
  const list = node("ul", "week-list");
  for (const row of week.rows || []) {
    const entry = node("li");
    const details = node("details", "week-night");
    const summary = node("summary");
    const date = node("strong", "week-date", observingDate(row.night, true));
    const interval = week.selected_target ? row.target_window : row.best;
    let missing = row.dark_hours ? "No weather window" : "No qualifying darkness";
    if (row.target_status === "no_target_window") missing = "No target window";
    const time = node("span", interval ? "week-time" : "subtle", interval ? windowLabel(interval, site.timezone, true) : missing);
    const label = !week.selected_target ? row.target?.label || row.target?.target || "" : "";
    const target = node("span", "week-target", label);
    summary.append(date, time, target);
    const evidence = node("div", "week-evidence");
    if (week.selected_target && row.best) evidence.append(node("p", "", "Weather window · " + windowLabel(row.best, site.timezone, true)));
    else if (row.target) evidence.append(node("p", "", "Target window · " + windowLabel([row.target.start, row.target.end], site.timezone, true)));
    evidence.append(node("p", "", "Rain · " + percentMap(row.rain)));
    if (row.dark_hours) {
      evidence.append(node("p", "", row.covered + "/" + row.dark_hours + " dark hours with complete forecasts"));
    }
    if (row.disagreement) evidence.append(node("p", "", row.disagreement + " h of cloud disagreement"));
    if (row.flags?.length) evidence.append(node("p", "", row.flags.join(" · ")));
    details.append(summary, evidence);
    entry.append(details);
    list.append(entry);
  }
  panel.append(list.childElementCount ? list : node("p", "subtle", "No nights returned."));

  if (week.markdown) {
    const details = node("details");
    details.append(node("summary", "", "Week forecast details"), markdownEvidence(week.markdown, false));
    panel.append(details);
  }
  output.replaceChildren(panel);
}

async function fetchRuns(siteId) {
  const { runs } = await api(sitePath(siteId) + "/runs");
  state.runs.set(siteId, runs || []);
  return runs || [];
}

function fetchReport(siteId, runId) {
  return api(sitePath(siteId) + "/runs/" + encodeURIComponent(runId));
}

async function loadLatest(site, mode) {
  const key = modeKey(site.site_id, mode);
  if (state.reports.has(key)) return;
  const viewing = () => state.siteId === site.site_id && state.view !== "sites" && viewMode() === mode &&
    !["week", "history"].includes(state.view);
  if (viewing()) status("night-status", "Looking for the latest saved report…");
  try {
    const runs = state.runs.get(site.site_id) || await fetchRuns(site.site_id);
    const latest = runs.find((run) => run.mode === mode);
    if (latest) {
      const report = await fetchReport(site.site_id, latest.id);
      if (!state.reports.has(key)) state.reports.set(key, report);
    }
    if (viewing()) paintNight();
  } catch (error) {
    if (viewing()) status("night-status", error.message, "error");
  }
}

async function runForecast(mode) {
  const site = activeSite();
  if (!site) return;
  const key = modeKey(site.site_id, mode);
  if (state.jobs.has(key)) return;
  const isViewing = () => state.siteId === site.site_id &&
    (mode === "week" ? state.view === "week" : state.view === (mode === "bedtime" ? "bedtime" : "tonight"));
  const repaint = () => {
    if (isViewing()) (mode === "week" ? paintWeek : paintNight)();
  };
  state.jobs.add(key);
  state.messages.set(key, ["Requesting forecast. Any completed report remains visible during the refresh."]);
  repaint();
  const options = {
    mode,
    checks: mode === "bedtime" ? $("manual-checks").value : "pending",
    can_retrieve: mode === "bedtime" && $("can-retrieve").checked,
  };
  if (mode === "week") {
    const choice = (state.weekTargets.get(site.site_id) || "").trim();
    if (choice) options[choice.includes(",") ? "coordinates" : "name"] = choice;
  }
  if (mode === "bedtime") resetBedtimeChecks();
  try {
    let job = await api(sitePath(site.site_id) + "/jobs", {
      method: "POST",
      body: options,
    });
    while (job.status === "queued" || job.status === "running") {
      const label = job.mode === mode ? "" : " (" + (job.mode === "report" ? "afternoon" : job.mode) + ")";
      state.messages.set(key, [(job.status === "queued" ? "Forecast job queued" : "Forecast is refreshing") + label + "."]);
      if (isViewing()) paintMessage(mode);
      await new Promise((resolve) => window.setTimeout(resolve, 1100));
      job = await api(sitePath(site.site_id) + "/jobs/" + encodeURIComponent(job.id));
    }
    if (job.status !== "complete") throw new Error(job.error || "The forecast did not complete.");
    if (job.report) state.reports.set(modeKey(site.site_id, job.report.mode || job.mode), job.report);
    if (job.week) state.weeks.set(site.site_id, job.week);
    state.runs.delete(site.site_id);
    if (job.mode !== mode) {
      state.messages.set(key, ["The existing " + (job.mode === "report" ? "afternoon" : job.mode) + " run finished. Run this forecast again to refresh this view."]);
    } else {
      state.messages.delete(key);
    }
  } catch (error) {
    state.messages.set(key, ["Forecast refresh failed. " + error.message, "error"]);
  } finally {
    state.jobs.delete(key);
    repaint();
  }
}

function paintHistory() {
  const site = activeSite();
  $("history-context").textContent = site ? "Times in " + site.timezone : "";
  $("history-refresh").hidden = !site;
  $("history-index").hidden = !site;
  const results = $("history-runs");
  const reportPanel = $("history-report");
  if (!site) {
    empty(reportPanel, "Select an observing site", "Completed forecasts are saved to each site’s local archive.", true);
    return;
  }
  if (state.historySelection?.siteId !== site.site_id && reportPanel.childElementCount) reportPanel.replaceChildren();
  const saved = state.runs.get(site.site_id) || [];
  const selectedDate = $("history-date").value;
  const runs = selectedDate ? saved.filter((run) => run.night === selectedDate) : saved;
  if (!runs.length) {
    results.replaceChildren(node("p", "subtle", selectedDate ? "No completed reports for this date." : "No completed reports for this site."));
    return;
  }
  const rows = runs.map((run) => {
    const button = node("button", "button ghost", "Open report");
    button.type = "button";
    button.setAttribute("aria-label", "Open " + run.mode + " report for " + run.night);
    button.addEventListener("click", () => openRun(site, run.id, button));
    return [observingDate(run.night, true), run.mode === "bedtime" ? "Bedtime" : "Afternoon",
      localTime(run.generated_utc, site.timezone, { day: "numeric", month: "short", timeZoneName: "short" }),
      run.outdoor_call ? titleCase(run.outdoor_call) : "Unavailable", button];
  });
  results.replaceChildren(table("Saved reports", ["Observing date", "Run", "Last updated", "Assessment", "Open"], rows));
}

async function openRun(site, runId, button) {
  button.disabled = true;
  status("history-status", "Opening saved report…");
  state.historySelection = { siteId: site.site_id, runId };
  const stillSelected = () => state.siteId === site.site_id && state.historySelection?.runId === runId;
  try {
    const report = await fetchReport(site.site_id, runId);
    if (stillSelected()) {
      status("history-status");
      renderReport($("history-report"), report, "history-status", true);
    }
  } catch (error) {
    if (stillSelected()) status("history-status", error.message, "error");
  } finally {
    button.disabled = false;
  }
}

async function refreshHistory() {
  const site = activeSite();
  paintHistory();
  if (!site) {
    status("history-status");
    return;
  }
  $("history-refresh").disabled = true;
  status("history-status", "Reading the site archive…");
  try {
    await fetchRuns(site.site_id);
    if (state.siteId === site.site_id) {
      status("history-status");
      paintHistory();
    }
  } catch (error) {
    if (state.siteId === site.site_id) status("history-status", error.message, "error");
  } finally {
    $("history-refresh").disabled = false;
  }
}

function currentReviewRequest(siteId, request) {
  return state.view === "review" && state.siteId === siteId && state.reviewRequest === request;
}

function renderCloudSkill(result) {
  const content = node("div", "cloud-skill");
  if (result.status !== "available") {
    content.append(node("p", "subtle", result.status === "unsupported"
      ? "This site has no supported nearby cloud source."
      : "No usable forecast and observation matches in this period."));
    return content;
  }
  const ratio = (count, total) => total ? count + "/" + total : "—";
  const columns = ["Forecast lead", "Hours / nights", "False clears", "False rejects"];
  content.append(node("p", "subtle", "Last " + result.days + " nights through " + observingDate(result.end_night, true)
    + " · " + result.firsthand_nights + " with cloud notes"));
  content.append(node("p", "target-note", "Airport and satellite checks describe nearby clouds. Read each sample separately."));
  for (const source of result.sources) {
    const section = node("section", "skill-source");
    section.append(node("h3", "", source.label));
    const bands = source.lead_bands.filter((band) => band.scored_hours > 0);
    if (!bands.length) {
      section.append(node("p", "subtle", source.status === "unsupported" ? "Outside coverage." : "No matched hours."));
    } else {
      const summary = [];
      const models = [];
      for (const band of bands) {
        const sample = band.scored_hours + " h / " + band.scored_nights;
        for (const rule of band.rules) {
          const metrics = [sample, ratio(rule.false_clears, rule.predicted_clears), ratio(rule.false_rejects, rule.predicted_rejects)];
          if (rule.id === "consensus") summary.push([band.label, ...metrics]);
          else models.push([band.label, rule.label, ...metrics]);
        }
      }
      section.append(table(source.label + " consensus", columns, summary));
      const comparison = node("details", "table-disclosure skill-models");
      comparison.append(node("summary", "", "Model comparison"), node("p", "target-note", source.description),
        node("p", "target-note", "False clears are divided by all clear predictions. False rejects are divided by all cloudy predictions."),
        table(source.label + " by model", [columns[0], "Model", ...columns.slice(1)], models));
      section.append(comparison);
    }
    content.append(section);
  }
  return content;
}

function captureField(grid, label, type, attributes) {
  const field = node("label", "capture-field", label);
  const input = node("input");
  input.type = type;
  for (const [name, value] of Object.entries(attributes)) input.setAttribute(name, value);
  field.append(input);
  grid.append(field);
  return input;
}

function captureEditor(kind, siteId, night, refresh) {
  const isGoal = kind === "goal";
  const details = node("details", "capture-editor");
  const form = node("form");
  const fields = node("div", "field-grid");
  const target = captureField(fields, "Target", "text", { required: "", maxlength: 256, placeholder: "M 42" });
  const filter = captureField(fields, "Filter", "text", { required: "", maxlength: 80, placeholder: "L" });
  const amount = captureField(fields, isGoal ? "Goal (min)" : "Usable frames", "number",
    { required: "", min: isGoal ? 1 / 60 : 1, max: isGoal ? 1_000_000 : 2_147_483_647, step: isGoal ? "any" : 1 });
  const exposure = captureField(fields, "Exposure per frame (s)", "number", { required: "", min: .000001, max: 86400, step: "any" });
  form.append(fields);
  const options = {};
  let moon;
  if (isGoal) {
    const advanced = node("details", "capture-editor-options");
    const grid = node("div", "field-grid");
    options.setup_seconds = captureField(grid, "Setup (s)", "number", { min: 0, max: 86400, step: "any" });
    options.overhead_seconds = captureField(grid, "Overhead per frame (s)", "number", { min: 0, max: 86400, step: "any" });
    options.priority = captureField(grid, "Priority", "number", { min: 1, max: 1000, step: 1 });
    const label = node("label", "capture-field", "Moon above horizon");
    moon = node("select");
    for (const [text, value] of [["Use saved setting", ""], ["Allow", "yes"], ["Require Moon below horizon", "no"]]) {
      const option = node("option", "", text);
      option.value = value;
      moon.append(option);
    }
    label.append(moon);
    grid.append(label);
    advanced.append(node("summary", "", "Scheduling options"), grid);
    form.append(advanced);
  }
  const button = node("button", "button", isGoal ? "Save goal" : "Log frames");
  button.type = "submit";
  const status = node("p", "target-note");
  status.setAttribute("role", "status");
  form.append(button, status);
  details.append(node("summary", "", isGoal ? "Set capture goal" : "Record usable frames"), form);
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (button.disabled) return;
    button.disabled = true;
    status.textContent = "Saving…";
    const choice = target.value.trim();
    const payload = { [choice.includes(",") ? "coordinates" : "target"]: choice,
      filter: filter.value, sub_seconds: exposure.valueAsNumber };
    let recoverKey;
    try {
      if (isGoal) {
        payload.minutes = amount.valueAsNumber;
        for (const [key, input] of Object.entries(options)) if (input.value) payload[key] = input.valueAsNumber;
        if (moon.value) payload.allow_moon_up = moon.value === "yes";
      } else {
        payload.night = night;
        payload.count = amount.valueAsNumber;
        recoverKey = "skywatch-capture:" + siteId + ":" + JSON.stringify(payload);
        payload.request_id = sessionStorage.getItem(recoverKey) || Array.from(crypto.getRandomValues(new Uint8Array(16)),
          (byte) => byte.toString(16).padStart(2, "0")).join("");
        sessionStorage.setItem(recoverKey, payload.request_id);
      }
      const path = sitePath(siteId) + (isGoal ? "/capture-goals" : "/capture-frames");
      const saved = await api(path, { method: "POST", body: payload });
      if (recoverKey) sessionStorage.removeItem(recoverKey);
      if (!isGoal) amount.value = "";
      const message = isGoal ? "Goal saved." : saved.duplicate ? "This batch was already recorded." : "Frames recorded.";
      status.textContent = message;
      try {
        await refresh();
      } catch {
        status.textContent = message + " Reopen capture progress to reload totals.";
      }
    } catch (error) {
      status.textContent = error.message;
    } finally {
      button.disabled = false;
    }
  });
  return details;
}

const fitsBlockSize = 2880;
const fitsCardSize = 80;
const fitsMaxFiles = 32;
const fitsMaxHeaderBytes = 12 * fitsBlockSize;
const fitsMaxBatchBytes = 180 * 1024;
const ascii = new TextDecoder("ascii");

async function fitsHeader(file) {
  const blocks = [];
  for (let offset = 0; offset < fitsMaxHeaderBytes; offset += fitsBlockSize) {
    const bytes = await file.slice(offset, offset + fitsBlockSize).arrayBuffer();
    if (bytes.byteLength !== fitsBlockSize) break;
    const block = new Uint8Array(bytes);
    if (!offset && ascii.decode(block.subarray(0, 9)) !== "SIMPLE  =") break;
    blocks.push(String.fromCharCode(...block));
    for (let card = 0; card < fitsBlockSize; card += fitsCardSize) {
      if (ascii.decode(block.subarray(card, card + 8)) === "END     ") {
        return { base64: btoa(blocks.join("")), size: offset + fitsBlockSize };
      }
    }
  }
  throw new Error(file.name + " has no supported FITS primary header.");
}

function captureImportEditor(format, siteId, night, refresh) {
  const isFits = format === "FITS";
  const details = node("details", "capture-editor");
  const form = node("form");
  const field = node("label", "capture-field", "Light-frame " + format + " files");
  const input = node("input", "fits-file-input");
  input.type = "file";
  input.accept = isFits ? ".fit,.fits,.fts" : ".xisf";
  input.multiple = true;
  input.required = true;
  field.append(input);
  const fields = node("div", "field-grid");
  const target = captureField(fields, "Target override", "text", { maxlength: 256, placeholder: "Use file value" });
  const filter = captureField(fields, "Filter override", "text", { maxlength: 80, placeholder: "Use file value" });
  const button = node("button", "button", isFits ? "Import headers" : "Import metadata");
  button.type = "submit";
  const status = node("p", "target-note");
  status.setAttribute("role", "status");
  const caption = isFits ? "Choose up to 32 files. Only the primary headers are sent."
    : "Choose up to 32 XISF light frames. Sky Watch sends exposure metadata only.";
  form.append(field, node("p", "field-help", caption), fields, button, status);
  details.append(node("summary", "", "Import " + format + " frames"), form);
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (button.disabled) return;
    button.disabled = true;
    status.textContent = "Reading metadata…";
    try {
      const files = Array.from(input.files);
      if (!files.length || files.length > fitsMaxFiles) throw new Error("Choose one to 32 " + format + " files.");
      const payload = { night };
      const choice = target.value.trim();
      if (choice) payload[choice.includes(",") ? "coordinates" : "target"] = choice;
      if (filter.value.trim()) payload.filter = filter.value.trim();
      if (isFits) {
        let totalBytes = 0;
        payload.headers = [];
        for (const file of files) {
          const { base64, size } = await fitsHeader(file);
          totalBytes += size;
          if (totalBytes > fitsMaxBatchBytes) throw new Error("Choose a smaller batch of FITS files.");
          payload.headers.push(base64);
        }
      } else {
        payload.entries = [];
        for (const file of files) payload.entries.push(await SkyWatchXisf.readMetadata(file));
        if (new TextEncoder().encode(JSON.stringify(payload)).length > 256 * 1024) {
          throw new Error("Choose a smaller batch of XISF files.");
        }
      }
      const result = await api(sitePath(siteId) + "/capture-" + format.toLowerCase(), { method: "POST", body: payload });
      input.value = "";
      const message = result.imported + " imported · " + result.duplicates + " already logged · " + result.skipped + " skipped";
      status.textContent = message;
      try {
        await refresh();
      } catch {
        status.textContent = message + ". Reopen capture progress to reload totals.";
      }
    } catch (error) {
      status.textContent = error.message;
    } finally {
      button.disabled = false;
    }
  });
  return details;
}

function renderCaptureProgress(result, siteId) {
  const content = node("div", "capture-progress");
  const totals = node("div");
  const render = (rows) => {
    if (!rows.length) {
      totals.replaceChildren(node("p", "subtle", "No capture goals or frames through this night."));
      return;
    }
    const cells = rows.map((row) => [row.target, row.filter, captureMinutes(row.captured_seconds),
      captureMinutes(row.goal_seconds), captureMinutes(row.remaining_seconds), String(row.usable_frames)]);
    totals.replaceChildren(table("Capture progress", ["Target", "Filter", "Captured", "Goal", "Remaining", "Frames"], cells));
  };
  render(result.rows || []);
  const refresh = async () => {
    const query = new URLSearchParams({ night: result.through });
    render((await api(sitePath(siteId) + "/capture-progress?" + query)).rows);
  };
  content.append(totals, captureEditor("goal", siteId, result.through, refresh), captureEditor("frames", siteId, result.through, refresh));
  if (result.fits_import) content.append(captureImportEditor("FITS", siteId, result.through, refresh));
  content.append(captureImportEditor("XISF", siteId, result.through, refresh));
  return content;
}

function renderAllsky(result, zone) {
  const content = node("div", "allsky-frame");
  const frame = result.frame;
  if (!frame) {
    content.append(node("p", "subtle", "No camera image has been published for this site."));
    return content;
  }
  const image = node("img", "allsky-image");
  image.alt = "Latest onsite all-sky camera image";
  image.hidden = true;
  const caption = node("p", "target-note");
  const when = localTime(frame.captured_utc, zone, { day: "numeric", month: "short", timeZoneName: "short" });
  const expires = dateValue(frame.fresh_until_utc).getTime();
  const update = () => {
    const fresh = frame.fresh && Number.isFinite(expires) && Date.now() < expires;
    caption.textContent = "Captured " + when + (fresh ? "" : " · Old frame");
    if (fresh) window.setTimeout(update, Math.max(0, expires - Date.now()));
  };
  update();
  const error = node("p", "target-note");
  content.append(image, caption, error);
  loadImage(frame.image_url, image, () => { error.textContent = "This frame changed. Reopen the camera panel to refresh."; });
  return content;
}

function renderObservatory(result, zone) {
  const content = node("div", "observatory-state");
  const gate = node("h3");
  gate.setAttribute("aria-live", "polite");
  const validity = node("div");
  content.append(gate, validity);
  const expires = dateValue(result.expires_utc).getTime();
  const update = () => {
    const fresh = result.weather_permitted && Number.isFinite(expires) && Date.now() < expires;
    gate.textContent = fresh ? "Site weather gate passed" : "Weather hold";
    if (fresh) {
      validity.replaceChildren(node("p", "target-note", "Check expires " + localTime(result.expires_utc, zone, { timeZoneName: "short" })));
      window.setTimeout(update, Math.max(0, expires - Date.now()));
    } else {
      const notes = result.weather_permitted ? ["Sensor evidence expired. Reopen this panel to check again."]
        : (result.reasons || []).map((reason) => reason.message);
      validity.replaceChildren(...notes.map((text) => node("p", "subtle", text)));
    }
  };
  update();
  if (result.telemetry?.observed_utc) {
    content.append(node("p", "target-note", "Recorded " + localTime(result.telemetry.observed_utc, zone, { timeZoneName: "short" })));
  }
  const states = [result.telemetry?.mount_state && "Mount " + result.telemetry.mount_state,
    result.telemetry?.roof_state && "Roof " + result.telemetry.roof_state].filter(Boolean);
  if (states.length) content.append(node("p", "target-note", states.join(" · ")));
  return content;
}

function renderReview(review) {
  state.review = review;
  const zone = review.timezone || activeSite()?.timezone || "UTC";
  $("review-date").value = review.night;
  $("review-subtitle").textContent = observingDate(review.night) + " · " + zone;
  $("review-empty").replaceChildren();
  $("review-content").hidden = false;
  const recorded = review.observation;
  const observationState = $("review-observation-state");
  observationState.textContent = recorded ? "Saved" : review.pending ? "Pending" : "";
  for (const select of $("review-observation-fields").querySelectorAll("select")) {
    const saved = recorded?.observed?.[select.name];
    select.value = Array.from(select.options).some((option) => option.value === saved) ? saved : "";
    select.options[0].disabled = Boolean(select.value);
  }
  $("review-notes").value = "";
  const nearbyLabels = {
    collected: "Nearby evidence collected",
    no_data: "Collection returned no usable nearby evidence",
    not_collected: "No nearby evidence collected for this night",
    unsupported: "Nearby collection is unavailable for this site",
  };
  const nearby = nearbyLabels[review.nearby_status] || (review.nearby_collected_utc ? nearbyLabels.collected : nearbyLabels.not_collected);
  $("review-nearby").textContent = review.nearby_collected_utc
    ? nearby + " · " + localTime(review.nearby_collected_utc, zone, { day: "numeric", month: "short", timeZoneName: "short" })
    : nearby;
  const evidence = review.markdown
    ? markdownEvidence(review.markdown, false)
    : node("p", "subtle", "No forecast or nearby weather record for this night.");
  $("review-evidence").replaceChildren(evidence);
  const query = new URLSearchParams({ night: review.night });
  const siteId = state.siteId;
  const reviewSite = sitePath(siteId);
  $("review-skill").replaceChildren(
    lazyDetails("Cloud forecast skill", "review-details", reviewSite + "/cloud-skill?" + query, renderCloudSkill),
    lazyDetails("Capture progress", "review-details", reviewSite + "/capture-progress?" + query,
      (data) => renderCaptureProgress(data, siteId), { reload: true }),
    lazyDetails("Onsite observatory", "review-details", reviewSite + "/observatory",
      (data) => renderObservatory(data, zone), { reload: true }),
    lazyDetails("All-sky camera", "review-details", reviewSite + "/allsky", (data) => renderAllsky(data, zone), { reload: true }),
  );
  $("review-observation-fields").disabled = false;
}

async function loadReview() {
  const site = activeSite();
  const request = ++state.reviewRequest;
  state.review = null;
  $("review-subtitle").textContent = site ? site.timezone : "";
  $("review-date-controls").hidden = !site;
  $("review-content").hidden = true;
  $("review-empty").replaceChildren();
  if (!site) {
    status("review-status");
    empty($("review-empty"), "Select an observing site", "Review an observing night and add what you saw at a saved site.", true);
    return;
  }

  status("review-status", "Loading the overnight record…");
  const query = state.reviewDate ? "?" + new URLSearchParams({ night: state.reviewDate }) : "";
  try {
    const review = await api(sitePath(site.site_id) + "/review" + query);
    if (currentReviewRequest(site.site_id, request)) {
      renderReview(review);
      status("review-status");
    }
  } catch (error) {
    if (currentReviewRequest(site.site_id, request)) status("review-status", error.message, "error");
  }
}

async function saveReview(event) {
  event.preventDefault();
  const site = activeSite();
  const review = state.review;
  const fields = $("review-observation-fields");
  if (!site || !review || fields.disabled) return;
  const observed = {};
  for (const select of fields.querySelectorAll("select")) {
    if (select.value && select.value !== review.observation?.observed?.[select.name]) {
      observed[select.name] = select.value;
    }
  }
  const notes = $("review-notes").value.trim();
  if (!Object.keys(observed).length && !notes) {
    status("review-status", "Change an observation or add a note to save.", "error");
    return;
  }
  const request = ++state.reviewRequest;
  fields.disabled = true;
  status("review-status", "Saving observation…");
  try {
    const updated = await api(sitePath(site.site_id) + "/observe", {
      method: "POST",
      body: { night: review.night, observed, notes },
    });
    if (currentReviewRequest(site.site_id, request)) {
      renderReview(updated);
      status("review-status", "Observation saved for " + observingDate(updated.night, true) + ".", "ok");
    }
  } catch (error) {
    if (currentReviewRequest(site.site_id, request)) {
      fields.disabled = false;
      status("review-status", error.message, "error");
    }
  }
}

function paintSiteChooser() {
  const select = $("active-site");
  const choices = [node("option", "", "Sydney demo")];
  choices[0].value = "";
  for (const site of state.sites) {
    const choice = node("option", "", site.location);
    choice.value = site.site_id;
    choices.push(choice);
  }
  select.replaceChildren(...choices);
  select.value = state.siteId;
  const list = $("site-list");
  if (!state.sites.length) {
    list.replaceChildren(node("p", "subtle", "No saved sites. Create one or import a profile."));
    return;
  }
  list.replaceChildren(...state.sites.map((site) => {
    const line = node("div", "site-list-row");
    const label = node("div");
    label.append(node("strong", "", site.location), node("small", "", site.timezone));
    const actions = node("div", "toolbar");
    const selectButton = node("button", "button ghost", state.siteId === site.site_id ? "Selected" : "Use");
    selectButton.type = "button";
    selectButton.disabled = state.siteId === site.site_id;
    selectButton.setAttribute("aria-label", "Use " + site.location);
    selectButton.addEventListener("click", () => selectSite(site.site_id));
    const edit = node("button", "button", "Edit");
    edit.type = "button";
    edit.setAttribute("aria-label", "Edit " + site.location);
    edit.addEventListener("click", () => editSite(site.site_id, edit));
    actions.append(selectButton, edit);
    line.append(label, actions);
    return line;
  }));
}

const fields = {
  location: "site-name", site_id: "site-id", latitude: "site-latitude", longitude: "site-longitude",
  timezone: "site-zone", provider_preset: "site-preset", setup: "site-setup", retrieve: "site-retrieve",
};
const skylineFields = { skyline: "skyline-lower", skyline_ceiling: "skyline-upper" };
const rigFields = {
  focal_length_mm: "rig-focal-length", sensor_width_mm: "rig-sensor-width",
  sensor_height_mm: "rig-sensor-height", pixel_size_um: "rig-pixel-size", position_angle_deg: "rig-angle",
};
let skylinePointId = 0;
let skylineRevision = 0;

function populateRig(rig) {
  for (const [field, id] of Object.entries(rigFields)) {
    const value = rig?.[field];
    $(id).value = Number.isFinite(value) ? value : "";
  }
}

function syncRigPresetActions() {
  const enabled = $("rig-preset").value !== "";
  $("rig-preset-apply").disabled = !enabled;
  $("rig-preset-remove").disabled = !enabled;
}

function paintRigPresets(index = "") {
  const select = $("rig-preset");
  const empty = node("option", "", state.rigPresets.length ? "Choose a rig" : "No saved rigs");
  empty.value = "";
  select.replaceChildren(empty, ...state.rigPresets.map((preset, i) => {
    const option = node("option", "", preset.name);
    option.value = i;
    return option;
  }));
  select.value = String(index);
  syncRigPresetActions();
}

function saveRigPreset() {
  const name = $("rig-preset-name").value.trim();
  const notice = $("rig-preset-status");
  const rig = Object.fromEntries(Object.entries(rigFields).flatMap(([field, id]) => {
    const value = $(id).valueAsNumber;
    return Number.isFinite(value) ? [[field, value]] : [];
  }));
  if (!name) {
    notice.textContent = "Enter a preset name.";
    $("rig-preset-name").focus();
    return;
  }
  if (![rig.focal_length_mm, rig.sensor_width_mm, rig.sensor_height_mm].every((value) => value > 0) ||
      ("pixel_size_um" in rig && rig.pixel_size_um <= 0)) {
    notice.textContent = "Enter a positive focal length and both sensor dimensions. Pixel size is optional.";
    return;
  }
  const existing = state.rigPresets.findIndex((preset) => preset.name.toLowerCase() === name.toLowerCase());
  if (existing < 0 && state.rigPresets.length >= 12) {
    notice.textContent = "Remove a preset before adding another.";
    return;
  }
  const index = existing < 0 ? state.rigPresets.length : existing;
  state.rigPresets[index] = { name, rig };
  state.rigPresetsDirty = true;
  paintRigPresets(index);
  notice.textContent = "Save the site to keep this preset.";
}

function clearSkylinePreview() {
  skylineRevision++;
  $("horizon-graphic").replaceChildren();
}

function syncSkyline() {
  const count = $("skyline-lower").childElementCount;
  $("horizon-count").textContent = count ? count + (count === 1 ? " lower skyline point." : " lower skyline points.") : "No lower skyline points.";
  if (count && state.skylineDirty) $("horizon-count").append(" Save the site to download this skyline.");
  $("horizon-export").disabled = !state.editing || !count || state.skylineDirty;
}

function syncSkylineRows(list) {
  const name = list.id === "skyline-lower" ? "Lower skyline" : "Ceiling";
  Array.from(list.children).forEach((row, index) => {
    const point = name + " point " + (index + 1);
    const [azimuth, altitude] = row.querySelectorAll("input");
    azimuth.setAttribute("aria-label", point + " azimuth (°)");
    altitude.setAttribute("aria-label", point + " altitude (°)");
    row.querySelector("button").setAttribute("aria-label", "Remove " + point.toLowerCase());
  });
  document.querySelector(`[data-skyline-clear="${list.id}"]`).disabled = !list.childElementCount;
}

function skylineChanged(list) {
  if (list?.id === "skyline-lower") {
    state.skylineDirty = true;
    syncSkyline();
  }
  clearSkylinePreview();
}

const phoneTrace = { tracker: null, timer: null, request: 0 };
const traceProblems = {
  waiting: "Hold still for a reading.",
  unavailable: "The phone has not supplied an absolute heading.",
  portrait: "Hold the phone upright in portrait.",
  accuracy: "Improve compass accuracy away from metal, then try again.",
  aim: "Keep aiming and tilt the top edge slightly sideways.",
  motion: "Hold the phone still for a moment.",
  bearing: "Enter a true bearing from 0° to below 360°.",
  uncalibrated: "Sight your reference landmark and calibrate.",
};

function traceAngle() {
  if (!matchMedia("(orientation: portrait)").matches) return 90;
  return screen.orientation?.angle ?? window.orientation ?? 0;
}

function traceReading(event) {
  phoneTrace.tracker?.push(event, traceAngle());
}

function paintTraceReading() {
  const tracker = phoneTrace.tracker;
  if (!tracker) return;
  const point = tracker.sample();
  const raw = point.ok ? point : tracker.read();
  $("trace-calibrate").disabled = !raw.ok;
  $("trace-add").disabled = !point.ok;
  $("trace-reading").textContent = point.ok
    ? point.heading.toFixed(1) + "° true · altitude " + point.altitude.toFixed(1) + "°"
    : raw.ok ? traceProblems.uncalibrated : traceProblems[raw.reason];
}

function stopPhoneTrace() {
  phoneTrace.request++;
  clearInterval(phoneTrace.timer);
  phoneTrace.tracker = null;
  window.removeEventListener("deviceorientation", traceReading);
  window.removeEventListener("deviceorientationabsolute", traceReading);
  $("trace-controls").hidden = true;
  $("trace-start").hidden = false;
  $("trace-start").disabled = false;
  $("trace-message").textContent = "";
}

async function startPhoneTrace() {
  const request = ++phoneTrace.request;
  const button = $("trace-start");
  const notice = $("trace-message");
  button.disabled = true;
  try {
    if (!isSecureContext || !window.DeviceOrientationEvent) {
      throw new Error("Open Sky Watch on a supported phone over HTTPS.");
    }
    if (typeof DeviceOrientationEvent.requestPermission === "function" &&
        await DeviceOrientationEvent.requestPermission(true) !== "granted") {
      throw new Error("Motion and compass permission was declined.");
    }
    if (phoneTrace.request !== request) return;
    phoneTrace.tracker = SkyWatchHorizonTrace.createTracker();
    window.addEventListener("deviceorientation", traceReading);
    window.addEventListener("deviceorientationabsolute", traceReading);
    phoneTrace.timer = setInterval(paintTraceReading, 250);
    $("trace-controls").hidden = false;
    button.hidden = true;
    notice.textContent = "";
    paintTraceReading();
  } catch (error) {
    if (phoneTrace.request === request) {
      notice.textContent = error.message;
      button.disabled = false;
    }
  }
}

function calibratePhoneTrace() {
  const result = phoneTrace.tracker?.calibrate($("trace-bearing").valueAsNumber);
  if (!result) return;
  $("trace-message").textContent = result.ok ? "Calibrated. Aim at the skyline and add points." : traceProblems[result.reason];
  paintTraceReading();
}

function addPhoneSkylinePoint() {
  const result = phoneTrace.tracker?.sample();
  if (!result) return;
  const notice = $("trace-message");
  if (!result.ok) {
    notice.textContent = traceProblems[result.reason];
    return;
  }
  const list = $("skyline-lower");
  const [azimuth, altitude] = result.point;
  const alreadyRecorded = Array.from(list.children).some((row) => row.querySelector("input").valueAsNumber === azimuth);
  if (alreadyRecorded) {
    notice.textContent = "There is already a point at " + azimuth + "°. Edit it below or aim elsewhere.";
    return;
  }
  list.append(skylineRow(list, result.point));
  syncSkylineRows(list);
  skylineChanged(list);
  notice.textContent = "Added " + azimuth + "° true at " + altitude + "° altitude.";
}

function skylineRow(list, sample = []) {
  const row = node("div", "skyline-point");
  const pointId = ++skylinePointId;
  for (const [axis, min, max, value] of [["Azimuth", 0, 360, sample?.[0]], ["Altitude", -90, 90, sample?.[1]]]) {
    const field = node("div", "field");
    const input = node("input");
    input.id = `skyline-${pointId}-${axis.toLowerCase()}`;
    input.type = "number";
    input.step = "any";
    input.min = min;
    input.max = max;
    input.required = true;
    input.value = Number.isFinite(value) ? value : "";
    const label = node("label", "", axis + " (°)");
    label.htmlFor = input.id;
    field.append(label, input);
    row.append(field);
  }
  const remove = node("button", "button ghost", "Remove");
  remove.type = "button";
  remove.addEventListener("click", () => {
    const nextPoint = row.nextElementSibling || row.previousElementSibling;
    row.remove();
    syncSkylineRows(list);
    skylineChanged(list);
    (nextPoint?.querySelector("button") || document.querySelector(`[data-skyline-add="${list.id}"]`)).focus();
  });
  row.append(remove);
  return row;
}

function loadSkylineRows(list, samples) {
  const rows = document.createDocumentFragment();
  if (Array.isArray(samples)) {
    for (const sample of samples) rows.append(skylineRow(list, sample));
  }
  list.replaceChildren(rows);
  syncSkylineRows(list);
}

function syncMorningReviewField() {
  const available = hostedDashboard && $("site-preset").value === "catania";
  $("site-morning-field").hidden = !available;
  $("site-morning-review").disabled = !available;
  $("site-morning-unavailable").hidden = !hostedDashboard || available;
}

function populateForm(profile = {}, editing = null, skylineDirty = false) {
  stopPhoneTrace();
  state.draft = { ...profile };
  state.editing = editing;
  state.skylineDirty = skylineDirty;
  const defaults = { provider_preset: "global", setup: "18:00", retrieve: "07:00" };
  for (const [field, id] of Object.entries(fields)) {
    const value = profile[field] ?? defaults[field] ?? "";
    $(id).value = field === "setup" || field === "retrieve" ? String(value).slice(0, 5) : value;
  }
  $("site-daily-report").value = profile.daily_report_at ?? "";
  $("site-morning-review").value = profile.morning_review_at ?? "";
  syncMorningReviewField();
  $("site-id").readOnly = Boolean(editing);
  $("site-form-title").textContent = editing ? "Edit site" : "New site";
  for (const [field, id] of Object.entries(skylineFields)) loadSkylineRows($(id), profile[field]);
  $("skyline-margin").value = profile.skyline_margin_deg ?? "";
  populateRig(profile.rig);
  state.rigPresets = Array.isArray(profile.rig_presets)
    ? profile.rig_presets.filter((preset) => typeof preset?.name === "string" && preset.rig)
    : [];
  state.rigPresetsDirty = false;
  $("rig-preset-name").value = "";
  $("rig-preset-status").textContent = "";
  paintRigPresets();
  clearSkylinePreview();
  syncSkyline();
}

function readForm() {
  const profile = { ...state.draft, schema_version: 1 };
  for (const [field, id] of Object.entries(fields)) {
    const input = $(id);
    const unchangedTiming = (field === "setup" || field === "retrieve") &&
      typeof profile[field] === "string" && profile[field].slice(0, 5) === input.value;
    if (unchangedTiming) continue;
    profile[field] = input.type === "number" ? input.valueAsNumber : input.value.trim();
  }
  if (hostedDashboard) {
    for (const [field, id] of Object.entries({
      daily_report_at: "site-daily-report", morning_review_at: "site-morning-review",
    })) {
      const input = $(id);
      // Keep any saved schedule when its input is disabled.
      if (input.disabled) continue;
      const time = input.value;
      if (time) profile[field] = time;
      else delete profile[field];
    }
  }
  for (const [field, id] of Object.entries(skylineFields)) {
    const points = Array.from($(id).children, (row) =>
      Array.from(row.querySelectorAll("input"), (input) => input.valueAsNumber));
    if (points.length || Array.isArray(profile[field])) profile[field] = points;
  }
  const clearance = $("skyline-margin");
  if (clearance.value !== "") profile.skyline_margin_deg = clearance.valueAsNumber;
  else delete profile.skyline_margin_deg;
  const editedRig = Object.entries(rigFields).map(([field, id]) => [field, $(id).valueAsNumber]);
  const rigChanged = editedRig.some(([field, value]) => {
    const previous = profile.rig?.[field];
    return Number.isFinite(value) ? value !== previous : Number.isFinite(previous);
  });
  if (rigChanged) {
    if (editedRig.some(([, value]) => Number.isFinite(value))) {
      const previousRig = profile.rig;
      const rig = previousRig && typeof previousRig === "object" && !Array.isArray(previousRig) ? { ...previousRig } : {};
      for (const [field, value] of editedRig) {
        if (Number.isFinite(value)) rig[field] = value;
        else delete rig[field];
      }
      profile.rig = rig;
    } else {
      delete profile.rig;
    }
  }
  if (state.rigPresetsDirty) profile.rig_presets = state.rigPresets;
  return profile;
}

async function editSite(siteId, button) {
  button.disabled = true;
  status("site-status", "Opening site profile…");
  try {
    const { profile } = await api(sitePath(siteId));
    populateForm(profile, siteId);
    status("site-status");
  } catch (error) {
    status("site-status", error.message, "error");
  } finally {
    button.disabled = false;
  }
}

async function saveSite(event) {
  event.preventDefault();
  const button = $("site-save");
  button.disabled = true;
  status("site-status", "Saving site profile…");
  try {
    const { profile } = await api(state.editing ? sitePath(state.editing) : "/sites", {
      method: state.editing ? "PUT" : "POST",
      body: readForm(),
    });
    const { site_id, location, timezone, provider_preset } = profile;
    const summary = { site_id, location, timezone, provider_preset };
    state.sites = [...state.sites.filter((site) => site.site_id !== site_id), summary]
      .sort((left, right) => left.location.localeCompare(right.location));
    state.runs.delete(profile.site_id);
    selectSite(profile.site_id);
    populateForm(profile, profile.site_id);
    status("site-status", "Saved " + profile.location + ".", "ok");
  } catch (error) {
    status("site-status", error.message, "error");
  } finally {
    button.disabled = false;
  }
}

async function importFile(event, action) {
  const input = event.target;
  const file = input.files[0];
  if (!file) return;
  try {
    if (file.size > 128 * 1024) throw new Error("Select a file under 128 KB.");
    await action(await file.text());
  } catch (error) {
    status("site-status", error.message, "error");
  } finally {
    input.value = "";
  }
}

async function importProfile(event) {
  await importFile(event, async (text) => {
    const profile = JSON.parse(text.replace(/^\uFEFF/, ""));
    if (!profile || Array.isArray(profile) || typeof profile !== "object" || profile.schema_version !== 1) {
      throw new Error("The profile must be a version 1 site JSON object.");
    }
    const edit = state.sites.some((site) => site.site_id === profile.site_id) ? profile.site_id : null;
    populateForm(profile, edit, true);
    status("site-status", "Profile loaded. Review it and save to " + (edit ? "update the saved site." : "create a new site."), "ok");
  });
}

async function importHorizon(event) {
  const draft = state.draft;
  await importFile(event, async (text) => {
    const { skyline } = await api("/horizon", { method: "POST", body: { text } });
    if (state.draft !== draft) return;
    const list = $("skyline-lower");
    loadSkylineRows(list, skyline);
    skylineChanged(list);
    status("site-status", "Skyline loaded. Save the site to apply it to future forecasts.", "ok");
  });
}

async function previewHorizon() {
  if (!$("site-form").reportValidity()) return;
  const button = $("horizon-preview");
  const revision = skylineRevision;
  button.disabled = true;
  try {
    const data = await api("/horizon/preview", { method: "POST", body: readForm(), blob: true });
    if (skylineRevision !== revision) return;
    if (data.type !== "image/svg+xml") throw new Error("The server did not return a skyline preview.");
    const image = node("img");
    image.alt = "Skyline lower altitude limit and optional ceiling plotted clockwise from true north";
    const url = URL.createObjectURL(data);
    image.addEventListener("load", () => URL.revokeObjectURL(url), { once: true });
    image.addEventListener("error", () => URL.revokeObjectURL(url), { once: true });
    image.src = url;
    $("horizon-graphic").replaceChildren(image);
    status("site-status");
  } catch (error) {
    status("site-status", error.message, "error");
  } finally {
    button.disabled = false;
  }
}

function selectSite(siteId) {
  if (state.siteId !== siteId) {
    state.reviewDate = "";
    $("review-date").value = "";
  }
  state.siteId = siteId;
  sessionStorage.setItem("skywatch-site", siteId);
  state.historySelection = null;
  $("history-date").value = "";
  $("history-report").replaceChildren();
  resetBedtimeChecks();
  paintSiteChooser();
  route();
}

function route() {
  const fromHash = location.hash.slice(1);
  if (fromHash === "main") return;
  state.view = views.has(fromHash) ? fromHash : "tonight";
  if (state.view !== "sites") stopPhoneTrace();
  for (const link of document.querySelectorAll("[data-view]")) {
    if (link.dataset.view === state.view) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
  const night = ["tonight", "bedtime"].includes(state.view);
  $("view-night").hidden = !night;
  for (const view of ["week", "review", "history", "sites"]) $("view-" + view).hidden = state.view !== view;
  if (state.view !== "review") state.reviewRequest++;
  if (night) {
    paintNight();
    const site = activeSite();
    if (site) loadLatest(site, viewMode());
  } else if (state.view === "week") {
    paintWeek();
  } else if (state.view === "review") {
    loadReview();
  } else if (state.view === "history") {
    refreshHistory();
  }
}

async function initialize() {
  $("site-daily-field").hidden = !hostedDashboard;
  populateForm();
  $("active-site").addEventListener("change", (event) => selectSite(event.target.value));
  $("night-refresh").addEventListener("click", () => runForecast(viewMode()));
  $("bedtime-controls").addEventListener("submit", (event) => {
    event.preventDefault();
    runForecast("bedtime");
  });
  $("week-refresh").addEventListener("click", () => runForecast("week"));
  $("week-target").addEventListener("input", (event) => state.weekTargets.set(state.siteId, event.target.value));
  $("week-target").addEventListener("keydown", (event) => {
    if (event.key === "Enter") runForecast("week");
  });
  $("week-target-clear").addEventListener("click", () => {
    state.weekTargets.delete(state.siteId);
    $("week-target").value = "";
    $("week-target").focus();
  });
  $("week-download").addEventListener("click", () => {
    const week = state.weeks.get(state.siteId);
    if (!week?.calendar_url) return;
    const reminder = $("week-reminder").value;
    const path = week.calendar_url + (reminder ? "?" + new URLSearchParams({ reminder }) : "");
    download(path, "skywatch-" + state.siteId + ".ics", "week-status", $("week-download"));
  });
  $("history-refresh").addEventListener("click", refreshHistory);
  $("history-date").addEventListener("input", paintHistory);
  $("history-clear-date").addEventListener("click", () => {
    $("history-date").value = "";
    paintHistory();
  });
  $("review-date").addEventListener("change", (event) => {
    state.reviewDate = event.target.value;
    loadReview();
  });
  $("review-last-night").addEventListener("click", () => {
    state.reviewDate = "";
    $("review-date").value = "";
    loadReview();
  });
  $("review-form").addEventListener("submit", saveReview);
  $("site-new").addEventListener("click", () => {
    populateForm();
    status("site-status");
    $("site-name").focus();
  });
  $("site-form").addEventListener("submit", saveSite);
  $("site-preset").addEventListener("change", syncMorningReviewField);
  $("rig-preset").addEventListener("change", syncRigPresetActions);
  $("rig-preset-apply").addEventListener("click", () => {
    const preset = state.rigPresets[$("rig-preset").value];
    if (!preset) return;
    populateRig(preset.rig);
    $("rig-preset-name").value = preset.name;
    $("rig-preset-status").textContent = "Save the site to use this rig for future forecasts.";
  });
  $("rig-preset-remove").addEventListener("click", () => {
    const select = $("rig-preset");
    if (select.value === "") return;
    state.rigPresets.splice(Number(select.value), 1);
    state.rigPresetsDirty = true;
    paintRigPresets();
    $("rig-preset-status").textContent = "Save the site to remove this preset.";
    select.focus();
  });
  $("rig-preset-save").addEventListener("click", saveRigPreset);
  $("site-form").addEventListener("invalid", (event) => {
    const settings = event.target.closest(".site-settings");
    if (settings) settings.open = true;
  }, true);
  $("site-skyline-settings").addEventListener("input", (event) => {
    if (event.target.type === "number") skylineChanged(event.target.closest(".skyline-points"));
  });
  for (const button of document.querySelectorAll("[data-skyline-add]")) {
    button.addEventListener("click", () => {
      const list = $(button.dataset.skylineAdd);
      const row = skylineRow(list);
      list.append(row);
      syncSkylineRows(list);
      skylineChanged(list);
      row.querySelector("input").focus();
    });
  }
  for (const button of document.querySelectorAll("[data-skyline-clear]")) {
    button.addEventListener("click", () => {
      const list = $(button.dataset.skylineClear);
      loadSkylineRows(list, []);
      skylineChanged(list);
      document.querySelector(`[data-skyline-add="${list.id}"]`).focus();
    });
  }
  $("profile-import").addEventListener("change", importProfile);
  $("horizon-import").addEventListener("change", importHorizon);
  $("horizon-preview").addEventListener("click", previewHorizon);
  $("trace-start").addEventListener("click", startPhoneTrace);
  $("trace-stop").addEventListener("click", stopPhoneTrace);
  $("trace-calibrate").addEventListener("click", calibratePhoneTrace);
  $("trace-add").addEventListener("click", addPhoneSkylinePoint);
  $("trace-phone").addEventListener("toggle", () => { if (!$("trace-phone").open) stopPhoneTrace(); });
  $("site-skyline-settings").addEventListener("toggle", () => { if (!$("site-skyline-settings").open) stopPhoneTrace(); });
  window.addEventListener("orientationchange", () => phoneTrace.tracker?.reset());
  screen.orientation?.addEventListener("change", () => phoneTrace.tracker?.reset());
  window.addEventListener("pagehide", stopPhoneTrace);
  document.addEventListener("visibilitychange", () => { if (document.hidden && phoneTrace.tracker) stopPhoneTrace(); });
  $("horizon-export").addEventListener("click", () => {
    if (state.editing) download(sitePath(state.editing) + "/horizon", state.editing + ".hrz", "site-status", $("horizon-export"));
  });
  window.addEventListener("hashchange", route);
  window.addEventListener("focus", checkBedtimeEvidence);
  document.addEventListener("visibilitychange", checkBedtimeEvidence);
  route();
  try {
    const [report, saved] = await Promise.allSettled([api("/demo"), api("/sites")]);
    if (report.status === "fulfilled") state.demo = report.value;
    if (saved.status === "fulfilled") state.sites = saved.value.sites || [];
    const preferred = sessionStorage.getItem("skywatch-site");
    if (state.sites.some((site) => site.site_id === preferred)) {
      state.siteId = preferred;
    } else if (hostedDashboard && preferred !== "" && state.sites.length === 1) {
      state.siteId = state.sites[0].site_id;
    }
    paintSiteChooser();
    route();
    const errors = [report, saved].filter((result) => result.status === "rejected");
    if (errors.length) throw errors[0].reason;
  } catch (error) {
    status("startup-error", "Sky Watch could not start. " + error.message, "error");
  }
}

initialize();
