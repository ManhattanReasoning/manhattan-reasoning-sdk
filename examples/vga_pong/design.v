// vga_pong: one-player pong (squash) drawn with mrw_vga_adapter.
//
// Watch it and play it from your browser: `mrg run --view` (or app.show())
// streams the framebuffer to a local page and sends your keys back to the
// adapter's virtual keyboard. Left/Right arrows (or A/D) move the paddle,
// Space pauses, R restarts. Every return scores a point, shown as the green
// bar at the top; a miss resets the score.
//
// The game draws the way course VGA labs do: a small rectangle engine puts
// one pixel per cycle on the adapter's (x, y, colour, plot) port. Each game
// step (60 per second) it erases the ball and the paddle, moves them, and
// draws them again, so only a few framebuffer pages change per step -- which
// is what the viewer's dirty-page reads take advantage of.
//
// Register map (byte addresses):
//   0x000 ID       R  0x504F4E47 ("PONG")
//   0x004 SCORE    R  misses << 16 | score
//   0x008 CONTROL  RW bit 0: pause; write bit 1: restart
//   0x00C STEPS    R  game steps since reset
//   0x010 SPEED    RW ball speed in pixels per step, 1..4 (default 1)
//   0x300-0x37C, 0x400-0x7FC: the adapter (see mrw_vga_adapter.v)
module vga_pong #(
    parameter TICK_CYCLES = 833333    // one game step: 60 per second at 50 MHz
) (
    input  wire        clk,
    input  wire        rst,
    input  wire        wb_cyc,
    input  wire        wb_stb,
    input  wire        wb_we,
    input  wire [8:0]  wb_adr,
    input  wire [31:0] wb_dat_w,
    input  wire [3:0]  wb_sel,     // accepted, ignored
    output wire [31:0] wb_dat_r,
    output wire        wb_ack
);
    localparam W = 160, H = 120;
    localparam [7:0] BG = 8'h01, WALL = 8'hB6, BALL = 8'hFC, PADDLE = 8'h1F,
                     BAR = 8'h1C;
    localparam [7:0] PAD_Y = 8'd112, PAD_W = 8'd24, BALL_SZ = 8'd4;
    localparam [7:0] KEY_SPACE = 8'h20, KEY_R = 8'h72, KEY_A = 8'h61,
                     KEY_D = 8'h64, KEY_LEFT = 8'h13, KEY_RIGHT = 8'h14;

    // ---- The adapter -----------------------------------------------------
    reg  [8:0]   px;
    reg  [7:0]   py;
    reg  [7:0]   pcol;
    reg          plot;
    wire [127:0] key_down;
    wire         key_event, key_pressed;
    wire [7:0]   key_code;
    wire [31:0]  vga_dat_r;
    wire         vga_ack, vga_claim;

    mrw_vga_adapter #(.WIDTH(W), .HEIGHT(H)) vga (
        .clk(clk), .rst(rst),
        .x(px), .y(py), .colour(pcol), .plot(plot),
        .key_down(key_down), .key_event(key_event), .key_code(key_code),
        .key_pressed(key_pressed),
        .wb_cyc(wb_cyc), .wb_stb(wb_stb), .wb_we(wb_we), .wb_adr(wb_adr),
        .wb_dat_w(wb_dat_w), .wb_dat_r(vga_dat_r), .wb_ack(vga_ack),
        .wb_claim(vga_claim)
    );

    // ---- Own registers -----------------------------------------------------
    reg [15:0] score, misses;
    reg [31:0] steps;
    reg [2:0]  speed;
    reg        paused, restart;
    reg [31:0] own_dat_r;
    reg        own_ack;

    always @(posedge clk) begin
        restart <= 1'b0;
        if (rst) begin
            own_ack <= 1'b0;
            paused  <= 1'b0;
            speed   <= 3'd1;
        end else begin
            own_ack <= wb_cyc && wb_stb && !own_ack && !vga_claim;
            if (wb_cyc && wb_stb && !own_ack && !vga_claim && wb_we) begin
                case (wb_adr)
                    9'd2: begin
                        paused  <= wb_dat_w[0];
                        restart <= wb_dat_w[1];
                    end
                    9'd4: speed <= (wb_dat_w[2:0] == 3'd0) ? 3'd1 :
                                   (wb_dat_w[2:0] > 3'd4) ? 3'd4 : wb_dat_w[2:0];
                    default: ;
                endcase
            end
            if (key_event && key_pressed && key_code == KEY_SPACE)
                paused <= !paused;
            if (key_event && key_pressed && key_code == KEY_R)
                restart <= 1'b1;
            case (wb_adr)
                9'd0: own_dat_r <= 32'h504F4E47;
                9'd1: own_dat_r <= {misses, score};
                9'd2: own_dat_r <= {31'd0, paused};
                9'd3: own_dat_r <= steps;
                9'd4: own_dat_r <= {29'd0, speed};
                default: own_dat_r <= 32'd0;
            endcase
        end
    end

    assign wb_dat_r = vga_claim ? vga_dat_r : own_dat_r;
    assign wb_ack   = vga_ack | own_ack;

    // ---- Game clock --------------------------------------------------------
    reg [31:0] tick_count;
    reg        tick;
    always @(posedge clk) begin
        tick <= 1'b0;
        if (rst || tick_count == TICK_CYCLES - 1) begin
            tick_count <= 32'd0;
            tick <= !rst;
        end else begin
            tick_count <= tick_count + 32'd1;
        end
    end

    // ---- Rectangle engine: one pixel per cycle ------------------------------
    reg [8:0] rx, rx0, rx1;
    reg [7:0] ry, ry1;
    reg [7:0] rcol;
    reg       busy;

    `define RECT(X, Y, RW, RH, C) begin \
        rx <= (X); rx0 <= (X); rx1 <= (X) + (RW) - 9'd1; \
        ry <= (Y); ry1 <= (Y) + (RH) - 8'd1; rcol <= (C); busy <= 1'b1; end

    // ---- Game state ----------------------------------------------------------
    localparam S_CLEAR = 4'd0, S_WALL_T = 4'd1, S_WALL_L = 4'd2, S_WALL_R = 4'd3,
               S_WAIT = 4'd4, S_ERASE_BALL = 4'd5, S_ERASE_PAD = 4'd6,
               S_MOVE = 4'd7, S_DRAW_BALL = 4'd8, S_DRAW_PAD = 4'd9,
               S_ERASE_BAR = 4'd10, S_DRAW_BAR = 4'd11;

    reg [3:0] state;
    reg [8:0] bx, padx;
    reg [7:0] by;
    reg       bdx, bdy;                // 1 = moving right / down
    reg       bar_dirty;

    wire left  = key_down[KEY_LEFT]  | key_down[KEY_A];
    wire right = key_down[KEY_RIGHT] | key_down[KEY_D];
    wire [8:0] s9 = {6'd0, speed};
    wire [7:0] s8 = {5'd0, speed};
    wire [7:0] ny = by + s8;
    wire       pad_hit = bx + 9'd4 > padx && bx < padx + 9'd24;
    wire [7:0] bar_len = (score > 16'd49) ? 8'd150 : score[7:0] * 8'd3;

    always @(posedge clk) begin
        plot <= 1'b0;
        if (rst || restart) begin
            state     <= S_CLEAR;
            busy      <= 1'b0;
            bx        <= 9'd78;
            by        <= 8'd30;
            bdx       <= 1'b1;
            bdy       <= 1'b1;
            padx      <= 9'd68;
            score     <= 16'd0;
            misses    <= 16'd0;
            steps     <= 32'd0;
            bar_dirty <= 1'b1;
        end else if (busy) begin
            plot <= 1'b1;
            px   <= rx;
            py   <= ry;
            pcol <= rcol;
            if (rx == rx1) begin
                rx <= rx0;
                if (ry == ry1) busy <= 1'b0;
                else           ry   <= ry + 8'd1;
            end else begin
                rx <= rx + 9'd1;
            end
        end else begin
            case (state)
                S_CLEAR:  begin `RECT(9'd0, 8'd0, 9'd160, 8'd120, BG)  state <= S_WALL_T; end
                S_WALL_T: begin `RECT(9'd0, 8'd0, 9'd160, 8'd2, WALL)  state <= S_WALL_L; end
                S_WALL_L: begin `RECT(9'd0, 8'd0, 9'd2, 8'd120, WALL)  state <= S_WALL_R; end
                S_WALL_R: begin `RECT(9'd158, 8'd0, 9'd2, 8'd120, WALL) state <= S_DRAW_BALL; end
                S_WAIT:
                    if (tick && !paused) state <= S_ERASE_BALL;
                S_ERASE_BALL: begin `RECT(bx, by, 9'd4, 8'd4, BG)  state <= S_ERASE_PAD; end
                S_ERASE_PAD:  begin `RECT(padx, PAD_Y, 9'd24, 8'd3, BG) state <= S_MOVE; end
                S_MOVE: begin
                    steps <= steps + 32'd1;
                    // Paddle: 3 pixels per step, inside the walls (x 2..157).
                    if (left && !right)
                        padx <= (padx >= 9'd5) ? padx - 9'd3 : 9'd2;
                    else if (right && !left)
                        padx <= (padx <= 9'd131) ? padx + 9'd3 : 9'd134;
                    // Ball, x: bounce off the side walls.
                    if (bdx) begin
                        if (bx + s9 > 9'd154) begin bx <= 9'd154; bdx <= 1'b0; end
                        else bx <= bx + s9;
                    end else begin
                        if (bx < 9'd2 + s9) begin bx <= 9'd2; bdx <= 1'b1; end
                        else bx <= bx - s9;
                    end
                    // Ball, y: bounce off the top (below the score bar), off
                    // the paddle (a point), or fall out (a miss).
                    if (!bdy) begin
                        if (by < 8'd8 + s8) begin by <= 8'd8; bdy <= 1'b1; end
                        else by <= by - s8;
                    end else if (by + 8'd4 <= PAD_Y && ny + 8'd4 > PAD_Y && pad_hit) begin
                        by        <= PAD_Y - 8'd4;
                        bdy       <= 1'b0;
                        score     <= score + 16'd1;
                        bar_dirty <= 1'b1;
                    end else if (ny > 8'd115) begin
                        bx        <= 9'd78;
                        by        <= 8'd30;
                        bdy       <= 1'b1;
                        misses    <= misses + 16'd1;
                        score     <= 16'd0;
                        bar_dirty <= 1'b1;
                    end else begin
                        by <= ny;
                    end
                    state <= S_DRAW_BALL;
                end
                S_DRAW_BALL: begin `RECT(bx, by, 9'd4, 8'd4, BALL) state <= S_DRAW_PAD; end
                S_DRAW_PAD: begin
                    `RECT(padx, PAD_Y, 9'd24, 8'd3, PADDLE)
                    state <= bar_dirty ? S_ERASE_BAR : S_WAIT;
                end
                S_ERASE_BAR: begin `RECT(9'd4, 8'd4, 9'd150, 8'd2, BG) state <= S_DRAW_BAR; end
                S_DRAW_BAR: begin
                    if (bar_len != 8'd0)
                        `RECT(9'd4, 8'd4, {1'b0, bar_len}, 8'd2, BAR)
                    bar_dirty <= 1'b0;
                    state <= S_WAIT;
                end
                default: state <= S_WAIT;
            endcase
        end
    end

    `undef RECT
endmodule
