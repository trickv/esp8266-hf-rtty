#!/usr/bin/env python3
"""Continuously receive the beacon and log every decoded frame.

Runs rtl_sdr as a *stream* rather than repeated fixed-length captures: the
beacon transmits for ~17 s in every 180, so a capture/process/capture cycle
would spend its processing time deaf and miss transmissions outright.

Reading and decoding run on separate threads.  Decoding a window takes seconds,
and while a single-threaded loop was doing that it was not draining the pipe --
rtl_sdr filled the 64 kB pipe buffer and dropped everything after it.  A
dedicated reader thread keeps the pipe empty so nothing is lost mid-decode.

Timestamps come from the wall clock at the moment data is read, NOT from a
running sample count.  A sample count is only a clock if no sample is ever
dropped; once drops began, the derived time drifted an hour into the past and
the dashboard faithfully reported it, which looked exactly like a dead link.

Logs to SQLite (queryable, survives concurrent readers) and mirrors to CSV.
Each frame records when it arrived, how strong it was, and whether its checksum
verified -- the number that matters at range, since "frames heard" and "frames
heard *intact*" diverge quickly.

  ./rx_logger.py
  ./rx_logger.py --gain 40.2 --db /tmp/test.db
"""

import argparse
import csv
import faulthandler
import math
import os
import re
import select
import signal
import sqlite3
import subprocess
import sys
import threading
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


def stamp():
    """Local time with zone for the console log.  It used to print UTC while
    every other tool printed local, which made a live log look an hour stale."""
    return time.strftime("%H:%M:%S %Z")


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

    def _insert(self, table, row):
        cols = ", ".join(row)
        marks = ", ".join("?" for _ in row)
        self.db.execute(f"INSERT INTO {table} ({cols}) VALUES ({marks})",
                        list(row.values()))
        self.db.commit()

    def log_frame(self, row):
        self._insert("frames", row)
        if self.csv_path:
            with open(self.csv_path, "a", newline="") as f:
                csv.writer(f).writerow([row.get(c, "") for c in CSV_COLS])

    def log_window(self, row):
        self._insert("windows", row)


