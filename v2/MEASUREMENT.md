# v2 测量、运动学与历史回放规格（MEASUREMENT）

本文档说明 `v2/measure.py` 与 `v2/legacy.py` 的数学定义、坐标参考帧区分、身份与有效性状态、保留阈值以及历史回放解析规范。所有核心算法基于 `numpy`、`cv2` 与 Python 标准库从零实现，参照 `app/algorithms`、`app/rk/calibration.json`、`source/native` 轨迹核与 `C:/FPGA competition/code/data` 实测样例制定规格。

## 1. 模块接口

### 1.1 在线逐帧测量：`v2/measure.py`

```python
from measure import Measurement

m = Measurement(calibration_path)
result = m.update(pair_id, time_s, left, right)
```

- `calibration_path`：立体标定 JSON 路径（例如 `v2/calibration.json` 或 `app/rk/calibration.json`）。构造时计算文件 SHA-256，并对内参、畸变、外参、水平基线、极线矫正（`cv2.stereoRectify(..., CALIB_ZERO_DISPARITY, alpha=0)`）与 `Q` 矩阵做完整性校验。
- `pair_id`：非负单调递增整数帧对编号。
- `time_s`：非负单调递增采样时间（秒，有限浮点）；内部同步保留 `timestamp_ns = round(time_s * 1e9)`。
- `left` / `right`：左右眼检测列表，每项为 `{"label": "ball"|"hand"|"racket", "confidence": float, "xyxy": [x1, y1, x2, y2]}`（原始 `1280×720` 单眼像素坐标）。
- 返回值：严格可通过 `json.dumps(..., allow_nan=False)` 序列化的 JSON `dict`（不含 `NaN`/`Infinity`）。

### 1.2 历史回放解析：`v2/legacy.py`

```python
from legacy import load_legacy

case = load_legacy(path, verify_hashes=True)
```

- `path`：支持历史记录目录（如 `serve_01`、`serve_02`、`serve_16`）、`app-run-receipt.json`、`input/manifest.json`、`frames.jsonl` 或 v2 `case.json`。
- 返回值：顶层包含 `"pairs"` 列表的 JSON 安全 `dict`，每行必含：
  - `pair_id`（`int`）
  - `timestamp_ns`（`int`）
  - `eyes`：`{"left": [...], "right": [...]}`，历史 `[x, y, w, h]`（`bbox` + `class`）自动转换为 v2 `{"label", "confidence", "xyxy"}` 并按置信度降序排列，可直接作为 `Measurement.update(...)` 输入
  - `measurement`（合并 `measurement-updates.jsonl` 中的 `measurement_revision`、补充诊断世界坐标标注并执行 `observed`/`predicted`/`invalid` 坐标隔离后的 `dict`）
  - `file`（相对记录根目录的 POSIX 路径，执行目录边界校验防止路径穿越；若实际图像文件存在且 `verify_hashes=True`，逐文件校验 SHA-256；历史包省略 JPEG 时保留 `file_exists=False`）
- 顶层同时保留 `case`、`original_case`（若存在 `index.json` 映射）、`version`、`calibration_sha256`、`coordinate_frame`、`diagnostic_world`、`world_frame_id`、`eye_order`、`release`、`calibration_boundaries` 与 `summary`。

## 2. 参考帧与诊断世界坐标区分

`load_calibration` 严格区分三种坐标参考帧，绝不将 `left_camera` 或诊断外参混同为经认证的球台世界坐标系：

| 标定文件条件 | `coordinate_frame` | `world_transform_available` | `diagnostic_world` | `world_pose_source` | 坐标输出与重力事件 |
| --- | --- | --- | --- | --- | --- |
| 存在合法 `world_pose` | `"world"` | `True` | `False` | `"world_pose"` | `camera_xyz_m` + `world_xyz_m`；`diagnostic_world_xyz_m = None`；启用抛球事件与拟合 |
| `world_pose` 为空且存在合法 `diagnostic_world_pose`（如当前冻结标定 `opposite-sideline-net-upright-20261022`） | `"diagnostic_world"` | `True` | `True` | `"diagnostic_world_pose"` | `camera_xyz_m` + `world_xyz_m` + `diagnostic_world_xyz_m`；`accuracy_validated = False`；启用诊断重力坐标下的抛球事件与拟合 |
| 两者均为空 | `"left_camera"` | `False` | `False` | `None` | 仅输出 `camera_xyz_m` 并在相机系跟踪；`world_xyz_m` 与 `diagnostic_world_xyz_m` 均为 `None`；`events.status = "unavailable"`, `reason = "world_pose_unavailable"` |

