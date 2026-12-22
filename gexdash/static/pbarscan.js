"use strict";
/* gexdash P-Bars view: every open p-bar of QQQ, SPY, the 25 largest Nasdaq-100
 * holdings and the 30 Dow stocks, in one table, highest chance first. A row whose
 * chance is at least the threshold chosen is highlighted.
 *
 * Data: /api/pbars/scan (pbarscan.py), the same p-bars the Chart view's
 * P-Bars pane finds on each stock's 5-minute extended-hours bars. This file
 * only filters, sorts and draws; the server keeps a scan for two minutes.
 *
 * Load order: after pbars.js, whose labels it uses, and technicals.js and
 * vix.js, whose formatting and fetch helpers it uses; before app.js. Only
 * defines things. app.js calls initPbarScan(), loadPbarScan(),
 * renderPbarScan(), startPbarScanTimer() and stopPbarScanTimer(). Every
 * top-level name starts with ps or PS_. `$`, `esc`, `state`, storeGet and
 * storeSet come from app.js, so only at call time.
 */

const PS_STORE_KEY = "gexdash-pbarscan";
const PS_GROUPS = [
  { key: "all", label: "All" },
  { key: "etf", label: "QQQ & SPY" },
  { key: "ndx", label: "Nasdaq-100 top 25" },
  { key: "dow", label: "Dow 30" },
];
/** The two chances a p-bar carries, what each is called here, and the
 *  description its column header's info icon gives. */
const PS_BY = [
  { key: "chance", label: "By day 10", phrase: "by day 10", title: "Chance of a touch in the trading days the p-bar has left",
    tip: "The chance price touches the target in the trading days left of the 10, from distance, volatility " +
         "and time only. Prices that far away are reached about as often, so it is not an edge." },
  { key: "chance_4h", label: "Next 4 hours", phrase: "in the next 4 hours", title: "Chance of a touch in the next four trading hours",
    tip: "The chance price touches the target in the next 4 trading hours, from distance, how far this " +
         "stock usually moves at this time of day, its volatility now and how busy its last 20 bars were." },
];
/** What each other column means, for its header's info icon. */
const PS_TIPS = {
  Stock: "Click a stock to open it on the Chart view with the P-Bars pane on.",
  Side: "Up: the target is above the price, from a long upper wick. Down: below, from a long lower wick.",
  Target: "The wick's tip: the price the p-bar calls for. Once normal trading reaches it the p-bar is " +
          "closed and leaves this table.",
  Last: "The latest price: the close of the stock's last 5-minute bar.",
  "To target": "How far price has to move to reach the target, in points and in % of the last price.",
  Opened: "When the p-bar printed: the time of its 5-minute candle.",
  "Open for": "Trading days since the p-bar printed. If the target is not reached by day 10, the p-bar " +
              "expires and leaves this table.",
  Opposite: "The opposite level: as far from where the p-bar opened (the close after the wick) as the " +
            "target, the other way.",
  "First 4h": "How far price went against the target in the first 4 trading hours after the p-bar, " +
              "as % of the way to the opposite level. 100% or more: it got there in those hours. " +
              "“So far”: the 4 hours are not over yet.",
  "Opposite 4h": "The chance price reaches the opposite level in the next 4 trading hours. Once it has, " +
                 "this says when instead: the same day, or how many trading days after the p-bar printed. " +
                 "The p-bar stays open either way.",
  Note: "Confirming: the bar after the wick has not closed yet. Went opposite first: price reached the " +
        "opposite level before the target. Stored: the stock did not load; the row is from the last scan that had it.",
};
/** A small circled "i" whose tooltip (ui.js) describes a column. Focusable,
 *  so the keyboard shows it too, and labelled for screen readers. */
const psInfo = (text) =>
  `<span class="ps-info" tabindex="0" role="img" aria-label="${esc(text)}" data-tip="${esc(text)}" data-tip-side="bottom">` +
  '<svg viewBox="0 0 16 16" width="12" height="12" aria-hidden="true"><circle cx="8" cy="8" r="6.6"/>' +
  '<path d="M8 7.3v4"/><circle class="dot" cx="8" cy="4.9" r="0.9"/></svg></span>';
/** Highlight thresholds. The 4-hour chance rarely passes 50%, so lower ones
 *  are offered too. */
