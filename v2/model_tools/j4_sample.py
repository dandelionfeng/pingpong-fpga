"""Bounded single-frame / finite-frame J4 USB UVC camera sampler and offline self-test tool.

Designed for AFH03 (RK3576J + PH1A90) J4 Type-C OTG OV9281 stereo camera (2560x720 MJPEG @ 60fps).
- Reuses the existing board native V4L2 collector (`v2/native/capture`) for real-board capture.
- Enforces hard frame-count (<= 120) and duration (<= 10.0 s) caps; never runs as a daemon.
- `probe` is strictly read-only sysfs/USB inspection and never opens any `/dev/video*` node.
- Supports offline `--synthetic`, `--input`, and `self-test` verification without physical hardware.
"""
from __future__ import annotations

import argparse
import csv
import ctypes
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import platform
import shutil
import statistics
import subprocess
import sys
import tempfile
import time


SCRIPT_PATH = Path(__file__).resolve()


def _bootstrap_imports() -> Path:
    """Locate v2/ or board app/ root so `inputs.py` and bundled `vendor/` resolve cleanly."""
    candidates = [
        SCRIPT_PATH.parent,
        SCRIPT_PATH.parent.parent,
        Path("/userdata/pingpong-v2"),
    ]
    for root in candidates:
        if (root / "inputs.py").is_file():
            vendor = root / "vendor"
            if vendor.is_dir() and str(vendor) not in sys.path:
                sys.path.insert(0, str(vendor))
            if str(root) not in sys.path:
                sys.path.insert(0, str(root))
            return root
    return SCRIPT_PATH.parent


V2_ROOT = _bootstrap_imports()

import cv2
import numpy as np

from inputs import recorded, stereo


EYE_SIZE = (1280, 720)
STITCHED_SIZE = (EYE_SIZE[0] * 2, EYE_SIZE[1])
MAX_FRAMES = 120
MAX_SECONDS = 10.0
_INT32_MAX = 2_147_483_647


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def normalize_exposure(value: object) -> str:
    if isinstance(value, bool):
        raise ValueError(f"Exposure must be 'auto', 'keep', or an integer in [1, {_INT32_MAX}]: {value!r}")
    text = str(value).strip()
    lower = text.lower()
    if lower in ("auto", "keep"):
        return lower
    if text.isascii() and text.isdigit():
        parsed = int(text, 10)
        if 1 <= parsed <= _INT32_MAX:
            return str(parsed)
    raise ValueError(f"Exposure must be 'auto', 'keep', or an integer in [1, {_INT32_MAX}]: {value!r}")


def validate_bounds(frames: int, max_seconds: float | None) -> tuple[int, float]:
    if isinstance(frames, bool) or not isinstance(frames, int) or not (1 <= frames <= MAX_FRAMES):
        raise ValueError(f"--frames must be an integer in [1, {MAX_FRAMES}], got {frames!r}")
    if max_seconds is None:
        # 0.05 s suffices for 1 frame because native/capture keeps STARTUP_TIMEOUT_S = 5.0 s
        # while waiting for the first valid frame, then stops immediately once elapsed >= duration.
        # For frames > 1, include ~1.2 s UVC startup headroom observed on AFH03 J4 (~0.71 s).
        computed = 0.05 if frames == 1 else min(MAX_SECONDS, round(1.2 + frames / 45.0, 3))
        return frames, computed
    if not math.isfinite(max_seconds) or not (0.0 < max_seconds <= MAX_SECONDS):
        raise ValueError(f"--max-seconds must be in (0, {MAX_SECONDS}], got {max_seconds!r}")
    return frames, round(float(max_seconds), 3)


