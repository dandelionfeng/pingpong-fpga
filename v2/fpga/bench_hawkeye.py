"""Replay the standard pipeline with a parallel HWP2 candidate diagnostic on AFH03."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sys
import time
from types import SimpleNamespace
from unittest.mock import patch


def replay(args):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    import station

    sys.path.insert(0, str(args.hawkeye_tools.resolve()))
    from core import Pair, Rectification, parse_response, request
    from sgdma import SGDMA

    calibration = station.ROOT / "calibration.json"
    geometry = Rectification(json.loads(calibration.read_text("utf-8")))
    config_tag = int(station.identity(calibration)[:8], 16)
    timing = args.timing_json.with_suffix(".hawkeye.json")
    if timing.exists():
        raise FileExistsError(timing)
    rows = []

    def inspect(sgdma, frame, reference):
        pair = Pair(frame.pair_id, *frame.eye_timestamp_ns, config_tag, reset=reference is None)
        start = time.perf_counter_ns()
        eyes = geometry.rectify(frame.eyes)
        rectified = time.perf_counter_ns()
        payload = request(pair, eyes, geometry.settings, disable_stereo=args.mode == "ccl")
        packed = time.perf_counter_ns()
        response = sgdma.exchange(payload)
        exchanged = time.perf_counter_ns()
        candidates, overflow = parse_response(response, pair, geometry.size, reference)
        if args.mode == "ccl" and any(entry["disp_count"] for entry in candidates[0]):
            raise ValueError("HWP2 returned disparity with Census disabled")
        return dict(pair_id=pair.pair_id, reference_id=reference,
                    eye_timestamp_ns=[pair.left_time, pair.right_time],
                    rectify_ms=station._ns_to_ms(rectified - start),
                    pack_ms=station._ns_to_ms(packed - rectified),
                    exchange_ms=station._ns_to_ms(exchanged - packed),
                    parse_ms=station._ns_to_ms(time.perf_counter_ns() - exchanged),
                    response_sha256=hashlib.sha256(response).hexdigest(),
                    overflow=overflow, candidates=candidates)

    standard_detect = station._detect_frames

    def detect_with_hawkeye(source, engine, submit_masks=None):
        if submit_masks is not None:
            raise ValueError("HWP2 and the FPGA raster mask require different bitstreams")
        with SGDMA(b"HWP2") as sg, ThreadPoolExecutor(max_workers=1) as fpga:
            pending = {}

            def dispatch():
                reference = None
                with closing(source):
                    for frame in source:
                        pending[frame.pair_id] = fpga.submit(inspect, sg, frame, reference)
                        reference = frame.pair_id
                        yield frame

            with closing(standard_detect(dispatch(), engine)) as detections:
                for result in detections:
                    wait = time.perf_counter_ns()
                    row = pending.pop(result[0].pair_id).result()
                    row["join_wait_ms"] = station._ns_to_ms(time.perf_counter_ns() - wait)
                    rows.append(row)
                    yield result

    # The experiment consumes every FPGA reply while retaining the usual
    # production masks, measurement and release decisions for A/B comparison.
    station_args = SimpleNamespace(command="analyze", backend="rknn", mask_backend="cpu",
                                   stereo_mode="dual-core", pipeline=True, performance=True,
                                   input=args.input, output=args.output, model=None,
                                   timing_json=args.timing_json)
    with patch.object(station, "_detect_frames", detect_with_hawkeye):
        station.run(station_args)
    station._write_json_atomic(timing, dict(mode=args.mode, pair_count=len(rows), rows=rows))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("ccl", "stereo"), required=True)
    parser.add_argument("--hawkeye-tools", type=Path, required=True)
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--timing-json", type=Path, required=True)
    replay(parser.parse_args())
