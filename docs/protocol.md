# CH Instruments 1000-series serial protocol

This describes what `openchi` sends to and reads from a CHI1030D. The protocol
was worked out for interoperability. We recorded the traffic between the vendor's
Windows software and the instrument for about a hundred runs that changed one
parameter at a time, and examined how that software computes the values it
sends. Every statement here is checked by `tests/`: the driver must send what
the vendor software sent for the same parameters, byte for byte, and decode the
instrument's data to the vendor software's exported numbers.

Commands and fields we have not seen the vendor software send are not
described, and the driver does not send them.

## 1. Transport

- USB serial (a Silicon Labs CP2102N bridge, VID:PID `10c4:ea60`).
- **115200 baud, 8N1, no flow control, DTR and RTS held low.**
- Raw binary. Every multi-byte integer is little-endian.

## 2. Handshake

Before **every** framed command:

```
PC  -> 55        sync
DEV -> 55        echo
PC  -> 06        model byte (CHI1030D)
DEV -> AA        ACK; a wrong model byte gets "fe fe" instead
```

The model byte has to follow the echo within a few tens of milliseconds, or
the instrument NAKs. That is why the link can't be carried byte-by-byte over a
high-latency network. After a NAK, a fresh `55` starts over.

## 3. Frames

Straight after the ACK:

```
LE16 command | LE16 word count | word count x LE16 words
```

There is no checksum, terminator or echo. Words are 16-bit; negative values go
out as two's complement (-10 is `0xfff6`). Commands with a reply return a fixed
number of raw bytes; the others return nothing.

Two single bytes go out **without** a handshake while a run is streaming:

| Byte | Meaning |
|---|---|
| `0x1b` | Stop. Ends an open-ended stream (CV, LSV, i-t, OCP). Sent twice, about 10 ms apart. |
| `0x11` | Abort. |

## 4. Commands

| Cmd | Words | Reply | Use |
|---|---|---|---|
| `0x00` | 8 | | Current range code per channel (section 7.6) |
| `0x01` | 0 | | End of run / idle |
| `0x02` | 2 | | `[1, 3]` cell on, channels multiplexed; `[1, 1]` single channel |
| `0x03` | 1 | | Cell potential DAC code (section 7.1) |
| `0x05` | 8 | | Per-channel offset DAC codes (section 6) |
| `0x06` | 8 | | Per-channel low-pass filter code; all zero = off (section 7.5) |
| `0x07` | 2 | 4 B | `[1, N]`: sum of N ADC samples of channel 1, u32. Used for the quiet-time display. |
| `0x08` | 1 | | ADC input select: `1` normally, `10` for OCP |
| `0x09` | 2 | | `[0, 0]` after a run: cell off |
| `0x0a`, `0x4a` | 1 | | `[0]` in every run |
| `0x6b` | 1 | | `[255]` in every run |
| `0x20` / `0x22` | 0 / 1 | | `20 []` then `22 [1]` in every run |
| `0x5b`, `0x5c` | 2 | | OCP only (section 8.7) |
| `0x3e` | 0 | 26 B | Identity. Starts with the NUL-terminated serial number. |
| `0x70` | 2 | n B | EEPROM **read** `[address, length]` |
| `0x0d` `0x0f` `0x10` `0x13` `0x16` `0x1a` `0x1d` | block | stream | Technique blocks (section 8) |

## 5. Run sequence

```
06 [0 x 8]          filters off (twice)
03 [DAC(E start)]   cell potential
05 [offset DACs]
6b [255]  0a [0]  4a [0]
00 [range codes]
06 [filter codes]
20 []  22 [1]
  two or more channels:  02 [1, 3]
  one channel:           01 []; 08 [1]; 02 [1, 1]
07 [1, 8333]        repeated for the quiet time; each takes ~35 ms
<block command>     the run; data streams back (section 9)
  open-ended techniques: raw 1b, 1b
01 []  09 [0, 0]  03 [32768]  05 [offset DACs]  06 [0 x 8]  08 [1]
```

On one channel, every technique except SWV repeats `03 [DAC(E start)]` between
`01 []` and `08 [1]`; i-t sends `03 [32768]` there. Single-channel i-t, CA and
CC also start the post-run frames with an extra `01 []`.

## 6. Calibration (read-only)

The instrument keeps its calibration in EEPROM. The vendor software reads
`70 [0, 4]`, `70 [0, 168]`, `70 [0xf0, 1]`, `70 [0xf8, 1]` and `70 [0xf0, 16]`.

