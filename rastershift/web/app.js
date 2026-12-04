"use strict";

const $ = (id) => document.getElementById(id);
const state = { files: [], infos: {}, outDir: null, plans: [], running: false };

async function api(path, body) {
  const opt = body === undefined ? {} : {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
  };
  const r = await fetch(path, opt);
  return r.json();
}

const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const base = (p) => p.split(/[\\/]/).pop();
function fmtNum(v, unit) {
  if (typeof v !== "number") return esc(v);
  const d = unit === "degree" ? 9 : 4;
  return v.toLocaleString("en-US", { minimumFractionDigits: d, maximumFractionDigits: d, useGrouping: false });
}
function fmtSize(b) {
  if (!b) return "";
  const u = ["B", "KB", "MB", "GB", "TB"]; let i = 0;
  while (b >= 1024 && i < u.length - 1) { b /= 1024; i++; }
  return `${b.toFixed(i ? 1 : 0)} ${u[i]}`;
}
const unitShort = (n) => ({ metre: "m", meter: "m", degree: "°", "US survey foot": "ftUS", foot: "ft" }[n] || n || "?");

function request() {
  return {
    paths: state.files, dx: $("dx").value, dy: $("dy").value, unit: $("unit").value, dz: $("dz").value,
    out_dir: state.outDir, suffix: $("suffix").value, overwrite: $("overwrite").checked,
  };
}
const hasShift = () => ["dx", "dy", "dz"].some((k) => Number($(k).value) !== 0 && $(k).value !== "");

// ---------------------------------------------------------------- files

async function addPaths(paths) {
  const fresh = paths.filter((p) => !state.files.includes(p));
  if (!fresh.length) return;
  state.files.push(...fresh);
  renderFiles();
  const res = await api("/api/inspect", { paths: fresh });
  res.items.forEach((it, i) => { state.infos[fresh[i]] = it; });
  renderFiles();
  schedulePreview();
}

function renderFiles() {
  const list = $("fileList");
  $("count").textContent = state.files.length;
  $("clear").disabled = !state.files.length || state.running;
  $("empty").hidden = state.files.length > 0;
  list.querySelectorAll(".file").forEach((n) => n.remove());
  for (const p of state.files) {
    const it = state.infos[p];
    const el = document.createElement("div");
    el.className = "file" + (it && !it.ok ? " bad" : "");
    let meta = '<span class="tag">reading…</span>';
    if (it && it.ok) {
      const f = it.info;
      const crs = f.crs ? esc(f.crs_name) : "no CRS";
      meta = [
        `<span class="tag">${crs}</span>`,
        `<span class="tag">${esc(unitShort(f.unit_name))}</span>`,
        `<span class="tag">${f.width}×${f.height}${f.count > 1 ? " · " + f.count + " bands" : ""}</span>`,
        `<span class="tag">${esc(f.dtype)}</span>`,
        f.is_cog ? '<span class="tag">COG</span>' : "",
        f.size_bytes ? `<span class="tag">${fmtSize(f.size_bytes)}</span>` : "",
        f.patchable ? '<span class="tag ok" title="X/Y shift edits georeferencing only">lossless XY</span>'
                    : `<span class="tag warn" title="${esc(f.patch_reason)}">XY rewrites pixels</span>`,
      ].join("");
    } else if (it) {
      meta = `<span class="tag err">${esc(it.error)}</span>`;
    }
    el.innerHTML = `<div class="name" title="${esc(p)}">${esc(base(p))}</div>
      <button class="x" title="Remove">×</button><div class="meta">${meta}</div>`;
    el.querySelector(".x").onclick = () => {
      if (state.running) return;
      state.files = state.files.filter((q) => q !== p);
      delete state.infos[p];
      renderFiles(); schedulePreview();
    };
    list.appendChild(el);
  }
  updateRun();
}

// ---------------------------------------------------------------- preview

let pvTimer = null;
function schedulePreview() { clearTimeout(pvTimer); pvTimer = setTimeout(preview, 250); }

async function preview() {
  if (state.running) return;
  $("pvTitle").textContent = "Preview";
  $("openOut").hidden = true;
  const ready = state.files.filter((p) => state.infos[p] && state.infos[p].ok);
  if (!ready.length || !hasShift()) {
    state.plans = [];
    $("pv").innerHTML = `<p class="muted">${!ready.length ? "Add rasters" : "Enter a shift"} to see the new coordinates.</p>`;
    updateRun();
    return;
  }
  const res = await api("/api/plan", { ...request(), paths: ready });
  if (res.error) { $("pv").innerHTML = `<p class="muted">${esc(res.error)}</p>`; state.plans = []; updateRun(); return; }
  state.plans = res.plans;
  const rows = res.plans.map((p) => {
    const i = p.input || {};
    const u = i.unit_name;
    const msgs = [...(p.errors || []).map((m) => `<li class="e">${esc(m)}</li>`),
                  ...(p.warnings || []).map((m) => `<li class="w">${esc(m)}</li>`)].join("");
    if (!i.corners) return `<tr><td>${esc(i.name)}<ul class="msgs">${msgs}</ul></td><td colspan="4"></td></tr>`;
    const [ox, oy] = i.corners[0], [nx, ny] = p.new_corners[0];
    const method = p.method === "patch" ? '<span class="tag ok">lossless</span>' : '<span class="tag warn">rewrite</span>';
    return `<tr>
      <td>${esc(i.name)}<div class="muted">→ ${esc(base(p.output || ""))}</div>${msgs ? `<ul class="msgs">${msgs}</ul>` : ""}</td>
      <td class="num">${fmtNum(ox, u)}, ${fmtNum(oy, u)}<br><span class="arrow">→</span>${fmtNum(nx, u)}, ${fmtNum(ny, u)}</td>
      <td class="num">${fmtNum(p.dx_crs, u)}<br>${fmtNum(p.dy_crs, u)} <span class="muted">${esc(unitShort(u))}</span></td>
      <td class="num">${p.dz ? fmtNum(p.dz) : "–"}${p.out_dtype && p.out_dtype !== i.dtype ? `<div class="muted">${esc(i.dtype)}→${esc(p.out_dtype)}</div>` : ""}</td>
      <td>${method}</td></tr>`;
  }).join("");
  $("pv").innerHTML = `<table><thead><tr><th>File</th><th>Upper-left corner (old → new)</th>
    <th>dX / dY in CRS units</th><th>dZ</th><th>Method</th></tr></thead><tbody>${rows}</tbody></table>`;
  updateRun();
}

