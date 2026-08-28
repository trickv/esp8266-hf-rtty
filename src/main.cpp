// ESP8266 HF beacon -- I2S peripheral as a 1-bit DDS on GPIO3.
//
// The I2S serialiser is clocked at 80 Mbit/s and fed from a circular SLC/DMA
// ring, so the buffer contents *are* the RF waveform.  Each buffer holds a
// whole number of carrier cycles, which is what makes the DMA wrap
// phase-continuous.  Modulation is done by repointing DMA descriptors from the
// EOF interrupt; the CPU never touches the pin.
//
// Four builds from this one source (see platformio.ini):
//   env:d1_mini -- MODE_TELEMETRY: DS18B20 frame every 3 minutes (deliverable)
//   env:rtty    -- MODE_RTTY:   fixed "DE KD9PRC TEST" loop
//   env:finder  -- MODE_FINDER: keyed carrier, for locating the signal on a
//                  waterfall when resolution bandwidth is hiding it
//   env:tones   -- MODE_TONES:  steady mark / steady space / toggle, for
//                  measuring the rails and recalibrating the crystal
//
// !! GPIO3 is the UART RX pin.  Once I2S starts, serial *input* is gone.
//    Serial output on GPIO1/TX keeps working.
//
// The I2S + SLC/DMA bring-up below is derived from cnlohr's channel3
// (MIT, (c) 2016 CNLohr) -- see THIRD-PARTY-NOTICES.md for the notice.

#include <Arduino.h>
#include <ESP8266WiFi.h>
#include <OneWire.h>  // DS18B20; included unconditionally so the LDF sees it

extern "C" {
#include <eagle_soc.h>
#include <ets_sys.h>
#include <slc_register.h>
}

#include "i2s_regs.h"

#define MODE_RTTY 0      // fixed "DE KD9PRC TEST" loop
#define MODE_FINDER 1    // keyed carrier, for finding the signal
#define MODE_TONES 2     // steady rails, for recalibration
#define MODE_TELEMETRY 3 // DS18B20 frame every 3 minutes (the deliverable)
#ifndef BEACON_MODE
#define BEACON_MODE MODE_TELEMETRY
#endif

// Telemetry and the fixed-text beacon share the rails, the ITA2 tables and the
// half-bit stream builder; only the message and the transmit cadence differ.
#define MODE_IS_RTTY_LIKE \
  (BEACON_MODE == MODE_RTTY || BEACON_MODE == MODE_TELEMETRY)

// I2S bit clock: 160 MHz PLL / CLKM_DIV(2) / BCK_DIV(1).
static const uint32_t FBIT_NOMINAL_HZ = 80000000UL;
#define WS_I2S_BCK 1
#define WS_I2S_DIV 2

// Measured against the NESDR SMArt's TCXO after warm-up.  Per board -- reflash
// env:tones and re-measure on any new unit.
static const double FBIT_CAL_HZ = 79998935.0;
#define CAL_PPM (-13.31)
#define WORDS_PER_SEC (FBIT_CAL_HZ / 32.0)  // 2 499 966.72

// One SLC descriptor carries at most 4095 B (datalen is a 12-bit field), so
// every buffer here must stay under 1023 words.  This is the constraint that
// shaped all the buffer sizing -- see tools/dds_search.py.
#define DESC_MAX_WORDS 1023

// Four descriptors gives the EOF ISR three descriptor periods of slack before
// the DMA could wrap back onto the one being rewritten.
#define NDESC 4
#define MAX_TONES 3

// ---------------------------------------------------------------------------
// Shared state (declared before the mode tables -- next_tone() reads it)
// ---------------------------------------------------------------------------

static struct sdio_queue g_desc[NDESC];
static uint32_t g_desc_words[NDESC];  // words each descriptor will emit

// Per-tone precomputed descriptor image, so the ISR only does two stores.
static uint32_t g_tone_w0[MAX_TONES];
static uint32_t g_tone_ptr[MAX_TONES];
static uint32_t g_tone_words[MAX_TONES];

static volatile uint8_t g_cur_tone = 0;
static volatile uint32_t g_eof_count = 0;
static volatile uint32_t g_step_count = 0;
static volatile uint32_t g_desc_miss = 0;
static uint32_t g_word_acc = 0;

// ---------------------------------------------------------------------------
// The two FSK rails (shared by MODE_RTTY and MODE_TONES)
// ---------------------------------------------------------------------------

#if BEACON_MODE != MODE_FINDER

// Solved against the calibrated clock (tools/dds_search.py).  The rails have
// *different lengths* on purpose: for one fixed length the reachable
// frequencies sit on a (FBIT/32)/W grid, and putting both rails on the same
// grid 170 Hz apart would need ~59 kB per rail.
// Measured: mark 28 100 116.56, space 28 099 946.44, shift 170.120 Hz.
#define MARK_WORDS 408
#define MARK_CYCLES 4586
#define MARK_HZ 28100116.11

#define SPACE_WORDS 937
#define SPACE_CYCLES 10532
#define SPACE_HZ 28099946.09

#define SHIFT_HZ (MARK_HZ - SPACE_HZ)  // 170.023

enum ToneIdx : uint8_t { TONE_SPACE = 0, TONE_MARK = 1 };

static uint32_t g_mark[MARK_WORDS];
static uint32_t g_space[SPACE_WORDS];

#endif

// ---------------------------------------------------------------------------
// Mode-specific modulators
// ---------------------------------------------------------------------------

#if MODE_IS_RTTY_LIKE

