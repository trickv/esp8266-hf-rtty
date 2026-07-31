#!/usr/bin/env python3
"""Render publication-quality images of the beacon signal from an IQ capture.

numpy + PIL only (matplotlib is not installed on the Pi).  Everything is drawn
at 2x and downsampled, so lines and text stay crisp when embedded in a page.

Produces:
  spectrum.png   averaged spectrum over the transmission -- the two FSK rails
  waterfall.png  spectrogram -- the RTTY keying, visibly hopping between rails
  decode.png     the demodulated soft decision with sampling instants and the
                 characters that came out of them

  ./signal_images.py --file /tmp/blog.iq --out-dir data/blog
"""

import argparse
import os
import sys

import numpy as np
from PIL import Image, ImageDraw, ImageFont

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from rtty_decode import (LETTERS, FIGURES, FIGS, LTRS,  # noqa: E402
                         load_mix_decimate, demod, decode_stream, find_rails)

S = 2  # supersampling factor
INK = (16, 16, 15)
MUTED = (137, 135, 129)
GRID = (225, 224, 217)
BG = (252, 252, 251)
MARK = (42, 120, 214)
SPACE = (208, 59, 59)


def font(px):
    for p in ("/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
              "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"):
        if os.path.exists(p):
            return ImageFont.truetype(p, px)
    return ImageFont.load_default()


def finish(img, path, w):
    img = img.resize((w, int(img.height / S)), Image.LANCZOS)
    img.save(path)
    print(f"  {path}  {img.width}x{img.height}")


