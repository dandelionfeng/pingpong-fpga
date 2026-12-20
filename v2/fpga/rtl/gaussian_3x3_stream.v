`timescale 1ns/1ps

// Integer 3x3 Gaussian filter:
//   kernel = [1 2 1; 2 4 2; 1 2 1] / 16 with round-half-up (+8 >> 4).
// Pipelined after the 3x3 window stage for clean 125 MHz timing closure.
module gaussian_3x3_stream #(
    parameter integer W  = 640,
    parameter integer H  = 360,
    parameter integer XW = $clog2(W),
    parameter integer YW = $clog2(H + 1)
) (
    input  wire          clk,
    input  wire          rst_n,
    input  wire          start,
    input  wire          in_valid,
    output wire          in_ready,
    input  wire [7:0]    in_data,
    output reg           out_valid,
    input  wire          out_ready,
    output reg  [7:0]    out_data,
    output reg  [XW-1:0] out_x,
    output reg  [YW-1:0] out_y,
    output reg           out_last
);
    wire          win_valid;
    wire          win_ready;
    wire [7:0]    w00, w01, w02;
    wire [7:0]    w10, w11, w12;
    wire [7:0]    w20, w21, w22;
    wire [XW-1:0] win_x;
    wire [YW-1:0] win_y;
    wire          win_last;

    window_3x3_stream #(
        .W  (W),
        .H  (H),
        .DW (8),
        .XW (XW),
        .YW (YW)
    ) u_win (
        .clk       (clk),
        .rst_n     (rst_n),
        .start     (start),
        .in_valid  (in_valid),
        .in_ready  (in_ready),
        .in_data   (in_data),
        .out_valid (win_valid),
        .out_ready (win_ready),
        .w00       (w00), .w01 (w01), .w02 (w02),
        .w10       (w10), .w11 (w11), .w12 (w12),
        .w20       (w20), .w21 (w21), .w22 (w22),
        .out_x     (win_x),
        .out_y     (win_y),
        .out_last  (win_last)
    );

    // Stage 1: horizontal row sums (max 4*255 = 1020, fits in 10 bits)
    reg          s1_valid;
    reg [9:0]    s1_r0;
    reg [9:0]    s1_r1;
    reg [9:0]    s1_r2;
    reg [XW-1:0] s1_x;
    reg [YW-1:0] s1_y;
    reg          s1_last;

    wire s2_en = !out_valid || out_ready;
    wire s1_en = !s1_valid  || s2_en;
    assign win_ready = s1_en;

    wire [9:0]  row0_sum = {2'd0, w00} + {1'd0, w01, 1'b0} + {2'd0, w02};
    wire [9:0]  row1_sum = {2'd0, w10} + {1'd0, w11, 1'b0} + {2'd0, w12};
    wire [9:0]  row2_sum = {2'd0, w20} + {1'd0, w21, 1'b0} + {2'd0, w22};
    wire [11:0] total_sum = {2'd0, s1_r0} + {1'd0, s1_r1, 1'b0} + {2'd0, s1_r2} + 12'd8;

    always @(posedge clk or negedge rst_n) begin
        if (!rst_n) begin
            s1_valid  <= 1'b0;
            s1_r0     <= 10'd0;
            s1_r1     <= 10'd0;
            s1_r2     <= 10'd0;
            s1_x      <= {XW{1'b0}};
            s1_y      <= {YW{1'b0}};
            s1_last   <= 1'b0;
            out_valid <= 1'b0;
            out_data  <= 8'd0;
            out_x     <= {XW{1'b0}};
            out_y     <= {YW{1'b0}};
            out_last  <= 1'b0;
        end else begin
            if (s1_en) begin
                s1_valid <= win_valid;
                if (win_valid) begin
                    s1_r0   <= row0_sum;
                    s1_r1   <= row1_sum;
                    s1_r2   <= row2_sum;
                    s1_x    <= win_x;
                    s1_y    <= win_y;
                    s1_last <= win_last;
                end
            end
            if (s2_en) begin
                out_valid <= s1_valid;
                if (s1_valid) begin
                    out_data <= total_sum[11:4];
                    out_x    <= s1_x;
                    out_y    <= s1_y;
                    out_last <= s1_last;
                end
            end
        end
    end
endmodule
