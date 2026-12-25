"""混合视觉怪框识别：区域遮蔽 + 人类视觉注意力（中央凹/余光扫描）+ 多目标模板续命。

只负责把画面变成 DetectionBox 元组，不做寻路、选技或按键决策。
任何失效（帧缺失、模板加载失败、跟踪超时）都显式清空输出，绝不返回猜测框。
"""

from __future__ import annotations

import logging
import math
import threading
import time
from collections.abc import Callable, Collection
from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np

from core.contracts import DetectionBox, FramePacket
from perception.nameplate_identity import NameplateIdentity

# 高频推理与抓屏并发时避免 OpenCV 线程池抢占 CPU
cv2.setNumThreads(1)

logger = logging.getLogger(__name__)

DEFAULT_IGNORE_LABELS = frozenset({"dead", "dying", "pet", "card"})
PLAYER_LABELS = frozenset({"player"})

TRACK_SEARCH_PAD = 40
TRACK_MATCH_SCORE = 0.8
TRACK_MIN_PATCH = 4
#: 新识别框与已有轨迹的 IoU 达到该值即视为「同一只怪」，复用同一条轨迹而不是重复标记
TRACK_MERGE_IOU = 0.30
#: 二次判据：两框中心距离在该半径内也算同一只（小目标平移几十像素后 IoU 会掉到阈值以下，
#: 只靠 IoU 会把同一只怪重复标记成两只）
TRACK_MERGE_RADIUS = 2 * TRACK_SEARCH_PAD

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


@dataclass(slots=True)
class _Track:
    """一条「已标记目标」的局部跟踪记录：全屏确认一次后各自独立续命。

    fresh 表示本帧刚被识别结果刷新过，这类轨迹不再重复输出，避免与识别结果重复。
    """

    box: DetectionBox
    template: np.ndarray | None
    age: int = 0
    fresh: bool = False


