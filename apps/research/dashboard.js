"use strict";

const $ = (id) => document.getElementById(id);
const states = { ready: "Complete capture", partial: "Partial capture", pending: "Awaiting replay", unavailable: "Replay unavailable" };
const modes = {
  join: "Join best prices",
  independent: "Independent inventory",
  shared: "Shared inventory",
  offers: "YES offers only",
  short_queue: "Shortest queue",
  reduce_shared: "Reduce with shared skew",
  reduce_join: "Reduce at best price",
};
const stresses = {
  base: "Base · strict queues",
  price_levels: "Price-level queues",
  slow: "Slower placement · double queue",
  higher_fee: "Higher maker fees",
};
let runs = [];
let selectedLabel;

function element(tag, value) {
  const node = document.createElement(tag);
  node.textContent = value;
  return node;
}

function decimal(value, digits = 2) {
  return value == null ? "—" : Number(value).toLocaleString("en-US", { maximumFractionDigits: digits });
}

function paintCases(run) {
  $("cases").replaceChildren();
  for (const row of run.cases.filter(({ stress }) => stress === $("stress").value)) {
    const tr = document.createElement("tr");
    const label = element("th", Object.hasOwn(modes, row.mode) ? modes[row.mode] : row.mode);
    label.scope = "row";
    const mark = row.markout == null ? "—" : decimal(Number(row.markout) * 100);
    const markout = element("td", mark);
    markout.title = decimal(row.marked_contracts) + " contracts measured";
    const profit = element("td", decimal(row.settled_pnl, 4));
    profit.className = Number(row.settled_pnl) < 0 ? "loss" : Number(row.settled_pnl) > 0 ? "gain" : "";
    tr.append(label, element("td", decimal(row.contracts)), element("td", decimal(row.peak_exposure)),
      element("td", decimal(row.absolute_contract_seconds, 1)), markout, profit,
      element("td", decimal(row.break_even_credit_cents_per_contract, 3)));
    $("cases").append(tr);
  }
}

function paint() {
  const run = runs.find(({ label }) => label === selectedLabel);
  $("detail").hidden = !run;
  $("recordings").replaceChildren(...runs.map((item) => {
    const button = element("button", "");
    button.type = "button";
    button.setAttribute("aria-current", String(item === run));
    const badge = element("span", states[item.state]);
    badge.className = "badge";
    badge.dataset.state = item.state;
    button.append(element("span", item.label), badge);
    button.addEventListener("click", () => {
      selectedLabel = item.label;
      paint();
      $("recordings").querySelector('[aria-current="true"]').focus();
    });
    return button;
  }));
  if (!run) return;
  $("run-title").textContent = run.label;
  $("event").textContent = run.event ? run.event + " · " + run.started_at.replace("T", " ").slice(0, 19) + " UTC" : "";
  $("run-status").textContent = states[run.state];
  $("run-status").dataset.state = run.state;
  $("metrics").replaceChildren();
  $("results").hidden = !run.cases;
  const notes = [];
  if (run.state === "pending") notes.push("The configured replay summary has not been written yet.");
  if (run.state === "unavailable") notes.push("The configured replay summary could not be read.");
  if (run.state === "partial") notes.push("The capture stopped early. Treat these results as diagnostic.");
  if (run.settlement === "mismatch") notes.push("The configured settlement score could not be verified against this replay.");
  if (run.settlement === "pending") notes.push("Awaiting a settlement score.");
  $("notice").textContent = notes.join(" ");
  $("notice").hidden = notes.length === 0;
  if (!run.cases) return;

  for (const [label, value] of [
    ["Usable book pairs", run.usable_pairs + " / " + run.rounds],
    ["Public prints", decimal(run.prints, 0)],
    ["Late prints excluded", decimal(run.late_excluded, 0)],
    ["Settlement winner", run.winner?.slice(run.event.length + 1) ?? "Unscored"],
  ]) {
    const metric = document.createElement("div");
    metric.append(element("dt", label), element("dd", value));
    $("metrics").append(metric);
  }
  $("quality").replaceChildren(...run.quality.map((q) => element("li",
    q.ticker + " · " + q.attempted + " attempts · " + q.failed + " failed · " + q.missing + " unattempted")));
  $("fingerprint").textContent = "Replay SHA-256 " + run.fingerprint;
  $("outcome").textContent = run.outcome_sha256 ? "Outcome SHA-256 " + run.outcome_sha256 : "";

  const previous = $("stress").value;
  $("stress").replaceChildren(...[...new Set(run.cases.map(({ stress }) => stress))].map((stress) => {
    const option = element("option", Object.hasOwn(stresses, stress) ? stresses[stress] : stress);
    option.value = stress;
    return option;
  }));
  if ([...$("stress").options].some(({ value }) => previous === value)) $("stress").value = previous;
  paintCases(run);
}

async function refresh() {
  $("refresh").disabled = true;
  try {
    const response = await fetch("/api/runs", { cache: "no-store" });
    const payload = await response.json();
    if (!response.ok) throw new Error(payload.error ?? "Could not load recordings");
    runs = payload.runs;
    if (!runs.some(({ label }) => label === selectedLabel)) selectedLabel = runs[0]?.label;
    $("load-status").textContent = runs.length ? "" : "No recordings configured.";
  } catch (error) {
    runs = [];
    $("load-status").textContent = error.message;
  } finally {
    paint();
    $("refresh").disabled = false;
  }
}
$("refresh").addEventListener("click", refresh);
$("stress").addEventListener("change", () => paintCases(runs.find(({ label }) => label === selectedLabel)));
refresh();
