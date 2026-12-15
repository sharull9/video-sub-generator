"use strict";

const byId = id => document.getElementById(id);
const token = document.querySelector('meta[name="workbench-token"]').content;
const providers = { claude: "Claude Code", codex: "Codex", opencode: "OpenCode", custom: "Custom CLI" };
const labels = { queued: "Queued", running: "Running", pausing: "Pausing", paused: "Paused", failed: "Needs attention", complete: "Complete" };
const number = new Intl.NumberFormat();
let selected = null;
let lastJob = null;
let historySignature = "";
let activitySignature = "";
let system;
let choosingModel = false;
let modelReady = false;
let reviewedCue = null;

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
}

async function api(path, body) {
  const options = body === undefined ? {} : {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-Workbench-Token": token },
    body: JSON.stringify(body),
  };
  const response = await fetch(path, options);
  const value = await response.json();
  if (!response.ok) throw new Error(value.error || `Request failed (${response.status}).`);
  return value;
}

function errorAt(id, message) {
  const node = byId(id);
  node.textContent = message || "";
  node.hidden = !message;
}

function providerSelect(id, fallback) {
  const select = byId(id);
  select.replaceChildren();
  if (fallback) select.append(new Option("None", ""));
  for (const [key, label] of Object.entries(providers)) {
    const available = system.providers[key];
    const option = new Option(available ? label : `${label} (unavailable)`, key);
    select.append(option);
  }
  if (!fallback) select.value = Object.keys(providers).find(key => system.providers[key]) || "claude";
}

async function checkSystem() {
  system = await api("/api/system");
  modelReady = system.model_ready;
  for (const id of ["provider", "resume-provider"]) providerSelect(id, false);
  for (const id of ["fallback", "resume-fallback"]) providerSelect(id, true);
  const missing = [];
  if (!system.ffmpeg_ready) missing.push("FFmpeg");
  if (!system.whisper_ready) missing.push("whisper-cli");
  if (!system.model_ready) missing.push("Whisper model");
  const installed = Object.keys(providers).filter(key => system.providers[key]).map(key => providers[key]);
  byId("system-status").textContent = missing.length
    ? `Setup required: ${missing.join(", ")}`
    : `Whisper ready${installed.length ? "  /  " + installed.join(", ") : "  /  No translation CLI found"}`;
}

async function updateModelSetup() {
  if (!system || modelReady) return;
  const model = await api("/api/model");
  const section = byId("model-setup");
  section.hidden = false;
  const transferring = model.state === "downloading";
  byId("model-download").disabled = transferring || choosingModel;
  byId("model-import").disabled = transferring || choosingModel;
  const progress = byId("model-progress");
  const status = byId("model-status");
  const mib = bytes => (bytes / 1048576).toFixed(0);
  progress.hidden = !transferring;
  progress.max = model.total_bytes || 1;
  progress.value = model.received_bytes || 0;
  status.textContent = model.error || (transferring
    ? mib(model.received_bytes) + " of " + mib(model.total_bytes) + " MiB"
    : "About " + (model.total_bytes / 1073741824).toFixed(2) + " GiB");
  if (model.state === "ready") {
    modelReady = true;
    section.hidden = true;
    const systemStatus = byId("system-status");
    if (system.ffmpeg_ready && system.whisper_ready) systemStatus.textContent = "Whisper ready";
  }
}

async function acquireModel(importFile) {
  choosingModel = true;
  byId("model-download").disabled = byId("model-import").disabled = true;
  try {
    let body = {};
    if (importFile) {
      const selection = await api("/api/pick", { kind: "model" });
      if (!selection.path) return;
      body = selection;
    }
    await api("/api/model", body);
  } catch (error) {
    byId("model-status").textContent = error.message;
  } finally {
    choosingModel = false;
    await updateModelSetup();
  }
}

byId("model-download").addEventListener("click", () => acquireModel(false));
byId("model-import").addEventListener("click", () => acquireModel(true));

function languageField(id) {
  const raw = byId(id).value;
  return raw === "other" ? byId(id + "-code").value.trim() : raw;
}

function showLanguageInputs() {
  for (const id of ["source", "target"]) {
    byId(id + "-code").hidden = byId(id).value !== "other";
    byId(id + "-code").required = byId(id).value === "other";
  }
  byId("translation-settings").hidden = byId("target").value === "";
}

function clock(seconds) {
  const whole = Math.round(seconds || 0);
  const minutes = Math.floor(whole / 60).toString().padStart(2, "0");
  return `${minutes}:${(whole % 60).toString().padStart(2, "0")}`;
}

