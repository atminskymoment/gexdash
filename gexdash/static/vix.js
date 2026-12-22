/* gexdash VIX view: the VX futures term structure beside a VIX-family index chart.
 *
 * Left: every monthly VX contract on the latest trade date, as cboe.com's
 * term-structure chart draws it. The line joins the last trade of each
 * contract (or its settlement, with a hollow marker, when it did not trade)
 * with the value printed at each point. Toggles add the settlement, the
 * previous close, each contract's day range, horizontal index lines (VIX9D,
 * VIX, VIX3M, VIX6M, VIX1Y, VIXMO) and S&P 500 realised volatility (HV10/20/30).
 * Bid and ask are listed but disabled: the end-of-day files do not carry them.
 * The joins are straight, not smoothed: a spline between contracts would draw
 * prices that exist for no contract.
 *
 * Right: daily candles for VIX1D (or VIX9D, VIX, VIX3M, VIX6M) with the
 * 200-week average on the price pane and RSI 14 below.
 *
 * Data: /api/vix/term-structure and /api/vix/index, both computed
 * server-side (vix.py); this file only draws. The curve is end of day, and
 * the card says which trade date it is and where each index line came from.
 *
 * Load order: before app.js, after tz.js; only defines things. app.js calls
 * initVix(), loadVix(), renderVix() and start/stopVixTimer(). Every
 * top-level name carries a vix/VIX_ prefix. `$` and `esc` come from app.js,
 * so they are used only at call time.
 */

/** Futures series and their toggles. `on` is the default. */
const VIX_SERIES = [
  { key: "last", label: "Last", on: true },
  { key: "settle", label: "Settle", on: false },
  { key: "prev_close", label: "Previous close", on: false },
  { key: "range", label: "Day range", on: false },
];
/** Index and realised-vol lines, in the payload's order. VIX is on by default. */
const VIX_LINE_DEFAULT = { VIX: true };
const VIX_STORE_KEY = "gexdash-vix";
const VIX_TICK_MS = 30_000;
const VIX_DATE_FMT = new Intl.DateTimeFormat("en-US", {
  weekday: "short", month: "short", day: "numeric", year: "numeric", timeZone: "UTC",
});
const VIX_MONTH_FMT = new Intl.DateTimeFormat("en-US", { month: "short", timeZone: "UTC" });
const VIX_DAY_FMT = new Intl.DateTimeFormat("en-US", { month: "short", day: "numeric", year: "numeric", timeZone: "UTC" });

const vix = {
  ts: null,          // /api/vix/term-structure payload
  ix: null,          // /api/vix/index payload
  symbol: "VIX1D",
  range: "3M",
  show: Object.fromEntries(VIX_SERIES.map((s) => [s.key, s.on])),
  timer: null,
  hover: null,       // index chart: bar under the pointer, or null for the last
  geom: null,        // index chart geometry, for the crosshair
  seq: 0,            // drops a response that a newer request overtook
  busyDone: null,    // ends the dim of the index load the reader last asked for (uiBusy)
  tsFailed: null,    // note: a timed refresh of the term structure failed, or null
  ixFailed: null,    // note: a timed refresh of the index chart failed, or null
};

/* ---------------------------------------------------------- pure helpers */

const vixOk = (v) => v !== null && v !== undefined && Number.isFinite(v);

/** A 1/2/2.5/5 x 10^k step giving about `target` ticks over `span`. */
function vixNiceStep(span, target = 6) {
  if (!(span > 0)) return 1;
  const raw = span / target;
  const mag = 10 ** Math.floor(Math.log10(raw));
  const f = raw / mag;
  return (f <= 1 ? 1 : f <= 2 ? 2 : f <= 2.5 ? 2.5 : f <= 5 ? 5 : 10) * mag;
}

/** Decimals that show a tick step exactly (0.05 -> 2, 2.5 -> 1, 10 -> 0). */
function vixDecimals(step) {
  for (let d = 0; d < 4; d++) if (Math.abs(Math.round(step * 10 ** d) - step * 10 ** d) < 1e-6) return d;
  return 4;
}

/** Tick values from lo to hi, by integer multiple (repeated addition drifts). */
function vixTicks(lo, hi, step) {
  const out = [];
  for (let k = Math.ceil(lo / step - 1e-9); k * step <= hi + 1e-9; k++) out.push(Math.abs(k) < 1e-9 ? 0 : k * step);
  return out;
}

/** Label positions: each wants `y`, none closer than `gap` to the next, all
 *  inside [top, bottom]. Pushes down from the top, then back up from the
 *  bottom. Input order is kept in the output. */
