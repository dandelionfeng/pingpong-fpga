"""发球测量系统 v2 Windows 桌面工作台测试套件（仅使用真实公开接口，无伪造推理与假报表）。"""

from __future__ import annotations

import hashlib
import io
import json
import subprocess
import sys
import tempfile
import tkinter as tk
import unittest
import zipfile
from pathlib import Path

from PIL import Image

DESKTOP_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = DESKTOP_DIR.parent.parent
if str(DESKTOP_DIR) not in sys.path:
    sys.path.insert(0, str(DESKTOP_DIR))

from core.board_ops import (
    J3SerialController,
    J4AdbController,
    validate_board_path,
    validate_case_name,
    validate_device_path,
    validate_exposure,
    verify_board_zip,
)
from core.config import (
    DEFAULT_BOARD_ROOT,
    DEFAULT_RESULT_ROOT,
    load_v2_config,
)
from core.legacy_bridge import load_legacy_case
from core.schema import compute_file_sha256, load_case_file, validate_case_dir
from core.station_runner import (
    build_analyze_command,
    build_board_capture_command,
    build_board_preflight_command,
    estimate_capture_timeout_s,
    normalize_exposure,
    resolve_default_model,
    run_station_analyze,
)
import main as desktop_main
from ui.workbench import StereoWorkbenchApp


def _write_png_bytes(width: int, height: int, color: tuple[int, int, int]) -> bytes:
    im = Image.new("RGB", (width, height), color)
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def _create_valid_case_dir(case_dir: Path) -> Path:
    """按 v2/station.py 真实输出格式构造测试用 case.json（含行 sha256 与 motion.*.sha256）。"""
    (case_dir / "images").mkdir(parents=True, exist_ok=True)
    (case_dir / "masks").mkdir(parents=True, exist_ok=True)

    pairs = []
    statuses = ["invalid", "observed", "predicted", "observed"]
    for idx, st in enumerate(statuses):
        img_rel = f"images/{idx:08d}.png"
        img_bytes = _write_png_bytes(64, 18, (20 + idx * 10, 40, 60))
        (case_dir / img_rel).write_bytes(img_bytes)
        img_sha = hashlib.sha256(img_bytes).hexdigest()

        motion = {}
        if idx > 0:
            for eye in ("left", "right"):
                m_rel = f"masks/{idx:08d}-{eye}.png"
                m_bytes = _write_png_bytes(32, 18, (255 if eye == "left" else 128, 0, 0))
                (case_dir / m_rel).write_bytes(m_bytes)
                motion[eye] = {
                    "file": m_rel,
                    "reference_id": idx - 1,
                    "sha256": hashlib.sha256(m_bytes).hexdigest(),
                    "pixels": 12,
                }

        eyes = {
            "left": [{"label": "ball", "confidence": 0.92, "xyxy": [10.0, 4.0, 18.0, 12.0]}] if st != "invalid" else [],
            "right": [{"label": "ball", "confidence": 0.90, "xyxy": [8.0, 4.0, 16.0, 12.0]}] if st == "observed" else [],
        }
        meas = {
            "status": st,
            "xyz_m": [0.45, 0.70 - idx * 0.1, 0.22] if st != "invalid" else None,
            "velocity_mps": [0.1, -3.5, 0.4] if st != "invalid" else None,
            "speed_mps": 3.52 if st != "invalid" else None,
        }
        pairs.append(
            {
                "pair_id": idx,
                "timestamp_ns": 1764259200_000_000_000 + idx * 8_333_333,
                "eye_timestamp_ns": [1764259200_000_000_000 + idx * 8_333_333] * 2,
                "reference_id": None if idx == 0 else idx - 1,
                "file": img_rel,
                "sha256": img_sha,
                "eyes": eyes,
                "localized": eyes,
                "motion": motion,
                "measurement": meas,
            }
        )

    case_doc = {
        "version": "2.0.0-dev.1",
        "backend": "onnx",
        "model_sha256": "8dc84110bcbc0b62a330acb611d100f246a4d94af99db4471a61b1e91b6c0e81",
        "calibration_sha256": "3eb86f0c061a71c7f365d8668ab70ebac3c922a291a1ef2e511c7e679fdfdc51",
        "eye_order": ["left", "right"],
        "pairs": pairs,
    }
    (case_dir / "case.json").write_text(json.dumps(case_doc, ensure_ascii=False, indent=2), encoding="utf-8")
    return case_dir