function sceneTime(milliseconds) {
  const entire = Math.floor(milliseconds / 1000);
  const hours = String(Math.floor(entire / 3600)).padStart(2, "0");
  const mins = String(Math.floor(entire / 60) % 60).padStart(2, "0");
  const seconds = String(entire % 60).padStart(2, "0");
  const fraction = String(milliseconds % 1000).padStart(3, "0");
  return `${hours}:${mins}:${seconds}.${fraction}`;
}

function showCue(jobId, cue) {
  reviewedCue = { jobId, id: cue.id };
  byId("cue-review").hidden = false;
  const context = byId("cue-context");
  context.replaceChildren();
  for (const [label, row] of [["Previous line", cue.before], ["Source line", cue], ["Next line", cue.after]]) {
    if (row) context.append(element("dt", label), element("dd", row.text));
  }
  byId("cue-edit").hidden = cue.translated === null;
  byId("cue-translation").value = cue.translated || "";
  byId("cue-translation").readOnly = !cue.editable;
  byId("cue-save").hidden = !cue.editable;
  const frames = byId("cue-frames");
  frames.replaceChildren();
  for (const [key, time] of Object.entries(cue.frames)) {
    const fig = element("figure");
    const img = element("img");
    const label = `${key[0].toUpperCase() + key.slice(1)} · ${sceneTime(time)}`;
    img.alt = label;
    img.src = `/api/jobs/${jobId}/cue/${cue.id}/frame/${key}`;
    const caption = element("figcaption", label);
    img.addEventListener("error", () => {
      img.hidden = true;
      caption.textContent = label + " (no frame)";
    });
    fig.append(img, caption);
    frames.append(fig);
  }
}

function drawHistory(list) {
  const signature = JSON.stringify([selected, ...list.map(({ id, status }) => [id, status])]);
  if (signature === historySignature) return;
  historySignature = signature;
  const root = byId("job-list");
  root.replaceChildren();
  if (!list.length) root.append(element("p", "Your jobs will appear here.", "hint"));
  for (const item of list) {
    const button = element("button", undefined, "job-row");
    button.type = "button";
    button.title = item.title;
    button.setAttribute("aria-current", String(item.id === selected));
    button.append(element("span", item.title), element("span", labels[item.status]));
    button.addEventListener("click", () => {
      selected = item.id;
      lastJob = null;
      refresh();
    });
    root.append(button);
  }
}

function drawPipeline(job) {
  const steps = [["inspect", "Inspect"], ["transcribe", "Whisper"]];
  if (job.ocr) steps.push(["ocr", "Read burned text"]);
  if (job.target) steps.push(["translate", "Translate"]);
  steps.push(["export", "Export"]);
  const current = steps.findIndex(([name]) => name === job.stage);
  const nodes = steps.map(([name, label], index) => {
    const active = name === job.stage && job.status !== "complete";
    const step = element("li", label, active ? "current" : index < current || job.status === "complete" ? "past" : "");
    if (active) step.setAttribute("aria-current", "step");
    return step;
  });
  byId("pipeline").replaceChildren(...nodes);
}

function drawUsage(job) {
  const tableRoot = byId("usage-table");
  const quota = byId("quota");
  tableRoot.replaceChildren();
  quota.replaceChildren();
  if (!job.attempts_count) {
    byId("usage-caption").textContent = job.target ? "Usage appears after the first CLI request finishes." : "This job uses local transcription.";
    return;
  }
  byId("usage-caption").textContent = "Totals include only values the CLI reported. Partial totals show how many requests reported a value.";
  const table = element("table");
  const head = table.createTHead().insertRow();
  for (const h of ["CLI", "Requests", "Failed", "Input", "Output", "Cache reads", "Cache writes", "Cost", "Elapsed"]) {
    const cell = element("th", h);
    cell.scope = "col";
    head.append(cell);
  }
  const body = table.createTBody();
  for (const [key, row] of Object.entries(job.usage)) {
    const usage = (field, asCost = false) => {
      if (row[field] === undefined) return "—";
      const value = asCost ? "$" + row[field].toFixed(4) : number.format(row[field]);
      return row.reported[field] === row.requests ? value : `${value} (${row.reported[field]}/${row.requests})`;
    };
    const cells = [
      providers[key], number.format(row.requests), number.format(row.failures),
      usage("input_tokens"), usage("output_tokens"), usage("cached_input_tokens"),
      usage("cache_creation_input_tokens"), usage("cost_usd", true), clock(row.seconds),
    ];
    const tr = body.insertRow();
    for (const value of cells) tr.append(element("td", value));
    const info = element("details");
    info.append(element("summary", providers[key] + " quota data"));
    info.append(row.rate_limits === undefined
      ? element("p", "The CLI did not report remaining quota.", "hint")
      : element("pre", JSON.stringify(row.rate_limits, null, 2)));
    quota.append(info);
  }
  tableRoot.append(table);
}

