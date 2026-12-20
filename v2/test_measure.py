"""Unit and historical-replay tests for v2/measure.py and v2/legacy.py."""
from __future__ import annotations

import hashlib
import json
import math
import sys
import tempfile
import unittest
from pathlib import Path

import cv2
import numpy as np

V2_DIR = Path(__file__).resolve().parent
if str(V2_DIR) not in sys.path:
    sys.path.insert(0, str(V2_DIR))

from legacy import load_legacy
from measure import (
    THRESHOLDS,
    Measurement,
    load_calibration,
    project_camera,
    project_world,
)
from pixel_release import PixelRelease

CALIBRATION_PATH = V2_DIR / "calibration.json"
LEGACY_DATA_ROOT = Path(r"C:\FPGA competition\code\data")


def _ball_det(uv: np.ndarray, radius: float = 14.0, conf: float = 0.85) -> dict:
    u, v = float(uv[0]), float(uv[1])
    return {
        "label": "ball",
        "confidence": conf,
        "xyxy": [u - radius, v - radius, u + radius, v + radius],
    }


def _box_det(label: str, uv: np.ndarray, half_w: float = 35.0, half_h: float = 35.0, conf: float = 0.75) -> dict:
    u, v = float(uv[0]), float(uv[1])
    return {
        "label": label,
        "confidence": conf,
        "xyxy": [u - half_w, v - half_h, u + half_w, v + half_h],
    }