const PS_MINS = [30, 40, 50, 60, 70, 80];
/** A rescan every three minutes while the view is on screen; the server keeps
 *  each scan for two, so this never asks for more than one a visit. */
const PS_REFRESH_MS = 3 * 60_000;
const PS_OLD_SERVER = "gexdash is still running an older version without this view's data. Restart it, then reload this page.";

const ps = {
  data: null,          // the /api/pbars/scan payload
  group: "all",
  by: "chance",
  min: 50,
  only: false,         // highlighted rows only
  loading: false,
  timer: null,
  seq: 0,
};

/* ---------------------------------------------------------- pure helpers */

/** The rows of one group (all, etf, ndx, dow). */
function psRows(data, group) {
  const items = data?.items || [];
  if (group === "all") return items.slice();
  const members = new Set(data?.groups?.[group]?.symbols || []);
  return items.filter((r) => members.has(r.symbol));
}

/** Highest chance first; no chance last; then the nearest target. */
function psSort(rows, by) {
  const v = (r) => (Number.isFinite(r[by]) ? r[by] : -1);
  return rows.slice().sort((a, b) => v(b) - v(a) || Math.abs(a.left_pct) - Math.abs(b.left_pct));
}

/** Whether a row is highlighted: its chance by `by` is at least `min`. */
/** At or above the threshold. Never a stale row (a stock that did not load
 *  this time, listed from storage): its chance is from when it was stored. */
const psLikely = (row, by, min) => !row.stale && Number.isFinite(row[by]) && row[by] >= min;

/** A chance as text: "<2%" for the ones too small to tell apart. */
const psChance = (v) => (Number.isFinite(v) ? pbarChance(v) : "—");

/* ------------------------------------------------------------- controls */

function psRemember() {
  storeSet(PS_STORE_KEY, JSON.stringify({ group: ps.group, by: ps.by, min: ps.min, only: ps.only }));
}

/** Build the card and wire it. Called once by app.js at startup. */
function initPbarScan() {
  try {
    const saved = JSON.parse(storeGet(PS_STORE_KEY) || "{}");
    if (PS_GROUPS.some((g) => g.key === saved.group)) ps.group = saved.group;
    if (PS_BY.some((b) => b.key === saved.by)) ps.by = saved.by;
    if (PS_MINS.includes(saved.min)) ps.min = saved.min;
    ps.only = saved.only === true;
  } catch { /* a bad stored value is "nothing saved" */ }

  $("ps-root").innerHTML = `<section class="card vix-card" aria-labelledby="ps-title">
    <div class="tech-toolbar">
      <h2 class="gh-title" id="ps-title">P-Bars – QQQ & SPY · Nasdaq-100 top 25 · Dow 30</h2>
      <span class="grow"></span>
      <button type="button" class="btn btn-secondary" id="ps-rescan" data-tip="Fetch every stock's 5-minute bars again">
        <svg class="ico" viewBox="0 0 20 20" width="18" height="18" aria-hidden="true"><path d="M16 10a6 6 0 11-1.8-4.3M16 4v3.5h-3.5"/></svg><span>Rescan</span></button>
    </div>
    <div class="tech-toolbar ps-controls">
      <div class="seg" id="ps-group" role="tablist" aria-label="Stocks"></div>
      <span class="ps-k">Chance</span>
      <div class="seg" id="ps-by" role="tablist" aria-label="Chance to rank by"></div>
      <span class="ps-k">Highlight</span>
      <div class="seg" id="ps-min" role="tablist" aria-label="Highlight from"></div>
      <label class="chk"><input type="checkbox" role="switch" id="ps-only"> Highlighted only</label>
    </div>
    <div class="vix-chips" id="ps-chips"></div>
    <div class="ps-table" id="ps-table"></div>
    <div class="muted small vix-notes" id="ps-notes"></div>
  </section>`;

  const pick = (id, apply) => $(id).addEventListener("click", (ev) => {
    const b = ev.target.closest("button[data-k]");
    if (!b) return;
    apply(b.dataset.k);
    psRemember();
    renderPbarScan();
  });
  pick("ps-group", (k) => { ps.group = k; });
  pick("ps-by", (k) => { ps.by = k; });
  pick("ps-min", (k) => { ps.min = Number(k); });
  $("ps-only").addEventListener("change", (ev) => { ps.only = ev.target.checked; psRemember(); renderPbarScan(); });
  $("ps-rescan").addEventListener("click", () => loadPbarScan({ refresh: true }));
  // A stock opens the Chart view on it with the P-Bars pane on. The symbol
  // is set before the switch, so the switch makes the one fetch.
  $("ps-table").addEventListener("click", (ev) => {
    const b = ev.target.closest("button[data-sym]");
    if (b) psOpenChart(b.dataset.sym);
  });
}

