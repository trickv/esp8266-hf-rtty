#!/usr/bin/env python3
"""Pick I2S 1-bit DDS buffer sizes for the ESP8266 RTTY beacon.

The I2S peripheral shifts DMA words out at FBIT = 160 MHz / CLKM_DIV / BCK_DIV.
With CLKM_DIV=2, BCK_DIV=1 that is nominally 80 Mbit/s -- but use the *measured*
clock (--fbit), because the board's crystal is tens of ppm off and that swamps
everything else.  A buffer of W 32-bit words holds L = 32*W bits, so a pattern
with an integer number M of carrier cycles emits

    f = FBIT * M / L = (FBIT/32) * M / W

Integer M is what makes the buffer wrap phase-continuous.  A single buffer
length therefore only reaches frequencies on a (FBIT/32)/W grid, and no sane W
puts both RTTY rails on the same grid (170 Hz spacing would need W=14706 words
= 59 kB per rail).  So mark and space get *different* buffer lengths, each with
its own integer cycle count.  This searches for the cheapest such pair.

Hard limit: one SLC DMA descriptor carries at most 4095 bytes (datalen is a
12-bit field), so W <= 1023 words.  That is the binding constraint on the whole
design.
"""

import argparse
from fractions import Fraction

# One DMA descriptor caps datalen at 4095 B -> 1023 whole words.
DESC_MAX_WORDS = 1023


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--fbit", type=float, default=79998935.0,
                    help="measured I2S bit clock, Hz (default: calibrated)")
    ap.add_argument("--center", type=float, default=28_100_000.0)
    ap.add_argument("--shift", type=float, default=170.0)
    ap.add_argument("--max-words", type=int, default=DESC_MAX_WORDS)
    ap.add_argument("--center-tol", type=float, default=400.0)
    ap.add_argument("--shift-tol", type=float, default=0.2)
    ap.add_argument("--period-lo", type=float, default=150.0,
                    help="min descriptor period, us (caps EOF ISR rate)")
    ap.add_argument("--period-hi", type=float, default=410.0)
    args = ap.parse_args()

    if args.max_words > DESC_MAX_WORDS:
        raise SystemExit(f"--max-words above the {DESC_MAX_WORDS}-word "
                         f"descriptor limit")

    fbit = args.fbit
    fword = fbit / 32  # f = fword * M / W
    mark_t = args.center + args.shift / 2
    space_t = args.center - args.shift / 2

    def freq(m, w):
        return fword * m / w

    def candidates(target, tol):
        out = []
        for w in range(1, args.max_words + 1):
            m = round(target * w / fword)
            f = freq(m, w)
            if abs(f - target) <= tol:
                out.append((w, m, f))
        return out

    print(f"bit clock      {fbit:,.0f} Hz "
          f"({(fbit/80e6-1)*1e6:+.2f} ppm vs nominal 80 MHz)")
    print(f"freq grid      f = {fword:,.2f} Hz * M / W   (W <= {args.max_words})")
    print(f"target mark    {mark_t:.3f} Hz")
    print(f"target space   {space_t:.3f} Hz\n")

    # --- single exact carrier (milestone 1 style) ---------------------------
    best_c = None
    for w in range(1, args.max_words + 1):
        m = round(args.center * w / fword)
        f = freq(m, w)
        if best_c is None or abs(f - args.center) < abs(best_c[2] - args.center):
            best_c = (w, m, f)
    w, m, f = best_c
    print(f"best single carrier near {args.center/1e6:.6f} MHz:")
    print(f"   W={w} words ({w*4} B), M={m} cycles -> {f:.2f} Hz "
          f"({f-args.center:+.2f} Hz), period {w*32/fbit*1e6:.2f} us\n")

    # --- the mark/space pair ------------------------------------------------
    marks = candidates(mark_t, args.center_tol)
    spaces = candidates(space_t, args.center_tol)
    print(f"mark candidates  within +-{args.center_tol} Hz: {len(marks)}")
    print(f"space candidates within +-{args.center_tol} Hz: {len(spaces)}\n")

    lo_w = args.period_lo * fbit / 1e6 / 32
    hi_w = args.period_hi * fbit / 1e6 / 32

    best = []
    for wm, mm, fm in marks:
        if not (lo_w <= wm <= hi_w):
            continue
        for ws, ms, fs in spaces:
            if not (lo_w <= ws <= hi_w):
                continue
            sh = fm - fs
            if abs(sh - args.shift) > args.shift_tol:
                continue
            ctr = (fm + fs) / 2
            if abs(ctr - args.center) > args.center_tol:
                continue
            # rank by shift accuracy first, then centre accuracy, then RAM
            score = (abs(sh - args.shift), abs(ctr - args.center), wm + ws)
            best.append((score, wm, mm, fm, ws, ms, fs, sh, ctr))
    best.sort()

    print(f"{'Wmark':>6} {'Mmark':>7} {'f_mark(Hz)':>14} "
          f"{'Wspace':>7} {'Mspace':>7} {'f_space(Hz)':>14} "
          f"{'shift':>8} {'ctr err':>9} {'RAM':>6}")
    for score, wm, mm, fm, ws, ms, fs, sh, ctr in best[:12]:
        print(f"{wm:6d} {mm:7d} {fm:14.2f} "
              f"{ws:7d} {ms:7d} {fs:14.2f} {sh:8.3f} "
              f"{ctr-args.center:9.2f} {(wm+ws)*4:6d}")

    if not best:
        print("no pair found -- widen --center-tol / --shift-tol")
        return

    score, wm, mm, fm, ws, ms, fs, sh, ctr = best[0]
    print(f"\nCHOSEN FSK PAIR")
    print(f"  mark : W={wm} words ({wm*4} B), M={mm} cycles, f={fm:.2f} Hz, "
          f"period={wm*32/fbit*1e6:.2f} us")
    print(f"  space: W={ws} words ({ws*4} B), M={ms} cycles, f={fs:.2f} Hz, "
          f"period={ws*32/fbit*1e6:.2f} us")
    print(f"  shift = {sh:.4f} Hz (target {args.shift})")
    print(f"  center= {ctr:.2f} Hz ({ctr-args.center:+.2f} Hz)")
    print(f"  total buffer RAM = {(wm+ws)*4} B")
    print(f"  EOF ISR rate = {fbit/32/wm:.0f} Hz (mark) / "
          f"{fbit/32/ws:.0f} Hz (space)")
    print()
    for baud, name in ((45.45, "45.45"), (50.0, "50.00")):
        wpb = fbit / 32 / baud
        print(f"  {name} baud -> {wpb:.3f} words/bit "
              f"(int {round(wpb)}, err {(round(wpb)-wpb)/wpb*1e6:+.1f} ppm), "
              f"bit = {1e3/baud:.3f} ms")


if __name__ == "__main__":
    main()
