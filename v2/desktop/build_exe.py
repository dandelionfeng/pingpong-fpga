"""构建发球测量系统 Optimized.exe（PyInstaller 单文件构建，产物输出至 v2/desktop/发球测量系统 Optimized.exe）。

运行方式：
    python v2/desktop/build_exe.py
"""

from __future__ import annotations

import hashlib
import shutil
import subprocess
import sys
from pathlib import Path

DESKTOP_DIR = Path(__file__).resolve().parent
ENTRY_SCRIPT = DESKTOP_DIR / "main.py"
EXE_NAME = "发球测量系统 Optimized"
OUTPUT_EXE = DESKTOP_DIR / f"{EXE_NAME}.exe"

EXCLUDED_MODULES = [
    "PySide6",
    "PyQt5",
    "PyQt6",
    "matplotlib",
    "pandas",
    "scipy",
    "numpy",
    "cv2",
    "torch",
    "ultralytics",
    "onnxruntime",
    "lxml",
    "openpyxl",
    "pdfminer",
    "pdfplumber",
    "pymupdf",
    "fitz",
    "reportlab",
    "cryptography",
    "docx",
    "pypdf",
    "pypdfium2",
]


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def build() -> Path:
    build_work = DESKTOP_DIR / "_pyinstaller_build"
    dist_dir = DESKTOP_DIR / "_pyinstaller_dist"
    spec_dir = DESKTOP_DIR / "_pyinstaller_spec"

    for d in (build_work, dist_dir, spec_dir):
        if d.exists():
            shutil.rmtree(d, ignore_errors=True)

    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onefile",
        "--name",
        EXE_NAME,
        "--paths",
        str(DESKTOP_DIR),
        "--distpath",
        str(dist_dir),
        "--workpath",
        str(build_work),
        "--specpath",
        str(spec_dir),
        "--hidden-import",
        "PIL._tkinter_finder",
        "--hidden-import",
        "serial.tools.list_ports",
    ]
    for mod in EXCLUDED_MODULES:
        cmd.extend(["--exclude-module", mod])
    cmd.append(str(ENTRY_SCRIPT))

    print("[build_exe] 执行:", " ".join(cmd), flush=True)
    subprocess.run(cmd, cwd=str(DESKTOP_DIR), check=True)

    built_exe = dist_dir / f"{EXE_NAME}.exe"
    if not built_exe.is_file():
        raise FileNotFoundError(f"PyInstaller 未生成预期可执行文件: {built_exe}")

    shutil.copy2(built_exe, OUTPUT_EXE)
    for d in (build_work, dist_dir, spec_dir):
        shutil.rmtree(d, ignore_errors=True)

    digest = sha256_file(OUTPUT_EXE)
    size_mb = OUTPUT_EXE.stat().st_size / (1024 * 1024)
    print(f"[build_exe] 构建完成: {OUTPUT_EXE} ({size_mb:.2f} MB, SHA-256={digest})", flush=True)
    return OUTPUT_EXE


if __name__ == "__main__":
    build()
