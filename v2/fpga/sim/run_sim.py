"""Run Icarus Verilog handshake and bit-exact RTL simulations for v2/fpga/rtl."""
from __future__ import annotations

import json
import shutil
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

import numpy as np

FPGA_DIR = Path(__file__).resolve().parents[1]
RTL_DIR = FPGA_DIR / "rtl"
SIM_DIR = FPGA_DIR / "sim"

REQ_MAGIC = 0x374D4241  # "ABM7"
RSP_MAGIC = 0x37524D41  # "AMR7"
HW_VERSION = 1

RTL_FILES = [
    RTL_DIR / "window_3x3_stream.v",
    RTL_DIR / "gaussian_3x3_stream.v",
    RTL_DIR / "morph_3x3_stream.v",
    RTL_DIR / "motion_mask_axis.v",
]


def integer_gaussian(gray: np.ndarray) -> np.ndarray:
    p = np.pad(gray.astype(np.uint16), ((1, 1), (1, 1)), mode="edge")
    h = p[:, :-2] + 2 * p[:, 1:-1] + p[:, 2:]
    s = h[:-2, :] + 2 * h[1:-1, :] + h[2:, :]
    return ((s + 8) >> 4).astype(np.uint8)


def binary_morph(mask: np.ndarray, dilate: bool) -> np.ndarray:
    p = np.pad(mask, ((1, 1), (1, 1)), mode="edge")
    op = np.bitwise_or if dilate else np.bitwise_and
    h = op(op(p[:, :-2], p[:, 1:-1]), p[:, 2:])
    return op(op(h[:-2, :], h[1:-1, :]), h[2:, :])


