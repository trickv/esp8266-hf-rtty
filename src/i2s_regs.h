// ESP8266 I2S peripheral register map and the SLC DMA descriptor struct.
//
// The Arduino core ships slc_register.h (SLC/DMA side) but its i2s_reg.h is not
// consistently exposed, so the I2S side is spelled out here.  Values transcribed
// from cnlohr's channel3 include/dmastuff.h, MIT licensed:
//   https://github.com/cnlohr/channel3  (c) 2016 CNLohr
// which in turn matches the Espressif ESP8266 register map.

#ifndef I2S_REGS_H
#define I2S_REGS_H

#include <stdint.h>

// --- PLL "audio clock" gate -------------------------------------------------
// The I2S block gets no clock until this bit is set in the BB PLL over the
// internal i2c bus.  rom_i2c_writeReg_Mask lives in ROM.
extern "C" void rom_i2c_writeReg_Mask(int block, int host_id, int reg_add,
                                      int Msb, int Lsb, int indata);
#define I2C_BBPLL 0x67
#define I2C_BBPLL_HOSTID 4
#define I2C_BBPLL_EN_AUDIO_CLOCK_OUT 4
#define I2C_BBPLL_EN_AUDIO_CLOCK_OUT_MSB 7
#define I2C_BBPLL_EN_AUDIO_CLOCK_OUT_LSB 7

static inline void i2s_enable_pll_audio_clock() {
  rom_i2c_writeReg_Mask(I2C_BBPLL, I2C_BBPLL_HOSTID,
                        I2C_BBPLL_EN_AUDIO_CLOCK_OUT,
                        I2C_BBPLL_EN_AUDIO_CLOCK_OUT_MSB,
                        I2C_BBPLL_EN_AUDIO_CLOCK_OUT_LSB, 1);
}

// --- I2S registers ----------------------------------------------------------
#define DR_REG_I2S_BASE 0x60000e00

#define I2STXFIFO (DR_REG_I2S_BASE + 0x0000)
#define I2SRXFIFO (DR_REG_I2S_BASE + 0x0004)

#define I2SCONF (DR_REG_I2S_BASE + 0x0008)
#define I2S_BCK_DIV_NUM 0x0000003F
#define I2S_BCK_DIV_NUM_S 22
#define I2S_CLKM_DIV_NUM 0x0000003F
#define I2S_CLKM_DIV_NUM_S 16
#define I2S_BITS_MOD 0x0000000F
#define I2S_BITS_MOD_S 12
#define I2S_RECE_MSB_SHIFT (1 << 11)
#define I2S_TRANS_MSB_SHIFT (1 << 10)
#define I2S_I2S_RX_START (1 << 9)
#define I2S_I2S_TX_START (1 << 8)
#define I2S_MSB_RIGHT (1 << 7)
#define I2S_RIGHT_FIRST (1 << 6)
#define I2S_RECE_SLAVE_MOD (1 << 5)
#define I2S_TRANS_SLAVE_MOD (1 << 4)
#define I2S_I2S_RX_FIFO_RESET (1 << 3)
#define I2S_I2S_TX_FIFO_RESET (1 << 2)
#define I2S_I2S_RX_RESET (1 << 1)
#define I2S_I2S_TX_RESET (1 << 0)
#define I2S_I2S_RESET_MASK 0xf

#define I2SINT_RAW (DR_REG_I2S_BASE + 0x000c)
#define I2SINT_ST (DR_REG_I2S_BASE + 0x0010)
#define I2SINT_ENA (DR_REG_I2S_BASE + 0x0014)
#define I2SINT_CLR (DR_REG_I2S_BASE + 0x0018)
#define I2S_I2S_TX_REMPTY_INT_CLR (1 << 5)
#define I2S_I2S_TX_WFULL_INT_CLR (1 << 4)
#define I2S_I2S_RX_REMPTY_INT_CLR (1 << 3)
#define I2S_I2S_RX_WFULL_INT_CLR (1 << 2)
#define I2S_I2S_PUT_DATA_INT_CLR (1 << 1)
#define I2S_I2S_TAKE_DATA_INT_CLR (1 << 0)

#define I2STIMING (DR_REG_I2S_BASE + 0x001c)

#define I2S_FIFO_CONF (DR_REG_I2S_BASE + 0x0020)
#define I2S_I2S_RX_FIFO_MOD 0x00000007
#define I2S_I2S_RX_FIFO_MOD_S 16
#define I2S_I2S_TX_FIFO_MOD 0x00000007
#define I2S_I2S_TX_FIFO_MOD_S 13
#define I2S_I2S_DSCR_EN (1 << 12)

#define I2SRXEOF_NUM (DR_REG_I2S_BASE + 0x0024)
#define I2SCONF_SIGLE_DATA (DR_REG_I2S_BASE + 0x0028)

#define I2SCONF_CHAN (DR_REG_I2S_BASE + 0x002c)
#define I2S_RX_CHAN_MOD 0x00000003
#define I2S_RX_CHAN_MOD_S 3
#define I2S_TX_CHAN_MOD 0x00000007
#define I2S_TX_CHAN_MOD_S 0

// --- SLC DMA descriptor -----------------------------------------------------
// NOTE: datalen and blocksize are 12-bit fields, so ONE descriptor can carry at
// most 4095 bytes.  Every DDS buffer below must respect that.
struct sdio_queue {
  uint32_t blocksize : 12;
  uint32_t datalen : 12;
  uint32_t unused : 5;
  uint32_t sub_sof : 1;
  uint32_t eof : 1;
  uint32_t owner : 1;
  uint32_t buf_ptr;
  uint32_t next_link_ptr;
};

#define SDIO_QUEUE_MAX_BYTES 4092  // 4095 rounded down to a word

// GPIO3 (U0RXD) alternate function 1 is I2SO_DATA.
#define FUNC_I2SO_DATA 1

#ifndef ETS_SLC_INUM
#define ETS_SLC_INUM 1
#endif

#endif  // I2S_REGS_H
