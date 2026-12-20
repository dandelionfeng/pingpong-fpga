"""Assemble a local board installation, including its CPython 3.11 dependencies."""
import argparse
import hashlib
import json
from pathlib import Path
import stat
import tempfile
from zipfile import ZipFile, ZipInfo, ZIP_DEFLATED

ROOT = Path(__file__).resolve().parents[1]


def pack(output, wheels, driver):
    sources = ["station.py","detection.py","inputs.py","movement.py","measure.py","pixel_release.py",
               "version.json","release.json","calibration.json","verify.py","models/joint.rknn",
               "board_setup.py","model_tools/j4_sample.py","native/capture","native/infer.so","fpga/__init__.py",
               "fpga/motion.py","fpga/native/libfpga_motion.so"]
    profile = json.loads((ROOT/"version.json").read_text())
    with (ROOT/"models/joint.rknn").open("rb") as f:
        if hashlib.file_digest(f,"sha256").hexdigest() != profile["models_sha256"]["rknn"]:
            raise ValueError("INT8 identity mismatch")
    output.parent.mkdir(exist_ok=True, parents=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as temp:
        result = Path(temp)/"board.zip"
        hashes = {}
        with ZipFile(result, "w", compression=ZIP_DEFLATED, compresslevel=4) as archive:
            def put(name, data, mode=0o644):
                if name in hashes or name.startswith("/") or ".." in Path(name).parts:
                    raise ValueError(name)
                info = ZipInfo(name)
                info.create_system = 3
                info.external_attr = (stat.S_IFREG|mode)<<16
                info.compress_type = ZIP_DEFLATED
                archive.writestr(info,data)
                hashes[name] = hashlib.sha256(data).hexdigest()
            for name in sources:
                put(name,(ROOT/name).read_bytes(),0o755 if name=="native/capture" else 0o644)
            put("driver/anlogic_pci.ko",driver.read_bytes())
            for pattern in ("numpy-*-cp311-*-*aarch64.whl","opencv_python_headless-*-*aarch64.whl"):
                wheel, = wheels.glob(pattern)
                with ZipFile(wheel) as dependency:
                    for name in dependency.namelist():
                        if not name.endswith("/"):
                            put("vendor/"+name,dependency.read(name))
            put("payload.json",json.dumps(dict(version=profile["version"],files=hashes),indent=2).encode())
        with ZipFile(result) as archive:
            bad = archive.testzip()
            if bad:
                raise IOError(bad)
        result.replace(output)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("output",type=Path)
    parser.add_argument("--wheels",required=True,type=Path)
    parser.add_argument("--driver",required=True,type=Path)
    args = parser.parse_args()
    pack(args.output,args.wheels,args.driver)
