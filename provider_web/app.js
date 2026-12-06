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

function renderCapabilities(data) {
  const key = JSON.stringify([data.blender, data.mlReady, data.dockerBlender, data.services]);
  if (key === lastCaps) return;
  lastCaps = key;

  const box = id("capabilities");
  const pills = [];
  if (data.mlReady) pills.push(pill("ML Training & CSV (CUDA)", true));
  if (data.blender) pills.push(pill("Blender Rendering", true));
  if (data.dockerBlender && !data.mlReady) pills.push(pill("Scene Uploads (Docker)", true));
  if (!pills.length) {
    box.replaceChildren(pill("No GPU workloads detected yet", false));
    id("requirements").textContent = "Install Blender (or enter its path below) or set up CUDA PyTorch + MNIST.";
  } else {
    box.replaceChildren(...pills);
    id("requirements").textContent = "";
  }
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
  id("status").textContent = data.status;
  id("gpu").textContent = data.gpu?.name ?? "NVIDIA GPU unavailable";
  id("usage").textContent = data.gpu ? `${data.gpu.usage}%` : "—";
  id("memory").textContent = data.gpu ? `${data.gpu.used} / ${data.gpu.total} MiB` : "—";
  id("temp").textContent = data.gpu ? `${data.gpu.temp} °C` : "—";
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
    if (path.endsWith("start")) id("token").value = "";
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
