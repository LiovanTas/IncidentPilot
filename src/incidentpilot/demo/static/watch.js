/* IncidentPilot watch page. Plain JS, no dependencies beyond board.js.
 *
 * The server runs a simulated day and streams it one minute at a time. This file shows the
 * services as a departure board, lets the presenter break one, and then only reports what the
 * system worked out for itself. What was broken is kept in its own log lines, labelled YOU, so
 * the two are never confused. */

"use strict";

const METRIC_NAMES = {
  error_rate: "error rate", latency_p99_ms: "p99 latency", rps: "traffic", queue_depth: "queue depth",
};
const STATUS = {
  normal: ["NORMAL", "dim"], source: ["SOURCE", "amber"], affected: ["AFFECTED", "red"],
  learning: ["LEARNING", "dim"],
};

const watch = {
  faults: [], chosen: null, speed: 1, id: null, source: null,
  phase: "idle",      // learning | calm | broken | noticed | fixing | over
  rows: new Map(), minute: 0, focus: null, suspects: new Map(),
};

/* ---------------------------------------------------------------- formatting */

const clockText = (iso) => iso.slice(11, 16);           // the simulated clock is UTC throughout
const plain = (text) => text.replace(/error_rate|latency_p99_ms|queue_depth|rps/g, (m) => METRIC_NAMES[m]);
const minutes = (n) => { const r = Math.max(0, Math.round(n)); return `${r} minute${r === 1 ? "" : "s"}`; };
const list = (names) => names.length < 2 ? names.join("")
  : `${names.slice(0, -1).join(", ")} and ${names.at(-1)}`;

function reading(metric, value) {
  if (metric === "error_rate") {
    const p = value * 100;
    return p >= 10 ? p.toFixed(1) : p.toFixed(2);
  }
  if (value >= 100000) return `${Math.round(value / 1000)}K`;     // five cells, and never a cut-off number
  if (value >= 9999.5) return `${(value / 1000).toFixed(1)}K`;
  return Math.round(value).toLocaleString("en-US");
}

/* -------------------------------------------------------------------- set-up */

async function init() {
  $("sev").replaceWith(Object.assign(flap(4, { label: "" }), { id: "sev" }));
  $("clock").replaceWith(Object.assign(flap(5, { size: "sm", label: "00:00" }), { id: "clock" }));
  $("speed").addEventListener("change", (e) => { watch.speed = Number(e.target.value); start(); });
  $("act").addEventListener("click", act);
  try {
    watch.faults = (await (await fetch("/api/demo/watch")).json()).faults;
  } catch (err) {
    showError(`Could not reach the demo server: ${err.message}`);
    return;
  }
  // Deep link: /demo/watch?fault=cart&speed=3
  const params = new URLSearchParams(window.location.search);
  watch.chosen = watch.faults.find((f) => f.id === params.get("fault")) || watch.faults[0];
  if (["0.5", "1", "3"].includes(params.get("speed"))) {
    watch.speed = Number(params.get("speed"));
    $("speed").value = params.get("speed");
  }
  if (!watch.chosen) { showError("The synthetic benchmark is missing, so there is nothing to break."); return; }
  $("faults").replaceChildren(...watch.faults.map((f) => el("li", {},
    el("button", { type: "button", class: "incident", "data-id": f.id, onclick: () => choose(f) },
      el("span", { class: "incident-title", text: f.title }),
      el("span", { class: "incident-suite" }, "Stands in for ", el("b", { text: f.incident }))))));
  start();
}

function choose(fault) {
  watch.chosen = fault;
  start();
}

function showError(message) {
  $("error").textContent = message;
  $("error").hidden = false;
}

function setPhase(phase) {
  watch.phase = phase;
  const [label, note] = {
    learning: ["Learning…", ""],
    calm: ["Break it", watch.chosen.hook],
    breaking: ["Breaking…", ""],
    broken: ["Fix it", "Broken. Nobody has told the system."],
    noticed: ["Fix it", "It noticed by itself."],
    fixing: ["Recovering…", "Waiting for it to see that things are normal again."],
    over: ["Start again", ""],
  }[phase];
  $("act-label").textContent = label;
  $("act-note").textContent = note;
  $("act").disabled = ["learning", "breaking", "fixing"].includes(phase);
}

