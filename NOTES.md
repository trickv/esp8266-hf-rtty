# ESP8266 HF RTTY beacon — working notes

Direct-GPIO 2-FSK telemetry near 28.100 MHz using only the ESP8266 I2S
peripheral as a 1-bit DDS. No radio IC. Station: KD9PRC.

## Topology

The dev machine and the hardware are **not** the same box.

| | |
|---|---|
| Source of truth, editing | macOS laptop, `/Users/trick/src/github.com/trickv/esp8266-hf-rtty` |
| Build, flash, SDR capture | `vs1.local` — Raspberry Pi, Debian bookworm, aarch64 |
| RTL-SDR | Nooelec NESDR SMArt v5 (R820T2), `lsusb` `0bda:2838`, SN 19940939 |
| ESP8266 | Wemos D1 Mini — **not yet attached to vs1.local** as of first session |

`./sync.sh` rsyncs the tree to `vs1.local:~/esp8266-hf-rtty` and builds.
PlatformIO lives in a venv at `~/.pio-venv` on the Pi (`~/.pio-venv/bin/pio`),
kept out of the system Python. `esptool` was already on the Pi in `~/.local/bin`.

Toolchain that works on aarch64: `platform = espressif8266 @ 4.2.1`,
`framework-arduinoespressif8266 @ 3.1.2`, `toolchain-xtensa @ 10.3.0`.
A full clean build takes about 3 minutes on the Pi; incremental is ~20 s.

## Prior art and licensing

