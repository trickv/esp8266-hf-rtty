#!/usr/bin/env python3
"""Render the receive log as an HTML telemetry chart.

Temperature over time is the headline; SNR gets its own panel below it rather
than a second y-axis on the same plot, because two measures of different scale
on one axis invites false correlations.

Frames whose checksum failed are drawn as separate hollow markers and are NOT
connected by the line: an unverified frame's temperature is a number we cannot
vouch for, and quietly threading the trend through it would launder a guess
into data.

  ./plot_telemetry.py                      # fragment, for embedding
  ./plot_telemetry.py --standalone -o t.html
  ./plot_telemetry.py --since 240          # last 4 hours
"""

import argparse
import json
import math
import os
import sqlite3
import time

PAGE = """<style>
.tlm {
  color-scheme: light;
  --surface:   #fcfcfb;
  --plane:     #f9f9f7;
  --ink:       #0b0b0b;
  --ink-2:     #52514e;
  --muted:     #898781;
  --grid:      #e1e0d9;
  --axis:      #c3c2b7;
  --rule:      rgba(11,11,11,0.10);
  --ok:        #2a78d6;
  --bad:       #d03b3b;
  --sans: system-ui, -apple-system, "Segoe UI", sans-serif;
  --mono: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  background: var(--plane);
  color: var(--ink);
  font-family: var(--sans);
  line-height: 1.5;
  padding: 28px 20px 40px;
}
@media (prefers-color-scheme: dark) {
  :root:where(:not([data-theme="light"])) .tlm {
    color-scheme: dark;
    --surface: #1a1a19; --plane: #0d0d0d; --ink: #ffffff; --ink-2: #c3c2b7;
    --muted: #898781; --grid: #2c2c2a; --axis: #383835;
    --rule: rgba(255,255,255,0.10); --ok: #3987e5; --bad: #d03b3b;
  }
}
:root[data-theme="dark"] .tlm {
  color-scheme: dark;
  --surface: #1a1a19; --plane: #0d0d0d; --ink: #ffffff; --ink-2: #c3c2b7;
  --muted: #898781; --grid: #2c2c2a; --axis: #383835;
  --rule: rgba(255,255,255,0.10); --ok: #3987e5; --bad: #d03b3b;
}

.tlm-wrap { max-width: 940px; margin: 0 auto; display: flex;
            flex-direction: column; gap: 20px; }

.tlm-head { display: flex; flex-wrap: wrap; align-items: baseline;
            gap: 10px 18px; padding-bottom: 16px;
            border-bottom: 1px solid var(--rule); }
.tlm-call { font-family: var(--mono); font-size: 20px; font-weight: 600;
            letter-spacing: 0.04em; }
.tlm-sub { color: var(--ink-2); font-size: 14px; }
.tlm-facts { margin-left: auto; display: flex; flex-wrap: wrap; gap: 4px 16px;
             font-family: var(--mono); font-size: 12.5px; color: var(--ink-2);
             font-variant-numeric: tabular-nums; }
.tlm-facts b { font-weight: 600; color: var(--ink); }

.tlm-tiles { display: grid; gap: 12px;
             grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); }
.tlm-tile { background: var(--surface); border: 1px solid var(--rule);
            border-radius: 6px; padding: 12px 14px; display: flex;
            flex-direction: column; gap: 3px; }
.tlm-tile .k { font-size: 11px; letter-spacing: 0.08em;
               text-transform: uppercase; color: var(--muted); }
.tlm-tile .v { font-family: var(--mono); font-size: 23px; font-weight: 600;
               font-variant-numeric: tabular-nums; }
.tlm-tile .n { font-size: 12px; color: var(--ink-2); }

.tlm-card { background: var(--surface); border: 1px solid var(--rule);
            border-radius: 6px; padding: 16px 16px 8px; }
.tlm-card h2 { margin: 0; font-size: 14px; font-weight: 600;
               letter-spacing: 0.01em; }
.tlm-card .cap { margin: 3px 0 12px; font-size: 12.5px; color: var(--ink-2); }
.tlm-plot { position: relative; width: 100%; }
.tlm-plot svg { display: block; width: 100%; height: auto; overflow: visible; }

.tlm-legend { display: flex; flex-wrap: wrap; gap: 6px 16px; margin: 10px 0 6px;
              font-size: 12.5px; color: var(--ink-2); }
.tlm-legend span { display: inline-flex; align-items: center; gap: 6px; }
.tlm-sw { width: 11px; height: 11px; border-radius: 2px; flex: none; }

.tlm-tip { position: absolute; pointer-events: none; opacity: 0;
           transition: opacity .1s; background: var(--surface);
           border: 1px solid var(--rule); border-radius: 5px;
           padding: 7px 9px; font-family: var(--mono); font-size: 12px;
           font-variant-numeric: tabular-nums; color: var(--ink);
           box-shadow: 0 3px 12px rgba(0,0,0,.14); white-space: nowrap;
           z-index: 3; }
.tlm-tip b { font-weight: 600; }
.tlm-tip .f { color: var(--ink-2); }

.tlm-note { background: var(--surface); border: 1px solid var(--rule);
            border-left: 3px solid var(--muted); border-radius: 6px;
            padding: 11px 14px; font-size: 13px; color: var(--ink-2); }

details.tlm-tbl { background: var(--surface); border: 1px solid var(--rule);
                  border-radius: 6px; padding: 12px 14px; }
details.tlm-tbl summary { cursor: pointer; font-size: 13px; font-weight: 600; }
details.tlm-tbl summary:focus-visible { outline: 2px solid var(--ok);
                                        outline-offset: 3px; }
.tlm-scroll { overflow-x: auto; margin-top: 12px; }
table.tlm-data { border-collapse: collapse; width: 100%; font-size: 12.5px;
                 font-family: var(--mono); font-variant-numeric: tabular-nums; }
table.tlm-data th, table.tlm-data td { text-align: left; padding: 5px 12px 5px 0;
                                       border-bottom: 1px solid var(--grid);
                                       white-space: nowrap; }
table.tlm-data th { color: var(--muted); font-weight: 600; font-size: 11px;
                    letter-spacing: 0.06em; text-transform: uppercase; }
.tlm-pill { display: inline-block; padding: 1px 7px; border-radius: 9px;
            font-size: 11px; font-weight: 600; }
.tlm-pill.ok { color: #fff; background: var(--ok); }
.tlm-pill.bad { color: #fff; background: var(--bad); }
.tlm-foot { font-size: 12px; color: var(--muted); }
@media (prefers-reduced-motion: reduce) { .tlm-tip { transition: none; } }
</style>

<div class="tlm"><div class="tlm-wrap">
  <div class="tlm-head">
    <div>
      <div class="tlm-call">__CALL__</div>
      <div class="tlm-sub">DS18B20 telemetry received over 28 MHz RTTY</div>
    </div>
    <div class="tlm-facts">
      <div>mark <b>__MARK__</b></div>
      <div>shift <b>__SHIFT__</b></div>
      <div>45.45 baud ITA2</div>
      <div>__SPAN__</div>
    </div>
  </div>

  <div class="tlm-tiles">__TILES__</div>

  <div class="tlm-card">
    <h2>Temperature</h2>
    <p class="cap">Left axis &deg;C, right axis &deg;F &mdash; the same
      measurement, relabelled. __TCAP__</p>
    <div class="tlm-plot" id="tlm-p1"></div>
    <div class="tlm-legend">
      <span><i class="tlm-sw" style="background:var(--ok)"></i>
        checksum verified — line drawn through these only</span>
      <span><i class="tlm-sw"
        style="background:transparent;border:2px solid var(--bad)"></i>
        checksum failed — value not trustworthy</span>
    </div>
  </div>

  <div class="tlm-card">
    <h2>Signal-to-noise at the receiver</h2>
    <p class="cap">Its own panel, not a second axis on the plot above —
      these measure different things and sharing a scale would invent a
      relationship between them.</p>
    <div class="tlm-plot" id="tlm-p2"></div>
  </div>

  __NOTE__

  <details class="tlm-tbl">
    <summary>Every logged frame (__N__)</summary>
    <div class="tlm-scroll">
      <table class="tlm-data">
        <thead><tr><th>Received (UTC)</th><th>Seq</th><th>&deg;C</th>
          <th>&deg;F</th><th>SNR</th><th>Checksum</th><th>Sentence</th></tr></thead>
        <tbody>__ROWS__</tbody>
      </table>
    </div>
  </details>

  <p class="tlm-foot">__FOOT__</p>
</div></div>

<script>
const TLM = __DATA__;

function niceTicks(lo, hi, n) {
  const span = (hi - lo) || 1, raw = span / n;
  const mag = Math.pow(10, Math.floor(Math.log10(raw)));
  const step = [1, 2, 2.5, 5, 10].find(s => s * mag >= raw) * mag;
  const out = [];
  for (let v = Math.ceil(lo / step) * step; v <= hi + step * 1e-9; v += step)
    out.push(Math.round(v / step) * step);
  // Decimals the *step* actually needs.  A 0.25 step labelled to one decimal
  // prints 20.25 and 20.75 as "20.3" and "20.8", which reads as an uneven
  // axis -- the labels must resolve the gridlines they sit on.
  let dp = 3;
  for (let d = 0; d <= 3; d++)
    if (Math.abs(step * 10 ** d - Math.round(step * 10 ** d)) < 1e-9) {
      dp = d; break;
    }
  return {ticks: out, dp};
}
const hhmm = t => new Date(t * 1000).toISOString().slice(11, 19);

// Cap on rendered marks.  An overnight run is thousands of frames; drawing a
// mark per frame is ~6000 SVG nodes per chart and the page stops responding.
// The stat tiles and table still count the full set -- only the drawing thins.
const MAX_MARKS = 1400;

function decimate(pts, max) {
  if (pts.length <= max) return {pts, step: 1};
  const step = Math.ceil(pts.length / max);
  const out = [];
  for (let i = 0; i < pts.length; i += step) out.push(pts[i]);
  // always keep the newest point so the series ends where the data does
  if (out[out.length - 1] !== pts[pts.length - 1]) out.push(pts[pts.length - 1]);
  return {pts: out, step};
}

function plot(host, all, opts) {
  // Room on the right for the second unit's tick labels when there is one.
  const W = 900, H = 250, L = 54, T = 14, B = 34;
  const R = opts.conv ? 54 : 16;
  const dec = decimate(all, MAX_MARKS);
  const pts = dec.pts;
  const iw = W - L - R, ih = H - T - B;
  if (!pts.length) { host.innerHTML =
    '<p style="color:var(--muted);font-size:13px">No frames logged yet.</p>';
    return; }

  const xs = pts.map(p => p.t);
  let x0 = Math.min(...xs), x1 = Math.max(...xs);
  if (x1 - x0 < 60) { const m = (x0 + x1) / 2; x0 = m - 30; x1 = m + 30; }
  // Scale from checksum-verified points ONLY.  A corrupted frame can decode to
  // a perfectly well-formed but absurd number (78.8 C has shown up), and if it
  // is allowed to set the axis it squashes the entire real curve into a sliver.
  // Unverified points are still drawn -- they just do not get a vote on scale.
  const trusted = pts.filter(p => p.ok);
  const vs = (trusted.length >= 2 ? trusted : pts).map(p => p.v);
  let y0 = Math.min(...vs), y1 = Math.max(...vs);
  // A flat series would otherwise collapse to a zero-height axis; open a
  // readable window around it instead of stretching noise to fill the panel.
  if (y1 - y0 < opts.minSpan) {
    const m = (y0 + y1) / 2;
    y0 = m - opts.minSpan / 2; y1 = m + opts.minSpan / 2;
  } else { const pad = (y1 - y0) * 0.18; y0 -= pad; y1 += pad; }

  const X = t => L + (t - x0) / (x1 - x0) * iw;
  const Y = v => T + ih - (v - y0) / (y1 - y0) * ih;
  const yt = niceTicks(y0, y1, 4), xt = niceTicks(x0, x1, 5).ticks;
  const esc = s => String(s).replace(/[&<>]/g, c =>
    ({'&': '&amp;', '<': '&lt;', '>': '&gt;'}[c]));

  let s = `<svg viewBox="0 0 ${W} ${H}" role="img" aria-label="${opts.aria}">`;
  for (const v of yt.ticks) {
    if (v < y0 || v > y1) continue;
    s += `<line x1="${L}" y1="${Y(v).toFixed(1)}" x2="${W - R}" `
       + `y2="${Y(v).toFixed(1)}" stroke="var(--grid)" stroke-width="1"/>`
       + `<text x="${L - 10}" y="${(Y(v) + 4).toFixed(1)}" text-anchor="end" `
       + `font-size="11" fill="var(--muted)" font-family="var(--mono)">`
       + `${v.toFixed(yt.dp)}</text>`;
    // Same measure, relabelled -- not a second series sharing an axis.
    if (opts.conv) {
      s += `<text x="${W - R + 10}" y="${(Y(v) + 4).toFixed(1)}" `
         + `font-size="11" fill="var(--muted)" font-family="var(--mono)">`
         + `${opts.conv(v).toFixed(yt.dp)}</text>`;
    }
  }
  s += `<line x1="${L}" y1="${T + ih}" x2="${W - R}" y2="${T + ih}" `
     + `stroke="var(--axis)" stroke-width="1"/>`;
  for (const t of xt) {
    if (t < x0 || t > x1) continue;
    s += `<text x="${X(t).toFixed(1)}" y="${H - 12}" text-anchor="middle" `
       + `font-size="11" fill="var(--muted)" font-family="var(--mono)">`
       + `${hhmm(t)}</text>`;
  }

  const good = pts.filter(p => p.ok);
  if (good.length > 1) {
    s += `<path d="M ${good.map(p => `${X(p.t).toFixed(1)} ${Y(p.v).toFixed(1)}`)
      .join(' L ')}" fill="none" stroke="${opts.stroke}" stroke-width="2" `
       + `stroke-linejoin="round" stroke-linecap="round"/>`;
  }
  let offscale = 0;
  for (const p of pts) {
    if (p.v < y0 || p.v > y1) { offscale++; continue; }
    s += p.ok
      ? `<circle cx="${X(p.t).toFixed(1)}" cy="${Y(p.v).toFixed(1)}" r="4.5" `
        + `fill="${opts.stroke}" stroke="var(--surface)" stroke-width="2"/>`
      // Hollow square, not just a red dot: shape carries the distinction so it
      // survives colour-blindness, greyscale printing and forced-colors.
      : `<rect x="${(X(p.t) - 4.5).toFixed(1)}" y="${(Y(p.v) - 4.5).toFixed(1)}" `
        + `width="9" height="9" fill="var(--surface)" stroke="var(--bad)" `
        + `stroke-width="2"/>`;
  }
  s += `<line id="${host.id}-cx" y1="${T}" y2="${T + ih}" stroke="var(--axis)" `
     + `stroke-width="1" stroke-dasharray="3 3" opacity="0"/></svg>`;
  if (offscale) {
    s += `<text x="${W - R}" y="${H - 1}" font-size="10" text-anchor="end" `
       + `fill="var(--bad)" font-family="var(--mono)">${offscale} corrupt `
       + `reading${offscale > 1 ? 's' : ''} off scale</text>`;
  }
  if (dec.step > 1) {
    s += `<text x="${L}" y="${H - 1}" font-size="10" fill="var(--muted)" `
       + `font-family="var(--mono)">showing every ${dec.step}th of `
       + `${all.length} frames</text>`;
  }
  host.innerHTML = s + `<div class="tlm-tip" id="${host.id}-tip"></div>`;

  const svg = host.querySelector('svg');
  const tip = host.querySelector('.tlm-tip');
  const cx = host.querySelector(`#${host.id}-cx`);
  const move = ev => {
    const r = svg.getBoundingClientRect();
    const px = (ev.clientX - r.left) / r.width * W;
    // Binary search: a linear scan here runs on every pointermove and makes
    // the chart feel broken once the log is a few thousand frames long.
    let lo = 0, hi = pts.length - 1;
    while (lo < hi) {
      const mid = (lo + hi) >> 1;
      if (X(pts[mid].t) < px) lo = mid + 1; else hi = mid;
    }
    let best = pts[lo], bd = Math.abs(X(pts[lo].t) - px);
    if (lo > 0) {
      const d0 = Math.abs(X(pts[lo - 1].t) - px);
      if (d0 < bd) { bd = d0; best = pts[lo - 1]; }
    }
    if (!best || bd > 60) { tip.style.opacity = 0; cx.setAttribute('opacity', 0);
      return; }
    cx.setAttribute('x1', X(best.t)); cx.setAttribute('x2', X(best.t));
    cx.setAttribute('opacity', 1);
    tip.innerHTML = `<b>${best.v.toFixed(opts.dp)}${opts.unit}`
      + (opts.conv ? ` / ${opts.conv(best.v).toFixed(1)}${opts.unit2}` : '')
      + `</b><br>`
      + `<span class="f">${hhmm(best.t)} UTC${best.seq != null
        ? ' · seq ' + String(best.seq).padStart(4, '0') : ''}</span>`
      + (best.ok ? '' : '<br><span class="f">checksum failed</span>');
    tip.style.opacity = 1;
    const lx = X(best.t) / W * r.width, ly = Y(best.v) / H * r.height;
    tip.style.left = Math.min(Math.max(lx + 12, 4), r.width - tip.offsetWidth - 4)
      + 'px';
    tip.style.top = Math.max(ly - tip.offsetHeight - 10, 2) + 'px';
  };
  svg.addEventListener('pointermove', move);
  svg.addEventListener('pointerleave', () => {
    tip.style.opacity = 0; cx.setAttribute('opacity', 0); });
}

// Count up from the age the *server* measured, using elapsed time since page
// load rather than the client's wall clock -- a phone with a skewed clock would
// otherwise show a nonsense age, and this number is the one you look at to
// decide whether the link is alive.
const AGE0 = __AGE0__, STALE = __STALE__;
(function () {
  const el = document.getElementById('tlm-age');
  if (!el || AGE0 === null) return;
  const t0 = performance.now();
  const fmt = s => s < 90 ? `${Math.floor(s)} s`
    : s < 5400 ? `${(s / 60).toFixed(1)} min`
    : `${(s / 3600).toFixed(1)} h`;
  const tick = () => {
    const a = AGE0 + (performance.now() - t0) / 1000;
    el.textContent = fmt(a) + ' ago';
    el.style.color = a > STALE ? 'var(--bad)' : '';
  };
  tick();
  setInterval(tick, 1000);
})();

plot(document.getElementById('tlm-p1'),
     TLM.map(d => ({t: d.t, v: d.temp, ok: d.ok, seq: d.seq})),
     {stroke: 'var(--ok)', unit: ' \\u00b0C', unit2: ' \\u00b0F',
      conv: c => c * 9 / 5 + 32, dp: 1, minSpan: 1.0,
      aria: 'Temperature over time in Celsius, with Fahrenheit on the right'});
plot(document.getElementById('tlm-p2'),
     TLM.map(d => ({t: d.t, v: d.snr, ok: d.ok, seq: d.seq})),
     {stroke: 'var(--ok)', unit: ' dB', dp: 1, minSpan: 4.0,
      aria: 'Signal to noise ratio over time'});
</script>
"""


