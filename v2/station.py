import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, contextmanager
import ctypes
from datetime import datetime, timezone
import errno
import hashlib
import json
import math
import os
import signal
import sys
import subprocess
import tempfile
import time
from pathlib import Path
from typing import NamedTuple

vendor = Path(__file__).resolve().parent / "vendor"
if vendor.is_dir():
    sys.path.insert(0, str(vendor))
import cv2

from detection import DualCoreDetector, Detector, ROOT, identity
from inputs import recorded, captured, stereo
from movement import cpu_mask, reduced, refine

_INT32_MAX = 2_147_483_647
_TIMING_STAGES = (
    "pair_total_ms",
    "read_decode_ms",
    "stream_read_ms",
    "stereo_decode_ms",
    "reduced_ms",
    "detect_ms",
    "mask_ms",
    "refine_ms",
    "measure_ms",
    "io_write_ms",
    "mask_png_write_ms",
    "image_write_ms",
    "other_ms",
)


def resolve_mask_backend(command, backend, mask_backend=None):
    if mask_backend is None:
        return "fpga" if command == "capture" or backend == "rknn" else "cpu"
    if mask_backend not in ("cpu", "fpga"):
        raise ValueError(f"Unsupported mask backend: {mask_backend!r}")
    return mask_backend


def _ns_to_ms(ns):
    return round(ns / 1_000_000.0, 6)


def _percentile(sorted_values, q):
    if not sorted_values:
        return None
    if len(sorted_values) == 1:
        return sorted_values[0]
    pos = (len(sorted_values) - 1) * (q / 100.0)
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return sorted_values[lo]
    frac = pos - lo
    return sorted_values[lo] + (sorted_values[hi] - sorted_values[lo]) * frac


def _summarize_pairs(records):
    count = len(records)
    if count == 0:
        return dict(count=0, fps=None, stages={})
    stages = {}
    for key in _TIMING_STAGES:
        values = sorted(float(item[key]) for item in records)
        total = sum(values)
        stages[key] = dict(
            sum=round(total, 6),
            mean=round(total / count, 6),
            min=round(values[0], 6),
            p50=round(_percentile(values, 50.0), 6),
            p95=round(_percentile(values, 95.0), 6),
            max=round(values[-1], 6),
        )
    total_pair_ms = stages["pair_total_ms"]["sum"]
    fps = round(count / (total_pair_ms / 1000.0), 4) if total_pair_ms > 0 else None
    return dict(count=count, fps=fps, stages=stages)


class _DecodedFrame(NamedTuple):
    meta: dict
    raw: bytes
    pair_id: int
    timestamp_ns: int
    eye_timestamp_ns: list
    eyes: tuple
    small: tuple
    read_ns: int
    decode_ns: int
    reduced_ns: int


def _prefetch(source):
    """Advance an ordered generator by one item on a dedicated worker."""
    end = object()
    with ThreadPoolExecutor(max_workers=1) as worker:
        pending = worker.submit(next, source, end)
        while (item := pending.result()) is not end:
            pending = worker.submit(next, source, end)
            yield item


def _decode_frames(stream, eye_size):
    previous_id = previous_time = None
    iterator = iter(stream)
    while True:
        started = time.perf_counter_ns()
        try:
            meta, raw = next(iterator)
        except StopIteration:
            return
        decoded_start = time.perf_counter_ns()
        pid, ts = int(meta["pair_id"]), int(meta["timestamp_ns"])
        times = meta.get("eye_timestamp_ns", [ts, ts])
        if (len(times) != 2 or min(times) < 0 or ts < 0 or ts > 9_223_372_036_854_775_807 or pid < 0
                or (previous_time is not None and (ts <= previous_time or pid <= previous_id))):
            raise ValueError(f"Out-of-order pair or timestamp: {pid}")
        eyes = stereo(raw, eye_size)
        reduced_start = time.perf_counter_ns()
        small = tuple(reduced(gray) for gray in eyes)
        yield _DecodedFrame(meta, raw, pid, ts, times, eyes, small, decoded_start - started,
                            reduced_start - decoded_start, time.perf_counter_ns() - reduced_start)
        previous_id, previous_time = pid, ts