function outputLink(path, name) {
  const link = element("a", name, "button secondary");
  link.href = path;
  return link;
}

function drawOutputs(job, path) {
  const outputs = byId("outputs");
  outputs.replaceChildren();
  byId("cue-count").textContent = job.cues ? `${number.format(job.cues)} cues` : "";
  for (const [key, name] of Object.entries({ source: "Original-language SRT", translated: "Translated SRT" })) {
    if (job.outputs[key]) outputs.append(outputLink(path + "/" + key, name));
  }
  if (!outputs.childElementCount) outputs.append(element("p", "Tracks appear as soon as they're available.", "hint"));
  if (job.alignment) outputs.append(outputLink(path + "/alignment", "Timing comparison"));
  const { alignment } = job;
  byId("alignment").textContent = alignment
    ? `${alignment.matched} close text matches across ${job.ocr_cues} OCR cues. ${alignment.over_2_seconds} start over 2 seconds apart.`
    : "";
  byId("name-flags").textContent = job.flags.length
    ? `${job.flags.length} name mentions flagged for review. Cue IDs are in the report.`
    : job.names_count ? `${job.names_count} glossary entries loaded.` : "";
  byId("export-location").textContent = Object.keys(job.exported).length
    ? "Saved beside the source: " + Object.values(job.exported).map(path => path.split(/[\\/]/).at(-1)).join(", ")
    : "";
}

function drawActivity(job) {
  const logs = job.log.slice(-40).reverse();
  const signature = JSON.stringify([job.id, logs]);
  if (signature === activitySignature) return;
  activitySignature = signature;
  const activity = byId("activity-list");
  activity.replaceChildren();
  if (!logs.length) activity.append(element("p", "No CLI activity yet.", "hint"));
  for (const event of logs) {
    const line = element("div", undefined, "activity-line");
    line.append(element("time", new Date(event.time * 1000).toLocaleTimeString(), "mono"), element("span", event.text));
    activity.append(line);
  }
}

function drawJob(job) {
  byId("empty").hidden = true;
  byId("job-view").hidden = false;
  const path = "/api/jobs/" + job.id;
  const status = byId("job-status");
  status.textContent = labels[job.status];
  status.dataset.status = job.status;
  byId("job-title").textContent = job.title;
  const sourceLanguage = job.source === "auto" ? "Auto-detect" : job.source.toUpperCase();
  const targetLanguage = job.target ? " to " + job.target.toUpperCase() : "";
  const duration = job.duration ? " / " + clock(job.duration) : "";
  byId("job-language").textContent = sourceLanguage + targetLanguage + duration;
  byId("stage-detail").textContent = job.detail;
  byId("stage-count").textContent = job.total > 1 ? `${job.done}/${job.total}` : "";
  const progress = byId("stage-progress");
  progress.max = job.total || 1;
  progress.value = job.done || 0;
  errorAt("job-error", job.error);
  drawPipeline(job);
  byId("report").href = path + "/report";
  byId("pause").hidden = !["queued", "running"].includes(job.status);
  const resumable = ["paused", "failed"].includes(job.status);
  byId("resume").hidden = !resumable;
  byId("resume-options").hidden = !resumable;
  if (!lastJob || lastJob.id !== job.id || lastJob.status !== job.status) {
    byId("resume-options").open = false;
    byId("resume-provider").value = job.provider || "";
    byId("resume-model").value = job.model || "";
    byId("resume-fallback").value = job.fallback || "";
    byId("resume-fallback-model").value = job.fallback_model || "";
    byId("skip-ocr").checked = false;
  }
  drawOutputs(job, path);
  byId("scene-review").hidden = !job.cues;
  byId("cue-number").max = job.cues || 1;
  if (reviewedCue && reviewedCue.jobId !== job.id) {
    reviewedCue = null;
    byId("cue-review").hidden = true;
    byId("cue-number").value = "";
    byId("cue-status").textContent = "";
  }
  if (!lastJob || lastJob.id !== job.id || JSON.stringify(lastJob.usage) !== JSON.stringify(job.usage)) drawUsage(job);
  drawActivity(job);
  const seconds = job.active_seconds + (job.started ? Date.now() / 1000 - job.started : 0);
  byId("elapsed").textContent = clock(seconds) + " active";
  lastJob = job;
}