#define BEACON_TEXT "DE KD9PRC TEST"

// RTTY character framing is 7.5 bit times (1 start + 5 data + 1.5 stop), so
// the timebase is the *half* bit, not the bit.  27500 words = 11.00015 ms,
// giving 45.45394 baud -- 0 ppm from the 22.000 ms standard bit, and a
// character lands on exactly 165.00 ms.
#define HALFBIT_WORDS 27500u
#define ACC_THRESHOLD HALFBIT_WORDS

#if BEACON_MODE == MODE_TELEMETRY
// Telemetry stops the transmitter between frames, so the tail only has to
// separate the two repeats of one frame.
#define IDLE_HALFBITS 30
#define STREAM_MAX 1536  // the telemetry message is ~50 codes = ~750 half-bits
#else
#define IDLE_HALFBITS 180  // ~2 s of mark between repeats
#define STREAM_MAX 1024
#endif

// ITA2 / Baudot, indexed by the 5-bit code assembled with the
// FIRST-TRANSMITTED bit as the LSB.  Writing the table this way (rather than
// as "A = 00011" strings, whose bit order is ambiguous in every reference)
// means the transmitter just shifts the index out LSB-first with no
// reinterpretation step to get wrong.
static const char kLetters[32] = {
    0,    'E', '\n', 'A', ' ', 'S', 'I', 'U',
    '\r', 'D', 'R',  'J', 'N', 'F', 'C', 'K',
    'T',  'Z', 'L',  'W', 'H', 'Y', 'P', 'Q',
    'O',  'B', 'G',  0,   'M', 'X', 'V', 0};
// US TTY layout, matching fldigi's table exactly.  Three slots differ between
// this and "international" ITA2 and they were wrong here before: code 9 is a
// non-printing WRU control (not '$'), code 17 is '+' (not '"'), and code 20 is
// '$' (not '#').  Getting these wrong would decode fine against our own
// receiver and disagree with fldigi -- which is precisely the interop that
// matters.  The beacon text avoids all three regardless.
static const char kFigures[32] = {
    0,    '3', '\n', '-',  ' ', '\'', '8', '7',
    '\r', 0,   '4',  '\a', ',', '!',  ':', '(',
    '5',  '+', ')',  '2',  '$', '6',  '0', '1',
    '9',  '?', '&',  0,    '.', '/',  ';', 0};
#define ITA2_FIGS 27
#define ITA2_LTRS 31
#define ITA2_CR 8
#define ITA2_LF 2
#define ITA2_SPACE 4

// The whole repeating transmission, precomputed one entry per half-bit, so
// the ISR is a table lookup and nothing more.
static uint8_t g_stream[STREAM_MAX];
static uint16_t g_stream_len = 0;
static volatile uint16_t g_pos = 0;
static volatile uint32_t g_reps = 0;

static inline uint8_t next_tone() {
  uint8_t t = g_stream[g_pos];
  if (++g_pos >= g_stream_len) {
    g_pos = 0;
    g_reps++;
  }
  return t;
}

static void push_hb(uint8_t tone, int n) {
  while (n-- > 0 && g_stream_len < STREAM_MAX) g_stream[g_stream_len++] = tone;
}

// One ITA2 character: start bit (space), 5 data bits LSB-first, 1.5 stop
// bits (mark).
static void push_char(uint8_t code) {
  push_hb(TONE_SPACE, 2);
  for (int b = 0; b < 5; b++)
    push_hb(((code >> b) & 1) ? TONE_MARK : TONE_SPACE, 2);
  push_hb(TONE_MARK, 3);
}

static int lookup(char ch, const char *table) {
  for (int i = 0; i < 32; i++)
    if (table[i] == ch) return i;
  return -1;
}

static int build_stream(const char *msg) {
  g_stream_len = 0;
  int chars = 0;
  bool figs = false;

  // Preamble of LTRS gives the receiver something to sync on and forces a
  // known shift state.
  for (int i = 0; i < 6; i++) {
    push_char(ITA2_LTRS);
    chars++;
  }

  for (const char *p = msg; *p; p++) {
    char ch = *p;
    if (ch >= 'a' && ch <= 'z') ch -= 32;

    if (ch == ' ') {  // space exists in both shifts -- never shift for it
      push_char(ITA2_SPACE);
      chars++;
      continue;
    }
    int idx = lookup(ch, kLetters);
    bool want_figs = false;
    if (idx < 0) {
      idx = lookup(ch, kFigures);
      want_figs = true;
    }
    if (idx < 0) continue;  // not representable in ITA2, skip

    if (want_figs != figs) {
      push_char(want_figs ? ITA2_FIGS : ITA2_LTRS);
      chars++;
      figs = want_figs;
    }
    push_char((uint8_t)idx);
    chars++;
  }

  if (figs) {
    push_char(ITA2_LTRS);
    chars++;
  }
  push_char(ITA2_CR);
  push_char(ITA2_LF);
  chars += 2;

  push_hb(TONE_MARK, IDLE_HALFBITS);  // idle mark between repeats
  return chars;
}

#if BEACON_MODE == MODE_TELEMETRY

