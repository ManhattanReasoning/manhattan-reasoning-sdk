// Verilator harness for doom_top (examples/doom) with a model of the
// platform's flash read engine (the spiflash_rd_* ports).
//
//   doom_sim +flash=IMG [+lat=N] [+bpc=N] [+pf=N] selftest
//       IMG is a 16 MB flash image (the session image at 0x100000). Boots the
//       test program (sim/test) and checks: console, the framebuffer through
//       the SDK-facing page window, dirty bits, keyboard events, the frame
//       gate (6 frames handed over whole, in order, through sweeps like the
//       host's), gate off/auto, CPU reset control, and that nothing reads
//       below flash 0x100000.
//   doom_sim +flash=IMG doom [+frames=N] [+gate=0|1|2] [+ppm=FILE] [+play]
//       runs the real engine (an image from build_image.sh, at 0x100000 of
//       a 16 MB file) until it has finished N frames; with +gate=0/2 this
//       side sweeps like the host agent and checks every delivered frame.
//   doom_sim +flash=IMG
//       the stdin/stdout protocol of examples/vga_pong/sim_main.cpp (W/F/R/T/Q).
//
// SPDX-License-Identifier: MIT
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <string>
#include <vector>

#include "Vdoom_top.h"
#include "verilated.h"

static VerilatedContext* ctx;
static Vdoom_top* top;
static uint64_t cycle_no = 0;

// ---------------------------------------------------------------- flash engine
// A model of the platform's read engine as the design sees it (spiflash_rd_*
// ports, mrg-sandbox firmware/HARDWARE.md): after a probe it reports quad
// mode and status 0x40; a request (start while ready) is answered after
// +lat=N cycles (default 300: ~40 SCK of command/address/dummy plus the
// clock-domain crossings, in 85 MHz user cycles) with one byte every +bpc=N
// cycles (default 7: 12.5 MB/s at 85 MHz), each held until acked.
struct Engine {
    std::vector<uint8_t> mem;
    int lat = 300, bpc = 7, probe = 200;
    bool busy = false;
    uint32_t addr = 0, left = 0;
    uint64_t next_at = 0;
    uint64_t requests = 0, bytes = 0, low_reads = 0;
    void drive() {
        top->spiflash_rd_mode = cycle_no >= (uint64_t)probe ? 2 : 0;
        top->spiflash_rd_status = cycle_no >= (uint64_t)probe ? 0x40 : 0;
        top->spiflash_rd_ready = cycle_no >= (uint64_t)probe && !busy;
        top->spiflash_rd_valid = busy && left && cycle_no >= next_at;
        top->spiflash_rd_data = mem[addr & 0xFFFFFF];
    }
    // sample the design's outputs at the clock edge (before eval)
    void edge() {
        if (top->spiflash_rd_valid && top->spiflash_rd_ack) {
            addr++; bytes++;
            if (--left == 0) { busy = false; next_at = cycle_no + 4; }
            else next_at = cycle_no + bpc;
        } else if (top->spiflash_rd_ready && top->spiflash_rd_start) {
            busy = true;
            addr = top->spiflash_rd_addr;
            left = top->spiflash_rd_len;
            if (addr < 0x100000) low_reads++;
            requests++;
            next_at = cycle_no + lat;
            if (!left) busy = false;
        }
    }
} engine;

static void tick() {
    engine.drive();
    top->clk = 0;
    top->eval();
    ctx->timeInc(1);
    engine.edge();
    top->clk = 1;
    top->eval();
    ctx->timeInc(1);
    cycle_no++;
}

static void die(const char* what, unsigned word) {
    fprintf(stderr, "wishbone contract violation: %s (word %u)\n", what, word);
    exit(2);
}

static unsigned access(unsigned word, bool we, unsigned dat) {
    top->wb_cyc = 1;
    top->wb_stb = 1;
    top->wb_we = we;
    top->wb_adr = word;
    top->wb_dat_w = dat;
    top->wb_sel = 0xF;
    top->eval();
    if (top->wb_ack) die("ack high before the request", word);
    tick();
    if (!top->wb_ack) die("no ack one cycle after cyc & stb", word);
    unsigned val = top->wb_dat_r;
    top->wb_stb = 0;
    top->wb_cyc = 0;
    top->wb_we = 0;
    tick();
    if (top->wb_ack) die("ack still high after stb dropped", word);
    return val;
}
static unsigned rd(unsigned byte) { return access(byte / 4, false, 0); }
static void wr(unsigned byte, unsigned v) { access(byte / 4, true, v); }

