# 发球测量系统 v2（`2.0.0-dev.1`）使用与重建说明

> 本目录是发球测量系统 `2.0.0-dev.1` 在本地开发分支 `codex/ground-up-rewrite`（未发布）上的独立重建源码树，基线为已冻结提交版 `1.2.1`（`stereo-serve-v1.2.1-20261031`）。v2 与仓库根目录的 1.2.1 源码、`app/version.json` 及板端旧目录完全隔离，不覆盖任何历史配置、权重、原视频或旧版运行环境。
>
> 完整交付总结、Codex 与 Gemini 分工清单及四维验证边界见 [交付与分工.md](交付与分工.md)。

---

## 1. 系统概览与当前状态

发球测量系统 v2 面向 **AFH03（RK3576J + 安路 PH1A90SEG324-2 FPGA）** 与双目 OV9281 相机，采用单模型联合检测（`joint_640` 同时识别 `ball` / `hand` / `racket`）与全新七级流式 FPGA 运动 Mask 流水线：

1. **双目采集**：板端 `native/capture` 通过 V4L2 抓取 `2560×720` 拼接 MJPEG 原始字节流，支持曝光模式 `auto` / `keep` / 正整数并在 `VIDIOC_STREAMON` 前后回读落盘 `exposure.json`，校验每帧 MJPEG 结构并将坏帧安全回队列，记录真实 V4L2 驱动时间戳与帧序号（`capture.csv`）。
2. **七级运动 Mask**：板端开录前先经 `libfpga_motion.so` 获取 `flock` 跨进程独占锁，再通过 PH1A90 PCIe Gen2 x1 SGDMA（ABM7/AMR7 v1 协议，`fpga/`）执行 `640×360` 整数 3×3 高斯滤波、帧差阈值（`> 12`）与开闭形态学（腐蚀-膨胀-膨胀-腐蚀），保留真实 `pair_id`、眼别与 `reference_id`；PC 离线分析使用逐位等价的 CPU 参考实现（`movement.py`）。
3. **联合检测与同眼精定位**：`detection.py` 负责 640×640 灰度 letterbox、六头原始输出（strides `8/16/32`）DFL 解码与按类 NMS；PC 使用 ONNX Runtime（`joint.onnx`），板端通过 `native/infer.so` 调用系统预装 `librknnrt.so` 执行 RK3576 W8A8 推理（`joint.rknn`）。`movement.py` 结合同眼运动 Mask 与灰度 ROI 过滤静止误检并精定位运动球框。
4. **双目几何与运动学**：`measure.py` 基于冻结立体标定（`calibration.json`）完成去畸变、极线/重投影门控、三角化、6-DOF 卡尔曼跟踪、离手时刻解析（运动学变点 / 持球高度交点 / 可见飞行估算）与抛高、偏垂角、离手速度计算，严格区分 `observed` / `predicted` / `invalid` 三态及 `diagnostic_world` 诊断世界坐标。
5. **桌面工作台与板端运维**：`desktop/` 提供 Windows 64 位单文件工作台（`发球测量系统.exe`），支持新记录回放（标注“双目匹配点”与“抛球结果”定位）与逐文件 SHA-256 核验、历史样例加载（`legacy.py`）、本地离线分析（`station.py`），以及 J3 串口 / J4 ADB 板端预检、既有实体目录保护部署、长时限时录制与原子取回。

当前阶段验证状态（四维分别记录）：