// DS18B20 on D3.  On a WeMos D1 mini D3 is GPIO0, which is also the boot-mode
// strap: it must be HIGH at reset or the chip enters the flash bootloader.
// 1-Wire is open-drain and idles high through its pull-up (the D1 mini already
// carries 10k on this pin), so normal booting is unaffected -- but a sensor or
// wiring fault that holds the line low will stop the board booting at all.
// Overridable so the sensor can be moved without editing source:
//   pio run -e d1_mini -t upload --project-option="build_flags=-DDS18B20_PIN=4"
// D1 mini pin map: D1=GPIO5 D2=GPIO4 D3=GPIO0 D4=GPIO2 D5=GPIO14 D6=GPIO12
#ifndef DS18B20_PIN
#define DS18B20_PIN 0  // D3
#endif
// Overridable: 3 minutes is right for a deployed beacon, but far too slow when
// comparing antennas -- each data point costs 3 minutes of standing still.
//   pio run -t upload --project-option="build_flags=-DBEACON_MODE=3 \
//                                       -DTX_INTERVAL_MS=30000"
#ifndef TX_INTERVAL_MS
#define TX_INTERVAL_MS 180000u  // 3 minutes
#endif
#define FRAME_REPEATS 2         // each frame twice; cheap insurance vs the hum

static OneWire g_ds(DS18B20_PIN);
static uint32_t g_seq = 0;
// -1 unknown (no sensor answered), 0 external VDD, 1 parasitic.  Tri-state so
// a failed read cannot be reported as "external", which would look like a
// wiring fact rather than the absence of one.
static int8_t g_ds_power = -1;

#define TEMP_INVALID INT16_MIN

// One-time bus survey.  "T ERR" alone cannot distinguish an absent sensor from
// a miswired one from a bad CRC, so say which it is.
static void ds18b20_diagnose() {
  Serial.printf("DS18B20 bus scan on GPIO%d (D3):\n", DS18B20_PIN);
  uint8_t present = g_ds.reset();
  Serial.printf("  presence pulse: %s\n",
                present ? "YES"
                        : "NO -- nothing responding (check wiring/pull-up)");

  g_ds.reset_search();
  uint8_t rom[8];
  int n = 0;
  while (g_ds.search(rom)) {
    n++;
    Serial.printf("  device %d ROM:", n);
    for (int i = 0; i < 8; i++) Serial.printf(" %02X", rom[i]);
    const char *fam = rom[0] == 0x28   ? "DS18B20"
                      : rom[0] == 0x10 ? "DS18S20"
                      : rom[0] == 0x22 ? "DS1822"
                                       : "unknown family";
    Serial.printf("  (%s, romcrc %s)\n", fam,
                  OneWire::crc8(rom, 7) == rom[7] ? "ok" : "BAD");
  }
  if (!n) Serial.printf("  no devices enumerated\n");

  if (present) {
    // READ POWER SUPPLY: a device on parasitic power answers with a 0 bit.
    g_ds.reset();
    g_ds.skip();
    g_ds.write(0xB4);
    g_ds_power = (g_ds.read_bit() == 0) ? 1 : 0;
    Serial.printf("  power: %s\n",
                  g_ds_power == 1 ? "PARASITIC (needs a 4.7k pull-up; VDD must "
                                    "be tied to GND, not left floating)"
                                  : "external VDD");
  }
}

static uint8_t g_ds_raw[9];  // last scratchpad, for the serial log

// Busy-wait that never yields to the SDK.  delay() hands control back to the
// scheduler, which is precisely the window in which a parasitically-powered
// part is running off stored charge -- worth being able to rule in or out.
static void busy_wait_ms(uint32_t ms) {
  uint32_t t0 = micros();
  while (micros() - t0 < ms * 1000UL) ESP.wdtFeed();
}

// One CONVERT T + READ SCRATCHPAD with the knobs exposed.
static bool ds18b20_try(bool strong, uint32_t wait_ms, bool busy,
                        int16_t *raw_out, uint8_t *sp) {
  if (!g_ds.reset()) return false;
  g_ds.skip();
  g_ds.write(0x44, strong ? 1 : 0);  // CONVERT T
  if (busy)
    busy_wait_ms(wait_ms);
  else
    delay(wait_ms);
  if (!g_ds.reset()) return false;
  g_ds.skip();
  g_ds.write(0xBE);  // READ SCRATCHPAD
  for (int i = 0; i < 9; i++) sp[i] = g_ds.read();
  if (OneWire::crc8(sp, 8) != sp[8]) return false;
  *raw_out = (int16_t)(((uint16_t)sp[1] << 8) | sp[0]);
  return true;
}

// Resolution lives in the config byte; it takes effect immediately, no need to
// COPY SCRATCHPAD into EEPROM.  0x7F = 12-bit/750 ms, 0x1F = 9-bit/94 ms.
static void ds18b20_set_config(uint8_t cfg) {
  if (!g_ds.reset()) return;
  g_ds.skip();
  g_ds.write(0x4E);  // WRITE SCRATCHPAD
  g_ds.write(0x4B);  // TH (factory default)
  g_ds.write(0x46);  // TL (factory default)
  g_ds.write(cfg);
}

