"""J3 串口录制控制、J4 ADB 部署/取回与 Codex board.zip 严格核验模块。

核心约束：
1. board.zip 只读并核验 Codex 生成的包：必须包含根目录 station.py、verify.py、payload.json，
   逐文件核验 payload.json 哈希，并确认包含 joint.rknn、native/capture、native/infer.so 及 FPGA 依赖；
   禁止在桌面端拼装简化包。
2. 板端默认隔离目录：/userdata/pingpong-v2 与 /userdata/pingpong-v2-results；
   严格禁止修改旧板端目录（如 /userdata/pingpong-quick-field*、/root/pingpong-quick-field*）。
3. 所有命令行参数严格校验并经 shlex.quote 转义，杜绝 shell 注入。
4. 串口成功标记免疫命令回显（不直接发送完整成功标记文本，且过滤回显行，必须同时检出非回显
   RECORDING_SAVED 与退出码 0）。
5. 部署流程：核验本地 board.zip -> 推送至独立目录 -> 核验远端 board.zip SHA-256 一致 ->
   解压 -> chmod +x native/capture -> 执行 verify.py 核验。
6. 取回流程：读取远端 case.json SHA-256 -> 拉取至隐藏临时 staging 目录 -> 核验本机与远端
   case.json SHA-256 一致 + 逐行 file/sha256 + motion.*.sha256 -> 原子重命名发布到不覆盖旧数据的新目录。
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import math
import re
import shlex
import shutil
import subprocess
import time
import uuid
import zipfile
from pathlib import Path
from typing import Any, Callable

from .config import (
    DEFAULT_BOARD_ROOT,
    DEFAULT_CAMERA_DEVICE,
    DEFAULT_RECORD_SECONDS,
    DEFAULT_RESULT_ROOT,
    compute_sha256,
    find_app_root,
    load_v2_config,
)
from .schema import CaseValidationReport, validate_case_dir
from .station_runner import (
    BOARD_FAST_ARGS,
    BOARD_FAST_ENV,
    build_board_capture_command,
    build_board_preflight_command,
    estimate_capture_timeout_s,
    normalize_exposure,
)

HISTORICAL_ALIASES = frozenset({f"serve_{i:02d}" for i in range(1, 16)})

_POSIX_SAFE_PATH_RE = re.compile(r"^/[A-Za-z0-9_./-]+$")
_DEVICE_PATH_RE = re.compile(r"^/dev/[A-Za-z0-9_.-]+$")
_CASE_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_HEX64_RE = re.compile(r"\b([0-9a-fA-F]{64})\b")

DEFAULT_ADB_QUICK_TIMEOUT_S = 30.0
DEFAULT_ADB_TRANSFER_TIMEOUT_S = 300.0
DEFAULT_ADB_VERIFY_TIMEOUT_S = 180.0
DEFAULT_ADB_PREFLIGHT_TIMEOUT_S = 180.0

_FORBIDDEN_BOARD_PREFIXES = (
    "/userdata/pingpong-quick-field",
    "/root/pingpong-quick-field",
    "/userdata/pingpong-v1",
    "/root/pingpong-v1",
)
_ALLOWED_V2_ROOTS = (
    "/userdata/pingpong-v2",
    "/userdata/pingpong-v2-results",
)


def validate_board_path(path_str: str, must_be_v2_isolated: bool = True) -> str:
    """校验板端路径安全，防止 shell 注入与越权修改旧板端目录。"""
    p = str(path_str).strip()
    if not p or not _POSIX_SAFE_PATH_RE.match(p):
        raise ValueError(f"非法板端路径（仅允许安全 POSIX 绝对路径）: {path_str!r}")
    parts = [seg for seg in p.split("/") if seg]
    if ".." in parts or "." in parts:
        raise ValueError(f"板端路径禁止包含相对段 '.' 或 '..': {path_str!r}")
    normalized = "/" + "/".join(parts)

    for bad in _FORBIDDEN_BOARD_PREFIXES:
        if normalized == bad or normalized.startswith(bad + "/"):
            raise ValueError(f"禁止修改旧版板端目录: {normalized}")

    if must_be_v2_isolated:
        allowed = any(
            normalized == root or normalized.startswith(root + "/")
            for root in _ALLOWED_V2_ROOTS
        )
        if not allowed:
            raise ValueError(
                f"板端目录必须位于 v2 独立目录 ({', '.join(_ALLOWED_V2_ROOTS)}) 下，拒绝路径: {normalized}"
            )
    return normalized


def validate_device_path(device: str) -> str:
    d = str(device).strip()
    if not d or not _DEVICE_PATH_RE.match(d) or ".." in d:
        raise ValueError(f"非法相机设备节点: {device!r}")
    return d


def validate_case_name(name: str) -> str:
    n = str(name).strip()
    if not n or n in (".", "..") or not _CASE_NAME_RE.match(n):
        raise ValueError(f"非法记录名称（仅允许字母/数字/._-）: {name!r}")
    return n


def validate_exposure(exposure: str | int) -> str:
    return normalize_exposure(exposure)


def _validate_timeout_s(timeout_s: float | int) -> float:
    val = float(timeout_s)
    if not math.isfinite(val) or val <= 0:
        raise ValueError(f"超时时间 timeout_s 必须为有限正数: {timeout_s!r}")
    return val


def _coerce_text(value: str | bytes | bytearray | None) -> str:
    if value is None:
        return ""
    if isinstance(value, (bytes, bytearray)):
        return value.decode("utf-8", errors="replace")
    return str(value)


def _extract_marker_value(lines: list[str], prefix: str) -> str:
    for line in lines:
        if line.startswith(prefix):
            return line[len(prefix) :].strip()
    return ""


def _parse_json_from_output(text: str) -> dict[str, Any] | None:
    raw = (text or "").strip()
    if not raw:
        return None
    try:
        doc = json.loads(raw)
        if isinstance(doc, dict):
            return doc
    except Exception:
        pass
    for line in reversed(raw.splitlines()):
        stripped = line.strip()
        if stripped.startswith("{") and stripped.endswith("}"):
            try:
                doc = json.loads(stripped)
                if isinstance(doc, dict):
                    return doc
            except Exception:
                continue
    return None


def _parse_sha256sum_output(text: str) -> str:
    for line in (text or "").splitlines():
        m = _HEX64_RE.search(line.strip())
        if m:
            return m.group(1).lower()
    raise ValueError(f"无法从远端输出解析 SHA-256: {text!r}")


@dataclasses.dataclass
class BoardZipReport:
    valid: bool
    zip_path: str
    zip_sha256: str
    zip_bytes: int
    station_at_root: bool
    verify_py_at_root: bool
    payload_json_at_root: bool
    payload_file_count: int
    verified_payload_files: int
    has_rknn_model: bool
    rknn_entry: str
    rknn_matches_v2_version: bool | None
    has_native_capture: bool
    has_native_infer: bool
    fpga_dependencies: list[str]
    entries: list[str]
    errors: list[str]

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


def _is_safe_zip_member(name: str) -> bool:
    norm = name.replace("\\", "/")
    if norm.startswith("/") or ":" in norm.split("/")[0]:
        return False
    parts = [p for p in norm.split("/") if p]
    return ".." not in parts


def verify_board_zip(zip_path: str | Path, app_root: Path | None = None) -> BoardZipReport:
    """严格核验 Codex 生成的 board.zip（不生成或拼装简化包）。

    核验项：
    - 合法 ZIP 且无路径穿越
    - station.py、verify.py、payload.json 均位于根目录
    - payload.json["files"] 逐文件存在且 SHA-256 完全匹配
    - 必含 joint.rknn、native/capture、native/infer.so 及 FPGA 依赖（fpga/*），且均纳入 payload.json
    - 若 v2/version.json 存在，比对 joint.rknn 哈希
    """
    target = Path(zip_path)
    errors: list[str] = []

    if not target.is_file():
        return BoardZipReport(
            valid=False,
            zip_path=str(target),
            zip_sha256="",
            zip_bytes=0,
            station_at_root=False,
            verify_py_at_root=False,
            payload_json_at_root=False,
            payload_file_count=0,
            verified_payload_files=0,
            has_rknn_model=False,
            rknn_entry="",
            rknn_matches_v2_version=None,
            has_native_capture=False,
            has_native_infer=False,
            fpga_dependencies=[],
            entries=[],
            errors=[f"board.zip 不存在: {target}"],
        )

    zip_bytes = target.stat().st_size
    zip_sha = compute_sha256(target)
    if not zipfile.is_zipfile(target):
        return BoardZipReport(
            valid=False,
            zip_path=str(target.resolve()),
            zip_sha256=zip_sha,
            zip_bytes=zip_bytes,
            station_at_root=False,
            verify_py_at_root=False,
            payload_json_at_root=False,
            payload_file_count=0,
            verified_payload_files=0,
            has_rknn_model=False,
            rknn_entry="",
            rknn_matches_v2_version=None,
            has_native_capture=False,
            has_native_infer=False,
            fpga_dependencies=[],
            entries=[],
            errors=[f"不是合法 ZIP 文件: {target}"],
        )

    entries: list[str] = []
    file_hashes: dict[str, str] = {}
    payload_raw: bytes | None = None

    with zipfile.ZipFile(target, "r") as zf:
        for info in zf.infolist():
            norm = info.filename.replace("\\", "/")
            if not _is_safe_zip_member(norm):
                errors.append(f"board.zip 包含非法路径项: {norm}")
                continue
            entries.append(norm)
            if not info.is_dir():
                if norm in file_hashes:
                    errors.append(f"board.zip 内文件重复: {norm}")
                data = zf.read(info)
                file_hashes[norm] = hashlib.sha256(data).hexdigest()
                if norm == "payload.json":
                    payload_raw = data

    station_at_root = "station.py" in file_hashes
    verify_at_root = "verify.py" in file_hashes
    payload_at_root = payload_raw is not None

    if not station_at_root:
        nested = [e for e in file_hashes if e.endswith("/station.py")]
        if nested:
            errors.append(f"station.py 必须位于 board.zip 根目录，当前位于: {nested[0]}")
        else:
            errors.append("board.zip 根目录缺少 station.py")

    if not verify_at_root:
        errors.append("board.zip 根目录缺少 verify.py")

    payload_files: dict[str, str] = {}
    if not payload_at_root:
        errors.append("board.zip 根目录缺少 payload.json")
    else:
        try:
            payload_doc = json.loads(payload_raw.decode("utf-8"))
            raw_files = payload_doc.get("files") if isinstance(payload_doc, dict) else None
            if not isinstance(raw_files, dict) or not raw_files:
                errors.append("payload.json 必须包含非空的 'files' 哈希字典")
            else:
                for k, v in raw_files.items():
                    nk = str(k).replace("\\", "/")
                    if not _is_safe_zip_member(nk):
                        errors.append(f"payload.json 包含非法路径: {k}")
                    else:
                        payload_files[nk] = str(v).lower()
        except Exception as exc:
            errors.append(f"payload.json 解析失败: {exc}")

    # 逐文件核验 payload.json 哈希
    verified_payload_files = 0
    for rel_name, expected_hash in payload_files.items():
        actual_hash = file_hashes.get(rel_name)
        if actual_hash is None:
            errors.append(f"payload.json 声明的文件在 board.zip 中缺失: {rel_name}")
        elif actual_hash != expected_hash:
            errors.append(f"payload.json 哈希不匹配: {rel_name} (期望 {expected_hash}, 实际 {actual_hash})")
        else:
            verified_payload_files += 1

    # 检查关键组件：joint.rknn, native/capture, native/infer.so, FPGA 依赖
    for unlisted in sorted(file_hashes.keys() - payload_files.keys() - {"payload.json"}):
        errors.append(f"{unlisted} 未纳入 payload.json 哈希清单")
    for required in ("fpga/motion.py", "fpga/native/libfpga_motion.so"):
        if required not in payload_files:
            errors.append(f"board.zip 缺少 FPGA 运行依赖: {required}")
    rknn_candidates = [e for e in file_hashes if e == "models/joint.rknn"]
    has_rknn = len(rknn_candidates) > 0
    rknn_entry = rknn_candidates[0] if has_rknn else ""
    if not has_rknn:
        errors.append("board.zip 缺少 joint.rknn 模型文件")
    elif payload_files and rknn_entry not in payload_files:
        errors.append(f"{rknn_entry} 未纳入 payload.json 哈希清单")

    has_native_capture = "native/capture" in file_hashes
    if not has_native_capture:
        errors.append("board.zip 缺少 native/capture")
    elif payload_files and "native/capture" not in payload_files:
        errors.append("native/capture 未纳入 payload.json 哈希清单")

    has_native_infer = "native/infer.so" in file_hashes
    if not has_native_infer:
        errors.append("board.zip 缺少 native/infer.so")
    elif payload_files and "native/infer.so" not in payload_files:
        errors.append("native/infer.so 未纳入 payload.json 哈希清单")

    if station_at_root and payload_files and "station.py" not in payload_files:
        errors.append("station.py 未纳入 payload.json 哈希清单")

    fpga_deps = sorted(
        e
        for e in file_hashes
        if e.startswith("fpga/") or e.endswith(".bit") or e.endswith(".bin") and "fpga" in e.lower()
    )
    if not fpga_deps:
        errors.append("board.zip 缺少 FPGA 依赖（如 fpga/motion.py 及 FPGA 运行/位流文件）")
    else:
        if payload_files:
            uncovered = [d for d in fpga_deps if d not in payload_files]
            if uncovered:
                errors.append(f"FPGA 依赖未纳入 payload.json 哈希清单: {', '.join(uncovered[:5])}")

    # 若本机存在 v2/version.json，比对 joint.rknn 哈希一致性
    rknn_matches_v2: bool | None = None
    if has_rknn:
        cfg = load_v2_config(app_root)
        if cfg.rknn_expected_sha256:
            rknn_matches_v2 = file_hashes[rknn_entry] == cfg.rknn_expected_sha256.lower()
            if not rknn_matches_v2:
                errors.append(
                    f"{rknn_entry} 哈希与 v2/version.json 不一致 "
                    f"(zip={file_hashes[rknn_entry]}, version.json={cfg.rknn_expected_sha256})"
                )

    valid = (
        len(errors) == 0
        and station_at_root
        and verify_at_root
        and payload_at_root
        and has_rknn
        and has_native_capture
        and has_native_infer
        and len(fpga_deps) > 0
        and verified_payload_files == len(payload_files)
        and len(payload_files) > 0
    )

    return BoardZipReport(
        valid=valid,
        zip_path=str(target.resolve()),
        zip_sha256=zip_sha,
        zip_bytes=zip_bytes,
        station_at_root=station_at_root,
        verify_py_at_root=verify_at_root,
        payload_json_at_root=payload_at_root,
        payload_file_count=len(payload_files),
        verified_payload_files=verified_payload_files,
        has_rknn_model=has_rknn,
        rknn_entry=rknn_entry,
        rknn_matches_v2_version=rknn_matches_v2,
        has_native_capture=has_native_capture,
        has_native_infer=has_native_infer,
        fpga_dependencies=fpga_deps,
        entries=entries,
        errors=errors,
    )


def list_serial_ports() -> list[dict[str, str]]:
    try:
        import serial.tools.list_ports

        return [
            {
                "device": str(p.device),
                "description": str(p.description or ""),
                "hwid": str(p.hwid or ""),
            }
            for p in serial.tools.list_ports.comports()
        ]
    except Exception:
        return []


def _allocate_non_overwriting_destination(parent_dir: Path, case_name: str) -> Path:
    """分配不会覆盖已有数据的最终目标目录名；历史别名加 rk_ 前缀。"""
    parent_dir.mkdir(parents=True, exist_ok=True)
    clean_name = validate_case_name(case_name)
    if clean_name in HISTORICAL_ALIASES:
        clean_name = f"rk_{clean_name}"

    candidate = parent_dir / clean_name
    if not candidate.exists():
        return candidate

    stamp = time.strftime("%Y%m%d_%H%M%S")
    candidate = parent_dir / f"{clean_name}_{stamp}"
    counter = 1
    while candidate.exists():
        candidate = parent_dir / f"{clean_name}_{stamp}_{counter}"
        counter += 1
    return candidate


class J3SerialController:
    """J3 串口控制台与板端录制控制器（防 shell 注入 + 免疫命令回显 + 防超时盲重试）。"""

    def __init__(self, serial_factory: Callable[..., Any] | None = None) -> None:
        self._serial_factory = serial_factory
        self._unconfirmed_captures: dict[str, dict[str, Any]] = {}

    def clear_unconfirmed_capture(self, remote_output: str | None = None) -> None:
        if remote_output is None:
            self._unconfirmed_captures.clear()
        else:
            self._unconfirmed_captures.pop(str(remote_output), None)

    def get_unconfirmed_captures(self) -> dict[str, dict[str, Any]]:
        return dict(self._unconfirmed_captures)

    def _open_serial(self, port: str, baudrate: int, timeout: float) -> Any:
        if self._serial_factory is not None:
            return self._serial_factory(port=port, baudrate=baudrate, timeout=timeout)
        import serial

        return serial.Serial(port=port, baudrate=baudrate, timeout=timeout)

    def run_capture(
        self,
        port: str,
        board_dir: str = DEFAULT_BOARD_ROOT,
        result_root: str = DEFAULT_RESULT_ROOT,
        case_name: str = "serve_new",
        device: str = DEFAULT_CAMERA_DEVICE,
        seconds: float | int = DEFAULT_RECORD_SECONDS,
        exposure: str | int = "auto",
        baudrate: int = 115200,
        timeout_s: float | None = None,
        allow_unconfirmed_retry: bool = False,
        log_callback: Callable[[str], None] | None = None,
        fast: bool = False,
    ) -> dict[str, Any]:
        safe_board_dir = validate_board_path(board_dir, must_be_v2_isolated=True)
        safe_result_root = validate_board_path(result_root, must_be_v2_isolated=True)
        safe_case_name = validate_case_name(case_name)
        safe_device = validate_device_path(device)
        safe_exposure = validate_exposure(exposure)
        sec = float(seconds)
        if not math.isfinite(sec) or not (0 < sec <= 3600):
            raise ValueError("录制时长 seconds 必须在 (0, 3600] 范围内")
        effective_timeout = (
            estimate_capture_timeout_s(sec) if timeout_s is None else _validate_timeout_s(timeout_s)
        )

        remote_output = f"{safe_result_root.rstrip('/')}/{safe_case_name}"
        capture_cmd = build_board_capture_command(
            device=safe_device,
            seconds=sec,
            output_dir=remote_output,
            exposure=safe_exposure,
            python_cmd="python3",
            station_script="station.py",
            fast=fast,
        )

        if not allow_unconfirmed_retry and remote_output in self._unconfirmed_captures:
            prev = self._unconfirmed_captures[remote_output]
            err = (
                f"已阻止盲目重试：上一次指向 {remote_output} 的 J3 串口任务"
                f"（限时 {prev.get('timeout_s', effective_timeout):g}s）未收到板端退出回执，"
                f"板端可能仍在录制或分析，设备为 {safe_device}。"
                f"请先确认板端任务已结束，或更换新的记录名后再执行。"
            )
            if log_callback:
                log_callback(f"[J3 串口] {err}")
            return {
                "success": False,
                "status": "blocked_unconfirmed_inflight",
                "timed_out": False,
                "retry_blocked": True,
                "remote_still_running_possible": True,
                "port": port,
                "baudrate": baudrate,
                "board_dir": safe_board_dir,
                "result_root": safe_result_root,
                "remote_output": remote_output,
                "saved_path": "",
                "recovery_path": str(prev.get("recovery_path", "")),
                "command": capture_cmd,
                "device": safe_device,
                "seconds": sec,
                "exposure": safe_exposure,
                "timeout_s": effective_timeout,
                "recording_saved_marker": False,
                "exit_code": None,
                "logs": [],
                "error": err,
            }

        # 生成当次唯一的回执令牌，通过 printf 拼接输出，确保发送的命令行本身绝不含完整成功标记字符串
        nonce = uuid.uuid4().hex[:8].upper()
        part_a = f"__V2CAP_{nonce[:4]}"
        part_b = f"{nonce[4:]}_RC__"
        expected_rc_prefix = f"{part_a}{part_b}="

        shell_line = (
            f"dmesg -n 4 2>/dev/null; "
            f"mkdir -p -- {shlex.quote(safe_result_root)} && "
            f"cd -- {shlex.quote(safe_board_dir)} && "
            f"{capture_cmd}; "
            f"__v2rc=$?; "
            f"printf '%s%s=%d\\n' {shlex.quote(part_a)} {shlex.quote(part_b)} \"$__v2rc\""
        )

        if log_callback:
            log_callback(
                f"[J3 串口] 连接 {port} ({baudrate} bps)，输出: {remote_output}，"
                f"曝光 {safe_exposure}，限时 {effective_timeout:g}s（含录制与分析）"
            )
            log_callback(f"[J3 串口] 命令: {capture_cmd}")

        logs: list[str] = []
        non_echo_logs: list[str] = []
        recording_saved = False
        saved_path = ""
        recovery_path = ""
        exit_code: int | None = None
        serial_error: str | None = None

        read_timeout = min(0.5, effective_timeout)
        with self._open_serial(port, baudrate, read_timeout) as ser:
            ser.write((shell_line + "\n").encode("utf-8"))
            if hasattr(ser, "flush"):
                ser.flush()
            deadline = time.monotonic() + effective_timeout
            while time.monotonic() < deadline:
                try:
                    raw_line = ser.readline()
                except Exception as exc:
                    serial_error = str(exc)
                    break
                if not raw_line:
                    continue
                line = (
                    raw_line.decode("utf-8", errors="replace").strip()
                    if isinstance(raw_line, (bytes, bytearray))
                    else str(raw_line).strip()
                )
                if not line:
                    continue
                logs.append(line)
                if log_callback:
                    log_callback(f"[J3] {line}")

                # 严格过滤命令回显行（包含发送的 shell 语句片段、printf 或 station.py capture）
                if (
                    shell_line in line
                    or "printf '%s%s=%d" in line
                    or "__v2rc=$?" in line
                    or (part_a in line and part_b in line and expected_rc_prefix not in line)
                    or "station.py capture" in line
                ):
                    continue

                non_echo_logs.append(line)

                # 匹配 v2/station.py 真实输出的 RECORDING_SAVED / CAPTURE_RECOVERY 行
                if line.startswith("RECORDING_SAVED "):
                    recording_saved = True
                    saved_path = line[len("RECORDING_SAVED ") :].strip()
                    continue
                if line.startswith("CAPTURE_RECOVERY "):
                    recovery_path = line[len("CAPTURE_RECOVERY ") :].strip()
                    continue

                # 匹配由板端 printf 拼接后的退出码行（回显绝不可能出现此完整令牌）
                if line.startswith(expected_rc_prefix):
                    rc_str = line[len(expected_rc_prefix) :].strip()
                    if rc_str.isdigit():
                        exit_code = int(rc_str)
                        break

        success = bool(recording_saved and exit_code == 0 and serial_error is None)
        timed_out = bool(exit_code is None and serial_error is None)
        remote_still_running_possible = bool(exit_code is None)

        if serial_error is not None:
            status = "serial_error"
            error_msg = (
                f"J3 串口读取中断（{serial_error}）：录制命令已发送至板端，板端任务可能仍在运行，"
                f"请勿盲目重试同一记录 {remote_output}。"
            )
            self._unconfirmed_captures[remote_output] = {
                "timestamp": time.time(),
                "timeout_s": effective_timeout,
                "command": capture_cmd,
                "recovery_path": recovery_path,
                "reason": "serial_error",
            }
        elif timed_out:
            status = "timeout"
            extra_parts = []
            if recording_saved:
                extra_parts.append(f"已观测到 RECORDING_SAVED ({saved_path})，但尚未收到退出码回执")
            if recovery_path:
                extra_parts.append(f"已观测到恢复目录 CAPTURE_RECOVERY={recovery_path}")
            extra = f"（{'；'.join(extra_parts)}）" if extra_parts else ""
            error_msg = (
                f"J3 串口等待 {effective_timeout:g}s 后超时，未收到板端退出回执{extra}。"
                f"板端可能仍在录制或分析 {remote_output}。"
                f"请先检查板端进程与输出目录状态。"
            )
            self._unconfirmed_captures[remote_output] = {
                "timestamp": time.time(),
                "timeout_s": effective_timeout,
                "command": capture_cmd,
                "recovery_path": recovery_path,
                "reason": "timeout",
            }
        elif success:
            status = "ok"
            error_msg = ""
            self._unconfirmed_captures.pop(remote_output, None)
        else:
            status = "failed"
            self._unconfirmed_captures.pop(remote_output, None)
            if exit_code == 0 and not recording_saved:
                error_msg = "板端命令退出码为 0，但未收到非回显 RECORDING_SAVED 回执。"
            else:
                tail = " | ".join(non_echo_logs[-3:]) if non_echo_logs else ""
                rec_hint = f"；恢复目录: {recovery_path}" if recovery_path else ""
                tail_hint = f"；日志: {tail}" if tail else ""
                error_msg = f"板端录制/分析失败 (exit_code={exit_code}){rec_hint}{tail_hint}"

        if error_msg and log_callback:
            log_callback(f"[J3 串口] {error_msg}")

        return {
            "success": success,
            "status": status,
            "timed_out": timed_out,
            "retry_blocked": False,
            "remote_still_running_possible": remote_still_running_possible,
            "port": port,
            "baudrate": baudrate,
            "board_dir": safe_board_dir,
            "result_root": safe_result_root,
            "remote_output": remote_output,
            "saved_path": saved_path,
            "recovery_path": recovery_path,
            "command": capture_cmd,
            "device": safe_device,
            "seconds": sec,
            "exposure": safe_exposure,
            "timeout_s": effective_timeout,
            "recording_saved_marker": recording_saved,
            "exit_code": exit_code,
            "logs": logs,
            "error": error_msg,
        }


class J4AdbController:
    """J4 ADB 预检、部署、录制、取回与严格核验控制器。"""

    def __init__(
        self,
        adb_executable: str = "adb",
        runner: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None,
    ) -> None:
        bundled = find_app_root() / "platform-tools" / "adb.exe"
        self.adb_executable = str(bundled) if adb_executable == "adb" and runner is None and bundled.is_file() else adb_executable
        self._runner = runner
        self._unconfirmed_captures: dict[str, dict[str, Any]] = {}
        self.last_timeout_s: float | None = None

    def clear_unconfirmed_capture(self, remote_output: str | None = None) -> None:
        if remote_output is None:
            self._unconfirmed_captures.clear()
        else:
            self._unconfirmed_captures.pop(str(remote_output), None)

    def get_unconfirmed_captures(self) -> dict[str, dict[str, Any]]:
        return dict(self._unconfirmed_captures)

    def _run_adb(
        self,
        args: list[str],
        serial: str | None = None,
        timeout_s: float = 120.0,
    ) -> subprocess.CompletedProcess[str]:
        effective_timeout = _validate_timeout_s(timeout_s)
        self.last_timeout_s = effective_timeout
        cmd = [self.adb_executable]
        if serial and serial.strip():
            s = serial.strip()
            if not re.match(r"^[A-Za-z0-9.:_-]+$", s):
                raise ValueError(f"非法 ADB 设备序列号: {serial!r}")
            cmd.extend(["-s", s])
        cmd.extend(args)
        if self._runner is not None:
            return self._runner(cmd)
        try:
            return subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=effective_timeout,
                shell=False,
            )
        except FileNotFoundError as exc:
            return subprocess.CompletedProcess(
                cmd, returncode=127, stdout="", stderr=f"未找到 adb 可执行程序: {exc}"
            )

    def list_devices(self) -> list[dict[str, str]]:
        try:
            proc = self._run_adb(["devices", "-l"], timeout_s=15.0)
        except subprocess.TimeoutExpired:
            return []
        if proc.returncode != 0:
            return []
        devices: list[dict[str, str]] = []
        for line in (proc.stdout or "").splitlines()[1:]:
            line = line.strip()
            if not line or line.startswith("*"):
                continue
            parts = line.split()
            if len(parts) >= 2:
                devices.append(
                    {
                        "serial": parts[0],
                        "state": parts[1],
                        "detail": " ".join(parts[2:]),
                    }
                )
        return devices

    def inspect_board_target(
        self,
        board_dir: str = DEFAULT_BOARD_ROOT,
        adb_serial: str | None = None,
        timeout_s: float = DEFAULT_ADB_QUICK_TIMEOUT_S,
    ) -> dict[str, Any]:
        """只读检查板端部署目标路径类型（missing / symlink / real_dir / other_file），绝不修改板端。"""
        safe_board_dir = validate_board_path(board_dir, must_be_v2_isolated=True)
        q_dst = shlex.quote(safe_board_dir)
        probe_cmd = (
            f"if [ -L {q_dst} ]; then echo TARGET_SYMLINK; readlink -- {q_dst} 2>/dev/null || true; "
            f"elif [ -d {q_dst} ]; then echo TARGET_REAL_DIR; "
            f"elif [ -e {q_dst} ]; then echo TARGET_OTHER_FILE; "
            f"else echo TARGET_MISSING; fi"
        )
        try:
            proc = self._run_adb(["shell", probe_cmd], serial=adb_serial, timeout_s=timeout_s)
        except subprocess.TimeoutExpired as exc:
            return {
                "board_dir": safe_board_dir,
                "kind": "unknown",
                "symlink_target": "",
                "returncode": None,
                "timed_out": True,
                "stdout": _coerce_text(exc.output),
                "stderr": _coerce_text(exc.stderr),
                "error": f"检查板端目录 {safe_board_dir} 状态超时 ({timeout_s:g}s)",
            }

        lines = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()]
        kind = "unknown"
        symlink_target = ""
        for idx, ln in enumerate(lines):
            if ln == "TARGET_SYMLINK":
                kind = "symlink"
                if idx + 1 < len(lines):
                    symlink_target = lines[idx + 1]
                break
            if ln == "TARGET_REAL_DIR":
                kind = "real_dir"
                break
            if ln == "TARGET_OTHER_FILE":
                kind = "other_file"
                break
            if ln == "TARGET_MISSING":
                kind = "missing"
                break

        err = ""
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or f"returncode={proc.returncode}").strip()
        return {
            "board_dir": safe_board_dir,
            "kind": kind,
            "symlink_target": symlink_target,
            "returncode": proc.returncode,
            "timed_out": False,
            "stdout": proc.stdout,
            "stderr": proc.stderr,
            "error": err,
        }

    def run_board_preflight(
        self,
        board_dir: str = DEFAULT_BOARD_ROOT,
        camera_device: str = DEFAULT_CAMERA_DEVICE,
        adb_serial: str | None = None,
        timeout_s: float = DEFAULT_ADB_PREFLIGHT_TIMEOUT_S,
        log_callback: Callable[[str], None] | None = None,
        fast: bool = False,
    ) -> dict[str, Any]:
        """执行板端只读预检（检查目录状态并运行 board_setup.py preflight）；绝不自动烧录位流或覆盖目录。"""
        safe_board_dir = validate_board_path(board_dir, must_be_v2_isolated=True)
        safe_device = validate_device_path(camera_device)
        effective_timeout = _validate_timeout_s(timeout_s)
        preflight_cmd = build_board_preflight_command(
            device=safe_device,
            python_cmd="python3",
            setup_script="board_setup.py",
            fast=fast,
        )

        if log_callback:
            log_callback(
                f"[J4 预检] 仅执行只读检查与 {preflight_cmd}（绝不自动烧录 FPGA 位流、绝不覆盖目录）"
            )

        target_info = self.inspect_board_target(safe_board_dir, adb_serial=adb_serial)
        if target_info.get("timed_out") or target_info.get("returncode") != 0:
            err = target_info.get("error") or "无法连接板端查询目标目录状态"
            if log_callback:
                log_callback(f"[J4 预检] 目标检查失败: {err}")
            return {
                "success": False,
                "status": "timeout" if target_info.get("timed_out") else "failed",
                "timed_out": bool(target_info.get("timed_out")),
                "timeout_s": effective_timeout,
                "board_dir": safe_board_dir,
                "camera_device": safe_device,
                "target_info": target_info,
                "command": preflight_cmd,
                "preflight": None,
                "returncode": target_info.get("returncode"),
                "stdout": target_info.get("stdout", ""),
                "stderr": target_info.get("stderr", ""),
                "error": err,
                "auto_flash": False,
                "auto_overwrite": False,
            }

        if target_info["kind"] == "missing":
            err = f"板端路径 {safe_board_dir} 尚未部署，无法运行 board_setup.py preflight（未执行自动烧录或覆盖）。"
            if log_callback:
                log_callback(f"[J4 预检] {err}")
            return {
                "success": False,
                "status": "not_deployed",
                "timed_out": False,
                "timeout_s": effective_timeout,
                "board_dir": safe_board_dir,
                "camera_device": safe_device,
                "target_info": target_info,
                "command": preflight_cmd,
                "preflight": None,
                "returncode": None,
                "stdout": "",
                "stderr": "",
                "error": err,
                "auto_flash": False,
                "auto_overwrite": False,
            }

        if target_info["kind"] == "real_dir" and log_callback:
            log_callback(
                f"[J4 预检] 提示：{safe_board_dir} 当前为既有真实目录（非符号链接），部署前需确认保留迁移。"
            )

        shell_cmd = f"cd -- {shlex.quote(safe_board_dir)} && {preflight_cmd}"
        try:
            proc = self._run_adb(["shell", shell_cmd], serial=adb_serial, timeout_s=effective_timeout)
        except subprocess.TimeoutExpired as exc:
            err = f"板端预检超时 ({effective_timeout:g}s)，未执行自动烧录或覆盖。"
            if log_callback:
                log_callback(f"[J4 预检] {err}")
            return {
                "success": False,
                "status": "timeout",
                "timed_out": True,
                "timeout_s": effective_timeout,
                "board_dir": safe_board_dir,
                "camera_device": safe_device,
                "target_info": target_info,
                "command": preflight_cmd,
                "preflight": None,
                "returncode": None,
                "stdout": _coerce_text(exc.output),
                "stderr": _coerce_text(exc.stderr),
                "error": err,
                "auto_flash": False,
                "auto_overwrite": False,
            }

        parsed = _parse_json_from_output(proc.stdout or "")
        ok = bool(proc.returncode == 0 and parsed is not None)
        if ok:
            err = ""
            if log_callback:
                log_callback(
                    f"[J4 预检] 通过：files={parsed.get('files')}, camera={parsed.get('camera_node')}, "
                    f"test_input={parsed.get('test_input')}, camera_capture_tested={parsed.get('camera_capture_tested')}"
                )
        else:
            err = (
                (proc.stderr or proc.stdout or f"returncode={proc.returncode}").strip()
                if proc.returncode != 0
                else "board_setup.py preflight 退出码为 0 但未输出有效 JSON 预检回执"
            )
            if log_callback:
                log_callback(f"[J4 预检] 未通过: {err}")

        return {
            "success": ok,
            "status": "ok" if ok else "failed",
            "timed_out": False,
            "timeout_s": effective_timeout,
            "board_dir": safe_board_dir,
            "camera_device": safe_device,
            "target_info": target_info,
            "command": preflight_cmd,
            "preflight": parsed,
            "returncode": proc.returncode,
            "stdout": proc.stdout,
            "stderr": proc.stderr,
            "error": err,
            "auto_flash": False,
            "auto_overwrite": False,
        }

    def deploy_board_zip(
        self,
        zip_path: str | Path,
        board_dir: str = DEFAULT_BOARD_ROOT,
        adb_serial: str | None = None,
        camera_device: str = DEFAULT_CAMERA_DEVICE,
        app_root: Path | None = None,
        existing_dir_policy: str = "abort",
        log_callback: Callable[[str], None] | None = None,
    ) -> dict[str, Any]:
        """部署 Codex 生成的 board.zip 至独立目录：
        检查既有真实目录（默认提前告知并保留中止；显式传入 existing_dir_policy='backup' 时验证新包后完整迁移保留原目录）->
        本地核验 payload.json -> 推送 -> 核验远端 zip 哈希 -> 解压 -> chmod +x native/capture -> 执行 verify.py -> 原子激活。
        """
        if existing_dir_policy not in ("abort", "backup"):
            raise ValueError(f"不支持的 existing_dir_policy: {existing_dir_policy!r}（仅支持 'abort' 或 'backup'）")

        safe_board_dir = validate_board_path(board_dir, must_be_v2_isolated=True)
        safe_device = validate_device_path(camera_device)
        zip_report = verify_board_zip(zip_path, app_root=app_root)
        if not zip_report.valid:
            raise ValueError(f"board.zip 本地核验失败: {'; '.join(zip_report.errors)}")

        if log_callback:
            log_callback(
                f"[J4 部署] 本地 board.zip 核验通过 (SHA-256={zip_report.zip_sha256[:16]}..., "
                f"payload 文件={zip_report.verified_payload_files})"
            )

        steps: list[dict[str, Any]] = []

        # 0. 部署前先只读检查目标路径，若为既存真实目录须提前告知并保留
        target_info = self.inspect_board_target(safe_board_dir, adb_serial=adb_serial)
        steps.append(
            {
                "step": "inspect_target",
                "returncode": target_info.get("returncode"),
                "kind": target_info.get("kind"),
                "symlink_target": target_info.get("symlink_target", ""),
                "timed_out": target_info.get("timed_out", False),
                "stderr": target_info.get("stderr", ""),
            }
        )
        if target_info.get("timed_out") or target_info.get("returncode") != 0:
            return {
                "success": False,
                "stage": "inspect_target",
                "timed_out": bool(target_info.get("timed_out")),
                "error": target_info.get("error") or "检查板端部署目标路径失败",
                "target_info": target_info,
                "zip_report": zip_report.to_dict(),
                "steps": steps,
            }
        if target_info["kind"] == "other_file":
            err = f"部署中止：板端路径 {safe_board_dir} 已存在普通文件（非目录或符号链接），拒绝覆盖。"
            if log_callback:
                log_callback(f"[J4 部署] {err}")
            return {
                "success": False,
                "stage": "target_unexpected_file",
                "existing_target_kind": "other_file",
                "error": err,
                "target_info": target_info,
                "zip_report": zip_report.to_dict(),
                "steps": steps,
            }

        backup_parent = f"{safe_board_dir}.backups"
        planned_backup_dir = f"{backup_parent}/{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}"
        if target_info["kind"] == "real_dir":
            if existing_dir_policy == "abort":
                err = (
                    f"部署前检查发现 {safe_board_dir} 已存在真实目录（非符号链接），"
                    f"原目录已完整保留未作改动；原子符号链接切换无法直接覆盖真实目录。"
                    f"如需继续，请确认将其迁移保留至独立备份目录（如 {planned_backup_dir}）后再激活新版本。"
                )
                if log_callback:
                    log_callback(f"[J4 部署] {err}")
                return {
                    "success": False,
                    "stage": "target_real_dir_exists",
                    "requires_confirmation": True,
                    "existing_target_kind": "real_dir",
                    "existing_dir_preserved": True,
                    "board_dir": safe_board_dir,
                    "suggested_backup_dir": planned_backup_dir,
                    "error": err,
                    "target_info": target_info,
                    "zip_report": zip_report.to_dict(),
                    "steps": steps,
                }
            if log_callback:
                log_callback(
                    f"[J4 部署] 检测到 {safe_board_dir} 为既有真实目录；新包核验通过后将完整迁移保留至 "
                    f"{planned_backup_dir}，不删除原有内容。"
                )

        revision = f"{safe_board_dir}.releases/{uuid.uuid4().hex}"
        remote_zip = f"{revision}/board.zip"
        q_dir = shlex.quote(revision)
        q_zip = shlex.quote(remote_zip)

        def _timeout_result(stage: str, exc: subprocess.TimeoutExpired, step_timeout: float) -> dict[str, Any]:
            err = f"J4 部署在阶段 {stage} 超时 ({step_timeout:g}s)；原 {safe_board_dir} 未被覆盖。"
            steps.append(
                {
                    "step": stage,
                    "returncode": None,
                    "timed_out": True,
                    "stdout": _coerce_text(exc.output),
                    "stderr": _coerce_text(exc.stderr),
                }
            )
            return {
                "success": False,
                "stage": stage,
                "timed_out": True,
                "error": err,
                "target_info": target_info,
                "zip_report": zip_report.to_dict(),
                "steps": steps,
            }

        # 1. 创建隔离目录
        try:
            p_mkdir = self._run_adb(
                ["shell", f"mkdir -p -- {q_dir}"],
                serial=adb_serial,
                timeout_s=DEFAULT_ADB_QUICK_TIMEOUT_S,
            )
        except subprocess.TimeoutExpired as exc:
            return _timeout_result("mkdir", exc, DEFAULT_ADB_QUICK_TIMEOUT_S)
        steps.append({"step": "mkdir", "returncode": p_mkdir.returncode, "stdout": p_mkdir.stdout, "stderr": p_mkdir.stderr})
        if p_mkdir.returncode != 0:
            return {"success": False, "stage": "mkdir", "target_info": target_info, "zip_report": zip_report.to_dict(), "steps": steps}

        # 2. 推送 board.zip
        try:
            p_push = self._run_adb(
                ["push", str(zip_path), remote_zip],
                serial=adb_serial,
                timeout_s=DEFAULT_ADB_TRANSFER_TIMEOUT_S,
            )
        except subprocess.TimeoutExpired as exc:
            return _timeout_result("push", exc, DEFAULT_ADB_TRANSFER_TIMEOUT_S)
        steps.append({"step": "push", "returncode": p_push.returncode, "stdout": p_push.stdout, "stderr": p_push.stderr})
        if p_push.returncode != 0:
            return {"success": False, "stage": "push", "target_info": target_info, "zip_report": zip_report.to_dict(), "steps": steps}

        # 3. 核验远端 board.zip SHA-256 与本地完全一致
        try:
            p_sha = self._run_adb(
                ["shell", f"sha256sum -- {q_zip}"],
                serial=adb_serial,
                timeout_s=60.0,
            )
        except subprocess.TimeoutExpired as exc:
            return _timeout_result("remote_zip_sha256", exc, 60.0)
        steps.append({"step": "remote_zip_sha256", "returncode": p_sha.returncode, "stdout": p_sha.stdout, "stderr": p_sha.stderr})
        if p_sha.returncode != 0:
            return {"success": False, "stage": "remote_zip_sha256", "target_info": target_info, "zip_report": zip_report.to_dict(), "steps": steps}
        try:
            remote_zip_sha = _parse_sha256sum_output(p_sha.stdout or "")
        except ValueError as exc:
            return {
                "success": False,
                "stage": "remote_zip_sha256",
                "error": str(exc),
                "target_info": target_info,
                "zip_report": zip_report.to_dict(),
                "steps": steps,
            }
        if remote_zip_sha != zip_report.zip_sha256.lower():
            return {
                "success": False,
                "stage": "remote_zip_sha256",
                "error": f"远端 board.zip 哈希不一致: remote={remote_zip_sha}, local={zip_report.zip_sha256}",
                "target_info": target_info,
                "zip_report": zip_report.to_dict(),
                "steps": steps,
            }
        if log_callback:
            log_callback(f"[J4 部署] 远端 board.zip SHA-256 一致: {remote_zip_sha}")

        # 4. 在独立目录解压
        unpack_cmd = f"cd -- {q_dir} && (unzip -o -- board.zip || python3 -m zipfile -e board.zip .)"
        try:
            p_unpack = self._run_adb(
                ["shell", unpack_cmd],
                serial=adb_serial,
                timeout_s=DEFAULT_ADB_TRANSFER_TIMEOUT_S,
            )
        except subprocess.TimeoutExpired as exc:
            return _timeout_result("unpack", exc, DEFAULT_ADB_TRANSFER_TIMEOUT_S)
        steps.append({"step": "unpack", "returncode": p_unpack.returncode, "stdout": p_unpack.stdout, "stderr": p_unpack.stderr})
        if p_unpack.returncode != 0:
            return {"success": False, "stage": "unpack", "target_info": target_info, "zip_report": zip_report.to_dict(), "steps": steps}

        # 5. chmod +x native/capture
        remote_capture = f"{revision}/native/capture"
        try:
            p_chmod = self._run_adb(
                ["shell", f"chmod +x -- {shlex.quote(remote_capture)}"],
                serial=adb_serial,
                timeout_s=DEFAULT_ADB_QUICK_TIMEOUT_S,
            )
        except subprocess.TimeoutExpired as exc:
            return _timeout_result("chmod_native_capture", exc, DEFAULT_ADB_QUICK_TIMEOUT_S)
        steps.append({"step": "chmod_native_capture", "returncode": p_chmod.returncode, "stdout": p_chmod.stdout, "stderr": p_chmod.stderr})
        if p_chmod.returncode != 0:
            return {"success": False, "stage": "chmod_native_capture", "target_info": target_info, "zip_report": zip_report.to_dict(), "steps": steps}

        # 6. 运行板端 verify.py 核验全部解包文件哈希
        remote_verify = f"{revision}/verify.py"
        try:
            p_verify = self._run_adb(
                ["shell", f"python3 -- {shlex.quote(remote_verify)} {q_dir}"],
                serial=adb_serial,
                timeout_s=DEFAULT_ADB_VERIFY_TIMEOUT_S,
            )
        except subprocess.TimeoutExpired as exc:
            return _timeout_result("remote_verify_py", exc, DEFAULT_ADB_VERIFY_TIMEOUT_S)
        steps.append({"step": "remote_verify_py", "returncode": p_verify.returncode, "stdout": p_verify.stdout, "stderr": p_verify.stderr})
        if p_verify.returncode != 0 or "PAYLOAD_VERIFIED" not in (p_verify.stdout or ""):
            return {
                "success": False,
                "stage": "remote_verify_py",
                "error": f"板端 verify.py 校验失败: {(p_verify.stderr or p_verify.stdout or '').strip()}",
                "target_info": target_info,
                "zip_report": zip_report.to_dict(),
                "steps": steps,
            }

        # 7. 原子激活；仅在用户确认 backup 策略且目标为真实目录时，先迁移保留原目录再建立符号链接（失败自动回滚）
        preserved_backup_dir: str | None = None
        if existing_dir_policy == "backup" and target_info["kind"] == "real_dir":
            activate_code = (
                "import os,sys; src,dst,bak_parent,bak=sys.argv[1:5]; tmp=src+'.link'; "
                "os.path.lexists(tmp) and os.unlink(tmp); os.symlink(src,tmp); "
                "assert os.path.isdir(dst) and not os.path.islink(dst), 'target_changed'; "
                "os.makedirs(bak_parent,exist_ok=True); "
                "assert not os.path.exists(bak), 'backup_exists'; "
                "os.rename(dst,bak); "
                "exec('try:\\n os.replace(tmp,dst)\\nexcept Exception:\\n os.rename(bak,dst)\\n raise'); "
                "print('BACKUP_PRESERVED', bak)"
            )
            activate_cmd = (
                f"python3 -c {shlex.quote(activate_code)} {q_dir} {shlex.quote(safe_board_dir)} "
                f"{shlex.quote(backup_parent)} {shlex.quote(planned_backup_dir)}"
            )
        else:
            activate_code = (
                "import os,sys; src,dst=sys.argv[1:]; tmp=src+'.link'; "
                "os.path.lexists(tmp) and os.unlink(tmp); "
                "os.symlink(src,tmp); os.replace(tmp,dst)"
            )
            activate_cmd = f"python3 -c {shlex.quote(activate_code)} {q_dir} {shlex.quote(safe_board_dir)}"

        try:
            activated = self._run_adb(
                ["shell", activate_cmd],
                serial=adb_serial,
                timeout_s=DEFAULT_ADB_QUICK_TIMEOUT_S,
            )
        except subprocess.TimeoutExpired as exc:
            return _timeout_result("activate", exc, DEFAULT_ADB_QUICK_TIMEOUT_S)
        steps.append(
            {
                "step": "activate",
                "returncode": activated.returncode,
                "stdout": activated.stdout,
                "stderr": activated.stderr,
            }
        )
        if activated.returncode:
            return {
                "success": False,
                "stage": "activate",
                "error": f"原子激活 {safe_board_dir} 失败: {(activated.stderr or activated.stdout or f'returncode={activated.returncode}').strip()}",
                "target_info": target_info,
                "zip_report": zip_report.to_dict(),
                "steps": steps,
            }
        if existing_dir_policy == "backup" and target_info["kind"] == "real_dir":
            act_lines = [ln.strip() for ln in (activated.stdout or "").splitlines()]
            preserved_backup_dir = _extract_marker_value(act_lines, "BACKUP_PRESERVED ") or planned_backup_dir

        # 8. 检查相机节点（仅记录状态，不修改系统）
        try:
            p_cam = self._run_adb(
                ["shell", f"test -e {shlex.quote(safe_device)} && echo CAMERA_OK || echo CAMERA_MISSING"],
                serial=adb_serial,
                timeout_s=DEFAULT_ADB_QUICK_TIMEOUT_S,
            )
            cam_ready = "CAMERA_OK" in (p_cam.stdout or "")
            steps.append({"step": "check_camera", "returncode": p_cam.returncode, "stdout": p_cam.stdout, "camera_ready": cam_ready})
        except subprocess.TimeoutExpired as exc:
            cam_ready = False
            steps.append(
                {
                    "step": "check_camera",
                    "returncode": None,
                    "timed_out": True,
                    "stdout": _coerce_text(exc.output),
                    "stderr": _coerce_text(exc.stderr),
                    "camera_ready": False,
                }
            )

        if log_callback:
            bak_note = f"，原真实目录已保留至 {preserved_backup_dir}" if preserved_backup_dir else ""
            log_callback(
                f"[J4 部署] 完成：{safe_board_dir}/verify.py 校验通过，native/capture 已赋权{bak_note}，"
                f"{safe_device}={'就绪' if cam_ready else '未检出'}"
            )
        return {
            "success": True,
            "board_dir": safe_board_dir,
            "remote_zip_sha256": remote_zip_sha,
            "remote_station_py": f"{safe_board_dir.rstrip('/')}/station.py",
            "camera_device": safe_device,
            "camera_ready": cam_ready,
            "target_info": target_info,
            "backup_dir": preserved_backup_dir,
            "existing_dir_preserved": bool(preserved_backup_dir),
            "zip_report": zip_report.to_dict(),
            "steps": steps,
        }

    def run_adb_capture(
        self,
        board_dir: str = DEFAULT_BOARD_ROOT,
        result_root: str = DEFAULT_RESULT_ROOT,
        case_name: str = "serve_new",
        device: str = DEFAULT_CAMERA_DEVICE,
        seconds: float | int = DEFAULT_RECORD_SECONDS,
        exposure: str | int = "auto",
        adb_serial: str | None = None,
        timeout_s: float | None = None,
        allow_unconfirmed_retry: bool = False,
        log_callback: Callable[[str], None] | None = None,
        fast: bool = False,
    ) -> dict[str, Any]:
        safe_board_dir = validate_board_path(board_dir, must_be_v2_isolated=True)
        safe_result_root = validate_board_path(result_root, must_be_v2_isolated=True)
        safe_case_name = validate_case_name(case_name)
        safe_device = validate_device_path(device)
        safe_exposure = validate_exposure(exposure)
        sec = float(seconds)
        if not math.isfinite(sec) or not (0 < sec <= 3600):
            raise ValueError("录制时长 seconds 必须在 (0, 3600] 范围内")
        effective_timeout = (
            estimate_capture_timeout_s(sec) if timeout_s is None else _validate_timeout_s(timeout_s)
        )

        remote_output = f"{safe_result_root.rstrip('/')}/{safe_case_name}"
        capture_cmd = build_board_capture_command(
            device=safe_device,
            seconds=sec,
            output_dir=remote_output,
            exposure=safe_exposure,
            python_cmd="python3",
            station_script="station.py",
            fast=fast,
        )

        if not allow_unconfirmed_retry and remote_output in self._unconfirmed_captures:
            prev = self._unconfirmed_captures[remote_output]
            err = (
                f"已阻止盲目重试：上一次指向 {remote_output} 的 J4 ADB 任务"
                f"（限时 {prev.get('timeout_s', effective_timeout):g}s）超时且未收到板端退出回执，"
                f"板端可能仍在录制或分析，设备为 {safe_device}。"
                f"请先确认板端任务已结束，或更换新的记录名后再执行。"
            )
            if log_callback:
                log_callback(f"[J4 ADB] {err}")
            return {
                "success": False,
                "status": "blocked_unconfirmed_inflight",
                "timed_out": False,
                "retry_blocked": True,
                "remote_still_running_possible": True,
                "returncode": None,
                "remote_exit_code": None,
                "remote_output": remote_output,
                "saved_path": "",
                "recovery_path": str(prev.get("recovery_path", "")),
                "command": capture_cmd,
                "device": safe_device,
                "seconds": sec,
                "exposure": safe_exposure,
                "timeout_s": effective_timeout,
                "stdout": "",
                "stderr": "",
                "recording_saved_marker": False,
                "error": err,
            }

        nonce = uuid.uuid4().hex[:8].upper()
        rc_prefix = f"__V2ADB_{nonce}_RC__="
        shell_cmd = (
            f"dmesg -n 4 2>/dev/null; "
            f"mkdir -p -- {shlex.quote(safe_result_root)} && "
            f"cd -- {shlex.quote(safe_board_dir)} && "
            f"{capture_cmd}; "
            f"__v2rc=$?; "
            f"printf '%s%d\\n' {shlex.quote(rc_prefix)} \"$__v2rc\"; "
            f"exit \"$__v2rc\""
        )
        if log_callback:
            log_callback(
                f"[J4 ADB] {capture_cmd}（限时 {effective_timeout:g}s，含录制与分析）"
            )

        try:
            proc = self._run_adb(["shell", shell_cmd], serial=adb_serial, timeout_s=effective_timeout)
        except subprocess.TimeoutExpired as exc:
            partial_out = _coerce_text(exc.output)
            partial_err = _coerce_text(exc.stderr)
            out_lines = [ln.strip() for ln in partial_out.splitlines()]
            err_lines = [ln.strip() for ln in partial_err.splitlines()]
            saved_path = _extract_marker_value(out_lines, "RECORDING_SAVED ")
            recovery_path = _extract_marker_value(err_lines + out_lines, "CAPTURE_RECOVERY ")
            extra_parts = []
            if saved_path:
                extra_parts.append(f"已观测到 RECORDING_SAVED ({saved_path}) 但命令尚未退出")
            if recovery_path:
                extra_parts.append(f"已观测到恢复目录 CAPTURE_RECOVERY={recovery_path}")
            extra = f"（{'；'.join(extra_parts)}）" if extra_parts else ""
            err = (
                f"J4 ADB 等待 {effective_timeout:g}s 后超时，未收到板端退出回执{extra}。"
                f"板端可能仍在录制或分析 {remote_output}。"
                f"请先核查板端进程与结果目录状态。"
            )
            self._unconfirmed_captures[remote_output] = {
                "timestamp": time.time(),
                "timeout_s": effective_timeout,
                "command": capture_cmd,
                "recovery_path": recovery_path,
                "reason": "timeout",
            }
            if log_callback:
                log_callback(f"[J4 ADB] {err}")
            return {
                "success": False,
                "status": "timeout",
                "timed_out": True,
                "retry_blocked": False,
                "remote_still_running_possible": True,
                "returncode": None,
                "remote_exit_code": None,
                "remote_output": remote_output,
                "saved_path": saved_path,
                "recovery_path": recovery_path,
                "command": capture_cmd,
                "device": safe_device,
                "seconds": sec,
                "exposure": safe_exposure,
                "timeout_s": effective_timeout,
                "stdout": partial_out,
                "stderr": partial_err,
                "recording_saved_marker": bool(saved_path),
                "error": err,
            }

        stdout_text = proc.stdout or ""
        stderr_text = proc.stderr or ""
        stdout_lines = [ln.strip() for ln in stdout_text.splitlines()]
        stderr_lines = [ln.strip() for ln in stderr_text.splitlines()]

        saved_path = _extract_marker_value(stdout_lines, "RECORDING_SAVED ")
        saved = bool(saved_path)
        recovery_path = _extract_marker_value(stderr_lines + stdout_lines, "CAPTURE_RECOVERY ")
        remote_exit_code: int | None = None
        for ln in stdout_lines:
            if ln.startswith(rc_prefix):
                rc_str = ln[len(rc_prefix) :].strip()
                if rc_str.isdigit():
                    remote_exit_code = int(rc_str)

        effective_rc = remote_exit_code if remote_exit_code is not None else proc.returncode
        success = bool(proc.returncode == 0 and effective_rc == 0 and saved)
        self._unconfirmed_captures.pop(remote_output, None)

        if success:
            status = "ok"
            error_msg = ""
        else:
            status = "failed"
            if proc.returncode == 0 and effective_rc == 0 and not saved:
                error_msg = "板端命令退出码为 0，但未输出 RECORDING_SAVED 回执。"
            else:
                detail = (stderr_text or stdout_text).strip()
                rec_hint = f"；恢复目录: {recovery_path}" if recovery_path else ""
                detail_hint = f"；输出: {detail}" if detail else ""
                error_msg = f"J4 ADB 板端录制/分析失败 (returncode={effective_rc}){rec_hint}{detail_hint}"
            if log_callback:
                log_callback(f"[J4 ADB] {error_msg}")

        return {
            "success": success,
            "status": status,
            "timed_out": False,
            "retry_blocked": False,
            "remote_still_running_possible": False,
            "returncode": effective_rc,
            "remote_exit_code": remote_exit_code,
            "remote_output": remote_output,
            "saved_path": saved_path,
            "recovery_path": recovery_path,
            "command": capture_cmd,
            "device": safe_device,
            "seconds": sec,
            "exposure": safe_exposure,
            "timeout_s": effective_timeout,
            "stdout": stdout_text,
            "stderr": stderr_text,
            "recording_saved_marker": saved,
            "error": error_msg,
        }

    def run_adb_replay(
        self,
        input_path: str,
        board_dir: str = DEFAULT_BOARD_ROOT,
        result_root: str = DEFAULT_RESULT_ROOT,
        case_name: str = "serve_replay",
        adb_serial: str | None = None,
        log_callback: Callable[[str], None] | None = None,
    ) -> str:
        """Run the AFH03 CPU-mask pipeline on an existing board recording."""
        safe_input = validate_board_path(input_path, must_be_v2_isolated=False)
        safe_board = validate_board_path(board_dir)
        safe_results = validate_board_path(result_root)
        remote_output = f"{safe_results}/{validate_case_name(case_name)}"
        if remote_output in self._unconfirmed_captures:
            raise RuntimeError(f"请先核查上一次板端任务和目录状态 {remote_output}")
        command = shlex.join((*BOARD_FAST_ENV, "python3", "station.py", "analyze", "--input", safe_input,
                              "--output", remote_output, "--backend", "rknn", *BOARD_FAST_ARGS,
                              "--timing-json", f"{remote_output}/timing.json"))
        shell_cmd = f"cd -- {shlex.quote(safe_board)} && {command}"
        if log_callback:
            log_callback(f"[J4] {command}")
        try:
            proc = self._run_adb(["shell", shell_cmd], serial=adb_serial,
                                 timeout_s=DEFAULT_ADB_TRANSFER_TIMEOUT_S)
        except subprocess.TimeoutExpired as exc:
            self._unconfirmed_captures[remote_output] = {"reason": "timeout", "command": command}
            raise RuntimeError(f"J4 等待分析回执超时，请核查板端目录 {remote_output}") from exc
        saved = _extract_marker_value((proc.stdout or "").splitlines(), "RECORDING_SAVED ")
        if proc.returncode != 0 or saved != remote_output:
            raise RuntimeError((proc.stderr or proc.stdout or "板端分析未返回完成回执").strip())
        return remote_output

    def pull_and_verify_case(
        self,
        remote_case_dir: str,
        local_parent_dir: str | Path,
        case_name: str | None = None,
        adb_serial: str | None = None,
        log_callback: Callable[[str], None] | None = None,
    ) -> dict[str, Any]:
        """J4 取回与原子发布：
        1) 获取远端 case.json SHA-256；
        2) 拉取到隐藏临时 staging 目录；
        3) 核验本机与远端 case.json 哈希一致、各行 file/sha256 及 motion.*.sha256；
        4) 全部通过后原子重命名发布到新目录（绝不覆盖旧数据）。
        """
        safe_remote_dir = validate_board_path(remote_case_dir, must_be_v2_isolated=True)
        inferred_name = validate_case_name(case_name or Path(safe_remote_dir.rstrip("/")).name)
        parent = Path(local_parent_dir).resolve()
        parent.mkdir(parents=True, exist_ok=True)

        # 1. 查询远端 case.json SHA-256
        remote_case_json = f"{safe_remote_dir.rstrip('/')}/case.json"
        try:
            p_rsha = self._run_adb(
                ["shell", f"sha256sum -- {shlex.quote(remote_case_json)}"],
                serial=adb_serial,
                timeout_s=60.0,
            )
        except subprocess.TimeoutExpired as exc:
            return {
                "success": False,
                "stage": "remote_case_sha256",
                "timed_out": True,
                "error": f"获取远端 case.json 哈希超时 (60s): {_coerce_text(exc.stderr).strip()}",
            }
        if p_rsha.returncode != 0:
            return {
                "success": False,
                "stage": "remote_case_sha256",
                "error": f"获取远端 case.json 哈希失败: {(p_rsha.stderr or p_rsha.stdout or '').strip()}",
            }
        try:
            remote_sha = _parse_sha256sum_output(p_rsha.stdout or "")
        except ValueError as exc:
            return {"success": False, "stage": "remote_case_sha256", "error": str(exc)}

        if log_callback:
            log_callback(f"[J4 取回] 远端 case.json SHA-256={remote_sha}")

        # 2. 拉取至隐藏临时 staging 目录
        staging_root = parent / f".staging_{inferred_name}_{uuid.uuid4().hex[:8]}"
        staging_root.mkdir(parents=True, exist_ok=False)
        try:
            try:
                p_pull = self._run_adb(
                    ["pull", safe_remote_dir, str(staging_root)],
                    serial=adb_serial,
                    timeout_s=DEFAULT_ADB_TRANSFER_TIMEOUT_S,
                )
            except subprocess.TimeoutExpired as exc:
                shutil.rmtree(staging_root, ignore_errors=True)
                return {
                    "success": False,
                    "stage": "adb_pull",
                    "timed_out": True,
                    "stdout": _coerce_text(exc.output),
                    "stderr": _coerce_text(exc.stderr),
                    "error": f"J4 ADB 拉取超时 ({DEFAULT_ADB_TRANSFER_TIMEOUT_S:g}s)，已清理临时目录。",
                }
            if p_pull.returncode != 0:
                shutil.rmtree(staging_root, ignore_errors=True)
                return {
                    "success": False,
                    "stage": "adb_pull",
                    "returncode": p_pull.returncode,
                    "stdout": p_pull.stdout,
                    "stderr": p_pull.stderr,
                }

            # 定位 case.json 所在目录（兼容 adb pull 直接写入或嵌套一层同名子目录）
            staged_case_dir = staging_root
            if not (staged_case_dir / "case.json").is_file():
                nested = staging_root / Path(safe_remote_dir.rstrip("/")).name
                if (nested / "case.json").is_file():
                    staged_case_dir = nested

            # 3. 严格核验远端/本机 case.json 哈希、各行 sha256 与 motion.*.sha256
            validation: CaseValidationReport = validate_case_dir(
                staged_case_dir,
                strict_files=True,
                require_row_sha256=True,
                expected_case_sha256=remote_sha,
            )
            if validation.replay_only:
                validation.valid = False
                validation.schema_errors.append("板端新记录需要完整的采集帧及哈希。")
            if not validation.valid:
                shutil.rmtree(staging_root, ignore_errors=True)
                return {
                    "success": False,
                    "stage": "verify_pulled_case",
                    "remote_case_sha256": remote_sha,
                    "validation": validation.to_dict(),
                }

            # 4. 原子发布至不覆盖旧数据的最终目录
            final_dir = _allocate_non_overwriting_destination(parent, inferred_name)
            staged_case_dir.rename(final_dir)
            if staging_root.exists() and staging_root != final_dir:
                shutil.rmtree(staging_root, ignore_errors=True)

            if log_callback:
                log_callback(
                    f"[J4 取回] 校验通过并原子发布至 {final_dir} "
                    f"(pairs={validation.total_pairs}, frames={validation.verified_frame_files}, "
                    f"masks={validation.verified_motion_files})"
                )

            final_validation = validate_case_dir(
                final_dir,
                strict_files=True,
                require_row_sha256=True,
                expected_case_sha256=remote_sha,
            )
            return {
                "success": True,
                "stage": "published",
                "remote_case_dir": safe_remote_dir,
                "remote_case_sha256": remote_sha,
                "local_case_dir": str(final_dir),
                "validation": final_validation.to_dict(),
            }
        except Exception:
            shutil.rmtree(staging_root, ignore_errors=True)
            raise
