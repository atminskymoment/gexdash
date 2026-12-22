# How to use GEXDASH

GEXDASH estimates where options dealers have to hedge (gamma, delta, vanna and
charm exposure by strike, the walls and the gamma flip) and charts trend and
signals beside it. This guide walks through installing it, connecting live
data, and reading every screen.

![An 18-second preview of GEXDASH, cut from the narrated tour](media/gexdash-tour.gif)

**Watch the narrated tour:** [gexdash-tour.mp4](media/gexdash-tour.mp4)
(4:48, with [subtitles](media/gexdash-tour.srt)). The video and the preview
above use live market data, except the video's Gamma History step, which shows
an invented file. The screenshots below use the built-in synthetic
data, so their prices are invented, with three exceptions: the VIX view shows
CBOE's own figures, and the two P-Bars screenshots use live data, because
synthetic prices never leave a stray wick.

> **Not trading advice.** GEXDASH is an analysis tool. Every exposure figure
> rests on an assumption about who holds each side of the trade, which nobody
> publishes. See [the dealer sign convention](methodology.md#4-the-dealer-sign-convention).

## Contents

1. [Install and start](#1-install-and-start)
2. [Connect Schwab for live data](#2-connect-schwab-for-live-data)
3. [The sidebar and top bar](#3-the-sidebar-and-top-bar)
4. [Terminal view](#4-terminal-view)
5. [Columns view](#5-columns-view)
6. [Chart view](#6-chart-view)
   · [Price scale](#price-scale) · [P-Bars](#p-bars) · [Playbook](#playbook)
   · [Your own studies](#your-own-studies-thinkscript) · [Intraday](#intraday)
   · [Moon and Sun](#moon-and-sun) · [Futures](#futures-and-contract-rolls)
7. [Drawing on the charts](#7-drawing-on-the-charts)
8. [VIX Term Structure](#8-vix-term-structure)
9. [Gamma History](#9-gamma-history)
10. [P-Bars view](#10-p-bars-view)
11. [Time zone](#11-time-zone)
12. [Light and dark](#12-light-and-dark)
13. [Links you can share](#13-links-you-can-share)
14. [Troubleshooting](#14-troubleshooting)

---

## 1. Install and start

You need Python 3.11 or newer. Nothing else: no Node, no database server, no
build step.

```bash
git clone https://github.com/atminskymoment/gexdash.git
cd gexdash
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -e .
python -m gexdash.server           # or just: gexdash
```

Open <http://127.0.0.1:8420>. It starts on **synthetic data**, with no account
and at any hour, so you can explore everything first. While it is synthetic,
the top bar carries a **Synthetic data** badge and every chart says so too.

To use a different address or port, set `GEXDASH_HOST` or `GEXDASH_PORT`
(see [`.env.example`](../.env.example)).

**In Docker instead**, with Postgres keeping everything gexdash stores: install
Docker Desktop, then in the `gexdash` folder run

```bash
docker compose up -d --build
```

and open the same address. It reads your `.env` and uses the Schwab login in
`~/.gexdash`, so one made either way works for both. On its first start it
copies in the chains, p-bars and studies a local install saved, once. Stop a
local `gexdash` first: both want port 8420. `docker compose down` stops it; the
data stays. More in the README's
[Storage and Docker](../README.md#storage-and-docker).

## 2. Connect Schwab for live data

Schwab's API is free with a brokerage account and carries the same data as
thinkorswim.

1. Register an app at [developer.schwab.com](https://developer.schwab.com)
   (Market Data Production). Set its callback URL to
   `https://127.0.0.1:8182`. It must be `https`.
2. Copy `.env.example` to `.env` and fill in your keys:

   ```bash
   SCHWAB_APP_KEY=...
   SCHWAB_APP_SECRET=...
   SCHWAB_CALLBACK_URL=https://127.0.0.1:8182
   GEXDASH_PROVIDER=schwab
   ```

   `.env` is git-ignored. Never commit it.
3. Restart the server and open <http://127.0.0.1:8420/connect>.

![The connect page](images/connect-schwab.png)

4. **Authorize with Schwab** opens Schwab in a new tab. After you approve,
   the browser tries to load the callback and *fails to connect*. That is
   expected: the address bar still holds the code.
5. Copy that whole address, paste it into step 2 on the page, and press
   **Connect**. Do it straight away; the code is short-lived.

The access token refreshes itself. The **refresh token lasts 7 days**, and
Schwab offers no way around re-consenting. Two days before it expires, the
dashboard shows a *Reconnect* notice; follow it and repeat steps 4 and 5.
From a terminal, `python -m gexdash.providers.schwab login` does the same
([`autologin`](data-sources.md#schwab--free-and-the-recommended-start) skips
the paste).

**What works on Schwab:** exposure for SPX, SPY, NDX, QQQ and USO, and charts
for all five chart symbols. Schwab's option-chain API refuses the ES and NQ
futures, so their *exposure* is unavailable; their *charts* work. Details are
in [data sources](data-sources.md#schwab--free-and-the-recommended-start).

## 3. The sidebar and top bar

The page follows the [AffectUI](https://www.affectui.com/components) design
system: a sidebar for where you are, a slim top bar for what you are looking
at, and, on the Terminal and Columns views, one toolbar row for how the
exposure is computed.

**Sidebar**

| Item | What it does |
|---|---|
| **Terminal · Columns · Chart · VIX Term Structure · Gamma History · P-Bars** | Switches the view. Your choice is remembered. |
| **Connect Schwab** | The [connection page](#2-connect-schwab-for-live-data). |
| **API docs · How to use** | The interactive API reference, and this guide. |
| **Collapse** | Shrinks the sidebar to an icon rail, with each item's name as a tooltip. Remembered; narrow windows start on the rail. |

**Top bar**

| Part | What it does |
|---|---|
| **Search** | The symbol of the view on screen: the Terminal and Columns symbol, or the Chart view's own (the VIX view has none, so it is hidden there). Press `/` from anywhere to jump to it. Suggestions list the registered symbols (SPX, SPY, ES, NDX, QQQ, NQ, USO) and ones you typed before; or type any symbol and press Enter: `AAPL`, `BRK.B`, `$RUT` for a cash index, `/CL` for a future. Escape puts back the one on screen. A typed symbol is priced on stated generic specs, shown in the strip; a typed future has charts but no exposure, because its multiplier is unknown. |
| **Clock and zone tag** | The time in the zone you pick (New York by default). The tag is the [zone picker](#11-time-zone). |
| **Phase** | Pre-market, open, after-hours or closed, and the time to the next change, on the exchange's clock. |
| **Status badge** | **Synthetic data** on the mock provider, otherwise the feed's name. |
| **◐** | Light or dark. |

**Toolbar** (Terminal and Columns)

| Part | What it does |
|---|---|
| **Expiry · Dealers · Flip** | The three settings that change every number, described under the [Terminal view](#4-terminal-view). |
| **Paused / Streaming** | Whether the surface is live-streaming. |
| **Stream** | Re-prices the surface on every spot tick, every 2 seconds; **Pause** stops it. |
| **Refetch** | Pulls a fresh option chain now. |
| **Table** | Opens the per-strike table. |

## 4. Terminal view

One instrument through the session: exposure across the top, candles with
the dealer levels in the middle, exposure by strike beside them.

![Terminal view, numbered](images/terminal-annotated.png)

1. **Views**, in the sidebar: Terminal, Columns, Chart, VIX Term Structure,
   Gamma History and P-Bars.
2. **Clock and time-zone picker**, in the top bar.
3. **Search**, the symbol on screen. Type any ticker; `/` focuses it.
4. **Expiry, Dealers and Flip**, the toolbar's settings. These change every number on the page:
   - *Expiry window* (0DTE, ≤ 7, ≤ 30, ≤ 60 DTE, or all listed): which
     expiries count. It moves the result more than anything else; the
     default is ≤ 30 DTE.
   - *Dealer assumption*: who holds which side. The default, *long calls /
     short puts*, is the common convention and an assumption. *Raw netted*
     applies no sign flip.
   - *Flip method*: *Spot solve* finds the spot price where total gamma
     exposure crosses zero, re-pricing every contract; *Cumulative by
     strike* finds where the running sum by strike crosses zero.
5. **Stream, Refetch, Table**, at the right of the toolbar. **Stream** re-prices
   the surface every 2 seconds. **Refetch** pulls a fresh option chain now.
   **Table** opens the per-strike table.
6. **Exposure tiles.** Net GEX (dollar delta per +1% move in spot), net DEX,
   vanna, charm, the gamma flip, and put/call open interest.
7. **Range and interval** of the candles, from 1 day to 10 years and 1-minute
   to monthly. Combinations that can't be served are greyed out. Below them,
   **−**, **+** and **⤢** zoom, and **↕−**, **↕+** and **Auto** scale the
   price axis.
8. **Panes and layers.** RSI, MACD and ADX/DI toggle the panes underneath,
   and **Moon/Sun** adds the lunar-solar layer
   ([below](#moon-and-sun)): its pane, the projected path on daily, weekly
   and monthly bars, and the Moon in the readout. The switches above the
   chart: *Levels* draws the dealer levels; *Fit levels* stretches the price
   scale to include every level, even far ones; *VWAP*, *Crosshair* and
   *Readout* toggle what they say.
9. **Dealer levels** on the price chart: call wall, put wall, gamma flip, max
   pain, the largest positive and negative gamma strikes, and the volume
   point of control. A level outside the visible range is pinned to the edge
   with an arrow rather than dropped.
10. **Readout.** The bar under the cursor (or the latest bar): open, high,
    low, close, RSI and its 20-bar average.
11. **Exposure by strike.** Gamma, delta, vanna, charm, volume and open
    interest, one tab each, with the flip and spot marked.
12. **Order flow and bias.** Session volume split by calls and puts, and bias
    signals: gamma regime, momentum, price against VWAP, volume flow,
    positioning, and whether price sits between the walls. Market internals
    (advancing and declining issues, TICK, TRIN, a session A/D line) sit
    below.

Hover the price chart for the crosshair and readout. Scroll over it to zoom,
drag to pan, and use **−**, **+** and **⤢** (fit) above it. When the newest
candle is out of view, **»** in the chart's lower right corner goes back to it
at the same zoom. The price axis
scales too: [see the Chart view](#price-scale).

![Crosshair and readout over the price chart](images/terminal-price-panel.png)

Under the price chart, the **[Playbook](#playbook)** card reads the greeks
by one analyst's rules: four checks, a verdict, a first target each way and
an extension zone.

Below it, a **written reading** puts the current exposure and levels
into words, for example "Dealers hedge with the move — trends extend". It is
produced by a fixed rule set, and it is withheld when the chain carries no
open interest to read.

Tiles that need data this tool doesn't have (classified trade prints,
time-and-sales, per-constituent quotes) are shown greyed with the reason,
never as a plausible-looking number.

## 5. Columns view

The same exposure data as the Terminal, laid out to read the whole surface at
once: market bias, spot and levels, the active level radar (every level in
price order with spot in position), and exposure by strike as small multiples.

![Columns view](images/columns.png)

The **Model and data provenance** panel at the bottom records every
assumption behind the numbers: expiry window, dealer assumption, flip method,
pricing model, rate and dividend, and when open interest was published.

## 6. Chart view

A full-width technical chart. Its five tabs pick **QQQ, SPY, USO, ES and NQ**,
and on this view the top bar's search sets its symbol to anything else. It
keeps its own symbol, separate from the Terminal's, and doesn't use the
option chain.

![Chart view, numbered](images/chart-annotated.png)

1. **Symbols.** Any other ticker goes in the top bar's search.
2. **Range and bar size.** Each bar size offers the ranges it can reach:

   | Bar size | Ranges |
   |---|---|
   | 1 min | 1D, 5D |
   | 5 min | 1D, 5D, 10D, 1M |
   | 15 min | 1D, 5D, 10D, 1M, 3M |
   | 30 min, 1 hour | 5D, 10D, 1M, 3M, 6M |
   | 4 hours | 1M, 3M, 6M |
   | Daily | 3M, 6M, YTD, 1Y, 2Y, 5Y |
   | Weekly | 6M, YTD, 1Y, 2Y, 5Y |

   1D, 5D and 10D count trading sessions, so 1D before Monday's open is
   Friday's session.
3. **Layers.** SMMA 20/50/100/200, EMA 9, Bollinger 20/2 and 20/3, ranges,
   levels, volume profile, signals, Supertrend, [P-Bars](#p-bars) and
   [Moon/Sun](#moon-and-sun) each toggle on and off.
4. **Studies** opens [your own indicators](#your-own-studies-thinkscript),
   and reads **Studies · 2** while two are on. **Profile gap** sets the bars
   between the newest one and the volume profile (item 12).
5. **Zoom and price scale.** **−**, **+** and **⤢** (fit time and price).
   The mouse wheel zooms over the price pane; drag to pan. **↕−**, **↕+** and
   **Auto** scale the price axis ([below](#price-scale)). **»**, in the lower
   right corner of the price pane while the newest candle is out of view, goes
   back to it at the same zoom, and the chart then follows new candles.
6. **Playbook**, in one line: the verdict, how many greek checks agree and
   the first target. Click it to open the [whole card](#playbook).
7. **Legend.** Open, high, low, close and change for the bar under the
   cursor. Under them are the best **bid and ask with their sizes**,
   refreshed every 2 seconds whatever the cursor is over. The value of every
   visible line, and the Moon's, is hidden at first: **»** before the symbol
   shows it, and the chart remembers your choice. Bid and ask sizes are in
   shares, or contracts for futures.
   - **Overnight** marks the overnight session's book, 20:00–04:00 ET, on the
     symbols that trade then.
   - When no session is trading, the last bid and ask quoted are shown with
     **\* market closed** and the time they were quoted, for example ES in its
     17:00–18:00 ET break, any stock after 20:00 that doesn't trade overnight,
     at weekends and on holidays. Schwab's market hours mark the holidays and
     early closes.
   - **\* trading halted** marks a halt.
   - An index such as SPX has no bid or ask, so the line isn't shown.
8. **Signals.** BUY, ADD, TRIM and SELL follow one position at a time.
9. **Bases and breakouts.** A dotted box marks a consolidation base; a close
   above it is a Breakout, a close below it a Breakdown.
10. **Supertrend**, ported line for line from TradingView's script (ATR 10,
    multiplier 3). Its own Buy and Sell mark each flip.
11. **3-month and 52-week** highs and lows.
12. **Volume profile** over the range shown, with its point of control (PoC).
    It has its own strip against the price axis. **Profile gap** in the
    toolbar sets how many bars sit between it and the newest bar (or Moon/Sun
    date), from −10 to +10. The default, 10, keeps at least 10 empty bars, so
    the profile never covers the candles. At 0 it starts right after the
    newest bar. Below 0 the newest bars run under it: −5 puts the last five
    behind the profile. The candles never run past the price axis, so on a
    short series a strong negative gap stops where the strip ends. The field
    shows only while Profile is on, and the setting is remembered.
13. **Price tags** for the last price and every line, colour-matched.
14. **Lower panes**, continued below.

### Price scale

Both price charts, the Terminal's and this one, let you stretch or squeeze
the price axis, as on TradingView:

- **Drag the price axis** (the cursor turns to ↕): up expands the scale,
  so candles grow taller; down shrinks it. The wheel over the axis does the
  same.
- With the scale set, **dragging the chart pans in price** as well as time.
- **Double-click the price axis**, or press **Auto**, to fit the bars again.
  **⤢** fits both time and price.
- **↕−** and **↕+** shrink and expand by a step.

A set scale is kept while the chart refreshes and while you pan, and dropped
when you change the symbol, range or bar size. Levels outside it are pinned
to the edge with an arrow, as any off-scale level is.

Every signal follows a written rule, listed under the chart in *How the
signals are defined*, so any mark can be checked by hand:

![The signal rules](images/signal-rules.png)

The same rules, as a table, are in the [README](../README.md#the-chart-view).

### Lower panes

Volume, [P-Bars](#p-bars), RSI 14 with its 30/70 band, MACD 12/26/9, a pane
for each of [your own lower studies](#your-own-studies-thinkscript), and two
VAMS ribbons: the VAMS check bar by bar, and the latched VAMS state. Blue is
bullish, red bearish, grey no call.

![Volume, P-Bars, RSI, MACD, a user study and the VAMS ribbons](images/chart-panes.png)

*Synthetic prices never form a p-bar, so the P-Bars pane above is empty; the
next section shows it on live data.*

### P-Bars

A p-bar is a candle whose long wick is one stray print; its tip is read as a
price the market will trade at again. Each p-bar is a vertical line from the
centre zero line, at the bar it printed on: **up, blue** for a target above,
**down, red** for one below.

- **Open.** A solid line, as tall as the move left from the **current price** to
  the target, with the target and the days it has been open beside it. The
  dashes run to the axis, where the tag gives the move left. It shortens as
  price gets closer.
- **Closed.** A lighter line, as tall as the move it called for when it opened.
  Dots run to the bar where price reached the target, marked **closed day 3**
  (or **3d** where there is little room).
- **Expired.** Not reached in 10 trading days: the line ends in a ×.

![QQQ on 5-minute bars, live data: two open p-bars below price and two closed ones](images/chart-pbars.png)

Days are trading days, and an evening bar belongs to the next one. The pane's
title lists the open targets with the move left, the days open and two chances.
Point at a line or a closing mark for that p-bar's own times, its opposite level
and the 4-hour chance it started with.

- **4h 40%, opposite 38%.** The next four trading hours: the chance of touching
  the target, and of touching the **opposite level**, the same distance the other
  way from where the p-bar opened. They start equal, because the wick's direction
  says little about which comes first, and part as price moves. They come from the
  distance, how far the symbol usually travels at that time of day, its volatility
  and how busy the last 20 candles are. Once price has been to the opposite level
  the title says **went opposite first**.
- **By day 10 88%.** The same for the trading days left.

Ordinary prices that far away are reached about as often, so neither is an edge.
No chance is shown for a symbol whose 5-minute prices only bounce between quotes,
or, for the 4-hour one, with under eight sessions of history.

P-bars are always found on 5-minute bars with extended hours, so they are the
same at every bar size, and with **Ext hours** off. Charts longer than that
history (about six weeks) say where the p-bars start. The **P-Bars** layer
button switches the pane off.

### Playbook

One analyst's way of reading the greeks, done by rule. The card is on the
Terminal, under the price chart, and above the chart on the Chart view (one line
there; click it to open). It follows the view's symbol. ES and SPX are read from
SPX options, or SPY's when SPX has no current chain; NQ and NDX from NDX or QQQ.

- **Greek checks**, on the options that expire next (the same day, for an index)
  and re-read all day. ▲ bullish, ▼ bearish, – neither.
  - *Gamma*: positive, with price above the gamma flip. The flip is the
    analyst's "full bullish trigger".
  - *Delta*: calls outweigh puts.
  - *Vanna*: positive while VIX is falling.
  - *Charm*: less than half as negative as at 15:20 ET the previous trading day.
- **Verdict.** Gamma, delta and vanna give the side. All three bullish with charm
  as well is **fully bullish**; all three with charm still negative is **bullish,
  trap risk**, the analyst's trap rally. When they disagree it is *mixed*, and the
  card shows levels both ways.
- **First target.** The strike with the most call gamma above price (put gamma,
  on the way down) among options up to 30 days out, no more than two normal daily
  moves away.
- **Volume.** How busy the session was when the target was reached, for the time
  of day, and how much of it was in candles going that way.
- **Extension zone.** 61.8% to 78.6% of the way back from the low since the year's
  high to that high, on a log scale. A top there is a *lower high*: the analyst's
  bull trap. On the way down it is mirrored.

The levels are set at 09:20 ET and stay fixed for the day; the greeks keep
updating. Cash indexes have no pre-market, so their day starts at the open, and
until then SPX and NDX show the previous one; use ES or NQ before the open.

![The Playbook card on the Terminal, opened](images/playbook.png)

What to keep in mind:

- The chances come from distance, time and volatility. The greeks do not change
  them, because there is no stored history of the greeks to test that on.
- Strong volume at the target was tested, and made little difference.
- **Charm** follows the analyst: less negative charm is bullish. The hedging
  arithmetic says the reverse, and the card says so beside the number.
- Charm needs the previous trading day's chain. While it runs, gexdash saves SPX,
  SPY, NDX and QQQ soon after the open and again at 15:20 ET, about 3 MB a day in
  `~/.gexdash/chains.db` (or in Postgres, under Docker), and the card says when. It cannot save while it is closed
  or the computer is asleep. Without a saved chain charm is left unjudged and the
  verdict stops at *bullish*. `GEXDASH_SAVE_CHAINS` in `.env` changes the list, and
  `off` stops it.
- Compare the *change* in charm with other dashboards, not its size: they scale it
  differently.
- Futures zones use each contract's own prices. Charts adjusted for contract rolls,
  thinkorswim's among them, put the same zone higher or lower; the card's notes give
  that version too.

### Your own studies (thinkScript)

**Studies** on the Chart toolbar opens the list of your own indicators.
**New study**, then paste a study from thinkorswim's study editor (or
**Import .txt…** a script you saved), and **Save and show**. The script is
checked as you type: the line under the editor says how many plots it draws
and where, or names the first problem with its line and column. Its `input`s
appear as a form: change a value there instead of editing the script.

![The Studies dialog with a momentum study and its two inputs](images/studies.png)

- A script with `declare lower;` gets its own pane under MACD, scaled to the
  bars on screen as thinkorswim's lower panes are. Without it the plots draw
  on the price pane and their values join the legend.
- Plot colours, weights, dashes, histograms, points and arrows are drawn as
  the script sets them. `AddLabel` text sits in the pane's title (or the
  legend), as of the latest bar.
- The tick box beside each study shows or hides it on every chart; the
  button reads **Studies · 2** while two are on. Studies are saved by the
  server (in `~/.gexdash/studies.json`, or in Postgres under Docker), so every
  tab and browser on this machine sees the same list.
- Not supported, and named when found: `fold`, `script { }` blocks, calling
  another study as a function (`MACD()`), and secondary aggregation
  (`close(period = …)`). Clouds and chart bubbles are skipped with a note.
  `HighestAll` and `LowestAll` cover the bars on screen.
- A study runs over the same bars the chart draws. To match a thinkorswim
  chart of an ETF on intraday bars, turn on **Ext hours** when that chart
  shows extended hours; futures are always the full session, adjusted for
  rolls unless **Adjust rolls** is off.

### Intraday

Intraday follows TradingView's default sessions: ETFs in regular hours
(the **Ext hours** switch adds pre- and post-market; it reads On in green),
ES and NQ over the full electronic
session. A faint line marks each session break. Hourly and 4-hour bars start
at the session open (9:30, 10:30 … ET for ETFs; 18:00, 22:00 … ET for
futures). Intraday charts refresh every 30 seconds while the market is open.
A timed refresh redraws in place, without dimming the chart. If one fails, the
chart you had stays, and the note above it says when the refresh failed and
how old the chart is. A load you ask for (a new symbol, range or bar size)
dims the chart only if it takes longer than half a second.

Nothing refreshes by itself from Friday 20:00 ET, when after-hours trading ends, to
Sunday 18:00 ET, when futures reopen. The header then counts down to the open.
At 18:00 the view on screen reloads at once, and **Stream**, if it is on,
starts by itself. Reloading the page or picking a symbol still loads at any
time. Holidays are not taken into account.

![QQQ, five days of 15-minute bars](images/chart-intraday.png)

### Moon and Sun

**Moon/Sun**, on the Chart view's layer buttons and beside RSI, MACD and ADX/DI
on the Terminal, adds the lunar-solar layer. It is off until you switch it on,
and then remembered.

- The chart runs on past the last bar into **future dates**. A dashed line
  marks today.
- A **dotted path** from the last close projects price, labelled "High Dec 22",
  "Low Dec 31" and so on at its turns. This needs daily, weekly or monthly
  bars; intraday charts get the pane alone.
- A **Lunar–solar cycle pane** draws LSC (orange) and its 1st (blue) and 2nd
  (green) derivatives, solid over the bars and dotted into the future. Each is
  scaled to ±1. Icons along its top mark new ●, quarter ◐ ◑ and full ○ moons,
  ☉ equinoxes and solstices, and P/A perigee and apogee. Hover one for its
  time.
- The **legend** (or the Terminal's readout) adds the Moon's phase, share lit,
  distance and declination, and the next new or full moon. Hover a future date
  to read its projected price.

The model is gexdash's own, listed with the other rules under the chart. Read
the note above the chart before the path. It reports how the model did on the
last quarter of the history, which it was not fitted to, against calls with no
skill. If the correlation there sits inside its noise band, the path is a
drawing of the fit, not a forecast.

### Futures and contract rolls

ES and NQ are **adjusted for contract changes** by default, as thinkorswim's
option of the same name does: before each quarterly roll (the Monday of
expiry week), prices are shifted so the last close meets the first open after
it. Without that, every roll prints a step that looks like a breakout.
**Adjust rolls** switches it off, and a small `roll` mark sits along the foot
of the price pane at each change.

![ES, two years of daily bars, with roll marks](images/chart-futures-rolls.png)

## 7. Drawing on the charts

Both price charts, the Terminal's and the Chart view's, have a drawing
toolbar down their left side. Each group opens a menu of its tools, each
with an icon sketching what it draws. A small **›** at a button's right edge
marks the ones that open a menu. A drawing belongs to its symbol, not to the
chart: draw on QQQ in the Chart view and it is on QQQ in the Terminal too, at
any bar size. Drawings are kept in this browser. A point outside the bars a
chart has loaded (a drawing from a 1Y chart viewed on 3M, or one past the
last bar) is placed by the calendar: weekdays for daily bars with holidays not
modelled, and on intraday bars by the bar size, without a session calendar.
There it is close, not exact.

| Group | Tools |
|---|---|
| Cursors | Cross, Dot, Arrow (crosshair lines hidden), Eraser |
| Lines, channels, pitchforks | Trend line, Ray, Extended line, Info line, Horizontal line and ray, Vertical line, Cross line, Parallel channel, Regression trend (±2σ), Pitchfork, Schiff and Modified Schiff pitchforks |
| Fibonacci and Gann | Fib retracement, Trend-based fib extension, Fib channel, Fib time zone, Fib speed resistance fan, Fib circles, Gann box, Gann square, Gann fan |
| Patterns, Elliott waves, cycles | XABCD and ABCD (with their ratios), Triangle pattern, Head and shoulders, Elliott impulse (1-5), correction (A-B-C), triangle (A-E), double (W-X-Y) and triple (W-X-Y-X-Z) combos, Cyclic lines, Time cycles, Sine line |
| Forecasting, volume, measures | Long and Short position (reward, risk, R/R), Forecast, Anchored VWAP, Fixed range volume profile (POC, 70% value area), Price range, Date range, Date and price range |
| Brushes, arrows, shapes | Brush, Highlighter, Arrow, Arrow marks up and down, Rectangle, Circle, Ellipse, Triangle, Path, Curve |
| Then | Magnet (snap to the bar's open, high, low or close), **Lock all**, **Hide all**, Remove (the selected drawing, or all of the symbol's with a second click) |

**Placing.** Open a group, pick a tool, then click each point. For two-point
tools you can also press, drag and release. A Path finishes on a double-click
or Enter. Afterwards the pointer goes back to the cursor you last used.
Points snap to bars, and with **Magnet** on, price snaps to the nearest open,
high, low or close of that bar. You can draw past the last bar: future dates
follow the Moon/Sun layer's rule (weekdays for daily bars, weeks, months).

**Editing.** With a cursor tool, click a drawing to select it: its points get
handles. Drag a handle to move that point, drag the drawing to move all of
it, press Delete to remove it, or use the Eraser. Escape cancels a drawing in
progress or clears the selection. **Lock all** stops drawings being selected,
moved or erased; new ones can still be drawn. **Hide all** hides them; picking
a drawing tool shows them again. The bin removes the selected drawing, or,
with none selected, every drawing of the symbol once clicked twice.

**Cursors.** Cross is the usual crosshair; Dot shows a dot for the pointer;
Arrow is the plain pointer with the crosshair lines hidden (the legend and
readout still follow it).

**Definitions that differ between platforms**, as gexdash draws them (each
tool's tooltip says the same):

- *Fib retracement* runs from the swing's start, level 1, to its end, level 0:
  0.618 is a 61.8% pullback from where the move ended.
- *Trend-based fib extension* projects the move from point 1 to point 2 from
  point 3.
- *Schiff pitchfork* starts its median halfway between points 1 and 2 in
  price, at point 1's time; *Modified Schiff* halfway in both time and price.
- *Gann fan*: point 2 sets the 1x1; "1x2" is one unit of price per two of time.
- *Regression trend*: least squares of the closes between the points, with
  ±2 standard deviations of the residuals.
- *Fixed range volume profile*: 24 rows, each bar's volume spread over the
  prices it traded through, the fullest row as the POC and the 70% around it
  as the value area.
- *Fib circles* and *Circle* are round on screen, so they change shape against
  the prices when you zoom.

## 8. VIX Term Structure

The VX futures curve on the left, a volatility index's daily chart on the
right.

![VIX Term Structure: the VX curve beside VIX1D candles](images/vix.png)

**Left: the term structure.** One point per monthly VX contract, labelled by
month and days to expiry, joined by straight lines with the value printed at
each point, as on cboe.com. The heading gives the **trade date**: the curve is
end of day (CBOE's delayed intraday quotes refuse scripted clients, and Schwab
does not quote VX futures), so during the session it is yesterday's curve. A
hollow point is a contract that did not trade that day, plotted at its
settlement. The chips above the chart read the front month, **M2 − M1**
(positive is contango, negative backwardation) and **M1 − VIX**. Hover a
contract for its expiry, settlement, change, previous close, day range,
volume and open interest.

The legend switches lines on and off, struck through when off, and is
remembered: **Last**, **Settle**, **Previous close** and **Day range** (each
contract's high-low bar with an open tick) for the futures; the **VIX9D, VIX,
VIX3M, VIX6M, VIX1Y and VIXMO** levels as dashed horizontal lines; and
**HV10/20/30**, the S&P 500's realised volatility. The scale always covers
what is switched on, so a far-off line flattens the curve. With Schwab
connected the index lines are live; without it they are CBOE's last close.
The line under the legend says which. Bid and ask are listed but disabled:
the end-of-day files do not carry them.

**Right: the index chart.** Daily candles for **VIX1D** (or VIX9D, VIX,
VIX3M, VIX6M) with the **200-week average** and **RSI 14** beneath, over
1M to All. Both are computed over the index's whole history, so even 1M has
no warm-up gap. Hover for any day's open, high, low, close and change. While
Schwab has a newer print than CBOE's file, today's candle is live, marked
**live**.

## 9. Gamma History

Net dealer gamma per day, SPX above QQQ.

![Gamma History on an invented CSV, with the latest value marked](images/gamma-history.png)

*The screenshot uses an invented CSV, to show the view without republishing
anyone's data.* The dashed line and the dot mark the
latest value; below zero, shown in parentheses, dealers are short gamma. Hover
for any day. The range applies to both charts.

Each chart draws one source, chosen by the tabs when there are two:

- **An imported CSV.** For SPX, open SqueezeMetrics' page from the link under
  the chart, press **CSV** there, then **Import CSV** here. It runs from May 2011.
  Do this again whenever you want newer days: their terms rule out systematic
  retrieval, so gexdash does not fetch it for you. Any file with `date` and `gex`
  columns works, for either symbol. A new file replaces the old one.
- **gexdash.** This app's own model over the chains it has stored. Schwab serves
  no past open interest, so it cannot be backfilled: each session you open this
  view, or the symbol in the Terminal, adds a point, and so do the
  [chains saved each trading day](#playbook) while the server runs. Gaps over
  5 days break the line.

The sources are different models. Compare a day with other days of the same
source, not with the other source or another vendor's chart.

## 10. P-Bars view

Every open [p-bar](#p-bars) of QQQ, SPY, the 25 largest Nasdaq-100 holdings and
the 30 Dow stocks, in one table: 49 tickers, as the two stock lists share 8. Each is found on
that stock's 5-minute extended-hours bars, exactly as the Chart view's P-Bars
pane finds it.

| Control | What it does |
|---|---|
| **All · QQQ & SPY · Nasdaq-100 top 25 · Dow 30** | Which tickers' p-bars are listed |
| **Chance: By day 10 · Next 4 hours** | Which chance ranks the table and decides the highlight. By day 10 is the chance of a touch in the trading days the p-bar has left; the 4-hour one is the next four trading hours, so it is lower |
| **Highlight ≥ 30% … ≥ 80%** | Rows whose chance is at least this are shaded green and tagged. 50% is the default: more likely than not |
| **Highlighted only** | Hides the other rows |
| **Rescan** | Fetches every stock again. The view also rescans every 3 minutes while it is open, except from Friday 20:00 to Sunday 18:00 ET |

![The P-Bars view on live data, rows at 50% or more highlighted](images/pbars-view.png)

Only open p-bars are listed. One leaves the table once normal trading reaches
its target (closed) or 10 trading days pass (expired); the Chart view's P-Bars
pane shows it from then on. Point at the **ⓘ** beside a column's name for what
the column means.

Click a ticker to open it on the Chart view with the P-Bars pane on. The two
shaded columns are the **opposite level**, the same distance the other way from
where the p-bar opened. **Opposite** is its price. **First 4h** is how far
price went against the target in the first four trading hours after the p-bar,
as a share of the way to the opposite level: *62%* means it got 62% of the way
there, *100%* or more that it reached it, and *so far* that those hours are not
over yet. Point at it for the prices. **Opposite 4h** is the chance
of reaching it in the next four trading hours, or, once price has been there,
when: *hit same day* or *hit in 3 days*, counted in trading days after the
p-bar printed. Point at it for the time. The p-bar stays open either way: of
the 195 stored p-bars that went to the opposite level first (from 9 November to
22 December 2026), 172 still reached the target within 10 trading days.

A stock whose prices only jump between quotes (thin extended hours) gets no
chance; it is named under the table and its rows are listed last. Stocks that
fail to load are named under the table, grouped by the reason. If the reason
is the Schwab login, the scan stops there rather than asking for each stock.

Every p-bar the view finds is kept. When a stock fails to load, the p-bars it
had open the last time it did are listed in its place, dimmed and tagged
*stored, as of* that time. Their price and chances are from then, so they are
never highlighted. The whole stored record is at `/api/pbars/history`.

> The chance is distance, volatility and time only. A high one means the target
> is near for how much that stock moves, not that the wick pulls price there.

The two lists are fixed in `gexdash/pbarscan.py` with the date they were read
(Invesco QQQ's holdings by weight, and the Dow's members). Edit them there when
the indexes change.

## 11. Time zone

Click the zone tag beside the clock (it reads **ET** by default). Every time
on screen follows your choice: the clock, intraday axis times, crosshair tags,
the readout, the legend and signal tooltips.

![The time-zone picker](images/time-zone-picker.png)

- **New York** is the exchange's own time and the default.
- **Local** follows your computer, including when you travel.
- The rest are the main market centres. Any other zone works from a link:
  `?tz=America/Sao_Paulo`.

Sessions stay the exchange's: hourly bars still start at 9:30 New York time,
and daily bars keep their dates in every zone. A session divider names its
trading day, so in Tokyo a bar from Monday's US session reads Tuesday morning
under a "Mon" divider. That is correct.

## 12. Light and dark

**◐** in the top bar switches theme; `?theme=dark` links it. Both palettes
were checked for colour-vision deficiency, and calls and puts are blue and
orange, never green and red.

![Dark theme](images/chart-dark.png)

## 13. Links you can share

Every screen can be linked. A link's parameters apply to that page; only
`view` is also remembered as your choice.

| Parameter | Values | Example |
|---|---|---|
| `view` | `terminal` `columns` `chart` `vix` `gamma` `pbars` | `?view=columns`, `?view=pbars` |
| `symbol` | any symbol for Terminal and Columns | `?symbol=QQQ`, `?symbol=AAPL` |
| `theme` | `light` `dark` | `?theme=dark` |
| `tz` | `exchange`, `local`, or any IANA zone | `?tz=Europe/London` |
| `chart` | any symbol for the Chart view | `?view=chart&chart=USO`, `&chart=/CL` |
| `chart_range`, `chart_interval` | as in the table above | `&chart_range=2Y&chart_interval=1W` |
| `chart_session` | `rth` (regular hours) or `eth` (extended), ETFs only | `&chart_session=eth` |
| `chart_adjust` | `on` or `off`, ES and NQ only | `&chart_adjust=off` |
| `chart_astro` | `on` or `off`: the Chart view's Moon/Sun layer | `&chart_astro=on` |
| `chart_pbars` | `on` or `off`: the Chart view's P-Bars pane | `&chart_pbars=off` |
| `chart_profile_gap` | −10 to 10: bars between the newest one and the volume profile | `&chart_profile_gap=0` |

The HTTP API behind the dashboard is documented in [api.md](api.md), and
interactive OpenAPI docs are served at `/api/docs` while it runs.

## 14. Troubleshooting

| What you see | What it means |
|---|---|
| `SYNTHETIC — NOT MARKET DATA` | You're on the mock provider. Follow [section 2](#2-connect-schwab-for-live-data). |
| "Schwab credentials are configured but not connected" | Open `/connect` and authorize. |
| "Refresh token expires in N days" | Reconnect at `/connect` before it lapses; Schwab requires it every 7 days. |
| ES or NQ exposure unavailable on Schwab | Expected: Schwab's chain API refuses futures options. Use the Chart view for ES and NQ. |
| `STALE CHAIN` or a degraded-feed notice | The latest fetch failed, or came back without open interest, so the last usable chain is shown with its age and the reason. Retries back off on their own; *↻ refetch* retries now. |
| A greyed interval in the Terminal | That bar size can't cover that range; pick a coarser one. |
| "Price history unavailable" | The provider can't serve bars for that symbol or range; the reason is shown in place. |
| DEX looks enormous | A consequence of the default dealer assumption, explained in [methodology §4](methodology.md#why-dex-looks-enormous). |
| `Address already in use` | Another program holds port 8420: `GEXDASH_PORT=8430 python -m gexdash.server`. |
| Docker: `port is already allocated` | A local `gexdash` (or another program) holds 8420 or 5433. Stop it, or set `GEXDASH_APP_PORT` or `GEXDASH_DB_PORT` in `.env`. |
| `/api/health` answers 503 | The server is up but its database is not. `docker compose ps` and `docker compose logs db` say why. |
| "The refresh at … failed" above a chart | A timed refresh failed, so the chart shown is the last one that loaded, from the time given. The next refresh tries again. |
| P-Bars rows dimmed and tagged *stored, as of* | That stock failed to load this time. Its rows are the p-bars it had open when it last loaded, never highlighted. |