def valid_jpeg_structure(buf: bytes, expected_w: int = STITCHED_SIZE[0], expected_h: int = STITCHED_SIZE[1]) -> bool:
    """Mirror `v2/native/capture.c::valid_mjpeg_frame` structure & dimension validation."""
    n = len(buf)
    if n < 4 or n > 32 * 1024 * 1024:
        return False
    if buf[0] != 0xFF or buf[1] != 0xD8:
        return False
    pos = 2
    have_sof = False
    have_sos = False
    while pos + 1 < n:
        if buf[pos] != 0xFF:
            return False
        pos += 1
        while pos < n and buf[pos] == 0xFF:
            pos += 1
        if pos >= n:
            return False
        marker = buf[pos]
        pos += 1
        if marker in (0x00, 0x01, 0xD8, 0xD9) or (0xD0 <= marker <= 0xD7):
            return False
        if pos + 2 > n:
            return False
        seg_len = (buf[pos] << 8) | buf[pos + 1]
        if seg_len < 2 or seg_len > n - pos:
            return False
        if marker in (0xC0, 0xC1, 0xC2):
            if have_sof or seg_len < 8:
                return False
            precision = buf[pos + 2]
            h = (buf[pos + 3] << 8) | buf[pos + 4]
            w = (buf[pos + 5] << 8) | buf[pos + 6]
            comps = buf[pos + 7]
            if precision != 8 or w != expected_w or h != expected_h:
                return False
            if comps not in (1, 3) or seg_len != 8 + comps * 3:
                return False
            have_sof = True
        elif marker == 0xDA:
            if not have_sof:
                return False
            have_sos = True
            pos += seg_len
            break
        pos += seg_len
    if not have_sof or not have_sos:
        return False
    while pos < n:
        if buf[pos] != 0xFF:
            pos += 1
            continue
        pos += 1
        while pos < n and buf[pos] == 0xFF:
            pos += 1
        if pos >= n:
            return False
        marker = buf[pos]
        pos += 1
        if marker == 0x00 or (0xD0 <= marker <= 0xD7):
            continue
        if marker == 0xD9:
            if n - pos <= 64 and all(b == 0x00 for b in buf[pos:]):
                return True
            return False
        if marker == 0xD8 or pos + 2 > n:
            return False
        seg_len = (buf[pos] << 8) | buf[pos + 1]
        if seg_len < 2 or seg_len > n - pos:
            return False
        pos += seg_len
    return False


def publish_dir_atomic(stage: Path, dest: Path) -> None:
    if os.name == "nt":
        stage.rename(dest)
        return
    libc = ctypes.CDLL(None, use_errno=True)
    renameat2 = libc.renameat2
    renameat2.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    if renameat2(-100, os.fsencode(stage), -100, os.fsencode(dest), 1):
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), str(dest))


def find_capture_binary(explicit: Path | None = None) -> Path | None:
    if explicit is not None:
        return explicit.resolve()
    candidates = [
        V2_ROOT / "native" / "capture",
        SCRIPT_PATH.parent / "native" / "capture",
        SCRIPT_PATH.parent.parent / "native" / "capture",
        Path("/userdata/pingpong-v2/native/capture"),
    ]
    for path in candidates:
        if path.is_file():
            return path.resolve()
    return None


def _read_text_if_readable(path: Path) -> str | None:
    try:
        if os.access(path, os.R_OK):
            return path.read_text("utf-8", errors="replace").strip()
    except OSError:
        return None
    return None


def _run_readonly_cmd(cmd: list[str], timeout_s: float = 3.0) -> str | None:
    exe = shutil.which(cmd[0])
    if not exe:
        return None
    try:
        proc = subprocess.run([exe, *cmd[1:]], capture_output=True, text=True, timeout=timeout_s)
        out = (proc.stdout or "") + (proc.stderr or "")
        return out.strip()
    except (OSError, subprocess.SubprocessError):
        return None