相机坐标与世界/诊断世界坐标的刚体变换关系为：

$$\mathbf{p}_{\text{world}} = \mathbf{R}_{cw}^\top (\mathbf{p}_{\text{cam}} - \mathbf{t}_{cw}), \qquad \mathbf{p}_{\text{cam}} = \mathbf{R}_{cw}\,\mathbf{p}_{\text{world}} + \mathbf{t}_{cw}$$

其中诊断世界系 `opposite-sideline-net-upright-20261022` 定义为：原点在球网平面（$Y=0$）与桌面长边交点，桌面 $Z=0$，$+Z$ 竖直向上，满足 $\mathbf{X} \times \mathbf{Y} = \mathbf{Z}$。

## 3. 双目几何与对应匹配

1. **像素提取与去重**：按置信度 $\ge 0.10$ 过滤合法框（在 `[0, 1280] × [0, 720]` 内且 $x_2 > x_1, y_2 > y_1$），球心取框中心 $((x_1+x_2)/2, (y_1+y_2)/2)$，等效直径 $d = \sqrt{(x_2-x_1)(y_2-y_1)}$，同眼去重半径 `2.0 px`，单眼最多保留 `8` 个球候选。
2. **双目三角化与门控**：
   - 左右等效直径比 $\max(d_L, d_R)/\min(d_L, d_R) \le 2.0$；
   - 去畸变并极线矫正（`cv2.undistortPoints(..., R=R1/R2, P=P1/P2)`），极线误差 $|y_{r,L} - y_{r,R}| \le 3.0\text{ px}$（由 `v2/version.json` `measurement.epipolar_px` 管理），水平视差 $x_{r,L} - x_{r,R} \ge 0.5\text{ px}$；
   - `cv2.triangulatePoints(P1, P2, ...)` 还原矫正系 3D 点并转回左相机系 $\mathbf{p}_{\text{cam}} = \mathbf{R}_1^\top \mathbf{p}_{\text{rect}}$，检验左右相机深度 $0.1 \le z_{\text{cam}} \le 15.0\text{ m}$ 且 $z_{\text{rcam}} \ge 0.1\text{ m}$；
   - 重投影至左右原图均须落入图像内，最大重投影误差 $\le 5.0\text{ px}$；
   - 使用中心差分（$\epsilon = 10^{-3}\text{ px}$）数值雅可比 $\mathbf{J} \in \mathbb{R}^{3\times 4}$ 与检测框像素标准差 $\sigma_{\text{px}} = 2.0\text{ px}$ 计算观测协方差 $\boldsymbol{\Sigma} = \mathbf{J}\,\text{diag}(\sigma_L^2,\sigma_L^2,\sigma_R^2,\sigma_R^2)\,\mathbf{J}^\top + 10^{-8}\mathbf{I}_3$。
3. **对应消歧**：基础几何代价 $\text{cost} = e_{\text{epi}}/3 + e_{\text{reproj}}/5 + |\ln(d_L/d_R)|$。若存在有效卡尔曼投影预测且有候选落在双目 `24.0 px` 门内，则在门内加权 $(d_L+d_R)/24$ 优选；若两个不同 3D 候选间距 $> 0.01\text{ m}$ 且代价差 $< 0.15$，按 `ambiguous_stereo_pairs` 拒收。

## 4. 身份状态与 `observed` / `predicted` / `invalid` 隔离

每帧输出均携带 `version`、`pair_id`、`time_s`、`timestamp_ns`、`reference_id`、`reference_valid`、`calibration_sha256`、`eyes` 与三态标识：

