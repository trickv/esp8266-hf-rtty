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
| mark | 771 | 3084 | 8666 | 28 099 870.30 | 308.4 µs |
| space | 667 | 2668 | 7497 | 28 099 700.15 | 266.8 µs |

Shift = **170.148 Hz** (target 170), total 5752 B, EOF interrupt 3.2–3.7 kHz.
The pair centre sits 215 Hz below 28.100 MHz, which is irrelevant next to the
crystal offset. Exact baud timing falls out of accumulating emitted words:
80e6/32 = 2.5e6 words/s, so 50 baud is exactly 50000 words per bit and 45.45
baud is 55005.5.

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
