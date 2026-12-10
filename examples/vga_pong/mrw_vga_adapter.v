// mrw_vga_adapter: a framebuffer you can watch live from the Manhattan
// Reasoning SDK (app.show(), `mrg run --view`) and a virtual keyboard driven
// from that viewer. Drop it into any design.
//
// Drawing side: the port of the classic course VGA adapter. Put a pixel's
// position on x/y and its colour on `colour`, and raise `plot` for one
// cycle: that pixel is written. One pixel per cycle, at the design's clock.
// Colours are 8-bit RGB332 (rrrgggbb): 8'hE0 red, 8'h1C green, 8'h03 blue,
// 8'hFF white. Pixels off the screen are ignored.
//
// Viewing side: the framebuffer is read over the design's Wishbone bus,
// 256 words (1024 pixels) at a time through a window at byte 0x400, after
// writing the page number to PAGE. A dirty bitmap (one bit per page, cleared
// when read) says which pages changed since they were last read, so the SDK
// only fetches what changed. The SDK reads all of this itself; your design
// just connects the bus.
//
// Register map (byte addresses, the SDK's VgaLayout; BASE = 0x300 by default):
//
//   BASE+0x00  MAGIC     R  0x4D564741 ("MVGA"): the SDK looks for it
//   BASE+0x04  VERSION   R  1
//   BASE+0x08  GEOMETRY  R  WIDTH << 16 | HEIGHT
//   BASE+0x0C  FORMAT    R  1 = RGB332, 4 pixels per word, pixel 4k+i in
//                           bits 8i+7..8i of word k (row-major from (0,0))
//   BASE+0x10  LAYOUT    R  PAGES << 16 | 256 (words per page)
//   BASE+0x14  WINDOW    R  0x400 (byte address of the window)
//   BASE+0x18  PAGE      RW the page the window shows
//   BASE+0x1C  KEY       W  a key event: bit 8 = pressed, bits 7..0 = key
//                           code; bit 9 releases every key. R: the last event.
//   BASE+0x20  KEYS      R  4 words: key_down[127:0], low word first
//   BASE+0x40  DIRTY     R  ceil(PAGES/32) words, bit j of word k = page
//                           32k+j changed; reading a word clears its bits
//   0x400-0x7FC WINDOW   R  256 words of the current page
//
// Key codes (the viewer sends these): printable ASCII as typed, letters in
// lower case ("a" = 8'h61, space = 8'h20), Enter 8'h0D, Escape 8'h1B,
// Backspace 8'h08, Tab 8'h09, and the arrows Up 8'h11, Down 8'h12,
// Left 8'h13, Right 8'h14.
//
// Bus hookup: connect the design's Wishbone signals to this module. It
// claims (`wb_claim`) its 32-word register block at BASE and the whole upper
// half of the region (the window); for a claimed access use its wb_dat_r
// and wb_ack, and make sure your own registers never ack one. See
// examples/vga_pong/design.v.
//
// Size: WIDTH * HEIGHT bytes of block RAM (160 x 120 = 19.2 KB, 12 of the
// ECP5-85's 208 DP16KD blocks). Up to 256 pages: 320 x 240 also fits.
module mrw_vga_adapter #(
    parameter WIDTH  = 160,
    parameter HEIGHT = 120,
    parameter BASE   = 9'h0C0          // word address of the register block
) (
    input  wire         clk,
    input  wire         rst,

    // Drawing port (course VGA adapter style)
    input  wire [8:0]   x,
    input  wire [7:0]   y,
    input  wire [7:0]   colour,
    input  wire         plot,

    // Virtual keyboard
    output reg  [127:0] key_down,      // key_down[code] is 1 while held
    output reg          key_event,     // one-cycle pulse per press/release
    output reg  [7:0]   key_code,      // the key of the latest event
    output reg          key_pressed,   // the latest event was a press

    // Wishbone B4 slave, same signals as the design's own
    input  wire         wb_cyc,
    input  wire         wb_stb,
    input  wire         wb_we,
    input  wire [8:0]   wb_adr,
    input  wire [31:0]  wb_dat_w,
    output wire [31:0]  wb_dat_r,
    output reg          wb_ack,
    output wire         wb_claim       // this access belongs to the adapter
);
    localparam PIXELS = WIDTH * HEIGHT;
    localparam WORDS  = (PIXELS + 3) / 4;
    localparam PAGES  = (WORDS + 255) / 256;
    localparam DEPTH  = PAGES * 256;
    localparam DIRTY_WORDS = (PAGES + 31) / 32;

    localparam [31:0] MAGIC = 32'h4D564741;

    // ---- Drawing: one pipeline stage to form the pixel index --------------
    reg        plot_q;
    reg [7:0]  colour_q;
    reg [17:0] pix_q;                  // y * WIDTH + x
    always @(posedge clk) begin
        plot_q   <= plot && x < WIDTH && y < HEIGHT && !rst;
        colour_q <= colour;
        pix_q    <= y * WIDTH + x;
    end
    wire [15:0] word_idx = pix_q[17:2];
    wire [1:0]  lane     = pix_q[1:0];
    wire [7:0]  pix_page = word_idx[15:8];

    // Four byte lanes, one block RAM each: a pixel write touches one lane,
    // a bus read returns all four (one word, four pixels).
    reg [7:0] lane0 [0:DEPTH-1];
    reg [7:0] lane1 [0:DEPTH-1];
    reg [7:0] lane2 [0:DEPTH-1];
    reg [7:0] lane3 [0:DEPTH-1];

    integer i;
    initial begin
        for (i = 0; i < DEPTH; i = i + 1) begin
            lane0[i] = 8'h00; lane1[i] = 8'h00; lane2[i] = 8'h00; lane3[i] = 8'h00;
        end
    end

    always @(posedge clk) begin
        if (plot_q && lane == 2'd0) lane0[word_idx] <= colour_q;
        if (plot_q && lane == 2'd1) lane1[word_idx] <= colour_q;
        if (plot_q && lane == 2'd2) lane2[word_idx] <= colour_q;
        if (plot_q && lane == 2'd3) lane3[word_idx] <= colour_q;
    end

    // ---- Bus decode ---------------------------------------------------------
    reg  [7:0]  page;
    wire        req       = wb_cyc && wb_stb && !wb_ack;
    wire        in_window = wb_adr[8];
    wire        in_regs   = wb_adr[8:5] == BASE[8:5];
    wire [4:0]  reg_off   = wb_adr[4:0];
    assign wb_claim = in_window || in_regs;

    // Window reads: the lanes are read every cycle at the addressed word;
    // the data is ready when ack is.
    wire [15:0] rd_idx = {page, wb_adr[7:0]};
    reg  [31:0] win_q;
    always @(posedge clk)
        win_q <= {lane3[rd_idx], lane2[rd_idx], lane1[rd_idx], lane0[rd_idx]};

    // ---- Dirty pages --------------------------------------------------------
    reg [DIRTY_WORDS*32-1:0] dirty;
    wire dirty_read = req && !wb_we && in_regs && reg_off >= 5'd16 &&
                      reg_off < 5'd16 + DIRTY_WORDS;
    wire [2:0] dirty_k = reg_off[2:0];

    // ---- Registers ------------------------------------------------------------
    reg [31:0] reg_q;
    reg        win_sel;
    reg [9:0]  last_key;

    always @(posedge clk) begin
        key_event <= 1'b0;
        if (rst) begin
            wb_ack      <= 1'b0;
            page        <= 8'd0;
            dirty       <= {DIRTY_WORDS*32{1'b1}};   // first look: everything
            key_down    <= 128'd0;
            key_code    <= 8'd0;
            key_pressed <= 1'b0;
            last_key    <= 10'd0;
        end else begin
            wb_ack  <= req && wb_claim;
            win_sel <= in_window;

            // A pixel written sets its page's bit; a read of a dirty word
            // clears the bits it returned (a write in the same cycle wins).
            if (dirty_read)
                dirty[dirty_k*32 +: 32] <= 32'd0;
            if (plot_q)
                dirty[pix_page] <= 1'b1;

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
                default:
                    if (reg_off >= 5'd16 && reg_off < 5'd16 + DIRTY_WORDS)
                        reg_q <= dirty[dirty_k*32 +: 32];
                    else
                        reg_q <= 32'd0;
            endcase
        end
    end

    assign wb_dat_r = win_sel ? win_q : reg_q;
endmodule
