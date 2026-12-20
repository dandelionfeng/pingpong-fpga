"""发球测量系统 v2 Windows 桌面工作台核心模块。"""

from .config import (
    DEFAULT_BOARD_ROOT,
    DEFAULT_CAMERA_DEVICE,
    DEFAULT_RECORD_SECONDS,
    DEFAULT_RESULT_ROOT,
    V2Config,
    build_four_dim_validation,
    find_app_root,
    load_v2_config,
)
from .schema import (
    MEASUREMENT_STATUSES,
    CaseValidationReport,
    compute_file_sha256,
    load_case_file,
    normalize_case_dict,
    validate_case_dir,
)
from .legacy_bridge import load_legacy_case
from .station_runner import (
    build_analyze_command,
    build_board_capture_command,
    resolve_default_model,
    run_station_analyze,
)
from .board_ops import (
    BoardZipReport,
    J3SerialController,
    J4AdbController,
    list_serial_ports,
    validate_board_path,
    validate_case_name,
    validate_device_path,
    verify_board_zip,
)

__all__ = [
    "DEFAULT_BOARD_ROOT",
    "DEFAULT_CAMERA_DEVICE",
    "DEFAULT_RECORD_SECONDS",
    "DEFAULT_RESULT_ROOT",
    "MEASUREMENT_STATUSES",
    "BoardZipReport",
    "CaseValidationReport",
    "J3SerialController",
    "J4AdbController",
    "V2Config",
    "build_analyze_command",
    "build_board_capture_command",
    "build_four_dim_validation",
    "compute_file_sha256",
    "find_app_root",
    "list_serial_ports",
    "load_case_file",
    "load_legacy_case",
    "load_v2_config",
    "normalize_case_dict",
    "resolve_default_model",
    "run_station_analyze",
    "validate_board_path",
    "validate_case_dir",
    "validate_case_name",
    "validate_device_path",
    "verify_board_zip",
]