// ---------------------------------------------------------------- self test
static std::string console;
static void drain_console() {
    for (;;) {
        unsigned v = rd(0x018);
        if (!(v & 0x100)) break;
        console.push_back((char)(v & 0xFF));
        fputc(v & 0xFF, stdout);
    }
    fflush(stdout);
}
static bool run_until_mbox(unsigned mask, unsigned want, uint64_t max_cycles) {
    uint64_t start = cycle_no;
    while (cycle_no - start < max_cycles) {
        for (int i = 0; i < 2000; i++) tick();
        drain_console();
        if ((rd(0x020) & mask) == want) return true;
    }
    return false;
}
static uint8_t pattern(int x, int y) { return (uint8_t)((x + 2 * y) ^ (y << 3)); }

static std::vector<uint8_t> read_frame() {
    std::vector<uint8_t> px;
    unsigned layout = rd(0x310);
    unsigned pages = layout >> 16, wpp = layout & 0xFFFF;
    for (unsigned p = 0; p < pages; p++) {
        wr(0x318, p);
        for (unsigned w = 0; w < wpp; w++) {
            unsigned v = rd(0x400 + 4 * w);
            for (int b = 0; b < 4; b++) px.push_back(v >> (8 * b));
        }
    }
    px.resize(320 * 200);
    return px;
}

static int fails = 0;
#define CHECK(c, ...) do { if (!(c)) { fails++; printf("FAIL: " __VA_ARGS__); printf("\n"); } \
                           else { printf("ok:   " __VA_ARGS__); printf("\n"); } } while (0)

static void key(int code, bool down) { wr(0x31C, (down ? 0x100 : 0) | code); }

