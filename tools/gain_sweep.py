#!/usr/bin/env python3
"""Find the right RTL-SDR gain: sweep it, checking decode quality AND clipping.

Max gain is the obvious choice for a weak signal and the wrong one for a strong
signal -- an overloaded 8-bit front end produces intermodulation garbage, which
looks like a bad link rather than a bad setting.  So this reports both the
verified-frame count and the fraction of samples sitting on the ADC rails.
Pick the lowest gain that still decodes cleanly with no clipping.

Stop the logger first; it holds the dongle.

  sudo systemctl stop rx-logger
  ./gain_sweep.py --secs 35
  sudo systemctl start rx-logger
"""

import argparse
import os
import subprocess
import sys

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from rtty_decode import decode_capture, load_mix_decimate  # noqa: E402
from rx_logger import parse_frame  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--gains", nargs="+",
                    default=["49.6", "44.5", "40.2", "32.8", "25.4", "19.7"])
    ap.add_argument("--secs", type=float, default=35,
                    help="per gain; must span at least one transmission")
    ap.add_argument("--center", type=float, default=28100031.0)
    ap.add_argument("--shift", type=float, default=170.02)
    ap.add_argument("--baud", type=float, default=45.45)
    ap.add_argument("--rate", type=float, default=250000)
    ap.add_argument("--tune-offset", type=float, default=60000)
    ap.add_argument("--decim", type=int, default=50)
    ap.add_argument("--iq", default="/tmp/gain_sweep.iq")
    args = ap.parse_args()

    sdr_center = args.center - args.tune_offset
    fs = args.rate / args.decim

    # "frames" is the framer's stop-bit-valid count; "ck ok" is the number whose
    # checksum actually verifies.  Conflating the two overstates link quality --
    # most stop-bit-valid frames at low SNR are still corrupt.
    print(f"{'gain':>6} {'ADC rails':>10} {'range':>9} {'frames':>7} "
          f"{'ck ok':>6} {'S/N':>7}  best line")
    for g in args.gains:
        n = int(args.rate * args.secs)
        subprocess.run(["rtl_sdr", "-f", str(int(sdr_center)),
                        "-s", str(int(args.rate)), "-n", str(n),
                        "-g", g, args.iq],
                       stderr=subprocess.DEVNULL)
        if not os.path.exists(args.iq):
            print(f"{g:>6}  capture failed")
            continue

        raw = np.fromfile(args.iq, dtype=np.uint8)
        clip = ((raw <= 1) | (raw >= 254)).sum() / max(1, len(raw)) * 100
        # Report the actual excursion too.  A rail percentage on its own is easy
        # to misread: a capture that spans an idle gap looks clean, and a
        # detector bug looks like overload.  min/max settle it -- real clipping
        # pins them at 0 and 255.
        span = f"{raw.min()}-{raw.max()}"

        x = load_mix_decimate(args.iq, args.rate,
                              args.center - sdr_center, args.decim)
        r = decode_capture(x, fs, args.center, args.shift, args.baud,
                           quiet=True)
        verified = [t for t in r["lines"] if parse_frame(t[1])[2] is True]
        best = (max(verified, key=lambda t: t[2])[1] if verified
                else (max(r["lines"], key=lambda t: t[2])[1]
                      if r["lines"] else "-"))
        snr = f"{r['eye']/max(r['noise'],1e-12):.0f}" if r["rails_found"] else "-"
        flag = "  CLIPPING" if clip > 0.01 else ""
        print(f"{g:>6} {clip:9.3f}% {span:>9} {r['good']:7d} "
              f"{len(verified):6d} {snr:>7}  {best[:32]}{flag}")

    os.path.exists(args.iq) and os.unlink(args.iq)
    print("\nPick the LOWEST gain with 0% clipping that still decodes.")


if __name__ == "__main__":
    main()