class CalibrationAndFrameTests(unittest.TestCase):
    def test_pixel_release_requires_same_pair_support_in_both_eyes(self) -> None:
        complete, unilateral = PixelRelease(), PixelRelease()
        for pair_id, x in enumerate((56, 56, 56, 58, 62, 66, 70, 74), start=1):
            gray = np.full((128, 128), 80, np.uint8)
            cv2.rectangle(gray, (23, 47), (51, 74), 20, -1)
            cv2.circle(gray, (x, 60), 5, 200, -1)
            motion = np.full((64, 64), 255, np.uint8)
            boxes = [_ball_det(np.array([x, 60]), radius=6),
                     _box_det("hand", np.array([37.5, 61]), half_w=14.5, half_h=14)]
            points = (np.array([x, 60]), np.array([x, 60]))
            for detector, second in ((complete, motion), (unilateral, None)):
                detector.observe(pair_id, pair_id*16_000_000, (gray, gray), (motion, second),
                                 (boxes, boxes), points)

        coarse = (48_000_000, 128_000_000)
        evidence = complete.estimate(coarse)
        self.assertTrue(evidence["accepted"])
        self.assertEqual((evidence["begin_ns"], evidence["end_ns"]), (48_000_000, 64_000_000))
        self.assertEqual(evidence["confirmed_at_pair_id"], 8)
        self.assertEqual(unilateral.estimate(coarse)["reason"], "insufficient_binocular_distance_samples")
        complete.restart(112_000_000)
        self.assertEqual(complete.estimate(coarse)["reason"], "release_seeds_unavailable")

    def test_frozen_calibration_uses_diagnostic_world_distinction(self) -> None:
        cal = load_calibration(CALIBRATION_PATH)
        self.assertEqual(cal.sha256, "3eb86f0c061a71c7f365d8668ab70ebac3c922a291a1ef2e511c7e679fdfdc51")
        self.assertEqual(cal.coordinate_frame, "diagnostic_world")
        self.assertTrue(cal.world_transform_available)
        self.assertTrue(cal.diagnostic_world)
        self.assertEqual(cal.world_pose_source, "diagnostic_world_pose")
        self.assertEqual(cal.world_frame_id, "opposite-sideline-net-upright-20261022")
        self.assertFalse(cal.accuracy_validated)

    def test_left_camera_mode_never_invents_world_coordinates(self) -> None:
        raw = json.loads(CALIBRATION_PATH.read_text("utf-8"))
        raw.pop("diagnostic_world_pose", None)
        raw["world_pose"] = None
        with tempfile.TemporaryDirectory() as tmp:
            cal_path = Path(tmp) / "cam_only.json"
            cal_path.write_text(json.dumps(raw), "utf-8")
            m = Measurement(cal_path)
            self.assertEqual(m.cal.coordinate_frame, "left_camera")
            self.assertFalse(m.cal.world_transform_available)
            self.assertFalse(m.cal.diagnostic_world)

            cam_pt = np.array([0.05, -0.02, 1.45], dtype=np.float64)
            pl = project_camera(cam_pt, "left", m.cal)
            pr = project_camera(cam_pt, "right", m.cal)
            assert pl is not None and pr is not None
            out = m.update(1, 0.0, [_ball_det(pl)], [_ball_det(pr)])
            json.dumps(out, allow_nan=False)

            self.assertEqual(out["status"], "observed")
            self.assertEqual(out["coordinate_frame"], "left_camera")
            self.assertFalse(out["world_transform_available"])
            self.assertFalse(out["diagnostic_world"])
            self.assertIsNotNone(out["camera_xyz_m"])
            self.assertIsNone(out["world_xyz_m"])
            self.assertIsNone(out["diagnostic_world_xyz_m"])
            self.assertLess(np.linalg.norm(np.array(out["camera_xyz_m"]) - cam_pt), 1e-4)
            self.assertEqual(out["events"]["status"], "unavailable")
            self.assertEqual(out["events"]["reason"], "world_pose_unavailable")

    def test_certified_world_pose_distinct_from_diagnostic_world(self) -> None:
        raw = json.loads(CALIBRATION_PATH.read_text("utf-8"))
        pose = raw.pop("diagnostic_world_pose")
        pose["accuracy_validated"] = True
        raw["world_pose"] = pose
        with tempfile.TemporaryDirectory() as tmp:
            cal_path = Path(tmp) / "certified.json"
            cal_path.write_text(json.dumps(raw), "utf-8")
            m = Measurement(cal_path)
            self.assertEqual(m.cal.coordinate_frame, "world")
            self.assertFalse(m.cal.diagnostic_world)
            self.assertEqual(m.cal.world_pose_source, "world_pose")
            self.assertTrue(m.cal.accuracy_validated)

            world_pt = np.array([1.10, 1.40, 0.55], dtype=np.float64)
            pl = project_world(world_pt, "left", m.cal)
            pr = project_world(world_pt, "right", m.cal)
            assert pl is not None and pr is not None
            out = m.update(1, 0.0, [_ball_det(pl)], [_ball_det(pr)])
            self.assertEqual(out["status"], "observed")
            self.assertIsNotNone(out["world_xyz_m"])
            self.assertIsNone(out["diagnostic_world_xyz_m"])
            self.assertFalse(out["diagnostic_world"])

    def test_stale_rectification_rejected(self) -> None:
        raw = json.loads(CALIBRATION_PATH.read_text("utf-8"))
        raw["P1"][0][0] += 5.0
        with tempfile.TemporaryDirectory() as tmp:
            cal_path = Path(tmp) / "bad.json"
            cal_path.write_text(json.dumps(raw), "utf-8")
            with self.assertRaises(ValueError):
                load_calibration(cal_path)


class StereoGeometryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.measure = Measurement(CALIBRATION_PATH)
        self.cal = self.measure.cal

    def test_roundtrip_triangulation_and_gates(self) -> None:
        pt = np.array([1.12, 1.42, 0.62], dtype=np.float64)
        pl = project_world(pt, "left", self.cal)
        pr = project_world(pt, "right", self.cal)
        assert pl is not None and pr is not None

        out = self.measure.update(1, 0.0, [_ball_det(pl)], [_ball_det(pr)])
        json.dumps(out, allow_nan=False)
        self.assertEqual(out["status"], "observed")
        self.assertLess(np.linalg.norm(np.array(out["world_xyz_m"]) - pt), 1e-4)
        self.assertEqual(out["world_xyz_m"], out["diagnostic_world_xyz_m"])
        self.assertLess(out["epipolar_error_px"], 1e-3)
        self.assertLess(out["reprojection_error_px"], 1e-3)
        self.assertGreater(out["disparity_px"], 50.0)

    def test_epipolar_and_diameter_and_confidence_gates(self) -> None:
        pt = np.array([1.10, 1.40, 0.58], dtype=np.float64)
        pl = project_world(pt, "left", self.cal)
        pr = project_world(pt, "right", self.cal)
        assert pl is not None and pr is not None

        # Epipolar error > 4 px rejected
        bad_epi = self.measure.update(1, 0.0, [_ball_det(pl)], [_ball_det(pr + np.array([0.0, 6.0]))])
        self.assertEqual(bad_epi["status"], "invalid")
        self.assertEqual(bad_epi["reason"], "epipolar_mismatch")

        # Diameter ratio > 2.0 rejected
        bad_diam = self.measure.update(2, 0.016, [_ball_det(pl, radius=10.0)], [_ball_det(pr, radius=25.0)])
        self.assertEqual(bad_diam["status"], "invalid")
        self.assertEqual(bad_diam["reason"], "diameter_mismatch")

        # Confidence below 0.10 ignored
        low_conf = self.measure.update(3, 0.032, [_ball_det(pl, conf=0.05)], [_ball_det(pr, conf=0.80)])
        self.assertEqual(low_conf["status"], "invalid")
        self.assertEqual(low_conf["reason"], "no_valid_stereo_pair")

    def test_ambiguous_stereo_pairs_rejected(self) -> None:
        p1 = np.array([1.00, 1.40, 0.55], dtype=np.float64)
        p2 = np.array([1.25, 1.40, 0.55], dtype=np.float64)
        l1, r1 = project_world(p1, "left", self.cal), project_world(p1, "right", self.cal)
        l2, r2 = project_world(p2, "left", self.cal), project_world(p2, "right", self.cal)
        assert l1 is not None and r1 is not None and l2 is not None and r2 is not None

        out = self.measure.update(1, 0.0, [_ball_det(l1), _ball_det(l2)], [_ball_det(r1), _ball_det(r2)])
        self.assertEqual(out["status"], "invalid")
        self.assertEqual(out["reason"], "ambiguous_stereo_pairs")


class IdentityAndTrackerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.measure = Measurement(CALIBRATION_PATH)
        self.cal = self.measure.cal

    def test_reference_id_monotonicity_and_observed_predicted_invalid_separation(self) -> None:
        p0 = np.array([1.05, 1.40, 0.45], dtype=np.float64)
        p1 = np.array([1.06, 1.40, 0.48], dtype=np.float64)
        l0, r0 = project_world(p0, "left", self.cal), project_world(p0, "right", self.cal)
        l1, r1 = project_world(p1, "left", self.cal), project_world(p1, "right", self.cal)
        assert l0 is not None and r0 is not None and l1 is not None and r1 is not None

        r_init = self.measure.update(1, 0.0, [_ball_det(l0)], [_ball_det(r0)])
        self.assertIsNone(r_init["reference_id"])
        self.assertFalse(r_init["reference_valid"])
        self.assertEqual(r_init["status"], "observed")
        self.assertEqual(r_init["track_id"], 1)

        r_upd = self.measure.update(2, 0.016, [_ball_det(l1)], [_ball_det(r1)])
        self.assertEqual(r_upd["reference_id"], 1)
        self.assertTrue(r_upd["reference_valid"])
        self.assertEqual(r_upd["status"], "observed")

        # Missing detection within 0.25 s -> strictly predicted, no observed xyz
        r_pred = self.measure.update(3, 0.032, [], [])
        self.assertEqual(r_pred["status"], "predicted")
        self.assertEqual(r_pred["pairing_status"], "invalid")
        self.assertIsNone(r_pred["camera_xyz_m"])
        self.assertIsNone(r_pred["world_xyz_m"])
        self.assertIsNone(r_pred["diagnostic_world_xyz_m"])
        self.assertIsNotNone(r_pred["predicted_xyz_m"])
        self.assertIsNotNone(r_pred["left_prediction_pixel"])
        self.assertIsNotNone(r_pred["right_prediction_pixel"])

        # Gap > 0.25 s with no detection -> invalid & cleared coordinates
        r_gap = self.measure.update(4, 0.400, [], [])
        self.assertEqual(r_gap["reference_id"], 3)
        self.assertFalse(r_gap["reference_valid"])
        self.assertEqual(r_gap["status"], "invalid")
        self.assertIsNone(r_gap["predicted_xyz_m"])
        self.assertIsNone(r_gap["filtered_xyz_m"])
        self.assertIsNone(r_gap["world_xyz_m"])

        # Non-monotonic pair_id or time_s rejected
        with self.assertRaises(ValueError):
            self.measure.update(4, 0.416, [], [])
        with self.assertRaises(ValueError):
            self.measure.update(5, 0.390, [], [])
        with self.assertRaises(ValueError):
            self.measure.update(5, float("nan"), [], [])

    def test_outlier_rejection_and_three_frame_reacquisition(self) -> None:
        base = np.array([1.05, 1.40, 0.50], dtype=np.float64)
        for i in range(4):
            pt = base + np.array([0.005 * i, 0.0, 0.005 * i])
            pl, pr = project_world(pt, "left", self.cal), project_world(pt, "right", self.cal)
            assert pl is not None and pr is not None
            res = self.measure.update(i + 1, i * 0.016, [_ball_det(pl)], [_ball_det(pr)])
            self.assertEqual(res["status"], "observed")
            self.assertEqual(res["track_id"], 1)

        # Single distant jump -> outlier_rejected, stays predicted
        jump = np.array([1.45, 1.50, 0.70], dtype=np.float64)
        jl, jr = project_world(jump, "left", self.cal), project_world(jump, "right", self.cal)
        assert jl is not None and jr is not None
        r1 = self.measure.update(5, 4 * 0.016, [_ball_det(jl)], [_ball_det(jr)])
        self.assertEqual(r1["track_reason"], "outlier_rejected")
        self.assertEqual(r1["status"], "predicted")
        self.assertEqual(r1["track_id"], 1)

        # Second and third coherent observations -> reacquired on 3rd frame
        r2 = self.measure.update(6, 5 * 0.016, [_ball_det(jl)], [_ball_det(jr)])
        self.assertEqual(r2["track_reason"], "outlier_rejected")
        r3 = self.measure.update(7, 6 * 0.016, [_ball_det(jl)], [_ball_det(jr)])
        self.assertEqual(r3["track_reason"], "reacquired_after_three_observations")
        self.assertEqual(r3["status"], "observed")
        self.assertEqual(r3["track_id"], 2)


class KinematicsAndEventsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.measure = Measurement(CALIBRATION_PATH)
        self.cal = self.measure.cal

    def test_synthetic_serve_kinematic_changepoint_height_angle_speed_and_contact(self) -> None:
        # True release at t_rel = 0.24 s (frame 15 at 60 Hz, dt = 1/60 s):
        # Before release: smooth upward palm acceleration from rest -> launch velocity.
        # After release: exact ballistic parabola with vx=0.6, vy=0.4, vz=2.8 m/s, g=-9.80665.
        # Contact at frame 42: sharp racket velocity impulse.
        g = THRESHOLDS["gravity_m_s2"]
        dt = 1.0 / 60.0
        rel_idx = 15
        t_rel = rel_idx * dt
        p_rel = np.array([1.02, 1.38, 0.42], dtype=np.float64)
        v_rel = np.array([0.60, 0.40, 2.80], dtype=np.float64)

        true_apex_dt = v_rel[2] / g
        true_height_m = 0.5 * v_rel[2] ** 2 / g
        true_horiz = math.hypot(v_rel[0] * true_apex_dt, v_rel[1] * true_apex_dt)
        true_chord_deg = math.degrees(math.atan2(true_horiz, true_height_m))
        true_vel_deg = math.degrees(math.atan2(math.hypot(v_rel[0], v_rel[1]), v_rel[2]))
        true_speed = float(np.linalg.norm(v_rel))

        # C1 contact polynomial before t_rel with upward acceleration a_pre = +16 m/s^2 > -g
        a_pre = 16.0
        contact_idx = 42
        t_contact = contact_idx * dt
        p_contact = p_rel + v_rel * (t_contact - t_rel) + np.array([0.0, 0.0, -0.5 * g * (t_contact - t_rel) ** 2])
        v_after = np.array([6.5, -3.5, 1.5], dtype=np.float64)

        last_out = None
        for idx in range(48):
            t = idx * dt
            u = t - t_rel
            if idx <= rel_idx:
                # Constant upward palm acceleration ending smoothly at (p_rel, v_rel)
                pos = p_rel + v_rel * u + np.array([0.0, 0.0, 0.5 * a_pre * u * u])
            elif idx <= contact_idx:
                pos = p_rel + v_rel * u + np.array([0.0, 0.0, -0.5 * g * u * u])
            else:
                uc = t - t_contact
                pos = p_contact + v_after * uc + np.array([0.0, 0.0, -0.5 * g * uc * uc])

            pl = project_world(pos, "left", self.cal)
            pr = project_world(pos, "right", self.cal)
            assert pl is not None and pr is not None

            left_dets = [_ball_det(pl)]
            right_dets = [_ball_det(pr)]

            # Hand box lags 2 frames behind physical release (as in real 2D bbox)
            if idx <= rel_idx + 2:
                hand_world = pos + np.array([0.0, 0.0, -0.02])
            else:
                hand_world = p_rel + np.array([0.0, 0.0, -0.15])
            hl = project_world(hand_world, "left", self.cal)
            hr = project_world(hand_world, "right", self.cal)
            assert hl is not None and hr is not None
            left_dets.append(_box_det("hand", hl, half_w=26.0, half_h=26.0))
            right_dets.append(_box_det("hand", hr, half_w=26.0, half_h=26.0))

            # Racket appears near contact
            if contact_idx - 1 <= idx <= contact_idx + 1:
                left_dets.append(_box_det("racket", pl, half_w=32.0, half_h=32.0))
                right_dets.append(_box_det("racket", pr, half_w=32.0, half_h=32.0))

            last_out = self.measure.update(idx + 1, t, left_dets, right_dets)
            json.dumps(last_out, allow_nan=False)

        assert last_out is not None
        ev = last_out["events"]
        self.assertTrue(ev["fit_valid"])
        self.assertTrue(ev["release_valid"])
        self.assertFalse(ev["measurement_estimated"])
        self.assertEqual(ev["status"], "complete")
        self.assertEqual(ev["release_method"], "kinematic_changepoint")
        self.assertIsNotNone(ev["contact"])
        self.assertFalse(ev["predictions_used_for_fit"])
        self.assertLess(abs(ev["height_cm"] - true_height_m * 100.0), 2.0)
        self.assertLess(abs(ev["angle_deg"] - true_chord_deg), 1.5)
        self.assertLess(abs(ev["launch_velocity_angle_from_vertical_deg"] - true_vel_deg), 1.5)
        self.assertLess(abs(ev["release_speed_m_s"] - true_speed), 0.15)
        self.assertLess(ev["fit_residual_rms_m"], 0.005)

    def test_visible_flight_without_hand_marks_release_unresolved(self) -> None:
        g = THRESHOLDS["gravity_m_s2"]
        dt = 1.0 / 60.0
        p0 = np.array([1.05, 1.40, 0.50], dtype=np.float64)
        v0 = np.array([0.4, 0.3, 2.2], dtype=np.float64)
        last_out = None
        for idx in range(32):
            t = idx * dt
            pos = p0 + v0 * t + np.array([0.0, 0.0, -0.5 * g * t * t])
            pl = project_world(pos, "left", self.cal)
            pr = project_world(pos, "right", self.cal)
            assert pl is not None and pr is not None
            last_out = self.measure.update(idx + 1, t, [_ball_det(pl)], [_ball_det(pr)])
        assert last_out is not None
        ev = last_out["events"]
        self.assertTrue(ev["fit_valid"])
        self.assertFalse(ev["release_valid"])
        self.assertTrue(ev["measurement_estimated"])
        self.assertEqual(ev["status"], "estimated")
        self.assertIsNotNone(ev["height_cm"])

    def test_recatch_after_apex_cancels_serve(self) -> None:
        g = THRESHOLDS["gravity_m_s2"]
        dt = 1.0 / 60.0
        p0 = np.array([1.05, 1.40, 0.45], dtype=np.float64)
        v0 = np.array([0.2, 0.1, 1.8], dtype=np.float64)
        # 3 holding frames, then free flight until falling, then stationary recatch in hand
        rel_idx = 3
        catch_idx = 28
        t_rel = rel_idx * dt
        p_catch = p0 + v0 * ((catch_idx - rel_idx) * dt) + np.array([0.0, 0.0, -0.5 * g * ((catch_idx - rel_idx) * dt) ** 2])
        recatch_out = None
        last_out = None
        for idx in range(32):
            t = idx * dt
            if idx <= rel_idx:
                pos = p0 + np.array([0.0, 0.0, 0.002 * idx])
                hand_pos = pos
            elif idx < catch_idx:
                u = t - t_rel
                pos = p0 + v0 * u + np.array([0.0, 0.0, -0.5 * g * u * u])
                hand_pos = p0 + np.array([0.0, 0.0, -0.15])
            else:
                pos = p_catch
                hand_pos = p_catch
            pl, pr = project_world(pos, "left", self.cal), project_world(pos, "right", self.cal)
            hl, hr = project_world(hand_pos, "left", self.cal), project_world(hand_pos, "right", self.cal)
            assert pl is not None and pr is not None and hl is not None and hr is not None
            last_out = self.measure.update(
                idx + 1, t,
                [_ball_det(pl), _box_det("hand", hl, 25.0, 25.0)],
                [_ball_det(pr), _box_det("hand", hr, 25.0, 25.0)],
            )
            if idx == catch_idx + 1:
                recatch_out = last_out
        assert recatch_out is not None and last_out is not None
        self.assertEqual(recatch_out["events"]["status"], "cancelled")
        self.assertEqual(recatch_out["events"]["reason"], "observed_recatch_without_racket_contact")
        # 3+ stable holding frames after recatch restart a new event_id
        self.assertGreater(last_out["events"]["event_id"], recatch_out["events"]["event_id"])

    def test_continuous_hold_cancelled(self) -> None:
        pos = np.array([1.05, 1.40, 0.45], dtype=np.float64)
        pl, pr = project_world(pos, "left", self.cal), project_world(pos, "right", self.cal)
        assert pl is not None and pr is not None
        last_out = None
        for idx in range(6):
            last_out = self.measure.update(
                idx + 1, idx * 0.016,
                [_ball_det(pl), _box_det("hand", pl, 30.0, 30.0)],
                [_ball_det(pr), _box_det("hand", pr, 30.0, 30.0)],
            )
        assert last_out is not None
        self.assertEqual(last_out["events"]["status"], "cancelled")
        self.assertEqual(last_out["events"]["reason"], "no_release_evidence")