static int selftest() {
    uint64_t t0 = cycle_no;
    bool booted = run_until_mbox(0xFFFF0000, 0x600D0000, 40000000);
    CHECK(booted, "CPU booted from flash and reported (cycles %llu)",
          (unsigned long long)(cycle_no - t0));
    if (!booted) return 1;
    unsigned mbox = rd(0x020);
    CHECK((mbox & 0xFFFF) == 0, "CPU self-checks: error bits %x", mbox & 0xFFFF);
    CHECK(rd(0x000) == 0x444F4F4D, "host ID DOOM");
    CHECK(rd(0x04C) == 42, "FRAME register written by the CPU reads back on the host side");
    unsigned st = rd(0x00C);
    printf("      status %08x engine reqs %u (model %llu) bytes %u hits %u stream %u wait %u\n",
           st, rd(0x034), (unsigned long long)engine.requests, rd(0x060), rd(0x054), rd(0x058),
           rd(0x05C));
    CHECK(((st >> 16) & 3) == 2 && ((st >> 8) & 0xFF) == 0x40, "engine mode quad, status 0x40");
    CHECK(rd(0x300) == 0x4D564741, "adapter magic MVGA at 0x300");
    CHECK(rd(0x308) == ((320u << 16) | 200), "geometry 320x200");
    CHECK(rd(0x310) == ((63u << 16) | 256), "layout 63 pages x 256 words");

    unsigned d0 = rd(0x340), d1 = rd(0x344);
    CHECK(d0 == 0xFFFFFFFF && d1 == 0x7FFFFFFF, "dirty bitmap all set (%08x %08x)", d0, d1);
    CHECK(rd(0x340) == 0 && rd(0x344) == 0, "dirty bitmap cleared by reading");

    std::vector<uint8_t> f = read_frame();
    int bad = 0;
    for (int y = 0; y < 200; y++)
        for (int x = 0; x < 320; x++)
            if (f[y * 320 + x] != pattern(x, y)) bad++;
    CHECK(bad == 0, "framebuffer pattern via the page window (%d bad pixels)", bad);

    key('a', true);
    bool got = run_until_mbox(0xFFFFFFFF, 0x4B000000 | 0x100 | 'a', 2000000);
    CHECK(got, "CPU saw key 'a' pressed");
    for (int i = 0; i < 20; i++) tick();
    CHECK((rd(0x320 + 4 * ('a' / 32)) >> ('a' % 32) & 1) == 1, "KEYS shows 'a' held");
    key('a', false);
    got = run_until_mbox(0xFFFFFFFF, 0x4B000000 | 'a', 2000000);
    CHECK(got, "CPU saw key 'a' released");
    d0 = rd(0x340); d1 = rd(0x344);
    CHECK((d0 & 0x1F) == 0x1F, "dirty pages after the square: %08x %08x", d0, d1);
    f = read_frame();
    bad = 0;
    for (int y = 0; y < 200; y++)
        for (int x = 0; x < 320; x++) {
            uint8_t want = (x < 16 && y < 16) ? 0xFF : pattern(x, y);
            if (f[y * 320 + x] != want) bad++;
        }
    CHECK(bad == 0, "white square drawn on key 'a' (%d bad pixels)", bad);

    // ---- Frame gate, capture mode: the test program draws NG frames, each
    // filled with its number, through the engine's mailbox protocol. This
    // side sweeps like the host agent: DIRTY (2 words), then for each dirty
    // page two 128-word halves, each after a PAGE write.
    const int NG = 6;
    wr(0x080, 2);                      // gate on
    wr(0x084, 400);
    key('g', true);
    std::vector<int> seen;
    int torn = 0, polls = 0;
    uint64_t tg = cycle_no;
    while (cycle_no - tg < 20000000) {
        for (int i = 0; i < 300; i++) tick();
        polls++;
        unsigned w0 = rd(0x340), w1 = rd(0x344);
        if (w0 || w1) {
            CHECK(w0 == 0xFFFFFFFF && w1 == 0x7FFFFFFF, "gate: all pages dirty (%08x %08x)", w0, w1);
            std::vector<uint8_t> px;
            for (unsigned p = 0; p < 63; p++)
                for (unsigned h = 0; h < 2; h++) {
                    wr(0x318, p);
                    for (unsigned w = 0; w < 128; w++) {
                        unsigned v = rd(0x400 + 4 * (128 * h + w));
                        for (int b = 0; b < 4; b++) px.push_back(v >> (8 * b));
                    }
                }
            px.resize(64000);
            int v = px[0];
            for (int i = 1; i < 64000; i++) if (px[i] != v) { torn++; break; }
            seen.push_back(v);
        }
        if ((rd(0x020) >> 24) == 0x47) break;
    }
    std::string ids;
    for (int v : seen) ids += " " + std::to_string(v);
    bool consecutive = (int)seen.size() == NG;
    for (int i = 0; i < (int)seen.size(); i++) if (seen[i] != i + 1) consecutive = false;
    CHECK(consecutive && torn == 0, "gate: %d frames, ids%s, torn %d (%d polls)",
          (int)seen.size(), ids.c_str(), torn, polls);
    unsigned fifo_n = rd(0x0AC);
    std::string fids;
    bool fifo_ok = fifo_n == (unsigned)NG;
    for (unsigned i = 0; i < fifo_n; i++) {
        unsigned e = rd(0x0A8);
        fids += " " + std::to_string(e & 0x7FFFFFFF);
        if (e != (0x80000000u | (i + 1))) fifo_ok = false;
    }
    CHECK(fifo_ok, "gate FIFO: %u entries:%s", fifo_n, fids.c_str());
    printf("      holds %u delivered %u skipped %u aborted %u engine timeouts %u tears %u held cycles %u\n",
           rd(0x08C), rd(0x090), rd(0x094), rd(0x098), rd(0x09C), rd(0x0A0), rd(0x0A4));
    CHECK(rd(0x090) == (unsigned)NG && rd(0x094) == 0 && rd(0x098) == 0 && rd(0x09C) == 0 &&
          rd(0x0A0) == 0, "gate counters: delivered %d, nothing skipped, aborted, timed out or torn", NG);
    CHECK((rd(0x020) >> 24) == 0x47 && (rd(0x020) & 0xFFFF) == 0, "test program finished the gate run (%08x)",
          rd(0x020));
    key('g', false);

    // Gate off: the same run does not wait for anyone.
    wr(0x080, 1);
    unsigned del0 = rd(0x090);
    key('g', true);
    got = run_until_mbox(0xFF000000, 0x47000000, 5000000);
    CHECK(got && rd(0x090) == del0 && (rd(0x020) & 0xFFFF) == 0, "gate off: frames run free");
    key('g', false);
    // Auto mode with no poller: also free running.
    wr(0x080, 0);
    wr(0x024, 1);                      // 1 cycle per "us": the 200 ms poll window passes quickly
    for (int i = 0; i < 250000; i++) tick();
    CHECK((rd(0x088) & 8) == 0, "gate auto: off once nobody has polled for 200 ms");
    key('h', true);
    got = run_until_mbox(0xFF000000, 0x47000000, 5000000);
    CHECK(got && rd(0x090) == del0, "gate auto, nobody polling: frames run free");
    key('h', false);
    wr(0x024, 85);

    // CPU reset control
    wr(0x008, 0);
    for (int i = 0; i < 100; i++) tick();
    CHECK((rd(0x00C) & 1) == 0, "CPU held in reset by CPU_CTRL=0");
    CHECK(rd(0x020) == 0, "CPU_MBOX cleared while held");
    wr(0x008, 1);
    t0 = cycle_no;
    booted = run_until_mbox(0xFFFF0000, 0x600D0000, 40000000);
    CHECK(booted && (rd(0x020) & 0xFFFF) == 0, "CPU restarted by CPU_CTRL=1 (cycles %llu)",
          (unsigned long long)(cycle_no - t0));

    CHECK(engine.low_reads == 0, "no engine read below flash 0x100000");
    printf("      engine requests %llu bytes %llu; L2 hits %u stream %u\n",
           (unsigned long long)engine.requests, (unsigned long long)engine.bytes, rd(0x054), rd(0x058));
    printf(fails ? "SELFTEST FAILED (%d)\n" : "SELFTEST PASSED\n", fails);
    return fails ? 1 : 0;
}

