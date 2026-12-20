"""Unit & end-to-end tests for v2/fpga/motion.py, RTL reference, and C SGDMA ABI."""
from __future__ import annotations

import os
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

import numpy as np

V2_DIR = Path(__file__).resolve().parents[1]
if str(V2_DIR) not in sys.path:
    sys.path.insert(0, str(V2_DIR))

from fpga.motion import (  # noqa: E402
    DEFAULT_THRESHOLD,
    SEARCH_HEIGHT,
    SEARCH_WIDTH,
    FpgaMotion,
    average2x2,
    binary_morph,
    close_default,
    integer_gaussian,
    mask,
    pack_mask,
    reference_mask,
    unpack_mask,
)
from fpga.sim.run_sim import GoldenMotion7  # noqa: E402


def _make_pair(seed: int, h: int, w: int) -> tuple[np.ndarray, np.ndarray]:
    rng = np.random.default_rng(seed)
    y, x = np.mgrid[0:h, 0:w]
    bg = ((x * 5 + y * 3) % 90 + 40).astype(np.int16)
    a = np.clip(bg + rng.integers(-2, 3, size=(h, w)), 0, 255).astype(np.uint8)
    b = np.clip(bg + rng.integers(-2, 3, size=(h, w)), 0, 255).astype(np.uint8)
    # Moving bright circular blob (scaled to image size)
    r = max(6, min(h, w) // 25)
    a[(x - w // 3) ** 2 + (y - h // 2) ** 2 <= r * r] = 240
    b[(x - w // 3 - r * 3) ** 2 + (y - h // 2 + r) ** 2 <= r * r] = 240
    # Isolated 1-pixel noise that erosion must remove
    b[h // 4, w // 4] = 255
    return a, b


class TestFpgaMotionContract(unittest.TestCase):
    def test_reference_mask_shapes_and_values(self) -> None:
        for h, w in [(360, 640), (720, 1280), (480, 800)]:
            prev, curr = _make_pair(10 + h, h, w)
            out = reference_mask(prev, curr)
            self.assertEqual(out.shape, (h, w))
            self.assertEqual(out.dtype, np.uint8)
            uniq = set(np.unique(out).tolist())
            self.assertTrue(uniq.issubset({0, 255}))
            self.assertGreater(int(np.count_nonzero(out)), 0)

    def test_identical_frames_produce_zero_mask(self) -> None:
        prev, _ = _make_pair(99, 720, 1280)
        out = reference_mask(prev, prev.copy())
        self.assertEqual(out.shape, (720, 1280))
        self.assertEqual(int(np.count_nonzero(out)), 0)

    def test_pack_unpack_roundtrip(self) -> None:
        prev, curr = _make_pair(77, 360, 640)
        m = reference_mask(prev, curr)
        packed = pack_mask(m)
        self.assertEqual(len(packed), 640 * 360 // 8)
        unpacked = unpack_mask(packed, 640, 360)
        np.testing.assert_array_equal(m, unpacked)

    def test_average2x2_exact_rounding(self) -> None:
        img = np.array([[0, 1, 255, 255], [1, 0, 255, 255]], dtype=np.uint8)
        # (0+1+1+0+2)>>2 = 1; (255*4+2)>>2 = 255
        out = average2x2(img)
        np.testing.assert_array_equal(out, np.array([[1, 255]], dtype=np.uint8))

    def test_input_validation(self) -> None:
        a = np.zeros((720, 1280), dtype=np.uint8)
        with self.assertRaises(ValueError):
            reference_mask(a, np.zeros((360, 640), dtype=np.uint8))
        with self.assertRaises(ValueError):
            reference_mask(a.astype(np.float32), a)
        with self.assertRaises(ValueError):
            reference_mask(np.zeros((720, 1280, 3), dtype=np.uint8), a)
        with self.assertRaises(ValueError):
            reference_mask(a, a, threshold=256)

    def test_missing_hardware_raises_no_silent_fallback(self) -> None:
        prev, curr = _make_pair(5, 720, 1280)
        close_default()
        old_prefix = os.environ.get("FPGA_MOTION_DEV_PREFIX")
        os.environ["FPGA_MOTION_DEV_PREFIX"] = "/nonexistent/ANLOGIC-PCI99"
        try:
            with self.assertRaises((RuntimeError, OSError)):
                mask(prev, curr)
        finally:
            close_default()
            if old_prefix is None:
                os.environ.pop("FPGA_MOTION_DEV_PREFIX", None)
            else:
                os.environ["FPGA_MOTION_DEV_PREFIX"] = old_prefix

    def test_mock_sgdma_end_to_end_linux(self) -> None:
        """Exercise real compiled C libfpga_motion_host.so + CLI over POSIX BAR mmap & H2C/C2H FIFOs."""
        host_so = Path(os.environ.get("FPGA_MOTION_HOST_SO", ""))
        host_cli = Path(os.environ.get("FPGA_MOTION_HOST_CLI", ""))
        if not (os.name == "posix" and host_so.is_file() and host_cli.is_file()):
            self.skipTest("Run inside Linux/WSL with FPGA_MOTION_HOST_SO & FPGA_MOTION_HOST_CLI set")

        with tempfile.TemporaryDirectory(prefix="mock-sgdma-") as tmp:
            tdir = Path(tmp)
            prefix = tdir / "ANLOGIC-PCI0"
            bar_path = Path(f"{prefix}_user")
            h2c_path = Path(f"{prefix}_h2c_0")
            c2h_path = Path(f"{prefix}_c2h_0")

            bar = bytearray(4096)
            struct.pack_into("<I", bar, 0x20, 0)
            struct.pack_into("<I", bar, 0x30, 0x37504D41)  # AMP7
            struct.pack_into("<I", bar, 0x34, 1)           # HW version 1
            bar_path.write_bytes(bar)
            os.mkfifo(h2c_path)
            os.mkfifo(c2h_path)

            stop = threading.Event()
            err: list[BaseException] = []

            def read_exact(fd: int, n: int) -> bytes:
                chunks = []
                got = 0
                while got < n:
                    b = os.read(fd, n - got)
                    if not b:
                        return b""
                    chunks.append(b)
                    got += len(b)
                return b"".join(chunks)

            def mock_fpga_daemon() -> None:
                try:
                    model = GoldenMotion7(SEARCH_WIDTH, SEARCH_HEIGHT)
                    req_len = 32 + SEARCH_WIDTH * SEARCH_HEIGHT
                    while not stop.is_set():
                        fd_r = os.open(h2c_path, os.O_RDONLY)
                        fd_w = os.open(c2h_path, os.O_WRONLY)
                        try:
                            # Reset model on every new client open (matching BAR 0x20 reset pulse)
                            model = GoldenMotion7(SEARCH_WIDTH, SEARCH_HEIGHT)
                            while True:
                                req = read_exact(fd_r, req_len)
                                if not req:
                                    break
                                magic, cfg, pid, ts, eye, thr, flags, mode, _ = struct.unpack_from("<IIQQBBBBI", req, 0)
                                assert magic == 0x374D4241 and mode == 0
                                img = np.frombuffer(req, dtype=np.uint8, offset=32).reshape(SEARCH_HEIGHT, SEARCH_WIDTH)
                                rsp, _ = model.step(
                                    img,
                                    config_tag=cfg,
                                    pair_id=pid,
                                    timestamp_ns=ts,
                                    eye=eye,
                                    threshold=thr,
                                    flags=flags,
                                )
                                mv = memoryview(rsp)
                                sent = 0
                                while sent < len(rsp):
                                    sent += os.write(fd_w, mv[sent:])
                        finally:
                            os.close(fd_r)
                            os.close(fd_w)
                except BaseException as exc:
                    err.append(exc)

            th = threading.Thread(target=mock_fpga_daemon, daemon=True)
            th.start()
            try:
                # 1) Test C CLI probe + selftest
                p_probe = subprocess.run([str(host_cli), "probe", str(prefix)], capture_output=True, text=True, check=True)
                self.assertIn("BAR_MAGIC=0x37504d41 HW_VERSION=1 GEOMETRY=640x360", p_probe.stdout)
                p_self = subprocess.run([str(host_cli), "selftest", str(prefix)], capture_output=True, text=True, check=True)
                self.assertIn("SELFTEST_PASS pairs=4 transfers=6 hits=2 misses=2", p_self.stdout)

                # 2) Test Python fpga.motion.mask() via ctypes + libfpga_motion_host.so
                close_default()
                os.environ["FPGA_MOTION_LIB"] = str(host_so)
                os.environ["FPGA_MOTION_DEV_PREFIX"] = str(prefix)
                try:
                    l0, l1 = _make_pair(201, 720, 1280)
                    _, l2 = _make_pair(202, 720, 1280)
                    r0, r1 = _make_pair(301, 720, 1280)
                    _, r2 = _make_pair(302, 720, 1280)

                    # Streaming stereo sequence (left/right interleaved, matching v2/station.py)
                    for prev_img, curr_img in [(l0, l1), (r0, r1), (l1, l2), (r1, r2)]:
                        got = mask(prev_img, curr_img)
                        exp = reference_mask(prev_img, curr_img)
                        self.assertEqual(got.shape, (720, 1280))
                        self.assertEqual(got.dtype, np.uint8)
                        np.testing.assert_array_equal(got, exp)

                    with self.assertRaises(RuntimeError):
                        FpgaMotion(dev_prefix=str(prefix), lib_path=host_so)
                    close_default()
                    # Direct 640x360 call via explicit FpgaMotion handle + cache stats check
                    with FpgaMotion(dev_prefix=str(prefix), lib_path=host_so) as eng:
                        a0, a1 = _make_pair(401, 360, 640)
                        _, a2 = _make_pair(402, 360, 640)
                        np.testing.assert_array_equal(eng.mask(a0, a1), reference_mask(a0, a1))
                        np.testing.assert_array_equal(eng.mask(a1, a2), reference_mask(a1, a2))
                        info = eng.info()
                        self.assertEqual(info["bar_magic"], 0x37504D41)
                        self.assertEqual(info["hw_version"], 1)
                        self.assertEqual(info["cache_misses"], 1)
                        self.assertEqual(info["cache_hits"], 1)
                        self.assertEqual(info["total_transfers"], 3)
                    with FpgaMotion(dev_prefix=str(prefix), lib_path=host_so) as eng:
                        for eye, initial in enumerate((l0,r0)):
                            self.assertFalse(eng.step(initial,eye,81,10001+eye,None,12).any())
                        for eye,(previous,current) in enumerate(((l0,l1),(r0,r1))):
                            actual = eng.step(current,eye,83,30001+eye,81,12)
                            expected = reference_mask(average2x2(previous), average2x2(current))
                            np.testing.assert_array_equal(actual,expected)
                finally:
                    close_default()
                    os.environ.pop("FPGA_MOTION_LIB", None)
                    os.environ.pop("FPGA_MOTION_DEV_PREFIX", None)
            finally:
                stop.set()
                # Wake daemon accept loop cleanly
                try:
                    wfd = os.open(h2c_path, os.O_WRONLY | os.O_NONBLOCK)
                    os.close(wfd)
                except OSError:
                    pass
                th.join(timeout=3)
            self.assertEqual(err, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