function vixSpread(ys, gap, top, bottom) {
  const order = ys.map((y, i) => [y, i]).sort((a, b) => a[0] - b[0]);
  const pos = order.map(([y]) => Math.min(Math.max(y, top), bottom));
  for (let i = 1; i < pos.length; i++) pos[i] = Math.max(pos[i], pos[i - 1] + gap);
  if (pos.length && pos[pos.length - 1] > bottom) {
    pos[pos.length - 1] = bottom;
    for (let i = pos.length - 2; i >= 0; i--) pos[i] = Math.min(pos[i], pos[i + 1] - gap);
  }
  const out = new Array(ys.length);
  order.forEach(([, i], k) => { out[i] = pos[k]; });
  return out;
}

/** "+0.15" / "−0.15" with a real minus sign. */
const vixSigned = (v, d = 2) => (vixOk(v) ? `${v > 0 ? "+" : v < 0 ? "−" : ""}${Math.abs(v).toFixed(d)}` : "—");
const vixFix = (v, d = 2) => (vixOk(v) ? v.toFixed(d) : "—");
const vixDate = (iso) => new Date(`${String(iso).slice(0, 10)}T00:00:00Z`);
const vixInt = (v) => (vixOk(v) ? Math.round(v).toLocaleString("en-US") : "—");

/** Where an index line's value came from, for its legend title and the source line. */
function vixAsOf(line) {
  if (!line || !line.source) return line?.reason || "unavailable";
  if (line.source === "schwab" && line.asof) {
    const t = new Date(line.asof);
    return `Schwab live, ${tzHM(t)} ${tzTag(t)}`;
  }
  return `CBOE close, ${VIX_DAY_FMT.format(vixDate(line.asof))}`;
}

/* ------------------------------------------------------------- controls */

/** Restore the toggles and choices, build the symbol and range tabs, wire
 *  the legend. Called once by app.js at startup. */
function initVix() {
  try {
    const saved = JSON.parse(storeGet(VIX_STORE_KEY) || "{}");
    if (saved.show && typeof saved.show === "object") Object.assign(vix.show, saved.show);
    if (typeof saved.symbol === "string") vix.symbol = saved.symbol;
    if (typeof saved.range === "string") vix.range = saved.range;
  } catch { /* a bad stored value is "nothing saved" */ }
  vixTabs();
  $("vix-ts-legend").addEventListener("click", (ev) => {
    const b = ev.target.closest("button[data-key]");
    if (!b || b.disabled) return;
    const key = b.dataset.key;
    vix.show[key] = !vixShown(key);
    vixRemember();
    renderVixTerm();
  });
  vixAttachIndex($("vix-ix-chart"));
}

function vixRemember() {
  storeSet(VIX_STORE_KEY, JSON.stringify({ show: vix.show, symbol: vix.symbol, range: vix.range }));
}

/** Whether a series or line is drawn: its stored toggle, else its default. */
function vixShown(key) {
  if (key in vix.show) return !!vix.show[key];
  return !!VIX_LINE_DEFAULT[key];
}

/** The symbol and range tabs for the index chart. The lists are fixed here
 *  and confirmed by each payload (`symbols`, `ranges`). */
function vixTabs() {
  const symbols = vix.ix?.symbols?.map((s) => s.key) || ["VIX1D", "VIX9D", "VIX", "VIX3M", "VIX6M"];
  const ranges = vix.ix?.ranges || ["1M", "3M", "6M", "1Y", "2Y", "5Y", "All"];
  const tabs = (host, keys, current, pick) => {
    host.innerHTML = keys.map((k) =>
      `<button role="tab" data-k="${esc(k)}" aria-selected="${k === current}">${esc(k)}</button>`).join("");
    host.querySelectorAll("button").forEach((b) => b.addEventListener("click", () => pick(b.dataset.k)));
  };
  tabs($("vix-ix-symbols"), symbols, vix.symbol, (k) => { vix.symbol = k; vixRemember(); vixTabs(); loadVixIndex(); });
  tabs($("vix-ix-ranges"), ranges, vix.range, (k) => { vix.range = k; vixRemember(); vixTabs(); loadVixIndex(); });
}

/* ---------------------------------------------------------------- fetch */

async function vixFetch(url) {
  const res = await fetch(url);
  const body = await res.json();
  if (!res.ok) return { available: false, reason: body.detail || `HTTP ${res.status}` };
  return body;
}

/** Both charts. The server caches CBOE's files and the quotes, so a refresh
 *  is cheap; what changes intraday is the live index lines and candle. */
async function loadVix({ background = false } = {}) {
  await Promise.all([loadVixTerm({ background }), loadVixIndex({ background })]);
}

/** A timed refresh (`background`) that fails keeps the chart on screen and
 *  says so under it; one the reader asked for shows the failure. */
