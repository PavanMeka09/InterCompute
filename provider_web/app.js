"use strict";
const id = (name) => document.getElementById(name);
const secret = location.hash.slice(1);
let lastActivity = "";
let lastCaps = "";
let initialized = false;
let busy = false;
let latest;
const form = id("setup");

async function api(path, payload) {
  const headers = {"X-Provider-Session": secret};
  if (payload) headers["Content-Type"] = "application/json";
  const response = await fetch(path, {
    headers,
    method: payload ? "POST" : "GET",
    ...(payload ? {body: JSON.stringify(payload)} : {}),
  });
  const data = await response.json();
  if (!response.ok) throw new Error(data.error);
  return data;
}

function pill(text, ok) {
  const el = document.createElement("span");
  el.className = ok ? "cap-pill ok" : "cap-pill";
  el.textContent = text;
  return el;
}

function formatDuration(totalSeconds) {
  const secs = Math.max(0, Math.floor(Number(totalSeconds) || 0));
  const hrs = String(Math.floor(secs / 3600)).padStart(2, "0");
  const mins = String(Math.floor((secs % 3600) / 60)).padStart(2, "0");
  const rem = String(secs % 60).padStart(2, "0");
  return `${hrs}:${mins}:${rem}`;
}

function renderCapabilities(data) {
  const key = JSON.stringify([data.blender, data.mlReady, data.dockerBlender, data.services]);
  if (key === lastCaps) return;
  lastCaps = key;

  const box = id("capabilities");
  const pills = [];
  if (data.mlReady) pills.push(pill("ML Training & CSV (CUDA)", true));
  if (data.blender) pills.push(pill("Blender Rendering", true));
  if (data.dockerBlender) pills.push(pill("Scene Uploads (Docker)", true));
  if (!pills.length) {
    box.replaceChildren(pill("No GPU workloads detected yet", false));
    id("requirements").textContent = "Install Blender (or enter its path below) or set up CUDA PyTorch + MNIST.";
  } else {
    box.replaceChildren(...pills);
    id("requirements").textContent = "";
  }
  id("docker-toggle-row").hidden = !(data.mlReady && data.dockerBlender);
}

function controls() {
  const running = latest && !["Stopped", "Error"].includes(latest.status);
  const canStart = Boolean(latest && (latest.services?.length || id("blender").value.trim()));
  id("start").disabled = busy || !latest || running || !canStart;
  id("stop").disabled = busy || !running || latest.status === "Stopping";
}

function render(data) {
  latest = data;
  if (!initialized && data.blender) {
    id("blender").value = data.blender;
    initialized = true;
  }
  const statusEl = id("status");
  statusEl.textContent = data.status;
  statusEl.className = data.status === "Error" || data.status === "Reconnecting"
    ? "status warn"
    : data.status === "Stopped" ? "status idle" : "status";

  const stats = data.stats || {};
  const modePill = id("mode-pill");
  if (stats.mode) {
    modePill.textContent = `${stats.mode} · RATS active`;
    modePill.hidden = false;
  } else {
    modePill.hidden = true;
  }

  const errBanner = id("error-banner");
  if (stats.lastError) {
    errBanner.textContent = stats.lastError;
    errBanner.hidden = false;
  } else {
    errBanner.hidden = true;
  }

  id("gpu").textContent = data.gpu?.name ?? "NVIDIA GPU unavailable";
  const hasPower = data.gpu?.power && !String(data.gpu.power).includes("N/A");
  const hasLimit = data.gpu?.powerLimit && !String(data.gpu.powerLimit).includes("N/A");
  id("gpu-power").textContent = hasPower && hasLimit
    ? `${data.gpu.power} / ${data.gpu.powerLimit} W`
    : hasPower ? `${data.gpu.power} W` : "—";
  id("usage").textContent = data.gpu ? `${data.gpu.usage}%` : "—";
  id("gpu-clock").textContent = data.gpu?.clockMhz ? `${data.gpu.clockMhz} MHz core` : "—";
  id("memory").textContent = data.gpu ? `${data.gpu.used} / ${data.gpu.total} MiB` : "—";
  if (data.gpu && Number(data.gpu.total) > 0) {
    const pct = Math.round((Number(data.gpu.used) / Number(data.gpu.total)) * 100);
    id("memory-pct").textContent = `${pct}% VRAM used`;
  } else {
    id("memory-pct").textContent = "—";
  }
  id("temp").textContent = data.gpu ? `${data.gpu.temp} °C` : "—";
  id("uplink-stat").textContent = stats.lastUplinkMbps != null
    ? `Uplink ${Number(stats.lastUplinkMbps).toFixed(1)} Mbps`
    : "Uplink —";

  id("uptime").textContent = formatDuration(stats.uptimeSeconds);
  id("claims-stat").textContent = `${stats.claims ?? 0} claims this session`;
  id("completed-stat").textContent = String(stats.completed ?? data.completed ?? 0);
  id("failed-stat").textContent = `${stats.failed ?? 0} failed / released`;
  id("compute-total").textContent = `${Number(stats.totalComputeSeconds ?? 0).toFixed(1)} s`;
  id("compute-avg").textContent = stats.avgTaskSeconds != null
    ? `Avg ${Number(stats.avgTaskSeconds).toFixed(2)} s · last ${Number(stats.lastTaskSeconds ?? 0).toFixed(2)} s`
    : "Avg —";
  id("placement-cost").textContent = stats.lastPlacementCost != null
    ? `J = ${Number(stats.lastPlacementCost).toFixed(2)}`
    : "—";
  id("ckpt-stat").textContent = `${stats.checkpoints ?? 0} checkpoints uploaded`;

  id("task").textContent = data.task ?? "No assignment";
  id("completed").textContent = `${data.completed} results uploaded this session`;
  renderCapabilities(data);

  const activity = JSON.stringify(data.activity);
  if (activity !== lastActivity) {
    id("activity").replaceChildren(...[...data.activity].reverse().map((event) => {
      const item = document.createElement("li");
      const time = document.createElement("time");
      time.textContent = new Date(event.time * 1000).toLocaleTimeString();
      item.append(time, document.createTextNode(event.text));
      return item;
    }));
    lastActivity = activity;
  }
  controls();
}

async function action(path, body) {
  if (busy) return;
  busy = true;
  controls();
  id("feedback").textContent = "";
  try {
    render(await api(path, body));
  } catch (error) {
    id("feedback").textContent = error.message;
  } finally {
    busy = false;
    controls();
  }
}

form.addEventListener("submit", (event) => {
  event.preventDefault();
  action("/api/start", {
    url: id("url").value,
    token: id("token").value,
    blender: id("blender").value,
    useDockerBlender: id("use-docker-blender").checked,
  });
});
id("stop").addEventListener("click", () => action("/api/stop", {}));
id("blender").addEventListener("input", controls);

async function poll() {
  try {
    if (!busy) render(await api("/api/status"));
  } catch {
    id("status").textContent = "Local app unavailable";
  }
  setTimeout(poll, 2000);
}
poll();
