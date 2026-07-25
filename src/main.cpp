// ESP8266 HF beacon -- milestone 1: bare carrier near 28.100 MHz.
//
// The I2S peripheral is clocked at 80 Mbit/s and fed from a circular SLC/DMA
// buffer, so GPIO3 becomes a 1-bit DDS: the buffer holds a square wave whose
// period is 80e6/f bits.  The buffer length is chosen so it contains an exact
// integer number of carrier cycles, which makes the DMA wrap phase-continuous.
//
// !! GPIO3 is the UART RX pin.  Once I2S starts, serial *input* is gone.
//    Serial output on GPIO1/TX keeps working.
//
// Bit order and crystal offset were both settled by measurement -- see NOTES.md
// for the sweep that established them.  MSB of each DMA word leaves first, and
// the board's 26 MHz crystal runs -14.47 ppm slow, which is compensated by
// choosing buffer constants against the *measured* bit clock rather than the
// nominal 80 MHz.

#include <Arduino.h>
#include <ESP8266WiFi.h>

extern "C" {
#include <eagle_soc.h>
#include <ets_sys.h>
#include <slc_register.h>
}

#include "i2s_regs.h"

// I2S bit clock: 160 MHz PLL / CLKM_DIV(2) / BCK_DIV(1).
static const uint32_t FBIT_HZ = 80000000UL;
#define WS_I2S_BCK 1
#define WS_I2S_DIV 2

// Measured against the NESDR SMArt's TCXO: this board reads -14.47 ppm low, so
// the real bit clock is 79 998 843 Hz, not 80 000 000.  Buffer constants below
// are solved against the real number.  Re-measure per board.
static const double FBIT_CAL_HZ = 79998843.0;
#define CAL_PPM (-14.47)

// Carrier: 737 words holding 8284 whole cycles emits 28 100 000.55 Hz off the
// calibrated clock -- 0.55 Hz error, 0.02 ppm.  2948 B fits one DMA descriptor
// (4092 B cap); 294.8 us per descriptor -> 3.4 kHz EOF interrupt rate.
#define DDS_WORDS 737
#define CARRIER_CYCLES 8284
#define CARRIER_HZ 28100000.55

static uint32_t g_dds[DDS_WORDS];
static struct sdio_queue g_desc[2];
static volatile uint32_t g_eof_count = 0;

// ---------------------------------------------------------------------------
// DDS table generation
// ---------------------------------------------------------------------------

enum BitOrder : uint8_t {
  ORD_MSB_FIRST = 0,      // bit 31 of the word leaves first
  ORD_HALFWORD_SWAP = 1,  // low halfword first, each MSB-first
  ORD_LSB_FIRST = 2,      // bit 0 of the word leaves first
};

static const char *kOrderName[] = {"msb-first", "halfword-swap", "lsb-first"};

static inline uint8_t bitpos_for(uint32_t r, BitOrder o) {
  switch (o) {
    case ORD_MSB_FIRST:
      return 31 - r;
    case ORD_HALFWORD_SWAP:
      return (r < 16) ? (15 - r) : (47 - r);
    default:
      return r;
  }
}

// Fill `buf` with a 50% duty square wave holding exactly `cycles` periods
// across words*32 bits.  Emitted frequency is FBIT_HZ * cycles / (words*32).
static void dds_build(uint32_t *buf, uint32_t words, uint32_t cycles,
                      BitOrder o) {
  const uint32_t nbits = words * 32;
  memset(buf, 0, words * sizeof(uint32_t));
  uint32_t acc = 0;  // phase numerator over nbits, exact integer arithmetic
  for (uint32_t i = 0; i < nbits; i++) {
    if (acc * 2 >= nbits) buf[i >> 5] |= 1u << bitpos_for(i & 31, o);
    acc += cycles;
    while (acc >= nbits) acc -= nbits;
  }
}

// ---------------------------------------------------------------------------
// I2S + SLC bring-up
// ---------------------------------------------------------------------------

// Signature must match the core's int_handler_t: (void *arg, void *frame).
static void IRAM_ATTR slc_isr(void *, void *) {
  uint32_t st = READ_PERI_REG(SLC_INT_STATUS);
  WRITE_PERI_REG(SLC_INT_CLR, 0xffffffff);
  if (st) g_eof_count++;
}

static void i2s_dds_start(uint32_t *buf, uint32_t words) {
  const uint32_t len = words * 4;

  // Two descriptors pointing at the same buffer, linked into a ring.
  for (int i = 0; i < 2; i++) {
    g_desc[i].owner = 1;
    g_desc[i].eof = 1;
    g_desc[i].sub_sof = 0;
    g_desc[i].unused = 0;
    g_desc[i].datalen = len;
    g_desc[i].blocksize = len;
    g_desc[i].buf_ptr = (uint32_t)buf;
    g_desc[i].next_link_ptr = (uint32_t)&g_desc[i ^ 1];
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

// ---------------------------------------------------------------------------
// Milestone 1: single calibrated carrier
// ---------------------------------------------------------------------------

static uint32_t g_next_report = 0;

void setup() {
  // TX-only: GPIO3/RX is about to become the RF output pin.
  Serial.begin(115200, SERIAL_8N1, SERIAL_TX_ONLY);
  delay(200);
  Serial.printf("\n\nESP8266 HF beacon / KD9PRC -- milestone 1 (bare carrier)\n");
  Serial.printf("I2S bit clock %.0f Hz measured (%.2f ppm vs nominal %u)\n",
                FBIT_CAL_HZ, CAL_PPM, (unsigned)FBIT_HZ);
  Serial.printf("carrier %.2f Hz = %u cycles / %u words (%u B, %.1f us/desc)\n",
                CARRIER_HZ, (unsigned)CARRIER_CYCLES, (unsigned)DDS_WORDS,
                (unsigned)(DDS_WORDS * 4), DDS_WORDS * 32.0 / FBIT_CAL_HZ * 1e6);

  WiFi.persistent(false);
  WiFi.mode(WIFI_OFF);
  WiFi.forceSleepBegin();
  delay(10);
  Serial.printf("WiFi off. free heap %u\n", ESP.getFreeHeap());

  for (int s = 5; s > 0; s--) {
    Serial.printf("RF on GPIO3 (UART RX) in %d...\n", s);
    delay(1000);
  }

  dds_build(g_dds, DDS_WORDS, CARRIER_CYCLES, ORD_MSB_FIRST);
  i2s_dds_start(g_dds, DDS_WORDS);
  Serial.printf("I2S running (%s). UART RX is now RF output.\n",
                kOrderName[ORD_MSB_FIRST]);
  g_next_report = millis() + 10000;
}

void loop() {
  if ((int32_t)(millis() - g_next_report) >= 0) {
    Serial.printf("[%6lus] eof_irq=%u heap=%u\n", millis() / 1000,
                  (unsigned)g_eof_count, ESP.getFreeHeap());
    g_next_report = millis() + 10000;
  }
  delay(10);
}
