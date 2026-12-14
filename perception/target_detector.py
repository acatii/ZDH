"""混合视觉怪框识别：区域遮蔽 + 人类视觉注意力（中央凹/余光扫描）+ 局部模板续命。

只负责把画面变成 DetectionBox 元组，不做寻路、选技或按键决策。
任何失效（帧缺失、模板加载失败、跟踪超时）都显式清空输出，绝不返回猜测框。
"""

from __future__ import annotations

import logging
import math
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np

from core.contracts import DetectionBox, FramePacket

# 高频推理与抓屏并发时避免 OpenCV 线程池抢占 CPU
cv2.setNumThreads(1)

logger = logging.getLogger(__name__)

DEFAULT_IGNORE_LABELS = frozenset({"dead", "dying", "pet", "card"})
PLAYER_LABELS = frozenset({"player"})

TRACK_SEARCH_PAD = 40
TRACK_MATCH_SCORE = 0.8
TRACK_MIN_PATCH = 4

FOCUS_STICKY_RADIUS = 80.0
FOCUS_CLUSTER_RADIUS = 250.0
TEMPLATE_IOU_SUPPRESS = 0.30

InferFn = Callable[[np.ndarray], list[DetectionBox] | tuple[DetectionBox, ...]]


@dataclass(frozen=True, slots=True)
class DetectorConfig:
    """怪框识别与视觉注意力参数。"""

    ignore_rects: tuple[tuple[int, int, int, int], ...] = ()
    alive_labels: frozenset[str] = frozenset()
    ignore_labels: frozenset[str] = DEFAULT_IGNORE_LABELS
    conf_threshold: float = 0.45
    detect_interval: int = 1
    max_track_hold: int = 2
    attention_enabled: bool = True
    fovea_size: tuple[int, int] = (480, 320)
    full_scan_interval: int = 5
    saccade_cooldown_frames: int = 3

    def __post_init__(self) -> None:
        if not 0.0 <= self.conf_threshold <= 1.0:
            raise ValueError(f"置信度阈值越界：{self.conf_threshold}")
        if self.detect_interval < 1:
            raise ValueError(f"detect_interval 必须 >= 1：{self.detect_interval}")
        if self.max_track_hold < 0:
            raise ValueError(f"max_track_hold 不得为负：{self.max_track_hold}")
        if self.full_scan_interval < 1:
            raise ValueError(f"full_scan_interval 必须 >= 1：{self.full_scan_interval}")
        if self.saccade_cooldown_frames < 0:
            raise ValueError(f"saccade_cooldown_frames 不得为负：{self.saccade_cooldown_frames}")
        fovea_w, fovea_h = self.fovea_size
        if fovea_w <= 0 or fovea_h <= 0:
            raise ValueError(f"fovea_size 必须为正：{self.fovea_size}")