// ESPHome drives this same sensor fine on this same board, so if our
// conversions fail the fault is in how we ask, not in the wiring.  Rather than
// guess which difference matters, try them all once at boot and print what
// each one returns.  0x0550 means the conversion never ran.
static void ds18b20_strategy_test() {
  struct Strategy {
    const char *name;
    bool strong;
    uint32_t wait_ms;
    bool busy;
    uint8_t cfg;
  };
  static const Strategy kStrats[] = {
      {"strong pullup + delay()   ", true, 800, false, 0x7F},
      {"resistor only + delay()   ", false, 800, false, 0x7F},  // ESPHome-like
      {"strong pullup + busy wait ", true, 800, true, 0x7F},
      {"resistor only + busy wait ", false, 800, true, 0x7F},
      {"9-bit, strong + delay()   ", true, 200, false, 0x1F},
      {"9-bit, resistor + delay() ", false, 200, false, 0x1F},
  };
  Serial.printf("DS18B20 conversion strategy test:\n");
  uint8_t cur_cfg = 0xFF;
  for (const Strategy &s : kStrats) {
    if (s.cfg != cur_cfg) {
      ds18b20_set_config(s.cfg);
      cur_cfg = s.cfg;
    }
    int16_t raw = 0;
    uint8_t sp[9];
    bool ok = ds18b20_try(s.strong, s.wait_ms, s.busy, &raw, sp);
    Serial.printf("  %s ", s.name);
    if (!ok) {
      Serial.printf("FAILED (no presence or bad CRC)\n");
      continue;
    }
    Serial.printf("raw=%04X %6.2f C  %s  sp:", (uint16_t)raw, raw / 16.0,
                  raw == 0x0550 ? "<- reset value, no conversion" : "OK");
    for (int i = 0; i < 9; i++) Serial.printf(" %02X", sp[i]);
    Serial.printf("\n");
  }
  ds18b20_set_config(0x7F);  // leave it back at 12-bit
}

// One conversion plus scratchpad read.  False on no-presence or bad CRC.
static bool ds18b20_convert(int16_t *raw_out) {
  g_ds_power = -1;                  // forget last time's answer
  if (!g_ds.reset()) return false;  // no presence pulse: nothing there

  // Ask the power mode on every read rather than trusting the boot-time probe.
  // That probe only runs if a sensor answered at boot, so a sensor plugged in
  // (or fixed) afterwards would keep the cached "external" answer and every
  // parasitic conversion would quietly fail -- the bus must be driven hard for
  // the whole conversion or the part browns out mid-measurement.
  g_ds.skip();
  g_ds.write(0xB4);  // READ POWER SUPPLY: parasitic devices answer with a 0
  g_ds_power = (g_ds.read_bit() == 0) ? 1 : 0;

  if (!g_ds.reset()) return false;
  g_ds.skip();  // SKIP ROM -- single device on bus
  // The second argument holds the line high for the conversion, which is what
  // supplies a parasitically-powered part.
  g_ds.write(0x44, g_ds_power == 1 ? 1 : 0);  // CONVERT T
  delay(800);                                 // 12-bit conversion is 750 ms max
  if (!g_ds.reset()) return false;
  g_ds.skip();
  g_ds.write(0xBE);  // READ SCRATCHPAD
  for (int i = 0; i < 9; i++) g_ds_raw[i] = g_ds.read();
  // Reject a bad read rather than transmit a plausible wrong number.
  if (OneWire::crc8(g_ds_raw, 8) != g_ds_raw[8]) return false;
  *raw_out = (int16_t)(((uint16_t)g_ds_raw[1] << 8) | g_ds_raw[0]);  // 1/16 C
  return true;
}

// The scratchpad powers up holding 0x0550, which decodes as a perfectly
// plausible +85.0 C.  So a conversion that never ran does not look like a
// failure -- it looks like a warm day.  On parasitic power that is the classic
// symptom of the bus not sourcing the ~1.5 mA a conversion needs.
#define DS_POR_RAW 0x0550

// Temperature in tenths of a degree C, or TEMP_INVALID.
static int16_t ds18b20_read_tenths() {
  int16_t raw;
  if (!ds18b20_convert(&raw)) return TEMP_INVALID;
  if (raw == DS_POR_RAW) {
    // Retry once: the first conversion after power-up legitimately can fail.
    if (!ds18b20_convert(&raw)) return TEMP_INVALID;
    // Still the reset value -- report an error rather than invent a reading.
    if (raw == DS_POR_RAW) return TEMP_INVALID;
  }
  int32_t t10 = (int32_t)raw * 10;
  return (int16_t)(t10 >= 0 ? (t10 + 8) / 16 : (t10 - 8) / 16);
}

// ITA2 has no '=' and no '%', so the brief's "T=23.4C H=51%" cannot be sent
// literally -- and a DS18B20 has no humidity to report anyway.  Restricting
// the frame to letters, digits, space, '.' and '-' also keeps every character
// identical between the US TTY and international ITA2 figure tables, so fldigi
// cannot disagree with us about any of it.
//
// The trailing checksum is what makes a corrupted reading detectable: a single
// flipped bit turns "23.4C" into a plausible wrong temperature, which is worse
// than obvious garbage.
static void format_message(char *out, size_t n) {
  int16_t t10 = ds18b20_read_tenths();
  char body[80];
  unsigned seq = (unsigned)(g_seq % 10000);
  if (t10 == TEMP_INVALID) {
    snprintf(body, sizeof body, "DE KD9PRC T ERR SEQ %04u", seq);
  } else {
    int a = t10 < 0 ? -t10 : t10;
    snprintf(body, sizeof body, "DE KD9PRC T %s%d.%dC SEQ %04u",
             t10 < 0 ? "-" : "", a / 10, a % 10, seq);
  }
  unsigned sum = 0;
  for (const char *p = body; *p; p++) sum += (unsigned char)*p;
  snprintf(out, n, "%s CK %02u", body, sum % 100);
}

#endif  // MODE_TELEMETRY

#elif BEACON_MODE == MODE_FINDER