- **`observed`**：当帧双目三角化有效且通过卡尔曼马氏门控（或经 3 帧连贯重捕获）；`camera_xyz_m`（及世界/诊断世界系下的 `world_xyz_m` / `diagnostic_world_xyz_m`）与 `filtered_xyz_m` 有效。
- **`predicted`**：当帧无有效观测或单帧离群被门控拒收（`outlier_rejected`），但活跃轨迹仍在 `max_gap_s = 0.25 s` 内；仅填充 `predicted_xyz_m` 与 `left/right_prediction_pixel`，`camera_xyz_m`、`world_xyz_m`、`diagnostic_world_xyz_m` 严格为 `None`，且**绝不进入轨迹拟合**（`predictions_used_for_fit = False`）。
- **`invalid`**：无有效观测且无有效先验（未初始化或超 `0.25 s` 触发 `gap_reset`）；所有三维位置字段均为 `None`。

## 5. 6-DOF 卡尔曼跟踪

状态量 $\mathbf{s} = [x, y, z, v_x, v_y, v_z]^\top$，重力仅在重力对齐世界系且处于自由飞行段时施加（$b_z = -\frac{1}{2}g\Delta t^2, b_{v_z} = -g\Delta t, g = 9.80665\text{ m/s}^2$）：

- 持球转自由飞行首帧按位移初始化速度，避免起抛冲量被门控误拒；
- 马氏距离门限 $d^2 = \boldsymbol{\nu}^\top \mathbf{S}^{-1}\boldsymbol{\nu} \le 16.27$（$\chi^2_{3,0.999}$），采用 Joseph 形式更新协方差；
- 连续 3 帧门外但时空连贯（$0 < \Delta t \le 0.08\text{ s}$ 且速度 $< 15\text{ m/s}$）触发 `reacquired_after_three_observations` 并递增 `track_id`；
- 确认球拍击球突变后调用速度重置，跟踪击球后新轨迹。

## 6. 释放、速度、角度与抛高

在重力对齐世界系（`world` 或 `diagnostic_world`）下运行在线事件窗（上限 `256` 帧 / `4.0 s`，连续 `3` 帧低速持球自动开启新发球事件）：

1. **手/拍近邻与事件状态**：像素点到框欧氏距离 $\le 18.0\text{ px}$ 判定 `near_hand` / `near_racket`。
   - 粗离手区间：由 `near_hand` 转为分离（`hand_known and not near_hand`），且前后帧间隔 $\le 0.08\text{ s}$、连续两步 $v_z > 0.25\text{ m/s}$。
   - 最高点：自由飞行中 $v_z$ 首次由正转非正，拟合后再用抛物线解析最高点回查观测区间。
   - 重接取消（`cancelled`）：过最高点后连续 2 帧 `near_hand` 且速度 $< 0.25\text{ m/s}$；或全程持续持球未离手。
   - 球拍击球（`contact`）：过最高点且 `near_racket`，前后 2 帧观测（各 $\le 0.16\text{ s}$）速度跳变 $\|\mathbf{v}_{\text{after}} - \mathbf{v}_{\text{before}}\| > 1.2 + 2\sigma/\min(\Delta t_b, \Delta t_a)$。
2. **自由飞行段抛物线拟合**：仅使用实测且通过跟踪门控的观测点（$N \ge 6$、跨度 $\ge 0.08\text{ s}$、无 $> 0.08\text{ s}$ 断档、最高点后最多取 `4` 帧防止未检球拍击球拉偏）。经 8 轮 Huber IRLS 拟合线性 $x(t), y(t)$ 与二次 $z(t) = z_0 + z_1 t + z_2 t^2$，要求 $z_2 < -0.1\text{ m/s}^2$、最高点 $t_{\text{apex}} = -z_1/(2z_2)$ 严格落在观测时间窗内、加权残差 RMS $\le 0.03\text{ m}$。
3. **离手时刻分层解析**：
   - **运动学变点（`kinematic_changepoint`）**：在最高点前连续观测段上遍历 $k \in [4, N_{\text{pre}}-7]$，用 10 轮 Huber IRLS 拟合分段 $C^1$ 接触-弹道模型 $[1, u, u_-^2, u_-^3]$，约束托举加速度 $a_{z,\text{pre}} = -g + 2c_{2,z} \ge -g$、离手竖直速度 $v_z > 0$、加权 RMS $\le 0.03\text{ m}$ 且不晚于手框分离结束时刻（无手框事件时额外叠加 `BIC > 0`、`LOO <= 2` 帧与非边界约束）。
   - **持球高度交点 / 区间中点（`held_height_intersection` / `interval_midpoint`）**：当前段点数不足以建立运动学变点时，沿用 `events.cpp` 交点求解与高度包络 `[height_low_m, height_high_m]`，并标记 `measurement_estimated = True`。
   - **可见飞行 / Best-Effort 估算**：无手框释放证据时保留 `release_valid = False`、`measurement_estimated = True`，区分 `first_visible_ascending_point` 与 `visible_span`。