async function start() {
  if (watch.source) watch.source.close();
  Object.assign(watch, { rows: new Map(), minute: 0, focus: null, suspects: new Map(), id: null });
  document.querySelectorAll("#faults .incident").forEach((b) => {
    b.setAttribute("aria-current", b.dataset.id === watch.chosen.id ? "true" : "false");
  });
  $("error").hidden = true;
  $("headline").textContent = "Learning what normal looks like";
  $("sev").classList.remove("sev");
  setFlap($("sev"), "", { animate: false });
  $("meta").replaceChildren(el("span", { class: "chip", text: "Simulated metrics" }));
  $("story").textContent = "Watching a full day of ordinary traffic first: each service's level, its daily rhythm and how much it wobbles.";
  $("noticed").textContent = "—";
  $("rule").textContent = "—";
  $("steps").replaceChildren();
  $("service-rows").replaceChildren();
  $("suspect-rows").replaceChildren();
  $("suspects-table").hidden = true;
  $("suspects-empty").hidden = false;
  $("suspects-hint").textContent = "Nothing is wrong, so nothing is suspected.";
  $("suspects-sub").textContent = "Ranked as soon as something is noticed";
  setPhase("learning");
  try {
    const response = await fetch("/api/demo/watch", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ fault: watch.chosen.id, speed: watch.speed }),
    });
    if (!response.ok) throw new Error((await response.json()).detail || response.statusText);
    watch.id = (await response.json()).watch_id;
  } catch (err) {
    showError(`Could not start the watch: ${err.message}`);
    setPhase("over");
    return;
  }
  const source = new EventSource(`/api/demo/watch/${watch.id}/events`);
  watch.source = source;
  source.onmessage = (message) => { if (watch.source === source) handle(JSON.parse(message.data)); };
  source.onerror = () => {
    source.close();
    if (watch.source === source && watch.phase !== "over") {
      showError("The watch stopped. Start it again to carry on.");
      setPhase("over");
    }
  };
}

async function act() {
  if (watch.phase === "over") { start(); return; }
  const action = watch.phase === "calm" ? "break" : "fix";
  setPhase(action === "break" ? "breaking" : "fixing");
  try {
    const response = await fetch(`/api/demo/watch/${watch.id}/${action}`, { method: "POST" });
    if (!response.ok) throw new Error((await response.json()).detail || response.statusText);
  } catch (err) {
    showError(`Could not ${action} it: ${err.message}`);
    setPhase("over");
  }
}

/* -------------------------------------------------------------------- events */

function handle(event) {
  if (event.now && event.type !== "learning") setFlap($("clock"), clockText(event.now));
  const on = {
    start: onStart, learning: onLearning, tick: onTick, broken: onBroken, rule: onRule,
    incident: onIncident, suspects: onSuspects, fixed: onFixed, answer: onAnswer,
    error: (e) => { showError(e.message); setPhase("over"); },
    end: () => { watch.source.close(); setPhase("over"); },
  }[event.type];
  if (on) on(event);
}

function onStart(event) {
  $("service-rows").replaceChildren(...event.services.map((name, i) => {
    const row = { index: i, status: null, cells: {}, shownAt: 0 };
    const tr = el("tr", {}, el("th", { scope: "row", text: name }));
    event.metrics.forEach((metric) => {
      row.cells[metric] = flap(5, { size: "sm", label: "" });
      tr.append(el("td", { "data-label": METRIC_NAMES[metric] }, row.cells[metric]));
    });
    row.lamp = el("span", { class: "lamp-slot" });
    row.state = flap(8, { size: "sm", label: "Learning", tone: "dim" });
    tr.append(el("td", { class: "state" }, row.lamp, row.state));
    row.tr = tr;
    watch.rows.set(name, row);
    return tr;
  }));
  watch.rows.forEach((row) => setStatus(row, "learning"));
}

function onLearning(event) {
  setFlap($("clock"), clockText(event.now), { animate: false });
  $("act-note").textContent = `Hour ${Math.floor(event.done / 60)} of ${event.of / 60}`;
}