async function loadVixTerm({ background = false } = {}) {
  let body;
  try { body = await vixFetch("/api/vix/term-structure"); }
  catch (err) { body = { available: false, reason: err.message }; }
  if (background && !body.available && vix.ts?.available) {
    vix.tsFailed = vixFailedNote(body.reason, vix.ts.fetchedAt);
  } else {
    vix.ts = { ...body, fetchedAt: Date.now() };
    vix.tsFailed = null;
  }
  if (state.view === "vix") renderVixTerm();
}

/** The index chart for vix.symbol and vix.range. A load the reader asked for
 *  (a symbol or range tab) dims the chart only if it is slow (uiBusy); a
 *  timed refresh never dims it, and if it fails the chart stays. */
async function loadVixIndex({ background = false } = {}) {
  const seq = ++vix.seq;
  const want = { symbol: vix.symbol, range: vix.range };
  // A newer load of either kind finishes this one's dim.
  if (!background) vix.busyDone = uiBusy($("vix-ix-chart"));
  let body;
  try { body = await vixFetch(`/api/vix/index?${new URLSearchParams(want)}`); }
  catch (err) { body = { available: false, reason: err.message }; }
  if (seq !== vix.seq) return;    // a newer symbol or range is on its way
  vix.busyDone?.();
  vix.busyDone = null;
  const showing = vix.ix?.available && vix.ix.symbol === want.symbol && vix.ix.range === want.range;
  if (background && !body.available && showing) {
    vix.ixFailed = vixFailedNote(body.reason, vix.ix.fetchedAt);
  } else {
    vix.ix = { ...body, fetchedAt: Date.now() };
    vix.ixFailed = null;
  }
  if (state.view === "vix") renderVixIndex();
}

/** The note under a chart whose timed refresh failed. */
function vixFailedNote(reason, fetchedAt) {
  const at = (ms) => { const t = new Date(ms); return `${tzStamp(t)} ${tzTag(t)}`; };
  return `The refresh at ${at(Date.now())} failed (${reason || "no reason given"}); ` +
    `this is the chart from ${at(fetchedAt)}.`;
}

function startVixTimer() {
  stopVixTimer();
  vix.timer = setInterval(() => {
    if (state.view === "vix" && !document.hidden && !mktPaused()) loadVix({ background: true });
  }, VIX_TICK_MS);
}

function stopVixTimer() {
  clearInterval(vix.timer);
  vix.timer = null;
}

/** Draw both charts from what is loaded. */
function renderVix() {
  renderVixTerm();
  renderVixIndex();
}

/** A card's "unavailable" or "loading" block. */
function vixNoData(what, d) {
  if (!d) return `<div class="nodata">Loading ${esc(what)}…</div>`;
  return `<div class="nodata"><div>${esc(what)} unavailable<br><span class="small">${esc(d.reason || "no reason given")}</span></div></div>`;
}

/* ------------------------------------------------------- term structure */

/** Every horizontal line the payload offers: index levels, then HV. */
const vixLines = (d) => [...(d.indexes || []), ...(d.hv || [])];

