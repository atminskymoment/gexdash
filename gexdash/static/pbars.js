"use strict";
/*
 * The Chart view's P-Bars pane: one vertical line per p-bar, up (blue) for a
 * target above and down (red) for one below, as tall as the move.
 *
 * The server (pbars.py) finds them on 5-minute extended-hours bars and indexes
 * them to the chart's bars: `i` is the p-bar's slot (-1 before the first bar),
 * `end_i` the bar it closed or expired on, or the last bar while it is open.
 * An open p-bar's height is measured from the current price; a closed or
 * expired one keeps the move it called for when it opened.
 *
 * Uses technicals.js helpers (tech…), and `esc` from app.js at call time.
 */

const PBAR_COLOUR = { up: "var(--pos)", down: "var(--neg)" };
const PBAR_ARROW = { up: "▲", down: "▼" };

/** The payload's block while the layer is on and the server sent one. */
const pbarBlock = (d) => (tech.layers.pbars && d?.pbars?.available ? d.pbars : null);

/** The signed move a p-bar's line shows. */
const pbarMove = (p, price) => (p.status === "open" ? p.tip - price : p.move);

/** "open 2 days", "closed day 2", in trading days. */
function pbarState(p) {
  if (p.status === "closed") return p.days === 0 ? "closed same day" : `closed day ${p.days}`;
  if (p.status === "expired") return `expired after ${p.days} days`;
  if (p.forming) return "confirming";
  return p.days === 0 ? "open <1 day" : `open ${p.days} day${p.days === 1 ? "" : "s"}`;
}

/** A 4-hour chance; the small ones are not told apart. */
const pbarChance = (v) => (v < 2 ? "<2%" : `${Math.round(v)}%`);

/** "4h 40%, opposite 38%": the next four trading hours, for an open p-bar.
 *  The opposite level is left out once price has been there. */
function pbarSoon(p) {
  if (!techOk(p.chance_4h)) return "";
  return `4h ${pbarChance(p.chance_4h)}${techOk(p.opp_chance_4h) ? `, opposite ${pbarChance(p.opp_chance_4h)}` : ""}`;
}

/** "went opposite first", when price ran the same distance the other way. */
const pbarWent = (p) => (p.opp_time ? `went opposite first${p.status === "open" ? "" : `, day ${p.opp_days}`}` : "");

const pbarPct = (move, from) => `${techSigned((move / from) * 100, 1)}%`;

/** The p-bars whose life crosses the window [lo, hi). */
const pbarVisible = (items, lo, hi) => items.filter((p) => p.end_i >= lo && p.i < hi);

/** Half the pane's scale: the tallest line plus room for a label, the same
 *  above and below zero so the two sides compare. */
function pbarHalf(items, price) {
  const tall = Math.max(0, ...items.map((p) => Math.abs(pbarMove(p, price))));
  return tall > 0 ? tall * 1.32 : 1;
}

/** Line positions, oldest first: the p-bar's own slot, or the left edge for
 *  one from before the window. Lines on one side keep 4px apart. */
function pbarXs(items, lo, x, left) {
  const last = { up: -Infinity, down: -Infinity };
  return items.map((p) => {
    const at = Math.max(p.i < lo ? left + 3 : x(p.i), last[p.side] + 4);
    last[p.side] = at;
    return at;
  });
}

/** The first of `spots` ({x, y, anchor}) where `text` fits inside `box` and
 *  clear of `taken` rectangles ({l, r, t, b, own}), which it then joins; null
 *  when none does. A rectangle owned by `own` is the label's own mark. */
function pbarFit(text, spots, taken, box, own = null) {
  const w = text.length * 5.3, h = 10;
  for (const s of spots) {
    const l = s.anchor === "end" ? s.x - w : s.anchor === "middle" ? s.x - w / 2 : s.x;
    const r = { l, r: l + w, t: s.y - h + 2, b: s.y + 2 };
    if (r.l < box.left || r.r > box.right || r.t < box.top || r.b > box.bottom) continue;
    if (taken.some((o) => (o.own ?? NaN) !== own && r.l < o.r && r.r > o.l && r.t < o.b && r.b > o.t)) continue;
    taken.push(r);
    return s;
  }
  return null;
}

