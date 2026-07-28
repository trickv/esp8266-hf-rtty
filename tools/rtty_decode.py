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


def find_rails(x, fs, expect_shift, search=800.0):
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
    print(f"  strongest rail {strong:.1f} dB over noise, "
          f"partner at {'+' if up >= dn else '-'}{expect_shift:.1f} Hz "
          f"is {partner:.1f} dB")
    if strong < 8.0:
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


def decode_stream(soft, nb, fs, offset=0.0, squelch=0.0):
    """Asynchronous ITA2 framing.  Returns (text, (good, bad), eye).

    `offset` shifts every sampling instant by that fraction of a bit relative
    to the detected start edge.  `eye` is the mean |soft| at the data-bit
    sampling instants -- a timing-quality metric that does not depend on the
    decode being correct, so it can be maximised to find the right instant.
    """
    # soft index i is centred at time (i + nb/2)/fs; shift so that index maps
    # to the *start* of its window and sampling maths stays readable.
    half = nb // 2

    def at(sample):  # value of the soft decision at absolute sample position
        i = int(round(sample - half))
        if i < 0 or i >= len(soft):
            return None
        return soft[i]

    text = []
    figs = False
    pos = 0
    good = bad = 0
    eye_sum, eye_n = 0.0, 0
    limit = len(soft) + half

    while pos < limit - int(7.5 * nb):
        # hunt for a mark -> space transition = leading edge of a start bit
        edge = None
        p = int(max(pos, half + 1))
        while p < limit - int(7.5 * nb):
            a, b = at(p - 1), at(p)
            if a is not None and b is not None and a > 0 >= b:
                edge = p
                break
            p += 1
        if edge is None:
            break

        # start bit centre must still be space
        if (at(edge + (0.5 + offset) * nb) or 0) > 0:
            pos = edge + 1
            continue

        bits, mags = [], []
        for k in range(5):
            v = at(edge + (1.5 + k + offset) * nb)
            if v is None:
                bits = None
                break
            bits.append(1 if v > 0 else 0)
            mags.append(abs(v))
        if bits is None:
            break

        # Squelch: the telemetry beacon transmits for ~17 s every 3 minutes, so
        # most of a capture is silence.  Without this the framer happily finds
        # "characters" in noise -- they even pass the stop-bit check often
        # enough to look like a decode, which makes the clean-frame percentage
        # meaningless.  Only count frames whose tones actually stand up.
        conf = sum(mags) / len(mags)
        if conf < squelch:
            pos = edge + 1
            continue
        eye_sum += sum(mags)
        eye_n += len(mags)

        # stop element is 1.5 bits of mark; sample its middle
        stop = at(edge + (6.75 + offset) * nb)
        if stop is None or stop <= 0:
            bad += 1
            pos = edge + 1  # bad frame, resync from just after this edge
            continue
        good += 1

        code = sum(b << i for i, b in enumerate(bits))  # LSB sent first
        if code == FIGS:
            figs = True
        elif code == LTRS:
            figs = False
        else:
            ch = (FIGURES if figs else LETTERS)[code]
            # An undefined code means a corrupted character.  Show it rather
            # than dropping it: the beacon never sends one, and a single bit
            # error turns SPACE (00100) or E (00001) into code 0, which would
            # otherwise silently *shorten* the text -- "DE KD9PRC TEST" reads
            # as "DEKD9PRC TEST" and looks like a clean decode.
            text.append(ch if ch and ch != "\x00" else "_")

        pos = edge + int(7.0 * nb)  # just before the next start edge

    return "".join(text), (good, bad), eye_sum / max(1, eye_n)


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

    rails = find_rails(x, fs, args.shift)
    if rails:
        f_space, f_mark = rails
        print(f"rails found at {args.center+f_space:.2f} / "
              f"{args.center+f_mark:.2f} Hz  -> shift {f_mark-f_space:.2f} Hz")
    else:
        f_space, f_mark = -args.shift / 2, args.shift / 2
        print("rails not found in spectrum; assuming nominal placement")

    nb_f = fs / args.baud
    print(f"{nb_f:.2f} samples per bit at {args.baud} baud\n")

    # Scan the sampling instant as well as the polarity.  Picking the offset by
    # maximum eye opening is independent of whether the decode is right, so it
    # cannot talk itself into a wrong answer.
    offsets = np.arange(-0.30, 0.301, 0.02)
    best = None
    for name, (fs_, fm_) in (("normal", (f_space, f_mark)),
                             ("inverted", (f_mark, f_space))):
        soft, nb = demod(x, fs, fs_, fm_, args.baud)
        # Threshold from the loud end of the distribution, so it scales with
        # signal level instead of being an absolute number to tune.
        squelch = args.squelch * float(np.percentile(np.abs(soft), 90))
        rows = []
        for off in offsets:
            text, (good, bad), eye = decode_stream(soft, nb, fs, off, squelch)
            rows.append((eye, off, text, good, bad))
        eye, off, text, good, bad = max(rows, key=lambda r: r[0])
        print(f"  polarity {name:8s}: best eye {eye:.1f} at offset "
              f"{off:+.2f} bit -> {good:3d} good, {bad:3d} bad")
        if best is None or eye > best[0]:
            best = (eye, name, text, good, bad, off)

    _, name, text, good, bad, off = best
    print(f"\npolarity: {name}   sampling offset: {off:+.2f} bit   "
          f"frames: {good} good / {bad} bad "
          f"({100*good/max(1,good+bad):.1f}% clean)")
    print("\n--- decoded ---")
    print(text.replace("\r\n", "\n").replace("\r", "\n"))
    print("--- end ---")

    if tmp:
        os.unlink(tmp)


if __name__ == "__main__":
    main()
