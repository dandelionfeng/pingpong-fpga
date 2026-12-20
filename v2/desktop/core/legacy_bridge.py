"""历史数据桥接模块：严格调用 v2/legacy.py 的 load_legacy(path)，不维护重复解析或假数据。"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any

from .config import find_app_root
from .schema import normalize_case_dict


def _load_v2_legacy_module(app_root: Path | None = None):
    root = find_app_root(app_root)
    legacy_py = root / "v2" / "legacy.py"
    if not legacy_py.is_file():
        raise FileNotFoundError(
            f"未找到历史回放模块 {legacy_py}。请确认 v2/legacy.py 已就位后再加载旧样例。"
        )

    v2_dir = str(legacy_py.parent.resolve())
    inserted = False
    if v2_dir not in sys.path:
        sys.path.insert(0, v2_dir)
        inserted = True
    try:
        spec = importlib.util.spec_from_file_location("v2_legacy_runtime", str(legacy_py))
        if spec is None or spec.loader is None:
            raise ImportError(f"无法为 {legacy_py} 创建模块加载规范")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        if inserted and v2_dir in sys.path:
            sys.path.remove(v2_dir)


def load_legacy_case(path: str | Path, app_root: Path | None = None) -> dict[str, Any]:
    """调用 v2/legacy.py 的 load_legacy(path)，完整保留逐帧测量状态与原始元数据。"""
    target = Path(path)
    module = _load_v2_legacy_module(app_root)
    fn = getattr(module, "load_legacy", None)
    if not callable(fn):
        raise AttributeError("v2/legacy.py 缺少公开函数 load_legacy(path)")

    raw_result = fn(target)
    if not isinstance(raw_result, dict) or not isinstance(raw_result.get("pairs"), list):
        raise ValueError("v2/legacy.py load_legacy(path) 返回值必须为包含顶层 'pairs' 列表的对象")

    case_dir = target if target.is_dir() else target.parent
    normalized = normalize_case_dict(raw_result, case_dir=case_dir)
    normalized["_case_dir"] = str(case_dir.resolve())
    normalized["_source_mode"] = "legacy"
    return normalized
