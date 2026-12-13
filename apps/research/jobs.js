"use strict";

const $ = (id) => document.getElementById(id);
const stateNames = { queued: "Queued", running: "Running", completed: "Completed", failed: "Failed" };
const checkpointStates = {
  running: "Checkpoint in progress",
  success: "Checkpoint current",
  unchanged: "Existing checkpoint verified",
  failed: "Latest checkpoint failed",
  overdue: "Checkpoint overdue",
  interrupted: "Checkpoint interrupted",
  unavailable: "Checkpoint status unavailable",
};
let cursor = null;
let nextCursor = null;
let requesting = false;

function element(tag, value) {
  const node = document.createElement(tag);
  node.textContent = value;
  return node;
}

function setMetrics(queue) {
  $("queue-metrics").replaceChildren();
  for (const [label, value] of [
    ["Worker", queue.worker_lock_held ? "Running" : "Stopped"],
    ["Queued", queue.queued_deliveries],
    ["Pending", queue.pending_deliveries],
    ["Saved jobs", queue.job_records],
  ]) {
    const metric = document.createElement("div");
    metric.append(element("dt", label), element("dd", value));
    $("queue-metrics").append(metric);
  }
  const interrupted = !queue.worker_lock_held && queue.pending_deliveries > 0;
  $("queue-notice").textContent = interrupted
    ? "The worker is stopped with pending deliveries. Start it to resume processing."
    : "";
  $("queue-notice").hidden = !interrupted;
}

function setJobs(jobs) {
  $("jobs").replaceChildren();
  for (const job of jobs) {
    const row = document.createElement("tr");
    const id = element("th", job.id);
    id.scope = "row";
    const state = document.createElement("td");
    const badge = element("span", stateNames[job.state] ?? job.state);
    badge.className = "badge";
    badge.dataset.state = job.state;
    state.append(badge);
    const result = element("td", job.cases == null ? (job.error ?? "—") : job.cases + " cases");
    if (job.report) {
      const path = element("span", job.report);
      path.className = "job-note";
      result.append(path);
    }
    row.append(id, state, element("td", job.queued_at.replace("T", " ").slice(0, 19)),
      element("td", job.attempts), result);
    $("jobs").append(row);
  }
}

function setCheckpoint(checkpoint) {
  const status = $("checkpoint-status");
  if (!checkpoint || checkpoint.state === "unrecorded") {
    status.hidden = true;
    return;
  }
  const last = checkpoint.last_success_at;
  const detail = last ? "Last successful checkpoint " + last.replace("T", " ").slice(0, 19) + " UTC"
    : "No successful checkpoint recorded";
  const verified = checkpoint.last_verified_at
    ? " · Verified " + checkpoint.last_verified_at.replace("T", " ").slice(0, 19) + " UTC" : "";
  status.textContent = checkpointStates[checkpoint.state] + verified + " · " + detail;
  status.className = ["failed", "overdue", "interrupted", "unavailable"].includes(checkpoint.state)
    ? "notice" : "footnote";
  status.hidden = false;
}

async function load(page) {
  if (requesting) return;
  requesting = true;
  for (const id of ["refresh", "state", "first", "next"]) $(id).disabled = true;
  $("load-status").textContent = "Loading jobs…";
  setCheckpoint(null);
  try {
    const params = new URLSearchParams();
    if (page) params.set("cursor", page);
    if ($("state").value) params.set("state", $("state").value);
    const response = await fetch("/api/jobs?" + params, { cache: "no-store" });
    const payload = await response.json();
    setCheckpoint(payload.checkpoint);
    if (!response.ok) throw new Error(payload.error ?? "Job view unavailable.");
    cursor = page;
    nextCursor = payload.next_cursor;
    setMetrics(payload.queue);
    setJobs(payload.jobs);
    $("load-status").textContent = payload.jobs.length
      ? payload.jobs.length + (payload.jobs.length === 1 ? " job on this page." : " jobs on this page.")
      : (nextCursor ? "No matches on this page. More jobs may appear on the next page." : "No jobs match.");
    $("jobs-panel").hidden = false;
  } catch (error) {
    $("load-status").textContent = error.message;
    $("jobs-panel").hidden = true;
    cursor = null;
    nextCursor = null;
  } finally {
    $("refresh").disabled = false;
    $("state").disabled = false;
    $("first").disabled = cursor === null;
    $("next").disabled = nextCursor === null;
    requesting = false;
  }
}
$("refresh").addEventListener("click", () => load(null));
$("state").addEventListener("change", () => load(null));
$("first").addEventListener("click", () => load(null));
$("next").addEventListener("click", () => load(nextCursor));
load(null);
