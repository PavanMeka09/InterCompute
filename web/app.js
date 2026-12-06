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
const attestationPill = byId("attestation-pill");
const syncPill = byId("last-sync");
const syncText = byId("sync-text");

const form = byId("new-job");
const renderForm = byId("new-render");
const selectedRates = () => Array.from(form.querySelectorAll(".rates input:checked"), (input) => Number(input.value));
const firstFrame = byId("first-frame");
const lastFrame = byId("last-frame");
const datasetSource = byId("dataset-source");
const sceneSource = byId("scene-source");
const datasetFile = byId("dataset-file");
const sceneFile = byId("scene-file");
const frameModal = byId("frame-modal");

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
let latestJobs = [];
let jobFilter = "all";
let sampleCsvFile = null;
let pollTimer = null;
let activePlayerTimers = [];

function clearPlayerTimers() {
  for (const timer of activePlayerTimers) clearInterval(timer);
  activePlayerTimers = [];
}

function showAuthGate(message) {
  clearPlayerTimers();
  authGate.hidden = false;
  workspace.hidden = true;
  userPill.hidden = true;
  attestationPill.hidden = true;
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
  attestationPill.hidden = false;
  logoutBtn.hidden = false;
  syncPill.hidden = false;
}

function activeDatasetFile() {
  return datasetFile.files.length ? datasetFile.files[0] : sampleCsvFile;
}

function inputError(file, limit, service) {
  if (!file) return "Choose an input file.";
  if (file.size > limit) return "The selected file exceeds the size limit.";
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
  if (text !== undefined && text !== null && text !== "") node.textContent = text;
  if (className) node.className = className;
  return node;
}

function svgEl(tag, attrs = {}) {
  const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [k, v] of Object.entries(attrs)) node.setAttribute(k, String(v));
  return node;
}

function updateQuote() {
  const count = selectedRates().length;
  const csvFile = activeDatasetFile();
  byId("quote").textContent = `${count} ${count === 1 ? "trial" : "trials"} · up to ${count} test credits`;
  if (datasetSource.value === "csv") {
    byId("quote").textContent += " · " + (inputError(csvFile, 256 * 1024, "training-upload") || `CSV ready (${csvFile.name})`);
  }
  byId("submit").disabled = submitting || !count || available === null || count > available
    || (datasetSource.value === "csv" && (!csvFile || csvFile.size > 256 * 1024));

  firstFrame.max = lastFrame.max = sceneSource.value === "upload" ? 10000 : 60;
  const frames = lastFrame.valueAsNumber - firstFrame.valueAsNumber + 1;
  const valid = firstFrame.validity.valid && lastFrame.validity.valid && frames >= 1 && frames <= 24;
  byId("render-quote").textContent = valid
    ? `${frames} ${frames === 1 ? "frame" : "frames"} · up to ${frames} test credits`
    : "Choose an ascending range of up to 24 frames.";
  if (sceneSource.value === "upload") {
    const sf = sceneFile.files[0];
    byId("render-quote").textContent += " · " + (inputError(sf, 2 * 1024 * 1024, "blender-upload") || `.blend ready (${sf.name})`);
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
    const done = worker.completedCount ?? 0;
    const avg = worker.avgTaskSeconds != null ? `${Number(worker.avgTaskSeconds).toFixed(1)} s avg` : "— avg";
    const lastJ = worker.lastPlacementCost != null ? `J=${Number(worker.lastPlacementCost).toFixed(2)}` : "J=—";
    device.append(element("div", `${done} tasks done · ${avg} · ${lastJ}`, "worker-details"));
    if (worker.busy && worker.activeTask) {
      device.append(element("div", `Active: ${worker.activeTask}`, "worker-details good"));
    }

    const status = !worker.online ? "Offline" : worker.busy ? "Working" : worker.available ? "Idle" : "Paused";
    const details = element("div", "");
    details.append(element("div", status, worker.online && worker.available ? "status good" : "status"));
    details.append(element("div", `${worker.earned ?? 0} earned on your jobs`, "worker-details"));
    details.append(element("div", `${Number(worker.totalComputeSeconds ?? 0).toFixed(1)} s GPU time`, "worker-details"));
    row.append(device, details);
    list.append(row);
  }
}

