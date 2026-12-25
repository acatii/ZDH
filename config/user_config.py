"""可视化配置页的持久化模型：UI 字段的唯一入口 + 统一校验 + 原子落盘。

只做配置读写与校验，不创建任何窗口、不读画面、不调用硬件。配置页（tools/config_ui.py）
与启动入口（run_bot.py）都从这里取同一份 schema，避免出现第二套字段与校验规则。

文件形态（config/user_config.json）：
    {
      "schema_version": 1,
      "window_title": "MapleStory",
      "serial_port": "COM3",
      "vitals": {"hp_roi": [...], "hp_hsv": [[...], [...]], ...},
      "map": "maps/default_map.json",
      "skills": "config/skills/warrior.json",
      "physics": "config/physics_profile.json",
      "detect_interval": 3,
      "safety": {
        "potion_hp_threshold": 0.45,
        "emergency_hp_threshold": 0.15
      }
    }

约定（铁律 4：零静默失败）：
- 非法输入一律抛出带中文说明的 ValueError，不猜测、不夹取；
- 保存前先完成全部校验，再写临时文件并原子替换，校验失败绝不碰原文件；
- 地图必须通过 MapTopology 连通性自检（ERROR 阻断），技能/物理档案复用既有加载器。
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from config.bot_config import (
    EMERGENCY_HP_GAP,
    MAX_POTION_THRESHOLD,
    MIN_EMERGENCY_HP_THRESHOLD,
    MIN_POTION_THRESHOLD,
    SUPPORTED_TARGET_FPS,
)
from config.physics_profile import (
    DEFAULT_PHYSICS_PATH,
    PhysicsProfile,
    load_physics_profile,
)
from config.skill_profile import (
    DEFAULT_SKILL_PATH,
    SKILL_STATUS_MEASURED,
    JobSkillProfile,
    load_job_profile,
)
from config.vitals import DEFAULT_VITALS, VitalsProfile
from spatial.topology import MapTopology

USER_CONFIG_SCHEMA_VERSION = 1
DEFAULT_USER_CONFIG_PATH = Path("config/user_config.json")
DEFAULT_MAP_PATH = Path("maps/default_map.json")
DEFAULT_WINDOW_TITLE = "MapleStory"
DEFAULT_DETECT_INTERVAL = 3
DEFAULT_TARGET_FPS = 60
DEFAULT_POTION_HP_THRESHOLD = 0.45
DEFAULT_EMERGENCY_HP_THRESHOLD = 0.15

_ALLOWED_TOP_LEVEL = frozenset(
    {
        "schema_version",
        "window_title",
        "serial_port",
        "vitals",
        "map",
        "skills",
        "physics",
        "detect_interval",
        "safety",
        "target_fps",
    }
)
_ALLOWED_SAFETY = frozenset({"potion_hp_threshold", "emergency_hp_threshold"})


def _require_text(value: Any, label: str) -> str:
    text = str(value).strip() if value is not None else ""
    if not text:
        raise ValueError(f"{label}不能为空，请填写后再保存")
    return text


def _require_ratio(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label}必须是 0~1 之间的小数：{value!r}")
    ratio = float(value)
    if not 0.0 <= ratio <= 1.0:
        raise ValueError(f"{label}必须落在 0%~100% 之间：{ratio:g}")
    return ratio


def _require_int(value: Any, label: str, *, minimum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{label}必须是整数：{value!r}")
    if value < minimum:
        raise ValueError(f"{label}必须 >= {minimum}：{value}")
    return int(value)


@dataclass(frozen=True, slots=True)
class MapInspection:
    """地图体检结果：只展示给用户看，不参与寻路决策。"""

    map_id: str
    node_count: int
    edge_count: int
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class SkillInspection:
    """技能档案体检结果：攻击技能数量与仍未实机标定的技能。"""

    attack_count: int
    unverified: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class UserConfig:
    """配置页保存的一份完整运行配置，只读。"""

    window_title: str = DEFAULT_WINDOW_TITLE
    serial_port: str = ""
    vitals: VitalsProfile = DEFAULT_VITALS
    map_path: str = str(DEFAULT_MAP_PATH)
    skill_path: str = str(DEFAULT_SKILL_PATH)
    physics_path: str = str(DEFAULT_PHYSICS_PATH)
    potion_hp_threshold: float = DEFAULT_POTION_HP_THRESHOLD
    emergency_hp_threshold: float = DEFAULT_EMERGENCY_HP_THRESHOLD
    detect_interval: int = DEFAULT_DETECT_INTERVAL
    #: 目标帧率档位：30 稳定省资源，60 时序更准（需要更快的主机）
    target_fps: int = DEFAULT_TARGET_FPS

    def __post_init__(self) -> None:
        object.__setattr__(self, "window_title", _require_text(self.window_title, "窗口标题"))
        object.__setattr__(self, "serial_port", str(self.serial_port or "").strip())
        if not isinstance(self.vitals, VitalsProfile):
            raise ValueError("血蓝配置必须是 VitalsProfile（请检查 hp/mp ROI 与 HSV）")
        object.__setattr__(self, "map_path", _require_text(self.map_path, "地图文件"))
        object.__setattr__(self, "skill_path", _require_text(self.skill_path, "技能文件"))
        object.__setattr__(self, "physics_path", _require_text(self.physics_path, "物理档案"))

        potion = _require_ratio(self.potion_hp_threshold, "喝药阈值")
        if not MIN_POTION_THRESHOLD <= potion <= MAX_POTION_THRESHOLD:
            raise ValueError(
                f"喝药阈值必须在 {MIN_POTION_THRESHOLD * 100:g}%~"
                f"{MAX_POTION_THRESHOLD * 100:g}% 之间：{potion * 100:g}%"
            )
        emergency = _require_ratio(self.emergency_hp_threshold, "紧急血量")
        if emergency > potion - EMERGENCY_HP_GAP:
            raise ValueError(
                f"紧急血量必须低于喝药阈值：紧急 {emergency * 100:g}% "
                f">= 喝药 {potion * 100:g}%。建议紧急血量设为喝药阈值的一半左右"
            )
        if emergency < MIN_EMERGENCY_HP_THRESHOLD:
            raise ValueError(
                f"紧急血量必须 >= {MIN_EMERGENCY_HP_THRESHOLD * 100:g}%：{emergency * 100:g}%"
            )
        object.__setattr__(self, "potion_hp_threshold", potion)
        object.__setattr__(self, "emergency_hp_threshold", emergency)
        object.__setattr__(
            self,
            "detect_interval",
            _require_int(self.detect_interval, "检测间隔", minimum=1),
        )
        fps = _require_int(self.target_fps, "目标帧率", minimum=1)
        if fps not in SUPPORTED_TARGET_FPS:
            raise ValueError(
                f"目标帧率只能选 {' 或 '.join(str(v) for v in SUPPORTED_TARGET_FPS)}：{fps}"
            )
        object.__setattr__(self, "target_fps", fps)

    # ---------------- 与既有运行配置的桥接 ----------------

    def safety_overrides(self) -> dict[str, float]:
        """转成 BotConfig.advanced 的 "分组.字段" 覆盖项，复用既有安全护栏。"""
        return {
            "safety.potion_hp_threshold": self.potion_hp_threshold,
            "safety.emergency_hp_threshold": self.emergency_hp_threshold,
        }

    def performance_overrides(self) -> dict[str, int]:
        """把帧率档位转成 BotConfig 覆盖项。"""
        return {"performance.target_fps": self.target_fps}

    def validate_files(self) -> tuple[str, ...]:
        """统一校验地图、技能与物理档案；返回非阻断性 WARNING 中文提示。"""
        warnings: list[str] = []
        map_result = inspect_map_file(self.map_path)
        warnings.extend(map_result.warnings)
        skill_result = inspect_skill_file(self.skill_path)
        if skill_result.unverified:
            warnings.append(
                "技能档案中仍有未实机标定的技能："
                + "、".join(skill_result.unverified)
                + "（射程/锁定为估计值，建议按 docs/calibration_guide.md 实测）"
            )
        warnings.extend(_validate_physics(self.physics_path))
        return tuple(warnings)

    # ---------------- JSON 序列化 ----------------

    def to_mapping(self) -> dict[str, Any]:
        """导出为可写入 JSON 的朴素结构（字段与 UI 一一对应）。"""
        return {
            "schema_version": USER_CONFIG_SCHEMA_VERSION,
            "window_title": self.window_title,
            "serial_port": self.serial_port,
            "vitals": self.vitals.to_mapping(),
            "map": self.map_path,
            "skills": self.skill_path,
            "physics": self.physics_path,
            "detect_interval": self.detect_interval,
            "target_fps": self.target_fps,
            "safety": {
                "potion_hp_threshold": self.potion_hp_threshold,
                "emergency_hp_threshold": self.emergency_hp_threshold,
            },
        }

    @classmethod
    def from_mapping(cls, data: Any, *, label: str = "配置文件") -> UserConfig:
        """从 JSON 对象构造；缺字段/未知字段/类型非法都显式报中文错误。"""
        if not isinstance(data, Mapping):
            raise ValueError(f"{label} 顶层必须是对象：{type(data).__name__}")
        unknown = sorted(set(str(key) for key in data) - _ALLOWED_TOP_LEVEL)
        if unknown:
            raise ValueError(f"{label} 含未知字段：{unknown}（支持：{sorted(_ALLOWED_TOP_LEVEL)}）")
        if "schema_version" not in data:
            raise ValueError(f"{label} 缺少 schema_version（当前要求 {USER_CONFIG_SCHEMA_VERSION}）")
        version = data.get("schema_version")
        if isinstance(version, bool) or not isinstance(version, int):
            raise ValueError(f"{label} 的 schema_version 必须是整数：{version!r}")
        if version != USER_CONFIG_SCHEMA_VERSION:
            raise ValueError(
                f"{label} 的 schema_version 不兼容：期望 {USER_CONFIG_SCHEMA_VERSION}，实际 {version}"
            )

        missing = [
            key
            for key in ("window_title", "vitals", "map", "skills", "detect_interval", "safety")
            if data.get(key) is None
        ]
        if missing:
            raise ValueError(f"{label} 缺少必填字段：{missing}")

        raw_safety = data.get("safety")
        if not isinstance(raw_safety, Mapping):
            raise ValueError(f"{label} 的 safety 必须是对象：{raw_safety!r}")
        unknown_safety = sorted(set(str(key) for key in raw_safety) - _ALLOWED_SAFETY)
        if unknown_safety:
            raise ValueError(f"{label} 的 safety 含未知字段：{unknown_safety}")
        missing_safety = [key for key in sorted(_ALLOWED_SAFETY) if raw_safety.get(key) is None]
        if missing_safety:
            raise ValueError(f"{label} 的 safety 缺少必填字段：{missing_safety}")

        return cls(
            window_title=data["window_title"],
            serial_port=str(data.get("serial_port") or ""),
            vitals=VitalsProfile.from_mapping(data["vitals"], name=f"{label} 的 vitals"),
            map_path=data["map"],
            skill_path=data["skills"],
            physics_path=str(data.get("physics") or DEFAULT_PHYSICS_PATH),
            potion_hp_threshold=raw_safety["potion_hp_threshold"],
            emergency_hp_threshold=raw_safety["emergency_hp_threshold"],
            detect_interval=data["detect_interval"],
            # 旧版配置页没有该字段：缺省按默认档位，不阻塞启动
            target_fps=data.get("target_fps", DEFAULT_TARGET_FPS),
        )


def default_user_config() -> UserConfig:
    """恢复默认：与内置 1280x720 预设、默认地图/技能/物理档案保持一致。"""
    return UserConfig()


def read_config_mapping(path: str | Path, *, label: str = "配置文件") -> dict[str, Any]:
    """读取 JSON 对象；缺失/解析失败/顶层不是对象都抛中文错误。"""
    resolved = Path(path)
    if not resolved.is_file():
        raise ValueError(f"{label}不存在：{resolved}；请用「浏览」重新选择或点「恢复默认」")
    try:
        data = json.loads(resolved.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"{label} JSON 解析失败：{resolved}（{exc}）") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{label}顶层必须是对象：{resolved}")
    return data


def is_user_config_mapping(data: Any) -> bool:
    """判断是否为配置页文件（旧版 default_bot.json 只有 vitals/detect_interval）。"""
    if not isinstance(data, Mapping) or "schema_version" not in data:
        return False
    return any(
        key in data for key in ("window_title", "serial_port", "map", "skills", "safety")
    )


def load_user_config(
    path: str | Path = DEFAULT_USER_CONFIG_PATH,
    *,
    require_exists: bool = False,
) -> UserConfig | None:
    """读取配置页文件；文件缺失时默认返回 None（交给启动入口回落默认）。"""
    resolved = Path(path)
    if not resolved.is_file():
        if require_exists:
            raise ValueError(f"配置文件不存在：{resolved}；请先运行配置页生成")
        return None
    data = read_config_mapping(resolved, label="用户配置")
    if not is_user_config_mapping(data):
        raise ValueError(
            f"用户配置不是配置页格式：{resolved}（缺少 schema_version/window_title 等字段）；"
            "请运行 python run_bot.py --config-ui 重新生成"
        )
    return UserConfig.from_mapping(data, label=str(resolved))


def save_user_config(
    config: UserConfig,
    path: str | Path = DEFAULT_USER_CONFIG_PATH,
) -> Path:
    """先全量校验再原子写入；失败时原文件保持不变，并抛出中文错误。"""
    if not isinstance(config, UserConfig):
        raise ValueError(f"待保存配置必须是 UserConfig：{type(config).__name__}")
    config.validate_files()
    resolved = Path(path)
    payload = json.dumps(config.to_mapping(), ensure_ascii=False, indent=2)
    temporary = resolved.with_name(resolved.name + ".tmp")
    try:
        resolved.parent.mkdir(parents=True, exist_ok=True)
        temporary.write_text(payload + "\n", encoding="utf-8")
        os.replace(temporary, resolved)
    except OSError as exc:
        try:
            temporary.unlink(missing_ok=True)
        except OSError as cleanup_exc:
            raise ValueError(
                f"保存配置失败：{resolved}（{exc}）；临时文件也未能清理：{cleanup_exc}"
            ) from exc
        raise ValueError(
            f"保存配置失败：{resolved}（{exc}）；请检查目录是否可写，原配置未被修改"
        ) from exc
    return resolved


# ---------------- 地图 / 技能 / 物理档案体检 ----------------


def inspect_map_file(
    path: str | Path,
    override_path: str | Path | None = None,
) -> MapInspection:
    """加载地图并做连通性自检；ERROR 一律抛出带修复提示的中文错误。"""
    resolved = Path(path)
    if not resolved.is_file():
        raise ValueError(
            f"地图文件不存在：{resolved}；请点「浏览」选择 maps/ 下的 JSON，"
            "或参考 maps/default_map.json 新建"
        )
    try:
        topology = MapTopology.from_files(
            str(resolved), str(override_path) if override_path else None
        )
    except FileNotFoundError as exc:
        raise ValueError(f"地图相关文件不存在：{exc}；请检查地图与 map_override 路径") from exc
    except (OSError, ValueError) as exc:
        raise ValueError(f"地图加载失败：{resolved}（{exc}）") from exc

    report = topology.validate_connectivity()
    if report.errors:
        details = "\n".join(
            f"  - [{issue.level}] {issue.code}：{issue.message}" for issue in report.errors
        )
        raise ValueError(
            f"地图体检未通过（{len(report.errors)} 个 ERROR）：\n{details}\n"
            "修复办法：运行 python tools/map_check.py --map "
            f"{resolved}，补齐缺失的爬绳/跳跃/传送边；详见 docs/map_schema.md"
        )
    warnings = tuple(
        f"[{issue.level}] {issue.code}：{issue.message}" for issue in report.warnings
    )
    return MapInspection(
        map_id=topology.map_id or report.map_id,
        node_count=len(topology.nodes),
        edge_count=len(topology.edges),
        warnings=warnings,
    )


def inspect_skill_file(path: str | Path) -> SkillInspection:
    """复用技能档案加载器做结构与数值校验，返回未标定技能清单。"""
    try:
        profile, statuses = load_job_profile(path)
    except ValueError as exc:
        raise ValueError(str(exc)) from exc
    return _skill_inspection(profile, statuses)


def _skill_inspection(
    profile: JobSkillProfile, statuses: Mapping[str, str]
) -> SkillInspection:
    unverified = tuple(
        skill_id
        for skill_id, status in statuses.items()
        if status != SKILL_STATUS_MEASURED
    )
    return SkillInspection(attack_count=len(profile.attacks), unverified=unverified)


def _validate_physics(path: str | Path) -> tuple[str, ...]:
    """物理档案存在时严格校验；缺失时按既有降级策略提示，不阻断保存。"""
    resolved = Path(path)
    if not resolved.is_file():
        return (
            f"物理档案不存在：{resolved}，运行时会使用内置估计值；"
            "建议运行 python tools/calibrate_physics.py --write 生成",
        )
    messages: list[str] = []

    def _warn(message: str) -> None:
        messages.append(message)

    profile: PhysicsProfile = load_physics_profile(resolved, warn=_warn)
    if profile.degraded_fields:
        messages.append(f"物理档案缺少字段，已降级为内置估计：{profile.degraded_fields}")
    return tuple(messages)
