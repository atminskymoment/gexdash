/* gexdash Gamma History view: net dealer gamma per day, one chart each for
 * SPX and QQQ.
 *
 * One line per chart, from one source at a time: an imported CSV (for SPX,
 * SqueezeMetrics' published file) or gexdash's own stored snapshots. The two
 * are different models at different scales, so they are tabs, never a splice.
 * Days are placed by date, and the line breaks over a gap of more than
 * GH_GAP_DAYS: a straight line across missed sessions would read as data.
 *
 * Data: /api/gamma/history and /api/gamma/import (gamma.py); this file only
 * draws and trims to the range.
 *
 * Load order: after vix.js, whose axis, tooltip and fetch helpers it uses, and
 * before app.js; only defines things. app.js calls initGamma(), loadGamma()
 * and renderGamma(). Every top-level name carries a gh/GH_ prefix or ends in
 * Gamma. `$`, `esc` and `state` come from app.js, so only at call time.
 */

const GH_SYMBOLS = ["SPX", "QQQ"];
const GH_RANGES = [
  { key: "1Y", label: "1Y", days: 365 },
  { key: "3Y", label: "3Y", days: 1096 },
  { key: "2019", label: "Since 2019", from: "2019-01-01" },
  { key: "All", label: "All" },
];
const GH_STORE_KEY = "gexdash-gamma";
/** The longest closure in SqueezeMetrics' file since 2011 is 5 calendar days. */
const GH_GAP_DAYS = 5;
/** Up to this many days on screen, each one is marked. */
const GH_DOTS_MAX = 40;
const GH_DAY = 86_400_000;
/** Reload on returning to the view after this long; the data is daily. */
const GH_STALE_MS = 10 * 60_000;
/** Page files are read from disk but routes are fixed at startup, so a server
 *  started before an update serves this view without its API. */
const GH_OLD_SERVER = "gexdash is still running an older version without this view's data. Restart it, then reload this page.";
const GH_LINKS = { SPX: { href: "https://squeezemetrics.com/monitor/dix", text: "Get the latest CSV" } };

const gh = {
  data: {},          // symbol -> /api/gamma/history payload
  source: {},        // symbol -> chosen source, or absent for auto
  range: "2019",
  message: {},       // symbol -> result of the last import
  geom: {},          // symbol -> what the hover needs
  loadedAt: 0,
  seq: 0,
};

/* ---------------------------------------------------------- pure helpers */

/** Dollars as billions, negatives in parentheses: "13.7B", "(4.6B)", "0.0". */
function ghMoney(v, d = 1) {
  if (v === null || v === undefined || !Number.isFinite(v)) return "—";
  const s = (Math.abs(v) / 1e9).toFixed(d);
  if (Number(s) === 0) return (0).toFixed(d);
  return v < 0 ? `(${s}B)` : `${s}B`;
}

const ghTime = (iso) => Date.parse(`${iso}T00:00:00Z`);

/** Index of the first day inside a range that ends at the last day. */
function ghRangeStart(dates, key) {
  const r = GH_RANGES.find((x) => x.key === key) || {};
  const from = r.from ? ghTime(r.from) : r.days ? ghTime(dates[dates.length - 1]) - r.days * GH_DAY : -Infinity;
  const i = dates.findIndex((d) => ghTime(d) >= from);
  return i < 0 ? 0 : i;
}

/** Runs of days with no gap over `maxDays`, as [first, last] index pairs. */
function ghSegments(dates, maxDays = GH_GAP_DAYS) {
  const out = [];
  let a = 0;
  for (let i = 1; i <= dates.length; i++) {
    if (i < dates.length && ghTime(dates[i]) - ghTime(dates[i - 1]) <= maxDays * GH_DAY) continue;
    if (dates.length) out.push([a, i - 1]);
    a = i;
  }
  return out;
}

/** Share of the other days with a lower value, 0-100; null under 60 days,
 *  where a percentile says more than the data does. */
function ghPercentile(values) {
  if (values.length < 60) return null;
  const last = values[values.length - 1];
  return (values.slice(0, -1).filter((v) => v < last).length / (values.length - 1)) * 100;
}

/** At most `max` axis dates: month starts at an even step, or single days when
 *  the span is under about two months. */
