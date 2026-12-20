"""Build the PH1A90 PCIe SGDMA + v2 motion_mask_axis bitstream in an isolated directory.

Never modifies or builds inside the reference/old private IP project directory.
Copies only required read-only Anlogic private IPs into an external build workspace,
integrates the rewritten v2/fpga/rtl/*.v sources, and runs Anlogic TD 6.2 to generate
the new bitstream and timing/area reports.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

FPGA_DIR = Path(__file__).resolve().parent
V2_RTL_DIR = FPGA_DIR / "rtl"

DEFAULT_IP_SRC = Path(r"C:\FPGA competition\code\hardware\project")
DEFAULT_BUILD_DIR = Path(r"C:\FPGA-rebuild-fpga-build\td_proj")
DEFAULT_TD_EXE = Path(r"C:\Anlogic\TD_Release_2026.1_SP2.200.067\bin\td_commands_prompt.exe")

V2_RTL_FILES = [
    "window_3x3_stream.v",
    "gaussian_3x3_stream.v",
    "morph_3x3_stream.v",
    "motion_mask_axis.v",
]

# Minimal private IP Verilog sources required for PH1A90 PCIe Gen2x1 SGDMA + BAR0 + UART.
PRIVATE_VERILOG_FILES = [
    ("uisrc/01_rtl/para_def.vh", True),
    ("uisrc/03_ip/sgdma/src_enc/sgdma_ip_all.enc.v", False),
    ("uisrc/03_ip/sgdma/sgdma_subsys.v", False),
    ("uisrc/03_ip/sgdma/sgdma_app/src/axil_anal.v", False),
    ("uisrc/03_ip/sgdma/sgdma_app/src/sgdma_app.v", False),
    ("uisrc/03_ip/sgdma/sgdma_app/src/usr_axi4st_c2h.v", False),
    ("uisrc/03_ip/sgdma/sgdma_app/src/usr_axi4st_h2c.v", False),
    ("uisrc/03_ip/sgdma/sgdma_app/src/usr_axi4st_lp.v", False),
    ("uisrc/03_ip/sgdma/sgdma_app/src/usr_cfgrw.v", False),
    ("uisrc/03_ip/sgdma/sgdma_app/src/usr_ctrl.v", False),
    ("uisrc/03_ip/sgdma/sgdma_app/src/usr_dmarw.v", False),
    ("uisrc/03_ip/sgdma/sgdma_app/src/usr_irq.v", False),
    ("uisrc/03_ip/sgdma/pcie_bridge/bridge_v1_ph1/case_ep/al_pcie_if_ep.v", False),
    ("uisrc/03_ip/sgdma/pcie_bridge/bridge_v1_ph1/al_pcie_if/tx_if/axi4_st_mux.v", False),
    ("uisrc/03_ip/sgdma/pcie_bridge/bridge_v1_ph1/al_pcie_if/tx_if/pcie_tx_client02rq_new.v", False),
    ("uisrc/03_ip/sgdma/pcie_bridge/bridge_v1_ph1/al_pcie_if/tx_if/pcie_tx_client12cc.v", False),
    ("uisrc/03_ip/sgdma/pcie_bridge/bridge_v1_ph1/al_pcie_if/rx_if/pcie_rx_bypass2rc.v", False),
    ("uisrc/03_ip/sgdma/pcie_bridge/bridge_v1_ph1/al_pcie_if/rx_if/pcie_rx_trgt2cq.v", False),
    ("uisrc/03_ip/sgdma/pcie_bridge/bridge_v1_ph1/al_pcie_if/sideband_if/pcie_sideband_dbi2mgmt.v", False),
    ("uisrc/03_ip/sgdma/pcie_bridge/bridge_v1_ph1/al_pcie_if/sideband_if/pcie_sideband_msi.v", False),
    ("uisrc/01_rtl/debug_uart.v", False),
]

PRIVATE_IPC_FILES = [
    "al_ip/PH1_LOGIC_PCIE.ipc",
    "al_ip/sgdma_pll.ipc",
]

TOP_VERILOG = r"""`timescale 1ns/1ps

// Clean v2 PH1A90 PCIe Gen2 x1 SGDMA top integrating rewritten motion_mask_axis.
module v2_motion_pcie_top #(
    parameter LINK_WIDTH    = 1,
    parameter DEVICE_FAMILY = "PH1A",
    parameter USER_CLK_FREQ = 125,
    parameter DATA_WIDTH    = 128,
    parameter KEEP_WIDTH    = DATA_WIDTH / 8,
    parameter H2C_CHNL_NUM  = 1,
    parameter C2H_CHNL_NUM  = 1,
    parameter USR_IRQ_NUM   = 16,
    parameter MIPI_LAN      = 4
)(
    input  wire                  sys_clk,
    input  wire                  refclk_p,
    input  wire                  refclk_n,
    output wire [LINK_WIDTH-1:0] txp,
    output wire [LINK_WIDTH-1:0] txn,
    input  wire [LINK_WIDTH-1:0] rxp,
    input  wire [LINK_WIDTH-1:0] rxn,
    input  wire                  pcie_mperst,
    input  wire                  mipi_ref_clk_p,
    input  wire                  mipi_clk_hs_rx_p,
    input  wire [MIPI_LAN-1:0]   mipi_data_hs_p,
    output wire                  cam_scl,
    inout  wire                  cam_sda,
    output wire                  cam_mclk,
    output wire                  cam_xclr,
    output wire                  uart_tx,
    input  wire                  uart_rx
);
`ifdef MSI_EN
    localparam IRQ_LGCY_EN = 0; localparam IRQ_MSI_EN = 1; localparam IRQ_MSIX_EN = 0;