// Keyed carrier for finding the signal on a waterfall.  A steady narrow line
// is easy to miss; a blinking one is not.  Two frequencies 5 kHz apart so it
// shows up whether the display is zoomed in on 28.100 or looking wider, and
// neither sits on the receiver's DC spike if it is centred on 28.100 MHz.
#define F1_WORDS 533
#define F1_CYCLES 5991
#define F1_HZ 28100001.15

#define F2_WORDS 987
#define F2_CYCLES 11096
#define F2_HZ 28104995.65

#define SILENCE_WORDS 533  // all zeros -> pin sits at DC -> no RF at all

enum ToneIdx : uint8_t { TONE_F1 = 0, TONE_F2 = 1, TONE_SILENCE = 2 };

static uint32_t g_f1[F1_WORDS];
static uint32_t g_f2[F2_WORDS];
static uint32_t g_silence[SILENCE_WORDS];

#define SLOT_WORDS 12499834u  // 5 s
#define ACC_THRESHOLD SLOT_WORDS

static const uint8_t kSlotTone[4] = {TONE_F1, TONE_SILENCE, TONE_F2,
                                     TONE_SILENCE};
static const char *kSlotName[4] = {"ON 28.100", "off", "ON 28.105", "off"};
static volatile uint8_t g_slot = 0;

static inline uint8_t next_tone() {
  g_slot = (g_slot + 1) & 3;
  return kSlotTone[g_slot];
}

#else  // MODE_TONES

// Steady rails for measurement.  Toggling every bit puts both rails up at once
// but its spectrum is a 25 Hz comb and the rails cannot be measured through it.
#define BAUD_WORDS_PER_BIT 49999u  // 50 baud
#define ACC_THRESHOLD BAUD_WORDS_PER_BIT

enum Phase : uint8_t { PH_MARK = 0, PH_SPACE = 1, PH_TOGGLE = 2 };
static const char *kPhaseName[] = {"steady-mark", "steady-space", "toggle"};
#define PHASE_BITS 500  // 10 s

static volatile uint8_t g_phase = PH_MARK;
static uint32_t g_phase_bits = 0;

static inline uint8_t next_tone() {
  if (++g_phase_bits >= PHASE_BITS) {
    g_phase_bits = 0;
    g_phase = (g_phase + 1) % 3;
  }
  switch (g_phase) {
    case PH_MARK:
      return TONE_MARK;
    case PH_SPACE:
      return TONE_SPACE;
    default:
      return g_cur_tone ^ 1;
  }
}

#endif

// ---------------------------------------------------------------------------
// DDS table generation
// ---------------------------------------------------------------------------

// Settled by measurement in milestone 1: the MSB of each DMA word leaves the
// shifter first.  Note that halfword-swapped ordering *also* produces a
// carrier, only 2.4 dB down, so "I see a carrier" does not confirm this.
static inline uint8_t bitpos_msb_first(uint32_t r) { return 31 - r; }

// Fill `buf` with a 50% duty square wave holding exactly `cycles` periods
// across words*32 bits.  Emitted frequency is FBIT * cycles / (words*32).
static void dds_build(uint32_t *buf, uint32_t words, uint32_t cycles) {
  const uint32_t nbits = words * 32;
  memset(buf, 0, words * sizeof(uint32_t));
  uint32_t acc = 0;  // phase numerator over nbits, exact integer arithmetic
  for (uint32_t i = 0; i < nbits; i++) {
    if (acc * 2 >= nbits) buf[i >> 5] |= 1u << bitpos_msb_first(i & 31);
    acc += cycles;
    while (acc >= nbits) acc -= nbits;
  }
}

// First word of an SLC descriptor: blocksize:12, datalen:12, unused:5,
// sub_sof:1, eof:1, owner:1 (LSB first).  Precomputed so the ISR can drop it
// in with a single store instead of a read-modify-write on bitfields.
static inline uint32_t desc_word0(uint32_t len_bytes) {
  return (len_bytes & 0xFFF) | ((len_bytes & 0xFFF) << 12) | (1u << 30) |
         (1u << 31);
}

static void register_tone(uint8_t idx, uint32_t *buf, uint32_t words) {
  g_tone_w0[idx] = desc_word0(words * 4);
  g_tone_ptr[idx] = (uint32_t)buf;
  g_tone_words[idx] = words;
}

// ---------------------------------------------------------------------------
// Modulator ISR
// ---------------------------------------------------------------------------

// Fires once per completed descriptor (2.5-6.1 kHz depending on tone).  Must
// stay in IRAM and stay short.
static void IRAM_ATTR slc_isr(void *, void *) {
  uint32_t st = READ_PERI_REG(SLC_INT_STATUS);
  WRITE_PERI_REG(SLC_INT_CLR, 0xffffffff);
  if (!(st & SLC_RX_EOF_INT_ST)) return;

  g_eof_count++;

  // Which descriptor just finished?  Ask the hardware rather than keeping a
  // rotating counter -- a counter would desync permanently if an interrupt
  // were ever missed, this cannot.
  uint32_t eof = READ_PERI_REG(SLC_RX_EOF_DES_ADDR) & 0xFFFFF;
  int idx = -1;
  for (int i = 0; i < NDESC; i++) {
    if ((((uint32_t)&g_desc[i]) & 0xFFFFF) == eof) {
      idx = i;
      break;
    }
  }
  if (idx < 0) {
    g_desc_miss++;
    return;
  }

  // Advance timing by what was actually emitted -- tones have different
  // descriptor lengths, so this must use the real count.
  g_word_acc += g_desc_words[idx];
  if (g_word_acc >= ACC_THRESHOLD) {
    g_word_acc -= ACC_THRESHOLD;  // subtract, don't reset: no rate drift
    g_cur_tone = next_tone();
    g_step_count++;
  }

  // Re-point the descriptor that just completed.  The DMA has already moved
  // on to the next one, so this slot is not read again until the ring wraps.
  const uint8_t t = g_cur_tone;
  uint32_t *d = (uint32_t *)&g_desc[idx];
  d[0] = g_tone_w0[t];
  d[1] = g_tone_ptr[t];
  g_desc_words[idx] = g_tone_words[t];
}

