# v2/fpga · PH1A90 运动 Mask RTL 与 PCIe SGDMA 链路

本目录包含面向 AFH03（RK3576J + 安路 PH1A90SEG324-2）的从零重写 FPGA 运动 Mask 模块，覆盖自研 RTL、Icarus Verilog 握手与比特级仿真、板端 PCIe SGDMA C 库及 CLI、Python `fpga.motion.mask()` 调用接口与独立目录位流构建脚本。

> 本目录**不包含**安路私有 IP、旧工程目录或 `.bit` 位流文件；私有 IP 仅在独立本地构建目录中以只读方式引用。

## 目录索引

| 路径 | 说明 |
| --- | --- |
| `rtl/window_3x3_stream.v` | 参数化 3×3 流式滑窗生成器（1R1W 双行缓存、复制边界、完整 `valid/ready` 反压） |
| `rtl/gaussian_3x3_stream.v` | 整数 3×3 高斯滤波 `[1 2 1; 2 4 2; 1 2 1]`，`(+8) >> 4`，两级流水切分 |
| `rtl/morph_3x3_stream.v` | 1-bit 3×3 二值腐蚀/膨胀（`DILATE=0/1`）流式模块 |
| `rtl/motion_mask_axis.v` | 128-bit AXI4-Stream 七级运动 Mask 顶层（ABM7/AMR7 v1 协议、双目 72-bit ERAM 帧缓存、支持 `flags[0]` 全清与 `flags[1]` 单目 seed） |
| `sim/tb_motion_mask_axis.v` | AXI4-Stream 握手反压、故障注入与比特级黄金比对 testbench |
| `sim/run_sim.py` | 自动化仿真入口（64×18 随机反压压力测试 + 640×360 全尺寸验证） |
| `sim/test_sgdma_mock.py` | Linux/WSL POSIX mock SGDMA 端到端集成测试（真实 BAR mmap + H2C/C2H FIFO） |
| `native/fpga_motion.h` | 板端 C ABI 头文件（BAR0 寄存器、ABM7/AMR7 帧头、API 声明） |
| `native/fpga_motion.c` | PCIe SGDMA 板端 C 实现（4KB 对齐 DMA、并发收发线程、双目 ERAM LRU 缓存、错误复位） |
| `native/fpga_motion_cli.c` | 板端诊断与自检命令行工具（`probe` / `selftest` / `mask`） |
| `native/Makefile` | `aarch64-linux-gnu-gcc` 交叉编译规则 |
| `native/libfpga_motion.so` | 交叉编译产物（ARM aarch64 动态库，供 `motion.py` 通过 `ctypes` 调用，已打入 `board.zip`） |
| `native/fpga_motion_cli` | 交叉编译产物（ARM aarch64 独立诊断程序，保留于源码目录，**不打入** `board.zip`） |
| `motion.py` | Python 接口，提供 `mask(previous_gray, current_gray)` 返回同尺寸 `uint8`（`0/255`）及 `reference_mask()` |
| `build_bitstream.py` | 使用本机 TD 6.2 与外部私有 IP 在独立本地目录生成新版 `.bit` 的构建脚本 |
| `test_motion.py` | Python 合约、缩放与参考比对单元测试 |
| `TEST_REPORT.md` | 仿真、交叉编译、Mock 联调与 TD 6.2 位流构建验证记录 |

## 协议与 ABI

- **BAR0 设备**：`/dev/ANLOGIC-PCI0_user`（mmap 4096 字节）
  - `0x20`（RW）：bit 0 为 `motion_enable`（0 复位、1 使能）
  - `0x30`（RO）：`0x37504D41`（`"AMP7"`）
  - `0x34`（RO）：硬件版本号 `1`
- **AXI4-Stream DMA 设备**：`/dev/ANLOGIC-PCI0_h2c_0`（写入 230,432 字节 ABM7 帧）、`/dev/ANLOGIC-PCI0_c2h_0`（读回 28,848 字节 AMR7 响应与 1-bit LSB 打包 Mask）
- **Python 调用**：`from fpga.motion import mask`；`mask(previous_gray, current_gray)` 接收任意相同尺寸的二维 `uint8` 灰度图（如 `720×1280` 或 `360×640`），通过 FPGA `640×360` 硬件流水线计算并返回同尺寸 `uint8` 二值图（`0`/`255`）。硬件不可用时显式报错，不静默回退 CPU。

## 与双核 RKNN 并行回放

板上加载 `AMP7` 运动掩膜位流并初始化 SGDMA 后，可以让 FPGA 运动掩膜和双核推理并行。DMA 工作者按 `pair_id` 顺序提交左右眼任务并检查参考帧。测量和离手判定按原有顺序消费同一对的推理和掩膜输出。

```sh
python3 -B station.py analyze --input INPUT_MANIFEST --output NEW_OUTPUT \
  --backend rknn --mask-backend fpga --stereo-mode dual-core --pipeline \
  --performance --timing-json TIMING_JSON
```

鹰眼 CCL 与 Census 诊断使用独立的 `HWP2` 位流。将 `bench_hawkeye.py` 放在板端 `fpga/` 目录，再用 `--hawkeye-tools` 指向鹰眼工程的 `tools/hawkeye` 模块目录。用 `--mode ccl` 或 `--mode stereo` 回放相同的 `--input`，并提供 `--output` 和 `--timing-json`。诊断保存每对图像的候选、视差及往返耗时，测量仍使用 CPU 掩膜与 RKNN 检测结果。当前两个位流须分别加载。
