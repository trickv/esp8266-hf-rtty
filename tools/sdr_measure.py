#!/usr/bin/env python3
"""Capture IQ with an RTL-SDR and measure carrier frequencies precisely.

Runs on the host the RTL-SDR is attached to (vs1.local).  rtl_power's 100 Hz
bins are far too coarse to see a 170 Hz RTTY shift or to pin down the ESP8266
crystal offset, so this takes a raw IQ capture and does its own FFT.

The SDR is deliberately tuned off-target (--offset) to keep the receiver's DC
spike and LO leakage away from the signal being measured.

Examples:
  # 8 s look at the three bring-up tones, 1 s FFT chunks
  ./sdr_measure.py --secs 30 --targets 28080000 28100000 28120000

  # tightest single-carrier measurement
  ./sdr_measure.py --secs 8 --targets 28100000 --chunk 4
"""

import argparse
import os
import subprocess
import sys
import tempfile

import numpy as np


def capture(path, center, rate, secs, gain, ppm):
    n = int(rate * secs)
    cmd = ["rtl_sdr", "-f", str(int(center)), "-s", str(int(rate)),
           "-n", str(n)]
    if gain is not None:
        cmd += ["-g", str(gain)]
    if ppm:
        cmd += ["-p", str(int(ppm))]
    cmd += [path]
    print("+ " + " ".join(cmd), file=sys.stderr)
    r = subprocess.run(cmd, stderr=subprocess.PIPE, text=True)
    # rtl_sdr exits non-zero on the "-n" sample limit in some builds; only
    # treat a missing/short file as a real failure.
    if not os.path.exists(path) or os.path.getsize(path) < 2 * n // 2:
        print(r.stderr, file=sys.stderr)
        raise SystemExit("rtl_sdr capture failed")
    for line in r.stderr.strip().splitlines():
        if "Exact sample rate" in line or "Tuned to" in line:
            print("  " + line.strip(), file=sys.stderr)


def iq_chunks(path, rate, chunk_secs, skip_secs):
    """Yield complex128 blocks of chunk_secs from an rtl_sdr uint8 IQ file."""
    n = int(rate * chunk_secs)
    with open(path, "rb") as f:
        f.seek(2 * int(rate * skip_secs))
        while True:
            raw = f.read(2 * n)
            if len(raw) < 2 * n:
                return
            b = np.frombuffer(raw, dtype=np.uint8).astype(np.float32)
            b -= 127.4
            yield b[0::2] + 1j * b[1::2]


