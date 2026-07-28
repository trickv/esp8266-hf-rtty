#!/usr/bin/env python3
"""Reset the D1 mini and read its serial output, with DTR/RTS held deasserted.

Why this exists rather than `stty` + `cat`: on a D1 mini the USB-serial DTR and
RTS lines drive the auto-reset transistors, and one of those sits on **GPIO0**
-- which is also D3, where the DS18B20 lives.  Opening the port the usual way
asserts DTR for the whole session, which can leak current off a
parasitically-powered 1-Wire device.  pyserial lets us pulse reset and then
leave both lines idle.

  ./serial_read.py /dev/ttyUSB0 40          # reset, then read for 40 s
  ./serial_read.py /dev/ttyUSB0 40 --noreset
"""

import sys
import time

import serial


def main():
    port = sys.argv[1] if len(sys.argv) > 1 else "/dev/ttyUSB0"
    secs = float(sys.argv[2]) if len(sys.argv) > 2 else 30.0
    do_reset = "--noreset" not in sys.argv

    s = serial.Serial(port, 115200, timeout=0.2)
    # Idle state: both lines deasserted so neither transistor conducts.
    s.dtr = False
    s.rts = False
    time.sleep(0.05)

    if do_reset:
        # Pulse RESET only (RTS), leaving DTR deasserted so GPIO0 stays high
        # and the chip boots the application instead of the flash bootloader.
        s.rts = True
        time.sleep(0.1)
        s.rts = False
        s.reset_input_buffer()

    t0 = time.time()
    while time.time() - t0 < secs:
        d = s.read(4096)
        if d:
            sys.stdout.write(d.decode("utf-8", "replace"))
            sys.stdout.flush()
    s.close()


if __name__ == "__main__":
    main()
