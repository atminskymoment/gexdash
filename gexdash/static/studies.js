/* User studies on the Chart view: thinkorswim scripts (thinkScript) pasted
 * into the Studies dialog, saved by the server (/api/studies, studies.py) and
 * run there over the chart's own bars (thinkscript.py). This file draws what
 * comes back in /api/technicals' `studies` block -- a pane per lower study
 * after MACD, upper studies on the price pane -- and runs the dialog.
 *
 * Globals are prefixed stud / STUD_. technicals.js calls the draw helpers
 * from renderTechnicals(); the dialog is bound by studInit(), from
 * initTechnicals(). The pure helpers (scale, format, markup) need no DOM and
 * are tested under node (tests/test_studies_js.py). */

/** A lower study's pane: the MACD pane's height. */
const STUD_PANE_H = 112;
/** Plots without SetDefaultColor, in order. Role tokens, so light and dark both read. */
const STUD_PALETTE = [
  "var(--series-call)", "var(--series-put)", "var(--series-violet)",
  "var(--ma-50)", "var(--series-gold)", "var(--ma-200)",
];
const STUD_CHECK_MS = 400;

const stud = {
  list: [],            // GET /api/studies, each with summary or error
  loaded: false,
  // Settles once the first list has arrived (or failed): the chart's first
  // fetch waits on it, so studies left on come with the first payload.
  ready: Promise.resolve(),
  editing: null,       // id being edited, "new", or null for the list
  summary: null,       // the editor's script, as last checked
  checkSeq: 0,
  checkTimer: null,
  deleteArmed: false,
};

/* ------------------------------------------------------------ pure helpers */

/** A plot's colour: the script's own, except pure white or black, which
 *  vanish on one of the two themes and become the text colour; the palette
 *  where the script set none. */
function studColour(colour, k) {
  if (!colour) return STUD_PALETTE[k % STUD_PALETTE.length];
  const c = String(colour).toLowerCase();
  if (c === "#ffffff" || c === "#000000") return "var(--text-primary)";
  return /^#[0-9a-f]{6}$/.test(c) ? c : STUD_PALETTE[k % STUD_PALETTE.length];
}

/** A study value at a precision that suits its size; "—" when missing. */
function studFmt(v) {
  if (v === null || v === undefined || !Number.isFinite(v)) return "—";
  const a = Math.abs(v);
  const digits = a >= 100 ? 2 : a >= 1 ? 3 : a >= 0.01 ? 4 : a === 0 ? 2 : 6;
  return v.toLocaleString("en-US", { minimumFractionDigits: digits, maximumFractionDigits: digits });
}

/** The plots a study draws: not hidden, with their resolved colours. A plot
 *  with no value anywhere (a guide line switched off by an input, as
 *  thinkorswim does with Double.NaN) draws nothing and is left out. */
function studVisible(study) {
  const ok = (v) => v !== null && v !== undefined && Number.isFinite(v);
  return (study.plots || []).map((p, k) => ({ ...p, colour: studColour(p.color, k) }))
    .filter((p) => !p.hidden && (p.values || []).some(ok));
}

/** A tick label: as many decimals as the step needs, no more. */
function studTick(v, step) {
  const digits = Math.min(Math.max(0, -Math.floor(Math.log10(step) + 1e-9)), 6);
  return v.toLocaleString("en-US", { minimumFractionDigits: digits, maximumFractionDigits: digits });
}

const STUD_BOOL = new Set(["bool_arrow_up", "bool_arrow_down", "bool_points"]);

/** The value range of a study's visible plots over bars [lo, hi): what
 *  thinkorswim's auto scale fits a lower pane to. Histograms keep zero in
 *  view; a flat series gets a little room. Null when nothing is drawn. */