4. **物理量计算**：

$$H = z_{\text{apex}} - z_{\text{release}}, \qquad \theta_{\text{chord}} = \operatorname{atan2}\!\left(\sqrt{(x_{\text{apex}}-x_{\text{release}})^2 + (y_{\text{apex}}-y_{\text{release}})^2},\; H\right) \cdot \frac{180}{\pi}$$

$$\mathbf{v}_{\text{release}} = \begin{bmatrix} x_1 \\ y_1 \\ z_1 + 2 z_2 \Delta t_{\text{release}} \end{bmatrix}, \qquad v_{\text{release}} = \|\mathbf{v}_{\text{release}}\|_2, \qquad \theta_{\text{vel}} = \operatorname{atan2}\!\left(\sqrt{v_x^2 + v_y^2},\; v_z\right) \cdot \frac{180}{\pi}$$

## 7. 保留的原阈值清单

| 参数 | 阈值 | 来源规格 |
| --- | --- | --- |
| 图像尺寸 | `1280 × 720` | `app/rk/calibration.json`, `v2/version.json` |
| 检测置信度（球/手/拍） | `>= 0.10` | `v2/version.json`, `app/rk/model-config-int8.json`, `event_diagnostic.hpp` |
| 单眼候选上限 / 去重 | `8` / `2.0 px` | `geometry.cpp`, `ball_measurement.hpp` |
| 极线 / 重投影 / 最小视差 | `3.0 px` / `5.0 px` / `0.5 px` | `module.cpp`, `stereo.cpp`, `v2/version.json` |
| 深度范围 / 直径比 | `[0.1, 15.0] m` / `<= 2.0` | `geometry.cpp`, `observed_flight.py` |
| 预测投影门 / 歧义阈值 | `24.0 px` / `0.01 m & 0.15 cost` | `geometry.cpp` |
| 框中心像素标准差 | `2.0 px` | `geometry.cpp`（reduced observation scale）, `v2/version.json` |
| 重力 / 最大间隔 / 马氏门 | `9.80665 m/s²` / `0.25 s` / `16.27` | `trajectory.hpp`, `tracking.cpp` |
| 过程加速度噪声 / 初始速度方差 | `4.0 m/s²` / `25.0 (m/s)²` | `trajectory.hpp`, `tracking.cpp` |
| 连续重捕获 | `3` 帧，`dt <= 0.08 s`，`v < 15 m/s` | `tracking.cpp` |
| 近手近拍 / 上升速度 / 击球跳变 | `18.0 px` / `0.25 m/s` / `1.2 m/s` | `trajectory.hpp`, `events.cpp`, `motion_recovery.py` |
| 观测断档 / 拟合点数 / 时长 / RMS | `0.08 s` / `>= 6` / `>= 0.08 s` / `<= 0.03 m` | `events.cpp`, `observed_flight.py` |
| 凹性 / 过顶点拟合点数 | `z2 < -0.1` / `4` 帧 | `events.cpp` |
| 变点搜索边界 / RMS / LOO | 前 `>= 4`、后 `>= 6` / `<= 0.03 m` / `<= 2` 帧 | `release_motion.py`, `motion_recovery.py` |

## 8. 验证范围说明

本地单元测试（`v2/test_measure.py`）覆盖 PC 离线几何闭环、阈值门控、状态分离、合成运动学真值与历史样本（`serve_01`、`serve_02`、`serve_16`）解析回放；硬件端实机采集、RKNN/FPGA 实时链路与独立物理精度标定不在本离线单测范围内，需按实际测试记录另行归档。
