"""Check decoded FP32 boxes against the training library on the same source images."""
import argparse
from pathlib import Path
import sys
import cv2
import numpy as np
from ultralytics import YOLO
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from detection import Detector, identity


def compare(weights, dataset):
    detector = Detector("onnx")
    if identity(weights) != detector.profile["models_sha256"]["pt"]:
        raise ValueError("Checkpoint does not match profile")
    model = YOLO(str(weights))
    count = 0
    files = (dataset/"test.txt").read_text().splitlines()
    for path in files:
        source = dataset/"images"/"test"/Path(path.replace(chr(92),"/")).name
        gray = cv2.imdecode(np.frombuffer(source.read_bytes(),np.uint8),cv2.IMREAD_GRAYSCALE)
        rgb = cv2.cvtColor(gray, cv2.COLOR_GRAY2BGR)
        reference = model.predict(rgb, imgsz=640, rect=False, device="cpu", conf=.1, iou=.5,
                                  max_det=100, verbose=False)[0]
        boxes = list(reference.boxes.cpu().numpy())
        actual = detector(gray)
        if len(boxes)!=len(actual):
            raise AssertionError((path,len(boxes),len(actual)))
        for expected, result in zip(boxes,actual,strict=True):
            if model.names[int(expected.cls.item())] != result["label"]:
                raise AssertionError(path)
            np.testing.assert_allclose(expected.xyxy[0],result["xyxy"], atol=.02,rtol=0)
            np.testing.assert_allclose(expected.conf.item(),result["confidence"],atol=2e-4,rtol=0)
        count += len(boxes)
    print(f"decoder_match images={len(files)} boxes={count}")


if __name__=="__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("weights",type=Path)
    parser.add_argument("dataset",type=Path)
    args = parser.parse_args()
    compare(args.weights,args.dataset)
