#!/usr/bin/env python3
"""Continuously receive the beacon and log every decoded frame.

Runs rtl_sdr as a *stream* rather than repeated fixed-length captures: the
beacon transmits for ~17 s in every 180, so a capture/process/capture cycle
would spend its processing time deaf and miss transmissions outright.  IQ is
mixed and decimated incrementally as it arrives, then decoded in overlapping
windows so no frame can be sliced in half by a window boundary.

Logs to SQLite (queryable, survives concurrent readers) and mirrors to CSV.
Each frame records when it arrived, how strong it was, and whether its
checksum verified -- which is the number that matters when comparing antennas,
since "frames heard" and "frames heard *intact*" diverge quickly at range.

  ./rx_logger.py                       # defaults, logs to data/rx.db
  ./rx_logger.py --gain 40.2 --db /tmp/test.db
"""

import argparse
import csv
import math
import os
import re
import select
import signal
import sqlite3
import subprocess
import sys
import time
from collections import deque
from datetime import datetime, timezone

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from rtty_decode import decode_capture  # noqa: E402

SCHEMA = """
CREATE TABLE IF NOT EXISTS frames (
    id           INTEGER PRIMARY KEY,
    ts_utc       TEXT    NOT NULL,
    ts_unix      REAL    NOT NULL,
    text         TEXT    NOT NULL,
    snr_db       REAL,
    rail_snr_db  REAL,
    checksum_ok  INTEGER,
    seq          INTEGER,
    temp_c       REAL,
    f_mark_hz    REAL,
    shift_hz     REAL,
    offset_bit   REAL,
    polarity     TEXT,
    note         TEXT
);
CREATE INDEX IF NOT EXISTS frames_ts ON frames(ts_unix);

-- One row per processed window, whether or not anything decoded.  Without this
-- a gap in the frame log is ambiguous: transmitter off, or receiver deaf?
CREATE TABLE IF NOT EXISTS windows (
    id           INTEGER PRIMARY KEY,
    ts_utc       TEXT    NOT NULL,
    ts_unix      REAL    NOT NULL,
    secs         REAL,
    rail_snr_db  REAL,
    good         INTEGER,
    bad          INTEGER,
    n_lines      INTEGER
);
CREATE INDEX IF NOT EXISTS windows_ts ON windows(ts_unix);
"""

# A line must either verify by checksum or contain one of these tokens to be
# logged.  Noise essentially never produces "KD9PRC" or "SEQ"; a frame with a
# couple of corrupted characters almost always still does.
DEFAULT_MATCH = r"KD9PRC|DE\s|SEQ\s|CK\s"

CSV_COLS = ["ts_utc", "ts_unix", "text", "snr_db", "rail_snr_db",
            "checksum_ok", "seq", "temp_c", "f_mark_hz", "shift_hz",
            "offset_bit", "polarity"]


def parse_frame(text):
    """Pull seq/temp out of a beacon sentence and verify its checksum.

    The checksum is what separates "we heard something" from "we heard it
    correctly", so a frame that fails is still logged -- just flagged.
    """
    seq = temp = None
    ok = None
    m = re.search(r"SEQ\s+(\d+)", text)
    if m:
        seq = int(m.group(1))
    m = re.search(r"T\s+(-?\d+)\.(\d)C", text)
    if m:
        temp = float(f"{m.group(1)}.{m.group(2)}")
    m = re.match(r"^(.*?)\s+CK\s+(\d+)\s*$", text)
    if m:
        body, ck = m.group(1), int(m.group(2))
        ok = (sum(ord(c) for c in body) % 100) == ck
    return seq, temp, ok


class Logger:
    def __init__(self, db_path, csv_path):
        os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
        self.db = sqlite3.connect(db_path)
        self.db.executescript(SCHEMA)
        self.db.commit()
        self.csv_path = csv_path
        if csv_path and not os.path.exists(csv_path):
            with open(csv_path, "w", newline="") as f:
                csv.writer(f).writerow(CSV_COLS)

    def log_frame(self, row):
        cols = ", ".join(row)
        marks = ", ".join("?" for _ in row)
        self.db.execute(f"INSERT INTO frames ({cols}) VALUES ({marks})",
                        list(row.values()))
        self.db.commit()
        if self.csv_path:
            with open(self.csv_path, "a", newline="") as f:
                csv.writer(f).writerow([row.get(c, "") for c in CSV_COLS])

    def log_window(self, row):
        cols = ", ".join(row)
        marks = ", ".join("?" for _ in row)
        self.db.execute(f"INSERT INTO windows ({cols}) VALUES ({marks})",
                        list(row.values()))
        self.db.commit()