/** The pane. `o`: lo, hi, x, left, right, padR, top (below the title), bottom. */
function pbarPaneMarkup(block, o) {
  const items = pbarVisible(block.items, o.lo, o.hi).sort((a, b) => a.i - b.i);
  const half = pbarHalf(items, block.price);
  const mid = (o.top + o.bottom) / 2, k = (o.bottom - o.top) / 2 / half;
  const y = (v) => mid - v * k;
  const f = (v) => v.toFixed(1);
  const parts = [], labels = [], taken = [], tags = [];
  const step = techStep(half * 2, 4);
  const ticks = [];
  for (let v = step; v < half; v += step) ticks.push(v, -v);
  ticks.forEach((v) => parts.push(`<line class="grid-line" x1="${o.left}" x2="${o.right}" y1="${f(y(v))}" y2="${f(y(v))}"/>`));
  parts.push(`<line class="zero-line" x1="${o.left}" x2="${o.right}" y1="${f(mid)}" y2="${f(mid)}"/>`);

  const xs = pbarXs(items, o.lo, o.x, o.left);
  const marks = items.map((p, n) => {
    const move = pbarMove(p, block.price), up = p.side === "up";
    // Never shorter than 4px: a p-bar close to its target is still there.
    const yTip = up ? Math.min(y(move), mid - 4) : Math.max(y(move), mid + 4);
    const ended = p.status !== "open" && p.end_i < o.hi;
    const xe = ended ? Math.max(o.x(p.end_i), xs[n]) : o.right;
    return { p, move, up, x: xs[n], xe, yTip, ended };
  });
  // Marks that would sit on each other step 8px right, so each can be seen
  // and pointed at.
  const ends = [];
  marks.filter((m) => m.ended).sort((a, b) => a.xe - b.xe).forEach((m) => {
    while (ends.some((e) => Math.abs(e.xe - m.xe) < 8 && Math.abs(e.yTip - m.yTip) < 8)) m.xe += 8;
    ends.push(m);
  });
  marks.forEach((m) => {
    const c = PBAR_COLOUR[m.p.side];
    parts.push(`<g class="pbar ${m.p.status}" style="--c:${c}">` +
      `<line class="pbar-span" x1="${f(m.x)}" x2="${f(m.xe)}" y1="${f(m.yTip)}" y2="${f(m.yTip)}"/>` +
      `<line class="pbar-line" x1="${f(m.x)}" x2="${f(m.x)}" y1="${f(mid)}" y2="${f(m.yTip)}"/>` +
      (m.ended ? (m.p.status === "closed"
        ? `<circle cx="${f(m.xe)}" cy="${f(m.yTip)}" r="3.5"/>`
        : `<path d="M${f(m.xe - 3)} ${f(m.yTip - 3)}l6 6m0 -6l-6 6"/>`) : "") + `</g>`);
    if (m.p.status === "open") tags.push({ price: m.move, colour: c, fmt: (v) => techSigned(v) });
  });

  // Labels keep clear of every line and mark but their own, so each one reads
  // as its own mark's. Open p-bars go first, then the newest; a closing label
  // with no room shortens to "2d", and one that still has none is left to the
  // title, which names the p-bar under the pointer.
  marks.forEach((m) => {
    taken.push({ l: m.x - 2, r: m.x + 2, t: Math.min(mid, m.yTip), b: Math.max(mid, m.yTip), own: m });
    if (m.ended) taken.push({ l: m.xe - 5, r: m.xe + 5, t: m.yTip - 5, b: m.yTip + 5, own: m });
    else if (m.p.status === "open") taken.push({ l: m.x, r: m.xe, t: m.yTip - 1, b: m.yTip + 1, own: m });
  });
  const box = { left: o.left, right: o.right, top: o.top, bottom: o.bottom };
  const rank = (m) => (m.p.status === "open" ? 1e9 : 0) + m.p.end_i;
  [...marks].sort((a, b) => rank(b) - rank(a)).forEach((m) => {
    const open = m.p.status === "open";
    if (!open && !m.ended) return;
    const out = m.up ? m.yTip - 6 : m.yTip + 13;      // beyond the tip
    const inside = m.up ? m.yTip + 13 : m.yTip - 6;   // back toward zero
    const spots = open
      ? [out, inside].flatMap((v) => [{ x: m.x + 5, y: v, anchor: "start" }, { x: m.x - 5, y: v, anchor: "end" }])
      : [{ x: m.xe + 7, y: m.yTip + 3, anchor: "start" }, { x: m.xe, y: out, anchor: "middle" },
         { x: m.xe - 7, y: m.yTip + 3, anchor: "end" }, { x: m.xe, y: inside, anchor: "middle" }];
    const soon = open ? pbarSoon(m.p) : "";
    const texts = open ? [...(soon ? [`${techPx(m.p.tip)} · ${pbarState(m.p)} · ${soon}`] : []), `${techPx(m.p.tip)} · ${pbarState(m.p)}`, techPx(m.p.tip)]
      : m.p.status === "closed" ? [pbarState(m.p), `${m.p.days}d`] : ["expired"];
    for (const text of texts) {
      const s = pbarFit(text, spots, taken, box, m);
      if (!s) continue;
      labels.push(`<text class="pbar-label ${m.p.status}" x="${f(s.x)}" y="${f(s.y)}" text-anchor="${s.anchor}">${esc(text)}</text>`);
      break;
    }
  });
  parts.push(...labels);

  techPlaceTags(tags, o.top, o.bottom, y);
  [0, ...ticks].forEach((v) => {
    if (tags.some((t) => Math.abs(t.ty - y(v)) < 12)) return;
    parts.push(`<text class="axis-label" x="${o.right + 6}" y="${f(y(v) + 3)}">${v === 0 ? "0" : techSigned(v, step < 1 ? 2 : step % 1 ? 1 : 0)}</text>`);
  });
  return {
    parts,
    tags: techTagMarkup(tags, o.right, o.padR),
    geom: { top: o.top, bottom: o.bottom, lo: -half, hi: half, fmt: (v) => techSigned(v),
            marks: marks.map((m) => ({ p: m.p, x: m.x, xe: m.ended ? m.xe : null })) },
  };
}

