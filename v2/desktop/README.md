# 发球测量系统 v2 · Windows 桌面工作台 (`v2/desktop`)

本目录包含发球测量系统 v2（本地开发分支 `codex/ground-up-rewrite`，未发布）的 Windows 桌面工作台源码、单文件 EXE 构建脚本、本机测试套件及操作文档。本模块严格调用 `v2/` 公开接口，不包含任何内置替代推理、假球、假相机、假报表或简化版板端打包逻辑。

## 高速版板端入口

高速版沿用 v2 的双目回放、检测框及轨迹视图。在 **J3 串口 / J4 ADB** 页输入板端已有录像目录或清单路径，点击 **J4 分析并回放**，工作台会在 AFH03 上分析，经 J4 取回并校验后打开结果。板端日志显示稳态吞吐。接入相机后可用 **J4 录制并分析** 或 J3 串口按钮沿用先录制后分析的流程。

这些板端入口使用 CPU 掩膜、双核 RKNN 和流水线，运行时切换至性能模式，结束后恢复原调频策略。高速版板端预检会验证部署包、双核 NPU 和 CPU 掩膜。2026-12-05 已实测无相机的 252 对录像分析、取回和回放闭环，实际相机采集待验证。

## 目录结构

| 路径 | 用途 |
| --- | --- |
| [main.py](main.py) | 桌面工作台与 CLI 统一入口（GUI、`--self-test`、`--verify-case`、`--verify-board-zip`、`--load-legacy`、`--analyze`） |
| [build_exe.py](build_exe.py) | PyInstaller 单文件构建脚本，产物为 `v2/desktop/发球测量系统.exe` |
| [requirements-build.txt](requirements-build.txt) | 桌面端运行与构建依赖（`pillow`、`pyserial`、`pyinstaller`） |
| [发球测量系统.exe](发球测量系统.exe) | Windows 64 位单文件可执行程序（最终交付副本位于 `../out/workstation/发球测量系统.exe`，`19,918,751` 字节，SHA-256 `97994a0db968eb2290e24a157a90e49084913d3e1d2a9a1b534906ab57fe45db`） |
| [core/config.py](core/config.py) | 只读加载 `v2/version.json`、`v2/calibration.json` 与 `v2/release.json`，生成 PC/模型/硬件/物理精度四维验证状态 |
| [core/schema.py](core/schema.py) | `case.json` 规范化、逐帧状态保留（`observed`/`predicted`/`invalid`）及各行 `sha256`、`motion.*.sha256` 严格核验 |
| [core/legacy_bridge.py](core/legacy_bridge.py) | 动态调用 `v2/legacy.py` 的 `load_legacy(path)`，完整保留逐帧测量状态 |
| [core/station_runner.py](core/station_runner.py) | 严格通过 `v2/station.py` 执行 `analyze`、校验曝光参数（`auto`/`keep`/正整数）、估算长时录制限时（`max(300, seconds*15 + 180)` 秒）及生成防注入板端 `capture` / `preflight` 命令 |
| [core/board_ops.py](core/board_ops.py) | Codex `board.zip`（`payload.json` 全部 1,121 项逐文件哈希、`models/joint.rknn`、`native/capture`、`native/infer.so`、`fpga/native/libfpga_motion.so`，不含单独 `fpga_motion_cli`，板端依赖系统 `librknnrt.so`）核验；J3 串口（免疫命令回显、长时限时与防盲重试）与 J4 ADB（内置 `platform-tools/adb.exe`、板端预检 `run_board_preflight`、既有实体目录探测与备份保留迁移、远端哈希校验、`.releases/<uuid>` 独立解压、`chmod`、`verify.py`、符号链接原子激活、长时限时防盲重试与取回原子发布） |
| [ui/workbench.py](ui/workbench.py) | Tkinter 双目拼接/左右眼可视化、检测框/精细化球框/运动 Mask/“双目匹配点”叠加、3D 投影与速度曲线、“抛球结果”快速定位与状态展示；J3/J4 页签提供“曝光(auto/keep/数值)”、“录制限时(秒,留空自动)”、“J4 板端预检”与“J4 部署 board.zip (先检目录+核验)”及四维验证界面 |
| [tests/test_desktop_workbench.py](tests/test_desktop_workbench.py) | 本机单元测试与集成测试套件（**16 项**） |
| [docs/操作手册与验证记录.md](docs/操作手册与验证记录.md) | 详细操作流程（含板端预检、曝光、录制限时、既有实体目录操作）、CLI 说明与本机四维验证记录 |