def main():
    ap = argparse.ArgumentParser()
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    ap.add_argument("--db", default=os.path.join(here, "data", "rx.db"))
    ap.add_argument("--csv", default=os.path.join(here, "data", "rx.csv"))
    ap.add_argument("--center", type=float, default=28100031.0)
    ap.add_argument("--shift", type=float, default=170.02)
    ap.add_argument("--baud", type=float, default=45.45)
    ap.add_argument("--rate", type=float, default=250000)
    ap.add_argument("--tune-offset", type=float, default=60000,
                    help="tune the SDR this far below the pair centre, so its "
                         "DC spike stays clear of the signal")
    ap.add_argument("--gain", default="49.6")
    ap.add_argument("--decim", type=int, default=50)
    ap.add_argument("--window", type=float, default=50.0,
                    help="seconds decoded at once")
    ap.add_argument("--step", type=float, default=25.0,
                    help="seconds between windows.  window-step is the overlap; "
                         "keeping it above one whole transmission (~17 s) means "
                         "every transmission lands complete in some window, so "
                         "nothing is lost to a boundary.  Neighbouring windows "
                         "still see clipped copies -- those are dropped by the "
                         "length rule, and checksum_ok is the column to trust")
    ap.add_argument("--squelch", type=float, default=0.25)
    ap.add_argument("--read-timeout", type=float, default=15.0,
                    help="exit non-zero if no IQ arrives for this long, so the "
                         "supervisor can restart us against a fresh device")
    ap.add_argument("--match", default=DEFAULT_MATCH,
                    help="regex a line must contain to be logged, unless its "
                         "checksum already verifies")
    ap.add_argument("--dedup-secs", type=float, default=5.0,
                    help="same text within this window is one reception; the "
                         "beacon's two repeats are ~8.4 s apart so they stay "
                         "distinct")
    args = ap.parse_args()

    global MATCH_RE
    MATCH_RE = re.compile(args.match)

    sdr_center = args.center - args.tune_offset
    fs = args.rate / args.decim
    log = Logger(args.db, args.csv)

    cmd = ["rtl_sdr", "-f", str(int(sdr_center)), "-s", str(int(args.rate))]
    if args.gain != "auto":
        cmd += ["-g", str(args.gain)]
    cmd += ["-"]
    print(f"[{datetime.now(timezone.utc):%H:%M:%S}] + {' '.join(cmd)}",
          flush=True)
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, bufsize=0)

    def bye(*_):
        proc.terminate()
        sys.exit(0)
    signal.signal(signal.SIGTERM, bye)
    signal.signal(signal.SIGINT, bye)

    inc = (args.center - sdr_center) / args.rate  # mixer cycles/input sample
    buf = b""
    n_in = 0                 # absolute input sample index, for mixer phase
    dec = np.zeros(0, dtype=np.complex64)
    dec_base = 0             # absolute decimated index of dec[0]
    t0 = time.time()         # wall clock at first sample
    win_n = int(args.window * fs)
    step_n = int(args.step * fs)
    recent = deque(maxlen=64)
    n_frames = 0

    read_bytes = 1 << 16
    while True:
        # Wait with a timeout rather than blocking in read().  Exiting on EOF is
        # not enough: when the dongle is unplugged or re-enumerates mid-stream,
        # rtl_sdr does not exit -- it blocks in poll() on a dead handle and we
        # block in pipe_read behind it.  Both processes stay alive, so systemd
        # sees a healthy service and never restarts, and the logger goes deaf
        # silently.  A stalled stream has to be treated as a failure.
        ready, _, _ = select.select([proc.stdout], [], [], args.read_timeout)
        if not ready:
            print(f"no IQ for {args.read_timeout:.0f}s -- stream stalled "
                  f"(device unplugged or re-enumerated); exiting to be "
                  f"restarted", file=sys.stderr, flush=True)
            proc.kill()          # release the stale device handle
            proc.wait(timeout=5)
            return 1
        chunk = proc.stdout.read(read_bytes)
        if not chunk:
            print("rtl_sdr stream ended", file=sys.stderr, flush=True)
            proc.kill()
            return 1  # non-zero: the supervisor restarts us
        buf += chunk

        # Consume only whole decimation groups so no sample is ever dropped --
        # a slip here would shift the time axis and break bit timing.
        nsamp = len(buf) // 2
        groups = nsamp // args.decim
        if groups:
            use = groups * args.decim
            raw = np.frombuffer(buf[: 2 * use], dtype=np.uint8)
            buf = buf[2 * use:]
            raw = raw.astype(np.float32) - 127.4
            x = (raw[0::2] + 1j * raw[1::2]).astype(np.complex64)
            n = np.arange(n_in, n_in + use, dtype=np.float64)
            x *= np.exp(-2j * np.pi * np.mod(inc * n, 1.0)).astype(np.complex64)
            n_in += use
            dec = np.concatenate([dec, x.reshape(-1, args.decim).mean(axis=1)])

        if len(dec) < win_n:
            continue

        block = dec[:win_n]
        wall0 = t0 + dec_base / fs
        t_proc = time.time()
        r = decode_capture(block, fs, args.center, args.shift, args.baud,
                           squelch_frac=args.squelch, t0=0.0, quiet=True)

        rail_snr = None
        if r["rails_found"]:
            rail_snr = round(20 * math.log10(
                max(r["eye"], 1e-12) / max(r["noise"], 1e-12)), 1)

        # Gate 1: no rail clearly above the noise means the beacon simply is
        # not transmitting right now.  Without this the framer decodes the
        # silence between transmissions -- and it does not return nothing, it
        # returns confident nonsense, because the squelch is computed from the
        # window's own signal level and a signal-free window has none to
        # measure against.
        lines = r["lines"] if r["rails_found"] else []

        n_new = 0
        for rel_t, text, conf in lines:
            # Fragments shorter than a plausible frame are almost always a
            # transmission clipped by a window boundary rather than a real
            # partial reception.  A verified checksum overrides -- if it checks
            # out, it is real however short.
            seq, temp, ok = parse_frame(text)
            if len(text) < 20 and not ok:
                continue
            # Gate 2: it has to look like our beacon.  A valid checksum is
            # proof; otherwise require a recognisable token, so that
            # partially-corrupted frames at the edge of range still get logged
            # (that is exactly the data worth having) while noise does not.
            if not ok and not MATCH_RE.search(text):
                continue
            ts = wall0 + rel_t
            if any(txt == text and abs(ts - tt) < args.dedup_secs
                   for txt, tt in recent):
                continue
            recent.append((text, ts))
            snr = round(20 * math.log10(max(conf, 1e-12) /
                                        max(r["noise"], 1e-12)), 1)
            log.log_frame({
                "ts_utc": datetime.fromtimestamp(ts, timezone.utc).isoformat(
                    timespec="milliseconds"),
                "ts_unix": round(ts, 3),
                "text": text,
                "snr_db": snr,
                "rail_snr_db": rail_snr,
                "checksum_ok": None if ok is None else int(ok),
                "seq": seq,
                "temp_c": temp,
                "f_mark_hz": round(r["f_mark"], 2),
                "shift_hz": round(r["shift_hz"], 3),
                "offset_bit": round(r["offset"], 3),
                "polarity": r["polarity"],
            })
            n_frames += 1
            n_new += 1
            flag = "ok " if ok else ("BAD" if ok is False else "?  ")
            print(f"[{datetime.fromtimestamp(ts, timezone.utc):%H:%M:%S}] "
                  f"{flag} {snr:5.1f}dB  {text}", flush=True)

        log.log_window({
            "ts_utc": datetime.fromtimestamp(wall0, timezone.utc).isoformat(
                timespec="seconds"),
            "ts_unix": round(wall0, 3),
            "secs": round(args.window, 1),
            "rail_snr_db": rail_snr,
            "good": r["good"],
            "bad": r["bad"],
            "n_lines": len(r["lines"]),
        })

        took = time.time() - t_proc
        if n_new == 0:
            print(f"[{datetime.now(timezone.utc):%H:%M:%S}] window "
                  f"{args.window:.0f}s: no frames "
                  f"(good={r['good']} bad={r['bad']}, {took:.1f}s cpu, "
                  f"total logged {n_frames})", flush=True)
        if took > args.step:
            print(f"WARNING: decode took {took:.1f}s > step {args.step:.0f}s; "
                  f"falling behind, raise --step", file=sys.stderr, flush=True)

        dec = dec[step_n:]
        dec_base += step_n


if __name__ == "__main__":
    sys.exit(main())