function renderVixTerm() {
  const host = $("vix-ts-chart");
  const d = vix.ts;
  if (!d || !d.available) {
    host.innerHTML = vixNoData("VIX futures term structure", d);
    ["vix-ts-sub", "vix-ts-chips", "vix-ts-legend", "vix-ts-notes"].forEach((id) => { $(id).innerHTML = ""; });
    $("vix-ts-asof").textContent = "";
    return;
  }
  const pts = d.contracts.filter((p) => vixOk(p.last));
  if (!pts.length) {
    host.innerHTML = vixNoData("VIX futures term structure", { reason: "no contract carried a price" });
    return;
  }

  $("vix-ts-asof").textContent = `trade date ${VIX_DATE_FMT.format(vixDate(d.trade_date))}`;
  vixTermLegend(d);
  vixTermChips(d);
  const live = (d.indexes || []).filter((i) => i.source === "schwab");
  $("vix-ts-sub").textContent =
    `Futures: CBOE end-of-day files (last trade, or settlement where none). ` +
    `Index lines: ${live.length ? vixAsOf(live[0]) : "CBOE daily close"}. HV: S&P 500, CBOE close.`;
  $("vix-ts-notes").innerHTML = [vix.tsFailed, ...(d.notes || [])].filter(Boolean).map((n) => `<div>${esc(n)}</div>`).join("");

  const n = d.contracts.length;
  const W = Math.max(host.clientWidth || 640, 360);
  const H = 360;
  const padL = 46, padR = 86, padT = 24, padB = 44;
  const innerW = W - padL - padR, innerH = H - padT - padB;
  const right = padL + innerW, bottom = padT + innerH;
  const x = (i) => padL + (i + 0.5) * (innerW / n);

  // The scale covers everything on screen, as cboe.com's does: a line the
  // reader switched on is never drawn off the plot.
  const vals = [];
  d.contracts.forEach((p) => {
    if (vixShown("last") && vixOk(p.last)) vals.push(p.last);
    if (vixShown("settle") && vixOk(p.settle)) vals.push(p.settle);
    if (vixShown("prev_close") && vixOk(p.prev_close)) vals.push(p.prev_close);
    if (vixShown("range")) [p.high, p.low].forEach((v) => { if (vixOk(v)) vals.push(v); });
  });
  const lines = vixLines(d).filter((l) => vixShown(l.key) && vixOk(l.value));
  lines.forEach((l) => vals.push(l.value));
  if (!vals.length) pts.forEach((p) => vals.push(p.last));
  let lo = Math.min(...vals), hi = Math.max(...vals);
  const pad = Math.max((hi - lo) * 0.12, 0.05);
  lo -= pad; hi += pad;
  const step = vixNiceStep(hi - lo, 7);
  const dec = vixDecimals(step);
  lo = Math.floor(lo / step) * step; hi = Math.ceil(hi / step) * step;
  const y = (v) => bottom - ((v - lo) / (hi - lo)) * innerH;

  const parts = [];
  vixTicks(lo, hi, step).forEach((v) => {
    const gy = y(v).toFixed(1);
    parts.push(`<line class="grid-line" x1="${padL}" x2="${right}" y1="${gy}" y2="${gy}"/>`);
    parts.push(`<text class="axis-label" x="${padL - 6}" y="${(+gy + 3).toFixed(1)}" text-anchor="end">${v.toFixed(dec)}</text>`);
  });
  parts.push(`<text class="axis-title" transform="translate(11 ${(padT + innerH / 2).toFixed(0)}) rotate(-90)" text-anchor="middle">Volatility</text>`);

  // Month labels, with the year on the first contract and on each January,
  // and days to expiry beneath.
  d.contracts.forEach((p, i) => {
    const cx = x(i).toFixed(1);
    const yr = i === 0 || p.month === "Jan" ? ` ’${String(p.year).slice(2)}` : "";
    parts.push(`<text class="vx-month" x="${cx}" y="${bottom + 16}" text-anchor="middle">${esc(p.month)}${yr}</text>`);
    parts.push(`<text class="axis-label" x="${cx}" y="${bottom + 29}" text-anchor="middle">${vixOk(p.dte) ? `${p.dte}d` : ""}</text>`);
  });
  parts.push(`<text class="axis-title" x="${(padL + innerW / 2).toFixed(0)}" y="${H - 2}" text-anchor="middle">Future month · days to expiry</text>`);

  // Horizontal lines, labelled in the right margin, the labels spread apart.
  const ly = vixSpread(lines.map((l) => y(l.value)), 12, padT + 4, bottom);
  lines.forEach((l, k) => {
    const gy = y(l.value).toFixed(1);
    parts.push(`<g class="vx-line vx-${esc(l.key)}"><line x1="${padL}" x2="${right}" y1="${gy}" y2="${gy}"/>` +
      `<text x="${right + 6}" y="${(ly[k] + 3.5).toFixed(1)}">${esc(l.label)} ${vixFix(l.value)}</text>` +
      `<title>${esc(l.label)} ${vixFix(l.value)}: ${esc(l.what || "")} (${esc(vixAsOf(l))})</title></g>`);
  });

  // Day range: a high-low bar with the open as a tick to its left.
  if (vixShown("range")) d.contracts.forEach((p, i) => {
    if (!vixOk(p.high) || !vixOk(p.low)) return;
    const cx = x(i);
    parts.push(`<g class="vx-range"><line x1="${cx.toFixed(1)}" x2="${cx.toFixed(1)}" y1="${y(p.high).toFixed(1)}" y2="${y(p.low).toFixed(1)}"/>` +
      (vixOk(p.open) ? `<line x1="${(cx - 5).toFixed(1)}" x2="${cx.toFixed(1)}" y1="${y(p.open).toFixed(1)}" y2="${y(p.open).toFixed(1)}"/>` : "") + `</g>`);
  });

  const path = (key) => {
    const seg = d.contracts.map((p, i) => (vixOk(p[key]) ? `${x(i).toFixed(1)},${y(p[key]).toFixed(1)}` : null)).filter(Boolean);
    return seg.length > 1 ? `M${seg.join("L")}` : "";
  };
  if (vixShown("prev_close")) {
    parts.push(`<path class="vx-series vx-prev" d="${path("prev_close")}"/>`);
    d.contracts.forEach((p, i) => { if (vixOk(p.prev_close)) parts.push(`<circle class="vx-dot vx-prev" cx="${x(i).toFixed(1)}" cy="${y(p.prev_close).toFixed(1)}" r="2.5"/>`); });
  }
  if (vixShown("settle")) {
    parts.push(`<path class="vx-series vx-settle" d="${path("settle")}"/>`);
    d.contracts.forEach((p, i) => { if (vixOk(p.settle)) parts.push(`<circle class="vx-dot vx-settle" cx="${x(i).toFixed(1)}" cy="${y(p.settle).toFixed(1)}" r="2.5"/>`); });
  }
  if (vixShown("last")) {
    parts.push(`<path class="vx-series vx-last" d="${path("last")}"/>`);
    d.contracts.forEach((p, i) => {
      if (!vixOk(p.last)) return;
      const cx = x(i), cy = y(p.last);
      const hollow = p.last_source !== "trade";
      parts.push(`<circle class="vx-dot vx-last${hollow ? " hollow" : ""}" cx="${cx.toFixed(1)}" cy="${cy.toFixed(1)}" r="4"/>`);
      // Above the point unless that would leave the plot.
      const ty = cy - 10 < padT ? cy + 17 : cy - 10;
      parts.push(`<text class="vx-value" x="${cx.toFixed(1)}" y="${ty.toFixed(1)}" text-anchor="middle">${p.last.toFixed(3)}</text>`);
    });
  }

  // One hit column per contract, for the tooltip.
  const colW = innerW / n;
  d.contracts.forEach((p, i) => {
    parts.push(`<rect class="hit" data-i="${i}" x="${(padL + i * colW).toFixed(1)}" y="${padT}" width="${colW.toFixed(1)}" height="${innerH}"/>`);
  });

  host.innerHTML = `<svg viewBox="0 0 ${W} ${H}" width="${W}" height="${H}" role="img" aria-label="VIX futures term structure, ${esc(d.trade_date)}">${parts.join("")}</svg>`;
  const svg = host.querySelector("svg");
  svg.querySelectorAll(".hit").forEach((r) => {
    r.addEventListener("pointerenter", (ev) => vixTermTip(ev, d.contracts[+r.dataset.i]));
    r.addEventListener("pointermove", (ev) => vixTipMove(ev));
    r.addEventListener("pointerleave", vixTipHide);
  });
}

