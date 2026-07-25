#!/usr/bin/env python3
"""Pick I2S 1-bit DDS buffer sizes for the ESP8266 RTTY beacon.

The I2S peripheral shifts DMA words out at FBIT = 160 MHz / CLKM_DIV / BCK_DIV.
With CLKM_DIV=2, BCK_DIV=1 that is 80 Mbit/s.  A buffer of W 32-bit words holds
L = 32*W bits, so a pattern with an integer number M of carrier cycles emits

    f = FBIT * M / L = (FBIT/32) * M / W = 2.5e6 * M / W

Integer M is what makes the buffer wrap phase-continuous.  A single buffer
length therefore only reaches frequencies on a 2.5e6/W grid, and no sane W puts
both RTTY rails on the same grid (170 Hz spacing would need W=14706 words =
59 kB per rail).  So mark and space get *different* buffer lengths, each with
its own integer cycle count.  This searches for the cheapest such pair.
"""

from fractions import Fraction

FBIT = 80_000_000          # I2S bit clock, Hz
FWORD = FBIT / 32          # frequency grid unit numerator: f = FWORD * M / W

CENTER = 28_100_000.0      # target center frequency, Hz
SHIFT = 170.0              # RTTY shift, Hz (mark is the higher tone)

MARK_T = CENTER + SHIFT / 2
SPACE_T = CENTER - SHIFT / 2

MAX_WORDS = 4000           # 16 kB per buffer ceiling
CENTER_TOL = 400.0         # how far the pair's center may drift from CENTER
SHIFT_TOL = 0.2            # how far the realised shift may drift from SHIFT

# A base solution (W, M) scaled by an integer k gives (kW, kM) at exactly the
# same frequency.  Scaling up lengthens the DMA descriptor, which lowers the
# EOF interrupt rate -- the ISR is what re-points descriptors for FSK, so a
# few kHz is the most we want.
PERIOD_LO_US = 250.0       # acceptable descriptor period window
PERIOD_HI_US = 800.0


def freq(m, w):
    return FWORD * m / w


def candidates(target, tol):
    """All (w, m) whose frequency lands within tol Hz of target."""
    out = []
    for w in range(1, MAX_WORDS + 1):
        m = round(target * w / FWORD)
        f = freq(m, w)
        if abs(f - target) <= tol:
            out.append((w, m, f))
    return out


