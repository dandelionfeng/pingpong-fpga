"""Stereo geometry, Kalman tracking, and toss kinematics for v2 measurement.

Written from scratch against the frozen stereo calibration, original thresholds,
and diagnostic world-frame conventions. Accepts per-eye {label, confidence, xyxy}
detections and returns strictly JSON-serializable dicts (no NaN/Inf).
"""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
import hashlib
import json
import math
from pathlib import Path
import struct
from typing import Any, Iterable, Sequence

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parent
MEASUREMENT_VERSION = "2.0.0-dev.1"
SUPPORTED_LABELS = frozenset({"ball", "hand", "racket"})

# Preserved thresholds matching app/algorithms, app/rk/calibration.json,
# v2/version.json, and source/native trajectory/b_measurement cores.
PROFILE = json.loads((ROOT / "version.json").read_text("utf-8"))
THRESHOLDS = PROFILE["measurement"]


def _file_sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _load_profile_version() -> str:
    version_path = ROOT / "version.json"
    if version_path.is_file():
        try:
            data = json.loads(version_path.read_text("utf-8-sig"))
            value = data.get("version")
            if isinstance(value, str) and value.strip():
                return value
        except (OSError, ValueError):
            pass
    return MEASUREMENT_VERSION


def _is_finite_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


def _matrix(raw: Any, shape: tuple[int, ...], name: str) -> np.ndarray:
    arr = np.asarray(raw, dtype=np.float64)
    if arr.shape != shape or not np.isfinite(arr).all():
        raise ValueError(f"Invalid calibration matrix {name}: expected finite {shape}")
    return arr


def _check_rotation(mat: np.ndarray, name: str, tol: float = 1e-5) -> None:
    if mat.shape != (3, 3) or not np.isfinite(mat).all():
        raise ValueError(f"Invalid rotation shape for {name}")
    ortho = float(np.linalg.norm(mat @ mat.T - np.eye(3)))
    det = float(np.linalg.det(mat))
    if ortho > tol or abs(det - 1.0) > tol:
        raise ValueError(f"Matrix {name} is not a proper rotation (ortho={ortho:.3e}, det={det:.6f})")


def _vec3_list(v: np.ndarray | Sequence[float] | None) -> list[float] | None:
    if v is None:
        return None
    arr = np.asarray(v, dtype=np.float64).reshape(3)
    if not np.isfinite(arr).all():
        return None
    return [float(arr[0]), float(arr[1]), float(arr[2])]


def _vec2_list(v: np.ndarray | Sequence[float] | None) -> list[float] | None:
    if v is None:
        return None
    arr = np.asarray(v, dtype=np.float64).reshape(2)
    if not np.isfinite(arr).all():
        return None
    return [float(arr[0]), float(arr[1])]


@dataclass(frozen=True)
class StereoCalibration:
    """Validated metric stereo calibration with explicit world vs diagnostic-world pose."""

    sha256: str
    width: int
    height: int
    K1: np.ndarray
    D1: np.ndarray
    K2: np.ndarray
    D2: np.ndarray
    R: np.ndarray
    T: np.ndarray
    R1: np.ndarray
    R2: np.ndarray
    P1: np.ndarray
    P2: np.ndarray
    Q: np.ndarray | None
    baseline_m: float
    Rcw: np.ndarray | None
    tcw: np.ndarray | None
    coordinate_frame: str  # "world" | "diagnostic_world" | "left_camera"
    world_transform_available: bool
    diagnostic_world: bool
    world_pose_source: str | None
    world_frame_id: str
    accuracy_validated: bool


def load_calibration(path: str | Path) -> StereoCalibration:
    """Load and validate stereo calibration, keeping diagnostic world pose distinct."""
    cal_path = Path(path)
    raw = json.loads(cal_path.read_text("utf-8-sig"))
    digest = _file_sha256(cal_path)

    if raw.get("schema") != "b-calibration-v1-draft":
        raise ValueError(f"Unsupported calibration schema: {raw.get('schema')}")
    size = raw.get("image_size_px")
    if size != [THRESHOLDS["eye_width_px"], THRESHOLDS["eye_height_px"]]:
        raise ValueError(f"Unsupported calibration image_size_px: {size}")
    if not _is_finite_number(raw.get("square_size_m")) or float(raw["square_size_m"]) <= 0.0:
        raise ValueError("Metric square_size_m > 0 is required")
    expected_order = "stitched_left=physical_left_camera, stitched_right=physical_right_camera"
    if raw.get("left_right_order") != expected_order:
        raise ValueError(f"Unsupported left_right_order: {raw.get('left_right_order')}")

    K1 = _matrix(raw["K_left"], (3, 3), "K_left")
    K2 = _matrix(raw["K_right"], (3, 3), "K_right")
    for label, K in (("K_left", K1), ("K_right", K2)):
        if K[0, 0] <= 0 or K[1, 1] <= 0 or abs(K[2, 2] - 1.0) > 1e-9:
            raise ValueError(f"Invalid intrinsics in {label}")

    D1 = np.asarray(raw["D_left"], dtype=np.float64).reshape(-1)
    D2 = np.asarray(raw["D_right"], dtype=np.float64).reshape(-1)
    for label, D in (("D_left", D1), ("D_right", D2)):
        if D.size not in (4, 5, 8, 12, 14) or not np.isfinite(D).all():
            raise ValueError(f"Invalid distortion vector {label}")

    R = _matrix(raw["R_left_to_right"], (3, 3), "R_left_to_right")
    _check_rotation(R, "R_left_to_right")
    T = np.asarray(raw["T_m"], dtype=np.float64).reshape(3)
    if not np.isfinite(T).all():
        raise ValueError("Non-finite T_m")
    baseline = float(np.linalg.norm(T))
    if not (0.01 <= baseline <= 1.0):
        raise ValueError(f"Invalid stereo baseline {baseline} m")
    if "estimated_baseline_m" in raw and raw["estimated_baseline_m"] is not None:
        if abs(baseline - float(raw["estimated_baseline_m"])) > 1e-6:
            raise ValueError("estimated_baseline_m disagrees with ||T_m||")

    R1 = _matrix(raw["R1"], (3, 3), "R1")
    R2 = _matrix(raw["R2"], (3, 3), "R2")
    _check_rotation(R1, "R1")
    _check_rotation(R2, "R2")
    P1 = _matrix(raw["P1"], (3, 4), "P1")
    P2 = _matrix(raw["P2"], (3, 4), "P2")

    if abs(P2[1, 3]) > abs(P2[0, 3]):
        raise ValueError("Vertical stereo baseline is not supported")

    rt = R2 @ T
    if (
        rt[0] >= 0.0
        or abs(rt[1]) > 1e-5
        or abs(rt[2]) > 1e-5
        or float(np.linalg.norm(R2 @ R - R1)) > 1e-5
        or abs(P2[0, 3] / P2[0, 0] + baseline) > 1e-5
    ):
        raise ValueError("Inconsistent stereo R/T/R1/R2/P2 geometry")

    R1_exp, R2_exp, P1_exp, P2_exp, _, _, _ = cv2.stereoRectify(
        K1, D1, K2, D2, (int(size[0]), int(size[1])), R, T.reshape(3, 1),
        flags=cv2.CALIB_ZERO_DISPARITY, alpha=0,
    )
    if (
        float(np.linalg.norm(R1 - R1_exp)) > 1e-5
        or float(np.linalg.norm(R2 - R2_exp)) > 1e-5
        or float(np.linalg.norm(P1 - P1_exp)) > 1e-4
        or float(np.linalg.norm(P2 - P2_exp)) > 1e-4
    ):
        raise ValueError("Stale rectification matrices relative to K/D/R/T")

    Q: np.ndarray | None = None
    if raw.get("Q") is not None:
        Q = _matrix(raw["Q"], (4, 4), "Q")
        expected_q = np.array(
            [
                [1.0, 0.0, 0.0, -P1[0, 2]],
                [0.0, 1.0, 0.0, -P1[1, 2]],
                [0.0, 0.0, 0.0, P1[0, 0]],
                [0.0, 0.0, 1.0 / baseline, (P1[0, 2] - P2[0, 2]) / baseline],
            ],
            dtype=np.float64,
        )
        if float(np.linalg.norm(Q - expected_q)) > 1e-5:
            raise ValueError("Q is inconsistent with rectified projection")

    # Distinguish certified world_pose vs diagnostic_world_pose vs left_camera.
    Rcw: np.ndarray | None = None
    tcw: np.ndarray | None = None
    world_pose = raw.get("world_pose")
    diag_pose = raw.get("diagnostic_world_pose")

    if isinstance(world_pose, dict) and "Rcw" in world_pose and "tcw" in world_pose:
        Rcw = _matrix(world_pose["Rcw"], (3, 3), "world_pose.Rcw")
        _check_rotation(Rcw, "world_pose.Rcw")
        tcw = np.asarray(world_pose["tcw"], dtype=np.float64).reshape(3)
        if not np.isfinite(tcw).all():
            raise ValueError("Non-finite world_pose.tcw")
        wf = world_pose.get("world_frame")
        frame_id = wf.get("id", "certified_world") if isinstance(wf, dict) else "certified_world"
        coordinate_frame = "world"
        world_transform_available = True
        diagnostic_world = False
        world_pose_source = "world_pose"
        accuracy_validated = bool(world_pose.get("accuracy_validated", False))
    elif isinstance(diag_pose, dict) and "Rcw" in diag_pose and "tcw" in diag_pose:
        Rcw = _matrix(diag_pose["Rcw"], (3, 3), "diagnostic_world_pose.Rcw")
        _check_rotation(Rcw, "diagnostic_world_pose.Rcw")
        tcw = np.asarray(diag_pose["tcw"], dtype=np.float64).reshape(3)
        if not np.isfinite(tcw).all():
            raise ValueError("Non-finite diagnostic_world_pose.tcw")
        wf = diag_pose.get("world_frame")
        frame_id = wf.get("id", "diagnostic_world") if isinstance(wf, dict) else "diagnostic_world"
        coordinate_frame = "diagnostic_world"
        world_transform_available = True
        diagnostic_world = True
        world_pose_source = "diagnostic_world_pose"
        accuracy_validated = False
    else:
        coordinate_frame = "left_camera"
        world_transform_available = False
        diagnostic_world = False
        world_pose_source = None
        frame_id = "left_camera"
        accuracy_validated = False

    return StereoCalibration(
        sha256=digest,
        width=int(size[0]),
        height=int(size[1]),
        K1=K1,
        D1=D1,
        K2=K2,
        D2=D2,
        R=R,
        T=T,
        R1=R1,
        R2=R2,
        P1=P1,
        P2=P2,
        Q=Q,
        baseline_m=baseline,
        Rcw=Rcw,
        tcw=tcw,
        coordinate_frame=coordinate_frame,
        world_transform_available=world_transform_available,
        diagnostic_world=diagnostic_world,
        world_pose_source=world_pose_source,
        world_frame_id=str(frame_id),
        accuracy_validated=accuracy_validated,
    )


def camera_to_world(cam_xyz: np.ndarray, cal: StereoCalibration) -> np.ndarray | None:
    """Transform left-camera 3D point into world or diagnostic_world coordinates."""
    if not cal.world_transform_available or cal.Rcw is None or cal.tcw is None:
        return None
    return cal.Rcw.T @ (np.asarray(cam_xyz, dtype=np.float64).reshape(3) - cal.tcw)


def world_to_camera(world_xyz: np.ndarray, cal: StereoCalibration) -> np.ndarray | None:
    """Transform world or diagnostic_world 3D point into left-camera coordinates."""
    if not cal.world_transform_available or cal.Rcw is None or cal.tcw is None:
        return None
    return cal.Rcw @ np.asarray(world_xyz, dtype=np.float64).reshape(3) + cal.tcw


def project_camera(cam_xyz: np.ndarray, eye: str, cal: StereoCalibration) -> np.ndarray | None:
    """Project a left-camera 3D point into the specified eye image."""
    p = np.asarray(cam_xyz, dtype=np.float64).reshape(3)
    if not np.isfinite(p).all():
        return None
    if eye == "right":
        p = cal.R @ p + cal.T
    elif eye != "left":
        raise ValueError(f"Unsupported eye: {eye}")
    if p[2] <= 0.0:
        return None
    K = cal.K2 if eye == "right" else cal.K1
    D = cal.D2 if eye == "right" else cal.D1
    projected, _ = cv2.projectPoints(p.reshape(1, 1, 3), np.zeros(3), np.zeros(3), K, D)
    uv = projected.reshape(2)
    if not np.isfinite(uv).all():
        return None
    if uv[0] < 0.0 or uv[1] < 0.0 or uv[0] >= cal.width or uv[1] >= cal.height:
        return None
    return uv