def peak_near(spec_db, freqs, target, span):
    """Interpolated peak of spec_db within +-span Hz of target."""
    sel = np.abs(freqs - target) <= span
    if not sel.any():
        return None
    idx = np.flatnonzero(sel)
    k = idx[np.argmax(spec_db[idx])]
    if k == 0 or k == len(spec_db) - 1:
        return freqs[k], spec_db[k]
    # Quadratic interpolation on the log magnitude -> sub-bin resolution.
    a, b, c = spec_db[k - 1], spec_db[k], spec_db[k + 1]
    denom = a - 2 * b + c
    d = 0.0 if denom == 0 else 0.5 * (a - c) / denom
    df = freqs[1] - freqs[0]
    return freqs[k] + d * df, b - 0.25 * (a - c) * d


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--targets", type=float, nargs="+", required=True,
                    help="frequencies of interest, Hz")
    ap.add_argument("--rate", type=float, default=250000,
                    help="sample rate (250k covers +-125 kHz)")
    ap.add_argument("--offset", type=float, default=60000,
                    help="tune this far below the target span centre")
    ap.add_argument("--secs", type=float, default=10)
    ap.add_argument("--chunk", type=float, default=1.0,
                    help="FFT integration time, s (1 s -> 1 Hz bins)")
    ap.add_argument("--skip", type=float, default=0.3,
                    help="discard this much at the start (PLL settling)")
    ap.add_argument("--gain", default="40.2", help="tuner gain dB, or 'auto'")
    ap.add_argument("--ppm", type=int, default=0,
                    help="RTL-SDR crystal correction, ppm")
    ap.add_argument("--span", type=float, default=3000,
                    help="search window around each target, Hz")
    ap.add_argument("--file", help="analyse an existing IQ file, skip capture")
    ap.add_argument("--keep", help="write the IQ capture here and keep it")
    ap.add_argument("--top", type=int, default=0,
                    help="also list the N strongest lines in the averaged "
                         "spectrum (use this to see both FSK rails)")
    ap.add_argument("--top-span", type=float, default=1500,
                    help="window around the target centre for --top, Hz")
    ap.add_argument("--top-sep", type=float, default=8.0,
                    help="minimum separation between reported peaks, Hz")
    args = ap.parse_args()

    span_centre = (min(args.targets) + max(args.targets)) / 2
    center = span_centre - args.offset

    path = args.file or args.keep
    tmp = None
    if not args.file:
        if not path:
            tmp = tempfile.NamedTemporaryFile(suffix=".iq", delete=False)
            path = tmp.name
            tmp.close()
        gain = None if args.gain == "auto" else args.gain
        capture(path, center, args.rate, args.secs, gain, args.ppm)

    print(f"\ncentre {center/1e6:.6f} MHz  rate {args.rate/1e3:.1f} kS/s  "
          f"chunk {args.chunk}s -> {1/args.chunk:.2f} Hz bins")
    hdr = "  t(s) " + "".join(f"{t/1e6:>14.4f}MHz" for t in args.targets)
    print(hdr)
    print("       " + "".join(f"{'peak Hz':>9}{'dB':>8}" for _ in args.targets))

    best = {t: (-999, None) for t in args.targets}
    noise_ref = []
    psum = None      # incoherently averaged power spectrum, for --top
    freqs = None
    t = args.skip
    for block in iq_chunks(path, args.rate, args.chunk, args.skip):
        n = len(block)
        win = np.blackman(n)
        spec = np.fft.fftshift(np.fft.fft(block * win))
        power = np.abs(spec) ** 2
        mag = 10 * np.log10(power + 1e-24)
        freqs = center + np.fft.fftshift(np.fft.fftfreq(n, 1 / args.rate))

        if psum is None or psum.shape != power.shape:
            psum = power.copy()
        else:
            psum += power

        noise_ref.append(np.median(mag))
        row = f"{t:6.1f} "
        for tgt in args.targets:
            r = peak_near(mag, freqs, tgt, args.span)
            if r is None:
                row += f"{'-':>9}{'-':>8}"
                continue
            f_pk, db = r
            row += f"{f_pk - tgt:>+9.1f}{db:>8.1f}"
            if db > best[tgt][0]:
                best[tgt] = (db, f_pk)
        print(row)
        t += args.chunk

    nf = float(np.median(noise_ref)) if noise_ref else 0.0
    print(f"\nmedian noise floor {nf:.1f} dB (arbitrary reference)")
    print(f"{'target':>14} {'best peak':>14} {'error':>10} {'ppm':>8} {'SNR dB':>8}")
    for tgt in args.targets:
        db, f_pk = best[tgt]
        if f_pk is None:
            print(f"{tgt:>14.0f} {'not found':>14}")
            continue
        err = f_pk - tgt
        print(f"{tgt:>14.0f} {f_pk:>14.1f} {err:>+10.1f} "
              f"{err/tgt*1e6:>+8.2f} {db-nf:>8.1f}")

    # Averaged-spectrum peak list.  For FSK this is the direct read-out: the
    # two strongest lines are the rails and their spacing is the shift.
    if args.top and psum is not None:
        mag = 10 * np.log10(psum + 1e-24)
        nf = float(np.median(mag))
        sel = np.abs(freqs - span_centre) <= args.top_span
        idx = np.flatnonzero(sel)
        # local maxima only, then greedily take the strongest with separation
        peaks = [i for i in idx
                 if 0 < i < len(mag) - 1 and mag[i] >= mag[i - 1]
                 and mag[i] >= mag[i + 1]]
        peaks.sort(key=lambda i: -mag[i])
        df = freqs[1] - freqs[0]
        chosen = []
        for i in peaks:
            f_pk, db = peak_near(mag, freqs, freqs[i], df * 1.5)
            if all(abs(f_pk - c[0]) >= args.top_sep for c in chosen):
                chosen.append((f_pk, db))
            if len(chosen) >= args.top:
                break
        print(f"\ntop {len(chosen)} lines within +-{args.top_span:.0f} Hz of "
              f"{span_centre:.0f} Hz (averaged over {len(noise_ref)} chunks):")
        print(f"{'freq (Hz)':>16} {'SNR dB':>8}   offset from strongest")
        ref = chosen[0][0] if chosen else 0
        for f_pk, db in chosen:
            print(f"{f_pk:>16.2f} {db-nf:>8.1f}   {f_pk-ref:>+10.2f}")
        if len(chosen) >= 2:
            sep = abs(chosen[0][0] - chosen[1][0])
            print(f"\nseparation of two strongest lines: {sep:.3f} Hz")

    if tmp:
        os.unlink(path)


if __name__ == "__main__":
    main()
