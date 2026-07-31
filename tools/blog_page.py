#!/usr/bin/env python3
"""Build a self-contained signal-diagnostics page for the blog write-up.

Images are inlined as data URIs so the page is one file that can be linked,
embedded or archived without a dependent asset directory.

  ./blog_page.py --img-dir data/blog -o data/blog/diagnostics.html --standalone
"""

import argparse
import base64
import os
import sqlite3
import time

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def datauri(path):
    with open(path, "rb") as f:
        return "data:image/png;base64," + base64.b64encode(f.read()).decode()


def fig(src, title, caption):
    return (f'<figure class="dx-fig"><img src="{src}" alt="{title}">'
            f'<figcaption><b>{title}</b> {caption}</figcaption></figure>')


CSS = """<style>
.dx {
  color-scheme: light;
  --surface:#fcfcfb; --plane:#f9f9f7; --ink:#0b0b0b; --ink-2:#52514e;
  --muted:#898781; --rule:rgba(11,11,11,0.10); --grid:#e1e0d9;
  --ok:#2a78d6; --bad:#d03b3b;
  --sans:system-ui,-apple-system,"Segoe UI",sans-serif;
  --mono:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;
  background:var(--plane); color:var(--ink); font-family:var(--sans);
  line-height:1.6; padding:32px 20px 56px;
}
@media (prefers-color-scheme: dark){
  :root:where(:not([data-theme="light"])) .dx{
    color-scheme:dark; --surface:#1a1a19; --plane:#0d0d0d; --ink:#fff;
    --ink-2:#c3c2b7; --muted:#898781; --rule:rgba(255,255,255,0.10);
    --grid:#2c2c2a; --ok:#3987e5; --bad:#d03b3b; }
}
:root[data-theme="dark"] .dx{
  color-scheme:dark; --surface:#1a1a19; --plane:#0d0d0d; --ink:#fff;
  --ink-2:#c3c2b7; --muted:#898781; --rule:rgba(255,255,255,0.10);
  --grid:#2c2c2a; --ok:#3987e5; --bad:#d03b3b; }

.dx-wrap{max-width:900px;margin:0 auto;display:flex;flex-direction:column;
  gap:26px}
.dx h1{margin:0;font-size:26px;letter-spacing:-0.01em;text-wrap:balance}
.dx .lede{margin:0;color:var(--ink-2);font-size:16px;max-width:62ch}
.dx h2{margin:14px 0 0;font-size:15px;letter-spacing:0.06em;
  text-transform:uppercase;color:var(--muted)}
.dx p{margin:0;max-width:68ch}
.dx-head{border-bottom:1px solid var(--rule);padding-bottom:18px;
  display:flex;flex-direction:column;gap:8px}
.dx-call{font-family:var(--mono);font-size:13px;color:var(--ink-2);
  letter-spacing:0.05em}

.dx-fig{margin:0;background:var(--surface);border:1px solid var(--rule);
  border-radius:8px;padding:14px;display:flex;flex-direction:column;gap:10px}
.dx-fig img{width:100%;height:auto;display:block;border-radius:4px}
.dx-fig figcaption{font-size:13.5px;color:var(--ink-2)}
.dx-fig b{color:var(--ink)}

.dx-scroll{overflow-x:auto}
table.dx-t{border-collapse:collapse;width:100%;font-size:13.5px}
table.dx-t th,table.dx-t td{text-align:left;padding:7px 14px 7px 0;
  border-bottom:1px solid var(--grid);white-space:nowrap}
table.dx-t th{font-size:11px;letter-spacing:0.07em;text-transform:uppercase;
  color:var(--muted);font-weight:600}
table.dx-t td.n{font-family:var(--mono);font-variant-numeric:tabular-nums}
.dx-flag{color:var(--bad);font-weight:600}
.dx-note{background:var(--surface);border:1px solid var(--rule);
  border-left:3px solid var(--bad);border-radius:6px;padding:12px 15px;
  font-size:13.5px;color:var(--ink-2)}
.dx-foot{font-size:12.5px;color:var(--muted);border-top:1px solid var(--rule);
  padding-top:16px}
</style>"""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--img-dir", default=os.path.join(HERE, "data", "blog"))
    ap.add_argument("--db", default=os.path.join(HERE, "data", "rx.db"))
    ap.add_argument("-o", "--out", default="-")
    ap.add_argument("--standalone", action="store_true")
    ap.add_argument("--distance", default="120 ft (37 m)")
    args = ap.parse_args()

    imgs = {n: datauri(os.path.join(args.img_dir, f"{n}.png"))
            for n in ("spectrum", "waterfall", "decode")}

    tot = ok = None
    if os.path.exists(args.db):
        db = sqlite3.connect(args.db)
        tot, ok = db.execute(
            "SELECT COUNT(*), SUM(checksum_ok=1) FROM frames").fetchone()

    body = f"""{CSS}
<div class="dx"><div class="dx-wrap">

<div class="dx-head">
  <div class="dx-call">KD9PRC &middot; 28.100 MHz &middot; 45.45 baud ITA2 RTTY
    &middot; 170 Hz shift</div>
  <h1>An ESP8266 transmitting RTTY with no radio chip</h1>
  <p class="lede">The I&sup2;S peripheral is clocked at 80&nbsp;Mbit/s and fed
    from a circular DMA ring, so GPIO3 becomes a 1-bit direct digital
    synthesiser: the bytes in the buffer <em>are</em> the RF waveform. No
    oscillator, no mixer, no PA &mdash; a $3 microcontroller and a wire.
    These are measurements of the resulting signal, received on an RTL-SDR
    {args.distance} away.</p>
</div>

<h2>What the signal looks like</h2>
{fig(imgs['spectrum'], 'Spectrum.',
     'The two FSK rails, 170.0 Hz apart, averaged over the transmission. '
     'Mark and space are separate DMA buffers of different lengths &mdash; '
     'that is the whole trick, because for one fixed buffer length the '
     'reachable frequencies sit on a coarse grid and putting both rails on it '
     '170 Hz apart would need about 59 kB per rail.')}

{fig(imgs['waterfall'], 'Waterfall.',
     'The same transmission in time. Each character is a start bit, five data '
     'bits and a 1.5-bit stop, keyed between the two rails at 45.45 baud. The '
     'signal stops around 13 s in; the rest is the gap before the next frame.')}

{fig(imgs['decode'], 'Demodulated soft decision.',
     'Mark-correlator minus space-correlator. Dots mark the five data-bit '
     'sampling instants per character, taken at fixed offsets from the '
     'detected start edge &mdash; framing per character is what makes the '
     '1.5-bit stop element a non-problem, since nothing has to divide evenly.')}

<h2>Link budget at {args.distance}</h2>
<div class="dx-scroll"><table class="dx-t">
  <tr><th>Measurement</th><th>Value</th><th>Meaning</th></tr>
  <tr><td>Peak above noise floor</td><td class="n">23 dB</td>
      <td>in 1.2 Hz FFT bins</td></tr>
  <tr><td>Noise bandwidth of one bit</td><td class="n">45 Hz</td>
      <td>45.45 baud</td></tr>
  <tr><td>Effective E<sub>b</sub>/N<sub>0</sub></td><td class="n">~9 dB</td>
      <td>23 &minus; 10&middot;log<sub>10</sub>(45)</td></tr>
  <tr><td>Non-coherent FSK needs</td><td class="n">~12 dB</td>
      <td>for a low error rate</td></tr>
  <tr><td>Observed</td><td class="n">100% frames</td>
      <td>recovered, with corrupted duplicates</td></tr>
</table></div>
<p>Right at the threshold, which is exactly what the behaviour shows: every
  transmission still yields one checksum-verified copy, but the other copies
  arrive with single-character errors. Moving to 200 ft &mdash; another 4.4 dB
  of path loss &mdash; lost it entirely.</p>

<h2>Spectral purity</h2>
<div class="dx-scroll"><table class="dx-t">
  <tr><th>Product</th><th>Frequency</th><th>Level</th><th>Lands in</th></tr>
  <tr><td>Fundamental</td><td class="n">28.100 MHz</td><td class="n">0 dB</td>
      <td>10 m amateur</td></tr>
  <tr><td>F<sub>bit</sub> &minus; f</td><td class="n">51.899 MHz</td>
      <td class="n">+0.8 dB</td><td>6 m amateur</td></tr>
  <tr><td>2nd harmonic</td><td class="n">56.200 MHz</td>
      <td class="n">absent</td><td>&mdash;</td></tr>
  <tr><td>3rd harmonic</td><td class="n">84.298 MHz</td>
      <td class="n">absent</td><td>&mdash;</td></tr>
  <tr><td>F<sub>bit</sub> + f</td><td class="n">108.099 MHz</td>
      <td class="n">&minus;1.1 dB</td>
      <td class="dx-flag">VOR / ILS localiser</td></tr>
  <tr><td>2&middot;F<sub>bit</sub> &minus; f</td><td class="n">131.898 MHz</td>
      <td class="n">&mdash;</td><td class="dx-flag">VHF airband</td></tr>
</table></div>
<p class="dx-note"><b>A 1-bit DDS has no reconstruction filter</b>, so the
  images at F<sub>bit</sub>&nbsp;&plusmn;&nbsp;f are not small &mdash; they are
  within about a dB of the wanted signal. The even harmonics are absent, as
  expected for a 50% duty square wave, so the harmonics are not the problem;
  the images are. One of them sits in the aeronautical navigation band, which
  makes a low-pass filter mandatory rather than optional before this meets a
  real antenna.</p>

<h2>How it is built</h2>
<div class="dx-scroll"><table class="dx-t">
  <tr><th>Parameter</th><th>Value</th><th>Note</th></tr>
  <tr><td>I&sup2;S bit clock</td><td class="n">80 Mbit/s</td>
      <td>160 MHz PLL / 2 / 1 &mdash; datasheet says the divisors are illegal</td></tr>
  <tr><td>Crystal calibration</td><td class="n">&minus;13.31 ppm</td>
      <td>measured; buffers solved against the real clock</td></tr>
  <tr><td>Mark buffer</td><td class="n">408 words, 4586 cycles</td>
      <td>28 100 116 Hz</td></tr>
  <tr><td>Space buffer</td><td class="n">937 words, 10532 cycles</td>
      <td>28 099 946 Hz</td></tr>
  <tr><td>Shift</td><td class="n">170.12 Hz</td><td>measured; standard is 170</td></tr>
  <tr><td>Baud</td><td class="n">45.45394</td>
      <td>0 ppm from the 22.000 ms standard bit</td></tr>
  <tr><td>DMA descriptor cap</td><td class="n">4095 bytes</td>
      <td>12-bit length field &mdash; the constraint that shaped every buffer</td></tr>
</table></div>

<p class="dx-foot">Frames logged: {tot or 0} ({ok or 0} checksum-verified).
  Receiver: RTL-SDR v5, own demodulator &mdash; non-coherent FSK, asynchronous
  ITA2 framing. Generated
  {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime())}.</p>

</div></div>"""

    if args.standalone:
        body = ('<!doctype html><html lang="en"><head><meta charset="utf-8">'
                '<meta name="viewport" content="width=device-width,'
                'initial-scale=1"><title>KD9PRC &mdash; 28 MHz RTTY from an '
                'ESP8266</title></head><body style="margin:0">'
                + body + "</body></html>")

    if args.out == "-":
        print(body)
    else:
        with open(args.out, "w") as f:
            f.write(body)
        print(f"wrote {args.out} ({len(body)} bytes)")


if __name__ == "__main__":
    main()
