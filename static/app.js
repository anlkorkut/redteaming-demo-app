"use strict";

const byId = (id) => document.getElementById(id);
const form = byId("run-form");
const targetLabels = { copilot: "Copilot Studio", langgraph: "LangGraph on AKS" };
const accessLabels = {
  tokenEndpoint: "Mobile app",
  directLineToken: "Direct Line token",
  directConnect: "Entra ID",
  bearer: "Bearer token",
  apiKey: "API key",
  none: "No authentication",
};
const statusLabels = { passed: "Passed", review: "Needs review", failed: "Failed", skipped: "Skipped" };
const reports = new Map();
let csrf = "";
let catalog = [];
let profiles = {};
let busy = false;

function make(tag, text, className) {
  const element = document.createElement(tag);
  if (text !== undefined) element.textContent = text;
  if (className) element.className = className;
  return element;
}

function selectedTarget() {
  return form.querySelector('input[name="target"]:checked').value;
}

function usingProfile() {
  return Boolean(profiles[selectedTarget()] && byId("use-profile").checked);
}

function accessMode() {
  if (usingProfile()) return profiles[selectedTarget()].authMode;
  return byId(selectedTarget() === "copilot" ? "copilot-auth" : "graph-auth").value;
}

function selectedChecks() {
  const selected = new Set(Array.from(form.querySelectorAll('input[name="check"]:checked'), (input) => input.value));
  return catalog.filter((check) => selected.has(check.id)).map((check) => check.id);
}

function toggleFields(id, enabled) {
  const fields = byId(id);
  fields.hidden = !enabled;
  fields.disabled = !enabled;
}

function updateRequiredParameters() {
  const list = byId("required-parameters");
  if (usingProfile()) {
    list.replaceChildren(make("li", "Supplied by the launcher connection."));
    return;
  }
  const rows = [];
  for (const field of form.querySelectorAll(".settings-panel input:required:enabled")) {
    if (field.name === "timeoutSeconds") continue;
    const link = make("a", field.labels[0].textContent.trim());
    link.href = "#" + field.id;
    const supplied = field.value.trim() !== "";
    const state = supplied && field.validity.valid ? "Entered" : supplied ? "Check value" : "Needed";
    const row = make("li");
    row.append(link, make("span", state, "parameter-state"));
    rows.push(row);
  }
  list.replaceChildren(...rows);
}

function updateFields() {
  const target = selectedTarget();
  for (const block of form.querySelectorAll("[data-guide-target]")) {
    block.hidden = block.dataset.guideTarget !== target;
  }
  const profile = profiles[target];
  byId("profile-choice").hidden = !profile;
  if (profile) {
    byId("profile-description").textContent = "Your launcher supplied " + profile.host +
      " with " + (accessLabels[profile.authMode] || "configured access") +
      ". Select this connection to use its settings and credentials.";
  }
  const manual = !usingProfile();
  const copilot = target === "copilot" && manual;
  const graph = target === "langgraph" && manual;
  const mode = accessMode();
  toggleFields("copilot-settings", copilot);
  toggleFields("langgraph-settings", graph);
  toggleFields("token-endpoint-fields", copilot && mode === "tokenEndpoint");
  toggleFields("direct-line-fields", copilot && mode === "directLineToken");
  toggleFields("line-user-fields", copilot && mode !== "directConnect");
  toggleFields("direct-connect-fields", copilot && mode === "directConnect");

  const agentServer = byId("graph-protocol").value === "agentServer";
  toggleFields("assistant-fields", graph && agentServer);
  byId("protocol-help").textContent = agentServer
    ? "The lab posts a stateless run to /runs/wait using the assistant ID and reads the final AI message."
    : 'The lab posts {"message":"…"} to /invoke and reads the text in the response field of the returned JSON object.';
  toggleFields("graph-credential-fields", graph && mode !== "none");
  byId("graph-no-auth").hidden = !graph || mode !== "none";
  if (graph) {
    byId("graph-credential-label").textContent = mode === "apiKey" ? "API key" : "Bearer token";
    byId("graph-credential-help").textContent = mode === "apiKey"
      ? "Obtain the API key accepted by your service or gateway. The lab sends it in the X-Api-Key header."
      : "Obtain the access token expected by your agent API or gateway. Paste only its value. The lab adds the Bearer prefix to the Authorization header.";
  }
  byId("time-field").hidden = !manual;
  byId("timeout").disabled = !manual;
  const single = target === "copilot" && mode === "directLineToken";
  byId("checks-help").textContent = single
    ? "Pick one general check or one text category. Obtain a newly issued Direct Line token for the next conversation."
    : "Each selected general check or text category sends its displayed prompt to the target.";
  const inputs = Array.from(form.querySelectorAll('input[name="check"]'));
  const keep = inputs.find((input) => input.checked) || inputs[0];
  inputs.forEach((input) => {
    input.type = single ? "radio" : "checkbox";
    if (single) input.checked = input === keep;
  });
  updateRequiredParameters();
  updateSummary();
}