class HybridTargetDetector:
    """区域遮蔽 → 注意力调度（中央凹/余光全扫）→ 过滤 → 模板局部续命。"""

    def __init__(
        self,
        config: DetectorConfig | None = None,
        infer_fn: InferFn | None = None,
        model_path: str | Path | None = None,
    ) -> None:
        if infer_fn is None and model_path is None:
            raise ValueError("必须提供 infer_fn 或 model_path 之一")
        self._config = config if config is not None else DetectorConfig()
        self._infer_fn = infer_fn if infer_fn is not None else self._load_model(str(model_path))
        self._frame_index = 0
        self._focus_center: tuple[float, float] | None = None
        self._last_focus_switch_frame = 0
        self._track_box: DetectionBox | None = None
        self._track_template: np.ndarray | None = None
        self._track_age = 0

    # ---------------- 推理入口 ----------------

    def __call__(self, frame: FramePacket) -> tuple[DetectionBox, ...]:
        if frame is None or frame.image.size == 0:
            return ()

        image = self._mask_ignore_rects(frame.image)
        self._frame_index += 1
        full_scan = self._need_full_scan()
        run_infer = full_scan or self._frame_index % self._config.detect_interval == 0

        if run_infer:
            boxes = self._infer_full(image) if full_scan else self._infer_fovea(image)
            accepted = tuple(box for box in boxes if self._accept(box))
            if accepted:
                self._track_age = 0
                if full_scan:
                    self._update_focus(accepted)
                self._remember_track(accepted, image)
                return accepted

        tracked = self._try_track(image)
        if tracked is not None:
            return (tracked,)
        return ()

    # ---------------- 遮蔽与过滤 ----------------

    def _mask_ignore_rects(self, image: np.ndarray) -> np.ndarray:
        if not self._config.ignore_rects:
            return image
        masked = image.copy()
        height, width = masked.shape[:2]
        for x, y, rect_w, rect_h in self._config.ignore_rects:
            x1 = max(0, int(x))
            y1 = max(0, int(y))
            x2 = min(width, int(x) + int(rect_w))
            y2 = min(height, int(y) + int(rect_h))
            if x2 > x1 and y2 > y1:
                masked[y1:y2, x1:x2] = 0
        return masked

    def _accept(self, box: DetectionBox) -> bool:
        if box.confidence < self._config.conf_threshold:
            return False
        if box.label in self._config.ignore_labels:
            return False
        if self._config.alive_labels and box.label not in self._config.alive_labels:
            return False
        return True

    # ---------------- 注意力调度 ----------------

    def _need_full_scan(self) -> bool:
        cfg = self._config
        if not cfg.attention_enabled:
            return True
        if self._focus_center is None or self._track_box is None:
            return True
        return self._frame_index % cfg.full_scan_interval == 0

    def _infer_full(self, image: np.ndarray) -> tuple[DetectionBox, ...]:
        return tuple(self._infer_fn(image))

    def _infer_fovea(self, image: np.ndarray) -> tuple[DetectionBox, ...]:
        """仅把中央凹局部 ROI 送入推理，输出坐标映射回原图。"""
        height, width = image.shape[:2]
        fovea_w, fovea_h = self._config.fovea_size
        center_x, center_y = self._focus_center or (width / 2.0, height / 2.0)
        x1 = int(round(center_x - fovea_w / 2.0))
        y1 = int(round(center_y - fovea_h / 2.0))
        x1 = max(0, min(x1, max(0, width - fovea_w)))
        y1 = max(0, min(y1, max(0, height - fovea_h)))
        x2 = min(width, x1 + fovea_w)
        y2 = min(height, y1 + fovea_h)
        crop = image[y1:y2, x1:x2]
        if crop.size == 0:
            return ()
        return tuple(self._shift_box(box, x1, y1) for box in self._infer_fn(crop))

    @staticmethod
    def _shift_box(box: DetectionBox, dx: int, dy: int) -> DetectionBox:
        return DetectionBox(
            label=box.label,
            x1=box.x1 + dx,
            y1=box.y1 + dy,
            x2=box.x2 + dx,
            y2=box.y2 + dy,
            confidence=box.confidence,
            source=box.source,
        )

    def _update_focus(self, boxes: tuple[DetectionBox, ...]) -> None:
        monsters = [box for box in boxes if box.label not in PLAYER_LABELS]
        target: tuple[float, float] | None = None
        if monsters:
            chosen = monsters
            if self._focus_center is not None:
                nearby = [
                    box
                    for box in monsters
                    if math.hypot(
                        (box.x1 + box.x2) / 2.0 - self._focus_center[0],
                        (box.y1 + box.y2) / 2.0 - self._focus_center[1],
                    )
                    <= FOCUS_CLUSTER_RADIUS
                ]
                chosen = nearby or monsters
            target = (
                sum((box.x1 + box.x2) / 2.0 for box in chosen) / len(chosen),
                sum((box.y1 + box.y2) / 2.0 for box in chosen) / len(chosen),
            )
        else:
            players = [box for box in boxes if box.label in PLAYER_LABELS]
            if players:
                player = max(players, key=lambda box: (box.x2 - box.x1) * (box.y2 - box.y1))
                target = ((player.x1 + player.x2) / 2.0, (player.y1 + player.y2) / 2.0)
        if target is None:
            return

        old = self._focus_center
        if old is None:
            self._focus_center = target
            self._last_focus_switch_frame = self._frame_index
            return
        distance = math.hypot(target[0] - old[0], target[1] - old[1])
        if distance <= FOCUS_STICKY_RADIUS:
            # 视线粘性：小距离只做平滑跟随，不触发扫视
            self._focus_center = ((old[0] + target[0]) / 2.0, (old[1] + target[1]) / 2.0)
            return
        if self._frame_index - self._last_focus_switch_frame < self._config.saccade_cooldown_frames:
            return  # 扫视冷却期内不切换焦点，防止视线抽搐
        self._focus_center = target
        self._last_focus_switch_frame = self._frame_index

    # ---------------- 模板续命 ----------------

    def _remember_track(self, boxes: tuple[DetectionBox, ...], image: np.ndarray) -> None:
        primary = max(boxes, key=lambda box: (box.x2 - box.x1) * (box.y2 - box.y1))
        self._track_box = primary
        height, width = image.shape[:2]
        x1 = max(0, int(primary.x1))
        y1 = max(0, int(primary.y1))
        x2 = min(width, int(primary.x2))
        y2 = min(height, int(primary.y2))
        if x2 - x1 < TRACK_MIN_PATCH or y2 - y1 < TRACK_MIN_PATCH:
            self._track_template = None
            return
        self._track_template = image[y1:y2, x1:x2].copy()

    def _try_track(self, image: np.ndarray) -> DetectionBox | None:
        box = self._track_box
        template = self._track_template
        if box is None or template is None:
            return None

        self._track_age += 1
        if self._track_age > self._config.max_track_hold:
            logger.info("模板跟踪超过 %d 帧，显式清空焦点", self._config.max_track_hold)
            self._clear_track()
            return None

        height, width = image.shape[:2]
        template_h, template_w = template.shape[:2]
        search_x1 = max(0, box.x1 - TRACK_SEARCH_PAD)
        search_y1 = max(0, box.y1 - TRACK_SEARCH_PAD)
        search_x2 = min(width, box.x2 + TRACK_SEARCH_PAD)
        search_y2 = min(height, box.y2 + TRACK_SEARCH_PAD)
        region = image[search_y1:search_y2, search_x1:search_x2]
        if region.shape[0] < template_h or region.shape[1] < template_w:
            self._clear_track()
            return None

        result = cv2.matchTemplate(region, template, cv2.TM_CCOEFF_NORMED)
        _, max_val, _, max_loc = cv2.minMaxLoc(result)
        if not np.isfinite(max_val) or max_val < TRACK_MATCH_SCORE:
            logger.debug("模板局部匹配失败（score=%.3f）", max_val)
            self._clear_track()
            return None

        new_x1 = search_x1 + int(max_loc[0])
        new_y1 = search_y1 + int(max_loc[1])
        tracked = DetectionBox(
            label=box.label,
            x1=new_x1,
            y1=new_y1,
            x2=new_x1 + template_w,
            y2=new_y1 + template_h,
            confidence=float(max_val),
            source="template_track",
        )
        self._track_box = tracked
        return tracked

    def _clear_track(self) -> None:
        self._track_box = None
        self._track_template = None
        self._track_age = 0
        self._focus_center = None

    # ---------------- 模型后端 ----------------

    def _load_model(self, model_path: str) -> InferFn:
        try:
            from ultralytics import YOLO  # type: ignore[import-not-found]
        except ImportError as exc:
            raise RuntimeError("缺少 ultralytics：请执行 pip install ultralytics") from exc

        model = YOLO(model_path)

        def infer(image: np.ndarray) -> list[DetectionBox]:
            boxes: list[DetectionBox] = []
            for result in model.predict(image, verbose=False):
                names = result.names
                for item in result.boxes:
                    coords = [float(value) for value in item.xyxy[0].tolist()]
                    boxes.append(
                        DetectionBox(
                            label=str(names[int(item.cls[0])]),
                            x1=int(coords[0]),
                            y1=int(coords[1]),
                            x2=int(coords[2]),
                            y2=int(coords[3]),
                            confidence=float(item.conf[0]),
                            source="yolo",
                        )
                    )
            return boxes

        return infer


