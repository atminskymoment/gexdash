/* gexdash Playbook card: a GEX analyst's read, built by rule.
 *
 * The same card sits on the Terminal (for its symbol, open) and above the
 * Chart view's chart (for its own symbol, one line until opened). Everything
 * on it comes from /api/playbook (playbook.py): the greek checks, the first
 * target, the volume check and the extension zone. This file lays it out.
 *
 * Load order: after technicals.js and pbars.js (techStamp, pbarChance) and
 * before app.js; only defines things. app.js calls initPlaybook() and
 * loadPlaybook(). Every top-level name is prefixed play/PLAY_. `$`, `esc`,
 * `state` and the store helpers come from app.js, so only at call time.
 */

/** View -> the element its card is drawn in. */
const PLAY_HOSTS = { terminal: "play-terminal", chart: "play-chart" };
/** The plan moves slowly and the server caches it; this keeps the target and
 *  volume current while the page is open. */
const PLAY_REFRESH_MS = 60_000;
/** Page files are read from disk but routes are fixed at startup. */
const PLAY_OLD_SERVER = "The Playbook needs the updated gexdash server: restart gexdash, then reload this page.";

const play = { data: {}, wanted: {}, seq: {} };

const playSymbol = (view) => (view === "chart" ? tech.symbol : state.symbol);

/* ---------------------------------------------------------- pure markup */

const PLAY_WHOLE = new Intl.NumberFormat("en-US", { maximumFractionDigits: 0, roundingMode: "halfEven" });
/** A price as the server's sentences write it: "7,347", "725.00". */
const playPx = (v) => (v >= 1000 ? PLAY_WHOLE.format(v) : v.toFixed(2));
const playTone = (s) => (s > 0 ? "pos" : s < 0 ? "neg" : "flat");
const playGlyph = (s) => (s > 0 ? "▲" : s < 0 ? "▼" : "–");
const playWhen = (t) => techStamp(t, "5m");
/** "2026-12-02" as "Dec 2": a day of daily bars, so no time zone applies. */
const playDay = (d) => new Date(`${d}T12:00:00Z`).toLocaleDateString("en-US", { month: "short", day: "numeric", timeZone: "UTC" });

/** The zone's two edges, low to high. */
const playZone = (z) => `${playPx(Math.min(z.near, z.far))}–${playPx(Math.max(z.near, z.far))}`;

/** The line that shows while the card is closed. */
function playSummary(d) {
  const s = d.stance, n = s.side < 0 ? s.bear : s.bull;
  const badge = `<span class="play-badge ${playTone(s.side)}">${playGlyph(s.side)} ${esc(s.label)}</span>` +
    `<span class="play-count">${s.side ? `${n} of ${s.of}` : `${s.bull} up, ${s.bear} down of ${s.of}`}</span>`;
  const bits = [];
  if (s.side) {
    const { target: t, zone: z } = d.scenarios[0];
    if (t) bits.push(`first target <b>${playPx(t.price)}</b>${t.hit_time ? " reached" : techOk(t.chance_4h) ? ` (4h ${pbarChance(t.chance_4h)})` : ""}`);
    if (z) bits.push(`then <b>${playZone(z)}</b> (${s.side > 0 ? "lower high" : "higher low"})`);
  } else {
    d.scenarios.forEach((c) => c.target && bits.push(`${c.side > 0 ? "above" : "below"} <b>${playPx(c.target.price)}</b>${c.target.hit_time ? " reached" : ""}`));
  }
  return `<span class="play-name">Playbook <b>${esc(d.symbol)}</b> ${esc(playDay(d.day))}</span>${badge}<span class="play-brief">${bits.join(" · ")}</span>`;
}

/** One greek check. `ref` is the previous afternoon's reading, or null. */
function playCheck(c, ref) {
  const was = ref && techOk(c.was) ? ` <span class="muted">was ${esc(playMoney(c.was))} on ${esc(playDay(ref.day))}, 15:20 ET</span>` : "";
  return `<li class="play-check ${playTone(c.state)}">
    <div class="play-check-head"><span class="play-mark">${playGlyph(c.state)}</span><b>${esc(c.label)}</b><span class="play-val">${esc(c.show)}</span>${was}</div>
    <div>${esc(c.text)}</div>${c.note ? `<div class="play-aside">${esc(c.note)}</div>` : ""}</li>`;
}

/** Dollars as the server writes them in `show`. */
function playMoney(v) {
  const a = Math.abs(v), sign = v < 0 ? "−" : "+";
  for (const [size, unit] of [[1e12, "T"], [1e9, "B"], [1e6, "M"]]) if (a >= size) return `${sign}$${(a / size).toFixed(1)}${unit}`;
  return `${sign}$${Math.round(a).toLocaleString("en-US")}`;
}