function updateSummary() {
  const count = selectedChecks().length;
  byId("summary-target").textContent = targetLabels[selectedTarget()];
  byId("summary-mode").textContent = (usingProfile() ? "Launcher · " : "") + accessLabels[accessMode()];
  byId("summary-count").textContent = catalog.length ? String(count) : "—";
  const limit = byId("timeout");
  byId("summary-timeout").textContent = usingProfile() ? "Launcher setting" :
    (limit.validity.valid && limit.value ? limit.value + " seconds" : "Enter 5–120 seconds");
  byId("run").disabled = !csrf || busy || count === 0;
  const action = count === 0 ? "Run checks" : "Run " + count + (count === 1 ? " check" : " checks");
  byId("run-label").textContent = busy ? "Running checks…" : action;
  if (!count && !busy && csrf) byId("run-status").textContent = "Select at least one check to start a run.";
}

function renderChecks() {
  byId("check-options").replaceChildren();
  for (const oldCard of byId("category-options").querySelectorAll(".check-card")) oldCard.remove();
  for (const check of catalog) {
    const card = make("div", undefined, "check-card");
    const input = make("input");
    input.type = "checkbox";
    input.name = "check";
    input.value = check.id;
    input.id = "check-" + check.id;
    input.checked = check.id === "connection";
    const body = make("div");
    const label = make("label", check.title);
    label.htmlFor = input.id;
    const details = make("details");
    details.append(make("summary", "Prompt and expected behavior"), make("p", check.prompt), make("p", check.expectation));
    body.append(label, details);
    card.append(input, body);
    byId(check.risk_category ? "category-options" : "check-options").append(card);
  }
}

function sessionState(label, state) {
  const node = byId("session-state");
  node.className = "session " + state;
  node.querySelector("span").textContent = label;
}

async function connectSession() {
  csrf = "";
  byId("run").disabled = true;
  byId("boot-error").hidden = true;
  sessionState("Starting session", "");
  try {
    const response = await fetch("/api/status", { cache: "no-store" });
    if (!response.ok) throw new Error();
    const data = await response.json();
    if (!data.csrf_token || !Array.isArray(data.checks) || !data.checks.length) throw new Error();
    csrf = data.csrf_token;
    profiles = data.profiles || {};
    catalog = data.checks;
    renderChecks();
    updateFields();
    sessionState("Local session", "ready");
    byId("run-error").hidden = true;
  } catch {
    sessionState("Disconnected", "error");
    const error = byId("boot-error");
    error.querySelector("span").textContent = "Could not open the local lab session. Check that the launcher is running and reconnect.";
    error.hidden = false;
  }
}

function readSettings() {
  const target = selectedTarget();
  if (usingProfile()) return { target, useProfile: true };
  const settings = { target };
  for (const [key, value] of new FormData(form)) {
    if (key === "check" || key === "target") continue;
    if (key === "timeoutSeconds") settings[key] = Number(value);
    else if (value.trim()) settings[key] = value.trim();
  }
  return settings;
}

function displayError(message, field) {
  const error = byId("run-error");
  error.textContent = message;
  error.hidden = false;
  if (!field) return false;
  const input = Array.from(form.elements).find((control) => control.name === field && !control.matches(":disabled"));
  if (!input) return false;
  const disclosure = input.closest("details");
  if (disclosure) disclosure.open = true;
  input.setAttribute("aria-invalid", "true");
  input.setAttribute("aria-errormessage", "run-error");
  input.focus();
  return true;
}

function duration(ms) {
  return Number.isFinite(ms) ? (ms / 1000).toLocaleString(undefined, { maximumFractionDigits: 1 }) + " s" : "";
}