class HybridTargetDetector:
    """区域遮蔽 → 注意力调度（中央凹/余光全扫）→ 过滤 → 多目标模板续命。"""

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
        self._tracks: list[_Track] = []

    # ---------------- 推理入口 ----------------

    def __call__(self, frame: FramePacket) -> tuple[DetectionBox, ...]:
        if frame is None or frame.image.size == 0:
            return ()

        image = self._mask_ignore_rects(frame.image)
        self._frame_index += 1
        full_scan = self._need_full_scan()
        run_infer = full_scan or self._frame_index % self._config.detect_interval == 0

        accepted: tuple[DetectionBox, ...] = ()
        if run_infer:
            boxes = self._infer_full(image) if full_scan else self._infer_fovea(image)
            accepted = tuple(box for box in boxes if self._accept(box))
            if accepted:
                if full_scan:
                    self._update_focus(accepted)
                self._merge_tracks(accepted, image)
        # 本帧没被重新识别到的已标记目标，各自在附近做局部续命（不猜、不无限续）
        continued = self._continue_tracks(image)
        return accepted + continued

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
        # 第 1 帧先全屏建立视野（模板模式把周期设成极大值时会跳过，避免首帧卡死），
        # 之后一律按 full_scan_interval 周期全屏。
        # 不能"没有目标就每帧全屏"：全屏带掩码模板匹配约 140ms~1.6s，
        # 打怪间隙画面里没有怪时会造成连续慢帧，直接触发停手保护。
        if self._frame_index <= 1 and cfg.full_scan_interval <= 60:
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

    # ---------------- 多目标模板续命 ----------------

    def _merge_tracks(self, boxes: tuple[DetectionBox, ...], image: np.ndarray) -> None:
        """把本帧识别结果并入已有轨迹：IoU 命中就更新，没命中就当作「新刷新的怪」新建标记。"""
        for track in self._tracks:
            track.fresh = False
        for box in boxes:
            best: _Track | None = None
            best_iou = TRACK_MERGE_IOU
            for track in self._tracks:
                if track.fresh:
                    continue  # 已被本帧其它识别框认领，避免两个框更新同一条轨迹
                if not _same_target(box, track.box):
                    continue
                iou = _box_iou(box, track.box)
                if best is None or iou > best_iou:
                    best, best_iou = track, iou
            if best is None:
                self._tracks.append(
                    _Track(box=box, template=self._crop_patch(image, box), fresh=True)
                )
                continue
            best.box = box
            best.template = self._crop_patch(image, box)
            best.age = 0
            best.fresh = True

    def _continue_tracks(self, image: np.ndarray) -> tuple[DetectionBox, ...]:
        """对「本帧没被重新识别到」的已标记目标做局部续命。

        一次全屏确认即标记追踪，之后每帧只在目标附近 ±TRACK_SEARCH_PAD 内做小窗匹配；
        连续 max_track_hold 帧都续不上就显式丢弃该目标，绝不无限续命或猜测位置。
        """
        if not self._tracks:
            return ()

        survivors: list[_Track] = []
        kept: list[DetectionBox] = []
        dropped = False
        for track in self._tracks:
            if track.fresh:
                track.fresh = False
                survivors.append(track)
                continue
            track.age += 1
            if track.age > self._config.max_track_hold:
                # 正常过期（目标死亡/走出视野）不打 INFO，避免每次扫描刷屏；失效语义仍显式记录
                logger.debug(
                    "目标模板跟踪超过 %d 帧，显式丢弃该目标（label=%s）",
                    self._config.max_track_hold,
                    track.box.label,
                )
                dropped = True
                continue
            tracked = self._track_one(track, image)
            if tracked is None:
                survivors.append(track)  # 本帧漏一帧不算丢，留给下一帧继续尝试
                continue
            survivors.append(track)
            kept.append(tracked)
        self._tracks = survivors
        if dropped and not survivors:
            # 所有目标都丢了：焦点复位，避免下一轮死盯空区域
            self._focus_center = None
        return tuple(kept)

    def _track_one(self, track: _Track, image: np.ndarray) -> DetectionBox | None:
        box = track.box
        template = track.template
        if template is None:
            return None

        height, width = image.shape[:2]
        template_h, template_w = template.shape[:2]
        search_x1 = max(0, int(box.x1) - TRACK_SEARCH_PAD)
        search_y1 = max(0, int(box.y1) - TRACK_SEARCH_PAD)
        search_x2 = min(width, int(box.x2) + TRACK_SEARCH_PAD)
        search_y2 = min(height, int(box.y2) + TRACK_SEARCH_PAD)
        region = image[search_y1:search_y2, search_x1:search_x2]
        if region.shape[0] < template_h or region.shape[1] < template_w:
            return None

        result = cv2.matchTemplate(region, template, cv2.TM_CCOEFF_NORMED)
        _, max_val, _, max_loc = cv2.minMaxLoc(result)
        if not np.isfinite(max_val) or max_val < TRACK_MATCH_SCORE:
            logger.debug("目标局部跟踪失败（label=%s score=%.3f）", box.label, max_val)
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
        track.box = tracked
        return tracked

    @staticmethod
    def _crop_patch(image: np.ndarray, box: DetectionBox) -> np.ndarray | None:
        height, width = image.shape[:2]
        x1 = max(0, int(box.x1))
        y1 = max(0, int(box.y1))
        x2 = min(width, int(box.x2))
        y2 = min(height, int(box.y2))
        if x2 - x1 < TRACK_MIN_PATCH or y2 - y1 < TRACK_MIN_PATCH:
            return None
        return image[y1:y2, x1:x2].copy()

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