// ---------------------------------------------------------------- doom run
// doom_sim +flash=IMG doom [+frames=N] [+gate=0|1|2] [+ppm=FILE]: run the
// engine until it has finished N frames (FRAME register), printing its
// console. With +gate=0 or 2 this side polls DIRTY every 20k cycles and
// sweeps like the host agent; every delivered frame is checked against the
// FIFO of frame numbers, and the last one is written to FILE.
static int doom_run() {
    const char* a;
    unsigned want = 30, gmode = 1;
    if ((a = ctx->commandArgsPlusMatch("frames=")) && *a) want = atoi(a + 8);
    if ((a = ctx->commandArgsPlusMatch("gate=")) && *a) gmode = atoi(a + 6);
    std::string ppm_s;
    if ((a = ctx->commandArgsPlusMatch("ppm=")) && *a) ppm_s = a + 5;
    const char* ppm = ppm_s.empty() ? nullptr : ppm_s.c_str();
    bool play = ctx->commandArgsPlusMatch("play")[0] != 0;
    bool verbose = ctx->commandArgsPlusMatch("verbose")[0] != 0;
    unsigned long loops = 0;
    wr(0x080, gmode);
    int delivered = 0, bad = 0, step = 0;
    uint64_t next_key = 0, tm = 0;
    unsigned fm = 0;
    static const int seq[] = {0x1B, 0x0D, 0x0D, 0x0D};
    unsigned last_id = 0;
    std::vector<uint8_t> px;
    uint64_t t0 = cycle_no, tf = 0;
    unsigned f0 = 0;
    for (;;) {
        for (int i = 0; i < 20000; i++) tick();
        drain_console();
        unsigned fr = rd(0x04C) & 0x7FFFFFFF;
        if (fr >= 1 && !f0) { f0 = fr; tf = cycle_no; }
        if (play && fr >= 3 && step < 4 && cycle_no >= next_key) {
            key(seq[step], true); for (int i = 0; i < 5000000; i++) tick(); key(seq[step], false);
            printf("[sim] key %02x at frame %u cycle %llu kq-free?\n", seq[step], fr, (unsigned long long)cycle_no); step++; next_key = cycle_no + 40000000;
            if (step == 4) printf("[sim] new game keys sent at frame %u\n", fr);
        }
        if (play && step == 4 && !fm && cycle_no >= next_key + 150000000) {
            key('w', true); fm = fr; tm = cycle_no;
            printf("[sim] walking from frame %u\n", fr);
        }
        if (gmode != 1) {
            unsigned w0 = rd(0x340), w1 = rd(0x344);
            if (rd(0x088) & 8) {           // gate on: a sweep gets all or nothing
                if ((w0 || w1) && !(w0 == 0xFFFFFFFF && w1 == 0x7FFFFFFF)) bad++;
            }
            if (w0 || w1) {
                px.clear();
                for (unsigned p = 0; p < 63; p++)
                    for (unsigned h = 0; h < 2; h++) {
                        wr(0x318, p);
                        for (unsigned w = 0; w < 128; w++) {
                            unsigned v = rd(0x400 + 4 * (128 * h + w));
                            for (int b = 0; b < 4; b++) px.push_back(v >> (8 * b));
                        }
                    }
                unsigned n = rd(0x0AC);
                for (unsigned i = 0; i < n; i++) {
                    unsigned e = rd(0x0A8) & 0x7FFFFFFF;
                    if (last_id && e != last_id + 1) {
                        printf("frame id gap: %u after %u\n", e, last_id);
                        bad++;
                    }
                    last_id = e;
                    delivered++;
                }
            }
        }
        if (fr >= want) break;
        if (verbose && ++loops % 2500 == 0)
            printf("[sim] cycle %llu frame %u cmds %u hits %u stream %u wait %u\n",
                   (unsigned long long)cycle_no, fr, rd(0x034), rd(0x054), rd(0x058), rd(0x05C));
        if (cycle_no - t0 > 4000000000ull) { printf("timeout at frame %u\n", fr); return 1; }
    }
    unsigned fr = rd(0x04C) & 0x7FFFFFFF;
    if (fm) { f0 = fm; tf = tm; }
    double cpf = f0 && fr > f0 ? (double)(cycle_no - tf) / (fr - f0) : 0;
    printf("\nframes %u in %llu cycles; %.0f cycles/frame after frame %u (%.2f fps at 85 MHz)\n", fr,
           (unsigned long long)(cycle_no - t0), cpf, f0, cpf ? 85e6 / cpf : 0);
    printf("engine requests %u bytes %u; L2 hits %u stream %u wait %u\n", rd(0x034), rd(0x060),
           rd(0x054), rd(0x058), rd(0x05C));
    printf("gate: holds %u delivered %u (seen %d, last id %u) skipped %u aborted %u eng-timeouts %u tears %u held %u cycles; bad %d\n",
           rd(0x08C), rd(0x090), delivered, last_id, rd(0x094), rd(0x098), rd(0x09C), rd(0x0A0), rd(0x0A4), bad);
    if (gmode == 1) { wr(0x080, 1); px = read_frame(); }
    if (ppm && px.size() >= 64000) {
        FILE* fp = fopen(ppm, "wb");
        fprintf(fp, "P6 320 200 255\n");
        for (int i = 0; i < 64000; i++) {
            uint8_t c = px[i];
            uint8_t rgb[3] = {(uint8_t)((c >> 5) * 255 / 7), (uint8_t)(((c >> 2) & 7) * 255 / 7),
                              (uint8_t)((c & 3) * 255 / 3)};
            fwrite(rgb, 1, 3, fp);
        }
        fclose(fp);
    }
    return bad || rd(0x0A0) ? 1 : 0;
}

