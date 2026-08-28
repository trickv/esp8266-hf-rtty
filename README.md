# ESP8266 HF RTTY beacon

A Wemos D1 Mini transmitting 45.45 baud ITA2 RTTY telemetry on 28.100 MHz
**with no radio chip** — no oscillator, no mixer, no PA. The I2S peripheral is
clocked at 80 Mbit/s and fed from a circular DMA ring, so GPIO3 becomes a 1-bit
direct digital synthesiser: the bytes in the buffer *are* the RF waveform.

Station: KD9PRC. Receiving, decoding, logging and plotting are all included —
the RTTY demodulator is written from scratch, not fldigi.

---

## ⚠️ Read this before connecting an antenna

A 1-bit DDS has **no reconstruction filter**, so the mixing products at
`bit_clock ± signal` come out at within about a decibel of the wanted signal.
Measured on this build:

| product | frequency | level | lands in |
|---|---|---|---|
| fundamental | 28.100 MHz | 0 dB | 10 m amateur |
| `F_bit − f` | 51.899 MHz | +0.8 dB | 6 m amateur |
| 2nd/3rd harmonic | 56.2 / 84.3 MHz | absent | — |
| **`F_bit + f`** | **108.099 MHz** | **−1.1 dB** | **VOR / ILS localiser** |
| **2·`F_bit` − f** | **131.898 MHz** | **−** | **VHF airband** |

**Two of those are aviation bands.** On a bench at microwatts through stray
coupling this is nothing. On a real antenna it is not acceptable, and a
low-pass filter (~30 MHz corner) is mandatory rather than optional. Operate
under a licence you actually hold, and read `NOTES.md` § *Spectral purity*
before you key it into anything resonant.

## How it works

`f = F_bit · cycles / bits`, so a buffer holding a whole number of carrier
cycles loops seamlessly and emits a precise frequency. Mark and space are
*different-length* buffers — for one fixed length the reachable frequencies sit
on a coarse grid, and putting both RTTY rails on it 170 Hz apart would need
~59 kB per rail; separate lengths cost 5.4 kB total. Sending a bit means
repointing a DMA descriptor; the CPU never touches the pin.

Measured: shift **170.12 Hz** (standard is 170), baud **45.45394**
(0 ppm from the 22.000 ms standard bit), carrier within 0.5 Hz of prediction
after calibrating the crystal at **−13.31 ppm**.

## Layout

| | |
|---|---|
| `src/` | firmware — four build modes (telemetry, fixed-text RTTY, carrier finder, steady tones) |
| `tools/dds_search.py` | solves the buffer lengths and cycle counts |
| `tools/rtty_decode.py` | the demodulator: non-coherent FSK, asynchronous ITA2 framing |
| `tools/rx_logger.py` | continuous receive logging to SQLite + CSV |
| `tools/dashboard_server.py` | live web dashboard |
| `tools/signal_images.py` | spectrum / waterfall / decode figures |
| `NOTES.md` | **the interesting part** — every measurement, and every bug worth remembering |

Build with PlatformIO: `pio run -t upload`. `sync.sh` builds on a remote host
(paths and hostname are specific to this setup — edit them).

## Results

65.8 hours logged, 7,481 frames, 3,057 checksum-verified. Best link 58 dB SNR;
usable to ~120 ft with a quarter-wave at each end, lost at 200 ft. The crystal
wandered 15.3 ppm as the sensor swung 17.6 → 53.6 °C.

## Licence

MIT — see `LICENSE`. Derived in part from cnlohr's channel3; see
`THIRD-PARTY-NOTICES.md`.