/** The legend: a toggle per series and line, strike-through when off, with
 *  each line's value; bid and ask disabled with the reason. */
function vixTermLegend(d) {
  const btn = (key, label, cls, title, disabled = false) =>
    `<button type="button" data-key="${esc(key)}" class="vx-key ${cls}" aria-pressed="${!disabled && vixShown(key)}"` +
    `${disabled ? " disabled" : ""} title="${esc(title)}"><span class="vx-swatch"></span>${label}</button>`;
  const futures = VIX_SERIES.map((s) => btn(s.key, esc(s.label), `vx-${s.key === "prev_close" ? "prev" : s.key}`, s.label));
  const unavailable = Object.entries(d.unavailable || {}).map(([k, why]) =>
    btn(k, esc(k[0].toUpperCase() + k.slice(1)), "vx-na", `${k}: ${why}`, true));
  const lines = vixLines(d).map((l) =>
    btn(l.key, `${esc(l.label)} <b>${vixFix(l.value)}</b>`, `vx-line vx-${esc(l.key)}`,
      `${l.label}: ${l.what || ""} (${vixAsOf(l)})`, !vixOk(l.value)));
  $("vix-ts-legend").innerHTML =
    `<div class="vx-group"><span class="k">Futures</span><div class="vx-keys">${futures.join("")}${unavailable.join("")}</div></div>` +
    `<div class="vx-group"><span class="k">Indexes</span><div class="vx-keys">${lines.slice(0, (d.indexes || []).length).join("")}</div></div>` +
    `<div class="vx-group"><span class="k">Realised</span><div class="vx-keys">${lines.slice((d.indexes || []).length).join("")}</div></div>`;
}

/** The spreads a reader looks for first. M2 above M1 is contango. */
function vixTermChips(d) {
  const s = d.summary || {};
  const shape = vixOk(s.m1_m2) ? (s.m1_m2 > 0 ? "contango" : s.m1_m2 < 0 ? "backwardation" : "flat") : "";
  const chip = (k, v, sub) => `<div class="vx-chip"><span class="k">${k}</span><b>${v}</b>${sub ? `<span class="muted">${sub}</span>` : ""}</div>`;
  $("vix-ts-chips").innerHTML = [
    chip(`Front (${esc(s.front || "—")})`, vixFix(s.m1, 3), ""),
    chip("M2 − M1", vixSigned(s.m1_m2, 3), vixOk(s.m1_m2_pct) ? `${vixSigned(s.m1_m2_pct, 2)}% · ${shape}` : ""),
    chip("M1 − VIX", vixSigned(s.m1_vix, 2), vixOk(s.vix) ? `VIX ${vixFix(s.vix)}` : ""),
  ].join("");
}