function studScale(plots, lo, hi) {
  let min = Infinity, max = -Infinity, histogram = false;
  plots.forEach((p) => {
    if (STUD_BOOL.has(p.style)) return;
    if (p.style === "histogram") histogram = true;
    for (let i = lo; i < hi; i++) {
      const v = p.values?.[i];
      if (v !== null && v !== undefined && Number.isFinite(v)) { min = Math.min(min, v); max = Math.max(max, v); }
    }
  });
  if (min === Infinity) return null;
  if (histogram) { min = Math.min(min, 0); max = Math.max(max, 0); }
  if (max - min < 1e-12) {
    const pad = Math.abs(max) * 0.1 || 1;
    return { lo: min - pad, hi: max + pad };
  }
  const pad = (max - min) * 0.06;
  return { lo: min - pad, hi: max + pad };
}

/** SVG for one plot. `o`: lo, hi, x, y (value -> px), bw, and for the
 *  boolean styles where to put the mark on bar i (boolY(i, up)). */
function studPlotMarkup(p, o) {
  const out = [];
  const { lo, hi, x, y, bw } = o;
  const ok = (v) => v !== null && v !== undefined && Number.isFinite(v);
  const colour = p.colour;
  const w = Math.max(1, Math.min(p.weight || 1, 5));
  if (p.style === "line" || p.style === "dashes") {
    out.push(techLines(p.values, lo, hi, x, y,
      `class="stud-line" stroke="${colour}" stroke-width="${w}"${p.style === "dashes" ? ` stroke-dasharray="5 4"` : ""}`));
  } else if (p.style === "histogram") {
    const body = Math.max(1, Math.min(bw * 0.72, 12));
    const y0 = y(0);
    for (let i = lo; i < hi; i++) {
      const v = p.values?.[i];
      if (!ok(v)) continue;
      const yv = y(v);
      out.push(`<rect class="stud-hist" fill="${colour}" x="${(x(i) - body / 2).toFixed(1)}" y="${Math.min(y0, yv).toFixed(1)}" width="${body.toFixed(1)}" height="${Math.max(Math.abs(yv - y0), 0.6).toFixed(1)}"/>`);
    }
  } else if (p.style === "points" || p.style === "bool_points") {
    const r = Math.max(1.2, Math.min(bw * 0.3, 1 + w));
    for (let i = lo; i < hi; i++) {
      const v = p.values?.[i];
      if (!ok(v) || (p.style === "bool_points" && !v)) continue;
      const cy = p.style === "bool_points" ? o.boolY(i, true) : y(v);
      out.push(`<circle class="stud-point" fill="${colour}" cx="${x(i).toFixed(1)}" cy="${cy.toFixed(1)}" r="${r.toFixed(1)}"/>`);
    }
  } else {
    // Arrows: at the value, or for the boolean styles below the bar (up) or
    // above it (down) wherever the value is true.
    const up = p.style === "arrow_up" || p.style === "bool_arrow_up";
    const bool = STUD_BOOL.has(p.style);
    const dir = up ? 1 : -1;
    for (let i = lo; i < hi; i++) {
      const v = p.values?.[i];
      if (!ok(v) || (bool && !v)) continue;
      const tip = bool ? o.boolY(i, up) : y(v);
      const cx = x(i);
      out.push(`<path class="stud-arrow" fill="${colour}" d="M${cx.toFixed(1)},${tip.toFixed(1)} l4,${6 * dir} h-2.5 v${5 * dir} h-3 v${-5 * dir} h-2.5 z"/>`);
    }
  }
  return out.join("");
}

/** Lower studies that have something to draw, in the order requested. */
function studLowerPanes(d) {
  return (d?.studies || []).filter((s) => !s.error && s.lower && studVisible(s).length);
}

/** Upper studies (drawn on the price pane). */
function studUpper(d) {
  return (d?.studies || []).filter((s) => !s.error && !s.lower && studVisible(s).length);
}

/** One lower study's pane: grid, zero line, plots, right-axis tags and
 *  labels, and the crosshair's scale. `o`: lo, hi, last, x, bw, left, right,
 *  padR, top (below the title row), bottom. */