def project_world(world_xyz: np.ndarray, eye: str, cal: StereoCalibration) -> np.ndarray | None:
    """Project a world or diagnostic_world 3D point into the specified eye image."""
    cam = world_to_camera(world_xyz, cal)
    if cam is None:
        return None
    return project_camera(cam, eye, cal)


def _reconstruct_cam(left_px: Sequence[float], right_px: Sequence[float], cal: StereoCalibration) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    al = cv2.undistortPoints(
        np.array([[left_px]], dtype=np.float64), cal.K1, cal.D1, R=cal.R1, P=cal.P1
    ).reshape(2)
    ar = cv2.undistortPoints(
        np.array([[right_px]], dtype=np.float64), cal.K2, cal.D2, R=cal.R2, P=cal.P2
    ).reshape(2)
    h = cv2.triangulatePoints(cal.P1, cal.P2, al.reshape(2, 1), ar.reshape(2, 1)).reshape(4)
    if not np.isfinite(h).all() or abs(float(h[3])) < 1e-12:
        raise ValueError("degenerate_homogeneous_point")
    rect = h[:3] / h[3]
    cam = cal.R1.T @ rect
    return cam, al, ar


@dataclass(frozen=True)
class BallCandidate:
    center: np.ndarray
    diameter_px: float
    confidence: float
    xyxy: tuple[float, float, float, float]
    sigma_px: float


@dataclass(frozen=True)
class StereoObservation:
    valid: bool
    reason: str
    left_px: np.ndarray | None = None
    right_px: np.ndarray | None = None
    camera_xyz: np.ndarray | None = None
    world_xyz: np.ndarray | None = None
    active_xyz: np.ndarray | None = None
    covariance: np.ndarray | None = None
    epipolar_error_px: float | None = None
    reprojection_error_px: float | None = None
    disparity_px: float | None = None
    left_index: int | None = None
    right_index: int | None = None


def triangulate_pair(
    left: BallCandidate,
    right: BallCandidate,
    cal: StereoCalibration,
    *,
    epipolar_px: float = THRESHOLDS["epipolar_px"],
    reprojection_px: float = THRESHOLDS["reprojection_px"],
    min_disparity_px: float = THRESHOLDS["min_disparity_px"],
    min_depth_m: float = THRESHOLDS["min_depth_m"],
    max_depth_m: float = THRESHOLDS["max_depth_m"],
    max_diameter_ratio: float = THRESHOLDS["max_diameter_ratio"],
    relaxed: bool = False,
) -> StereoObservation:
    """Triangulate one left/right ball pair with original stereo geometry gates."""
    if left.diameter_px > 0.0 and right.diameter_px > 0.0:
        ratio = max(left.diameter_px, right.diameter_px) / min(left.diameter_px, right.diameter_px)
        if not relaxed and ratio > max_diameter_ratio:
            return StereoObservation(valid=False, reason="diameter_mismatch")

    try:
        cam, al, ar = _reconstruct_cam(left.center, right.center, cal)
    except ValueError as err:
        return StereoObservation(valid=False, reason=str(err))

    epipolar = float(abs(al[1] - ar[1]))
    disparity = float(al[0] - ar[0])
    if not relaxed and epipolar > epipolar_px:
        return StereoObservation(
            valid=False, reason="epipolar_mismatch",
            epipolar_error_px=epipolar, disparity_px=disparity,
        )
    if abs(disparity) < (1e-9 if relaxed else min_disparity_px):
        return StereoObservation(
            valid=False, reason="low_disparity",
            epipolar_error_px=epipolar, disparity_px=disparity,
        )

    rcam = cal.R @ cam + cal.T
    if not np.isfinite(cam).all() or not np.isfinite(rcam).all():
        return StereoObservation(valid=False, reason="nonfinite_triangulation")
    floor = 1e-9 if relaxed else min_depth_m
    if cam[2] < floor or rcam[2] < floor or (not relaxed and cam[2] > max_depth_m):
        return StereoObservation(
            valid=False, reason="nonpositive_or_out_of_range_depth",
            epipolar_error_px=epipolar, disparity_px=disparity,
        )

    lp = project_camera(cam, "left", cal)
    rp = project_camera(cam, "right", cal)
    if lp is None or rp is None:
        return StereoObservation(
            valid=False, reason="projection_outside_image",
            epipolar_error_px=epipolar, disparity_px=disparity,
        )
    reproj = float(max(np.linalg.norm(lp - left.center), np.linalg.norm(rp - right.center)))
    if not relaxed and reproj > reprojection_px:
        return StereoObservation(
            valid=False, reason="reprojection_mismatch",
            epipolar_error_px=epipolar, reprojection_error_px=reproj, disparity_px=disparity,
        )

    world = camera_to_world(cam, cal)
    active = world if world is not None else cam

    # Numerical 3x4 pixel Jacobian matching trajectory/src/geometry.cpp.
    eps = 1e-3
    J = np.zeros((3, 4), dtype=np.float64)
    for idx in range(4):
        al_p = left.center.copy()
        ar_p = right.center.copy()
        al_m = left.center.copy()
        ar_m = right.center.copy()
        if idx < 2:
            al_p[idx] += eps
            al_m[idx] -= eps
        else:
            ar_p[idx - 2] += eps
            ar_m[idx - 2] -= eps
        cp, _, _ = _reconstruct_cam(al_p, ar_p, cal)
        cm, _, _ = _reconstruct_cam(al_m, ar_m, cal)
        if world is not None:
            cp = camera_to_world(cp, cal)
            cm = camera_to_world(cm, cal)
        J[:, idx] = (cp - cm) / (2.0 * eps)

    noise = np.diag([
        left.sigma_px ** 2, left.sigma_px ** 2,
        right.sigma_px ** 2, right.sigma_px ** 2,
    ])
    cov = J @ noise @ J.T + np.eye(3) * 1e-8
    cov = 0.5 * (cov + cov.T)

    return StereoObservation(
        valid=True,
        reason="ok",
        left_px=left.center.copy(),
        right_px=right.center.copy(),
        camera_xyz=cam,
        world_xyz=world,
        active_xyz=active,
        covariance=cov,
        epipolar_error_px=epipolar,
        reprojection_error_px=reproj,
        disparity_px=disparity,
    )


def _match_stereo(
    left_balls: Sequence[BallCandidate],
    right_balls: Sequence[BallCandidate],
    cal: StereoCalibration,
    predicted_active: np.ndarray | None,
    relaxed: bool = False,
) -> StereoObservation:
    if not left_balls or not right_balls:
        return StereoObservation(valid=False, reason="no_valid_stereo_pair")

    pred_l: np.ndarray | None = None
    pred_r: np.ndarray | None = None
    if predicted_active is not None:
        if cal.world_transform_available:
            pred_l = project_world(predicted_active, "left", cal)
            pred_r = project_world(predicted_active, "right", cal)
        else:
            pred_l = project_camera(predicted_active, "left", cal)
            pred_r = project_camera(predicted_active, "right", cal)

    raw_choices: list[tuple[float, float | None, int, int, StereoObservation]] = []
    last_reason = "no_valid_stereo_pair"
    for i, lb in enumerate(left_balls):
        for j, rb in enumerate(right_balls):
            obs = triangulate_pair(lb, rb, cal, relaxed=relaxed)
            if not obs.valid:
                last_reason = obs.reason
                continue
            base_cost = (
                float(obs.epipolar_error_px) / THRESHOLDS["epipolar_px"]
                + float(obs.reprojection_error_px) / THRESHOLDS["reprojection_px"]
            )
            if lb.diameter_px > 0.0 and rb.diameter_px > 0.0:
                base_cost += abs(math.log(lb.diameter_px / rb.diameter_px))
            gated_cost: float | None = None
            if not relaxed and pred_l is not None and pred_r is not None:
                dl = float(np.linalg.norm(lb.center - pred_l))
                dr = float(np.linalg.norm(rb.center - pred_r))
                if dl <= THRESHOLDS["prediction_gate_px"] and dr <= THRESHOLDS["prediction_gate_px"]:
                    gated_cost = base_cost + (dl + dr) / THRESHOLDS["prediction_gate_px"]
            raw_choices.append((base_cost, gated_cost, i, j, obs))

    if not raw_choices:
        return StereoObservation(valid=False, reason=last_reason)

    # Prefer prediction-gated pairs when any exist; otherwise retain ungated
    # pairs so the Kalman tracker can evaluate Mahalanobis gating & 3-frame reacquisition.
    gated = [(gc, i, j, obs) for _, gc, i, j, obs in raw_choices if gc is not None]
    if gated:
        choices = sorted(gated, key=lambda item: item[0])
    else:
        choices = sorted(((bc, i, j, obs) for bc, _, i, j, obs in raw_choices), key=lambda item: item[0])

    best_cost, best_i, best_j, best_obs = choices[0]
    for other_cost, _, _, other_obs in choices[1:]:
        dist = float(np.linalg.norm(other_obs.active_xyz - best_obs.active_xyz))
        if not relaxed and dist > THRESHOLDS["ambiguity_distance_m"] and (other_cost - best_cost) < THRESHOLDS["ambiguity_cost_margin"]:
            return StereoObservation(valid=False, reason="ambiguous_stereo_pairs")

    return StereoObservation(
        valid=True,
        reason="ok",
        left_px=best_obs.left_px,
        right_px=best_obs.right_px,
        camera_xyz=best_obs.camera_xyz,
        world_xyz=best_obs.world_xyz,
        active_xyz=best_obs.active_xyz,
        covariance=best_obs.covariance,
        epipolar_error_px=best_obs.epipolar_error_px,
        reprojection_error_px=best_obs.reprojection_error_px,
        disparity_px=best_obs.disparity_px,
        left_index=best_i,
        right_index=best_j,
    )


def _point_box_distance(point: Sequence[float], xyxy: Sequence[float]) -> float:
    x1, y1, x2, y2 = float(xyxy[0]), float(xyxy[1]), float(xyxy[2]), float(xyxy[3])
    dx = max(x1 - float(point[0]), 0.0, float(point[0]) - x2)
    dy = max(y1 - float(point[1]), 0.0, float(point[1]) - y2)
    return math.hypot(dx, dy)


def robust_fit(A: np.ndarray, b: np.ndarray, *, iterations: int = 10, scale_floor: float = 0.002) -> tuple[np.ndarray, float]:
    """Huber-weighted IRLS least squares matching app/algorithms/release_motion.py."""
    A = np.asarray(A, dtype=np.float64)
    b = np.asarray(b, dtype=np.float64)
    if b.ndim == 1:
        b = b[:, None]
    weights = np.ones(len(A), dtype=np.float64)
    c = np.linalg.lstsq(A, b, rcond=None)[0]
    for _ in range(iterations):
        residual = np.linalg.norm(A @ c - b, axis=1)
        med = float(np.median(residual))
        mad = float(np.median(np.abs(residual - med)))
        scale = max(scale_floor, 1.4826 * mad)
        weights = np.minimum(1.0, 1.5 * scale / np.maximum(residual, 1e-9))
        sw = np.sqrt(weights)[:, None]
        c = np.linalg.lstsq(A * sw, b * sw, rcond=None)[0]
    err2 = np.linalg.norm(A @ c - b, axis=1) ** 2
    loss = float(np.sum(weights * err2) / max(float(np.sum(weights)), 1e-12))
    return c, loss


def _solve_weighted_poly(times: np.ndarray, values: np.ndarray, weights: np.ndarray, degree: int) -> np.ndarray:
    sw = np.sqrt(weights)
    cols = [sw, sw * times]
    if degree == 2:
        cols.append(sw * times * times)
    A = np.column_stack(cols)
    return np.linalg.lstsq(A, sw * values, rcond=None)[0]


def _eval_flight(x_coef: Sequence[float], y_coef: Sequence[float], z_coef: Sequence[float], t: float) -> np.ndarray:
    return np.array(
        [
            x_coef[0] + x_coef[1] * t,
            y_coef[0] + y_coef[1] * t,
            z_coef[0] + z_coef[1] * t + z_coef[2] * t * t,
        ],
        dtype=np.float64,
    )


_ANALYSIS_CACHE_MAX_ENTRIES = 128


