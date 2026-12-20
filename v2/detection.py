from concurrent.futures import ThreadPoolExecutor
import ctypes as ct
import hashlib
import json
from pathlib import Path
from time import perf_counter_ns

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parent


def identity(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


class Detector:
    def __init__(self, backend, model=None, core_mask=None):
        profile_path = ROOT / "version.json"
        release = json.loads((ROOT / "release.json").read_text("utf-8"))
        if identity(profile_path) != release["frozen_configuration_sha256"]:
            raise ValueError("Frozen configuration hash mismatch")
        self.profile = json.loads(profile_path.read_text("utf-8"))
        self.labels = tuple(self.profile.get("labels", ["ball", "hand", "racket"]))
        self.backend = backend
        model = Path(model) if model else ROOT / "models" / ("joint.onnx" if backend == "onnx" else "joint.rknn")
        self.model_hash = identity(model)
        if self.model_hash != self.profile["models_sha256"][backend]:
            raise ValueError(f"Model hash differs from {self.profile['version']}: {model}")
        self.ctx = None
        if backend == "onnx":
            import onnxruntime as ort
            options = ort.SessionOptions()
            options.intra_op_num_threads = 2
            self.session = ort.InferenceSession(str(model), options, providers=["CPUExecutionProvider"])
        elif backend == "rknn":
            ct.CDLL("librknnrt.so", mode=ct.RTLD_GLOBAL)
            self.lib = ct.CDLL(str(ROOT / "native" / "infer.so"))
            self.lib.detector_open.argtypes = [ct.c_void_p, ct.c_uint32, ct.POINTER(ct.c_void_p)]
            self.lib.detector_close.argtypes = [ct.c_void_p]
            self.lib.detector_close.restype = None
            self.lib.detector_run.argtypes = [ct.c_void_p, ct.c_void_p, ct.c_void_p]
            self.run_heads = self.lib.detector_run
            self.tables = None
            self.ctx = ct.c_void_p()
            raw = model.read_bytes()
            rc = self.lib.detector_open(raw, len(raw), ct.byref(self.ctx))
            if rc:
                raise RuntimeError(f"INT8 RKNN initialization failed ({rc})")
            self.lib.detector_classes.argtypes = [ct.c_void_p]
            self.lib.detector_classes.restype = ct.c_uint
            if self.lib.detector_classes(self.ctx) != len(self.labels):
                self.close()
                raise ValueError("RKNN classes differ from model profile")
            if core_mask is not None:
                self.lib.detector_core.argtypes = [ct.c_void_p, ct.c_int]
                rc = self.lib.detector_core(self.ctx, core_mask)
                if rc:
                    self.close()
                    raise RuntimeError(f"NPU core selection failed ({rc})")
            # Older board archives export only the float interface.
            if hasattr(self.lib, "detector_run_int8") and len(self.labels) == 2:
                scales = np.empty(6, np.float32)
                zeros = np.empty(6, np.int32)
                self.lib.detector_quantization.argtypes = self.lib.detector_run.argtypes
                if not self.lib.detector_quantization(self.ctx, scales.ctypes.data, zeros.ctypes.data):
                    self.tables = _quant_tables(scales, zeros, self.profile["detection"], self.labels)
                    self.run_heads = self.lib.detector_run_int8
                    self.run_heads.argtypes = self.lib.detector_run.argtypes
            self.dtype = np.int8 if self.tables is not None else np.float32
            self.canvas = np.full((640, 640, 3), 114, np.uint8)
        else:
            raise ValueError(backend)

    def close(self):
        if self.ctx:
            self.lib.detector_close(self.ctx)
            self.ctx = None

    def _infer(self, gray, plane=None):
        started = perf_counter_ns()
        if gray.shape == (720, 1280):
            # For exact 2x downsampling OpenCV's linear and area kernels
            # both use the same 2x2 average. Reuse the DMA source read-only.
            if plane is None:
                plane = cv2.resize(gray, (640, 360))
            canvas = self.canvas
            cv2.cvtColor(plane, cv2.COLOR_GRAY2RGB, dst=canvas[140:500])
            affine = (.5, .5, 0, 140)
        else:
            canvas, affine = letterbox(gray)
        # Output storage belongs to this frame until CPU decoding finishes.
        flat = np.empty((64+len(self.labels))*8400, self.dtype)
        rc = self.run_heads(self.ctx, canvas.ctypes.data, flat.ctypes.data)
        if rc:
            raise RuntimeError(f"NPU inference failed ({rc})")
        return started, flat, gray.shape, affine

    def _decode(self, result):
        started, flat, shape, affine = result
        heads, offset = [], 0
        for side in (80, 40, 20):
            for channels in (64, len(self.labels)):
                end = offset + channels*side*side
                heads.append(flat[offset:end].reshape(1, channels, side, side))
                offset = end
        boxes = decode(heads, shape, affine, self.profile["detection"], self.labels, self.tables)
        return boxes, started, perf_counter_ns()

    def __call__(self, gray):
        if self.backend == "rknn":
            return self._decode(self._infer(gray))[0]
        canvas, affine = letterbox(gray)
        tensor = canvas.transpose(2, 0, 1)[None].astype(np.float32) / 255
        heads = self.session.run(None, {"images": tensor})
        return decode(heads, gray.shape, affine, self.profile["detection"], self.labels)


class DualCoreDetector(Detector):
    """Run the two eyes on independent RK3576 NPU contexts and cores."""
    def __init__(self, backend, model=None):
        if backend != "rknn":
            raise ValueError("Dual-core stereo requires RKNN")
        self.right = self.pool = self.left_pool = self.post_pool = None
        super().__init__(backend, model, core_mask=1)
        try:
            self.right = Detector(backend, model, core_mask=2)
            self.pool = ThreadPoolExecutor(max_workers=1)
        except BaseException:
            self.close()
            raise

    def pair(self, eyes):
        right_result = self.pool.submit(self.right, eyes[1])
        return self(eyes[0]), right_result.result()

    @staticmethod
    def _finish(detector, inference):
        return detector._decode(inference.result())

    def submit_pair(self, eyes, planes=(None, None)):
        """Keep each eye on its own ordered worker across consecutive pairs."""
        if self.left_pool is None:
            self.left_pool = ThreadPoolExecutor(max_workers=1)
            self.post_pool = ThreadPoolExecutor(max_workers=1)
        left = self.left_pool.submit(self._infer, eyes[0], planes[0])
        right = self.pool.submit(self.right._infer, eyes[1], planes[1])
        return (self.post_pool.submit(self._finish, self, left),
                self.post_pool.submit(self._finish, self.right, right))

    def close(self):
        if self.post_pool is not None:
            self.post_pool.shutdown(wait=True)
            self.post_pool = None
        if self.left_pool is not None:
            self.left_pool.shutdown(wait=True)
            self.left_pool = None
        if self.pool is not None:
            self.pool.shutdown(wait=True)
            self.pool = None
        if self.right is not None:
            self.right.close()
            self.right = None
        super().close()


def letterbox(gray):
    h, w = gray.shape
    scale = 640 / max(w, h)
    width, height = round(w*scale), round(h*scale)
    x, y = (640-width)//2, (640-height)//2
    tile = np.full((640, 640), 114, np.uint8)
    tile[y:y+height, x:x+width] = cv2.resize(gray, (width, height))
    return cv2.cvtColor(tile, cv2.COLOR_GRAY2RGB), (width/w, height/h, x, y)


def _quant_tables(scales, zeros, config, labels):
    # Signed int8 indices wrap into the last 128 entries of each table.
    codes = np.arange(256, dtype=np.uint8).view(np.int8).astype(np.float32)
    bias = zeros.astype(np.float32) * scales
    values = (codes[None, :] - zeros[:, None].astype(np.float32)) * scales[:, None]
    # RKNN's vectorized 64-channel conversion uses a fused multiply-add
    # with a rounded float32 bias. Round only once after the multiply-add.
    values[::2] = codes[None, :].astype(np.float64) * scales[::2, None] - bias[::2, None]
    result = []
    for reg, cls in zip(values[::2], values[1::2]):
        prob = 1 / (1 + np.exp(-np.clip(cls, -80, 80)))
        # Use the same float32 sigmoid and float64 comparison as the float path.
        cuts = [int(np.count_nonzero(prob.astype(np.float64) < config[label])) - 128 for label in labels]
        result.append((reg, prob, cuts))
    return result


def decode(heads, shape, affine, config, labels=("ball", "hand", "racket"), tables=None):
    boxes, scores, classes = [], [], []
    sx, sy, dx, dy = affine
    for scale, stride in enumerate((8, 16, 32)):
        reg, cls = heads[2*scale:2*scale+2]
        raw = cls[0]
        if tables is None:
            best = raw.argmax(axis=0)
            prob = 1 / (1 + np.exp(-np.clip(raw.max(axis=0), -80, 80)))
            threshold = np.array([config[name] for name in labels])[best]
            iy, ix = np.nonzero(prob >= threshold)
        else:
            reg_values, probabilities, cuts = tables[scale]
            # Strict comparison preserves argmax's first-class tie break.
            best = raw[1] > raw[0]
            keep = np.where(best, raw[1] >= cuts[1], raw[0] >= cuts[0])
            iy, ix = np.nonzero(keep)
        if not len(ix):
            continue
        logits = reg[0][:, iy, ix].reshape(4, 16, -1)
        if tables is not None:
            logits = reg_values[logits]
        exp = np.exp(logits-logits.max(axis=1, keepdims=True))
        dist = (exp * np.arange(16)[None, :, None]).sum(axis=1) / exp.sum(axis=1)
        cx, cy = ix + .5, iy + .5
        xyxy = np.stack((cx-dist[0], cy-dist[1], cx+dist[2], cy+dist[3]), axis=1) * stride
        xyxy[:, [0, 2]] = np.clip((xyxy[:, [0, 2]]-dx)/sx, 0, shape[1])
        xyxy[:, [1, 3]] = np.clip((xyxy[:, [1, 3]]-dy)/sy, 0, shape[0])
        boxes.extend(xyxy)
        if tables is None:
            scores.extend(prob[iy, ix])
        else:
            scores.extend(probabilities[np.maximum(raw[0, iy, ix], raw[1, iy, ix])])
        classes.extend(best[iy, ix])
    detections = []
    for index, label in enumerate(labels):
        ids = [i for i,c in enumerate(classes) if c == index]
        if not ids:
            continue
        xywh = np.array([boxes[i] for i in ids])
        xywh[:, 2:] -= xywh[:, :2]
        for local in np.asarray(cv2.dnn.NMSBoxes(xywh.tolist(), [float(scores[i]) for i in ids],
                                                0., config["nms_iou"])).flatten():
            i = ids[local]
            detections.append(dict(label=label, confidence=float(scores[i]), xyxy=boxes[i].tolist()))
    return sorted(detections, key=lambda d: -d["confidence"])[:config["max_det"]]