async function refresh() {
  try {
    const list = await api("/api/jobs");
    if (!selected && list.length) selected = list[0].id;
    drawHistory(list);
    if (selected) {
      const id = selected;
      const job = await api("/api/jobs/" + id);
      if (selected === id) drawJob(job);
    }
  } catch (error) {
    byId("system-status").textContent = error.message;
  }
}

byId("empty-browse").addEventListener("click", () => byId("browse").click());
byId("source").addEventListener("change", showLanguageInputs);
byId("target").addEventListener("change", showLanguageInputs);
byId("browse").addEventListener("click", async event => {
  const button = event.currentTarget;
  button.disabled = true;
  errorAt("form-error", "");
  try {
    const { path } = await api("/api/pick", {});
    if (path) byId("video").value = path;
  } catch (error) {
    errorAt("form-error", error.message);
  } finally {
    button.disabled = false;
  }
});
byId("job-form").addEventListener("submit", async event => {
  event.preventDefault();
  const start = byId("start");
  start.disabled = true;
  errorAt("form-error", "");
  const form = new FormData(event.currentTarget);
  const body = Object.fromEntries(form);
  for (const key of ["gpu", "ocr", "beside"]) body[key] = form.has(key);
  body.source = languageField("source");
  body.target = languageField("target");
  if (!body.target) body.provider = body.fallback = "";
  try {
    const job = await api("/api/jobs", body);
    selected = job.id;
    await refresh();
  } catch (error) {
    errorAt("form-error", error.message);
  } finally {
    start.disabled = false;
  }
});

async function updateJob(action, body, button) {
  button.disabled = true;
  try {
    const job = await api(`/api/jobs/${selected}/${action}`, body);
    drawJob(job);
    await refresh();
  } catch (error) {
    errorAt("job-error", error.message);
  } finally {
    button.disabled = false;
  }
}

byId("pause").addEventListener("click", event => updateJob("pause", {}, event.currentTarget));
byId("cue-form").addEventListener("submit", async event => {
  event.preventDefault();
  const jobId = selected;
  const id = Number(byId("cue-number").value);
  const status = byId("cue-status");
  status.textContent = "Loading scene…";
  try {
    const cue = await api(`/api/jobs/${jobId}/cue/${id}`);
    if (selected !== jobId || Number(byId("cue-number").value) !== id) return;
    showCue(jobId, cue);
    status.textContent = "";
  } catch (error) {
    status.textContent = error.message;
  }
});
byId("cue-edit").addEventListener("submit", async event => {
  event.preventDefault();
  const review = reviewedCue;
  if (!review || selected !== review.jobId) return;
  const save = byId("cue-save");
  save.disabled = true;
  try {
    const cue = await api(`/api/jobs/${review.jobId}/cue/${review.id}`, { text: byId("cue-translation").value });
    if (reviewedCue !== review || selected !== review.jobId) return;
    byId("cue-translation").value = cue.translated;
    byId("cue-status").textContent = `Cue ${cue.id} saved. Download the revised SRT from Subtitles.`;
    await refresh();
  } catch (error) {
    byId("cue-status").textContent = error.message;
  } finally {
    save.disabled = false;
  }
});
byId("resume").addEventListener("click", event => updateJob("resume", {
  provider: lastJob.target ? byId("resume-provider").value : "",
  model: byId("resume-model").value,
  fallback: byId("resume-fallback").value,
  fallback_model: byId("resume-fallback-model").value,
  skip_ocr: byId("skip-ocr").checked,
}, event.currentTarget));

async function monitor() {
  await refresh();
  try {
    await updateModelSetup();
  } catch (error) {
    byId("model-status").textContent = error.message;
  }
  window.setTimeout(monitor, 1700);
}

if (location.protocol === "file:") {
  byId("system-status").textContent = "Open Subtitle Workbench to connect";
  byId("empty-browse").hidden = true;
  byId("start").disabled = true;
  byId("browse").disabled = true;
  byId("empty").querySelector("p").textContent = "Launch the installed app or run app.py to use the dashboard.";
} else {
  checkSystem().catch(error => { byId("system-status").textContent = error.message; });
  monitor();
}
