"use strict";
const id = (name) => document.getElementById(name);
const secret = location.hash.slice(1);
let lastActivity = "";
let initialized = false;
let busy = false;
let latest;
const form = id("setup");
async function api(path, payload) {
  const headers = {"X-Provider-Session": secret};
  if (payload) headers["Content-Type"] = "application/json";
  const response = await fetch(path, {headers, method: payload ? "POST" : "GET",
    ...(payload ? {body: JSON.stringify(payload)} : {})});
  const data = await response.json();
  if (!response.ok) throw new Error(data.error);
  return data;
}
function controls() {
  const mode = id("mode").value;
  id("blender-row").hidden = !["native-render", "native-both"].includes(mode);
  id("requirements").textContent = mode === "container-render"
    ? "Requires the local intercompute-blender:local image and Docker GPU access."
    : mode !== "native-render" && !latest?.mlReady
      ? "Set up the local CUDA Python environment and MNIST data first." : "";
  const running = latest && !["Stopped", "Error"].includes(latest.status);
  id("start").disabled = busy || !latest || running;
  id("stop").disabled = busy || !running || latest.status === "Stopping";
}
function render(data) {
  latest = data;
  if (!initialized) {
    id("blender").value = data.blender;
    id("container-mode").hidden = !data.linux;
    initialized = true;
  }
  id("status").textContent = data.status;
  id("gpu").textContent = data.gpu?.name ?? "NVIDIA GPU unavailable";
  id("usage").textContent = data.gpu ? `${data.gpu.usage}%` : "—";
  id("memory").textContent = data.gpu ? `${data.gpu.used} / ${data.gpu.total} MiB` : "—";
  id("temp").textContent = data.gpu ? `${data.gpu.temp} °C` : "—";
  id("task").textContent = data.task ?? "No assignment";
  id("completed").textContent = `${data.completed} results uploaded this session`;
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
  action("/api/start", Object.fromEntries(["url", "token", "mode", "blender"].map((key) => [key, id(key).value])));
});
id("stop").addEventListener("click", () => action("/api/stop", {}));
id("mode").addEventListener("change", controls);
async function poll() {
  try { if (!busy) render(await api("/api/status")); }
  catch { id("status").textContent = "Local app unavailable"; }
  setTimeout(poll, 2000);
}
poll();