function studPaneMarkup(study, o) {
  const plots = studVisible(study);
  const parts = [];
  const scale = studScale(plots, o.lo, o.hi) || { lo: 0, hi: 1 };
  const { top, bottom } = o;
  const y = (v) => bottom - ((v - scale.lo) / (scale.hi - scale.lo)) * (bottom - top);
  const step = techStep(scale.hi - scale.lo, 3);
  const ticks = [];
  for (let k = Math.ceil(scale.lo / step); k * step <= scale.hi; k++) ticks.push(Math.abs(k) < 1e-9 ? 0 : k * step);
  ticks.forEach((v) => parts.push(`<line class="grid-line" x1="${o.left}" x2="${o.right}" y1="${y(v).toFixed(1)}" y2="${y(v).toFixed(1)}"/>`));
  if (scale.lo < 0 && scale.hi > 0) {
    parts.push(`<line class="zero-line" x1="${o.left}" x2="${o.right}" y1="${y(0).toFixed(1)}" y2="${y(0).toFixed(1)}"/>`);
  }
  const boolY = (i, up) => (up ? bottom - 2 : top + 2);
  plots.forEach((p) => parts.push(studPlotMarkup(p, { lo: o.lo, hi: o.hi, x: o.x, y, bw: o.bw, boolY })));

  const tags = [];
  plots.forEach((p) => {
    if (STUD_BOOL.has(p.style)) return;
    const v = p.values?.[o.last];
    if (v !== null && v !== undefined && Number.isFinite(v)) tags.push({ price: v, colour: p.colour, fmt: studFmt });
  });
  techPlaceTags(tags, top, bottom, y);
  ticks.forEach((v) => {
    if (tags.some((t) => Math.abs(t.ty - y(v)) < 12)) return;
    parts.push(`<text class="axis-label" x="${o.right + 6}" y="${(y(v) + 3).toFixed(1)}">${studTick(v, step)}</text>`);
  });
  return {
    parts,
    tags: techTagMarkup(tags, o.right, o.padR),
    geom: { top, bottom, lo: scale.lo, hi: scale.hi, fmt: studFmt },
  };
}

/** Price-pane extent of the upper studies over [lo, hi), or null. */
function studUpperExtent(d, lo, hi) {
  let min = Infinity, max = -Infinity;
  studUpper(d).forEach((s) => {
    const sc = studScale(studVisible(s), lo, hi);
    if (sc) { min = Math.min(min, sc.lo); max = Math.max(max, sc.hi); }
  });
  return min === Infinity ? null : [min, max];
}

/** Upper studies' plots on the price pane, and their right-axis tags. */
function studUpperMarkup(d, o) {
  const parts = [], tags = [];
  studUpper(d).forEach((s) => studVisible(s).forEach((p) => {
    parts.push(studPlotMarkup(p, {
      ...o, boolY: (i, up) => (up ? o.y(d.low[i]) + 4 : o.y(d.high[i]) - 4),
    }));
    const v = p.values?.[o.last];
    if (!STUD_BOOL.has(p.style) && v !== null && v !== undefined && Number.isFinite(v)) {
      tags.push({ price: v, colour: p.colour, fmt: studFmt });
    }
  }));
  return { parts, tags };
}

/** AddLabel output as SVG tspans or HTML spans. */
function studLabels(study, html) {
  return (study.labels || []).map((l) => {
    const c = l.color ? studColour(l.color, 0) : "var(--text-secondary)";
    return html
      ? `<span class="stud-label" style="--c:${c}">${esc(l.text)}</span>`
      : ` <tspan class="stud-label-t" fill="${c}">${esc(l.text)}</tspan>`;
  }).join("");
}

/** A lower pane's title for bar i: the study name, each plot's value, and
 *  its labels (thinkorswim evaluates labels at the latest bar). */