function setStatus(row, status) {
  if (row.status === status) return;
  row.status = status;
  const [text, tone] = STATUS[status];
  setFlap(row.state, text, { tone });
  row.tr.className = status;
  row.lamp.replaceChildren(...(status === "source" ? [el("span", { class: "lamp", "aria-hidden": "true" })] : []));
}

function onTick(event) {
  watch.minute += 1;
  if (watch.phase === "learning") {
    setPhase("calm");
    calm();
    log(event.now, "Ready", "A day of history learned. Every service has its own idea of normal.");
  }
  watch.rows.forEach((row, name) => {
    const status = event.status[name] || "normal";
    // A board where everything flips every second can't be read, so healthy rows take turns.
    // A row in trouble keeps up with the clock, but holds each reading long enough to read.
    const held = performance.now() - row.shownAt > 950;
    if (row.status !== status || watch.minute === 1 || (status === "normal" ? (watch.minute + row.index) % 6 === 0 : held)) {
      row.shownAt = performance.now();
      Object.entries(event.values[name]).forEach(([metric, value]) => {
        setFlap(row.cells[metric], reading(metric, value).padStart(5), { chars: "0123456789" });
      });
    }
    setStatus(row, status);
  });
}

function calm() {
  $("headline").textContent = `All ${watch.rows.size} services normal`;
  $("sev").classList.remove("sev");
  setFlap($("sev"), " OK ");
  $("story").textContent = "Each one is compared with its own past. Press the button and see how long it takes to notice.";
}

function onBroken(event) {
  setPhase("broken");
  $("rule").textContent = "Not yet";
  $("noticed").textContent = "Not yet";
  log(event.now, "You · broke it", event.ramp_minutes
    ? `${event.service}, slowly, over ${minutes(event.ramp_minutes)}.` : `${event.service}, all at once.`, "you");
}

function onRule(event) {
  const what = `${event.service} ${METRIC_NAMES[event.metric]} has been over the line for 5 minutes.`;
  if (typeof event.after === "number" && $("rule").textContent === "Not yet") {
    $("rule").textContent = `${Math.round(event.after) + 1} min`;
    log(event.now, "Fixed rule fires", what);
  } else if (typeof event.after !== "number") {
    log(event.now, "Fixed rule fires", `${what} Nothing was broken.`);
  }
}

function onIncident(event) {
  const incident = event.incident;
  if (typeof event.after === "number") {
    $("noticed").textContent = `${Math.round(event.after)} min`;
    if (watch.phase === "broken") setPhase("noticed");
  }
  event.new.forEach((entry) => log(entry.at, ...headed(entry.what)));
  if (event.ours || !watch.focus || watch.focus === incident.id) {
    if (event.ours || watch.phase !== "noticed") focusOn(event);
  }
}

/* The desk writes one line per change. Split it into the board's heading and detail. */
function headed(what) {
  const text = plain(what);
  const known = [
    [/^Opened by \S+ (.*)$/, "Noticed"], [/^Investigating: (.*)$/, "Looks for a cause"],
    [/^Verdict: (.*?)(?:, \d+% confident)?$/, "Verdict"], [/^(Now pointing at .*)$/, "Changed source"],
    [/^Resolved: (.*)$/, "Over"], [/^Reopened: (.*)$/, "Back again"],
    [/^(\S+ joined: .*)$/, "Same incident"],
  ].find(([pattern]) => pattern.test(text));
  if (!known) return ["Update", text];
  const detail = text.match(known[0])[1].replace(/^(\S+) joined: \1 /, "$1 joined: ");
  return [known[1], /^[a-z]+-|^\d/.test(detail) ? `${detail}.` : `${detail.charAt(0).toUpperCase()}${detail.slice(1)}.`];
}