def _float_bits(value: Any) -> bytes:
    return struct.pack("!d", float(value))


def _array_bits(arr: Any) -> tuple[tuple[int, ...], bytes] | None:
    if arr is None:
        return None
    if isinstance(arr, np.ndarray) and arr.dtype == np.float64 and arr.flags.c_contiguous:
        return arr.shape, arr.tobytes()
    contiguous = np.ascontiguousarray(arr, dtype=np.float64)
    return contiguous.shape, contiguous.tobytes()


def _fit_cache_key(
    samples: Sequence[dict[str, Any]],
    release_interval: tuple[int, int] | None,
    held_world: np.ndarray | None,
    held_sigma_m: float,
    relaxed: bool,
) -> tuple[Any, ...]:
    sample_key = tuple(
        (
            bool(p.get("observed")),
            bool(p.get("fit_eligible", True)),
            _array_bits(p.get("world")),
            _float_bits(p.get("weight", 1.0)),
            int(p["timestamp_ns"]) if "timestamp_ns" in p and p["timestamp_ns"] is not None else None,
            int(p["pair_id"]) if "pair_id" in p and p["pair_id"] is not None else None,
        )
        for p in samples
    )
    rel_key = None if release_interval is None else (int(release_interval[0]), int(release_interval[1]))
    thresholds_key = (
        int(THRESHOLDS["min_fit_observations"]),
        _float_bits(THRESHOLDS["min_fit_span_s"]),
        _float_bits(THRESHOLDS["concave_z2_max"]),
        _float_bits(THRESHOLDS["max_fit_residual_rms_m"]),
    )
    return (
        sample_key,
        rel_key,
        _array_bits(held_world),
        _float_bits(held_sigma_m),
        bool(relaxed),
        thresholds_key,
    )


def _changepoint_cache_key(
    pre_apex_points: Sequence[dict[str, Any]],
    release_end_ns: int | None,
    require_bic_and_loo: bool,
) -> tuple[Any, ...]:
    pts_key = tuple(
        (
            int(p["pair_id"]),
            int(p["timestamp_ns"]),
            _float_bits(p["time_s"]),
            _array_bits(p.get("world")),
            bool(p.get("hand_known")),
            bool(p.get("near_hand")),
        )
        for p in pre_apex_points
    )
    thresholds_key = (
        int(THRESHOLDS["changepoint_min_before"]),
        int(THRESHOLDS["changepoint_min_after"]),
        _float_bits(THRESHOLDS["gravity_m_s2"]),
        _float_bits(THRESHOLDS["changepoint_max_rms_m"]),
        int(THRESHOLDS["loo_max_pair_diff"]),
    )
    return (
        pts_key,
        None if release_end_ns is None else int(release_end_ns),
        bool(require_bic_and_loo),
        thresholds_key,
    )


def _clone_fit_result(res: dict[str, Any]) -> dict[str, Any]:
    out = dict(res)
    for key in ("x_coefficients", "y_coefficients", "z_coefficients", "used_pair_ids"):
        if key in out and out[key] is not None:
            out[key] = list(out[key])
    for key in ("release_world", "apex_world", "release_velocity"):
        if key in out and isinstance(out[key], np.ndarray):
            out[key] = out[key].copy()
    return out


def _clone_changepoint_result(
    res: tuple[str, dict[str, Any] | None, str],
) -> tuple[str, dict[str, Any] | None, str]:
    status, cand, reason = res
    if cand is None:
        return status, None, reason
    out_cand = dict(cand)
    if "leave_one_out_pairs" in out_cand and out_cand["leave_one_out_pairs"] is not None:
        out_cand["leave_one_out_pairs"] = list(out_cand["leave_one_out_pairs"])
    return status, out_cand, reason


def fit_flight_curve(
    samples: Sequence[dict[str, Any]],
    release_interval: tuple[int, int] | None,
    *,
    held_world: np.ndarray | None = None,
    held_sigma_m: float = 0.0,
    relaxed: bool = False,
) -> dict[str, Any]:
    """Fit free-flight linear XY + quadratic Z parabola on observed 3D samples."""
    pts = [
        p for p in samples
        if p.get("observed") and p.get("fit_eligible", True) and p.get("world") is not None
        and np.isfinite(p["world"]).all() and float(p.get("weight", 1.0)) > 0.0
    ]
    if release_interval is not None:
        begin_ns, end_ns = int(release_interval[0]), int(release_interval[1])
        if begin_ns < 0 or end_ns < begin_ns:
            return {"valid": False, "reason": "invalid_release_interval"}
        pts = [p for p in pts if int(p["timestamp_ns"]) >= begin_ns]
        origin_ns = begin_ns + (end_ns - begin_ns) // 2
    else:
        if not pts:
            return {"valid": False, "reason": "insufficient_actual_observations"}
        origin_ns = int(pts[0]["timestamp_ns"])

    if len(pts) < THRESHOLDS["min_fit_observations"]:
        return {"valid": False, "reason": "insufficient_actual_observations"}
    for a, b in zip(pts, pts[1:]):
        if int(b["timestamp_ns"]) <= int(a["timestamp_ns"]) or int(b["pair_id"]) <= int(a["pair_id"]):
            return {"valid": False, "reason": "nonmonotonic_fit_samples"}

    t = np.array([(int(p["timestamp_ns"]) - origin_ns) * 1e-9 for p in pts], dtype=np.float64)
    if float(t[-1] - t[0]) < THRESHOLDS["min_fit_span_s"]:
        return {"valid": False, "reason": "insufficient_time_span"}

    xyz = np.array([p["world"] for p in pts], dtype=np.float64)
    base_w = np.array([min(float(p.get("weight", 1.0)), 1e6) for p in pts], dtype=np.float64)
    w = base_w.copy()

    x_coef = np.zeros(2, dtype=np.float64)
    y_coef = np.zeros(2, dtype=np.float64)
    z_coef = np.zeros(3, dtype=np.float64)
    for _ in range(8):
        x_coef = _solve_weighted_poly(t, xyz[:, 0], w, 1)
        y_coef = _solve_weighted_poly(t, xyz[:, 1], w, 1)
        z_coef = _solve_weighted_poly(t, xyz[:, 2], w, 2)
        pred = np.column_stack((
            x_coef[0] + x_coef[1] * t,
            y_coef[0] + y_coef[1] * t,
            z_coef[0] + z_coef[1] * t + z_coef[2] * t * t,
        ))
        res = np.linalg.norm(pred - xyz, axis=1)
        scale = max(1e-5, 1.4826 * float(np.median(res)))
        w = base_w * np.minimum(1.0, 1.5 * scale / np.maximum(res, 1e-12))

    if not np.isfinite(z_coef).all() or float(z_coef[2]) >= THRESHOLDS["concave_z2_max"]:
        return {"valid": False, "reason": "not_concave_flight"}

    apex_s = float(-z_coef[1] / (2.0 * z_coef[2]))
    first_t = float(t[0])
    last_t = float(t[-1])
    if not (max(0.0, first_t) < apex_s < last_t):
        return {"valid": False, "reason": "apex_not_bracketed_by_observations"}

    pred = np.column_stack((
        x_coef[0] + x_coef[1] * t,
        y_coef[0] + y_coef[1] * t,
        z_coef[0] + z_coef[1] * t + z_coef[2] * t * t,
    ))
    err = np.linalg.norm(pred - xyz, axis=1)
    rms = float(math.sqrt(float(np.sum(w * err * err)) / max(float(np.sum(w)), 1e-12)))
    if not relaxed and rms > THRESHOLDS["max_fit_residual_rms_m"]:
        return {"valid": False, "reason": "fit_residual_high", "residual_rms_m": rms}

    sigma = float(max(math.sqrt(1.0 / max(float(p.get("weight", 1.0)), 1e-12)) for p in pts))
    release_offset_s = 0.0
    release_refined = False
    release_method = "interval_midpoint" if release_interval is not None else "first_visible_ascending_point"

    if release_interval is not None and held_world is not None and np.isfinite(held_world).all():
        lo = (int(release_interval[0]) - origin_ns) * 1e-9
        hi = (int(release_interval[1]) - origin_ns) * 1e-9
        a_q, b_q, c_q = float(z_coef[2]), float(z_coef[1]), float(z_coef[0] - held_world[2])
        disc = b_q * b_q - 4.0 * a_q * c_q
        if disc >= 0.0:
            sqrt_disc = math.sqrt(disc)
            for root in ((-b_q + sqrt_disc) / (2.0 * a_q), (-b_q - sqrt_disc) / (2.0 * a_q)):
                if z_coef[1] + 2.0 * z_coef[2] * root <= 0.0:
                    continue
                if lo - 1e-6 <= root <= hi + 1e-6:
                    release_offset_s = float(min(max(root, lo), hi))
                    release_refined = True
                    release_method = "held_height_intersection"
                    break
                constrained = float(min(max(root, lo), hi))
                z_at = float(_eval_flight(x_coef, y_coef, z_coef, constrained)[2])
                if hi > lo and abs(root - constrained) <= (hi - lo) and abs(z_at - float(held_world[2])) <= 2.0 * (sigma + held_sigma_m):
                    release_offset_s = constrained
                    release_refined = True
                    release_method = "held_height_constrained_with_declared_noise"
                    break

    release_world = _eval_flight(x_coef, y_coef, z_coef, release_offset_s)
    apex_world = _eval_flight(x_coef, y_coef, z_coef, apex_s)
    height_m = float(apex_world[2] - release_world[2])
    if height_m <= 0.0 or not math.isfinite(height_m):
        return {"valid": False, "reason": "nonpositive_height"}

    if release_interval is not None:
        z0 = float(_eval_flight(x_coef, y_coef, z_coef, (int(release_interval[0]) - origin_ns) * 1e-9)[2])
        z1 = float(_eval_flight(x_coef, y_coef, z_coef, (int(release_interval[1]) - origin_ns) * 1e-9)[2])
        margin = 2.0 * (rms + sigma + held_sigma_m)
        height_low_m = float(max(0.0, apex_world[2] - max(z0, z1) - margin))
        height_high_m = float(apex_world[2] - min(z0, z1) + margin)
    else:
        height_low_m = None
        height_high_m = None

    rel_vel = np.array(
        [float(x_coef[1]), float(y_coef[1]), float(z_coef[1] + 2.0 * z_coef[2] * release_offset_s)],
        dtype=np.float64,
    )
    delta = apex_world - release_world
    chord_angle = math.degrees(math.atan2(math.hypot(float(delta[0]), float(delta[1])), height_m))
    vel_angle = math.degrees(math.atan2(math.hypot(float(rel_vel[0]), float(rel_vel[1])), float(rel_vel[2])))

    return {
        "valid": True,
        "reason": "ok",
        "origin_ns": int(origin_ns),
        "x_coefficients": [float(x_coef[0]), float(x_coef[1])],
        "y_coefficients": [float(y_coef[0]), float(y_coef[1])],
        "z_coefficients": [float(z_coef[0]), float(z_coef[1]), float(z_coef[2])],
        "apex_s": apex_s,
        "release_offset_s": float(release_offset_s),
        "release_refined": release_refined,
        "release_method": release_method,
        "residual_rms_m": rms,
        "measurement_sigma_m": sigma,
        "height_m": height_m,
        "height_low_m": height_low_m,
        "height_high_m": height_high_m,
        "chord_angle_deg": float(chord_angle),
        "velocity_angle_deg": float(vel_angle),
        "release_world": release_world,
        "apex_world": apex_world,
        "release_velocity": rel_vel,
        "used_pair_ids": [int(p["pair_id"]) for p in pts],
    }