class TemplateTargetDetector:
    """无模型降级识别：按怪物截图模板做多模板匹配，可直接作为 infer_fn 使用。

    只做模板匹配与重叠去重，不猜类别之外的信息；无模板时安全返回空列表。
    """

    def __init__(
        self,
        templates: dict[str, np.ndarray] | None = None,
        template_dir: str | Path | None = None,
        threshold: float = 0.78,
    ) -> None:
        if not 0.0 < threshold <= 1.0:
            raise ValueError(f"模板匹配阈值必须落在 (0, 1]：{threshold}")
        self._threshold = float(threshold)
        self._templates: dict[str, np.ndarray] = {}
        for label, template in (templates or {}).items():
            array = np.asarray(template)
            if array.size > 0 and array.ndim == 3:
                self._templates[str(label)] = array
            else:
                logger.error("怪物模板无效，已跳过：%s", label)
        if template_dir is not None:
            self._templates.update(self._load_templates(Path(template_dir)))

    @property
    def has_templates(self) -> bool:
        return bool(self._templates)

    @property
    def labels(self) -> tuple[str, ...]:
        return tuple(self._templates)

    @staticmethod
    def _load_templates(directory: Path) -> dict[str, np.ndarray]:
        if not directory.is_dir():
            logger.error("怪物模板目录不存在：%s", directory)
            return {}
        loaded: dict[str, np.ndarray] = {}
        for path in sorted(directory.iterdir()):
            if path.suffix.lower() not in {".png", ".jpg", ".jpeg", ".bmp"}:
                continue
            image = cv2.imread(str(path), cv2.IMREAD_COLOR)
            if image is None:
                logger.error("怪物模板加载失败：%s", path)
                continue
            loaded[path.stem] = image
        return loaded

    def __call__(self, image: np.ndarray) -> list[DetectionBox]:
        if not self.has_templates or image is None or np.asarray(image).size == 0:
            return []
        image = np.asarray(image)
        height, width = image.shape[:2]

        boxes: list[DetectionBox] = []
        for label, template in self._templates.items():
            template_h, template_w = template.shape[:2]
            if template_h > height or template_w > width:
                continue
            result = cv2.matchTemplate(image, template, cv2.TM_CCOEFF_NORMED)
            result = np.nan_to_num(result, nan=-1.0, posinf=-1.0, neginf=-1.0)
            ys, xs = np.where(result >= self._threshold)
            for y, x in zip(ys, xs):
                boxes.append(
                    DetectionBox(
                        label=label,
                        x1=int(x),
                        y1=int(y),
                        x2=int(x) + template_w,
                        y2=int(y) + template_h,
                        confidence=float(result[y, x]),
                        source="template",
                    )
                )
        return self._suppress(boxes)

    @staticmethod
    def _suppress(boxes: list[DetectionBox]) -> list[DetectionBox]:
        """按置信度降序做重叠抑制，压掉相邻峰值与多模板命中的重复框。"""
        kept: list[DetectionBox] = []
        for box in sorted(boxes, key=lambda item: item.confidence, reverse=True):
            if all(_box_iou(box, other) < TEMPLATE_IOU_SUPPRESS for other in kept):
                kept.append(box)
        return kept


