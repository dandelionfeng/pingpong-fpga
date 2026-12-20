"""v2/station.py 唯一分析/录制命令封装：禁止内置替代推理，所有错误如实上报。

契约：
- 本地分析：
  <runtime_python> v2/station.py analyze --input PATH --output NEW_CASE_DIR --backend onnx|rknn [--model PATH]
- 板端录制：
  python3 station.py capture --device /dev/video73 --seconds 30 --output NEW_CASE_DIR
- 默认模型：
  v2/models/joint.onnx (backend=onnx) 或 v2/models/joint.rknn (backend=rknn)
"""

from __future__ import annotations

import json
import math
import re
import shlex
import subprocess
from pathlib import Path
from typing import Any, Callable

from .config import find_app_root, load_v2_config
from .schema import normalize_case_dict, validate_case_dir

_INT32_MAX = 2_147_483_647
_ASCII_DIGITS_RE = re.compile(r"^[0-9]+$")
BOARD_FAST_ARGS = ("--mask-backend", "fpga", "--stereo-mode", "dual-core", "--pipeline", "--performance")
BOARD_FAST_ENV = ("env", "OPENBLAS_NUM_THREADS=1", "OMP_NUM_THREADS=1", "PYTHONDONTWRITEBYTECODE=1")

# 板端 capture 的限时包含录制、双目推理、运动掩膜及结果保存。
# 按 60 fps 上限与每帧对约 0.25s 保守分析开销估算，并提供至少 300s 的基础时限。
CAPTURE_TIMEOUT_MIN_SECONDS = 300.0
CAPTURE_TIMEOUT_OVERHEAD_SECONDS = 180.0
CAPTURE_TIMEOUT_PER_RECORD_SECOND = 15.0


def normalize_exposure(exposure: str | int) -> str:
    """校验并规范化板端曝光参数：仅支持 auto、keep 或正整数 (1..2147483647)。"""
    if isinstance(exposure, bool):
        raise ValueError(f"非法曝光参数（仅支持 auto、keep 或正整数）: {exposure!r}")
    raw = str(exposure).strip()
    if not raw:
        raise ValueError("曝光参数不能为空（仅支持 auto、keep 或正整数）")
    lower = raw.lower()
    if lower in ("auto", "keep"):
        return lower
    if _ASCII_DIGITS_RE.match(raw):
        val = int(raw, 10)
        if 1 <= val <= _INT32_MAX:
            return str(val)
    raise ValueError(
        f"非法曝光参数: {exposure!r}（仅支持 auto、keep 或 1..{_INT32_MAX} 正整数）"
    )


def estimate_capture_timeout_s(seconds: float | int) -> float:
    """估算覆盖板端录制、分析和写盘的限时。"""
    sec = float(seconds)
    if not math.isfinite(sec) or not (0 < sec <= 3600):
        raise ValueError("录制时长 seconds 必须在 (0, 3600] 范围内")
    return max(
        CAPTURE_TIMEOUT_MIN_SECONDS,
        sec * CAPTURE_TIMEOUT_PER_RECORD_SECOND + CAPTURE_TIMEOUT_OVERHEAD_SECONDS,
    )


def resolve_default_model(backend: str, app_root: Path | None = None) -> Path:
    root = find_app_root(app_root)
    b = backend.strip().lower()
    if b == "onnx":
        return root / "v2" / "models" / "joint.onnx"
    if b == "rknn":
        return root / "v2" / "models" / "joint.rknn"
    raise ValueError(f"不支持的 backend: {backend}（仅支持 onnx 或 rknn）")


def build_analyze_command(
    input_path: str | Path,
    output_dir: str | Path,
    backend: str = "onnx",
    model_path: str | Path | None = None,
    app_root: Path | None = None,
    python_exe: str | Path | None = None,
    station_script: str | Path | None = None,
) -> list[str]:
    """构建标准 v2/station.py analyze 进程参数列表（shell=False，无 shell 注入）。"""
    b = backend.strip().lower()
    if b not in ("onnx", "rknn"):
        raise ValueError(f"backend 必须为 onnx 或 rknn，当前值: {backend}")

    cfg = load_v2_config(app_root)
    script = Path(station_script) if station_script is not None else cfg.station_script
    py = Path(python_exe) if python_exe is not None else cfg.runtime_python
    if py is None:
        raise FileNotFoundError(
            f"未找到可用 Python 运行时（期望 {cfg.app_root / 'runtime' / 'python' / 'python.exe'}）"
        )

    cmd = [
        str(py),
        str(script),
        "analyze",
        "--input",
        str(input_path),
        "--output",
        str(output_dir),
        "--backend",
        b,
    ]
    if model_path is not None and str(model_path).strip():
        cmd.extend(["--model", str(model_path)])
    return cmd