def _profile_changepoints(points: Sequence[dict[str, Any]], *, drop: int | None = None) -> list[dict[str, Any]]:
    """Piecewise C1 contact-to-ballistic changepoint profile (release_motion.profile)."""
    pts = sorted(points, key=lambda p: int(p["timestamp_ns"]))
    n = len(pts)
    min_before = int(THRESHOLDS["changepoint_min_before"])
    min_after = int(THRESHOLDS["changepoint_min_after"])
    if n <= min_before + min_after:
        return []
    t = np.array([int(p["timestamp_ns"]) for p in pts], dtype=np.float64) * 1e-9
    xyz = np.array([p["world"] for p in pts], dtype=np.float64)
    idx = np.array([i for i in range(n) if i != drop], dtype=np.int64)
    g = -float(THRESHOLDS["gravity_m_s2"])
    candidates: list[dict[str, Any]] = []
    for k in range(min_before, n - min_after):
        if k == drop:
            continue
        u = t[idx] - t[k]
        before = np.minimum(u, 0.0)
        A = np.column_stack((np.ones(len(u)), u, before ** 2, before ** 3))
        known = np.column_stack((np.zeros(len(u)), np.zeros(len(u)), 0.5 * g * u * u))
        c, loss = robust_fit(A, xyz[idx] - known)
        pre_accel = float(g + 2.0 * c[2, 2])
        vz = float(c[1, 2])
        if pre_accel < g or vz <= 0.0:
            continue
        candidates.append(
            {
                "index": k,
                "pair_id": int(pts[k]["pair_id"]),
                "timestamp_ns": int(pts[k]["timestamp_ns"]),
                "time_s": float(pts[k]["time_s"]),
                "weighted_rms_m": float(math.sqrt(max(loss, 0.0))),
                "vertical_velocity_m_s": vz,
                "before_vertical_acceleration_m_s2": pre_accel,
            }
        )
    candidates.sort(key=lambda item: item["weighted_rms_m"])
    return candidates


def _changepoint_bic_gain(points: Sequence[dict[str, Any]], candidate_ns: int) -> float:
    """BIC gain of contact+ballistic model vs pure ballistic null (motion_recovery._bic)."""
    t = np.array([int(p["timestamp_ns"]) - int(candidate_ns) for p in points], dtype=np.float64) * 1e-9
    xyz = np.array([p["world"] for p in points], dtype=np.float64)
    half_g = 0.5 * float(THRESHOLDS["gravity_m_s2"])
    target = xyz - np.column_stack((np.zeros_like(t), np.zeros_like(t), -half_g * t * t))
    null = np.column_stack((np.ones(len(t)), t))
    contact = np.column_stack((null, np.minimum(t, 0.0) ** 2, np.minimum(t, 0.0) ** 3))
    _, null_loss = robust_fit(null, target)
    _, contact_loss = robust_fit(contact, target)
    n3 = 3 * len(t)
    return float(n3 * math.log(max(null_loss, 1e-12) / max(contact_loss, 1e-12)) - 7.0 * math.log(n3))


def find_motion_changepoint(
    pre_apex_points: Sequence[dict[str, Any]],
    *,
    release_end_ns: int | None = None,
    require_bic_and_loo: bool = False,
) -> tuple[str, dict[str, Any] | None, str]:
    """Identify physical palm-release changepoint on pre-apex observed points.

    Returns (motion_status, candidate_dict_or_None, reason).
    """
    pts = sorted(pre_apex_points, key=lambda p: int(p["timestamp_ns"]))
    if len(pts) <= int(THRESHOLDS["changepoint_min_before"]) + int(THRESHOLDS["changepoint_min_after"]):
        return "insufficient_evidence", None, "insufficient_pre_apex_observations"

    candidates = _profile_changepoints(pts)
    if not candidates:
        return "insufficient_evidence", None, "no_valid_kinematic_changepoint"

    loo_top_pair: dict[int, int | None] = {}
    for cand in candidates:
        if cand["weighted_rms_m"] > THRESHOLDS["changepoint_max_rms_m"]:
            continue
        if release_end_ns is not None and int(cand["timestamp_ns"]) > int(release_end_ns):
            continue
        idx = int(cand["index"])
        # When hand boxes exist, verify contact context before/after changepoint.
        has_any_hand = any(p.get("hand_known") for p in pts)
        if has_any_hand:
            touching = [p for p in pts[: idx + 1] if p.get("near_hand")]
            separated = [p for p in pts[idx + 1 :] if p.get("hand_known") and not p.get("near_hand")]
            if not touching or not separated:
                continue

        bic_gain = _changepoint_bic_gain(pts, int(cand["timestamp_ns"]))
        if require_bic_and_loo:
            if bic_gain <= 0.0:
                continue
            loo_ids: list[int] = []
            for j in range(len(pts)):
                if j == idx:
                    continue
                if j not in loo_top_pair:
                    sub = _profile_changepoints(pts, drop=j)
                    loo_top_pair[j] = int(sub[0]["pair_id"]) if sub else None
                top_pid = loo_top_pair[j]
                if top_pid is not None:
                    loo_ids.append(top_pid)
            if not loo_ids or max(abs(pid - int(cand["pair_id"])) for pid in loo_ids) > THRESHOLDS["loo_max_pair_diff"]:
                continue
            boundary_limited = idx == int(THRESHOLDS["changepoint_min_before"])
            out_cand = {
                "pair_id": int(cand["pair_id"]),
                "timestamp_ns": int(cand["timestamp_ns"]),
                "time_s": float(cand["time_s"]),
                "weighted_rms_m": float(cand["weighted_rms_m"]),
                "vertical_velocity_m_s": float(cand["vertical_velocity_m_s"]),
                "before_vertical_acceleration_m_s2": float(cand["before_vertical_acceleration_m_s2"]),
                "ballistic_vs_contact_bic_gain": float(bic_gain),
                "leave_one_out_pairs": loo_ids,
                "search_boundary_limited": boundary_limited,
            }
            if boundary_limited:
                return "candidate_only", out_cand, "changepoint_at_earliest_search_boundary"
            return "estimated", out_cand, "ok"

        out_cand = {
            "pair_id": int(cand["pair_id"]),
            "timestamp_ns": int(cand["timestamp_ns"]),
            "time_s": float(cand["time_s"]),
            "weighted_rms_m": float(cand["weighted_rms_m"]),
            "vertical_velocity_m_s": float(cand["vertical_velocity_m_s"]),
            "before_vertical_acceleration_m_s2": float(cand["before_vertical_acceleration_m_s2"]),
            "ballistic_vs_contact_bic_gain": float(bic_gain),
        }
        return "estimated", out_cand, "ok"

    return "insufficient_evidence", None, "no_changepoint_satisfying_constraints"


class _KalmanTracker:
    """6-DOF constant-velocity / ballistic Kalman tracker (trajectory/src/tracking.cpp)."""

    def __init__(self) -> None:
        self.g = float(THRESHOLDS["gravity_m_s2"])
        self.max_gap_s = float(THRESHOLDS["max_gap_s"])
        self.gate_squared = float(THRESHOLDS["gate_squared"])
        self.accel_noise = float(THRESHOLDS["acceleration_noise_m_s2"])
        self.init_vel_var = float(THRESHOLDS["initial_velocity_variance"])
        self.track_id = 0
        self.was_active = False
        self.clear()

    def clear(self) -> None:
        self.initialized = False
        self.state: np.ndarray | None = None
        self.cov: np.ndarray | None = None
        self.last_pair_id: int | None = None
        self.last_time_s: float | None = None
        self.last_obs_pair_id: int | None = None
        self.last_obs_time_s: float | None = None
        self.last_obs_pos: np.ndarray | None = None
        self.last_flight = False
        self.rejected_streak = 0
        self.last_rejected_pos: np.ndarray | None = None
        self.last_rejected_time_s: float | None = None

    @staticmethod
    def _F(dt: float) -> np.ndarray:
        F = np.eye(6, dtype=np.float64)
        F[0, 3] = dt
        F[1, 4] = dt
        F[2, 5] = dt
        return F

    def _gravity_vec(self, dt: float, free_flight: bool) -> np.ndarray:
        b = np.zeros(6, dtype=np.float64)
        if free_flight:
            b[2] = -0.5 * self.g * dt * dt
            b[5] = -self.g * dt
        return b

    def predict(self, time_s: float, free_flight: bool) -> np.ndarray | None:
        if not self.initialized or self.state is None or self.last_time_s is None or self.last_obs_time_s is None:
            return None
        dt = time_s - self.last_time_s
        age = time_s - self.last_obs_time_s
        if dt <= 0.0 or dt > self.max_gap_s or age > self.max_gap_s:
            return None
        prior = self._F(dt) @ self.state + self._gravity_vec(dt, free_flight)
        return prior[:3].copy()

    def reset_after_contact(self, prev_pos: np.ndarray, prev_t: float, curr_pos: np.ndarray, curr_t: float, cov: np.ndarray, pair_id: int, free_flight: bool) -> bool:
        dt = curr_t - prev_t
        if dt <= 0.0 or dt > THRESHOLDS["reacquire_max_dt_s"]:
            return False
        vel = (curr_pos - prev_pos) / dt
        if float(np.linalg.norm(vel)) > THRESHOLDS["reacquire_max_speed_m_s"]:
            return False
        if free_flight:
            vel[2] -= 0.5 * self.g * dt
        self.clear()
        self.state = np.concatenate((curr_pos, vel))
        self.cov = np.eye(6, dtype=np.float64)
        self.cov[:3, :3] = cov
        self.last_pair_id = self.last_obs_pair_id = pair_id
        self.last_time_s = self.last_obs_time_s = curr_t
        self.last_obs_pos = curr_pos.copy()
        self.initialized = True
        self.last_flight = free_flight
        return True

    def update(
        self,
        pair_id: int,
        time_s: float,
        obs_pos: np.ndarray | None,
        obs_cov: np.ndarray | None,
        free_flight: bool,
    ) -> dict[str, Any]:
        reset = False
        dt = 0.0
        reason = ""

        if self.initialized and self.last_time_s is not None and self.last_obs_time_s is not None:
            dt = time_s - self.last_time_s
            age = time_s - self.last_obs_time_s
            if dt > self.max_gap_s or age > self.max_gap_s:
                self.clear()
                reset = True
                reason = "gap_reset"

        if not self.initialized:
            if obs_pos is None or obs_cov is None:
                self.was_active = False
                return {
                    "accepted": False,
                    "reset": reset,
                    "track_state": "invalid",
                    "track_reason": "gap_reset_no_observation" if reset else "uninitialized",
                    "track_id": None,
                    "filtered": None,
                    "predicted": None,
                    "velocity": None,
                    "dt_s": float(dt),
                    "innovation_squared": None,
                }
            self.state = np.zeros(6, dtype=np.float64)
            self.state[:3] = obs_pos
            self.cov = np.eye(6, dtype=np.float64) * self.init_vel_var
            self.cov[:3, :3] = obs_cov
            self.last_pair_id = self.last_obs_pair_id = pair_id
            self.last_time_s = self.last_obs_time_s = time_s
            self.last_obs_pos = obs_pos.copy()
            self.last_flight = free_flight
            self.initialized = True
            self.track_id += 1
            self.was_active = True
            return {
                "accepted": True,
                "reset": reset,
                "track_state": "observed",
                "track_reason": reason or "initialized",
                "track_id": self.track_id,
                "filtered": obs_pos.copy(),
                "predicted": None,
                "velocity": np.zeros(3, dtype=np.float64),
                "dt_s": float(dt),
                "innovation_squared": 0.0,
            }

        assert self.state is not None and self.cov is not None
        if (
            obs_pos is not None
            and free_flight
            and not self.last_flight
            and self.last_obs_pair_id == self.last_pair_id
            and self.last_obs_pos is not None
            and dt > 0.0
        ):
            v = (obs_pos - self.last_obs_pos) / dt
            v[2] += 0.5 * self.g * dt
            self.state[3:6] = v
            for axis in range(3):
                self.cov[axis + 3, axis + 3] = 1.0
            reason = "flight_transition"

        self.last_flight = free_flight
        F = self._F(dt)
        prior = F @ self.state + self._gravity_vec(dt, free_flight)
        a2 = self.accel_noise * self.accel_noise
        Q = np.zeros((6, 6), dtype=np.float64)
        for axis in range(3):
            Q[axis, axis] = a2 * (dt ** 4) / 4.0
            Q[axis, axis + 3] = Q[axis + 3, axis] = a2 * (dt ** 3) / 2.0
            Q[axis + 3, axis + 3] = a2 * (dt ** 2)
        prior_cov = F @ self.cov @ F.T + Q
        predicted = prior[:3].copy()
        self.state = prior
        self.cov = prior_cov
        self.last_pair_id = pair_id
        self.last_time_s = time_s

        accepted = False
        filtered: np.ndarray | None = None
        innov_sq: float | None = None

        if obs_pos is not None and obs_cov is not None:
            H = np.zeros((3, 6), dtype=np.float64)
            H[0, 0] = H[1, 1] = H[2, 2] = 1.0
            innovation = obs_pos - prior[:3]
            S = prior_cov[:3, :3] + obs_cov
            S_inv = np.linalg.pinv(S)
            innov_sq = float(innovation.T @ S_inv @ innovation)
            if innov_sq <= self.gate_squared:
                K = prior_cov @ H.T @ S_inv
                self.state = prior + K @ innovation
                I_KH = np.eye(6) - K @ H
                self.cov = I_KH @ prior_cov @ I_KH.T + K @ obs_cov @ K.T
                self.cov = 0.5 * (self.cov + self.cov.T)
                self.last_obs_pair_id = pair_id
                self.last_obs_time_s = time_s
                self.last_obs_pos = obs_pos.copy()
                self.rejected_streak = 0
                self.last_rejected_pos = None
                self.last_rejected_time_s = None
                filtered = self.state[:3].copy()
                accepted = True
                reason = reason or "updated"
            else:
                reason = "outlier_rejected"
                rej_dt = (time_s - self.last_rejected_time_s) if self.last_rejected_time_s is not None else 0.0
                coherent = (
                    self.last_rejected_pos is not None
                    and 0.0 < rej_dt <= THRESHOLDS["reacquire_max_dt_s"]
                    and float(np.linalg.norm(obs_pos - self.last_rejected_pos)) / rej_dt < THRESHOLDS["reacquire_max_speed_m_s"]
                )
                self.rejected_streak = (self.rejected_streak + 1) if coherent else 1
                if self.rejected_streak >= THRESHOLDS["reacquire_streak"] and self.last_rejected_pos is not None:
                    vel = (obs_pos - self.last_rejected_pos) / rej_dt
                    if free_flight:
                        vel[2] -= 0.5 * self.g * rej_dt
                    self.state = np.concatenate((obs_pos, vel))
                    self.cov = np.eye(6, dtype=np.float64)
                    self.cov[:3, :3] = obs_cov
                    self.last_obs_pair_id = pair_id
                    self.last_obs_time_s = time_s
                    self.last_obs_pos = obs_pos.copy()
                    filtered = obs_pos.copy()
                    accepted = True
                    reset = True
                    self.track_id += 1
                    reason = "reacquired_after_three_observations"
                    self.rejected_streak = 0
                self.last_rejected_pos = obs_pos.copy()
                self.last_rejected_time_s = time_s
        else:
            reason = "prediction_only"

        track_state = "observed" if accepted else "predicted"
        self.was_active = True
        return {
            "accepted": accepted,
            "reset": reset,
            "track_state": track_state,
            "track_reason": reason,
            "track_id": self.track_id,
            "filtered": filtered,
            "predicted": predicted,
            "velocity": self.state[3:6].copy(),
            "dt_s": float(dt),
            "innovation_squared": innov_sq,
        }


