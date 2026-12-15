// Random stress test of doom_flash_rd against a model of the platform's
// flash read engine: random bursts, random single reads, conflicting lines,
// random engine latency and byte gaps, prefetch 0..3 changed on the fly.
// Every word returned is checked against the flash contents.
//   flash_rd_tb [+iters=N]
// SPDX-License-Identifier: MIT
#include <cstdio>
#include <cstdlib>
#include <string>
#include <vector>
#include "Vdoom_flash_rd.h"
#include "verilated.h"
static Vdoom_flash_rd* t;
static std::vector<uint8_t> mem(16 << 20);
static bool busy = false; static uint32_t ea = 0, left = 0; static long next_at = 0, cyc = 0;
static uint64_t rng = 88172645463325252ull;
static uint32_t rnd() { rng ^= rng << 13; rng ^= rng >> 7; rng ^= rng << 17; return (uint32_t)rng; }
static long reqs = 0;
static void tick() {
    t->spiflash_rd_mode = cyc > 20 ? 2 : 0;
    t->spiflash_rd_ready = cyc > 20 && !busy;
    t->spiflash_rd_valid = busy && left && cyc >= next_at;
    t->spiflash_rd_data = mem[ea & 0xFFFFFF];
    t->clk = 0; t->eval();
    if (t->spiflash_rd_valid && t->spiflash_rd_ack) {
        ea++; if (--left == 0) { busy = false; next_at = cyc + 1 + rnd() % 4; } else next_at = cyc + 1 + rnd() % 8;
    } else if (t->spiflash_rd_ready && t->spiflash_rd_start) {
        busy = true; ea = t->spiflash_rd_addr; left = t->spiflash_rd_len; next_at = cyc + 5 + rnd() % 60; reqs++;
    }
    t->clk = 1; t->eval(); cyc++;
}
static int errors = 0;
static void rd(uint32_t w) {
    t->wb_stb = 1; t->wb_we = 0; t->wb_adr = w;
    long c0 = cyc;
    do { tick(); if (cyc - c0 > 100000) { printf("next_at %ld valid %d ", next_at, t->spiflash_rd_valid); printf("ack %d len %u start %d ", t->spiflash_rd_ack, t->spiflash_rd_len, t->spiflash_rd_start); printf("hang at %x after %ld reqs cyc %ld busy %d left %u\n", w, reqs, cyc, busy, left); exit(2); } } while (!t->wb_ack);
    uint32_t got = t->wb_dat_r;
    uint32_t b = 0x100000 + 4 * w, want = mem[b & 0xFFFFFF] | mem[(b + 1) & 0xFFFFFF] << 8 |
                 mem[(b + 2) & 0xFFFFFF] << 16 | (uint32_t)mem[(b + 3) & 0xFFFFFF] << 24;
    if (got != want && errors++ < 10) printf("word %06x: got %08x want %08x (cycle %ld)\n", w, got, want, cyc);
    t->wb_stb = 0; if (rnd() % 3 == 0) tick();
    tick();
}
int main(int argc, char** argv) {
    Verilated::commandArgs(argc, argv);
    for (auto& b : mem) b = rnd();
    t = new Vdoom_flash_rd;
    t->rst = 1; t->cfg_pf = 1; for (int i = 0; i < 5; i++) tick(); t->rst = 0;
    long n = 0;
    long iters = 300000;
    {
        std::string v = Verilated::commandArgsPlusMatch("iters=");
        if (v.size() > 7) iters = atol(v.c_str() + 7);
    }
    for (long it = 0; it < iters; it++) {
        if (it % 5000 == 0) t->cfg_pf = rnd() % 4;
        uint32_t region = (rnd() % 4 == 0) ? 0x3FFFFF : 0x7FFF;   // conflicts in a 128 KB window
        uint32_t w = rnd() & region;
        int k = rnd() % 3;
        if (k == 0) { uint32_t base = w & ~7u; for (int i = 0; i < 8; i++) { rd(base + i); n++; } }
        else if (k == 1) { rd(w); n++; }
        else { uint32_t base = w & ~7u; for (int i = 0; i < 24; i++) { rd(base + i); n++; } }
    }
    printf("%ld reads, %ld engine requests, %ld cycles, hits %u stream %u: %d errors\n", n, reqs, cyc,
           t->stat_hits, t->stat_stream, errors);
    return errors != 0;
}
