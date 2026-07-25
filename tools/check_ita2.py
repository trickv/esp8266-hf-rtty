#!/usr/bin/env python3
"""Cross-check the decoder's ITA2 tables against the firmware's.

The transmitter and the receiver each carry their own copy of the Baudot table.
If they ever disagree the failure is silent -- the decode just produces
plausible-looking wrong letters -- so compare them mechanically instead of by
eye, and round-trip the beacon text through an encode/decode pair.

Also predicts the half-bit stream length, which the firmware prints at boot;
if those two numbers disagree, the framing is wrong somewhere.
"""

import re
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Import the tables without dragging in numpy (rtty_decode imports it at top).
_src = open(os.path.join(HERE, "tools", "rtty_decode.py")).read()
_ns = {}
for _name in ("LETTERS", "FIGURES"):
    _m = re.search(rf"^{_name} = \[.*?^\]", _src, re.S | re.M)
    exec(_m.group(0), _ns)
LETTERS, FIGURES = _ns["LETTERS"], _ns["FIGURES"]
FIGS, LTRS = 27, 31

C_ESCAPES = {"n": "\n", "r": "\r", "a": "\a", "'": "'", '"': '"',
             "0": "", "\\": "\\", "t": "\t"}

# Match C character literals (escapes included) or a bare 0 placeholder.
# Splitting the table body on commas does not work: one of the FIGURES entries
# *is* a comma.
_TOK = re.compile(r"'(?:\\.|[^'\\])'|0")


def c_table(src, name):
    m = re.search(r"k" + name + r"\[32\]\s*=\s*\{(.*?)\};", src, re.S)
    if not m:
        raise SystemExit(f"could not find k{name}[32] in the firmware")
    out = []
    for tok in _TOK.findall(m.group(1)):
        if tok == "0":
            out.append("")
        elif tok[1] == "\\":
            out.append(C_ESCAPES[tok[2]])
        else:
            out.append(tok[1])
    if len(out) != 32:
        raise SystemExit(f"k{name}: parsed {len(out)} entries, expected 32")
    return out


def encode(msg):
    """Same rules as build_stream() in the firmware."""
    codes, figs = [LTRS] * 6, False
    for ch in msg.upper():
        if ch == " ":  # space is in both shifts; never shift for it
            codes.append(4)
            continue
        if ch in LETTERS:
            idx, want = LETTERS.index(ch), False
        elif ch in FIGURES:
            idx, want = FIGURES.index(ch), True
        else:
            continue
        if want != figs:
            codes.append(FIGS if want else LTRS)
            figs = want
        codes.append(idx)
    if figs:
        codes.append(LTRS)
    return codes + [8, 2]  # CR LF


def decode(codes):
    out, figs = [], False
    for c in codes:
        if c == FIGS:
            figs = True
        elif c == LTRS:
            figs = False
        else:
            out.append((FIGURES if figs else LETTERS)[c])
    return "".join(out)


def main():
    src = open(os.path.join(HERE, "src", "main.cpp")).read()
    cl, cf = c_table(src, "Letters"), c_table(src, "Figures")

    ok = True
    for name, a, b in (("LETTERS", cl, LETTERS), ("FIGURES", cf, FIGURES)):
        for i, (x, y) in enumerate(zip(a, b)):
            if x != y:
                print(f"  {name}[{i}]: firmware={x!r} decoder={y!r}  MISMATCH")
                ok = False
    print("tables match" if ok else "TABLES DISAGREE")

    m = re.search(r'#define BEACON_TEXT "([^"]*)"', src)
    msg = m.group(1) if m else "DE KD9PRC TEST"
    m = re.search(r"#define IDLE_HALFBITS (\d+)", src)
    idle = int(m.group(1)) if m else 180

    codes = encode(msg)
    hb = len(codes) * 15 + idle
    print(f"\nmessage {msg!r}")
    print(f"  {len(codes)} ITA2 codes, 15 half-bits each + {idle} idle "
          f"= {hb} half-bits per repeat")
    print(f"  codes: {codes}")
    back = decode(codes).strip()
    print(f"  round-trip: {back!r}")
    if back != msg:
        print("ROUND TRIP FAILED")
        return 1
    print("ROUND TRIP OK")
    print(f"\nfirmware should report g_stream_len = {hb}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
