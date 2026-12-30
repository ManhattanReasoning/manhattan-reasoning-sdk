"""Run with mrg run examples/mpu6050/client_hardware.py from the SDK root."""

import struct
import time

import manhattan_reasoning_gym as mrg

CLOCK_HZ = 50_000_000
BATCH = 20
ERRORS = {1: "I2C NACK", 2: "unexpected WHO_AM_I", 3: "I2C bus stuck"}


class Regs(mrg.cloud.RegisterMap):
    CONTROL = 0x00
    AVAILABLE = 0x04
    DATA = 0x08
    DROPPED = 0x0C
    ID = 0x10


app = mrg.cloud.App(
    "mpu6050-hardware",
    design="examples/mpu6050/sampler.py",
    registers=Regs,
    peripherals=["mpu6050"],
    sys_clk_freq=CLOCK_HZ,
)


def decode(words):
    """A frame starts with a clock count, then four low-word-first payload words."""
    for i in range(0, len(words), 5):
        payload = struct.pack("<4I", *words[i + 1 : i + 5])
        # The first byte shifted in is the most significant of the 14 bytes.
        yield words[i], struct.unpack(">7h", payload[:14][::-1])


def running():
    status = app.read(Regs.CONTROL)
    if status >> 1:
        raise RuntimeError(ERRORS[status >> 1])
    return bool(status & 1)


def read_batch():
    deadline = time.monotonic() + 5
    while app.read(Regs.AVAILABLE) < BATCH:
        if not running():
            raise RuntimeError("sampler stopped unexpectedly")
        if time.monotonic() >= deadline:
            raise TimeoutError("waiting for sensor samples")
        time.sleep(0.05)
    return decode(app.read_fifo(Regs.DATA, 5 * BATCH))


@app.local_entrypoint()
def main():
    with app:
        if app.read(Regs.ID) != 0x494D5532:
            raise RuntimeError("expected the MPU-6050 hardware sampler")
        hz = app.design_clock_hz or CLOCK_HZ
        intervals = []
        previous = None
        app.write(Regs.CONTROL, 1)
        try:
            for _ in range(3):
                started = time.perf_counter()
                cpu_start = time.process_time()
                batch = list(read_batch())
                cpu_ms = (time.process_time() - cpu_start) * 1000
                elapsed_ms = (time.perf_counter() - started) * 1000
                for stamp, _values in batch:
                    if previous is not None:
                        cycles = (stamp - previous) & 0xFFFFFFFF
                        intervals.append(cycles * 1000 / hz)
                    previous = stamp
                # Print the newest reading in each batch.
                ax, ay, az, temp, gx, gy, gz = batch[-1][1]
                print(
                    f"accel g {ax / 16384:+.3f} {ay / 16384:+.3f} {az / 16384:+.3f}"
                    f"  gyro dps {gx / 131:+7.2f} {gy / 131:+7.2f} {gz / 131:+7.2f}"
                    f"  temp {temp / 340 + 36.53:.1f} C"
                    f"  {len(batch)} frames in {elapsed_ms:.1f} ms"
                    f", CPU {cpu_ms / len(batch):.2f} ms/frame"
                )
        finally:
            app.write(Regs.CONTROL, 0)
            deadline = time.monotonic() + 2
            while running():
                if time.monotonic() >= deadline:
                    raise TimeoutError("waiting for sensor sleep")
                time.sleep(0.01)
        print(
            f"{len(intervals) + 1} frames, burst spacing "
            f"{min(intervals):.3f}–{max(intervals):.3f} ms, "
            f"{app.read(Regs.DROPPED)} dropped"
        )