| 维度 | 状态 | 说明 |
| --- | --- | --- |
| PC 验证 | 已完成离线与七案例重跑验证 | 新桌面 EXE（`97994a0d...`，原 SHA 未变）自检与隔离目录（含中文空格 + 仅 `Windows System32` PATH）复核通过；新 EXE 从真实源重跑 7 个案例（`serve_01`–`serve_06` 共 1,677 对 + `exe_serve_16` 261 对，合计 1,938 对）并逐一 `--verify-case`，[out/final-replay.json](out/final-replay.json) 证实逐字节一致；1,938 张历史原始 JPEG 通过新版 C 帧结构校验；桌面 16 项全通过，当前 Windows 管道+测量+FPGA 共 32 项（`test_pipeline.py` 新增 2 项后总 10 项；一个 Linux FIFO 桩在 WSL 单独测），1.2.1 回归 9 项全通过 |
| 模型验证 | 已完成量化对比与真 Toolkit2 重编核对（样本有限） | `joint.onnx` 与冻结 `joint.rknn`（`5a6a6806...`，原 SHA 未变，64 张训练集图校准）哈希闭环；修复 `quantize.py`/`compare.py` 中文路径与校准去重后在真 RKNN Toolkit2 WSL 环境完成临时重编核对（[out/recompile-CbQlmd/checked.comparison.json](out/recompile-CbQlmd/checked.comparison.json) 对比 [models/qualified.comparison.json](models/qualified.comparison.json)），64 图清单逐字节相同、32 图 ONNX/INT8 各类 TP/FP/FN 全相同，交付仍沿用冻结 `joint.rknn`；**32 图均来自 `serve_06`（16 对双目），不证明跨球员/场地泛化** |
| 硬件验证 | `pending_device` | 最终 `board.zip`（`51,634,906` 字节，`5bf8dc26...`，1,121 / 1,121 项已复验，含 `fpga/native/libfpga_motion.so`、最终编译版 ARM64 `native/capture` `705,920` 字节 `9f319414...` 与 `native/infer.so`，不含单独 `fpga_motion_cli`，板端依赖系统 `librknnrt.so`；`board.zip` 与 `native/capture` 均为昨日文字整理后落盘的最后编译）哈希全通过；各原生组件验证边界清晰（SGDMA 经 RTL 与 POSIX Mock 仿真、`infer.so` 经 RKNN ABI 桩测试、新版 `capture` 经 WSL V4L2 Mock 与 1,938 张历史 JPEG 帧检）；最终位流 `verified-flow-01`（`44f24948...`，原 SHA 未变）时序收敛；**真实 AFH03 烧录、PCIe 实机驱动加载、真实相机实拍与 NPU 联调待接板完成** |
| 物理精度验证 | `pending_ground_truth` | 标定沿用 1.2.1 冻结参数（RMS `1.0087 px`），全部三维结果处于诊断世界系 `opposite-sideline-net-upright-20261022`（`accuracy_validated = False`）；**尚无独立物理真值对照，模型精度不等于物理精度** |

---

## 2. 源码目录导航