function renderSweepChart(trials) {
  const completed = trials.filter((t) => t.status === "complete" && t.accuracy !== null);
  if (!completed.length) return null;
  const sorted = [...completed].sort((a, b) => a.rate - b.rate);
  const box = element("div", "", "sweep-chart");
  const head = element("div", "", "sweep-chart-head");
  head.append(element("strong", "Validation accuracy & runtime comparison"));
  const best = sorted.reduce((acc, cur) => (cur.accuracy > acc.accuracy ? cur : acc), sorted[0]);
  head.append(element("span", `Best: lr=${best.rate} (${(best.accuracy * 100).toFixed(2)}%)`));
  box.append(head);

  const rowH = 28;
  const width = 560;
  const height = sorted.length * rowH + 10;
  const svg = svgEl("svg", {viewBox: `0 0 ${width} ${height}`, role: "img", "aria-label": "Accuracy by learning rate"});
  for (const [idx, t] of sorted.entries()) {
    const y = idx * rowH + 4;
    const pct = Math.max(0, Math.min(100, t.accuracy * 100));
    const barMax = 320;
    const barW = Math.max(4, (pct / 100) * barMax);
    const isBest = t.id === best.id;

    const label = svgEl("text", {x: 4, y: y + 15, fill: "#94a3b8", "font-size": 12, "font-family": "inherit"});
    label.textContent = `lr=${t.rate}`;
    svg.append(label);

    svg.append(svgEl("rect", {
      x: 86, y: y + 4, width: barMax, height: 14, rx: 4, fill: "rgba(255,255,255,0.06)",
    }));
    svg.append(svgEl("rect", {
      x: 86, y: y + 4, width: barW.toFixed(1), height: 14, rx: 4,
      fill: isBest ? "#34d399" : "#8b5cf6",
    }));

    const val = svgEl("text", {
      x: 416, y: y + 15, fill: isBest ? "#34d399" : "#f8fafc",
      "font-size": 12, "font-weight": isBest ? "700" : "500", "font-family": "inherit",
    });
    const secs = t.seconds !== null ? `${t.seconds.toFixed(1)}s` : "—";
    val.textContent = `${pct.toFixed(2)}% · ${secs}`;
    svg.append(val);
  }
  box.append(svg);
  return box;
}

function openFrameModal(trial) {
  byId("modal-title").textContent = `Frame ${trial.frame}`;
  const img = byId("modal-img");
  img.src = `/api/frames/${trial.id}`;
  img.alt = `Rendered frame ${trial.frame}`;
  const dl = byId("modal-download");
  dl.href = `/api/frames/${trial.id}`;
  dl.download = `frame-${String(trial.frame).padStart(4, "0")}.png`;
  if (typeof frameModal.showModal === "function") {
    frameModal.showModal();
  }
}

