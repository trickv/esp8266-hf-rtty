#!/usr/bin/env python3
"""Summarise the receive log -- for comparing antennas and distances.

The number that matters is not "frames heard" but "frames heard *intact*":
at range those diverge, and a frame with a failed checksum is a frame you
cannot trust the temperature in.

  ./rx_stats.py                  # last hour, 5-minute buckets
  ./rx_stats.py --since 20 --bucket 1
  ./rx_stats.py --tail 20
"""

import argparse
import os
import sqlite3
import time
from datetime import datetime


def main():
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=os.path.join(here, "data", "rx.db"))
    ap.add_argument("--since", type=float, default=60,
                    help="minutes of history to consider")
    ap.add_argument("--bucket", type=float, default=5, help="bucket minutes")
    ap.add_argument("--tail", type=int, default=10,
                    help="show this many most recent frames")
    args = ap.parse_args()

    if not os.path.exists(args.db):
        raise SystemExit(f"no database at {args.db} -- is the logger running?")
    db = sqlite3.connect(args.db)
    t_from = time.time() - args.since * 60

    tot, ok, bad, unk = db.execute(
        "SELECT COUNT(*), "
        "  SUM(checksum_ok = 1), SUM(checksum_ok = 0), "
        "  SUM(checksum_ok IS NULL) "
        "FROM frames WHERE ts_unix >= ?", (t_from,)).fetchone()
    print(f"database {args.db}")
    print(f"last {args.since:.0f} min: {tot or 0} frames "
          f"({ok or 0} checksum ok, {bad or 0} bad, {unk or 0} unparsed)")

    row = db.execute(
        "SELECT MIN(snr_db), AVG(snr_db), MAX(snr_db) "
        "FROM frames WHERE ts_unix >= ?", (t_from,)).fetchone()
    if row and row[0] is not None:
        print(f"SNR: min {row[0]:.1f}  mean {row[1]:.1f}  max {row[2]:.1f} dB")

    row = db.execute(
        "SELECT COUNT(*), AVG(rail_snr_db) FROM windows WHERE ts_unix >= ?",
        (t_from,)).fetchone()
    if row and row[0]:
        avg = f"{row[1]:.1f} dB" if row[1] is not None else "n/a"
        print(f"windows processed: {row[0]} (mean rail SNR {avg})")

    # Recovery per *transmission* is the number that matters for range work.
    # Frame counts are inflated ~3x by window-overlap copies and by the
    # leading-junk-character artifact, so a frame ratio understates the link
    # badly.  What you want is: of the transmissions that reached us at all,
    # how many yielded at least one frame we can trust?
    rows = db.execute(
        "SELECT seq, MAX(checksum_ok = 1), MAX(snr_db) FROM frames "
        "WHERE ts_unix >= ? AND seq IS NOT NULL GROUP BY seq", (t_from,)
    ).fetchall()
    if rows:
        got = sum(1 for _, ok, _ in rows if ok)
        print(f"transmissions seen: {len(rows)}, of which {got} gave a verified "
              f"frame ({100*got/len(rows):.0f}%)")
        missed = [s for s, ok, _ in rows if not ok]
        if missed:
            print(f"  no verified copy for seq: "
                  f"{', '.join(f'{s:04d}' for s in missed[:12])}"
                  f"{' ...' if len(missed) > 12 else ''}")

    b = args.bucket * 60
    print(f"\n{'bucket (local)':>20} {'frames':>7} {'ok':>4} {'bad':>4} "
          f"{'mean SNR':>9}")
    for ts, n, nok, nbad, snr in db.execute(
            "SELECT CAST(ts_unix / ? AS INTEGER) * ? AS b, COUNT(*), "
            "  SUM(checksum_ok = 1), SUM(checksum_ok = 0), AVG(snr_db) "
            "FROM frames WHERE ts_unix >= ? GROUP BY b ORDER BY b",
            (b, b, t_from)):
        stamp = datetime.fromtimestamp(ts).strftime("%m-%d %H:%M")
        s = f"{snr:9.1f}" if snr is not None else f"{'-':>9}"
        print(f"{stamp:>20} {n:7d} {nok or 0:4d} {nbad or 0:4d} {s}")

    if args.tail:
        print(f"\nlast {args.tail} frames:")
        rows = db.execute(
            "SELECT ts_unix, snr_db, checksum_ok, text FROM frames "
            "ORDER BY ts_unix DESC LIMIT ?", (args.tail,)).fetchall()
        for ts, snr, ok, text in reversed(rows):
            stamp = datetime.fromtimestamp(ts).strftime("%H:%M:%S")
            flag = "ok " if ok == 1 else ("BAD" if ok == 0 else "?  ")
            s = f"{snr:5.1f}" if snr is not None else "  -  "
            print(f"  {stamp} {flag} {s}dB  {text}")


if __name__ == "__main__":
    main()
