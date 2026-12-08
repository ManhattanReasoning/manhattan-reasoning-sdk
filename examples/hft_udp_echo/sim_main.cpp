// Verilator harness: drives udp_echo_bench over Wishbone, one command per
// line on stdin, so udp_echo_sim.py can stand in for the cloud App.
//
//   W <word> <n> <v0> ... <vn-1>   burst write, incrementing word address
//   F <word> <n> <v0> ... <vn-1>   burst write, fixed word address
//   R <word> <n>                   burst read; prints n hex words on one line
//   Q                              quit
//
// Each access is a single Wishbone B4 classic cycle; the harness checks the
// contract (ack exactly one cycle after cyc & stb, and gone the cycle after
// stb drops) and exits non-zero if the design breaks it.
#include <cstdio>
#include <cstdlib>
#include <cstring>

#include "Vudp_echo_bench.h"
#include "verilated.h"

static VerilatedContext* ctx;
static Vudp_echo_bench* top;

static void tick() {
    top->clk = 0;
    top->eval();
    ctx->timeInc(1);
    top->clk = 1;
    top->eval();
    ctx->timeInc(1);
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

int main(int argc, char** argv) {
    ctx = new VerilatedContext;
    ctx->commandArgs(argc, argv);
    top = new Vudp_echo_bench{ctx};
    top->rst = 1;
    for (int i = 0; i < 4; i++) tick();
    top->rst = 0;
    tick();

    char cmd[4];
    unsigned word, n;
    while (scanf("%3s", cmd) == 1) {
        if (cmd[0] == 'Q') break;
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
    top->final();
    delete top;
    delete ctx;
    return 0;
}