- **channel3** (<https://github.com/cnlohr/channel3>) — entirely MIT. The I2S +
  SLC register bring-up in `src/main.cpp` and the register map in
  `src/i2s_regs.h` are derived from `user/video_broadcast.c` and
  `include/dmastuff.h`.
- **lolra** (<https://github.com/cnlohr/lolra>) — *mixed* licensing. Only
  `esp8266/esp8266_i2s_setup.h` is plain MIT; every `main.c` / `rf_data_gen.c`
  in that repo carries a no-AI-training clause, so those were left unread and
  nothing here derives from them. The one idea taken from the MIT header is
  `SLC_TX_LOOP_TEST` (see gotchas).

Both live under `reference/` as read-only clones and are not built.

## Clocking: how 28.1 MHz comes out of an audio peripheral

The I2S serialiser shifts DMA words out of GPIO3 at

    FBIT = 160 MHz PLL / I2S_CLKM_DIV_NUM / I2S_BCK_DIV_NUM

With `CLKM_DIV = 2` and `BCK_DIV = 1` that is **80 Mbit/s**. The ESP8266
datasheet claims `CLKM_DIV` must be ≥ 5 and `BCK_DIV` ≥ 2; both are wrong, and
channel3 has been running 80 MHz on this silicon for years. 28.1 MHz is below
the 40 MHz Nyquist point of an 80 Mbit/s stream, so the carrier is a genuine
fundamental — no reliance on aliasing, and the 40 Mbit/s fallback in the
project brief is not needed.

At 80 Mbit/s a 28.1 MHz cycle is only **2.847 bits** long, so the "square wave"
is very coarsely quantised. The wanted component is still there; the cost is
harmonics and quantisation spurs (see spectral purity below).

## Buffer math

A buffer of `W` 32-bit words holds `L = 32·W` bits. For the DMA ring to wrap
without a phase discontinuity the buffer must contain an integer number `M` of
carrier cycles, which pins the emitted frequency to

    f = FBIT · M / L = 2.5 MHz · M / W

**Milestone 1 carrier.** 28.100000 MHz / 2.5 MHz = 281/25 exactly, so 25 words
(800 bits, 10 µs) is an exact solution. Scaled ×40 → **W = 1000 words, 4000 B,
M = 11240 cycles, 400 µs per descriptor**, dead-on 28.100000 MHz.

**Why the FSK rails need two different buffer lengths.** For one fixed `W` the
reachable frequencies sit on a 2.5 MHz/W grid. Putting both RTTY rails on the
same grid at 170 Hz spacing needs W = 14706 words ≈ 59 kB *per rail* — far more
RAM than the chip has. Giving mark and space their own lengths, each with its
own integer cycle count, makes it cheap. `tools/dds_search.py` searches the pair
space; the best result under a 4092 B/descriptor cap:

| rail | W (words) | bytes | M (cycles) | f (Hz) | period |
|---|---|---|---|---|---|
| mark | 408 | 1632 | 4586 | 28 100 116.11 | 163.2 µs |
| space | 937 | 3748 | 10532 | 28 099 946.09 | 374.8 µs |

Shift = **170.023 Hz** (target 170), total 5380 B, EOF interrupt 6.1/2.7 kHz.
Pair centre +31 Hz from 28.100 MHz. Solved against the *calibrated* clock; the
lopsided descriptor periods are harmless (the ISR is ~0.6 µs, so even the
6.1 kHz rail costs 0.4% CPU) but they do set the modulation jitter — see below.

Baud timing falls out of accumulating emitted words rather than using a timer,
which locks it to the same clock as the carrier: FBIT/32 = 2 499 966.7 words/s,
so 50 baud is 49999 words/bit (−6.7 ppm) and 45.45 baud is 55005 (+4.2 ppm).
The accumulator *subtracts* the threshold instead of resetting, so the average
rate has no drift even though individual bits are quantised.

## Gotchas found so far

- **A DMA descriptor holds at most 4095 bytes.** `datalen` and `blocksize` in
  `struct sdio_queue` are 12-bit fields. Every buffer above is sized under
  4092 B (4095 rounded down to a word) for this reason. This is the single
  constraint that shaped all the buffer sizing.
- **Memory → I2S uses the SLC *RX* link, not TX.** `SLC_RX_LINK` gets the
  descriptor chain. `SLC_TX_LINK` still has to point at some valid descriptor
  or the DMA engine faults.
- **`SLC_INFOR_NO_REPLACE | SLC_TOKEN_NO_REPLACE` are mandatory** for a
  free-running ring. Without them the hardware writes back over the descriptor
  as it consumes it, clears `owner`, and the ring stalls.
- **Leave `SLC_TX_LOOP_TEST` set.** Cleared, the SLC latches an unrecoverable
  error the first time the I2S FIFO underflows. (From lolra's MIT header, which
  credits esp8266web.)
- The I2S block is unclocked until the BB PLL audio-clock-out bit is set over
  the internal i2c bus — `rom_i2c_writeReg_Mask(0x67, 4, 4, 7, 7, 1)`.
- Arduino core signature mismatches: `ets_isr_attach` wants
  `void (*)(void *, void *)` (two args), and `HardwareSerial` has no
  `set_mode()` — use `Serial.begin(115200, SERIAL_8N1, SERIAL_TX_ONLY)`.
- `eagle_soc.h`, `ets_sys.h` and `slc_register.h` are all on the include path
  in core 3.1.2; `i2s_reg.h` is not reliably exposed, so the I2S register map
  is vendored into `src/i2s_regs.h`.

## Resolved: DMA word bit order is MSB-first

The order in which the shifter emits the 32 bits of each DMA word is not
obvious — `I2S_RIGHT_FIRST` and `I2S_MSB_RIGHT` interact, and the peripheral
natively thinks in 16-bit L/R halves. Three candidates were tried, each
assigned its own frequency so a single 30 s capture could separate them:

| ordering | assigned f | result |
|---|---|---|
| 0 `msb-first` — bit 31 leaves first | 28.080 MHz | **30.1 dB SNR** |
| 1 `halfword-swap` — low half first | 28.100 MHz | 27.7 dB SNR |
| 2 `lsb-first` — bit 0 leaves first | 28.120 MHz | 13.6 dB = noise |

**`msb-first` wins.** The interesting part is *why the runner-up also worked*,
because that is the check that the result is real rather than a fluke.

`halfword-swap` differs from `msb-first` only by exchanging the two 16-bit
halves of each word. For a periodic carrier that is not scrambling — it is a
time shift of ±16 bits applied alternately. 16 bits at 80 Mbit/s is 200 ns,
which at 28.1 MHz is 5.62 carrier cycles, i.e. a phase step of ±0.62 cycle.
The emitted signal is therefore the wanted carrier under square-wave phase
modulation at 2.5 MHz with a peak-to-peak deviation of ~86°. That leaves the
carrier intact at cos(43°) = 0.73 of amplitude — **−2.7 dB** — and throws the
rest into sidebands ±2.5 MHz away.

Measured difference: **2.4 dB**. Predicted: 2.7 dB. The model holds, so the
ordering assignment is trustworthy. `lsb-first` is a true bit-reversal within
each word, which genuinely destroys the waveform — hence noise.

Lesson for anyone repeating this: "I see a carrier" is *not* sufficient
evidence that the bit order is right. Two of three orderings produced a
carrier at the intended frequency. Only the relative amplitude distinguishes
them.

## Measurements

### Receiver baseline, no transmitter (first session)

`tools/sdr_measure.py --secs 6 --chunk 1 --targets 28080000 28100000 28120000`

Tuned 60 kHz low of the span centre so the RTL-SDR's DC spike stays clear.
250 kS/s, 1 s FFT chunks → 1 Hz bins.

    median noise floor 45.0 dB (arbitrary ref)
    best "peak" in a ±3 kHz window: 11.5–12.4 dB SNR
    peak position wanders ±2.4 kHz chunk-to-chunk

That is exactly the max-of-6000-noise-bins statistic, i.e. **no carrier**. It
is a useful discriminator: a real carrier must be well above ~12 dB SNR *and*
frequency-stable to a few Hz across chunks.

### Coupling

There is **no antenna on either end** and none is needed on the bench: the D1
Mini and the RTL-SDR share a USB hub about a foot apart, and stray coupling
alone gives ~30 dB SNR. Compare against the 12 dB no-signal baseline above.
Adding wire will only help if range is ever wanted.

### Crystal offset — the calibration constant

From the bring-up sweep, both tones read low by very nearly the same fraction:

| target | measured | error | ppm |
|---|---|---|---|
| 28 080 000 | 28 079 592.8 | −407.2 Hz | −14.501 |
| 28 100 000 | 28 099 594.5 | −405.5 Hz | −14.431 |

    mean offset            -14.47 ppm
    true I2S bit clock     79 998 843 Hz  (not 80 000 000)

Two independent frequencies agreeing to 0.07 ppm is what makes this a clock
error rather than a measurement artefact. Reference is the NESDR SMArt's
0.5 ppm TCXO, so the ESP8266 figure is −14.47 ±0.5 ppm.

A slow drift of about **+0.2 Hz/s** was visible across each 8 s dwell — the
crystal warming up. Measurements for calibration should be taken after a
couple of minutes of running.

**Correcting for it needs a different buffer length, not a scaled cycle count.**
At W=1000 the frequency grid is 2500 Hz, so there is no integer M anywhere near
the 0.0145% adjustment required. The fix is to re-solve `f = FBIT·M/(32W)` for
`W` and `M` against the *measured* clock:

    W = 737 words (2948 B), M = 8284 cycles
      -> 28 100 000.55 Hz, error +0.55 Hz (+0.02 ppm)
      -> 294.8 us per descriptor, 3.4 kHz EOF interrupt rate

versus the uncorrected W=1000/M=11240, which really emits 28 099 593.5 Hz.

This constant is **per board** — the crystal is whatever the D1 Mini clone
shipped with. Re-run the bring-up sweep on any new unit.

## Milestone 1 result — carrier confirmed

Calibrated build (W=737, M=8284, msb-first), measured after 2 minutes warm-up,
20 s capture in 2 s chunks (0.5 Hz bins):

    target      28 100 000 Hz
    measured    28 100 030.8 Hz     +30.8 Hz    +1.10 ppm    SNR 33.3 dB
    stability   +31.5 -> +30.7 Hz across 18 s

Spec was ±2 kHz; this is 65× inside it. A repeat capture minutes later read
28 100 035.1 Hz, so run-to-run repeatability is a few Hz.

The residual +1.10 ppm is the warm-up drift baked into the original constant —
the first calibration was taken while the crystal was still settling at
+0.2 Hz/s. Folding it back in gives the refined figure for milestone 2:

    FBIT = 79 998 935 Hz   (-13.31 ppm vs nominal 80 MHz)

Chasing below ~1 ppm is not meaningful: ambient temperature moves the crystal
by more than that.

## Milestone 2 result — FSK, both rails, 170.12 Hz shift

Switching is done purely by repointing DMA descriptors; the CPU never touches
the pin. A ring of four descriptors, and on each EOF interrupt the descriptor
that just completed is rewritten to whichever rail is currently selected. Four
gives three descriptor periods of slack before the DMA could wrap back onto the
slot being rewritten.

**Ask the hardware which descriptor finished.** `SLC_RX_EOF_DES_ADDR`
(`REG_SLC_BASE + 0x48`) holds the address of the descriptor that raised EOF.
A rotating counter would have been simpler but would desync *permanently* if a
single interrupt were ever missed; reading the address cannot drift. Measured
`miss=0` over 1 000 000 interrupts.

Because the two rails have different buffer lengths, the ISR must also swap
`datalen`. Rather than read-modify-write the bitfields, each rail has a
precomputed descriptor word 0 so the ISR does two plain stores. That word is
hand-packed, so `check_desc_packing()` compares it against a struct-assigned
one at boot and refuses to transmit on mismatch — a silent bitfield layout
change would otherwise emit garbage.

### Measured

Steady-mark and steady-space phases, 2 s FFT chunks, 0.5 Hz bins:

| | predicted | measured | error |
|---|---|---|---|
| mark | 28 100 116.11 | 28 100 116.56 | +0.45 Hz |
| space | 28 099 946.09 | 28 099 946.44 | +0.35 Hz |
| **shift** | **170.023** | **170.120** | **+0.12 Hz vs the 170.0 standard** |

Rail SNR 33 dB, centre +31.5 Hz from 28.100 MHz, 49.96–50.09 baud, heap stable.
Both rails land within half a hertz of prediction, which says the calibrated
clock constant is carrying through correctly.

### Measuring the rails needed steady tones, not the toggling signal

First attempt measured the rails straight off the 50-baud toggle and got a
*150 Hz* separation — apparently a 12% shift error. It was not. Toggling every
20 ms modulates each rail at 25 Hz, so the spectrum is a comb, and the peak
picker was locking onto sidebands rather than the rails.

Worse, the comb is not symmetric. The mark rail showed a doublet straddling the
true frequency at ±12.5 Hz — half of 25 Hz, i.e. an 80 ms period, not 40 ms.
That is the signature of consecutive mark bits having *unequal durations*:
mark bits quantise to whole 408-word descriptors and space bits to 937-word
ones, so the accumulator remainder cycles with period 2 and the pattern repeats
every four bits rather than every two.

Fix was to make the firmware cycle 10 s steady mark → 10 s steady space →
10 s toggle. Each rail becomes a clean CW line, one capture covers everything,
and the phases are self-identifying because they sit at different frequencies.

**Lesson: do not measure a carrier's frequency through its own modulation.**
Give the thing a steady-tone mode for calibration; it costs ten lines.

### Modulation jitter (accepted, documented)

Bit boundaries can only land on descriptor boundaries, so bit duration is
quantised to the period of whichever rail is being emitted:

| rail | descriptor | as % of 20 ms bit (50 baud) | at 45.45 baud |
|---|---|---|---|
| mark | 163.2 µs | 0.82% | 0.74% |
| space | 374.8 µs | 1.87% | 1.70% |

Under 2% worst case, and it does not accumulate — the subtract-don't-reset
accumulator keeps the average rate exact, and RTTY resyncs on every start bit.
Well inside what any demodulator tolerates. If it ever needs to be smaller, the
608/629-word pair from `dds_search.py` has near-equal periods (243/252 µs) and
halves the worst case, at the cost of a slightly worse shift (169.963 Hz).

## Milestone 3 result — 45.45 baud ITA2 RTTY, self-decoded

Transmits `DE KD9PRC TEST` on repeat. Decoded from our own capture with
`tools/rtty_decode.py`: **100 good frames, 0 bad, 100.0% clean.**

    DE KD9PRC TEST
    DE KD9PRC TEST
    DE KD9PRC TEST
    DE KD9PRC TEST

### The timebase is the half-bit, not the bit

RTTY framing is 1 start + 5 data + **1.5** stop = 7.5 bit times per character.
Nothing divides evenly at bit resolution, so the modulator counts half-bits:
27500 words = 11.00015 ms, i.e. 45.45394 baud. That is **0 ppm** from the
22.000 ms standard bit, and a character lands on exactly 165.00 ms.

The whole repeating transmission is precomputed at boot into one entry per
half-bit (`g_stream`, 540 entries = 5.94 s), so the ISR is a table lookup and
an index bump — no character state machine at interrupt time.

### Bit order is defined once, in a form that cannot be misread

Every ITA2 reference writes codes as strings like `A = 00011`, which is
ambiguous: is that MSB-first or transmission order? Both tables here are
instead indexed by the 5-bit code **assembled with the first-transmitted bit as
the LSB**, so the transmitter just shifts the index out LSB-first and the
receiver reassembles it the same way. There is no reinterpretation step to get
backwards.

The transmitter and decoder each carry their own copy of that table, and a
disagreement would be silent — plausible-looking wrong letters, not an error.
So `tools/check_ita2.py` parses the C tables straight out of `main.cpp`,
compares them entry-by-entry against the Python ones, round-trips the beacon
text, and predicts the half-bit stream length. It predicted 540; the firmware
printed 540. (Its C parser cannot just split the table on commas — one of the
FIGURES entries *is* a comma.)

### Asynchronous framing makes the 1.5 stop bits a non-problem

The decoder does what a teleprinter does: hunt for a mark→space falling edge,
sample the five data bits at fixed offsets from *that edge*, check the stop
element, then resync on the next edge. Because every character re-establishes
its own timing, nothing needs to divide evenly and clock drift cannot
accumulate across a transmission.

### Bug: rail auto-detection on a modulated signal

First decode attempt returned garbage, because rail detection reported a
314 Hz shift instead of 170. The detector was taking one FFT over the whole
20 s capture — 0.05 Hz bins. But the rails are keyed at 45 baud and therefore
smeared across ~90 Hz, so no single fine bin stands above the noise and "the
two strongest bins" were simply noise peaks. Fixed by averaging ~0.2 s
periodograms (~5 Hz bins) so each rail integrates into an obvious hump, plus a
sanity check that rejects a detection whose spacing is more than 30% off the
expected shift rather than silently demodulating whatever won.

This is the same lesson as the milestone-2 comb, in a different disguise:
**match the analysis bandwidth to the modulation, not to the frequency
precision you wish you had.**

## Coupling regression — and how to tell it apart from a firmware fault

Partway through, the 28 MHz signal vanished from the SDR entirely: no carrier,
not even during the ~2 s idle-mark gaps, peaks wandering randomly at noise
level. Serial said the firmware was healthy (stream advancing, `miss=0`), but
that only proves the CPU is running, not that RF is leaving the pin.

The discriminator was the **`FBIT − f` image at 51.9 MHz**, which was still
there at 25.0 dB SNR and frequency-stable to a hertz. That splits the two
hypotheses cleanly:

| | fundamental 28.1 MHz | image 51.9 MHz |
|---|---|---|
| milestone 1 | 32.8 dB | 33.6 dB |
| after regression | absent (~0 dB) | 25.0 dB |

RF is unambiguously being generated and radiated — the 28 MHz *coupling path*
lost ~30 dB while the 52 MHz path lost only ~8 dB. A strongly frequency-
selective change like that is a physical one: something connected to or moved
near the receiver's antenna port. A short whip is a far worse match at 28 MHz
than at 52 MHz, so plugging one in can easily cost 20–30 dB at 10 m while
barely touching 6 m.

Milestone 3 was verified through the image, which carries the identical
bitstream — spectrally inverted, since `FBIT − f` maps the higher rail to the
lower one. The decoder's polarity search picked `inverted` on its own, which is
a nice independent confirmation that the signal really is the image and not
something else.

**When a signal disappears, check a harmonic or image before suspecting the
firmware.** It separates "not transmitting" from "not coupling" in one capture.

## Session 2: signal returned stronger, and a 120 Hz comb turned up

After the bench was rearranged the 28 MHz path came back at **41.8 dB SNR**,
better than the 32.8 dB of milestone 1. Firmware unchanged and healthy
(`miss=0` over 28 M interrupts, 45.44–45.49 baud, 927 repeats).

### Decoder bug: two-peak rail detection fails on real traffic

Rail detection reported a 127 Hz shift instead of 170 and produced garbage. It
was finding the mark rail correctly and then taking the *second strongest
peak* as space — but the beacon is deliberately mark-heavy (an all-mark LTRS
preamble plus ~2 s of idle mark per repeat), so space sits ~6 dB below mark in
an averaged periodogram and loses to noise humps.

Fixed by not searching for two independent peaks at all: take the strongest
line as one rail and let the *known* 170.02 Hz shift place the other, deciding
only which side it falls on by comparing band power at ±shift. The shift is a
design constant measured to 0.12 Hz — rediscovering it from noisy data was
throwing away information we already had.

### Decoder addition: sampling-instant scan

The decoder now scans the sampling instant over ±0.3 bit and picks the offset
that maximises the **eye opening** (mean |soft| at the data-bit instants).
That metric does not depend on the decode being correct, so it cannot talk
itself into a wrong answer the way "pick whatever decodes to the most
plausible text" would. On a clean path it selects +0.02 bit, i.e. essentially
zero — which is the check that the framing maths is right.

### 120 Hz mains comb on the 10 m path — visible, but NOT the cause of errors

**Correction.** This section originally blamed the bit errors on the hum. That
was wrong. The errors came from the broken rail detection above: with space
placed 43 Hz off (mark−127 instead of mark−170), the mistuned matched filter
both produced the errors *and* skewed the apparent best sampling instant to
+0.16 bit, which looked like corroborating evidence. With the rails placed
correctly the offset lands at −0.02 bit and a 45 s capture decodes **177 frames,
0 bad, seven consecutive perfect copies, zero error markers** — with the comb
still fully present. The hum is real and clearly visible on a waterfall, but it
is not currently costing any accuracy.

Kept below because the measurement is still worth having.

The 28 MHz signal carries a comb of sidebands at exact multiples of ~120 Hz
(2 × 60 Hz mains) centred on the mark rail:

| offset from mark | level below mark |
|---|---|
| ±119.97 Hz | **1.6 dB** |
| ±239.96 Hz | 5.7 dB |
| ±359.94 Hz | 11.5 dB |

Sidebands only 1.6 dB down is enormous, and the mark rail's −120 Hz component
does land 50 Hz from the space rail's centre, inside the 45 Hz matched filter.
That is a real hazard — it just is not, in fact, what was breaking the decode.

The genuinely useful lesson from chasing it is about the *failure mode*: a
single flipped bit turns SPACE (00100) or E (00001) into code 0, which is NULL
and **vanishes silently** rather than decoding as a wrong letter. So
`DE KD9PRC TEST` reads as `DEKD9PRC TEST` and looks like a clean decode with a
typo, not like corruption. The decoder now prints `_` for any undefined code so
this cannot hide.

The same comb is present on the 51.9 MHz image at only **−18 dB**, and that
path decodes 100% clean. Since a clock modulation would give the image a
*larger* deviation than the fundamental (image deviation is 0.649·Δ vs
0.351·Δ for the fundamental) and an amplitude modulation would affect both
equally, neither explains the fundamental being far worse. That points at the
coupling path rather than the transmitter: the 28 MHz path is now most likely
conducted, through shared USB power/ground wiring that also carries the mains
ripple, while 52 MHz couples by radiation.

Worth chasing with a different USB supply for the D1 Mini, or separating its
power from the receiver's. It is not a firmware fault — the modulator output
is identical on both paths.

## Why the signal is invisible on a normal waterfall (RBW)

This one cost real confusion, so it is worth stating plainly: **a 33 dB SNR
measurement does not mean the signal is visible on a waterfall.** SNR here is
per FFT bin, and a carrier puts all its power in *one* bin while noise power
scales with bin width. Widen the resolution bandwidth and the SNR goes away
one-for-one:

    SNR(B) = 33 dB - 10*log10(B / 0.5 Hz)

| RBW | SNR | |
|---|---|---|
| 0.5 Hz | 33 dB | what `sdr_measure.py` uses (2 s chunks) |
| 7.6 Hz | 21 dB | 250 kS/s with a 32768-point FFT |
| 62.5 Hz | 12 dB | 2.048 MS/s with a 32768-point FFT |
| 500 Hz | 3 dB | 2.048 MS/s, 4096-point FFT |
| 1 kHz | 0 dB | invisible |

`rtl_tcp` defaults to 2.048 MS/s, and most clients default to a 2048–4096 point
FFT. That is 500–1000 Hz per bin, which buries this signal exactly at the noise
floor. Nothing is wrong with the transmitter; the signal is simply narrower
than the display's resolution.

To see it: drop the client sample rate to ~250 kHz and raise the FFT size.
And **do not centre the receiver on the signal** — the RTL-SDR is zero-IF, so
there is a DC spike sitting precisely at the tuned centre frequency. Centre
40–60 kHz away and look off to the side. `sdr_measure.py` does this
automatically via `--offset`.

### `env:finder` — the keyed-carrier build

Because a steady narrow line is easy to miss and a blinking one is not, there
is a second build (`./sync.sh upload finder`) that keys the carrier fully on
and off on a 20 s cycle:

    5 s at 28.100001 MHz -> 5 s off -> 5 s at 28.104996 MHz -> 5 s off

"Off" is a buffer of all zeros: no transitions on the pin means no RF at all,
and it reuses the existing tone-table machinery rather than stopping I2S.
Two frequencies 5 kHz apart so it shows up whether the display is zoomed in on
28.100 or looking wider, and neither lands on a DC spike at 28.100. Slot timing
is counted in emitted words like everything else, so it is 5.000 s exactly.

## Milestone 4 — DS18B20 telemetry (firmware done, sensor not responding yet)

Sensor changed from the planned DHT22 to a **DS18B20 1-Wire on D3 = GPIO0**, so
the frame carries temperature only — there is no humidity to report.

### Frame format, and why it is not the one in the brief

    DE KD9PRC T 23.4C SEQ 0042 CK 37

The brief asked for `DE KD9PRC T=23.4C H=51% #0042`. Three forced changes:

- **No `=` and no `%` exist in ITA2.** Neither character is in the Baudot
  figures set at all, so they cannot be transmitted.
- **No humidity** from a DS18B20.
- `#` was avoided deliberately — see the table note below.

The frame uses only letters, digits, space, `.` and `-`. Every one of those is
identical between the US TTY and international ITA2 figure tables, so no
receiver can disagree about them. Callsign appears in every frame as required.

The trailing `CK nn` is the sum of the preceding characters mod 100. Telemetry
needs it in a way that `DE KD9PRC TEST` did not: a single flipped bit turns
`23.4C` into a *plausible wrong temperature*, which is worse than obvious
garbage because nothing looks amiss. Each frame is also sent twice.

### Bug found while writing this: three FIGURES codes disagreed with fldigi

The figures table had code 9 as `$`, 17 as `"` and 20 as `#`. The US TTY layout
that fldigi implements has 9 as a non-printing WRU control, 17 as `+` and 20 as
`$`. Since the transmitter and my decoder shared the same wrong table, they
agreed with each other perfectly and would have disagreed with fldigi on
exactly those three characters — the one thing the milestone is meant to prove.
Fixed in both, and `tools/check_ita2.py` still passes.

### Transmit cycle

Every 3 minutes: read the sensor, build the frame, start I2S, send it twice,
stop I2S. Between frames the serialiser is genuinely stopped and GPIO3 is
parked as an input, so nothing is radiated — not a silence buffer.

Stopping also matters for the sensor: 1-Wire needs microsecond timing, and the
EOF interrupt fires at 2.7–6.1 kHz while transmitting. Reading with the
transmitter halted sidesteps the conflict entirely rather than trying to make
the two coexist.

Measured: 44 codes, 690 half-bits, 7.59 s per repeat, `miss=0`.

### GPIO0 is a working but awkward choice

D3 is GPIO0, the boot-mode strap: it must be HIGH at reset or the chip enters
the flash bootloader. 1-Wire idles high through its pull-up and the D1 mini
already carries 10k on this pin, so booting is unaffected in normal operation —
but any sensor or wiring fault that holds the line low will stop the board
booting at all, which presents as a dead board rather than a dead sensor.
D2 (GPIO4) has no such role and would be the safer pin. `DS18B20_PIN` is a
build flag so moving it needs no source edit.

### Parasitic power: comms fine, conversions fail

After a loose wire was fixed the sensor enumerated cleanly:

    presence pulse: YES
    device 1 ROM: 28 77 56 2D 05 00 00 D2  (DS18B20, romcrc ok)
    power: PARASITIC

…and immediately produced `T 85.0C`, which is **not** a temperature. The
scratchpad said why:

    scratchpad: 50 05 4B 46 7F FF 0C 10 1C
                ^^^^^ raw 0x0550 = +85.0 C, the power-on reset value
                      ^^^^^ TH/TL alarms at factory defaults 75/70
                            ^^ config 0x7F = 12-bit, factory default

Every byte is at its power-on default and the CRC is valid. So 1-Wire
communication is perfect and the **conversion never runs** — the classic
symptom of parasitic power not sourcing the ~1.5 mA a conversion draws, when
idle comms need only microamps.

**This is the nastiest failure mode in the whole project**, because 0x0550
decodes to a perfectly plausible +85.0 °C. Nothing looks broken. A beacon would
happily transmit "85.0C" forever, with a valid checksum over it, and the
checksum would be *correct* — it protects the link, not the sensor. So the
firmware now treats an exact 0x0550 as suspect, retries once, and reports
`T ERR` rather than inventing a reading.

### The serial monitor was breaking the sensor (GPIO0 + DTR)

The best gotcha in the project. Six different conversion strategies — strong
pull-up vs resistor-only, `delay()` vs a non-yielding busy wait, 12-bit vs
9-bit — all failed *identically* with raw 0x0550. Identical failure across
strategies is itself the clue: it rules out timing, drive strength and
conversion time in one shot, because those are exactly what differed.

Two further facts pointed at the real cause:

- A config write of 0x1F read back as 0x7F. A scratchpad write is SRAM-only and
  needs almost no power, so failing *that* means nothing was being retained.
- The ROM search succeeded on one boot and failed on the next, same firmware.

That is a part which is brown-out resetting continuously: every read finds it
freshly powered-on, which is why the scratchpad was byte-identical every time.

The cause is the pin. **D3 is GPIO0, and GPIO0 carries the auto-reset
transistor driven by the USB-serial DTR line.** Opening the port with
`stty`+`cat` asserts DTR for the whole session and leaks current away from a
parasitically-powered device that survives on microamps. Reading with DTR and
RTS deasserted (`tools/serial_read.py`, which pulses RTS for reset and then
leaves both idle) changes the picture immediately:

    config write 0x1F     ignored -> sticks (reads back 1F)
    COUNT REMAIN byte     0C (reset) -> 01  (a conversion actually ran)
    temperature           0550 (never converted) -> 07FF

This is also why it worked under ESPHome: that runs over WiFi with nothing
attached to the serial port. The difference was never the 1-Wire code.

**Consequence for this project: reading telemetry over serial and running a
parasitic sensor on GPIO0 are mutually exclusive.** Use `serial_read.py`, or
better, move the sensor off GPIO0 — `DS18B20_PIN` is a build flag and D2/GPIO4
has neither the boot-strap role nor the auto-reset transistor.

### Still under-powered: readings rail at +127.94 C

With DTR idle the conversion runs but returns 0x07FF — the maximum the
temperature register can represent, and 0x07F8 at 9-bit (the same value with
the resolution bits masked). An ADC that rails is one whose supply sags during
the measurement, so the parasitic supply is still marginal, just no longer
hopeless.

Fixes, best first:

1. **Give it external power** — VDD (pin 3) to 3V3 instead of GND. One wire,
   and it removes the entire failure class. No firmware change needed: the
   power mode is re-probed on every read, so it adapts by itself. **This is
   what fixed it.** Keep the pull-up on DQ — it is required in every mode,
   parasitic or not, because 1-Wire is open-drain and the resistor is the only
   thing that returns the line high. With external power its value stops
   mattering much, since it only carries signalling and not the chip's supply.
2. If it must stay parasitic: VDD *must* be tied to GND (not floating), and a
   4.7 kΩ pull-up from DQ to 3V3 is required — the D1 mini's onboard 10 kΩ on
   GPIO0 can only source ~0.33 mA, well under what a conversion needs.
3. Marginal-current fallback: drop to 9-bit resolution (config 0x1F), which
   converts in ~94 ms instead of 750 ms and needs far less charge — at the cost
   of 0.5 °C steps.

### Milestone 4 result — real telemetry, over the air, decoded

With VDD on 3V3 the sensor reads 19.56 °C identically across three consecutive
boots, `power: external VDD`, and a 9-bit config write sticks. Captured off the
air and decoded:

    decoded:   DE KD9PRC T 19.6C SEQ 0000 CK 08
    beacon:    DE KD9PRC T 19.6C SEQ 0000 CK 08
    frames:    82 good / 0 bad (100.0% clean), sampling offset +0.02 bit

Independently verified end to end:

    scratchpad 39 01 -> raw 0x0139 = 313/16 = 19.5625 C -> 19.6 C
    checksum: sum("DE KD9PRC T 19.6C SEQ 0000") = 1508, mod 100 = 08  MATCH

Frame is 49 codes, 765 half-bits, 8.42 s, sent twice every 3 minutes.

### Decoder needed a squelch once the beacon went intermittent

The first successful telemetry decode reported "68.3% clean" and printed pages
of garbage after the real text. Nothing was wrong: the beacon transmits ~17 s
out of every 180, so most of the capture is silence, and the framer happily
finds "characters" in noise — enough of them pass the stop-bit check to look
like a decode. `--squelch` now rejects frames whose tones fall below a fraction
of the 90th-percentile signal level, which is scale-free so there is no
absolute threshold to tune. Same capture then reads 82 good / 0 bad.

Worth remembering generally: **a framing decoder run over noise does not
produce silence, it produces confident nonsense.**

## Continuous receive logging (for antenna and range work)

`tools/rx_logger.py` streams from the SDR and logs every decoded frame to
SQLite (`data/rx.db`) plus a CSV mirror (`data/rx.csv`).
`tools/run_logger.sh` supervises it and restarts on any exit.

    setsid nohup ./tools/run_logger.sh </dev/null >/dev/null 2>&1 &
    tail -f data/logger.out
    python3 tools/rx_stats.py --since 60 --bucket 5

Per frame: UTC timestamp, full sentence, soft-decision SNR, rail SNR, parsed
seq and temperature, measured mark frequency and shift, sampling offset,
polarity — and **`checksum_ok`, which is the column that matters**. "Frames
heard" and "frames heard intact" diverge quickly at range, and a frame whose
checksum fails is one whose temperature you cannot trust.

A `windows` table records every processed window even when nothing decodes, so
a gap in the frame log is unambiguous: transmitter off, or receiver deaf.

### It streams rather than taking repeated captures

The beacon transmits ~17 s in every 180. A capture-then-process loop spends its
processing time deaf and would miss transmissions outright, so rtl_sdr runs
continuously into a pipe and IQ is mixed and decimated as it arrives. Windows
of 50 s step by 25 s; the 25 s overlap exceeds one whole transmission, so every
transmission lands complete in at least one window.

### Two things had to be fixed before it was usable

**The decoder was slower than real time.** Hunting edges and sampling bits one
at a time in Python took 31 s to process 24.7 s of capture, and the offset ×
polarity search runs the decoder dozens of times per window. Vectorising edge
detection and evaluating every candidate frame with array gathers — leaving
only the inherently sequential "skip past the character just accepted" as a
loop — plus a coarse-then-fine offset search took it to ~4 s per 50 s window.

**The squelch did nothing when there was no signal.** It was computed as a
fraction of the window's own 90th-percentile level, which in a signal-free
window is simply the noise. So the framer decoded the silence between
transmissions and produced pages of confident nonsense at a plausible-looking
"17 dB". Two gates fixed it: require `find_rails` to actually find a rail
before emitting anything, and require each line to either verify by checksum or
contain a recognisable token (`KD9PRC`, `SEQ`, …). The noise reference for SNR
also moved from the 10th percentile to the median, because |soft| in noise has
a long tail that was flattering everything.

Neighbouring overlapping windows still see clipped copies of a frame; those are
dropped by a minimum-length rule unless their checksum verifies.

## The dashboard clock drifted an hour into the past

Symptom: the dashboard said "47 minutes since last packet" and kept counting,
while the logger was demonstrably healthy — writing to the database that same
second, printing decoded frames to its log, service `active`. Both statements
were true at once.

The logger timestamped each window as `start_time + samples_consumed / rate`.
That is only a clock **if no sample is ever lost**. It was single-threaded, so
while it spent 2–4 s decoding a window it was not draining the pipe; rtl_sdr
filled the 64 kB pipe buffer and dropped the rest. Every dropped sample made
the derived time fall further behind real time — an hour of drift after 82
minutes of uptime. The UI was faithfully reporting a number computed wrong.

Both halves are now fixed:

- **A reader thread** drains the pipe continuously, so a decode no longer
  blackouts the input. If the decoder still falls behind, the oldest data is
  dropped against a bounded buffer and it says so, rather than silently
  accumulating.
- **Timestamps anchor to the wall clock** at the moment data is read. The
  newest sample is "now"; everything else is offset backwards from it. Drops
  can no longer corrupt time.

**A derived clock needs a guarantee behind it.** `samples / rate` looks exact
and is exact right up until something is lost, and then it degrades silently
and monotonically — the worst possible failure shape, because it stays
plausible.

### Watchdogs have to check progress, not liveness

The earlier watchdog exited if no IQ arrived for 15 s. It could not see this,
because data was arriving fine. The current one requires a *window to complete*
within 180 s, which catches a wedge anywhere in the decode path. `faulthandler`
is registered on SIGUSR1 so a future stall can be diagnosed with
`kill -USR1 <pid>` instead of guesswork.

Diagnosing this one needed py-spy (`~/.pio-venv/bin/py-spy dump --pid N`) —
worth installing before you need it.

### Timestamps were UTC in one place and local in another

`logger.out` printed UTC while `rx_stats.py` and `date` printed BST, so a live
log looked exactly one hour stale. That cost real minutes twice. The console log
now prints local time with the zone abbreviation.

## Spectral purity — read this before connecting an antenna

A 1-bit DDS has no reconstruction filter, so the images at `FBIT ± f` are not
small — they are **the same amplitude as the wanted signal**. Measured with the
carrier up (same near-field coupling, so treat absolute dB as indicative and
relative dB as approximate — the tuner's gain is not flat across this range):

| what | frequency | SNR | note |
|---|---|---|---|
| fundamental | 28 100 035 Hz | 32.8 dB | 10 m, wanted |
| `FBIT − f` image | 51 898 913 Hz | **33.6 dB** | lands in the 6 m band (50–54 MHz) |
| 2nd harmonic | 56 200 252 Hz | 10.9 dB | absent — symmetric square wave |
| 3rd harmonic | 84 298 238 Hz | 12.1 dB | absent |
| `FBIT + f` image | 108 098 973 Hz | **31.7 dB** | **aeronautical nav band** |

Both image predictions land within ~20 Hz of measurement once the calibrated
`FBIT` is used, which confirms what they are.

Two conclusions:

1. The even harmonics are gone, as expected for a 50% duty square wave, and the
   3rd is buried. The harmonics are *not* the problem.
2. **The `FBIT + f` image sits at 108.099 MHz, inside the 108–117.975 MHz
   aeronautical radionavigation band (VOR/ILS localiser), at essentially full
   strength.** On the bench at microwatts through stray coupling this is
   nothing. On any real antenna it is not acceptable, and no amount of "it's
   only a few milliwatts" makes an ILS-band spur a good idea.

So: a low-pass filter after GPIO3 is **mandatory** before this goes on an
antenna, not a nice-to-have. A simple 5th-order Chebyshev with a ~30 MHz corner
puts 50+ dB into both images. The 6 m image is at least inside an amateur
allocation; the 108 MHz one is not.
