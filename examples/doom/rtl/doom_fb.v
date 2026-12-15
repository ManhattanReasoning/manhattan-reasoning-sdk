`default_nettype none
// doom_fb: the Doom CPU's framebuffer, seen by the Manhattan Reasoning SDK
// exactly like mrw_vga_adapter (SDK examples/vga_pong/mrw_vga_adapter.v).
//
// Host side (the design's Wishbone slave port, reached by the SDK): the same
// register block and page window as mrw_vga_adapter, VERSION 1, so
// VgaLayout.detect(app), App.frames() and the virtual keyboard work
// unchanged:
//   0x300 MAGIC "MVGA"   0x304 VERSION 1   0x308 GEOMETRY W<<16|H
//   0x30C FORMAT 1 (RGB332, 4 px/word)      0x310 LAYOUT PAGES<<16|256
//   0x314 WINDOW 0x400   0x318 PAGE (RW)    0x31C KEY (W event / R last)
//   0x320-0x32C KEYS key_down[127:0]        0x340.. DIRTY (read clears)
//   0x400-0x7FC the 256 words of page PAGE
//
// Differences from mrw_vga_adapter:
//   * the drawing side is a 32-bit CPU port with byte enables (read and
//     write), so the CPU uses the framebuffer as Doom's screen buffer;
//   * frame gate support (doom_soc's gate, see there). While `gate` is set,
//     DIRTY reads all pages dirty exactly once per finished frame (`fresh`)
//     and nothing otherwise, so each dirty sweep the SDK makes either copies
//     one whole held frame or nothing. `deliver` pulses when a DIRTY read
//     hands out a fresh frame; `swept` goes high once every half page (the
//     host reads 128-word halves) has been read since then, in any order,
//     resends included.
//
// Memory: 16384 words (64 KB) as four byte lanes; WIDTH*HEIGHT must be
// <= 65536 (320x200 = 64000: 63 pages). CPU word address w is pixel 4w..4w+3.
//
// SPDX-License-Identifier: MIT
module doom_fb #(
    parameter WIDTH  = 320,
    parameter HEIGHT = 200,
    parameter BASE   = 9'h0C0
) (
    input  wire         clk,
    input  wire         rst,

    // CPU port (Wishbone classic slave, already decoded)
    input  wire         cpu_stb,
    input  wire         cpu_we,
    input  wire [13:0]  cpu_adr,
    input  wire [3:0]   cpu_sel,
    input  wire [31:0]  cpu_dat_w,
    output wire [31:0]  cpu_dat_r,
    output reg          cpu_ack,
    output wire         cpu_write,          // a CPU write this cycle

    // Frame gate
    input  wire         gate,               // gate mode (DIRTY = fresh frames only)
    input  wire         fresh,              // a held frame waits for a sweep
    output wire         dirty_poll,         // a DIRTY word 0 read
    output wire         deliver,            // ... that handed out the fresh frame
    output wire         swept,              // all of it read since `deliver`

    // Virtual keyboard
    output reg  [127:0] key_down,
    output reg          key_event,
    output reg  [7:0]   key_code,
    output reg          key_pressed,

    // Host Wishbone slave
    input  wire         wb_cyc,
    input  wire         wb_stb,
    input  wire         wb_we,
    input  wire [8:0]   wb_adr,
    input  wire [31:0]  wb_dat_w,
    output wire [31:0]  wb_dat_r,
    output reg          wb_ack,
    output wire         wb_claim
);
    localparam PIXELS = WIDTH * HEIGHT;
    localparam WORDS  = (PIXELS + 3) / 4;
    localparam PAGES  = (WORDS + 255) / 256;
    localparam DEPTH  = 16384;
    localparam DIRTY_WORDS = 2;              // 64 page bits
    localparam [31:0] MAGIC = 32'h4D564741;
    localparam [63:0] ALL = (64'd1 << PAGES) - 64'd1;

    // ---- Byte lanes: one write port (CPU) and ONE read port, shared: a host
    // window read takes it (the host must be answered in one cycle), a CPU
    // read waits a cycle when they collide.
    reg [7:0] lane0 [0:DEPTH-1];
    reg [7:0] lane1 [0:DEPTH-1];
    reg [7:0] lane2 [0:DEPTH-1];
    reg [7:0] lane3 [0:DEPTH-1];

`ifdef DOOM_FB_INIT
    integer i;
    initial for (i = 0; i < DEPTH; i = i + 1) begin
        lane0[i] = 8'h00; lane1[i] = 8'h00; lane2[i] = 8'h00; lane3[i] = 8'h00;
    end
