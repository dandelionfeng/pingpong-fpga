"""Stage offline CPython 3.13 and the exact inference environment for Windows."""
import argparse
import shutil
import sys
from pathlib import Path
from tempfile import TemporaryDirectory


def stage(base, packages, destination):
    if destination.exists():
        raise FileExistsError(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=destination.parent) as scratch:
        dest = Path(scratch)/"python"
        dest.mkdir()
        for item in ("python.exe","pythonw.exe","python3.dll","python313.dll","vcruntime140.dll",
                     "vcruntime140_1.dll","LICENSE.txt"):
            shutil.copy2(base/item,dest/item)
        shutil.copytree(base/"DLLs",dest/"DLLs")
        shutil.copytree(base/"Lib",dest/"Lib",ignore=shutil.ignore_patterns(
            "site-packages","__pycache__","test","tests","idlelib","ensurepip"))
        site = dest/"Lib"/"site-packages"
        site.mkdir()
        for name in ("numpy","numpy.libs","cv2","onnxruntime","flatbuffers","packaging","google"):
            shutil.copytree(packages/name,site/name,ignore=shutil.ignore_patterns("__pycache__"))
        for name in ("numpy","opencv_python","onnxruntime","flatbuffers","packaging","protobuf"):
            metadata, = packages.glob(name+"-*.dist-info")
            shutil.copytree(metadata,site/metadata.name)
        (dest/"python313._pth").write_text("DLLs\nLib\nLib/site-packages\n.\n../../v2\nimport site\n")
        dest.rename(destination)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("packages",type=Path)
    parser.add_argument("destination",type=Path)
    args = parser.parse_args()
    stage(Path(sys.base_prefix),args.packages,args.destination)