def pack_mask_lsb(mask: np.ndarray) -> bytes:
    h, w = mask.shape
    assert w % 8 == 0
    bits = (mask > 0).astype(np.uint8).reshape(h, w // 8, 8)
    packed = np.zeros((h, w // 8), dtype=np.uint8)
    for b in range(8):
        packed |= bits[:, :, b] << b
    return packed.tobytes()


def bytes_to_hex128_lines(blob: bytes) -> list[str]:
    assert len(blob) % 16 == 0
    lines = []
    for off in range(0, len(blob), 16):
        val = int.from_bytes(blob[off : off + 16], "little")
        lines.append(f"{val:032x}")
    return lines


def encode_request(
    img: np.ndarray,
    *,
    config_tag: int,
    pair_id: int,
    timestamp_ns: int,
    eye: int,
    threshold: int,
    flags: int = 0,
) -> bytes:
    hdr = struct.pack(
        "<IIQQBBBBI",
        REQ_MAGIC,
        config_tag,
        pair_id,
        timestamp_ns,
        eye & 1,
        threshold & 0xFF,
        flags & 0xFF,
        0,
        1024,
    )
    assert len(hdr) == 32
    return hdr + np.ascontiguousarray(img, dtype=np.uint8).tobytes()


class GoldenMotion7:
    def __init__(self, w: int, h: int) -> None:
        self.w = w
        self.h = h
        self.last_config = 0
        self.ref_gauss: list[np.ndarray | None] = [None, None]
        self.ref_ids = [0, 0]

    def step(
        self,
        img: np.ndarray,
        *,
        config_tag: int,
        pair_id: int,
        timestamp_ns: int,
        eye: int,
        threshold: int,
        flags: int = 0,
    ) -> tuple[bytes, np.ndarray]:
        eye &= 1
        clear_all = (config_tag != self.last_config) or bool(flags & 0x01)
        seed_only = bool(flags & 0x02)
        ref_valid = (not clear_all) and (not seed_only) and (self.ref_gauss[eye] is not None)
        ref_id = self.ref_ids[eye] if ref_valid else 0

        g = integer_gaussian(img)
        if ref_valid:
            diff = np.abs(g.astype(np.int16) - self.ref_gauss[eye].astype(np.int16)).astype(np.uint8)
            raw = np.where(diff > threshold, np.uint8(255), np.uint8(0))
        else:
            raw = np.zeros((self.h, self.w), dtype=np.uint8)

        m = binary_morph(raw, False)
        m = binary_morph(m, True)
        m = binary_morph(m, True)
        m = binary_morph(m, False)

        if clear_all:
            self.ref_gauss = [None, None]
            self.ref_ids = [0, 0]
        self.last_config = config_tag
        self.ref_gauss[eye] = g
        self.ref_ids[eye] = pair_id

        payload = pack_mask_lsb(m)
        hdr = struct.pack(
            "<IIQQQBBBBHHII",
            RSP_MAGIC,
            config_tag,
            pair_id,
            timestamp_ns,
            ref_id,
            eye,
            1 if ref_valid else 0,
            0,
            threshold & 0xFF,
            self.w,
            self.h,
            len(payload),
            HW_VERSION,
        )
        assert len(hdr) == 48
        return hdr + payload, m


def make_scene(rng: np.random.Generator, w: int, h: int, ball_xy: tuple[int, int] | None = None,
               border_pulse: bool = False) -> np.ndarray:
    y, x = np.mgrid[0:h, 0:w]
    bg = ((x * 3 + y * 5) % 96 + 40).astype(np.int16)
    noise = rng.integers(-2, 3, size=(h, w), dtype=np.int16)
    img = np.clip(bg + noise, 0, 255).astype(np.uint8)
    if ball_xy is not None:
        bx, by = ball_xy
        r2 = (x - bx) ** 2 + (y - by) ** 2
        img[r2 <= 25] = 240
        # Also paint a thin 1px isolated speckle that erosion must suppress
        img[min(h - 1, by + 7), min(w - 1, bx + 7)] = 255
    if border_pulse:
        img[0:4, 0:4] = 245
        img[h - 4 : h, w - 4 : w] = 250
    return img


def find_iverilog() -> tuple[str, list[str]]:
    iv = shutil.which("iverilog")
    vp = shutil.which("vvp")
    if iv and vp:
        return "native", [iv, vp]
    if shutil.which("wsl"):
        probe = subprocess.run(["wsl", "bash", "-lc", "which iverilog && which vvp"],
                               capture_output=True, text=True)
        if probe.returncode == 0:
            return "wsl", ["iverilog", "vvp"]
    win_iv = Path(r"C:\iverilog\bin\iverilog.exe")
    win_vp = Path(r"C:\iverilog\bin\vvp.exe")
    if win_iv.is_file() and win_vp.is_file():
        return "native", [str(win_iv), str(win_vp)]
    raise FileNotFoundError("iverilog/vvp not found")


def to_wsl_path(p: Path) -> str:
    s = str(p.resolve()).replace("\\", "/")
    if len(s) >= 2 and s[1] == ":":
        return f"/mnt/{s[0].lower()}{s[2:]}"
    return s


def run_case(name: str, w: int, h: int, frames: list[dict], stress: int, test_fault: int) -> dict:
    mode, (iv, vp) = find_iverilog()
    model = GoldenMotion7(w, h)
    req_lines: list[str] = []
    exp_lines: list[str] = []
    nonzero_counts: list[int] = []

    for f in frames:
        req = encode_request(
            f["img"],
            config_tag=f["config_tag"],
            pair_id=f["pair_id"],
            timestamp_ns=f["ts"],
            eye=f["eye"],
            threshold=f["threshold"],
            flags=f.get("flags", 0),
        )
        exp, mask = model.step(
            f["img"],
            config_tag=f["config_tag"],
            pair_id=f["pair_id"],
            timestamp_ns=f["ts"],
            eye=f["eye"],
            threshold=f["threshold"],
            flags=f.get("flags", 0),
        )
        req_lines.extend(bytes_to_hex128_lines(req))
        exp_lines.extend(bytes_to_hex128_lines(exp))
        nonzero_counts.append(int(np.count_nonzero(mask)))

    with tempfile.TemporaryDirectory(prefix=f"fpga-sim-{name}-") as tmp:
        tdir = Path(tmp)
        (tdir / "req.hex").write_text("\n".join(req_lines) + "\n", encoding="ascii")
        (tdir / "exp.hex").write_text("\n".join(exp_lines) + "\n", encoding="ascii")
        sim_bin = tdir / "sim.vvp"
        if mode == "wsl":
            wtdir = to_wsl_path(tdir)
            wsim = to_wsl_path(sim_bin)
            wfiles = " ".join(f'"{to_wsl_path(p)}"' for p in [*RTL_FILES, SIM_DIR / "tb_motion_mask_axis.v"])
            compile_cmd = [
                "wsl", "bash", "-lc",
                f'cd "{wtdir}" && iverilog -g2005 -Wall '
                f'-DSIM_W={w} -DSIM_H={h} -DSIM_N_FRAMES={len(frames)} '
                f'-DSIM_STRESS={stress} -DSIM_TEST_FAULT={test_fault} '
                f'-o "{wsim}" {wfiles}',
            ]
            run_cmd = ["wsl", "bash", "-lc", f'cd "{wtdir}" && vvp "{wsim}"']
            c = subprocess.run(compile_cmd, capture_output=True, text=True)
            if c.returncode != 0:
                raise RuntimeError(f"iverilog failed ({name}):\n{c.stdout}\n{c.stderr}")
            r = subprocess.run(run_cmd, capture_output=True, text=True)
        else:
            import os
            env = os.environ.copy()
            env["PATH"] = str(Path(iv).parent) + os.pathsep + env.get("PATH", "")
            compile_cmd = [
                iv,
                "-g2005",
                "-Wall",
                f"-DSIM_W={w}",
                f"-DSIM_H={h}",
                f"-DSIM_N_FRAMES={len(frames)}",
                f"-DSIM_STRESS={stress}",
                f"-DSIM_TEST_FAULT={test_fault}",
                "-o",
                str(sim_bin),
                *[str(p) for p in RTL_FILES],
                str(SIM_DIR / "tb_motion_mask_axis.v"),
            ]
            c = subprocess.run(compile_cmd, cwd=tdir, env=env, capture_output=True, text=True)
            if c.returncode != 0:
                raise RuntimeError(f"iverilog failed ({name}):\n{c.stdout}\n{c.stderr}")
            r = subprocess.run([vp, str(sim_bin)], cwd=tdir, env=env, capture_output=True, text=True)
        out = (r.stdout + r.stderr).strip()
        if r.returncode != 0 or "SIM_PASS" not in out:
            raise RuntimeError(f"vvp failed ({name}):\n{out}")
        return {
            "case": name,
            "simulator": mode,
            "width": w,
            "height": h,
            "frames": len(frames),
            "stress": bool(stress),
            "fault_recovery_tested": bool(test_fault),
            "nonzero_mask_pixels_per_frame": nonzero_counts,
            "compiler_warnings": c.stderr.strip(),
            "output": out,
        }


def main() -> int:
    rng = np.random.default_rng(20261128)
    results = []

    # Case 1: Heavy AXI handshake stress test (64x18, 10 frames covering every flag & border)
    w1, h1 = 64, 18
    frames_stress = [
        dict(img=make_scene(rng, w1, h1, (16, 8)), config_tag=0xA7010001, pair_id=101, ts=1000, eye=0, threshold=12, flags=0),
        dict(img=make_scene(rng, w1, h1, (40, 8)), config_tag=0xA7010001, pair_id=101, ts=1001, eye=1, threshold=12, flags=0),
        dict(img=make_scene(rng, w1, h1, (26, 9), border_pulse=True), config_tag=0xA7010001, pair_id=102, ts=2000, eye=0, threshold=12, flags=0),
        dict(img=make_scene(rng, w1, h1, (48, 10), border_pulse=True), config_tag=0xA7010001, pair_id=102, ts=2001, eye=1, threshold=8, flags=0),
        # seed_eye_only (flags=0x02) on eye=0 must NOT clear eye=1
        dict(img=make_scene(rng, w1, h1, (10, 6)), config_tag=0xA7010001, pair_id=200, ts=3000, eye=0, threshold=12, flags=0x02),
        dict(img=make_scene(rng, w1, h1, (32, 9)), config_tag=0xA7010001, pair_id=201, ts=3001, eye=1, threshold=12, flags=0),
        dict(img=make_scene(rng, w1, h1, (20, 6)), config_tag=0xA7010001, pair_id=202, ts=4000, eye=0, threshold=12, flags=0),
        # clear_all (flags=0x01) clears both eyes
        dict(img=make_scene(rng, w1, h1, (30, 8)), config_tag=0xA7010001, pair_id=300, ts=5000, eye=1, threshold=12, flags=0x01),
        dict(img=make_scene(rng, w1, h1, (30, 8)), config_tag=0xA7010001, pair_id=301, ts=5001, eye=0, threshold=12, flags=0),
        # config_tag change clears both eyes
        dict(img=make_scene(rng, w1, h1, (14, 9)), config_tag=0xA7010002, pair_id=400, ts=6000, eye=0, threshold=12, flags=0),
    ]
    results.append(run_case("handshake_stress_64x18", w1, h1, frames_stress, stress=1, test_fault=1))

    # Case 2: Full production 640x360 resolution (4 frames, both eyes, border + moving targets)
    w2, h2 = 640, 360
    frames_full = [
        dict(img=make_scene(rng, w2, h2, (120, 140)), config_tag=0xA7010001, pair_id=1, ts=16666666, eye=0, threshold=12, flags=0),
        dict(img=make_scene(rng, w2, h2, (500, 200)), config_tag=0xA7010001, pair_id=1, ts=16666667, eye=1, threshold=12, flags=0),
        dict(img=make_scene(rng, w2, h2, (165, 130), border_pulse=True), config_tag=0xA7010001, pair_id=2, ts=33333333, eye=0, threshold=12, flags=0),
        dict(img=make_scene(rng, w2, h2, (455, 220), border_pulse=True), config_tag=0xA7010001, pair_id=2, ts=33333334, eye=1, threshold=12, flags=0),
    ]
    results.append(run_case("full_res_640x360", w2, h2, frames_full, stress=0, test_fault=0))

    print(json.dumps(results, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