/** The pane's title. At rest, the open p-bars, nearest target first; over a
 *  p-bar's line or closing mark, that p-bar; elsewhere, the ones open then. */
function pbarTitle(d, i, latest) {
  const block = pbarBlock(d);
  if (!block) return "";
  const g = tech.geom, when = (t) => techStamp(t, "5m");
  const arrow = (p, dx = 4) => `<tspan dx="${dx}" fill="${PBAR_COLOUR[p.side]}">${PBAR_ARROW[p.side]}</tspan><tspan class="v" dx="2">${techPx(p.tip)}</tspan>`;
  const mute = (t) => `<tspan class="muted-t">${esc(t)}</tspan>`;
  const head = "P-Bars";
  if (!latest && g?.panes?.pbars) {
    const px = g.padL + (i - g.lo + 0.5) * g.bw, near = Math.max(6, g.bw / 2);
    const dist = (m) => Math.min(Math.abs(m.x - px), m.xe === null ? Infinity : Math.abs(m.xe - px));
    const m = g.panes.pbars.marks.filter((q) => dist(q) <= near).sort((a, b) => dist(a) - dist(b))[0];
    if (m) {
      const p = m.p, open = p.status === "open";
      const move = pbarMove(p, block.price), from = open ? block.price : p.ref;
      return head + arrow(p) + ` ${mute(`opened ${when(p.time)} ·`)} <tspan class="v">${esc(pbarState(p))}</tspan>` +
        mute(`${p.end_time ? ` (${when(p.end_time)})` : ""} · ${open ? "left to target" : "move"} ${techSigned(move)} (${pbarPct(move, from)})`) +
        mute([p.opp_time ? `went opposite first (${when(p.opp_time)})` : `opposite ${techPx(p.opp)}`,
          techOk(p.chance_4h_start) ? `4h chance at the start ${pbarChance(p.chance_4h_start)}` : ""]
          .filter((t) => t && !t.endsWith("—")).map((t) => ` · ${t}`).join(""));
    }
  }
  const price = latest ? block.price : d.close[Math.min(i, d.close.length - 1)];
  const open = block.items.filter((p) => (latest ? p.status === "open" : p.i <= i && (p.status === "open" || p.end_i > i)))
    .sort((a, b) => Math.abs(a.tip - price) - Math.abs(b.tip - price));
  if (!open.length) return head + mute(latest ? " none open" : " none open here");
  const fit = Math.max(1, Math.floor(((g?.innerW || 900) - 60) / (latest ? 440 : 135)));
  const shown = open.slice(0, fit).map((p, n) => {
    const move = p.tip - price;
    return arrow(p, n ? 16 : 4) + mute(` ${techSigned(move)} (${pbarPct(move, price)})` +
      (latest ? [pbarState(p), pbarWent(p), pbarSoon(p), techOk(p.chance) ? `by day 10 ${Math.round(p.chance)}%` : ""]
        .filter(Boolean).map((t) => ` · ${t}`).join("") : ""));
  });
  return head + shown.join("") + (open.length > fit ? mute(` · +${open.length - fit} more open`) : "");
}

/** Note-line text: why there is no pane, or no chance on it. */
function pbarNotes(d) {
  if (!tech.layers.pbars || !d?.available) return [];
  const block = pbarBlock(d);
  if (block) {
    if (block.jumpy) return ["P-Bars: this symbol's 5-minute prices jump about too much to give a chance."];
    return block.items.some((p) => p.status === "open" && p.chance_4h === undefined)
      ? ["The P-Bars 4-hour chance needs the updated gexdash server: restart gexdash, then reload this page."] : [];
  }
  return [d.pbars ? `P-Bars unavailable: ${d.pbars.reason}.`
    : "P-Bars need the updated gexdash server: restart gexdash, then reload this page."];
}