class Stream:
    """Drains rtl_sdr into a decimated buffer on its own thread.

    Records the wall-clock time of the newest sample, so window timestamps are
    anchored to real time and stay correct even when the USB stream drops data.
    """

    def __init__(self, proc, rate, decim, shift_hz, read_timeout, max_secs):
        self.proc = proc
        self.rate = rate
        self.decim = decim
        self.inc = shift_hz / rate
        self.read_timeout = read_timeout
        self.fs = rate / decim
        self.cap = int(max_secs * self.fs)
        self.lock = threading.Lock()
        self.buf = np.zeros(0, dtype=np.complex64)
        self.t_newest = None
        self.n_in = 0
        self.overrun = 0
        self.failed = None

    def start(self):
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        raw = b""
        try:
            while True:
                ready, _, _ = select.select([self.proc.stdout], [], [],
                                            self.read_timeout)
                if not ready:
                    self.failed = (f"no IQ for {self.read_timeout:.0f}s -- "
                                   f"stream stalled (device unplugged or "
                                   f"re-enumerated)")
                    return
                chunk = self.proc.stdout.read(1 << 16)
                if not chunk:
                    self.failed = "rtl_sdr stream ended"
                    return
                now = time.time()
                raw += chunk
                nsamp = len(raw) // 2
                groups = nsamp // self.decim
                if not groups:
                    continue
                use = groups * self.decim
                b = np.frombuffer(raw[: 2 * use], dtype=np.uint8)
                raw = raw[2 * use:]
                b = b.astype(np.float32) - 127.4
                x = (b[0::2] + 1j * b[1::2]).astype(np.complex64)
                n = np.arange(self.n_in, self.n_in + use, dtype=np.float64)
                x *= np.exp(-2j * np.pi *
                            np.mod(self.inc * n, 1.0)).astype(np.complex64)
                self.n_in += use
                d = x.reshape(-1, self.decim).mean(axis=1)
                with self.lock:
                    self.buf = np.concatenate([self.buf, d])
                    self.t_newest = now
                    if len(self.buf) > self.cap:
                        # Decoder has fallen behind.  Drop the oldest rather
                        # than grow without bound, and say so -- silently
                        # buffering is what made every timestamp progressively
                        # more wrong before.
                        excess = len(self.buf) - self.cap
                        self.buf = self.buf[excess:]
                        self.overrun += excess
        except Exception as e:  # noqa: BLE001
            self.failed = f"reader thread died: {type(e).__name__}: {e}"

    def take(self, win_n, step_n):
        """Return (block, wall_time_of_block_start), or None if not ready."""
        with self.lock:
            if self.t_newest is None or len(self.buf) < win_n:
                return None
            block = self.buf[:win_n].copy()
            # The newest sample arrived at t_newest, so the start of the buffer
            # is len(buf)/fs earlier.  Anchored to the clock, not to how many
            # samples we have managed to consume.
            t0 = self.t_newest - len(self.buf) / self.fs
            self.buf = self.buf[step_n:]
            return block, t0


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
                         "every transmission lands complete in some window")
    ap.add_argument("--squelch", type=float, default=0.25)
    ap.add_argument("--match", default=DEFAULT_MATCH,
                    help="regex a line must contain to be logged, unless its "
                         "checksum already verifies")
    ap.add_argument("--dedup-secs", type=float, default=5.0)
    ap.add_argument("--read-timeout", type=float, default=15.0,
                    help="treat the stream as stalled if no IQ for this long")
    ap.add_argument("--stall-timeout", type=float, default=180.0,
                    help="exit if no window completes for this long; catches a "
                         "wedge anywhere in the decode path, which a "
                         "data-arrival check cannot see")
    ap.add_argument("--max-buffer", type=float, default=180.0,
                    help="seconds of decimated IQ to hold before dropping the "
                         "oldest")
    args = ap.parse_args()

    match_re = re.compile(args.match)
    sdr_center = args.center - args.tune_offset
    fs = args.rate / args.decim
    log = Logger(args.db, args.csv)

    # Lets a future stall be diagnosed with `kill -USR1 <pid>` instead of
    # guesswork: dumps a traceback of every thread to the log.
    faulthandler.register(signal.SIGUSR1, file=sys.stderr, all_threads=True)

    cmd = ["rtl_sdr", "-f", str(int(sdr_center)), "-s", str(int(args.rate))]
    if args.gain != "auto":
        cmd += ["-g", str(args.gain)]
    cmd += ["-"]
    print(f"[{stamp()}] + {' '.join(cmd)}", flush=True)
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, bufsize=0)

    def bye(*_):
        proc.kill()
        sys.exit(0)
    signal.signal(signal.SIGTERM, bye)
    signal.signal(signal.SIGINT, bye)

    stream = Stream(proc, args.rate, args.decim, args.center - sdr_center,
                    args.read_timeout, args.max_buffer)
    stream.start()

    # Progress watchdog.  The previous watchdog only checked that data was
    # arriving, which cannot see a decode loop that has wedged while the reader
    # keeps running.  This one requires a *window* to complete.
    progress = [time.time()]

    def watchdog():
        while True:
            time.sleep(5)
            late = time.time() - progress[0]
            if late > args.stall_timeout:
                print(f"[{stamp()}] no window completed for {late:.0f}s -- "
                      f"wedged; exiting to be restarted",
                      file=sys.stderr, flush=True)
                proc.kill()
                os._exit(1)   # main thread is stuck; sys.exit would not help
    threading.Thread(target=watchdog, daemon=True).start()

    win_n, step_n = int(args.window * fs), int(args.step * fs)
    recent = deque(maxlen=64)
    n_frames = 0
    last_overrun = 0

    while True:
        if stream.failed:
            print(f"[{stamp()}] {stream.failed}; exiting to be restarted",
                  file=sys.stderr, flush=True)
            proc.kill()
            return 1

        got = stream.take(win_n, step_n)
        if got is None:
            time.sleep(0.25)
            continue
        block, wall0 = got

        t_proc = time.time()
        r = decode_capture(block, fs, args.center, args.shift, args.baud,
                           squelch_frac=args.squelch, t0=0.0, quiet=True)
        progress[0] = time.time()

        rail_snr = None
        if r["rails_found"]:
            rail_snr = round(20 * math.log10(
                max(r["eye"], 1e-12) / max(r["noise"], 1e-12)), 1)

        # No rail above the noise means the beacon simply is not transmitting;
        # a framing decoder run over silence returns confident nonsense.
        lines = r["lines"] if r["rails_found"] else []
        n_new = 0
        for rel_t, text, conf in lines:
            seq, temp, ok = parse_frame(text)
            # Short fragments are almost always a transmission clipped by a
            # window boundary, not a real partial reception.
            if len(text) < 20 and not ok:
                continue
            if not ok and not match_re.search(text):
                continue
            ts = wall0 + rel_t
            if any(t == text and abs(ts - tt) < args.dedup_secs
                   for t, tt in recent):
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
            print(f"[{time.strftime('%H:%M:%S', time.localtime(ts))}] "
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
        lag = time.time() - (wall0 + args.window)
        if stream.overrun > last_overrun:
            dropped = (stream.overrun - last_overrun) / fs
            last_overrun = stream.overrun
            print(f"[{stamp()}] WARNING: dropped {dropped:.1f}s of IQ -- "
                  f"decoder behind", file=sys.stderr, flush=True)
        if n_new == 0:
            print(f"[{stamp()}] window {args.window:.0f}s: no frames "
                  f"(good={r['good']} bad={r['bad']}, {took:.1f}s cpu, "
                  f"lag {lag:.0f}s, total logged {n_frames})", flush=True)


if __name__ == "__main__":
    sys.exit(main())