// ---------------------------------------------------------------------------
// I2S + SLC bring-up
// ---------------------------------------------------------------------------

static void i2s_dds_start() {
  const uint8_t t0 = g_cur_tone;
  for (int i = 0; i < NDESC; i++) {
    uint32_t *d = (uint32_t *)&g_desc[i];
    d[0] = g_tone_w0[t0];
    d[1] = g_tone_ptr[t0];
    g_desc[i].next_link_ptr = (uint32_t)&g_desc[(i + 1) % NDESC];
    g_desc_words[i] = g_tone_words[t0];
  }

  // Reset the DMA engine.  TX_LOOP_TEST is left set deliberately: without it
  // the SLC latches an unrecoverable error the first time the I2S FIFO
  // underflows (found in cnlohr's lolra, originally from esp8266web).
  SET_PERI_REG_MASK(SLC_CONF0, SLC_TX_LOOP_TEST | SLC_RXLINK_RST |
                                   SLC_TXLINK_RST | SLC_AHBM_RST |
                                   SLC_AHBM_FIFO_RST);
  CLEAR_PERI_REG_MASK(SLC_CONF0, SLC_RXLINK_RST | SLC_TXLINK_RST |
                                     SLC_AHBM_RST | SLC_AHBM_FIFO_RST);

  SET_PERI_REG_MASK(SLC_INT_CLR, 0xffffffff);
  CLEAR_PERI_REG_MASK(SLC_INT_CLR, 0xffffffff);

  CLEAR_PERI_REG_MASK(SLC_CONF0, (SLC_MODE << SLC_MODE_S));
  SET_PERI_REG_MASK(SLC_CONF0, (1 << SLC_MODE_S));

  // Stop the hardware rewriting our descriptors when it consumes them --
  // otherwise the owner bit gets cleared and the ring stalls.
  SET_PERI_REG_MASK(SLC_RX_DSCR_CONF,
                    SLC_INFOR_NO_REPLACE | SLC_TOKEN_NO_REPLACE);
  CLEAR_PERI_REG_MASK(SLC_RX_DSCR_CONF,
                      SLC_RX_FILL_EN | SLC_RX_EOF_MODE | SLC_RX_FILL_MODE);

  // Counter-intuitively, memory -> I2S uses the SLC *RX* link.  The TX link
  // still needs to point at something valid or the engine faults.
  CLEAR_PERI_REG_MASK(SLC_TX_LINK, SLC_TXLINK_DESCADDR_MASK);
  SET_PERI_REG_MASK(SLC_TX_LINK,
                    ((uint32_t)&g_desc[1]) & SLC_TXLINK_DESCADDR_MASK);
  CLEAR_PERI_REG_MASK(SLC_RX_LINK, SLC_RXLINK_DESCADDR_MASK);
  SET_PERI_REG_MASK(SLC_RX_LINK,
                    ((uint32_t)&g_desc[0]) & SLC_RXLINK_DESCADDR_MASK);

  ets_isr_attach(ETS_SLC_INUM, slc_isr, NULL);
  WRITE_PERI_REG(SLC_INT_ENA, SLC_RX_EOF_INT_ENA);
  WRITE_PERI_REG(SLC_INT_CLR, 0xffffffff);
  ets_isr_unmask(1 << ETS_SLC_INUM);

  SET_PERI_REG_MASK(SLC_TX_LINK, SLC_TXLINK_START);
  SET_PERI_REG_MASK(SLC_RX_LINK, SLC_RXLINK_START);

  // GPIO3 becomes I2SO_DATA -- this is the moment UART RX dies.
  PIN_FUNC_SELECT(PERIPHS_IO_MUX_U0RXD_U, FUNC_I2SO_DATA);

  i2s_enable_pll_audio_clock();

  CLEAR_PERI_REG_MASK(I2SCONF, I2S_I2S_RESET_MASK);
  SET_PERI_REG_MASK(I2SCONF, I2S_I2S_RESET_MASK);
  CLEAR_PERI_REG_MASK(I2SCONF, I2S_I2S_RESET_MASK);

  CLEAR_PERI_REG_MASK(I2S_FIFO_CONF,
                      I2S_I2S_DSCR_EN |
                          (I2S_I2S_RX_FIFO_MOD << I2S_I2S_RX_FIFO_MOD_S) |
                          (I2S_I2S_TX_FIFO_MOD << I2S_I2S_TX_FIFO_MOD_S));
  SET_PERI_REG_MASK(I2S_FIFO_CONF, I2S_I2S_DSCR_EN);

  CLEAR_PERI_REG_MASK(I2SCONF_CHAN,
                      (I2S_TX_CHAN_MOD << I2S_TX_CHAN_MOD_S) |
                          (I2S_RX_CHAN_MOD << I2S_RX_CHAN_MOD_S));

  CLEAR_PERI_REG_MASK(I2SCONF, I2S_TRANS_SLAVE_MOD |
                                   (I2S_BITS_MOD << I2S_BITS_MOD_S) |
                                   (I2S_BCK_DIV_NUM << I2S_BCK_DIV_NUM_S) |
                                   (I2S_CLKM_DIV_NUM << I2S_CLKM_DIV_NUM_S));
  SET_PERI_REG_MASK(I2SCONF,
                    I2S_RIGHT_FIRST | I2S_MSB_RIGHT | I2S_RECE_SLAVE_MOD |
                        I2S_RECE_MSB_SHIFT | I2S_TRANS_MSB_SHIFT |
                        ((WS_I2S_BCK & I2S_BCK_DIV_NUM) << I2S_BCK_DIV_NUM_S) |
                        ((WS_I2S_DIV & I2S_CLKM_DIV_NUM) << I2S_CLKM_DIV_NUM_S));

  SET_PERI_REG_MASK(I2SCONF, I2S_I2S_TX_START);
}

