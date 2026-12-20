# FPGA competition 2026 Optimized

发球测量系统 Optimized 基于 AFH03 的 PH1A90、RK3576J 和双目 OV9281。FPGA 通过 PCIe 完成双目运动掩膜，两颗 NPU 核独立推理，RK CPU 按帧对编号汇合检测、掩膜与原图，完成离手估计和三维轨迹拟合。FPGA 与 NPU 共用 640×360 灰度图，CPU 筛选 INT8 候选并独立解码，NPU 可并行推理下一帧。

## 板端复测

AFH03 在性能模式下对同一组 8 段录像各处理两轮，稳态按每段第 10 对完成至末对完成计时。共计 5,512 对、106.04 s，稳态吞吐 **51.98 对/s**，比优化前的 40.38 对/s 提升 28.72%。8 段录像的完整测量结果与优化前逐字节一致。验证采用录像回放，连续相机采集和物理真值误差另行验证。每段数据见 [验证记录](verification.csv)。

## 使用与复建

Windows 入口为 `发球测量系统 Optimized.exe`。把它放在工作站根目录，与 `v2/`、`runtime/`、`platform-tools/`、`board.zip` 同级。复建时需要与 `v2/version.json` 匹配的模型、Windows 运行环境、AFH03 上的 RKNN 运行库和 SGDMA 驱动，以及与 FPGA 工程匹配的 AMP7 位流。这些运行依赖由原项目环境提供。

- 使用 `python v2/desktop/build_exe.py` 复建 Windows 启动器。
- 使用 `v2/native/build.sh` 编译原生推理和采集接口，使用 `v2/fpga/native/Makefile` 编译 FPGA 用户态接口。通过 `python v2/model_tools/board_package.py --help` 查看板端打包参数。
- 在 AFH03 上确认 AMP7 位流已加载并运行 `python3 -B board_setup.py load-driver`。在板端部署目录执行下面的录像回放命令。

```sh
python3 -B station.py analyze --input INPUT_MANIFEST --output NEW_CASE \
    --backend rknn --mask-backend fpga --stereo-mode dual-core \
    --pipeline --performance --timing-json TIMING_JSON
```

本版冻结配置见 [version.json](version.json)，冻结记录见 [release.json](release.json)。软件目录的具体版本号与 `case.json` 中现有的模型和配置标识分别记录。
