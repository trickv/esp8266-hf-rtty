#!/usr/bin/env python3
"""Capture the beacon with an RTL-SDR and demodulate the RTTY ourselves.

Non-coherent 2-FSK: mix the two rails to DC separately, integrate each over one
bit period, and take the difference of magnitudes as the soft decision.  Then
decode asynchronously the way a teleprinter does -- hunt for a mark->space
falling edge (the start bit), sample the five data bits at fixed offsets from
that edge, check the stop bit, and resync on the next edge.  Framing per
character is what makes the 1.5-bit stop element a non-problem: nothing has to
divide evenly, because every character re-establishes its own timing.

  ./rtty_decode.py --secs 20
  ./rtty_decode.py --file cap.iq --rate 250000 --sdr-center 28040031
"""

import argparse
import math
import os
import subprocess
import sys
import tempfile

import numpy as np

# ITA2/Baudot indexed by the 5-bit code with the FIRST-TRANSMITTED bit as the
# LSB -- identical convention to the firmware, so the two cannot disagree about
# bit order.  Written out one entry per slot rather than as a packed string:
# miscounting an escape sequence in a 32-char literal is silent and would show
# up as plausible-looking garbage rather than an error.
LETTERS = [
    "",   "E", "\n", "A", " ", "S", "I", "U",
    "\r", "D", "R",  "J", "N", "F", "C", "K",
    "T",  "Z", "L",  "W", "H", "Y", "P", "Q",
    "O",  "B", "G",  "",  "M", "X", "V", "",
]
# US TTY layout, matching fldigi. Code 9 is a non-printing WRU control,
# 17 is '+' and 20 is '$' -- see the note on kFigures in src/main.cpp.
FIGURES = [
    "",   "3", "\n", "-",  " ", "'", "8", "7",
    "\r", "",  "4",  "\a", ",", "!", ":", "(",
    "5",  "+", ")",  "2",  "$", "6", "0", "1",
    "9",  "?", "&",  "",   ".", "/", ";", "",
]
FIGS, LTRS = 27, 31
assert len(LETTERS) == 32 and len(FIGURES) == 32


def capture(path, center, rate, secs, gain):
    n = int(rate * secs)
    cmd = ["rtl_sdr", "-f", str(int(center)), "-s", str(int(rate)), "-n",
           str(n)]
    if gain is not None:
        cmd += ["-g", str(gain)]
    cmd += [path]
    print("+ " + " ".join(cmd), file=sys.stderr)
    subprocess.run(cmd, stderr=subprocess.DEVNULL)
    if not os.path.exists(path) or os.path.getsize(path) < n:
        raise SystemExit("rtl_sdr capture failed")