def probe_system(capture_bin: Path | None = None) -> dict:
    """Strictly read-only enumeration of J4 Type-C / USB / V4L2 sysfs nodes. Never opens `/dev/video*`."""
    resolved_bin = find_capture_binary(capture_bin)
    bin_info = None
    if resolved_bin is not None:
        exists = resolved_bin.is_file()
        bin_info = {
            "path": str(resolved_bin),
            "exists": exists,
            "executable": bool(exists and os.access(resolved_bin, os.X_OK)),
            "bytes": resolved_bin.stat().st_size if exists else None,
            "sha256": _sha256_file(resolved_bin) if exists else None,
        }

    report: dict = {
        "schema_version": 1,
        "command": "probe",
        "timestamp_utc": _utc_now_iso(),
        "platform": platform.system(),
        "release": platform.release(),
        "machine": platform.machine(),
        "python": platform.python_version(),
        "camera_opened": False,
        "capture_binary": bin_info,
        "typec_port0": {},
        "usb_roles": {},
        "usb_23000000_mode": None,
        "lsusb_tree": None,
        "lsusb": None,
        "video_nodes": [],
        "usb_uvc_candidates": [],
        "recommended_device": None,
    }

    if platform.system() != "Linux":
        report["note"] = "Non-Linux host: Linux sysfs/V4L2 enumeration skipped; use `self-test` or `sample --synthetic` offline."
        return report

    port0 = Path("/sys/class/typec/port0")
    if port0.is_dir():
        for attr in ("port_type", "data_role", "power_role", "orientation", "power_operation_mode", "preferred_role"):
            val = _read_text_if_readable(port0 / attr)
            if val is not None:
                report["typec_port0"][attr] = val

    role_root = Path("/sys/class/usb_role")
    if role_root.is_dir():
        for item in sorted(role_root.iterdir()):
            val = _read_text_if_readable(item / "role")
            if val is not None:
                report["usb_roles"][item.name] = val

    report["usb_23000000_mode"] = _read_text_if_readable(Path("/sys/kernel/debug/usb/23000000.usb/mode"))
    report["lsusb_tree"] = _run_readonly_cmd(["lsusb", "-t"])
    report["lsusb"] = _run_readonly_cmd(["lsusb"])

    v4l_root = Path("/sys/class/video4linux")
    if v4l_root.is_dir():
        def _video_sort_key(p: Path) -> tuple[int, str]:
            suffix = p.name.removeprefix("video")
            return (int(suffix), p.name) if suffix.isdigit() else (10**9, p.name)

        for entry in sorted(v4l_root.glob("video*"), key=_video_sort_key):
            dev_path = Path("/dev") / entry.name
            sys_dev = None
            try:
                sys_dev = str((entry / "device").resolve())
            except OSError:
                sys_dev = None
            name = _read_text_if_readable(entry / "name")
            index_txt = _read_text_if_readable(entry / "index")
            index_val = int(index_txt) if index_txt and index_txt.isdigit() else None
            is_usb = bool(sys_dev and "usb" in sys_dev.lower())
            # In Linux uvcvideo, index 0 is the Video Capture stream node and index 1 is Metadata Capture.
            is_uvc_capture_candidate = bool(is_usb and (index_val == 0 or index_val is None))
            node_info = {
                "device": str(dev_path),
                "name": name,
                "index": index_val,
                "sysfs_device": sys_dev,
                "is_usb": is_usb,
                "is_uvc_capture_candidate": is_uvc_capture_candidate,
                "rw_access": os.access(dev_path, os.R_OK | os.W_OK),
            }
            if is_usb or entry.name.startswith("video7"):
                report["video_nodes"].append(node_info)
            if is_uvc_capture_candidate:
                report["usb_uvc_candidates"].append(str(dev_path))

    candidates = report["usb_uvc_candidates"]
    if "/dev/video73" in candidates:
        report["recommended_device"] = "/dev/video73"
    elif candidates:
        report["recommended_device"] = candidates[0]
    return report


def _make_synthetic_stereo_jpeg(pair_id: int) -> bytes:
    """Create a deterministic 2560x720 grayscale stitched stereo JPEG for offline self-tests."""
    canvas = np.full((EYE_SIZE[1], STITCHED_SIZE[0]), 32, dtype=np.uint8)
    # Left eye (0..1279): subtle horizontal gradient + moving bright disk
    xs = np.linspace(20, 70, EYE_SIZE[0], dtype=np.uint8)
    canvas[:, : EYE_SIZE[0]] = xs[None, :]
    # Right eye (1280..2559): mirrored gradient + shifted disk
    canvas[:, EYE_SIZE[0] :] = xs[::-1][None, :]
    cx_l = 420 + (pair_id * 28) % 440
    cy = 340 - (pair_id * 15) % 160
    cx_r = EYE_SIZE[0] + max(60, cx_l - 48)
    cv2.circle(canvas, (cx_l, cy), 18, 235, -1)
    cv2.circle(canvas, (cx_r, cy), 18, 235, -1)
    cv2.putText(canvas, f"SYNTH L #{pair_id:03d}", (32, 64), cv2.FONT_HERSHEY_SIMPLEX, 1.2, 220, 2, cv2.LINE_AA)
    cv2.putText(canvas, f"SYNTH R #{pair_id:03d}", (EYE_SIZE[0] + 32, 64), cv2.FONT_HERSHEY_SIMPLEX, 1.2, 220, 2, cv2.LINE_AA)
    ok, encoded = cv2.imencode(".jpg", canvas, [int(cv2.IMWRITE_JPEG_QUALITY), 88])
    if not ok:
        raise OSError("Failed to encode synthetic stereo JPEG")
    return encoded.tobytes()


def _iter_synthetic_frames(count: int):
    base_ns = 1_000_000_000_000
    step_ns = 16_666_667  # ~60 fps
    for idx in range(1, count + 1):
        ts = base_ns + (idx - 1) * step_ns
        raw = _make_synthetic_stereo_jpeg(idx)
        yield (
            {
                "pair_id": idx,
                "sequence": idx - 1,
                "timestamp_ns": ts,
                "eye_timestamp_ns": [ts, ts],
                "camera_frame_id": [idx - 1, idx - 1],
                "time_source": "synthetic_offline_clock",
                "file": f"images/{idx:08d}.jpg",
            },
            raw,
        )