function vixTermTip(ev, p) {
  const tip = $("tooltip");
  const row = (k, v) => `<div class="tt-row"><span>${k}</span><b>${v}</b></div>`;
  tip.innerHTML = `<div class="tt-strike">${esc(p.symbol)} · ${esc(p.label)}</div>` +
    row("Expires", `${VIX_DAY_FMT.format(vixDate(p.expiry))} (${p.dte}d)`) +
    row(p.last_source === "trade" ? "Last" : "Last (settle; no trade)", vixFix(p.last, 3)) +
    row("Settle", vixFix(p.settle, 4)) +
    row("Change (settle)", vixSigned(p.change, 4)) +
    row("Previous close", vixFix(p.prev_close, 3)) +
    row("Open · High · Low", `${vixFix(p.open)} · ${vixFix(p.high)} · ${vixFix(p.low)}`) +
    row("Volume", vixInt(p.volume)) +
    row("Open interest", vixInt(p.open_interest));
  tip.classList.add("on");
  vixTipMove(ev);
}

function vixTipMove(ev) {
  const tip = $("tooltip");
  const w = tip.offsetWidth || 200, h = tip.offsetHeight || 160;
  const left = ev.clientX + 16 + w > innerWidth ? ev.clientX - w - 16 : ev.clientX + 16;
  const top = Math.min(ev.clientY + 12, innerHeight - h - 8);
  tip.style.left = `${Math.max(8, left)}px`;
  tip.style.top = `${Math.max(8, top)}px`;
}

function vixTipHide() { $("tooltip").classList.remove("on"); }

/* ---------------------------------------------------------- index chart */