function psOpenChart(sym) {
  const stale = sym !== tech.symbol || !tech.layers.pbars;
  if (!tech.layers.pbars) {
    tech.layers.pbars = true;
    techRemember("chart_pbars", "on");
  }
  if (sym !== tech.symbol) {
    if (!TECH_SYMBOLS.includes(sym)) uiRemember(sym);
    tech.symbol = sym;
    techRemember("chart", sym);
    tech.zoom = null;
  }
  if (stale) tech.data = null;
  setView("chart");
}

/* ---------------------------------------------------------------- fetch */

/** The scan. The first one takes a few seconds (one fetch per stock); a
 *  reply older than the latest request is dropped. */
async function loadPbarScan({ refresh = false } = {}) {
  const seq = ++ps.seq;
  ps.loading = true;
  if (state.view === "pbars") renderPbarScan();
  let body;
  try { body = await vixFetch(`/api/pbars/scan${refresh ? "?refresh=true" : ""}`); }
  catch (err) { body = { available: false, reason: err.message }; }
  if (seq !== ps.seq) return;
  if (body.reason === "Not Found") body = { available: false, reason: PS_OLD_SERVER };
  ps.loading = false;
  // A failed rescan keeps the last good table on screen and says why.
  if (!body.available && ps.data?.available) ps.data = { ...ps.data, error: body.reason };
  else ps.data = body;
  if (state.view === "pbars") renderPbarScan();
}

/** Rescans every 3 minutes while the view is mounted and the tab visible,
 *  paused outside market hours like every other automatic refresh
 *  (hours.js); app.js rescans at once when the market opens. */
function startPbarScanTimer() {
  stopPbarScanTimer();
  ps.timer = setInterval(() => {
    if (state.view === "pbars" && !ps.loading && !document.hidden && !mktPaused()) loadPbarScan();
  }, PS_REFRESH_MS);
}

function stopPbarScanTimer() {
  clearInterval(ps.timer);
  ps.timer = null;
}

/* ----------------------------------------------------------------- draw */

function psTabs() {
  const tabs = (items, current) => items.map((i) =>
    `<button role="tab" data-k="${esc(i.key)}" aria-selected="${String(i.key) === String(current)}"` +
    `${i.title ? ` title="${esc(i.title)}"` : ""}>${esc(i.label)}</button>`).join("");
  const n = ps.data?.symbols?.length;
  $("ps-group").innerHTML = tabs(PS_GROUPS.map((g) => (g.key === "all" && n ? { ...g, label: `All ${n}` } : g)), ps.group);
  $("ps-by").innerHTML = tabs(PS_BY, ps.by);
  $("ps-min").innerHTML = tabs(PS_MINS.map((m) => ({ key: m, label: `≥ ${m}%` })), ps.min);
  $("ps-only").checked = ps.only;
  $("ps-rescan").disabled = ps.loading;
}

