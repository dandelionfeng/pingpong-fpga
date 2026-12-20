"""End-to-end POSIX mock-SGDMA integration test for fpga_motion.c & fpga_motion_cli.

Requires only the Python standard library so it can run directly inside WSL/Linux
against a host-compiled libfpga_motion_host.so and fpga_motion_cli_host.
"""
from __future__ import annotations

import ctypes as ct
import os
import struct
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

W, H = 640, 360
PIXELS = W * H
REQ_LEN = 32 + PIXELS


class FpgaMotionInfo(ct.Structure):
    _fields_ = [
        ("bar_magic", ct.c_uint32),
        ("hw_version", ct.c_uint32),
        ("width", ct.c_uint32),
        ("height", ct.c_uint32),
        ("total_transfers", ct.c_uint64),
        ("cache_hits", ct.c_uint64),
        ("cache_misses", ct.c_uint64),
    ]


def ref_gaussian(img: bytes) -> bytes:
    hor = [[0] * W for _ in range(H)]
    for y in range(H):
        row = img[y * W : (y + 1) * W]
        hrow = hor[y]
        hrow[0] = 3 * row[0] + row[1]
        for x in range(1, W - 1):
            hrow[x] = row[x - 1] + 2 * row[x] + row[x + 1]
        hrow[W - 1] = row[W - 2] + 3 * row[W - 1]
    out = bytearray(PIXELS)
    for y in range(H):
        a = hor[y - 1 if y > 0 else 0]
        b = hor[y]
        c = hor[y + 1 if y + 1 < H else H - 1]
        off = y * W
        for x in range(W):
            out[off + x] = (a[x] + 2 * b[x] + c[x] + 8) >> 4
    return bytes(out)


def ref_morph(m: bytes, dilate: bool) -> bytes:
    hor = bytearray(PIXELS)
    for y in range(H):
        off = y * W
        for x in range(W):
            l = m[off + (x - 1 if x > 0 else 0)]
            c = m[off + x]
            r = m[off + (x + 1 if x + 1 < W else W - 1)]
            hor[off + x] = (l | c | r) if dilate else (l & c & r)
    out = bytearray(PIXELS)
    for y in range(H):
        o0 = (y - 1 if y > 0 else 0) * W
        o1 = y * W
        o2 = (y + 1 if y + 1 < H else H - 1) * W
        for x in range(W):
            a, b, c = hor[o0 + x], hor[o1 + x], hor[o2 + x]
            out[o1 + x] = (a | b | c) if dilate else (a & b & c)
    return bytes(out)