function focusOn({ incident, onset, ours }) {
  watch.focus = incident.id;
  if (incident.status === "resolved") {
    $("headline").textContent = ours ? "Back to normal" : `All ${watch.rows.size} services normal`;
    $("sev").classList.remove("sev");
    setFlap($("sev"), " OK ");
    $("story").textContent = `The incident on ${incident.service} closed itself once its metrics had settled.`;
    return;
  }
  $("headline").textContent = plain(incident.title);
  $("sev").classList.add("sev");
  setFlap($("sev"), incident.severity.toUpperCase());
  const others = incident.services.filter((s) => s !== incident.service);
  const bits = [];
  if (onset) {
    bits.push(onset.range_minutes <= 2 ? `Began at ${clockText(onset.at)}.`
      : `Began around ${clockText(onset.at)}, somewhere between ${clockText(onset.earliest)} and ${clockText(onset.latest)}.`);
  }
  if (others.length) {
    bits.push(`${list(others)} ${others.length > 1 ? "are" : "is"} failing too, but ${incident.service} is the one ${
      others.length > 1 ? "they" : "it"} depend${others.length > 1 ? "" : "s"} on. ${
      others.length > 1 ? `One incident, not ${others.length + 1}.` : "Both are one incident."}`);
  }
  $("story").textContent = bits.join(" ");
}

function onFixed(event) {
  log(event.now, "You · fixed it", `${event.service} is back to its old self.`, "you");
}

/* ------------------------------------------------------------------ suspects */

function percent(p) { return p < 0.01 ? "<1%" : `${Math.round(p * 100)}%`; }

function onSuspects(event) {
  if (!event.ours && watch.phase === "noticed") return;
  const none = event.none_probability;
  const rows = event.candidates.map((c) => ({
    sha: c.sha, subject: c.subject, chance: c.score,
    why: c.rationale || [],
  }));
  if (typeof none === "number") {
    const at = rows.findIndex((r) => r.chance < none);
    rows.splice(at < 0 ? rows.length : at, 0,
      { sha: null, subject: "No commit did this", chance: none, why: ["something outside the code"] });
  }
  $("suspects-empty").hidden = true;
  $("suspects-table").hidden = false;
  $("suspects-sub").textContent = `${event.candidates.length} of ${event.considered} commits from the ${Math.round(event.lookback_hours)} hours before it began`;
  watch.suspects = new Map();
  let rank = 0;
  $("suspect-rows").replaceChildren(...rows.map((r) => {
    if (r.sha) rank += 1;
    const num = flap(2, { label: "" });
    const commit = flap(7, { label: "" });
    const chance = flap(4, { label: "" });
    const why = el("div", { class: "change-meta why" }, r.why.filter(Boolean).slice(0, 3).join(" · "));
    const tr = el("tr", { class: r.sha ? "row" : "row none" },
      el("td", { class: "num" }, num), el("td", { class: "commit" }, commit),
      el("td", { class: "change" }, el("span", { class: "change-text", title: r.subject, text: r.subject }), why),
      el("td", { class: "status" }, chance));
    watch.suspects.set(r.sha, { tr, why });
    setFlap(num, r.sha ? String(rank).padStart(2, "0") : "");
    setFlap(commit, r.sha ? shortSha(r.sha) : "");
    setFlap(chance, percent(r.chance).padStart(4));
    return tr;
  }));
}

/* ------------------------------------------------------------------- the end */

function onAnswer(event) {
  const row = watch.suspects.get(event.sha || null);
  if (row) {
    row.tr.classList.add("identified");
    row.why.prepend(el("span", { class: "tag outside", text: "The real cause" }), " ");
  }
  let text;
  if (!event.noticed) text = "It was fixed before there was enough evidence to notice.";
  else if (!event.sha) {
    text = `${event.cause} No commit was to blame, and the board ${
      row && row.tr === $("suspect-rows").firstElementChild ? "said that was likeliest." : "should have put that first."}`;
  } else if (event.rank) text = `${shortSha(event.sha)}, ${event.subject}. The ranker had it at number ${event.rank}.`;
  else text = `${shortSha(event.sha)}, ${event.subject}. The ranker missed it.`;
  log(event.now, "Known answer", text);
  $("story").textContent = `Known answer, from ${event.incident}: ${text}`;
}

function log(at, action, detail, kind = "system") {
  const time = flap(5, { size: "sm", label: clockText(at) });
  setFlap(time, clockText(at), { animate: false });
  const node = el("li", { class: `step ${kind}` }, time,
    el("div", {}, el("div", { class: "step-action", text: action }),
      el("div", { class: "step-detail", text: detail })));
  $("steps").append(node);
  $("steps").scrollTop = $("steps").scrollHeight;     // the log only: the page must not move
}

document.addEventListener("DOMContentLoaded", init);