function ghDateTicks(t0, t1, max) {
  const days = (t1 - t0) / GH_DAY;
  const out = [];
  if (days < 62) {
    const step = Math.max(1, Math.ceil(days / max));
    for (let t = t0; t <= t1; t += step * GH_DAY) {
      out.push({ t, label: new Date(t).toLocaleDateString("en-US", { month: "short", day: "numeric", timeZone: "UTC" }) });
    }
    return out;
  }
  const a = new Date(t0), b = new Date(t1);
  const first = a.getUTCFullYear() * 12 + a.getUTCMonth() + (a.getUTCDate() > 1 ? 1 : 0);
  const last = b.getUTCFullYear() * 12 + b.getUTCMonth();
  const step = [1, 2, 3, 6, 12, 24, 36].find((s) => (last - first) / s + 1 <= max) || 60;
  for (let m = Math.ceil(first / step) * step; m <= last; m += step) {
    const d = new Date(Date.UTC(Math.floor(m / 12), m % 12, 1));
    out.push({ t: +d, label: `${d.toLocaleDateString("en-US", { month: "short", timeZone: "UTC" })} ’${String(d.getUTCFullYear()).slice(2)}` });
  }
  return out;
}

/** Index of the day nearest to time `t` (dates ascending). */
function ghNearest(times, t) {
  let lo = 0, hi = times.length - 1;
  while (lo < hi) {
    const mid = (lo + hi) >> 1;
    if (times[mid] < t) lo = mid + 1; else hi = mid;
  }
  return lo > 0 && t - times[lo - 1] <= times[lo] - t ? lo - 1 : lo;
}

/* ------------------------------------------------------------- controls */

function ghRemember() {
  storeSet(GH_STORE_KEY, JSON.stringify({ source: gh.source, range: gh.range }));
}

/** Build the two cards and wire them. Called once by app.js at startup. */
function initGamma() {
  try {
    const saved = JSON.parse(storeGet(GH_STORE_KEY) || "{}");
    if (saved.source && typeof saved.source === "object") gh.source = saved.source;
    if (GH_RANGES.some((r) => r.key === saved.range)) gh.range = saved.range;
  } catch { /* a bad stored value is "nothing saved" */ }

  $("gh-cards").innerHTML = GH_SYMBOLS.map((s) => {
    const link = GH_LINKS[s];
    return `<section class="card vix-card" aria-labelledby="gh-title-${s}">
      <div class="tech-toolbar">
        <h2 class="gh-title" id="gh-title-${s}">${s} – Gamma, History (Dealer Agg)</h2>
        <span class="grow"></span>
        <div class="seg" id="gh-source-${s}" role="tablist" aria-label="${s} source"></div>
        <div class="seg" id="gh-range-${s}" role="tablist" aria-label="Range"></div>
      </div>
      <div class="vix-chips" id="gh-chips-${s}"></div>
      <div class="vix-plot gh-plot" id="gh-chart-${s}"></div>
      <div class="gh-foot muted small"><span id="gh-src-${s}"></span><span class="grow"></span><span id="gh-asof-${s}"></span></div>
      <div class="muted small vix-notes" id="gh-notes-${s}"></div>
      <div class="gh-import small">
        <button type="button" class="btn-ghost" id="gh-import-${s}" title="Any CSV with a date column and a gex column in dollars">Import CSV</button>
        <input type="file" id="gh-file-${s}" accept=".csv,text/csv" hidden aria-label="${s} gamma CSV">
        ${link ? `<a href="${link.href}" target="_blank" rel="noopener">${link.text} ↗</a>` : ""}
        <span id="gh-msg-${s}" role="status"></span>
      </div>
    </section>`;
  }).join("");

  GH_SYMBOLS.forEach((s) => {
    $(`gh-source-${s}`).addEventListener("click", (ev) => {
      const b = ev.target.closest("button[data-k]");
      if (!b) return;
      gh.source[s] = b.dataset.k;
      ghRemember();
      ghFetch(s);
    });
    $(`gh-range-${s}`).addEventListener("click", (ev) => {
      const b = ev.target.closest("button[data-k]");
      if (!b) return;
      gh.range = b.dataset.k;      // shared, so the two charts cover the same dates
      ghRemember();
      renderGamma();
    });
    $(`gh-import-${s}`).addEventListener("click", () => $(`gh-file-${s}`).click());
    $(`gh-file-${s}`).addEventListener("change", (ev) => {
      const f = ev.target.files[0];
      ev.target.value = "";        // so the same file can be chosen again
      if (f) ghImport(s, f);
    });
    ghAttachHover(s);
  });
}

async function ghImport(s, file) {
  let text;
  try {
    const res = await fetch("/api/gamma/import", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ symbol: s, csv: await file.text() }),
    });
    if (res.status === 404) throw new Error(GH_OLD_SERVER);
    const body = await res.json();
    if (!res.ok) throw new Error(body.detail || `HTTP ${res.status}`);
    text = `Imported ${body.count.toLocaleString("en-US")} days, ${body.first} to ${body.last}.`;
    gh.source[s] = "imported";
    ghRemember();
  } catch (err) {
    text = `Not imported: ${err.message}`;
  }
  gh.message[s] = text;
  await ghFetch(s);
}

/* ---------------------------------------------------------------- fetch */

/** One symbol's series. A reply is dropped if its source is no longer the one
 *  chosen, which is how a slow fetch cannot undo a tab click. */
