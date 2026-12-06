"use strict";

const byId = (id) => document.getElementById(id);
const authGate = byId("auth-gate");
const workspace = byId("workspace");
const loginForm = byId("login-form");
const loginUsername = byId("login-username");
const loginPassword = byId("login-password");
const loginError = byId("login-error");
const loginSubmit = byId("login-submit");
const togglePassword = byId("toggle-password");
const logoutBtn = byId("logout-btn");
const userPill = byId("user-pill");
const syncPill = byId("last-sync");
const syncText = byId("sync-text");

const form = byId("new-job");
const renderForm = byId("new-render");
const selectedRates = () => Array.from(form.querySelectorAll("input:checked"), (input) => Number(input.value));
const firstFrame = byId("first-frame");
const lastFrame = byId("last-frame");
const datasetSource = byId("dataset-source");
const sceneSource = byId("scene-source");
const datasetFile = byId("dataset-file");
const sceneFile = byId("scene-file");
const serviceLabels = {
  training: "MNIST",
  blender: "Blender",
  "training-upload": "Custom CSV",
  "blender-upload": "Scene uploads",
};

let available = null;
let submitting = false;
let previousJobs = "";
let previousWorkers = "";
let previousSecurity = "";
let providers = [];
let pollTimer = null;

function showAuthGate(message) {
  authGate.hidden = false;
  workspace.hidden = true;
  userPill.hidden = true;
  logoutBtn.hidden = true;
  syncPill.hidden = true;
  if (message) {
    loginError.textContent = message;
    loginError.hidden = false;
  } else {
    loginError.hidden = true;
  }
}

function showWorkspace() {
  authGate.hidden = true;
  workspace.hidden = false;
  userPill.hidden = false;
  logoutBtn.hidden = false;
  syncPill.hidden = false;
}

function inputError(field, limit, service) {
  if (!field.files.length) return "Choose an input file.";
  if (field.files[0].size > limit) return "The selected file exceeds the size limit.";
  if (!providers.some((worker) => worker.online && worker.available && worker.services?.includes(service))) {
    return "No compatible provider online. The job will wait in the queue.";
  }
  return "";
}

function encodeInput(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.addEventListener("load", () => resolve({name: file.name, data: reader.result.split(",", 2)[1]}));
    reader.addEventListener("error", () => reject(new Error("Could not read the selected file.")));
    reader.readAsDataURL(file);
  });
}

async function api(path, options = {}) {
  const headers = {"X-InterCompute-UI": "1", ...(options.headers || {})};
  const response = await fetch(new URL(path, window.location.origin), {...options, headers});
  if (!response.ok) {
    const body = await response.json().catch(() => ({}));
    let message = body.error || `Request failed (HTTP ${response.status})`;
    if (response.status === 401) {
      message = body.error || "Sign in with a configured renter account.";
    } else if (response.status === 429) {
      message = `Rate limited (429): ${body.error || "Too many requests; please wait before retrying."}`;
    }
    const error = new Error(message);
    error.status = response.status;
    throw error;
  }
  return response.json();
}

function element(tag, text, className) {
  const node = document.createElement(tag);
  node.textContent = text;
  if (className) node.className = className;
  return node;
}

function updateQuote() {
  const count = selectedRates().length;
  byId("quote").textContent = `${count} ${count === 1 ? "trial" : "trials"} · up to ${count} test credits`;
  if (datasetSource.value === "csv") {
    byId("quote").textContent += " · " + (inputError(datasetFile, 256 * 1024, "training-upload") || "CSV ready");
  }
  byId("submit").disabled = submitting || !count || available === null || count > available
    || (datasetSource.value === "csv" && (!datasetFile.files.length || datasetFile.files[0].size > 256 * 1024));
  firstFrame.max = lastFrame.max = sceneSource.value === "upload" ? 10000 : 60;
  const frames = lastFrame.valueAsNumber - firstFrame.valueAsNumber + 1;
  const valid = firstFrame.validity.valid && lastFrame.validity.valid && frames >= 1 && frames <= 24;
  byId("render-quote").textContent = valid
    ? `${frames} ${frames === 1 ? "frame" : "frames"} · up to ${frames} test credits`
    : "Choose an ascending range of up to 24 frames.";
  if (sceneSource.value === "upload") {
    byId("render-quote").textContent += " · " + (inputError(sceneFile, 2 * 1024 * 1024, "blender-upload") || ".blend ready");
  }
  byId("render-submit").disabled = submitting || !valid || available === null || frames > available
    || (sceneSource.value === "upload" && (!sceneFile.files.length || sceneFile.files[0].size > 2 * 1024 * 1024));
}

