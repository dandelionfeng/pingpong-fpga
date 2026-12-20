"""Install the tested station files next to the Windows desktop executable."""
import argparse
import filecmp
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def install(dest, adb):
    for name in ("station.py","measure.py","legacy.py","movement.py","inputs.py","detection.py",
                 "version.json","calibration.json","release.json","models/joint.onnx","models/joint.rknn",
                 "models/joint.calibration.json"):
        target = dest/"v2"/name
        target.parent.mkdir(exist_ok=True,parents=True)
        shutil.copy2(ROOT/name,target)
    shutil.copy2(ROOT/"release.json", dest/"release.json")
    tools = dest/"platform-tools"
    tools.mkdir(exist_ok=True)
    for name in ("adb.exe","AdbWinApi.dll","AdbWinUsbApi.dll","NOTICE.txt"):
        target = tools/name
        if not target.is_file() or not filecmp.cmp(adb/name,target,shallow=False):
            shutil.copy2(adb/name,target)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("dest",type=Path)
    parser.add_argument("--adb",type=Path,required=True)
    args = parser.parse_args()
    install(args.dest,args.adb)