def pack_lsb(m: bytes) -> bytes:
    out = bytearray(PIXELS // 8)
    for i in range(0, PIXELS, 8):
        v = 0
        for b in range(8):
            if m[i + b]:
                v |= 1 << b
        out[i >> 3] = v
    return bytes(out)


def read_exact(fd: int, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        ch = os.read(fd, n - len(buf))
        if not ch:
            return b""
        buf.extend(ch)
    return bytes(buf)


def main() -> int:
    if len(sys.argv) != 3:
        print(f"Usage: {sys.argv[0]} <libfpga_motion_host.so> <fpga_motion_cli_host>", file=sys.stderr)
        return 2
    host_so, host_cli = sys.argv[1], sys.argv[2]

    with tempfile.TemporaryDirectory(prefix="sgdma-mock-") as tmp:
        pref = Path(tmp) / "ANLOGIC-PCI0"
        bar = bytearray(4096)
        struct.pack_into("<I", bar, 0x20, 0)
        struct.pack_into("<I", bar, 0x30, 0x37504D41)  # AMP7
        struct.pack_into("<I", bar, 0x34, 1)           # HW version 1
        Path(f"{pref}_user").write_bytes(bar)
        os.mkfifo(f"{pref}_h2c_0")
        os.mkfifo(f"{pref}_c2h_0")

        stop = threading.Event()
        errors: list[BaseException] = []

        def server() -> None:
            try:
                while not stop.is_set():
                    fdr = os.open(f"{pref}_h2c_0", os.O_RDONLY)
                    fdw = os.open(f"{pref}_c2h_0", os.O_WRONLY)
                    refs: list[bytes | None] = [None, None]
                    ref_ids = [0, 0]
                    last_cfg = 0
                    try:
                        while True:
                            req = read_exact(fdr, REQ_LEN)
                            if not req:
                                break
                            magic, cfg, pid, ts, eye, thr, flags, mode, _ = struct.unpack_from(
                                "<IIQQBBBBI", req, 0
                            )
                            assert magic == 0x374D4241 and mode == 0 and eye in (0, 1)
                            clear_all = (cfg != last_cfg) or bool(flags & 1)
                            seed_only = bool(flags & 2)
                            ref_ok = (not clear_all) and (not seed_only) and (refs[eye] is not None)
                            ref_id = ref_ids[eye] if ref_ok else 0
                            g = ref_gaussian(req[32:])
                            if ref_ok:
                                prev = refs[eye]
                                raw = bytes(255 if abs(g[i] - prev[i]) > thr else 0 for i in range(PIXELS))
                            else:
                                raw = bytes(PIXELS)
                            m = ref_morph(ref_morph(ref_morph(ref_morph(raw, False), True), True), False)
                            if clear_all:
                                refs = [None, None]
                                ref_ids = [0, 0]
                            last_cfg = cfg
                            refs[eye] = g
                            ref_ids[eye] = pid
                            payload = pack_lsb(m)
                            hdr = struct.pack(
                                "<IIQQQBBBBHHII",
                                0x37524D41,
                                cfg,
                                pid,
                                ts,
                                ref_id,
                                eye,
                                int(ref_ok),
                                0,
                                thr,
                                W,
                                H,
                                len(payload),
                                1,
                            )
                            rsp = hdr + payload
                            mv = memoryview(rsp)
                            off = 0
                            while off < len(rsp):
                                off += os.write(fdw, mv[off:])
                    finally:
                        os.close(fdr)
                        os.close(fdw)
            except BaseException as exc:
                errors.append(exc)

        th = threading.Thread(target=server, daemon=True)
        th.start()
        try:
            r1 = subprocess.run([host_cli, "probe", str(pref)], capture_output=True, text=True, check=True)
            print("CLI_PROBE:", r1.stdout.strip())
            assert "BAR_MAGIC=0x37504d41 HW_VERSION=1 GEOMETRY=640x360" in r1.stdout

            r2 = subprocess.run([host_cli, "selftest", str(pref)], capture_output=True, text=True, check=True)
            print("CLI_SELFTEST:", r2.stdout.strip())
            assert "SELFTEST_PASS pairs=4 transfers=6 hits=2 misses=2" in r2.stdout

            # Verify BAR 0x20 was enabled by open()
            bar_after = Path(f"{pref}_user").read_bytes()
            ctrl_val = struct.unpack_from("<I", bar_after, 0x20)[0]
            assert ctrl_val == 1, f"Expected BAR 0x20 == 1, got {ctrl_val}"

            # Direct ctypes ABI test: dual-eye streaming cache hit/miss & bit-exact output
            lib = ct.CDLL(host_so)
            lib.fpga_motion_open.argtypes = [ct.c_char_p, ct.POINTER(ct.c_void_p)]
            lib.fpga_motion_close.argtypes = [ct.c_void_p]
            lib.fpga_motion_mask.argtypes = [ct.c_void_p, ct.c_void_p, ct.c_void_p, ct.c_uint8, ct.c_void_p]
            lib.fpga_motion_info.argtypes = [ct.c_void_p, ct.POINTER(FpgaMotionInfo)]

            ctx = ct.c_void_p()
            assert lib.fpga_motion_open(str(pref).encode(), ct.byref(ctx)) == 0
            try:
                base = bytearray([40] * PIXELS)
                f1 = bytearray(base)
                f2 = bytearray(base)
                for y in range(100, 120):
                    for x in range(100, 120):
                        f1[y * W + x] = 220
                        f2[y * W + x + 30] = 220

                out = (ct.c_uint8 * PIXELS)()
                assert lib.fpga_motion_mask(ctx, bytes(base), bytes(f1), 12, out) == 0
                got1 = bytes(out)
                assert lib.fpga_motion_mask(ctx, bytes(f1), bytes(f2), 12, out) == 0
                got2 = bytes(out)

                # Verify against pure-Python reference
                g0, g1, g2 = ref_gaussian(bytes(base)), ref_gaussian(bytes(f1)), ref_gaussian(bytes(f2))
                exp1 = ref_morph(ref_morph(ref_morph(ref_morph(
                    bytes(255 if abs(g1[i] - g0[i]) > 12 else 0 for i in range(PIXELS)), False), True), True), False)
                exp2 = ref_morph(ref_morph(ref_morph(ref_morph(
                    bytes(255 if abs(g2[i] - g1[i]) > 12 else 0 for i in range(PIXELS)), False), True), True), False)
                assert got1 == exp1, "ctypes step 1 mismatch"
                assert got2 == exp2, "ctypes step 2 mismatch"

                info = FpgaMotionInfo()
                assert lib.fpga_motion_info(ctx, ct.byref(info)) == 0
                assert info.cache_misses == 1 and info.cache_hits == 1 and info.total_transfers == 3
                print(
                    f"CTYPES_MOCK_PASS bar_ctrl={ctrl_val} transfers={info.total_transfers} "
                    f"hits={info.cache_hits} misses={info.cache_misses} "
                    f"nz1={got1.count(255)} nz2={got2.count(255)}"
                )
            finally:
                lib.fpga_motion_close(ctx)
        finally:
            stop.set()
            try:
                os.close(os.open(f"{pref}_h2c_0", os.O_WRONLY | os.O_NONBLOCK))
            except OSError:
                pass
            th.join(timeout=3)
        if errors:
            raise errors[0]
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
