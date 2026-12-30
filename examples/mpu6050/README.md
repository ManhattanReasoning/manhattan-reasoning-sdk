# MPU-6050 over I2C

Read an MPU-6050 accelerometer/gyro (a GY-521 breakout) over I2C, from a
design that reaches the board's header J39 through the
[user GPIO](https://docs.manhattanreasoning.com/reference/hardware/#user-gpio)
ports. The app asks for a board with the sensor wired to it
(`peripherals=["mpu6050"]`, see
[Board peripherals](https://docs.manhattanreasoning.com/guides/peripherals/)).

Both designs use the same board, wiring and 100 kHz I2C bus. In Part 1,
Python decides what happens on every clock edge. In
[Part 2](#part-2-hardware-sampler), the FPGA runs the transactions while
Python collects batches of readings. On the lab board, the FPGA captured
**60 frames at 100 Hz with zero drops**. [See the measurements](#results-on-the-lab-board).

## Part 1: Python-controlled sequencer

The design is a small open-drain I2C sequencer. The host composes each I2C
transaction (`i2c.py`) as a list of steps, the design plays them at 100 kHz
and records the bus at each step, and the host decodes ACKs and data from
that record. Bit-level I2C stays in Python, where it's easy to read and
change. The FPGA only does the timing.

Source: [`examples/mpu6050/`](https://github.com/ManhattanReasoning/manhattan-reasoning-sdk/tree/main/examples/mpu6050)
in the `manhattan-reasoning-sdk` repo.

### Run it

From the root of the SDK repo, after `mrg login`:

```bash
# Optional: check the design in simulation first (no board needed)
pytest examples/mpu6050
# Run on real hardware: the board with the MPU-6050 on J39
mrg run examples/mpu6050/client_sdk.py
```

`mrg run` builds the bitstream on your machine in Docker (without Docker it
stops and says how to fix that; `--cloud` builds in the cloud instead),
then programs a board that has the sensor. `client_sdk.py` reads WHO_AM_I,
wakes the sensor, takes five accel/gyro/temperature samples, and puts it
back to sleep. On a board without the module wired, the address isn't
ACKed and the client says so.

The client sends a bus recovery (nine SCL clocks, then STOP) before its
first transaction. Right after the FPGA is flashed, the sensor can be stuck
mid-byte from whatever last talked to it, and the first transaction fails
without it.

## Wiring

| GY-521 | J39 pin | FPGA ball | GPIO bit |
| --- | --- | --- | --- |
| SCL | 17 | E13 | 13 |
| SDA | 16 | D13 | 12 |
| VCC | 3.3 V pin (25, 27, 35, 37 or 39) | | |
| GND | any GND pin | | |

Address 0x68 (AD0 low, the module's default). This is how the GY-521 in
the lab is wired. J39 pins 16 and 17 are 2.5 V FPGA I/O; the module pulls
SCL and SDA up to 3.3 V itself, which they tolerate as inputs, and the
design only ever pulls them low.

## Safety by construction

`gpio_o` is the constant 0 and only the SCL and SDA bits of `gpio_oe` can
ever be set, so the design can't drive a pin high and can't touch any other
J39 pin, whatever the host sends.

## Part 1 register map

| Word | Byte | Access | Meaning |
| --- | --- | --- | --- |
| 0-255 | 0x000-0x3FC | W / R | step k (bit n = pull GPIO pin n low) / pins sampled at step k |
| 256 | 0x400 | W / R | play steps 0..N-1 / 1 while playing |
| 257 | 0x404 | RW | clock cycles per step (default 125 = 2.5 us) |
| 258 | 0x408 | R | ID `0x49324353` ("I2CS") |

## Part 1 files

- `design.py`: `I2cSequencer`, step memory, playback, sampling
- `i2c.py`: I2C transactions as step lists: start, stop, bytes, ACKs, and
  bus recovery (nine SCL clocks, then STOP)
- `client_sdk.py`: WHO_AM_I, wake, five accel/gyro/temperature samples,
  sleep
- `tests/`: the sequencer in simulation, and the transactions against a
  software MPU-6050 (no hardware)

## Part 2: Hardware sampler

Run this from the same SDK checkout with the same board access as Part 1.
Use the default clock settings and the same J39 wiring. The two commands
load different designs, so run them one at a time.

```bash
mrg run examples/mpu6050/client_hardware.py
```

Follow a sample through [sampler.py](https://github.com/ManhattanReasoning/manhattan-reasoning-sdk/blob/main/examples/mpu6050/sampler.py):

1. On start, the FPGA sends nine recovery clocks and a STOP, checks
   `WHO_AM_I` at address `0x68`, wakes the sensor and waits 100 ms.
2. Every 500,000 design clocks (10 ms at 50 MHz), it timestamps the START,
   writes the register pointer `0x3B`, then sends a repeated START and reads
   14 consecutive bytes at 100 kHz. It ACKs the first 13 bytes, NACKs the
   last and sends STOP. This keeps all seven values in one burst.
3. A FIFO holds 65 complete frames, about 650 ms at the target rate. If the
   host falls behind, the FPGA discards new frames and counts them. Older
   frames stay intact. Long clock stretches can also delay the next burst.
4. [client_hardware.py](https://github.com/ManhattanReasoning/manhattan-reasoning-sdk/blob/main/examples/mpu6050/client_hardware.py)
   waits for 20 frames, drains them with one `app.read_fifo` call and prints
   the newest reading. After three batches it requests sleep and waits for
   the controller to finish. A missing ACK, unexpected chip ID or stuck bus
   stops the controller and reports a fault.

### Compare the two runs

| | Python sequencer | Hardware sampler |
| --- | --- | --- |
| One sensor frame | Seven 2-byte reads | One 14-byte burst |
| Host work | Upload, start, poll and decode each transaction | Poll the frame count and fetch 20 frames at once |
| Timing | Python schedules each transaction | FPGA schedules each burst |
| Changing the transaction | Edit Python | Rebuild the hardware |

### Results on the lab board

We ran both clients on December 30, 2026 with the GY-521 on J39. One frame
contains three accelerometer axes, temperature and three gyroscope axes.

| Measurement | Python sequencer | Hardware sampler |
| --- | ---: | ---: |
| Frames delivered | 5 individual frames | 3 batches of 20 |
| Total time inside the client read loops | 5,998.5 ms | 836.4 ms |
| Mean host time per frame, including waits | 1,199.7 ms | 13.94 ms |
| Mean host CPU time per frame | 14.11 ms | 0.15 ms |

The Python client took 1.10–1.30 seconds to collect each frame, excluding
its deliberate 200 ms pause. The hardware client received its first 20
frames in 388.3 ms, including sensor startup, then the next two batches in
212.1 and 236.0 ms. Its final output was:

```text
60 frames, burst spacing 10.000–10.000 ms, 0 dropped
```

The FPGA timestamped the start of each burst. All 59 intervals measured
10.000 ms at the displayed precision. Python could take longer than 10 ms
to retrieve a batch because the FPGA kept sampling while the host waited.

For a like-for-like comparison of host wait and processing time, divide
1,199.7 ms by 13.94 ms per frame. The hardware client delivered **about
86× as many frames per second of timed acquisition** in this run. The hardware
version also combines seven reads into one burst and batches network transfers.
Network latency, batch size and firmware can change the result. Neither
measurement tells you the sensor's internal conversion rate.

Both clients report host process CPU time per frame during acquisition,
excluding printing and unit conversion. To compare the hardware cost, run
these commands with the same toolchain and compare the reported logic,
register and block RAM usage.

```bash
mrg synth examples/mpu6050/design.py
mrg synth examples/mpu6050/sampler.py
```

### Part 2 register map

| Byte | Access | Meaning |
| --- | --- | --- |
| 0x00 | W / R | Write 1 while idle to clear the FIFO and start, 0 to stop. Read bit 0 for busy and bits 2:1 for error (0 OK, 1 NACK, 2 wrong ID, 3 stuck bus). |
| 0x04 | R | Frames available, including any partially read frame |
| 0x08 | R | FIFO port. Read five times per frame. Empty reads return zero. |
| 0x0C | R | Frames dropped since start |
| 0x10 | R | ID `0x494D5532` (IMU2) |

The first word is a wrapping 32-bit design cycle count. The remaining four
words contain the 112 sensor bits, least significant word first, with 16
unused high bits. The first sensor byte is at bits 111:104. Only the fifth
read removes the frame. See `decode()` for the conversion to seven signed
16-bit values.
