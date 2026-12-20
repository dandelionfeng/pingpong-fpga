"""Run file-input trials on the RK board; preserve per-run timing and case evidence."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import time


def snapshot():
    paths = []
    for pattern in ("/sys/class/thermal/thermal_zone*/temp",
                    "/sys/class/devfreq/*npu*/cur_freq",
                    "/sys/class/devfreq/*npu*/governor",
                    "/sys/devices/system/cpu/cpufreq/policy*/scaling_cur_freq",
                    "/sys/devices/system/cpu/cpufreq/policy*/scaling_governor"):
        paths.extend(Path("/").glob(pattern.lstrip("/")))
    return {str(p): p.read_text().strip() for p in paths if os.access(p, os.R_OK)}


def run(app, station, dataset, out, masks, rounds):
    out.mkdir(parents=True, exist_ok=False)
    log = []
    modes = [(mask, stereo) for mask in masks for stereo in ("serial", "dual-core")]
    for rep in range(rounds):
        order = modes if rep % 2 == 0 else list(reversed(modes))
        for mask, stereo in order:
            tag = f"{rep+1}-{mask}-{stereo}"
            timing = out / f"{tag}.json"
            dest = out / tag
            cmd = [sys.executable, str(station), "analyze", "--backend", "rknn",
                   "--mask-backend", mask, "--stereo-mode", stereo, "--input", str(dataset),
                   "--output", str(dest), "--timing-json", str(timing)]
            before = snapshot()
            start = time.monotonic()
            proc = subprocess.run(cmd, cwd=app, env=dict(os.environ, OPENBLAS_NUM_THREADS="1"),
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            elapsed = time.monotonic() - start
            (out / f"{tag}.log").write_bytes(proc.stdout)
            log.append(dict(tag=tag, cmd=cmd, elapsed_s=elapsed, returncode=proc.returncode,
                            before=before, after=snapshot()))
            (out / "runs.json").write_text(json.dumps(log, indent=2))
            proc.check_returncode()
            report = json.loads(timing.read_bytes())
            print(tag, "pairs", report["pair_count"], "wall_fps", report["effective_wall_fps"], flush=True)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("station", type=Path)
    ap.add_argument("manifest", type=Path)
    ap.add_argument("out", type=Path)
    ap.add_argument("--masks", choices=["cpu","fpga"], nargs="+", default=["cpu","fpga"])
    ap.add_argument("--rounds", type=int, default=3)
    args = ap.parse_args()
    if args.rounds < 1:
        ap.error("rounds must be positive")
    run(args.station.resolve().parent, args.station.resolve(), args.manifest.resolve(),
        args.out.resolve(), args.masks, args.rounds)