function renderWorkers(workers) {
  const list = byId("workers");
  list.replaceChildren();
  byId("online").textContent = `${workers.filter((worker) => worker.online).length} online`;
  if (!workers.length) list.append(element("p", "No workers connected yet.", "empty"));
  for (const worker of workers) {
    const attested = Boolean(worker.attested);
    const row = element("div", "", "worker");
    const device = element("div", "");
    const title = element("div", "");
    title.append(element("strong", worker.id));
    title.append(element("span", attested ? "RATS attested" : "Unverified", attested ? "badge good" : "badge warn"));
    device.append(title);
    device.append(element("div", `${worker.gpu} · ${worker.mode}`, "worker-details"));
    const uplink = worker.uplink_mbps != null && Number.isFinite(Number(worker.uplink_mbps))
      ? `${Number(worker.uplink_mbps).toFixed(1)} Mbps up`
      : "— Mbps up";
    const churn = worker.churnRate != null && Number.isFinite(Number(worker.churnRate))
      ? `${(Number(worker.churnRate) * 100).toFixed(0)}% churn`
      : "0% churn";
    const netStats = `${uplink} · ${churn}`;
    const services = Array.isArray(worker.services) ? worker.services : [];
    const serviceNames = services.map((service) => serviceLabels[service] || service).join(" · ");
    device.append(element("div", serviceNames ? `${serviceNames} · ${netStats}` : netStats, "worker-details"));
    const status = !worker.online ? "Offline" : worker.busy ? "Working" : worker.available ? "Idle" : "Paused";
    const details = element("div", "");
    details.append(element("div", status, worker.online && worker.available ? "status good" : "status"));
    details.append(element("div", `${worker.earned ?? 0} earned on your jobs`, "worker-details"));
    row.append(device, details);
    list.append(row);
  }
}

