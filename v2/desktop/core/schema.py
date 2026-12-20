"""case.json 数据结构规范化与严格逐文件哈希校验。

契约与核验要求：
- case.json 顶层 pairs 每行：
  {pair_id, timestamp_ns, eyes: {left: [{label, confidence, xyxy}], right: [...]}, measurement: {...}, file: 相对拼接双目图路径, ...}
- 保留 pair_id、眼别（left/right）、采样时间（timestamp_ns）、reference_id、版本（version）
  以及逐帧 measurement 状态（observed / predicted / invalid），不得覆盖或篡改原状态。
- 严格取回校验：
  1) 检查每行 file 路径严格位于 case 目录内，且实际文件 SHA-256 等于该行 sha256；
  2) 检查每行 motion.*.file（如 motion.left / motion.right）严格位于 case 目录内，且实际文件 SHA-256 等于 motion.*.sha256；
  3) 若存在 motion.*.sha256 侧车文件或顶层 motion 哈希记录，一并校验；
  4) 任何缺失或哈希不匹配必须如实报错。
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
from pathlib import Path
from typing import Any

MEASUREMENT_STATUSES = ("observed", "predicted", "invalid")
VALID_EYES = ("left", "right")


def compute_file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _contained_path(root: Path, rel_name: str) -> Path:
    root_res = root.resolve()
    rel = str(rel_name).replace("\\", "/")
    if not rel or rel.startswith("/") or ":" in rel.split("/")[0]:
        raise ValueError(f"非法相对路径: {rel_name}")
    target = (root_res / rel).resolve()
    if not target.is_relative_to(root_res):
        raise ValueError(f"路径越界（不在目录内）: {rel_name}")
    return target


def extract_measurement_status(raw_m: Any) -> str:
    """读取并保留逐帧测量状态（observed / predicted / invalid），不伪造状态。"""
    if not isinstance(raw_m, dict) or not raw_m:
        return "invalid"
    for key in ("status", "state", "kind", "observation_type", "classification"):
        val = raw_m.get(key)
        if isinstance(val, str):
            low = val.strip().lower()
            if low in ("observed", "predicted", "invalid"):
                return low
            if low in ("obs", "measured", "triangulated", "direct"):
                return "observed"
            if low in ("pred", "interpolated", "extrapolated", "fitted", "recovered"):
                return "predicted"
            if low in ("none", "missing", "rejected", "unmeasured", "empty"):
                return "invalid"
    if raw_m.get("valid") is False or raw_m.get("is_valid") is False:
        return "invalid"
    if raw_m.get("predicted") is True or raw_m.get("is_predicted") is True:
        return "predicted"
    if raw_m.get("observed") is True or raw_m.get("is_observed") is True:
        return "observed"
    return "invalid"


def extract_xyz_m(raw_m: Any) -> list[float] | None:
    if not isinstance(raw_m, dict):
        return None
    keys = ("xyz_m", "world_xyz_m", "diagnostic_world_xyz_m", "world_xyz", "position_m", "position", "camera_xyz_m", "xyz")
    if extract_measurement_status(raw_m) == "predicted":
        keys = ("predicted_xyz_m",) + keys
    for key in keys:
        val = raw_m.get(key)
        if isinstance(val, (list, tuple)) and len(val) >= 3 and all(v is not None for v in val[:3]):
            return [float(val[0]), float(val[1]), float(val[2])]
        if isinstance(val, dict) and all(val.get(a) is not None for a in ("x", "y", "z")):
            return [float(val["x"]), float(val["y"]), float(val["z"])]
    if all(raw_m.get(a) is not None for a in ("x", "y", "z")):
        return [float(raw_m["x"]), float(raw_m["y"]), float(raw_m["z"])]
    return None


def extract_velocity_and_speed(raw_m: Any) -> tuple[list[float] | None, float | None]:
    if not isinstance(raw_m, dict):
        return None, None
    vel: list[float] | None = None
    for key in ("velocity_m_s", "velocity_mps", "vel_mps", "velocity", "v_xyz", "v_mps"):
        val = raw_m.get(key)
        if isinstance(val, (list, tuple)) and len(val) >= 3 and all(v is not None for v in val[:3]):
            vel = [float(val[0]), float(val[1]), float(val[2])]
            break
    if vel is None and all(raw_m.get(a) is not None for a in ("vx", "vy", "vz")):
        vel = [float(raw_m["vx"]), float(raw_m["vy"]), float(raw_m["vz"])]

    speed = None
    for key in ("speed_m_s", "speed_mps", "speed", "v_norm"):
        if raw_m.get(key) is not None:
            speed = float(raw_m[key])
            break
    if speed is None and vel is not None:
        speed = (vel[0] ** 2 + vel[1] ** 2 + vel[2] ** 2) ** 0.5
    return vel, speed


def normalize_detection(raw_det: dict[str, Any], eye: str) -> dict[str, Any]:
    if not isinstance(raw_det, dict):
        raise ValueError(f"检测项必须为对象，实际为 {type(raw_det).__name__}")
    out = dict(raw_det)
    out["label"] = str(raw_det["label"])
    out["confidence"] = float(raw_det["confidence"])
    xyxy = raw_det["xyxy"]
    if not isinstance(xyxy, (list, tuple)) or len(xyxy) != 4:
        raise ValueError(f"检测项 xyxy 必须为 4 元列表: {xyxy}")
    out["xyxy"] = [float(v) for v in xyxy]
    out.setdefault("eye", eye)
    return out


def normalize_case_dict(
    raw_data: dict[str, Any],
    case_dir: Path | None = None,
) -> dict[str, Any]:
    """保留全部原始字段，仅提供标准化展示视图，绝不丢弃或伪造逐帧状态。"""
    if not isinstance(raw_data, dict):
        raise ValueError("case 数据顶层必须为 JSON 对象")
    raw_pairs = raw_data.get("pairs")
    if not isinstance(raw_pairs, list):
        raise ValueError("case 数据顶层必须包含 'pairs' 列表")

    case_id = str(raw_data.get("case_id") or raw_data.get("case") or (case_dir.name if case_dir else "case"))
    top_version = raw_data.get("version")

    pairs: list[dict[str, Any]] = []
    counts = {"observed": 0, "predicted": 0, "invalid": 0}
    speeds: list[float] = []

    for idx, row in enumerate(raw_pairs):
        if not isinstance(row, dict):
            raise ValueError(f"pairs[{idx}] 必须为对象")
        item = dict(row)
        item["pair_id"] = int(row["pair_id"])
        item["timestamp_ns"] = int(row["timestamp_ns"])

        eyes = row.get("eyes")
        if not isinstance(eyes, dict) or "left" not in eyes or "right" not in eyes:
            raise ValueError(f"pairs[{idx}] 缺少 eyes.left 或 eyes.right")
        item["eyes"] = {
            "left": [normalize_detection(d, "left") for d in eyes["left"]],
            "right": [normalize_detection(d, "right") for d in eyes["right"]],
        }

        meas_raw = row.get("measurement")
        meas = dict(meas_raw) if isinstance(meas_raw, dict) else {}
        status = extract_measurement_status(meas)
        meas["status"] = status
        xyz = extract_xyz_m(meas)
        vel, spd = extract_velocity_and_speed(meas)
        if xyz is not None and "xyz_m" not in meas:
            meas["xyz_m"] = xyz
        if vel is not None and "velocity_mps" not in meas:
            meas["velocity_mps"] = vel
        if spd is not None and "speed_mps" not in meas:
            meas["speed_mps"] = spd
        item["measurement"] = meas

        item["file"] = str(row.get("file", "")).replace("\\", "/")
        if "version" not in item and top_version is not None:
            item["version"] = top_version

        counts[status] += 1
        if spd is not None and status in ("observed", "predicted"):
            speeds.append(spd)
        pairs.append(item)

    out = dict(raw_data)
    out["case_id"] = case_id
    out["pairs"] = pairs
    out["_summary"] = {
        "total_pairs": len(pairs),
        "observed_pairs": counts["observed"],
        "predicted_pairs": counts["predicted"],
        "invalid_pairs": counts["invalid"],
        "peak_speed_mps": round(max(speeds), 4) if speeds else None,
        "mean_speed_mps": round(sum(speeds) / len(speeds), 4) if speeds else None,
    }
    return out


def load_case_file(path: Path) -> dict[str, Any]:
    target = Path(path)
    if target.is_dir():
        case_file = target / "case.json"
        case_dir = target
    else:
        case_file = target
        case_dir = target.parent
    if not case_file.is_file():
        raise FileNotFoundError(f"未找到 case.json: {case_file}")
    raw = json.loads(case_file.read_text(encoding="utf-8"))
    norm = normalize_case_dict(raw, case_dir=case_dir)
    norm["_case_dir"] = str(case_dir.resolve())
    norm["_case_file"] = str(case_file.resolve())
    return norm


@dataclasses.dataclass
class CaseValidationReport:
    valid: bool
    case_dir: str
    case_file: str
    case_sha256: str
    remote_case_sha256: str | None
    remote_case_sha256_matched: bool | None
    total_pairs: int
    observed_pairs: int
    predicted_pairs: int
    invalid_pairs: int
    verified_frame_files: int
    verified_motion_files: int
    missing_files: list[str]
    sha256_mismatches: list[str]
    schema_errors: list[str]
    replay_only: bool
    version: str
    backend: str
    model_sha256: str
    calibration_sha256: str

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


def validate_case_dir(
    case_path: str | Path,
    strict_files: bool = True,
    require_row_sha256: bool = True,
    expected_case_sha256: str | None = None,
) -> CaseValidationReport:
    """严格核验 case.json 结构、每行 file/sha256 及 motion.*.file/motion.*.sha256。"""
    target = Path(case_path)
    case_dir = target if target.is_dir() else target.parent
    case_file = (target / "case.json") if target.is_dir() else target

    schema_errors: list[str] = []
    missing_files: list[str] = []
    sha_mismatches: list[str] = []

    if not case_file.is_file():
        return CaseValidationReport(
            valid=False,
            case_dir=str(case_dir),
            case_file=str(case_file),
            case_sha256="",
            remote_case_sha256=expected_case_sha256,
            remote_case_sha256_matched=False if expected_case_sha256 else None,
            total_pairs=0,
            observed_pairs=0,
            predicted_pairs=0,
            invalid_pairs=0,
            verified_frame_files=0,
            verified_motion_files=0,
            missing_files=[str(case_file)],
            sha256_mismatches=[],
            schema_errors=[f"case.json 不存在: {case_file}"],
            replay_only=False,
            version="",
            backend="",
            model_sha256="",
            calibration_sha256="",
        )

    case_sha = compute_file_sha256(case_file)
    remote_matched: bool | None = None
    if expected_case_sha256 is not None:
        remote_matched = case_sha.lower() == expected_case_sha256.strip().lower()
        if not remote_matched:
            sha_mismatches.append(f"case.json: 远端哈希 {expected_case_sha256} != 本机哈希 {case_sha}")

    try:
        raw = json.loads(case_file.read_text(encoding="utf-8"))
    except Exception as exc:
        return CaseValidationReport(
            valid=False,
            case_dir=str(case_dir.resolve()),
            case_file=str(case_file.resolve()),
            case_sha256=case_sha,
            remote_case_sha256=expected_case_sha256,
            remote_case_sha256_matched=remote_matched,
            total_pairs=0,
            observed_pairs=0,
            predicted_pairs=0,
            invalid_pairs=0,
            verified_frame_files=0,
            verified_motion_files=0,
            missing_files=[],
            sha256_mismatches=sha_mismatches,
            schema_errors=[f"case.json 解析失败: {exc}"],
            replay_only=False,
            version="",
            backend="",
            model_sha256="",
            calibration_sha256="",
        )

    if not isinstance(raw, dict) or not isinstance(raw.get("pairs"), list):
        schema_errors.append("case.json 顶层必须包含 'pairs' 列表")
        raw_pairs: list[Any] = []
    else:
        raw_pairs = raw["pairs"]

    replay_only = bool(raw.get("replay_only", False)) if isinstance(raw, dict) else False
    version = str(raw.get("version", "")) if isinstance(raw, dict) else ""
    backend = str(raw.get("backend", "")) if isinstance(raw, dict) else ""
    model_sha256 = str(raw.get("model_sha256", "")) if isinstance(raw, dict) else ""
    calibration_sha256 = str(raw.get("calibration_sha256", "")) if isinstance(raw, dict) else ""

    if len(raw_pairs) == 0:
        schema_errors.append("case.json 中 pairs 列表为空")

    obs_count = 0
    pred_count = 0
    inv_count = 0
    verified_frames = 0
    verified_motions = 0

    for idx, row in enumerate(raw_pairs):
        if not isinstance(row, dict):
            schema_errors.append(f"pairs[{idx}] 不是对象")
            continue

        for req in ("pair_id", "timestamp_ns", "eyes", "measurement", "file"):
            if req not in row:
                schema_errors.append(f"pairs[{idx}] 缺少必需字段 '{req}'")

        eyes = row.get("eyes")
        if not isinstance(eyes, dict) or "left" not in eyes or "right" not in eyes:
            schema_errors.append(f"pairs[{idx}].eyes 必须包含 'left' 和 'right'")
        else:
            for eye_name in VALID_EYES:
                dets = eyes.get(eye_name)
                if not isinstance(dets, list):
                    schema_errors.append(f"pairs[{idx}].eyes.{eye_name} 必须为列表")
                    continue
                for di, det in enumerate(dets):
                    if not isinstance(det, dict):
                        schema_errors.append(f"pairs[{idx}].eyes.{eye_name}[{di}] 必须为对象")
                        continue
                    for dk in ("label", "confidence", "xyxy"):
                        if dk not in det:
                            schema_errors.append(f"pairs[{idx}].eyes.{eye_name}[{di}] 缺少 '{dk}'")
                    xyxy = det.get("xyxy")
                    if not isinstance(xyxy, (list, tuple)) or len(xyxy) != 4:
                        schema_errors.append(f"pairs[{idx}].eyes.{eye_name}[{di}].xyxy 必须为 4 元列表")

        meas = row.get("measurement")
        if not isinstance(meas, dict):
            schema_errors.append(f"pairs[{idx}].measurement 必须为对象")
            inv_count += 1
        else:
            st = extract_measurement_status(meas)
            if st == "observed":
                obs_count += 1
            elif st == "predicted":
                pred_count += 1
            else:
                inv_count += 1

        # 1) 核验该行拼接双目图像 file 与 sha256
        rel_file = str(row.get("file", "")).replace("\\", "/")
        row_sha = row.get("sha256")
        if strict_files and not replay_only:
            if not rel_file:
                schema_errors.append(f"pairs[{idx}].file 为空")
            else:
                try:
                    img_path = _contained_path(case_dir, rel_file)
                except ValueError as exc:
                    schema_errors.append(f"pairs[{idx}].file {exc}")
                    img_path = None
                if img_path is not None:
                    if not img_path.is_file() or img_path.stat().st_size == 0:
                        missing_files.append(rel_file)
                    else:
                        if require_row_sha256 and not row_sha:
                            schema_errors.append(f"pairs[{idx}] 缺少图像 sha256 字段")
                        elif row_sha:
                            actual = compute_file_sha256(img_path)
                            if actual.lower() != str(row_sha).lower():
                                sha_mismatches.append(f"pairs[{idx}] {rel_file}: 期望 {row_sha}, 实际 {actual}")
                            else:
                                verified_frames += 1
                        else:
                            verified_frames += 1

        # 2) 核验该行 motion.*.file 与 motion.*.sha256（例如 motion.left / motion.right）
        motion = row.get("motion")
        if isinstance(motion, dict) and strict_files and not replay_only:
            for eye_key, m_entry in motion.items():
                if not isinstance(m_entry, dict):
                    continue
                m_file = str(m_entry.get("file", "")).replace("\\", "/")
                m_sha = m_entry.get("sha256")
                if not m_file and not m_sha:
                    continue
                if not m_file:
                    schema_errors.append(f"pairs[{idx}].motion.{eye_key} 缺少 file 字段")
                    continue
                if not m_sha:
                    schema_errors.append(f"pairs[{idx}].motion.{eye_key} 缺少 sha256 字段")
                    continue
                try:
                    m_path = _contained_path(case_dir, m_file)
                except ValueError as exc:
                    schema_errors.append(f"pairs[{idx}].motion.{eye_key}.file {exc}")
                    continue
                if not m_path.is_file() or m_path.stat().st_size == 0:
                    missing_files.append(m_file)
                    continue
                actual_m_sha = compute_file_sha256(m_path)
                if actual_m_sha.lower() != str(m_sha).lower():
                    sha_mismatches.append(
                        f"pairs[{idx}].motion.{eye_key} ({m_file}): 期望 {m_sha}, 实际 {actual_m_sha}"
                    )
                else:
                    verified_motions += 1

    # 3) 若目录内存在 motion.*.sha256 侧车校验文件，也一并核验
    if strict_files and not replay_only and case_dir.is_dir():
        for sidecar in sorted(case_dir.glob("motion.*.sha256")):
            target_name = sidecar.name[: -len(".sha256")]
            target_file = case_dir / target_name
            expected_text = sidecar.read_text(encoding="utf-8").strip().split()
            if not expected_text:
                schema_errors.append(f"空校验文件: {sidecar.name}")
                continue
            expected_hex = expected_text[0]
            if not target_file.is_file():
                missing_files.append(target_name)
                continue
            actual_hex = compute_file_sha256(target_file)
            if actual_hex.lower() != expected_hex.lower():
                sha_mismatches.append(f"{target_name}: 期望 {expected_hex}, 实际 {actual_hex}")
            else:
                verified_motions += 1

    valid = (
        len(schema_errors) == 0
        and len(missing_files) == 0
        and len(sha_mismatches) == 0
        and (remote_matched is not False)
    )
    return CaseValidationReport(
        valid=valid,
        case_dir=str(case_dir.resolve()),
        case_file=str(case_file.resolve()),
        case_sha256=case_sha,
        remote_case_sha256=expected_case_sha256,
        remote_case_sha256_matched=remote_matched,
        total_pairs=len(raw_pairs),
        observed_pairs=obs_count,
        predicted_pairs=pred_count,
        invalid_pairs=inv_count,
        verified_frame_files=verified_frames,
        verified_motion_files=verified_motions,
        missing_files=missing_files,
        sha256_mismatches=sha_mismatches,
        schema_errors=schema_errors,
        replay_only=replay_only,
        version=version,
        backend=backend,
        model_sha256=model_sha256,
        calibration_sha256=calibration_sha256,
    )
