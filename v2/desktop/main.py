"""发球测量系统 v2 Windows 桌面工作台统一入口（GUI 与 CLI 自检/校验模式）。

支持用法：
- 启动桌面工作台：
  发球测量系统.exe [--open PATH]
- 离线自检（仅调用真实公开接口，客观输出 PC/模型/硬件/物理精度四维结果）：
  发球测量系统.exe --self-test [--report 检查结果.json]
- 核验新记录目录（含 case.json 各行 sha256 与 motion.*.sha256）：
  发球测量系统.exe --verify-case CASE_DIR
- 核验 Codex 生成的 board.zip（payload.json 逐文件哈希、joint.rknn、native/capture、native/infer.so、FPGA 依赖）：
  发球测量系统.exe --verify-board-zip BOARD_ZIP
- 调用 v2/station.py analyze：
  发球测量系统.exe --analyze --input PATH --output NEW_CASE_DIR --backend onnx|rknn [--model PATH]
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

# 确保无论以脚本、模块还是 PyInstaller EXE 启动，均可导入 v2/desktop/core 与 ui
_DESKTOP_DIR = Path(__file__).resolve().parent
if str(_DESKTOP_DIR) not in sys.path:
    sys.path.insert(0, str(_DESKTOP_DIR))

from core.board_ops import J4AdbController, list_serial_ports, verify_board_zip
from core.config import build_four_dim_validation, load_v2_config
from core.legacy_bridge import load_legacy_case
from core.schema import validate_case_dir
from core.station_runner import run_station_analyze


def run_self_test(app_root: Path | None = None, report_path: Path | None = None) -> dict[str, Any]:
    """使用真实公开接口执行本机自检，不伪造推理、不伪造板端状态。"""
    cfg = load_v2_config(app_root)
    ports = list_serial_ports()
    adb_devs = J4AdbController().list_devices()

    bzip_report = None
    if cfg.board_zip_path.is_file():
        bzip_report = verify_board_zip(cfg.board_zip_path, app_root=cfg.app_root).to_dict()

    four_dim = build_four_dim_validation(
        cfg,
        active_case=None,
        serial_ports=ports,
        adb_devices=adb_devs,
        board_zip_report=bzip_report,
    )

    # 校验 Tkinter / Pillow 界面依赖可正常导入（使用真实 GUI 运行库，不伪造）
    gui_checks: dict[str, Any] = {}
    try:
        import tkinter as tk
        from PIL import Image, ImageTk  # noqa: F401

        gui_checks["tkinter_available"] = True
        gui_checks["pillow_available"] = True
        gui_checks["tk_version"] = str(tk.TkVersion)
    except Exception as exc:
        gui_checks["tkinter_available"] = False
        gui_checks["error"] = str(exc)

    pc_ready = (
        four_dim["pc_validation"]["version_json_exists"]
        and four_dim["pc_validation"]["calibration_hash_ok"]
        and four_dim["pc_validation"]["station_py_exists"]
        and four_dim["pc_validation"]["runtime_python_exists"]
        and bool(gui_checks.get("tkinter_available"))
    )

    result = {
        "name": cfg.name,
        "version": cfg.version,
        "app_root": str(cfg.app_root),
        "pc_ready": pc_ready,
        "gui_checks": gui_checks,
        "four_dim_validation": four_dim,
    }
    if report_path is not None:
        rp = Path(report_path)
        rp.parent.mkdir(parents=True, exist_ok=True)
        rp.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return result


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="发球测量系统", description="发球测量系统 v2 Windows 桌面工作台")
    parser.add_argument("--root", type=Path, default=None, help="指定包含 runtime/ 与 v2/ 的工作站根目录")
    parser.add_argument("--open", type=Path, default=None, help="启动 GUI 时直接打开 case.json、旧样例目录或双目视频")
    parser.add_argument("--self-test", action="store_true", help="运行本机真实公开接口自检并输出四维报告")
    parser.add_argument("--report", type=Path, default=None, help="配合 --self-test 输出 JSON 报告路径")
    parser.add_argument("--verify-case", type=Path, default=None, help="严格核验 case.json 各行 sha256 与 motion.*.sha256")
    parser.add_argument("--verify-board-zip", type=Path, default=None, help="严格核验 Codex board.zip 的 payload.json 与依赖")
    parser.add_argument("--load-legacy", type=Path, default=None, help="通过 v2/legacy.py load_legacy(path) 读取历史样例摘要")
    parser.add_argument("--analyze", action="store_true", help="调用 v2/station.py analyze 执行离线分析")
    parser.add_argument("--input", type=Path, default=None, help="配合 --analyze 指定输入路径")
    parser.add_argument("--output", type=Path, default=None, help="配合 --analyze 指定新的输出目录 NEW_CASE_DIR")
    parser.add_argument("--backend", choices=["onnx", "rknn"], default="onnx", help="配合 --analyze 指定推理后端")
    parser.add_argument("--model", type=Path, default=None, help="配合 --analyze 指定可选模型路径")
    return parser


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass

    parser = build_parser()
    args = parser.parse_args(argv)

    if args.self_test:
        result = run_self_test(app_root=args.root, report_path=args.report)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result["pc_ready"] else 1

    if args.verify_case is not None:
        rep = validate_case_dir(args.verify_case, strict_files=True, require_row_sha256=True)
        print(json.dumps(rep.to_dict(), ensure_ascii=False, indent=2))
        return 0 if rep.valid else 1

    if args.verify_board_zip is not None:
        rep = verify_board_zip(args.verify_board_zip, app_root=args.root)
        print(json.dumps(rep.to_dict(), ensure_ascii=False, indent=2))
        return 0 if rep.valid else 1

    if args.load_legacy is not None:
        data = load_legacy_case(args.load_legacy, app_root=args.root)
        summary = {
            "case_id": data.get("case_id"),
            "version": data.get("version"),
            "summary": data.get("_summary"),
        }
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0

    if args.analyze:
        if args.input is None or args.output is None:
            parser.error("--analyze 需要同时指定 --input 和 --output")
        data = run_station_analyze(
            input_path=args.input,
            output_dir=args.output,
            backend=args.backend,
            model_path=args.model,
            app_root=args.root,
            log_callback=lambda line: print(line, flush=True),
        )
        print(json.dumps({"case_file": data.get("_case_file"), "summary": data.get("_summary")}, ensure_ascii=False, indent=2))
        return 0

    from ui.workbench import launch_workbench

    return launch_workbench(app_root=args.root, initial_case=args.open)


if __name__ == "__main__":
    raise SystemExit(main())
