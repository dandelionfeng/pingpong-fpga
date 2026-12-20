# v2/fpga 验证记录

记录日期：2026-11-28（最终封存同步）

目标器件与板卡：安路 PH1A90SEG324-2（AFH03 RK3576J + PH1A90 PCIe Gen2 x1）

---

## 1. 范围、隔离核对与归属说明

- **源码写入范围**：FPGA 自研 RTL、仿真与驱动源码隔离在 `v2/fpga/`，不修改仓库既有 1.2.1 源码与 `app/version.json`。
- **分工与历史归属**：
  - **Gemini** 从零编写 RTL（`v2/fpga/rtl/*.v`）、PCIe SGDMA C 库与 CLI（`v2/fpga/native/*`）、Python 接口与单元测试（`motion.py`、`test_motion.py`）、Icarus Verilog 仿真与 POSIX Mock 联调（`v2/fpga/sim/*`）、TD 6.2 独立目录构建脚本（`build_bitstream.py`）并完成首次 `td_proj` 位流试建（SHA-256 `d40e1ec5...`）；在封存加固阶段补充了 `v2/station.py` 开录前 FPGA `flock` 独占锁与错误归类及 WSL 真实 `fpga_motion.c` 跨进程锁验证（`v2/test_pipeline.py`）。
  - **Codex** 在总集成与联调阶段修正了 TD 6.2 批处理脚本执行方式并另行构建了**最终交付位流 `verified-flow-01`**（SHA-256 `44f24948...`），在 `v2/fpga/motion.py` 与 `v2/fpga/native/fpga_motion.c` 中补充了真实 `pair_id`/`eye`/`reference` 校验与 `flock` 跨进程独占锁，完成六段历史录像硬件掩模逐位对照，并将编译后的 `libfpga_motion.so`、Python 封装及配套内核驱动 `anlogic_pci.ko` 纳入最终 `board.zip`。