`endif

    // ---- Host bus decode --------------------------------------------------
    reg  [7:0]  page;
    wire        req       = wb_cyc && wb_stb && !wb_ack;
    wire        in_window = wb_adr[8];
    wire        in_regs   = wb_adr[8:5] == BASE[8:5];
    wire [4:0]  reg_off   = wb_adr[4:0];
    assign wb_claim = in_window || in_regs;
    wire        host_rd   = req && in_window;

    wire        cpu_req = cpu_stb && !cpu_ack;
    wire        cpu_wr  = cpu_req && cpu_we;
    wire        cpu_rd  = cpu_req && !cpu_we && !host_rd;
    assign cpu_write = cpu_wr;

    wire [13:0] rd_idx  = host_rd ? {page[5:0], wb_adr[7:0]} : cpu_adr;
    reg  [31:0] win_q;
    always @(posedge clk) begin
        if (cpu_wr && cpu_sel[0]) lane0[cpu_adr] <= cpu_dat_w[7:0];
        if (cpu_wr && cpu_sel[1]) lane1[cpu_adr] <= cpu_dat_w[15:8];
        if (cpu_wr && cpu_sel[2]) lane2[cpu_adr] <= cpu_dat_w[23:16];
        if (cpu_wr && cpu_sel[3]) lane3[cpu_adr] <= cpu_dat_w[31:24];
    end
    always @(posedge clk)
        win_q <= {lane3[rd_idx], lane2[rd_idx], lane1[rd_idx], lane0[rd_idx]};
    assign cpu_dat_r = win_q;

    always @(posedge clk)
        cpu_ack <= rst ? 1'b0 : (cpu_wr || cpu_rd);

    // ---- Dirty pages and the gate's sweep tracking ---------------------------
    reg  [63:0]  dirty;
    reg  [31:0]  gate_hi;                    // DIRTY word 1 for the current gate sweep
    reg  [127:0] halves;                     // {page, half} read since deliver
    wire dirty_read = req && !wb_we && in_regs && reg_off >= 5'd16 &&
                      reg_off < 5'd16 + DIRTY_WORDS;
    assign dirty_poll = dirty_read && reg_off == 5'd16;
    assign deliver    = dirty_poll && gate && fresh;
    wire   half_done  = host_rd && !wb_we && wb_adr[6:0] == 7'h7F;
    wire   [6:0] half_bit = {page[5:0], wb_adr[7]};
    reg    gate_q;
    localparam [127:0] HALVES = (128'd1 << (2 * PAGES)) - 128'd1;
    assign swept = &(halves | ~HALVES);

    // ---- Registers ----------------------------------------------------------
    reg [31:0] reg_q;
    reg        win_sel;
    reg [9:0]  last_key;

    always @(posedge clk) begin
        key_event <= 1'b0;
        if (rst) begin
            wb_ack      <= 1'b0;
            page        <= 8'd0;
            dirty       <= {64{1'b1}};
            gate_hi     <= 32'd0;
            halves      <= {128{1'b1}};
            gate_q      <= 1'b0;
            key_down    <= 128'd0;
            key_code    <= 8'd0;
            key_pressed <= 1'b0;
            last_key    <= 10'd0;
            win_sel     <= 1'b0;
            reg_q       <= 32'd0;
        end else begin
            wb_ack   <= req && wb_claim;
            win_sel  <= in_window;
            gate_q   <= gate;

            if (dirty_read)
                dirty[reg_off[0]*32 +: 32] <= 32'd0;
            if (cpu_wr)
                dirty[cpu_adr[13:8]] <= 1'b1;
            if (gate_q && !gate)                 // leaving gate mode: resync viewers
                dirty <= {64{1'b1}};

            if (deliver) begin
                halves  <= 128'd0;
                gate_hi <= ALL[63:32];
            end else begin
                if (dirty_poll) gate_hi <= 32'd0;
                if (half_done) halves[half_bit] <= 1'b1;
            end

            if (req && wb_we && in_regs) begin
                case (reg_off)
                    5'd6: page <= wb_dat_w[7:0];
                    5'd7: begin
                        last_key    <= wb_dat_w[9:0];
                        key_event   <= !wb_dat_w[9];
                        key_code    <= wb_dat_w[7:0];
                        key_pressed <= wb_dat_w[8];
                        if (wb_dat_w[9])
                            key_down <= 128'd0;
                        else
                            key_down[wb_dat_w[6:0]] <= wb_dat_w[8];
                    end
                    default: ;
                endcase
            end

            case (reg_off)
                5'd0:  reg_q <= MAGIC;
                5'd1:  reg_q <= 32'd1;
                5'd2:  reg_q <= (WIDTH << 16) | HEIGHT;
                5'd3:  reg_q <= 32'd1;
                5'd4:  reg_q <= (PAGES << 16) | 256;
                5'd5:  reg_q <= 32'h400;
                5'd6:  reg_q <= {24'd0, page};
                5'd7:  reg_q <= {22'd0, last_key};
                5'd8:  reg_q <= key_down[31:0];
                5'd9:  reg_q <= key_down[63:32];
                5'd10: reg_q <= key_down[95:64];
                5'd11: reg_q <= key_down[127:96];
                5'd16: reg_q <= gate ? (fresh ? ALL[31:0] : 32'd0) : dirty[31:0];
                5'd17: reg_q <= gate ? gate_hi : (dirty[63:32] & ALL[63:32]);
                default: reg_q <= 32'd0;
            endcase
        end
    end

    assign wb_dat_r = win_sel ? win_q : reg_q;
endmodule
`default_nettype wire