/** The table's markup for `rows` (already sorted). */
function psTableMarkup(rows, by, min) {
  const other = by === "chance" ? "chance_4h" : "chance";
  const mine = PS_BY.find((b) => b.key === by), theirs = PS_BY.find((b) => b.key === other);
  // [label, description, classes]; the opposite level's two columns are shaded as one band.
  const head = [["", "", "ps-flag"], ["Stock"], ["Side"], ["Target", , "num"], ["Last", , "num"],
    ["To target", , "num"], ["Opened"], ["Open for", , "num"], [mine.label, mine.tip, "num"],
    [theirs.label, theirs.tip, "num"], ["Opposite", , "num ps-opp"], ["First 4h", , "num ps-opp"],
    ["Opposite 4h", , "num ps-opp"], ["Note"]];
  const th = head.map(([h, tip = PS_TIPS[h], cls]) =>
    `<th${cls ? ` class="${cls}"` : ""}>${esc(h)}${tip ? psInfo(tip) : ""}</th>`).join("");
  const body = rows.map((r) => {
    const likely = psLikely(r, by, min);
    const tag = r.stale ? `stored, as of ${techStamp(r.as_of, "5m")}`
      : r.forming ? "confirming" : r.went_opposite ? "went opposite first" : "";
    return `<tr class="${likely ? "ps-likely" : r.stale ? "ps-stale" : ""}">` +
      `<td class="ps-flag">${likely ? `<span class="badge tone-success">≥ ${min}%</span>` : ""}</td>` +
      `<td><button type="button" class="ps-sym" data-sym="${esc(r.symbol)}" title="Open ${esc(r.symbol)} on the Chart view">${esc(r.symbol)}</button>` +
      `<span class="muted ps-name">${esc(psName(r.symbol))}</span></td>` +
      `<td><span style="color:${PBAR_COLOUR[r.side]}">${PBAR_ARROW[r.side]}</span> ${r.side === "up" ? "Up" : "Down"}</td>` +
      `<td class="num">${techPx(r.tip)}</td>` +
      `<td class="num">${techPx(r.price)}</td>` +
      `<td class="num">${techSigned(r.left)} <span class="muted">(${pbarPct(r.left, r.price)})</span></td>` +
      `<td>${esc(techStamp(r.time, "5m"))}</td>` +
      `<td class="num">${r.days === 0 ? "<1 day" : `${r.days} day${r.days === 1 ? "" : "s"}`}</td>` +
      `<td class="num ps-main">${psChance(r[by])}</td>` +
      `<td class="num">${psChance(r[other])}</td>` +
      `<td class="num ps-opp">${Number.isFinite(r.opp) ? techPx(r.opp) : "—"}</td>` +
      `<td class="num ps-opp">${psFirst4h(r)}</td>` +
      `<td class="num ps-opp">${r.went_opposite ? psWentOpposite(r) : psChance(r.opp_chance_4h)}</td>` +
      `<td class="muted">${esc(tag)}</td></tr>`;
  }).join("");
  return `<table><thead><tr>${th}</tr></thead><tbody>${body}</tbody></table>`;
}

/** "62%": how far price went against the target in the first four trading
 *  hours after the p-bar, as % of the way to the opposite level, with the
 *  prices on hover; "so far" while those hours are still running. */
function psFirst4h(r) {
  const v = r.opp_move_4h;
  if (!Number.isFinite(v)) return "—";
  const against = r.side === "up" ? "below" : "above";
  const tip = (v === 0
    ? `In the first 4 trading hours after the p-bar, price never went ${against} where it opened, ${techPx(r.ref)}.`
    : `In the first 4 trading hours after the p-bar, price went as far as ${techPx(r.opp_move_4h_price)}: ` +
      `${Math.round(v)}% of the way from where it opened, ${techPx(r.ref)}, to the opposite level, ${techPx(r.opp)}.` +
      (v >= 100 ? " It got there in those hours." : "")) +
    (r.opp_move_4h_partial ? " The 4 hours are not over yet." : "");
  return `<span data-tip="${esc(tip)}">${Math.round(v)}%${r.opp_move_4h_partial ? ' <span class="muted">so far</span>' : ""}</span>`;
}

/** When price got to the opposite level: "hit same day", "hit in 3 days"
 *  (trading days after the p-bar), or "hit" for a stored row, which does not
 *  keep the count. Where and when on hover. */
function psWentOpposite(r) {
  const d = r.opp_days;
  const text = !Number.isFinite(d) ? "hit" : d === 0 ? "hit same day" : `hit in ${d} day${d === 1 ? "" : "s"}`;
  const tip = [`Price reached the opposite level, ${techPx(r.opp)}`,
    r.opp_time ? `at ${techStamp(r.opp_time, "5m")}` : "",
    Number.isFinite(d) ? (d === 0 ? "the day the p-bar printed" : `${d} trading day${d === 1 ? "" : "s"} after the p-bar printed`) : "",
  ].filter(Boolean).join(", ") + ", before the target. The p-bar stays open until the target is reached " +
    "or 10 trading days pass.";
  return `<span data-tip="${esc(tip)}">${text}</span>`;
}

const psName = (sym) => ps.data?.symbols?.find((s) => s.symbol === sym)?.name || "";

