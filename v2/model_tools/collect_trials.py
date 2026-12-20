"""Audit board-side benchmark cases and export timing and identity evidence."""
import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
from zipfile import ZipFile, ZIP_DEFLATED


def digest(data):
    return hashlib.sha256(data).hexdigest()


def collect(manifest, directories, archive):
    inputs = json.loads(manifest.read_bytes())["frames"]
    results = []
    signatures = {}
    with ZipFile(archive, "x", compression=ZIP_DEFLATED) as out:
        for directory in directories:
            runs = json.loads((directory / "runs.json").read_bytes())
            out.write(directory / "runs.json", directory.name + "/runs.json")
            for run in runs:
                tag = run["tag"]
                base = directory / tag
                case = json.loads((base / "case.json").read_bytes())
                timing = json.loads((directory / (tag + ".json")).read_bytes())
                assert digest((base / "case.json").read_bytes()) == timing["case_json_sha256"]
                states = Counter()
                labels = Counter()
                invalid_files = []
                mismatch = Counter()
                for source, pair in zip(inputs, case["pairs"], strict=True):
                    for field in ("pair_id", "timestamp_ns", "eye_timestamp_ns", "sha256"):
                        assert source[field] == pair[field], (tag, field)
                    if digest((base / pair["file"]).read_bytes()) != source["sha256"]:
                        invalid_files.append(pair["file"])
                    for eye, mask in pair["motion"].items():
                        if digest((base / mask["file"]).read_bytes()) != mask["sha256"]:
                            invalid_files.append(mask["file"])
                    states[pair["measurement"]["status"]] += 1
                    for eye in ("left", "right"):
                        labels.update(box["label"] for box in pair["eyes"][eye])
                    for field in ("eyes", "motion", "localized", "measurement", "reference_id"):
                        key = (pair["pair_id"], field)
                        value = pair[field]
                        if signatures.setdefault(key, value) != value:
                            mismatch[field] += 1
                results.append(dict(series=directory.name, tag=tag, states=states, labels=labels,
                                    pairs=len(inputs), file_errors=invalid_files,
                                    pairs_different_from_first=mismatch, model=case["model_sha256"]))
                for file in (base / "case.json", directory / (tag + ".json"), directory / (tag + ".log")):
                    out.write(file, str(Path(directory.name) / file.relative_to(directory)))
        out.writestr("audit.json", json.dumps(results, indent=2))
        out.writestr("manifest.sha256", digest(manifest.read_bytes()))
    print(json.dumps(results))
    if any(r["file_errors"] or r["pairs_different_from_first"] for r in results):
        raise SystemExit(2)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("manifest", type=Path)
    parser.add_argument("archive", type=Path)
    parser.add_argument("directories", type=Path, nargs="+")
    args = parser.parse_args()
    collect(args.manifest, args.directories, args.archive)