def main():
    print(f"bit clock      {FBIT/1e6:.3f} Mbit/s")
    print(f"freq grid      f = {FWORD/1e6:.3f} MHz * M / W")
    print(f"target mark    {MARK_T:.3f} Hz")
    print(f"target space   {SPACE_T:.3f} Hz\n")

    # --- Milestone 1: the cheapest exact single carrier near 28.1 MHz --------
    # 28.1 MHz / 2.5 MHz = 11.24 = 281/25 exactly, so 25 words is exact.
    r = Fraction(int(CENTER), int(FWORD))
    print(f"M1 exact carrier: {CENTER/1e6:.6f} MHz = {FWORD/1e6} MHz * "
          f"{r.numerator}/{r.denominator}")
    print(f"   -> W = {r.denominator} words ({r.denominator*4} B, "
          f"{r.denominator*32} bits), M = {r.numerator} cycles, "
          f"period {r.denominator*32/FBIT*1e6:.3f} us")
    # Repeat it up so the DMA descriptor is a sane size.
    for rep in (40, 80, 160):
        w = r.denominator * rep
        print(f"   x{rep:<4d} W = {w:5d} words ({w*4:6d} B) "
              f"period {w*32/FBIT*1e6:8.2f} us  M = {r.numerator*rep}")
    print()

    # --- Milestone 2: a mark/space pair -------------------------------------
    marks = candidates(MARK_T, CENTER_TOL)
    spaces = candidates(SPACE_T, CENTER_TOL)
    print(f"mark candidates  within +-{CENTER_TOL} Hz: {len(marks)}")
    print(f"space candidates within +-{CENTER_TOL} Hz: {len(spaces)}\n")

    best = []
    for wm, mm, fm in marks:
        for ws, ms, fs in spaces:
            sh = fm - fs
            if abs(sh - SHIFT) > SHIFT_TOL:
                continue
            ctr = (fm + fs) / 2
            if abs(ctr - CENTER) > CENTER_TOL:
                continue
            best.append((wm + ws, wm, mm, fm, ws, ms, fs, sh, ctr))
    best.sort()

    print(f"{'RAM(B)':>7} {'Wmark':>6} {'Mmark':>7} {'f_mark(Hz)':>13} "
          f"{'Wspace':>7} {'Mspace':>7} {'f_space(Hz)':>13} "
          f"{'shift':>7} {'ctr err':>8}")
    for tot, wm, mm, fm, ws, ms, fs, sh, ctr in best[:15]:
        print(f"{tot*4:7d} {wm:6d} {mm:7d} {fm:13.2f} "
              f"{ws:7d} {ms:7d} {fs:13.2f} {sh:7.2f} {ctr-CENTER:8.2f}")

    # Scale each rail up into the descriptor-period window and score the
    # result by total RAM.  Frequencies are unchanged by scaling.
    def scale(w):
        """Integer k putting w*32/FBIT into the period window, or None."""
        lo = PERIOD_LO_US * FBIT / 1e6 / 32 / w
        hi = PERIOD_HI_US * FBIT / 1e6 / 32 / w
        k = max(1, int(lo) + (1 if int(lo) != lo else 0))
        return k if k <= hi else None

    scaled = []
    for _, wm, mm, fm, ws, ms, fs, sh, ctr in best:
        km, ks = scale(wm), scale(ws)
        if km is None or ks is None:
            continue
        scaled.append((km * wm + ks * ws, km, wm, mm, fm, ks, ws, ms, fs,
                       sh, ctr))
    scaled.sort()

    print(f"\n--- after scaling into a {PERIOD_LO_US:.0f}-{PERIOD_HI_US:.0f} us "
          f"descriptor window ---")
    print(f"{'RAM(B)':>7} {'k*Wmark':>12} {'per(us)':>8} {'f_mark':>12} "
          f"{'k*Wspace':>12} {'per(us)':>8} {'f_space':>12} {'shift':>7}")
    for tot, km, wm, mm, fm, ks, ws, ms, fs, sh, ctr in scaled[:10]:
        print(f"{tot*4:7d} {f'{km}x{wm}={km*wm}':>12} "
              f"{km*wm*32/FBIT*1e6:8.1f} {fm:12.2f} "
              f"{f'{ks}x{ws}={ks*ws}':>12} {ks*ws*32/FBIT*1e6:8.1f} "
              f"{fs:12.2f} {sh:7.3f}")

    if scaled:
        tot, km, wm, mm, fm, ks, ws, ms, fs, sh, ctr = scaled[0]
        print(f"\nCHOSEN FSK PAIR")
        print(f"  mark : W={km*wm} words ({km*wm*4} B), M={km*mm} cycles, "
              f"f={fm:.2f} Hz, period={km*wm*32/FBIT*1e6:.2f} us "
              f"(base {wm}/{mm} x{km})")
        print(f"  space: W={ks*ws} words ({ks*ws*4} B), M={ks*ms} cycles, "
              f"f={fs:.2f} Hz, period={ks*ws*32/FBIT*1e6:.2f} us "
              f"(base {ws}/{ms} x{ks})")
        print(f"  shift = {sh:.3f} Hz (target {SHIFT})")
        print(f"  center= {ctr:.2f} Hz ({ctr-CENTER:+.2f} Hz vs target; "
              f"crystal ppm will dominate this)")
        print(f"  total buffer RAM = {tot*4} B")
        print(f"  EOF ISR rate = {FBIT/32/(km*wm):.0f} Hz (mark) / "
              f"{FBIT/32/(ks*ws):.0f} Hz (space)")
        for baud, name in ((45.45, "45.45"), (50.0, "50")):
            wpb = FBIT / baud / 32
            print(f"  words per bit @ {name} baud = {wpb:.3f}")


if __name__ == "__main__":
    main()