function renderPbarScan() {
  if (!$("ps-root").firstChild) return;
  psTabs();
  const d = ps.data, host = $("ps-table");
  if (!d || (!d.available && ps.loading)) {
    const n = d?.symbols?.length;
    host.innerHTML = `<div class="nodata">Scanning ${n ? `${n} stocks'` : "the stocks'"} 5-minute bars…</div>`;
    $("ps-chips").innerHTML = $("ps-notes").innerHTML = "";
    return;
  }
  if (!d.available) {
    host.innerHTML = vixNoData("P-Bars scan", d);
    $("ps-chips").innerHTML = $("ps-notes").innerHTML = "";
    return;
  }

  const all = psSort(psRows(d, ps.group), ps.by);
  const likely = all.filter((r) => psLikely(r, ps.by, ps.min));
  const rows = ps.only ? likely : all;
  const members = ps.group === "all" ? d.symbols : d.symbols.filter((s) => s.groups.includes(ps.group));
  const failed = members.filter((s) => !s.ok);
  const jumpy = members.filter((s) => s.ok && s.jumpy && s.open).map((s) => s.symbol);
  const chip = (k, v, sub = "") => `<div class="vx-chip"><span class="k">${k}</span><b>${v}</b>${sub ? `<span class="muted">${sub}</span>` : ""}</div>`;
  const phrase = PS_BY.find((b) => b.key === ps.by).phrase;
  $("ps-chips").innerHTML = [
    chip("Highlighted", `${likely.length}`, `≥ ${ps.min}% ${phrase}`),
    chip("Open p-bars", `${all.length}`, `in ${new Set(all.map((r) => r.symbol)).size} stocks`),
    chip("Scanned", `${members.length - failed.length} of ${members.length}`, failed.length ? "stocks loaded" : "stocks"),
    chip("As of", esc(psWhen(d)), ps.loading ? "rescanning…" : failed.length === members.length ? "stored p-bars only" : ""),
  ].join("");

  host.innerHTML = rows.length ? psTableMarkup(rows, ps.by, ps.min)
    : `<div class="nodata compact">${ps.only && all.length
      ? `No open p-bar is at ${ps.min}% or more ${esc(phrase)}. Lower the threshold or show every row.`
      : "No open p-bars in these stocks right now."}</div>`;

  const rule = (k) => (d.rules || []).find((r) => r.key === k)?.text || "";
  $("ps-notes").innerHTML = [
    d.error ? `<div class="ps-err">Rescan failed, showing the last one: ${esc(d.error)}</div>` : "",
    ...(d.notes || []).map((n) => `<div>${esc(n)}</div>`),
    ...psNotLoaded(failed).map(([reason, syms]) => `<div>Not loaded: ${esc(syms.join(", "))}: ${esc(reason)}</div>`),
    jumpy.length ? `<div>No chance for ${jumpy.map(esc).join(", ")}: their 5-minute prices jump about between quotes ` +
      "more than they travel, so any chance would be noise. Their open p-bars are listed last.</div>" : "",
    `<div>${esc(rule("pbar_scan"))}</div>`,
    `<div>${esc(rule("pbar_chance"))} ${esc(rule("pbar_4h"))}</div>`,
    `<div>Lists as of ${esc(d.lists_as_of)}: ${Object.values(d.groups).map((g) => esc(`${g.label}, ${g.source}`)).join("; ")}. Not investment advice.</div>`,
  ].join("");
}

/** The stocks that did not load, grouped by reason, most first: a lapsed
 *  login is one line, not one per stock. [[reason, [symbol…]], …] */
function psNotLoaded(failed) {
  const by = new Map();
  for (const s of failed) by.set(s.reason, [...(by.get(s.reason) || []), s.symbol]);
  return [...by].sort((a, b) => b[1].length - a[1].length);
}

/** When the scan's bars end: the newest last bar across the stocks, else
 *  the newest stored p-bar shown in their place. */
function psWhen(d) {
  const last = d.symbols.filter((s) => s.ok).map((s) => s.last_bar).sort().pop();
  if (last) return techStamp(last, "5m");
  const stored = d.symbols.map((s) => s.stale_as_of).filter(Boolean).sort().pop();
  return stored ? techStamp(stored, "5m") : "—";
}