def _box_iou(a: DetectionBox, b: DetectionBox) -> float:
    inter_x1 = max(a.x1, b.x1)
    inter_y1 = max(a.y1, b.y1)
    inter_x2 = min(a.x2, b.x2)
    inter_y2 = min(a.y2, b.y2)
    inter_w = max(0, inter_x2 - inter_x1)
    inter_h = max(0, inter_y2 - inter_y1)
    inter_area = inter_w * inter_h
    if inter_area <= 0:
        return 0.0
    area_a = max(0, a.x2 - a.x1) * max(0, a.y2 - a.y1)
    area_b = max(0, b.x2 - b.x1) * max(0, b.y2 - b.y1)
    union = area_a + area_b - inter_area
    return 0.0 if union <= 0 else inter_area / union


class LieBannerProbe:
    """轻量测谎弹窗探针：ROI 内模板匹配判定是否被系统测谎接管。"""

    def __init__(
        self,
        template: np.ndarray | None = None,
        template_path: str | Path | None = None,
        roi: tuple[int, int, int, int] | None = None,
        threshold: float = 0.85,
    ) -> None:
        if not 0.0 <= threshold <= 1.0:
            raise ValueError(f"测谎匹配阈值越界：{threshold}")
        self._roi = roi
        self._threshold = float(threshold)
        if template is not None:
            self._template: np.ndarray | None = np.asarray(template)
        elif template_path is not None:
            loaded = cv2.imread(str(template_path), cv2.IMREAD_COLOR)
            if loaded is None:
                logger.error("测谎模板加载失败：%s", template_path)
            self._template = loaded
        else:
            self._template = None

    @property
    def has_template(self) -> bool:
        return self._template is not None and self._template.size > 0

    def __call__(self, frame: FramePacket | None, now: float) -> bool:
        if frame is None or frame.is_black or not self.has_template:
            return False
        image = frame.image
        if image.size == 0:
            return False

        height, width = image.shape[:2]
        if self._roi is None:
            region = image
        else:
            x, y, rect_w, rect_h = self._roi
            x1 = max(0, int(x))
            y1 = max(0, int(y))
            x2 = min(width, int(x) + int(rect_w))
            y2 = min(height, int(y) + int(rect_h))
            if x2 <= x1 or y2 <= y1:
                return False
            region = image[y1:y2, x1:x2]

        template = self._template
        if template is None or region.shape[0] < template.shape[0] or region.shape[1] < template.shape[1]:
            return False

        result = cv2.matchTemplate(region, template, cv2.TM_CCOEFF_NORMED)
        _, max_val, _, _ = cv2.minMaxLoc(result)
        return bool(np.isfinite(max_val) and max_val >= self._threshold)