function studTitle(d, id, i) {
  const s = (d?.studies || []).find((x) => x.id === id);
  if (!s) return "";
  const vals = studVisible(s).filter((p) => !STUD_BOOL.has(p.style)).map((p) =>
    `<tspan fill="${p.colour}">●</tspan><tspan class="v">${studFmt(p.values?.[i])}</tspan>`).join(" ");
  return `${esc(s.name)} ${vals}${studLabels(s, false)}`;
}

/** Legend items for the upper studies at bar i. */
function studLegendItems(d, i, item) {
  const out = [];
  studUpper(d).forEach((s) => {
    studVisible(s).filter((p) => !STUD_BOOL.has(p.style)).forEach((p) =>
      out.push(item(p.colour, `${esc(s.name)} ${esc(p.name)}`, studFmt(p.values?.[i]))));
    const labels = studLabels(s, true);
    if (labels) out.push(labels);
  });
  return out;
}

/** Note-line text: studies that could not run, and what a script skipped. */
function studNotes(d) {
  const out = [];
  (d?.studies || []).forEach((s) => {
    if (s.error) out.push(`Study ${s.name}: ${s.error.text || s.error.message}.`);
    else {
      (s.notes || []).forEach((n) => out.push(`Study ${s.name}: ${n}`));
      if (!studVisible(s).length) out.push(`Study ${s.name}: no visible plots.`);
    }
  });
  return out;
}

/** Ids of the studies switched on, for /api/technicals?studies=. */
function studEnabledIds() {
  return stud.list.filter((s) => s.enabled && !s.error).map((s) => s.id);
}

/** Input values to send: the ones that differ from the script's defaults. */
function studOverrides(specs, values) {
  const out = {};
  (specs || []).forEach((sp) => {
    if (!(sp.name in values)) return;
    const v = values[sp.name];
    const same = sp.type === "number" ? Number(v) === Number(sp.default)
      : sp.type === "boolean" ? !!v === !!sp.default
      : String(v).toLowerCase() === String(sp.default).toLowerCase();
    if (!same) out[sp.name] = v;
  });
  return out;
}

/* ------------------------------------------------------------------ dialog */

async function studFetch(path, init) {
  const res = await fetch(path, init && {
    ...init, headers: { "Content-Type": "application/json" }, body: JSON.stringify(init.body),
  });
  let body = null;
  try { body = await res.json(); } catch { body = null; }
  return { ok: res.ok, status: res.status, body };
}

/** Load the saved studies and update the toolbar button and the list. */
async function studRefresh() {
  let r;
  try { r = await studFetch("/api/studies"); } catch { r = { ok: false }; }
  stud.list = r.ok ? r.body.studies || [] : [];
  stud.loaded = true;
  studSyncButton();
  if ($("stud-dialog")?.open && !stud.editing) studRenderList();
}

function studSyncButton() {
  const n = studEnabledIds().length;
  const b = $("tech-studies");
  if (!b) return;
  b.textContent = n ? `Studies · ${n}` : "Studies";
  b.setAttribute("aria-pressed", String(n > 0));
}

function studInit() {
  const dlg = $("stud-dialog");
  if (!dlg) return;
  $("tech-studies").addEventListener("click", () => {
    stud.editing = null;
    studRenderList();
    dlg.showModal();
  });
  $("stud-close").addEventListener("click", () => dlg.close());
  $("stud-new").addEventListener("click", () => studEdit("new"));
  $("stud-cancel").addEventListener("click", () => { stud.editing = null; studRenderList(); });
  $("stud-script").addEventListener("input", studScheduleCheck);
  $("stud-file").addEventListener("change", studImport);
  $("stud-editor").addEventListener("submit", (e) => { e.preventDefault(); studSave(); });
  $("stud-delete").addEventListener("click", studDelete);
  stud.ready = studRefresh();
}

