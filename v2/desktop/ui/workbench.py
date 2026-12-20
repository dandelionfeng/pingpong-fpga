"""发球测量系统 v2 Windows 桌面工作台界面（Tkinter + Pillow）。

设计原则：
- UI 文案客观描述功能、参数与状态，不夸大、不伪造验证结果。
- 双目回放、旧样例加载、本地分析与板端操作均调用真实公开接口：
  - 新记录：case.json（保留 pair_id、眼别、采样时间、reference_id、版本及 observed/predicted/invalid）
  - 旧样例：v2/legacy.py 的 load_legacy(path)
  - 本地分析：v2/station.py analyze --input PATH --output NEW_CASE_DIR --backend onnx|rknn [--model PATH]
  - 板端部署与采集：board.zip payload.json 核验、J3 串口与 J4 ADB（独立目录 /userdata/pingpong-v2 等）
"""

from __future__ import annotations

import json
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, scrolledtext, ttk
from typing import Any

from PIL import Image, ImageDraw, ImageTk

from core.board_ops import (
    J3SerialController,
    J4AdbController,
    list_serial_ports,
    validate_exposure,
    verify_board_zip,
)
from core.config import (
    DEFAULT_BOARD_ROOT,
    DEFAULT_CAMERA_DEVICE,
    DEFAULT_RECORD_SECONDS,
    DEFAULT_RESULT_ROOT,
    V2Config,
    build_four_dim_validation,
    load_v2_config,
)
from core.legacy_bridge import load_legacy_case
from core.schema import load_case_file, validate_case_dir
from core.station_runner import (
    build_analyze_command,
    estimate_capture_timeout_s,
    resolve_default_model,
    run_station_analyze,
)

STATUS_COLORS = {
    "observed": "#10B981",
    "predicted": "#F59E0B",
    "invalid": "#94A3B8",
}

CLASS_COLORS = {
    "ball": "#F59E0B",
    "racket": "#EF4444",
    "hand": "#06B6D4",
}