| 路径 | 用途 |
| --- | --- |
| [version.json](version.json) | v2 冻结配置（版本、模型/标定 SHA-256、检测与运动学阈值、`field_diagnostic_relaxed`） |
| [release.json](release.json) | v2 发布身份描述、默认设备路径与板端隔离目录声明 |
| [calibration.json](calibration.json) | 立体标定与诊断世界外参（与 1.2.1 `../app/rk/calibration.json` 字节一致） |
| [station.py](station.py) | PC 离线分析与板端录制统一主链路（`analyze` / `capture`，含开录前 FPGA 独占锁与曝光校验） |
| [detection.py](detection.py) | 配置与模型哈希校验、ONNX/RKNN 推理入口、letterbox、六头 DFL 解码与 NMS |
| [inputs.py](inputs.py) | 录制目录、`capture.csv`、`manifest.json` 与双目视频解码和路径安全校验 |
| [movement.py](movement.py) | `640×360` 降采样、CPU 位等价七级运动 Mask 与同眼运动掩模/灰度 ROI 球定位 |
| [measure.py](measure.py) | 双目几何三角化、6-DOF 卡尔曼、离手/抛高/偏垂角/击球事件与三态隔离 |
| [legacy.py](legacy.py) | 历史样例（1.2.1 `serve_*`、`frames.jsonl`、`measurement-updates.jsonl`）只读解析与回放桥 |
| [MEASUREMENT.md](MEASUREMENT.md) | 几何、跟踪、抛球事件与历史回放的数学规格说明 |
| [verify.py](verify.py) | 板端部署包 `payload.json` 全量逐文件 SHA-256 核验脚本 |
| [board_setup.py](board_setup.py) | 板端 `load-driver`（校验内核 `vermagic` 加载 `anlogic_pci.ko`）与 `preflight` 预检 |
| [model_tools/](model_tools/) | 模型六头导出、W8A8 量化、32 图对比（均已支持中文路径与校准去重）、历史录像核对、PC 运行时及 `board.zip` 装配脚本 |
| [native/](native/) | ARM64 V4L2 原始 MJPEG 采集器（`capture.c`）、RKNN C/ARM 桥（`infer.c`）、RKNN ABI 桩测试（`test_infer.c`）及交叉编译脚本 |
| [fpga/](fpga/) | PH1A90 七级运动 Mask 自研 RTL、仿真、PCIe SGDMA C/Python 接口、独立目录位流脚本与 [TEST_REPORT.md](fpga/TEST_REPORT.md) |
| [desktop/](desktop/) | Windows 桌面工作台源码、EXE 构建、16 项测试与 [操作手册与验证记录.md](desktop/docs/操作手册与验证记录.md) |
| [models/](models/) | 本地模型产物（`joint.onnx`、`joint.rknn`）、64 图量化校准清单与 32 图对比报告（权重不随 Git 推送） |
| [test_measure.py](test_measure.py) / [test_pipeline.py](test_pipeline.py) | 测量/历史回放 15 项单测与主链路/掩模/V4L2 Mock/FPGA 开录前锁单测（新增 2 项后总 10 项） |

---

## 3. 最终离线工作站布局与运行方式

本地已组装好的最终工作站位于 [out/workstation/](out/workstation/)，目录结构如下：

```text
v2/out/workstation/
├── 发球测量系统.exe                  # Windows 64 位单文件桌面工作台（19,918,751 字节，SHA-256 97994a0d...，未变）
├── board.zip                        # 板端离线部署包（51,634,906 字节，SHA-256 5bf8dc26...，payload 1,121 项已复验通过）
├── release.json                     # v2 发布身份描述
├── fpga/
│   └── afh03_v2_motion_mask.bit     # 最终交付位流（verified-flow-01，4,850,326 字节，SHA-256 44f24948...）
├── platform-tools/
│   └── adb.exe (+ DLL / NOTICE)     # 随站附带 ADB 工具
├── runtime/
│   └── python/                      # 离线 CPython 3.13 + numpy / opencv / onnxruntime
└── v2/
    ├── station.py / measure.py / legacy.py / detection.py / inputs.py / movement.py
    ├── version.json / calibration.json / release.json
    └── models/
        ├── joint.onnx
        ├── joint.rknn
        └── joint.calibration.json
```

> **携带与迁移要求**：拷贝、移动或分发工作站时，**必须将整个工作站目录一起携带**（保持 `发球测量系统.exe` 与同级 `board.zip`、`release.json`、`fpga/`、`platform-tools/`、`runtime/`、`v2/` 完整），不可只单独复制 EXE。

### 3.1 PC 端常用命令

在工作站根目录（如 `v2/out/workstation/` 或整目录复制后的任意独立目录）下无需安装系统 Python，可直接执行：

```powershell
# 1. 启动图形界面工作台
.\发球测量系统.exe

# 2. 执行离线自检并导出四维状态报告
.\发球测量系统.exe --self-test --report checked-pc.json

# 3. 核验板端部署包 board.zip（逐项校验 payload.json 的 1,121 个文件）
.\发球测量系统.exe --verify-board-zip .\board.zip

# 4. 核验任意新分析或板端取回的记录目录（case.json、图像与 motion 掩模哈希）
.\发球测量系统.exe --verify-case .\path\to\case_dir

# 5. 通过离线工作台调用 v2/station.py 对双目视频或录制目录做离线分析
.\发球测量系统.exe --analyze --input PATH_TO_INPUT --output NEW_CASE_DIR --backend onnx
```