async function ghFetch(s, { record = false } = {}) {
  const source = gh.source[s] || "auto";
  let body;
  try { body = await vixFetch(`/api/gamma/history?${new URLSearchParams({ symbol: s, source, record })}`); }
  catch (err) { body = { available: false, reason: err.message }; }
  if (body.reason === "Not Found") body.reason = GH_OLD_SERVER;
  if (source !== (gh.source[s] || "auto")) return;
  gh.data[s] = body;
  if (state.view === "gamma") ghRender(s);
}

/** Draw what is stored first, then have the server record the current session
 *  (a chain fetch, so slower) one symbol at a time, and redraw. */
async function loadGamma() {
  if (Date.now() - gh.loadedAt < GH_STALE_MS) return;
  gh.loadedAt = Date.now();
  await Promise.all(GH_SYMBOLS.map((s) => ghFetch(s)));
  for (const s of GH_SYMBOLS) await ghFetch(s, { record: true });
}

/* ----------------------------------------------------------------- draw */

function renderGamma() { GH_SYMBOLS.forEach(ghRender); }

function ghTabs(s, d) {
  const tabs = (items, current) => items.map((i) =>
    `<button role="tab" data-k="${esc(i.key)}" aria-selected="${i.key === current}"${i.title ? ` title="${esc(i.title)}"` : ""}>${esc(i.label)}</button>`).join("");
  const sources = d?.sources || [];
  $(`gh-source-${s}`).hidden = sources.length < 2;
  $(`gh-source-${s}`).innerHTML = tabs(sources.map((x) => ({
    ...x, title: x.count ? `${x.count.toLocaleString("en-US")} days, ${x.first} to ${x.last}` : "no days yet",
  })), d?.source);
  $(`gh-range-${s}`).innerHTML = tabs(GH_RANGES, gh.range);
}

function ghRender(s) {
  const host = $(`gh-chart-${s}`);
  const d = gh.data[s];
  ghTabs(s, d);
  $(`gh-notes-${s}`).innerHTML = (d?.notes || []).map((n) => `<div>${esc(n)}</div>`).join("");
  $(`gh-msg-${s}`).textContent = gh.message[s] || "";
  if (!d || !d.available) {
    host.innerHTML = vixNoData(`${s} gamma history`, d);
    ["chips", "src", "asof"].forEach((k) => { $(`gh-${k}-${s}`).innerHTML = ""; });
    gh.geom[s] = null;
    return;
  }

  const from = ghRangeStart(d.date, gh.range);
  const dates = d.date.slice(from), vals = d.gex.slice(from);
  const n = dates.length, times = dates.map(ghTime), last = vals[n - 1];
  const W = Math.max(host.clientWidth || 900, 360), H = 340;
  const padL = 58, padR = 74, padT = 14, padB = 30;
  const right = W - padR, bottom = H - padB, innerW = right - padL, innerH = bottom - padT;

  // A single day still needs a width; a few days get a little air.
  let t0 = times[0], t1 = times[n - 1];
  if (t1 - t0 < 14 * GH_DAY) { t0 -= 7 * GH_DAY; t1 += 7 * GH_DAY; }
  const x = (t) => padL + ((t - t0) / (t1 - t0)) * innerW;

  // Zero is always on the scale: which side of it the line is on is the point.
  let lo = Math.min(0, ...vals), hi = Math.max(0, ...vals);
  const step = vixNiceStep((hi - lo || 1e9) / 1e9, 6) * 1e9;
  lo = Math.floor(lo / step) * step; hi = Math.ceil(hi / step) * step;
  if (hi === lo) hi = lo + step;
  const y = (v) => bottom - ((v - lo) / (hi - lo)) * innerH;

  const parts = [];
  const dec = Math.max(1, vixDecimals(step / 1e9));
  vixTicks(lo / 1e9, hi / 1e9, step / 1e9).forEach((v) => {
    const gy = y(v * 1e9).toFixed(1);
    parts.push(`<line class="${v === 0 ? "gh-zero" : "grid-line"}" x1="${padL}" x2="${right}" y1="${gy}" y2="${gy}"/>`);
    parts.push(`<text class="axis-label gh-axis" x="${padL - 8}" y="${(+gy + 3.5).toFixed(1)}" text-anchor="end">${ghMoney(v * 1e9, dec)}</text>`);
  });
  ghDateTicks(t0, t1, Math.max(3, Math.floor(innerW / 90))).forEach((k) => {
    parts.push(`<text class="axis-label gh-axis" x="${x(k.t).toFixed(1)}" y="${bottom + 18}" text-anchor="middle">${esc(k.label)}</text>`);
  });

  const pt = (i) => `${x(times[i]).toFixed(1)},${y(vals[i]).toFixed(1)}`;
  ghSegments(dates).forEach(([a, b]) => {
    if (b > a) parts.push(`<path class="gh-line" d="M${Array.from({ length: b - a + 1 }, (_, k) => pt(a + k)).join("L")}"/>`);
    for (let i = a; i <= b; i++) {
      if (a === b || n <= GH_DOTS_MAX) parts.push(`<circle class="gh-dot" cx="${x(times[i]).toFixed(1)}" cy="${y(vals[i]).toFixed(1)}" r="4"/>`);
    }
  });

  const ly = y(last).toFixed(1), lx = x(times[n - 1]).toFixed(1);
  parts.push(`<line class="gh-last" x1="${padL}" x2="${right}" y1="${ly}" y2="${ly}"/>`);
  parts.push(`<circle class="gh-last-dot" cx="${lx}" cy="${ly}" r="6"/>`);
  parts.push(`<text class="gh-last-text" x="${right + 12}" y="${(+ly + 4.5).toFixed(1)}">${ghMoney(last)}</text>`);
  parts.push(`<g data-ghhair style="display:none"><line class="vx-xh-v" y1="${padT}" y2="${bottom}"/><circle class="gh-hover-dot" r="4.5"/></g>`);

  host.innerHTML = `<svg viewBox="0 0 ${W} ${H}" width="${W}" height="${H}" role="img" aria-label="${s} net dealer gamma, ` +
    `${esc(d.source_label)}, ${dates[0]} to ${dates[n - 1]}, latest ${ghMoney(last)}">${parts.join("")}</svg>`;
  gh.geom[s] = { x, y, t0, t1, times, vals, from, padL, innerW, padT, bottom };

  const pct = ghPercentile(vals);
  const neg = vals.filter((v) => v < 0).length;
  const chip = (k, v, sub = "") => `<div class="vx-chip"><span class="k">${k}</span><b>${v}</b>${sub ? `<span class="muted">${sub}</span>` : ""}</div>`;
  $(`gh-chips-${s}`).innerHTML = [
    chip("Latest", ghMoney(last, 2), last < 0 ? "dealers short gamma" : last > 0 ? "dealers long gamma" : ""),
    pct === null ? "" : chip("Higher than", `${pct.toFixed(0)}%`, "of days shown"),
    chip("Negative", `${neg.toLocaleString("en-US")} of ${n.toLocaleString("en-US")}`, "days shown"),
  ].join("");
  $(`gh-src-${s}`).textContent = `Source: ${d.source_label}`;
  $(`gh-asof-${s}`).textContent = `As of: ${VIX_DATE_FMT.format(vixDate(dates[n - 1]))}`;
}