class StereoWorkbenchApp:
    """发球测量系统 v2 桌面工作台主应用。"""

    def __init__(self, root: tk.Tk, app_root: Path | None = None, initial_case: Path | None = None) -> None:
        self.root = root
        self.cfg: V2Config = load_v2_config(app_root)
        self.adb_ctrl = J4AdbController()
        self.serial_ctrl = J3SerialController()

        self.active_case: dict[str, Any] | None = None
        self.active_case_dir: Path | None = None
        self.video_path: Path | None = None
        self.video_cap: Any = None
        self.video_total_frames: int = 0
        self.video_fps: float = 30.0
        self.current_index: int = 0
        self.playing: bool = False
        self._play_after_id: str | None = None
        self._tk_photo: ImageTk.PhotoImage | None = None
        self._last_board_zip_report: dict[str, Any] | None = None
        self._last_serial_ports: list[dict[str, str]] = []
        self._last_adb_devices: list[dict[str, str]] = []
        self._updating_slider = False
        self._capture_in_flight = False
        self._board_lock = threading.Lock()

        self.root.title(f"{self.cfg.name} v2 工作台 ({self.cfg.version})")
        self.root.geometry("1380x880")
        self.root.minsize(1120, 720)

        self._build_styles()
        self._build_layout()
        self._refresh_header_status()
        self._refresh_four_dim_panel()

        if initial_case is not None:
            self.load_path(initial_case)

        self.root.protocol("WM_DELETE_WINDOW", self.on_close)

    def _build_styles(self) -> None:
        style = ttk.Style(self.root)
        try:
            style.theme_use("vista")
        except Exception:
            pass
        style.configure("Header.TLabel", font=("Microsoft YaHei UI", 10, "bold"))
        style.configure("Subtle.TLabel", font=("Microsoft YaHei UI", 9), foreground="#475569")
        style.configure("Status.TLabel", font=("Consolas", 9))

    def _build_layout(self) -> None:
        # 顶部栏：版本、配置状态与快捷入口
        top = ttk.Frame(self.root, padding=(10, 8, 10, 4))
        top.pack(fill=tk.X)

        self.header_var = tk.StringVar(value="")
        ttk.Label(top, textvariable=self.header_var, style="Header.TLabel").pack(side=tk.LEFT)

        btn_bar = ttk.Frame(top)
        btn_bar.pack(side=tk.RIGHT)
        ttk.Button(btn_bar, text="打开新记录 (case.json)", command=self.on_open_new_case).pack(side=tk.LEFT, padx=3)
        ttk.Button(btn_bar, text="打开旧样例 (legacy.py)", command=self.on_open_legacy_case).pack(side=tk.LEFT, padx=3)
        ttk.Button(btn_bar, text="打开双目视频/图像", command=self.on_open_stereo_media).pack(side=tk.LEFT, padx=3)
        ttk.Button(btn_bar, text="校验当前记录", command=self.on_verify_active_case).pack(side=tk.LEFT, padx=3)
        ttk.Button(btn_bar, text="刷新四维自检", command=self._refresh_four_dim_panel).pack(side=tk.LEFT, padx=3)

        self.notebook = ttk.Notebook(self.root)
        self.notebook.pack(fill=tk.BOTH, expand=True, padx=8, pady=(4, 4))

        self.tab_replay = ttk.Frame(self.notebook)
        self.tab_analyze = ttk.Frame(self.notebook)
        self.tab_board = ttk.Frame(self.notebook)
        self.tab_validation = ttk.Frame(self.notebook)

        self.notebook.add(self.tab_replay, text=" 双目回放与可视化 ")
        self.notebook.add(self.tab_analyze, text=" 本地分析 (v2/station.py) ")
        self.notebook.add(self.tab_board, text=" J3串口 / J4 ADB 部署录制取回 ")
        self.notebook.add(self.tab_validation, text=" 配置与四维验证 ")

        self._build_replay_tab()
        self._build_analyze_tab()
        self._build_board_tab()
        self._build_validation_tab()

        # 底部状态栏
        status_bar = ttk.Frame(self.root, padding=(10, 3, 10, 6))
        status_bar.pack(fill=tk.X)
        self.status_var = tk.StringVar(value="就绪：请打开新记录 case.json、旧样例或双目视频。")
        ttk.Label(status_bar, textvariable=self.status_var, style="Status.TLabel").pack(side=tk.LEFT)

    # ------------------------------------------------------------------
    # Tab 1: 双目回放与可视化
    # ------------------------------------------------------------------
    def _build_replay_tab(self) -> None:
        # 顶部视图选项栏
        opt = ttk.Frame(self.tab_replay, padding=(6, 6, 6, 4))
        opt.pack(fill=tk.X)

        ttk.Label(opt, text="视图:").pack(side=tk.LEFT)
        self.view_mode_var = tk.StringVar(value="stitched")
        for val, text in (("stitched", "双目拼接"), ("left", "仅左眼"), ("right", "仅右眼")):
            ttk.Radiobutton(
                opt, text=text, value=val, variable=self.view_mode_var, command=self._render_current_frame
            ).pack(side=tk.LEFT, padx=4)

        self.show_det_var = tk.BooleanVar(value=True)
        self.show_loc_var = tk.BooleanVar(value=True)
        self.show_mask_var = tk.BooleanVar(value=False)
        self.show_epi_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(opt, text="检测框 (eyes)", variable=self.show_det_var, command=self._render_current_frame).pack(side=tk.LEFT, padx=6)
        ttk.Checkbutton(opt, text="精细化球框 (localized)", variable=self.show_loc_var, command=self._render_current_frame).pack(side=tk.LEFT, padx=6)
        ttk.Checkbutton(opt, text="运动 Mask (motion)", variable=self.show_mask_var, command=self._render_current_frame).pack(side=tk.LEFT, padx=6)
        ttk.Checkbutton(opt, text="双目匹配点", variable=self.show_epi_var, command=self._render_current_frame).pack(side=tk.LEFT, padx=6)

        self.case_meta_var = tk.StringVar(value="未加载记录")
        ttk.Label(opt, textvariable=self.case_meta_var, style="Subtle.TLabel").pack(side=tk.RIGHT, padx=6)
        self.toss_metrics = tk.StringVar()
        ttk.Label(self.tab_replay, textvariable=self.toss_metrics).pack(anchor=tk.W, padx=12)

        # 主体上下分割：上方图像+轨迹图，下方逐帧列表+详情
        main_pane = ttk.PanedWindow(self.tab_replay, orient=tk.VERTICAL)
        main_pane.pack(fill=tk.BOTH, expand=True, padx=6, pady=4)

        upper_pane = ttk.PanedWindow(main_pane, orient=tk.HORIZONTAL)
        main_pane.add(upper_pane, weight=3)

        # 左上：双目画布 + 播放条
        left_box = ttk.Frame(upper_pane)
        upper_pane.add(left_box, weight=3)

        self.stereo_canvas = tk.Canvas(left_box, bg="#0F172A", highlightthickness=1, highlightbackground="#334155")
        self.stereo_canvas.pack(fill=tk.BOTH, expand=True)
        self.stereo_canvas.bind("<Configure>", lambda _e: self._render_current_frame())

        ctrl = ttk.Frame(left_box, padding=(0, 6, 0, 2))
        ctrl.pack(fill=tk.X)
        ttk.Button(ctrl, text="|<", width=4, command=lambda: self.seek_frame(0)).pack(side=tk.LEFT, padx=2)
        ttk.Button(ctrl, text="<", width=4, command=lambda: self.step_frame(-1)).pack(side=tk.LEFT, padx=2)
        self.play_btn_var = tk.StringVar(value="播放")
        ttk.Button(ctrl, textvariable=self.play_btn_var, width=6, command=self.toggle_play).pack(side=tk.LEFT, padx=2)
        ttk.Button(ctrl, text=">", width=4, command=lambda: self.step_frame(1)).pack(side=tk.LEFT, padx=2)
        ttk.Button(ctrl, text=">|", width=4, command=self.seek_last).pack(side=tk.LEFT, padx=2)
        ttk.Button(ctrl, text="首个 observed", command=self.jump_first_observed).pack(side=tk.LEFT, padx=4)
        ttk.Button(ctrl, text="峰值速度", command=self.jump_peak_speed).pack(side=tk.LEFT, padx=2)
        ttk.Button(ctrl, text="抛球结果", command=self.jump_toss_result).pack(side=tk.LEFT, padx=2)

        ttk.Label(ctrl, text="倍速:").pack(side=tk.LEFT, padx=(8, 2))
        self.speed_var = tk.StringVar(value="1.0x")
        ttk.Combobox(
            ctrl, textvariable=self.speed_var, values=["0.25x", "0.5x", "1.0x", "2.0x"], width=5, state="readonly"
        ).pack(side=tk.LEFT, padx=2)

        self.frame_pos_var = tk.StringVar(value="0 / 0")
        ttk.Label(ctrl, textvariable=self.frame_pos_var, style="Status.TLabel").pack(side=tk.RIGHT, padx=6)

        self.timeline = ttk.Scale(left_box, from_=0, to=0, orient=tk.HORIZONTAL, command=self._on_slider_move)
        self.timeline.pack(fill=tk.X, pady=(2, 4))

        # 右上：3D 轨迹投影与速度曲线画布
        right_box = ttk.LabelFrame(upper_pane, text=" 轨迹与速度曲线（绿=observed / 橙=predicted / 灰=invalid） ", padding=4)
        upper_pane.add(right_box, weight=2)

        self.plot_canvas = tk.Canvas(right_box, bg="#0B1220", highlightthickness=1, highlightbackground="#334155")
        self.plot_canvas.pack(fill=tk.BOTH, expand=True)
        self.plot_canvas.bind("<Configure>", lambda _e: self._render_trajectory_plots())

        # 下方左右分割：逐帧测量表 + 当前帧 JSON 详情
        lower_pane = ttk.PanedWindow(main_pane, orient=tk.HORIZONTAL)
        main_pane.add(lower_pane, weight=2)

        table_frame = ttk.LabelFrame(lower_pane, text=" 逐帧对列表（保留 pair_id、采样时间、眼别计数、测量状态） ", padding=4)
        lower_pane.add(table_frame, weight=3)

        cols = ("pair_id", "ts_ms", "status", "left_cnt", "right_cnt", "xyz", "speed", "ref_id", "file")
        self.pair_tree = ttk.Treeview(table_frame, columns=cols, show="headings", height=9)
        headers = {
            "pair_id": ("pair_id", 64),
            "ts_ms": ("相对时间(ms)", 95),
            "status": ("测量状态", 80),
            "left_cnt": ("左眼", 46),
            "right_cnt": ("右眼", 46),
            "xyz": ("3D 坐标 (m)", 165),
            "speed": ("速率(m/s)", 75),
            "ref_id": ("reference_id", 90),
            "file": ("拼接图路径", 170),
        }
        for c, (title, width) in headers.items():
            self.pair_tree.heading(c, text=title)
            self.pair_tree.column(c, width=width, anchor=tk.W)
        self.pair_tree.tag_configure("observed", foreground="#047857")
        self.pair_tree.tag_configure("predicted", foreground="#B45309")
        self.pair_tree.tag_configure("invalid", foreground="#64748B")

        vsb = ttk.Scrollbar(table_frame, orient=tk.VERTICAL, command=self.pair_tree.yview)
        self.pair_tree.configure(yscrollcommand=vsb.set)
        self.pair_tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        vsb.pack(side=tk.RIGHT, fill=tk.Y)
        self.pair_tree.bind("<<TreeviewSelect>>", self._on_tree_select)

        detail_frame = ttk.LabelFrame(lower_pane, text=" 当前帧对完整元数据 ", padding=4)
        lower_pane.add(detail_frame, weight=2)
        self.detail_text = scrolledtext.ScrolledText(detail_frame, font=("Consolas", 9), wrap=tk.WORD, height=9)
        self.detail_text.pack(fill=tk.BOTH, expand=True)

    # ------------------------------------------------------------------
    # Tab 2: 本地分析 (v2/station.py analyze)
    # ------------------------------------------------------------------
    def _build_analyze_tab(self) -> None:
        form = ttk.LabelFrame(self.tab_analyze, text=" 通过 v2/station.py 执行离线分析（禁止替代推理） ", padding=10)
        form.pack(fill=tk.X, padx=10, pady=8)

        self.an_input_var = tk.StringVar(value="")
        self.an_output_var = tk.StringVar(value="")
        self.an_backend_var = tk.StringVar(value="onnx")
        self.an_model_var = tk.StringVar(value=str(resolve_default_model("onnx", self.cfg.app_root)))

        row0 = ttk.Frame(form)
        row0.pack(fill=tk.X, pady=3)
        ttk.Label(row0, text="输入路径 (双目视频/录制目录/manifest):", width=32).pack(side=tk.LEFT)
        ttk.Entry(row0, textvariable=self.an_input_var).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=4)
        ttk.Button(row0, text="选视频/文件", command=self._browse_analyze_input_file).pack(side=tk.LEFT, padx=2)
        ttk.Button(row0, text="选目录", command=self._browse_analyze_input_dir).pack(side=tk.LEFT, padx=2)

        row1 = ttk.Frame(form)
        row1.pack(fill=tk.X, pady=3)
        ttk.Label(row1, text="输出新目录 (NEW_CASE_DIR，不得已存在):", width=32).pack(side=tk.LEFT)
        ttk.Entry(row1, textvariable=self.an_output_var).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=4)
        ttk.Button(row1, text="选输出位置", command=self._browse_analyze_output_dir).pack(side=tk.LEFT, padx=2)

        row2 = ttk.Frame(form)
        row2.pack(fill=tk.X, pady=3)
        ttk.Label(row2, text="推理后端 (--backend):", width=32).pack(side=tk.LEFT)
        cb = ttk.Combobox(row2, textvariable=self.an_backend_var, values=["onnx", "rknn"], width=10, state="readonly")
        cb.pack(side=tk.LEFT, padx=4)
        cb.bind("<<ComboboxSelected>>", self._on_backend_changed)

        ttk.Label(row2, text="模型路径 (--model，留空用默认):").pack(side=tk.LEFT, padx=(12, 4))
        ttk.Entry(row2, textvariable=self.an_model_var).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=4)
        ttk.Button(row2, text="选择模型", command=self._browse_model_file).pack(side=tk.LEFT, padx=2)

        row3 = ttk.Frame(form)
        row3.pack(fill=tk.X, pady=(8, 2))
        self.an_cmd_preview = tk.StringVar(value="")
        ttk.Label(row3, text="实际命令:").pack(side=tk.LEFT)
        ttk.Label(row3, textvariable=self.an_cmd_preview, style="Status.TLabel").pack(side=tk.LEFT, padx=6)

        act = ttk.Frame(form)
        act.pack(fill=tk.X, pady=(6, 0))
        self.an_run_btn = ttk.Button(act, text="运行 v2/station.py analyze", command=self.on_run_analyze)
        self.an_run_btn.pack(side=tk.LEFT, padx=4)
        ttk.Button(act, text="更新命令预览", command=self._update_analyze_preview).pack(side=tk.LEFT, padx=4)

        for var in (self.an_input_var, self.an_output_var, self.an_backend_var, self.an_model_var):
            var.trace_add("write", lambda *_: self._update_analyze_preview())
        self._update_analyze_preview()

        log_frame = ttk.LabelFrame(self.tab_analyze, text=" 分析输出日志 ", padding=6)
        log_frame.pack(fill=tk.BOTH, expand=True, padx=10, pady=(0, 8))
        self.analyze_log = scrolledtext.ScrolledText(log_frame, font=("Consolas", 9), wrap=tk.WORD)
        self.analyze_log.pack(fill=tk.BOTH, expand=True)

    # ------------------------------------------------------------------
    # Tab 3: J3 串口 / J4 ADB 部署录制取回校验
    # ------------------------------------------------------------------
    def _build_board_tab(self) -> None:
        cfg_box = ttk.LabelFrame(
            self.tab_board,
            text=" 板端隔离路径与采集参数（默认 /userdata/pingpong-v2 与 /userdata/pingpong-v2-results，禁止修改旧目录） ",
            padding=8,
        )
        cfg_box.pack(fill=tk.X, padx=10, pady=6)

        self.board_dir_var = tk.StringVar(value=self.cfg.board_root or DEFAULT_BOARD_ROOT)
        self.result_root_var = tk.StringVar(value=self.cfg.result_root or DEFAULT_RESULT_ROOT)
        self.cam_device_var = tk.StringVar(value=self.cfg.default_camera or DEFAULT_CAMERA_DEVICE)
        self.rec_seconds_var = tk.StringVar(value=str(self.cfg.default_record_seconds or DEFAULT_RECORD_SECONDS))
        self.exposure_var = tk.StringVar(value="auto")
        self.capture_timeout_var = tk.StringVar(value="")
        self.case_name_var = tk.StringVar(value=time.strftime("serve_%Y%m%d_%H%M%S"))
        self.board_zip_var = tk.StringVar(value=str(self.cfg.board_zip_path))
        self.pull_local_dir_var = tk.StringVar(value=str(self.cfg.app_root / "v2" / "desktop" / "cases"))

        r1 = ttk.Frame(cfg_box)
        r1.pack(fill=tk.X, pady=2)
        ttk.Label(r1, text="板端部署目录:", width=14).pack(side=tk.LEFT)
        ttk.Entry(r1, textvariable=self.board_dir_var, width=28).pack(side=tk.LEFT, padx=4)
        ttk.Label(r1, text="板端结果目录:", width=14).pack(side=tk.LEFT)
        ttk.Entry(r1, textvariable=self.result_root_var, width=32).pack(side=tk.LEFT, padx=4)
        ttk.Label(r1, text="记录名:", width=8).pack(side=tk.LEFT)
        ttk.Entry(r1, textvariable=self.case_name_var, width=18).pack(side=tk.LEFT, padx=4)

        r2 = ttk.Frame(cfg_box)
        r2.pack(fill=tk.X, pady=2)
        ttk.Label(r2, text="相机设备节点:", width=14).pack(side=tk.LEFT)
        ttk.Entry(r2, textvariable=self.cam_device_var, width=18).pack(side=tk.LEFT, padx=4)
        ttk.Label(r2, text="录制秒数:", width=10).pack(side=tk.LEFT)
        ttk.Entry(r2, textvariable=self.rec_seconds_var, width=8).pack(side=tk.LEFT, padx=4)
        ttk.Label(r2, text="曝光(auto/keep/数值):", width=18).pack(side=tk.LEFT)
        self.exposure_combo = ttk.Combobox(r2, textvariable=self.exposure_var, values=["auto", "keep"], width=12)
        self.exposure_combo.pack(side=tk.LEFT, padx=4)
        ttk.Label(r2, text="录制限时(秒,留空自动):", width=20).pack(side=tk.LEFT, padx=(8, 0))
        ttk.Entry(r2, textvariable=self.capture_timeout_var, width=10).pack(side=tk.LEFT, padx=4)

        r3 = ttk.Frame(cfg_box)
        r3.pack(fill=tk.X, pady=2)
        ttk.Label(r3, text="board.zip 路径:", width=14).pack(side=tk.LEFT)
        ttk.Entry(r3, textvariable=self.board_zip_var).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=4)
        ttk.Button(r3, text="选择 board.zip", command=self._browse_board_zip).pack(side=tk.LEFT, padx=2)
        ttk.Button(r3, text="核验 payload.json 与依赖", command=self.on_verify_board_zip).pack(side=tk.LEFT, padx=2)

        r4 = ttk.Frame(cfg_box)
        r4.pack(fill=tk.X, pady=2)
        ttk.Label(r4, text="本地取回目录:", width=14).pack(side=tk.LEFT)
        ttk.Entry(r4, textvariable=self.pull_local_dir_var).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=4)
        ttk.Button(r4, text="选择目录", command=self._browse_pull_dir).pack(side=tk.LEFT, padx=2)

        r5 = ttk.Frame(cfg_box)
        r5.pack(fill=tk.X, pady=2)
        self.board_input_var = tk.StringVar()
        ttk.Label(r5, text="板端录像路径:", width=14).pack(side=tk.LEFT)
        ttk.Entry(r5, textvariable=self.board_input_var).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=4)
        self.btn_adb_replay = ttk.Button(r5, text="J4 分析并回放", command=self.on_adb_replay)
        self.btn_adb_replay.pack(side=tk.LEFT, padx=2)
        ttk.Label(cfg_box, text="板端配置  FPGA 双目掩膜 · 双核 RKNN · 并行处理 · 性能模式").pack(anchor=tk.W, pady=(4, 0))

        # J4 ADB 与 J3 串口操作区
        ops_row = ttk.Frame(self.tab_board, padding=(10, 4))
        ops_row.pack(fill=tk.X)

        adb_box = ttk.LabelFrame(ops_row, text=" J4 ADB 预检、部署、录制与取回校验 ", padding=8)
        adb_box.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=(0, 6))

        ar1 = ttk.Frame(adb_box)
        ar1.pack(fill=tk.X, pady=2)
        ttk.Label(ar1, text="ADB 序列号:").pack(side=tk.LEFT)
        self.adb_serial_var = tk.StringVar(value="")
        self.adb_combo = ttk.Combobox(ar1, textvariable=self.adb_serial_var, width=26)
        self.adb_combo.pack(side=tk.LEFT, padx=4)
        ttk.Button(ar1, text="刷新 ADB 设备", command=self.on_refresh_adb).pack(side=tk.LEFT, padx=2)

        ar2 = ttk.Frame(adb_box)
        ar2.pack(fill=tk.X, pady=(6, 0))
        self.btn_adb_preflight = ttk.Button(
            ar2, text="J4 板端预检", command=self.on_adb_preflight
        )
        self.btn_adb_preflight.pack(side=tk.LEFT, padx=3)
        self.btn_adb_deploy = ttk.Button(
            ar2, text="J4 部署 board.zip (先检目录+核验)", command=self.on_adb_deploy
        )
        self.btn_adb_deploy.pack(side=tk.LEFT, padx=3)
        self.btn_adb_capture = ttk.Button(ar2, text="J4 录制并分析", command=self.on_adb_capture)
        self.btn_adb_capture.pack(side=tk.LEFT, padx=3)
        self.btn_adb_pull = ttk.Button(ar2, text="J4 取回并核验原子发布", command=self.on_adb_pull)
        self.btn_adb_pull.pack(side=tk.LEFT, padx=3)

        ser_box = ttk.LabelFrame(ops_row, text=" J3 串口录制控制（过滤回显） ", padding=8)
        ser_box.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=(6, 0))

        sr1 = ttk.Frame(ser_box)
        sr1.pack(fill=tk.X, pady=2)
        ttk.Label(sr1, text="J3 串口:").pack(side=tk.LEFT)
        self.serial_port_var = tk.StringVar(value="")
        self.serial_combo = ttk.Combobox(sr1, textvariable=self.serial_port_var, width=14)
        self.serial_combo.pack(side=tk.LEFT, padx=4)
        ttk.Label(sr1, text="波特率:").pack(side=tk.LEFT)
        self.baud_var = tk.StringVar(value="115200")
        ttk.Combobox(sr1, textvariable=self.baud_var, values=["115200", "1500000", "921600"], width=8).pack(side=tk.LEFT, padx=4)
        ttk.Button(sr1, text="刷新串口", command=self.on_refresh_serial).pack(side=tk.LEFT, padx=2)

        sr2 = ttk.Frame(ser_box)
        sr2.pack(fill=tk.X, pady=(6, 0))
        self.btn_serial_capture = ttk.Button(sr2, text="J3 串口执行板端 capture", command=self.on_serial_capture)
        self.btn_serial_capture.pack(side=tk.LEFT, padx=3)

        log_box = ttk.LabelFrame(self.tab_board, text=" 板端部署 / 串口 / ADB 取回校验日志 ", padding=6)
        log_box.pack(fill=tk.BOTH, expand=True, padx=10, pady=(4, 8))
        self.board_log = scrolledtext.ScrolledText(log_box, font=("Consolas", 9), wrap=tk.WORD)
        self.board_log.pack(fill=tk.BOTH, expand=True)

    # ------------------------------------------------------------------
    # Tab 4: 配置与四维验证
    # ------------------------------------------------------------------
    def _build_validation_tab(self) -> None:
        bar = ttk.Frame(self.tab_validation, padding=(10, 8, 10, 4))
        bar.pack(fill=tk.X)
        ttk.Label(
            bar,
            text="PC 验证、模型验证、硬件验证与物理精度验证分别客观记录（配置只读自 v2/version.json 与 v2/calibration.json）。",
            style="Header.TLabel",
        ).pack(side=tk.LEFT)
        ttk.Button(bar, text="重新检测", command=self._refresh_four_dim_panel).pack(side=tk.RIGHT, padx=4)
        ttk.Button(bar, text="导出四维验证 JSON", command=self.on_export_validation_json).pack(side=tk.RIGHT, padx=4)

        self.val_text = scrolledtext.ScrolledText(self.tab_validation, font=("Consolas", 9), wrap=tk.WORD)
        self.val_text.pack(fill=tk.BOTH, expand=True, padx=10, pady=(2, 10))

    # ------------------------------------------------------------------
    # 数据加载与状态刷新
    # ------------------------------------------------------------------
    def _refresh_header_status(self) -> None:
        self.header_var.set(
            f"{self.cfg.name} {self.cfg.version} | "
            f"标定哈希={'OK' if self.cfg.calibration_hash_ok else '未通过'} | "
            f"station.py={'就绪' if self.cfg.station_script.is_file() else '缺失'} | "
            f"legacy.py={'就绪' if self.cfg.legacy_script.is_file() else '缺失'}"
        )

    def _log_board(self, msg: str) -> None:
        def _append() -> None:
            stamp = time.strftime("%H:%M:%S")
            self.board_log.insert(tk.END, f"[{stamp}] {msg}\n")
            self.board_log.see(tk.END)

        self.root.after(0, _append)

    def _log_analyze(self, msg: str) -> None:
        def _append() -> None:
            stamp = time.strftime("%H:%M:%S")
            self.analyze_log.insert(tk.END, f"[{stamp}] {msg}\n")
            self.analyze_log.see(tk.END)

        self.root.after(0, _append)

    def _set_status(self, text: str) -> None:
        self.root.after(0, lambda: self.status_var.set(text))

    def _release_video(self) -> None:
        if self.video_cap is not None:
            try:
                self.video_cap.release()
            except Exception:
                pass
            self.video_cap = None
        self.video_path = None
        self.video_total_frames = 0

    def load_path(self, path: Path) -> None:
        target = Path(path)
        if target.is_dir() and (target / "case.json").is_file():
            self.load_case_data(load_case_file(target))
        elif target.is_file() and target.name == "case.json":
            self.load_case_data(load_case_file(target))
        elif target.is_file() and target.suffix.lower() in (".mp4", ".avi", ".mkv", ".mov", ".mjpeg", ".png", ".jpg", ".jpeg", ".bmp"):
            self.load_stereo_media(target)
        else:
            self.load_case_data(load_legacy_case(target, app_root=self.cfg.app_root))

    def load_case_data(self, case_data: dict[str, Any]) -> None:
        self.stop_play()
        self._release_video()
        self.active_case = case_data
        case_dir_str = case_data.get("_case_dir")
        self.active_case_dir = Path(case_dir_str) if case_dir_str else None
        pairs = case_data.get("pairs", [])
        self.current_index = 0

        # 刷新逐帧列表
        self.pair_tree.delete(*self.pair_tree.get_children())
        first_ts = pairs[0]["timestamp_ns"] if pairs else 0
        for idx, p in enumerate(pairs):
            m = p.get("measurement") or {}
            st = str(m.get("status", "invalid"))
            ts_ms = (int(p["timestamp_ns"]) - int(first_ts)) / 1e6
            xyz = m.get("xyz_m")
            xyz_str = f"({xyz[0]:.3f}, {xyz[1]:.3f}, {xyz[2]:.3f})" if isinstance(xyz, list) and len(xyz) == 3 else "-"
            spd = m.get("speed_mps")
            spd_str = f"{float(spd):.2f}" if spd is not None else "-"
            eyes = p.get("eyes") or {}
            l_cnt = len(eyes.get("left") or [])
            r_cnt = len(eyes.get("right") or [])
            ref_id = p.get("reference_id")
            self.pair_tree.insert(
                "",
                tk.END,
                iid=str(idx),
                values=(
                    p["pair_id"],
                    f"{ts_ms:.1f}",
                    st,
                    l_cnt,
                    r_cnt,
                    xyz_str,
                    spd_str,
                    "-" if ref_id is None else str(ref_id),
                    p.get("file", ""),
                ),
                tags=(st if st in STATUS_COLORS else "invalid",),
            )

        summary = case_data.get("_summary") or {}
        self.case_meta_var.set(
            f"记录: {case_data.get('case_id', '-')} | 版本: {case_data.get('version', '-')} | "
            f"帧对: {summary.get('total_pairs', len(pairs))} "
            f"(obs={summary.get('observed_pairs', 0)}, pred={summary.get('predicted_pairs', 0)}, inv={summary.get('invalid_pairs', 0)})"
        )
        self._updating_slider = True
        self.timeline.configure(from_=0, to=max(0, len(pairs) - 1))
        self.timeline.set(0)
        self._updating_slider = False

        self.seek_frame(0)
        self._render_trajectory_plots()
        self._refresh_four_dim_panel()
        self.notebook.select(self.tab_replay)
        self._set_status(f"已加载记录 {case_data.get('case_id')}，共 {len(pairs)} 对帧。")

    def load_stereo_media(self, media_path: Path) -> None:
        self.stop_play()
        self._release_video()
        self.active_case = None
        self.active_case_dir = media_path.parent
        self.video_path = media_path
        self.pair_tree.delete(*self.pair_tree.get_children())
        self.current_index = 0

        ext = media_path.suffix.lower()
        if ext in (".png", ".jpg", ".jpeg", ".bmp"):
            self.video_total_frames = 1
            self.video_fps = 1.0
        else:
            try:
                import cv2

                cap = cv2.VideoCapture(str(media_path))
                if not cap.isOpened():
                    raise ValueError(f"无法打开双目视频文件: {media_path}")
                self.video_cap = cap
                self.video_total_frames = max(1, int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 1))
                fps = float(cap.get(cv2.CAP_PROP_FPS) or 30.0)
                self.video_fps = fps if fps > 0 else 30.0
            except ImportError:
                info = self._probe_video_via_runtime(media_path)
                self.video_total_frames = max(1, int(info["frames"]))
                self.video_fps = float(info["fps"]) if float(info["fps"]) > 0 else 30.0

        self.an_input_var.set(str(media_path))
        self.case_meta_var.set(f"双目媒体: {media_path.name} | 帧数: {self.video_total_frames} | FPS: {self.video_fps:.1f}")
        self._updating_slider = True
        self.timeline.configure(from_=0, to=max(0, self.video_total_frames - 1))
        self.timeline.set(0)
        self._updating_slider = False
        self.seek_frame(0)
        self._render_trajectory_plots()
        self.notebook.select(self.tab_replay)
        self._set_status(f"已打开双目媒体 {media_path.name}，可在“本地分析”页调用 v2/station.py analyze 进行测量。")

    # ------------------------------------------------------------------
    # 播放与渲染
    # ------------------------------------------------------------------
    def _total_items(self) -> int:
        if self.active_case is not None:
            return len(self.active_case.get("pairs", []))
        return self.video_total_frames

    def seek_frame(self, index: int) -> None:
        total = self._total_items()
        if total <= 0:
            self.frame_pos_var.set("0 / 0")
            self._render_current_frame()
            return
        idx = max(0, min(index, total - 1))
        self.current_index = idx
        self._updating_slider = True
        self.timeline.set(idx)
        self._updating_slider = False

        if self.active_case is not None:
            pair = self.active_case["pairs"][idx]
            self.frame_pos_var.set(f"pair_id={pair['pair_id']} | {idx + 1} / {total}")
            if self.pair_tree.exists(str(idx)):
                self.pair_tree.selection_set(str(idx))
                self.pair_tree.see(str(idx))
            self._update_detail_inspector(pair)
        else:
            self.frame_pos_var.set(f"frame={idx + 1} / {total}")
            self.detail_text.delete("1.0", tk.END)
            self.detail_text.insert(tk.END, f"双目媒体预览模式：{self.video_path}\n当前帧序号：{idx}\n")
            self.toss_metrics.set("")

        self._render_current_frame()
        self._render_trajectory_plots()

    def step_frame(self, delta: int) -> None:
        self.stop_play()
        self.seek_frame(self.current_index + delta)

    def seek_last(self) -> None:
        self.stop_play()
        self.seek_frame(self._total_items() - 1)

    def jump_toss_result(self) -> None:
        choices = []
        for index, pair in enumerate((self.active_case or {}).get("pairs", [])):
            measure = pair.get("measurement") or {}
            event = measure.get("events") or {}
            if measure.get("height_cm") is None:
                continue
            choices.append((bool(event.get("release_valid")), bool(event.get("fit_valid")),
                            event.get("release_method") != "visible_span", index))
        if choices:
            self.stop_play()
            self.seek_frame(max(choices)[-1])
        else:
            self._set_status("此记录没有可显示的抛球结果。")

    def jump_first_observed(self) -> None:
        if not self.active_case:
            return
        for idx, p in enumerate(self.active_case.get("pairs", [])):
            if (p.get("measurement") or {}).get("status") == "observed":
                self.seek_frame(idx)
                return
        self._set_status("当前记录不包含 observed 帧。")

    def jump_peak_speed(self) -> None:
        if not self.active_case:
            return
        best_idx = None
        best_spd = -1.0
        for idx, p in enumerate(self.active_case.get("pairs", [])):
            m = p.get("measurement") or {}
            if m.get("status") in ("observed", "predicted") and m.get("speed_mps") is not None:
                sp = float(m["speed_mps"])
                if sp > best_spd:
                    best_spd = sp
                    best_idx = idx
        if best_idx is not None:
            self.seek_frame(best_idx)
        else:
            self._set_status("当前记录无有效速度测量值。")

    def toggle_play(self) -> None:
        if self.playing:
            self.stop_play()
        else:
            if self._total_items() <= 1:
                return
            self.playing = True
            self.play_btn_var.set("暂停")
            self._schedule_next_frame()

    def stop_play(self) -> None:
        self.playing = False
        self.play_btn_var.set("播放")
        if self._play_after_id is not None:
            try:
                self.root.after_cancel(self._play_after_id)
            except Exception:
                pass
            self._play_after_id = None

    def _schedule_next_frame(self) -> None:
        if not self.playing:
            return
        total = self._total_items()
        if total <= 1:
            self.stop_play()
            return
        nxt = (self.current_index + 1) % total
        self.seek_frame(nxt)
        speed_mult = float(self.speed_var.get().rstrip("x") or "1.0")
        base_ms = 33.0 if self.active_case is not None else (1000.0 / max(1.0, self.video_fps))
        delay = max(12, int(base_ms / max(0.1, speed_mult)))
        self._play_after_id = self.root.after(delay, self._schedule_next_frame)

    def _on_slider_move(self, val: str) -> None:
        if self._updating_slider:
            return
        self.seek_frame(int(round(float(val))))

    def _on_tree_select(self, _event: Any) -> None:
        sel = self.pair_tree.selection()
        if not sel:
            return
        idx = int(sel[0])
        if idx != self.current_index:
            self.stop_play()
            self.seek_frame(idx)

    def _update_detail_inspector(self, pair: dict[str, Any]) -> None:
        measurement = pair.get("measurement") or {}
        event = measurement.get("events") or {}
        height = measurement.get("height_cm")
        angle = measurement.get("angle_deg")
        speed = measurement.get("release_speed_m_s")
        values = []
        visible = event.get("release_method") == "visible_span"
        for value, title, unit in ((height,"可见段高度差" if visible else "抛高","cm"), (angle,"可见段偏垂角" if visible else "离手至顶点的偏垂角","°"), (speed,"离手速度","m/s")):
            if isinstance(value,(int,float)):
                values.append(f"{title} {value:.2f} {unit}")
        frame = "诊断世界坐标" if measurement.get("diagnostic_world") else measurement.get("coordinate_frame", "")
        kind = "估算" if event.get("measurement_estimated") else "拟合"
        self.toss_metrics.set("   ·   ".join([frame, kind, *values]) if values else "本帧尚无抛高结果")
        self.detail_text.delete("1.0", tk.END)
        self.detail_text.insert(tk.END, json.dumps(pair, ensure_ascii=False, indent=2))

    def _probe_video_via_runtime(self, media_path: Path) -> dict[str, Any]:
        import subprocess

        if not self.cfg.runtime_python or not self.cfg.runtime_python.is_file():
            raise RuntimeError(f"缺少 runtime/python/python.exe，无法解码视频: {media_path}")
        code = (
            "import cv2, json, sys; "
            "c = cv2.VideoCapture(sys.argv[1]); "
            "assert c.isOpened(), 'cannot open video'; "
            "print(json.dumps({'frames': int(c.get(cv2.CAP_PROP_FRAME_COUNT) or 0), "
            "'fps': float(c.get(cv2.CAP_PROP_FPS) or 0)})); "
            "c.release()"
        )
        proc = subprocess.run(
            [str(self.cfg.runtime_python), "-c", code, str(media_path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            shell=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"runtime Python 无法打开视频 {media_path}: {(proc.stderr or proc.stdout).strip()}")
        return json.loads(proc.stdout.strip())

    def _read_video_frame_via_runtime(self, media_path: Path, frame_idx: int) -> Image.Image | None:
        import io
        import subprocess

        if not self.cfg.runtime_python or not self.cfg.runtime_python.is_file():
            return None
        code = (
            "import cv2, sys; "
            "c = cv2.VideoCapture(sys.argv[1]); "
            "c.set(cv2.CAP_PROP_POS_FRAMES, int(sys.argv[2])); "
            "ok, bgr = c.read(); c.release(); "
            "assert ok and bgr is not None; "
            "ok2, buf = cv2.imencode('.png', bgr); assert ok2; "
            "sys.stdout.buffer.write(buf.tobytes())"
        )
        proc = subprocess.run(
            [str(self.cfg.runtime_python), "-c", code, str(media_path), str(int(frame_idx))],
            capture_output=True,
            shell=False,
        )
        if proc.returncode != 0 or not proc.stdout:
            return None
        with Image.open(io.BytesIO(proc.stdout)) as im:
            return im.convert("RGB")

    def _load_pil_stitched_image(self, pair: dict[str, Any] | None) -> tuple[Image.Image | None, str]:
        if pair is not None:
            rel = str(pair.get("file", "")).replace("\\", "/")
            if rel and self.active_case_dir is not None:
                img_path = (self.active_case_dir / rel).resolve()
                if img_path.is_file():
                    with Image.open(img_path) as im:
                        return im.convert("RGB"), ""
            return None, f"该帧本地无原始拼接图 ({rel or '未指定'})，按元数据绘制双目检测框"

        if self.video_path is not None:
            if self.video_cap is not None:
                import cv2

                self.video_cap.set(cv2.CAP_PROP_POS_FRAMES, self.current_index)
                ok, bgr = self.video_cap.read()
                if ok and bgr is not None:
                    rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
                    return Image.fromarray(rgb), ""
                return None, "视频帧解码失败"
            if self.video_path.suffix.lower() not in (".png", ".jpg", ".jpeg", ".bmp"):
                im = self._read_video_frame_via_runtime(self.video_path, self.current_index)
                if im is not None:
                    return im, ""
                return None, "通过 runtime/python 解码视频帧失败"
            if self.video_path.is_file():
                with Image.open(self.video_path) as im:
                    return im.convert("RGB"), ""
        return None, "尚未加载双目记录或视频"

    def _render_current_frame(self) -> None:
        canvas = self.stereo_canvas
        cw = max(320, canvas.winfo_width())
        ch = max(200, canvas.winfo_height())
        canvas.delete("all")

        pair = None
        if self.active_case is not None and self.active_case.get("pairs"):
            pair = self.active_case["pairs"][self.current_index]

        pil_img, notice = self._load_pil_stitched_image(pair)
        eye_w, eye_h = self.cfg.eye_size

        if pil_img is None:
            if pair is None:
                canvas.create_text(
                    cw // 2,
                    ch // 2,
                    text=notice,
                    fill="#CBD5E1",
                    font=("Microsoft YaHei UI", 11),
                )
                return
            # 历史回放无原始图时，以真实标定分辨率构造双目坐标系网格画布
            pil_img = Image.new("RGB", (eye_w * 2, eye_h), (18, 25, 38))
            draw_bg = ImageDraw.Draw(pil_img)
            for gx in range(0, eye_w * 2, 160):
                draw_bg.line([(gx, 0), (gx, eye_h)], fill=(34, 46, 68), width=1)
            for gy in range(0, eye_h, 120):
                draw_bg.line([(0, gy), (eye_w * 2, gy)], fill=(34, 46, 68), width=1)
            draw_bg.line([(eye_w, 0), (eye_w, eye_h)], fill=(100, 116, 139), width=3)

        full_w, full_h = pil_img.size
        half_w = full_w // 2

        # 可选叠加 motion mask
        if pair is not None and self.show_mask_var.get() and self.active_case_dir is not None:
            motion = pair.get("motion") if isinstance(pair.get("motion"), dict) else {}
            for eye_idx, eye_name in enumerate(("left", "right")):
                m_info = motion.get(eye_name)
                if isinstance(m_info, dict) and m_info.get("file"):
                    m_path = self.active_case_dir / str(m_info["file"])
                    if m_path.is_file():
                        try:
                            with Image.open(m_path) as m_im:
                                m_gray = m_im.convert("L").resize((half_w, full_h))
                                tint = Image.new("RGB", (half_w, full_h), (16, 185, 129))
                                eye_crop = pil_img.crop((eye_idx * half_w, 0, (eye_idx + 1) * half_w, full_h))
                                blended = Image.composite(tint, eye_crop, m_gray.point(lambda p: 110 if p > 0 else 0))
                                pil_img.paste(blended, (eye_idx * half_w, 0))
                        except Exception:
                            pass

        mode = self.view_mode_var.get()
        if mode == "left":
            disp_img = pil_img.crop((0, 0, half_w, full_h))
            visible_eyes = [("left", 0)]
        elif mode == "right":
            disp_img = pil_img.crop((half_w, 0, full_w, full_h))
            visible_eyes = [("right", 0)]
        else:
            disp_img = pil_img
            visible_eyes = [("left", 0), ("right", half_w)]

        dw, dh = disp_img.size
        scale = min((cw - 12) / max(1, dw), (ch - 12) / max(1, dh))
        tw = max(1, int(dw * scale))
        th = max(1, int(dh * scale))
        ox = (cw - tw) // 2
        oy = (ch - th) // 2

        resized = disp_img.resize((tw, th), Image.Resampling.BILINEAR)
        self._tk_photo = ImageTk.PhotoImage(resized)
        canvas.create_image(ox, oy, anchor=tk.NW, image=self._tk_photo)

        # 中线与眼别标注
        if mode == "stitched":
            mid_x = ox + int(half_w * scale)
            canvas.create_line(mid_x, oy, mid_x, oy + th, fill="#64748B", dash=(4, 4))
            canvas.create_text(ox + 10, oy + 14, anchor=tk.W, text="LEFT EYE (左眼)", fill="#E2E8F0", font=("Consolas", 9, "bold"))
            canvas.create_text(mid_x + 10, oy + 14, anchor=tk.W, text="RIGHT EYE (右眼)", fill="#E2E8F0", font=("Consolas", 9, "bold"))
        else:
            label = "LEFT EYE (左眼)" if mode == "left" else "RIGHT EYE (右眼)"
            canvas.create_text(ox + 10, oy + 14, anchor=tk.W, text=label, fill="#E2E8F0", font=("Consolas", 9, "bold"))

        if pair is not None:
            # 绘制检测框 (eyes) 与精细化球框 (localized)
            if self.show_det_var.get():
                eyes_map = pair.get("eyes") or {}
                for eye_name, eye_x_off in visible_eyes:
                    for det in eyes_map.get(eye_name) or []:
                        lbl = str(det.get("label", "ball"))
                        conf = float(det.get("confidence", 0.0))
                        x1, y1, x2, y2 = [float(v) for v in det["xyxy"]]
                        sx1 = ox + (eye_x_off + x1) * scale
                        sy1 = oy + y1 * scale
                        sx2 = ox + (eye_x_off + x2) * scale
                        sy2 = oy + y2 * scale
                        col = CLASS_COLORS.get(lbl, "#38BDF8")
                        canvas.create_rectangle(sx1, sy1, sx2, sy2, outline=col, width=2)
                        canvas.create_text(
                            sx1 + 2,
                            max(oy + 24, sy1 - 9),
                            anchor=tk.W,
                            text=f"{lbl} {conf:.2f}",
                            fill=col,
                            font=("Consolas", 8, "bold"),
                        )

            if self.show_loc_var.get() and isinstance(pair.get("localized"), dict):
                for eye_name, eye_x_off in visible_eyes:
                    for det in pair["localized"].get(eye_name) or []:
                        if det.get("source") == "motion_gray_roi" or det.get("label") == "ball":
                            x1, y1, x2, y2 = [float(v) for v in det["xyxy"]]
                            sx1 = ox + (eye_x_off + x1) * scale
                            sy1 = oy + y1 * scale
                            sx2 = ox + (eye_x_off + x2) * scale
                            sy2 = oy + y2 * scale
                            canvas.create_rectangle(sx1, sy1, sx2, sy2, outline="#10B981", width=1, dash=(3, 2))

            if self.show_epi_var.get() and mode == "stitched":
                measurement = pair.get("measurement") or {}
                left, right = measurement.get("left_pixel"), measurement.get("right_pixel")
                if left is not None and right is not None and measurement.get("status") == "observed":
                    canvas.create_line(ox + scale*left[0], oy + scale*left[1],
                                       ox + scale*(half_w + right[0]), oy + scale*right[1],
                                       fill="#38BDF8", dash=(4, 3), width=1)

            # HUD 状态角标
            m = pair.get("measurement") or {}
            st = str(m.get("status", "invalid"))
            st_col = STATUS_COLORS.get(st, "#94A3B8")
            hud_text = (
                f"pair_id={pair['pair_id']} | ts_ns={pair['timestamp_ns']} | "
                f"status={st} | ref={pair.get('reference_id', '-')}"
            )
            canvas.create_rectangle(ox, oy + th - 22, ox + tw, oy + th, fill="#0F172A", outline="")
            canvas.create_text(ox + 8, oy + th - 11, anchor=tk.W, text=hud_text, fill=st_col, font=("Consolas", 9, "bold"))

        if notice:
            canvas.create_text(
                cw // 2,
                oy + 30,
                text=notice,
                fill="#FBBF24",
                font=("Microsoft YaHei UI", 9),
            )

    def _render_trajectory_plots(self) -> None:
        canvas = self.plot_canvas
        w = max(240, canvas.winfo_width())
        h = max(200, canvas.winfo_height())
        canvas.delete("all")

        if not self.active_case or not self.active_case.get("pairs"):
            canvas.create_text(
                w // 2,
                h // 2,
                text="无测量轨迹数据\n（加载 case.json 或旧样例后显示 3D 投影与速度曲线）",
                fill="#94A3B8",
                justify=tk.CENTER,
                font=("Microsoft YaHei UI", 9),
            )
            return

        pairs = self.active_case["pairs"]
        pad_l, pad_r, pad_t, pad_b = 46, 16, 22, 24
        mid_h = h // 2

        # 子图 1：Y-Z 侧视高度轨迹（单位 m）
        yz_pts: list[tuple[int, float, float, str]] = []
        spd_pts: list[tuple[int, int, float, str]] = []
        for idx, p in enumerate(pairs):
            m = p.get("measurement") or {}
            st = str(m.get("status", "invalid"))
            xyz = m.get("xyz_m")
            if isinstance(xyz, list) and len(xyz) == 3 and st in ("observed", "predicted"):
                yz_pts.append((idx, float(xyz[1]), float(xyz[2]), st))
            sp = m.get("speed_mps")
            if sp is not None and st in ("observed", "predicted"):
                spd_pts.append((idx, int(p["pair_id"]), float(sp), st))

        # 绘制子图 1 边框
        self._draw_subplot_box(canvas, pad_l, pad_t, w - pad_r, mid_h - pad_b, "侧视轨迹 Y-Z (m)")
        if yz_pts:
            ys = [pt[1] for pt in yz_pts]
            zs = [pt[2] for pt in yz_pts]
            y_min, y_max = min(ys), max(ys)
            z_min, z_max = min(zs), max(zs)
            if abs(y_max - y_min) < 1e-6:
                y_min -= 0.1
                y_max += 0.1
            if abs(z_max - z_min) < 1e-6:
                z_min -= 0.1
                z_max += 0.1
            pw = max(1, (w - pad_r) - pad_l)
            ph = max(1, (mid_h - pad_b) - pad_t)
            prev_xy = None
            for idx, yv, zv, st in yz_pts:
                px = pad_l + (yv - y_min) / (y_max - y_min) * pw
                py = (mid_h - pad_b) - (zv - z_min) / (z_max - z_min) * ph
                if prev_xy is not None:
                    canvas.create_line(prev_xy[0], prev_xy[1], px, py, fill="#334155", width=1)
                col = STATUS_COLORS.get(st, "#94A3B8")
                r = 3 if idx != self.current_index else 5
                if st == "observed":
                    canvas.create_oval(px - r, py - r, px + r, py + r, fill=col, outline="")
                else:
                    canvas.create_oval(px - r, py - r, px + r, py + r, fill="", outline=col, width=2)
                if idx == self.current_index:
                    canvas.create_oval(px - 7, py - 7, px + 7, py + 7, outline="#EF4444", width=2)
                prev_xy = (px, py)
            canvas.create_text(pad_l + 2, mid_h - 10, anchor=tk.W, text=f"Y:[{y_min:.2f},{y_max:.2f}]", fill="#94A3B8", font=("Consolas", 8))
            canvas.create_text(w - pad_r, mid_h - 10, anchor=tk.E, text=f"Z:[{z_min:.2f},{z_max:.2f}]", fill="#94A3B8", font=("Consolas", 8))
        else:
            canvas.create_text(w // 2, (pad_t + mid_h - pad_b) // 2, text="无有效 3D 坐标", fill="#64748B", font=("Microsoft YaHei UI", 9))

        # 子图 2：速度曲线 speed_mps vs pair_id
        top2 = mid_h + 16
        bot2 = h - pad_b
        self._draw_subplot_box(canvas, pad_l, top2, w - pad_r, bot2, "速度曲线 speed (m/s)")
        if spd_pts:
            pids = [pt[1] for pt in spd_pts]
            sps = [pt[2] for pt in spd_pts]
            p_min, p_max = min(pids), max(pids)
            s_min, s_max = 0.0, max(max(sps), 0.5)
            if p_max == p_min:
                p_max = p_min + 1
            pw = max(1, (w - pad_r) - pad_l)
            ph = max(1, bot2 - top2)
            prev_xy = None
            for idx, pid, sp, st in spd_pts:
                px = pad_l + (pid - p_min) / (p_max - p_min) * pw
                py = bot2 - (sp - s_min) / (s_max - s_min) * ph
                if prev_xy is not None:
                    canvas.create_line(prev_xy[0], prev_xy[1], px, py, fill="#38BDF8", width=1.5)
                col = STATUS_COLORS.get(st, "#94A3B8")
                canvas.create_oval(px - 2.5, py - 2.5, px + 2.5, py + 2.5, fill=col, outline="")
                if idx == self.current_index:
                    canvas.create_line(px, top2, px, bot2, fill="#EF4444", dash=(3, 2))
                prev_xy = (px, py)
            canvas.create_text(pad_l + 2, h - 10, anchor=tk.W, text=f"pair:[{p_min},{p_max}]", fill="#94A3B8", font=("Consolas", 8))
            canvas.create_text(w - pad_r, h - 10, anchor=tk.E, text=f"max:{s_max:.2f} m/s", fill="#94A3B8", font=("Consolas", 8))
        else:
            canvas.create_text(w // 2, (top2 + bot2) // 2, text="无有效速度数据", fill="#64748B", font=("Microsoft YaHei UI", 9))

    @staticmethod
    def _draw_subplot_box(canvas: tk.Canvas, x1: int, y1: int, x2: int, y2: int, title: str) -> None:
        canvas.create_rectangle(x1, y1, x2, y2, outline="#334155", fill="#0F172A")
        canvas.create_text(x1 + 4, y1 - 9, anchor=tk.W, text=title, fill="#E2E8F0", font=("Microsoft YaHei UI", 8, "bold"))

    # ------------------------------------------------------------------
    # 文件与事件处理
    # ------------------------------------------------------------------
    def on_open_new_case(self) -> None:
        chosen = filedialog.askopenfilename(
            title="选择新记录 case.json",
            filetypes=[("case.json", "case.json"), ("JSON", "*.json"), ("所有文件", "*.*")],
        )
        if not chosen:
            return
        try:
            self.load_case_data(load_case_file(Path(chosen)))
        except Exception as exc:
            messagebox.showerror("加载新记录失败", str(exc))

    def on_open_legacy_case(self) -> None:
        chosen = filedialog.askdirectory(title="选择历史样例目录（交由 v2/legacy.py load_legacy 解析）")
        if not chosen:
            return
        try:
            self.load_case_data(load_legacy_case(Path(chosen), app_root=self.cfg.app_root))
        except Exception as exc:
            messagebox.showerror("加载旧样例失败", str(exc))

    def on_open_stereo_media(self) -> None:
        chosen = filedialog.askopenfilename(
            title="选择双目拼接视频或双目图像",
            filetypes=[
                ("双目视频与图像", "*.mp4;*.avi;*.mkv;*.mov;*.mjpeg;*.jpg;*.jpeg;*.png;*.bmp"),
                ("所有文件", "*.*"),
            ],
        )
        if not chosen:
            return
        try:
            self.load_stereo_media(Path(chosen))
        except Exception as exc:
            messagebox.showerror("打开双目媒体失败", str(exc))

    def on_verify_active_case(self) -> None:
        if not self.active_case_dir:
            messagebox.showinfo("提示", "当前未加载包含 case.json 的目录。")
            return
        report = validate_case_dir(self.active_case_dir, strict_files=True, require_row_sha256=True)
        msg = json.dumps(report.to_dict(), ensure_ascii=False, indent=2)
        if report.valid:
            messagebox.showinfo("记录校验通过", msg)
        else:
            messagebox.showwarning("记录校验发现问题", msg)

    # ------------------------------------------------------------------
    # 本地分析操作
    # ------------------------------------------------------------------
    def _browse_analyze_input_file(self) -> None:
        p = filedialog.askopenfilename(title="选择双目视频或 manifest/case JSON")
        if p:
            self.an_input_var.set(p)

    def _browse_analyze_input_dir(self) -> None:
        p = filedialog.askdirectory(title="选择双目录制目录")
        if p:
            self.an_input_var.set(p)

    def _browse_analyze_output_dir(self) -> None:
        parent = filedialog.askdirectory(title="选择输出父目录（将创建新记录子目录）")
        if parent:
            stamp = time.strftime("%Y%m%d_%H%M%S")
            self.an_output_var.set(str(Path(parent) / f"case_{stamp}"))

    def _browse_model_file(self) -> None:
        p = filedialog.askopenfilename(
            title="选择模型文件",
            filetypes=[("模型文件", "*.onnx;*.rknn"), ("所有文件", "*.*")],
        )
        if p:
            self.an_model_var.set(p)

    def _on_backend_changed(self, _event: Any = None) -> None:
        backend = self.an_backend_var.get().strip().lower()
        try:
            self.an_model_var.set(str(resolve_default_model(backend, self.cfg.app_root)))
        except Exception:
            pass
        self._update_analyze_preview()

    def _update_analyze_preview(self) -> None:
        try:
            cmd = build_analyze_command(
                input_path=self.an_input_var.get() or "<INPUT_PATH>",
                output_dir=self.an_output_var.get() or "<NEW_CASE_DIR>",
                backend=self.an_backend_var.get() or "onnx",
                model_path=self.an_model_var.get().strip() or None,
                app_root=self.cfg.app_root,
            )
            self.an_cmd_preview.set(" ".join(cmd))
        except Exception as exc:
            self.an_cmd_preview.set(f"命令配置错误: {exc}")

    def on_run_analyze(self) -> None:
        in_p = self.an_input_var.get().strip()
        out_p = self.an_output_var.get().strip()
        backend = self.an_backend_var.get().strip()
        model_p = self.an_model_var.get().strip() or None
        if not in_p or not out_p:
            messagebox.showwarning("参数不足", "请填写输入路径和新的输出目录（NEW_CASE_DIR）。")
            return

        self.an_run_btn.configure(state=tk.DISABLED)
        self._log_analyze(f"启动分析: input={in_p}, output={out_p}, backend={backend}")

        def _worker() -> None:
            try:
                result = run_station_analyze(
                    input_path=in_p,
                    output_dir=out_p,
                    backend=backend,
                    model_path=model_p,
                    app_root=self.cfg.app_root,
                    log_callback=self._log_analyze,
                )
                self._log_analyze(f"分析完成并校验通过: {result.get('_case_file')}")
                self.root.after(0, lambda: self.load_case_data(result))
            except Exception as exc:
                self._log_analyze(f"[错误] {exc}")
                self.root.after(0, lambda e=str(exc): messagebox.showerror("v2/station.py 分析失败", e))
            finally:
                self.root.after(0, lambda: self.an_run_btn.configure(state=tk.NORMAL))

        threading.Thread(target=_worker, daemon=True).start()

    # ------------------------------------------------------------------
    # 板端 J3 串口 / J4 ADB 操作
    # ------------------------------------------------------------------
    def _browse_board_zip(self) -> None:
        p = filedialog.askopenfilename(title="选择 Codex 生成的 board.zip", filetypes=[("ZIP", "*.zip")])
        if p:
            self.board_zip_var.set(p)

    def _browse_pull_dir(self) -> None:
        p = filedialog.askdirectory(title="选择本地取回目录")
        if p:
            self.pull_local_dir_var.set(p)

    def on_verify_board_zip(self) -> None:
        zip_p = Path(self.board_zip_var.get().strip())
        report = verify_board_zip(zip_p, app_root=self.cfg.app_root)
        self._last_board_zip_report = report.to_dict()
        self._log_board(f"board.zip 核验结果: valid={report.valid}, files={report.verified_payload_files}/{report.payload_file_count}")
        if report.errors:
            for err in report.errors:
                self._log_board(f"  [错误] {err}")
        self._refresh_four_dim_panel()
        if report.valid:
            messagebox.showinfo("board.zip 核验通过", json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
        else:
            messagebox.showerror("board.zip 核验失败", "\n".join(report.errors))

    def on_refresh_adb(self) -> None:
        devs = self.adb_ctrl.list_devices()
        self._last_adb_devices = devs
        serials = [d["serial"] for d in devs]
        self.adb_combo["values"] = serials
        if serials and not self.adb_serial_var.get().strip():
            self.adb_serial_var.set(serials[0])
        self._log_board(f"ADB 设备扫描完成: {devs if devs else '未发现设备'}")
        self._refresh_four_dim_panel()

    def on_refresh_serial(self) -> None:
        ports = list_serial_ports()
        self._last_serial_ports = ports
        names = [p["device"] for p in ports]
        self.serial_combo["values"] = names
        if names and not self.serial_port_var.get().strip():
            self.serial_port_var.set(names[0])
        self._log_board(f"J3 串口扫描完成: {ports if ports else '未发现串口'}")
        self._refresh_four_dim_panel()

    def _parse_capture_timeout(self, seconds: float) -> float | None:
        raw = self.capture_timeout_var.get().strip()
        if not raw:
            return None
        val = float(raw)
        if not (val > 0 and val == val and val != float("inf")):
            raise ValueError("录制限时必须为正数，留空则自动估算")
        return val

    def _set_capture_buttons_state(self, enabled: bool) -> None:
        state = tk.NORMAL if enabled else tk.DISABLED

        def _apply() -> None:
            for btn in (self.btn_adb_capture, self.btn_serial_capture, self.btn_adb_replay):
                try:
                    btn.configure(state=state)
                except Exception:
                    pass

        self.root.after(0, _apply)

    def _ask_yes_no_on_ui(self, title: str, message: str) -> bool:
        if threading.current_thread() is threading.main_thread():
            return bool(messagebox.askyesno(title, message))
        done = threading.Event()
        holder = [False]

        def _prompt() -> None:
            try:
                holder[0] = bool(messagebox.askyesno(title, message))
            finally:
                done.set()

        self.root.after(0, _prompt)
        done.wait()
        return holder[0]

    def on_adb_preflight(self) -> None:
        board_dir = self.board_dir_var.get().strip()
        serial = self.adb_serial_var.get().strip() or None
        device = self.cam_device_var.get().strip()

        self.btn_adb_preflight.configure(state=tk.DISABLED)

        def _worker() -> None:
            try:
                res = self.adb_ctrl.run_board_preflight(
                    board_dir=board_dir,
                    camera_device=device,
                    adb_serial=serial,
                    log_callback=self._log_board,
                    fast=True,
                )
                summary = json.dumps(res, ensure_ascii=False, indent=2)
                if res.get("success"):
                    camera_ready = (res.get("preflight") or {}).get("camera_ready", True)
                    camera_status = "可访问" if camera_ready else "未就绪"
                    self._log_board(f"部署文件、FPGA 双目掩膜和双核 RKNN 已核验。相机节点{camera_status}。")
                    self.root.after(0, lambda s=summary: messagebox.showinfo("J4 板端预检通过", s))
                else:
                    err = res.get("error") or f"预检状态: {res.get('status')}"
                    self._log_board(f"[预检未通过] {err}")
                    self.root.after(0, lambda e=err: messagebox.showwarning("J4 板端预检未通过", e))
            except Exception as exc:
                self._log_board(f"[预检异常] {exc}")
                self.root.after(0, lambda e=str(exc): messagebox.showerror("J4 板端预检异常", e))
            finally:
                self.root.after(0, lambda: self.btn_adb_preflight.configure(state=tk.NORMAL))

        threading.Thread(target=_worker, daemon=True).start()

    def on_adb_deploy(self) -> None:
        zip_p = self.board_zip_var.get().strip()
        board_dir = self.board_dir_var.get().strip()
        serial = self.adb_serial_var.get().strip() or None
        device = self.cam_device_var.get().strip()

        self.btn_adb_deploy.configure(state=tk.DISABLED)

        def _worker() -> None:
            try:
                target_info = self.adb_ctrl.inspect_board_target(board_dir=board_dir, adb_serial=serial)
                if target_info.get("timed_out") or target_info.get("returncode") != 0:
                    err = target_info.get("error") or "部署前检查板端目录状态失败"
                    self._log_board(f"[部署中止] {err}")
                    self.root.after(0, lambda e=err: messagebox.showerror("J4 部署前检查失败", e))
                    return

                policy = "abort"
                if target_info.get("kind") == "real_dir":
                    prompt = (
                        f"检测到板端 {board_dir} 已存在真实目录（非符号链接）。\n\n"
                        "原子符号链接切换不会覆盖或删除该目录。\n"
                        f"- 选择“是”：先推送并核验新包，验证通过后再将原真实目录完整迁移保留至 "
                        f"{board_dir}.backups/<时间戳> 目录，并切换 {board_dir} 为新版本符号链接。\n"
                        "- 选择“否”：立即取消部署，保持板端原目录不变。"
                    )
                    self._log_board(f"[J4 部署] 检测到 {board_dir} 为既有真实目录，等待用户确认是否迁移保留。")
                    confirmed = self._ask_yes_no_on_ui("板端已存在真实目录（将保留）", prompt)
                    if not confirmed:
                        self._log_board(f"[J4 部署] 用户取消部署，板端既有真实目录 {board_dir} 保持不变。")
                        return
                    policy = "backup"

                res = self.adb_ctrl.deploy_board_zip(
                    zip_path=zip_p,
                    board_dir=board_dir,
                    adb_serial=serial,
                    camera_device=device,
                    app_root=self.cfg.app_root,
                    existing_dir_policy=policy,
                    log_callback=self._log_board,
                )
                self._last_board_zip_report = res.get("zip_report")
                if res.get("success"):
                    bak = res.get("backup_dir")
                    bak_note = f"；原真实目录已完整保留至 {bak}" if bak else ""
                    self._log_board(
                        f"J4 部署成功（远端哈希、chmod native/capture 与 verify.py 均通过{bak_note}）。"
                    )
                else:
                    err = res.get("error") or f"阶段 {res.get('stage')} 失败"
                    self._log_board(f"[部署失败] {err}")
                    self.root.after(0, lambda e=err: messagebox.showerror("J4 部署失败", e))
            except Exception as exc:
                self._log_board(f"[部署异常] {exc}")
                self.root.after(0, lambda e=str(exc): messagebox.showerror("J4 部署异常", e))
            finally:
                self.root.after(0, lambda: self.btn_adb_deploy.configure(state=tk.NORMAL))
                self.root.after(0, self._refresh_four_dim_panel)

        threading.Thread(target=_worker, daemon=True).start()

    def on_adb_capture(self) -> None:
        board_dir = self.board_dir_var.get().strip()
        result_root = self.result_root_var.get().strip()
        case_name = self.case_name_var.get().strip()
        device = self.cam_device_var.get().strip()
        exposure_raw = self.exposure_var.get().strip()
        serial = self.adb_serial_var.get().strip() or None
        try:
            seconds = float(self.rec_seconds_var.get().strip())
            exposure = validate_exposure(exposure_raw)
            timeout_s = self._parse_capture_timeout(seconds)
            effective_timeout = estimate_capture_timeout_s(seconds) if timeout_s is None else timeout_s
        except ValueError as exc:
            messagebox.showerror("参数错误", str(exc))
            return

        with self._board_lock:
            if self._capture_in_flight:
                messagebox.showwarning(
                    "已有录制任务运行中",
                    "当前已有板端录制任务正在执行，请等待明确回执后再操作，避免并发冲突或盲目重试。",
                )
                return
            self._capture_in_flight = True

        self._set_capture_buttons_state(False)
        self._log_board(
            f"[J4 ADB] 启动录制: case={case_name}, seconds={seconds:g}, exposure={exposure}, timeout={effective_timeout:g}s"
        )

        def _worker() -> None:
            try:
                res = self.adb_ctrl.run_adb_capture(
                    board_dir=board_dir,
                    result_root=result_root,
                    case_name=case_name,
                    device=device,
                    seconds=seconds,
                    exposure=exposure,
                    adb_serial=serial,
                    timeout_s=timeout_s,
                    log_callback=self._log_board,
                    fast=True,
                )
                if res.get("success"):
                    self._log_board(
                        f"J4 ADB 录制完成: {res.get('saved_path') or res.get('remote_output')}"
                    )
                else:
                    detail = (
                        res.get("error")
                        or res.get("stderr")
                        or res.get("stdout")
                        or f"returncode={res.get('returncode')}"
                    ).strip()
                    self._log_board(f"[录制失败] {detail}")
                    title = "J4 ADB 录制超时（请勿盲目重试）" if res.get("timed_out") or res.get("retry_blocked") else "J4 ADB 录制失败"
                    self.root.after(0, lambda t=title, d=detail: messagebox.showerror(t, d))
            except Exception as exc:
                self._log_board(f"[录制异常] {exc}")
                self.root.after(0, lambda e=str(exc): messagebox.showerror("J4 ADB 录制异常", e))
            finally:
                with self._board_lock:
                    self._capture_in_flight = False
                self._set_capture_buttons_state(True)

        threading.Thread(target=_worker, daemon=True).start()

    def on_serial_capture(self) -> None:
        port = self.serial_port_var.get().strip()
        if not port:
            messagebox.showwarning("未选择串口", "请先刷新并选择 J3 串口。")
            return
        board_dir = self.board_dir_var.get().strip()
        result_root = self.result_root_var.get().strip()
        case_name = self.case_name_var.get().strip()
        device = self.cam_device_var.get().strip()
        exposure_raw = self.exposure_var.get().strip()
        try:
            seconds = float(self.rec_seconds_var.get().strip())
            baud = int(self.baud_var.get().strip())
            exposure = validate_exposure(exposure_raw)
            timeout_s = self._parse_capture_timeout(seconds)
            effective_timeout = estimate_capture_timeout_s(seconds) if timeout_s is None else timeout_s
        except ValueError as exc:
            messagebox.showerror("参数错误", str(exc))
            return

        with self._board_lock:
            if self._capture_in_flight:
                messagebox.showwarning(
                    "已有录制任务运行中",
                    "当前已有板端录制任务正在执行，请等待明确回执后再操作，避免并发冲突或盲目重试。",
                )
                return
            self._capture_in_flight = True

        self._set_capture_buttons_state(False)
        self._log_board(
            f"[J3 串口] 启动录制: port={port}, case={case_name}, seconds={seconds:g}, exposure={exposure}, timeout={effective_timeout:g}s"
        )

        def _worker() -> None:
            try:
                res = self.serial_ctrl.run_capture(
                    port=port,
                    board_dir=board_dir,
                    result_root=result_root,
                    case_name=case_name,
                    device=device,
                    seconds=seconds,
                    exposure=exposure,
                    baudrate=baud,
                    timeout_s=timeout_s,
                    log_callback=self._log_board,
                    fast=True,
                )
                if res.get("success"):
                    self._log_board(f"J3 串口录制成功: {res.get('saved_path') or res.get('remote_output')}")
                else:
                    msg = res.get("error") or (
                        f"J3 串口录制未确认成功 (recording_saved={res.get('recording_saved_marker')}, exit_code={res.get('exit_code')})"
                    )
                    self._log_board(f"[失败] {msg}")
                    title = "J3 串口录制超时（请勿盲目重试）" if res.get("timed_out") or res.get("retry_blocked") else "J3 串口录制失败"
                    self.root.after(0, lambda t=title, m=msg: messagebox.showerror(t, m))
            except Exception as exc:
                self._log_board(f"[串口异常] {exc}")
                self.root.after(0, lambda e=str(exc): messagebox.showerror("J3 串口异常", e))
            finally:
                with self._board_lock:
                    self._capture_in_flight = False
                self._set_capture_buttons_state(True)

        threading.Thread(target=_worker, daemon=True).start()

    def _pull_board_record(self, remote_dir, local_parent, case_name, serial):
        result = self.adb_ctrl.pull_and_verify_case(
            remote_case_dir=remote_dir, local_parent_dir=local_parent, case_name=case_name,
            adb_serial=serial, log_callback=self._log_board,
        )
        if not result.get("success"):
            raise RuntimeError(result.get("error") or json.dumps(result, ensure_ascii=False))
        local_dir = Path(result["local_case_dir"])
        self._log_board(f"取回并核验通过，保存到 {local_dir}")
        timing_path = local_dir / "timing.json"
        if timing_path.is_file():
            try:
                timing = json.loads(timing_path.read_text(encoding="utf-8"))
                if timing.get("stages_overlap"):
                    fps = timing["summary_ms"]["steady_state"]["fps"]
                    if fps is not None:
                        self._log_board(f"板端分析 {timing['pair_count']} 对，稳态 {float(fps):.2f} 对/秒")
            except (OSError, KeyError, TypeError, ValueError, AttributeError) as exc:
                self._log_board(f"计时文件读取失败，{exc}")
        case = load_case_file(local_dir)
        self.root.after(0, lambda: self.load_case_data(case))

    def on_adb_replay(self) -> None:
        source = self.board_input_var.get().strip()
        if not source:
            messagebox.showwarning("缺少录像路径", "请输入板端已有的录像清单或录制目录。")
            return
        board = self.board_dir_var.get().strip()
        results = self.result_root_var.get().strip()
        case_name = self.case_name_var.get().strip()
        local_parent = self.pull_local_dir_var.get().strip()
        serial = self.adb_serial_var.get().strip() or None
        with self._board_lock:
            if self._capture_in_flight:
                return
            self._capture_in_flight = True
        self._set_capture_buttons_state(False)

        def worker() -> None:
            try:
                remote = self.adb_ctrl.run_adb_replay(source, board, results, case_name, serial, self._log_board)
                self._pull_board_record(remote, local_parent, case_name, serial)
            except Exception as exc:
                self._log_board(f"[板端录像分析] {exc}")
                self.root.after(0, lambda e=str(exc): messagebox.showerror("板端录像分析失败", e))
            finally:
                with self._board_lock:
                    self._capture_in_flight = False
                self._set_capture_buttons_state(True)

        threading.Thread(target=worker, daemon=True).start()

    def on_adb_pull(self) -> None:
        result_root = self.result_root_var.get().strip().rstrip("/")
        case_name = self.case_name_var.get().strip()
        remote_dir = f"{result_root}/{case_name}"
        local_parent = self.pull_local_dir_var.get().strip()
        serial = self.adb_serial_var.get().strip() or None

        def _worker() -> None:
            try:
                self._pull_board_record(remote_dir, local_parent, case_name, serial)
            except Exception as exc:
                self._log_board(f"[取回异常] {exc}")
                self.root.after(0, lambda e=str(exc): messagebox.showerror("J4 取回异常", e))

        threading.Thread(target=_worker, daemon=True).start()

    # ------------------------------------------------------------------
    # 四维验证视图
    # ------------------------------------------------------------------
    def _refresh_four_dim_panel(self) -> None:
        self.cfg = load_v2_config(self.cfg.app_root)
        self._refresh_header_status()
        if self._last_board_zip_report is None and self.cfg.board_zip_path.is_file():
            self._last_board_zip_report = verify_board_zip(self.cfg.board_zip_path, app_root=self.cfg.app_root).to_dict()
        report = build_four_dim_validation(
            self.cfg,
            active_case=self.active_case,
            serial_ports=self._last_serial_ports,
            adb_devices=self._last_adb_devices,
            board_zip_report=self._last_board_zip_report,
        )
        self.val_text.delete("1.0", tk.END)
        self.val_text.insert(tk.END, json.dumps(report, ensure_ascii=False, indent=2))

    def on_export_validation_json(self) -> None:
        dest = filedialog.asksaveasfilename(
            title="导出四维验证记录 JSON",
            defaultextension=".json",
            initialfile="v2_desktop_validation.json",
            filetypes=[("JSON", "*.json")],
        )
        if not dest:
            return
        report = build_four_dim_validation(
            self.cfg,
            active_case=self.active_case,
            serial_ports=self._last_serial_ports,
            adb_devices=self._last_adb_devices,
            board_zip_report=self._last_board_zip_report,
        )
        Path(dest).write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self._set_status(f"已导出四维验证报告: {dest}")

    def on_close(self) -> None:
        self.stop_play()
        self._release_video()
        self.root.destroy()


def launch_workbench(app_root: Path | None = None, initial_case: Path | None = None) -> int:
    root = tk.Tk()
    StereoWorkbenchApp(root, app_root=app_root, initial_case=initial_case)
    root.mainloop()
    return 0
