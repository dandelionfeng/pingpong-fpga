"""Legacy recording parser converting v1.x recordings into the unified v2 case dict.

Supports historical recording directories (e.g. serve_01, serve_02, serve_16),
app-run-receipt.json, input/manifest.json, frames.jsonl, and v2 case.json.
Preserves pair_id, eye order, timestamps, reference_id, calibration provenance,
diagnostic world coordinate distinction, and observed/predicted/invalid separation.
"""
from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
from typing import Any


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text("utf-8-sig"))


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text("utf-8-sig").splitlines() if line.strip()]


def _sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _sanitize_json(value: Any) -> Any:
    """Replace non-finite floats with None so json.dumps(..., allow_nan=False) succeeds."""
    if isinstance(value, bool) or value is None or isinstance(value, (int, str)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {str(k): _sanitize_json(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sanitize_json(v) for v in value]
    return str(value)


def _contained(root: Path, relative: str) -> Path:
    resolved_root = root.resolve()
    target = (resolved_root / relative).resolve()
    if not target.is_relative_to(resolved_root):
        raise ValueError(f"Frame path escapes recording directory: {relative}")
    return target


def _resolve_case_dir(path: str | Path) -> tuple[Path, Path | None]:
    p = Path(path).resolve()
    if not p.exists():
        raise FileNotFoundError(p)
    if p.is_dir():
        return p, None
    if p.name == "manifest.json" and p.parent.name == "input":
        return p.parent.parent, p
    if p.parent.name in ("analysis", "motion-current", "replay", "input"):
        return p.parent.parent, p
    return p.parent, p


def _eye_name(raw_eye: Any) -> str:
    if raw_eye in (0, "left", "L"):
        return "left"
    if raw_eye in (1, "right", "R"):
        return "right"
    raise ValueError(f"Unsupported eye identifier: {raw_eye!r}")


def _convert_box(box: dict[str, Any]) -> dict[str, Any] | None:
    if not isinstance(box, dict):
        return None
    obs_flag = box.get("observation")
    if obs_flag is not None and obs_flag != "observed":
        return None
    label = box.get("label", box.get("class"))
    if not isinstance(label, str) or not label:
        return None
    conf = box.get("confidence", box.get("score"))
    if not isinstance(conf, (int, float)) or isinstance(conf, bool) or not math.isfinite(float(conf)):
        return None

    if "xyxy" in box and isinstance(box["xyxy"], list) and len(box["xyxy"]) == 4:
        vals = [float(v) for v in box["xyxy"]]
        if not all(math.isfinite(v) for v in vals) or vals[2] <= vals[0] or vals[3] <= vals[1]:
            return None
        xyxy = vals
    elif "bbox" in box and isinstance(box["bbox"], list) and len(box["bbox"]) == 4:
        x, y, w, h = (float(v) for v in box["bbox"])
        if not all(math.isfinite(v) for v in (x, y, w, h)) or w <= 0.0 or h <= 0.0:
            return None
        xyxy = [x, y, x + w, y + h]
    else:
        return None

    return {"label": label, "confidence": float(conf), "xyxy": xyxy}


def _describe_calibration(cal_path: Path) -> dict[str, Any]:
    raw = _read_json(cal_path)
    sha = _sha256(cal_path)
    world_pose = raw.get("world_pose")
    diag_pose = raw.get("diagnostic_world_pose")
    if isinstance(world_pose, dict) and "Rcw" in world_pose and "tcw" in world_pose:
        wf = world_pose.get("world_frame")
        return {
            "sha256": sha,
            "coordinate_frame": "world",
            "world_transform_available": True,
            "diagnostic_world": False,
            "world_pose_source": "world_pose",
            "world_frame_id": wf.get("id", "certified_world") if isinstance(wf, dict) else "certified_world",
            "accuracy_validated": bool(world_pose.get("accuracy_validated", False)),
        }
    if isinstance(diag_pose, dict) and "Rcw" in diag_pose and "tcw" in diag_pose:
        wf = diag_pose.get("world_frame")
        return {
            "sha256": sha,
            "coordinate_frame": "diagnostic_world",
            "world_transform_available": True,
            "diagnostic_world": True,
            "world_pose_source": "diagnostic_world_pose",
            "world_frame_id": wf.get("id", "diagnostic_world") if isinstance(wf, dict) else "diagnostic_world",
            "accuracy_validated": False,
        }
    return {
        "sha256": sha,
        "coordinate_frame": "left_camera",
        "world_transform_available": False,
        "diagnostic_world": False,
        "world_pose_source": None,
        "world_frame_id": "left_camera",
        "accuracy_validated": False,
    }


def _load_calibrations(case_dir: Path) -> tuple[dict[str, dict[str, Any]], dict[str, Any] | None]:
    by_hash: dict[str, dict[str, Any]] = {}
    default_info: dict[str, Any] | None = None
    cal_file = case_dir / "calibration.json"
    if cal_file.is_file():
        default_info = _describe_calibration(cal_file)
        by_hash[default_info["sha256"]] = default_info
    for teso_file in sorted(case_dir.glob("teso-calibration-*.json")):
        if teso_file.is_file():
            info = _describe_calibration(teso_file)
            by_hash[info["sha256"]] = info
    return by_hash, default_info


def _normalize_measurement(
    raw_meas: dict[str, Any] | None,
    pair_id: int,
    timestamp_ns: int,
    reference_id: Any,
    reference_valid: Any,
    cal_map: dict[str, dict[str, Any]],
    default_cal: dict[str, Any] | None,
) -> dict[str, Any]:
    meas = _sanitize_json(dict(raw_meas)) if isinstance(raw_meas, dict) else {}

    raw_status = meas.get("status")
    status = raw_status if raw_status in ("observed", "predicted", "invalid") else "invalid"
    meas["status"] = status
    meas.setdefault("pair_id", pair_id)
    meas.setdefault("timestamp_ns", timestamp_ns)
    if "reference_id" not in meas:
        meas["reference_id"] = reference_id
    if "reference_valid" not in meas:
        meas["reference_valid"] = reference_valid

    cal_sha = meas.get("measurement_calibration_sha256") or meas.get("calibration_sha256")
    cal_info = cal_map.get(cal_sha) if isinstance(cal_sha, str) else None
    if cal_info is None:
        cal_info = default_cal

    if cal_info is not None:
        meas["calibration_sha256"] = cal_info["sha256"]
        meas["coordinate_frame"] = cal_info["coordinate_frame"]
        meas["world_transform_available"] = cal_info["world_transform_available"]
        meas["diagnostic_world"] = cal_info["diagnostic_world"]
        meas["world_pose_source"] = cal_info["world_pose_source"]
        meas["world_frame_id"] = cal_info["world_frame_id"]
        meas["accuracy_validated"] = cal_info["accuracy_validated"]
    else:
        meas.setdefault("diagnostic_world", bool(meas.get("world_transform_available")))
        meas.setdefault("accuracy_validated", False)

    # Enforce strict observed / predicted / invalid coordinate hygiene.
    if status != "observed":
        meas["camera_xyz_m"] = None
        meas["world_xyz_m"] = None
        meas["diagnostic_world_xyz_m"] = None
        if status == "invalid":
            meas["predicted_xyz_m"] = None
            meas["filtered_xyz_m"] = None
    else:
        if not meas.get("world_transform_available", False):
            meas["world_xyz_m"] = None
            meas["diagnostic_world_xyz_m"] = None
        elif meas.get("diagnostic_world", False):
            meas["diagnostic_world_xyz_m"] = meas.get("world_xyz_m")
        else:
            meas["diagnostic_world_xyz_m"] = None

    return meas


def _lookup_original_case(case_dir: Path) -> str | None:
    index_path = case_dir.parent / "index.json"
    if not index_path.is_file():
        return None
    try:
        index = _read_json(index_path)
    except (OSError, ValueError):
        return None
    for row in index.get("renumbering", []):
        if isinstance(row, dict) and row.get("case") == case_dir.name:
            orig = row.get("original_case")
            return str(orig) if isinstance(orig, str) else None
    return None


def load_legacy(path: str | Path, *, verify_hashes: bool = True) -> dict[str, Any]:
    """Parse a legacy v1.x recording directory or file into the unified v2 dict.

    Returns a strictly JSON-safe dict with top-level ``pairs`` where every row has:
    ``pair_id``, ``timestamp_ns``, ``eyes`` (``{"left": [...], "right": [...]}``
    with ``{label, confidence, xyxy}`` dicts), ``measurement``, and ``file``.
    """
    case_dir, explicit_file = _resolve_case_dir(path)

    # Direct v2 case.json passthrough with normalization.
    if explicit_file is not None and explicit_file.name == "case.json":
        case_file = explicit_file
    elif (case_dir / "case.json").is_file() and not (case_dir / "frames.jsonl").is_file():
        case_file = case_dir / "case.json"
    else:
        case_file = None

    if case_file is not None:
        raw_case = _sanitize_json(_read_json(case_file))
        pairs_out = []
        for row in raw_case.get("pairs", []):
            eyes = row.get("eyes") or {}
            pairs_out.append(
                {
                    **row,
                    "pair_id": int(row["pair_id"]),
                    "timestamp_ns": int(row["timestamp_ns"]),
                    "eyes": {
                        "left": [b for b in (_convert_box(x) for x in eyes.get("left", [])) if b is not None],
                        "right": [b for b in (_convert_box(x) for x in eyes.get("right", [])) if b is not None],
                    },
                    "measurement": _sanitize_json(row.get("measurement") or {"status": "invalid"}),
                    "file": str(row.get("file", "")),
                }
            )
        raw_case["pairs"] = pairs_out
        raw_case.setdefault("eye_order", ["left", "right"])
        return raw_case

    cal_map, default_cal = _load_calibrations(case_dir)

    # Locate manifest (if present).
    manifest_candidates = [
        case_dir / "input" / "manifest.json",
        case_dir / "input-manifest.json",
        case_dir / "manifest.json",
    ]
    if explicit_file is not None and explicit_file.name.endswith("manifest.json"):
        manifest_candidates.insert(0, explicit_file)
    manifest_path = next((p for p in manifest_candidates if p.is_file()), None)
    manifest = _read_json(manifest_path) if manifest_path is not None else None

    # Load frames.jsonl (prefer top-level raw + updates; fallback to analysis/frames.jsonl).
    raw_frames_path = case_dir / "frames.jsonl"
    if not raw_frames_path.is_file():
        raw_frames_path = case_dir / "analysis" / "frames.jsonl"
    raw_frames = _read_jsonl(raw_frames_path)

    frame_by_id: dict[int, dict[str, Any]] = {}
    for row in raw_frames:
        meta = row.get("meta") if isinstance(row.get("meta"), dict) else {}
        pid = row.get("pair_id", meta.get("pair_id"))
        if pid is None:
            continue
        merged = {**meta, **row}
        frame_by_id[int(pid)] = merged

    # Apply measurement revisions and record online TESO calibration boundaries.
    calibration_boundaries: list[dict[str, Any]] = []
    revision_seen: dict[int, int] = {}
    for update in _read_jsonl(case_dir / "measurement-updates.jsonl"):
        if update.get("kind") == "online_calibration_boundary":
            calibration_boundaries.append(_sanitize_json(update))
            continue
        if "measurement" in update and "source_pair_id" in update:
            pid = int(update["source_pair_id"])
            rev = int(update.get("revision", 0))
            if pid in frame_by_id and rev >= revision_seen.get(pid, -1):
                frame_by_id[pid]["measurement"] = update["measurement"]
                revision_seen[pid] = rev

    # Load detections.jsonl (prefer top-level; fallback to analysis/detections.jsonl).
    det_path = case_dir / "detections.jsonl"
    if not det_path.is_file():
        det_path = case_dir / "analysis" / "detections.jsonl"
    det_by_pair: dict[int, dict[str, list[dict[str, Any]]]] = {}
    for row in _read_jsonl(det_path):
        if row.get("status", "ok") != "ok":
            continue
        meta = row.get("meta") if isinstance(row.get("meta"), dict) else {}
        pid = row.get("pair_id", meta.get("pair_id"))
        if pid is None or "eye" not in row:
            continue
        eye = _eye_name(row["eye"])
        converted = [b for b in (_convert_box(box) for box in row.get("boxes", [])) if b is not None]
        converted.sort(key=lambda b: -b["confidence"])
        det_by_pair.setdefault(int(pid), {"left": [], "right": []})[eye] = converted

    # Build ordered frame list from manifest (authoritative sequence) or frames.jsonl.
    entries: list[dict[str, Any]]
    if manifest is not None and isinstance(manifest.get("frames"), list) and manifest["frames"]:
        entries = list(manifest["frames"])
    elif frame_by_id:
        entries = [frame_by_id[pid] for pid in sorted(frame_by_id)]
    else:
        raise ValueError(f"No legacy manifest or frames.jsonl found in {case_dir}")

    first_ts: int | None = None
    pairs: list[dict[str, Any]] = []
    for entry in entries:
        pid = int(entry["pair_id"])
        frame_row = frame_by_id.get(pid, {})
        ts = int(entry.get("timestamp_ns", frame_row.get("timestamp_ns", 0)))
        if first_ts is None:
            first_ts = ts

        eye_ts = entry.get("eye_timestamp_ns", frame_row.get("eye_timestamp_ns", [ts, ts]))
        if not isinstance(eye_ts, list) or len(eye_ts) != 2:
            eye_ts = [ts, ts]
        else:
            eye_ts = [int(eye_ts[0]), int(eye_ts[1])]

        ref_id = frame_row.get("reference_id")
        ref_valid = frame_row.get("reference_valid")

        raw_file = entry.get("file", "")
        rel_file = ""
        file_exists = False
        expected_sha = entry.get("sha256")
        if isinstance(raw_file, str) and raw_file:
            base = manifest_path.parent if manifest_path is not None else case_dir
            raw_path = Path(raw_file)
            if raw_path.is_absolute():
                # Prefix manifests generated on Linux board may contain absolute board paths.
                rel_file = raw_file.replace("\\", "/")
            else:
                target = _contained(base, raw_file)
                resolved_case = case_dir.resolve()
                if not target.is_relative_to(resolved_case):
                    raise ValueError(f"Frame path escapes recording directory: {raw_file}")
                rel_file = target.relative_to(resolved_case).as_posix()
                if target.is_file():
                    file_exists = True
                    if verify_hashes and isinstance(expected_sha, str) and expected_sha:
                        actual_sha = _sha256(target)
                        if actual_sha != expected_sha:
                            raise ValueError(f"Frame hash mismatch for {rel_file}: {actual_sha} != {expected_sha}")

        eyes = det_by_pair.get(pid, {"left": [], "right": []})
        eyes_out = {
            "left": list(eyes.get("left", [])),
            "right": list(eyes.get("right", [])),
        }
        meas = _normalize_measurement(
            frame_row.get("measurement"),
            pid,
            ts,
            ref_id,
            ref_valid,
            cal_map,
            default_cal,
        )

        pairs.append(
            {
                "pair_id": pid,
                "timestamp_ns": ts,
                "time_s": float((ts - first_ts) * 1e-9),
                "eye_timestamp_ns": eye_ts,
                "camera_frame_id": entry.get("camera_frame_id", frame_row.get("camera_frame_id")),
                "time_source": entry.get("time_source", frame_row.get("time_source")),
                "reference_id": _sanitize_json(ref_id),
                "reference_valid": _sanitize_json(ref_valid),
                "eyes": eyes_out,
                "measurement": meas,
                "file": rel_file,
                "sha256": expected_sha if isinstance(expected_sha, str) else None,
                "file_exists": file_exists,
            }
        )

    # Read optional case-level metadata & release summary.
    version_data = _read_json(case_dir / "version.json") if (case_dir / "version.json").is_file() else {}
    summary_data = _read_json(case_dir / "summary.json") if (case_dir / "summary.json").is_file() else {}
    receipt_data = _read_json(case_dir / "app-run-receipt.json") if (case_dir / "app-run-receipt.json").is_file() else {}
    complete_data = _read_json(case_dir / "measurement-complete.json") if (case_dir / "measurement-complete.json").is_file() else {}
    latest_path = case_dir / "motion-current" / "latest-release.json"
    release_data = _sanitize_json(_read_json(latest_path)) if latest_path.is_file() else None
    if release_data is None and isinstance(receipt_data.get("final_event"), dict) and receipt_data["final_event"]:
        release_data = _sanitize_json(receipt_data["final_event"])

    return {
        "case": case_dir.name,
        "original_case": _lookup_original_case(case_dir),
        "version": str(version_data.get("version") or summary_data.get("mode") or "legacy-1.x"),
        "calibration_sha256": default_cal["sha256"] if default_cal is not None else None,
        "coordinate_frame": default_cal["coordinate_frame"] if default_cal is not None else "left_camera",
        "world_transform_available": default_cal["world_transform_available"] if default_cal is not None else False,
        "diagnostic_world": default_cal["diagnostic_world"] if default_cal is not None else False,
        "world_frame_id": default_cal["world_frame_id"] if default_cal is not None else "left_camera",
        "accuracy_validated": default_cal["accuracy_validated"] if default_cal is not None else False,
        "eye_order": ["left", "right"],
        "pairs": pairs,
        "release": release_data,
        "calibration_boundaries": calibration_boundaries,
        "summary": _sanitize_json(
            {
                "pairs": len(pairs),
                "status": complete_data.get("status", summary_data.get("status")),
                "fit_valid": complete_data.get("fit_valid", release_data.get("fit_valid") if isinstance(release_data, dict) else False),
                "release_valid": complete_data.get("release_valid", release_data.get("release_valid") if isinstance(release_data, dict) else False),
                "measurement_estimated": complete_data.get("measurement_estimated", release_data.get("measurement_estimated") if isinstance(release_data, dict) else False),
                "motion_status": complete_data.get("motion_status", release_data.get("motion_status") if isinstance(release_data, dict) else None),
            }
        ),
    }
