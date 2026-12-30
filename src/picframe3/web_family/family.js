/* The family page — what is on the frame, and the library.  No framework, no
   external requests.  Everything it can ask for is in control/family.py. */
"use strict";

const $ = (sel) => document.querySelector(sel);
async function api(path, options) {
  const res = await fetch(path, options);
  if (!res.ok) {
    const reply = await res.json().catch(() => ({}));
    throw new Error(typeof reply.detail === "string" ? reply.detail
      : `The frame answered ${res.status}.`);
  }
  return res.json();
}

let toastTimer = null;
function toast(text) {
  $("#toast").textContent = text;
  $("#toast").classList.add("on");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => $("#toast").classList.remove("on"), 3000);
}

/* ---------------------------------------------------------------- tabs */
document.querySelectorAll(".tab").forEach((tab) => {
  tab.onclick = () => {
    document.querySelectorAll(".tab").forEach((t) => {
      t.classList.toggle("is-active", t === tab);
      if (t === tab) t.setAttribute("aria-current", "page");
      else t.removeAttribute("aria-current");
    });
    document.querySelectorAll(".view").forEach((v) =>
      v.classList.toggle("is-active", v.id === `view-${tab.dataset.view}`));
    if (tab.dataset.view === "library") { loadUploadInfo(); loadFolders(); loadLibrary(); }
    else refreshNow();
  };
});

/* --------------------------------------------------------- now showing */
/* Asked for every few seconds rather than streamed: a stream holds one of the
   frame's connections for as long as a phone has the page open.  A phone in a
   pocket asks for nothing. */
const POLL_MS = 4000;
let nowKey = null;
let canControl = false;

function drawNow(now) {
  $("#live").classList.add("on");
  $("#brand-name").textContent = now.name || "Picture Frame";
  document.title = now.name || "Picture Frame";
  $("#pause").textContent = now.paused ? "Resume" : "Pause";
  $("#screen-off").hidden = now.display_on;
  $("#controls").hidden = !now.controls;
  if (now.controls !== canControl) {
    canControl = now.controls;
    $("#tap-hint").hidden = !canControl;
    document.querySelectorAll("#grid .card").forEach((c) => (c.disabled = !canControl));
  }
  const cur = now.current;
  const img = $("#preview");
  const key = cur ? `${cur.id}:${cur.v}` : null;
  $("#preview-empty").hidden = !!cur;
  if (!cur) img.hidden = true;
  if (key !== nowKey) {
    nowKey = key;
    if (cur) {
      img.src = `/api/now/picture?v=${encodeURIComponent(key)}`;
      img.hidden = false;
    }
  }
  $("#title").textContent = cur ? cur.title : "—";
  $("#caption").textContent = cur ? cur.caption : "";
  const bits = [];
  if (cur && cur.taken_at) bits.push(new Date(cur.taken_at * 1000).toLocaleDateString(undefined,
    { day: "numeric", month: "long", year: "numeric" }));
  if (cur && cur.location) bits.push(cur.location);
  $("#subtitle").textContent = bits.join("  ·  ");
}
async function refreshNow() {
  try { drawNow(await api("/api/now")); }
  catch { $("#live").classList.remove("on"); }
}
$("#preview").onload = (e) => {
  const { naturalWidth: w, naturalHeight: h } = e.target;
  if (w && h) e.target.closest(".stage").style.setProperty("--ar", (w / h).toFixed(4));
};
$("#preview").onerror = () => { $("#preview").hidden = true; };
setInterval(() => { if (!document.hidden) refreshNow(); }, POLL_MS);
document.addEventListener("visibilitychange", () => { if (!document.hidden) refreshNow(); });

async function press(button) {
  try {
    await api(`/api/control/${button}`, { method: "POST" });
    setTimeout(refreshNow, 600);
  } catch (err) { toast(err.message); }
}
$("#prev").onclick = () => press("previous");
$("#next").onclick = () => press("next");
$("#pause").onclick = () => press("toggle_pause");

/* ------------------------------------------------------------- library */
const PAGE = 60;
let offset = 0;
let loadCount = 0;       // a slow answer to an old search must not be drawn

async function loadLibrary(more) {
  const mine = ++loadCount;
  if (more !== true) offset = 0;
  const q = $("#search").value.trim();
  const params = new URLSearchParams({ limit: PAGE, offset, q, folder: $("#folder").value });
  let photos;
  try { photos = await api(`/api/photos?${params}`); }
  catch (err) { toast(err.message); return; }
  if (mine !== loadCount) return;
  const grid = $("#grid");
  if (offset === 0) grid.replaceChildren();
  offset += photos.length;
  for (const p of photos) grid.appendChild(card(p));
  $("#grid-empty").hidden = offset > 0;
  // A search answers with one page and no more.
  $("#more").hidden = q !== "" || photos.length < PAGE;
}
function card(p) {
  const el = document.createElement("button");
  el.type = "button";
  el.className = "card";
  el.disabled = !canControl;
  const img = document.createElement("img");
  img.loading = "lazy";
  img.alt = "";
  img.onload = () => img.classList.add("ready");
  img.src = `/api/photo/${p.id}/thumb?v=${p.v}`;
  const name = document.createElement("span");
  name.className = "name";
  name.textContent = p.title;
  el.append(img, name);
  if (p.is_video) {
    const badge = document.createElement("span");
    badge.className = "badge";
    badge.textContent = "video";
    el.append(badge);
  }
  el.onclick = async () => {
    try {
      await api(`/api/photo/${p.id}/show`, { method: "POST" });
      toast("Showing it on the frame");
      setTimeout(refreshNow, 600);
    } catch (err) { toast(err.message); }
  };
  return el;
}
async function loadFolders() {
  let rows;
  try { rows = await api("/api/folders"); } catch { return; }
  const select = $("#folder");
  const chosen = select.value;
  select.replaceChildren(new Option("All folders", ""),
    ...rows.map((f) => new Option(`${f.name} (${f.count})`, f.name)));
  if (rows.some((f) => f.name === chosen)) select.value = chosen;
}
let searchTimer = null;
$("#search").oninput = () => {
  clearTimeout(searchTimer);
  searchTimer = setTimeout(loadLibrary, 300);
};
$("#folder").onchange = () => loadLibrary();
$("#more").onclick = () => loadLibrary(true);