也可以在工作站根目录直接用内置离线 Python 调用主链路：

```powershell
.\runtime\python\python.exe .\v2\station.py analyze --input PATH_TO_INPUT --output NEW_CASE_DIR --backend onnx
```

> 说明：`NEW_CASE_DIR` 必须为尚不存在的新目录；主链路先在临时目录完成分析与写盘，再原子重命名发布，绝不覆盖已有记录。

---

## 4. 板端部署、预检与实机操作流程（待接板执行）

板卡沿用原已配置好的 AFH03 Linux 系统，**板端运行时依赖系统预装的 Python 3.11、原生 `librknnrt.so` 及配套内核**。`board.zip` 自带 CPython 3.11 aarch64 的 `numpy`、`opencv-python-headless`、`models/joint.rknn`、新版 `native/capture`、`native/infer.so`、SGDMA 动态库 `fpga/native/libfpga_motion.so` 与 `driver/anlogic_pci.ko`（**不包含**单独的诊断二进制 `fpga_motion_cli`）。

### 4.1 烧录 FPGA 位流

使用匹配版本的安路 TD / BitWriter 将最终交付位流 [afh03_v2_motion_mask.bit](out/workstation/fpga/afh03_v2_motion_mask.bit)（SHA-256 `44f2494825253166fe26c09222fe30e53175cd5fede08b6842f3d675ea103d68`）下载至 PH1A90，确认 RK3576J 端枚举到 PCIe 设备 `0000:21:00.0`（`vendor=0x1edb, device=0xabcd`）。

### 4.2 J4 ADB 部署、既有实体目录保护与原子切换

推荐通过工作台 **J3串口 / J4 ADB 部署录制取回** 页签执行，程序自动完成：
1. 只读检查板端目标路径类型（`missing` / `symlink` / `real_dir` / `other_file`）；若 `/userdata/pingpong-v2` 为**既有实体目录**（非符号链接），默认先弹窗告知并中止以完整保留原目录；仅在用户明确确认迁移保留后，才会在新包验证通过后先将原实体目录整目录 `os.rename` 备份至 `/userdata/pingpong-v2.backups/<时间>_<id>`，再切换符号链接（失败自动回滚，绝不 `rm -rf`）；
2. 本地校验 `board.zip` 及 `payload.json`（1,121 项逐文件哈希）；
3. 推送至独立版本目录 `/userdata/pingpong-v2.releases/<uuid>/board.zip` 并核对远端 `sha256sum`；
4. 解压、`chmod +x native/capture`，运行 `python3 verify.py <release_dir>` 确认输出 `PAYLOAD_VERIFIED`；
5. 通过临时符号链接 `os.symlink` + `os.replace` 原子切换 `/userdata/pingpong-v2` 指向新版本目录，绝不修改旧版目录（`/userdata/pingpong-quick-field*` 等）。

### 4.3 板端驱动加载与预检

首次接板若 `/dev/ANLOGIC-PCI0_{user,h2c_0,c2h_0}` 尚未创建，可通过 J3 串口或 `adb shell` 执行驱动加载，之后可在板端命令行或桌面工作台点击 **J4 板端预检** 执行预检：

```sh
# 1. 校验全部 1,121 个部署文件哈希
python3 /userdata/pingpong-v2/verify.py /userdata/pingpong-v2

# 2. 若 SGDMA 节点未就绪，核对内核 vermagic 后加载驱动
python3 /userdata/pingpong-v2/board_setup.py load-driver

# 3. 执行板端预检（不自动烧录位流、不覆盖目录）
python3 /userdata/pingpong-v2/board_setup.py preflight --device /dev/video73
```