class Measurement:
    """Online stereo geometry, tracking, and serve-toss kinematics engine."""

    def __init__(self, calibration_path: str | Path, *, field_diagnostic: bool = False,
                 pixel_release: bool = False) -> None:
        self.calibration_path = Path(calibration_path)
        self.cal = load_calibration(self.calibration_path)
        self.version = _load_profile_version()
        self.tracker = _KalmanTracker()
        self.field_diagnostic = field_diagnostic
        self._pixel_release = None
        if pixel_release:
            from pixel_release import PixelRelease
            self._pixel_release = PixelRelease()
        if field_diagnostic:
            self.tracker.gate_squared = PROFILE["field_kalman_gate_squared"]
        self.reset()

    def reset(self) -> None:
        """Reset stream history while keeping the validated calibration."""
        self.tracker.clear()
        self.tracker.track_id = 0
        self.tracker.was_active = False
        self._prev_pair_id: int | None = None
        self._prev_time_s: float | None = None
        self._event_id = 1
        self._window: list[dict[str, Any]] = []
        self._in_free_flight = False
        self._latest_valid_flight: dict[str, Any] | None = None
        self._last_contact_reset_pair: int | None = None
        self._fit_cache: OrderedDict[Any, dict[str, Any]] = OrderedDict()
        self._changepoint_cache: OrderedDict[Any, tuple[str, dict[str, Any] | None, str]] = OrderedDict()
        if self._pixel_release is not None:
            self._pixel_release.clear()

    def _fit_flight_curve_cached(
        self,
        samples: Sequence[dict[str, Any]],
        release_interval: tuple[int, int] | None,
        *,
        held_world: np.ndarray | None = None,
        held_sigma_m: float = 0.0,
        relaxed: bool = False,
    ) -> dict[str, Any]:
        try:
            key = _fit_cache_key(samples, release_interval, held_world, held_sigma_m, relaxed)
        except (TypeError, ValueError):
            return fit_flight_curve(
                samples,
                release_interval,
                held_world=held_world,
                held_sigma_m=held_sigma_m,
                relaxed=relaxed,
            )
        cached = self._fit_cache.get(key)
        if cached is not None:
            self._fit_cache.move_to_end(key)
            return _clone_fit_result(cached)
        result = fit_flight_curve(
            samples,
            release_interval,
            held_world=held_world,
            held_sigma_m=held_sigma_m,
            relaxed=relaxed,
        )
        self._fit_cache[key] = _clone_fit_result(result)
        if len(self._fit_cache) > _ANALYSIS_CACHE_MAX_ENTRIES:
            self._fit_cache.popitem(last=False)
        return result

    def _find_motion_changepoint_cached(
        self,
        pre_apex_points: Sequence[dict[str, Any]],
        *,
        release_end_ns: int | None = None,
        require_bic_and_loo: bool = False,
    ) -> tuple[str, dict[str, Any] | None, str]:
        try:
            key = _changepoint_cache_key(pre_apex_points, release_end_ns, require_bic_and_loo)
        except (TypeError, ValueError):
            return find_motion_changepoint(
                pre_apex_points,
                release_end_ns=release_end_ns,
                require_bic_and_loo=require_bic_and_loo,
            )
        cached = self._changepoint_cache.get(key)
        if cached is not None:
            self._changepoint_cache.move_to_end(key)
            return _clone_changepoint_result(cached)
        result = find_motion_changepoint(
            pre_apex_points,
            release_end_ns=release_end_ns,
            require_bic_and_loo=require_bic_and_loo,
        )
        self._changepoint_cache[key] = _clone_changepoint_result(result)
        if len(self._changepoint_cache) > _ANALYSIS_CACHE_MAX_ENTRIES:
            self._changepoint_cache.popitem(last=False)
        return result

    def _parse_eye(self, detections: Sequence[dict[str, Any]] | None) -> tuple[list[BallCandidate], list[tuple[float, float, float, float]], list[tuple[float, float, float, float]]]:
        if detections is None:
            return [], [], []
        if not isinstance(detections, Sequence) or isinstance(detections, (str, bytes)):
            raise ValueError("Eye detections must be a sequence of dicts")

        raw_balls: list[BallCandidate] = []
        hands: list[tuple[float, float, float, float]] = []
        rackets: list[tuple[float, float, float, float]] = []

        for item in detections:
            if not isinstance(item, dict):
                continue
            label = item.get("label")
            if label not in SUPPORTED_LABELS:
                continue
            conf = item.get("confidence")
            if not _is_finite_number(conf):
                continue
            conf_f = float(conf)
            if not (0.0 <= conf_f <= 1.0):
                continue
            xyxy = item.get("xyxy")
            if not isinstance(xyxy, Sequence) or len(xyxy) != 4 or not all(_is_finite_number(v) for v in xyxy):
                continue
            x1, y1, x2, y2 = (float(xyxy[0]), float(xyxy[1]), float(xyxy[2]), float(xyxy[3]))
            if x2 <= x1 or y2 <= y1:
                continue
            if x1 < 0.0 or y1 < 0.0 or x2 > self.cal.width or y2 > self.cal.height:
                continue

            if label == "ball":
                if conf_f < THRESHOLDS["min_ball_confidence"]:
                    continue
                cx = 0.5 * (x1 + x2)
                cy = 0.5 * (y1 + y2)
                if cx >= self.cal.width or cy >= self.cal.height:
                    continue
                diam = math.sqrt((x2 - x1) * (y2 - y1))
                raw_balls.append(
                    BallCandidate(
                        center=np.array([cx, cy], dtype=np.float64),
                        diameter_px=diam,
                        confidence=conf_f,
                        xyxy=(x1, y1, x2, y2),
                        sigma_px=float(THRESHOLDS["box_sigma_px"]),
                    )
                )
            elif label == "hand":
                if conf_f >= THRESHOLDS["min_semantic_confidence"]:
                    hands.append((x1, y1, x2, y2))
            elif label == "racket":
                if conf_f >= THRESHOLDS["min_semantic_confidence"]:
                    rackets.append((x1, y1, x2, y2))

        raw_balls.sort(key=lambda b: -b.confidence)
        balls: list[BallCandidate] = []
        for cand in raw_balls:
            if any(float(np.linalg.norm(cand.center - prev.center)) < THRESHOLDS["duplicate_center_px"] for prev in balls):
                continue
            balls.append(cand)
            if len(balls) >= THRESHOLDS["max_candidates_per_eye"]:
                break
        return balls, hands, rackets

    def _empty_events(self, status: str, reason: str) -> dict[str, Any]:
        return {
            "event_id": self._event_id,
            "status": status,
            "reason": reason,
            "fit_valid": False,
            "release_valid": False,
            "measurement_available": False,
            "measurement_estimated": False,
            "motion_status": "unavailable" if status == "unavailable" else "insufficient_evidence",
            "release_method": None,
            "release": None,
            "apex": None,
            "contact": None,
            "release_world_m": None,
            "apex_world_m": None,
            "release_velocity_m_s": None,
            "release_speed_m_s": None,
            "height_m": None,
            "height_cm": None,
            "height_low_m": None,
            "height_high_m": None,
            "angle_deg": None,
            "chord_angle_from_vertical_deg": None,
            "launch_velocity_angle_from_vertical_deg": None,
            "fit_origin_ns": None,
            "release_offset_s": None,
            "apex_s": None,
            "x_coefficients": None,
            "y_coefficients": None,
            "z_coefficients": None,
            "fit_residual_rms_m": None,
            "used_pair_ids": [],
            "predictions_used_for_fit": False,
            "accuracy_validated": self.cal.accuracy_validated,
            "diagnostic_world": self.cal.diagnostic_world,
            "world_frame_id": self.cal.world_frame_id,
            "candidate": None,
        }

    def _best_effort_fallback(
        self,
        events: dict[str, Any],
        observed_pts: Sequence[dict[str, Any]],
        fit_dict: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """Provide explicitly-labelled best-effort estimates without relabelling validity."""
        if not (fit_dict and fit_dict.get("valid")):
            for j in range(len(observed_pts)-1, 0, -1):
                gap_ns = observed_pts[j]["timestamp_ns"] - observed_pts[j-1]["timestamp_ns"]
                if gap_ns > THRESHOLDS["max_observation_gap_s"] * 1e9:
                    observed_pts = observed_pts[j:]
                    break
        if not observed_pts:
            events["output_status"] = "no_observations"
            return events
        if len(observed_pts) < 2:
            events["output_status"] = "point_only"
            return events

        # If we already have a strict observed free-flight fit without hand release:
        if fit_dict and fit_dict.get("valid"):
            origin_ns = int(fit_dict["origin_ns"])
            x_c = fit_dict["x_coefficients"]
            y_c = fit_dict["y_coefficients"]
            z_c = fit_dict["z_coefficients"]
            apex_s = float(fit_dict["apex_s"])
            apex_world = np.asarray(fit_dict["apex_world"], dtype=np.float64)
            apex_ns = int(round(origin_ns + apex_s * 1e9))
            strict = True
            rms = float(fit_dict["residual_rms_m"])
            used_ids = list(fit_dict["used_pair_ids"])
        else:
            # Short visible arc fallback (matching app/algorithms/best_effort.py).
            origin_ns = int(observed_pts[0]["timestamp_ns"])
            t = np.array([(int(p["timestamp_ns"]) - origin_ns) * 1e-9 for p in observed_pts], dtype=np.float64)
            xyz = np.array([p["world"] for p in observed_pts], dtype=np.float64)
            A = np.column_stack((np.ones(len(t)), t))
            xy = np.linalg.lstsq(A, xyz[:, :2], rcond=None)[0]
            half_g = 0.5 * float(THRESHOLDS["gravity_m_s2"])
            z01 = np.linalg.lstsq(A, xyz[:, 2] + half_g * t * t, rcond=None)[0]
            z_vec = np.array([z01[0], z01[1], -half_g], dtype=np.float64)
            if len(observed_pts) >= 3:
                free = np.linalg.lstsq(np.column_stack((A, t * t)), xyz[:, 2], rcond=None)[0]
                if np.isfinite(free).all() and float(free[2]) < -0.05:
                    z_vec = free
            x_c = [float(xy[0, 0]), float(xy[1, 0])]
            y_c = [float(xy[0, 1]), float(xy[1, 1])]
            z_c = [float(z_vec[0]), float(z_vec[1]), float(z_vec[2])]
            apex_s = float(-z_c[1] / (2.0 * z_c[2]))
            apex_world = _eval_flight(x_c, y_c, z_c, apex_s)
            apex_ns = int(round(origin_ns + apex_s * 1e9))
            curve = np.column_stack((A @ xy, np.column_stack((A, t * t)) @ z_vec))
            rms = float(math.sqrt(float(np.mean(np.sum((curve - xyz) ** 2, axis=1)))))
            used_ids = [int(p["pair_id"]) for p in observed_pts]
            strict = False

        rising = [p for p in observed_pts if int(p["timestamp_ns"]) <= apex_ns]
        if rising:
            cand_pt = rising[0]
            dt = (int(cand_pt["timestamp_ns"]) - origin_ns) * 1e-9
            release_world = _eval_flight(x_c, y_c, z_c, dt)
            height_m = float(apex_world[2] - release_world[2])
            method = "first_visible_ascending_point"
            rel_vel = np.array([x_c[1], y_c[1], z_c[1] + 2.0 * z_c[2] * dt], dtype=np.float64)
            rel_pair = int(cand_pt["pair_id"])
            rel_ns = int(cand_pt["timestamp_ns"])
            rel_time_s = float(cand_pt["time_s"])
        else:
            height_m = -1.0
            release_world = np.zeros(3)
            method = "visible_span"
            rel_vel = None
            rel_pair = int(observed_pts[0]["pair_id"])
            rel_ns = int(observed_pts[0]["timestamp_ns"])
            rel_time_s = float(observed_pts[0]["time_s"])

        bracketed = int(observed_pts[0]["timestamp_ns"]) <= apex_ns <= int(observed_pts[-1]["timestamp_ns"])
        if height_m <= 0.0 or not math.isfinite(height_m) or not bracketed:
            low = min(observed_pts, key=lambda p: float(p["world"][2]))
            high = max(observed_pts, key=lambda p: float(p["world"][2]))
            release_world = np.asarray(low["world"], dtype=np.float64)
            apex_world = np.asarray(high["world"], dtype=np.float64)
            height_m = float(apex_world[2] - release_world[2])
            if height_m <= 0.0 or not math.isfinite(height_m):
                events["output_status"] = "point_only"
                return events
            apex_ns = int(high["timestamp_ns"])
            apex_s = (apex_ns - origin_ns) * 1e-9
            method = "visible_span"
            rel_vel = None
            rel_pair = int(low["pair_id"])
            rel_ns = int(low["timestamp_ns"])
            rel_time_s = float(low["time_s"])

        horiz = float(np.linalg.norm(apex_world[:2] - release_world[:2]))
        angle_deg = float(math.degrees(math.atan2(horiz, height_m)))
        vel_angle: float | None = None
        rel_speed: float | None = None
        if rel_vel is not None and float(rel_vel[2]) > 0.0:
            rel_speed = float(np.linalg.norm(rel_vel))
            vel_angle = float(math.degrees(math.atan2(math.hypot(float(rel_vel[0]), float(rel_vel[1])), float(rel_vel[2]))))

        events.update(
            {
                "status": "estimated",
                "fit_valid": strict,
                "release_valid": False,
                "measurement_available": True,
                "measurement_estimated": True,
                "release_method": method,
                "output_status": "estimated",
                "release": {"begin_ns": rel_ns, "end_ns": rel_ns, "pair_id": rel_pair, "time_s": rel_time_s},
                "release_world_m": _vec3_list(release_world),
                "apex_world_m": _vec3_list(apex_world),
                "release_velocity_m_s": _vec3_list(rel_vel) if rel_vel is not None else None,
                "release_speed_m_s": rel_speed,
                "height_m": height_m,
                "height_cm": height_m * 100.0,
                "angle_deg": angle_deg,
                "chord_angle_from_vertical_deg": angle_deg,
                "launch_velocity_angle_from_vertical_deg": vel_angle,
                "fit_origin_ns": origin_ns,
                "release_offset_s": float((rel_ns - origin_ns) * 1e-9),
                "apex_s": float(apex_s),
                "x_coefficients": x_c,
                "y_coefficients": y_c,
                "z_coefficients": z_c,
                "fit_residual_rms_m": rms,
                "used_pair_ids": used_ids,
            }
        )
        return events

    def _analyze_window(self) -> tuple[str, dict[str, Any]]:
        if not self.cal.world_transform_available:
            return "unknown", self._empty_events("unavailable", "world_pose_unavailable")

        frames = self._window
        if len(frames) < 3:
            ev = self._empty_events("unknown", "insufficient_event_frames")
            obs = [f for f in frames if f["observed"] and f["fit_eligible"]]
            if len(obs) >= 2:
                ev = self._best_effort_fallback(ev, obs, None)
            elif len(obs) == 1:
                ev["output_status"] = "point_only"
            else:
                ev["output_status"] = "no_observations"
            return ("holding" if frames and frames[-1]["observed"] and frames[-1]["near_hand"] else "unknown"), ev

        states = ["unknown"] * len(frames)
        last_hand: int | None = None
        release_i: int | None = None
        apex_i: int | None = None
        last_rising_i: int | None = None
        held = False
        recaught = False
        release_interval: tuple[int, int] | None = None
        apex_interval: tuple[int, int] | None = None
        contact_interval: tuple[int, int] | None = None

        max_obs_gap = float(THRESHOLDS["max_observation_gap_s"])
        rise_v = float(THRESHOLDS["rise_m_s"])
        contact_dv = float(THRESHOLDS["contact_velocity_change_m_s"])

        for i, fr in enumerate(frames):
            if not fr["observed"]:
                continue
            if release_i is None:
                if fr["near_hand"]:
                    last_hand = i
                    held = True
                    states[i] = "holding"
                if (
                    i > 0
                    and last_hand is not None
                    and fr["hand_known"]
                    and not fr["near_hand"]
                    and frames[i - 1]["observed"]
                    and i + 1 < len(frames)
                    and frames[i + 1]["observed"]
                ):
                    dt1 = (fr["timestamp_ns"] - frames[i - 1]["timestamp_ns"]) * 1e-9
                    dt2 = (frames[i + 1]["timestamp_ns"] - fr["timestamp_ns"]) * 1e-9
                    dt_hand = (fr["timestamp_ns"] - frames[last_hand]["timestamp_ns"]) * 1e-9
                    if 0.0 < dt1 <= max_obs_gap and 0.0 < dt2 <= max_obs_gap and dt_hand <= max_obs_gap:
                        vz1 = (fr["world"][2] - frames[i - 1]["world"][2]) / dt1
                        vz2 = (frames[i + 1]["world"][2] - fr["world"][2]) / dt2
                        if vz1 > rise_v and vz2 > rise_v:
                            release_i = i
                            release_interval = (frames[last_hand]["timestamp_ns"], fr["timestamp_ns"])
                            states[i] = "rising"
                continue

            if i == 0 or not frames[i - 1]["observed"]:
                states[i] = "flight_gap"
                continue
            dt = (fr["timestamp_ns"] - frames[i - 1]["timestamp_ns"]) * 1e-9
            if dt <= 0.0 or dt > max_obs_gap:
                states[i] = "flight_gap"
                continue
            vel = (fr["world"] - frames[i - 1]["world"]) / dt
            if vel[2] > 0.0:
                last_rising_i = i
            if apex_i is None and last_rising_i is not None and vel[2] <= 0.0:
                apex_i = i
                prev_rise = last_rising_i - 1 if last_rising_i > 0 else 0
                apex_interval = (frames[prev_rise]["timestamp_ns"], fr["timestamp_ns"])
            states[i] = "falling" if apex_i is not None else "rising"

            if (
                apex_i is not None
                and fr["near_hand"]
                and i + 1 < len(frames)
                and frames[i + 1]["near_hand"]
                and frames[i + 1]["observed"]
            ):
                dt_rec = (frames[i + 1]["timestamp_ns"] - fr["timestamp_ns"]) * 1e-9
                if 0.0 < dt_rec <= max_obs_gap:
                    speed_rec = float(np.linalg.norm(frames[i + 1]["world"] - fr["world"])) / dt_rec
                    if speed_rec < rise_v:
                        recaught = True
                        states[i] = "recaught"
                        break

            if (
                apex_i is not None
                and frames[i - 1]["near_racket"]
                and i >= 3
                and i + 1 < len(frames)
                and frames[i - 3]["observed"]
                and frames[i + 1]["observed"]
            ):
                b_dt = (frames[i - 1]["timestamp_ns"] - frames[i - 3]["timestamp_ns"]) * 1e-9
                a_dt = (frames[i + 1]["timestamp_ns"] - frames[i - 1]["timestamp_ns"]) * 1e-9
                if 0.0 < b_dt <= 2.0 * max_obs_gap and 0.0 < a_dt <= 2.0 * max_obs_gap:
                    v_before = (frames[i - 1]["world"] - frames[i - 3]["world"]) / b_dt
                    v_after = (frames[i + 1]["world"] - frames[i - 1]["world"]) / a_dt
                    q_noise = math.sqrt(1.0 / max(1.0, float(frames[i - 1]["weight"]))) / min(b_dt, a_dt)
                    if float(np.linalg.norm(v_after - v_before)) > contact_dv + 2.0 * q_noise:
                        contact_interval = (frames[i - 1]["timestamp_ns"], fr["timestamp_ns"])
                        states[i] = "contact"
                        break

        # Also check gap-bridging racket contact (events.cpp lines 84-94).
        if release_interval is not None and apex_i is not None and not recaught:
            for k in range(apex_i, len(frames) - 1):
                if not frames[k]["near_racket"] or not frames[k]["observed"]:
                    continue
                before_idx: list[int] = []
                for j in range(k - 1, -1, -1):
                    if frames[j]["observed"]:
                        before_idx.append(j)
                        if len(before_idx) == 2:
                            break
                after_idx: list[int] = []
                for j in range(k + 1, len(frames)):
                    if frames[j]["observed"]:
                        after_idx.append(j)
                        if len(after_idx) == 2:
                            break
                if len(before_idx) < 2 or len(after_idx) < 2:
                    continue
                b_i, a_i = before_idx[-1], after_idx[-1]
                dtb = (frames[k]["timestamp_ns"] - frames[b_i]["timestamp_ns"]) * 1e-9
                dta = (frames[a_i]["timestamp_ns"] - frames[k]["timestamp_ns"]) * 1e-9
                if not (0.0 < dtb <= 2.0 * max_obs_gap and 0.0 < dta <= 2.0 * max_obs_gap):
                    continue
                vb = (frames[k]["world"] - frames[b_i]["world"]) / dtb
                va = (frames[a_i]["world"] - frames[k]["world"]) / dta
                sigma_k = math.sqrt(1.0 / max(1.0, float(frames[k]["weight"])))
                if float(np.linalg.norm(va - vb)) > contact_dv + 2.0 * sigma_k / min(dtb, dta):
                    if contact_interval is None or frames[k]["timestamp_ns"] < contact_interval[0]:
                        contact_interval = (frames[k]["timestamp_ns"], frames[after_idx[0]]["timestamp_ns"])
                        states[after_idx[0]] = "contact"
                    break

        self._in_free_flight = release_i is not None and not recaught and contact_interval is None
        current_frame_state = states[-1]
        events = self._empty_events("unknown", "hand_or_release_evidence_missing")

        # Continuous hold without release -> cancelled (events.cpp line 79).
        if release_interval is None:
            if self._pixel_release is not None:
                events["release_pixel_evidence"] = {"accepted": False, "reason": "no_semantic_release_interval"}
            continuous_hold = held and all(f["observed"] and f["near_hand"] for f in frames)
            if continuous_hold:
                events["status"] = "cancelled"
                events["reason"] = "no_release_evidence"
                return current_frame_state, events

            # Try visible free-flight fit without hand-release (observed_flight.py).
            groups: list[list[dict[str, Any]]] = []
            for f in frames:
                if not (f["observed"] and f["fit_eligible"]):
                    continue
                if not groups or (f["timestamp_ns"] - groups[-1][-1]["timestamp_ns"]) * 1e-9 > max_obs_gap:
                    groups.append([])
                groups[-1].append(f)

            best_vis: tuple[int, float, dict[str, Any], list[dict[str, Any]]] | None = None
            for grp in groups:
                fit = self._fit_flight_curve_cached(grp, None, relaxed=self.field_diagnostic)
                if fit.get("valid"):
                    key = (len(grp), -float(fit["residual_rms_m"]))
                    if best_vis is None or key > (best_vis[0], best_vis[1]):
                        best_vis = (len(grp), -float(fit["residual_rms_m"]), fit, grp)

            if best_vis is not None:
                _, _, vis_fit, vis_grp = best_vis
                apex_ns = int(round(vis_fit["origin_ns"] + vis_fit["apex_s"] * 1e9))
                pre_pts = [p for p in vis_grp if p["timestamp_ns"] <= apex_ns]
                motion_status, cand, _ = self._find_motion_changepoint_cached(pre_pts, require_bic_and_loo=True)
                events["motion_status"] = motion_status
                if motion_status == "estimated" and cand is not None:
                    self._apply_changepoint_to_events(events, vis_fit, cand, contact_interval, recaught=False)
                    return current_frame_state, events
                events["reason"] = "visible_flight_fitted_without_held_ball_or_release_evidence"
                events = self._best_effort_fallback(events, vis_grp, vis_fit)
                return current_frame_state, events

            obs_group = max(groups, key=len, default=[])
            events = self._best_effort_fallback(events, obs_group, None)
            return current_frame_state, events

        # Release detected via hand-box separation.
        end_ns = contact_interval[0] if contact_interval is not None else frames[-1]["timestamp_ns"]
        if contact_interval is None:
            for prev_f, curr_f in zip(frames, frames[1:]):
                if prev_f["timestamp_ns"] >= release_interval[1] and (curr_f["timestamp_ns"] - prev_f["timestamp_ns"]) * 1e-9 > max_obs_gap:
                    end_ns = min(end_ns, prev_f["timestamp_ns"])
                    break
        if apex_i is not None:
            supported = 0
            for j in range(apex_i + 1, len(frames)):
                if frames[j]["observed"] and frames[j]["fit_eligible"]:
                    supported += 1
                    if supported >= THRESHOLDS["post_apex_fit_points"]:
                        end_ns = min(end_ns, frames[j]["timestamp_ns"])
                        break

        fit_samples = [
            f for f in frames
            if f["observed"] and f["fit_eligible"] and release_interval[1] <= f["timestamp_ns"] <= end_ns
        ]
        # Internal event time-gap guard (events.cpp line 115).
        for prev_f, curr_f in zip(frames, frames[1:]):
            if release_interval[1] <= curr_f["timestamp_ns"] <= end_ns:
                if (curr_f["timestamp_ns"] - prev_f["timestamp_ns"]) * 1e-9 > THRESHOLDS["max_gap_s"]:
                    events["status"] = "unknown"
                    events["reason"] = "event_time_gap"
                    return current_frame_state, events

        held_world = frames[last_hand]["world"] if last_hand is not None and frames[last_hand]["observed"] else None
        held_sigma = math.sqrt(1.0 / max(1.0, float(frames[last_hand]["weight"]))) if last_hand is not None else 0.0
        flight = self._fit_flight_curve_cached(
            fit_samples,
            release_interval,
            held_world=held_world,
            held_sigma_m=held_sigma,
            relaxed=self.field_diagnostic,
        )

        pixel_refined = False
        if self._pixel_release is not None:
            evidence = self._pixel_release.estimate(release_interval)
            events["release_pixel_evidence"] = dict(evidence, used_for_release=False)
            if evidence["accepted"] and flight.get("valid"):
                refined_interval = evidence["begin_ns"], evidence["end_ns"]
                revised_flight = self._fit_flight_curve_cached(fit_samples, refined_interval,
                                                              relaxed=self.field_diagnostic)
                if revised_flight.get("valid"):
                    events["legacy_release"] = {"begin_ns": release_interval[0], "end_ns": release_interval[1]}
                    release_interval, flight = refined_interval, revised_flight
                    pixel_refined = True
                    events["release_pixel_evidence"]["used_for_release"] = True

        rel_pair = frames[last_hand]["pair_id"] if last_hand is not None else frames[release_i]["pair_id"]
        rel_time_s = 0.5 * ((frames[last_hand]["time_s"] if last_hand is not None else frames[release_i]["time_s"]) + frames[release_i]["time_s"])
        if pixel_refined:
            midpoint = release_interval[0] + (release_interval[1] - release_interval[0]) // 2
            rel_pair = min(frames, key=lambda f: abs(f["timestamp_ns"] - midpoint))["pair_id"]
            rel_time_s = midpoint * 1e-9
        events["release"] = {
            "begin_ns": int(release_interval[0]),
            "end_ns": int(release_interval[1]),
            "pair_id": int(rel_pair),
            "time_s": float(rel_time_s),
        }
        if apex_interval is not None:
            events["apex"] = {
                "begin_ns": int(apex_interval[0]),
                "end_ns": int(apex_interval[1]),
                "pair_id": int(frames[apex_i]["pair_id"]) if apex_i is not None else None,
                "time_s": float(frames[apex_i]["time_s"]) if apex_i is not None else None,
            }
        if contact_interval is not None and not recaught:
            contact_pair = next((f["pair_id"] for f in frames if f["timestamp_ns"] == contact_interval[0]), None)
            contact_ts = next((f["time_s"] for f in frames if f["timestamp_ns"] == contact_interval[0]), None)
            events["contact"] = {
                "begin_ns": int(contact_interval[0]),
                "end_ns": int(contact_interval[1]),
                "pair_id": contact_pair,
                "time_s": contact_ts,
            }

        if not flight.get("valid"):
            if recaught:
                events["status"] = "cancelled"
                events["reason"] = "observed_recatch_without_racket_contact"
                events["contact"] = None
            else:
                events["status"] = "unknown"
                events["reason"] = str(flight.get("reason", "fit_unavailable"))
            return current_frame_state, events

        # Refine apex bracket from fitted apex time (events.cpp line 117).
        apex_ns = int(round(flight["origin_ns"] + flight["apex_s"] * 1e9))
        for prev_f, curr_f in zip(frames, frames[1:]):
            if (
                prev_f["observed"]
                and curr_f["observed"]
                and prev_f["timestamp_ns"] <= apex_ns <= curr_f["timestamp_ns"]
                and (curr_f["timestamp_ns"] - prev_f["timestamp_ns"]) * 1e-9 <= max_obs_gap
            ):
                apex_near = prev_f if abs(prev_f["timestamp_ns"] - apex_ns) <= abs(curr_f["timestamp_ns"] - apex_ns) else curr_f
                events["apex"] = {
                    "begin_ns": int(prev_f["timestamp_ns"]),
                    "end_ns": int(curr_f["timestamp_ns"]),
                    "pair_id": int(apex_near["pair_id"]),
                    "time_s": float(apex_near["time_s"]),
                }
                break

        # Attempt kinematic contact-to-ballistic changepoint on contiguous pre-apex segment.
        obs_pre_all = [
            f for f in frames
            if f["observed"] and f["fit_eligible"] and f["timestamp_ns"] <= apex_ns
        ]
        # Keep the last contiguous pre-apex segment (pair gap <= 2 or dt <= 0.08 s).
        pre_segment: list[dict[str, Any]] = []
        for pt in obs_pre_all:
            if pre_segment and (pt["timestamp_ns"] - pre_segment[-1]["timestamp_ns"]) * 1e-9 > max_obs_gap:
                pre_segment = []
            pre_segment.append(pt)

        motion_status, cand, _ = self._find_motion_changepoint_cached(
            pre_segment,
            release_end_ns=release_interval[1],
            require_bic_and_loo=False,
        )
        events["motion_status"] = motion_status

        if motion_status == "estimated" and cand is not None:
            self._apply_changepoint_to_events(events, flight, cand, contact_interval, recaught=recaught)
            return current_frame_state, events

        # Fall back to bbox release + held_height_intersection / interval_midpoint.
        self._apply_flight_to_events(events, flight, contact_interval, recaught=recaught)
        if pixel_refined:
            events["release_method"] = "mask_gray_distance_changepoint"
            events["motion_status"] = "estimated"
        return current_frame_state, events

    def _apply_changepoint_to_events(
        self,
        events: dict[str, Any],
        flight: dict[str, Any],
        cand: dict[str, Any],
        contact_interval: tuple[int, int] | None,
        *,
        recaught: bool,
    ) -> None:
        origin_ns = int(flight["origin_ns"])
        dt_rel = (int(cand["timestamp_ns"]) - origin_ns) * 1e-9
        x_c = flight["x_coefficients"]
        y_c = flight["y_coefficients"]
        z_c = flight["z_coefficients"]
        rel_world = _eval_flight(x_c, y_c, z_c, dt_rel)
        apex_world = np.asarray(flight["apex_world"], dtype=np.float64)
        height_m = float(apex_world[2] - rel_world[2])
        if height_m <= 0.0 or not math.isfinite(height_m):
            self._apply_flight_to_events(events, flight, contact_interval, recaught=recaught)
            return

        horiz = float(np.linalg.norm(apex_world[:2] - rel_world[:2]))
        chord_deg = float(math.degrees(math.atan2(horiz, height_m)))
        rel_vel = np.array([x_c[1], y_c[1], z_c[1] + 2.0 * z_c[2] * dt_rel], dtype=np.float64)
        rel_speed = float(np.linalg.norm(rel_vel))
        vel_deg = (
            float(math.degrees(math.atan2(math.hypot(float(rel_vel[0]), float(rel_vel[1])), float(rel_vel[2]))))
            if float(rel_vel[2]) > 0.0 else None
        )
        status = "cancelled" if recaught else ("complete" if contact_interval is not None else "measured")
        reason = (
            "observed_recatch_without_racket_contact"
            if recaught
            else ("observed_events_and_fit" if contact_interval is not None else "kinematic_release_and_flight_fit")
        )
        events.update(
            {
                "status": status,
                "reason": reason,
                "fit_valid": True,
                "release_valid": True,
                "measurement_available": True,
                "measurement_estimated": False,
                "motion_status": "estimated",
                "release_method": "kinematic_changepoint",
                "release": {
                    "begin_ns": int(cand["timestamp_ns"]),
                    "end_ns": int(cand["timestamp_ns"]),
                    "pair_id": int(cand["pair_id"]),
                    "time_s": float(cand["time_s"]),
                },
                "release_world_m": _vec3_list(rel_world),
                "apex_world_m": _vec3_list(apex_world),
                "release_velocity_m_s": _vec3_list(rel_vel),
                "release_speed_m_s": rel_speed,
                "height_m": height_m,
                "height_cm": height_m * 100.0,
                "height_low_m": flight.get("height_low_m"),
                "height_high_m": flight.get("height_high_m"),
                "angle_deg": chord_deg,
                "chord_angle_from_vertical_deg": chord_deg,
                "launch_velocity_angle_from_vertical_deg": vel_deg,
                "fit_origin_ns": origin_ns,
                "release_offset_s": float(dt_rel),
                "apex_s": float(flight["apex_s"]),
                "x_coefficients": list(x_c),
                "y_coefficients": list(y_c),
                "z_coefficients": list(z_c),
                "fit_residual_rms_m": float(flight["residual_rms_m"]),
                "used_pair_ids": list(flight["used_pair_ids"]),
                "candidate": dict(cand),
            }
        )
        if recaught:
            events["contact"] = None

    def _apply_flight_to_events(
        self,
        events: dict[str, Any],
        flight: dict[str, Any],
        contact_interval: tuple[int, int] | None,
        *,
        recaught: bool,
    ) -> None:
        rel_vel = np.asarray(flight["release_velocity"], dtype=np.float64)
        status = "cancelled" if recaught else ("complete" if contact_interval is not None else "measured")
        reason = (
            "observed_recatch_without_racket_contact"
            if recaught
            else ("observed_events_and_fit" if contact_interval is not None else "contact_evidence_missing")
        )
        events.update(
            {
                "status": status,
                "reason": reason,
                "fit_valid": True,
                "release_valid": True,
                "measurement_available": True,
                "measurement_estimated": True,
                "release_method": str(flight["release_method"]),
                "release_world_m": _vec3_list(flight["release_world"]),
                "apex_world_m": _vec3_list(flight["apex_world"]),
                "release_velocity_m_s": _vec3_list(rel_vel),
                "release_speed_m_s": float(np.linalg.norm(rel_vel)),
                "height_m": float(flight["height_m"]),
                "height_cm": float(flight["height_m"]) * 100.0,
                "height_low_m": flight.get("height_low_m"),
                "height_high_m": flight.get("height_high_m"),
                "angle_deg": float(flight["chord_angle_deg"]),
                "chord_angle_from_vertical_deg": float(flight["chord_angle_deg"]),
                "launch_velocity_angle_from_vertical_deg": float(flight["velocity_angle_deg"]),
                "fit_origin_ns": int(flight["origin_ns"]),
                "release_offset_s": float(flight["release_offset_s"]),
                "apex_s": float(flight["apex_s"]),
                "x_coefficients": list(flight["x_coefficients"]),
                "y_coefficients": list(flight["y_coefficients"]),
                "z_coefficients": list(flight["z_coefficients"]),
                "fit_residual_rms_m": float(flight["residual_rms_m"]),
                "used_pair_ids": list(flight["used_pair_ids"]),
            }
        )
        if recaught:
            events["contact"] = None

    def _maybe_restart_event(self, current_events: dict[str, Any]) -> None:
        """Start a new attempt when 3 stable holding frames follow an earlier release."""
        if not self.cal.world_transform_available:
            return
        k = int(THRESHOLDS["restart_holding_frames"])
        if current_events.get("release") is not None and len(self._window) > k:
            tail = self._window[-k:]
            stable = True
            for idx, fr in enumerate(tail):
                if not (fr["observed"] and fr["near_hand"]):
                    stable = False
                    break
                if idx > 0:
                    dt = (fr["timestamp_ns"] - tail[idx - 1]["timestamp_ns"]) * 1e-9
                    if dt <= 0.0 or dt > THRESHOLDS["max_observation_gap_s"]:
                        stable = False
                        break
                    speed = float(np.linalg.norm(fr["world"] - tail[idx - 1]["world"])) / dt
                    if speed > THRESHOLDS["rise_m_s"]:
                        stable = False
                        break
            if stable:
                self._window = list(tail)
                if self._pixel_release is not None:
                    self._pixel_release.restart(tail[0]["timestamp_ns"])
                self._in_free_flight = False
                self._event_id += 1
                return

        if len(self._window) >= 2:
            span = (self._window[-1]["timestamp_ns"] - self._window[0]["timestamp_ns"]) * 1e-9
            if span >= THRESHOLDS["max_event_s"]:
                self._window = [self._window[-1]]
                if self._pixel_release is not None:
                    self._pixel_release.restart(self._window[0]["timestamp_ns"])
                self._in_free_flight = False
                self._event_id += 1

    def update(
        self,
        pair_id: int,
        time_s: float,
        left: Sequence[dict[str, Any]],
        right: Sequence[dict[str, Any]],
        *, source_timestamp_ns: int | None = None,
        source_pixels: tuple | None = None,
    ) -> dict[str, Any]:
        """Process one synchronized stereo pair and return a strictly JSON-safe dict."""
        if not isinstance(pair_id, int) or isinstance(pair_id, bool) or pair_id < 0:
            raise ValueError(f"pair_id must be a non-negative int, got {pair_id!r}")
        if not _is_finite_number(time_s) or float(time_s) < 0.0:
            raise ValueError(f"time_s must be finite and >= 0, got {time_s!r}")
        t_s = float(time_s)
        timestamp_ns = int(round(t_s * 1e9)) if source_timestamp_ns is None else source_timestamp_ns

        if self._prev_pair_id is not None and self._prev_time_s is not None:
            if pair_id <= self._prev_pair_id or t_s <= self._prev_time_s:
                raise ValueError(
                    f"Non-monotonic stereo pair or timestamp: pair_id={pair_id} (prev={self._prev_pair_id}), "
                    f"time_s={t_s} (prev={self._prev_time_s})"
                )

        reference_id = self._prev_pair_id
        dt_frame = (t_s - self._prev_time_s) if self._prev_time_s is not None else 0.0
        reference_valid = reference_id is not None and dt_frame <= THRESHOLDS["max_gap_s"]

        if self._prev_time_s is not None and dt_frame > THRESHOLDS["max_gap_s"]:
            self._window.clear()
            if self._pixel_release is not None:
                self._pixel_release.clear()
            self._in_free_flight = False
            self._event_id += 1

        left_balls, left_hands, left_rackets = self._parse_eye(left)
        right_balls, right_hands, right_rackets = self._parse_eye(right)

        use_gravity = self.cal.world_transform_available and self._in_free_flight
        prior_active = self.tracker.predict(t_s, use_gravity)
        obs = _match_stereo(left_balls, right_balls, self.cal, prior_active, self.field_diagnostic)
        if self._pixel_release is not None and source_pixels is not None:
            eyes, masks, detections = source_pixels
            pixels = (obs.left_px, obs.right_px) if obs.valid else None
            if not reference_valid:
                masks = (None, None)
            self._pixel_release.observe(pair_id, timestamp_ns, eyes, masks, detections, pixels)

        track = self.tracker.update(
            pair_id,
            t_s,
            obs.active_xyz if obs.valid else None,
            obs.covariance if obs.valid else None,
            use_gravity,
        )

        # Keep observed / predicted / invalid strictly separated.
        pairing_status = "observed" if obs.valid else "invalid"
        track_state = str(track["track_state"])
        accepted_observation = bool(obs.valid and track["accepted"])
        status = "observed" if accepted_observation else track_state

        pred_active = track["predicted"]
        if pred_active is not None:
            if self.cal.world_transform_available:
                pred_l_px = project_world(pred_active, "left", self.cal)
                pred_r_px = project_world(pred_active, "right", self.cal)
            else:
                pred_l_px = project_camera(pred_active, "left", self.cal)
                pred_r_px = project_camera(pred_active, "right", self.cal)
        else:
            pred_l_px = None
            pred_r_px = None

        # Semantic proximity in pixel space (18 px threshold).
        hand_known = bool(left_hands or right_hands)
        near_hand = False
        near_racket = False
        if obs.valid and obs.left_px is not None and obs.right_px is not None:
            near_px = float(THRESHOLDS["near_px"])
            if left_hands and min(_point_box_distance(obs.left_px, b) for b in left_hands) <= near_px:
                near_hand = True
            if right_hands and min(_point_box_distance(obs.right_px, b) for b in right_hands) <= near_px:
                near_hand = True
            if left_rackets and min(_point_box_distance(obs.left_px, b) for b in left_rackets) <= near_px:
                near_racket = True
            if right_rackets and min(_point_box_distance(obs.right_px, b) for b in right_rackets) <= near_px:
                near_racket = True

        # Append frame record to online event window (never inserting predictions as observations).
        if self.cal.world_transform_available:
            weight = 1.0
            if obs.valid and obs.covariance is not None:
                var = max(1e-6, float(obs.covariance[0, 0]), float(obs.covariance[1, 1]), float(obs.covariance[2, 2]))
                weight = 1.0 / var
            self._window.append(
                {
                    "pair_id": pair_id,
                    "timestamp_ns": timestamp_ns,
                    "time_s": t_s,
                    "observed": bool(obs.valid and obs.world_xyz is not None),
                    "fit_eligible": bool(accepted_observation),
                    "world": obs.world_xyz.copy() if (obs.valid and obs.world_xyz is not None) else None,
                    "weight": weight,
                    "hand_known": hand_known,
                    "near_hand": near_hand,
                    "near_racket": near_racket,
                }
            )
            if len(self._window) > THRESHOLDS["max_window_frames"]:
                self._window.pop(0)

        frame_state, events = self._analyze_window()
        if events.get("fit_valid"):
            prev_valid_rel = bool(
                self._latest_valid_flight
                and self._latest_valid_flight["event"].get("release_valid")
            )
            if not prev_valid_rel or events.get("release_valid"):
                self._latest_valid_flight = {
                    "reported_at_pair_id": pair_id,
                    "calibration_sha256": self.cal.sha256,
                    "event": dict(events),
                }

        # Reset tracker velocity after a newly confirmed racket contact (tracking.cpp).
        if (
            events.get("contact") is not None
            and frame_state == "contact"
            and self._last_contact_reset_pair != pair_id
            and obs.valid
            and obs.world_xyz is not None
            and obs.covariance is not None
            and len(self._window) >= 2
            and self._window[-2]["observed"]
            and self._window[-2]["world"] is not None
        ):
            if self.tracker.reset_after_contact(
                self._window[-2]["world"],
                float(self._window[-2]["time_s"]),
                obs.world_xyz,
                t_s,
                obs.covariance,
                pair_id,
                True,
            ):
                self._last_contact_reset_pair = pair_id

        self._maybe_restart_event(events)

        self._prev_pair_id = pair_id
        self._prev_time_s = t_s

        # Build strictly separated camera / diagnostic_world / world outputs.
        cam_xyz_out = _vec3_list(obs.camera_xyz) if accepted_observation else None
        world_xyz_out = _vec3_list(obs.world_xyz) if (accepted_observation and self.cal.world_transform_available) else None
        diag_xyz_out = world_xyz_out if self.cal.diagnostic_world else None

        filtered_out = _vec3_list(track["filtered"]) if track_state == "observed" else None
        predicted_out = _vec3_list(pred_active) if track_state in ("observed", "predicted") and pred_active is not None else None
        velocity_out = _vec3_list(track["velocity"]) if track_state in ("observed", "predicted") and track["velocity"] is not None else None
        speed_out = float(np.linalg.norm(track["velocity"])) if velocity_out is not None else None

        return {
            "version": self.version,
            "pair_id": pair_id,
            "time_s": t_s,
            "timestamp_ns": timestamp_ns,
            "reference_id": reference_id,
            "reference_valid": reference_valid,
            "calibration_sha256": self.cal.sha256,
            "unit": "m",
            "coordinate_frame": self.cal.coordinate_frame,
            "world_transform_available": self.cal.world_transform_available,
            "diagnostic_world": self.cal.diagnostic_world,
            "world_pose_source": self.cal.world_pose_source,
            "world_frame_id": self.cal.world_frame_id,
            "accuracy_validated": self.cal.accuracy_validated,
            "status": status,
            "pairing_status": pairing_status,
            "diagnostic_relaxed": self.field_diagnostic,
            "track_state": track_state,
            "reason": obs.reason,
            "track_reason": str(track["track_reason"]),
            "track_id": track["track_id"],
            "dt_s": float(track["dt_s"]),
            "semantic_ball_supported": bool(obs.valid),
            "left_pixel": _vec2_list(obs.left_px) if obs.valid else None,
            "right_pixel": _vec2_list(obs.right_px) if obs.valid else None,
            "left_prediction_pixel": _vec2_list(pred_l_px),
            "right_prediction_pixel": _vec2_list(pred_r_px),
            "disparity_px": float(obs.disparity_px) if obs.disparity_px is not None else None,
            "epipolar_error_px": float(obs.epipolar_error_px) if obs.epipolar_error_px is not None else None,
            "reprojection_error_px": float(obs.reprojection_error_px) if obs.reprojection_error_px is not None else None,
            "camera_xyz_m": cam_xyz_out,
            "world_xyz_m": world_xyz_out,
            "diagnostic_world_xyz_m": diag_xyz_out,
            "filtered_xyz_m": filtered_out,
            "predicted_xyz_m": predicted_out,
            "velocity_m_s": velocity_out,
            "speed_m_s": speed_out,
            "eyes": {
                "left": {
                    "ball_candidates": len(left_balls),
                    "hand_count": len(left_hands),
                    "racket_count": len(left_rackets),
                    "ball_px": _vec2_list(obs.left_px) if obs.valid else None,
                    "prediction_px": _vec2_list(pred_l_px),
                },
                "right": {
                    "ball_candidates": len(right_balls),
                    "hand_count": len(right_hands),
                    "racket_count": len(right_rackets),
                    "ball_px": _vec2_list(obs.right_px) if obs.valid else None,
                    "prediction_px": _vec2_list(pred_r_px),
                },
            },
            "frame_state": frame_state,
            "near_hand": near_hand,
            "near_racket": near_racket,
            "fit_valid": bool(events["fit_valid"]),
            "release_valid": bool(events["release_valid"]),
            "height_cm": events["height_cm"],
            "angle_deg": events["angle_deg"],
            "release_speed_m_s": events["release_speed_m_s"],
            "release_world_m": events["release_world_m"],
            "apex_world_m": events["apex_world_m"],
            "events": events,
            "latest_valid_flight": self._latest_valid_flight,
        }
