# Third-party notices

## channel3 — Charles Lohr (CNLohr)

<https://github.com/cnlohr/channel3>

The ESP8266 I2S and SLC/DMA bring-up sequence in `src/main.cpp`, and the I2S
register map and `struct sdio_queue` in `src/i2s_regs.h`, are derived from
channel3's `user/video_broadcast.c` and `include/dmastuff.h`.

channel3 is MIT licensed, and its notice is reproduced here in full as that
licence requires:

```
The MIT License (MIT)

Copyright (c) 2016 CNLohr
PAL Changes Copyright (c) 2022 Paul Schlarmann

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

## lolra — Charles Lohr (CNLohr)

<https://github.com/cnlohr/lolra>

**lolra is under mixed licensing and most of its RF sources carry a
no-AI-training clause.** Those files were deliberately not read and nothing
here derives from them.

The only thing taken from lolra is one register-configuration fact from
`esp8266/esp8266_i2s_setup.h`, which is under plain MIT with no such clause:
that `SLC_TX_LOOP_TEST` must be left set, or the SLC latches an unrecoverable
error the first time the I2S FIFO underflows. That header credits
[esp8266web](https://github.com/pvvx/esp8266web) for the original finding.

Neither repository is vendored here. `reference/` is gitignored; the clone
commands are in `.gitignore` if you want them locally.

## Espressif

Register addresses and field layouts ultimately originate from Espressif's
ESP8266 documentation and SDK headers (`slc_register.h`, `eagle_soc.h`), which
ship with the Arduino ESP8266 core and are used via that core.