// ---------------------------------------------------------------- protocol
static int protocol() {
    char cmd[4];
    unsigned word, n;
    while (scanf("%3s", cmd) == 1) {
        if (cmd[0] == 'Q') break;
        if (cmd[0] == 'T') {
            if (scanf("%u", &n) != 1) return 3;
            for (unsigned i = 0; i < n; i++) tick();
            printf("ok\n");
            fflush(stdout);
            continue;
        }
        if (scanf("%u %u", &word, &n) != 2) return 3;
        if (cmd[0] == 'W' || cmd[0] == 'F') {
            for (unsigned i = 0; i < n; i++) {
                unsigned v;
                if (scanf("%x", &v) != 1) return 3;
                access(cmd[0] == 'W' ? word + i : word, true, v);
            }
            printf("ok\n");
        } else if (cmd[0] == 'R') {
            for (unsigned i = 0; i < n; i++)
                printf(i ? " %x" : "%x", access(word + i, false, 0));
            printf("\n");
        } else {
            return 3;
        }
        fflush(stdout);
    }
    return 0;
}

int main(int argc, char** argv) {
    ctx = new VerilatedContext;
    ctx->commandArgs(argc, argv);
    const char* img = ctx->commandArgsPlusMatch("flash=");
    if (!img || !*img) { fprintf(stderr, "need +flash=IMAGE\n"); return 3; }
    const char* path = img + strlen("+flash=");
    FILE* fp = fopen(path, "rb");
    if (!fp) { perror(path); return 3; }
    engine.mem.assign(16 << 20, 0xFF);
    size_t got = fread(engine.mem.data(), 1, engine.mem.size(), fp);
    fclose(fp);
    (void)got;
    const char* lat = ctx->commandArgsPlusMatch("lat=");
    if (lat && *lat) engine.lat = atoi(lat + 5);
    const char* bpc = ctx->commandArgsPlusMatch("bpc=");
    if (bpc && *bpc) engine.bpc = atoi(bpc + 5);
    bool self = false, doom = false;
    for (int i = 1; i < argc; i++) {
        if (!strcmp(argv[i], "selftest")) self = true;
        if (!strcmp(argv[i], "doom")) doom = true;
    }

    top = new Vdoom_top{ctx};
    top->rst = 1;
    for (int i = 0; i < 4; i++) tick();
    top->rst = 0;
    tick();
    const char* pf = ctx->commandArgsPlusMatch("pf=");
    if (pf && *pf) wr(0x010, atoi(pf + 4));
    int rc = self ? selftest() : doom ? doom_run() : protocol();
    top->final();
    delete top;
    delete ctx;
    return rc;
}