function renderVixIndex() {
  const host = $("vix-ix-chart");
  const d = vix.ix;
  if (vix.ix?.symbols) vixTabs();
  if (!d || !d.available) {
    host.innerHTML = vixNoData(`${vix.symbol} history`, d);
    $("vix-ix-legend").innerHTML = "";
    $("vix-ix-notes").innerHTML = "";
    vix.geom = null;
    return;
  }
  const n = d.close.length;
  const W = Math.max(host.clientWidth || 640, 360);
  const padL = 8, padR = 58;
  const innerW = W - padL - padR, right = padL + innerW;
  const pTop = 8, pH = 250, gap = 10, rH = 92, axisH = 22;
  const pBot = pTop + pH, rTop = pBot + gap, rBot = rTop + rH;
  const H = rBot + axisH;
  const bw = innerW / Math.max(n, 1);
  const x = (i) => padL + (i + 0.5) * bw;
  const body = Math.max(1, Math.min(bw * 0.66, 12));

  let lo = Infinity, hi = -Infinity;
  for (let i = 0; i < n; i++) { lo = Math.min(lo, d.low[i]); hi = Math.max(hi, d.high[i]); }
  // The 200-week line shares the price axis: it is a price.
  d.sma200w.forEach((v) => { if (vixOk(v)) { lo = Math.min(lo, v); hi = Math.max(hi, v); } });
  const headroom = (hi - lo) * 0.06 || 1;
  lo = Math.max(0, lo - headroom); hi += headroom;
  const py = (v) => pBot - ((v - lo) / (hi - lo)) * pH;
  const ry = (v) => rBot - (v / 100) * rH;

  const parts = [];
  const step = vixNiceStep(hi - lo, 8);
  const dec = Math.max(2, vixDecimals(step));
  vixTicks(lo, hi, step).forEach((v) => {
    const gy = py(v).toFixed(1);
    parts.push(`<line class="grid-line" x1="${padL}" x2="${right}" y1="${gy}" y2="${gy}"/>`);
    parts.push(`<text class="axis-label" x="${right + 6}" y="${(+gy + 3).toFixed(1)}">${v.toFixed(dec)}</text>`);
  });

  // Candles.
  for (let i = 0; i < n; i++) {
    const cls = d.close[i] >= d.open[i] ? "candle-up" : "candle-dn";
    const cx = x(i).toFixed(1);
    parts.push(`<line class="wick ${cls}" x1="${cx}" x2="${cx}" y1="${py(d.high[i]).toFixed(1)}" y2="${py(d.low[i]).toFixed(1)}"/>`);
    const yo = py(d.open[i]), yc = py(d.close[i]);
    parts.push(`<rect class="${cls}" x="${(x(i) - body / 2).toFixed(1)}" y="${Math.min(yo, yc).toFixed(1)}" width="${body.toFixed(1)}" height="${Math.max(Math.abs(yc - yo), 0.8).toFixed(1)}"/>`);
  }

  // The 200-week average.
  const run = [];
  d.sma200w.forEach((v, i) => { if (vixOk(v)) run.push(`${x(i).toFixed(1)},${py(v).toFixed(1)}`); });
  if (run.length > 1) parts.push(`<path class="vx-sma" d="M${run.join("L")}"/>`);

  // Last close: a dotted line across and a solid tag on the axis; the
  // 200-week value tagged beside it, both kept apart.
  const last = d.close[n - 1];
  const up = n > 1 ? last >= d.close[n - 2] : true;
  parts.push(`<line class="vx-lastline" x1="${padL}" x2="${right}" y1="${py(last).toFixed(1)}" y2="${py(last).toFixed(1)}"/>`);
  const tags = [{ v: last, c: up ? "var(--pos)" : "var(--neg)", solid: true }];
  const smaLast = d.sma200w[n - 1];
  if (vixOk(smaLast)) tags.push({ v: smaLast, c: "var(--ma-200)", solid: false });
  const tagY = vixSpread(tags.map((t) => py(t.v)), 16, pTop + 8, pBot - 8);
  tags.forEach((t, k) => {
    parts.push(`<g class="ttag${t.solid ? " solid" : ""}" style="--c:${t.c}"><rect x="${right + 1}" y="${(tagY[k] - 8).toFixed(1)}" width="${padR - 3}" height="16" rx="3"/>` +
      `<text x="${right + 6}" y="${(tagY[k] + 3.5).toFixed(1)}">${t.v.toFixed(2)}</text></g>`);
  });

  // RSI 14 with its 30/70 band and the 50 midline.
  parts.push(`<rect class="vx-rsi-band" x="${padL}" y="${ry(70).toFixed(1)}" width="${innerW}" height="${(ry(30) - ry(70)).toFixed(1)}"/>`);
  [70, 50, 30].forEach((g) => {
    parts.push(`<line class="vx-rsi-guide" x1="${padL}" x2="${right}" y1="${ry(g).toFixed(1)}" y2="${ry(g).toFixed(1)}"/>`);
    parts.push(`<text class="axis-label" x="${right + 6}" y="${(ry(g) + 3).toFixed(1)}">${g}</text>`);
  });
  const rsiPts = [];
  d.rsi.forEach((v, i) => { if (vixOk(v)) rsiPts.push(`${x(i).toFixed(1)},${ry(v).toFixed(1)}`); });
  if (rsiPts.length > 1) parts.push(`<path class="vx-rsi" d="M${rsiPts.join("L")}"/>`);
  const rLast = d.rsi[n - 1];
  if (vixOk(rLast)) {
    parts.push(`<g class="ttag" style="--c:var(--series-violet)"><rect x="${right + 1}" y="${(ry(rLast) - 8).toFixed(1)}" width="${padR - 3}" height="16" rx="3"/>` +
      `<text x="${right + 6}" y="${(ry(rLast) + 3.5).toFixed(1)}">${rLast.toFixed(2)}</text></g>`);
  }
  parts.push(`<text class="vx-pane-title" x="${padL + 4}" y="${rTop + 11}">RSI 14</text>`);

  parts.push(...vixDateAxis(d, x, rBot, n, pTop));
  parts.push(`<g class="vx-xhair" data-vxhair style="display:none"><line class="vx-xh-v" y1="${pTop}" y2="${rBot}"/><line class="vx-xh-h" x1="${padL}" x2="${right}"/></g>`);

  host.innerHTML = `<svg viewBox="0 0 ${W} ${H}" width="${W}" height="${H}" role="img" aria-label="${esc(d.label)}, daily">${parts.join("")}</svg>`;
  vix.geom = { padL, innerW, bw, n, pTop, pBot, rTop, rBot, right };
  vixIndexLegend(vix.hover);
  $("vix-ix-notes").innerHTML = [...(vix.ixFailed ? [esc(vix.ixFailed)] : []),
    `Source: ${esc(d.source)}. History from ${esc(VIX_DAY_FMT.format(vixDate(d.history.first)))}; ` +
    `RSI and the 200-week average are computed over all of it.`, ...(d.notes || []).map(esc)].map((t) => `<div>${t}</div>`).join("");
}

/** Month labels at month starts (the year at each January), placed first so
 *  they always show; with room, day-of-month labels between them. Years
 *  only on long ranges. */