// Stop the serialiser and park the pin.  Telemetry idles for ~3 minutes
// between frames, so this genuinely stops radiating rather than emitting a
// silence buffer, and it also lets the DS18B20 be read without a few-kHz EOF
// interrupt fighting 1-Wire's microsecond timing.
static void i2s_dds_stop() {
  CLEAR_PERI_REG_MASK(I2SCONF, I2S_I2S_TX_START);
  SET_PERI_REG_MASK(SLC_RX_LINK, SLC_RXLINK_STOP);
  ets_isr_mask(1 << ETS_SLC_INUM);
  WRITE_PERI_REG(SLC_INT_ENA, 0);
  WRITE_PERI_REG(SLC_INT_CLR, 0xffffffff);
  pinMode(3, INPUT);  // GPIO3 back to a plain input: no RF while idle
}

// ---------------------------------------------------------------------------

// The ISR writes descriptor word 0 as a raw uint32.  If the compiler ever laid
// the bitfields out differently that would silently emit garbage, so check the
// hand-packed value against a struct-assigned one before starting.
static bool check_desc_packing() {
  struct sdio_queue t;
  memset(&t, 0, sizeof(t));
  t.blocksize = 1024;
  t.datalen = 1024;
  t.sub_sof = 0;
  t.unused = 0;
  t.eof = 1;
  t.owner = 1;
  uint32_t via_struct = ((uint32_t *)&t)[0];
  uint32_t via_manual = desc_word0(1024);
  Serial.printf("desc word0: struct=%08x manual=%08x %s\n", via_struct,
                via_manual, via_struct == via_manual ? "OK" : "MISMATCH!");
  return via_struct == via_manual;
}

static uint32_t g_next_report = 0;

#if BEACON_MODE == MODE_TELEMETRY
static uint32_t g_next_tx = 0;

// Read the sensor, build the frame, transmit it FRAME_REPEATS times, stop.
static void transmit_frame() {
  char msg[96];
  format_message(msg, sizeof msg);  // reads the DS18B20 with I2S stopped
  int codes = build_stream(msg);
  Serial.printf("TX seq=%u \"%s\" (sensor power: %s)\n", (unsigned)g_seq, msg,
                g_ds_power < 0    ? "unknown"
                : g_ds_power == 1 ? "parasitic"
                                  : "external");
  Serial.printf("   scratchpad:");
  for (int i = 0; i < 9; i++) Serial.printf(" %02X", g_ds_raw[i]);
  Serial.printf("\n");
  Serial.printf("   %d codes, %u half-bits, %.2f s x%d\n", codes,
                (unsigned)g_stream_len,
                g_stream_len * (double)HALFBIT_WORDS / WORDS_PER_SEC,
                FRAME_REPEATS);
  if (g_stream_len >= STREAM_MAX)
    Serial.printf("   WARNING: stream truncated at STREAM_MAX\n");

  g_pos = 0;
  g_reps = 0;
  g_cur_tone = next_tone();
  i2s_dds_start();
  while (g_reps < FRAME_REPEATS) delay(5);
  i2s_dds_stop();
  g_seq++;
  Serial.printf("   done, eof=%u miss=%u heap=%u\n", (unsigned)g_eof_count,
                (unsigned)g_desc_miss, ESP.getFreeHeap());
}
#endif