def _fpga_masks(fpga, frame, reference_id, threshold):
    masks, elapsed = [], []
    for eye, image in enumerate(frame.small):
        started = time.perf_counter_ns()
        masks.append(fpga.step(image, eye, frame.pair_id, frame.eye_timestamp_ns[eye], reference_id, threshold))
        elapsed.append(time.perf_counter_ns() - started)
    return masks, elapsed


def _detect_frames(source, engine, submit_masks=None):
    def finish(frame, futures, masks):
        (left, left_start, left_end), (right, right_start, right_end) = (
            future.result() for future in futures
        )
        return frame, (left, right), max(left_end, right_end) - min(left_start, right_start), masks

    with closing(source):
        pending = reference_id = None
        for frame in source:
            detections = engine.submit_pair(frame.eyes, frame.small)
            masks = submit_masks(frame, reference_id) if submit_masks is not None else None
            next_pair = frame, detections, masks
            if pending is not None:
                yield finish(*pending)
            pending = next_pair
            reference_id = frame.pair_id
        if pending is not None:
            yield finish(*pending)


def _write_json_atomic(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, allow_nan=False, ensure_ascii=False, indent=2)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(text)
            stream.write("\n")
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def normalize_exposure(value):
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


def open_fpga():
    from fpga.motion import FpgaMotion

    try:
        return FpgaMotion()
    except RuntimeError as exc:
        text = str(exc)
        if "FPGA SGDMA open failed (-3)" in text or "FPGA SGDMA open failed (-6)" in text:
            prefix = os.environ.get("FPGA_MOTION_DEV_PREFIX") or "/dev/ANLOGIC-PCI0"
            nodes = (f"{prefix}_user", f"{prefix}_h2c_0", f"{prefix}_c2h_0")
            required = (nodes[0],) if "(-3)" in text else nodes
            for node in required:
                if not os.path.exists(node):
                    raise FileNotFoundError(
                        errno.ENOENT,
                        f"FPGA device node does not exist: {node} ({text})",
                        node,
                    ) from exc
            if os.name != "nt":
                import fcntl

                if "(-3)" in text:
                    user_node = nodes[0]
                    try:
                        fd = os.open(user_node, os.O_RDWR | os.O_CLOEXEC)
                    except OSError as os_err:
                        raise type(os_err)(
                            os_err.errno,
                            f"FPGA device open failed ({os_err.strerror}): {user_node} ({text})",
                            user_node,
                        ) from exc
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError as busy_err:
                        raise BlockingIOError(
                            busy_err.errno or errno.EAGAIN,
                            f"FPGA device is busy/locked by another process: {user_node} ({text})",
                            user_node,
                        ) from exc
                    except OSError as lock_err:
                        raise type(lock_err)(
                            lock_err.errno,
                            f"FPGA device lock failed ({lock_err.strerror}): {user_node} ({text})",
                            user_node,
                        ) from exc
                    finally:
                        os.close(fd)
                else:
                    for dma_node, flags in (
                        (nodes[1], os.O_WRONLY | os.O_NONBLOCK | os.O_CLOEXEC),
                        (nodes[2], os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC),
                    ):
                        try:
                            fd = os.open(dma_node, flags)
                        except OSError as dma_err:
                            if dma_err.errno == errno.ENXIO:
                                continue
                            raise type(dma_err)(
                                dma_err.errno,
                                f"FPGA DMA device open failed ({dma_err.strerror}): {dma_node} ({text})",
                                dma_node,
                            ) from exc
                        else:
                            os.close(fd)
        raise


def publish(stage, dest):
    if os.name == "nt":
        stage.rename(dest)
        return
    libc = ctypes.CDLL(None, use_errno=True)
    rename = libc.renameat2
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    if rename(-100, os.fsencode(stage), -100, os.fsencode(dest), 1):
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), str(dest))


