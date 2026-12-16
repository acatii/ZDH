"""血蓝条 ROI/HSV 配置：唯一解析入口 + 出厂预设 + 显式校验。

只做配置解析与校验，不读画面、不做任何决策。所有非法输入一律抛出带中文说明的
ValueError，绝不静默退回猜测值（铁律 4：零静默失败）。

配置形态（JSON 或命令行）：
    hp_roi / mp_roi: [x, y, w, h]（像素，相对游戏客户区左上角）
    hp_hsv / mp_hsv: [[h_min, s_min, v_min], [h_max, s_max, v_max]]（OpenCV 口径）

命令行文本格式：
    --hp-roi 700,1010,520,16
    --hp-hsv 0,150,120,10,255,255
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

ROI_LENGTH = 4
HSV_LENGTH = 6
HSV_H_MAX = 179
HSV_SV_MAX = 255


def _as_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} 必须是整数：{value!r}")
    return int(value)


def parse_roi(text: str) -> tuple[int, int, int, int]:
    """把 "x,y,w,h" 文本解析为 ROI 四元组；格式非法时抛出中文错误。"""
    parts = [part.strip() for part in str(text).split(",")]
    if len(parts) != ROI_LENGTH:
        raise ValueError(f"ROI 必须是 4 个整数（x,y,w,h）：{text!r}")
    try:
        values = tuple(int(part) for part in parts)
    except ValueError as exc:
        raise ValueError(f"ROI 含非整数字段：{text!r}") from exc
    return _validate_roi(values, "ROI")


def parse_hsv_range(
    text: str,
) -> tuple[tuple[int, int, int], tuple[int, int, int]]:
    """把 "h,s,v,h,s,v" 文本解析为 HSV 上下界；格式或取值范围非法时显式报错。"""
    parts = [part.strip() for part in str(text).split(",")]
    if len(parts) != HSV_LENGTH:
        raise ValueError(
            f"HSV 必须是 6 个整数（h_min,s_min,v_min,h_max,s_max,v_max）：{text!r}"
        )
    try:
        values = tuple(int(part) for part in parts)
    except ValueError as exc:
        raise ValueError(f"HSV 含非整数字段：{text!r}") from exc
    return _validate_hsv((values[:3], values[3:]), "HSV")


def _validate_roi(values: Any, name: str) -> tuple[int, int, int, int]:
    if not isinstance(values, (list, tuple)) or len(values) != ROI_LENGTH:
        raise ValueError(f"{name} 必须是 4 个整数 [x, y, w, h]：{values!r}")
    x, y, w, h = (_as_int(value, name) for value in values)
    if x < 0 or y < 0:
        raise ValueError(f"{name} 的 x/y 不得为负：{values!r}")
    if w <= 0 or h <= 0:
        raise ValueError(f"{name} 的宽高必须为正：{values!r}")
    return (x, y, w, h)


def _validate_hsv(
    values: Any, name: str
) -> tuple[tuple[int, int, int], tuple[int, int, int]]:
    if not isinstance(values, (list, tuple)) or len(values) != 2:
        raise ValueError(f"{name} 必须是 [下界, 上界] 两组三通道值：{values!r}")
    lower_raw, upper_raw = values
    if (
        not isinstance(lower_raw, (list, tuple))
        or not isinstance(upper_raw, (list, tuple))
        or len(lower_raw) != 3
        or len(upper_raw) != 3
    ):
        raise ValueError(f"{name} 的上下界都必须是 3 个整数：{values!r}")
    lower = tuple(_as_int(value, name) for value in lower_raw)
    upper = tuple(_as_int(value, name) for value in upper_raw)
    for label, triple in (("下界", lower), ("上界", upper)):
        hue, sat, val = triple
        if not (0 <= hue <= HSV_H_MAX):
            raise ValueError(f"{name} {label} H 必须在 0~{HSV_H_MAX}：{triple}")
        if not (0 <= sat <= HSV_SV_MAX) or not (0 <= val <= HSV_SV_MAX):
            raise ValueError(f"{name} {label} S/V 必须在 0~{HSV_SV_MAX}：{triple}")
    if any(lo > hi for lo, hi in zip(lower, upper)):
        raise ValueError(f"{name} 下界不得大于上界：{lower} > {upper}")
    return (lower, upper)


@dataclass(frozen=True, slots=True)
class VitalsProfile:
    """一份完整的血蓝读取配置（ROI + HSV），只读。"""

    hp_roi: tuple[int, int, int, int]
    hp_hsv_range: tuple[tuple[int, int, int], tuple[int, int, int]]
    mp_roi: tuple[int, int, int, int]
    mp_hsv_range: tuple[tuple[int, int, int], tuple[int, int, int]]

    def __post_init__(self) -> None:
        object.__setattr__(self, "hp_roi", _validate_roi(self.hp_roi, "hp_roi"))
        object.__setattr__(
            self, "hp_hsv_range", _validate_hsv(self.hp_hsv_range, "hp_hsv")
        )
        object.__setattr__(self, "mp_roi", _validate_roi(self.mp_roi, "mp_roi"))
        object.__setattr__(
            self, "mp_hsv_range", _validate_hsv(self.mp_hsv_range, "mp_hsv")
        )

    @classmethod
    def from_mapping(cls, data: Any, *, name: str = "vitals") -> VitalsProfile:
        """从 JSON 对象构造；缺字段或出现未知字段都显式报错。"""
        if not isinstance(data, dict):
            raise ValueError(f"{name} 必须是对象：{data!r}")
        allowed = {"hp_roi", "hp_hsv", "hp_hsv_range", "mp_roi", "mp_hsv", "mp_hsv_range"}
        unknown = sorted(set(data) - allowed)
        if unknown:
            raise ValueError(f"{name} 含未知字段：{unknown}")
        hp_hsv = data.get("hp_hsv", data.get("hp_hsv_range"))
        mp_hsv = data.get("mp_hsv", data.get("mp_hsv_range"))
        missing = [
            key
            for key, value in (
                ("hp_roi", data.get("hp_roi")),
                ("hp_hsv", hp_hsv),
                ("mp_roi", data.get("mp_roi")),
                ("mp_hsv", mp_hsv),
            )
            if value is None
        ]
        if missing:
            raise ValueError(f"{name} 缺少必填字段：{missing}")
        return cls(
            hp_roi=_validate_roi(data["hp_roi"], "hp_roi"),
            hp_hsv_range=_validate_hsv(hp_hsv, "hp_hsv"),
            mp_roi=_validate_roi(data["mp_roi"], "mp_roi"),
            mp_hsv_range=_validate_hsv(mp_hsv, "mp_hsv"),
        )

    def to_mapping(self) -> dict[str, Any]:
        """导出为可写入 JSON 的朴素结构（便于生成配置模板）。"""
        return {
            "hp_roi": list(self.hp_roi),
            "hp_hsv": [list(self.hp_hsv_range[0]), list(self.hp_hsv_range[1])],
            "mp_roi": list(self.mp_roi),
            "mp_hsv": [list(self.mp_hsv_range[0]), list(self.mp_hsv_range[1])],
        }


# 出厂预设：按 1920×1080 窗口底部中央的血蓝条估计。
# 不同分辨率/UI 缩放必须用 --hp-roi/--hp-hsv 或配置文件校准，否则会显式提示血量未知。
DEFAULT_VITALS = VitalsProfile(
    hp_roi=(700, 1010, 520, 16),
    hp_hsv_range=((0, 150, 120), (10, 255, 255)),
    mp_roi=(700, 1032, 520, 16),
    mp_hsv_range=((100, 120, 120), (130, 255, 255)),
)