function updateRun() {
  const ok = state.plans.filter((p) => p.ok).length;
  $("run").disabled = state.running || ok === 0;
  $("run").textContent = state.running ? "Working…" : ok ? `Shift ${ok} raster${ok > 1 ? "s" : ""}` : "Shift rasters";
}

// ---------------------------------------------------------------- run

async function run() {
  const paths = state.plans.filter((p) => p.ok).map((p) => p.input.path);
  if (!paths.length) return;
  const res = await api("/api/run", { ...request(), paths });
  if (res.error) { alert(res.error); return; }
  state.running = true; updateRun(); renderFiles();
  $("progress").hidden = false;
  const tick = async () => {
    const s = await api("/api/status");
    const total = Math.max(1, s.file_count);
    $("barFill").style.width = `${Math.round(((s.file_index + s.fraction) / total) * 100)}%`;
    $("pmsg").textContent = s.message || "";
    if (s.running) { setTimeout(tick, 300); return; }
    state.running = false; updateRun(); renderFiles();
    $("barFill").style.width = "100%";
    showResults(s);
  };
  tick();
}

let lastOutput = null;
function showResults(s) {
  $("pvTitle").textContent = "Results";
  if (s.error) { $("pv").innerHTML = `<ul class="msgs"><li class="e">${esc(s.error)}</li></ul>`; return; }
  const rows = (s.results || []).map((r) => {
    const name = esc(base(r.input));
    if (r.status !== "done") {
      return `<tr><td>${name}</td><td><span class="tag err">${esc(r.status)}</span></td>
        <td><ul class="msgs">${(r.errors || []).map((e) => `<li class="e">${esc(e)}</li>`).join("")}</ul></td></tr>`;
    }
    lastOutput = r.output;
    const notes = [...(r.warnings || []).map((m) => `<li class="w">${esc(m)}</li>`),
                   ...["promoted", "nodata_collisions"].filter((k) => r[k]).map((k) => `<li class="w">${esc(r[k])}</li>`)];
    return `<tr><td>${name}<div class="muted">→ ${esc(base(r.output))}</div></td>
      <td>${r.method === "patch" ? '<span class="tag ok">lossless</span>' : '<span class="tag">rewritten</span>'}</td>
      <td>${notes.length ? `<ul class="msgs">${notes.join("")}</ul>` : '<span class="muted">OK</span>'}</td></tr>`;
  }).join("");
  const done = (s.results || []).filter((r) => r.status === "done").length;
  $("pmsg").textContent = `${done} of ${(s.results || []).length} done`;
  $("pv").innerHTML = `<table><thead><tr><th>File</th><th>Method</th><th>Notes</th></tr></thead><tbody>${rows}</tbody></table>
    ${s.log ? `<div class="logline">Log: ${esc(s.log)}</div>` : ""}`;
  $("openOut").hidden = !lastOutput;
}

// ---------------------------------------------------------------- wiring

async function init() {
  const m = await api("/api/meta");
  $("ver").textContent = "v" + m.version;
  $("unit").innerHTML = m.units.map((u) => `<option value="${u.id}">${esc(u.label)}</option>`).join("");
  $("unit").value = m.default_unit;
  $("suffix").value = m.suffix;

  $("addFiles").onclick = async () => { const r = await api("/api/browse_files", {}); if (r.paths) addPaths(r.paths); };
  $("addFolder").onclick = async () => {
    const r = await api("/api/browse_folder", { scan: true });
    if (r.paths && r.paths.length) addPaths(r.paths);
    else if (r.folder) alert("No rasters found in that folder.");
  };
  $("clear").onclick = () => { state.files = []; state.infos = {}; renderFiles(); schedulePreview(); };
  $("outPick").onclick = async () => {
    const r = await api("/api/browse_folder", {});
    if (r.folder) { state.outDir = r.folder; $("outLabel").textContent = r.folder; $("outLabel").title = r.folder; $("outReset").hidden = false; schedulePreview(); }
  };
  $("outReset").onclick = () => { state.outDir = null; $("outLabel").textContent = "Same folder as each input"; $("outReset").hidden = true; schedulePreview(); };
  ["dx", "dy", "dz", "suffix"].forEach((id) => $(id).addEventListener("input", schedulePreview));
  ["unit", "overwrite"].forEach((id) => $(id).addEventListener("change", schedulePreview));
  $("run").onclick = run;
  $("openOut").onclick = () => api("/api/open_folder", { path: lastOutput });
  setInterval(() => fetch("/api/ping").catch(() => {}), 10000);
}

init();
