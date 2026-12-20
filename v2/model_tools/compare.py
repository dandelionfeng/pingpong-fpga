"""Compare labelled test images at the frozen operating point, IoU >= 0.5."""
from collections import Counter
import json
from pathlib import Path
import sys

import cv2
import numpy as np
import onnxruntime as ort
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from detection import ROOT, decode, identity, letterbox


def overlap(a, b):
    extent = np.maximum(np.minimum(a[2:], b[2:]) - np.maximum(a[:2], b[:2]), 0)
    intersection = np.prod(extent)
    union = np.prod(a[2:]-a[:2]) + np.prod(b[2:]-b[:2]) - intersection
    return intersection / union if union else 0.


def score(detections, expected, tally):
    available = expected.copy()
    for det in sorted(detections, key=lambda d: -d["confidence"]):
        label = det["label"]
        box = np.array(det["xyxy"])
        candidates = [(overlap(box, b), i) for i,(name,b) in enumerate(available) if name == label]
        best, index = max(candidates, default=(0, -1))
        if best >= .5:
            available.pop(index)
            tally[label]["tp"] += 1
        else:
            tally[label]["fp"] += 1
    for label, _ in available:
        tally[label]["fn"] += 1


def compare(compiler, graph, dataset, output):
    graph, dataset, output = Path(graph), Path(dataset), Path(output)
    config = json.loads((ROOT / "version.json").read_text("utf-8"))["detection"]
    if compiler.init_runtime():
        raise RuntimeError("RKNN simulator initialization failed")
    session = ort.InferenceSession(str(graph), providers=["CPUExecutionProvider"])
    labels = json.loads((ROOT / "version.json").read_text("utf-8")).get("labels", ["ball", "hand", "racket"])
    totals = {backend: {name: Counter(tp=0,fp=0,fn=0) for name in labels}
              for backend in ("onnx", "int8_simulator")}
    files = [
        Path(line.strip().replace(chr(92), "/")).name
        for line in (dataset / "test.txt").read_text("utf-8-sig").splitlines()
        if line.strip()
    ]
    for name in files:
        source = dataset / "images" / "test" / name
        raw = source.read_bytes()
        gray = cv2.imdecode(np.frombuffer(raw, np.uint8), cv2.IMREAD_GRAYSCALE) if raw else None
        if gray is None:
            raise ValueError(source)
        h,w = gray.shape
        canvas, affine = letterbox(gray)
        expected = []
        for row in (dataset / "labels" / "test" / Path(name).with_suffix(".txt")).read_text("utf-8-sig").splitlines():
            if not row.strip():
                continue
            cls, cx, cy, width, height = map(float,row.split())
            expected.append((labels[int(cls)],np.array([w*(cx-width/2),h*(cy-height/2),
                                                        w*(cx+width/2),h*(cy+height/2)])))
        fp = session.run(None, {"images":canvas.transpose(2,0,1)[None].astype(np.float32)/255})
        quant = compiler.inference(inputs=[canvas[None]], data_format=["nhwc"])
        if quant is None or len(quant)!=6:
            raise RuntimeError("Invalid simulator outputs")
        for key, heads in (("onnx",fp), ("int8_simulator",quant)):
            score(decode(heads,gray.shape,affine,config,labels),expected,totals[key])
    report = dict(test_images=len(files), iou=.5, confidence=config, scores=totals,
                  onnx_sha256=identity(graph), rknn_sha256=identity(output))
    output.with_suffix(".comparison.json").write_text(json.dumps(report, indent=2), "utf-8")