void setup() {
  // TX-only: GPIO3/RX is about to become the RF output pin.
  Serial.begin(115200, SERIAL_8N1, SERIAL_TX_ONLY);
  delay(200);
  Serial.printf("\n\nESP8266 HF beacon / KD9PRC -- mode %d (%s)\n", BEACON_MODE,
                BEACON_MODE == MODE_RTTY      ? "RTTY"
                : BEACON_MODE == MODE_FINDER  ? "FINDER"
                : BEACON_MODE == MODE_TONES   ? "TONES"
                                              : "TELEMETRY");
  Serial.printf("I2S bit clock %.0f Hz measured (%.2f ppm vs nominal %u)\n",
                FBIT_CAL_HZ, CAL_PPM, (unsigned)FBIT_NOMINAL_HZ);

  WiFi.persistent(false);
  WiFi.mode(WIFI_OFF);
  WiFi.forceSleepBegin();
  delay(10);

  if (!check_desc_packing()) {
    Serial.printf("refusing to transmit with a bad descriptor layout\n");
    while (1) delay(1000);
  }

#if BEACON_MODE == MODE_FINDER
  Serial.printf("f1 %.2f Hz (%u words), f2 %.2f Hz (%u words)\n", F1_HZ,
                (unsigned)F1_WORDS, F2_HZ, (unsigned)F2_WORDS);
  Serial.printf("pattern: 5 s f1 / 5 s off / 5 s f2 / 5 s off\n");
  dds_build(g_f1, F1_WORDS, F1_CYCLES);
  dds_build(g_f2, F2_WORDS, F2_CYCLES);
  memset(g_silence, 0, sizeof(g_silence));  // no transitions -> no RF
  register_tone(TONE_F1, g_f1, F1_WORDS);
  register_tone(TONE_F2, g_f2, F2_WORDS);
  register_tone(TONE_SILENCE, g_silence, SILENCE_WORDS);
  g_cur_tone = TONE_F1;
#else
  Serial.printf("mark  %.2f Hz = %u cyc / %u words (%.1f us/desc)\n", MARK_HZ,
                (unsigned)MARK_CYCLES, (unsigned)MARK_WORDS,
                MARK_WORDS * 32.0 / FBIT_CAL_HZ * 1e6);
  Serial.printf("space %.2f Hz = %u cyc / %u words (%.1f us/desc)\n", SPACE_HZ,
                (unsigned)SPACE_CYCLES, (unsigned)SPACE_WORDS,
                SPACE_WORDS * 32.0 / FBIT_CAL_HZ * 1e6);
  Serial.printf("shift %.3f Hz\n", SHIFT_HZ);
  dds_build(g_mark, MARK_WORDS, MARK_CYCLES);
  dds_build(g_space, SPACE_WORDS, SPACE_CYCLES);
  register_tone(TONE_MARK, g_mark, MARK_WORDS);
  register_tone(TONE_SPACE, g_space, SPACE_WORDS);
  g_cur_tone = TONE_MARK;
#endif

#if MODE_IS_RTTY_LIKE
  Serial.printf("half-bit %u words = %.5f ms -> %.5f baud, char %.2f ms\n",
                (unsigned)HALFBIT_WORDS, HALFBIT_WORDS / WORDS_PER_SEC * 1e3,
                WORDS_PER_SEC / (2.0 * HALFBIT_WORDS),
                7.5 * 2 * HALFBIT_WORDS / WORDS_PER_SEC * 1e3);
#endif
#if BEACON_MODE == MODE_RTTY
  int chars = build_stream(BEACON_TEXT);
  Serial.printf("message \"%s\"\n", BEACON_TEXT);
  Serial.printf("ITA2: %d chars -> %u half-bits, %.2f s per repeat\n", chars,
                (unsigned)g_stream_len,
                g_stream_len * (double)HALFBIT_WORDS / WORDS_PER_SEC);
  if (g_stream_len >= STREAM_MAX)
    Serial.printf("WARNING: stream truncated at STREAM_MAX\n");
  g_pos = 0;
  g_cur_tone = next_tone();
#endif

  Serial.printf("buffers built, free heap %u\n", ESP.getFreeHeap());

  for (int s = 5; s > 0; s--) {
    Serial.printf("RF on GPIO3 (UART RX) in %d...\n", s);
    delay(1000);
  }

#if BEACON_MODE == MODE_TELEMETRY
  Serial.printf("DS18B20 on GPIO%d (D3), frame every %u s, %d repeats each\n",
                DS18B20_PIN, (unsigned)(TX_INTERVAL_MS / 1000), FRAME_REPEATS);
  Serial.printf("idle between frames: I2S stopped, GPIO3 parked as input\n");
  pinMode(3, INPUT);
  ds18b20_diagnose();
  ds18b20_strategy_test();
  g_next_tx = millis();  // first frame immediately
#else
  i2s_dds_start();
  Serial.printf("I2S running.\n");
#endif
  g_next_report = millis() + 10000;
}

void loop() {
#if BEACON_MODE == MODE_TELEMETRY
  if ((int32_t)(millis() - g_next_tx) >= 0) {
    transmit_frame();
    g_next_tx = millis() + TX_INTERVAL_MS;
    Serial.printf("   next frame in %u s\n",
                  (unsigned)(TX_INTERVAL_MS / 1000));
  }
  delay(50);
  return;
#else
  static uint32_t last_steps = 0, last_ms = 0;
  if ((int32_t)(millis() - g_next_report) >= 0) {
    uint32_t now = millis(), steps = g_step_count;
    double rate =
        last_ms ? (steps - last_steps) * 1000.0 / (now - last_ms) : 0.0;
#if MODE_IS_RTTY_LIKE
    Serial.printf(
        "[%6lus] reps=%u pos=%u/%u %.3f halfbit/s (%.4f baud) eof=%u miss=%u\n",
        (unsigned long)(now / 1000), (unsigned)g_reps, (unsigned)g_pos,
        (unsigned)g_stream_len, rate, rate / 2, (unsigned)g_eof_count,
        (unsigned)g_desc_miss);
#elif BEACON_MODE == MODE_FINDER
    Serial.printf("[%6lus] %-10s slots=%u %.3f/s eof=%u miss=%u\n",
                  (unsigned long)(now / 1000), kSlotName[g_slot],
                  (unsigned)steps, rate, (unsigned)g_eof_count,
                  (unsigned)g_desc_miss);
#else
    Serial.printf("[%6lus] %-12s bits=%u %.2f baud eof=%u miss=%u\n",
                  (unsigned long)(now / 1000), kPhaseName[g_phase],
                  (unsigned)steps, rate, (unsigned)g_eof_count,
                  (unsigned)g_desc_miss);
#endif
    last_steps = steps;
    last_ms = now;
    g_next_report = now + 10000;
  }
  delay(10);
#endif
}
