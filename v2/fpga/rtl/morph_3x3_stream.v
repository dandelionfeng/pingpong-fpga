`timescale 1ns/1ps

// 1-bit 3x3 binary morphology stage (DILATE=0: erosion, DILATE=1: dilation)
// with replicate border padding and full valid/ready backpressure.
module morph_3x3_stream #(
    parameter integer W      = 640,
    parameter integer H      = 360,
    parameter integer DILATE = 0,
    parameter integer XW     = $clog2(W),
    parameter integer YW     = $clog2(H + 1)
) (
    input  wire          clk,
    input  wire          rst_n,
    input  wire          start,
    input  wire          in_valid,
    output wire          in_ready,
    input  wire          in_data,
    output reg           out_valid,
    input  wire          out_ready,
    output reg           out_data,
    output reg  [XW-1:0] out_x,
    output reg  [YW-1:0] out_y,
    output reg           out_last
);
    wire          win_valid;
    wire          win_ready;
    wire          w00, w01, w02;
    wire          w10, w11, w12;
    wire          w20, w21, w22;
    wire [XW-1:0] win_x;
    wire [YW-1:0] win_y;
    wire          win_last;

    window_3x3_stream #(
        .W  (W),
        .H  (H),
        .DW (1),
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

    wire [8:0] tap_vec = {w00, w01, w02, w10, w11, w12, w20, w21, w22};
    wire morph_bit = (DILATE != 0) ? (|tap_vec) : (&tap_vec);
    wire out_en = !out_valid || out_ready;
    assign win_ready = out_en;

    always @(posedge clk or negedge rst_n) begin
        if (!rst_n) begin
            out_valid <= 1'b0;
            out_data  <= 1'b0;
            out_x     <= {XW{1'b0}};
            out_y     <= {YW{1'b0}};
            out_last  <= 1'b0;
        end else if (out_en) begin
            out_valid <= win_valid;
            if (win_valid) begin
                out_data <= morph_bit;
                out_x    <= win_x;
                out_y    <= win_y;
                out_last <= win_last;
            end
        end
    end
endmodule