def _create_codex_board_zip(zip_path: Path, rknn_bytes: bytes | None = None, tamper: str | None = None) -> Path:
    """按 Codex board.zip 结构生成测试用归档（含 payload.json 逐文件哈希与所有必需依赖）。"""
    if rknn_bytes is None:
        real_rknn = REPO_ROOT / "v2" / "models" / "joint.rknn"
        rknn_bytes = real_rknn.read_bytes() if real_rknn.is_file() else b"dummy-rknn"

    members: dict[str, bytes] = {
        "station.py": b"print('station')\n",
        "verify.py": b"print('PAYLOAD_VERIFIED 6')\n",
        "models/joint.rknn": rknn_bytes,
        "native/capture": b"\x7fELFcapture",
        "native/infer.so": b"\x7fELFinfer",
        "fpga/motion.py": b"class FpgaMotion: pass\n",
        "fpga/native/libfpga_motion.so": b"TEST_LIBRARY",
    }
    payload = {
        "version": "2.0.0-dev.1",
        "files": {name: hashlib.sha256(data).hexdigest() for name, data in members.items()},
    }
    if tamper == "hash_mismatch":
        members["native/infer.so"] = b"TAMPERED"
    elif tamper == "missing_capture":
        del members["native/capture"]
    elif tamper == "missing_fpga":
        del members["fpga/motion.py"]
        del members["fpga/native/libfpga_motion.so"]
        del payload["files"]["fpga/motion.py"]
        del payload["files"]["fpga/native/libfpga_motion.so"]
    elif tamper == "nested_station":
        members["nested/station.py"] = members.pop("station.py")
        payload["files"]["nested/station.py"] = payload["files"].pop("station.py")

    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in members.items():
            zf.writestr(name, data)
        if tamper != "missing_payload":
            zf.writestr("payload.json", json.dumps(payload, indent=2).encode("utf-8"))
    return zip_path


class FakeEchoSerial:
    """模拟带有完整命令回显的 J3 串口。"""

    def __init__(self, responses_builder):
        self._builder = responses_builder
        self._lines: list[bytes] = []
        self.written: list[str] = []

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def write(self, data: bytes) -> int:
        text = data.decode("utf-8")
        self.written.append(text)
        self._lines = [ln.encode("utf-8") for ln in self._builder(text)]
        return len(data)

    def flush(self) -> None:
        pass

    def readline(self) -> bytes:
        if not self._lines:
            return b""
        return self._lines.pop(0)


