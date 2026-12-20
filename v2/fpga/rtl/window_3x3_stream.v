`timescale 1ns/1ps

// Parameterized 3x3 streaming sliding-window generator with replicate borders.
// Uses two simple dual-port (1R1W) line buffers written one cycle after read so
// read and write addresses never collide (requires W >= 4).
module window_3x3_stream #(
    parameter integer W  = 640,
    parameter integer H  = 360,
    parameter integer DW = 8,
    parameter integer XW = $clog2(W),
    parameter integer YW = $clog2(H + 1)
) (
    input  wire            clk,
    input  wire            rst_n,
    input  wire            start,
    input  wire            in_valid,
    output wire            in_ready,
    input  wire [DW-1:0]   in_data,
    output reg             out_valid,
    input  wire            out_ready,
    output reg  [DW-1:0]   w00,
    output reg  [DW-1:0]   w01,
    output reg  [DW-1:0]   w02,
    output reg  [DW-1:0]   w10,
    output reg  [DW-1:0]   w11,
    output reg  [DW-1:0]   w12,
    output reg  [DW-1:0]   w20,
    output reg  [DW-1:0]   w21,
    output reg  [DW-1:0]   w22,
    output reg  [XW-1:0]   out_x,
    output reg  [YW-1:0]   out_y,
    output reg             out_last
);
    (* ram_style = "bram" *) reg [DW-1:0] line_m1 [0:W-1];
    (* ram_style = "bram" *) reg [DW-1:0] line_m2 [0:W-1];

    reg              active;
    reg              in_done;
    reg              bot_mode;
    reg              bot_done;
    reg              flush_right;
    reg [XW-1:0]     in_x;
    reg [YW-1:0]     in_y;
    reg [XW-1:0]     bot_x;

    // Stage 1: synchronous line-buffer readout + captured current pixel
    reg              s1_valid;
    reg              s1_bottom;
    reg [XW-1:0]     s1_x;
    reg [YW-1:0]     s1_y;
    reg [DW-1:0]     s1_cur;
    reg [DW-1:0]     s1_r1;
    reg [DW-1:0]     s1_r2;

    // Shift-window left and center columns for the current row
    reg [DW-1:0]     c0_t, c1_t;
    reg [DW-1:0]     c0_m, c1_m;
    reg [DW-1:0]     c0_b, c1_b;
    reg [YW-1:0]     flush_y;
    reg              flush_last;

    wire pipe_en = !out_valid || out_ready;
    wire do_in_fire  = active && !in_done && !bot_mode && !flush_right && pipe_en && in_valid;
    wire do_bot_fire = active &&  bot_mode && !bot_done && !flush_right && pipe_en;
    assign in_ready  = active && !in_done && !bot_mode && !flush_right && pipe_en;

    wire             rd_en   = do_in_fire || do_bot_fire;
    wire [XW-1:0]    rd_addr = do_bot_fire ? bot_x : in_x;
    wire             wr_en   = pipe_en && !flush_right && s1_valid && !s1_bottom;

    // Reset-free clocked memory block so Anlogic TD infers true ERAM/BRAM.
    always @(posedge clk) begin
        if (rd_en) begin
            s1_r1 <= line_m1[rd_addr];
            s1_r2 <= line_m2[rd_addr];
        end
        if (wr_en) begin
            line_m1[s1_x] <= s1_cur;
            line_m2[s1_x] <= s1_r1;
        end
    end

    // Vertical border replicate selection
    wire [DW-1:0] col_top = s1_bottom ? s1_r2 : ((s1_y == {{(YW-1){1'b0}}, 1'b1}) ? s1_r1 : s1_r2);
    wire [DW-1:0] col_mid = s1_r1;
    wire [DW-1:0] col_bot = s1_bottom ? s1_r1 : s1_cur;

    always @(posedge clk or negedge rst_n) begin
        if (!rst_n) begin
            active      <= 1'b0;
            in_done     <= 1'b0;
            bot_mode    <= 1'b0;
            bot_done    <= 1'b0;
            flush_right <= 1'b0;
            in_x        <= {XW{1'b0}};
            in_y        <= {YW{1'b0}};
            bot_x       <= {XW{1'b0}};
            s1_valid    <= 1'b0;
            s1_bottom   <= 1'b0;
            s1_x        <= {XW{1'b0}};
            s1_y        <= {YW{1'b0}};
            s1_cur      <= {DW{1'b0}};
            c0_t        <= {DW{1'b0}};
            c1_t        <= {DW{1'b0}};
            c0_m        <= {DW{1'b0}};
            c1_m        <= {DW{1'b0}};
            c0_b        <= {DW{1'b0}};
            c1_b        <= {DW{1'b0}};
            flush_y     <= {YW{1'b0}};
            flush_last  <= 1'b0;
            out_valid   <= 1'b0;
            w00         <= {DW{1'b0}};
            w01         <= {DW{1'b0}};
            w02         <= {DW{1'b0}};
            w10         <= {DW{1'b0}};
            w11         <= {DW{1'b0}};
            w12         <= {DW{1'b0}};
            w20         <= {DW{1'b0}};
            w21         <= {DW{1'b0}};
            w22         <= {DW{1'b0}};
            out_x       <= {XW{1'b0}};
            out_y       <= {YW{1'b0}};
            out_last    <= 1'b0;
        end else if (start && !active) begin
            active      <= 1'b1;
            in_done     <= 1'b0;
            bot_mode    <= 1'b0;
            bot_done    <= 1'b0;
            flush_right <= 1'b0;
            in_x        <= {XW{1'b0}};
            in_y        <= {YW{1'b0}};
            bot_x       <= {XW{1'b0}};
            s1_valid    <= 1'b0;
            out_valid   <= 1'b0;
            out_last    <= 1'b0;
        end else if (pipe_en) begin
            out_valid <= 1'b0;
            if (out_valid && out_ready && out_last) begin
                active <= 1'b0;
            end

            if (flush_right) begin
                // Replicate right-most column for x = W - 1
                out_valid   <= 1'b1;
                w00         <= c0_t; w01 <= c1_t; w02 <= c1_t;
                w10         <= c0_m; w11 <= c1_m; w12 <= c1_m;
                w20         <= c0_b; w21 <= c1_b; w22 <= c1_b;
                out_x       <= W - 1;
                out_y       <= flush_y;
                out_last    <= flush_last;
                flush_right <= 1'b0;
            end else if (s1_valid) begin
                s1_valid <= 1'b0;
                if (s1_x == {XW{1'b0}}) begin
                    // Replicate left-most column
                    c0_t <= col_top; c1_t <= col_top;
                    c0_m <= col_mid; c1_m <= col_mid;
                    c0_b <= col_bot; c1_b <= col_bot;
                end else begin
                    if (s1_y != {YW{1'b0}}) begin
                        out_valid <= 1'b1;
                        w00 <= c0_t; w01 <= c1_t; w02 <= col_top;
                        w10 <= c0_m; w11 <= c1_m; w12 <= col_mid;
                        w20 <= c0_b; w21 <= c1_b; w22 <= col_bot;
                        out_x    <= s1_x - 1'b1;
                        out_y    <= s1_y - 1'b1;
                        out_last <= 1'b0;
                    end
                    c0_t <= c1_t; c1_t <= col_top;
                    c0_m <= c1_m; c1_m <= col_mid;
                    c0_b <= c1_b; c1_b <= col_bot;
                end

                if (s1_x == W - 1 && s1_y != {YW{1'b0}}) begin
                    flush_right <= 1'b1;
                    flush_y     <= s1_y - 1'b1;
                    flush_last  <= s1_bottom;
                end

                if (s1_x == W - 1 && s1_y == H - 1 && !s1_bottom) begin
                    bot_mode <= 1'b1;
                    bot_x    <= {XW{1'b0}};
                end
            end

            // Issue next column read when not performing right-edge flush
            if (!flush_right) begin
                if (do_in_fire) begin
                    s1_cur    <= in_data;
                    s1_x      <= in_x;
                    s1_y      <= in_y;
                    s1_bottom <= 1'b0;
                    s1_valid  <= 1'b1;
                    if (in_x == W - 1) begin
                        in_x <= {XW{1'b0}};
                        if (in_y == H - 1)
                            in_done <= 1'b1;
                        else
                            in_y <= in_y + 1'b1;
                    end else begin
                        in_x <= in_x + 1'b1;
                    end
                end else if (do_bot_fire) begin
                    s1_x      <= bot_x;
                    s1_y      <= H[YW-1:0];
                    s1_bottom <= 1'b1;
                    s1_valid  <= 1'b1;
                    if (bot_x == W - 1)
                        bot_done <= 1'b1;
                    else
                        bot_x <= bot_x + 1'b1;
                end
            end
        end
    end
endmodule