`elsif MSIX_EN
    localparam IRQ_LGCY_EN = 0; localparam IRQ_MSI_EN = 0; localparam IRQ_MSIX_EN = 1;
`else
    localparam IRQ_LGCY_EN = 1; localparam IRQ_MSI_EN = 0; localparam IRQ_MSIX_EN = 0;
`endif
`ifdef AXI4MM_BUS_EN
    localparam AXI4MM_BUS_EN = 1;
`else
    localparam AXI4MM_BUS_EN = 0;
`endif
`ifdef AXI4ST_BUS_EN
    localparam AXI4ST_BUS_EN = 1;
`else
    localparam AXI4ST_BUS_EN = 0;
`endif
    localparam [3:0] H2C_DSC_BYP_MAP = 4'd0;
    localparam [3:0] C2H_DSC_BYP_MAP = 4'd0;
    localparam       DESC_BYP_EN     = 1'b0;

    wire [C2H_CHNL_NUM-1:0]             s0_axis_c2h_tready;
    wire [DATA_WIDTH*C2H_CHNL_NUM-1:0]  s0_axis_c2h_tdata;
    wire [KEEP_WIDTH*C2H_CHNL_NUM-1:0]  s0_axis_c2h_tkeep;
    wire [KEEP_WIDTH*C2H_CHNL_NUM-1:0]  s0_axis_c2h_tuser;
    wire [C2H_CHNL_NUM-1:0]             s0_axis_c2h_tlast;
    wire [C2H_CHNL_NUM-1:0]             s0_axis_c2h_tvalid;

    wire [H2C_CHNL_NUM-1:0]             m0_axis_h2c_tready;
    wire [DATA_WIDTH*H2C_CHNL_NUM-1:0]  m0_axis_h2c_tdata;
    wire [KEEP_WIDTH*H2C_CHNL_NUM-1:0]  m0_axis_h2c_tkeep;
    wire [KEEP_WIDTH*H2C_CHNL_NUM-1:0]  m0_axis_h2c_tuser;
    wire [H2C_CHNL_NUM-1:0]             m0_axis_h2c_tlast;
    wire [H2C_CHNL_NUM-1:0]             m0_axis_h2c_tvalid;

    wire [31:0] m_axil_awaddr;
    wire [2:0]  m_axil_awprot;
    wire        m_axil_awvalid;
    wire        m_axil_awready;
    wire [31:0] m_axil_wdata;
    wire [3:0]  m_axil_wstrb;
    wire        m_axil_wvalid;
    wire        m_axil_wready;
    wire        m_axil_bvalid;
    wire [1:0]  m_axil_bresp;
    wire        m_axil_bready;
    wire [31:0] m_axil_araddr;
    wire [2:0]  m_axil_arprot;
    wire        m_axil_arvalid;
    wire        m_axil_arready;
    wire [31:0] m_axil_rdata;
    wire [1:0]  m_axil_rresp;
    wire        m_axil_rvalid;
    wire        m_axil_rready;

    wire [USR_IRQ_NUM-1:0] usr_irq_req;
    wire [USR_IRQ_NUM-1:0] usr_irq_ack;
    wire                   msi_enable;
    wire [4:0]             msi_vector_width;

    wire [7:0] c2h_sts_0, h2c_sts_0, c2h_sts_1, h2c_sts_1;
    wire [7:0] c2h_sts_2, h2c_sts_2, c2h_sts_3, h2c_sts_3;

    wire sys_clk_g;
    wire app_auxclk;
    wire user_clk;
    wire user_rst_n;
    wire core_clk;
    wire pll_lock;
    wire user_link_up;

    // Power-on reset release for sgdma_pll
    reg  [9:0] int_por_cnt = 10'd0;
    wire       int_por_done = &int_por_cnt;
    reg        int_por_done_r = 1'b0;
    always @(posedge sys_clk_g) begin
        if (!int_por_done)
            int_por_cnt <= int_por_cnt + 1'b1;
        int_por_done_r <= int_por_done;
    end

    PH1_LOGIC_BUFG u_sys_clk_bufg (
        .i (sys_clk),
        .o (sys_clk_g)
    );

    sgdma_pll u_sgdma_pll (
        .refclk   (sys_clk_g),
        .reset    (!int_por_done_r),
        .lock     (pll_lock),
        .clk0_out (core_clk),
        .clk1_out (app_auxclk)
    );

    reg  [21:0] pll_lock_cnt;
    wire        pll_lock_stable_comb = (pll_lock_cnt == 22'h3FFFFF);
    always @(posedge core_clk or negedge pll_lock) begin
        if (!pll_lock)
            pll_lock_cnt <= 22'd0;
        else if (!pll_lock_stable_comb)
            pll_lock_cnt <= pll_lock_cnt + 1'b1;
    end

    reg pll_lock_stable;
    always @(posedge core_clk or negedge pll_lock) begin
        if (!pll_lock)
            pll_lock_stable <= 1'b0;
        else
            pll_lock_stable <= pll_lock_stable_comb;
    end

    wire tl_power_on_rstn = pcie_mperst & pll_lock_stable;

    // Unused legacy camera pins held in safe idle state
    assign cam_xclr = 1'b0;
    assign cam_mclk = 1'b0;
    assign cam_scl  = 1'b1;
    assign cam_sda  = 1'bz;

    sgdma_subsys #(
        .USER_CLK_FREQ   (USER_CLK_FREQ),
        .DEVICE_FAMILY   (DEVICE_FAMILY),
        .LINK_WIDTH      (LINK_WIDTH),
        .DATA_WIDTH      (DATA_WIDTH),
        .H2C_CHNL_NUM    (H2C_CHNL_NUM),
        .C2H_CHNL_NUM    (C2H_CHNL_NUM),
        .USR_IRQ_NUM     (USR_IRQ_NUM),
        .LGCY_EN         (IRQ_LGCY_EN),
        .MSI_EN          (IRQ_MSI_EN),
        .MSIX_EN         (IRQ_MSIX_EN),
        .AXI4MM_BUS_EN   (AXI4MM_BUS_EN),
        .AXI4ST_BUS_EN   (AXI4ST_BUS_EN),
        .H2C_DSC_BYP_MAP (H2C_DSC_BYP_MAP),
        .C2H_DSC_BYP_MAP (C2H_DSC_BYP_MAP)
    ) u_sgdma_subsys (
        .app_auxclk          (app_auxclk),
        .tl_power_on_rstn    (tl_power_on_rstn),
        .tl_clk_user         (core_clk),
        .pll_lock            (pll_lock),
        .ref_pad_clk_p       (refclk_p),
        .ref_pad_clk_n       (refclk_n),
        .pcie_tx_p           (txp),
        .pcie_tx_n           (txn),
        .pcie_rx_p           (rxp),
        .pcie_rx_n           (rxn),
        .c2h_sts_0           (c2h_sts_0),
        .h2c_sts_0           (h2c_sts_0),
        .c2h_sts_1           (c2h_sts_1),
        .h2c_sts_1           (h2c_sts_1),
        .c2h_sts_2           (c2h_sts_2),
        .h2c_sts_2           (h2c_sts_2),
        .c2h_sts_3           (c2h_sts_3),
        .h2c_sts_3           (h2c_sts_3),
        .s0_axis_c2h_tready  (s0_axis_c2h_tready),
        .s0_axis_c2h_tdata   (s0_axis_c2h_tdata),
        .s0_axis_c2h_tkeep   (s0_axis_c2h_tkeep),
        .s0_axis_c2h_tuser   (s0_axis_c2h_tuser),
        .s0_axis_c2h_tlast   (s0_axis_c2h_tlast),
        .s0_axis_c2h_tvalid  (s0_axis_c2h_tvalid),
        .m0_axis_h2c_tready  (m0_axis_h2c_tready),
        .m0_axis_h2c_tdata   (m0_axis_h2c_tdata),
        .m0_axis_h2c_tkeep   (m0_axis_h2c_tkeep),
        .m0_axis_h2c_tuser   (m0_axis_h2c_tuser),
        .m0_axis_h2c_tlast   (m0_axis_h2c_tlast),
        .m0_axis_h2c_tvalid  (m0_axis_h2c_tvalid),
        .m_axil_awaddr       (m_axil_awaddr),
        .m_axil_awprot       (m_axil_awprot),
        .m_axil_awvalid      (m_axil_awvalid),
        .m_axil_awready      (m_axil_awready),
        .m_axil_wdata        (m_axil_wdata),
        .m_axil_wstrb        (m_axil_wstrb),
        .m_axil_wvalid       (m_axil_wvalid),
        .m_axil_wready       (m_axil_wready),
        .m_axil_bvalid       (m_axil_bvalid),
        .m_axil_bresp        (m_axil_bresp),
        .m_axil_bready       (m_axil_bready),
        .m_axil_araddr       (m_axil_araddr),
        .m_axil_arprot       (m_axil_arprot),
        .m_axil_arvalid      (m_axil_arvalid),
        .m_axil_arready      (m_axil_arready),
        .m_axil_rdata        (m_axil_rdata),
        .m_axil_rresp        (m_axil_rresp),
        .m_axil_rvalid       (m_axil_rvalid),
        .m_axil_rready       (m_axil_rready),
        .usr_irq_req         (usr_irq_req),
        .usr_irq_ack         (usr_irq_ack),
        .msi_enable          (msi_enable),
        .msi_vector_width    (msi_vector_width),
        .user_link_up        (user_link_up),
        .user_clk            (user_clk),
        .user_rst_n          (user_rst_n)
    );

    wire motion_enable;
    wire motion_fault;

    motion_mask_axis #(
        .W (640),
        .H (360)
    ) u_motion_mask (
        .clk     (user_clk),
        .rst_n   (user_rst_n && motion_enable),
        .s_data  (m0_axis_h2c_tdata),
        .s_valid (m0_axis_h2c_tvalid && motion_enable),
        .s_ready (m0_axis_h2c_tready),
        .m_data  (s0_axis_c2h_tdata),
        .m_valid (s0_axis_c2h_tvalid),
        .m_ready (s0_axis_c2h_tready),
        .m_last  (s0_axis_c2h_tlast),
        .fault   (motion_fault)
    );
    assign s0_axis_c2h_tkeep = {KEEP_WIDTH{1'b1}};
    assign s0_axis_c2h_tuser = {KEEP_WIDTH{1'b0}};

    wire [DATA_WIDTH*C2H_CHNL_NUM-1:0] app_c2h_tdata_unused;
    wire [KEEP_WIDTH*C2H_CHNL_NUM-1:0] app_c2h_tkeep_unused;
    wire [KEEP_WIDTH*C2H_CHNL_NUM-1:0] app_c2h_tuser_unused;
    wire [C2H_CHNL_NUM-1:0]            app_c2h_tlast_unused;
    wire [C2H_CHNL_NUM-1:0]            app_c2h_tvalid_unused;

    sgdma_app #(
        .ODATA_WIDTH     (DATA_WIDTH),
        .OKEEP_WIDTH     (KEEP_WIDTH),
        .H2C_CHNL_NUM    (H2C_CHNL_NUM),
        .H2C_DSC_BYP_MAP (H2C_DSC_BYP_MAP),
        .C2H_CHNL_NUM    (C2H_CHNL_NUM),
        .C2H_DSC_BYP_MAP (C2H_DSC_BYP_MAP),
        .DESC_BYP_EN     (DESC_BYP_EN)
    ) u_sgdma_app (
        .motion_enable      (motion_enable),
        .usr_rst_n          (user_rst_n),
        .usr_clk            (user_clk),
        .m0_axis_h2c_tready (),
        .m0_axis_h2c_tdata  ({DATA_WIDTH{1'b0}}),
        .m0_axis_h2c_tkeep  ({KEEP_WIDTH{1'b0}}),
        .m0_axis_h2c_tuser  ({KEEP_WIDTH{1'b0}}),
        .m0_axis_h2c_tlast  (1'b0),
        .m0_axis_h2c_tvalid (1'b0),
        .s0_axis_c2h_tready (1'b0),
        .s0_axis_c2h_tdata  (app_c2h_tdata_unused),
        .s0_axis_c2h_tkeep  (app_c2h_tkeep_unused),
        .s0_axis_c2h_tuser  (app_c2h_tuser_unused),
        .s0_axis_c2h_tlast  (app_c2h_tlast_unused),
        .s0_axis_c2h_tvalid (app_c2h_tvalid_unused),
        .m_axil_awaddr      (m_axil_awaddr),
        .m_axil_awprot      (m_axil_awprot),
        .m_axil_awvalid     (m_axil_awvalid),
        .m_axil_awready     (m_axil_awready),
        .m_axil_wdata       (m_axil_wdata),
        .m_axil_wstrb       (m_axil_wstrb),
        .m_axil_wvalid      (m_axil_wvalid),
        .m_axil_wready      (m_axil_wready),
        .m_axil_bvalid      (m_axil_bvalid),
        .m_axil_bresp       (m_axil_bresp),
        .m_axil_bready      (m_axil_bready),
        .m_axil_araddr      (m_axil_araddr),
        .m_axil_arprot      (m_axil_arprot),
        .m_axil_arvalid     (m_axil_arvalid),
        .m_axil_arready     (m_axil_arready),
        .m_axil_rdata       (m_axil_rdata),
        .m_axil_rresp       (m_axil_rresp),
        .m_axil_rvalid      (m_axil_rvalid),
        .m_axil_rready      (m_axil_rready),
        .usr_irq_req        (usr_irq_req),
        .usr_irq_ack        (usr_irq_ack),
        .msi_enable         (msi_enable),
        .msi_vector_width   (msi_vector_width),
        .c2h_sts_0          (c2h_sts_0),
        .h2c_sts_0          (h2c_sts_0),
        .c2h_sts_1          (c2h_sts_1),
        .h2c_sts_1          (h2c_sts_1),
        .c2h_sts_2          (c2h_sts_2),
        .h2c_sts_2          (h2c_sts_2),
        .c2h_sts_3          (c2h_sts_3),
        .h2c_sts_3          (h2c_sts_3)
    );

    // Debug UART status (25 MHz app_auxclk domain)
    reg [1:0] dbg_pll_stable_sync;
    always @(posedge app_auxclk)
        dbg_pll_stable_sync <= {dbg_pll_stable_sync[0], pll_lock_stable};

    reg [2:0] dbg_link_up_sync;
    always @(posedge app_auxclk or negedge pll_lock) begin
        if (!pll_lock)
            dbg_link_up_sync <= 3'b0;
        else
            dbg_link_up_sync <= {dbg_link_up_sync[1:0], user_link_up};
    end

    reg [2:0] dbg_fault_sync;
    always @(posedge app_auxclk or negedge pll_lock) begin
        if (!pll_lock)
            dbg_fault_sync <= 3'b0;
        else
            dbg_fault_sync <= {dbg_fault_sync[1:0], motion_fault};
    end

    wire [15:0] dbg_uart_status = {
        12'd0,
        dbg_fault_sync[2],
        dbg_link_up_sync[2],
        dbg_pll_stable_sync[1],
        pll_lock
    };

    debug_uart #(
        .CLK_FREQ  (25_000_000),
        .BAUD_RATE (115200)
    ) u_debug_uart (
        .clk         (app_auxclk),
        .rst_n       (pll_lock),
        .tx          (uart_tx),
        .rx          (uart_rx),
        .status      (dbg_uart_status),
        .frame_count (32'd0)
    );
endmodule
"""

SDC_CONTENT = """create_clock -name sys_clk -period 40 -waveform {0 20} [get_ports {sys_clk}]
derive_clocks
set_false_path -to [lsearch -all -inline -exact [get_regs *dbg_link_up_sync*] {dbg_link_up_sync[0]}]
set_false_path -to [lsearch -all -inline -exact [get_regs *dbg_fault_sync*] {dbg_fault_sync[0]}]
"""

BUILD_TCL = """set stage device
if {[catch {
    import_device ph1_90.db -package PH1A90SEG324 -speed 2
    set stage open
    open_project v2_motion_pcie.al
    set stage elaborate
    elaborate -top v2_motion_pcie_top
    set stage constraints
    read_ip_adc -ip al_pcie_ip -file {al_ip/PH1_LOGIC_PCIE.adc}
    read_sdc -ip al_pcie_ip {al_ip/PH1_LOGIC_PCIE.sdc}
    read_adc {uisrc/04_pin/imx415_pcie.adc}
    read_sdc {v2_motion_pcie.sdc}
    set stage synthesis
    optimize_rtl
    optimize_gate
    legalize_phy_inst
    report_area -file v2_motion_gate.area
    export_db v2_motion_gate.db
    set stage place
    place
    set stage route
    route
    export_db v2_motion_route.db
    report_area -io_info -file v2_motion_route.area
    if {[llength [info commands update_timing]]} {update_timing -mode final}
    report_timing -file v2_motion_paths.rpt
    report_timing_summary -file v2_motion_timing.rpt
    set stage bitgen
    bitgen -bit afh03_v2_motion_mask.bit
    puts "AFH03_V2_MOTION_BUILD_PASS"
} message]} {
    puts stderr "AFH03_V2_MOTION_BUILD_FAIL stage=$stage: $message"
    exit 1
}
exit 0
"""


def make_project_xml(build_dir: Path) -> str:
    entries = []
    order = 1
    for rel, global_inc in PRIVATE_VERILOG_FILES:
        g_attr = '\n                    <Attr Name="GlobalIncluded" Val="true"/>' if global_inc else ""
        entries.append(
            f"""            <File Path="{rel}">
                <FileInfo>{g_attr}
                    <Attr Name="UsedInSyn" Val="true"/>
                    <Attr Name="UsedInP&amp;R" Val="true"/>
                    <Attr Name="BelongTo" Val="design_1"/>
                    <Attr Name="CompileOrder" Val="{order}"/>
                </FileInfo>
            </File>"""
        )
        order += 1

    for name in [*V2_RTL_FILES, "v2_motion_pcie_top.v"]:
        entries.append(
            f"""            <File Path="v2_rtl/{name}">
                <FileInfo>
                    <Attr Name="UsedInSyn" Val="true"/>
                    <Attr Name="UsedInP&amp;R" Val="true"/>
                    <Attr Name="BelongTo" Val="design_1"/>
                    <Attr Name="CompileOrder" Val="{order}"/>
                </FileInfo>
            </File>"""
        )
        order += 1

    ip_entries = []
    for rel in PRIVATE_IPC_FILES:
        ip_entries.append(
            f"""            <File Path="{rel}">
                <FileInfo>
                    <Attr Name="UsedInSyn" Val="true"/>
                    <Attr Name="UsedInP&amp;R" Val="true"/>
                    <Attr Name="BelongTo" Val="design_1"/>
                    <Attr Name="CompileOrder" Val="{order}"/>
                </FileInfo>
            </File>"""
        )
        order += 1

    posix_path = str(build_dir.resolve()).replace("\\", "/")
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<Project Version="3" Minor="2" Path="{posix_path}">
    <Project_Created_Time></Project_Created_Time>
    <TD_Version>6.2.200067</TD_Version>
    <Name>v2_motion_pcie</Name>
    <HardWare>
        <Family>PH1</Family>
        <Device>PH1A90SEG324</Device>
        <Speed>-2</Speed>
    </HardWare>
    <MiscSettings>
        <Setting Key="farm" Val="disable" />
    </MiscSettings>
    <Source_Files>
        <Verilog>
{chr(10).join(entries)}
        </Verilog>
        <ADC_FILE>
            <File Path="uisrc/04_pin/imx415_pcie.adc">
                <FileInfo>
                    <Attr Name="UsedInSyn" Val="true"/>
                    <Attr Name="UsedInP&amp;R" Val="true"/>
                    <Attr Name="BelongTo" Val="constraint_1"/>
                    <Attr Name="CompileOrder" Val="1"/>
                </FileInfo>
            </File>
        </ADC_FILE>
        <SDC_FILE>
            <File Path="v2_motion_pcie.sdc">
                <FileInfo>
                    <Attr Name="UsedInSyn" Val="true"/>
                    <Attr Name="UsedInP&amp;R" Val="true"/>
                    <Attr Name="BelongTo" Val="constraint_1"/>
                    <Attr Name="CompileOrder" Val="2"/>
                </FileInfo>
            </File>
        </SDC_FILE>
        <IP_FILE>
{chr(10).join(ip_entries)}
        </IP_FILE>
    </Source_Files>
    <FileSets>
        <FileSet Name="design_1" Type="DesignFiles"/>
        <FileSet Name="constraint_1" Type="ConstrainFiles"/>
    </FileSets>
    <TOP_MODULE>
        <LABEL>v2_motion_pcie_top</LABEL>
        <MODULE>v2_motion_pcie_top</MODULE>
        <CREATEINDEX>user</CREATEINDEX>
    </TOP_MODULE>
    <Runs>
        <Run Name="syn_1" Type="Synthesis" ConstraintSet="constraint_1" Description="" Active="true">
            <Strategy Name="Default_Synthesis_Strategy"/>
        </Run>
        <Run Name="phy_1" Type="PhysicalDesign" ConstraintSet="constraint_1" Description="" SynRun="syn_1" Active="true">
            <Strategy Name="Default_PhysicalDesign_Strategy">
                <BitgenProperty::GeneralOption>
                    <compress>on</compress>
                </BitgenProperty::GeneralOption>
            </Strategy>
            <UserParams>
                <param>set_param flow bad_qor_check off</param>
            </UserParams>
        </Run>
    </Runs>
</Project>
"""


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def stage_isolated_project(ip_src: Path, build_dir: Path) -> None:
    ip_src = ip_src.resolve()
    build_dir = build_dir.resolve()
    if build_dir == ip_src or build_dir.is_relative_to(ip_src):
        raise ValueError(f"Refusing to build inside reference IP directory: {build_dir}")
    repo_root = FPGA_DIR.parents[1].resolve()
    if build_dir.is_relative_to(repo_root):
        raise ValueError(f"Refusing to stage private IP inside git workspace: {build_dir}")

    if build_dir.exists() and any(build_dir.iterdir()):
        raise FileExistsError(f"Choose an empty build directory: {build_dir}")
    build_dir.mkdir(parents=True, exist_ok=True)

    # Copy only required private IP trees (read-only from ip_src)
    shutil.copytree(ip_src / "al_ip", build_dir / "al_ip")
    for rel, _ in PRIVATE_VERILOG_FILES:
        src = ip_src / rel
        dst = build_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
    # Pin constraint
    adc_src = ip_src / "uisrc/04_pin/imx415_pcie.adc"
    adc_dst = build_dir / "uisrc/04_pin/imx415_pcie.adc"
    adc_dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(adc_src, adc_dst)

    # Copy our rewritten v2 RTL
    rtl_dst = build_dir / "v2_rtl"
    rtl_dst.mkdir(parents=True, exist_ok=True)
    for name in V2_RTL_FILES:
        shutil.copy2(V2_RTL_DIR / name, rtl_dst / name)
    (rtl_dst / "v2_motion_pcie_top.v").write_text(TOP_VERILOG, encoding="utf-8")

    (build_dir / "v2_motion_pcie.sdc").write_text(SDC_CONTENT, encoding="utf-8")
    (build_dir / "v2_motion_pcie.al").write_text(make_project_xml(build_dir), encoding="utf-8")
    (build_dir / "build_v2.tcl").write_text(BUILD_TCL, encoding="utf-8")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--ip-src", type=Path, default=DEFAULT_IP_SRC)
    ap.add_argument("--build-dir", type=Path)
    ap.add_argument("--td-exe", type=Path, default=DEFAULT_TD_EXE)
    ap.add_argument("--stage-only", action="store_true")
    args = ap.parse_args()

    if args.build_dir is None:
        DEFAULT_BUILD_DIR.parent.mkdir(parents=True, exist_ok=True)
        args.build_dir = Path(tempfile.mkdtemp(prefix="td-", dir=DEFAULT_BUILD_DIR.parent))
    stage_isolated_project(args.ip_src, args.build_dir)
    if args.stage_only:
        print(f"STAGED {args.build_dir}")
        return 0

    if not args.td_exe.is_file():
        raise FileNotFoundError(f"Anlogic TD executable not found: {args.td_exe}")

    log_path = args.build_dir / "td_build.log"
    with log_path.open("w", encoding="utf-8") as logf:
        proc = subprocess.run(
            [str(args.td_exe), "build_v2.tcl"],
            cwd=args.build_dir,
            stdout=logf,
            stderr=subprocess.STDOUT,
            text=True,
        )

    bit_path = args.build_dir / "afh03_v2_motion_mask.bit"
    log_text = log_path.read_text(encoding="utf-8", errors="replace")
    if proc.returncode != 0 or "AFH03_V2_MOTION_BUILD_PASS" not in log_text or not bit_path.is_file():
        tail = "\n".join(log_text.splitlines()[-40:])
        raise RuntimeError(f"TD build failed (rc={proc.returncode}). Log tail:\n{tail}")

    timing = (args.build_dir / "v2_motion_timing.rpt").read_text(errors="replace")
    slack = {}
    for label in ("SWNS", "HWNS"):
        match = re.search(r"^\s*" + label + r":\s*([-\d.]+)ns", timing, re.MULTILINE)
        if not match or float(match[1]) < 0:
            raise RuntimeError(f"Routed timing check failed: {label}")
        slack[label] = float(match[1])
    summary = {
        "slack_ns": slack,
        "status": "PASS",
        "td_exe": str(args.td_exe),
        "build_dir": str(args.build_dir.resolve()),
        "bitstream": str(bit_path.resolve()),
        "bitstream_bytes": bit_path.stat().st_size,
        "bitstream_sha256": sha256_file(bit_path),
        "timing_report": str((args.build_dir / "v2_motion_timing.rpt").resolve()),
        "area_report": str((args.build_dir / "v2_motion_route.area").resolve()),
        "log": str(log_path.resolve()),
    }
    (args.build_dir / "build_summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
