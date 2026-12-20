`timescale 1ns/1ps

// Ground-up rewrite of the 7-stage FPGA motion Mask AXI4-Stream engine.
// Wire ABI: ABM7 request (32B header + W*H GRAY8) -> AMR7 response (48B header + W*H/8 1-bit LSB mask).
//
// Processing pipeline:
//   1. 3x3 integer Gaussian [1 2 1; 2 4 2; 1 2 1] (+8 >> 4), replicate borders
//   2. Per-eye ERAM history lookup & update (9 pixels per 72-bit word, two eyes resident)
//   3. Absolute difference and strict > threshold comparison (gated by ref_valid)
//   4..7. Four-stage 3x3 binary morphology: Erode -> Dilate -> Dilate -> Erode
//
// Flags byte (header beat 1, byte 26 = s_data[87:80]):
//   bit 0 (s_data[80]): clear_all_history (resets both eyes before this frame)
//   bit 1 (s_data[81]): seed_eye_only (forces ref_valid=0 for addressed eye without
//                       invalidating the opposite eye's ERAM history)
module motion_mask_axis #(
    parameter integer W      = 640,
    parameter integer H      = 360,
    parameter integer N      = W * H,
    parameter integer GROUPS = N / 9,
    parameter integer AW     = $clog2(2 * GROUPS)
) (
    input  wire         clk,
    input  wire         rst_n,
    input  wire [127:0] s_data,
    input  wire         s_valid,
    output wire         s_ready,
    output wire [127:0] m_data,
    output wire         m_valid,
    input  wire         m_ready,
    output wire         m_last,
    output reg          fault
);
    localparam [31:0] REQ_MAGIC    = 32'h374d4241; // "ABM7"
    localparam [31:0] RSP_MAGIC    = 32'h37524d41; // "AMR7"
    localparam [31:0] HW_VERSION   = 32'd1;
    localparam [31:0] PAYLOAD_BYTES = N / 8;
    localparam [15:0] IMAGE_W      = W;
    localparam [15:0] IMAGE_H      = H;

    localparam [2:0] ST_HDR0  = 3'd0,
                     ST_HDR1  = 3'd1,
                     ST_FEED  = 3'd2,
                     ST_DRAIN = 3'd3,
                     ST_FAULT = 3'd4;

    reg [2:0]   state;
    reg         frame_start;

    // Active frame metadata
    reg         eye;
    reg         ref_valid;
    reg [1:0]   ref_present;
    reg [31:0]  config_tag;
    reg [31:0]  last_config;
    reg [63:0]  pair_id;
    reg [63:0]  timestamp_ns;
    reg [63:0]  ref_id;
    reg [63:0]  ref_pair_id [0:1];
    reg [7:0]   threshold;

    // 128-bit H2C unpacker (16 GRAY8 pixels per beat)
    reg [127:0] rx_word;
    reg         rx_loaded;
    reg [3:0]   rx_lane;
    reg [31:0]  rx_pixels;

    wire pix_in_valid = (state == ST_FEED) && rx_loaded;
    wire pix_in_ready;

    assign s_ready = (state == ST_HDR0) ||
                     (state == ST_HDR1) ||
                     ((state == ST_FEED) && !rx_loaded && (rx_pixels < N));

    // Stage 1: Integer 3x3 Gaussian
    wire       g_valid;
    wire       g_ready;
    wire [7:0] g_data;
    wire       g_last;

    gaussian_3x3_stream #(
        .W (W),
        .H (H)
    ) u_gaussian (
        .clk       (clk),
        .rst_n     (rst_n),
        .start     (frame_start),
        .in_valid  (pix_in_valid),
        .in_ready  (pix_in_ready),
        .in_data   (rx_word[8 * rx_lane +: 8]),
        .out_valid (g_valid),
        .out_ready (g_ready),
        .out_data  (g_data),
        .out_x     (),
        .out_y     (),
        .out_last  (g_last)
    );

    // Stage 2: Two-eye 72-bit ERAM frame history (9 pixels/word)
    (* ram_style = "bram" *) reg [71:0] hist_ram [0:2 * GROUPS - 1];
    reg [71:0]   prev_word;
    reg [71:0]   curr_word;
    reg [AW-1:0] grp_addr;
    reg [3:0]    grp_lane;

    wire          hdr1_fire     = s_valid && s_ready && (state == ST_HDR1);
    wire          hist_rd_next  = g_valid && g_ready && (grp_lane == 4'd8) && !g_last;
    wire          hist_wr_en    = g_valid && g_ready && (grp_lane == 4'd8);
    wire [AW-1:0] hist_rd_addr  = hdr1_fire ? (s_data[64] ? GROUPS[AW-1:0] : {AW{1'b0}})
                                            : (grp_addr + 1'b1);

    // Reset-free clocked RAM block for clean ERAM inference (read addr != write addr).
    always @(posedge clk) begin
        if (hdr1_fire || hist_rd_next) begin
            prev_word <= hist_ram[hist_rd_addr];
        end
        if (hist_wr_en) begin
            hist_ram[grp_addr] <= {g_data, curr_word[63:0]};
        end
    end

    wire [7:0] prev_lane_px = prev_word[8 * grp_lane +: 8];

    // Stage 3a: Pipeline cut between ERAM byte-lane mux and absdiff/threshold
    reg       d_valid;
    reg       d_last;
    reg [7:0] d_curr;
    reg [7:0] d_prev;

    // Stage 3b: Registered threshold output into morphology chain
    reg       t_valid;
    reg       t_last;
    reg       t_bit;

    wire [7:0] abs_diff = (d_curr >= d_prev) ? (d_curr - d_prev) : (d_prev - d_curr);
    wire       cmp_bit  = ref_valid && (abs_diff > threshold);

    wire [4:0] m_v;
    wire [4:0] m_r;
    wire [4:0] m_px;
    wire [4:0] m_lst;

    wire t_en = !t_valid || m_r[0];
    assign g_ready = !d_valid || t_en;

    assign m_v[0]   = t_valid;
    assign m_px[0]  = t_bit;
    assign m_lst[0] = t_last;

    // Stages 4..7: Binary morphology Erode -> Dilate -> Dilate -> Erode
    genvar st;
    generate
        for (st = 0; st < 4; st = st + 1) begin : g_morph
            morph_3x3_stream #(
                .W      (W),
                .H      (H),
                .DILATE ((st == 1) || (st == 2))
            ) u_morph (
                .clk       (clk),
                .rst_n     (rst_n),
                .start     (frame_start),
                .in_valid  (m_v[st]),
                .in_ready  (m_r[st]),
                .in_data   (m_px[st]),
                .out_valid (m_v[st + 1]),
                .out_ready (m_r[st + 1]),
                .out_data  (m_px[st + 1]),
                .out_x     (),
                .out_y     (),
                .out_last  (m_lst[st + 1])
            );
        end
    endgenerate

    // 128-bit C2H LSB-first mask packer & AMR7 response header transmitter
    reg [6:0]   pack_bit;
    reg [127:0] pack_shift;
    reg [127:0] tx_payload;
    reg         tx_payload_valid;
    reg         tx_payload_last;
    reg         tx_active;
    reg [1:0]   tx_hdr_idx;

    wire [127:0] hdr_beat0 = {pair_id, config_tag, RSP_MAGIC};
    wire [127:0] hdr_beat1 = {ref_id, timestamp_ns};
    wire [127:0] hdr_beat2 = {HW_VERSION, PAYLOAD_BYTES, IMAGE_H, IMAGE_W,
                              threshold, 8'd0, 7'd0, ref_valid, 7'd0, eye};

    assign m_valid = tx_active && ((tx_hdr_idx != 2'd3) || tx_payload_valid);
    assign m_last  = tx_active && (tx_hdr_idx == 2'd3) && tx_payload_valid && tx_payload_last;
    assign m_data  = (tx_hdr_idx == 2'd0) ? hdr_beat0 :
                     (tx_hdr_idx == 2'd1) ? hdr_beat1 :
                     (tx_hdr_idx == 2'd2) ? hdr_beat2 : tx_payload;

    wire payload_consumed = m_valid && m_ready && (tx_hdr_idx == 2'd3);
    assign m_r[4] = !tx_payload_valid || payload_consumed;

    // Header 1 decode helpers
    wire next_eye       = s_data[64];
    wire next_clear_all = (config_tag != last_config) || s_data[80];
    wire next_seed_only = s_data[81];
    wire next_ref_ok    = !next_clear_all && !next_seed_only && ref_present[next_eye];

    always @(posedge clk or negedge rst_n) begin
        if (!rst_n) begin
            state            <= ST_HDR0;
            frame_start      <= 1'b0;
            eye              <= 1'b0;
            ref_valid        <= 1'b0;
            ref_present      <= 2'b00;
            config_tag       <= 32'd0;
            last_config      <= 32'd0;
            pair_id          <= 64'd0;
            timestamp_ns     <= 64'd0;
            ref_id           <= 64'd0;
            ref_pair_id[0]   <= 64'd0;
            ref_pair_id[1]   <= 64'd0;
            threshold        <= 8'd12;
            rx_word          <= 128'd0;
            rx_loaded        <= 1'b0;
            rx_lane          <= 4'd0;
            rx_pixels        <= 32'd0;
            grp_addr         <= {AW{1'b0}};
            grp_lane         <= 4'd0;
            curr_word        <= 72'd0;
            d_valid          <= 1'b0;
            d_last           <= 1'b0;
            d_curr           <= 8'd0;
            d_prev           <= 8'd0;
            t_valid          <= 1'b0;
            t_last           <= 1'b0;
            t_bit            <= 1'b0;
            pack_bit         <= 7'd0;
            pack_shift       <= 128'd0;
            tx_payload       <= 128'd0;
            tx_payload_valid <= 1'b0;
            tx_payload_last  <= 1'b0;
            tx_active        <= 1'b0;
            tx_hdr_idx       <= 2'd0;
            fault            <= 1'b0;
        end else begin
            frame_start <= 1'b0;

            // Pipeline Stage 3a (ERAM mux -> register)
            if (g_ready) begin
                d_valid <= g_valid;
                if (g_valid) begin
                    d_curr <= g_data;
                    d_prev <= ref_valid ? prev_lane_px : 8'd0;
                    d_last <= g_last;
                end
            end

            // Pipeline Stage 3b (absdiff & threshold -> register)
            if (t_en) begin
                t_valid <= d_valid;
                if (d_valid) begin
                    t_bit  <= cmp_bit;
                    t_last <= d_last;
                end
            end

            // H2C request reception
            if (s_valid && s_ready) begin
                case (state)
                    ST_HDR0: begin
                        if (s_data[31:0] != REQ_MAGIC) begin
                            state       <= ST_FAULT;
                            fault       <= 1'b1;
                            ref_present <= 2'b00;
                        end else begin
                            config_tag <= s_data[63:32];
                            pair_id    <= s_data[127:64];
                            state      <= ST_HDR1;
                        end
                    end

                    ST_HDR1: begin
                        timestamp_ns     <= s_data[63:0];
                        eye              <= next_eye;
                        threshold        <= s_data[79:72];
                        ref_valid        <= next_ref_ok;
                        ref_id           <= next_ref_ok ? ref_pair_id[next_eye] : 64'd0;
                        if (next_clear_all) begin
                            ref_present  <= 2'b00;
                        end
                        last_config      <= config_tag;
                        grp_addr         <= next_eye ? GROUPS[AW-1:0] : {AW{1'b0}};
                        grp_lane         <= 4'd0;
                        curr_word        <= 72'd0;
                        frame_start      <= 1'b1;
                        state            <= ST_FEED;
                        rx_pixels        <= 32'd0;
                        rx_lane          <= 4'd0;
                        rx_loaded        <= 1'b0;
                        pack_bit         <= 7'd0;
                        pack_shift       <= 128'd0;
                        tx_payload_valid <= 1'b0;
                        tx_payload_last  <= 1'b0;
                        tx_active        <= 1'b1;
                        tx_hdr_idx       <= 2'd0;
                    end

                    ST_FEED: begin
                        rx_word   <= s_data;
                        rx_lane   <= 4'd0;
                        rx_loaded <= 1'b1;
                    end

                    default: begin
                    end
                endcase
            end

            // Pixel unpacking into Gaussian stage
            if (pix_in_valid && pix_in_ready) begin
                rx_pixels <= rx_pixels + 32'd1;
                if (rx_lane == 4'd15) begin
                    rx_loaded <= 1'b0;
                end else begin
                    rx_lane <= rx_lane + 4'd1;
                end
                if (rx_pixels == N - 1) begin
                    state     <= ST_DRAIN;
                    rx_loaded <= 1'b0;
                end
            end

            // ERAM 9-pixel packing cursor
            if (g_valid && g_ready) begin
                curr_word[8 * grp_lane +: 8] <= g_data;
                if (grp_lane == 4'd8) begin
                    grp_addr <= grp_addr + 1'b1;
                    grp_lane <= 4'd0;
                end else begin
                    grp_lane <= grp_lane + 4'd1;
                end
            end

            // 128-bit output mask packing
            if (payload_consumed) begin
                tx_payload_valid <= 1'b0;
            end
            if (m_v[4] && m_r[4]) begin
                pack_shift[pack_bit] <= m_px[4];
                if (pack_bit == 7'd127) begin
                    tx_payload       <= {m_px[4], pack_shift[126:0]};
                    tx_payload_last  <= m_lst[4];
                    tx_payload_valid <= 1'b1;
                    pack_bit         <= 7'd0;
                end else begin
                    pack_bit <= pack_bit + 7'd1;
                end
            end

            // C2H response handshake
            if (m_valid && m_ready) begin
                if (tx_hdr_idx != 2'd3) begin
                    tx_hdr_idx <= tx_hdr_idx + 2'd1;
                end else if (tx_payload_last) begin
                    tx_active        <= 1'b0;
                    state            <= ST_HDR0;
                    ref_present[eye] <= 1'b1;
                    ref_pair_id[eye] <= pair_id;
                end
            end
        end
    end
endmodule