/** Crosshair and tooltip at the nearest day. The listeners are on the host,
 *  so a redraw (which replaces the SVG) keeps them. */
function ghAttachHover(s) {
  const host = $(`gh-chart-${s}`);
  const leave = () => {
    const g = host.querySelector("[data-ghhair]");
    if (g) g.style.display = "none";
    vixTipHide();
  };
  host.addEventListener("pointerleave", leave);
  host.addEventListener("pointermove", (ev) => {
    const g = gh.geom[s], svg = host.querySelector("svg"), d = gh.data[s];
    if (!g || !svg) return;
    const box = svg.getBoundingClientRect();
    const sx = ((ev.clientX - box.left) / box.width) * svg.viewBox.baseVal.width;
    if (sx < g.padL - 6 || sx > g.padL + g.innerW + 10) return leave();
    const i = ghNearest(g.times, g.t0 + ((sx - g.padL) / g.innerW) * (g.t1 - g.t0));
    const cx = g.x(g.times[i]).toFixed(1);
    const hair = svg.querySelector("[data-ghhair]");
    hair.style.display = "";
    const line = hair.querySelector("line"), dot = hair.querySelector("circle");
    line.setAttribute("x1", cx); line.setAttribute("x2", cx);
    dot.setAttribute("cx", cx); dot.setAttribute("cy", g.y(g.vals[i]).toFixed(1));
    const k = g.from + i, price = d.price?.[k], at = d.fetched_at?.[k];
    const row = (a, b) => `<div class="tt-row"><span>${a}</span><b>${b}</b></div>`;
    const t = at ? new Date(at) : null;
    $("tooltip").innerHTML = `<div class="tt-strike">${ghMoney(g.vals[i], 2)}</div>` +
      row("Day", VIX_DATE_FMT.format(vixDate(d.date[k]))) +
      (vixOk(price) ? row(s, price.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 })) : "") +
      (t ? row("Chain fetched", `${t.toLocaleDateString("en-US", { month: "short", day: "numeric", timeZone: tz.zone })} ${tzHM(t)} ${tzTag(t)}`) : "");
    $("tooltip").classList.add("on");
    vixTipMove(ev);
  });
}
