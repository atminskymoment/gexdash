/* When the page refreshes by itself.
 *
 * Extended hours and futures together trade from Sunday 18:00 ET, when futures
 * reopen, to Friday 20:00 ET, when after-hours trading ends. Outside that
 * nothing can change, so every automatic refresh (charts, VIX, Playbook,
 * P-Bars, the stream) asks mktPaused() first. Loading a page, picking a symbol
 * or pressing a button still fetches at any time. At 18:00 Sunday the view on
 * screen reloads at once (mktRefreshOnOpen) rather than on its next tick.
 *
 * Holidays are not modelled: futures trade through most of them.
 *
 * Loaded after tz.js and before the views; no DOM access at load time. Every
 * top-level name is prefixed mkt/MKT_. `state` comes from app.js, so only at
 * call time. */

/** Minutes into the week, counted from Sunday 00:00 in New York. */
const MKT_OPENS = 18 * 60;
const MKT_CLOSES = (5 * 24 + 20) * 60;
const MKT_WEEK = 7 * 24 * 60;
const MKT_DAYS = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];
const MKT_FMT = new Intl.DateTimeFormat("en-US", {
  timeZone: "America/New_York", weekday: "short", hour: "2-digit", minute: "2-digit", hourCycle: "h23",
});

/** Minutes into New York's week at `ms`. */
function mktMinute(ms) {
  const p = Object.fromEntries(MKT_FMT.formatToParts(ms).map((x) => [x.type, x.value]));
  return (MKT_DAYS.indexOf(p.weekday) * 24 + Number(p.hour)) * 60 + Number(p.minute);
}

/** When the market next opens, in ms, or null while it is open. */
function mktReopens(now) {
  const at = mktMinute(now);
  if (at >= MKT_OPENS && at < MKT_CLOSES) return null;
  const guess = Math.floor(now / 60_000) * 60_000 + ((MKT_OPENS - at + MKT_WEEK) % MKT_WEEK) * 60_000;
  // The clocks change on a Sunday morning, inside this window.
  return guess - (mktMinute(guess) - MKT_OPENS) * 60_000;
}

/** The server's time, as the header clock shows it. */
function mktNow() { return Date.now() + (state.clockSkew || 0); }

/** Whether automatic refresh is off. */
function mktPaused() { return mktReopens(mktNow()) !== null; }

/** "37h 12m", "42m": time left, rounded up so it never reads 0m. */
function mktLeft(ms) {
  const m = Math.max(1, Math.ceil(ms / 60_000));
  return m >= 60 ? `${Math.floor(m / 60)}h ${m % 60}m` : `${m}m`;
}

let mktWasPaused = null;

/** True once, on the first call after the market opens. app.js's clock
 *  calls it every second with mktReopens()'s answer. A page loaded while the
 *  market is open never sees an opening; one left open over the weekend, or
 *  woken from sleep after 18:00 Sunday, does. */
function mktJustOpened(opens) {
  const opened = mktWasPaused === true && opens === null;
  mktWasPaused = opens !== null;
  return opened;
}

/** The market just opened: reload what is on screen now instead of on each
 *  view's next timer tick, which is up to 30s for the Chart and VIX views,
 *  60s for the Playbook and 3 minutes for P-Bars. The Terminal's stream is
 *  restarted by app.js's renderOpens just after this; its bars and internals
 *  reload here unless the user paused it (no stream at all, rather than a
 *  parked one). A hidden tab waits for its timers, as at any other time.
 *  The load functions come from the view files, at call time. */
function mktRefreshOnOpen() {
  if (document.hidden) return;
  if (state.view === "terminal" && state.stream) { loadBars(); loadBreadth(); }
  if (state.view === "chart") loadTechnicals({ background: true });
  if (state.view === "vix") loadVix({ background: true });
  if (state.view === "pbars" && !ps.loading) loadPbarScan();
  loadPlaybook(state.view);
}