def _iter_live_native_capture(
    capture_bin: Path,
    device: str,
    capture_seconds: float,
    exposure: str,
    raw_stage: Path,
) -> tuple[list[tuple[dict, bytes]], dict | None, dict]:
    if not capture_bin.is_file():
        raise FileNotFoundError(f"native/capture binary not found: {capture_bin}")
    raw_stage.mkdir(parents=True, exist_ok=True)
    cmd = [str(capture_bin), device, f"{capture_seconds:g}", exposure]
    timeout_s = max(12.0, capture_seconds + 12.0)
    t0 = time.monotonic()
    proc = subprocess.run(cmd, cwd=raw_stage, capture_output=True, text=True, timeout=timeout_s)
    elapsed_s = round(time.monotonic() - t0, 4)
    exec_info = {
        "command": cmd,
        "returncode": proc.returncode,
        "elapsed_s": elapsed_s,
        "stdout": proc.stdout.strip(),
        "stderr": proc.stderr.strip(),
    }
    if proc.returncode != 0:
        raise RuntimeError(
            f"native/capture exited with code {proc.returncode}: {proc.stderr.strip() or proc.stdout.strip()}"
        )
    exp_path = raw_stage / "exposure.json"
    exposure_info = json.loads(exp_path.read_text("utf-8")) if exp_path.is_file() else None
    csv_path = raw_stage / "capture.csv"
    if not csv_path.is_file():
        raise FileNotFoundError(f"native/capture did not produce capture.csv in {raw_stage}")
    records: list[tuple[dict, bytes]] = []
    with csv_path.open(newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            pid = int(row["pair_id"])
            seq = int(row["sequence"])
            ts = int(row["timestamp_ns"])
            rel = row["file"]
            img_path = (raw_stage / rel).resolve()
            if not img_path.is_relative_to(raw_stage.resolve()):
                raise ValueError(f"Unsafe captured file path: {rel}")
            raw = img_path.read_bytes()
            records.append(
                (
                    {
                        "pair_id": pid,
                        "sequence": seq,
                        "timestamp_ns": ts,
                        "eye_timestamp_ns": [ts, ts],
                        "camera_frame_id": [seq, seq],
                        "time_source": row["time_source"],
                        "file": rel,
                    },
                    raw,
                )
            )
    return records, exposure_info, exec_info


def _eye_stats(gray: np.ndarray) -> dict:
    return {
        "mean": round(float(gray.mean()), 2),
        "std": round(float(gray.std()), 2),
        "min": int(gray.min()),
        "max": int(gray.max()),
    }


def sample_frames(
    output: Path,
    *,
    frames: int = 1,
    max_seconds: float | None = None,
    device: str = "auto",
    exposure: str = "auto",
    capture_bin: Path | None = None,
    input_path: Path | None = None,
    synthetic: bool = False,
) -> dict:
    if synthetic and input_path is not None:
        raise ValueError("Cannot specify both --synthetic and --input")
    req_frames, budget_seconds = validate_bounds(frames, max_seconds)
    norm_exposure = normalize_exposure(exposure)

    dest = output.resolve()
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        raise FileExistsError(f"Output directory already exists (refusing to overwrite): {dest}")

    source_mode = "synthetic_offline_selftest" if synthetic else ("recorded_file_replay" if input_path is not None else "live_v4l2_native_capture")
    camera_opened = source_mode == "live_v4l2_native_capture"
    resolved_device: str | None = None
    capture_exec: dict | None = None
    exposure_info: dict | None = None

    with tempfile.TemporaryDirectory(prefix=f".j4-stage-{dest.name}-", dir=dest.parent) as tmp:
        tmp_path = Path(tmp)
        stage = tmp_path / "case"
        images_dir = stage / "images"
        images_dir.mkdir(parents=True)

        if synthetic:
            source_iter = _iter_synthetic_frames(req_frames)
            exposure_info = {"mode": "synthetic", "requested": norm_exposure, "actual": None, "auto_control": None, "quantized": False}
        elif input_path is not None:
            resolved_input = input_path.resolve()
            if resolved_input.is_dir() and (resolved_input / "exposure.json").is_file():
                exposure_info = json.loads((resolved_input / "exposure.json").read_text("utf-8"))
            else:
                exposure_info = {"mode": "replay", "requested": norm_exposure, "actual": None, "auto_control": None, "quantized": False}
            source_iter = recorded(resolved_input)
        else:
            if capture_bin is None and platform.system() != "Linux":
                raise RuntimeError(
                    "Live J4 V4L2 capture requires Linux (AFH03 board). On Windows, run `self-test`, `--synthetic`, or `--input <path>`."
                )
            resolved_bin = find_capture_binary(capture_bin)
            if resolved_bin is None or not resolved_bin.is_file():
                raise FileNotFoundError(
                    "Cannot locate `native/capture`; pass `--capture-bin /path/to/native/capture`."
                )
            if device == "auto":
                probe = probe_system(resolved_bin)
                resolved_device = probe.get("recommended_device")
                if not resolved_device:
                    raise RuntimeError(
                        "No USB UVC Video Capture device found via read-only sysfs probe. "
                        "Plug the OV9281 camera into AFH03 J4 first and verify with `j4_sample.py probe`."
                    )
            else:
                resolved_device = device
            raw_stage = tmp_path / "raw_capture"
            live_records, exposure_info, capture_exec = _iter_live_native_capture(
                resolved_bin, resolved_device, budget_seconds, norm_exposure, raw_stage
            )
            source_iter = iter(live_records)

        manifest_frames = []
        csv_rows = []
        frame_stats = []
        last_ts: int | None = None
        last_pid: int | None = None
        dts_ms: list[float] = []

        for meta, raw in source_iter:
            if len(manifest_frames) >= req_frames:
                break
            pid = int(meta["pair_id"])
            ts = int(meta["timestamp_ns"])
            cam_ids = meta.get("camera_frame_id")
            seq = int(meta["sequence"]) if "sequence" in meta else (int(cam_ids[0]) if cam_ids else pid - 1)
            eye_ts = [int(t) for t in meta.get("eye_timestamp_ns", [ts, ts])]
            if len(eye_ts) != 2 or min(eye_ts) < 0 or ts < 0 or pid < 1:
                raise ValueError(f"Invalid pair_id or timestamp in frame {pid}")
            if last_ts is not None and (ts <= last_ts or pid <= last_pid):
                raise ValueError(f"Non-monotonic pair_id/timestamp: ({last_pid}, {last_ts}) -> ({pid}, {ts})")

            src_ext = Path(meta.get("file", "frame.jpg")).suffix.lower()
            if src_ext not in {".jpg", ".jpeg", ".png", ".bmp"}:
                raise ValueError(f"Unsupported frame extension: {src_ext!r}")
            jpeg_ok: bool | None = None
            if src_ext in {".jpg", ".jpeg"}:
                jpeg_ok = valid_jpeg_structure(raw, STITCHED_SIZE[0], STITCHED_SIZE[1])
                if not jpeg_ok:
                    raise ValueError(f"Frame {pid} failed strict 2560x720 MJPEG structure validation")

            left, right = stereo(raw, EYE_SIZE)
            rel_file = f"images/{pid:08d}{src_ext}"
            (stage / rel_file).write_bytes(raw)
            digest = _sha256_bytes(raw)

            if last_ts is not None:
                dts_ms.append(round((ts - last_ts) / 1_000_000.0, 4))
            last_ts = ts
            last_pid = pid

            time_source = str(meta.get("time_source") or "unknown")
            manifest_frames.append(
                {
                    "pair_id": pid,
                    "timestamp_ns": ts,
                    "eye_timestamp_ns": eye_ts,
                    "camera_frame_id": [seq, seq],
                    "time_source": time_source,
                    "file": rel_file,
                    "sha256": digest,
                    "bytes": len(raw),
                }
            )
            csv_rows.append((pid, seq, ts, time_source, rel_file))
            frame_stats.append(
                {
                    "pair_id": pid,
                    "sequence": seq,
                    "timestamp_ns": ts,
                    "bytes": len(raw),
                    "jpeg_structure_valid": jpeg_ok,
                    "left": _eye_stats(left),
                    "right": _eye_stats(right),
                }
            )

        if not manifest_frames:
            raise RuntimeError("Sampler received zero valid stereo frames")

        with (stage / "capture.csv").open("w", newline="", encoding="utf-8") as fh:
            writer = csv.writer(fh)
            writer.writerow(["pair_id", "sequence", "timestamp_ns", "time_source", "file"])
            writer.writerows(csv_rows)

        if exposure_info is not None:
            (stage / "exposure.json").write_text(json.dumps(exposure_info, ensure_ascii=False, indent=2) + "\n", "utf-8")

        manifest = {
            "schema_version": 1,
            "source_mode": source_mode,
            "camera_opened": camera_opened,
            "eye_size": list(EYE_SIZE),
            "stitched_size": list(STITCHED_SIZE),
            "eye_order": ["left", "right"],
            "device": resolved_device,
            "exposure": exposure_info,
            "created_at_utc": _utc_now_iso(),
            "frames": manifest_frames,
        }
        (stage / "manifest.json").write_text(json.dumps(manifest, allow_nan=False, ensure_ascii=False, indent=2) + "\n", "utf-8")

        dt_summary = None
        if dts_ms:
            dt_summary = {
                "count": len(dts_ms),
                "min_ms": min(dts_ms),
                "median_ms": round(statistics.median(dts_ms), 4),
                "max_ms": max(dts_ms),
                "approx_fps_from_median": round(1000.0 / statistics.median(dts_ms), 2) if statistics.median(dts_ms) > 0 else None,
            }

        summary = {
            "schema_version": 1,
            "status": "ok",
            "source_mode": source_mode,
            "camera_opened": camera_opened,
            "output": str(dest),
            "created_at_utc": _utc_now_iso(),
            "device": resolved_device,
            "input": str(input_path.resolve()) if input_path is not None else None,
            "requested_frames": req_frames,
            "captured_frames": len(manifest_frames),
            "short_capture": len(manifest_frames) < req_frames,
            "capture_seconds_budget": budget_seconds,
            "max_seconds_cap": MAX_SECONDS,
            "max_frames_cap": MAX_FRAMES,
            "exposure": exposure_info,
            "native_capture_exec": capture_exec,
            "dt_ms": dt_summary,
            "manifest_sha256": _sha256_file(stage / "manifest.json"),
            "capture_csv_sha256": _sha256_file(stage / "capture.csv"),
            "frames": frame_stats,
        }
        (stage / "sample_summary.json").write_text(json.dumps(summary, allow_nan=False, ensure_ascii=False, indent=2) + "\n", "utf-8")
        publish_dir_atomic(stage, dest)

    return summary


def verify_sample_dir(directory: Path) -> dict:
    root = directory.resolve()
    manifest_path = root / "manifest.json"
    csv_path = root / "capture.csv"
    summary_path = root / "sample_summary.json"
    if not manifest_path.is_file():
        raise FileNotFoundError(f"Missing manifest.json: {manifest_path}")
    if not csv_path.is_file():
        raise FileNotFoundError(f"Missing capture.csv: {csv_path}")

    manifest = json.loads(manifest_path.read_text("utf-8-sig"))
    expected_frames = manifest.get("frames", [])
    if not expected_frames:
        raise ValueError("manifest.json contains zero frames")

    # Verify round-trip compatibility with `v2/inputs.py::recorded()` and `stereo()`.
    roundtrip = list(recorded(root))
    if len(roundtrip) != len(expected_frames):
        raise ValueError(f"recorded() yielded {len(roundtrip)} frames, manifest lists {len(expected_frames)}")

    with csv_path.open(newline="", encoding="utf-8") as fh:
        csv_rows = list(csv.DictReader(fh))
    if len(csv_rows) != len(expected_frames):
        raise ValueError(f"capture.csv has {len(csv_rows)} rows, manifest lists {len(expected_frames)}")

    last_ts = None
    last_pid = None
    verified_count = 0
    for (meta, raw), row, item in zip(roundtrip, csv_rows, expected_frames):
        pid = int(meta["pair_id"])
        ts = int(meta["timestamp_ns"])
        if pid != int(row["pair_id"]) or ts != int(row["timestamp_ns"]) or meta["file"] != row["file"]:
            raise ValueError(f"capture.csv / manifest.json mismatch at pair_id={pid}")
        if _sha256_bytes(raw) != item["sha256"]:
            raise ValueError(f"SHA-256 mismatch at pair_id={pid}")
        if last_ts is not None and (ts <= last_ts or pid <= last_pid):
            raise ValueError(f"Non-monotonic timestamps at pair_id={pid}")
        ext = Path(meta["file"]).suffix.lower()
        if ext in {".jpg", ".jpeg"} and not valid_jpeg_structure(raw, STITCHED_SIZE[0], STITCHED_SIZE[1]):
            raise ValueError(f"Invalid 2560x720 MJPEG structure at pair_id={pid}")
        left, right = stereo(raw, EYE_SIZE)
        if left.shape != (EYE_SIZE[1], EYE_SIZE[0]) or right.shape != (EYE_SIZE[1], EYE_SIZE[0]):
            raise ValueError(f"Unexpected stereo decode shape at pair_id={pid}")
        last_ts = ts
        last_pid = pid
        verified_count += 1

    return {
        "schema_version": 1,
        "status": "verified",
        "directory": str(root),
        "source_mode": manifest.get("source_mode"),
        "camera_opened": manifest.get("camera_opened"),
        "verified_frames": verified_count,
        "manifest_sha256": _sha256_file(manifest_path),
        "capture_csv_sha256": _sha256_file(csv_path),
        "summary_present": summary_path.is_file(),
        "inputs_py_compatible": True,
    }


def _create_mock_native_capture(folder: Path) -> Path:
    """Create a cross-platform mock matching `v2/native/capture <device> <seconds> <exposure>` CLI."""
    py_script = folder / "mock_capture.py"
    py_script.write_text(
        """import csv, json, pathlib, sys
import cv2, numpy as np

if len(sys.argv) != 4:
    sys.exit(2)
device, seconds_s, exposure = sys.argv[1], float(sys.argv[2]), sys.argv[3]
if not (0.0 < seconds_s <= 10.0):
    sys.exit(2)
cwd = pathlib.Path.cwd()
(cwd / "images").mkdir(exist_ok=True)
with (cwd / "capture.csv").open("w", newline="", encoding="utf-8") as fh:
    w = csv.writer(fh)
    w.writerow(["pair_id", "sequence", "timestamp_ns", "time_source", "file"])
    for i in range(1, 7):
        img = np.full((720, 2560), 40 + i * 10, dtype=np.uint8)
        cv2.circle(img, (300 + i * 20, 300), 16, 230, -1)
        cv2.circle(img, (1580 + i * 20, 300), 16, 230, -1)
        ok, buf = cv2.imencode(".jpg", img, [int(cv2.IMWRITE_JPEG_QUALITY), 85])
        assert ok
        rel = f"images/{i:08d}.jpg"
        (cwd / rel).write_bytes(buf.tobytes())
        w.writerow([i, i + 99, 2_000_000_000 + i * 16_666_667, "v4l2_monotonic", rel])
exp_rec = {"mode": exposure if exposure in ("auto", "keep") else "manual",
           "requested": exposure if exposure in ("auto", "keep") else int(exposure),
           "actual": 120, "auto_control": 3 if exposure == "auto" else 1, "quantized": False}
(cwd / "exposure.json").write_text(json.dumps(exp_rec) + "\\n", encoding="utf-8")
""",
        encoding="utf-8",
    )
    if os.name == "nt":
        wrapper = folder / "mock_capture.cmd"
        wrapper.write_text(f'@echo off\r\n"{sys.executable}" "{py_script}" %*\r\n', encoding="utf-8")
        return wrapper
    wrapper = folder / "mock_capture.sh"
    wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{py_script}" "$@"\n', encoding="utf-8")
    wrapper.chmod(0o755)
    return wrapper


def run_self_test(report_path: Path | None = None) -> dict:
    """Offline self-test covering probe, single-frame, finite-frame, replay, mock native/capture, and safety caps."""
    checks: list[dict] = []
    with tempfile.TemporaryDirectory(prefix="j4-sample-selftest-") as tmp:
        root = Path(tmp)

        # 1. Read-only probe must never open camera
        probe = probe_system()
        assert probe["camera_opened"] is False
        checks.append({"name": "probe_readonly", "passed": True, "camera_opened": False, "platform": probe["platform"]})

        # 2. Single-frame synthetic sample + verify
        out1 = root / "single_frame"
        s1 = sample_frames(out1, frames=1, exposure="auto", synthetic=True)
        v1 = verify_sample_dir(out1)
        assert s1["captured_frames"] == 1 and s1["camera_opened"] is False and v1["verified_frames"] == 1
        checks.append({"name": "synthetic_single_frame", "passed": True, "frames": 1, "manifest_sha256": v1["manifest_sha256"]})

        # 3. Finite-frame synthetic sample (5 frames) + verify
        out5 = root / "five_frames"
        s5 = sample_frames(out5, frames=5, exposure="keep", synthetic=True)
        v5 = verify_sample_dir(out5)
        assert s5["captured_frames"] == 5 and v5["verified_frames"] == 5
        assert s5["dt_ms"]["count"] == 4
        checks.append({"name": "synthetic_finite_frames", "passed": True, "frames": 5, "dt_ms": s5["dt_ms"]})

        # 4. File replay slice (3 frames from 5-frame recording) + verify
        out3 = root / "replay_three"
        s3 = sample_frames(out3, frames=3, input_path=out5)
        v3 = verify_sample_dir(out3)
        assert s3["source_mode"] == "recorded_file_replay" and s3["captured_frames"] == 3 and v3["verified_frames"] == 3
        checks.append({"name": "recorded_file_replay_slice", "passed": True, "frames": 3})

        # 5. Mock native/capture subprocess integration (trims 6 mock frames down to requested 4)
        mock_bin = _create_mock_native_capture(root)
        out_mock = root / "mock_native_4"
        sm = sample_frames(out_mock, frames=4, max_seconds=1.5, device="/dev/mock_video73", exposure="auto", capture_bin=mock_bin)
        vm = verify_sample_dir(out_mock)
        assert sm["captured_frames"] == 4 and vm["verified_frames"] == 4
        assert sm["exposure"]["auto_control"] == 3 and sm["native_capture_exec"]["returncode"] == 0
        checks.append({"name": "mock_native_capture_integration", "passed": True, "frames": 4, "mock_device": "/dev/mock_video73"})

        # 6. Hard safety guard rejections
        rejected = []
        for label, fn in (
            ("frames_zero", lambda: sample_frames(root / "bad0", frames=0, synthetic=True)),
            ("frames_over_cap", lambda: sample_frames(root / "bad121", frames=MAX_FRAMES + 1, synthetic=True)),
            ("seconds_over_cap", lambda: sample_frames(root / "badsec", frames=1, max_seconds=MAX_SECONDS + 0.5, synthetic=True)),
            ("invalid_exposure", lambda: sample_frames(root / "badexp", frames=1, exposure="invalid", synthetic=True)),
            ("existing_output", lambda: sample_frames(out1, frames=1, synthetic=True)),
        ):
            try:
                fn()
            except (ValueError, FileExistsError) as exc:
                rejected.append({"case": label, "rejected_with": type(exc).__name__})
            else:
                raise AssertionError(f"Safety guard failed to reject {label}")
        checks.append({"name": "safety_guards", "passed": True, "rejected_cases": rejected})

    result = {
        "schema_version": 1,
        "command": "self-test",
        "status": "passed",
        "timestamp_utc": _utc_now_iso(),
        "camera_opened": False,
        "hardware_camera_tested": False,
        "script_path": str(SCRIPT_PATH),
        "script_sha256": _sha256_file(SCRIPT_PATH),
        "checks": checks,
    }
    if report_path is not None:
        rp = report_path.resolve()
        rp.parent.mkdir(parents=True, exist_ok=True)
        rp.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", "utf-8")
    return result


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Bounded single-frame / finite-frame J4 USB UVC stereo camera sampler and offline self-test."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_probe = sub.add_parser("probe", help="Read-only sysfs/USB enumeration (never opens /dev/video*).")
    p_probe.add_argument("--capture-bin", type=Path, default=None, help="Optional path to native/capture binary.")

    p_sample = sub.add_parser("sample", help="Run ONE bounded single/finite-frame sample (max 120 frames, <= 10 s).")
    p_sample.add_argument("--output", type=Path, required=True, help="New non-existent output directory.")
    p_sample.add_argument("--frames", type=int, default=1, help=f"Exact target frame count in [1, {MAX_FRAMES}] (default: 1).")
    p_sample.add_argument(
        "--max-seconds",
        type=float,
        default=None,
        help=f"Hard capture duration budget in (0, {MAX_SECONDS}] seconds (default: auto-computed from --frames).",
    )
    p_sample.add_argument("--device", default="auto", help="V4L2 device path (default: auto USB UVC discovery, e.g. /dev/video73).")
    p_sample.add_argument("--exposure", default="auto", help="Exposure: auto | keep | positive integer (default: auto).")
    p_sample.add_argument("--capture-bin", type=Path, default=None, help="Path to board ARM64 `native/capture` binary.")
    p_sample.add_argument("--input", type=Path, default=None, help="Offline replay source (recording dir, manifest.json, or video).")
    p_sample.add_argument("--synthetic", action="store_true", help="Offline synthetic 2560x720 stereo JPEG self-test mode.")

    p_verify = sub.add_parser("verify", help="Verify a sampled directory (hashes, JPEG structure, 2560x720 stereo decode, inputs.py).")
    p_verify.add_argument("directory", type=Path, help="Sampled output directory to verify.")

    p_test = sub.add_parser("self-test", help="Run full offline self-test without opening any physical camera.")
    p_test.add_argument("--report", type=Path, default=None, help="Optional JSON report output path.")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "probe":
        print(json.dumps(probe_system(args.capture_bin), ensure_ascii=False, indent=2))
        return 0
    if args.command == "sample":
        summary = sample_frames(
            args.output,
            frames=args.frames,
            max_seconds=args.max_seconds,
            device=args.device,
            exposure=args.exposure,
            capture_bin=args.capture_bin,
            input_path=args.input,
            synthetic=args.synthetic,
        )
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        print("SAMPLE_SAVED", summary["output"], flush=True)
        return 0
    if args.command == "verify":
        print(json.dumps(verify_sample_dir(args.directory), ensure_ascii=False, indent=2))
        return 0
    if args.command == "self-test":
        print(json.dumps(run_self_test(args.report), ensure_ascii=False, indent=2))
        return 0
    parser.error(f"Unknown command: {args.command}")
    return 2


if __name__ == "__main__":
    if os.name == "nt":
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    raise SystemExit(main())