def spectrum_png(x, fs, rails, path, w=1400, h=560):
    """Averaged periodogram over the loudest half of the capture."""
    nfft = 4096
    hop = nfft // 2
    frames = [np.abs(np.fft.fft(x[i:i + nfft] * np.blackman(nfft))) ** 2
              for i in range(0, len(x) - nfft, hop)]
    frames = np.array(frames)
    # Average only frames that actually contain signal, so the rails are not
    # diluted by the ~60% of the capture that is silence between transmissions.
    power = frames.sum(axis=1)
    loud = frames[power >= np.percentile(power, 60)]
    spec = np.fft.fftshift(loud.mean(axis=0))
    freqs = np.fft.fftshift(np.fft.fftfreq(nfft, 1 / fs))
    db = 10 * np.log10(spec + 1e-30)

    sel = np.abs(freqs) <= 420
    f, d = freqs[sel], db[sel]
    noise = float(np.median(db[np.abs(freqs) > 900]))

    W, H = w * S, h * S
    L, R, T, B = 88 * S, 24 * S, 62 * S, 62 * S
    img = Image.new("RGB", (W, H), BG)
    dr = ImageDraw.Draw(img)
    fs_lab, fs_ann = font(15 * S), font(17 * S)

    y0, y1 = noise - 6, d.max() + 8
    X = lambda v: L + (v - f[0]) / (f[-1] - f[0]) * (W - L - R)
    Y = lambda v: T + (1 - (v - y0) / (y1 - y0)) * (H - T - B)

    for gv in range(int(y0 // 10 * 10), int(y1) + 10, 10):
        if not (y0 <= gv <= y1):
            continue
        dr.line([(L, Y(gv)), (W - R, Y(gv))], fill=GRID, width=S)
        dr.text((L - 10 * S, Y(gv) - 8 * S), f"{gv - noise:+.0f}",
                font=fs_lab, fill=MUTED, anchor="ra")
    dr.text((14 * S, 10 * S), "dB above noise floor", font=fs_lab,
            fill=MUTED)

    for hz in range(-400, 401, 100):
        dr.line([(X(hz), T), (X(hz), H - B)], fill=GRID, width=S)
        dr.text((X(hz), H - B + 8 * S), f"{hz:+d}", font=fs_lab, fill=MUTED,
                anchor="ma")
    dr.text(((L + W - R) / 2, H - B + 34 * S),
            "Hz from 28.100 MHz", font=fs_lab, fill=MUTED, anchor="ma")

    dr.line([tuple(p) for p in zip(X(f), Y(np.clip(d, y0, y1)))],
            fill=INK, width=2 * S)

    if rails:
        lo, hi = rails
        for fr, col, name in ((hi, MARK, "mark"), (lo, SPACE, "space")):
            dr.line([(X(fr), T), (X(fr), H - B)], fill=col, width=2 * S)
            dr.text((X(fr), T - 22 * S), name, font=fs_ann, fill=col,
                    anchor="ma")
        ym = T + 26 * S
        dr.line([(X(lo), ym), (X(hi), ym)], fill=INK, width=2 * S)
        dr.text(((X(lo) + X(hi)) / 2, ym - 24 * S), f"{hi - lo:.1f} Hz shift",
                font=fs_ann, fill=INK, anchor="ma")
    finish(img, path, w)
    return noise, float(d.max())


def waterfall_png(x, fs, path, secs=22, w=1000, h=780):
    nfft, hop = 2048, 192
    n = min(len(x), int(secs * fs))
    x = x[:n]
    rows = []
    win = np.blackman(nfft)
    for i in range(0, len(x) - nfft, hop):
        sp = np.fft.fftshift(np.abs(np.fft.fft(x[i:i + nfft] * win)))
        rows.append(sp)
    a = np.array(rows)
    freqs = np.fft.fftshift(np.fft.fftfreq(nfft, 1 / fs))
    sel = np.abs(freqs) <= 380
    a = 20 * np.log10(a[:, sel] + 1e-12)

    lo, hi = np.percentile(a, 82), np.percentile(a, 99.8)
    t = np.clip((a - lo) / max(hi - lo, 1e-9), 0, 1)
    # Dark-to-bright ramp: readable in print and doesn't imply a diverging scale.
    rgb = np.zeros(t.shape + (3,), np.uint8)
    t = t ** 1.35  # gamma: hold the noise down, let the rails bloom
    rgb[..., 0] = (10 + t * 244).astype(np.uint8)
    rgb[..., 1] = (12 + t * 208).astype(np.uint8)
    rgb[..., 2] = (38 + t * 150).astype(np.uint8)
    img = Image.fromarray(rgb).resize((w, h), Image.LANCZOS)

    dr = ImageDraw.Draw(img)
    f = font(13)
    fsel = freqs[sel]
    for hz in (-300, -150, 0, 150, 300):
        px = (hz - fsel[0]) / (fsel[-1] - fsel[0]) * w
        dr.line([(px, 0), (px, 8)], fill=(255, 255, 255), width=1)
        dr.text((px, 11), f"{hz:+d} Hz", font=f, fill=(255, 255, 255),
                anchor="ma")
    dur = len(rows) * hop / fs
    for frac in (0.25, 0.5, 0.75):
        dr.text((6, frac * h), f"{frac * dur:.0f}s", font=f,
                fill=(255, 255, 255), anchor="lm")
    img.save(path)
    print(f"  {path}  {img.width}x{img.height}")


def decode_png(x, fs, rails, baud, path, w=1400, h=430):
    lo, hi = rails if rails else (-85.0, 85.0)
    soft, nb = demod(x, fs, lo, hi, baud)
    chars, _, _ = decode_stream(soft, nb, 0.0,
                                0.25 * float(np.percentile(np.abs(soft), 90)))
    if not chars:
        print("  (no characters decoded; skipping decode.png)")
        return
    # Centre the window on a run of real characters rather than the preamble.
    mid = chars[len(chars) // 2][0]
    span = int(4.0 * nb * 7.5)
    a, b = max(0, mid - span // 3), min(len(soft), mid + 2 * span // 3)
    seg = soft[a:b]

    W, H = w * S, h * S
    L, R, T, B = 60 * S, 20 * S, 40 * S, 54 * S
    img = Image.new("RGB", (W, H), BG)
    dr = ImageDraw.Draw(img)
    f_lab, f_ch = font(15 * S), font(19 * S)
    amp = float(np.abs(seg).max()) or 1.0
    X = lambda i: L + i / max(len(seg) - 1, 1) * (W - L - R)
    Y = lambda v: T + (1 - (v / amp + 1) / 2) * (H - T - B)

    dr.line([(L, Y(0)), (W - R, Y(0))], fill=GRID, width=2 * S)
    dr.text((L - 10 * S, Y(amp) - 8 * S), "mark", font=f_lab, fill=MARK,
            anchor="ra")
    dr.text((L - 10 * S, Y(-amp) - 8 * S), "space", font=f_lab, fill=SPACE,
            anchor="ra")
    step = max(1, len(seg) // (W // S))
    dr.line([tuple(p) for p in zip(X(np.arange(0, len(seg), step)),
                                   Y(seg[::step]))], fill=INK, width=2 * S)

    for idx, ch, _ in chars:
        if not (a <= idx < b):
            continue
        for k in range(5):
            si = idx + int((1.5 + k) * nb) - a
            if 0 <= si < len(seg):
                v = seg[si]
                dr.ellipse([X(si) - 4 * S, Y(v) - 4 * S,
                            X(si) + 4 * S, Y(v) + 4 * S],
                           fill=MARK if v > 0 else SPACE)
        lab = {"\r": "CR", "\n": "LF", " ": "SP"}.get(ch, ch)
        dr.text((X(idx - a + 3.75 * nb), H - B + 10 * S), lab, font=f_ch,
                fill=INK, anchor="ma")
    dr.text((L, 8 * S),
            "soft decision (mark minus space), dots = the five data-bit "
            "sampling instants per character", font=f_lab, fill=MUTED)
    finish(img, path, w)


def main():
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    ap = argparse.ArgumentParser()
    ap.add_argument("--file", required=True)
    ap.add_argument("--out-dir", default=os.path.join(here, "data", "blog"))
    ap.add_argument("--rate", type=float, default=250000)
    ap.add_argument("--center", type=float, default=28100031.0)
    ap.add_argument("--tune-offset", type=float, default=60000)
    ap.add_argument("--decim", type=int, default=50)
    ap.add_argument("--shift", type=float, default=170.02)
    ap.add_argument("--baud", type=float, default=45.45)
    args = ap.parse_args()

    os.makedirs(args.out_dir, exist_ok=True)
    fs = args.rate / args.decim
    x = load_mix_decimate(args.file, args.rate, args.tune_offset, args.decim)
    print(f"{len(x)} samples at {fs:.0f} Hz ({len(x)/fs:.1f} s)")

    rails = find_rails(x, fs, args.shift, quiet=False)
    if rails:
        print(f"rails at {args.center + rails[0]:.1f} / "
              f"{args.center + rails[1]:.1f} Hz")

    noise, peak = spectrum_png(x, fs, rails,
                               os.path.join(args.out_dir, "spectrum.png"))
    print(f"peak {peak - noise:.1f} dB above noise floor (1.2 Hz bins)")
    waterfall_png(x, fs, os.path.join(args.out_dir, "waterfall.png"))
    decode_png(x, fs, rails, args.baud,
               os.path.join(args.out_dir, "decode.png"))


if __name__ == "__main__":
    main()