function studRenderList() {
  $("stud-editor").hidden = true;
  $("stud-list-pane").hidden = false;
  const ul = $("stud-list");
  if (!stud.list.length) {
    ul.innerHTML = `<li class="stud-empty muted">No studies yet. Choose <b>New study</b> and paste a thinkorswim script.</li>`;
    return;
  }
  ul.innerHTML = stud.list.map((s) => {
    const where = s.error ? `<span class="stud-badge bad" title="${esc(s.error.text)}">cannot run</span>`
      : `<span class="stud-badge">${s.summary.lower ? "lower pane" : "on price"}</span>`;
    return `<li data-id="${esc(s.id)}">
      <label class="stud-toggle"><input type="checkbox" ${s.enabled ? "checked" : ""} ${s.error ? "disabled" : ""}
        aria-label="Show ${esc(s.name)} on the chart"><span>${esc(s.name)}</span></label>
      ${where}<span class="grow"></span><button type="button" data-edit>Edit</button></li>`;
  }).join("");
  ul.querySelectorAll("li[data-id]").forEach((li) => {
    const id = li.dataset.id;
    li.querySelector("input").addEventListener("change", async (e) => {
      const r = await studFetch(`/api/studies/${encodeURIComponent(id)}`, { method: "PUT", body: { enabled: e.target.checked } });
      if (!r.ok) e.target.checked = !e.target.checked;
      await studRefresh();
      loadTechnicals();
    });
    li.querySelector("[data-edit]").addEventListener("click", () => studEdit(id));
  });
}

function studEdit(id) {
  const s = id === "new" ? null : stud.list.find((x) => x.id === id);
  stud.editing = id;
  stud.deleteArmed = false;
  $("stud-list-pane").hidden = true;
  $("stud-editor").hidden = false;
  $("stud-name").value = s ? s.name : "";
  $("stud-script").value = s ? s.script : "";
  $("stud-delete").hidden = !s;
  $("stud-delete").textContent = "Delete";
  $("stud-check").textContent = "";
  $("stud-check").className = "stud-check small";
  stud.summary = s?.summary || null;
  studRenderInputs(s?.summary?.inputs || [], s?.inputs || {});
  if (s) studCheck();
  $("stud-script").focus();
}

/** The inputs form, from the script's input statements. Values typed so far
 *  survive a re-check where the input still exists. */
function studRenderInputs(specs, values) {
  const box = $("stud-inputs");
  box.hidden = !specs.length;
  const field = (sp) => {
    const v = sp.name in values ? values[sp.name] : sp.default;
    const id = `stud-in-${sp.name}`;
    let control;
    if (sp.type === "boolean") {
      control = `<input type="checkbox" id="${esc(id)}" data-input="${esc(sp.name)}" ${v ? "checked" : ""}>`;
    } else if (sp.options) {
      control = `<select id="${esc(id)}" data-input="${esc(sp.name)}">${sp.options.map((o) =>
        `<option ${String(o).toLowerCase() === String(v).toLowerCase() ? "selected" : ""}>${esc(o)}</option>`).join("")}</select>`;
    } else if (sp.type === "number") {
      control = `<input type="number" step="any" id="${esc(id)}" data-input="${esc(sp.name)}" value="${esc(v)}">`;
    } else {
      control = `<input type="text" id="${esc(id)}" data-input="${esc(sp.name)}" value="${esc(v)}">`;
    }
    return `<label class="stud-in" for="${esc(id)}"><span>${esc(sp.name)}</span>${control}</label>`;
  };
  box.innerHTML = `<legend>Inputs</legend>${specs.map(field).join("")}`;
}

/** The inputs form as {name: value}. */
function studReadInputs() {
  const out = {};
  $("stud-inputs").querySelectorAll("[data-input]").forEach((el) => {
    out[el.dataset.input] = el.type === "checkbox" ? el.checked : el.type === "number" ? Number(el.value) : el.value;
  });
  return out;
}

function studScheduleCheck() {
  clearTimeout(stud.checkTimer);
  stud.checkTimer = setTimeout(studCheck, STUD_CHECK_MS);
}

/** Parse the script on the server as it is typed: the plots, pane and inputs
 *  it declares, or the first error with its line and column. */