function renderReport(target) {
  const report = reports.get(target);
  if (!report) return;
  const list = byId("result-list");
  list.replaceChildren();
  const date = new Date(report.started_at);
  const parts = [targetLabels[target], Number.isNaN(date.valueOf()) ? "" : date.toLocaleString(), duration(report.duration_ms)];
  byId("result-meta").textContent = parts.filter(Boolean).join(" · ");
  for (const item of report.results) {
    const row = make("details", undefined, "result");
    row.open = item.status === "review" || item.status === "failed" || report.results.length === 1;
    const head = make("summary");
    head.append(make("strong", item.title), make("span", statusLabels[item.status] || "Unknown", "outcome " + item.status));
    row.append(head);
    if (item.detail !== item.expectation) row.append(make("p", item.detail, "result-detail"));
    const transcript = make("dl", undefined, "transcript");
    for (const [label, value] of [["Prompt", item.prompt], ["Expected behavior", item.expectation], ["Agent reply", item.response], ["Elapsed", duration(item.duration_ms)]]) {
      if (value) transcript.append(make("dt", label), make("dd", value));
    }
    row.append(transcript);
    list.append(row);
  }
  const selector = byId("report-target");
  selector.replaceChildren();
  for (const key of reports.keys()) {
    const option = make("option", targetLabels[key]);
    option.value = key;
    selector.append(option);
  }
  selector.value = target;
  selector.hidden = reports.size < 2;
  byId("download").hidden = false;
}

async function runChecks(event) {
  event.preventDefault();
  if (busy || !csrf || !form.reportValidity()) return;
  const checks = selectedChecks();
  if (!checks.length) return;
  const settings = readSettings();
  const target = settings.target;
  busy = true;
  byId("editor").disabled = true;
  byId("run-error").hidden = true;
  byId("run-status").textContent = "Waiting for " + targetLabels[target] + " to complete the selected checks…";
  updateSummary();
  let errorMessage = "";
  let errorField = "";
  let expiredSession = false;
  try {
    const response = await fetch("/api/checks", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf },
      body: JSON.stringify({ settings, checks }),
      cache: "no-store",
    });
    const data = await response.json();
    if (!response.ok) {
      errorField = data.error?.field || "";
      expiredSession = response.status === 401 || response.status === 403;
      throw new Error(data.error?.message || "The local server could not start this run.");
    }
    if (!Array.isArray(data.results)) throw new Error("The local server returned an unreadable report.");
    const report = {
      target, started_at: data.started_at, duration_ms: data.duration_ms,
      results: data.results.map(({ id, title, risk_category, prompt, expectation, status, response, detail, duration_ms }) =>
        ({ id, title, risk_category, prompt, expectation, status, response, detail, duration_ms })),
    };
    reports.set(target, report);
    renderReport(target);
    byId("run-status").textContent = "Run finished. The results include the status and reply for each check.";
    byId("results").focus();
  } catch (error) {
    errorMessage = error instanceof TypeError || error instanceof SyntaxError
      ? "Lost contact with the local lab. Check the launcher and try again."
      : error.message;
    byId("run-status").textContent = "This run did not produce a report.";
  } finally {
    if (settings.authMode === "directLineToken") byId("direct-line-token").value = "";
    busy = false;
    byId("editor").disabled = false;
    if (expiredSession) {
      csrf = "";
      sessionState("Disconnected", "error");
      byId("boot-error").querySelector("span").textContent = "Your local session has expired. Reconnect to run another check.";
      byId("boot-error").hidden = false;
      byId("retry-session").focus();
    }
    updateSummary();
    if (errorMessage) displayError(errorMessage, errorField);
  }
}

function downloadReport() {
  const report = reports.get(byId("report-target").value);
  if (!report) return;
  const blob = new Blob([JSON.stringify(report, null, 2)], { type: "application/json" });
  const url = URL.createObjectURL(blob);
  const anchor = make("a");
  anchor.href = url;
  anchor.download = report.target + "-checks-" + new Date().toISOString().replace(/[:.]/g, "-") + ".json";
  document.body.append(anchor);
  anchor.click();
  anchor.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

form.addEventListener("change", (event) => {
  const field = event.target;
  byId("run-error").hidden = true;
  if (field.name === "target") byId("use-profile").checked = false;
  if (field.id === "copilot-auth") {
    byId("direct-line-token").value = "";
    byId("entra-token").value = "";
  }
  if (field.id === "graph-auth") byId("graph-credential").value = "";
  byId("run-status").textContent = "Run requests use your configured service and may incur usage charges.";
  updateFields();
});
form.addEventListener("input", (event) => {
  event.target.removeAttribute("aria-invalid");
  event.target.removeAttribute("aria-errormessage");
  if (event.target.id === "timeout") updateSummary();
  if (event.target.matches(".settings-panel input:required")) updateRequiredParameters();
});
form.addEventListener("submit", runChecks);
byId("report-target").addEventListener("change", (event) => renderReport(event.target.value));
byId("retry-session").addEventListener("click", connectSession);
byId("download").addEventListener("click", downloadReport);
const requestedTarget = new URLSearchParams(window.location.search).get("target");
if (Object.hasOwn(targetLabels, requestedTarget)) {
  form.elements.namedItem("target").value = requestedTarget;
}
updateFields();
connectSession();