function renderJob(job) {
  const rendering = job.kind === "blender";
  const card = element("article", "", "panel");
  const head = element("div", "", "job-head");
  const title = element("div", "");
  const label = job.input_name
    ? (rendering ? "Uploaded Blender scene" : job.model === "mlp" ? "CSV neural network" : "CSV linear classifier")
    : rendering ? "GPU turntable" : "MNIST sweep";
  title.append(element("h3", `${label} · ${job.id.slice(0, 7)}`));
  if (job.input_name) title.append(element("p", job.input_name, "worker-details"));
  title.append(element("p", new Date(job.created * 1000).toLocaleString(), "job-meta"));
  const completed = job.trials.filter((trial) => trial.status === "complete").length;
  head.append(title, element("span", `${completed}/${job.trials.length} complete`, "job-meta"));
  card.append(head);

  const track = element("div", "", "progress-track");
  track.setAttribute("role", "progressbar");
  track.setAttribute("aria-valuemin", "0");
  track.setAttribute("aria-valuemax", String(job.trials.length));
  track.setAttribute("aria-valuenow", String(completed));
  const fill = element("div", "", "progress-fill");
  const pct = job.trials.length ? Math.round((completed / job.trials.length) * 100) : 0;
  fill.style.width = `${pct}%`;
  track.append(fill);
  card.append(track);

  const running = job.trials.filter((trial) => trial.status === "running").length;
  const queued = job.trials.filter((trial) => trial.status === "queued").length;
  const terminal = job.trials.length - completed - running - queued;
  card.append(element("p", `${queued} queued · ${running} running · ${completed} complete${terminal ? ` · ${terminal} ended early` : ""}`, "job-stages"));
  const recovered = job.trials.filter((trial) => trial.recovery_seconds !== null);
  if (recovered.length) {
    const last = recovered.at(-1);
    card.append(element("p", `${recovered.length} reassigned after lease expiry · Latest queue wait ${last.recovery_seconds.toFixed(1)} s`, "worker-details"));
  }
  if (job.trials.some((trial) => ["queued", "running"].includes(trial.status))) {
    const stop = element("button", "Cancel remaining tasks", "ghost-btn small");
    stop.type = "button";
    stop.addEventListener("click", async () => {
      if (!window.confirm("Cancel the unfinished tasks and release their reserved credits?")) return;
      stop.disabled = true;
      try {
        await api(`/api/cancel/${job.id}`, {
          method: "POST", headers: {"Content-Type": "application/json"}, body: "{}",
        });
        await refresh();
      } catch (error) {
        stop.disabled = false;
        const status = element("p", error.message, "warn");
        status.setAttribute("role", "status");
        stop.after(status);
      }
    });
    card.append(stop);
  }
  if (rendering && completed) {
    const preview = element("div", "", "render-preview");
    const frames = job.trials.filter((trial) => trial.status === "complete");
    for (const trial of frames.slice(0, 4)) {
      const frame = element("a", "");
      frame.href = `/api/frames/${trial.id}`;
      const image = element("img", "");
      image.src = frame.href;
      image.alt = `Preview of frame ${trial.frame}`;
      image.loading = "lazy";
      frame.append(image, element("span", `Frame ${trial.frame}`));
      preview.append(frame);
    }
    card.append(preview);
  }
  const wrapper = element("div", "", "table-wrap");
  const table = element("table", "");
  const header = table.createTHead().insertRow();
  const columns = ["Status", "Provider · GPU", "Attempts"];
  const labels = rendering
    ? ["Frame", ...columns, "Runtime"]
    : ["Learning rate", ...columns, "Accuracy", "Runtime", ...(job.input_name ? ["Model"] : [])];
  for (const labelText of labels) {
    const cell = element("th", labelText);
    cell.scope = "col";
    header.append(cell);
  }
  const sorted = rendering ? job.trials
    : [...job.trials].sort((left, right) => (right.accuracy ?? -1) - (left.accuracy ?? -1));
  const body = table.createTBody();
  for (const [index, trial] of sorted.entries()) {
    const row = body.insertRow();
    const ranked = trial.accuracy !== null;
    let state = trial.status === "queued" && trial.attempts > 0 ? "Queued for retry" : trial.status;
    if (!rendering && trial.checkpoint_epoch > 0 && trial.status !== "complete") {
      state += ` · ep ${trial.checkpoint_epoch}/${trial.epochs}`;
    } else if (!rendering && trial.resumed_from_epoch > 0 && trial.status === "complete") {
      state += ` (resumed ep ${trial.resumed_from_epoch})`;
    }
    const values = [rendering ? trial.frame : trial.rate, state,
      trial.worker ? `${trial.worker} · ${trial.gpu}` : "—", trial.attempts];
    if (!rendering) values.push(ranked ? `${(trial.accuracy * 100).toFixed(2)}%${index === 0 ? " · best" : ""}` : "—");
    values.push(trial.seconds === null ? "—" : `${trial.seconds.toFixed(1)} s`);
    for (const [column, value] of values.entries()) {
      const cell = row.insertCell();
      cell.textContent = value;
      if (column === 1 && trial.error) cell.append(element("small", trial.error, "task-error"));
      if (index === 0 && ranked && column === 4) cell.className = "good";
    }
    if (!rendering && job.input_name) {
      const cell = row.insertCell();
      if (trial.model_ready) {
        const link = element("a", "Download JSON", "portal-link");
        link.href = `/api/models/${trial.id}`;
        cell.append(link);
      } else cell.textContent = "—";
    }
  }
  wrapper.append(table);
  card.append(wrapper);
  if (rendering && completed) {
    const download = element("a", "Download rendered frames (.zip)", "download");
    download.href = `/api/renders/${job.id}`;
    card.append(download);
  }
  return card;
}