def build_board_capture_command(
    device: str = "/dev/video73",
    seconds: float | int = 30,
    output_dir: str = "/userdata/pingpong-v2-results/case_001",
    exposure: str | int | None = None,
    python_cmd: str = "python3",
    station_script: str = "station.py",
    fast: bool = False,
) -> str:
    """构建转义安全的板端 capture 命令（所有参数经 shlex.quote 防止 shell 注入）。"""
    sec = float(seconds)
    if not math.isfinite(sec) or not (0 < sec <= 3600):
        raise ValueError("录制时长 seconds 必须在 (0, 3600] 范围内")
    sec_str = str(int(sec)) if sec.is_integer() else f"{sec:g}"

    argv = [
        python_cmd,
        station_script,
        "capture",
        "--device",
        device,
        "--seconds",
        sec_str,
        "--output",
        output_dir,
    ]
    if exposure is not None:
        argv.extend(["--exposure", normalize_exposure(exposure)])
    if fast:
        argv[:0] = BOARD_FAST_ENV
        argv.extend((*BOARD_FAST_ARGS, "--timing-json", f"{output_dir}/timing.json"))
    return " ".join(shlex.quote(arg) for arg in argv)


def build_board_preflight_command(
    device: str = "/dev/video73",
    python_cmd: str = "python3",
    setup_script: str = "board_setup.py",
    fast: bool = False,
) -> str:
    """构建转义安全的板端只读预检命令（不自动烧录 FPGA 位流、不覆盖目录）。"""
    argv = [
        python_cmd,
        setup_script,
        "preflight",
        "--device",
        device,
    ]
    if fast:
        argv.extend(("--mask-backend", "fpga"))
    return " ".join(shlex.quote(arg) for arg in argv)


def run_station_analyze(
    input_path: str | Path,
    output_dir: str | Path,
    backend: str = "onnx",
    model_path: str | Path | None = None,
    app_root: Path | None = None,
    python_exe: str | Path | None = None,
    station_script: str | Path | None = None,
    log_callback: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """严格通过 v2/station.py 执行分析；文件缺失或执行报错时如实抛出异常。"""
    cfg = load_v2_config(app_root)
    script_path = Path(station_script) if station_script is not None else cfg.station_script
    if not script_path.is_file():
        raise FileNotFoundError(f"未找到分析入口脚本: {script_path}")

    in_path = Path(input_path)
    if not in_path.exists():
        raise FileNotFoundError(f"输入路径不存在: {in_path}")

    out_path = Path(output_dir)
    if out_path.exists():
        raise FileExistsError(f"输出目录已存在（禁止覆盖已有记录）: {out_path}")

    cmd = build_analyze_command(
        input_path=in_path,
        output_dir=out_path,
        backend=backend,
        model_path=model_path,
        app_root=cfg.app_root,
        python_exe=python_exe,
        station_script=script_path,
    )
    if log_callback:
        log_callback(f"[station.py] 执行命令: {cmd}")

    proc = subprocess.run(
        cmd,
        cwd=str(cfg.app_root),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        shell=False,
    )
    if proc.stdout and log_callback:
        for line in proc.stdout.splitlines():
            log_callback(f"[stdout] {line}")
    if proc.stderr and log_callback:
        for line in proc.stderr.splitlines():
            log_callback(f"[stderr] {line}")

    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or f"退出码 {proc.returncode}").strip()
        raise RuntimeError(f"v2/station.py analyze 执行失败 (returncode={proc.returncode}): {detail}")

    case_file = out_path / "case.json"
    if not case_file.is_file():
        raise FileNotFoundError(f"v2/station.py 已退出但未生成 case.json: {case_file}")

    report = validate_case_dir(out_path, strict_files=True, require_row_sha256=True)
    if not report.valid:
        problems = report.schema_errors + report.missing_files + report.sha256_mismatches
        raise ValueError(f"分析产物校验失败: {'; '.join(problems[:5])}")

    raw = json.loads(case_file.read_text(encoding="utf-8"))
    norm = normalize_case_dict(raw, case_dir=out_path)
    norm["_case_dir"] = str(out_path.resolve())
    norm["_case_file"] = str(case_file.resolve())
    norm["_executed_command"] = cmd
    norm["_validation"] = report.to_dict()
    return norm