#: 绿底精灵的绿色判定范围（BGR）：蓝红都低、绿很高，接近纯绿 #00FF00
_GREEN_LO = np.array([0, 200, 0], np.uint8)
_GREEN_HI = np.array([60, 255, 60], np.uint8)
#: 绿色像素占比达到该比例才认定为"绿底精灵"，普通游戏截图不会误判
_GREEN_RATIO_MIN = 0.15
#: 降采样比例：半分辨率会把差值从 0.0001 抬到 0.0985（远超阈值），
#: 实测精度不可接受，因此保持 1.0（原尺寸匹配）。
_MATCH_SCALE = 1.0
#: 只有画面宽度达到该值才降采样；当前为不降采样
_SCALE_WIDTH_MIN = 100000


def _scale_template(
    template: np.ndarray, mask: np.ndarray | None
) -> tuple[np.ndarray, np.ndarray | None]:
    """预先生成降采样后的模板与掩码，供大画面快速匹配使用。"""
    scaled = cv2.resize(
        template, None, fx=_MATCH_SCALE, fy=_MATCH_SCALE, interpolation=cv2.INTER_AREA
    )
    if mask is None:
        return np.ascontiguousarray(scaled), None
    scaled_mask = cv2.resize(
        mask, (scaled.shape[1], scaled.shape[0]), interpolation=cv2.INTER_NEAREST
    )
    return np.ascontiguousarray(scaled), np.ascontiguousarray(scaled_mask)


def _split_green_background(
    image: np.ndarray,
) -> tuple[np.ndarray | None, np.ndarray | None]:
    """区分两种模板：绿底精灵返回（裁到轮廓的图, 非绿掩码），普通截图返回（原图, None）。"""
    if image is None or image.size == 0 or image.ndim != 3:
        return None, None
    green = cv2.inRange(image, _GREEN_LO, _GREEN_HI)
    green_ratio = float(np.count_nonzero(green)) / float(green.size)
    if green_ratio < _GREEN_RATIO_MIN:
        return image, None

    mask = cv2.bitwise_not(green)
    ys, xs = np.where(mask > 0)
    if len(xs) == 0:
        return None, None
    x1, x2 = int(xs.min()), int(xs.max()) + 1
    y1, y2 = int(ys.min()), int(ys.max()) + 1
    template = image[y1:y2, x1:x2]
    cropped_mask = mask[y1:y2, x1:x2]
    if template.size == 0 or not np.any(cropped_mask):
        return None, None
    return np.ascontiguousarray(template), np.ascontiguousarray(cropped_mask)


