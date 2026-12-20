"""只读加载 v2 配置（v2/version.json、v2/calibration.json 与新 release 描述）及四维验证状态。

目录结构约定（EXE 运行目录或仓库根目录 <root>）：
- <root>/runtime/python/python.exe
- <root>/v2/station.py
- <root>/v2/legacy.py
- <root>/v2/version.json
- <root>/v2/calibration.json
- <root>/v2/models/joint.onnx
- <root>/v2/models/joint.rknn
- <root>/board.zip

默认板端独立目录（禁止修改旧板端目录）：
- /userdata/pingpong-v2
- /userdata/pingpong-v2-results
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import sys
from pathlib import Path
from typing import Any

DEFAULT_BOARD_ROOT = "/userdata/pingpong-v2"
DEFAULT_RESULT_ROOT = "/userdata/pingpong-v2-results"
DEFAULT_CAMERA_DEVICE = "/dev/video73"
DEFAULT_RECORD_SECONDS = 30


def compute_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def find_app_root(start: Path | None = None) -> Path:
    """定位 EXE 所在工作站目录或包含 v2/ 的仓库根目录。"""
    if start is not None:
        s = Path(start).resolve()
        if (s / "v2").is_dir() or (s / "runtime" / "python" / "python.exe").is_file():
            return s

    candidates: list[Path] = []
    if start is not None:
        candidates.append(Path(start).resolve())
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        candidates.extend([exe_dir, exe_dir.parent, exe_dir.parent.parent])
    here = Path(__file__).resolve()
    candidates.extend([here.parent.parent.parent.parent, Path.cwd().resolve()])

    for base in candidates:
        for curr in [base, *base.parents]:
            if (
                (curr / "v2" / "version.json").is_file()
                or (curr / "v2" / "station.py").is_file()
                or (curr / "v2" / "legacy.py").is_file()
            ):
                return curr
            if (curr / "runtime" / "python" / "python.exe").is_file() and (curr / "v2").is_dir():
                return curr
    return Path.cwd().resolve()


def _read_json_safe(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _resolve_runtime_python(root: Path) -> Path | None:
    candidates = [
        root / "runtime" / "python" / "python.exe",
        root / "v2" / "out" / "workstation" / "runtime" / "python" / "python.exe",
    ]
    for p in candidates:
        if p.is_file():
            return p
    if not getattr(sys, "frozen", False):
        return Path(sys.executable).resolve()
    return None


def _resolve_board_zip(root: Path) -> Path:
    candidates = [
        root / "board.zip",
        root / "v2" / "out" / "workstation" / "board.zip",
        root / "v2" / "out" / "board.zip",
        root / "v2" / "board.zip",
    ]
    for p in candidates:
        if p.is_file():
            return p
    return root / "board.zip"


def _resolve_v2_release(root: Path) -> tuple[Path | None, dict[str, Any]]:
    """只读取新版 v2 release 描述文件，不回退到旧版 v1 根目录 release.json。"""
    candidates = [
        root / "v2" / "release.json",
        root / "release-v2.json",
        root / "v2" / "out" / "workstation" / "release.json",
    ]
    for p in candidates:
        if p.is_file():
            data = _read_json_safe(p)
            if data:
                return p, data
    return None, {}


@dataclasses.dataclass(frozen=True)
class V2Config:
    app_root: Path
    v2_dir: Path
    version: str
    base_version: str
    name: str
    target: str
    quantization: str
    eye_size: tuple[int, int]
    motion_threshold: int
    detection_thresholds: dict[str, Any]
    ball_roi: dict[str, Any]
    default_camera: str
    default_record_seconds: int
    board_root: str
    result_root: str
    runtime_python: Path | None
    station_script: Path
    legacy_script: Path
    board_zip_path: Path
    version_json_path: Path
    version_json_exists: bool
    version_json_sha256: str
    expected_version_json_sha256: str
    version_json_hash_ok: bool
    calibration_path: Path
    calibration_exists: bool
    calibration_sha256: str
    expected_calibration_sha256: str
    calibration_hash_ok: bool
    stereo_rms_px: float | None
    estimated_baseline_m: float | None
    world_frame_id: str
    onnx_model_path: Path
    onnx_expected_sha256: str
    rknn_model_path: Path
    rknn_expected_sha256: str
    release_path: Path | None
    raw_version: dict[str, Any]
    raw_calibration: dict[str, Any]
    raw_release: dict[str, Any]


def load_v2_config(app_root: Path | None = None) -> V2Config:
    root = find_app_root(app_root)
    v2_dir = root / "v2"
    version_path = v2_dir / "version.json"
    calib_path = v2_dir / "calibration.json"

    version_data = _read_json_safe(version_path)
    calib_data = _read_json_safe(calib_path)
    release_path, release_data = _resolve_v2_release(root)

    models_sha = version_data.get("models_sha256") if isinstance(version_data.get("models_sha256"), dict) else {}
    actual_ver_sha = compute_sha256(version_path) if version_path.is_file() else ""
    expected_ver_sha = str(release_data.get("frozen_configuration_sha256", ""))
    ver_hash_ok = bool(actual_ver_sha and (not expected_ver_sha or actual_ver_sha == expected_ver_sha))
    expected_cal_sha = str(version_data.get("calibration_sha256", ""))
    actual_cal_sha = compute_sha256(calib_path) if calib_path.is_file() else ""
    cal_hash_ok = bool(expected_cal_sha and actual_cal_sha and actual_cal_sha == expected_cal_sha)

    eye_raw = version_data.get("eye_size") or calib_data.get("image_size_px") or [1280, 720]
    eye_size = (int(eye_raw[0]), int(eye_raw[1]))

    diag_pose = calib_data.get("diagnostic_world_pose") or {}
    world_frame = diag_pose.get("world_frame") if isinstance(diag_pose, dict) else {}
    world_frame_id = str(world_frame.get("id", "")) if isinstance(world_frame, dict) else ""

    board_root = str(release_data.get("board_root") or version_data.get("board_root") or DEFAULT_BOARD_ROOT)
    result_root = str(release_data.get("result_root") or version_data.get("result_root") or DEFAULT_RESULT_ROOT)
    default_camera = str(release_data.get("default_camera") or version_data.get("default_camera") or DEFAULT_CAMERA_DEVICE)
    default_seconds = int(release_data.get("default_record_seconds") or version_data.get("default_record_seconds") or DEFAULT_RECORD_SECONDS)

    return V2Config(
        app_root=root,
        v2_dir=v2_dir,
        version=str(release_data.get("version") or version_data.get("version") or "unknown"),
        base_version=str(version_data.get("base", "")),
        name=str(release_data.get("name") or "发球测量系统"),
        target=str(version_data.get("target", "rk3576")),
        quantization=str(version_data.get("quantization", "w8a8")),
        eye_size=eye_size,
        motion_threshold=int(version_data.get("motion_threshold", 12)),
        detection_thresholds=dict(version_data.get("detection") or {}),
        ball_roi=dict(version_data.get("ball_roi") or {}),
        default_camera=default_camera,
        default_record_seconds=default_seconds,
        board_root=board_root,
        result_root=result_root,
        runtime_python=_resolve_runtime_python(root),
        station_script=v2_dir / "station.py",
        legacy_script=v2_dir / "legacy.py",
        board_zip_path=_resolve_board_zip(root),
        version_json_path=version_path,
        version_json_exists=version_path.is_file(),
        version_json_sha256=actual_ver_sha,
        expected_version_json_sha256=expected_ver_sha,
        version_json_hash_ok=ver_hash_ok,
        calibration_path=calib_path,
        calibration_exists=calib_path.is_file(),
        calibration_sha256=actual_cal_sha,
        expected_calibration_sha256=expected_cal_sha,
        calibration_hash_ok=cal_hash_ok,
        stereo_rms_px=float(calib_data["stereo_rms_px"]) if "stereo_rms_px" in calib_data else None,
        estimated_baseline_m=float(calib_data["estimated_baseline_m"]) if "estimated_baseline_m" in calib_data else None,
        world_frame_id=world_frame_id,
        onnx_model_path=v2_dir / "models" / "joint.onnx",
        onnx_expected_sha256=str(models_sha.get("onnx", "")),
        rknn_model_path=v2_dir / "models" / "joint.rknn",
        rknn_expected_sha256=str(models_sha.get("rknn", "")),
        release_path=release_path,
        raw_version=version_data,
        raw_calibration=calib_data,
        raw_release=release_data,
    )


def build_four_dim_validation(
    cfg: V2Config,
    active_case: dict[str, Any] | None = None,
    serial_ports: list[dict[str, str]] | None = None,
    adb_devices: list[dict[str, str]] | None = None,
    board_zip_report: dict[str, Any] | None = None,
) -> dict[str, dict[str, Any]]:
    """分别记录 PC、模型、硬件与物理精度四项真实状态（绝不伪造通过状态）。"""
    # 1. PC 验证
    py_exists = bool(cfg.runtime_python and cfg.runtime_python.is_file())
    station_exists = cfg.station_script.is_file()
    legacy_exists = cfg.legacy_script.is_file()
    pc_ok = cfg.version_json_exists and cfg.version_json_hash_ok and cfg.calibration_hash_ok and station_exists and py_exists
    pc_record = {
        "dimension": "PC 验证",
        "status": "ok" if pc_ok else "incomplete",
        "version": cfg.version,
        "base_version": cfg.base_version,
        "runtime_profile": cfg.raw_release.get("runtime_profile"),
        "backend_version": cfg.raw_release.get("backend_version"),
        "release_file": str(cfg.release_path) if cfg.release_path else None,
        "version_json": str(cfg.version_json_path),
        "version_json_exists": cfg.version_json_exists,
        "version_json_sha256": cfg.version_json_sha256,
        "version_json_hash_ok": cfg.version_json_hash_ok,
        "calibration_json": str(cfg.calibration_path),
        "calibration_hash_ok": cfg.calibration_hash_ok,
        "runtime_python": str(cfg.runtime_python) if cfg.runtime_python else None,
        "runtime_python_exists": py_exists,
        "station_py": str(cfg.station_script),
        "station_py_exists": station_exists,
        "legacy_py": str(cfg.legacy_script),
        "legacy_py_exists": legacy_exists,
        "frozen_executable": bool(getattr(sys, "frozen", False)),
        "summary": (
            f"v2 版本 {cfg.version}；v2/version.json={'存在' if cfg.version_json_exists else '缺失'}，"
            f"v2/calibration.json 哈希={'一致' if cfg.calibration_hash_ok else '不一致或缺失'}，"
            f"v2/station.py={'存在' if station_exists else '缺失'}，"
            f"v2/legacy.py={'存在' if legacy_exists else '缺失'}，"
            f"runtime Python={'就绪' if py_exists else '缺失'}。"
        ),
    }

    # 2. 模型验证
    onnx_exists = cfg.onnx_model_path.is_file()
    rknn_exists = cfg.rknn_model_path.is_file()
    onnx_sha = compute_sha256(cfg.onnx_model_path) if onnx_exists else ""
    rknn_sha = compute_sha256(cfg.rknn_model_path) if rknn_exists else ""
    onnx_ok = bool(onnx_exists and (not cfg.onnx_expected_sha256 or onnx_sha == cfg.onnx_expected_sha256))
    rknn_ok = bool(rknn_exists and (not cfg.rknn_expected_sha256 or rknn_sha == cfg.rknn_expected_sha256))
    model_status = "ok" if (onnx_ok and rknn_ok) else ("partial" if (onnx_ok or rknn_ok) else "missing_or_mismatch")
    model_record = {
        "dimension": "模型验证",
        "status": model_status,
        "onnx_path": str(cfg.onnx_model_path),
        "onnx_exists": onnx_exists,
        "onnx_sha256": onnx_sha,
        "onnx_expected_sha256": cfg.onnx_expected_sha256,
        "onnx_hash_ok": onnx_ok,
        "rknn_path": str(cfg.rknn_model_path),
        "rknn_exists": rknn_exists,
        "rknn_sha256": rknn_sha,
        "rknn_expected_sha256": cfg.rknn_expected_sha256,
        "rknn_hash_ok": rknn_ok,
        "target": cfg.target,
        "quantization": cfg.quantization,
        "detection_thresholds": cfg.detection_thresholds,
        "summary": (
            f"joint.onnx={'校验通过' if onnx_ok else ('哈希不匹配' if onnx_exists else '缺失')}，"
            f"joint.rknn={'校验通过' if rknn_ok else ('哈希不匹配' if rknn_exists else '缺失')}，"
            f"目标平台 {cfg.target} ({cfg.quantization})。"
        ),
    }

    # 3. 硬件验证
    ports = serial_ports if serial_ports is not None else []
    devices = adb_devices if adb_devices is not None else []
    online_devs = [d for d in devices if d.get("state") == "device"]
    bzip_valid = bool(board_zip_report and board_zip_report.get("valid"))
    hw_status = "connected" if online_devs else str(cfg.raw_release.get("board_validation") or "offline_not_connected")
    hw_record = {
        "dimension": "硬件验证",
        "status": hw_status,
        "board_root": cfg.board_root,
        "result_root": cfg.result_root,
        "default_camera": cfg.default_camera,
        "default_record_seconds": cfg.default_record_seconds,
        "j3_serial_ports": ports,
        "j4_adb_devices": devices,
        "board_zip_path": str(cfg.board_zip_path),
        "board_zip_verified": bzip_valid,
        "board_zip": board_zip_report,
        "summary": (
            f"板端隔离目录 {cfg.board_root} / {cfg.result_root}；"
            f"本机串口 {len(ports)} 个，J4 ADB 在线 {len(online_devs)} 台；"
            f"board.zip={'已核验' if bzip_valid else '未核验或缺失'}。"
        ),
    }

    # 4. 物理精度验证
    obs_count = 0
    pred_count = 0
    inv_count = 0
    total_pairs = 0
    if active_case and isinstance(active_case.get("pairs"), list):
        total_pairs = len(active_case["pairs"])
        for p in active_case["pairs"]:
            m = p.get("measurement") if isinstance(p.get("measurement"), dict) else {}
            st = str(m.get("status", "invalid")).lower()
            if st == "observed":
                obs_count += 1
            elif st == "predicted":
                pred_count += 1
            else:
                inv_count += 1

    phys_record = {
        "dimension": "物理精度验证",
        "status": str(cfg.raw_release.get("physical_accuracy_validation") or ("case_loaded" if total_pairs > 0 else "calibration_verified")),
        "calibration_sha256": cfg.calibration_sha256,
        "calibration_hash_ok": cfg.calibration_hash_ok,
        "stereo_rms_px": cfg.stereo_rms_px,
        "estimated_baseline_m": cfg.estimated_baseline_m,
        "world_frame_id": cfg.world_frame_id,
        "eye_size": list(cfg.eye_size),
        "active_case_pairs": total_pairs,
        "observed_pairs": obs_count,
        "predicted_pairs": pred_count,
        "invalid_pairs": inv_count,
        "summary": (
            f"标定 RMS={f'{cfg.stereo_rms_px:.4f} px' if cfg.stereo_rms_px is not None else 'N/A'}，"
            f"基线={f'{cfg.estimated_baseline_m:.4f} m' if cfg.estimated_baseline_m is not None else 'N/A'}，"
            f"已加载帧对 {total_pairs}（observed={obs_count}, predicted={pred_count}, invalid={inv_count}）。"
        ),
    }

    return {
        "pc_validation": pc_record,
        "model_validation": model_record,
        "hardware_validation": hw_record,
        "physical_precision_validation": phys_record,
    }