- **`0x00-0xa7`:** 42 x u32 factory readings, each a sum of 50 000 ADC
  samples. With `V(u) = (u / 50000 - 32768) x 10 / 32768`, entry 0 gives the
  ADC zero offset and entry 1 an 8 V reference:
  `adc_offset = V(e0)`, `gain = |V(e1) - adc_offset| / 8`.
- **`0xf0-0xff`:** 16 signed bytes (`b > 128 -> b - 256`). Bytes `0xf0-0xf7`
  are each channel's ADC offset trim in ADC LSBs; `0xf8-0xff` are gain trims,
  `1 + b / 50000`. If `0xf0` and `0xf8` both read `0xff`, the unit is
  uncalibrated.

The offset trims are applied in hardware through `0x05`:

```
offset_dac_c = trunc((-E_bias / gain_c + f32(trim_c x 10/32768)) x f32(3276.7) + 32768)
```

`E_bias` is 0 except for i-t channel 1, where it is the applied potential.

Readings convert to amps (and to volts, for OCP) as:

```
v = ((raw / N - 32768) x 10 / 32768 - adc_offset) / gain
i = -v x sensitivity      (A; "cathodic positive", the vendor's default)
E = -v                    (V)
```

At 1e-4 A/V (and presumably 1e-3), the vendor software also divides by a
range gain it measures at connect time. The driver doesn't reproduce that yet,
so those ranges read about 1.3% high.

The driver never writes to the EEPROM and never runs a self-calibration.

## 7. Encoders

The vendor software works in x87 arithmetic and stores intermediates as
float32. Matching its words exactly needs the same roundings; `f32()` below
means "round to IEEE single". `src/openchi/encoding.py` is the reference.

### 7.1 Potential to DAC code

```
DAC(E) = trunc(-f32(E) / f32(3.2768) x 32768 + 32768 + 0.01)
```

0.1 mV per code, inverted, 0 V = 32768, window +/-3.2768 V.

### 7.2 Potential step to 16.16 fixed point

A potential delta in DAC codes, as a signed 32-bit 16.16 value split into
(low word, high word):

```
y = f32(dE) / f32(1e-4) x 65536,   wrapped to u32
```

### 7.3 Period to timer words

A 100 MHz clock and a 16-bit up-counter. With `n = f32(f32(t) x 1e8 + 0.001)`:

| n | (reload, prescale, multiplier) |
|---|---|
| < 65536 | `(65536 - trunc(n), 0, 0)` |
| < 786432 | `(65536 - trunc(n / 12), 1, 0)` |
| otherwise | `m = trunc(n / 65536) + 1`, `(65536 - trunc(n) // m, 2, m)` |

For i-t, CA, CC and OCP, the sample interval is first held as whole 10 us
steps times `f32(1e-5)`. At 0.5 ms that comes out a hair short, and the timer
is one tick shorter than the naive value.

### 7.4 Read-out mode, samples per reading and width

A reading is a sum of N ADC samples, sent as k bytes. The mode word is `k`
for one channel and `0x50 | k` for several. Two kinds of reading occur:

- **Summed (k = 3, 4 or 5).** Samples are 2 us apart. N is the number that fits
  strictly inside the window. The window is the time per channel minus a
  processing allowance, cut to whole 60 Hz mains cycles when at least one
  fits. For i-t with several channels, k = 3 is used while N <= 256 (the sum
  must fit 24 bits), and k = 4 beyond that.
- **Averaged (k = 2).** The firmware averages 2^s samples and sends 2 bytes:
  block words 24-25 are `(2^s, s)` with
  `s = trunc(log2(si / 4 us / ceil(nch / 2)))`. Channels are sampled in pairs.

Which kind a technique uses:

| Technique | Several channels | One channel |
|---|---|---|
| SWV, DPV, NPV, CV, LSV | summed (`adc_plan`) | summed |
| i-t | averaged if `3 x 86.7 us > si / nch`, else summed | averaged up to 10 ms, summed from 100 ms |
| CA, CC | averaged | averaged up to 1 ms, summed from 10 ms |
| OCP | n/a | summed |

The driver refuses the single-channel gaps (10-100 ms for i-t, 1-10 ms for
CA/CC), because we haven't recorded where the vendor software switches modes.

### 7.5 Filter codes

Each technique picks an automatic setting F (for example from the SWV
frequency, the DPV pulse width or the CV scan rate; see each technique
module). Per channel, `0x06` gets `clamp(F + 2 - range_code, 0, 6)`.

