"""Reanalyse recorded stereo inputs and audit identities in the resulting cases."""
import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import subprocess
import sys


def audit(source, result):
    originals = json.loads((source/"input"/"manifest.json").read_text("utf-8"))["frames"]
    case = json.loads((result/"case.json").read_text("utf-8"))
    statuses = Counter()
    detected = Counter()
    for old, new in zip(originals, case["pairs"], strict=True):
        for key in ("pair_id","timestamp_ns","eye_timestamp_ns","camera_frame_id","sha256"):
            if old[key] != new[key]:
                raise AssertionError(f"Pair {old['pair_id']}: {key} changed")
        with (result/new["file"]).open("rb") as f:
            if hashlib.file_digest(f,"sha256").hexdigest() != old["sha256"]:
                raise AssertionError(new["file"])
        statuses[new["measurement"]["status"]] += 1
        for eye in ("left","right"):
            detected.update(d["label"] for d in new["eyes"][eye])
    return dict(pairs=len(originals),states=statuses,detections=detected)


if __name__ == "__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("archive",type=Path)
    parser.add_argument("output",type=Path)
    parser.add_argument("samples",nargs="+")
    args=parser.parse_args()
    for name in args.samples:
        if Path(name).name!=name:
            parser.error("Pass sample folder names")
        source = args.archive/name
        case = args.output/name
        subprocess.run([sys.executable,str(Path(__file__).resolve().parents[1]/"station.py"),
                        "analyze","--input",str(source),"--output",str(case)],check=True)
        print(json.dumps({name:audit(source,case)}),flush=True)