/* -------------------------------------------------------------- upload */
/* One request per file, as on the main page: each has its own progress, and
   one that is refused does not stop the rest.  The frame has the last word on
   what is a picture, and leaves out what it has already. */
const PARALLEL = 2;
let info = null;
let queue = [];
const active = new Set();
const totals = { saved: 0, duplicate: 0, refused: 0, all: 0 };

async function loadUploadInfo() {
  try { info = await api("/api/upload"); } catch { return; }
  $("#upload-on").hidden = !info.enabled;
  $("#upload-off").hidden = info.enabled;
  $("#add-note").textContent = `${info.videos ? "Photos and videos" : "Photos"}, up to ` +
    `${info.max_file_mb} MB each. Keep this page open until they are sent.`;
  $("#file-input").accept = "image/*," + (info.videos ? "video/*," : "") + ".heic,.heif,.avif";
}
$("#pick").onclick = () => $("#file-input").click();
$("#file-input").onchange = (e) => {
  for (const file of e.target.files) {
    totals.all++;
    const item = { file, row: uploadRow(file), xhr: null };
    const dot = file.name.lastIndexOf(".");
    const ext = dot < 0 ? "" : file.name.slice(dot).toLowerCase();
    if (!info.extensions.includes(ext)) settle(item, "refused", "The frame cannot show this kind of file.");
    else if (!file.size) settle(item, "refused", "The file is empty.");
    else if (file.size > info.max_file_mb * 1048576)
      settle(item, "refused", `Larger than the ${info.max_file_mb} MB the frame takes.`);
    else queue.push(item);
  }
  e.target.value = "";
  $("#uplist").hidden = false;
  pump();
};
function uploadRow(file) {
  const li = document.createElement("li");
  li.innerHTML = '<span class="up-name"></span><span class="up-size"></span>' +
    '<span class="up-state">Waiting</span><span class="up-bar"><i></i></span>';
  li.querySelector(".up-name").textContent = file.name;
  $("#upitems").appendChild(li);
  return li;
}
function settle(item, kind, text) {
  totals[kind]++;
  item.row.className = kind === "refused" ? "is-refused" : "is-done";
  item.row.querySelector(".up-state").textContent = text;
  if (kind !== "refused") setTimeout(() => item.row.remove(), 2000);
}
function send(item) {
  const xhr = new XMLHttpRequest();
  item.xhr = xhr;
  active.add(item);
  const state = item.row.querySelector(".up-state");
  const bar = item.row.querySelector(".up-bar i");
  xhr.open("PUT", `/api/upload?${new URLSearchParams({ name: item.file.name })}`);
  xhr.upload.onprogress = (e) => {
    if (!e.lengthComputable) return;
    const pct = Math.round((100 * e.loaded) / e.total);
    bar.style.width = `${pct}%`;
    state.textContent = pct < 100 ? `${pct}%` : "Saving…";
  };
  const done = (kind, text) => { active.delete(item); settle(item, kind, text); pump(); };
  xhr.onload = () => {
    let reply = {};
    try { reply = JSON.parse(xhr.responseText); } catch { /* not JSON */ }
    if (xhr.status === 200 && reply.status === "saved") done("saved", "On the frame");
    else if (xhr.status === 200) done("duplicate", "Already on the frame");
    else done("refused", typeof reply.detail === "string" ? reply.detail
      : `The frame answered ${xhr.status}.`);
  };
  xhr.onerror = () => done("refused", "The connection to the frame was lost.");
  xhr.onabort = () => done("refused", "Stopped.");
  xhr.send(item.file);
}
function pump() {
  while (active.size < PARALLEL && queue.length) send(queue.shift());
  const busy = active.size > 0;
  const finished = totals.saved + totals.duplicate + totals.refused;
  const parts = [];
  if (busy) parts.push(`Sending ${Math.min(finished + 1, totals.all)} of ${totals.all}`);
  if (totals.saved) parts.push(`${totals.saved} added`);
  if (totals.duplicate) parts.push(`${totals.duplicate} already there`);
  if (totals.refused) parts.push(`${totals.refused} not used`);
  $("#upsummary").textContent = parts.join(" · ");
  $("#upstop").hidden = !busy;
  $("#upclear").hidden = busy;
  // The frame needs a moment to index what arrived.
  if (!busy && totals.saved) setTimeout(() => { loadFolders(); loadLibrary(); }, 4000);
}
$("#upstop").onclick = () => {
  const waiting = queue;
  queue = [];
  waiting.forEach((item) => settle(item, "refused", "Stopped."));
  [...active].forEach((item) => item.xhr.abort());
};
$("#upclear").onclick = () => {
  $("#upitems").replaceChildren();
  $("#uplist").hidden = true;
  Object.assign(totals, { saved: 0, duplicate: 0, refused: 0, all: 0 });
};
window.addEventListener("beforeunload", (e) => {
  if (active.size) { e.preventDefault(); e.returnValue = ""; }
});

refreshNow();
