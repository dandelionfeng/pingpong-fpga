import argparse
import ctypes as ct
import hashlib
import json
import os
from pathlib import Path
import platform
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "vendor"))
NODES = [Path("/dev/ANLOGIC-PCI0"+tail) for tail in ("_user","_h2c_0","_c2h_0")]
ENDPOINT = Path("/sys/bus/pci/devices/0000:21:00.0")


def matches_endpoint():
    try:
        return ((ENDPOINT/"vendor").read_text().strip(), (ENDPOINT/"device").read_text().strip()) == ("0x1edb","0xabcd")
    except FileNotFoundError:
        return False


def load_driver(module):
    if all(p.exists() for p in NODES):
        return
    if not matches_endpoint():
        raise RuntimeError("Expected PCIe endpoint 1edb:abcd at 0000:21:00.0")
    vermagic = subprocess.check_output(["modinfo","-F","vermagic",str(module)],text=True).split()
    if not vermagic or vermagic[0] != platform.release():
        raise RuntimeError("Driver module and running kernel differ")
    subprocess.run(["insmod",str(module),"poll_mode=0","interrupt_mode=1","enable_st_c2h_credit=1",
                    "desc_blen_max=1048576","h2c_timeout=3","c2h_timeout=3"],check=True)
    for _ in range(40):
        if all(p.exists() for p in NODES):
            return
        time.sleep(.1)
    raise RuntimeError("Timed out waiting for SGDMA nodes")


def preflight(device, mask_backend="fpga"):
    from verify import verify
    from detection import Detector, DualCoreDetector
    from movement import cpu_mask
    import numpy as np

    count = verify(ROOT)
    if mask_backend == "cpu":
        test = np.zeros((360, 640), np.uint8)
        changed = test.copy()
        changed[100:180, 200:280] = 255
        engine = DualCoreDetector("rknn")
        try:
            mask = cpu_mask(test, changed, engine.profile["motion_threshold"])
            if mask.shape != test.shape or not mask.any():
                raise RuntimeError("CPU motion mask returned no foreground for synthetic motion")
            blank = np.zeros((720, 1280), np.uint8)
            engine.pair((blank, blank))
            print(json.dumps(dict(files=count, mask_backend="cpu", stereo_mode="dual-core",
                                  npu_model_sha256=engine.model_hash, camera_node=str(device),
                                  camera_ready=os.access(device, os.R_OK | os.W_OK),
                                  test_input="synthetic", camera_capture_tested=False)))
        finally:
            engine.close()
        return

    from fpga.motion import FpgaMotion

    if not os.access(device, os.R_OK | os.W_OK):
        raise RuntimeError(f"Camera node unavailable: {device}")
    if not matches_endpoint():
        raise RuntimeError("Missing expected PCIe endpoint")
    engine = Detector("rknn")
    try:
        test = np.zeros((360,640),np.uint8)
        with FpgaMotion() as fpga:
            fpga_info = fpga.info()
            fpga.step(test, 0, 1, 1, None, engine.profile["motion_threshold"])
            changed = test.copy()
            changed[100:180,200:280] = 255
            result = fpga.step(changed, 0, 2, 2, 1, engine.profile["motion_threshold"])
            np.testing.assert_array_equal(result,cpu_mask(test,changed,engine.profile["motion_threshold"]))
        engine(np.zeros((720,1280),np.uint8))
        print(json.dumps(dict(files=count, fpga=fpga_info, npu_model_sha256=engine.model_hash,
                              camera_node=str(device), test_input="synthetic", camera_capture_tested=False)))
    finally:
        engine.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command",required=True)
    check = sub.add_parser("preflight")
    check.add_argument("--device",type=Path,default=Path("/dev/video73"))
    check.add_argument("--mask-backend", choices=("cpu", "fpga"), default="fpga")
    driver = sub.add_parser("load-driver")
    driver.add_argument("--module",type=Path,default=ROOT/"driver"/"anlogic_pci.ko")
    args = parser.parse_args()
    if args.command == "load-driver":
        load_driver(args.module)
    else:
        preflight(args.device, args.mask_backend)