class LegacyParserTests(unittest.TestCase):
    def test_synthetic_legacy_revision_conversion_and_security(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            case = Path(tmp) / "serve_demo"
            (case / "input" / "images").mkdir(parents=True)
            img_bytes = b"fake-jpeg-bytes"
            img_sha = hashlib.sha256(img_bytes).hexdigest()
            (case / "input" / "images" / "000000.jpg").write_bytes(img_bytes)
            (case / "calibration.json").write_bytes(CALIBRATION_PATH.read_bytes())
            (case / "input" / "manifest.json").write_text(
                json.dumps(
                    {
                        "frames": [
                            {"pair_id": 1, "timestamp_ns": 1_000_000_000, "file": "images/000000.jpg", "sha256": img_sha},
                            {"pair_id": 2, "timestamp_ns": 1_016_000_000, "file": "images/000001.jpg", "sha256": "0" * 64},
                        ]
                    }
                ),
                "utf-8",
            )
            (case / "frames.jsonl").write_text(
                "\n".join(
                    [
                        json.dumps(
                            {
                                "meta": {"pair_id": 1, "timestamp_ns": 1_000_000_000},
                                "reference_id": [0, 0],
                                "reference_valid": [False, False],
                                "measurement": {"status": "invalid", "world_xyz_m": [1.0, 2.0, 3.0]},
                            }
                        ),
                        json.dumps(
                            {
                                "meta": {"pair_id": 2, "timestamp_ns": 1_016_000_000},
                                "reference_id": [1, 1],
                                "reference_valid": [True, True],
                                "measurement": {"status": "predicted", "world_xyz_m": [1.0, 2.0, 3.0], "predicted_xyz_m": [1.0, 1.4, 0.5]},
                            }
                        ),
                    ]
                )
                + "\n",
                "utf-8",
            )
            (case / "measurement-updates.jsonl").write_text(
                json.dumps(
                    {
                        "kind": "measurement_revision",
                        "source_pair_id": 1,
                        "revision": 1,
                        "measurement": {
                            "status": "observed",
                            "camera_xyz_m": [0.1, 0.2, 1.3],
                            "world_xyz_m": [1.0, 1.4, 0.5],
                        },
                    }
                )
                + "\n",
                "utf-8",
            )
            (case / "detections.jsonl").write_text(
                "\n".join(
                    [
                        json.dumps(
                            {
                                "meta": {"pair_id": 1, "timestamp_ns": 1_000_000_000},
                                "eye": 0,
                                "status": "ok",
                                "boxes": [{"class": "ball", "confidence": 0.6, "bbox": [100.0, 200.0, 24.0, 28.0]}],
                            }
                        ),
                        json.dumps(
                            {
                                "meta": {"pair_id": 1, "timestamp_ns": 1_000_000_000},
                                "eye": 1,
                                "status": "ok",
                                "boxes": [{"class": "hand", "confidence": 0.5, "bbox": [80.0, 180.0, 60.0, 70.0]}],
                            }
                        ),
                    ]
                )
                + "\n",
                "utf-8",
            )

            parsed = load_legacy(case)
            json.dumps(parsed, allow_nan=False)
            self.assertEqual(len(parsed["pairs"]), 2)
            self.assertTrue(parsed["diagnostic_world"])
            self.assertEqual(parsed["coordinate_frame"], "diagnostic_world")

            p1, p2 = parsed["pairs"]
            self.assertEqual(p1["pair_id"], 1)
            self.assertEqual(p1["file"], "input/images/000000.jpg")
            self.assertTrue(p1["file_exists"])
            self.assertEqual(p1["eyes"]["left"][0]["label"], "ball")
            self.assertEqual(p1["eyes"]["left"][0]["xyxy"], [100.0, 200.0, 124.0, 228.0])
            self.assertEqual(p1["eyes"]["right"][0]["label"], "hand")
            self.assertEqual(p1["eyes"]["right"][0]["xyxy"], [80.0, 180.0, 140.0, 250.0])
            self.assertEqual(p1["measurement"]["status"], "observed")
            self.assertEqual(p1["measurement"]["diagnostic_world_xyz_m"], [1.0, 1.4, 0.5])

            # Predicted row must never leak stale world_xyz_m
            self.assertEqual(p2["measurement"]["status"], "predicted")
            self.assertIsNone(p2["measurement"]["world_xyz_m"])
            self.assertIsNone(p2["measurement"]["diagnostic_world_xyz_m"])
            self.assertEqual(p2["measurement"]["predicted_xyz_m"], [1.0, 1.4, 0.5])
            self.assertFalse(p2["file_exists"])

            # Corrupt existing image -> hash mismatch raised
            (case / "input" / "images" / "000000.jpg").write_bytes(b"corrupted")
            with self.assertRaises(ValueError):
                load_legacy(case, verify_hashes=True)

            # Path traversal rejected
            (case / "input" / "manifest.json").write_text(
                json.dumps({"frames": [{"pair_id": 1, "timestamp_ns": 1, "file": "../../escape.jpg"}]}),
                "utf-8",
            )
            with self.assertRaises(ValueError):
                load_legacy(case)

    @unittest.skipUnless(LEGACY_DATA_ROOT.is_dir(), "Historical sample directory not present")
    def test_real_legacy_samples_and_v2_measure_replay(self) -> None:
        expected_counts = {"serve_01": 381, "serve_02": 261, "serve_16": 261}
        for name, expected_n in expected_counts.items():
            case_dir = LEGACY_DATA_ROOT / name
            if not case_dir.is_dir():
                continue
            parsed = load_legacy(case_dir)
            json.dumps(parsed, allow_nan=False)
            self.assertEqual(len(parsed["pairs"]), expected_n)
            self.assertTrue(parsed["diagnostic_world"])
            self.assertEqual(parsed["coordinate_frame"], "diagnostic_world")

            for row in parsed["pairs"]:
                for key in ("pair_id", "timestamp_ns", "eyes", "measurement", "file"):
                    self.assertIn(key, row)
                self.assertIn("left", row["eyes"])
                self.assertIn("right", row["eyes"])
                if row["measurement"]["status"] != "observed":
                    self.assertIsNone(row["measurement"]["world_xyz_m"])

            # Replay parsed legacy detections directly through v2 Measurement
            m = Measurement(CALIBRATION_PATH)
            t0 = parsed["pairs"][0]["timestamp_ns"]
            last_out = None
            for row in parsed["pairs"]:
                t_s = (row["timestamp_ns"] - t0) * 1e-9
                last_out = m.update(row["pair_id"], t_s, row["eyes"]["left"], row["eyes"]["right"])
                json.dumps(last_out, allow_nan=False)

            assert last_out is not None
            if name in ("serve_01", "serve_02"):
                latest = last_out["latest_valid_flight"]
                self.assertIsNotNone(latest, f"{name} should produce a valid flight")
                ev = latest["event"]
                self.assertTrue(ev["fit_valid"])
                self.assertTrue(ev["release_valid"])
                self.assertGreater(ev["height_cm"], 25.0)
                self.assertLess(ev["height_cm"], 55.0)
                self.assertGreater(ev["angle_deg"], 15.0)
                self.assertLess(ev["angle_deg"], 45.0)
                self.assertGreater(ev["release_speed_m_s"], 1.5)
                self.assertLess(ev["release_speed_m_s"], 5.0)
            else:
                # serve_16 contains no ball observations
                self.assertIsNone(last_out["latest_valid_flight"])
                self.assertEqual(last_out["status"], "invalid")


if __name__ == "__main__":
    unittest.main()