function vixDateAxis(d, x, axisTop, n, plotTop) {
  const out = [];
  const dates = d.time.map(vixDate);
  const months = new Set(dates.map((t) => `${t.getUTCFullYear()}-${t.getUTCMonth()}`)).size;
  const yearsOnly = months > 30;
  const MIN_GAP = 30;
  const placed = [];
  const label = (i, text, cls) => {
    const lx = x(i);
    if (placed.some((p) => Math.abs(p - lx) < MIN_GAP)) return;
    placed.push(lx);
    out.push(`<line class="grid-line" x1="${lx.toFixed(1)}" x2="${lx.toFixed(1)}" y1="${plotTop}" y2="${axisTop}"/>`);
    out.push(`<text class="axis-label date${cls}" x="${lx.toFixed(1)}" y="${axisTop + 14}" text-anchor="middle">${text}</text>`);
  };
  const starts = [];
  for (let i = 1; i < n; i++) {
    const t = dates[i], p = dates[i - 1];
    if (t.getUTCFullYear() !== p.getUTCFullYear()) starts.push([i, String(t.getUTCFullYear())]);
    else if (!yearsOnly && t.getUTCMonth() !== p.getUTCMonth()) starts.push([i, VIX_MONTH_FMT.format(t)]);
  }
  starts.forEach(([i, text]) => label(i, text, " year"));
  if (!yearsOnly && n <= 70) {
    for (let i = 0; i < n; i++) if (i % 5 === 2) label(i, String(dates[i].getUTCDate()), "");
  }
  return out;
}

/** The header: the index, the hovered (or last) bar's OHLC and change, the
 *  200-week value and RSI. */
function vixIndexLegend(i) {
  const d = vix.ix;
  if (!d?.available) return;
  const n = d.close.length;
  const k = i === null || i === undefined ? n - 1 : Math.max(0, Math.min(n - 1, i));
  const prev = k > 0 ? d.close[k - 1] : null;
  const chg = vixOk(prev) ? d.close[k] - prev : null;
  const pct = vixOk(prev) ? (d.close[k] / prev - 1) * 100 : null;
  const cls = vixOk(chg) ? (chg >= 0 ? "up" : "dn") : "";
  const liveTag = d.live && k === n - 1 ? ` <span class="badge tone-success">live</span>` : "";
  $("vix-ix-legend").innerHTML =
    `<div class="tl-row tl-head"><span class="tl-sym">${esc(d.label)}</span><span class="tl-when">${esc(VIX_DATE_FMT.format(vixDate(d.time[k])))}</span>` +
    `<span class="muted">1D · CBOE</span>${liveTag}</div>` +
    `<div class="tl-row"><span class="tl-item">O <b>${vixFix(d.open[k])}</b></span><span class="tl-item">H <b>${vixFix(d.high[k])}</b></span>` +
    `<span class="tl-item">L <b>${vixFix(d.low[k])}</b></span><span class="tl-item">C <b>${vixFix(d.close[k])}</b></span>` +
    `<span class="tl-chg ${cls}">${vixSigned(chg)} (${vixSigned(pct)}%)</span></div>` +
    `<div class="tl-row"><span class="tl-item"><span class="r-dot" style="background:var(--ma-200)"></span>200 Week <b>${vixFix(d.sma200w[k])}</b></span>` +
    `<span class="tl-item"><span class="r-dot" style="background:var(--series-violet)"></span>RSI 14 <b>${vixFix(d.rsi[k])}</b></span></div>`;
}

/** Crosshair and hover readout on the index chart. The listeners are on the
 *  host, so a re-render (which replaces the SVG) keeps them. */
function vixAttachIndex(host) {
  const move = (ev) => {
    const g = vix.geom, svg = host.querySelector("svg");
    if (!g || !svg) return;
    const box = svg.getBoundingClientRect();
    const sx = ((ev.clientX - box.left) / box.width) * svg.viewBox.baseVal.width;
    const sy = ((ev.clientY - box.top) / box.height) * svg.viewBox.baseVal.height;
    const i = Math.floor((sx - g.padL) / g.bw);
    if (i < 0 || i >= g.n || sy < g.pTop || sy > g.rBot) return leave();
    vix.hover = i;
    const xh = svg.querySelector("[data-vxhair]");
    const cx = (g.padL + (i + 0.5) * g.bw).toFixed(1);
    xh.style.display = "";
    xh.querySelector(".vx-xh-v").setAttribute("x1", cx);
    xh.querySelector(".vx-xh-v").setAttribute("x2", cx);
    const h = xh.querySelector(".vx-xh-h");
    h.setAttribute("y1", sy.toFixed(1)); h.setAttribute("y2", sy.toFixed(1));
    vixIndexLegend(i);
  };
  const leave = () => {
    vix.hover = null;
    const xh = host.querySelector("[data-vxhair]");
    if (xh) xh.style.display = "none";
    vixIndexLegend(null);
  };
  host.addEventListener("pointermove", move);
  host.addEventListener("pointerleave", leave);
}
