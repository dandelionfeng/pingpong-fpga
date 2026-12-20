"""Export the trained checkpoint with raw regression and class outputs."""
import argparse
from pathlib import Path
from types import MethodType

import numpy as np
import onnxruntime as ort
import torch
from ultralytics import YOLO


def forward_heads(head, features):
    outputs = []
    for feature, regress, classify in zip(features, head.cv2, head.cv3, strict=True):
        outputs.extend((regress(feature), classify(feature)))
    return tuple(outputs)


def export(weight, destination):
    detector = YOLO(str(weight)).model.float().cpu().eval()
    head = detector.model[-1]
    if detector.names not in ({0: "ball", 1: "hand"}, {0: "ball", 1: "hand", 2: "racket"}) or head.reg_max != 16:
        raise ValueError("Expected ball/hand or ball/hand/racket YOLOv8 detector")
    strides = [int(s) for s in head.stride]
    if strides != [8, 16, 32]:
        raise ValueError(strides)
    head.forward = MethodType(forward_heads, head)
    names = [f"{name}{s}" for s in strides for name in ("box", "cls")]
    x = torch.rand((1, 3, 640, 640), generator=torch.Generator().manual_seed(28))
    with torch.inference_mode():
        expected = detector(x)
        torch.onnx.export(detector, x, str(destination), input_names=["images"],
                          output_names=names, opset_version=12, dynamo=False)
    session = ort.InferenceSession(str(destination), providers=["CPUExecutionProvider"])
    for result, reference in zip(session.run(names, {"images": x.numpy()}), expected, strict=True):
        np.testing.assert_allclose(result, reference.numpy(), atol=1.5e-4, rtol=1e-4)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("weight", type=Path)
    parser.add_argument("out", type=Path)
    args = parser.parse_args()
    export(args.weight, args.out)
