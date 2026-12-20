"""FPGA 7-stage motion Mask host interface (PH1A90 PCIe SGDMA ABM7/AMR7 v1)."""
from __future__ import annotations

import atexit
import ctypes as ct
import os
import threading
from pathlib import Path

import cv2
import numpy as np

SEARCH_WIDTH = 640
SEARCH_HEIGHT = 360
DEFAULT_THRESHOLD = 12
FPGA_DIR = Path(__file__).resolve().parent
DEFAULT_LIB_PATH = FPGA_DIR / "native" / "libfpga_motion.so"


class _FpgaMotionInfo(ct.Structure):
    _fields_ = [
        ("bar_magic", ct.c_uint32),
        ("hw_version", ct.c_uint32),
        ("width", ct.c_uint32),
        ("height", ct.c_uint32),
        ("total_transfers", ct.c_uint64),
        ("cache_hits", ct.c_uint64),
        ("cache_misses", ct.c_uint64),
    ]


class _FpgaMotionMeta(ct.Structure):
    _fields_ = [
        ("pair_id", ct.c_uint64),
        ("timestamp_ns", ct.c_uint64),
        ("reference_id", ct.c_uint64),
        ("config_tag", ct.c_uint32),
        ("hw_version", ct.c_uint32),
        ("width", ct.c_uint16),
        ("height", ct.c_uint16),
        ("eye", ct.c_uint8),
        ("reference_valid", ct.c_uint8),
        ("feature_mode", ct.c_uint8),
        ("threshold", ct.c_uint8),
    ]


def _validate_gray(image: np.ndarray, name: str) -> np.ndarray:
    arr = np.asarray(image)
    if arr.ndim != 2 or arr.dtype != np.uint8:
        raise ValueError(f"{name} must be a 2D uint8 grayscale image")
    if arr.shape[0] <= 0 or arr.shape[1] <= 0:
        raise ValueError(f"{name} must be non-empty")
    return np.ascontiguousarray(arr)


def average2x2(gray: np.ndarray) -> np.ndarray:
    """Exact 2x2 integer box average with round-half-up, matching source/native."""
    h, w = gray.shape
    if h % 2 != 0 or w % 2 != 0:
        raise ValueError("average2x2 requires even height and width")
    g = gray.astype(np.uint16)
    out = (g[0::2, 0::2] + g[0::2, 1::2] + g[1::2, 0::2] + g[1::2, 1::2] + 2) >> 2
    return np.ascontiguousarray(out, dtype=np.uint8)


def _to_search_plane(gray: np.ndarray) -> np.ndarray:
    h, w = gray.shape
    if (h, w) == (SEARCH_HEIGHT, SEARCH_WIDTH):
        return np.ascontiguousarray(gray, dtype=np.uint8)
    if (h, w) == (SEARCH_HEIGHT * 2, SEARCH_WIDTH * 2):
        return average2x2(gray)
    return np.ascontiguousarray(
        cv2.resize(gray, (SEARCH_WIDTH, SEARCH_HEIGHT), interpolation=cv2.INTER_AREA),
        dtype=np.uint8,
    )


def _from_search_plane(binary_640x360: np.ndarray, target_shape: tuple[int, int]) -> np.ndarray:
    h, w = target_shape
    if (h, w) == (SEARCH_HEIGHT, SEARCH_WIDTH):
        return np.ascontiguousarray(binary_640x360, dtype=np.uint8)
    if (h, w) == (SEARCH_HEIGHT * 2, SEARCH_WIDTH * 2):
        up = np.repeat(np.repeat(binary_640x360, 2, axis=0), 2, axis=1)
        return np.ascontiguousarray(up, dtype=np.uint8)
    return np.ascontiguousarray(
        cv2.resize(binary_640x360, (w, h), interpolation=cv2.INTER_NEAREST),
        dtype=np.uint8,
    )


def integer_gaussian(gray: np.ndarray) -> np.ndarray:
    """Bit-exact integer 3x3 Gaussian [1 2 1; 2 4 2; 1 2 1] (+8 >> 4), replicate border."""
    p = np.pad(gray.astype(np.uint16), ((1, 1), (1, 1)), mode="edge")
    hor = p[:, :-2] + 2 * p[:, 1:-1] + p[:, 2:]
    ver = hor[:-2, :] + 2 * hor[1:-1, :] + hor[2:, :]
    return ((ver + 8) >> 4).astype(np.uint8)