> `preflight` 实际执行：校验 1,121 项文件哈希、以 `os.access(device, R_OK | W_OK)` 检查相机节点读写访问权限（不打开相机流）、核对 PCIe 端点 `0x1edb:0xabcd`、**经 FPGA（`libfpga_motion.so` + `flock`）实际写入两帧 `640×360` 合成灰度掩模输入**并与 CPU 参考逐像素比对、以及**经 NPU（`librknnrt.so`）运行一帧 `1280×720` 全零灰度空帧**；输出 JSON 明确标注 `test_input: "synthetic"` 与 `camera_capture_tested: false`，不能替代真实相机录制验证。如需单独在板端运行诊断命令行，可另行手动拷贝仓库中的 `v2/fpga/native/fpga_motion_cli`。

### 4.4 曝光参数、录制限时与回传

- **曝光参数（`--exposure`）**：仅接受 `auto`（默认，尝试 `APERTURE_PRIORITY(3)`/`AUTO(0)` 并在 `STREAMON` 前后回读确认）、`keep`（保持驱动当前状态，不写 `VIDIOC_S_CTRL`）或正整数 `1..2147483647`（切换手动曝光并回读实际/量化值）；实际状态写入 `exposure.json` 并合入 `case.json["exposure"]`。
- **J3 串口 / J4 ADB 录制与超时保护**：执行 `python3 station.py capture --device /dev/video73 --seconds 30 --exposure auto --output /userdata/pingpong-v2-results/<case_name>`，开录前先获取 FPGA 独占锁，完成后输出 `RECORDING_SAVED <path>`（失败保留原始采集目录并输出 `CAPTURE_RECOVERY <path>`）。因板端录完后需串行跑双目 NPU/FPGA 分析，桌面端默认按 `max(300, seconds*15 + 180)` 秒估算限时（30 秒录制默认 630 秒），超时未收到退出回执时明确阻止对同一记录名盲目重试。
- **J4 取回**：工作台先查询远端 `case.json` 哈希，拉取到本机隐藏 staging 目录，核验 `case.json`、每帧图像与 `motion.*.sha256` 全部一致后再原子重命名发布到新目录。

---

## 5. 从零重建各子系统

若需在洁净开发机从源码完整重建 v2（需自备本地原始权重 `joint_640/weights/best.pt`、训练数据集、RKNN Toolkit2、安路 TD 6.2、只读外部私有 IP 参考工程及交叉编译工具链，上述大文件与私有资产均不入 Git）：

### 5.1 模型导出、W8A8 量化与模拟器核对

```powershell
# 1. 从 PyTorch best.pt 导出六头原始 ONNX（自动与 PyTorch 输出逐张量比对）
python v2/model_tools/export.py <PATH_TO_best.pt> v2/models/joint.onnx

# 2. 在含 rknn-toolkit2 的 Linux/WSL 环境中，使用训练集 64 图量化为 RK3576 W8A8，
#    并加 --test 在 32 张测试图上核对 FP32 ONNX 与 INT8 模拟器输出（支持中文路径且自动去重）
python3 v2/model_tools/quantize.py v2/models/joint.onnx <PATH_TO_DATASET> v2/models/joint.rknn --test
```

> 注意：模型、标定、检测或运动学阈值变更属于冻结配置变更，须经蒲公英审批并建立新版本号，同步更新 `v2/version.json` 与 `v2/release.json`。

### 5.2 板端 ARM64 原生程序交叉编译（Linux / WSL）

```sh
# 1. 编译 V4L2 原始 MJPEG 采集器 (v2/native/capture) 与 RKNN C 推理桥 (v2/native/infer.so)
RKNN_INCLUDE=/path/to/rknn_api/include sh v2/native/build.sh

# 2. 编译 FPGA PCIe SGDMA 动态库 (v2/fpga/native/libfpga_motion.so) 与独立诊断 CLI (v2/fpga/native/fpga_motion_cli)
#    说明：board.zip 仅打入 libfpga_motion.so，不含单独的 fpga_motion_cli
make -C v2/fpga/native
```

### 5.3 FPGA RTL 仿真与 PH1A90 位流重建

