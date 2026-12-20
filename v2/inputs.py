import csv
import hashlib
import json
import math
from pathlib import Path

import cv2
import numpy as np


def contained(root, name):
    path = (root / name).resolve()
    if not path.is_relative_to(root.resolve()):
        raise ValueError(f"Frame outside recording: {name}")
    return path


def recorded(path):
    if path.is_dir():
        if (path / "capture.csv").is_file() and not (path / "case.json").is_file():
            yield from captured(path)
            return
        candidates = (path / "manifest.json", path / "input/manifest.json", path / "case.json")
        path = next((p for p in candidates if p.is_file()), path)
    if path.suffix.lower() != ".json":
        yield from video(path)
        return
    manifest = json.loads(path.read_text("utf-8-sig"))
    for frame in manifest.get("frames", manifest.get("pairs", [])):
        src = contained(path.parent, frame["file"])
        raw = src.read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        if frame.get("sha256") != digest:
            raise ValueError(f"Frame hash mismatch: {src}")
        yield frame, raw


def captured(root):
    with (root / "capture.csv").open(newline="") as stream:
        for record in csv.DictReader(stream):
            timestamp = int(record["timestamp_ns"])
            seq = int(record["sequence"])
            yield dict(pair_id=int(record["pair_id"]), timestamp_ns=timestamp,
                       eye_timestamp_ns=[timestamp, timestamp], camera_frame_id=[seq, seq],
                       time_source=record["time_source"], file=record["file"]), contained(root,record["file"]).read_bytes()


def video(path):
    cap = cv2.VideoCapture(str(path))
    if not cap.isOpened():
        raise ValueError(f"Cannot open video or recording manifest: {path}")
    try:
        fps = cap.get(cv2.CAP_PROP_FPS)
        if not math.isfinite(fps) or fps <= 0:
            raise ValueError("Missing video frame rate")
        last = -1
        n = 0
        while True:
            ok, image = cap.read()
            if not ok:
                break
            n += 1
            pts_ms = cap.get(cv2.CAP_PROP_POS_MSEC)
            ts = round(pts_ms*1e6) if math.isfinite(pts_ms) else -1
            source = "video_pts"
            if ts <= last:
                ts = last + round(1e9/fps)
                source = "video_fps_estimate"
            last = ts
            ok, raw = cv2.imencode(".png", image)
            if not ok:
                raise OSError("PNG encoding failed")
            yield dict(pair_id=n, timestamp_ns=ts, file=f"images/{n:08}.png",
                       eye_timestamp_ns=[ts, ts], camera_frame_id=[n-1, n-1],
                       time_source=source), raw.tobytes()
        expected = cap.get(cv2.CAP_PROP_FRAME_COUNT)
        if expected > 0 and n + .5 < expected:
            raise IOError(f"Video decoding stopped at {n} of {expected:g} frames")
    finally:
        cap.release()


def stereo(raw, eye_size):
    image = cv2.imdecode(np.frombuffer(raw, np.uint8), cv2.IMREAD_GRAYSCALE)
    w, h = eye_size
    if image is None or image.shape != (h, w*2):
        raise ValueError(f"Expected stitched pair of {w} x {h} eyes")
    return np.ascontiguousarray(image[:, :w]), np.ascontiguousarray(image[:, w:])