@contextmanager
def staging(dest, capture):
    if not capture:
        with tempfile.TemporaryDirectory(prefix=".stage-", dir=dest.parent) as path:
            yield path
        return
    path = Path(tempfile.mkdtemp(prefix=dest.name+"-capture-", dir=dest.parent))
    try:
        yield path
    except BaseException:
        print("CAPTURE_RECOVERY", path/"case", file=sys.stderr, flush=True)
        raise
    else:
        path.rmdir()


@contextmanager
def performance_governors():
    import fcntl

    cpu = Path("/sys/devices/system/cpu/cpufreq")
    devfreq = Path("/sys/class/devfreq")
    paths = [*sorted(cpu.glob("policy*/scaling_governor")),
             devfreq / "27700000.npu/governor", devfreq / "dmc/governor"]

    def terminate(signum, _frame):
        raise SystemExit(128 + signum)

    with Path("/run/lock/pingpong-v2-performance.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("An AFH03 performance-mode job is already running") from exc
        original = {path: path.read_text().strip() for path in paths}
        handler = signal.signal(signal.SIGTERM, terminate)
        try:
            for path in paths:
                path.write_text("performance")
            yield
        finally:
            try:
                errors = []
                for path, value in original.items():
                    try:
                        path.write_text(value)
                    except OSError as exc:
                        errors.append(f"{path}: {exc}")
                if errors:
                    raise RuntimeError("Could not restore AFH03 frequency governors: " + "\n".join(errors))
            finally:
                signal.signal(signal.SIGTERM, handler)


def run(args):
    if getattr(args, "performance", False):
        if sys.platform != "linux" or (args.command == "analyze" and args.backend != "rknn"):
            raise ValueError("--performance is for AFH03 RKNN jobs")
        with performance_governors():
            _run(args)
    else:
        _run(args)


def _run(args):
    from measure import Measurement

    dest = args.output.resolve()
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        raise FileExistsError(dest)
    exposure = None
    if args.command == "capture":
        if not math.isfinite(args.seconds) or not 0 < args.seconds <= 3600:
            raise ValueError("Recording duration must be in (0, 3600] seconds")
        exposure = normalize_exposure(args.exposure)
    backend = "rknn" if args.command == "capture" else args.backend
    mask_backend = resolve_mask_backend(args.command, backend, getattr(args, "mask_backend", None))
    use_fpga = mask_backend == "fpga"
    motion_backend = "fpga" if use_fpga else "cpu_reference"
    dual_core = getattr(args, "stereo_mode", "serial") == "dual-core"
    pipeline = getattr(args, "pipeline", False)
    if pipeline and (backend != "rknn" or not dual_core):
        raise ValueError("--pipeline requires RKNN and dual-core stereo")
    timing_raw = getattr(args, "timing_json", None)
    timing_path = Path(timing_raw).resolve() if timing_raw is not None else None
    if timing_path is not None:
        if timing_path == dest:
            raise ValueError(f"Timing JSON path cannot equal output directory: {timing_path}")
        if timing_path.exists() and timing_path.is_dir():
            raise IsADirectoryError(timing_path)
    timing_enabled = timing_path is not None
    if timing_enabled:
        started_at_utc = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        t_run_start = time.perf_counter_ns()
        fpga_open_ns = 0
        detector_open_ns = 0
        measure_init_ns = 0
        init_total_ns = 0
        stream_loop_ns = 0
        stream_close_ns = 0
        case_json_ns = 0
        publish_ns = 0
        timing_pairs = []
    fpga = None
    engine = None
    try:
        if dest.exists():
            raise FileExistsError(dest)
        if use_fpga:
            if timing_enabled:
                t0 = time.perf_counter_ns()
            fpga = open_fpga()
            if timing_enabled:
                fpga_open_ns = time.perf_counter_ns() - t0
        if timing_enabled:
            t0 = time.perf_counter_ns()
        engine = (DualCoreDetector if dual_core else Detector)(backend, args.model)
        if timing_enabled:
            detector_open_ns = time.perf_counter_ns() - t0
            t0 = time.perf_counter_ns()
        config_hash = identity(ROOT / "version.json")
        calibration = ROOT / "calibration.json"
        if identity(calibration) != engine.profile["calibration_sha256"]:
            raise ValueError("Calibration hash differs from profile")
        pixel_release = pipeline and not getattr(args, "no_pixel_release", False)
        measure = Measurement(calibration, field_diagnostic=engine.profile["field_diagnostic_relaxed"],
                              pixel_release=pixel_release)
        if timing_enabled:
            now = time.perf_counter_ns()
            measure_init_ns = now - t0
            init_total_ns = now - t_run_start
        input_path = None
        with staging(dest, args.command == "capture") as temp, ExitStack() as workers:
            stage = Path(temp) / "case"
            images = stage / "images"
            images.mkdir(parents=True)
            exposure_info = None
            if args.command == "capture":
                subprocess.run([str(ROOT/"native"/"capture"), args.device, str(args.seconds), exposure],
                               cwd=stage, check=True, timeout=args.seconds + 15)
                if (stage / "exposure.json").is_file():
                    exposure_info = json.loads((stage / "exposure.json").read_text("utf-8"))
                stream = captured(stage)
            else:
                input_path = args.input.resolve()
                if input_path.is_dir() and (input_path / "exposure.json").is_file():
                    exposure_info = json.loads((input_path / "exposure.json").read_text("utf-8"))
                stream = recorded(input_path)
            frames = []
            prev, prev_id, prev_times = None, None, None
            first = None
            decoded = _decode_frames(stream, engine.profile["eye_size"])
            if pipeline:
                submit_masks = None
                if fpga is not None:
                    # Keep DMA single-owner and ordered while the two NPU cores infer independently.
                    dma = workers.enter_context(ThreadPoolExecutor(max_workers=1))
                    threshold = engine.profile["motion_threshold"]

                    def submit_masks(frame, reference_id):
                        return dma.submit(_fpga_masks, fpga, frame, reference_id, threshold)

                decode_ahead = workers.enter_context(closing(_prefetch(decoded)))
                infer = workers.enter_context(closing(_detect_frames(decode_ahead, engine, submit_masks)))
                stream_iter = workers.enter_context(closing(_prefetch(infer)))
            else:
                stream_iter = decoded
            if timing_enabled:
                t_loop_start = time.perf_counter_ns()
            while True:
                if timing_enabled:
                    t_pair_start = time.perf_counter_ns()
                try:
                    frame = next(stream_iter)
                except StopIteration:
                    if timing_enabled:
                        stream_close_ns = time.perf_counter_ns() - t_pair_start
                    break
                if pipeline:
                    frame, stereo_result, detect_wall_ns, mask_future = frame
                    mask_wait_ns = 0
                    if mask_future is not None:
                        wait_start = time.perf_counter_ns()
                        fpga_masks, fpga_eye_ns = mask_future.result()
                        mask_wait_ns = time.perf_counter_ns() - wait_start
                    if timing_enabled:
                        pipeline_wait_ns = time.perf_counter_ns() - t_pair_start
                meta, raw, pid, ts, times, eyes, small, stream_read_ns, stereo_decode_ns, reduced_ns = frame
                first = ts if first is None else first
                if timing_enabled:
                    detect_eye_ns = [0, 0]
                    mask_eye_ns = [0, 0]
                    refine_eye_ns = [0, 0]
                    mask_png_write_ns = 0
                    mask_pixels = {"left": None, "right": None}
                detected, movement, localized = {}, {}, {}
                release_masks = [None, None]
                if dual_core and not pipeline:
                    if timing_enabled:
                        detect_start = time.perf_counter_ns()
                    stereo_result = engine.pair(eyes)
                    if timing_enabled:
                        detect_wall_ns = time.perf_counter_ns() - detect_start
                for index, eye in enumerate(("left", "right")):
                    if timing_enabled:
                        t0 = time.perf_counter_ns()
                    detected[eye] = stereo_result[index] if dual_core else engine(eyes[index])
                    if timing_enabled and not dual_core:
                        detect_eye_ns[index] = time.perf_counter_ns() - t0
                    localized[eye] = [box for box in detected[eye] if box["label"] != "ball"]
                    if fpga is not None:
                        if pipeline:
                            binary = fpga_masks[index]
                            if timing_enabled:
                                mask_eye_ns[index] = fpga_eye_ns[index]
                        else:
                            if timing_enabled:
                                t0 = time.perf_counter_ns()
                            binary = fpga.step(small[index], index, pid, times[index], prev_id,
                                               engine.profile["motion_threshold"])
                            if timing_enabled:
                                mask_eye_ns[index] = time.perf_counter_ns() - t0
                    if prev is not None:
                        if fpga is None:
                            if timing_enabled:
                                t0 = time.perf_counter_ns()
                            binary = cpu_mask(prev[index], small[index], engine.profile["motion_threshold"])
                            if timing_enabled:
                                mask_eye_ns[index] = time.perf_counter_ns() - t0
                        if binary.shape != small[index].shape:
                            raise ValueError("FPGA mask geometry")
                        if pixel_release:
                            release_masks[index] = binary
                        if timing_enabled:
                            t0 = time.perf_counter_ns()
                        folder = stage / "masks"
                        folder.mkdir(exist_ok=True)
                        name = f"masks/{pid:08}-{eye}.png"
                        ok, png = cv2.imencode(".png", binary)
                        if not ok:
                            raise OSError(name)
                        (stage/name).write_bytes(png)
                        pixels = cv2.countNonZero(binary)
                        movement[eye] = dict(file=name, reference_id=prev_id,
                                             sha256=hashlib.sha256(png).hexdigest(), pixels=pixels)
                        if timing_enabled:
                            mask_png_write_ns += time.perf_counter_ns() - t0
                            mask_pixels[eye] = pixels
                            t0 = time.perf_counter_ns()
                        localized[eye] = refine(eyes[index], binary, detected[eye], engine.profile["ball_roi"])
                        if timing_enabled:
                            refine_eye_ns[index] = time.perf_counter_ns() - t0
                if timing_enabled:
                    t0 = time.perf_counter_ns()
                source_pixels = (eyes, tuple(release_masks), (detected["left"], detected["right"])) if pixel_release else None
                measurement = measure.update(pid, ts/1e9, localized["left"], localized["right"],
                                             source_timestamp_ns=ts, source_pixels=source_pixels)
                if timing_enabled:
                    measure_ns = time.perf_counter_ns() - t0
                ext = Path(meta["file"]).suffix.lower()
                if ext not in {".jpg", ".jpeg", ".png", ".bmp"}:
                    raise ValueError("Unsupported frame encoding")
                frame = meta["file"] if args.command == "capture" else f"images/{pid:08}{ext}"
                if timing_enabled:
                    t0 = time.perf_counter_ns()
                if args.command != "capture":
                    (stage/frame).write_bytes(raw)
                raw_sha256 = hashlib.sha256(raw).hexdigest()
                if timing_enabled:
                    image_write_ns = time.perf_counter_ns() - t0
                frames.append(dict(pair_id=pid, timestamp_ns=ts, eye_timestamp_ns=times,
                                   camera_frame_id=meta.get("camera_frame_id"), time_source=meta.get("time_source"),
                                   reference_eye_timestamp_ns=prev_times,
                                   model_version=engine.model_hash, config_version=engine.profile["version"],
                                   calibration_version=engine.profile["calibration_sha256"],
                                   reference_id=prev_id, file=frame, sha256=raw_sha256,
                                   eyes=detected, localized=localized, motion=movement, measurement=measurement))
                has_ref = prev is not None
                pair_ref_id = prev_id
                prev, prev_id, prev_times = small, pid, times
                if timing_enabled:
                    pair_total_ns = time.perf_counter_ns() - t_pair_start
                    input_and_detection_ns = pipeline_wait_ns if pipeline else (
                        stream_read_ns + stereo_decode_ns + reduced_ns
                        + (detect_wall_ns if dual_core else sum(detect_eye_ns))
                    )
                    accounted_ns = (
                        input_and_detection_ns
                        + (0 if pipeline and use_fpga else sum(mask_eye_ns))
                        + refine_eye_ns[0]
                        + refine_eye_ns[1]
                        + measure_ns
                        + mask_png_write_ns
                        + image_write_ns
                    )
                    other_ns = max(0, pair_total_ns - accounted_ns)
                    timing_pairs.append(dict(
                        index=len(timing_pairs),
                        pair_id=pid,
                        reference_id=pair_ref_id,
                        has_reference=has_ref,
                        phase="steady_state" if has_ref else "first_pair_no_ref",
                        timestamp_ns=ts,
                        pair_total_ms=_ns_to_ms(pair_total_ns),
                        completed_ms=_ns_to_ms(t_pair_start + pair_total_ns - t_loop_start),
                        pipeline_wait_ms=_ns_to_ms(pipeline_wait_ns) if pipeline else None,
                        fpga_mask_wait_ms=_ns_to_ms(mask_wait_ns) if pipeline and use_fpga else None,
                        read_decode_ms=_ns_to_ms(stream_read_ns + stereo_decode_ns),
                        stream_read_ms=_ns_to_ms(stream_read_ns),
                        stereo_decode_ms=_ns_to_ms(stereo_decode_ns),
                        reduced_ms=_ns_to_ms(reduced_ns),
                        detect_ms=_ns_to_ms(detect_wall_ns if dual_core else sum(detect_eye_ns)),
                        detect_left_ms=None if dual_core else _ns_to_ms(detect_eye_ns[0]),
                        detect_right_ms=None if dual_core else _ns_to_ms(detect_eye_ns[1]),
                        mask_ms=_ns_to_ms(mask_eye_ns[0] + mask_eye_ns[1]),
                        mask_left_ms=_ns_to_ms(mask_eye_ns[0]),
                        mask_right_ms=_ns_to_ms(mask_eye_ns[1]),
                        refine_ms=_ns_to_ms(refine_eye_ns[0] + refine_eye_ns[1]),
                        measure_ms=_ns_to_ms(measure_ns),
                        io_write_ms=_ns_to_ms(mask_png_write_ns + image_write_ns),
                        mask_png_write_ms=_ns_to_ms(mask_png_write_ns),
                        image_write_ms=_ns_to_ms(image_write_ns),
                        other_ms=_ns_to_ms(other_ns),
                        mask_pixels=mask_pixels,
                        detections=dict(left=len(detected["left"]), right=len(detected["right"])),
                    ))
            if timing_enabled:
                stream_loop_ns = time.perf_counter_ns() - t_loop_start
            if not frames:
                raise ValueError("Recording contains no pairs")
            if timing_enabled:
                t_case_start = time.perf_counter_ns()
            case = dict(version=engine.profile["version"], config_sha256=config_hash, model_sha256=engine.model_hash,
                        time_origin_ns=first, motion_backend=motion_backend,
                        calibration_sha256=engine.profile["calibration_sha256"], backend=backend,
                        pairs=frames, eye_order=["left","right"])
            if pixel_release:
                case["release_evidence_version"] = "mask_gray_distance_changepoint_v1"
            if exposure_info is not None:
                case["exposure"] = exposure_info
            (stage/"case.json").write_text(json.dumps(case, allow_nan=False, ensure_ascii=False), "utf-8")
            if timing_enabled:
                t_pub_start = time.perf_counter_ns()
                case_json_ns = t_pub_start - t_case_start
            publish(stage, dest)
            if timing_enabled:
                publish_ns = time.perf_counter_ns() - t_pub_start
        if timing_enabled:
            wall_ns = time.perf_counter_ns() - t_run_start
            finished_at_utc = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
            case_json_sha256 = identity(dest / "case.json")
            first_records = [item for item in timing_pairs if not item["has_reference"]]
            steady_records = [item for item in timing_pairs if item["has_reference"]]
            wall_ms = _ns_to_ms(wall_ns)
            model_path = (
                Path(args.model).resolve()
                if args.model
                else (ROOT / "models" / ("joint.onnx" if backend == "onnx" else "joint.rknn")).resolve()
            )
            timing_report = dict(
                schema_version=1,
                command=args.command,
                clock="time.perf_counter_ns",
                unit="ms",
                percentile_method="linear",
                stereo_mode="dual-core" if dual_core else "serial",
                stages_overlap=pipeline,
                fpga_mask_overlap=pipeline and use_fpga,
                pixel_release=pixel_release,
                performance_mode=getattr(args, "performance", False),
                started_at_utc=started_at_utc,
                finished_at_utc=finished_at_utc,
                input=str(input_path) if input_path is not None else None,
                output=str(dest),
                case_json_sha256=case_json_sha256,
                backend=backend,
                mask_backend=mask_backend,
                motion_backend=motion_backend,
                model=str(model_path),
                model_sha256=engine.model_hash,
                config_version=engine.profile["version"],
                config_sha256=config_hash,
                calibration_sha256=engine.profile["calibration_sha256"],
                pair_count=len(timing_pairs),
                first_pair_count=len(first_records),
                steady_state_pair_count=len(steady_records),
                wall_ms=wall_ms,
                effective_wall_fps=round(len(timing_pairs) / (wall_ms / 1000.0), 4) if wall_ms > 0 else None,
                phases_ms=dict(
                    init_total_ms=_ns_to_ms(init_total_ns),
                    fpga_open_ms=_ns_to_ms(fpga_open_ns),
                    detector_open_ms=_ns_to_ms(detector_open_ns),
                    measure_init_ms=_ns_to_ms(measure_init_ns),
                    stream_loop_ms=_ns_to_ms(stream_loop_ns),
                    stream_close_ms=_ns_to_ms(stream_close_ns),
                    case_json_ms=_ns_to_ms(case_json_ns),
                    publish_ms=_ns_to_ms(publish_ns),
                    case_publish_total_ms=_ns_to_ms(case_json_ns + publish_ns),
                ),
                summary_ms=dict(
                    first_pair_no_ref=_summarize_pairs(first_records),
                    steady_state=_summarize_pairs(steady_records),
                    all_pairs=_summarize_pairs(timing_pairs),
                ),
                pairs=timing_pairs,
            )
            _write_json_atomic(timing_path, timing_report)
        print("RECORDING_SAVED", dest, flush=True)
    finally:
        if fpga is not None:
            fpga.close()
        if engine is not None:
            engine.close()


def main():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    analysis = sub.add_parser("analyze")
    analysis.add_argument("--input", type=Path, required=True)
    analysis.add_argument("--backend", choices=["onnx","rknn"], default="onnx")
    capture = sub.add_parser("capture")
    capture.add_argument("--device", default="/dev/video73")
    capture.add_argument("--seconds", type=float, default=30)
    capture.add_argument("--exposure", default="auto")
    for cmd in (analysis, capture):
        cmd.add_argument("--output", type=Path, required=True)
        cmd.add_argument("--model", type=Path)
        cmd.add_argument("--mask-backend", choices=["cpu", "fpga"], default=None)
        cmd.add_argument("--timing-json", type=Path, default=None)
        cmd.add_argument("--stereo-mode", choices=["serial", "dual-core"], default="serial")
        cmd.add_argument("--pipeline", action="store_true",
                         help="overlap decoding, RKNN, selected FPGA masks and CPU measurement")
        cmd.add_argument("--no-pixel-release", action="store_true",
                         help="compare the pipeline using its original release detector")
        cmd.add_argument("--performance", action="store_true",
                         help="temporarily switch AFH03 CPU, NPU and memory to performance governors")
    args = parser.parse_args()
    if args.pipeline:
        # The two NPU workers, decoder and DMA worker already run concurrently.
        cv2.setNumThreads(1)
    run(args)


if __name__ == "__main__":
    if os.name == "nt":
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    main()