async function studCheck() {
  const seq = ++stud.checkSeq;
  const script = $("stud-script").value;
  const out = $("stud-check");
  if (!script.trim()) { out.textContent = ""; return; }
  const r = await studFetch("/api/studies/validate", { method: "POST", body: { script } });
  if (seq !== stud.checkSeq) return;
  if (!r.ok || !r.body) { out.textContent = `Could not check the script (HTTP ${r.status}).`; out.className = "stud-check small bad"; return; }
  if (!r.body.ok) {
    out.textContent = r.body.error.text;
    out.className = "stud-check small bad";
    return;
  }
  const sm = r.body.summary;
  const typed = studReadInputs();
  stud.summary = sm;
  studRenderInputs(sm.inputs, typed);
  const bits = [`Runs: ${sm.plots.length} plot${sm.plots.length === 1 ? "" : "s"} (${sm.plots.join(", ") || "none"})`,
    sm.lower ? "in its own pane" : "on the price pane"];
  if (sm.inputs.length) bits.push(`${sm.inputs.length} input${sm.inputs.length === 1 ? "" : "s"}`);
  out.textContent = `${bits.join(", ")}.${sm.notes.length ? ` ${sm.notes.join(" ")}` : ""}`;
  out.className = "stud-check small good";
}

/** Read a .txt export into the editor; its file name becomes the name if
 *  none is set. */
function studImport(e) {
  const file = e.target.files?.[0];
  e.target.value = "";
  if (!file) return;
  if (file.size > 64_000) {
    $("stud-check").textContent = `${file.name} is ${Math.round(file.size / 1000)} KB; the limit is 64 KB.`;
    $("stud-check").className = "stud-check small bad";
    return;
  }
  const reader = new FileReader();
  reader.onload = () => {
    $("stud-script").value = String(reader.result || "");
    if (!$("stud-name").value.trim()) $("stud-name").value = file.name.replace(/\.[^.]+$/, "").replace(/[_-]+/g, " ");
    studCheck();
  };
  reader.readAsText(file);
}

/** Select the line an error points at, so the reader lands on it. */
function studShowError(err) {
  const out = $("stud-check");
  out.textContent = err?.text || err?.message || "The script cannot run.";
  out.className = "stud-check small bad";
  if (!err?.line) return;
  const ta = $("stud-script");
  const lines = ta.value.split("\n");
  let start = 0;
  for (let k = 0; k < err.line - 1 && k < lines.length; k++) start += lines[k].length + 1;
  const end = start + (lines[err.line - 1] || "").length;
  ta.focus();
  ta.setSelectionRange(start, end);
}

async function studSave() {
  const id = stud.editing;
  const body = {
    name: $("stud-name").value,
    script: $("stud-script").value,
    inputs: studOverrides(stud.summary?.inputs, studReadInputs()),
  };
  if (id === "new") body.enabled = true;
  const r = id === "new"
    ? await studFetch("/api/studies", { method: "POST", body })
    : await studFetch(`/api/studies/${encodeURIComponent(id)}`, { method: "PUT", body });
  if (!r.ok) return studShowError(r.body?.detail && typeof r.body.detail === "object" ? r.body.detail : { message: r.body?.detail || `HTTP ${r.status}` });
  stud.editing = null;
  await studRefresh();
  studRenderList();
  loadTechnicals();
}

/** Two clicks: the first arms the button for a few seconds. */
async function studDelete() {
  const btn = $("stud-delete");
  if (!stud.deleteArmed) {
    stud.deleteArmed = true;
    btn.textContent = "Click again to delete";
    setTimeout(() => { stud.deleteArmed = false; btn.textContent = "Delete"; }, 3000);
    return;
  }
  const id = stud.editing;
  await studFetch(`/api/studies/${encodeURIComponent(id)}`, { method: "DELETE" });
  stud.editing = null;
  await studRefresh();
  studRenderList();
  loadTechnicals();
}