class DesktopWorkbenchTests(unittest.TestCase):
    def test_v2_config_reads_only_v2_files_and_isolated_board_dirs(self) -> None:
        cfg = load_v2_config(REPO_ROOT)
        self.assertEqual(cfg.version_json_path, REPO_ROOT / "v2" / "version.json")
        self.assertEqual(cfg.calibration_path, REPO_ROOT / "v2" / "calibration.json")
        self.assertTrue(cfg.version_json_exists)
        self.assertTrue(cfg.version_json_hash_ok)
        self.assertTrue(cfg.calibration_hash_ok)
        self.assertEqual(cfg.board_root, DEFAULT_BOARD_ROOT)
        self.assertEqual(cfg.result_root, DEFAULT_RESULT_ROOT)
        self.assertEqual(cfg.default_camera, "/dev/video73")
        self.assertEqual(cfg.default_record_seconds, 30)

    def test_shell_injection_and_legacy_board_dir_protection(self) -> None:
        self.assertEqual(validate_board_path("/userdata/pingpong-v2"), "/userdata/pingpong-v2")
        self.assertEqual(
            validate_board_path("/userdata/pingpong-v2-results/case_01"),
            "/userdata/pingpong-v2-results/case_01",
        )
        # 禁止修改旧板端目录
        for legacy_dir in (
            "/userdata/pingpong-quick-field-3092-20261030",
            "/root/pingpong-quick-field-3092-results",
            "/etc",
            "/userdata/other",
        ):
            with self.assertRaises(ValueError):
                validate_board_path(legacy_dir)

        # 禁止 shell 注入
        for bad in (
            "/userdata/pingpong-v2; rm -rf /",
            "/userdata/pingpong-v2/$(id)",
            "/userdata/pingpong-v2/../pingpong-quick-field-3092-20261030",
            "/userdata/pingpong-v2`whoami`",
        ):
            with self.assertRaises(ValueError):
                validate_board_path(bad)

        with self.assertRaises(ValueError):
            validate_device_path("/dev/video73; reboot")
        with self.assertRaises(ValueError):
            validate_case_name("case$(id)")
        with self.assertRaises(ValueError):
            validate_case_name("../escape")

    def test_board_zip_strict_payload_verification(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            good_zip = _create_codex_board_zip(root / "board.zip")
            rep = verify_board_zip(good_zip, app_root=REPO_ROOT)
            self.assertTrue(rep.valid, rep.errors)
            self.assertTrue(rep.station_at_root)
            self.assertTrue(rep.verify_py_at_root)
            self.assertTrue(rep.payload_json_at_root)
            self.assertTrue(rep.has_rknn_model)
            self.assertTrue(rep.has_native_capture)
            self.assertTrue(rep.has_native_infer)
            self.assertGreaterEqual(len(rep.fpga_dependencies), 1)
            self.assertEqual(rep.verified_payload_files, rep.payload_file_count)

            for bad_case in ("hash_mismatch", "missing_capture", "missing_fpga", "nested_station", "missing_payload"):
                bad_zip = _create_codex_board_zip(root / f"bad_{bad_case}.zip", tamper=bad_case)
                bad_rep = verify_board_zip(bad_zip, app_root=REPO_ROOT)
                self.assertFalse(bad_rep.valid, f"预期 {bad_case} 校验失败")
                self.assertTrue(len(bad_rep.errors) > 0)

    def test_station_cli_contract_and_error_propagation(self) -> None:
        self.assertEqual(resolve_default_model("onnx", REPO_ROOT), REPO_ROOT / "v2" / "models" / "joint.onnx")
        self.assertEqual(resolve_default_model("rknn", REPO_ROOT), REPO_ROOT / "v2" / "models" / "joint.rknn")

        cmd = build_analyze_command(
            input_path="in.mp4",
            output_dir="out_case",
            backend="onnx",
            model_path="v2/models/joint.onnx",
            app_root=REPO_ROOT,
        )
        self.assertIn("analyze", cmd)
        self.assertIn("--input", cmd)
        self.assertIn("--output", cmd)
        self.assertIn("--backend", cmd)
        self.assertIn("onnx", cmd)
        self.assertIn("--model", cmd)

        cap_cmd = build_board_capture_command(
            device="/dev/video73",
            seconds=30,
            output_dir="/userdata/pingpong-v2-results/case_01",
        )
        self.assertIn("station.py capture --device /dev/video73 --seconds 30 --output /userdata/pingpong-v2-results/case_01", cap_cmd)
        fast_cmd = build_board_capture_command(output_dir="/userdata/pingpong-v2-results/test", fast=True)
        self.assertIn("--mask-backend fpga --stereo-mode dual-core --pipeline --performance", fast_cmd)
        self.assertIn("--timing-json /userdata/pingpong-v2-results/test/timing.json", fast_cmd)

        # 缺失 station.py 时必须如实报错（禁止内置替代推理）
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            in_file = root / "in.png"
            in_file.write_bytes(_write_png_bytes(16, 16, (0, 0, 0)))
            with self.assertRaises(FileNotFoundError):
                run_station_analyze(
                    input_path=in_file,
                    output_dir=root / "out_new",
                    backend="onnx",
                    app_root=REPO_ROOT,
                    station_script=root / "nonexistent_station.py",
                )

            # station.py 返回非零错误码时如实抛出 RuntimeError
            failing_station = root / "fail_station.py"
            failing_station.write_text("import sys; print('boom', file=sys.stderr); sys.exit(2)\n", encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "boom"):
                run_station_analyze(
                    input_path=in_file,
                    output_dir=root / "out_fail",
                    backend="onnx",
                    app_root=REPO_ROOT,
                    python_exe=sys.executable,
                    station_script=failing_station,
                )

    def test_case_validation_checks_row_sha256_and_motion_sha256(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cdir = _create_valid_case_dir(Path(td) / "case_ok")
            rep = validate_case_dir(cdir, strict_files=True, require_row_sha256=True)
            self.assertTrue(rep.valid, rep.schema_errors + rep.missing_files + rep.sha256_mismatches)
            self.assertEqual(rep.total_pairs, 4)
            self.assertEqual(rep.observed_pairs, 2)
            self.assertEqual(rep.predicted_pairs, 1)
            self.assertEqual(rep.invalid_pairs, 1)
            self.assertEqual(rep.verified_frame_files, 4)
            self.assertEqual(rep.verified_motion_files, 6)

            # 篡改 motion.left 文件应触发 motion.*.sha256 校验失败
            mask_path = cdir / "masks" / "00000001-left.png"
            mask_path.write_bytes(mask_path.read_bytes() + b"corrupt")
            bad_rep = validate_case_dir(cdir, strict_files=True, require_row_sha256=True)
            self.assertFalse(bad_rep.valid)
            self.assertTrue(any("motion.left" in m for m in bad_rep.sha256_mismatches))

    def test_j4_deploy_verifies_remote_zip_hash_chmod_and_verify_py(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bzip = _create_codex_board_zip(root / "board.zip")
            local_sha = compute_file_sha256(bzip)
            recorded_cmds: list[list[str]] = []

            def fake_runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
                recorded_cmds.append(cmd)
                joined = " ".join(cmd)
                if "sha256sum" in joined:
                    return subprocess.CompletedProcess(cmd, 0, stdout=f"{local_sha}  /userdata/pingpong-v2/board.zip\n", stderr="")
                if "verify.py" in joined:
                    return subprocess.CompletedProcess(cmd, 0, stdout="PAYLOAD_VERIFIED 7\n", stderr="")
                if "CAMERA_OK" in joined:
                    return subprocess.CompletedProcess(cmd, 0, stdout="CAMERA_OK\n", stderr="")
                return subprocess.CompletedProcess(cmd, 0, stdout="ok\n", stderr="")

            ctrl = J4AdbController(runner=fake_runner)
            res = ctrl.deploy_board_zip(bzip, board_dir="/userdata/pingpong-v2", app_root=REPO_ROOT)
            self.assertTrue(res["success"], res)
            all_shell = "\n".join(" ".join(c) for c in recorded_cmds)
            self.assertIn("sha256sum", all_shell)
            self.assertRegex(all_shell, r"chmod \+x -- /userdata/pingpong-v2\.releases/[a-f0-9]+/native/capture")
            self.assertIn("os.replace", all_shell)
            self.assertIn("verify.py", all_shell)

            # 远端 zip 哈希不一致时必须中止部署
            def bad_sha_runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
                if "sha256sum" in " ".join(cmd):
                    return subprocess.CompletedProcess(cmd, 0, stdout="0" * 64 + "  board.zip\n", stderr="")
                return subprocess.CompletedProcess(cmd, 0, stdout="ok\n", stderr="")

            bad_res = J4AdbController(runner=bad_sha_runner).deploy_board_zip(
                bzip, board_dir="/userdata/pingpong-v2", app_root=REPO_ROOT
            )
            self.assertFalse(bad_res["success"])
            self.assertEqual(bad_res["stage"], "remote_zip_sha256")

    def test_j4_pull_verifies_remote_case_sha_and_publishes_atomically_without_overwrite(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            remote_mock = _create_valid_case_dir(root / "remote_src" / "serve_01")
            remote_sha = compute_file_sha256(remote_mock / "case.json")
            local_cases = root / "local_cases"
            local_cases.mkdir()

            # 预先存在同名目录 rk_serve_01，验证取回不会覆盖旧数据
            existing = local_cases / "rk_serve_01"
            existing.mkdir()
            (existing / "sentinel.txt").write_text("keep_old_data", encoding="utf-8")

            def fake_adb(cmd: list[str]) -> subprocess.CompletedProcess[str]:
                if cmd[1] == "shell" and "sha256sum" in cmd[2]:
                    return subprocess.CompletedProcess(cmd, 0, stdout=f"{remote_sha}  case.json\n", stderr="")
                if cmd[1] == "pull":
                    dest = Path(cmd[3])
                    import shutil

                    shutil.copytree(remote_mock, dest / "serve_01")
                    return subprocess.CompletedProcess(cmd, 0, stdout="pulled\n", stderr="")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            ctrl = J4AdbController(runner=fake_adb)
            res = ctrl.pull_and_verify_case(
                remote_case_dir="/userdata/pingpong-v2-results/serve_01",
                local_parent_dir=local_cases,
            )
            self.assertTrue(res["success"], res)
            published = Path(res["local_case_dir"])
            self.assertTrue((published / "case.json").is_file())
            self.assertNotEqual(published, existing)
            self.assertEqual((existing / "sentinel.txt").read_text(encoding="utf-8"), "keep_old_data")
            # staging 临时目录应已清理
            self.assertFalse(any(p.name.startswith(".staging_") for p in local_cases.iterdir()))

            # 远端 case.json 哈希不匹配时拒绝发布
            def mismatch_adb(cmd: list[str]) -> subprocess.CompletedProcess[str]:
                if cmd[1] == "shell" and "sha256sum" in cmd[2]:
                    return subprocess.CompletedProcess(cmd, 0, stdout="f" * 64 + "  case.json\n", stderr="")
                return fake_adb(cmd)

            bad = J4AdbController(runner=mismatch_adb).pull_and_verify_case(
                remote_case_dir="/userdata/pingpong-v2-results/serve_01",
                local_parent_dir=local_cases,
            )
            self.assertFalse(bad["success"])
            self.assertEqual(bad["stage"], "verify_pulled_case")

    def test_j3_serial_echo_immunity_and_real_success(self) -> None:
        # 场景 1：仅回显命令，未真正输出 RECORDING_SAVED 与退出码 -> 必须判定失败
        def only_echo(sent: str) -> list[str]:
            return [sent.strip(), "root@rk3576:~# "]

        ser_echo_only = J3SerialController(serial_factory=lambda **_: FakeEchoSerial(only_echo))
        res_echo = ser_echo_only.run_capture(
            port="COM9",
            case_name="cap_test",
            seconds=1,
            timeout_s=2.0,
        )
        self.assertFalse(res_echo["success"])

        # 场景 2：先回显命令，再真实输出 RECORDING_SAVED 与 printf 渲染的退出码 =0 -> 判定成功
        def real_run(sent: str) -> list[str]:
            import re

            m = re.search(r"printf '%s%s=%d\\n'\s+'?(__V2CAP_[0-9A-F]+)'?\s+'?([0-9A-F]+_RC__)'?", sent)
            assert m is not None, f"未能解析 printf 令牌: {sent}"
            token = m.group(1) + m.group(2)
            return [
                sent.strip(),
                "RECORDING_SAVED /userdata/pingpong-v2-results/cap_ok",
                f"{token}=0",
            ]

        ser_ok = J3SerialController(serial_factory=lambda **_: FakeEchoSerial(real_run))
        res_ok = ser_ok.run_capture(port="COM9", case_name="cap_ok", seconds=1, timeout_s=2.0)
        self.assertTrue(res_ok["success"], res_ok)
        self.assertEqual(res_ok["exit_code"], 0)
        self.assertTrue(res_ok["recording_saved_marker"])

        # 场景 3：板端退出码非 0 时即使有日志也不能判成功
        def fail_run(sent: str) -> list[str]:
            import re

            m = re.search(r"printf '%s%s=%d\\n'\s+'?(__V2CAP_[0-9A-F]+)'?\s+'?([0-9A-F]+_RC__)'?", sent)
            assert m is not None
            token = m.group(1) + m.group(2)
            return [sent.strip(), "ValueError: camera open failed", f"{token}=1"]

        ser_fail = J3SerialController(serial_factory=lambda **_: FakeEchoSerial(fail_run))
        res_fail = ser_fail.run_capture(port="COM9", case_name="cap_fail", seconds=1, timeout_s=2.0)
        self.assertFalse(res_fail["success"])
        self.assertEqual(res_fail["exit_code"], 1)

    def test_legacy_bridge_calls_v2_legacy_py_and_preserves_frame_status(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fake_root = Path(td)
            (fake_root / "v2").mkdir()
            (fake_root / "v2" / "legacy.py").write_text(
                "import json\n"
                "def load_legacy(path):\n"
                "    return {\n"
                "        'version': 'legacy-1.2.1',\n"
                "        'pairs': [\n"
                "            {'pair_id': 1, 'timestamp_ns': 1000, 'eyes': {'left': [], 'right': []}, 'measurement': {'status': 'observed', 'xyz_m': [0.1, 0.2, 0.3]}, 'file': 'a.jpg'},\n"
                "            {'pair_id': 2, 'timestamp_ns': 2000, 'eyes': {'left': [], 'right': []}, 'measurement': {'status': 'predicted', 'xyz_m': [0.2, 0.3, 0.4]}, 'file': 'b.jpg'},\n"
                "            {'pair_id': 3, 'timestamp_ns': 3000, 'eyes': {'left': [], 'right': []}, 'measurement': {'status': 'invalid'}, 'file': 'c.jpg'},\n"
                "        ]\n"
                "    }\n",
                encoding="utf-8",
            )
            loaded = load_legacy_case(fake_root / "any_legacy", app_root=fake_root)
            statuses = [p["measurement"]["status"] for p in loaded["pairs"]]
            self.assertEqual(statuses, ["observed", "predicted", "invalid"])
            self.assertEqual(loaded["_summary"]["observed_pairs"], 1)
            self.assertEqual(loaded["_summary"]["predicted_pairs"], 1)
            self.assertEqual(loaded["_summary"]["invalid_pairs"], 1)

    def test_gui_workbench_and_self_test_public_interface(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cdir = _create_valid_case_dir(Path(td) / "gui_case")
            report_path = Path(td) / "self_test_report.json"

            # 测试 --self-test 公开接口
            res = desktop_main.run_self_test(app_root=REPO_ROOT, report_path=report_path)
            self.assertTrue(report_path.is_file())
            self.assertIn("four_dim_validation", res)
            for dim in ("pc_validation", "model_validation", "hardware_validation", "physical_precision_validation"):
                self.assertIn(dim, res["four_dim_validation"])

            # 测试真实 Tkinter UI 加载 case.json、切帧、切换眼别与绘制轨迹
            tk_root = tk.Tk()
            tk_root.withdraw()
            try:
                app = StereoWorkbenchApp(tk_root, app_root=REPO_ROOT)
                app.load_case_data(load_case_file(cdir))
                tk_root.update_idletasks()
                self.assertEqual(len(app.pair_tree.get_children()), 4)
                app.jump_first_observed()
                self.assertEqual(app.current_index, 1)
                app.view_mode_var.set("left")
                app._render_current_frame()
                app.view_mode_var.set("right")
                app._render_current_frame()
                app.jump_peak_speed()
                app._render_trajectory_plots()
                app.on_close()
            finally:
                try:
                    tk_root.destroy()
                except Exception:
                    pass

    def test_built_exe_cli_self_test_and_verifiers(self) -> None:
        exe_path = DESKTOP_DIR / "发球测量系统 Optimized.exe"
        if not exe_path.is_file():
            self.skipTest("发球测量系统.exe 尚未构建")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            report_file = root / "report.json"
            proc = subprocess.run(
                [str(exe_path), "--self-test", "--root", str(REPO_ROOT), "--report", str(report_file)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                shell=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
            rep = json.loads(report_file.read_text(encoding="utf-8"))
            self.assertTrue(rep["pc_ready"])
            self.assertTrue(rep["four_dim_validation"]["pc_validation"]["frozen_executable"])

            cdir = _create_valid_case_dir(root / "exe_case")
            p_case = subprocess.run(
                [str(exe_path), "--verify-case", str(cdir)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                shell=False,
            )
            self.assertEqual(p_case.returncode, 0, p_case.stderr or p_case.stdout)

            bzip = _create_codex_board_zip(root / "board.zip")
            p_zip = subprocess.run(
                [str(exe_path), "--verify-board-zip", str(bzip), "--root", str(REPO_ROOT)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                shell=False,
            )
            self.assertEqual(p_zip.returncode, 0, p_zip.stderr or p_zip.stdout)

    def test_exposure_validation_supports_keep_auto_and_positive_int(self) -> None:
        self.assertEqual(normalize_exposure("auto"), "auto")
        self.assertEqual(normalize_exposure("AUTO"), "auto")
        self.assertEqual(normalize_exposure("keep"), "keep")
        self.assertEqual(normalize_exposure(" Keep "), "keep")
        self.assertEqual(normalize_exposure("150"), "150")
        self.assertEqual(normalize_exposure(2500), "2500")
        self.assertEqual(normalize_exposure("00120"), "120")
        self.assertEqual(validate_exposure("2147483647"), "2147483647")

        for bad in ("", "   ", "0", "-5", "12.5", "manual", "keep; id", "2147483648", True, False):
            with self.assertRaises(ValueError, msg=f"预期非法曝光被拒绝: {bad!r}"):
                validate_exposure(bad)  # type: ignore[arg-type]

        cmd_keep = build_board_capture_command(
            device="/dev/video73",
            seconds=10,
            output_dir="/userdata/pingpong-v2-results/exp_keep",
            exposure="keep",
        )
        self.assertIn("--exposure keep", cmd_keep)

        cmd_num = build_board_capture_command(
            device="/dev/video73",
            seconds=10,
            output_dir="/userdata/pingpong-v2-results/exp_num",
            exposure="320",
        )
        self.assertIn("--exposure 320", cmd_num)

        with self.assertRaises(ValueError):
            build_board_capture_command(
                device="/dev/video73",
                seconds=10,
                output_dir="/userdata/pingpong-v2-results/exp_bad",
                exposure="0",
            )

    def test_capture_timeout_budget_and_no_blind_retry_j4_and_j3(self) -> None:
        # 30s 录制 + 录后串行分析预算必须远超旧版 120s / seconds+30
        self.assertGreater(estimate_capture_timeout_s(30), 120.0)
        self.assertGreater(estimate_capture_timeout_s(30), 60.0)
        self.assertGreaterEqual(estimate_capture_timeout_s(1), 300.0)

        # J4 ADB：正常完成 + 显式回执 + 默认长时限
        def ok_adb(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            import re

            shell_arg = cmd[-1]
            m = re.search(r"(__V2ADB_[0-9A-F]+_RC__=)", shell_arg)
            assert m is not None, f"缺少 ADB 回执令牌: {shell_arg}"
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=f"RECORDING_SAVED /userdata/pingpong-v2-results/adb_ok\n{m.group(1)}0\n",
                stderr="",
            )

        ctrl_ok = J4AdbController(runner=ok_adb)
        res_ok = ctrl_ok.run_adb_capture(case_name="adb_ok", seconds=30, exposure="keep")
        self.assertTrue(res_ok["success"], res_ok)
        self.assertEqual(res_ok["status"], "ok")
        self.assertEqual(res_ok["exposure"], "keep")
        self.assertEqual(res_ok["timeout_s"], estimate_capture_timeout_s(30))
        self.assertEqual(ctrl_ok.last_timeout_s, estimate_capture_timeout_s(30))
        self.assertFalse(res_ok["timed_out"])

        # J4 ADB：即使 adb 返回 0，只要远端回执非 0 或缺少 RECORDING_SAVED 必须判失败并保留恢复目录
        def masked_rc_adb(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            import re

            m = re.search(r"(__V2ADB_[0-9A-F]+_RC__=)", cmd[-1])
            assert m is not None
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=f"{m.group(1)}5\n",
                stderr="CAPTURE_RECOVERY /userdata/pingpong-v2-results/adb_fail-capture-xyz/case\n",
            )

        res_masked = J4AdbController(runner=masked_rc_adb).run_adb_capture(case_name="adb_fail", seconds=5)
        self.assertFalse(res_masked["success"])
        self.assertEqual(res_masked["status"], "failed")
        self.assertEqual(res_masked["returncode"], 5)
        self.assertIn("adb_fail-capture-xyz/case", res_masked["recovery_path"])

        # J4 ADB：超时必须返回可预期失败且阻止盲目重试同一任务
        adb_calls: list[list[str]] = []

        def timeout_adb(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            adb_calls.append(cmd)
            raise subprocess.TimeoutExpired(
                cmd=cmd,
                timeout=300.0,
                output=b"still analyzing...",
                stderr=b"CAPTURE_RECOVERY /userdata/pingpong-v2-results/adb_to-capture-1/case\n",
            )

        ctrl_to = J4AdbController(runner=timeout_adb)
        res_to = ctrl_to.run_adb_capture(case_name="adb_to", seconds=5)
        self.assertFalse(res_to["success"])
        self.assertTrue(res_to["timed_out"])
        self.assertEqual(res_to["status"], "timeout")
        self.assertTrue(res_to["remote_still_running_possible"])
        self.assertIn("adb_to-capture-1/case", res_to["recovery_path"])
        self.assertEqual(len(adb_calls), 1)

        # 立即盲重试同一记录名：必须直接阻止，不再向板端下发第二条命令
        res_retry = ctrl_to.run_adb_capture(case_name="adb_to", seconds=5)
        self.assertFalse(res_retry["success"])
        self.assertTrue(res_retry["retry_blocked"])
        self.assertEqual(res_retry["status"], "blocked_unconfirmed_inflight")
        self.assertEqual(len(adb_calls), 1)

        # J3 串口：默认超时使用自动分析预算，超时后阻止同一记录名盲重试
        open_count = [0]

        def serial_factory_timeout(**_kw):
            open_count[0] += 1
            return FakeEchoSerial(lambda sent: [sent.strip()])

        j3_to = J3SerialController(serial_factory=serial_factory_timeout)
        res_j3_to = j3_to.run_capture(port="COM9", case_name="j3_to", seconds=1, exposure="keep", timeout_s=0.15)
        self.assertFalse(res_j3_to["success"])
        self.assertTrue(res_j3_to["timed_out"])
        self.assertEqual(res_j3_to["status"], "timeout")
        self.assertTrue(res_j3_to["remote_still_running_possible"])
        self.assertEqual(res_j3_to["exposure"], "keep")
        self.assertEqual(open_count[0], 1)

        res_j3_retry = j3_to.run_capture(port="COM9", case_name="j3_to", seconds=1, exposure="keep", timeout_s=0.15)
        self.assertFalse(res_j3_retry["success"])
        self.assertTrue(res_j3_retry["retry_blocked"])
        self.assertEqual(res_j3_retry["status"], "blocked_unconfirmed_inflight")
        self.assertEqual(open_count[0], 1)

        # J3 串口：未传 timeout_s 时自动应用长限时预算
        def j3_ok_builder(sent: str) -> list[str]:
            import re

            m = re.search(r"printf '%s%s=%d\\n'\s+'?(__V2CAP_[0-9A-F]+)'?\s+'?([0-9A-F]+_RC__)'?", sent)
            assert m is not None
            token = m.group(1) + m.group(2)
            return [sent.strip(), "RECORDING_SAVED /userdata/pingpong-v2-results/j3_auto", f"{token}=0"]

        j3_ok = J3SerialController(serial_factory=lambda **_: FakeEchoSerial(j3_ok_builder))
        res_j3_ok = j3_ok.run_capture(port="COM9", case_name="j3_auto", seconds=30, exposure="250")
        self.assertTrue(res_j3_ok["success"], res_j3_ok)
        self.assertEqual(res_j3_ok["timeout_s"], estimate_capture_timeout_s(30))
        self.assertEqual(res_j3_ok["exposure"], "250")

    def test_j4_deploy_informs_and_preserves_existing_real_dir(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bzip = _create_codex_board_zip(root / "board.zip")
            local_sha = compute_file_sha256(bzip)

            # 场景 1：默认策略 abort -> 发现真实目录即提前告知并中止，不推送也不修改原目录
            abort_cmds: list[list[str]] = []

            def real_dir_runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
                abort_cmds.append(cmd)
                joined = " ".join(cmd)
                if "TARGET_REAL_DIR" in joined:
                    return subprocess.CompletedProcess(cmd, 0, stdout="TARGET_REAL_DIR\n", stderr="")
                if "sha256sum" in joined:
                    return subprocess.CompletedProcess(cmd, 0, stdout=f"{local_sha}  board.zip\n", stderr="")
                if "verify.py" in joined:
                    return subprocess.CompletedProcess(cmd, 0, stdout="PAYLOAD_VERIFIED 7\n", stderr="")
                if "BACKUP_PRESERVED" in joined:
                    return subprocess.CompletedProcess(
                        cmd,
                        0,
                        stdout="BACKUP_PRESERVED /userdata/pingpong-v2.backups/20261128_150000_abcd1234\n",
                        stderr="",
                    )
                if "CAMERA_OK" in joined:
                    return subprocess.CompletedProcess(cmd, 0, stdout="CAMERA_OK\n", stderr="")
                return subprocess.CompletedProcess(cmd, 0, stdout="ok\n", stderr="")

            res_abort = J4AdbController(runner=real_dir_runner).deploy_board_zip(
                bzip, board_dir="/userdata/pingpong-v2", app_root=REPO_ROOT
            )
            self.assertFalse(res_abort["success"])
            self.assertEqual(res_abort["stage"], "target_real_dir_exists")
            self.assertTrue(res_abort["requires_confirmation"])
            self.assertTrue(res_abort["existing_dir_preserved"])
            self.assertIn("/userdata/pingpong-v2.backups/", res_abort["suggested_backup_dir"])
            self.assertEqual(len(abort_cmds), 1)
            self.assertFalse(any(c[1] == "push" for c in abort_cmds))

            # 场景 2：显式确认 backup -> 核验新包通过后将原真实目录迁移保留至 backups，并切换符号链接
            backup_cmds: list[list[str]] = []

            def real_dir_backup_runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
                backup_cmds.append(cmd)
                return real_dir_runner(cmd)

            res_backup = J4AdbController(runner=real_dir_backup_runner).deploy_board_zip(
                bzip,
                board_dir="/userdata/pingpong-v2",
                app_root=REPO_ROOT,
                existing_dir_policy="backup",
            )
            self.assertTrue(res_backup["success"], res_backup)
            self.assertTrue(res_backup["existing_dir_preserved"])
            self.assertIn("/userdata/pingpong-v2.backups/", str(res_backup["backup_dir"]))
            all_shell = "\n".join(" ".join(c) for c in backup_cmds)
            self.assertIn("os.rename(dst,bak)", all_shell)
            self.assertIn("os.replace(tmp,dst)", all_shell)
            self.assertNotIn("rm -rf", all_shell)

    def test_j4_replays_recording_with_fast_profile(self) -> None:
        output = "/userdata/pingpong-v2-results/replay_test"
        source = "/userdata/archive/full.json"

        def run_command(command):
            self.assertEqual(command[:4], ["adb", "-s", "board-1", "shell"])
            self.assertIn(f"station.py analyze --input {source} --output {output} --backend rknn", command[-1])
            self.assertIn("--mask-backend fpga --stereo-mode dual-core --pipeline --performance", command[-1])
            return subprocess.CompletedProcess(command, 0, stdout=f"RECORDING_SAVED {output}\n", stderr="")

        client = J4AdbController(runner=run_command)
        self.assertEqual(client.run_adb_replay(source, case_name="replay_test", adb_serial="board-1"), output)
        with self.assertRaises(ValueError):
            client.run_adb_replay(source + ";touch /tmp/unexpected")

    def test_j4_board_preflight_is_readonly_and_no_auto_flash_or_overwrite(self) -> None:
        self.assertEqual(
            build_board_preflight_command("/dev/video73"),
            "python3 board_setup.py preflight --device /dev/video73",
        )

        # 未部署目录时直接返回 not_deployed，不执行写操作或烧录
        missing_cmds: list[list[str]] = []

        def missing_runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            missing_cmds.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout="TARGET_MISSING\n", stderr="")

        res_missing = J4AdbController(runner=missing_runner).run_board_preflight()
        self.assertFalse(res_missing["success"])
        self.assertEqual(res_missing["status"], "not_deployed")
        self.assertFalse(res_missing["auto_flash"])
        self.assertFalse(res_missing["auto_overwrite"])
        self.assertEqual(len(missing_cmds), 1)

        # 已部署目录时仅执行只读检查与 board_setup.py preflight
        preflight_cmds: list[list[str]] = []

        def ok_preflight_runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            preflight_cmds.append(cmd)
            joined = " ".join(cmd)
            if "TARGET_SYMLINK" in joined:
                return subprocess.CompletedProcess(
                    cmd, 0, stdout="TARGET_SYMLINK\n/userdata/pingpong-v2.releases/abc\n", stderr=""
                )
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps(
                    {
                        "files": 1121,
                        "fpga": {"version": 1},
                        "npu_model_sha256": "5a6a6806",
                        "camera_node": "/dev/video73",
                        "test_input": "synthetic",
                        "camera_capture_tested": False,
                    }
                )
                + "\n",
                stderr="",
            )

        res_pf = J4AdbController(runner=ok_preflight_runner).run_board_preflight()
        self.assertTrue(res_pf["success"], res_pf)
        self.assertEqual(res_pf["status"], "ok")
        self.assertFalse(res_pf["auto_flash"])
        self.assertFalse(res_pf["auto_overwrite"])
        self.assertEqual(res_pf["preflight"]["files"], 1121)
        joined_all = "\n".join(" ".join(c) for c in preflight_cmds)
        self.assertIn("board_setup.py preflight --device /dev/video73", joined_all)
        for forbidden in ("load-driver", "insmod", "push", "rm ", "flash", "bitwriter"):
            self.assertNotIn(forbidden, joined_all.lower())

        # 预检超时返回可预期失败
        def timeout_pf_runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            if "TARGET_SYMLINK" in " ".join(cmd):
                return subprocess.CompletedProcess(cmd, 0, stdout="TARGET_SYMLINK\n/userdata/pingpong-v2.releases/abc\n", stderr="")
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=10.0)

        res_pf_to = J4AdbController(runner=timeout_pf_runner).run_board_preflight(timeout_s=10.0)
        self.assertFalse(res_pf_to["success"])
        self.assertTrue(res_pf_to["timed_out"])
        self.assertEqual(res_pf_to["status"], "timeout")
        self.assertFalse(res_pf_to["auto_flash"])
        self.assertFalse(res_pf_to["auto_overwrite"])

    def test_workbench_ui_board_controls_defaults_and_preflight_entry(self) -> None:
        tk_root = tk.Tk()
        tk_root.withdraw()
        try:
            app = StereoWorkbenchApp(tk_root, app_root=REPO_ROOT)
            tk_root.update_idletasks()
            self.assertEqual(app.board_dir_var.get(), DEFAULT_BOARD_ROOT)
            self.assertEqual(app.result_root_var.get(), DEFAULT_RESULT_ROOT)
            self.assertEqual(app.cam_device_var.get(), "/dev/video73")
            self.assertEqual(app.rec_seconds_var.get(), "30")
            self.assertEqual(app.exposure_var.get(), "auto")
            self.assertEqual(app.capture_timeout_var.get(), "")
            combo_values = tuple(app.exposure_combo["values"])
            self.assertIn("auto", combo_values)
            self.assertIn("keep", combo_values)
            app.exposure_var.set("250")
            self.assertEqual(validate_exposure(app.exposure_var.get()), "250")
            self.assertTrue(hasattr(app, "btn_adb_preflight"))
            self.assertTrue(callable(app.on_adb_preflight))
            app.on_close()
        finally:
            try:
                tk_root.destroy()
            except Exception:
                pass


if __name__ == "__main__":
    unittest.main(verbosity=2)