function renderTurntablePlayer(frames) {
  const box = element("div", "", "turntable-box");
  const stage = element("div", "", "turntable-stage");
  const stageImg = element("img", "");
  stageImg.alt = `Frame ${frames[0].frame}`;
  stageImg.src = `/api/frames/${frames[0].id}`;
  stage.append(stageImg);

  const controls = element("div", "", "turntable-controls");
  const caption = element("strong", `Turntable player · Frame ${frames[0].frame} (1/${frames.length})`);
  const range = document.createElement("input");
  range.type = "range";
  range.className = "turntable-range";
  range.min = "0";
  range.max = String(frames.length - 1);
  range.value = "0";
  range.setAttribute("aria-label", "Scrub rendered frames");

  const btns = element("div", "", "turntable-buttons");
  const playBtn = element("button", frames.length > 1 ? "Play turntable" : "Single frame", "ghost-btn small");
  playBtn.type = "button";
  playBtn.disabled = frames.length < 2;
  const openBtn = element("button", "Inspect full size", "ghost-btn small");
  openBtn.type = "button";

  let currentIndex = 0;
  let playing = false;
  let intervalId = null;

  const setIndex = (idx) => {
    currentIndex = idx % frames.length;
    const target = frames[currentIndex];
    stageImg.src = `/api/frames/${target.id}`;
    stageImg.alt = `Frame ${target.frame}`;
    caption.textContent = `Turntable player · Frame ${target.frame} (${currentIndex + 1}/${frames.length})`;
    range.value = String(currentIndex);
  };

  range.addEventListener("input", () => {
    setIndex(Number(range.value));
  });
  playBtn.addEventListener("click", () => {
    if (playing) {
      clearInterval(intervalId);
      playing = false;
      playBtn.textContent = "Play turntable";
    } else {
      playing = true;
      playBtn.textContent = "Pause";
      intervalId = setInterval(() => setIndex(currentIndex + 1), 220);
      activePlayerTimers.push(intervalId);
    }
  });
  openBtn.addEventListener("click", () => openFrameModal(frames[currentIndex]));

  btns.append(playBtn, openBtn);
  controls.append(caption, range, btns);
  box.append(stage, controls);
  return box;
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
  if (!rendering && completed) {
    const chart = renderSweepChart(job.trials);
    if (chart) card.append(chart);
  }
  if (rendering && completed) {
    const frames = job.trials
      .filter((trial) => trial.status === "complete")
      .sort((a, b) => (a.frame ?? 0) - (b.frame ?? 0));
    card.append(renderTurntablePlayer(frames));
    const preview = element("div", "", "render-preview");
    for (const trial of frames) {
      const btn = element("button", "", "render-thumb");
      btn.type = "button";
      const image = element("img", "");
      image.src = `/api/frames/${trial.id}`;
      image.alt = `Preview of frame ${trial.frame}`;
      image.loading = "lazy";
      btn.append(image, element("span", `Frame ${trial.frame}`));
      btn.addEventListener("click", () => openFrameModal(trial));
      preview.append(btn);
    }
    card.append(preview);
  }
  const wrapper = element("div", "", "table-wrap");
  const table = element("table", "");
  const header = table.createTHead().insertRow();
  const columns = ["Status", "Provider · GPU", "Attempts", "J(i,k)"];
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
    const costText = trial.placement_cost !== null && trial.placement_cost !== undefined
      ? Number(trial.placement_cost).toFixed(2)
      : "—";
    const values = [rendering ? trial.frame : trial.rate, state,
      trial.worker ? `${trial.worker} · ${trial.gpu}` : "—", trial.attempts, costText];
    if (!rendering) values.push(ranked ? `${(trial.accuracy * 100).toFixed(2)}%${index === 0 ? " · best" : ""}` : "—");
    values.push(trial.seconds === null ? "—" : `${trial.seconds.toFixed(1)} s`);
    const accuracyCol = 5;
    for (const [column, value] of values.entries()) {
      const cell = row.insertCell();
      cell.textContent = value;
      if (column === 1 && trial.error) cell.append(element("small", trial.error, "task-error"));
      if (index === 0 && ranked && column === accuracyCol) cell.className = "good";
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

function matchesJobFilter(job) {
  if (jobFilter === "all") return true;
  const hasPending = job.trials.some((t) => t.status === "queued" || t.status === "running");
  const allComplete = job.trials.length > 0 && job.trials.every((t) => t.status === "complete");
  if (jobFilter === "active") return hasPending;
  if (jobFilter === "complete") return allComplete;
  if (jobFilter === "ended") return !hasPending && !allComplete;
  return true;
}

function renderJobsList(force = false) {
  const filtered = latestJobs.filter(matchesJobFilter);
  const stateKey = `${jobFilter}::${JSON.stringify(filtered)}`;
  if (!force && stateKey === previousJobs) return;
  previousJobs = stateKey;
  clearPlayerTimers();
  const jobs = byId("jobs");
  jobs.replaceChildren(...filtered.map(renderJob));
  if (!filtered.length) {
    jobs.append(element("p", latestJobs.length ? "No jobs match this filter." : "Queued jobs and results will appear here.", "empty"));
  }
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
    byId("metric-credits-split").textContent = `${data.credits.available} avail · ${data.credits.reserved} res · ${data.credits.spent} spent`;

    const enforced = Boolean(data.requireAttestation);
    byId("attestation-mode").textContent = enforced ? "Enforced" : "Permissive";
    const gateEl = byId("metric-gate");
    gateEl.textContent = enforced ? "Enforced (403)" : "Optional";
    gateEl.className = enforced ? "good" : "";

    const metrics = data.metrics || {};
    byId("metric-gor").textContent = metrics.gor != null && Number.isFinite(Number(metrics.gor))
      ? `${Number(metrics.gor).toFixed(1)}%`
      : "—";
    byId("metric-compute-sub").textContent = `${Number(metrics.totalComputeSeconds ?? 0).toFixed(1)} s compute`;
    byId("metric-recovery").textContent = metrics.meanRecoverySeconds != null && Number.isFinite(Number(metrics.meanRecoverySeconds))
      ? `${Number(metrics.meanRecoverySeconds).toFixed(2)} s`
      : "No retries yet";
    byId("metric-avg-task").textContent = metrics.avgTaskSeconds != null
      ? `Avg ${Number(metrics.avgTaskSeconds).toFixed(2)} s / task`
      : "Avg task —";
    byId("metric-cost").textContent = metrics.meanPlacementCost != null
      ? Number(metrics.meanPlacementCost).toFixed(2)
      : "—";
    byId("metric-uplink").textContent = metrics.avgUplinkMbps != null
      ? `Mean uplink ${Number(metrics.avgUplinkMbps).toFixed(1)} Mbps`
      : "Mean uplink —";
    byId("metric-checkpoints").textContent = `${metrics.checkpointsSaved ?? 0} / ${metrics.resumedCount ?? 0}`;
    byId("metric-ended").textContent = `${metrics.totalFailed ?? 0} failed · ${(metrics.totalCancelled ?? 0) + (metrics.totalExpired ?? 0)} stopped`;

    const workersList = Array.isArray(data.workers) ? data.workers : [];
    const attestedCount = workersList.filter((w) => Boolean(w.attested)).length;
    byId("metric-attested").textContent = `${attestedCount}/${workersList.length}`;
    byId("workers-busy-sub").textContent = `Workers busy: ${workersList.filter((w) => w.online && w.busy).length}/${workersList.filter((w) => w.online).length}`;
    byId("cluster-active").textContent = `Cluster active: ${metrics.totalActive ?? 0}`;
    byId("cluster-complete").textContent = `Cluster total: ${metrics.totalCompleted ?? 0}`;
    byId("metric-recovered-sub").textContent = `${metrics.recoveredCount ?? 0} lease recoveries`;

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

    const secSection = byId("security-section");
    const isAudit = data.isAuditViewer !== false;
    secSection.hidden = !isAudit;
    if (isAudit) {
      const securityList = Array.isArray(data.securityEvents) ? data.securityEvents : [];
      const securityState = JSON.stringify(securityList);
      if (securityState !== previousSecurity) {
        renderSecurityEvents(securityList);
        previousSecurity = securityState;
      }
    }

    latestJobs = Array.isArray(data.jobs) ? data.jobs : [];
    const tasks = latestJobs.flatMap((job) => job.trials);
    for (const state of ["queued", "running", "complete"]) {
      byId(`task-${state}`).textContent = tasks.filter((task) => task.status === state).length;
    }
    byId("task-retried").textContent = tasks.filter((task) => task.attempts > 1).length;
    syncPill.classList.remove("offline");
    syncText.textContent = `Live · ${new Date().toLocaleTimeString()}`;
    renderJobsList();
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

byId("preset-quick").addEventListener("click", () => {
  for (const box of form.querySelectorAll(".rates input")) {
    box.checked = box.value === "0.001" || box.value === "0.01";
  }
  byId("epochs").value = "1";
  updateQuote();
});
byId("preset-full").addEventListener("click", () => {
  for (const box of form.querySelectorAll(".rates input")) box.checked = true;
  byId("epochs").value = "3";
  updateQuote();
});
byId("preset-render-4").addEventListener("click", () => {
  firstFrame.value = "1";
  lastFrame.value = "4";
  updateQuote();
});
byId("preset-render-12").addEventListener("click", () => {
  firstFrame.value = "1";
  lastFrame.value = "12";
  updateQuote();
});

byId("use-sample-csv").addEventListener("click", async () => {
  const btn = byId("use-sample-csv");
  btn.disabled = true;
  try {
    const res = await fetch("/sample-classification.csv");
    if (!res.ok) throw new Error("Could not fetch sample CSV");
    const blob = await res.blob();
    sampleCsvFile = new File([blob], "sample-classification.csv", {type: "text/csv"});
    try {
      const dt = new DataTransfer();
      dt.items.add(sampleCsvFile);
      datasetFile.files = dt.files;
    } catch (_) {}
    updateQuote();
  } catch (error) {
    byId("form-message").textContent = error.message;
    byId("form-message").hidden = false;
  } finally {
    btn.disabled = false;
  }
});

datasetFile.addEventListener("change", () => {
  if (datasetFile.files.length) sampleCsvFile = null;
});

for (const btn of document.querySelectorAll(".filter-btn")) {
  btn.addEventListener("click", () => {
    jobFilter = btn.dataset.filter;
    for (const peer of document.querySelectorAll(".filter-btn")) {
      peer.setAttribute("aria-pressed", String(peer === btn));
    }
    renderJobsList(true);
  });
}

byId("modal-close").addEventListener("click", () => frameModal.close());
frameModal.addEventListener("click", (event) => {
  if (event.target === frameModal) frameModal.close();
});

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
    byId("form-message"), "Training job queued.", custom ? activeDatasetFile() : null);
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
