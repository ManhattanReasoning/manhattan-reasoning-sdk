// On-silicon loopback bench for a 2-cycle UDP echo core (eth_udp_echo).
//
// The core is a 64-bit AXI-Stream UDP echo with no tready and a fixed
// 2-cycle latency (see third_party/README.md for where it comes from; it is
// fetched, not vendored). This wrapper feeds it from a frame BRAM at full
// rate, captures everything it emits into a second BRAM with a cycle
// timestamp per beat, and measures per-frame latency (first input beat to
// first output beat) in hardware. Everything runs in the user clock domain.
//
// Wishbone B4 contract: registered single-cycle ack, like
// examples/verilog_hello/design.v. All addresses below are WORD addresses
// (byte address = 4 * word).
//
//   word   access  name
//   0      W       CTRL      bit 0: start a run (ignored while busy)
//   0      R       STATUS    bit 0 busy, bit 1 done, bit 2 capture overflow,
//                            bit 3 latency-FIFO error (unmatched frame start)
//   1      R       ID        0x55445031 ("UDP1")
//   2      RW      N_BEATS   beats to stream from the input buffer (<= DEPTH)
//   3      RW      PAGE      [3:0] page (64 beats each), [4] buffer: 0 in, 1 out
//   4      R       DEPTH     beats per buffer (1024)
//   5      R       BEATS_IN      beats sent into the core
//   6      R       BEATS_OUT     beats the core emitted (all captured)
//   7      R       FRAMES_IN     s_tlast beats
//   8      R       FRAMES_OUT    m_tlast beats
//   9      R       ABORTS        m_tlast beats with m_tuser = 1
//   10     R       LAT_MIN       per-frame latency, cycles (0xFFFFFFFF if none)
//   11     R       LAT_MAX
//   12     R       LAT_SUM
//   13     R       LAT_COUNT     frames measured
//   14     R       RUN_CYCLES    cycles from start to done
//   15     R       UNDERRUNS     cycles the feeder starved (0 = full rate)
//   16     R       IN_BUBBLES    tvalid=0 cycles inside an input frame
//   17     R       OUT_BUBBLES   tvalid=0 cycles inside an output frame
//   18     R       FIRST_IN      cycle the first beat entered the core
//   256..511       WINDOW    the selected page, 4 words per beat:
//                    +0 tdata[31:0]   +1 tdata[63:32]
//                    +2 {22'b0, tuser, tlast, tkeep[7:0]}
//                    +3 input buffer:  idle cycles to insert AFTER this beat
//                       output buffer: cycle the beat left the core (0 = start)
//
// The input buffer is writable only while idle, and reads of it while busy
// return don't-care data (its read port belongs to the feeder then).
`default_nettype none

module udp_echo_bench (
    input  wire        clk,
    input  wire        rst,
    input  wire        wb_cyc,
    input  wire        wb_stb,
    input  wire        wb_we,
    input  wire [8:0]  wb_adr,
    input  wire [31:0] wb_dat_w,
    input  wire [3:0]  wb_sel,   // accepted, ignored: word accesses only
    output wire [31:0] wb_dat_r,
    output reg         wb_ack
);
    localparam AW    = 10;
    localparam DEPTH = 1 << AW;           // 1024 beats per buffer
    localparam [31:0] ID = 32'h5544_5031;

    // ------------------------------------------------------------------
    // Wishbone decode
    // ------------------------------------------------------------------
    wire wb_req = wb_cyc & wb_stb & ~wb_ack;
    wire wb_wr  = wb_req & wb_we;
    wire win    = wb_adr[8];
    wire [1:0] field = wb_adr[1:0];

    reg  [3:0] page;
    reg        buf_sel;                    // 0 = input buffer, 1 = output
    wire [AW-1:0] host_beat = {page, wb_adr[7:2]};

    reg  [10:0] n_beats;
    reg         busy, done;

    // ------------------------------------------------------------------
    // Input frame buffer: four field memories, one write port (host),
    // one synchronous read port (feeder while busy, host while idle).
    // ------------------------------------------------------------------
    reg [31:0] in_lo  [0:DEPTH-1];
    reg [31:0] in_hi  [0:DEPTH-1];
    reg [9:0]  in_ctl [0:DEPTH-1];        // {tuser, tlast, tkeep}
    reg [15:0] in_gap [0:DEPTH-1];

    reg  [10:0]   pf_addr;                 // next beat the feeder reads
    wire [AW-1:0] in_ra = busy ? pf_addr[AW-1:0] : host_beat;
    wire in_we = wb_wr & win & ~buf_sel & ~busy;

    reg [31:0] in_lo_q, in_hi_q;
    reg [9:0]  in_ctl_q;
    reg [15:0] in_gap_q;

    always @(posedge clk) begin
        if (in_we && field == 2'd0) in_lo [host_beat] <= wb_dat_w;
        if (in_we && field == 2'd1) in_hi [host_beat] <= wb_dat_w;
        if (in_we && field == 2'd2) in_ctl[host_beat] <= wb_dat_w[9:0];
        if (in_we && field == 2'd3) in_gap[host_beat] <= wb_dat_w[15:0];
        in_lo_q  <= in_lo [in_ra];
        in_hi_q  <= in_hi [in_ra];
        in_ctl_q <= in_ctl[in_ra];
        in_gap_q <= in_gap[in_ra];
    end

    // ------------------------------------------------------------------
    // Feeder: prefetch into a 4-entry FIFO, then stream one beat per
    // cycle. A beat's gap field inserts idle cycles after it.
    // ------------------------------------------------------------------
    reg [63:0] f_data [0:3];
    reg [9:0]  f_ctl  [0:3];
    reg [15:0] f_gap  [0:3];
    reg [1:0]  f_wp, f_rp;
    reg [2:0]  f_cnt;
    reg        issued_d;                   // a BRAM read was issued last cycle

    reg [10:0] emitted;
    reg [15:0] gcnt;
    reg        started;
    reg [3:0]  drain;

    wire all_issued = (pf_addr == n_beats);
    wire issue = busy && !all_issued && (f_cnt + {2'b0, issued_d} < 3'd4);
    wire primed = (f_cnt >= 3'd2) || (all_issued && !issued_d && f_cnt != 0);
    wire can_go = started || primed;
    wire pop = busy && can_go && gcnt == 16'd0 && f_cnt != 0;

    // Stream into the core (registered)
    reg        s_tvalid, s_tlast, s_tuser;
    reg [63:0] s_tdata;
    reg [7:0]  s_tkeep;
    reg        core_rst;

    wire [63:0] m_tdata;
    wire [7:0]  m_tkeep;
    wire        m_tvalid, m_tlast, m_tuser;

    eth_udp_echo core (
        .clk(clk), .rst(core_rst),
        .s_tdata(s_tdata), .s_tkeep(s_tkeep), .s_tvalid(s_tvalid),
        .s_tlast(s_tlast), .s_tuser(s_tuser),
        .m_tdata(m_tdata), .m_tkeep(m_tkeep), .m_tvalid(m_tvalid),
        .m_tlast(m_tlast), .m_tuser(m_tuser)
    );

    // ------------------------------------------------------------------
    // Output capture buffer (write: core output, read: host)
    // ------------------------------------------------------------------
    reg [31:0] out_lo  [0:DEPTH-1];
    reg [31:0] out_hi  [0:DEPTH-1];
    reg [9:0]  out_ctl [0:DEPTH-1];
    reg [31:0] out_ts  [0:DEPTH-1];

    reg [10:0] wr_ptr;
    reg [31:0] cyc;
    wire cap_we = busy && m_tvalid && !wr_ptr[10];

    reg [31:0] out_lo_q, out_hi_q, out_ts_q;
    reg [9:0]  out_ctl_q;

    always @(posedge clk) begin
        if (cap_we) begin
            out_lo [wr_ptr[AW-1:0]] <= m_tdata[31:0];
            out_hi [wr_ptr[AW-1:0]] <= m_tdata[63:32];
            out_ctl[wr_ptr[AW-1:0]] <= {m_tuser, m_tlast, m_tkeep};
            out_ts [wr_ptr[AW-1:0]] <= cyc;
        end
        out_lo_q  <= out_lo [host_beat];
        out_hi_q  <= out_hi [host_beat];
        out_ctl_q <= out_ctl[host_beat];
        out_ts_q  <= out_ts [host_beat];
    end

    // ------------------------------------------------------------------
    // Statistics
    // ------------------------------------------------------------------
    reg [31:0] beats_in, beats_out, frames_in, frames_out, aborts;
    reg [31:0] lat_min, lat_max, lat_sum, lat_count, run_cycles;
    reg [31:0] underruns, in_bubbles, out_bubbles, first_in;
    reg        overflow, lat_err;
    reg        in_sof, out_sof, in_mid, out_mid;

    // first-input-beat timestamps of frames in flight
    reg [31:0] sof_ts [0:3];
    reg [1:0]  sof_wp, sof_rp;
    reg [2:0]  sof_cnt;
    reg        lat_v;
    reg [31:0] lat_r;

    wire in_sof_beat  = s_tvalid && in_sof;
    wire out_sof_beat = m_tvalid && out_sof;

    wire start = wb_wr && !win && wb_adr[7:0] == 8'd0 && wb_dat_w[0] && !busy;

    always @(posedge clk) begin
        if (rst) begin
            busy <= 1'b0; done <= 1'b0; core_rst <= 1'b1;
            page <= 4'd0; buf_sel <= 1'b0; n_beats <= 11'd0;
            s_tvalid <= 1'b0; s_tlast <= 1'b0; s_tuser <= 1'b0;
            s_tdata <= 64'd0; s_tkeep <= 8'd0;
            f_wp <= 2'd0; f_rp <= 2'd0; f_cnt <= 3'd0; issued_d <= 1'b0;
            pf_addr <= 11'd0; emitted <= 11'd0; gcnt <= 16'd0;
            started <= 1'b0; drain <= 4'd0;
            wr_ptr <= 11'd0; cyc <= 32'd0;
            beats_in <= 0; beats_out <= 0; frames_in <= 0; frames_out <= 0;
            aborts <= 0; lat_min <= 32'hFFFF_FFFF; lat_max <= 0; lat_sum <= 0;
            lat_count <= 0; run_cycles <= 0; underruns <= 0;
            in_bubbles <= 0; out_bubbles <= 0; first_in <= 0;
            overflow <= 1'b0; lat_err <= 1'b0;
            in_sof <= 1'b1; out_sof <= 1'b1; in_mid <= 1'b0; out_mid <= 1'b0;
            sof_wp <= 2'd0; sof_rp <= 2'd0; sof_cnt <= 3'd0;
            lat_v <= 1'b0; lat_r <= 32'd0;
        end else begin
            core_rst <= !busy;

            // ---- host register writes ----
            if (wb_wr && !win && wb_adr[7:0] == 8'd2 && !busy)
                n_beats <= (wb_dat_w > DEPTH) ? 11'd1024 : wb_dat_w[10:0];
            if (wb_wr && !win && wb_adr[7:0] == 8'd3) begin
                page    <= wb_dat_w[3:0];
                buf_sel <= wb_dat_w[4];
            end

            if (start) begin
                busy <= 1'b1; done <= 1'b0;
                f_wp <= 2'd0; f_rp <= 2'd0; f_cnt <= 3'd0; issued_d <= 1'b0;
                pf_addr <= 11'd0; emitted <= 11'd0; gcnt <= 16'd0;
                started <= 1'b0; drain <= 4'd0;
                wr_ptr <= 11'd0; cyc <= 32'd0;
                beats_in <= 0; beats_out <= 0; frames_in <= 0; frames_out <= 0;
                aborts <= 0; lat_min <= 32'hFFFF_FFFF; lat_max <= 0;
                lat_sum <= 0; lat_count <= 0; run_cycles <= 0; underruns <= 0;
                in_bubbles <= 0; out_bubbles <= 0; first_in <= 0;
                overflow <= 1'b0; lat_err <= 1'b0;
                in_sof <= 1'b1; out_sof <= 1'b1; in_mid <= 1'b0; out_mid <= 1'b0;
                sof_wp <= 2'd0; sof_rp <= 2'd0; sof_cnt <= 3'd0;
                lat_v <= 1'b0;
                s_tvalid <= 1'b0;
            end else if (busy) begin
                cyc <= cyc + 32'd1;

                // ---- prefetch ----
                issued_d <= issue;
                if (issue) pf_addr <= pf_addr + 11'd1;
                if (issued_d) begin
                    f_data[f_wp] <= {in_hi_q, in_lo_q};
                    f_ctl [f_wp] <= in_ctl_q;
                    f_gap [f_wp] <= in_gap_q;
                    f_wp <= f_wp + 2'd1;
                end
                f_cnt <= f_cnt + {2'b0, issued_d} - {2'b0, pop};

                // ---- emit ----
                if (primed) started <= 1'b1;
                if (pop) begin
                    s_tvalid <= 1'b1;
                    s_tdata  <= f_data[f_rp];
                    s_tkeep  <= f_ctl[f_rp][7:0];
                    s_tlast  <= f_ctl[f_rp][8];
                    s_tuser  <= f_ctl[f_rp][9];
                    gcnt     <= f_gap[f_rp];
                    f_rp     <= f_rp + 2'd1;
                    emitted  <= emitted + 11'd1;
                end else begin
                    s_tvalid <= 1'b0;
                    s_tdata  <= 64'd0;
                    s_tkeep  <= 8'd0;
                    s_tlast  <= 1'b0;
                    s_tuser  <= 1'b0;
                    if (gcnt != 16'd0)
                        gcnt <= gcnt - 16'd1;
                    else if (started && emitted != n_beats)
                        underruns <= underruns + 32'd1;
                end

                // ---- finish: all beats out, then let the core drain ----
                if (emitted == n_beats && !pop) begin
                    drain <= drain + 4'd1;
                    if (drain == 4'd15) begin
                        busy <= 1'b0;
                        done <= 1'b1;
                        run_cycles <= cyc;
                    end
                end

                // ---- input-side monitor (what the core sees) ----
                if (s_tvalid) begin
                    beats_in <= beats_in + 32'd1;
                    if (s_tlast) frames_in <= frames_in + 32'd1;
                    in_sof <= s_tlast;
                    in_mid <= !s_tlast;
                end else if (in_mid) begin
                    in_bubbles <= in_bubbles + 32'd1;
                end

                // ---- output-side monitor + capture ----
                if (m_tvalid) begin
                    beats_out <= beats_out + 32'd1;
                    if (wr_ptr[10]) overflow <= 1'b1;
                    else wr_ptr <= wr_ptr + 11'd1;
                    if (m_tlast) frames_out <= frames_out + 32'd1;
                    if (m_tlast && m_tuser) aborts <= aborts + 32'd1;
                    out_sof <= m_tlast;
                    out_mid <= !m_tlast;
                end else if (out_mid) begin
                    out_bubbles <= out_bubbles + 32'd1;
                end

                // ---- latency: first input beat -> first output beat ----
                if (in_sof_beat) begin
                    if (beats_in == 32'd0) first_in <= cyc;
                    sof_ts[sof_wp] <= cyc;
                    sof_wp <= sof_wp + 2'd1;
                    if (sof_cnt == 3'd4 && !out_sof_beat) lat_err <= 1'b1;
                end
                lat_v <= 1'b0;
                if (out_sof_beat) begin
                    if (sof_cnt == 3'd0) begin
                        lat_err <= 1'b1;
                    end else begin
                        lat_r  <= cyc - sof_ts[sof_rp];
                        lat_v  <= 1'b1;
                        sof_rp <= sof_rp + 2'd1;
                    end
                end
                sof_cnt <= sof_cnt + {2'b0, in_sof_beat}
                           - {2'b0, out_sof_beat && sof_cnt != 3'd0};
                if (lat_v) begin
                    lat_count <= lat_count + 32'd1;
                    lat_sum   <= lat_sum + lat_r;
                    if (lat_r < lat_min) lat_min <= lat_r;
                    if (lat_r > lat_max) lat_max <= lat_r;
                end
            end
        end
    end

    // ------------------------------------------------------------------
    // Wishbone read path: registers registered here, buffer words straight
    // from the BRAM output registers (both valid the cycle ack is high).
    // ------------------------------------------------------------------
    reg [31:0] reg_q;
    reg        win_d, buf_d;
    reg [1:0]  field_d;

    always @(posedge clk) begin
        if (rst) begin
            wb_ack <= 1'b0;
            reg_q  <= 32'd0;
            win_d  <= 1'b0; buf_d <= 1'b0; field_d <= 2'd0;
        end else begin
            wb_ack  <= wb_cyc & wb_stb & ~wb_ack;
            win_d   <= win;
            buf_d   <= buf_sel;
            field_d <= field;
            case (wb_adr[7:0])
                8'd0:  reg_q <= {28'd0, lat_err, overflow, done, busy};
                8'd1:  reg_q <= ID;
                8'd2:  reg_q <= {21'd0, n_beats};
                8'd3:  reg_q <= {27'd0, buf_sel, page};
                8'd4:  reg_q <= DEPTH;
                8'd5:  reg_q <= beats_in;
                8'd6:  reg_q <= beats_out;
                8'd7:  reg_q <= frames_in;
                8'd8:  reg_q <= frames_out;
                8'd9:  reg_q <= aborts;
                8'd10: reg_q <= lat_min;
                8'd11: reg_q <= lat_max;
                8'd12: reg_q <= lat_sum;
                8'd13: reg_q <= lat_count;
                8'd14: reg_q <= run_cycles;
                8'd15: reg_q <= underruns;
                8'd16: reg_q <= in_bubbles;
                8'd17: reg_q <= out_bubbles;
                8'd18: reg_q <= first_in;
                default: reg_q <= 32'd0;
            endcase
        end
    end

    reg [31:0] win_q;
    always @(*) begin
        case ({buf_d, field_d})
            3'b000: win_q = in_lo_q;
            3'b001: win_q = in_hi_q;
            3'b010: win_q = {22'd0, in_ctl_q};
            3'b011: win_q = {16'd0, in_gap_q};
            3'b100: win_q = out_lo_q;
            3'b101: win_q = out_hi_q;
            3'b110: win_q = {22'd0, out_ctl_q};
            default: win_q = out_ts_q;
        endcase
    end

    assign wb_dat_r = win_d ? win_q : reg_q;
endmodule

`default_nettype wire
