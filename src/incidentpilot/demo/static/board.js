/* What the two demo pages share: small DOM helpers and the split-flap display. Loaded
 * before demo.js and watch.js. Plain JS, no dependencies. */

"use strict";

const $ = (id) => document.getElementById(id);
const REDUCED = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
const FLAP_CHARS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789";

/* ------------------------------------------------------------------ helpers */

function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs)) {
    if (value === null || value === undefined || value === false) continue;
    if (key === "class") node.className = value;
    else if (key === "text") node.textContent = value;
    else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else node.setAttribute(key, value === true ? "" : value);
  }
  for (const child of children.flat()) {
    if (child === null || child === undefined || child === false) continue;
    node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return node;
}

function escapeHtml(text) {
  return String(text).replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  })[c]);
}

function svgIcon(kind) {
  const paths = {
    check: '<path d="M3 9.5l4 4 8-9" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="square"/>',
    cross: '<path d="M4 4l10 10M14 4L4 14" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="square"/>',
    dash: '<path d="M4 9h10" fill="none" stroke="currentColor" stroke-width="2.4"/>',
  };
  const span = document.createElement("span");
  span.innerHTML = `<svg viewBox="0 0 18 18" aria-hidden="true">${paths[kind]}</svg>`;
  return span.firstChild;
}

function mmss(seconds) {
  const s = Math.max(0, Math.floor(seconds));
  return `${String(Math.floor(s / 60)).padStart(2, "0")}:${String(s % 60).padStart(2, "0")}`;
}

function sameCommit(a, b) {
  if (!a || !b) return false;
  const n = Math.min(a.length, b.length, 40);
  return n >= 7 && a.slice(0, n).toLowerCase() === b.slice(0, n).toLowerCase();
}

function shortSha(sha) { return (sha || "").slice(0, 7); }

function formatWhen(iso) {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "";
  return d.toLocaleString("en-GB", {
    day: "numeric", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit",
    timeZone: "UTC",
  }) + " UTC";
}

function formatDay(iso) {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "";
  return d.toLocaleDateString("en-GB", { day: "numeric", month: "short", year: "numeric" });
}

function ago(fromIso, toIso) {
  const ms = new Date(toIso) - new Date(fromIso);
  if (Number.isNaN(ms)) return "";
  if (ms < 0) return "landed after the alert";
  const minutes = Math.round(ms / 60000);
  if (minutes < 60) return `landed ${minutes}m before`;
  const hours = Math.floor(minutes / 60);
  const rest = minutes % 60;
  if (hours < 48) return `landed ${hours}h${rest ? ` ${rest}m` : ""} before`;
  return `landed ${Math.round(hours / 24)} days before`;
}

/* -------------------------------------------------------------------- flaps */

function flap(cells, { size = "", tone = "", label = "" } = {}) {
  const node = el("span", { class: ["flap", size, tone].filter(Boolean).join(" "),
                            role: "img", "aria-label": label });
  for (let i = 0; i < cells; i += 1) {
    node.append(el("span", { class: "cell", "aria-hidden": "true" },
                   el("span", { class: "ch", text: " " })));
  }
  return node;
}

/* Set a flap display's text. Each character that changes cycles through a couple of
 * random characters first, staggered left to right: the board's signature move. */
function setFlap(node, text, { animate = true, tone, chars = FLAP_CHARS } = {}) {
  const cells = node.querySelectorAll(".ch");
  const padded = String(text).toUpperCase().padEnd(cells.length).slice(0, cells.length);
  node.setAttribute("aria-label", String(text).trim());
  if (tone !== undefined) {
    node.classList.remove("amber", "red", "dim");
    if (tone) node.classList.add(tone);
  }
  cells.forEach((ch, i) => {
    const target = padded[i] === " " ? " " : padded[i];
    if (ch.dataset.target === target && ch.textContent === target) return;
    ch.dataset.target = target;
    const token = (ch._token || 0) + 1;
    ch._token = token;
    if (!animate || REDUCED) { ch.textContent = target; return; }
    const spins = 1 + (i % 3 === 0 ? 2 : 1);
    let k = 0;
    const tick = () => {
      if (ch._token !== token) return;
      k += 1;
      ch.textContent = k > spins ? target
        : chars[Math.floor(Math.random() * chars.length)];
      ch.classList.remove("tick");
      void ch.offsetWidth;
      ch.classList.add("tick");
      if (k <= spins) setTimeout(tick, 75);
    };
    setTimeout(tick, i * 22);
  });
}