- **私有 IP 与独立构建目录**：
  - 参考旧工程 `C:\FPGA competition\code\hardware\project` 仅以只读方式引用私有 IP（`al_ip`、`sgdma`、`debug_uart`、`imx415_pcie.adc`）。
  - 构建前后核对旧工程文件数与总字节数均为 `265` 文件 / `8,817,264` 字节，最新修改时间保持 `2026/10/29 22:20:20`，未发生任何写入或改动。
  - 所有私有 IP 副本、TD 工程、中间数据库与日志均位于仓库外独立本地目录 `C:\FPGA-rebuild-fpga-build\`；`v2/fpga/` 源码目录内不含私有 IP 源码或 `.bit` 位流文件（最终交付位流副本位于 `v2/out/workstation/fpga/afh03_v2_motion_mask.bit`）。

---

## 2. RTL 握手与比特级黄金仿真（Gemini，PC / WSL Icarus Verilog 12.0）

命令：`python v2/fpga/sim/run_sim.py`

编译选项：`iverilog -g2005 -Wall`（0 warnings）

| 用例 | 尺寸 | 帧数 | 反压/故障注入 | 仿真周期数 | 结果 |
| --- | --- | --- | --- | --- | --- |
| `handshake_stress_64x18` | 64×18 | 10 帧（双目交替、边界脉冲、自定义阈值、`flags[1]` 单目 seed、`flags[0]` 全清、`config_tag` 变更） | 随机 `s_valid` 气泡 + 随机/突发 `m_ready` 反压 + AXI 稳定保持断言 + 坏 Magic 故障锁存与 `rst_n` 复位恢复 | `16,202` | **PASS**（0 error） |
| `full_res_640x360` | 640×360 | 4 帧（双目初始 seed + 双目运动与边界帧，共 7,212 个 128-bit C2H beat / 921,600 像素） | 连续流式吞吐（单帧约 1.99 ms @ 125 MHz） | `993,576` | **PASS**（100% 比特级一致） |

---

## 3. 板端 PCIe SGDMA 交叉编译、联调加固与测试

### 3.1 ARM aarch64 交叉编译（WSL Ubuntu 24.04）

编译器：`aarch64-linux-gnu-gcc 13.3.0`，选项：`-O2 -Wall -Wextra -Werror -std=c11 -pthread`（0 warnings）

| 产物 | ELF 类型 | 大小（字节） | SHA-256 |
| --- | --- | ---: | --- |
| `v2/fpga/native/libfpga_motion.so` | ELF 64-bit LSB shared object, ARM aarch64 | `71,352` | `d77b4e5593c1244de877d93ba13735bffd9d4810a4ca3242bb1e9a76d34d1299` |
| `v2/fpga/native/fpga_motion_cli` | ELF 64-bit LSB pie executable, ARM aarch64 | `72,560` | `25d0904965cac448e9c8f0a79aa81b36a476dbb2d67359b600917b84ed5103bf` |

导出符号检查（`nm -D --defined-only`）：`fpga_motion_open`、`fpga_motion_close`、`fpga_motion_reset`、`fpga_motion_info`、`fpga_motion_step`、`fpga_motion_mask`、`fpga_motion_strerror`。

联调与封存加固项（已包含在当前产物与主链路中）：
- `fpga_motion_open` 在打开 `/dev/ANLOGIC-PCI0_user` 后执行非阻塞独占锁 `flock(..., LOCK_EX | LOCK_NB)`，防止多进程并发争抢单一 SGDMA 通道；
- `v2/station.py` 在 `capture` 启动相机前先打开 `FpgaMotion()` 持锁，并对设备节点缺失（`FileNotFoundError`）与他进程占用（`BlockingIOError`）给出准确诊断；
- `FpgaMotion.step()` 透传真实 `eye`、`pair_id`、`timestamp_ns`，并严格校验硬件返回的 `meta.reference_valid` 与 `meta.reference_id` 与调用方 `previous_id` 完全一致，不匹配即显式抛错。

### 3.2 POSIX Mock-SGDMA 与跨进程开录前锁联调（Gemini，WSL Linux）

命令：`python3 v2/fpga/sim/test_sgdma_mock.py <host_so> <host_cli>`

测试真实 `open/mmap/read/write/pthread` 路径（模拟 `_user` BAR0 4KB mmap、`_h2c_0`/`_c2h_0` FIFO 并发收发）：

- `fpga_motion_cli probe`：`BAR_MAGIC=0x37504d41 HW_VERSION=1 GEOMETRY=640x360` — **PASS**
- `fpga_motion_cli selftest`：`SELFTEST_PASS pairs=4 transfers=6 hits=2 misses=2`（4 组交替双目对，2 次冷 seed + 2 次双目 LRU 缓存命中，总计 6 次 DMA 往返，与 CPU 整数参考逐像素一致）— **PASS**
- `ctypes` 直调 `libfpga_motion_host.so`：`CTYPES_MOCK_PASS bar_ctrl=1 transfers=3 hits=1 misses=1 nz1=480 nz2=960`（BAR0 `0x20` 复位释放置 1、缓存命中与比特级比对均通过）— **PASS**
- `v2/test_pipeline.py::test_v4l2_capture_mock_and_posix_fpga_lock_order`（WSL）：编译宿主机版 `libfpga_motion_host.so` 与 `capture_host`，实测节点缺失抛 `FileNotFoundError`、他进程持锁抛 `BlockingIOError`，以及先获取 FPGA 锁再运行子进程采集期间跨进程 `flock` 持续生效、关闭后正常释放 — **PASS**

### 3.3 Python 接口单元测试与历史录像掩模逐位对照

- **Python 合约测试**（`python -m unittest v2/fpga/test_motion.py -v`）：
  - Windows Python 3.13 通过 6 项合约测试（`720×1280` / `360×640` / `480×800` 尺寸与 `uint8` `{0,255}` 检查、静止帧全零、`pack/unpack` 往返、`average2x2` 整数四舍五入、非法输入校验、无硬件设备时显式报错不静默回退）；
  - 1 项 Linux FIFO Mock 用例（`test_mock_sgdma_end_to_end_linux`）在 Windows 按预期跳过，并在 WSL Linux 单独执行通过。
- **六段历史录像掩模逐位对照**（Codex，`v2/test_pipeline.py::test_archived_fpga_masks`）：
  - 对 `serve_01`–`serve_06` 共 1,677 对真实双目录像，将 v2 等价七级运动掩模与原硬件归档的 `fpga-mask-sequence-lsb.bin` 逐帧打包按 SHA-256 逐位比对，六段全部一致通过。

---

## 4. 安路 TD 6.2 综合、布局布线与位流生成（最终交付与历史试建区分）

工具版本：Tang Dynasty `Release_2026.1_SP2`（Build `6.2.2.200067`，`td_commands_prompt.exe`）

顶层模块：`v2_motion_pcie_top`（集成 `v2/fpga/rtl/{window_3x3_stream,gaussian_3x3_stream,morph_3x3_stream,motion_mask_axis}.v`）

### 4.1 最终交付位流（Codex 修正 TD 批处理后另行构建：`verified-flow-01`）

| 项目 | 数值 |
| --- | --- |
| 构建归属 | **Codex 修正 TD 批处理方式后另行构建（最终交付版本）** |
| 构建目录 | `C:\FPGA-rebuild-fpga-build\verified-flow-01\afh03_v2_motion_mask.bit` |
| 工作站交付路径 | `v2/out/workstation/fpga/afh03_v2_motion_mask.bit` |
| 文件大小 | `4,850,326` 字节 |
| SHA-256 | `44f2494825253166fe26c09222fe30e53175cd5fede08b6842f3d675ea103d68` |

布局布线后静态时序（`verified-flow-01/v2_motion_timing.rpt`）：

| 指标 | 数值 | 状态 |
| --- | --- | --- |
| 全局 Setup WNS / TNS | `SWNS = +0.645 ns` / `STNS = 0.000 ns` | **PASS**（0 违例端点 / 44,205 端点，582,582 条路径） |
| 全局 Hold WNS / TNS | `HWNS = +0.020 ns` / `HTNS = 0.000 ns` | **PASS**（0 违例端点 / 44,205 端点） |
| `pcie_user_clk`（约束 125.000 MHz / 8.000 ns） | `Fmax = 135.980 MHz` | **PASS** |
| Period Check WNS | `+6.000 ns` | **PASS** |

布局布线后资源占用（`verified-flow-01/v2_motion_route.area`）：

| 资源 | 整芯片占用（`v2_motion_pcie_top`） | 自研核心占用（`u_motion_mask`） |
| --- | --- | --- |
| LUT6 | `17,243 / 64,320`（`26.81%`） | Logic LUT `1,453` + Ripple `64` + DRAM LUT `512` |
| Slice Reg | `18,888 / 128,640`（`14.68%`） | `1,737` |
| ERAM20k | `222 / 272`（`81.62%`） | `183`（双目历史缓存 `182` + 高斯行缓存 `1`） |
| DSP | `0 / 240`（`0.00%`） | `0` |
| PCIe / PLL | `1 / 1`（`100%`） / `2 / 12`（`16.67%`） | `0` / `0` |

### 4.2 历史试建位流（Gemini 早期试建：`td_proj`，留档区分）

| 项目 | 数值 |
| --- | --- |
| 构建归属 | Gemini 首次 TD 6.2 试建（历史记录，**非最终交付位流**） |
| 构建目录 | `C:\FPGA-rebuild-fpga-build\td_proj\afh03_v2_motion_mask.bit` |
| 文件大小 | `4,850,326` 字节 |
| SHA-256 | `d40e1ec55534ca5dd9b7e2fd81c7b584a983f6a982314475a8e1c078a0cdef17` |
| 时序与资源 | `SWNS = +0.645 ns`、`HWNS = +0.020 ns`、`Fmax = 135.980 MHz`、STA 覆盖率 `99.95%`；整芯片 `LUT6 17,243` / `Slice Reg 18,888` / `ERAM20k 222` |

> 两者均与旧 1.2.1 位流（`a4b1f094...`）不同，均为全新综合布线产物；烧录请以 **4.1 节最终交付位流 `verified-flow-01`（`44f24948...`）** 为准。

---

## 5. 板端打包状态与待办实机验证边界

- **板端离线包状态（`board.zip`）**：
  - 交付路径：`v2/out/workstation/board.zip`（**`51,634,906` 字节**，SHA-256 **`5bf8dc26834aae286533e86e6175233a28f96467d1bf06edcdc68b2fbb06f804`**，为昨日文字整理后落盘的最后编译，1,121 / 1,121 项已复验）；
  - `payload.json` 全部 **1,121 项** 文件逐一哈希校验通过，已包含新版 `station.py`（`12,149` 字节，`873d7ccc...`）、最终编译版 ARM64 `native/capture`（`705,920` 字节，SHA-256 `9f319414615ca70e8b07eef770c2423b318884961fa88b0eb3e9cd33a559a62a`）、`native/infer.so`、`fpga/__init__.py`、`fpga/motion.py`、`fpga/native/libfpga_motion.so`、`driver/anlogic_pci.ko`、`verify.py` 及 `board_setup.py`；**不含单独的 `fpga_motion_cli`**（该独立诊断程序保留在 `v2/fpga/native/fpga_motion_cli`，如有需要可另行手动拷贝至板端）。
  - 板卡沿用原有配套 AFH03 Linux 内核与系统 `librknnrt.so`；`board_setup.py load-driver` 会在 `insmod` 前核对 `vermagic`，`board_setup.py preflight` 会在接板后校验 1,121 项哈希、检查相机节点读写权限、校验 PCIe `1edb:abcd` 端点、经 `libfpga_motion.so` 向 FPGA 写入两帧 `640×360` 合成掩模输入做逐像素比对，并经 NPU 运行一帧 `1280×720` 空帧。
- **各原生组件离线验证方式区分**：
  - FPGA SGDMA 动态库（`libfpga_motion.so`，已入包）与独立诊断 CLI（`fpga_motion_cli`，未入包）：经 RTL 仿真、WSL POSIX Mock-SGDMA 仿真与跨进程 `flock` 锁测试；
  - 同包内 RKNN 推理桥（`native/infer.so`）：经宿主机 RKNN ABI 桩（`v2/native/test_infer.c`）合约测试，板端运行依赖系统 `librknnrt.so`；
  - 同包内 V4L2 采集器（`native/capture`）：已完成 ARM64 交叉编译，并通过 WSL `LD_PRELOAD` V4L2 Mock 与 1,938 张历史原始 JPEG 帧结构校验，未在真实相机上运行。
- **尚未完成的真实硬件验收（`pending_device`）**：
  - 本轮已完成 PC/WSL RTL 仿真、aarch64 交叉编译、POSIX Mock-SGDMA 与跨进程 `flock` 联调、Python 合约测试、六段录像掩模逐位对照、TD 6.2 `verified-flow-01` 全时序收敛位流生成及最新 `board.zip` 打包校验；
  - **AFH03 物理烧录与 RK3576J 实机 PCIe 链路验收**（下载 `verified-flow-01` 的 `afh03_v2_motion_mask.bit`、执行 `board_setup.py load-driver` / `preflight` 及 `station.py capture` 实机联跑；若需单独跑 `fpga_motion_cli probe/selftest` 则需先手工拷入该工具）需在接板环境下执行并另行补充实测记录。