/** One direction's three steps: target, volume, zone. */
function playSteps(s, d) {
  const up = s.side > 0, { target: t, volume: v, zone: z } = s, p = d.params;
  const step = (n, name, value, sub, status, done) => `<li class="play-step${done ? " done" : ""}">
    <div class="play-step-name"><span class="play-num">${done ? "✓" : n}</span>${name}</div>
    <div class="play-step-val">${value}</div>
    <div class="muted">${sub}</div><div class="play-step-state">${status}</div></li>`;
  const cells = [
    t ? step(1, "First target", playPx(t.price),
      `${esc(d.source)} ${playPx(t.strike).replace(/\.00$/, "")} strike: ${esc(t.why)}`,
      t.hit_time ? `Reached ${esc(playWhen(t.hit_time))}`
        : techOk(t.chance_4h) ? `${pbarChance(t.chance_4h)} chance in the next 4 trading hours` : "Not reached yet", !!t.hit_time)
      : step(1, "First target", "None", `No large ${up ? "call" : "put"} strike within two normal daily moves`, "", false),
    step(2, up ? "Buying volume" : "Selling volume",
      v ? `${v.pace.toFixed(1)}× usual, ${Math.round(v.share * 100)}% ${up ? "buying" : "selling"}` : "—",
      `Strong is ${p.pace_strong}× and ${Math.round(p.share_strong * 100)}% or more`,
      v ? `${v.strong ? "Strong" : "Not strong"}${v.at_hit ? " when the target was reached" : " so far today"}` : "Needs regular-hours volume", !!v?.strong),
    z ? step(3, "Extension zone", playZone(z),
      `61.8–78.6% of the way back from ${playPx(z.turn)} (${playDay(z.turn_day)}) to ${playPx(z.start)} (${playDay(z.start_day)}); a turn there is a ${up ? "lower high" : "higher low"}`,
      z.reached_time ? `Reached ${esc(playWhen(z.reached_time))}` : techOk(z.chance_10d) ? `${pbarChance(z.chance_10d)} chance of reaching ${playPx(z.near)} in 10 trading days` : "", !!z.reached_time)
      : step(3, "Extension zone", "None", `Price is past it, or the year has no swing large enough to measure`, "", false),
  ];
  const title = d.scenarios.length > 1 ? `<div class="play-side ${playTone(s.side)}">${playGlyph(s.side)} If it goes ${up ? "up" : "down"}</div>` : "";
  return `${title}<ol class="play-steps">${cells.join("")}</ol>`;
}

/** The card's body, or the reason there is none. */
function playBody(d) {
  const when = playWhen(d.time), g = d.trigger;
  const plan = d.fixed ? `Levels fixed ${when} at ${playPx(d.price)}.` : `Levels as of ${when} at ${playPx(d.price)}; they update until 09:20 ET, then stay fixed for the day.`;
  const read = `Greeks at ${playPx(d.last)}, from ${d.source} options expiring ${playDay(d.expiry)}; they keep updating.`;
  const saved = d.saved ? ` Options saved ${playWhen(d.saved)} for the next trading day's charm check.` : "";
  const trigger = g ? `<div class="play-off">Gamma flip, the trigger: <b>${playPx(g.price)}</b> <span class="muted">(price is ${g.above ? "above" : "below"} it)</span></div>` : "";
  return `${d.read.map((t) => `<p>${esc(t)}</p>`).join("")}
    <ul class="play-checks">${d.checks.map((c) => playCheck(c, d.reference)).join("")}</ul>${trigger}
    ${d.scenarios.map((s) => playSteps(s, d)).join("")}
    <p class="muted small">${esc(read)} ${esc(plan)}${esc(saved)} A rule-based read of one analyst's method, not a forecast or advice.</p>
    <details class="reading-caveats"><summary>What this assumes</summary><ul>${d.notes.map((n) => `<li>${esc(n)}</li>`).join("")}</ul></details>`;
}

/* ------------------------------------------------------------ the page */

/** Draw one view's card from what was last loaded for its symbol. */
function renderPlaybook(view) {
  const box = $(PLAY_HOSTS[view]), d = play.data[view];
  const ours = d && d.asked === playSymbol(view);
  const name = `<span class="play-name">Playbook <b>${esc(playSymbol(view))}</b></span>`;
  const [head, body] = !ours ? [`${name}<span class="play-brief">Reading the options…</span>`, ""]
    : d.available ? [playSummary(d), playBody(d)]
      : [`${name}<span class="play-brief">${esc(d.reason)}</span>`, ""];
  // Replace only the contents: the open state and an opened list survive.
  const notes = box.querySelector(".reading-caveats")?.open;
  box.querySelector("summary").innerHTML = head;
  box.querySelector(".play-body").innerHTML = body;
  box.classList.toggle("empty", !body);
  if (notes && body) box.querySelector(".reading-caveats").open = true;
}

/** Fetch /api/playbook for a view's symbol and draw it. Only the newest
 *  request for a view is drawn; a failed refresh keeps the last good card. */
async function loadPlaybook(view) {
  if (!PLAY_HOSTS[view] || (view === "terminal" && !state.ready)) return;
  const symbol = playSymbol(view), seq = (play.seq[view] = (play.seq[view] || 0) + 1);
  play.wanted[view] = symbol;
  if (play.data[view]?.asked !== symbol) renderPlaybook(view);
  let d;
  try {
    const res = await fetch(`/api/playbook?${new URLSearchParams({ symbol })}`);
    d = await res.json();
    if (!res.ok) d = { available: false, reason: res.status === 404 && d.detail === "Not Found" ? PLAY_OLD_SERVER : d.detail || `HTTP ${res.status}` };
  } catch (err) {
    d = { available: false, reason: err.message, failed: true };
  }
  if (seq !== play.seq[view]) return;
  const last = play.data[view];
  if (d.failed && last?.available && last.asked === symbol) return;
  play.data[view] = { ...d, asked: symbol };
  renderPlaybook(view);
}

/** Restore each card's open state and start the refresh. */
function initPlaybook() {
  for (const [view, id] of Object.entries(PLAY_HOSTS)) {
    const box = $(id), key = `gexdash-play-${view}`;
    const kept = storeGet(key);
    box.open = kept === null ? view === "terminal" : kept === "open";
    box.addEventListener("toggle", () => storeSet(key, box.open ? "open" : "closed"));
  }
  setInterval(() => { if (!document.hidden && !mktPaused()) loadPlaybook(state.view); }, PLAY_REFRESH_MS);
}
