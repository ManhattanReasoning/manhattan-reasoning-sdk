`default_nettype none
// doom_top: the Manhattan Reasoning user design (the top module).
//
// Ports: the platform's Wishbone slave contract (clk, rst, wb_*) and the
// platform's flash read engine (spiflash_rd_*, see mrg-sandbox
// firmware/HARDWARE.md, "The read engine"). The design never sees the flash
// pins: it asks the engine for byte ranges of the session's flash image.
//
// CLK_HZ must match the user clock the App asks for (sys_clk_freq): the
// engine's game timer counts it. After App.reclock() write the new clock's
// cycles per microsecond to host register 0x024.
//
// SPDX-License-Identifier: MIT
module doom_top #(
    parameter CLK_HZ        = 85000000,
    parameter RAM_BYTES     = 237568,
    parameter L2_LINES_LOG2 = 11,
    parameter L2_PREFETCH   = 1
) (
    input  wire        clk,
    input  wire        rst,
    input  wire        wb_cyc,
    input  wire        wb_stb,
    input  wire        wb_we,
    input  wire [8:0]  wb_adr,
    input  wire [31:0] wb_dat_w,
    input  wire [3:0]  wb_sel,
    output wire [31:0] wb_dat_r,
    output wire        wb_ack,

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
    doom_soc #(
        .CLK_HZ        (CLK_HZ),
        .RAM_BYTES     (RAM_BYTES),
        .L2_LINES_LOG2 (L2_LINES_LOG2),
        .L2_PREFETCH   (L2_PREFETCH)
    ) soc (
        .clk      (clk),
        .rst      (rst),
        .wb_cyc   (wb_cyc),
        .wb_stb   (wb_stb),
        .wb_we    (wb_we),
        .wb_adr   (wb_adr),
        .wb_dat_w (wb_dat_w),
        .wb_sel   (wb_sel),
        .wb_dat_r (wb_dat_r),
        .wb_ack   (wb_ack),
        .spiflash_rd_start  (spiflash_rd_start),
        .spiflash_rd_addr   (spiflash_rd_addr),
        .spiflash_rd_len    (spiflash_rd_len),
        .spiflash_rd_ready  (spiflash_rd_ready),
        .spiflash_rd_data   (spiflash_rd_data),
        .spiflash_rd_valid  (spiflash_rd_valid),
        .spiflash_rd_ack    (spiflash_rd_ack),
        .spiflash_rd_mode   (spiflash_rd_mode),
        .spiflash_rd_status (spiflash_rd_status)
    );
endmodule
`default_nettype wire