### 7.6 Current range codes

| A/V | 1e-3 | 1e-4 | 1e-5 | 1e-6 | 1e-7 | 1e-8 | 1e-9 |
|---|---|---|---|---|---|---|---|
| code | 0 | 1 | 2 | 3 | 4 | 5 | 6 |

## 8. Technique blocks

Word numbers are 0-based. Common words: `w1` = channel 1 offset DAC, `w6` =
channel 1 range code, `w7-w9` = timer (section 7.3). The channel-enable
words have `0xf0` for channel 1 and `1` for each other active channel.
Channel 1 must be active. Words not listed are 0.

### 8.1 SWV, `0x16`, 40 words, ends by itself

| Word | Value |
|---|---|
| 0 | `DAC(ei - a + inc)` (a, inc signed with the scan direction) |
| 2-3 | step `2a - inc` (16.16) |
| 4-5 | step `-2a` |
| 7-9 | timer, half the square-wave period |
| 11 | points |
| 13, 14 | 1, 1 |
| 15 | mode; window is a quarter period |
| 16-23 | channel enables |
| 24-25 | N (low, high) |
| 27, 28 | 1; 1 if scanning up |
| 31, 32 | 10, -10 |

Stream: per point, forward then reverse reading for each channel.

### 8.2 DPV and NPV, `0x13`, 43 words, ends by itself

| Word | DPV | NPV |
|---|---|---|
| 0 | `DAC(ei + inc)` | `DAC(ei)` |
| 1 | 32760 | 32760 |
| 2-3 | step `amp - inc` | step `-inc` |
| 4-5 | step `-amp` | step `-inc` |
| 7-9 | timer, period - pulse width | same |
| 11-13 | timer, pulse width | same |
| 15 | points | points |
| 16, 17 | 1, 1 | 1, 1 |
| 18 | mode; window is the sample width | same |
| 19-26 | channel enables | same |
| 27-28 | N | N |
| 30, 31 | 1; 1 if up | same |
| 34 | 0 | 1 |
| 35 | -10 | -10 |

Stream: DPV sends two readings per point per channel; NPV sends one.

### 8.3 CV and LSV, `0x0f` (several channels, 48 words) or `0x0d` (one, 40 words), open-ended

The ramp advances one DAC code per tick, with `tick = f32(1e-4 / v)`. The
sample interval must be a whole number of millivolts; a single channel always
reads once per millivolt, and the driver averages up to the requested
interval. LSV is a one-segment CV. See `techniques/cv.py` for the slot table
(words 24-31) and the read-out regimes. The reproduced scan rates are 0.01 and
0.02-1 V/s on several channels, and 0.02-0.1 V/s on one; others are refused.

### 8.4 i-t, `0x1a`, 40 words, open-ended

| Word | Value |
|---|---|
| 0 | 32768 |
| 1 | channel 1 offset DAC including the bias `e` (section 6) |
| 7-9 | timer, sample interval |
| 11 | points = trunc(run time / si) |
| 13, 14 | 1, 1 |
| 15 | mode (section 7.4) |
| 16-23 | channel enables |
| 24-25 | N, or (2^s, s) |
| 27, 28 | 1; 1 if `e != 0` |
| 31, 32 | 10, -10 |

### 8.5 CA, `0x10`, 40 words, ends by itself

As i-t, except: `w0 = DAC(ei)`, `w4, w5 = DAC(first step), DAC(second step)`,
`w11` = points, `w13` = points per step, `w27` = steps, `w28` = 1 if the
first step is up.

### 8.6 CC

The CA block, stepping between `ei` and `ef` (`w4, w5 = DAC(ef), DAC(ei)`).
The driver integrates the current for the charge.

### 8.7 OCP, `0x1d`, 40 words, open-ended, channel 1

The pre-run frames stop after `20 [] 22 [1]` and continue
`08 [10]`, `5b [1, 0]`, `5c [1, 1]`. The post-run frames start
`5c [1, 0]`, `08 [1]`. Words as i-t with `w11 = 1`, channel enables
`[0xf0, 1, 0...]`, and a summed read-out. The reading is a potential (section 6).

## 9. Data stream

After the block command, the instrument streams readings:
`points x readings-per-point x active channels x width` bytes, little-endian,
in channel order within each reading. Some techniques append a few trailing
bytes, which the driver discards. For open-ended techniques, the PC sends the
stop bytes once it has the points it asked for.