## 工作站运行目录布局

当前组装完成的最终工作站位于 [../out/workstation/](../out/workstation/)（移动或使用时请**整目录一起携带**），目录布局为：

```text
<workstation_root>/
├── 发球测量系统.exe
├── board.zip
├── release.json
├── fpga/
│   └── afh03_v2_motion_mask.bit
├── platform-tools/
│   ├── adb.exe
│   ├── AdbWinApi.dll
│   ├── AdbWinUsbApi.dll
│   └── NOTICE.txt
├── runtime/
│   └── python/
│       └── python.exe
└── v2/
    ├── station.py
    ├── measure.py
    ├── legacy.py
    ├── detection.py
    ├── inputs.py
    ├── movement.py
    ├── version.json
    ├── calibration.json
    ├── release.json
    └── models/
        ├── joint.onnx
        ├── joint.rknn
        └── joint.calibration.json
```

## 常用命令

```powershell
# 1. 运行本机单元测试（16 项全通过）
python -m unittest discover -s v2/desktop/tests -v

# 2. 构建发球测量系统.exe
python v2/desktop/build_exe.py

# 3. 执行 EXE 本机自检（使用真实公开接口，输出四维状态）
.\v2\desktop\发球测量系统.exe --self-test --root . --report 检查结果.json

# 4. 启动桌面工作台界面
.\v2\desktop\发球测量系统.exe --root .

# 5. 核验新记录目录（case.json 各行 sha256 与 motion.*.sha256）
.\v2\desktop\发球测量系统.exe --verify-case NEW_CASE_DIR

# 6. 核验 Codex 生成的 board.zip
.\v2\desktop\发球测量系统.exe --verify-board-zip board.zip --root .

# 7. 通过 v2/station.py 执行离线分析
.\v2\desktop\发球测量系统.exe --analyze --root . --input PATH --output NEW_CASE_DIR --backend onnx
```

## 关键安全与隔离约束

- **板端隔离、既有实体目录保护与原子切换**：默认使用 `/userdata/pingpong-v2` 与 `/userdata/pingpong-v2-results`，强制拒绝修改旧版板端目录（`/userdata/pingpong-quick-field*`、`/root/pingpong-quick-field*`）；J4 部署前先只读探测目标目录类型，若已是既有实体目录（非符号链接），默认中止并完整保留原目录，仅在用户弹窗确认后，才会在新包核验通过时将原实体目录整目录 `os.rename` 备份至 `/userdata/pingpong-v2.backups/<时间>_<id>` 再原子切换符号链接（失败自动回滚，绝不 `rm -rf`）。
- **板端预检边界**：点击 **J4 板端预检** 仅执行目录探测与 `python3 board_setup.py preflight --device <device>`，**绝不自动烧录位流或覆盖目录**；板端预检会核验 1,121 项哈希、检查相机节点读写权限（不采集视频流）、经 FPGA 写入两帧合成灰度掩模输入比对，并经 NPU 跑一帧空帧。
- **曝光参数与长时录制防盲重试**：曝光严格校验 `auto`、`keep` 或 `1..2147483647` 正整数；录制限时留空时按 `max(300, seconds*15 + 180)` 秒覆盖录后串行分析；J3/J4 超时未收到退出码回执时阻止对同一记录名盲目重试。
- **防命令注入与串口回显免疫**：所有板端路径、设备节点、记录名与曝光参数均经白名单正则校验与 `shlex.quote` 转义；J3 串口通过 `printf` 分段拼接动态回执令牌过滤回显行，必须同时检出非回显 `RECORDING_SAVED ` 与退出码 `0` 才判定成功；J4 取回核验远端与本机 `case.json` 及全帧/掩模哈希一致后原子发布。

> 完整交付总结、最终工作站哈希、七案例重跑证据与 Codex/Gemini 分工清单见 [../交付与分工.md](../交付与分工.md) 与 [../README.md](../README.md)。