class TemplateTargetDetector:
    """无模型降级识别：按怪物截图模板做多模板匹配，可直接作为 infer_fn 使用。

    只做模板匹配与重叠去重，不猜类别之外的信息；无模板时安全返回空列表。
    支持两种模板：
    - 普通截图（背景就是游戏画面）：整块做 TM_CCOEFF_NORMED 匹配；
    - 绿底精灵（从游戏素材导出的贴图，背景是纯绿色）：先按绿色抠出掩码并裁到轮廓，
      再用 TM_SQDIFF_NORMED + 掩码匹配，避开与游戏背景不符的绿色区域。

    性能取舍（实机必须，否则主循环会被拖死）：模板匹配耗时与"模板数 × 画面像素"成正比，
    1280x720 单模板带掩码约 170ms，20 张模板一次全屏扫描约 3.4s。因此这里做两件事：
    1) 同一怪物文件夹只启用轮廓面积最大的 max_per_folder 张（默认 3 张，模板越多越慢）；
    2) 保留降采样通道（`_MATCH_SCALE` / `_SCALE_WIDTH_MIN`），但实测半分辨率会把
       掩码差值从 0.0001 抬到 0.0985（远超 0.05 阈值），精度不可接受，故当前按原尺寸匹配。
    由此推出的部署约束：单张扫描耗时随模板数线性增长，必须放进 `AsyncTargetDetector`
    后台线程执行，主循环只读结果；模板总数要保持在一张扫描远小于保鲜窗的量级。
    """

    def __init__(
        self,
        templates: dict[str, np.ndarray] | None = None,
        template_dir: str | Path | None = None,
        threshold: float = 0.78,
        masked_max_diff: float = 0.05,
        max_per_folder: int = 3,
        allowed_groups: Collection[str] | None = None,
        include_player: bool = True,
        only_groups: Collection[str] | None = None,
    ) -> None:
        if not 0.0 < threshold <= 1.0:
            raise ValueError(f"模板匹配阈值必须落在 (0, 1]：{threshold}")
        if not 0.0 < masked_max_diff <= 1.0:
            raise ValueError(f"掩码模板差值阈值必须落在 (0, 1]：{masked_max_diff}")
        if max_per_folder < 1:
            raise ValueError(f"每个怪物文件夹至少启用 1 张模板：{max_per_folder}")
        self._threshold = float(threshold)
        self._masked_max_diff = float(masked_max_diff)
        self._max_per_folder = int(max_per_folder)
        allowed = [str(group).strip() for group in (allowed_groups or ()) if str(group).strip()]
        self._allowed_groups: frozenset[str] | None = frozenset(allowed) if allowed else None
        only = [str(group).strip() for group in (only_groups or ()) if str(group).strip()]
        self._only_groups: frozenset[str] | None = frozenset(only) if only else None
        self._include_player = bool(include_player)
        self._templates: dict[str, tuple[np.ndarray, np.ndarray | None]] = {}
        for label, template in (templates or {}).items():
            array = np.asarray(template)
            if array.size > 0 and array.ndim == 3:
                self._templates[str(label)] = (array, None)
            else:
                logger.error("怪物模板无效，已跳过：%s", label)
        if template_dir is not None:
            self._templates.update(self._load_templates(Path(template_dir)))
        self._scaled: dict[str, tuple[np.ndarray, np.ndarray | None]] = {
            label: _scale_template(template, mask)
            for label, (template, mask) in self._templates.items()
        }
        # 玩家名字标签的字形身份校验器：按匹配尺度各建一个，
        # 避免"整块灰度相似"把怪物名/地名/装饰文字误判成玩家。
        self._player_identities: dict[float, NameplateIdentity] = {}
        for label, (template, _mask) in self._templates.items():
            if label in PLAYER_LABELS:
                self._player_identities[1.0] = NameplateIdentity(template)
        for label, (template, _mask) in self._scaled.items():
            if label in PLAYER_LABELS:
                self._player_identities[_MATCH_SCALE] = NameplateIdentity(template)

    @property
    def has_templates(self) -> bool:
        return bool(self._templates)

    @property
    def labels(self) -> tuple[str, ...]:
        return tuple(self._templates)

    def _load_templates(self, directory: Path) -> dict[str, tuple[np.ndarray, np.ndarray | None]]:
        """递归加载模板（支持按怪物分文件夹）；绿底精灵自动抠出掩码并裁到轮廓。"""
        if not directory.is_dir():
            logger.error("怪物模板目录不存在：%s", directory)
            return {}
        grouped: dict[str, list[tuple[int, str, np.ndarray, np.ndarray | None]]] = {}
        for path in sorted(directory.rglob("*")):
            if not path.is_file():
                continue
            if path.suffix.lower() not in {".png", ".jpg", ".jpeg", ".bmp"}:
                continue
            image = cv2.imread(str(path), cv2.IMREAD_COLOR)
            if image is None:
                logger.error("怪物模板加载失败：%s", path)
                continue
            # 子文件夹名当作怪物分组，避免不同怪物的同名帧互相覆盖
            folder = "" if path.parent == directory else path.parent.name
            if self._only_groups is not None and folder not in self._only_groups:
                continue
            if folder == "player" and not self._include_player:
                continue
            if (
                folder
                and folder != "player"
                and self._allowed_groups is not None
                and folder not in self._allowed_groups
            ):
                continue
            label = path.stem if not folder else f"{folder}/{path.stem}"
            template, mask = _split_green_background(image)
            if template is None or (mask is not None and not np.any(mask)):
                logger.error("怪物模板内容为空，已跳过：%s", path)
                continue
            area = int(np.count_nonzero(mask)) if mask is not None else int(template.size // 3)
            grouped.setdefault(folder, []).append((area, label, template, mask))

        loaded: dict[str, tuple[np.ndarray, np.ndarray | None]] = {}
        for folder, items in grouped.items():
            items.sort(key=lambda item: -item[0])  # 轮廓最大的通常是站姿最完整的帧
            if len(items) > self._max_per_folder:
                logger.info(
                    "怪物分组 %s 共 %d 张模板，仅启用轮廓最大的 %d 张（模板越多匹配越慢）",
                    folder or "根目录",
                    len(items),
                    self._max_per_folder,
                )
            for _area, label, template, mask in items[: self._max_per_folder]:
                loaded[label] = (template, mask)
        return loaded

    def __call__(self, image: np.ndarray) -> list[DetectionBox]:
        if not self.has_templates or image is None or np.asarray(image).size == 0:
            return []
        image = np.asarray(image)
        height, width = image.shape[:2]
        scale = _MATCH_SCALE if width >= _SCALE_WIDTH_MIN else 1.0
        if scale == 1.0:
            search = image
            sources = self._templates
        else:
            search = cv2.resize(image, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
            sources = self._scaled
        search_h, search_w = search.shape[:2]

        boxes: list[DetectionBox] = []
        for label, (template, mask) in sources.items():
            template_h, template_w = template.shape[:2]
            if template_h > search_h or template_w > search_w:
                continue
            full_w = min(width, int(math.ceil(template_w / scale)))
            full_h = min(height, int(math.ceil(template_h / scale)))
            if mask is None:
                result = cv2.matchTemplate(search, template, cv2.TM_CCOEFF_NORMED)
                result = np.nan_to_num(result, nan=-1.0, posinf=-1.0, neginf=-1.0)
                ys, xs = np.where(result >= self._threshold)
                for y, x in zip(ys, xs):
                    x1 = int(round(float(x) / scale))
                    y1 = int(round(float(y) / scale))
                    boxes.append(
                        DetectionBox(
                            label=label,
                            x1=x1,
                            y1=y1,
                            x2=min(width, x1 + full_w),
                            y2=min(height, y1 + full_h),
                            confidence=float(result[y, x]),
                            source="template",
                        )
                    )
                continue

            # 掩码模板：只比较非绿像素，差值越小越像（NaN/inf 统一按"最差"处理）
            result = cv2.matchTemplate(search, template, cv2.TM_SQDIFF_NORMED, mask=mask)
            result = np.nan_to_num(result, nan=1.0, posinf=1.0, neginf=1.0)
            ys, xs = np.where(result <= self._masked_max_diff)
            for y, x in zip(ys, xs):
                x1 = int(round(float(x) / scale))
                y1 = int(round(float(y) / scale))
                boxes.append(
                    DetectionBox(
                        label=label,
                        x1=x1,
                        y1=y1,
                        x2=min(width, x1 + full_w),
                        y2=min(height, y1 + full_h),
                        confidence=1.0 - float(result[y, x]),
                        source="template",
                    )
                )
        # 玩家候选必须通过字形身份校验，避免整块灰度相似就当成玩家
        boxes = [
            box
            for box in boxes
            if box.label not in PLAYER_LABELS or self._player_identity_ok(box, search, scale)
        ]
        return self._suppress(boxes)

    def _player_identity_ok(
        self, box: DetectionBox, search: np.ndarray, scale: float
    ) -> bool:
        """用字形身份校验玩家候选；没有可解析字形模板时保持原有行为。"""
        identity = self._player_identities.get(scale)
        if identity is None or not identity.available:
            return True
        template_h, template_w = identity.template_shape
        x = int(round(box.x1 * scale))
        y = int(round(box.y1 * scale))
        if x < 0 or y < 0 or x + template_w > search.shape[1] or y + template_h > search.shape[0]:
            return True
        patch = search[y : y + template_h, x : x + template_w]
        return bool(identity.accepts(patch))

    @staticmethod
    def _suppress(boxes: list[DetectionBox]) -> list[DetectionBox]:
        """按置信度降序做重叠抑制，压掉相邻峰值与多模板命中的重复框。"""
        kept: list[DetectionBox] = []
        for box in sorted(boxes, key=lambda item: item.confidence, reverse=True):
            if all(_box_iou(box, other) < TEMPLATE_IOU_SUPPRESS for other in kept):
                kept.append(box)
        return kept


def _box_center(box: DetectionBox) -> tuple[float, float]:
    return ((box.x1 + box.x2) / 2.0, (box.y1 + box.y2) / 2.0)


def _same_target(box: DetectionBox, other: DetectionBox) -> bool:
    """IoU 或中心距离任一命中即认为两框是同一个目标（供轨迹合并去重）。"""
    if box.label != other.label:
        return False
    if _box_iou(box, other) >= TRACK_MERGE_IOU:
        return True
    (ax, ay), (bx, by) = _box_center(box), _box_center(other)
    return math.hypot(ax - bx, ay - by) <= TRACK_MERGE_RADIUS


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


#: 后台识别结果的最长保鲜秒数：超过即视为失效，避免拿过期框去打空气
DEFAULT_ASYNC_RESULT_TTL_SEC = 3.0
#: 关闭异步识别时等待后台线程收尾的最长秒数
ASYNC_CLOSE_TIMEOUT_SEC = 2.0
#: 有效保鲜窗相对「实测单次扫描耗时」的倍数。
#: 掩码模板匹配是 O(模板数 × 画面像素)，1280x720 单模板约 170ms，20 张就是 3.4s——
#: 已经超过默认保鲜窗 3.0s，此时后台算出来的框会在产出瞬间被判过期并丢弃，
#: 主循环永远看不到目标（信息被凭空浪费）。因此保鲜窗至少放宽到一次扫描耗时的 1.5 倍。
ASYNC_TTL_OVER_SCAN_RATIO = 1.5


class AsyncTargetDetector:
    """把同步识别器挪到后台线程，主循环只读「最新结果」，永不等待。

    为什么需要：模板匹配全屏一次约 1.6s，放在主循环里必然超过看门狗硬超时（1s）导致停机；
    可一旦禁掉全屏扫描，屏幕边缘的怪就永远发现不了。这里用「容量为 1 的覆盖式最新帧槽」
    把识别与主循环解耦：主循环每帧只做一次覆盖式投入（O(1)），后台线程永远处理最新帧。

    语义（零静默失败）：
    - 结果超过有效期未刷新一律返回空元组，并打印一次失效说明；
    - 有效期 = max(result_ttl_sec, 1.5 × 实测单次扫描耗时)：扫描本身比保鲜窗还慢时
      自动放宽，否则算出来的框会在产出瞬间被判过期，等于白算；
    - 后台识别抛异常时记录 traceback 并标记线程失效，之后一律返回空元组（绝不返回旧框）。
    """

    def __init__(
        self,
        detector: Callable[[FramePacket], tuple[DetectionBox, ...]],
        result_ttl_sec: float = DEFAULT_ASYNC_RESULT_TTL_SEC,
        name: str = "target-detector",
    ) -> None:
        if result_ttl_sec <= 0:
            raise ValueError(f"结果保鲜秒数必须为正：{result_ttl_sec}")
        self._detector = detector
        self._ttl = float(result_ttl_sec)
        self._cond = threading.Condition()
        self._frame_slot: FramePacket | None = None
        self._result: tuple[DetectionBox, ...] = ()
        self._result_at = 0.0
        self._stop = False
        self._error: str | None = None
        self._stale_logged = False
        self._last_compute_sec = 0.0
        self._ttl_extended_logged = False
        self._thread = threading.Thread(target=self._run, name=name, daemon=True)
        self._thread.start()

    # ---------------- 主循环侧 ----------------

    @property
    def last_compute_sec(self) -> float:
        """最近一次后台识别的耗时（秒）：供上层判断扫描是否比保鲜窗还慢。"""
        return self._last_compute_sec

    @property
    def result_ttl_sec(self) -> float:
        """配置的保鲜窗（秒），实际有效期见 `effective_ttl_sec`。"""
        return self._ttl

    @property
    def effective_ttl_sec(self) -> float:
        """实际使用的保鲜窗：扫描更慢时按 1.5 倍耗时放宽，避免结果刚产出就被丢弃。"""
        return max(self._ttl, self._last_compute_sec * ASYNC_TTL_OVER_SCAN_RATIO)

    def __call__(self, frame: FramePacket) -> tuple[DetectionBox, ...]:
        if self._error is not None:
            return ()
        if frame is not None:
            with self._cond:
                self._frame_slot = frame  # 覆盖式最新槽：旧帧直接丢弃，不排队
                self._cond.notify()
        with self._cond:
            boxes = self._result
            result_at = self._result_at
        if not boxes:
            return ()
        window = self.effective_ttl_sec
        if self._last_compute_sec > self._ttl and not self._ttl_extended_logged:
            self._ttl_extended_logged = True
            logger.warning(
                "怪框识别单帧已耗时 %.2fs，超过保鲜窗 %.1fs：已按 1.5 倍耗时放宽到 %.1fs，"
                "否则每次扫描结果都会在产出瞬间被判过期；"
                "若要更快刷新，请减少 models/templates 下的模板数量或缩小扫描区域",
                self._last_compute_sec,
                self._ttl,
                window,
            )
        age = time.monotonic() - result_at
        if age <= window:
            self._stale_logged = False
            return boxes
        if not self._stale_logged:
            logger.warning(
                "怪框识别结果已过期 %.1fs（有效期 %.1fs），本帧按「无目标」处理",
                age,
                window,
            )
            self._stale_logged = True
        return ()

    def close(self) -> None:
        """停止后台线程；反复调用是安全的。"""
        with self._cond:
            if self._stop:
                return
            self._stop = True
            self._frame_slot = None
            self._cond.notify_all()
        self._thread.join(timeout=ASYNC_CLOSE_TIMEOUT_SEC)
        if self._thread.is_alive():
            logger.warning(
                "怪框识别线程未在 %.1fs 内退出（可能仍在处理最后一帧），进程退出时强制回收",
                ASYNC_CLOSE_TIMEOUT_SEC,
            )

    @property
    def error(self) -> str | None:
        """后台线程失效原因；None 表示正常。"""
        return self._error

    # ---------------- 后台线程侧 ----------------

    def _run(self) -> None:
        while True:
            with self._cond:
                while self._frame_slot is None and not self._stop:
                    self._cond.wait()
                if self._stop:
                    return
                frame = self._frame_slot
                self._frame_slot = None
            started = time.perf_counter()
            try:
                boxes = tuple(self._detector(frame))
            except Exception as exc:  # noqa: BLE001 - 显式上报后失效，绝不吞掉
                logger.exception("怪框识别线程异常，已停用异步识别")
                with self._cond:
                    self._result = ()
                    self._result_at = 0.0
                    self._error = f"{type(exc).__name__}: {exc}"
                    self._frame_slot = None
                return
            # 单次扫描耗时只作保鲜窗自适应的依据：写 float 在 CPython 下是原子的，
            # 主线程读到的旧值最坏让判断延后一帧，不影响正确性。
            self._last_compute_sec = time.perf_counter() - started
            with self._cond:
                self._result = boxes
                self._result_at = time.monotonic()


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