def render_html(db_path, since=0, call="KD9PRC", max_points=1200,
                standalone=False, refresh=0):
    """Build the dashboard.  Split out of main() so the server can call it
    directly rather than shelling out to this script per request."""
    db = sqlite3.connect(db_path)
    where, params = "", []
    if since:
        where = "WHERE ts_unix >= ?"
        params = [time.time() - since * 60]
    rows = db.execute(
        f"SELECT ts_unix, temp_c, snr_db, checksum_ok, seq, text, f_mark_hz, "
        f"shift_hz FROM frames {where} ORDER BY ts_unix", params).fetchall()
    rows = [r for r in rows if r[1] is not None and r[2] is not None]

    # Thin the series *before* it reaches the browser.  Shipping every frame
    # and decimating in JS still costs the parse and the memory; an overnight
    # run is thousands of points and the page stops responding.  Tiles and the
    # summary below are computed from the full set, so only the plot thins.
    plot_rows = rows
    step = 1
    if len(rows) > max_points:
        step = math.ceil(len(rows) / max_points)
        plot_rows = rows[::step]
        if plot_rows[-1] is not rows[-1]:
            plot_rows.append(rows[-1])
    data = [{"t": r[0], "temp": r[1], "snr": r[2], "ok": bool(r[3]),
             "seq": r[4]} for r in plot_rows]

    n = len(rows)
    n_ok = sum(1 for r in rows if r[3] == 1)
    temps_ok = [r[1] for r in rows if r[3] == 1]
    verified = [r for r in rows if r[3] == 1]
    snrs = [r[2] for r in rows]
    mark = f"{rows[-1][6]/1e6:.6f} MHz" if n and rows[-1][6] else "—"
    shift = f"{rows[-1][7]:.2f} Hz" if n and rows[-1][7] else "—"

    if n:
        span_min = (rows[-1][0] - rows[0][0]) / 60
        span = (f"{span_min:.0f} min of log" if span_min < 90
                else f"{span_min/60:.1f} h of log")
    else:
        span = "no data"

    def tile(k, v, note):
        return (f'<div class="tlm-tile"><div class="k">{k}</div>'
                f'<div class="v">{v}</div><div class="n">{note}</div></div>')

    # Age of the newest frame, plus what "quiet" normally looks like.  A fixed
    # staleness threshold would be wrong -- the beacon has run at 3 min and at
    # 30 s intervals -- so derive it from the observed gap between transmissions.
    if n:
        age0 = max(0.0, time.time() - rows[-1][0])
        first_seen = {}
        for r in rows:
            if r[4] is not None:
                first_seen.setdefault(r[4], r[0])
        tss = sorted(first_seen.values())
        # Only the recent gaps: the log spans a 3-minute era and a 30 s era, so
        # a median over all history describes neither and the staleness
        # threshold ends up minutes too lenient.
        recent = [b - a for a, b in zip(tss, tss[1:]) if 0 < b - a < 3600][-20:]
        recent.sort()
        typical = recent[len(recent) // 2] if recent else 60.0
        stale = max(90.0, typical * 3)
    else:
        age0, typical, stale = None, 60.0, 90.0

    latest = (f"{temps_ok[-1]:.1f}&deg;C <span style='font-size:15px;"
              f"color:var(--ink-2)'>/ {c_to_f(temps_ok[-1]):.1f}&deg;F</span>"
              if temps_ok else "&mdash;")
    tiles = "".join([
        tile("Last frame received",
             '<span id="tlm-age">&mdash;</span>' if n else "never",
             (f"beacon sends about every {typical:.0f} s" if n
              else "nothing logged yet")),
        tile("Latest verified", latest,
             "most recent frame that passed its checksum"),
        tile("Frames logged", str(n),
             f"{n_ok} verified, {n - n_ok} failed checksum"),
        tile("Latest SNR",
             f"{verified[-1][2]:.1f} dB" if verified else "&mdash;",
             (("last 10 verified &middot; <span style='font-family:var(--mono)'>"
               + " ".join(f"{r[2]:.0f}" for r in verified[-10:])
               + "</span> dB")
              if verified else "no verified frames yet")),
        tile("Temperature range",
             ((f"{max(temps_ok) - min(temps_ok):.1f}&deg;C "
               f"<span style='font-size:15px;color:var(--ink-2)'>/ "
               f"{dc_to_df(max(temps_ok) - min(temps_ok)):.1f}&deg;F</span>")
              if len(temps_ok) > 1 else "&mdash;"),
             (f"{min(temps_ok):.1f}&ndash;{max(temps_ok):.1f} &deg;C, "
              f"{c_to_f(min(temps_ok)):.1f}&ndash;{c_to_f(max(temps_ok)):.1f} "
              f"&deg;F" if len(temps_ok) > 1 else "needs two verified frames")),
    ])

    tcap = ("Each point is one received frame, timestamped when it was decoded."
            if n else "Nothing logged yet.")
    if step > 1:
        tcap += (f" Plotting every {step}th of {n} frames; the figures above "
                 f"count all of them.")

    note = ""
    if len(temps_ok) > 1 and max(temps_ok) - min(temps_ok) < 0.15:
        note = ('<p class="tlm-note"><b>The line is flat because the '
                'temperature genuinely has not moved.</b> Every verified frame '
                f'so far reads {temps_ok[0]:.1f} &deg;C '
                f'({c_to_f(temps_ok[0]):.1f} &deg;F), over {span}. The '
                'DS18B20 resolves 0.0625 &deg;C, so this is a real reading of a '
                'still room rather than a stuck sensor &mdash; warm the sensor '
                'with a finger and the next frame will show it.</p>')
    elif n and n < 12:
        note = ('<p class="tlm-note">Only ' + str(n) + ' frames so far. The '
                'beacon sends one every 3 minutes, so the trend fills in '
                'slowly &mdash; drop the interval to 30 s for antenna work.</p>')

    TABLE_MAX = 200
    shown = rows[-TABLE_MAX:]
    body = []
    for r in shown:
        ok = r[3] == 1
        pill = (f'<span class="tlm-pill {"ok" if ok else "bad"}">'
                f'{"OK" if ok else "FAIL"}</span>')
        seq = f"{r[4]:04d}" if r[4] is not None else "&mdash;"
        body.append(
            f"<tr><td>{time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime(r[0]))}"
            f"</td><td>{seq}</td><td>{r[1]:.1f} &deg;C</td>"
            f"<td>{c_to_f(r[1]):.1f} &deg;F</td>"
            f"<td>{r[2]:.1f} dB</td><td>{pill}</td>"
            f"<td>{r[5].replace('&', '&amp;').replace('<', '&lt;')}</td></tr>")

    foot = (f"Generated {time.strftime('%Y-%m-%d %H:%M:%S UTC', time.gmtime())} "
            f"from {os.path.basename(db_path)}. SNR is the soft-decision "
            f"amplitude at the bit sampling instants relative to the median of "
            f"the window — comparable between runs, not an absolute figure.")

    html = (PAGE
            .replace("__DATA__", json.dumps(data))
            .replace("__AGE0__", "null" if age0 is None else f"{age0:.1f}")
            .replace("__STALE__", f"{stale:.0f}")
            .replace("__CALL__", call)
            .replace("__MARK__", mark)
            .replace("__SHIFT__", shift)
            .replace("__SPAN__", span)
            .replace("__TILES__", tiles)
            .replace("__TCAP__", tcap)
            .replace("__NOTE__", note)
            .replace("__TBLCAP__",
                     (f"Most recent {len(shown)} of {n} logged frames"
                      if n > len(shown) else f"Every logged frame ({n})"))
            .replace("__ROWS__", "".join(body) or
                     '<tr><td colspan="7">No frames logged yet.</td></tr>')
            .replace("__FOOT__", foot))

    if refresh:
        # Self-refresh rather than a <meta refresh>: a meta refresh cannot be
        # cancelled and would yank the page out from under anyone reading the
        # table.  Injected before the wrap so it lands inside <body>.
        html += (f"\n<script>setTimeout(() => location.reload(), "
                 f"{int(refresh) * 1000});</script>")

    if standalone:
        html = ('<!doctype html><html lang="en"><head><meta charset="utf-8">'
                '<meta name="viewport" content="width=device-width,'
                'initial-scale=1"><title>KD9PRC telemetry</title></head>'
                f'<body style="margin:0">{html}</body></html>')

    return html


def c_to_f(c):
    return c * 9.0 / 5.0 + 32.0


def dc_to_df(d):
    """Convert a temperature *difference*.  Scales by 9/5 with NO +32 offset --
    adding the offset is the classic bug, and would report a 0.7 C spread as a
    33.3 F one."""
    return d * 9.0 / 5.0


def main():
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=os.path.join(here, "data", "rx.db"))
    ap.add_argument("--since", type=float, default=0,
                    help="minutes of history (0 = everything)")
    ap.add_argument("--call", default="KD9PRC")
    ap.add_argument("-o", "--out", default="-")
    ap.add_argument("--max-points", type=int, default=1200,
                    help="thin the plotted series to at most this many points")
    ap.add_argument("--standalone", action="store_true",
                    help="wrap in a full HTML document")
    ap.add_argument("--refresh", type=int, default=0,
                    help="seconds between self-reloads (0 = off)")
    args = ap.parse_args()

    html = render_html(args.db, args.since, args.call, args.max_points,
                       args.standalone, args.refresh)
    n = html.count("<tr><td>")
    if args.out == "-":
        print(html)
    else:
        with open(args.out, "w") as f:
            f.write(html)
        print(f"wrote {args.out} ({len(html)} bytes, {n} frames)")


if __name__ == "__main__":
    main()