def load_mix_decimate(path, rate, shift_hz, decim, skip_secs=0.3):
    """Stream an rtl_sdr uint8 IQ file: mix down by shift_hz and boxcar
    decimate by decim.  Done in blocks so a 20 s capture doesn't need a
    several-hundred-MB complex128 intermediate on the Pi.

    The mixer phase is reduced mod 1 *before* the exponential.  Naively doing
    exp(-2j*pi*f*t) in float32 would be useless here -- 60 kHz over 20 s is
    7.5e6 radians of accumulated phase, and float32 has about seven digits, so
    the error would be on the order of a radian.

    Boxcar decimation is a crude anti-alias filter, but its nulls land on
    multiples of the output rate and the wanted signal is only ~200 Hz wide.
    """
    block = (1 << 19) // decim * decim  # exact multiple: no sample slip
    skip = 2 * int(rate * skip_secs)
    skip -= skip % 2
    inc = shift_hz / rate  # cycles per input sample
    out, n0 = [], 0
    with open(path, "rb") as f:
        f.seek(skip)
        while True:
            raw = f.read(2 * block)
            nsamp = len(raw) // 2
            if nsamp < decim:
                break
            b = np.frombuffer(raw[: 2 * nsamp], dtype=np.uint8)
            b = b.astype(np.float32) - 127.4
            x = (b[0::2] + 1j * b[1::2]).astype(np.complex64)
            n = np.arange(n0, n0 + len(x), dtype=np.float64)
            x *= np.exp(-2j * np.pi * np.mod(inc * n, 1.0)).astype(np.complex64)
            n0 += len(x)
            m = (len(x) // decim) * decim
            if m:
                out.append(x[:m].reshape(-1, decim).mean(axis=1))
            if nsamp < block:
                break
    if not out:
        raise SystemExit("no samples read")
    return np.concatenate(out)


def movavg(x, n):
    """Moving average; output i covers input window [i, i+n)."""
    c = np.concatenate(([0], np.cumsum(x)))
    return (c[n:] - c[:-n]) / n


def find_rails(x, fs, expect_shift, search=800.0, quiet=False):
    """Locate the two rails; return (lower_hz, upper_hz) baseband offsets.

    Averages short periodograms rather than taking one long FFT.  A 20 s
    transform gives 0.05 Hz bins, but the rails are keyed at 45 baud and so are
    smeared across ~90 Hz -- no single fine bin stands above the noise and the
    "two strongest bins" are then just noise peaks.  Averaging ~0.2 s frames
    (~5 Hz bins) integrates each rail into an obvious hump instead.
    """
    nfft = 1 << int(np.floor(np.log2(max(256, fs * 0.2))))
    nfft = min(nfft, len(x))
    w = np.blackman(nfft)
    acc = np.zeros(nfft)
    for i in range(0, len(x) - nfft + 1, nfft // 2):
        acc += np.abs(np.fft.fft(x[i:i + nfft] * w)) ** 2
    spec = np.fft.fftshift(acc)
    freqs = np.fft.fftshift(np.fft.fftfreq(nfft, 1 / fs))

    sel = np.abs(freqs) <= search
    idx = np.flatnonzero(sel)
    nf = np.median(spec[idx])

    # Take the strongest line as one rail, then let the *known* shift place the
    # other -- only its side is in question.  Hunting for two independent peaks
    # fails on real traffic: the message is mark-heavy (an all-mark LTRS
    # preamble plus seconds of idle mark), so the space rail can sit well below
    # noise humps and the second-strongest peak is not it.
    k = idx[np.argmax(spec[idx])]
    f0 = freqs[k]

    def band_power(fc, bw=30.0):
        m = np.abs(freqs - fc) <= bw / 2
        return spec[m].sum() / max(1, m.sum()) if m.any() else 0.0

    up, dn = band_power(f0 + expect_shift), band_power(f0 - expect_shift)
    lo, hi = (f0, f0 + expect_shift) if up >= dn else (f0 - expect_shift, f0)

    strong = 10 * np.log10(spec[k] / nf)
    partner = 10 * np.log10(max(up, dn) / nf)
    if not quiet:
        print(f"  strongest rail {strong:.1f} dB over noise, "
              f"partner at {'+' if up >= dn else '-'}{expect_shift:.1f} Hz "
              f"is {partner:.1f} dB")
    if strong < 8.0:
        if not quiet:
            print("  (rejected auto-detect: no rail clearly above noise)")
        return None
    return lo, hi


def demod(x, fs, f_space, f_mark, baud):
    """Non-coherent FSK -> soft decision, positive = mark."""
    t = np.arange(len(x)) / fs
    nb = int(round(fs / baud))  # samples per bit
    m = np.abs(movavg(x * np.exp(-2j * np.pi * f_mark * t), nb))
    s = np.abs(movavg(x * np.exp(-2j * np.pi * f_space * t), nb))
    # soft[i] covers the window starting at sample i, i.e. centred at i+nb/2
    return m - s, nb


def decode_stream(soft, nb, offset=0.0, squelch=0.0):
    """Asynchronous ITA2 framing.

    Returns (chars, (good, bad), eye) where chars is a list of
    (soft_index, char, confidence).  Keeping the index lets callers turn
    characters back into *timestamped* lines, which is what the continuous
    logger needs.

    `offset` shifts every sampling instant by that fraction of a bit relative
    to the detected start edge.  `eye` is the mean |soft| at the data-bit
    instants -- a timing metric that does not depend on the decode being
    correct, so maximising it is not circular.

    Coordinates are soft-array indices throughout.  soft[i] is the matched
    filter centred at (i + nb/2)/fs, but every sampling instant here is
    measured *relative to a detected edge*, so the nb/2 cancels and
    (1.5 + k) bits past the edge index is exactly bit k's centre.
    """
    n = len(soft)
    if n < 8 * nb:
        return [], (0, 0), 0.0

    # Vectorised edge detection: every mark->space crossing at once.
    edges = np.flatnonzero((soft[:-1] > 0) & (soft[1:] <= 0)) + 1
    if edges.size == 0:
        return [], (0, 0), 0.0

    # Evaluate every candidate frame at once too.  Hunting edges and sampling
    # bits one at a time in Python ran slower than real time on the Pi, which
    # makes continuous logging impossible; the offset x polarity search calls
    # this dozens of times per window.  Only "skip past the character we just
    # accepted" is inherently sequential, and that loop then touches nothing
    # but precomputed arrays.
    i_start = np.rint(edges + (0.5 + offset) * nb).astype(np.int64)
    i_data = np.rint(edges[:, None] +
                     (1.5 + np.arange(5) + offset) * nb).astype(np.int64)
    i_stop = np.rint(edges + (6.75 + offset) * nb).astype(np.int64)

    fits = (i_start >= 0) & (i_stop < n)
    if not fits.any():
        return [], (0, 0), 0.0
    # Clip so the gathers are in range; `fits` masks the results afterwards.
    i_start = np.clip(i_start, 0, n - 1)
    i_stop = np.clip(i_stop, 0, n - 1)
    i_data = np.clip(i_data, 0, n - 1)

    v_data = soft[i_data]
    mags = np.abs(v_data)
    conf = mags.mean(axis=1)
    codes = ((v_data > 0) * (1 << np.arange(5))).sum(axis=1)  # LSB sent first

    # Squelch: the beacon sends for ~17 s in every 180, so most of a capture is
    # silence -- and a framing decoder run over noise does not produce silence,
    # it produces confident nonsense that passes the stop-bit check often
    # enough to look like a decode.
    candidate = fits & (soft[i_start] <= 0) & (conf >= squelch)
    stop_ok = soft[i_stop] > 0

    chars = []
    figs = False
    good = bad = 0
    eye_sum, eye_n = 0.0, 0
    next_ok = -1.0

    for a in np.flatnonzero(candidate):
        e = edges[a]
        if e < next_ok:
            continue
        if not stop_ok[a]:
            bad += 1
            continue
        good += 1
        eye_sum += float(mags[a].sum())
        eye_n += 5

        code = int(codes[a])
        if code == FIGS:
            figs = True
        elif code == LTRS:
            figs = False
        else:
            ch = (FIGURES if figs else LETTERS)[code]
            # An undefined code means a corrupted character.  Show it rather
            # than dropping it: a single bit error turns SPACE (00100) or
            # E (00001) into code 0, which would silently shorten the text.
            chars.append((int(e), ch if ch and ch != "\x00" else "_",
                          float(conf[a])))
        next_ok = e + 7.0 * nb  # just before the next start edge

    return chars, (good, bad), eye_sum / max(1, eye_n)


def group_lines(chars, nb, fs, t0=0.0):
    """Turn character records into (time_s, text, mean_confidence) lines."""
    out = []
    cur, confs, start = [], [], None
    for idx, ch, conf in chars:
        if ch in ("\r", "\n"):
            if cur:
                out.append((start, "".join(cur).strip(),
                            sum(confs) / len(confs)))
            cur, confs, start = [], [], None
            continue
        if start is None:
            start = t0 + (idx + nb / 2) / fs
        cur.append(ch)
        confs.append(conf)
    if cur:
        out.append((start, "".join(cur).strip(), sum(confs) / len(confs)))
    return out


def decode_capture(x, fs, center, shift, baud, squelch_frac=0.25, t0=0.0,
                   offsets=None, quiet=True):
    """Full decode of one block.  Returns a dict the logger can log directly."""
    rails = find_rails(x, fs, shift, quiet=quiet)
    if rails is None:
        f_lo, f_hi = -shift / 2.0, shift / 2.0
        rails_found = False
    else:
        f_lo, f_hi = rails
        rails_found = True

    best = None
    for name, (fsp, fmk) in (("normal", (f_lo, f_hi)),
                             ("inverted", (f_hi, f_lo))):
        soft, nb = demod(x, fs, fsp, fmk, baud)
        mag = np.abs(soft)
        # Noise reference: the median of |soft| over the window.  The 10th
        # percentile flattered everything -- |soft| in noise has a long tail, so
        # even noise-only frames scored ~17 dB against it, which made the number
        # useless for comparing antennas.  The median is a stable floor.
        noise = float(np.median(mag)) or 1e-12
        squelch = squelch_frac * float(np.percentile(mag, 90))
        # Coarse then fine, rather than one dense sweep: the eye-opening curve
        # has a single broad maximum, so 7+7 passes find the same instant as 31
        # and leave the continuous logger enough headroom to keep up.
        if offsets is None:
            coarse = np.arange(-0.30, 0.301, 0.10)
            b_off, b_eye = 0.0, -1.0
            for off in coarse:
                _, _, eye = decode_stream(soft, nb, off, squelch)
                if eye > b_eye:
                    b_eye, b_off = eye, off
            scan = np.arange(b_off - 0.06, b_off + 0.061, 0.02)
        else:
            scan = offsets

        for off in scan:
            chars, (good, bad), eye = decode_stream(soft, nb, off, squelch)
            if best is None or eye > best["eye"]:
                best = {"eye": eye, "polarity": name, "offset": float(off),
                        "chars": chars, "good": good, "bad": bad, "nb": nb,
                        "noise": noise}
    best["lines"] = group_lines(best["chars"], best["nb"], fs, t0)
    best["rails_found"] = rails_found
    best["f_mark"] = center + (f_hi if best["polarity"] == "normal" else f_lo)
    best["f_space"] = center + (f_lo if best["polarity"] == "normal" else f_hi)
    best["shift_hz"] = abs(f_hi - f_lo)
    return best


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--center", type=float, default=28100031.0,
                    help="expected centre of the FSK pair, Hz")
    ap.add_argument("--shift", type=float, default=170.0)
    ap.add_argument("--baud", type=float, default=45.45)
    ap.add_argument("--rate", type=float, default=250000)
    ap.add_argument("--offset", type=float, default=60000,
                    help="tune the SDR this far below the pair centre")
    ap.add_argument("--secs", type=float, default=20)
    ap.add_argument("--gain", default="40.2")
    ap.add_argument("--decim", type=int, default=50)
    ap.add_argument("--file", help="analyse an existing IQ file")
    ap.add_argument("--sdr-center", type=float,
                    help="tuned centre of --file (defaults to the computed one)")
    ap.add_argument("--keep", help="keep the capture here")
    ap.add_argument("--squelch", type=float, default=0.25,
                    help="reject frames whose tones are below this fraction of "
                         "the 90th-percentile signal level (0 disables)")
    args = ap.parse_args()

    sdr_center = args.center - args.offset
    path, tmp = args.file, None
    if not path:
        path = args.keep
        if not path:
            t = tempfile.NamedTemporaryFile(suffix=".iq", delete=False)
            path, tmp = t.name, t.name
            t.close()
        capture(path, sdr_center, args.rate,
                args.secs, None if args.gain == "auto" else args.gain)
    elif args.sdr_center is not None:
        sdr_center = args.sdr_center

    # Drop the first 0.3 s (PLL settling) and mix the pair centre to DC.
    fs = args.rate / args.decim
    x = load_mix_decimate(path, args.rate, args.center - sdr_center,
                          args.decim)
    print(f"{len(x)} samples at {fs:.1f} Hz "
          f"({len(x)/fs:.1f} s), centred on {args.center:.0f} Hz")

    nb_f = fs / args.baud
    print(f"{nb_f:.2f} samples per bit at {args.baud} baud")

    r = decode_capture(x, fs, args.center, args.shift, args.baud,
                       squelch_frac=args.squelch, quiet=False)
    if r["rails_found"]:
        print(f"rails at {min(r['f_mark'], r['f_space']):.2f} / "
              f"{max(r['f_mark'], r['f_space']):.2f} Hz "
              f"-> shift {r['shift_hz']:.2f} Hz")
    else:
        print("rails not found in spectrum; assuming nominal placement")

    tot = r["good"] + r["bad"]
    print(f"\npolarity: {r['polarity']}   sampling offset: {r['offset']:+.2f} "
          f"bit   frames: {r['good']} good / {r['bad']} bad "
          f"({100*r['good']/max(1,tot):.1f}% clean)")

    print("\n--- decoded ---")
    for t, text, conf in r["lines"]:
        snr = 20 * math.log10(max(conf, 1e-12) / r["noise"])
        print(f"[{t:7.2f}s {snr:5.1f} dB] {text}")
    print("--- end ---")

    if tmp:
        os.unlink(tmp)


if __name__ == "__main__":
    main()
