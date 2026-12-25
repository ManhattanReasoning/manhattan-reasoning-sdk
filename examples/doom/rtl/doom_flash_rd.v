`default_nettype none
// doom_flash_rd: the CPU's read-only window onto the SPI flash, served by
// the platform's flash read engine (the spiflash_rd_* ports) through a
// block-RAM line cache (the "L2", behind the CPU's own 4 KB caches).
//
// The platform engine (mrg-sandbox firmware/HARDWARE.md, "The read engine")
// owns every flash command: this module only asks for a byte range and takes
// the bytes as they stream in (quad 0x6B at 25 MHz SCK = 12.5 MB/s once
// started; about 40 SCK cycles plus the clock-domain crossings before the
// first byte). A request cannot be cancelled, so requests are kept short:
// one 32-byte line, plus PF further lines when prefetch is on.
//
// Bus side: a Wishbone classic slave, word addressed. Word w (byte 4w of the
// 16 MB window) is flash byte FLASH_OFFSET + 4w (mod 16 MB), little-endian.
// Writes are acknowledged and ignored.
//
// Cache: direct mapped, 2^LINES_LOG2 lines of 32 bytes. A word is served
//   * from a valid line (L2 hit): 3 cycles, and each further word of an
//     incrementing burst (CTI 010, the CPU caches' line refills) 1 cycle;
//   * from the line being filled, as soon as that word has arrived (so a
//     miss streams to the CPU at the flash rate, it does not wait for the
//     whole line);
//   * else the request waits: a miss starts a fill when the engine is idle.
// Tags are written only when a line is complete, and the line being filled
// never hits through its (old) tag, so a hit never returns a half-written
// line. The tags are cleared after reset (2^LINES_LOG2 cycles); flash
// contents do not change during a session, so nothing else invalidates.
//
// SPDX-License-Identifier: MIT
module doom_flash_rd #(
    parameter [23:0] FLASH_OFFSET = 24'h100000,
    parameter        LINES_LOG2   = 11,          // 2048 x 32 B = 64 KB
    parameter [1:0]  PREFETCH     = 2'd1          // reset value of cfg_pf
) (
    input  wire        clk,
    input  wire        rst,

    input  wire        wb_stb,          // cyc & stb & selected
    input  wire        wb_we,
    input  wire [21:0] wb_adr,
    input  wire [2:0]  wb_cti,          // 010: another word of this burst follows
    output reg  [31:0] wb_dat_r,
    output reg         wb_ack,

    input  wire [1:0]  cfg_pf,          // extra lines read after a miss (0..3)

    output reg  [31:0] stat_cmds,       // engine requests
    output reg  [31:0] stat_bytes,      // bytes received from the engine
    output reg  [31:0] stat_hits,       // words served from valid lines
    output reg  [31:0] stat_stream,     // words served from the line being filled
    output reg  [31:0] stat_wait,       // cycles a read waited for the flash

    output reg         spiflash_rd_start,
    output reg  [23:0] spiflash_rd_addr,
    output reg  [23:0] spiflash_rd_len,
    input  wire        spiflash_rd_ready,
    input  wire [7:0]  spiflash_rd_data,
    input  wire        spiflash_rd_valid,
    output wire        spiflash_rd_ack,
    input  wire [1:0]  spiflash_rd_mode
);
    localparam LL   = LINES_LOG2;
    localparam TAGW = 19 - LL;            // line address is wb_adr[21:3]
    localparam NL   = 1 << LL;

    reg [31:0]   data [0:NL*8-1];
    reg [TAGW:0] tags [0:NL-1];           // {valid, tag}

    // ---- Fill state --------------------------------------------------------
    reg         filling;
    reg [18:0]  fill_line;                // line address being filled
    reg [1:0]   fill_more;                // lines after this one in the request
    reg [4:0]   fill_byte;                // byte within the line
    reg [3:0]   fill_words;               // words of fill_line written so far
    reg [23:0]  pack;
    reg         clearing;
    reg [LL-1:0] clear_idx;

    wire [LL-1:0]   fill_idx = fill_line[LL-1:0];
    wire [TAGW-1:0] fill_tag = fill_line[18:LL];

    assign spiflash_rd_ack = filling;
    wire take = spiflash_rd_valid && filling;

    // ---- Lookup --------------------------------------------------------------
    localparam S_IDLE = 2'd0, S_LOOK = 2'd1, S_ACK = 2'd2, S_BURST = 2'd3;
    reg  [1:0]  state;
    reg  [21:0] a_q;
    // The fill state when the read was issued (the edge the tag and data
    // memories were read at): what those reads can have seen.
    reg  [3:0]  fw_q;
    reg         ff_q;
    reg  [18:0] fl_q;
    reg  [31:0] dq;
    reg  [TAGW:0] tq;
    wire [LL-1:0] a_idx  = a_q[LL+2:3];
    wire [18:0]   a_line = a_q[21:3];

    // One tag write port: clear after reset, else a completed line.
    wire          tag_we   = clearing || (take && fill_byte == 5'd31);
    wire [LL-1:0] tag_widx = clearing ? clear_idx : fill_idx;
    wire [TAGW:0] tag_wval = clearing ? {(TAGW+1){1'b0}} : {1'b1, fill_tag};
    always @(posedge clk)
        if (tag_we) tags[tag_widx] <= tag_wval;

    // In S_LOOK and S_BURST the memories read the word after a_q (the next
    // word of a burst); otherwise the word on the bus.
    wire          rd_next = state == S_LOOK || state == S_BURST;
    wire [21:0]   rd_adr  = rd_next ? a_q + 22'd1 : wb_adr;
    always @(posedge clk) begin
        dq <= data[rd_adr[LL+2:0]];
        tq <= tags[rd_adr[LL+2:3]];
    end

    wire hit_valid = tq[TAGW] && tq[TAGW-1:0] == a_q[21:LL+3] &&
                     !(ff_q && a_idx == fl_q[LL-1:0]);
    wire hit_fill  = ff_q && a_line == fl_q && {1'b0, a_q[2:0]} < fw_q;

    always @(posedge clk) begin
        spiflash_rd_start <= 1'b0;
        if (rst) begin
            state      <= S_IDLE;
            wb_ack     <= 1'b0;
            filling    <= 1'b0;
            clearing   <= 1'b1;
            clear_idx  <= {LL{1'b0}};
            stat_cmds  <= 32'd0;
            stat_bytes <= 32'd0;
            stat_hits  <= 32'd0;
            stat_stream <= 32'd0;
            stat_wait  <= 32'd0;
        end else begin
            // ---- tag clear after reset (tag writes: see tag_we below)
            if (clearing) begin
                clear_idx <= clear_idx + 1'b1;
                if (&clear_idx) clearing <= 1'b0;
            end

            // ---- fill: pack bytes, write words, complete lines
            if (take) begin
                stat_bytes <= stat_bytes + 32'd1;
                fill_byte  <= fill_byte + 5'd1;
                case (fill_byte[1:0])
                    2'd0: pack[7:0]   <= spiflash_rd_data;
                    2'd1: pack[15:8]  <= spiflash_rd_data;
                    2'd2: pack[23:16] <= spiflash_rd_data;
                    2'd3: begin
                        data[{fill_idx, fill_byte[4:2]}] <= {spiflash_rd_data, pack};
                        fill_words <= fill_words + 4'd1;
                    end
                endcase
                if (fill_byte == 5'd31) begin
                    fill_words <= 4'd0;
                    if (fill_more != 2'd0) begin
                        fill_line <= fill_line + 19'd1;
                        fill_more <= fill_more - 2'd1;
                    end else begin
                        filling <= 1'b0;
                    end
                end
            end

            // ---- bus
            case (state)
                S_IDLE: begin
                    wb_ack <= 1'b0;
                    if (wb_stb && !clearing) begin
                        a_q   <= wb_adr;
                        fw_q  <= fill_words;
                        ff_q  <= filling;
                        fl_q  <= fill_line;
                        state <= S_LOOK;
                    end
                end
                S_LOOK: begin
                    if (wb_we || hit_valid || hit_fill) begin
                        wb_ack   <= 1'b1;
                        wb_dat_r <= dq;
                        if (!wb_we && hit_valid) stat_hits <= stat_hits + 32'd1;
                        else if (!wb_we)         stat_stream <= stat_stream + 32'd1;
                        if (!wb_we && hit_valid) begin
                            // the memories read a_q + 1 at this edge
                            a_q   <= a_q + 22'd1;
                            fw_q  <= fill_words;
                            ff_q  <= filling;
                            fl_q  <= fill_line;
                            state <= S_BURST;
                        end else begin
                            state <= S_ACK;
                        end
                    end else begin
                        state     <= S_IDLE;          // look again
                        stat_wait <= stat_wait + 32'd2;
                        if (!filling && !spiflash_rd_start && spiflash_rd_ready &&
                            spiflash_rd_mode != 2'd0) begin
                            filling    <= 1'b1;
                            fill_line  <= a_line;
                            fill_more  <= cfg_pf;
                            fill_byte  <= 5'd0;
                            fill_words <= 4'd0;
                            spiflash_rd_start <= 1'b1;
                            spiflash_rd_addr  <= FLASH_OFFSET + {a_line, 5'd0};
                            spiflash_rd_len   <= {16'd0, {1'b0, cfg_pf} + 3'd1, 5'd0};
                            stat_cmds <= stat_cmds + 32'd1;
                        end
                    end
                end
                S_BURST: begin
                    // wb_ack is high for the word before a_q. The bus shows
                    // that word's CTI: 010 means a_q is wanted too. dq/tq
                    // hold a_q, read at the last edge; serve it if it hits a
                    // complete line (in a burst it is the same line).
                    if (wb_stb && wb_cti == 3'b010 && hit_valid) begin
                        wb_ack    <= 1'b1;
                        wb_dat_r  <= dq;
                        stat_hits <= stat_hits + 32'd1;
                        a_q       <= a_q + 22'd1;
                        fw_q      <= fill_words;
                        ff_q      <= filling;
                        fl_q      <= fill_line;
                    end else begin
                        wb_ack <= 1'b0;
                        state  <= S_IDLE;
                    end
                end
                default: begin                        // S_ACK
                    wb_ack <= 1'b0;
                    state  <= S_IDLE;
                end
            endcase
        end
    end
endmodule
`default_nettype wire