def binary_morph(binary: np.ndarray, dilate: bool) -> np.ndarray:
    """Bit-exact 3x3 binary erosion/dilation with replicate border."""
    p = np.pad(binary, ((1, 1), (1, 1)), mode="edge")
    op = np.bitwise_or if dilate else np.bitwise_and
    hor = op(op(p[:, :-2], p[:, 1:-1]), p[:, 2:])
    return op(op(hor[:-2, :], hor[1:-1, :]), hor[2:, :])


def pack_mask(binary: np.ndarray) -> bytes:
    arr = _validate_gray(binary, "binary")
    h, w = arr.shape
    if w % 8 != 0:
        raise ValueError("mask width must be divisible by 8")
    bits = (arr > 0).astype(np.uint8).reshape(h, w // 8, 8)
    out = np.zeros((h, w // 8), dtype=np.uint8)
    for b in range(8):
        out |= bits[:, :, b] << b
    return out.tobytes()


def unpack_mask(packed: bytes, width: int = SEARCH_WIDTH, height: int = SEARCH_HEIGHT) -> np.ndarray:
    if width <= 0 or height <= 0 or width % 8 != 0 or len(packed) != (width // 8) * height:
        raise ValueError("packed mask length mismatch")
    arr = np.frombuffer(packed, dtype=np.uint8).reshape(height, width // 8)
    out = np.empty((height, width // 8, 8), dtype=np.uint8)
    for b in range(8):
        out[:, :, b] = np.where((arr >> b) & 1, np.uint8(255), np.uint8(0))
    return np.ascontiguousarray(out.reshape(height, width))


def reference_mask(
    previous_gray: np.ndarray,
    current_gray: np.ndarray,
    threshold: int = DEFAULT_THRESHOLD,
) -> np.ndarray:
    """CPU bit-exact reference of the 7-stage FPGA motion Mask pipeline."""
    prev = _validate_gray(previous_gray, "previous_gray")
    curr = _validate_gray(current_gray, "current_gray")
    if prev.shape != curr.shape:
        raise ValueError(f"Input shapes differ: {prev.shape} vs {curr.shape}")
    if not (0 <= int(threshold) <= 255):
        raise ValueError(f"threshold must be in [0, 255], got {threshold}")

    p640 = _to_search_plane(prev)
    c640 = _to_search_plane(curr)
    g0 = integer_gaussian(p640)
    g1 = integer_gaussian(c640)
    diff = np.abs(g1.astype(np.int16) - g0.astype(np.int16)).astype(np.uint8)
    raw = np.where(diff > int(threshold), np.uint8(255), np.uint8(0))
    m = binary_morph(raw, False)
    m = binary_morph(m, True)
    m = binary_morph(m, True)
    m = binary_morph(m, False)
    return _from_search_plane(m, curr.shape)


def _bind_library(lib_path: Path) -> ct.CDLL:
    lib = ct.CDLL(str(lib_path))
    lib.fpga_motion_open.argtypes = [ct.c_char_p, ct.POINTER(ct.c_void_p)]
    lib.fpga_motion_open.restype = ct.c_int
    lib.fpga_motion_close.argtypes = [ct.c_void_p]
    lib.fpga_motion_close.restype = None
    lib.fpga_motion_reset.argtypes = [ct.c_void_p]
    lib.fpga_motion_reset.restype = ct.c_int
    lib.fpga_motion_info.argtypes = [ct.c_void_p, ct.POINTER(_FpgaMotionInfo)]
    lib.fpga_motion_info.restype = ct.c_int
    lib.fpga_motion_step.argtypes = [
        ct.c_void_p, ct.c_void_p, ct.c_uint8, ct.c_uint8, ct.c_uint8,
        ct.c_uint64, ct.c_uint64, ct.c_void_p, ct.POINTER(_FpgaMotionMeta),
    ]
    lib.fpga_motion_step.restype = ct.c_int
    lib.fpga_motion_mask.argtypes = [
        ct.c_void_p, ct.c_void_p, ct.c_void_p, ct.c_uint8, ct.c_void_p,
    ]
    lib.fpga_motion_mask.restype = ct.c_int
    lib.fpga_motion_strerror.argtypes = [ct.c_int]
    lib.fpga_motion_strerror.restype = ct.c_char_p
    return lib


class FpgaMotion:
    """Explicit handle to the PH1A90 PCIe SGDMA motion Mask engine."""

    def __init__(
        self,
        dev_prefix: str | None = None,
        lib_path: Path | str | None = None,
    ) -> None:
        resolved_lib = Path(lib_path or os.environ.get("FPGA_MOTION_LIB") or DEFAULT_LIB_PATH)
        if not resolved_lib.is_file():
            raise FileNotFoundError(f"FPGA SGDMA native library not found: {resolved_lib}")
        self._lib = _bind_library(resolved_lib)
        self._ctx = ct.c_void_p()
        prefix_bytes = dev_prefix.encode("utf-8") if dev_prefix else None
        rc = self._lib.fpga_motion_open(prefix_bytes, ct.byref(self._ctx))
        if rc != 0:
            msg = self._lib.fpga_motion_strerror(rc).decode("utf-8", "replace")
            raise RuntimeError(f"FPGA SGDMA open failed ({rc}): {msg}")

    def close(self) -> None:
        if getattr(self, "_ctx", None):
            self._lib.fpga_motion_close(self._ctx)
            self._ctx = ct.c_void_p()

    def __enter__(self) -> "FpgaMotion":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def __del__(self) -> None:
        self.close()

    def reset(self) -> None:
        rc = self._lib.fpga_motion_reset(self._ctx)
        if rc != 0:
            msg = self._lib.fpga_motion_strerror(rc).decode("utf-8", "replace")
            raise RuntimeError(f"FPGA SGDMA reset failed ({rc}): {msg}")

    def step(self, current, eye, pair_id, timestamp_ns, previous_id, threshold):
        plane = _to_search_plane(_validate_gray(current, "current"))
        result = np.empty_like(plane)
        meta = _FpgaMotionMeta()
        rc = self._lib.fpga_motion_step(self._ctx, plane.ctypes.data, eye, threshold, 0,
                                        pair_id, timestamp_ns, result.ctypes.data, ct.byref(meta))
        if rc:
            raise RuntimeError(self._lib.fpga_motion_strerror(rc).decode())
        if (bool(meta.reference_valid) != (previous_id is not None)
                or meta.reference_id != (0 if previous_id is None else previous_id)):
            raise ValueError(f"FPGA reference mismatch at pair {pair_id}, eye {eye}")
        return result

    def info(self) -> dict[str, int]:
        st = _FpgaMotionInfo()
        rc = self._lib.fpga_motion_info(self._ctx, ct.byref(st))
        if rc != 0:
            msg = self._lib.fpga_motion_strerror(rc).decode("utf-8", "replace")
            raise RuntimeError(f"FPGA SGDMA info failed ({rc}): {msg}")
        return {
            "bar_magic": int(st.bar_magic),
            "hw_version": int(st.hw_version),
            "width": int(st.width),
            "height": int(st.height),
            "total_transfers": int(st.total_transfers),
            "cache_hits": int(st.cache_hits),
            "cache_misses": int(st.cache_misses),
        }

    def mask(
        self,
        previous_gray: np.ndarray,
        current_gray: np.ndarray,
        threshold: int = DEFAULT_THRESHOLD,
    ) -> np.ndarray:
        prev = _validate_gray(previous_gray, "previous_gray")
        curr = _validate_gray(current_gray, "current_gray")
        if prev.shape != curr.shape:
            raise ValueError(f"Input shapes differ: {prev.shape} vs {curr.shape}")
        if not (0 <= int(threshold) <= 255):
            raise ValueError(f"threshold must be in [0, 255], got {threshold}")

        p640 = _to_search_plane(prev)
        c640 = _to_search_plane(curr)
        out640 = np.empty((SEARCH_HEIGHT, SEARCH_WIDTH), dtype=np.uint8)
        rc = self._lib.fpga_motion_mask(
            self._ctx,
            p640.ctypes.data,
            c640.ctypes.data,
            int(threshold),
            out640.ctypes.data,
        )
        if rc != 0:
            msg = self._lib.fpga_motion_strerror(rc).decode("utf-8", "replace")
            raise RuntimeError(f"FPGA SGDMA mask failed ({rc}): {msg}")
        return _from_search_plane(out640, curr.shape)


_DEFAULT_LOCK = threading.Lock()
_DEFAULT_ENGINE: FpgaMotion | None = None


def close_default() -> None:
    global _DEFAULT_ENGINE
    with _DEFAULT_LOCK:
        if _DEFAULT_ENGINE is not None:
            _DEFAULT_ENGINE.close()
            _DEFAULT_ENGINE = None


atexit.register(close_default)


def mask(
    previous_gray: np.ndarray,
    current_gray: np.ndarray,
    threshold: int = DEFAULT_THRESHOLD,
) -> np.ndarray:
    """Compute binary uint8 (0/255) motion Mask on PH1A90 FPGA matching input shape."""
    global _DEFAULT_ENGINE
    with _DEFAULT_LOCK:
        if _DEFAULT_ENGINE is None:
            _DEFAULT_ENGINE = FpgaMotion()
        engine = _DEFAULT_ENGINE
    return engine.mask(previous_gray, current_gray, threshold=threshold)
