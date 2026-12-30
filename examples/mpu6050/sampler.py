"""Part 2: autonomous MPU-6050 reader on J39, at a 50 MHz design clock.

One fixed-address I2C master. A quarter-bit tick drives the wire protocol;
a separate timer schedules bursts independently of the host and network.
"""

from amaranth import Cat, Const, Elaboratable, Module, Mux, ResetInserter, Signal
from amaranth.lib.fifo import SyncFIFOBuffered

SCL, SDA = 13, 12
PULL = " ".join(["DOWN"] * 12 + ["NONE", "NONE"])
QUARTER = 125  # 2.5 us at 50 MHz
PERIOD = 4000  # quarter ticks per 10 ms
WAKE_DELAY = 40000  # 100 ms
CONTROL, AVAILABLE, DATA, DROPPED, ID = range(5)
RECOVER, IDENTIFY, WAKE, SAMPLE, SLEEP = range(5)
NACK, WRONG_ID, BUS_STUCK = 1, 2, 3


class MpuSampler(Elaboratable):
    def __init__(self):
        self.wb_cyc = Signal()
        self.wb_stb = Signal()
        self.wb_we = Signal()
        self.wb_adr = Signal(3)
        self.wb_dat_w = Signal(32)
        self.wb_sel = Signal(4)
        self.wb_dat_r = Signal(32)
        self.wb_ack = Signal()
        self.gpio_i = Signal(14, attrs={"mrg_gpio_pull": PULL})
        self.gpio_o = Signal(14)
        self.gpio_oe = Signal(14)

    def elaborate(self, platform):
        m = Module()
        scl_low, sda_low = Signal(), Signal()
        scl, sda = self.gpio_i[SCL], self.gpio_i[SDA]
        m.d.comb += [
            self.gpio_o.eq(0),
            self.gpio_oe.eq((scl_low << SCL) | (sda_low << SDA)),
        ]

        # Reading DATA advances one word. Keep the entire frame in the FIFO
        # until word five, even if more samples arrive between bus reads.
        busy, stopping = Signal(), Signal()
        error = Signal(2)
        dropped = Signal(32)
        req = self.wb_cyc & self.wb_stb & ~self.wb_ack
        command = req & self.wb_we & (self.wb_adr == CONTROL)
        start = command & self.wb_dat_w[0] & ~busy
        fifo = SyncFIFOBuffered(width=160, depth=65)
        m.submodules.frames = ResetInserter(start)(fifo)
        word = Signal(range(5))
        m.d.sync += self.wb_ack.eq(req)
        with m.If(command & ~self.wb_dat_w[0] & busy):
            m.d.sync += stopping.eq(1)
        with m.If(req & ~self.wb_we):
            m.d.sync += self.wb_dat_r.eq(0)
            with m.Switch(self.wb_adr):
                with m.Case(CONTROL):
                    m.d.sync += self.wb_dat_r.eq(Cat(busy, error))
                with m.Case(AVAILABLE):
                    m.d.sync += self.wb_dat_r.eq(fifo.level)
                with m.Case(DATA):
                    with m.If(fifo.r_rdy):
                        m.d.sync += [
                            self.wb_dat_r.eq(fifo.r_data.word_select(word, 32)),
                            word.eq(Mux(word == 4, 0, word + 1)),
                        ]
                        m.d.comb += fifo.r_en.eq(word == 4)
                with m.Case(DROPPED):
                    m.d.sync += self.wb_dat_r.eq(dropped)
                with m.Case(ID):
                    m.d.sync += self.wb_dat_r.eq(0x494D5532)  # IMU2

        divider = Signal(range(QUARTER))
        tick = divider == QUARTER - 1
        m.d.sync += divider.eq(Mux(tick, 0, divider + 1))
        cycles, timestamp = Signal(32), Signal(32)
        m.d.sync += cycles.eq(cycles + 1)
        delay = Signal(range(WAKE_DELAY + 1))
        with m.If(tick & (delay != 0)):
            m.d.sync += delay.eq(delay - 1)

        op = Signal(range(5))
        reading = (op == IDENTIFY) | (op == SAMPLE)
        # Byte 0: address+W, 1: register, 2: address+R or write data.
        # Bytes 3..16: data from the device, most significant byte first.
        byte = Signal(range(17))
        bit = Signal(range(9))  # ninth clock is the ACK
        receiving = byte >= 3
        last = (op == IDENTIFY) | (byte == 16)
        tx = Signal(8)
        rx = Signal(112)
        m.d.comb += fifo.w_data.eq(Cat(timestamp, rx, Const(0, 16)))

        # A released SCL must actually rise. Allow clock stretching, but
        # release both lines and report a fault after 1 ms of waiting.
        stretch = Signal(range(400))

        def wait_for_scl():
            # Called only in states that hold SCL released.
            with m.If(tick):
                with m.If(scl):
                    m.d.sync += stretch.eq(0)
                with m.Elif(stretch == 399):
                    m.d.sync += [
                        busy.eq(0),
                        error.eq(BUS_STUCK),
                        stretch.eq(0),
                        scl_low.eq(0),
                        sda_low.eq(0),
                    ]
                    m.next = "IDLE"
                with m.Else():
                    m.d.sync += stretch.eq(stretch + 1)

        with m.FSM():
            with m.State("IDLE"):
                with m.If(start):
                    m.d.sync += [
                        busy.eq(1),
                        stopping.eq(0),
                        error.eq(0),
                        dropped.eq(0),
                        word.eq(0),
                        op.eq(RECOVER),
                        bit.eq(0),
                        delay.eq(0),
                    ]
                    m.next = "RECOVERY_LOW"
            with m.State("RECOVERY_LOW"):
                with m.If(tick):
                    m.d.sync += scl_low.eq(1)
                    m.next = "LOW"
            with m.State("WAIT"):
                # START runs one tick later. Account for that tick here.
                with m.If(tick & (delay <= 1)):
                    with m.If(stopping & (op == SAMPLE)):
                        m.d.sync += op.eq(SLEEP)
                    m.next = "START"
            with m.State("START"):
                with m.If(tick):
                    with m.If(~scl | ~sda):
                        m.d.sync += [busy.eq(0), error.eq(BUS_STUCK)]
                        m.next = "IDLE"
                    with m.Else():
                        m.d.sync += [
                            sda_low.eq(1),
                            byte.eq(0),
                            tx.eq(0xD0),
                            bit.eq(0),
                        ]
                        with m.If(op == SAMPLE):
                            m.d.sync += [timestamp.eq(cycles), delay.eq(PERIOD - 1)]
                        m.next = "START_SETUP"
            # Two quarter ticks for START hold and STOP/restart setup.
            with m.State("START_SETUP"):
                with m.If(tick):
                    m.next = "START_HOLD"
            with m.State("START_HOLD"):
                with m.If(tick):
                    m.d.sync += scl_low.eq(1)
                    m.next = "LOW"
            with m.State("LOW"):
                with m.If(tick):
                    m.d.sync += scl_low.eq(1)
                    with m.If(op == RECOVER):
                        m.d.sync += sda_low.eq(0)
                    with m.Elif(receiving):
                        # ACK all but the last received byte.
                        m.d.sync += sda_low.eq((bit == 8) & ~last)
                    with m.Else():
                        m.d.sync += sda_low.eq((bit != 8) & ~tx[7])
                    m.next = "RISE"
            with m.State("RISE"):
                with m.If(tick):
                    m.d.sync += scl_low.eq(0)
                    m.next = "HIGH"
            with m.State("HIGH"):
                wait_for_scl()
                with m.If(tick & scl):
                    with m.If(op != RECOVER):
                        with m.If(bit != 8):
                            with m.If(receiving):
                                m.d.sync += rx.eq(Cat(sda, rx[:111]))
                            with m.Else():
                                m.d.sync += tx.eq(tx << 1)
                        with m.Elif(~receiving & sda):
                            m.d.sync += error.eq(NACK)
                    m.next = "FALL"
            with m.State("FALL"):
                with m.If(tick):
                    m.d.sync += scl_low.eq(1)
                    m.next = "LOW"
                    with m.If(bit != 8):
                        m.d.sync += bit.eq(bit + 1)
                    with m.Else():
                        m.d.sync += bit.eq(0)
                        with m.If((op == RECOVER) | (error != 0)):
                            m.next = "STOP_LOW"
                        with m.Elif(byte == 0):
                            m.d.sync += [
                                byte.eq(1),
                                tx.eq(
                                    Mux(
                                        op == IDENTIFY,
                                        0x75,
                                        Mux(op == SAMPLE, 0x3B, 0x6B),
                                    )
                                ),
                            ]
                        with m.Elif(byte == 1):
                            m.d.sync += byte.eq(2)
                            with m.If(reading):
                                m.d.sync += tx.eq(0xD1)
                                m.next = "RELEASE_SDA"
                            with m.Else():
                                m.d.sync += tx.eq(Mux(op == WAKE, 0, 0x40))
                        with m.Elif(~reading | (receiving & last)):
                            m.next = "STOP_LOW"
                        with m.Else():
                            m.d.sync += byte.eq(byte + 1)
            with m.State("RELEASE_SDA"):
                with m.If(tick):
                    m.d.sync += sda_low.eq(0)
                    m.next = "RESTART_RISE"
            with m.State("RESTART_RISE"):
                with m.If(tick):
                    m.d.sync += scl_low.eq(0)
                    m.next = "RESTART_SETUP"
            with m.State("RESTART_SETUP"):
                wait_for_scl()
                with m.If(tick & scl):
                    m.next = "RESTART"
            with m.State("RESTART"):
                wait_for_scl()
                with m.If(tick & scl):
                    m.d.sync += sda_low.eq(1)
                    m.next = "START_SETUP"
            with m.State("STOP_LOW"):
                with m.If(tick):
                    m.d.sync += sda_low.eq(1)
                    m.next = "STOP_RISE"
            with m.State("STOP_RISE"):
                with m.If(tick):
                    m.d.sync += scl_low.eq(0)
                    m.next = "STOP_SETUP"
            with m.State("STOP_SETUP"):
                wait_for_scl()
                with m.If(tick & scl):
                    m.next = "STOP"
            with m.State("STOP"):
                wait_for_scl()
                with m.If(tick & scl):
                    m.d.sync += sda_low.eq(0)
                    m.next = "FINISH"
            with m.State("FINISH"):
                with m.If(tick):
                    m.next = "WAIT"
                    with m.If((error != 0) | (op == SLEEP)):
                        m.d.sync += busy.eq(0)
                        m.next = "IDLE"
                    with m.Elif(op == RECOVER):
                        m.d.sync += op.eq(IDENTIFY)
                    with m.Elif(op == IDENTIFY):
                        with m.If(rx[:8] != 0x68):
                            m.d.sync += [error.eq(WRONG_ID), busy.eq(0)]
                            m.next = "IDLE"
                        with m.Else():
                            m.d.sync += op.eq(WAKE)
                    with m.Elif(op == WAKE):
                        m.d.sync += [op.eq(SAMPLE), delay.eq(WAKE_DELAY)]
                    with m.Else():
                        with m.If(fifo.w_rdy):
                            m.d.comb += fifo.w_en.eq(1)
                        with m.Else():
                            m.d.sync += dropped.eq(dropped + 1)

        return m
