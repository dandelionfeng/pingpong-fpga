"""Compile RK3576 W8A8 from a joint ONNX graph and the training split."""
import argparse
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory

import cv2
import numpy as np
from rknn.api import RKNN


def quantize(graph, dataset, output, test=False):
    graph, dataset, output = Path(graph), Path(dataset), Path(output)
    records = (dataset / "train.txt").read_text("utf-8-sig").splitlines()
    train_dir = dataset / "images" / "train"
    inputs = list(dict.fromkeys(
        train_dir / Path(line.strip().replace(chr(92), "/")).name
        for line in records if line.strip()
    ))
    if len(inputs) < 64:
        raise ValueError("Expected at least 64 unique training images")
    rng = np.random.default_rng(28)
    samples = [inputs[i] for i in sorted(rng.choice(len(inputs), 64, replace=False))]
    with TemporaryDirectory() as scratch:
        calibrated = []
        identity = []
        for i, sample in enumerate(samples):
            raw = sample.read_bytes()
            image = cv2.imdecode(np.frombuffer(raw, np.uint8), cv2.IMREAD_GRAYSCALE) if raw else None
            if image is None:
                raise ValueError(sample)
            h, w = image.shape
            scale = 640 / max(w, h)
            tw, th = round(w * scale), round(h * scale)
            tile = np.full((640, 640), 114, np.uint8)
            x, y = (640-tw)//2, (640-th)//2
            tile[y:y+th, x:x+tw] = cv2.resize(image, (tw, th))
            path = Path(scratch) / f"{i}.png"
            ok, png = cv2.imencode(".png", cv2.cvtColor(tile, cv2.COLOR_GRAY2BGR))
            if not ok:
                raise OSError(path)
            path.write_bytes(png.tobytes())
            calibrated.append(str(path))
            identity.append([sample.name, hashlib.sha256(raw).hexdigest()])
        listing = Path(scratch) / "cal.txt"
        listing.write_text("\n".join(calibrated) + "\n", "utf-8")
        compiler = RKNN(verbose=False)
        try:
            if compiler.config(target_platform="rk3576", mean_values=[[0,0,0]],
                               std_values=[[255,255,255]], quantized_dtype="w8a8"):
                raise RuntimeError("RKNN configuration")
            if compiler.load_onnx(model=str(graph)):
                raise RuntimeError("ONNX import")
            if compiler.build(do_quantization=True, dataset=str(listing)):
                raise RuntimeError("INT8 quantization")
            if compiler.export_rknn(str(output)):
                raise RuntimeError("RKNN export")
            if test:
                from compare import compare
                compare(compiler, graph, dataset, output)
        finally:
            compiler.release()
        output.with_suffix(".calibration.json").write_text(json.dumps(identity, indent=2), "utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    for arg in ("onnx", "dataset", "output"):
        parser.add_argument(arg, type=Path)
    parser.add_argument("--test", action="store_true")
    args = parser.parse_args()
    quantize(args.onnx, args.dataset, args.output, args.test)
