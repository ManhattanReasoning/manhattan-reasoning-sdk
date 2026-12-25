`default_nettype none
// doom_soc: a VexRiscv (RV32IM, 4 KB I$ + 4 KB D$) computer for Doom inside a
// Manhattan Reasoning user design. See README.md for the full memory map.
//
// CPU memory map (byte addresses; bit 31 is ignored by the decoder, and the
// VexRiscv data cache treats bit-31-set addresses as uncached I/O, so
// 0x8000_0000 | addr is the UNCACHED alias of every region):
//   0x0000_0000  boot ROM (jumps to 0x2000_0000)
//   0x1000_0000  RAM, RAM_BYTES of block RAM (default 192 KB)
//   0x2000_0000  flash window, 16 MB read-only, through doom_flash_rd (the
//                platform's flash read engine behind a block-RAM line cache):
//                CPU 0x2000_0000 + n = flash byte FLASH_OFFSET + n (mod 16 MB)
//   0x3000_0000  framebuffer, 320x200 bytes (64 KB window), RGB332 (doom_fb.v)
//   0x3010_0000  I/O registers (use the uncached alias 0xB010_0000 to read)
//
// Host side (wb_*): the user design's Wishbone slave; 0x000-0x2FC are this
// module's registers, 0x300-0x37C and 0x400-0x7FC the framebuffer adapter.
module doom_soc #(
    parameter        CLK_HZ       = 50_000_000,
    parameter        RAM_BYTES    = 196608,
    parameter [23:0] FLASH_OFFSET = 24'h100000,
    parameter        RUN_AT_RESET = 1,
    parameter        L2_LINES_LOG2 = 11,         // flash line cache: 2^n x 32 B
    parameter [1:0]  L2_PREFETCH   = 2'd1,       // extra lines per miss (host 0x010)
    parameter        HOLD_MS       = 100         // gate: longest wait for a sweep (host 0x084)
) (
    input  wire        clk,
    input  wire        rst,

    // Host Wishbone slave (the platform / SDK side)
    input  wire        wb_cyc,
    input  wire        wb_stb,
    input  wire        wb_we,
    input  wire [8:0]  wb_adr,
    input  wire [31:0] wb_dat_w,
    input  wire [3:0]  wb_sel,
    output wire [31:0] wb_dat_r,
    output wire        wb_ack,

    // The platform's flash read engine (spiflash_rd_* ports)
    output wire        spiflash_rd_start,
    output wire [23:0] spiflash_rd_addr,
    output wire [23:0] spiflash_rd_len,
    input  wire        spiflash_rd_ready,
    input  wire [7:0]  spiflash_rd_data,
    input  wire        spiflash_rd_valid,
    output wire        spiflash_rd_ack,
    input  wire [1:0]  spiflash_rd_mode,
    input  wire [7:0]  spiflash_rd_status
);
    localparam RAM_WORDS = RAM_BYTES / 4;
    localparam [31:0] ID_DOOM = 32'h444F4F4D;   // "DOOM"

    // =====================================================================
    // Host-side control registers
    // =====================================================================
    reg        run;
    reg [2:0]  flash_cfg;   // [1:0] prefetch lines (host 0x010)
    reg [19:0] boot_hi;     // boot ROM jumps to {boot_hi, 12'h000} (host reg 0x028)
    reg [31:0] host_mbox;
    reg [15:0] usec_div;
    wire [31:0] cpu_mbox;
    wire        cpu_rst = rst || !run;

    // =====================================================================
    // CPU
    // =====================================================================
    wire        i_cyc, i_stb, i_we;
    wire [29:0] i_adr;
    wire [31:0] i_dat_w;
    wire [3:0]  i_sel;
    wire [2:0]  i_cti;
    wire [1:0]  i_bte;
    wire        d_cyc, d_stb, d_we;
    wire [29:0] d_adr;
    wire [31:0] d_dat_w;
    wire [3:0]  d_sel;
    wire [2:0]  d_cti;
    wire [1:0]  d_bte;
    reg  [31:0] i_dat_r, d_dat_r;
    reg         i_ack, d_ack;

    doom_VexRiscv cpu (
        .externalResetVector    (32'h0000_0000),
        .timerInterrupt         (1'b0),
        .softwareInterrupt      (1'b0),
        .externalInterruptArray (32'd0),
        .iBusWishbone_CYC       (i_cyc),
        .iBusWishbone_STB       (i_stb),
        .iBusWishbone_ACK       (i_ack),
        .iBusWishbone_WE        (i_we),
        .iBusWishbone_ADR       (i_adr),
        .iBusWishbone_DAT_MISO  (i_dat_r),
        .iBusWishbone_DAT_MOSI  (i_dat_w),
        .iBusWishbone_SEL       (i_sel),
        .iBusWishbone_ERR       (1'b0),
        .iBusWishbone_CTI       (i_cti),
        .iBusWishbone_BTE       (i_bte),
        .dBusWishbone_CYC       (d_cyc),
        .dBusWishbone_STB       (d_stb),
        .dBusWishbone_ACK       (d_ack),
        .dBusWishbone_WE        (d_we),
        .dBusWishbone_ADR       (d_adr),
        .dBusWishbone_DAT_MISO  (d_dat_r),
        .dBusWishbone_DAT_MOSI  (d_dat_w),
        .dBusWishbone_SEL       (d_sel),
        .dBusWishbone_ERR       (1'b0),
        .dBusWishbone_CTI       (d_cti),
        .dBusWishbone_BTE       (d_bte),
        .clk                    (clk),
        .reset                  (cpu_rst)
    );

    // =====================================================================
    // Crossbar: 2 masters (iBus, dBus) x 6 slaves, per-slave arbiter,
    // dBus wins ties, a grant is held until its master's request drops.
    // Slaves: 0 ROM, 1 RAM, 2 flash, 3 framebuffer, 4 I/O, 5 null (unmapped:
    // acks with 0).
    // =====================================================================
    localparam NS = 6;
    function [NS-1:0] decode(input [29:0] a);   // a = byte address [31:2]
        begin
            decode = 0;
            case (a[28:26])                        // byte address bits 30..28
                3'd0: decode[0] = 1'b1;
                3'd1: decode[1] = 1'b1;
                3'd2: decode[2] = 1'b1;
                3'd3: if (a[25:19] == 7'd0) decode[a[18] ? 4 : 3] = 1'b1;
                      else decode[5] = 1'b1;
                default: decode[5] = 1'b1;
            endcase
        end
    endfunction

    wire [NS-1:0] i_dec = decode(i_adr);
    wire [NS-1:0] d_dec = decode(d_adr);
    wire [NS-1:0] i_req = {NS{i_cyc && i_stb}} & i_dec;
    wire [NS-1:0] d_req = {NS{d_cyc && d_stb}} & d_dec;

    reg  [NS-1:0] gnt_d;                       // 1 = dBus owns slave s
    wire [NS-1:0] cur_req = (gnt_d & d_req) | (~gnt_d & i_req);
    integer s;
    always @(posedge clk)
        if (cpu_rst) gnt_d <= {NS{1'b1}};
        else for (s = 0; s < NS; s = s + 1)
            if (!cur_req[s]) begin
                if (d_req[s])      gnt_d[s] <= 1'b1;
                else if (i_req[s]) gnt_d[s] <= 1'b0;
            end

    // Per-slave request signals (muxed from the granted master)
    wire [NS-1:0] s_stb = cur_req;
    wire [29:0]   s_adr   [0:NS-1];
    wire          s_we    [0:NS-1];
    wire [31:0]   s_dat_w [0:NS-1];
    wire [3:0]    s_sel   [0:NS-1];
    wire [2:0]    s_cti   [0:NS-1];
    genvar g;
    generate for (g = 0; g < NS; g = g + 1) begin : smux
        assign s_adr[g]   = gnt_d[g] ? d_adr   : i_adr;
        assign s_we[g]    = gnt_d[g] ? d_we    : i_we;
        assign s_dat_w[g] = gnt_d[g] ? d_dat_w : i_dat_w;
        assign s_sel[g]   = gnt_d[g] ? d_sel   : i_sel;
        assign s_cti[g]   = gnt_d[g] ? d_cti   : i_cti;
    end endgenerate

    wire [31:0] s_dat_r [0:NS-1];
    wire [NS-1:0] s_ack;

    // Return path: a slave's ack goes to the master it is granted to.
    integer k;
    always @(*) begin
        i_ack = 1'b0; d_ack = 1'b0;
        i_dat_r = 32'd0; d_dat_r = 32'd0;
        for (k = 0; k < NS; k = k + 1) begin
            if (s_ack[k] &&  gnt_d[k]) begin d_ack = 1'b1; d_dat_r = s_dat_r[k]; end
            if (s_ack[k] && !gnt_d[k]) begin i_ack = 1'b1; i_dat_r = s_dat_r[k]; end
        end
    end

    // =====================================================================
    // Slave 0: boot ROM (LUTs). Jumps to the flash image.
    // =====================================================================
    reg [31:0] rom_q;
    reg        rom_ack;
    always @(posedge clk) begin
        rom_ack <= !cpu_rst && s_stb[0] && !rom_ack;
        case (s_adr[0][3:0])
            4'd0: rom_q <= {boot_hi, 12'h2b7};     // lui  t0, boot_hi (0x20000)
            4'd1: rom_q <= 32'h00028067;           // jr   t0
            4'd2: rom_q <= ID_DOOM;
            default: rom_q <= 32'h00000013;        // nop
        endcase
    end
    assign s_dat_r[0] = rom_q;
    assign s_ack[0]   = rom_ack;

    // =====================================================================
    // Slave 1: RAM (block RAM, four byte lanes)
    // =====================================================================
    reg [7:0] ram0 [0:RAM_WORDS-1];
    reg [7:0] ram1 [0:RAM_WORDS-1];
    reg [7:0] ram2 [0:RAM_WORDS-1];
    reg [7:0] ram3 [0:RAM_WORDS-1];
    reg [31:0] ram_q;
    reg        ram_ack;
    // Cache refills are incrementing bursts (CTI 010 on every word but the
    // last). While a burst read is being acknowledged the RAM already reads
    // the next word, so a refill streams one word per cycle; a single access
    // is acknowledged one cycle after its strobe, as before.
    wire        ram_more = ram_ack && !s_we[1] && s_cti[1] == 3'b010;
    wire [15:0] ram_idx = ram_more ? s_adr[1][15:0] + 16'd1 : s_adr[1][15:0];
    wire        ram_wr  = s_stb[1] && s_we[1] && !ram_ack;
    always @(posedge clk) begin
        if (ram_wr && s_sel[1][0]) ram0[ram_idx] <= s_dat_w[1][7:0];
        if (ram_wr && s_sel[1][1]) ram1[ram_idx] <= s_dat_w[1][15:8];
        if (ram_wr && s_sel[1][2]) ram2[ram_idx] <= s_dat_w[1][23:16];
        if (ram_wr && s_sel[1][3]) ram3[ram_idx] <= s_dat_w[1][31:24];
        ram_q <= {ram3[ram_idx], ram2[ram_idx], ram1[ram_idx], ram0[ram_idx]};
    end
    always @(posedge clk)
        ram_ack <= !cpu_rst && s_stb[1] && (!ram_ack || ram_more);
    assign s_dat_r[1] = ram_q;
    assign s_ack[1]   = ram_ack;

    // =====================================================================
    // Slave 2: flash (platform read engine + line cache)
    // =====================================================================
    wire [31:0] fl_cmds, fl_bytes, fl_hits, fl_stream, fl_wait;
    wire [1:0]  fl_mode = spiflash_rd_mode;        // 0 probing, 1 single, 2 quad
    wire [7:0]  fl_status = spiflash_rd_status;
    wire        fl_init_done = fl_mode != 2'd0;
    doom_flash_rd #(
        .FLASH_OFFSET (FLASH_OFFSET),
        .LINES_LOG2   (L2_LINES_LOG2),
        .PREFETCH     (L2_PREFETCH)
    ) xip (
        .clk         (clk),
        .rst         (rst),
        .wb_stb      (s_stb[2]),
        .wb_we       (s_we[2]),
        .wb_adr      (s_adr[2][21:0]),
        .wb_cti      (s_cti[2]),
        .wb_dat_r    (s_dat_r[2]),
        .wb_ack      (s_ack[2]),
        .cfg_pf      (flash_cfg[1:0]),
        .stat_cmds   (fl_cmds),
        .stat_bytes  (fl_bytes),
        .stat_hits   (fl_hits),
        .stat_stream (fl_stream),
        .stat_wait   (fl_wait),
        .spiflash_rd_start (spiflash_rd_start),
        .spiflash_rd_addr  (spiflash_rd_addr),
        .spiflash_rd_len   (spiflash_rd_len),
        .spiflash_rd_ready (spiflash_rd_ready),
        .spiflash_rd_data  (spiflash_rd_data),
        .spiflash_rd_valid (spiflash_rd_valid),
        .spiflash_rd_ack   (spiflash_rd_ack),
        .spiflash_rd_mode  (spiflash_rd_mode)
    );

    // =====================================================================
    // Slave 3: framebuffer (+ the SDK-facing adapter registers)
    // =====================================================================
    wire [127:0] key_down;
    wire         key_event, key_pressed;
    wire [7:0]   key_code;
    wire [31:0]  fb_host_dat_r;
    wire         fb_host_ack, fb_claim;
    wire         fb_cpu_write, gate_on, gate_fresh, dirty_poll, deliver, swept;

    doom_fb #(.WIDTH(320), .HEIGHT(200)) fb (
        .clk        (clk),
        .rst        (rst),
        .cpu_stb    (s_stb[3]),
        .cpu_we     (s_we[3]),
        .cpu_adr    (s_adr[3][13:0]),
        .cpu_sel    (s_sel[3]),
        .cpu_dat_w  (s_dat_w[3]),
        .cpu_dat_r  (s_dat_r[3]),
        .cpu_ack    (s_ack[3]),
        .cpu_write  (fb_cpu_write),
        .gate       (gate_on),
        .fresh      (gate_fresh),
        .dirty_poll (dirty_poll),
        .deliver    (deliver),
        .swept      (swept),
        .key_down   (key_down),
        .key_event  (key_event),
        .key_code   (key_code),
        .key_pressed(key_pressed),
        .wb_cyc     (wb_cyc),
        .wb_stb     (wb_stb),
        .wb_we      (wb_we),
        .wb_adr     (wb_adr),
        .wb_dat_w   (wb_dat_w),
        .wb_dat_r   (fb_host_dat_r),
        .wb_ack     (fb_host_ack),
        .wb_claim   (fb_claim)
    );

    // =====================================================================
    // Timers (run while the design is out of reset, also with the CPU held)
    // =====================================================================
    reg [63:0] cycles;
    // us_left counts down from usec_div - 1; the microsecond tick is the cycle
    // it reads 0. A zero test of a register (not an add-and-compare against
    // usec_div) keeps the tick, and everything timed by it, off the critical
    // path.
    reg [15:0] us_left;
    reg [15:0] usec_div_m1;
    reg [31:0] usec;
    reg [9:0]  ms_div_cnt;
    reg [31:0] msec;
    wire       us_tick = us_left == 16'd0;
    always @(posedge clk) begin
        usec_div_m1 <= usec_div - 16'd1;
        if (rst) begin
            cycles <= 64'd0; us_left <= 16'd0; usec <= 32'd0;
            ms_div_cnt <= 10'd0; msec <= 32'd0;
        end else begin
            cycles <= cycles + 64'd1;
            if (us_tick) begin
                us_left <= usec_div_m1;
                usec <= usec + 32'd1;
                if (ms_div_cnt == 10'd999) begin
                    ms_div_cnt <= 10'd0;
                    msec <= msec + 32'd1;
                end else begin
                    ms_div_cnt <= ms_div_cnt + 10'd1;
                end
            end else begin
                us_left <= us_left - 16'd1;
            end
        end
    end

    // =====================================================================
    // Key event FIFO (16 entries) for the CPU
    // =====================================================================
    reg [8:0] kq [0:15];
    reg [3:0] kq_wr, kq_rd;
    reg [4:0] kq_count;
    wire      kq_pop;
    always @(posedge clk) begin
        if (cpu_rst) begin
            kq_wr <= 4'd0; kq_rd <= 4'd0; kq_count <= 5'd0;
        end else begin
            if (key_event && kq_count != 5'd16) begin
                kq[kq_wr] <= {key_pressed, key_code};
                kq_wr <= kq_wr + 4'd1;
            end
            if (kq_pop && kq_count != 5'd0)
                kq_rd <= kq_rd + 4'd1;
            kq_count <= kq_count + ((key_event && kq_count != 5'd16) ? 5'd1 : 5'd0)
                                 - ((kq_pop && kq_count != 5'd0) ? 5'd1 : 5'd0);
        end
    end

    // =====================================================================
    // Console FIFO (CPU writes bytes, host pops them): 256 entries, LUT RAM
    // =====================================================================
    (* ram_style = "distributed" *) reg [7:0] con [0:255];
    reg [7:0] con_wr, con_rd;
    reg [8:0] con_count;
    wire      con_push;
    wire [7:0] con_byte;
    wire      con_pop;
    wire      con_do_push = con_push && con_count != 9'd256;
    wire      con_do_pop  = con_pop && con_count != 9'd0;
    always @(posedge clk) begin
        if (rst) begin
            con_wr <= 8'd0; con_rd <= 8'd0; con_count <= 9'd0;
        end else begin
            if (con_do_push) begin
                con[con_wr] <= con_byte;
                con_wr <= con_wr + 8'd1;
            end
            if (con_do_pop)
                con_rd <= con_rd + 8'd1;
            con_count <= con_count + (con_do_push ? 9'd1 : 9'd0)
                                   - (con_do_pop ? 9'd1 : 9'd0);
        end
    end

    // =====================================================================
    // Slave 4: CPU I/O registers at 0x3010_0000 (read them through the
    // uncached alias 0xB010_0000). Word offsets; the first ones follow the
    // engine stream's src/port/mrw_hw.h (ID, TIME_US, KEYS0-3, FRAME,
    // CONSOLE, EXIT).
    // =====================================================================
    localparam [31:0] ID_MRGD = 32'h4D524744;  // "MRGD"
    reg  [31:0] io_q;
    reg         io_ack;
    reg  [31:0] cyc_hi_snap;
    reg  [31:0] cpu_mbox_r;
    reg  [31:0] frame_r;
    reg  [31:0] exit_r;                        // bit 31: written
    wire [9:0]  io_off = s_adr[4][9:0];
    wire        io_req = s_stb[4] && !io_ack;
    wire        io_wr  = io_req && s_we[4];
    wire        io_rd  = io_req && !s_we[4];
    assign kq_pop   = io_rd && io_off == 10'h003;                // 0x0C
    assign con_push = io_wr && io_off == 10'h009 && s_sel[4][0]; // 0x24
    assign con_byte = s_dat_w[4][7:0];
    assign cpu_mbox = cpu_mbox_r;
    wire        mbox_wr = io_wr && io_off == 10'h010;              // CPU_MBOX write
    wire [31:0] cpu_host_mbox;                                     // what the CPU reads at 0x3C

    always @(posedge clk) begin
        if (cpu_rst) begin
            io_ack      <= 1'b0;
            cpu_mbox_r  <= 32'd0;
            frame_r     <= 32'd0;
            exit_r      <= 32'd0;
            io_q        <= 32'd0;
            cyc_hi_snap <= 32'd0;
        end else begin
            io_ack <= io_req;
            if (io_wr) begin
                case (io_off)
                    10'h008: frame_r    <= s_dat_w[4];                 // 0x20
                    10'h00A: exit_r     <= {1'b1, s_dat_w[4][30:0]};   // 0x28
                    10'h010: cpu_mbox_r <= s_dat_w[4];                 // 0x40
                    default: ;
                endcase
            end
            if (io_rd && io_off == 10'h00B)
                cyc_hi_snap <= cycles[63:32];
            case (io_off)
                10'h000: io_q <= ID_MRGD;                              // 0x00
                10'h001: io_q <= usec;                                 // 0x04
                10'h002: io_q <= msec;                                 // 0x08
                10'h003: io_q <= kq_count != 5'd0 ? {1'b1, 22'd0, kq[kq_rd]} : 32'd0; // 0x0C
                10'h004: io_q <= key_down[31:0];                       // 0x10
                10'h005: io_q <= key_down[63:32];                      // 0x14
                10'h006: io_q <= key_down[95:64];                      // 0x18
                10'h007: io_q <= key_down[127:96];                     // 0x1C
                10'h008: io_q <= frame_r;                              // 0x20
                10'h009: io_q <= {23'd0, 9'd256 - con_count};          // 0x24
                10'h00A: io_q <= exit_r;                               // 0x28
                10'h00B: io_q <= cycles[31:0];                         // 0x2C
                10'h00C: io_q <= cyc_hi_snap;                          // 0x30
                10'h00D: io_q <= {16'd0, usec_div};                    // 0x34
                10'h00F: io_q <= cpu_host_mbox;                        // 0x3C
                10'h010: io_q <= cpu_mbox_r;                           // 0x40
                10'h011: io_q <= 32'd0;                                // 0x44 (no JEDEC id)
                10'h012: io_q <= {22'd0, fl_mode, fl_status};          // 0x48 mode 1 single, 2 quad
                10'h013: io_q <= CLK_HZ;                               // 0x4C
                10'h014: io_q <= RAM_BYTES;                            // 0x50
                default: io_q <= 32'd0;
            endcase
        end
    end
    assign s_dat_r[4] = io_q;
    assign s_ack[4]   = io_ack;

    // =====================================================================
    // Slave 5: null (unmapped addresses read 0, writes are dropped)
    // =====================================================================
    reg null_ack;
    always @(posedge clk) null_ack <= !cpu_rst && s_stb[5] && !null_ack;
    assign s_dat_r[5] = 32'd0;
    assign s_ack[5]   = null_ack;

    // =====================================================================
    // Frame gate (tear-free frames for the host, no round trips in the loop)
    //
    // The engine's side is the mailbox protocol (engine
    // src/port/i_video_mrw.c), unchanged: it reads HOST_MBOX at the end of
    // each frame, posts CPU_MBOX = 0x48ffssss ("holding frame ff for request
    // s") if it sees a new request 0x4752ssss, keeps running game logic, and
    // before drawing again waits (at most 500 ms) for 0x5245ssss, then posts
    // 0x4400ssss (or 0x5400ssss if it gave up).
    //
    // Here the hardware is that host. While the gate is on, the CPU sees
    // 0x4752ssss; a held frame is "fresh", and doom_fb then reports every
    // page dirty to the next DIRTY read (and nothing otherwise). The host's
    // next dirty sweep (App.frames) delivers it; when every half page has
    // been read the engine is released. So a reader that keeps sweeps in
    // flight gets each finished frame once, whole, and the engine waits only
    // for the copy itself.
    //
    // gate_mode (host 0x080): 0 auto = on while someone polls DIRTY (a poll
    // in the last ~200 ms), 1 off, 2 on (every frame waits for a sweep, up to
    // hold_ms). A held frame no sweep picks up within hold_ms (host 0x084) is
    // released undelivered (SKIPPED); a sweep idle for 5 ms is abandoned
    // (ABORTED). Counters (host 0x08C-0x0A4) and a FIFO of delivered frame
    // numbers (host 0x0A8, read it with App.read_fifo) let a reader account
    // for every frame. TEARS counts framebuffer writes by the CPU while a
    // frame is held or being swept: it must stay 0.
    // =====================================================================
    localparam [2:0] G_IDLE = 3'd0, G_HELD = 3'd1, G_SWEEP = 3'd2, G_REL = 3'd3;
    reg  [1:0]  gate_mode;
    reg  [15:0] hold_ms;
    localparam [15:0] HOLD_MS_MAX = 16'd450;  // < the engine's 500 ms timeout
    reg  [2:0]  gstate;
    reg  [15:0] gseq;
    reg  [31:0] held_frame;
    reg  [31:0] g_holds, g_delivered, g_skipped, g_aborted, g_eng_to, g_tears, g_held_cyc;
    reg  [15:0] g_ms;                       // ms in G_HELD
    reg  [17:0] poll_age;                   // us since the last DIRTY poll (saturates)
    reg  [12:0] sweep_idle;                 // us since the last host access in G_SWEEP
    reg  [9:0]  ms_q;
    wire        ms_tick = us_tick && ms_div_cnt == 10'd999;
    wire        host_access = wb_cyc && wb_stb;
    wire        polled = poll_age < 18'd200000;
    reg  [10:0] hold_age;                   // ms since the engine last held a frame (saturates)
    // gate_offer: the CPU is offered the gate. gate_on: DIRTY reports held
    // frames only; in auto mode that needs the engine to be taking part (a
    // hold in the last second), so a design or boot phase that never holds
    // still shows up through the normal dirty bits.
    wire        gate_offer = gate_mode == 2'd2 || (gate_mode == 2'd0 && polled);
    assign gate_on    = gate_mode == 2'd2 || (gate_mode == 2'd0 && polled && hold_age < 11'd1000);
    assign gate_fresh = gstate == G_HELD;
    assign cpu_host_mbox = (gstate == G_IDLE)
        ? (gate_offer ? {16'h4752, gseq} : host_mbox)
        : (gstate == G_REL ? {16'h5245, gseq} : {16'h4752, gseq});
    wire [15:0] gseq_next = (gseq == 16'hFFFF) ? 16'd1 : gseq + 16'd1;

    // Delivered-frame FIFO: 64 entries {1, frame[30:0]}
    (* ram_style = "distributed" *) reg [31:0] gq [0:63];
    reg  [5:0]  gq_wr, gq_rd;
    reg  [6:0]  gq_count;
    wire        gq_pop;
    wire        gq_push = gstate == G_HELD && deliver;
    wire        gq_do_push = gq_push && gq_count != 7'd64;
    wire        gq_do_pop  = gq_pop && gq_count != 7'd0;

    always @(posedge clk) begin
        if (rst) begin
            gq_wr <= 6'd0; gq_rd <= 6'd0; gq_count <= 7'd0;
        end else begin
            if (gq_do_push) begin
                gq[gq_wr] <= {1'b1, held_frame[30:0]};
                gq_wr <= gq_wr + 6'd1;
            end
            if (gq_do_pop) gq_rd <= gq_rd + 6'd1;
            gq_count <= gq_count + (gq_do_push ? 7'd1 : 7'd0) - (gq_do_pop ? 7'd1 : 7'd0);
        end
    end

    always @(posedge clk) begin
        if (rst) begin
            poll_age <= 18'h3FFFF;
        end else if (dirty_poll) begin
            poll_age <= 18'd0;
        end else if (us_tick && poll_age != 18'h3FFFF) begin
            poll_age <= poll_age + 18'd1;
        end
    end

    always @(posedge clk) begin
        if (rst)
            hold_age <= 11'h7FF;
        else if (mbox_wr && s_dat_w[4][31:24] == 8'h48)
            hold_age <= 11'd0;
        else if (ms_tick && hold_age != 11'h7FF)
            hold_age <= hold_age + 11'd1;
        if (cpu_rst) begin
            gstate <= G_IDLE;
            held_frame <= 32'd0;
            g_ms <= 16'd0;
            sweep_idle <= 13'd0;
            if (rst) begin
                gseq <= 16'd1;
                g_holds <= 32'd0; g_delivered <= 32'd0; g_skipped <= 32'd0;
                g_aborted <= 32'd0; g_eng_to <= 32'd0; g_tears <= 32'd0;
                g_held_cyc <= 32'd0;
            end
        end else begin
            if ((gstate == G_HELD || gstate == G_SWEEP)) begin
                g_held_cyc <= g_held_cyc + 32'd1;
                if (fb_cpu_write) g_tears <= g_tears + 32'd1;
            end
            case (gstate)
                G_IDLE:
                    if (mbox_wr && s_dat_w[4][31:24] == 8'h48 && s_dat_w[4][15:0] == gseq) begin
                        held_frame <= frame_r;
                        g_ms <= 16'd0;
                        if (gate_offer) begin
                            gstate  <= G_HELD;
                            g_holds <= g_holds + 32'd1;
                        end else begin
                            gstate <= G_REL;
                        end
                    end
                G_HELD: begin
                    if (ms_tick) g_ms <= g_ms + 16'd1;
                    if (deliver) begin
                        gstate <= G_SWEEP;
                        sweep_idle <= 13'd0;
                        g_delivered <= g_delivered + 32'd1;
                    end else if (g_ms >= hold_ms || !gate_offer) begin
                        gstate <= G_REL;
                        g_skipped <= g_skipped + 32'd1;
                    end
                end
                G_SWEEP: begin
                    if (host_access) sweep_idle <= 13'd0;
                    else if (us_tick && sweep_idle != 13'h1FFF) sweep_idle <= sweep_idle + 13'd1;
                    if (swept) begin
                        gstate <= G_REL;
                    end else if (sweep_idle >= 13'd5000) begin
                        gstate <= G_REL;
                        g_aborted <= g_aborted + 32'd1;
                    end
                end
                default:                              // G_REL
                    if (mbox_wr && s_dat_w[4][15:0] == gseq &&
                        (s_dat_w[4][31:24] == 8'h44 || s_dat_w[4][31:24] == 8'h54)) begin
                        gstate <= G_IDLE;
                        gseq   <= gseq_next;
                        if (s_dat_w[4][31:24] == 8'h54) g_eng_to <= g_eng_to + 32'd1;
                    end
            endcase
        end
    end

    // =====================================================================
    // Host registers 0x000-0x2FC (word offsets 0x00-0xBF)
    // =====================================================================
    reg  [31:0] host_q;
    reg         host_ack;
    wire        host_req = wb_cyc && wb_stb && !host_ack && !fb_claim && !wb_ack;
    assign con_pop = host_req && !wb_we && wb_adr == 9'h006;
    assign gq_pop  = host_req && !wb_we && wb_adr == 9'h02A;

    always @(posedge clk) begin
        if (rst) begin
            host_ack  <= 1'b0;
            run       <= RUN_AT_RESET != 0;
            flash_cfg <= {1'b0, L2_PREFETCH};
            gate_mode <= 2'd0;
            hold_ms   <= HOLD_MS;
            boot_hi   <= 20'h20000;
            host_mbox <= 32'd0;
            usec_div  <= CLK_HZ / 1000000;
            host_q    <= 32'd0;
        end else begin
            host_ack <= host_req;
            if (host_req && wb_we) begin
                case (wb_adr)
                    9'h002: run       <= wb_dat_w[0];
                    9'h004: flash_cfg <= wb_dat_w[2:0];
                    9'h020: gate_mode <= wb_dat_w[1:0];
                    // Kept below the engine's own 500 ms gate timeout
                    // (mrw_gate_wait): a longer hold drops the engine's 'T'
                    // and leaves the gate off for the rest of the run.
                    9'h021: hold_ms   <= (wb_dat_w[15:0] > HOLD_MS_MAX)
                                         ? HOLD_MS_MAX : wb_dat_w[15:0];
                    9'h007: host_mbox <= wb_dat_w;
                    9'h009: usec_div  <= (wb_dat_w[15:0] == 16'd0) ? 16'd1 : wb_dat_w[15:0];
                    9'h00A: boot_hi   <= wb_dat_w[31:12];
                    default: ;
                endcase
            end
            case (wb_adr)
                9'h000: host_q <= ID_DOOM;
                9'h001: host_q <= 32'd1;
                9'h002: host_q <= {31'd0, run};
                9'h003: host_q <= {14'd0, fl_mode, fl_status, 6'd0, fl_init_done, !cpu_rst};
                9'h004: host_q <= {29'd0, flash_cfg};
                9'h005: host_q <= 32'd0;
                9'h006: host_q <= con_count != 9'd0 ? {23'd1, con[con_rd]} : 32'd0;
                9'h007: host_q <= host_mbox;
                9'h008: host_q <= cpu_mbox;
                9'h009: host_q <= {16'd0, usec_div};
                9'h00A: host_q <= {boot_hi, 12'd0};
                9'h00C: host_q <= cycles[31:0];
                9'h00D: host_q <= fl_cmds;
                9'h00E: host_q <= fl_hits + fl_stream;
                9'h00F: host_q <= usec;
                9'h010: host_q <= CLK_HZ;
                9'h011: host_q <= RAM_BYTES;
                9'h012: host_q <= {23'd0, con_count};
                9'h013: host_q <= frame_r;
                9'h014: host_q <= exit_r;
                9'h015: host_q <= fl_hits;
                9'h016: host_q <= fl_stream;
                9'h017: host_q <= fl_wait;
                9'h018: host_q <= fl_bytes;
                9'h019: host_q <= 32'd1 << L2_LINES_LOG2;
                9'h020: host_q <= {30'd0, gate_mode};
                9'h021: host_q <= {16'd0, hold_ms};
                9'h022: host_q <= {gseq, 11'd0, gate_fresh, gate_on, gstate};
                9'h023: host_q <= g_holds;
                9'h024: host_q <= g_delivered;
                9'h025: host_q <= g_skipped;
                9'h026: host_q <= g_aborted;
                9'h027: host_q <= g_eng_to;
                9'h028: host_q <= g_tears;
                9'h029: host_q <= g_held_cyc;
                9'h02A: host_q <= gq_count != 7'd0 ? gq[gq_rd] : 32'd0;
                9'h02B: host_q <= {25'd0, gq_count};
                default: host_q <= 32'd0;
            endcase
        end
    end

    // A claimed access belongs to the framebuffer adapter; host_ack is never
    // raised for one (host_req excludes fb_claim).
    assign wb_dat_r = fb_claim ? fb_host_dat_r : host_q;
    assign wb_ack   = fb_host_ack | host_ack;
endmodule
`default_nettype wire