function renderSecurityEvents(events) {
  const container = byId("security-events");
  container.replaceChildren();
  if (!events || !events.length) {
    container.append(element("p", "No security events recorded yet.", "empty"));
    return;
  }
  for (const ev of events) {
    const row = element("div", "", "sec-row");
    const left = element("div", "");
    left.append(element("strong", ev.event_type));
    left.append(element("span", ` · ${ev.actor} — ${ev.detail}`, "worker-details"));
    const right = element("span", new Date(ev.created * 1000).toLocaleTimeString(), ev.severity === "high" ? "warn" : "worker-details");
    row.append(left, right);
    container.append(row);
  }
}

async function refresh() {
  const status = byId("connection");
  try {
    const data = await api("/api/state");
    showWorkspace();
    available = data.credits.available;
    byId("renter-name").textContent = data.user || "student";
    byId("balance").textContent = available;
    byId("reserved").textContent = `${data.credits.reserved} reserved`;
    byId("spent").textContent = `${data.credits.spent} spent`;
    const metrics = data.metrics || {};
    byId("metric-gor").textContent = metrics.gor != null && Number.isFinite(Number(metrics.gor))
      ? `${Number(metrics.gor).toFixed(1)}%`
      : "—";
    byId("metric-recovery").textContent = metrics.meanRecoverySeconds != null && Number.isFinite(Number(metrics.meanRecoverySeconds))
      ? `${Number(metrics.meanRecoverySeconds).toFixed(2)} s`
      : "No retries yet";
    const workersList = Array.isArray(data.workers) ? data.workers : [];
    const attestedCount = workersList.filter((w) => Boolean(w.attested)).length;
    byId("metric-attested").textContent = `${attestedCount}/${workersList.length}`;
    const ledgerEl = byId("metric-ledger");
    if (data.ledgerBalanced === undefined || data.ledgerBalanced === null) {
      ledgerEl.textContent = "—";
      ledgerEl.className = "";
    } else {
      ledgerEl.textContent = data.ledgerBalanced ? "Balanced" : "Mismatch";
      ledgerEl.className = data.ledgerBalanced ? "good" : "warn";
    }
    providers = workersList;
    const workersState = JSON.stringify(workersList.map(({seen, ...worker}) => worker));
    if (workersState !== previousWorkers) {
      renderWorkers(workersList);
      previousWorkers = workersState;
    }
    const securityList = Array.isArray(data.securityEvents) ? data.securityEvents : [];
    const securityState = JSON.stringify(securityList);
    if (securityState !== previousSecurity) {
      renderSecurityEvents(securityList);
      previousSecurity = securityState;
    }
    const jobsList = Array.isArray(data.jobs) ? data.jobs : [];
    const tasks = jobsList.flatMap((job) => job.trials);
    for (const state of ["queued", "running", "complete"]) {
      byId(`task-${state}`).textContent = tasks.filter((task) => task.status === state).length;
    }
    byId("task-retried").textContent = tasks.filter((task) => task.attempts > 1).length;
    syncPill.classList.remove("offline");
    syncText.textContent = `Live · ${new Date().toLocaleTimeString()}`;
    const jobsState = JSON.stringify(jobsList);
    if (jobsState !== previousJobs) {
      const jobs = byId("jobs");
      jobs.replaceChildren(...jobsList.map(renderJob));
      if (!jobsList.length) jobs.append(element("p", "Queued jobs and results will appear here.", "empty"));
      previousJobs = jobsState;
    }
    status.hidden = true;
    updateQuote();
    return true;
  } catch (error) {
    if (error.status === 401) {
      showAuthGate("");
      return false;
    }
    syncPill.classList.add("offline");
    syncText.textContent = "Reconnecting…";
    status.textContent = error.status === 429
      ? error.message
      : `Could not refresh the lab. ${error.message}`;
    status.hidden = false;
    updateQuote();
    return true;
  }
}