```powershell
# 1. Icarus Verilog 握手压力与 640x360 全分辨率比特级仿真
python v2/fpga/sim/run_sim.py

# 2. 在仓库外独立目录调用安路 TD 6.2 综合、布局布线并生成位流（只读引用外部私有 IP）
python v2/fpga/build_bitstream.py `
  --ip-src "C:\FPGA competition\code\hardware\project" `
  --build-dir "C:\FPGA-rebuild-fpga-build\verified-flow-new"
```

### 5.4 Windows 桌面 EXE、离线运行时、`board.zip` 与完整工作站装配

```powershell
# 1. 构建单文件桌面 EXE（输出至 v2/desktop/发球测量系统.exe）
python -m pip install -r v2/desktop/requirements-build.txt
python v2/desktop/build_exe.py

# 2. 装配 Windows 离线 Python 3.13 运行时
python v2/model_tools/windows_runtime.py <SITE_PACKAGES_DIR> v2/out/workstation/runtime/python

# 3. 拷贝 v2 核心脚本、配置、模型及 ADB 平台工具至工作站目录
python v2/model_tools/workstation_files.py v2/out/workstation --adb <PLATFORM_TOOLS_DIR>

# 4. 打包板端离线安装包 board.zip（含 payload.json 逐文件哈希与 SGDMA 库，不含单独 fpga_motion_cli）
python v2/model_tools/board_package.py v2/out/workstation/board.zip `
  --wheels <AARCH64_WHEELS_DIR> `
  --driver <PATH_TO_anlogic_pci.ko>

# 5. 将桌面 EXE 复制至工作站根目录
Copy-Item v2/desktop/发球测量系统.exe v2/out/workstation/发球测量系统.exe

# 6. 将 v2/fpga/build_bitstream.py 输出的位流复制至工作站 fpga/ 目录
New-Item -ItemType Directory -Force v2/out/workstation/fpga | Out-Null
Copy-Item "<BUILD_DIR>\afh03_v2_motion_mask.bit" v2/out/workstation/fpga/afh03_v2_motion_mask.bit
```

> 说明：上述 6 步完成后，`v2/out/workstation/` 即为完整可迁移离线工作站；移动或交付时请将整个工作站目录一并携带，并通过 `.\v2\out\workstation\发球测量系统.exe --self-test` 复核产物身份与哈希。

---

## 6. 回归测试命令

```powershell
# v2 核心测量（15 项）、管道（新增 2 项后总 10 项，含 WSL V4L2/FPGA 锁 Mock）与 FPGA 合约测试（7 项），Windows 合并共 32 项（1 个 Linux FIFO 桩在 WSL 单独测；V2_GOLDEN_CASE 按需传入）
python -m unittest v2/test_measure.py v2/test_pipeline.py v2/fpga/test_motion.py -v

# v2 桌面工作台自动化测试（16 项全通过）
python -m unittest discover -s v2/desktop/tests -v

# 旧版 1.2.1 合同回归测试（9 项全通过，确保未破坏既有交付）
python -m unittest discover -s tests -v
```

在 WSL / Linux 环境下单独执行 FPGA Mock-SGDMA 与 Linux FIFO 测试：

```sh
python3 -m unittest v2/fpga/test_motion.py -v
```

---

## 7. 相关文档

- [交付与分工.md](交付与分工.md) — 终验汇总、Codex/Gemini 分工清单与实测限制
- [MEASUREMENT.md](MEASUREMENT.md) — 几何、卡尔曼、抛球事件与历史回放规格
- [fpga/README.md](fpga/README.md) 与 [fpga/TEST_REPORT.md](fpga/TEST_REPORT.md) — FPGA RTL、SGDMA 接口与位流验证记录
- [desktop/README.md](desktop/README.md) 与 [desktop/docs/操作手册与验证记录.md](desktop/docs/操作手册与验证记录.md) — 桌面工作台操作手册与四维验证记录
- [根目录 README.md](../README.md) — 1.2.1 竞赛提交版发布说明
