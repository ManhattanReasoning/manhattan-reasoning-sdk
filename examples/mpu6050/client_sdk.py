"""mpu6050: read an MPU-6050 (GY-521) on header J39 over I2C.

Run with:
    mrg run examples/mpu6050/client_sdk.py

Expects the module on J39: SCL on pin 17, SDA on pin 16, VCC and GND on the
header's 3.3 V and GND pins, address 0x68 (AD0 low). Only boards with the
module wired answer; elsewhere the address isn't ACKed and this says so.
"""

import sys
import time
from pathlib import Path

import manhattan_reasoning_gym as mrg

sys.path.insert(0, str(Path(__file__).resolve().parent))
from i2c import read_regs, recover, write_reg  # noqa: E402

SCL, SDA = 13, 12  # GPIO bits: J39 pin 17 (E13), J39 pin 16 (D13)
ADDR = 0x68
WHO_AM_I, PWR_MGMT_1, ACCEL_XOUT_H = 0x75, 0x6B, 0x3B
PLAY, ID = 256 * 4, 258 * 4


class Regs(mrg.cloud.RegisterMap):
    STEPS = 0x000
    PLAY = PLAY
    ID = ID


app = mrg.cloud.App(
    "mpu6050",
    design="examples/mpu6050/design.py",
    registers=Regs,
    peripherals=["mpu6050"],  # a board with the GY-521 on J39
)


def run(t):
    """Play one transaction; return (acks, data)."""
    app.write(Regs.STEPS, t.steps)
    app.write(Regs.PLAY, len(t.steps))
    while app.read(Regs.PLAY):
        pass
    samples = app.read(Regs.STEPS, count=len(t.steps))
    return t.decode(samples if isinstance(samples, list) else [samples])


def s16(hi, lo):
    v = hi << 8 | lo
    return v - 0x10000 if v & 0x8000 else v


@app.local_entrypoint()
def main():
    with app:
        assert app.read(Regs.ID) == 0x49324353, "the mpu6050 design is not loaded"
        run(recover(SCL, SDA))  # free the bus after the FPGA was (re)flashed

        acks, who = run(read_regs(SCL, SDA, ADDR, WHO_AM_I, 1))
        if not all(acks):
            print(f"no device ACKs at {ADDR:#04x}: no MPU-6050 wired to this board")
            return
        print(f"WHO_AM_I = {who[0]:#04x} (expect 0x68)")

        run(write_reg(SCL, SDA, ADDR, PWR_MGMT_1, 0x00))  # wake up
        time.sleep(0.1)
        try:
            for _ in range(5):
                started = time.perf_counter()
                cpu_start = time.process_time()
                b = []
                for reg in range(ACCEL_XOUT_H, ACCEL_XOUT_H + 14, 2):
                    acks, pair = run(read_regs(SCL, SDA, ADDR, reg, 2))
                    if not all(acks):
                        raise RuntimeError(f"I2C NACK reading register {reg:#04x}")
                    b += pair
                cpu_ms = (time.process_time() - cpu_start) * 1000
                elapsed_ms = (time.perf_counter() - started) * 1000
                ax, ay, az, temp, gx, gy, gz = (
                    s16(b[i], b[i + 1]) for i in range(0, 14, 2)
                )
                print(
                    f"accel g {ax / 16384:+.3f} {ay / 16384:+.3f} {az / 16384:+.3f}"
                    f"  gyro dps {gx / 131:+7.2f} {gy / 131:+7.2f} {gz / 131:+7.2f}"
                    f"  temp {temp / 340 + 36.53:.1f} C"
                    f"  read {elapsed_ms:.1f} ms, CPU {cpu_ms:.2f} ms/frame"
                )
                time.sleep(0.2)
        finally:
            run(write_reg(SCL, SDA, ADDR, PWR_MGMT_1, 0x40))  # back to sleep