function schedulePoll() {
  clearTimeout(pollTimer);
  pollTimer = setTimeout(async () => {
    const signedIn = await refresh();
    if (signedIn) schedulePoll();
  }, 2000);
}

loginForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  loginSubmit.disabled = true;
  loginError.hidden = true;
  try {
    await api("/api/login", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({username: loginUsername.value.trim(), password: loginPassword.value}),
    });
    loginPassword.value = "";
    previousJobs = previousWorkers = previousSecurity = "";
    const ok = await refresh();
    if (ok) schedulePoll();
  } catch (error) {
    loginError.textContent = error.message;
    loginError.hidden = false;
  } finally {
    loginSubmit.disabled = false;
  }
});

togglePassword.addEventListener("click", () => {
  const hidden = loginPassword.type === "password";
  loginPassword.type = hidden ? "text" : "password";
  togglePassword.textContent = hidden ? "Hide" : "Show";
});

logoutBtn.addEventListener("click", async () => {
  clearTimeout(pollTimer);
  try {
    await api("/api/logout", {method: "POST", headers: {"Content-Type": "application/json"}, body: "{}"});
  } catch (_) {}
  available = null;
  previousJobs = previousWorkers = previousSecurity = "";
  showAuthGate("");
});

function selectService(rendering) {
  form.hidden = rendering;
  renderForm.hidden = !rendering;
  byId("select-training").setAttribute("aria-pressed", String(!rendering));
  byId("select-blender").setAttribute("aria-pressed", String(rendering));
}

async function submitJob(payload, message, success, file) {
  if (submitting) return;
  submitting = true;
  updateQuote();
  try {
    if (file) payload.input = await encodeInput(file);
    await api("/api/jobs", {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify(payload),
    });
    message.textContent = success;
    await refresh();
  } catch (error) {
    message.textContent = error.message;
  } finally {
    submitting = false;
    message.hidden = false;
    updateQuote();
  }
}

byId("select-training").addEventListener("click", () => selectService(false));
byId("select-blender").addEventListener("click", () => selectService(true));
function updateInputs() {
  byId("custom-training").hidden = datasetSource.value !== "csv";
  const uploadedScene = sceneSource.value === "upload";
  byId("custom-render").hidden = !uploadedScene;
  byId("frame-help").textContent = uploadedScene
    ? "Choose up to 24 frames from your scene. Output is 640 × 360 PNG."
    : "Choose up to 24 frames from the 60-frame turntable. Output is 640 × 360 PNG.";
  updateQuote();
}
form.addEventListener("change", updateInputs);
renderForm.addEventListener("input", updateInputs);
form.addEventListener("submit", (event) => {
  event.preventDefault();
  if (byId("submit").disabled) return;
  const custom = datasetSource.value === "csv";
  submitJob({rates: selectedRates(), epochs: Number(byId("epochs").value),
    ...(custom ? {model: byId("custom-model").value} : {})},
    byId("form-message"), "Training job queued.", custom ? datasetFile.files[0] : null);
});
renderForm.addEventListener("submit", (event) => {
  event.preventDefault();
  if (byId("render-submit").disabled) return;
  submitJob({kind: "blender", first: firstFrame.valueAsNumber, last: lastFrame.valueAsNumber},
    byId("render-message"), "Render queued.", sceneSource.value === "upload" ? sceneFile.files[0] : null);
});

updateInputs();
refresh().then((signedIn) => {
  if (signedIn) schedulePoll();
});
