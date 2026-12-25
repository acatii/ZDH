"""Arbiter 主裁决器：只读 WorldSnapshot，只产 ActionIntent。

裁决顺序严格按 P0 → P5：
P0 急停（脱图/画面冻结/药尽）→ P1 测谎让权 → P2 喝药保命 → P3 卡死脱困 →
P4 战斗/选技/连招/位移/寻路/顺路清怪 → P5 低优先级休息/溜达。

本层不发任何键鼠指令，也不修改 Perception/Capture 的结果，只做决策与状态记账。
"""

from __future__ import annotations

import logging
import random
import time
from dataclasses import dataclass, replace

from arbiter.humanize import FatigueFactors, fatigue_factors
from arbiter.state import ArbiterState, FatigueMode
from config.bot_config import BotConfig, FatigueTuning
from config.physics_profile import PhysicsProfile, default_physics_profile
from config.skill_profile import (
    AttackKind,
    AttackSkillSpec,
    BuffKind,
    ComboKind,
    DashKind,
    JobSkillProfile,
)
from core.contracts import ActionIntent, DetectionBox, WorldSnapshot
from core.failcodes import FailCode
from core.random_source import RandomSource
from spatial.memory import DEFAULT_TRAVEL_COST_WEIGHT, EDGE_PARAM_MIN_SAMPLES, MapExperienceMemory
from spatial.motion_memory import (
    MOTION_MIN_SAMPLES,
    MotionPriorMemory,
    edge_geometry_key,
)
from spatial.jump_model import physical_jump_metrics
from spatial.positioning import select_aoe_station
from spatial.topology import MapTopology, PathLatch, PlatformNode, TourWaypoint
from spatial.tour_route_cache import TourRouteCache

logger = logging.getLogger(__name__)

P0_EMERGENCY = 0
P1_YIELD = 1
P2_SURVIVAL = 2
P3_UNSTUCK = 3
P4_COMBAT = 4
P5_IDLE = 5

REST_CLEAR_RADIUS = 120.0
REST_ALERT_RADIUS = 120.0
SETTLE_SPEED = 12.0
SAFE_BUFF_RADIUS = 120.0
STICKY_BAND = 8.0
SAME_FLOOR_TOLERANCE = 40.0
WHIFF_MIN_SEC = 4.0
WHIFF_BLOCK_TTL_SEC = 15.0
SWEEP_INTERVAL_SEC = 60.0
# 全图巡游（--tour）参数
TOUR_ARRIVE_X_TOL = 32.0
TOUR_ARRIVE_VX_TOL = 45.0
#: 至少覆盖小地图半像素量化误差(约8px)，否则落在两像素中点的绳索/边永远无法触发
TOUR_EDGE_TRIGGER_TOL = 10
TOUR_PORTAL_APPROACH_TOL = 56  # 提前接管传送门接近段，避免普通走位踩门自动过图.0
TOUR_STALL_DIST_EPS = 3.0
TOUR_STALL_PROGRESS_EPS = 48.0
TOUR_STALL_JUMP_SEC = 0.90
#: 同平台走位/前往边触发点长时间无净进展（即使不断跳台阶也过不去）则放弃当前航点，避免整场卡死
TOUR_STUCK_ABANDON_SEC = 10.0
#: 寻路连续无解超过该时长即放弃当前航点（否则会原地干等到航点硬时限）
TOUR_NO_PATH_ABANDON_SEC = 6.0
#: 单个航点的硬性时限：平台身份在小台阶间来回抖动时「无进展」计时会被每次重规划清零，
#: 于是同一条路线可以无限重规划下去。到点就放弃并继续后续路线（进回补队列）。
TOUR_WAYPOINT_DEADLINE_SEC = 60.0
TOUR_JUMP_HOLD_SEC = 0.42
TOUR_ACTIVE_TIMEOUT_SEC = 5.0
#: 绳顶判定容差：覆盖小地图黄点一格（约 16px）纵向量化误差，避免把已到顶判成未到顶
TOUR_CLIMB_TOP_TOL = 16
TOUR_CLIMB_STEP_OFF_PX = 20.0
TOUR_CLIMB_STEP_OFF_TRIGGER_TOL = 36.0
TOUR_CLIMB_STEP_OFF_TIMEOUT_SEC = 1.2
#: 爬到绳顶后角色可能还挂在绳上，需继续按住 up 至少该时长完成翻越站上平台
TOUR_CLIMB_DISMOUNT_SEC = 0.5
#: 同一条必需边连续尝试失败达到该次数后跳过，保证巡游能继续走完并在报告中列出缺失
TOUR_EDGE_MAX_ATTEMPTS = 3
#: 普通路径中的边连续失败后临时拉黑，迫使寻路改走其他路线
TOUR_FAILED_EDGE_BLOCK_SEC = 45.0
#: 边失败退避的基准秒数：连续失败按 1/3/6 倍递增（15 → 45 → 90）
TOUR_EDGE_BACKOFF_BASE_SEC = 15.0
#: 同图传送门过图瞬间画面/小地图会短暂不可读，允许该时长内的盲区不触发 P0 急停
#: （实测过图后地图名最长 2.7s 才恢复可读，2.5s 会正好卡在临界点踢停整轮）
PORTAL_TRANSITION_GRACE_SEC = 4.0
#: 巡游模式下的失位握持上限：短于该时长只握持不发键，超过仍按定位丢失急停
#: （实测被遮挡/过图时小地图可连续 4s 以上配准不出，6s 上限会正好踢停整轮）
TOUR_BLIND_HOLD_SEC = 10.0
#: 下跳落点判定容差：覆盖小地图黄点一格（约 16px）纵向量化误差
TOUR_DROP_LAND_TOL = 20.0
TOUR_JUMP_LAND_TOL = 12.0
#: 上跳落地判定的「相对上升」容差：小地图黄点纵轴有几十像素系统偏置（点精灵对齐脚底
#: + 16px 量化 + 滚动配准），绝对 land_y 判 12px 会两头出错——真机实测 jump_p59_p60
#: 单边空转 38s（要么永远判不到、要么起跳前就误判成功并反复重跳）。
TOUR_JUMP_RISE_TOL = 8.0
#: 上跳最少确认时长：起跳瞬间读数还在上升段，过早判落地会把半程当完成
TOUR_JUMP_MIN_SEC = 0.45
#: 上跳动作超时：一次跳跃滞空不到 1.2s，跳不上去要尽快判失败退避，而不是按 5s 干等
TOUR_JUMP_ACTIVE_TIMEOUT_SEC = 1.8
#: 爬绳时「地图触发点」与「绳子实际 x」的允许偏差：超过就先走到绳正下方再起跳
TOUR_CLIMB_ROPE_ALIGN_MIN_DX = 20.0
#: 爬绳助跑过冲后的「空中提前收键」补偿：每次按实测过冲量加码，上限为该值
TOUR_CLIMB_RELEASE_LEAD_MAX_PX = 32.0
TOUR_CLIMB_RELEASE_LEAD_STEP_PX = 8.0
#: 横向跳跃落地确认：主画面里角色水平位移达到该像素即认定「已经跳过去」
#: （小地图黄点滞后/纵轴钳制会导致落地平台迟迟判不出来，必须用主画面独立确认）
TOUR_JUMP_VISUAL_CONFIRM_PX = 52.0
#: 爬绳超时按绳子实际长度动态放宽（爬速约 110px/s，另留抓绳/休息余量）
TOUR_CLIMB_SPEED = 110.0
TOUR_CLIMB_TIMEOUT_MARGIN_SEC = 4.0
# 小地图黄点纵向存在约 30px 的锚点偏差（点精灵底边对齐脚底），吸附平台时放宽容差并用上一帧平台做滞回
LOCATE_FALLBACK_Y_TOL = 60.0
LOCATE_HYSTERESIS_Y_TOL = 55.0
#: 平台身份切换确认时长：上下相邻平台（p39/p43/p44、p66/p68 等相距 50~100px 且 x 重叠）
#: 在同一次站立时会被 16px 量化 + 滚动配准噪声轮流吸附，每帧改判都会判成「偏离路线」
#: 并清空进行中的跳跃/爬绳，于是角色反复走回边缘掉下去。新平台必须持续这么久才认切换。
LOCATE_SWITCH_CONFIRM_SEC = 0.30
#: 徘徊容差上限：旧平台偏差已超过两个台阶级时不再等确认，直接改判（真掉层）
LOCATE_HOLD_MAX_Y_TOL = 120.0
#: 纵向速度超过该值视为正在下落：边掉边吸附必须立刻生效，否则会以为还站在上层
LOCATE_SWITCH_VY_BYPASS = 250.0
# 走位前探空：前方这么多像素内有真实地面段才允许迈步，否则停在原地等重规划
TOUR_GAP_PROBE_PX = 26.0
#: 探空时允许的高度差：覆盖小地图黄点约 ±20px 纵向抖动，又明显小于一个平台台阶（48~64px）
TOUR_GAP_PROBE_Y_TOL = 32.0
#: 目标离脚底不足该距离时不必探空（原地微调站位）
TOUR_GAP_PROBE_MIN_DX = 12.0
#: 沿行进方向扫描地面段的最大距离与步长：用来判断空隙宽度是否在跳跃能力内
TOUR_GAP_SCAN_MAX_PX = 260.0
TOUR_GAP_SCAN_STEP_PX = 8.0
#: 能安全跳过去的空隙上限：直接取标定物理模型的平地安全跳距，避免硬编码漂移
TOUR_GAP_MAX_JUMP_PX = physical_jump_metrics().safe_range
DEFAULT_RNG_SEED = 20240101
#: 连续脱困升级：这么多秒内触发这么多次脱困仍无位移，就改为主动下跳换层
TOUR_UNSTUCK_WINDOW_SEC = 20.0
TOUR_UNSTUCK_DROP_ATTEMPTS = 3
MONSTER_LABELS = frozenset({"monster", "mob", "target", "enemy"})
OTHER_PLAYER_LABELS = frozenset({"other_player", "player_other", "other"})


@dataclass(frozen=True, slots=True)
class ArbiterContext:
    """裁决所需的只读上下文：地图、技能、配置、物理档案，以及可选的记忆/锁存。

    pixel_scale 与 obs_lag 不再硬编码：优先取显式入参，其次取物理档案，
    档案缺失时退到内置估计档案（其来源已标记为「内置估计」并由加载器告警）。
    """

    topology: MapTopology
    skills: JobSkillProfile
    config: BotConfig
    memory: MapExperienceMemory | None = None
    #: 跨地图通用动作记忆（几何桶先验）：新图冷启动时提供动作参数与软惩罚
    motion_memory: MotionPriorMemory | None = None
    latch: PathLatch | None = None
    physics: PhysicsProfile | None = None
    pixel_scale_x: float | None = None
    pixel_scale_y: float | None = None
    obs_lag_sec: float | None = None
    goal_x: float | None = None
    goal_y: float | None = None
    #: 全图巡游测试模式：按拓扑依次经过所有平台与绳索，不主动打怪/休息
    tour_mode: bool = False
    #: 基准巡游路线缓存：由装配层注入，裁决层只向它要路线、不关心文件格式
    tour_route: TourRouteCache | None = None

    def __post_init__(self) -> None:
        baseline = self.physics if self.physics is not None else default_physics_profile()
        scale_x = baseline.pixel_scale if self.pixel_scale_x is None else float(self.pixel_scale_x)
        scale_y = baseline.pixel_scale if self.pixel_scale_y is None else float(self.pixel_scale_y)
        lag = baseline.obs_lag if self.obs_lag_sec is None else float(self.obs_lag_sec)
        if scale_x <= 0.0 or scale_y <= 0.0:
            raise ValueError(f"像素比例必须为正：pixel_scale=({scale_x}, {scale_y})")
        if lag < 0.0:
            raise ValueError(f"观测延迟不得为负：obs_lag_sec={lag}")
        object.__setattr__(self, "pixel_scale_x", scale_x)
        object.__setattr__(self, "pixel_scale_y", scale_y)
        object.__setattr__(self, "obs_lag_sec", lag)


#: 需要写入边记忆的动作类型（其它动作只统计成功率，不做参数微调）
EDGE_MEMORY_ACTIONS = frozenset({"climb_up", "jump_up", "jump_across"})


@dataclass(frozen=True, slots=True)
class EdgePrior:
    """边的软先验（只读）：参数微调值 + 来源标记，便于日志与测试追溯。

    记忆只提供软先验，绝不参与 P0~P3 安全判定，也不改变拓扑寻路的结果集合。
    """

    trigger_x_offset: float = 0.0
    release_lead: float = 0.0
    geom_key: str = ""
    source: str = "map"


class Arbiter:
    """P0~P5 主裁决器。"""

    def __init__(
        self,
        initial_energy: float = 1.0,
        latch: PathLatch | None = None,
        rng: random.Random | None = None,
        random_source: RandomSource | None = None,
    ) -> None:
        self._state = ArbiterState(initial_energy)
        self._latch = latch if latch is not None else PathLatch()
        self._context: ArbiterContext | None = None
        self._last_planned_edge: str | None = None
        # 全图巡游状态：航点进度、当前边动作、台阶卡滞检测、受击标记
        self._tour_topology_id: int | None = None
        self._tour_waypoints: tuple[TourWaypoint, ...] = ()
        self._tour_index = 0
        self._tour_goal: TourWaypoint | None = None
        self._tour_last_node_id: str | None = None
        self._tour_covered_nodes: set[str] = set()
        self._tour_covered_edges: set[str] = set()
        # 上一轮持久化下来的覆盖进度：生成路线时跳过这些平台/边，跨次累计到全覆盖
        self._tour_restored_nodes: set[str] = set()
        self._tour_restored_edges: set[str] = set()
        # 边执行事件（成功/失败与实测落点）：供经验记忆与寻路降权消费，每帧由外部取走
        self._edge_events: list[dict] = []
        self._edge_fail_streak: dict[str, int] = {}
        # 卡滞放弃的航点：主路线走完后回补一轮；放弃原因计数供报告分析
        self._tour_deferred: list[TourWaypoint] = []
        self._tour_abandon_reasons: dict[str, int] = {}
        self._tour_requeue_done = False
        self._tour_edge_attempts: dict[str, int] = {}
        # 爬绳「助跑过冲」实测记录：边 -> 空中需提前收键的水平距离（px）
        # 绳底贴边的绳按下发助跑点起跳后，松方向太晚会被惯性带出平台边沿掉层，
        # 这里把实测过冲量回灌成提前量，下一次起跳提前收键
        self._tour_climb_release_lead: dict[str, float] = {}
        # 先验日志去重：每条边只在实际参数变化时打印一次，避免每帧刷屏
        self._tour_prior_logged: dict[str, tuple[str, float, float]] = {}
        # 圈次与「边在哪一圈被覆盖」：用来区分「本轮刚完成」与「上一轮就覆盖、本轮只剩空航点」
        self._tour_lap = 0
        self._tour_edge_covered_lap: dict[str, int] = {}
        self._tour_complete_logged = False
        self._tour_active_action: str | None = None
        self._tour_active_edge_id: str | None = None
        self._tour_active_target_x: float | None = None
        self._tour_active_start_x: float | None = None
        self._tour_active_land_y: float | None = None
        self._tour_active_started_at = 0.0
        self._tour_active_start_y: float | None = None
        self._tour_active_delta_y: float | None = None
        self._tour_active_to_node: str | None = None
        self._tour_active_land_x: float | None = None
        self._tour_active_jump_dir: str | None = None
        # 起跳瞬间主画面里角色框中心 x：落地判定用主画面独立确认，不只依赖小地图黄点
        self._tour_active_player_x: float | None = None
        self._tour_active_takeoff_x: float | None = None
        self._tour_active_timeout_sec = TOUR_ACTIVE_TIMEOUT_SEC
        self._tour_air_since: float | None = None
        self._tour_platform_since: float | None = None
        self._tour_still_y: float | None = None
        self._tour_still_y_at = 0.0
        # 探空告警节流：站在空隙边缘时每帧都会探到空，日志必须限速
        self._tour_gap_log_at = 0.0
        # 本帧读不到地图（map_id 为空）的起始时间：过图宽限用，避免单帧踢停整轮
        self._map_unknown_since: float | None = None
        # 最近几次脱困的时刻：连续无位移达到阈值就升级为主动下跳换层
        self._unstuck_times: list[float] = []
        self._tour_recover_ref_xy: tuple[float, float] | None = None
        self._tour_recover_ref_at = 0.0
        self._tour_recover_until = 0.0
        self._last_located_node_id: str | None = None
        # 平台身份改判的候选与起始时刻：纵向量化噪声下必须持续确认才切换
        self._tour_waypoint_key: tuple[int, str] | None = None
        self._tour_waypoint_since = 0.0
        self._locate_candidate_id: str | None = None
        self._locate_candidate_since = 0.0
        self._tour_stall_since: float | None = None
        self._tour_blocked_since: float | None = None
        self._tour_last_x: float | None = None
        self._tour_progress_x: float | None = None
        self._tour_progress_dir = 0
        self._tour_jump_until = 0.0
        self._tour_jump_dir: str | None = None
        self._tour_grace_until = 0.0
        self._tour_damaged_pending = False
        self._tour_hold_log_at = 0.0
        # 三条恢复路径各自独立的日志节流时间戳：共用 _tour_hold_log_at 会让「等待落地」
        # 每 1s 刷新一次，把「已站稳」和「持续悬空」两条告警的判据差值压成 0，永远不输出
        self._tour_steady_log_at = 0.0
        self._tour_air_log_at = 0.0
        # 寻路无解计时：连续无解超过 TOUR_NO_PATH_ABANDON_SEC 就放弃当前航点推进
        self._tour_no_path_since: float | None = None
        self._tour_nopath_log_at = 0.0
        # 拟人化随机统一走 RandomSource：(seed, stream, tag, tick, index) 可回放；
        # 仍兼容旧的 rng 入参，但只用来派生一个稳定种子。
        if random_source is not None:
            self._random = random_source
        elif rng is not None:
            self._random = RandomSource(rng.getrandbits(63))
        else:
            self._random = RandomSource(DEFAULT_RNG_SEED)
        # 精力周期/休息时长用独立随机流，避免挤占原有人类化动作的随机序列
        self._rest_random = RandomSource(self._random.seed ^ 0x9E3779B9)
        self._factors: FatigueFactors = fatigue_factors(self._state.energy)

    # ---------------- 对外 ----------------

    @property
    def state(self) -> ArbiterState:
        return self._state

    @property
    def random_source(self) -> RandomSource:
        return self._random

    def freeze_energy(self, now: float | None = None) -> None:
        """急停/失焦/人工接管期间冻结精力（只推进时间戳，不加减）。"""
        self._state.freeze_energy(time.monotonic() if now is None else float(now))

    def resume_energy(self, now: float | None = None) -> None:
        """解除精力冻结并从当前时刻重新计时。"""
        self._state.resume_energy(time.monotonic() if now is None else float(now))

    def bind(self, context: ArbiterContext) -> None:
        self._context = context

    def pop_edge_events(self) -> list[dict]:
        """取走本帧边执行事件（成功/失败与实测落点）；无事件返回空列表。"""
        events = self._edge_events
        self._edge_events = []
        return events

    def _record_edge_event(self, edge_id: str | None, result: str, **detail) -> None:
        if not edge_id:
            return
        if result == "success":
            self._edge_fail_streak.pop(edge_id, None)
        self._enrich_edge_event(edge_id, detail)
        self._edge_events.append({"edge_id": edge_id, "result": result, **detail})

    def _enrich_edge_event(self, edge_id: str, detail: dict[str, Any]) -> None:
        """给动作类边事件补齐记忆所需字段：动作、触发点偏移、提前收键、几何桶键。

        只补字段不改语义；缺哪个就不写哪个（零静默失败：宁可少记也不猜）。
        """
        ctx = self._context
        topology = ctx.topology if ctx is not None else None
        edge = topology.edge(edge_id) if topology is not None else None
        action = str(detail.get("action") or (edge.action if edge is not None else ""))
        if action not in EDGE_MEMORY_ACTIONS:
            return
        detail.setdefault("action", action)
        lead = self._tour_climb_release_lead.get(edge_id)
        if lead is not None:
            detail.setdefault("release_lead", round(float(lead), 2))
        if (
            self._tour_active_edge_id == edge_id
            and self._tour_active_trigger_offset is not None
        ):
            detail.setdefault("trigger_x_offset", round(self._tour_active_trigger_offset, 2))
        if edge is not None and topology is not None:
            detail.setdefault(
                "geom_key",
                edge_geometry_key(
                    edge,
                    topology.node(edge.from_node),
                    topology.node(edge.to_node),
                ),
            )

    def _resolve_edge_prior(
        self, ctx: ArbiterContext | None, edge
    ) -> EdgePrior:
        """按优先级取边参数：单图实测(>=2) → 跨图几何桶(>=3) → 地图原值(0)。

        记忆只提供软先验：任何来源都经过硬限幅，且不改变边的拓扑可达性。
        """
        resolved = ctx if ctx is not None else self._context
        topology = resolved.topology if resolved is not None else None
        memory = resolved.memory if resolved is not None else None
        geom_key = ""
        if topology is not None:
            geom_key = edge_geometry_key(
                edge, topology.node(edge.from_node), topology.node(edge.to_node)
            )
        if memory is not None and memory.edge_samples(edge.edge_id) >= EDGE_PARAM_MIN_SAMPLES:
            # v1 老记录只有成败计数、没有实测参数时不参与抢占，继续落到跨图几何先验
            params = memory.edge_param_prior(edge.edge_id)
            if params is not None:
                return EdgePrior(
                    trigger_x_offset=float(params.get("trigger_x_offset", 0.0)),
                    release_lead=float(params.get("release_lead", 0.0)),
                    geom_key=geom_key,
                    source="map_memory",
                )
        motion = resolved.motion_memory if resolved is not None else None
        if motion is not None and geom_key:
            prior = motion.lookup(geom_key, min_samples=MOTION_MIN_SAMPLES)
            if prior is not None:
                return EdgePrior(
                    trigger_x_offset=float(prior.get("trigger_x_offset", 0.0)),
                    release_lead=float(prior.get("release_lead", 0.0)),
                    geom_key=geom_key,
                    source="motion_memory",
                )
        return EdgePrior(geom_key=geom_key, source="map")

    def _block_edge_with_backoff(self, edge_id: str, now: float) -> float:
        """失败边按连续失败次数退避拉黑：15s → 45s → 90s。

        旧逻辑一刀切拉黑 90 秒，一次落地误判就会让某个缺口长期不再尝试；
        退避让偶发失败快速重试，连续失败才真正冷却。
        """
        count = self._edge_fail_streak.get(edge_id, 0) + 1
        self._edge_fail_streak[edge_id] = count
        ttl = TOUR_EDGE_BACKOFF_BASE_SEC * (1.0, 3.0, 6.0)[min(count - 1, 2)]
        self._state.block_edge(edge_id, now, ttl)
        return ttl

    def block_edge(self, edge_id: str, now: float | None = None) -> None:
        """外部上报失败边：按配置的 TTL 拉黑，到期自动遗忘。"""
        ctx = self._context
        if ctx is None:
            raise ValueError("Arbiter 未绑定 ArbiterContext，无法读取遗忘冷却配置")
        timestamp = time.monotonic() if now is None else float(now)
        self._state.block_edge(edge_id, timestamp, ctx.config.humanize.edge_block_ttl_sec)

    def blocked_edges(self, now: float | None = None) -> frozenset[str]:
        timestamp = time.monotonic() if now is None else float(now)
        return self._state.blocked_edges(timestamp)

    def reset_transient(self) -> None:
        """清空裁决瞬态（卡死/空挥/喝药/走神计时）并解除路径锁存。"""
        self._state.reset_transient()
        self._clear_tour_active()
        self._tour_stall_since = None
        self._tour_blocked_since = None
        self._tour_last_x = None
        self._tour_progress_x = None
        self._tour_progress_dir = 0
        self._tour_jump_until = 0.0
        self._tour_jump_dir = None
        self._tour_grace_until = 0.0
        self._tour_damaged_pending = False
        latch = self._latch
        if latch is None:
            return
        reset = getattr(latch, "reset", None)
        if callable(reset):
            reset()
            return
        invalidate = getattr(latch, "invalidate", None)
        if callable(invalidate):
            invalidate()

    def decide(
        self,
        snapshot: WorldSnapshot,
        now: float | None = None,
        context: ArbiterContext | None = None,
    ) -> ActionIntent:
        ctx = context if context is not None else self._context
        if ctx is None:
            raise ValueError("Arbiter 需要 ArbiterContext 才能裁决")
        timestamp = time.monotonic() if now is None else float(now)
        cfg = ctx.config
        state = self._state
        self._random.next_tick()

        # 血量未知（-1.0 或显式标记）时不得喂给受击/喝药统计，避免误判掉血与喝药失败
        hp_known = snapshot.hp_ratio >= 0.0 and not bool(snapshot.debug_meta.get("hp_unknown"))
        damaged = state.observe_vitals(snapshot.hp_ratio, snapshot.mp_ratio, timestamp) if hp_known else False
        if ctx.tour_mode and damaged:
            self._tour_damaged_pending = True
        # P0 条件先算出来：急停帧要冻结精力，并立即退出休息
        emergency = self._decide_p0(snapshot, cfg, now)

        monsters = self._monsters_world(snapshot, ctx)
        others = self._other_players_world(snapshot, ctx)
        node = self._locate_node(ctx, snapshot, timestamp)

        # 在线记忆闭环：优先按 VR/滚动可见窗口更新全部可见平台的刷怪数量与周期；
        # 没有可见窗口元数据时退回旧的“仅本平台”观测，保持兼容。
        visible_rect_raw = snapshot.debug_meta.get("visible_world_rect")
        visible_rect: tuple[float, float, float, float] | None = None
        if isinstance(visible_rect_raw, (tuple, list)) and len(visible_rect_raw) == 4:
            try:
                visible_rect = tuple(float(v) for v in visible_rect_raw)  # type: ignore[assignment]
            except (TypeError, ValueError):
                logger.warning("visible_world_rect 元数据非法：%r，忽略可见窗口记忆", visible_rect_raw)
        if ctx.memory is not None:
            if visible_rect is not None:
                try:
                    ctx.memory.observe_visible(
                        ctx.topology,
                        snapshot.world_x,
                        None if node is None else node.node_id,
                        visible_rect,
                        monsters,
                        timestamp,
                    )
                except ValueError as exc:
                    logger.warning("按可见窗口更新地图记忆失败：%s", exc)
            elif node is not None:
                same_floor_xs = [
                    monster_x
                    for monster_x, monster_y in monsters
                    if node.y_distance(monster_y) <= SAME_FLOOR_TOLERANCE
                ]
                ctx.memory.observe(node.node_id, snapshot.world_x, same_floor_xs, timestamp)

        state.advance_energy(timestamp, cfg.fatigue, frozen=emergency is not None)
        self._factors = fatigue_factors(state.energy)
        self._update_fatigue_mode(
            snapshot,
            ctx,
            node,
            monsters,
            cfg,
            timestamp,
            emergency=emergency is not None,
            damaged=damaged,
            hp_known=hp_known,
        )
        if ctx.tour_mode and state.mode is FatigueMode.RESTING and self._tour_active_action is not None:
            # 巡游途中进入精力休息：中止当前原子边动作，保留巡游目标，恢复后自动重新规划回归
            self._clear_tour_active()
            (ctx.latch if ctx.latch is not None else self._latch).invalidate()
        stuck = state.update_position(timestamp, snapshot.world_x, snapshot.world_y)

        intent = (
            emergency
            or self._decide_p3(snapshot)
            or self._decide_p1(snapshot, cfg, timestamp)
            or self._decide_p2(ctx, node, snapshot, timestamp, stuck)
            or self._decide_p4(snapshot, ctx, node, monsters, others, timestamp)
            or self._decide_p5(snapshot, ctx, node, timestamp)
        )

        intent = self._attach_observation(intent)
        state.set_activity(_ACTIVITY_BY_INTENT.get(intent.intent_type, "idle"), timestamp)
        return intent

    def _attach_observation(self, intent: ActionIntent) -> ActionIntent:
        """把本帧的 energy gap 与随机抽样五元组挂到 debug_meta，供黑匣子复盘。"""
        meta = dict(intent.debug_meta)
        if intent.intent_type in ("navigate", "reposition", "attack", "dash"):
            if self._factors.efficiency < 1.0 - 1e-9:
                meta.setdefault("energy_efficiency", round(self._factors.efficiency, 4))
            if self._factors.mistake_risk > 0.0:
                meta.setdefault("mistake_risk", round(self._factors.mistake_risk, 4))
        gap = self._state.consume_energy_gap()
        if gap > 0.0:
            meta["energy_gap"] = round(gap, 6)
            meta["energy_gap_total"] = round(self._state.energy_gap_total, 6)
        draws = self._random.drain()
        # 只把「真正影响拟人动作」的抽样挂到黑匣子：走神/P5 微调帧，或休息相关抽样；
        # 其余逐帧探针抽样只写 DEBUG 日志，避免污染战斗/走位意图的 debug_meta。
        if draws and (
            intent.intent_type in ("hold", "rest", "idle")
            or any(draw.stream == "rest" for draw in draws)
        ):
            meta["random_draws"] = [draw.to_token() for draw in draws]
        if not meta:
            return intent
        return replace(intent, debug_meta=meta)

    # ---------------- P0 ~ P3 ----------------

    def _decide_p0(
        self, snapshot: WorldSnapshot, cfg: BotConfig, now: float
    ) -> ActionIntent | None:
        if cfg.map_id and snapshot.map_id != cfg.map_id:
            if snapshot.map_id:
                return ActionIntent(
                    P0_EMERGENCY,
                    "emergency_stop",
                    None,
                    None,
                    None,
                    True,
                    True,
                    (),
                    f"脱图：期望地图 {cfg.map_id}，实际 {snapshot.map_id}",
                )
            # map_id 为空 = 本帧没读出地图（过图/滚动配准失败），不是「确认换图」。
            # 单帧读不到就把整轮踢停，会让每次过传送门都终止长跑；
            # 这里按 PORTAL_TRANSITION_GRACE_SEC 给过图宽限，超时仍照常急停。
            if self._map_unknown_since is None:
                self._map_unknown_since = float(now)
            if float(now) - self._map_unknown_since > PORTAL_TRANSITION_GRACE_SEC:
                return ActionIntent(
                    P0_EMERGENCY,
                    "emergency_stop",
                    None,
                    None,
                    None,
                    True,
                    True,
                    (),
                    f"脱图：地图持续 {float(now) - self._map_unknown_since:.1f}s 无法识别"
                    f"（期望 {cfg.map_id}）",
                )
        else:
            self._map_unknown_since = None
        if snapshot.frame_stale:
            return ActionIntent(
                P0_EMERGENCY,
                "emergency_stop",
                None,
                None,
                None,
                True,
                True,
                (),
                "画面冻结（frame_stale），停手保护",
                debug_meta={"fail_code": FailCode.FRAME_STALE.value},
            )
        in_portal_transition = (
            self._context is not None
            and self._context.tour_mode
            and self._tour_active_action == "portal"
            and self._tour_active_started_at is not None
            and 0.0 <= now - self._tour_active_started_at <= PORTAL_TRANSITION_GRACE_SEC
        )
        if (
            snapshot.is_blind
            and snapshot.blind_duration >= cfg.safety.blind_timeout_sec
            and not in_portal_transition
        ):
            if (
                self._context is not None
                and self._context.tour_mode
                and snapshot.blind_duration < TOUR_BLIND_HOLD_SEC
            ):
                # 巡游中短暂失位（小地图配准抖一下/连续障碍遮挡）不该终结整轮：
                # 握持不发键等定位恢复；超过 TOUR_BLIND_HOLD_SEC 仍失明则照常急停。
                return ActionIntent(
                    P4_COMBAT,
                    "hold",
                    None,
                    None,
                    None,
                    False,
                    False,
                    (),
                    f"巡游短暂失位（盲区 {snapshot.blind_duration:.2f}s），握持等待定位恢复",
                )
            return ActionIntent(
                P0_EMERGENCY,
                "emergency_stop",
                None,
                None,
                None,
                True,
                True,
                (),
                f"定位丢失（盲区 {snapshot.blind_duration:.2f}s），停手保护",
            )
        if snapshot.hp_ratio < 0.0 or bool(snapshot.debug_meta.get("hp_unknown")):
            return ActionIntent(
                P0_EMERGENCY,
                "emergency_stop",
                None,
                None,
                None,
                True,
                True,
                (),
                "血量未知，停止输出保护",
            )
        emergency_hp = cfg.safety.emergency_hp_threshold
        if 0.0 < emergency_hp and snapshot.hp_ratio < emergency_hp:
            return ActionIntent(
                P0_EMERGENCY,
                "emergency_stop",
                None,
                None,
                None,
                True,
                True,
                (),
                f"血量 {snapshot.hp_ratio:.2f} 低于紧急阈值 {emergency_hp:.2f}，立即停手保命",
            )
        if self._state.failed_potions >= cfg.safety.max_failed_potions:
            return ActionIntent(
                P0_EMERGENCY,
                "emergency_stop",
                None,
                None,
                None,
                True,
                True,
                (),
                f"连续喝药无效 {self._state.failed_potions} 次，疑似脱图/无法回血",
            )
        return None

    def _decide_p1(
        self, snapshot: WorldSnapshot, cfg: BotConfig, now: float
    ) -> ActionIntent | None:
        safety = cfg.safety
        if self._state.has_pending_potion(now):
            return None
        hp_low = snapshot.hp_ratio < safety.potion_hp_threshold
        mp_low = snapshot.mp_ratio < safety.potion_mp_threshold
        if not (hp_low or mp_low):
            return None
        kind = "hp" if hp_low else "mp"
        key = safety.hp_key if hp_low else safety.mp_key
        self._state.note_potion(kind, snapshot.hp_ratio, snapshot.mp_ratio, now)
        return ActionIntent(
            P2_SURVIVAL,
            "potion",
            None,
            None,
            kind,
            True,
            False,
            (key,),
            f"{'血量' if hp_low else '蓝量'}过低：hp={snapshot.hp_ratio:.2f} mp={snapshot.mp_ratio:.2f}，先喝药保命（旁路动作，不抢占原子动作）",
        )

    def _decide_p2(
        self,
        ctx: ArbiterContext,
        node: PlatformNode | None,
        snapshot: WorldSnapshot,
        now: float,
        stuck: float,
    ) -> ActionIntent | None:
        cfg = ctx.config
        if stuck < cfg.safety.stuck_timeout_sec:
            return None
        # 连续脱困都没位移时必须升级：真机实测原地跳+换方向可以无限重复（每 2.5s 一次，
        # 60s+ 一动不动），而竖向地图里最可靠的脱困是主动下跳换一层再重新规划。
        self._unstuck_times = [
            value for value in self._unstuck_times if now - value <= TOUR_UNSTUCK_WINDOW_SEC
        ]
        self._unstuck_times.append(now)
        if len(self._unstuck_times) >= TOUR_UNSTUCK_DROP_ATTEMPTS:
            self._unstuck_times.clear()
            if self._last_planned_edge is not None:
                self._state.block_edge(
                    self._last_planned_edge, now, cfg.humanize.edge_block_ttl_sec
                )
            self._state.reset_stuck()
            logger.warning(
                "连续 %d 次脱困都没有位移（%.1fs）：改为主动下跳换层，world=(%.1f, %.1f)",
                TOUR_UNSTUCK_DROP_ATTEMPTS,
                stuck,
                snapshot.world_x,
                snapshot.world_y,
            )
            return ActionIntent(
                P3_UNSTUCK,
                "navigate",
                snapshot.world_x,
                snapshot.world_y,
                None,
                True,
                True,
                (),
                f"连续脱困无位移 {stuck:.1f}s：主动下跳换层",
                debug_meta={
                    "edge_action": "drop_down",
                    "fail_code": FailCode.STUCK.value,
                },
            )
        if self._last_planned_edge is not None:
            self._state.block_edge(
                self._last_planned_edge, now, cfg.humanize.edge_block_ttl_sec
            )
            logger.warning(
                "卡死 %.1fs：拉黑边 %s 并尝试脱困", stuck, self._last_planned_edge
            )
        self._state.reset_stuck()
        if ctx.tour_mode and self._tour_goal is not None:
            # 巡游中卡在台阶前时朝当前巡游目标跳，避免被平台中心带偏方向
            target_x = self._tour_goal.x
            target_y = self._tour_goal.y
        else:
            target_x = None if node is None else (node.x_min + node.x_max) / 2.0
            target_y = None if node is None else node.y
        return ActionIntent(
            P3_UNSTUCK,
            "unstuck",
            target_x,
            target_y,
            None,
            True,
            True,
            ("jump",),
            f"移动指令无效 {stuck:.1f}s，脱困并换点",
            debug_meta={"fail_code": FailCode.STUCK.value},
        )

    def _decide_p3(self, snapshot: WorldSnapshot) -> ActionIntent | None:
        if not snapshot.lie_detect_triggered:
            return None
        return ActionIntent(
            P1_YIELD,
            "yield",
            None,
            None,
            None,
            True,
            False,
            (),
            "测谎触发：停止输出让权",
            debug_meta={"fail_code": FailCode.LIE_DETECT.value},
        )

    # ---------------- P4 战斗与移动 ----------------

    def _decide_p4(
        self,
        snapshot: WorldSnapshot,
        ctx: ArbiterContext,
        node: PlatformNode | None,
        monsters: list[tuple[float, float]],
        others: list[tuple[float, float]],
        now: float,
    ) -> ActionIntent | None:
        skills = ctx.skills
        cfg = ctx.config
        state = self._state

        resting = state.mode is FatigueMode.RESTING
        side = [] if resting else self._collect_side(ctx, now)

        if not resting:
            short_rest = self._maybe_short_rest(snapshot, monsters, node, cfg, now)
            if short_rest is not None:
                return self._attach_side(short_rest, side)

        if (
            ctx.tour_mode
            and not resting
            and state.rest_destination is None
            and self._tour_active_action is None
            and self._should_settle_for_rest(snapshot, node, monsters, cfg)
        ):
            # 低精力但还在移动（或顶住障碍）：先松手站稳，下一帧满足站稳门控后进入安全休息
            return self._attach_side(
                self._tour_hold("精力不足：先松手站稳，准备进入安全休息"),
                side,
            )

        if not resting and state.rest_destination is not None:
            # 精力到阈值且当前位置不安全：暂停刷怪/巡游，优先导航去安全区休息
            if ctx.tour_mode and self._tour_active_action is not None:
                self._clear_tour_active()
                (ctx.latch if ctx.latch is not None else self._latch).invalidate()
            rest_nav = self._navigate_intent(
                snapshot, ctx, node, others, monsters, now, side
            )
            if rest_nav is not None:
                return rest_nav

        if ctx.tour_mode and not resting:
            tour_intent = self._tour_intent(snapshot, ctx, node, now)
            if tour_intent is not None:
                return self._attach_side(tour_intent, side)

        buff_intent = self._buff_intent(snapshot, monsters, skills, cfg, now)
        if buff_intent is not None:
            return self._attach_side(buff_intent, side)

        if resting:
            return None  # 休息交给 P5（边路喂宠等由 P5 统一挂接）

        pause_intent = self._maybe_idle_pause(cfg, now)
        if pause_intent is not None:
            return self._attach_side(pause_intent, side)

        # 空挥/打不动：目标长时间不变 → 临时拉黑当前区域并换点
        whiff_sec = state.update_whiff(now, monsters, snapshot.world_x, snapshot.world_y)
        whiff_timeout = max(cfg.safety.stuck_timeout_sec, WHIFF_MIN_SEC)
        if whiff_sec >= whiff_timeout:
            state.reset_whiff()
            state.block_whiff_area(
                None if node is None else node.node_id, now, WHIFF_BLOCK_TTL_SEC
            )
            logger.warning("空挥 %.1fs 未造成变化，临时换点", whiff_sec)
            reposition = self._reposition_goal(ctx, snapshot, node)
            if reposition is not None:
                return self._attach_side(
                    ActionIntent(
                        P4_COMBAT,
                        "reposition",
                        reposition[0],
                        reposition[1],
                        None if node is None else node.node_id,
                        False,
                        False,
                        (),
                        f"空挥 {whiff_sec:.1f}s 无进展，临时换点清怪",
                        debug_meta={"fail_code": FailCode.WHIFF.value},
                    ),
                    side,
                )

        facing = self._choose_facing(monsters, snapshot, skills, cfg)
        # 精力越低刷怪效率越低：攻击后额外间隔随疲劳连续增加
        skill = (
            None
            if state.attack_fatigue_blocked(now)
            else self._select_attack(skills, monsters, snapshot, facing, cfg, now)
        )
        if skill is not None:
            hits = skills.count_hits(
                skill, snapshot.world_x, snapshot.world_y, facing, monsters
            )
            mistake_meta: dict[str, object] = {}
            effective_facing = facing
            risk = self._factors.mistake_risk
            if risk > 0.0:
                miss_probability = min(
                    1.0, float(cfg.fatigue.attack_miss_prob_max) * risk
                )
                if miss_probability > 0.0 and self._random.chance(
                    miss_probability, stream="fatigue", tag="attack_miss"
                ):
                    effective_facing = -facing if facing != 0 else -1
                    mistake_meta["mistake"] = "attack_miss"
                    mistake_meta["mistake_risk"] = round(risk, 4)
                    logger.debug(
                        "精力低触发攻击打空失误：energy=%.2f 朝向 %d→%d",
                        state.energy,
                        facing,
                        effective_facing,
                    )
            state.mark_cast(skill.skill_id, now, skill.cooldown_sec)
            state.last_facing = effective_facing
            self._track_target(monsters, snapshot, effective_facing)
            self._advance_combo(skills, skill.skill_id, now)
            delay = state.apply_attack_fatigue(now, self._factors.efficiency, cfg.fatigue)
            meta = {
                "facing": effective_facing,
                "skill_key": skill.key,
                "can_hold": skill.can_hold,
                "cast_lock_sec": skill.cast_lock_sec,
                **mistake_meta,
            }
            if delay > 0.0:
                meta["attack_fatigue_delay"] = round(delay, 4)
            return self._attach_side(
                ActionIntent(
                    P4_COMBAT,
                    "attack",
                    None,
                    None,
                    skill.skill_id,
                    False,
                    False,
                    (),
                    f"选定技能 {skill.skill_id}（命中 {hits} 只，朝向 {effective_facing}）",
                    debug_meta=meta,
                ),
                side,
            )

        dash_intent = self._dash_intent(snapshot, monsters, node, facing, skills, cfg, now)
        if dash_intent is not None:
            return self._attach_side(dash_intent, side)

        return self._navigate_intent(snapshot, ctx, node, others, monsters, now, side)

    def _buff_intent(
        self,
        snapshot: WorldSnapshot,
        monsters: list[tuple[float, float]],
        skills: JobSkillProfile,
        cfg: BotConfig,
        now: float,
    ) -> ActionIntent | None:
        state = self._state
        for buff in skills.buffs:
            if not state.skill_ready(buff.skill_id, now):
                continue
            # 需要站稳的 Buff：移动中不施法，等停下再开
            if not buff.can_cast_moving and abs(snapshot.vx) > SETTLE_SPEED:
                continue
            remaining = state.buff_remaining(buff.skill_id, now)
            if buff.kind is BuffKind.SUSTAIN:
                if remaining <= buff.renew_before_sec and self._is_safe(
                    snapshot, monsters, SAFE_BUFF_RADIUS
                ):
                    state.mark_cast(buff.skill_id, now, buff.cooldown_sec)
                    state.register_buff(buff.skill_id, now, buff.duration_sec)
                    return ActionIntent(
                        P4_COMBAT,
                        "buff",
                        None,
                        None,
                        buff.skill_id,
                        False,
                        False,
                        (buff.key,),
                        f"趁安全续期持续 Buff {buff.skill_id}（剩余 {remaining:.1f}s）",
                    )
            elif remaining <= 0.0 and len(monsters) >= cfg.combat.burst_min_monsters:
                state.mark_cast(buff.skill_id, now, buff.cooldown_sec)
                state.register_buff(buff.skill_id, now, buff.duration_sec)
                return ActionIntent(
                    P4_COMBAT,
                    "buff",
                    None,
                    None,
                    buff.skill_id,
                    False,
                    False,
                    (buff.key,),
                    f"怪数 {len(monsters)} 达标，开启爆发 Buff {buff.skill_id}",
                )
        return None

    def _select_attack(
        self,
        skills: JobSkillProfile,
        monsters: list[tuple[float, float]],
        snapshot: WorldSnapshot,
        facing: int,
        cfg: BotConfig,
        now: float,
    ) -> AttackSkillSpec | None:
        state = self._state
        px, py = snapshot.world_x, snapshot.world_y

        # 连招优先：时间窗内的 B 技能无条件优先
        for rule in skills.combos:
            if not (
                state.is_combo_followup(rule.rule_id, now)
                or state.is_combo_unlocked(rule.rule_id, now)
            ):
                continue
            followup = skills.attack(rule.followup_skill_id)
            if followup is None or not state.skill_ready(followup.skill_id, now):
                continue
            if skills.count_hits(followup, px, py, facing, monsters) > 0:
                return followup

        best_aoe: AttackSkillSpec | None = None
        best_aoe_score = 0.0
        best_single: AttackSkillSpec | None = None
        best_single_score = 0.0
        count = len(monsters)
        for skill in skills.attacks:
            if not state.skill_ready(skill.skill_id, now):
                continue
            hits = skills.count_hits(skill, px, py, facing, monsters)
            if hits <= 0:
                continue
            score = skill.damage_weight * hits
            if skill.kind is AttackKind.FRONT_SINGLE:
                # 单体技能是兜底：屏幕怪多但只有 1 只进入射程时，仍要能出手
                if best_single is None or score > best_single_score:
                    best_single, best_single_score = skill, score
                continue
            if hits < cfg.combat.aoe_min_monsters:
                continue
            if best_aoe is None or score > best_aoe_score:
                best_aoe, best_aoe_score = skill, score
        if best_aoe is not None:
            return best_aoe
        # 多怪场景优先群攻；群攻凑不够命中数时允许单体兜底，避免「有怪却永远不打」
        return best_single

    def _dash_intent(
        self,
        snapshot: WorldSnapshot,
        monsters: list[tuple[float, float]],
        node: PlatformNode | None,
        facing: int,
        skills: JobSkillProfile,
        cfg: BotConfig,
        now: float,
    ) -> ActionIntent | None:
        if node is None or not monsters:
            return None
        state = self._state
        for dash in skills.dashes:
            if not state.skill_ready(dash.skill_id, now):
                continue
            if dash.kind is DashKind.FREE_BLINK and len(monsters) < cfg.combat.aoe_min_monsters:
                continue
            if dash.kind is DashKind.PUSH_RUSH and not cfg.combat.push_gather_enabled:
                continue
            if not skills.can_trigger_dash(
                dash, snapshot.world_x, snapshot.world_y, facing, node, monsters
            ):
                continue
            state.mark_cast(dash.skill_id, now, dash.cooldown_sec)
            state.last_facing = facing
            return ActionIntent(
                P4_COMBAT,
                "dash",
                None,
                None,
                dash.skill_id,
                False,
                False,
                (),
                f"位移技能 {dash.skill_id}（{dash.kind.value}）落点安全",
                debug_meta={"facing": facing, "skill_key": dash.key},
            )
        return None

    def _navigate_intent(
        self,
        snapshot: WorldSnapshot,
        ctx: ArbiterContext,
        node: PlatformNode | None,
        others: list[tuple[float, float]],
        monsters: list[tuple[float, float]],
        now: float,
        side: list[str],
    ) -> ActionIntent | None:
        goal = self._choose_goal(ctx, snapshot, node, others, monsters, now)
        if goal is None:
            return None
        goal_node = ctx.topology.locate_node(goal[0], goal[1])
        if goal_node is None:
            logger.warning("导航目标 (%.1f, %.1f) 不在任何平台上，放弃本次寻路", *goal)
            return None
        blocked = self._state.blocked_edges(now)
        planned = ctx.topology.plan_path(
            snapshot.world_x,
            snapshot.world_y,
            goal[0],
            goal[1],
            blocked_edges=blocked,
            start_node_id=None if node is None else node.node_id,
        )
        latch = ctx.latch if ctx.latch is not None else self._latch
        path = latch.update(
            goal_node.node_id,
            planned,
            blocked,
            now=now,
            goal_xy=(goal[0], goal[1]),
        )
        if path and node is not None and path[0].from_node != node.node_id:
            # 落地偏离（下跳/跳跃落到别的平台）：只重算到原目标的局部路径，
            # 目标与任务链保持不变，不重启整条导航链。
            logger.info(
                "落地偏离：路径首边 %s 起点为 %s，当前在 %s，局部重算到原目标 %s",
                path[0].edge_id,
                path[0].from_node,
                node.node_id,
                goal_node.node_id,
            )
            path = latch.rebase(
                ctx.topology,
                snapshot.world_x,
                snapshot.world_y,
                blocked,
                now=now,
                start_node_id=node.node_id,
            )
        if path is None:
            return self._attach_side(
                ActionIntent(
                    P4_COMBAT,
                    "hold",
                    None,
                    None,
                    goal_node.node_id,
                    False,
                    False,
                    (),
                    "无路可达，原地等待重规划",
                ),
                side,
            )
        if not path:
            return self._attach_side(
                ActionIntent(
                    P4_COMBAT,
                    "navigate",
                    goal[0],
                    goal[1],
                    goal_node.node_id,
                    False,
                    False,
                    (),
                    f"已在 {goal_node.node_id}，微调站位",
                ),
                side,
            )
        edge = path[0]
        self._last_planned_edge = edge.edge_id
        trigger_x = (edge.trigger_x_min + edge.trigger_x_max) / 2.0
        calm_meta: dict[str, Any] = {
            "edge_action": edge.action,
            "edge_target_x": edge.target_x,
        }
        if edge.action == "climb_up":
            rope_x = (
                edge.land_x if edge.land_x is not None else edge.target_x
            )
            dismount_dir = self._rope_dismount_dir(ctx.topology, edge.to_node, rope_x)
            if dismount_dir is not None:
                calm_meta["dismount_dir"] = dismount_dir
            calm_meta["rope_top_y"] = edge.land_y
        return self._attach_side(
            ActionIntent(
                P4_COMBAT,
                "navigate",
                trigger_x,
                None if node is None else node.y,
                edge.edge_id,
                False,
                False,
                (),
                f"前往 {goal_node.node_id}：先到触发点 {edge.edge_id}",
                debug_meta=calm_meta,
            ),
            side,
        )

    @staticmethod
    def _rope_dismount_dir(
        topology: MapTopology, to_node_id: str, rope_x: float | None
    ) -> str | None:
        """从绳顶翻上平台时朝平台内部的方向（避免朝平台外翻落）。"""
        node = topology.node(to_node_id)
        if node is None or rope_x is None:
            return None
        center = (node.x_min + node.x_max) / 2.0
        return "right" if rope_x <= center else "left"

    # ---------------- 全图巡游（--tour） ----------------

    def _clear_tour_active(self) -> None:
        self._tour_active_action = None
        self._tour_active_edge_id = None
        self._tour_active_target_x = None
        self._tour_active_start_x = None
        self._tour_active_land_y = None
        self._tour_active_start_y = None
        self._tour_active_started_at = 0.0
        self._tour_active_delta_y = None
        self._tour_active_to_node = None
        self._tour_active_land_x = None
        self._tour_active_jump_dir = None
        self._tour_active_takeoff_x = None
        self._tour_active_player_x = None
        self._tour_active_trigger_offset: float | None = None
        self._tour_active_timeout_sec = TOUR_ACTIVE_TIMEOUT_SEC
        self._tour_air_since = None
        self._tour_platform_since = None
        self._tour_still_y = None
        self._tour_still_y_at = 0.0
        self._tour_climb_top_since = None
        self._tour_no_path_since = None
        # 探空告警节流：站在空隙边缘时每帧都会探到空，日志必须限速
        self._tour_gap_log_at = 0.0

    def _tour_jump_up_landed(self, snapshot: WorldSnapshot, elapsed: float) -> bool:
        """上跳是否已落定：按「相对起跳点上升了多少」判定，不拿绝对 land_y 卡容差。

        绝对判据 `|world_y - land_y| <= 12` 在小地图黄点几十像素系统偏置下两头出错：
        偏置偏高时起跳前就误判成功（于是永远不跳、原地反复重跳），偏置偏低时真上去了
        也判不出（耗满超时再重跳）。起跳点与当前帧共享同一偏置，做差即可抵消。
        """
        if elapsed < TOUR_JUMP_MIN_SEC:
            return False
        start_y = self._tour_active_start_y
        land_y = self._tour_active_land_y
        if start_y is None or land_y is None:
            # 缺少基准时退回绝对判据（并保留原 vy 稳定性要求）
            return bool(
                land_y is not None
                and abs(snapshot.world_y - land_y) <= TOUR_JUMP_LAND_TOL
                and abs(snapshot.vy) <= 60.0
            )
        required_rise = start_y - land_y
        if required_rise <= 0.0:
            return abs(snapshot.world_y - land_y) <= TOUR_JUMP_LAND_TOL
        rise = start_y - snapshot.world_y
        return bool(rise >= required_rise - TOUR_JUMP_RISE_TOL and abs(snapshot.vy) <= 60.0)

    def _tour_gap_distance(
        self,
        topology: MapTopology,
        snapshot: WorldSnapshot,
        direction: int,
    ) -> float | None:
        """沿行进方向扫描，返回最近真实地面的距离（像素）；扫描范围内没地面返回 None。"""
        distance = TOUR_GAP_PROBE_PX
        while distance <= TOUR_GAP_SCAN_MAX_PX:
            probe_x = snapshot.world_x + direction * distance
            if topology.has_floor(
                probe_x, snapshot.world_y, y_tolerance=TOUR_GAP_PROBE_Y_TOL
            ):
                return distance
            distance += TOUR_GAP_SCAN_STEP_PX
        return None

    def _tour_gap_handle(
        self,
        topology: MapTopology,
        snapshot: WorldSnapshot,
        target_x: float,
        target_y: float | None,
        target_id: str | None,
        now: float,
        reason: str,
        reference_node: PlatformNode | None = None,
    ) -> ActionIntent | None:
        """走位前的统一「过缝」策略：除本就要往下掉落外，任何空隙都起跳跨过去。

        这是「不走进空隙掉层」的通用习惯，不依赖具体哪两块平台：
        小地图平台之间常有 60~110px 空隙，若照旧按住方向朝目标 x 走，角色会踩空掉层。
        探到缝就立即起跳（跳跃方向 = 行进方向），实际缝宽只用于日志标定，不作为放弃依据。
        """
        dx = target_x - snapshot.world_x
        if abs(dx) <= TOUR_GAP_PROBE_MIN_DX:
            return None
        direction = 1 if dx > 0 else -1
        # 探空基准优先用「脚下平台真实高度」：小地图黄点纵轴偏差可达数十像素，
        # 直接拿观测 y 探空会把读数偏低误判成前方是空隙；而 floor_height 的 60px
        # 容差在偏差更大时取不到基准，旧实现直接 return None（静默跳过探空）。
        reference_y: float | None = None
        if reference_node is not None:
            reference_y = reference_node.height_at(snapshot.world_x)
            if reference_y is None:
                reference_y = reference_node.y
        if reference_y is None:
            reference_y = topology.floor_height(snapshot.world_x, snapshot.world_y)
        if reference_y is None:
            # 零静默失败：基准缺失必须显式告警（节流），并由上层继续按普通走位推进
            if now - self._tour_gap_log_at >= 1.0:
                self._tour_gap_log_at = now
                logger.warning(
                    "全图巡游探空基准缺失（脚下平台高度与 floor_height 均不可用）："
                    "world=(%.1f, %.1f) 目标 x=%.1f（%s），本帧无法探空",
                    snapshot.world_x,
                    snapshot.world_y,
                    target_x,
                    reason,
                )
            return None
        probe_x = snapshot.world_x + direction * TOUR_GAP_PROBE_PX
        if topology.has_floor(
            probe_x, reference_y, y_tolerance=TOUR_GAP_PROBE_Y_TOL
        ):
            return None
        gap = self._tour_gap_distance(topology, snapshot, direction)
        if now - self._tour_gap_log_at >= 1.0:
            self._tour_gap_log_at = now
            logger.warning(
                "全图巡游前方空隙%s：起跳跨过去，world=(%.1f, %.1f) 目标 x=%.1f（%s）",
                "宽度未知（扫描无地面）" if gap is None else f" {gap:.0f}px",
                snapshot.world_x,
                snapshot.world_y,
                target_x,
                reason,
            )
        jump_dir = "right" if direction > 0 else "left"
        self._tour_jump_dir = jump_dir
        self._tour_jump_until = now + TOUR_JUMP_HOLD_SEC
        self._tour_grace_until = self._tour_jump_until + 0.35
        return self._tour_jump_step_nav(snapshot, target_x, target_y, target_id, jump_dir)

    @staticmethod
    def _node_y_error(node: PlatformNode, x: float, y: float) -> float:
        if x < node.x_min - 8.0 or x > node.x_max + 8.0:
            return float("inf")
        near_heights = node.local_heights_near(x, radius=18.0)
        if near_heights:
            return min(abs(value - y) for value in near_heights)
        return node.y_distance(y)

    def _locate_node(
        self,
        ctx: ArbiterContext,
        snapshot: WorldSnapshot,
        now: float | None = None,
    ) -> PlatformNode | None:
        """吸附当前平台：容忍小地图黄点纵向偏差，并抑制上下重叠平台间的身份抖动。

        纵向读数带 ±30~90px 噪声（16px 量化 + 滚动配准误差），上下相距 50~100px 的
        重叠平台（p39/p43/p44、p66/p68）会逐帧轮流吸附：
        - 旧平台仍能解释当前读数 → 保持（原有迟滞）；
        - 新平台更贴合 → 必须持续 LOCATE_SWITCH_CONFIRM_SEC 才认切换；
        - 正在下落（|vy| 大）或旧平台已偏差两个台阶 → 立即改判，避免误判「没掉下去」。
        """
        topology = ctx.topology
        x, y = snapshot.world_x, snapshot.world_y
        timestamp = time.monotonic() if now is None else float(now)
        last = (
            topology.node(self._last_located_node_id)
            if self._last_located_node_id is not None
            else None
        )
        if last is not None and self._node_y_error(last, x, y) <= LOCATE_HYSTERESIS_Y_TOL:
            self._reset_locate_candidate()
            return last
        node = topology.locate_node(x, y, y_tolerance=LOCATE_FALLBACK_Y_TOL)
        if node is None:
            # 真正悬空：没有可吸附平台，候选作废，由上层按「空中」处理
            self._reset_locate_candidate()
            return None
        if last is None or node.node_id == last.node_id:
            self._reset_locate_candidate()
            self._last_located_node_id = node.node_id
            return node
        if abs(float(snapshot.vy)) >= LOCATE_SWITCH_VY_BYPASS:
            self._reset_locate_candidate()
            self._last_located_node_id = node.node_id
            return node
        if self._node_y_error(last, x, y) > LOCATE_HOLD_MAX_Y_TOL:
            self._reset_locate_candidate()
            self._last_located_node_id = node.node_id
            return node
        if self._locate_candidate_id != node.node_id:
            self._locate_candidate_id = node.node_id
            self._locate_candidate_since = timestamp
            return last
        if timestamp - self._locate_candidate_since >= LOCATE_SWITCH_CONFIRM_SEC:
            self._reset_locate_candidate()
            self._last_located_node_id = node.node_id
            return node
        return last

    def _reset_locate_candidate(self) -> None:
        self._locate_candidate_id = None
        self._locate_candidate_since = 0.0

    @staticmethod
    def _tour_nav(
        target_x: float | None,
        target_y: float | None,
        target_id: str | None,
        reason: str,
        debug_meta: dict | None = None,
    ) -> ActionIntent:
        return ActionIntent(
            P4_COMBAT,
            "navigate",
            target_x,
            target_y,
            target_id,
            False,
            False,
            (),
            reason,
            debug_meta=debug_meta or {},
        )

    @staticmethod
    def _tour_hold(reason: str) -> ActionIntent:
        return ActionIntent(P4_COMBAT, "hold", None, None, None, False, False, (), reason)

    def _tour_progress_step(
        self, x: float, target_x: float, now: float
    ) -> tuple[int, bool, bool]:
        """同平台走位进展跟踪 → (方向, 是否该跳台阶, 是否长时间无进展应放弃航点)。

        小地图黄点 x 有约 16px 量化抖动：只有净前进超过 TOUR_STALL_PROGRESS_EPS 才刷新
        进展计时；短时卡住先跳台阶，持续超过 TOUR_STUCK_ABANDON_SEC 仍无进展则放弃，
        避免角色被平台边界/台阶挡住后无限重试。
        """
        move_dir = 1 if target_x > x else -1
        if self._tour_progress_dir != move_dir or self._tour_progress_x is None:
            self._tour_progress_dir = move_dir
            self._tour_progress_x = x
            self._tour_stall_since = now
            self._tour_blocked_since = now
        else:
            improved = (
                x - self._tour_progress_x if move_dir > 0 else self._tour_progress_x - x
            )
            if improved >= TOUR_STALL_PROGRESS_EPS:
                self._tour_progress_x = x
                self._tour_stall_since = now
                self._tour_blocked_since = now
        if self._tour_blocked_since is None:
            self._tour_blocked_since = now
        stalled = (
            self._tour_stall_since is not None
            and now - self._tour_stall_since >= TOUR_STALL_JUMP_SEC
        )
        abandoned = now - self._tour_blocked_since >= TOUR_STUCK_ABANDON_SEC
        if stalled:
            self._tour_stall_since = now
            self._tour_progress_x = x
        self._tour_last_x = x
        return move_dir, stalled, abandoned

    def _tour_jump_step_intent(
        self,
        snapshot: WorldSnapshot,
        target_x: float,
        target_y: float | None,
        target_id: str | None,
        waypoint: TourWaypoint,
        direction: str,
        now: float,
        reason: str | None = None,
    ) -> ActionIntent:
        """朝目标方向起跳越过台阶/矮墙，并在短暂宽限期内保持当前平台判断。"""
        self._tour_jump_dir = direction
        self._tour_jump_until = now + TOUR_JUMP_HOLD_SEC
        self._tour_grace_until = self._tour_jump_until + 0.35
        logger.info(
            "全图巡游遇到台阶/阻挡：朝 %s 跳跃前进（目标 %s）",
            direction,
            reason or waypoint.label,
        )
        return self._tour_jump_step_nav(
            snapshot, target_x, target_y, target_id, direction
        )

    def _tour_jump_step_nav(
        self,
        snapshot: WorldSnapshot,
        target_x: float,
        target_y: float | None,
        target_id: str | None,
        direction: str,
    ) -> ActionIntent:
        """跳跃宽限期内保持跳跃态导航，不重复延长计时或刷日志。"""
        return self._tour_nav(
            target_x,
            target_y,
            target_id,
            f"全图巡游跳跃越台阶（{direction}）",
            {"edge_action": "jump_step", "jump_dir": direction},
        )

    def _tour_advance_waypoint(self) -> None:
        """推进航点；主路线走完一圈时，把卡滞放弃的航点回补一轮再继续。"""
        if not self._tour_waypoints:
            self._tour_index = 0
            return
        wrapped = self._tour_index + 1 >= len(self._tour_waypoints)
        if wrapped:
            # 走完一圈：之后的边航点若早已覆盖，属于「上一圈就完成了」，日志不能打成「到达」
            self._tour_lap += 1
        if wrapped and self._tour_deferred and not self._tour_requeue_done:
            requeue = tuple(self._tour_deferred)
            self._tour_deferred.clear()
            self._tour_requeue_done = True
            self._tour_waypoints = tuple(self._tour_waypoints) + requeue
            logger.warning("全图巡游主路线走完，回补 %d 个卡滞放弃的航点", len(requeue))
        self._tour_index = (self._tour_index + 1) % len(self._tour_waypoints)
        self._tour_no_path_since = None

    def _tour_abandon_waypoint(
        self,
        ctx: ArbiterContext,
        waypoint: TourWaypoint,
        now: float,
        detail: str,
    ) -> None:
        """长时间无位移进展：放弃当前航点并继续后续路线（不虚报覆盖）。

        放弃的航点进入待回补队列：主路线走完后自动回补一轮，避免"覆盖率好看但实际漏点"。
        """
        logger.warning(
            "全图巡游 %.1fs 无位移进展（%s）：放弃当前航点 %s 并继续后续路线（已加入回补队列）",
            TOUR_STUCK_ABANDON_SEC,
            detail,
            waypoint.label,
        )
        self._tour_deferred.append(waypoint)
        reason = detail.split("：", 1)[0].split("，", 1)[0]
        self._tour_abandon_reasons[reason] = self._tour_abandon_reasons.get(reason, 0) + 1
        self._tour_advance_waypoint()
        next_waypoint = self._tour_waypoints[self._tour_index]
        self._tour_goal = next_waypoint
        self._tour_stall_since = None
        self._tour_blocked_since = None
        self._tour_last_x = None
        self._tour_progress_x = None
        self._tour_progress_dir = 0
        self._tour_jump_until = 0.0
        self._tour_jump_dir = None
        self._tour_no_path_since = None
        self._clear_tour_active()
        (ctx.latch if ctx.latch is not None else self._latch).invalidate()
        self._tour_check_complete(ctx)

    def _load_or_build_tour(
        self,
        ctx: ArbiterContext,
        topology: MapTopology,
        snapshot: WorldSnapshot,
        node: PlatformNode | None,
    ) -> tuple[TourWaypoint, ...]:
        """优先复用基准路线缓存（可复现），否则现场串联并由缓存层负责写盘。"""
        start_xy = (snapshot.world_x, snapshot.world_y)
        start_node_id = node.node_id if node is not None else None
        provider = ctx.tour_route
        if provider is None:
            return topology.build_full_map_tour(
                start_xy=start_xy, start_node_id=start_node_id
            )
        return provider.resolve(
            topology,
            lambda: topology.build_full_map_tour(
                start_xy=start_xy, start_node_id=start_node_id
            ),
            start_x=start_xy[0],
            start_node_id=start_node_id,
        )

    def _ensure_tour_route(
        self,
        ctx: ArbiterContext,
        snapshot: WorldSnapshot,
        node: PlatformNode | None,
    ) -> None:
        topology = ctx.topology
        if self._tour_waypoints and self._tour_topology_id == id(topology):
            return
        waypoints = self._load_or_build_tour(ctx, topology, snapshot, node)
        self._tour_topology_id = id(topology)
        self._tour_covered_nodes = set(self._tour_restored_nodes)
        self._tour_covered_edges = set(self._tour_restored_edges)
        # 历史进度里「边已覆盖但端点没记上」要补齐：走过边就等于到过两端平台，
        # 否则重叠平台的身份吸附会让某些平台永远差 1 个（实测 p52）。
        for edge_id in self._tour_covered_edges:
            edge = topology.edge(edge_id)
            if edge is None:
                continue
            for node_id in (edge.from_node, edge.to_node):
                if node_id is not None:
                    self._tour_covered_nodes.add(node_id)
        if self._tour_restored_nodes or self._tour_restored_edges:
            waypoints = tuple(
                wp
                for wp in waypoints
                if (
                    wp.edge_id is not None
                    and wp.edge_id not in self._tour_covered_edges
                )
                or (wp.edge_id is None and wp.node_id not in self._tour_covered_nodes)
            )
            logger.info(
                "全图巡游已跳过历史覆盖：平台 %d 个、边 %d 条，本轮剩余 %d 个航点",
                len(self._tour_covered_nodes),
                len(self._tour_covered_edges),
                len(waypoints),
            )
            self._tour_restored_nodes = set()
            self._tour_restored_edges = set()
        self._tour_waypoints = waypoints
        self._tour_edge_attempts: dict[str, int] = {}
        self._tour_climb_release_lead: dict[str, float] = {}
        self._tour_prior_logged = {}
        self._tour_edge_covered_lap = {}
        self._tour_complete_logged = False
        self._clear_tour_active()
        self._tour_no_path_since = None
        self._tour_stall_since = None
        self._tour_blocked_since = None
        self._tour_last_x = None
        self._tour_progress_x = None
        self._tour_progress_dir = 0
        self._tour_jump_until = 0.0
        self._tour_jump_dir = None
        self._tour_grace_until = 0.0
        self._tour_air_since = None
        self._tour_platform_since = None
        self._tour_still_y = None
        self._tour_still_y_at = 0.0
        self._tour_recover_ref_xy = None
        self._tour_recover_ref_at = 0.0
        self._tour_recover_until = 0.0
        self._tour_last_node_id = node.node_id if node is not None else None
        if not waypoints:
            self._tour_index = 0
            self._tour_goal = None
            if self._tour_covered_nodes:
                logger.info("全图巡游：历史进度已覆盖全部平台，本轮只补未覆盖的边/复核")
                self._tour_check_complete(ctx)
            else:
                logger.warning("全图巡游：地图没有可用平台，无法生成巡游路线")
            return
        # 路线已按「从当前位置出发代价最小」串联：不再旋转列表，避免为了闭合回起点
        # 把当前平台的另一侧端点推到队尾，导致每次巡游结束都要再走回出生点。
        self._tour_index = 0
        self._tour_goal = waypoints[0]
        node_total = len({wp.node_id for wp in waypoints})
        rope_total = sum(1 for edge in topology.edges if edge.action == "climb_up")
        logger.info(
            "全图巡游路线已生成：%d 个平台 / %d 个航点 / %d 条绳索，起点 %s（%.1f, %.1f）",
            node_total,
            len(waypoints),
            rope_total,
            self._tour_goal.label,
            self._tour_goal.x,
            self._tour_goal.y,
        )

    def _tour_arrived(
        self,
        snapshot: WorldSnapshot,
        node: PlatformNode | None,
        waypoint: TourWaypoint,
        topology: MapTopology | None = None,
    ) -> bool:
        if node is None:
            return False
        if node.node_id != waypoint.node_id:
            # 解包数据里存在 p39/p43、p66/p68 这类上下重叠、高度只差几像素的重复平台：
            # 站上去只能吸附到其中一块，按 node_id 判到达会永远判不出来。
            # 几何上就是同一块地面时视为到达，否则不算。
            if topology is None or not topology.shares_surface(
                node.node_id, waypoint.node_id
            ):
                return False
        if abs(snapshot.world_x - waypoint.x) > TOUR_ARRIVE_X_TOL:
            return False
        return abs(snapshot.vx) <= TOUR_ARRIVE_VX_TOL

    def _tour_cover_active_edge(self, topology: MapTopology) -> None:
        """只有原子边动作真正完成（爬到顶/落地/传送到位）才记覆盖。"""
        edge_id = self._tour_active_edge_id
        if edge_id is None:
            return
        self._tour_edge_attempts.pop(edge_id, None)
        edge = topology.edge(edge_id)
        if edge is not None:
            self._tour_cover_edge(edge)

    def _tour_cover_edge(self, edge) -> None:
        if edge.edge_id in self._tour_covered_edges:
            return
        self._tour_covered_edges.add(edge.edge_id)
        self._tour_edge_covered_lap[edge.edge_id] = self._tour_lap
        # 走过一条边等于两端平台都到过：上下重叠平台的身份吸附会漏记端点，
        # 实测 p52 的出边全部覆盖却又被判"未到达"（98 个平台永远差 1~2 个）。
        for node_id in (edge.from_node, edge.to_node):
            if node_id is not None:
                self._tour_covered_nodes.add(node_id)
        if edge.action in ("climb_up", "jump_up", "drop_down", "jump_across", "portal"):
            logger.info(
                "全图巡游经过边 %s（%s：%s → %s）",
                edge.edge_id,
                edge.action,
                edge.from_node,
                edge.to_node,
            )

    def _tour_check_complete(self, ctx: ArbiterContext) -> None:
        if self._tour_complete_logged:
            return
        all_nodes = {node.node_id for node in ctx.topology.nodes if not node.decoration}
        required = {edge.edge_id for edge in ctx.topology.tour_required_edges()}
        ropes = {
            edge.edge_id for edge in ctx.topology.tour_required_edges() if edge.action == "climb_up"
        }
        portals = {
            edge.edge_id for edge in ctx.topology.tour_required_edges() if edge.action == "portal"
        }
        if all_nodes <= self._tour_covered_nodes and required <= self._tour_covered_edges:
            self._tour_complete_logged = True
            logger.info(
                "全图巡游覆盖完成：平台 %d/%d，绳索 %d/%d，同图传送门 %d/%d",
                len(all_nodes & self._tour_covered_nodes),
                len(all_nodes),
                len(ropes & self._tour_covered_edges),
                len(ropes),
                len(portals & self._tour_covered_edges),
                len(portals),
            )

    def tour_coverage(self) -> dict:
        """只读覆盖快照，供长跑测试脚本落盘报告（不改变任何决策状态）。"""
        ctx = self._context
        topology = ctx.topology if ctx is not None else None
        all_nodes = (
            sorted(node.node_id for node in topology.nodes if not node.decoration)
            if topology is not None
            else sorted({wp.node_id for wp in self._tour_waypoints})
        )
        required = topology.tour_required_edges() if topology is not None else ()
        ropes = (
            [edge.edge_id for edge in topology.edges if edge.action == "climb_up"]
            if topology is not None
            else []
        )
        portals = [edge.edge_id for edge in required if edge.action == "portal"]
        return {
            "complete": self._tour_complete_logged,
            "nodes_total": all_nodes,
            "nodes_covered": sorted(self._tour_covered_nodes & set(all_nodes)),
            "ropes_total": ropes,
            "ropes_covered": sorted(set(ropes) & self._tour_covered_edges),
            "portals_total": portals,
            "portals_covered": sorted(set(portals) & self._tour_covered_edges),
            "edges_covered": sorted(self._tour_covered_edges),
            "goal": None if self._tour_goal is None else self._tour_goal.label,
            "goal_x": None if self._tour_goal is None else self._tour_goal.x,
            "goal_y": None if self._tour_goal is None else self._tour_goal.y,
            "active_action": self._tour_active_action,
            "active_edge_id": self._tour_active_edge_id,
            "deferred": [wp.label for wp in self._tour_deferred],
            "abandon_reasons": dict(self._tour_abandon_reasons),
            "requeue_done": self._tour_requeue_done,
        }

    def tour_progress(self) -> dict:
        """导出可跨次持久化的巡游进度（只读快照，不改变任何决策状态）。"""
        return {
            "covered_nodes": sorted(self._tour_covered_nodes),
            "covered_edges": sorted(self._tour_covered_edges),
        }

    def restore_tour_progress(self, progress: dict | None) -> None:
        """启动时恢复历史覆盖：路线生成时跳过这些平台/边，跨次累计到全覆盖。"""
        data = progress or {}
        self._tour_restored_nodes = {str(item) for item in data.get("covered_nodes", ())}
        self._tour_restored_edges = {str(item) for item in data.get("covered_edges", ())}
        if self._tour_restored_nodes or self._tour_restored_edges:
            logger.info(
                "全图巡游恢复历史进度：已覆盖平台 %d 个、边 %d 条，本轮只走未覆盖部分",
                len(self._tour_restored_nodes),
                len(self._tour_restored_edges),
            )

    def _tour_intent(
        self,
        snapshot: WorldSnapshot,
        ctx: ArbiterContext,
        node: PlatformNode | None,
        now: float,
    ) -> ActionIntent | None:
        topology = ctx.topology
        latch = ctx.latch if ctx.latch is not None else self._latch
        self._ensure_tour_route(ctx, snapshot, node)
        waypoint = self._tour_goal
        if not self._tour_waypoints or waypoint is None:
            return self._tour_hold("全图巡游：地图没有可用航点")
        # 航点时限：平台身份在小台阶间来回抖动时，每次「偏离路线」都会把无进展计时清零，
        # 同一条路线因此可以无限重规划。按航点独立计时，超时即放弃并继续后面的路线。
        waypoint_key = (self._tour_index, waypoint.edge_id or waypoint.node_id)
        if waypoint_key != self._tour_waypoint_key:
            self._tour_waypoint_key = waypoint_key
            self._tour_waypoint_since = now
        elif now - self._tour_waypoint_since >= TOUR_WAYPOINT_DEADLINE_SEC:
            self._tour_abandon_waypoint(
                ctx,
                waypoint,
                now,
                f"单航点超时：{TOUR_WAYPOINT_DEADLINE_SEC:.0f}s 未完成，持续重规划",
            )
            waypoint = self._tour_goal
            if not self._tour_waypoints or waypoint is None:
                return self._tour_hold("全图巡游：地图没有可用航点")
            self._tour_waypoint_key = (
                self._tour_index,
                waypoint.edge_id or waypoint.node_id,
            )
            self._tour_waypoint_since = now
        if (
            now < self._tour_grace_until
            and self._tour_last_node_id is not None
            and (node is None or node.node_id != self._tour_last_node_id)
        ):
            # 巡游小跳越台阶期间不切换平台，避免跳到半空被误判成上层平台
            previous = topology.node(self._tour_last_node_id)
            if previous is not None:
                node = previous
                self._last_located_node_id = previous.node_id

        if self._tour_damaged_pending:
            self._tour_damaged_pending = False
            latch.invalidate()
            self._clear_tour_active()
            self._tour_stall_since = None
            self._tour_blocked_since = None
            self._tour_last_x = None
            self._tour_progress_x = None
            self._tour_progress_dir = 0
            self._tour_jump_until = 0.0
            logger.warning(
                "全图巡游中受击（HP 下降）：保持目标 %s，自动重新规划回归路线",
                waypoint.label,
            )

        # 1) 正在执行原子边动作：按真实落地高度判断完成，避免被重叠坡的吸附误导
        active = self._tour_active_action
        if active == "climb_up":
            target_x = self._tour_active_target_x
            land_y = self._tour_active_land_y
            edge = (
                topology.edge(self._tour_active_edge_id)
                if self._tour_active_edge_id is not None
                else None
            )
            rope_x: float | None = None
            dismount_dir: str | None = None
            jump_grab_dir: str | None = None
            if edge is not None:
                rope_x = edge.land_x if edge.land_x is not None else edge.target_x
                dismount_dir = self._rope_dismount_dir(topology, edge.to_node, rope_x)
                trigger_x = (edge.trigger_x_min + edge.trigger_x_max) / 2.0
                aligned_under_rope = (
                    rope_x is not None
                    and target_x is not None
                    and abs(target_x - rope_x) <= TOUR_CLIMB_ROPE_ALIGN_MIN_DX
                )
                if rope_x is not None and not aligned_under_rope:
                    # 站在绳索侧向起跳点，朝绳索方向跑跳抓绳
                    if rope_x > trigger_x + 1.0:
                        jump_grab_dir = "right"
                    elif rope_x < trigger_x - 1.0:
                        jump_grab_dir = "left"
                elif rope_x is not None:
                    # 已经走到绳正下方（重试对齐）：原地起跳直接抓，绝不再按方向
                    # （绳底常贴在平台边沿，多按一次方向就会冲出边缘掉层）
                    jump_grab_dir = None
            land_y = self._tour_active_land_y
            elapsed = now - self._tour_active_started_at
            start_x = (
                self._tour_active_start_x
                if self._tour_active_start_x is not None
                else target_x
            )
            # 边绳需要起跳横移到绳上：允许的横向位移按「边缘到绳索距离 + 余量」放宽
            allowed_drift = 60.0
            if start_x is not None and rope_x is not None:
                allowed_drift = max(allowed_drift, abs(rope_x - start_x) + 30.0)
            drifted = (
                start_x is not None and abs(snapshot.world_x - start_x) > allowed_drift
            )
            stalled = (
                self._tour_active_start_y is not None
                and elapsed > 2.5
                and snapshot.world_y >= self._tour_active_start_y - 5.0
            )
            at_rope_top = land_y is not None and snapshot.world_y <= land_y + TOUR_CLIMB_TOP_TOL
            reference_rope_x = rope_x if rope_x is not None else target_x
            moved_off_rope = (
                reference_rope_x is not None
                and abs(snapshot.world_x - reference_rope_x) >= TOUR_CLIMB_STEP_OFF_PX
                and (
                    dismount_dir is None
                    or (
                        snapshot.world_x > reference_rope_x
                        if dismount_dir == "right"
                        else snapshot.world_x < reference_rope_x
                    )
                )
            )
            at_top_for_stepoff = (
                land_y is not None
                and snapshot.world_y <= land_y + TOUR_CLIMB_STEP_OFF_TRIGGER_TOL
            )
            # 翻越计时只在这里维护：之前上面还有一段用 at_rope_top(16px) 清零的旧逻辑，
            # 会让卡在 16~36px 区间的角色每帧把计时归零、超时永远不触发
            if at_top_for_stepoff:
                if self._tour_climb_top_since is None:
                    self._tour_climb_top_since = now
            else:
                self._tour_climb_top_since = None
            # 必须真正从绳顶横移到平台内部至少 20px，且当前已吸附到目标平台，才算翻上去；
            # 避免黄点/锚点抖动造成横向读数偏离绳索时仍在绳上挂住却误判完成
            on_target_platform = (
                node is not None
                and self._tour_active_to_node is not None
                and node.node_id == self._tour_active_to_node
            )
            if elapsed >= 0.30 and at_rope_top and moved_off_rope and on_target_platform:
                target_node_id = self._tour_active_to_node
                self._tour_cover_active_edge(topology)
                self._record_edge_event(
                    self._tour_active_edge_id,
                    "success",
                    action="climb_up",
                    land_x=round(snapshot.world_x, 2),
                    land_y=round(snapshot.world_y, 2),
                    declared_land_y=land_y,
                    rope_x=rope_x,
                )
                self._clear_tour_active()
                if target_node_id is not None:
                    self._last_located_node_id = target_node_id
            elif (
                at_top_for_stepoff
                and not moved_off_rope
                and self._tour_climb_top_since is not None
                and now - self._tour_climb_top_since >= TOUR_CLIMB_STEP_OFF_TIMEOUT_SEC
            ):
                logger.warning(
                    "全图巡游爬绳到顶翻越超时（横向未移动 %.0fpx）：边 %s，重置并重试",
                    TOUR_CLIMB_STEP_OFF_PX,
                    self._tour_active_edge_id,
                )
                self._tour_climb_top_since = None
                self._clear_tour_active()
                latch.invalidate()
            elif elapsed > self._tour_active_timeout_sec or stalled or drifted:
                if drifted:
                    self._learn_climb_release_lead(rope_x, start_x, snapshot.world_x)
                self._record_edge_event(
                    self._tour_active_edge_id,
                    "fail",
                    action="climb_up",
                    reason="drift" if drifted else ("stall" if stalled else "timeout"),
                    land_x=round(snapshot.world_x, 2),
                    land_y=round(snapshot.world_y, 2),
                    declared_land_y=land_y,
                    rope_x=rope_x,
                )
                logger.warning(
                    "全图巡游爬绳中断（偏移/坠落/超时）：边 %s，elapsed=%.2f x=%.1f rope_x=%s "
                    "y=%.1f start_y=%s land_y=%s drifted=%s stalled=%s，从当前位置自动回归目标 %s",
                    self._tour_active_edge_id,
                    elapsed,
                    snapshot.world_x,
                    rope_x,
                    snapshot.world_y,
                    self._tour_active_start_y,
                    land_y,
                    drifted,
                    stalled,
                    waypoint.label,
                )
                self._tour_climb_top_since = None
                self._clear_tour_active()
                latch.invalidate()
            else:
                climb_meta: dict[str, Any] = {
                    "edge_action": "climb_up",
                    "edge_target_x": target_x,
                }
                if land_y is not None:
                    climb_meta["rope_top_y"] = land_y
                if rope_x is not None:
                    climb_meta["rope_x"] = rope_x
                if edge is not None and edge.takeoff_x is not None:
                    climb_meta["jump_x"] = edge.takeoff_x
                if jump_grab_dir is None and rope_x is not None:
                    # 原地起跳抓绳：把起跳点直接设在绳正下方
                    climb_meta["jump_x"] = rope_x
                if dismount_dir is not None:
                    climb_meta["dismount_dir"] = dismount_dir
                if jump_grab_dir is not None:
                    climb_meta["jump_grab_dir"] = jump_grab_dir
                lead = self._tour_climb_release_lead.get(
                    self._tour_active_edge_id or "", 0.0
                )
                if lead > 0.0:
                    # 助跑+空中提前收键的短跳：绳底贴边时必须提前松方向，否则惯性带出平台
                    climb_meta["climb_release_lead"] = round(lead, 2)
                return self._tour_nav(
                    target_x,
                    None,
                    self._tour_active_edge_id,
                    f"全图巡游爬绳中：{self._tour_active_edge_id}",
                    climb_meta,
                )
        elif active == "jump_up":
            elapsed = now - self._tour_active_started_at
            land_y = self._tour_active_land_y
            landed = self._tour_jump_up_landed(snapshot, elapsed)
            if landed or elapsed > self._tour_active_timeout_sec:
                target_node_id = self._tour_active_to_node if landed else None
                edge_id = self._tour_active_edge_id
                if landed:
                    self._tour_cover_active_edge(topology)
                    self._record_edge_event(
                        edge_id,
                        "success",
                        action="jump_up",
                        land_x=round(snapshot.world_x, 2),
                        land_y=round(snapshot.world_y, 2),
                        declared_land_y=land_y,
                    )
                else:
                    # 跳不上去必须显式判失败并退避：旧实现只清状态，下一帧原地重跳，
                    # 真机实测同一条边可以空转 38s 并把整轮巡游卡死在一个台阶上。
                    logger.warning(
                        "全图巡游上跳失败（%.1fs 内没有可确认的上升量）：边 %s，"
                        "world=(%.1f, %.1f) 起点 y=%s 期望落点 y=%s，退避后回归目标 %s",
                        elapsed,
                        edge_id,
                        snapshot.world_x,
                        snapshot.world_y,
                        "None" if self._tour_active_start_y is None else round(self._tour_active_start_y, 1),
                        "None" if land_y is None else round(land_y, 1),
                        waypoint.label,
                    )
                    if edge_id is not None:
                        ttl = self._block_edge_with_backoff(edge_id, now)
                        self._tour_edge_attempts[edge_id] = 0
                        self._record_edge_event(
                            edge_id,
                            "fail",
                            action="jump_up",
                            reason="no_rise",
                            land_x=round(snapshot.world_x, 2),
                            land_y=round(snapshot.world_y, 2),
                            declared_land_y=land_y,
                            block_sec=ttl,
                        )
                    latch.invalidate()
                self._clear_tour_active()
                if target_node_id is not None:
                    self._last_located_node_id = target_node_id
            else:
                return self._tour_nav(
                    self._tour_active_target_x,
                    None,
                    self._tour_active_edge_id,
                    f"全图巡游跳跃中：{self._tour_active_edge_id}",
                    {
                        "edge_action": "jump_up",
                        "edge_target_x": self._tour_active_target_x,
                    },
                )
        elif active == "drop_down":
            elapsed = now - self._tour_active_started_at
            land_y = self._tour_active_land_y
            landed_drop = (
                land_y is not None
                and snapshot.world_y >= land_y - TOUR_DROP_LAND_TOL
            )
            if landed_drop or elapsed > TOUR_ACTIVE_TIMEOUT_SEC:
                target_node_id = self._tour_active_to_node if landed_drop else None
                if landed_drop:
                    self._tour_cover_active_edge(topology)
                self._clear_tour_active()
                if target_node_id is not None:
                    self._last_located_node_id = target_node_id
            else:
                if now - self._tour_hold_log_at >= 1.0:
                    self._tour_hold_log_at = now
                    logger.info(
                        "全图巡游下落中：边 %s world=(%.1f, %.1f) 期望落点 y=%.1f",
                        self._tour_active_edge_id,
                        snapshot.world_x,
                        snapshot.world_y,
                        -1.0 if land_y is None else land_y,
                    )
                return self._tour_hold(f"全图巡游下落中：{self._tour_active_edge_id}")
        elif active == "jump_across":
            elapsed = now - self._tour_active_started_at
            # 落地判定以「已吸附到目标平台」为准：坡道落点与 land_y 差十几像素是常态，
            # 旧的 land_y±20 / land_x±90 双容差会把跳成功误判成失败并长期拉黑该缺口。
            on_target = node is not None and node.node_id == self._tour_active_to_node
            # 小地图黄点滞后/纵轴钳制时，人已经跳到对面平台却迟迟判不出来：
            # 用主画面角色框的水平位移做独立确认，避免把成功跳跃当成失败重跳。
            player_box = snapshot.player_box
            visual_crossed = False
            if self._tour_active_player_x is not None and player_box is not None:
                moved = (float(player_box.x1) + float(player_box.x2)) / 2.0 - self._tour_active_player_x
                if self._tour_active_jump_dir == "left":
                    moved = -moved
                visual_crossed = moved >= TOUR_JUMP_VISUAL_CONFIRM_PX
            settled = elapsed >= 0.30 and abs(snapshot.vy) <= 60.0
            landed_wrong = (
                settled
                and elapsed >= 1.0
                and not visual_crossed
                and node is not None
                and node.node_id != self._tour_active_to_node
            )
            if on_target or visual_crossed or landed_wrong or elapsed > TOUR_ACTIVE_TIMEOUT_SEC:
                target_node_id = self._tour_active_to_node if (on_target or visual_crossed) else None
                edge_id = self._tour_active_edge_id
                if on_target or visual_crossed:
                    self._tour_cover_active_edge(topology)
                    self._record_edge_event(
                        edge_id,
                        "success",
                        action="jump_across",
                        reason="platform" if on_target else "visual",
                        land_x=round(snapshot.world_x, 2),
                        land_y=round(snapshot.world_y, 2),
                    )
                self._clear_tour_active()
                if target_node_id is not None:
                    self._last_located_node_id = target_node_id
                else:
                    logger.warning(
                        "全图巡游横向跳跃中断（落点不在目标平台或超时）：边 %s，退避后自动回归目标 %s",
                        edge_id,
                        waypoint.label,
                    )
                    if edge_id is not None:
                        ttl = self._block_edge_with_backoff(edge_id, now)
                        self._tour_edge_attempts[edge_id] = 0
                        self._record_edge_event(
                            edge_id,
                            "fail",
                            action="jump_across",
                            reason="wrong_landing" if landed_wrong else "timeout",
                            land_x=round(snapshot.world_x, 2),
                            land_y=round(snapshot.world_y, 2),
                            block_sec=ttl,
                        )
                    latch.invalidate()
            else:
                return self._tour_nav(
                    self._tour_active_target_x,
                    None,
                    self._tour_active_edge_id,
                    f"全图巡游横向跳跃中：{self._tour_active_edge_id}",
                    {
                        "edge_action": "jump_across",
                        "edge_target_x": self._tour_active_target_x,
                        "takeoff_x": self._tour_active_takeoff_x,
                        "jump_dir": self._tour_active_jump_dir or "right",
                    },
                )
        elif active == "portal":
            elapsed = now - self._tour_active_started_at
            target_node_id = self._tour_active_to_node
            land_x = self._tour_active_land_x
            land_y = self._tour_active_land_y
            arrived_node = (
                target_node_id is not None
                and node is not None
                and node.node_id == target_node_id
            )
            arrived_pos = (
                land_x is not None
                and land_y is not None
                and abs(snapshot.world_x - land_x) <= 40.0
                and abs(snapshot.world_y - land_y) <= 60.0
            )
            if arrived_node or arrived_pos:
                edge_id = self._tour_active_edge_id
                if edge_id is not None:
                    portal_edge = topology.edge(edge_id)
                    if portal_edge is not None:
                        self._tour_cover_edge(portal_edge)
                if target_node_id is not None:
                    self._last_located_node_id = target_node_id
                self._clear_tour_active()
            elif elapsed > TOUR_ACTIVE_TIMEOUT_SEC + 1.0:
                logger.warning(
                    "全图巡游传送门未触发/超时：边 %s，从当前位置重新规划",
                    self._tour_active_edge_id,
                )
                self._clear_tour_active()
                latch.invalidate()
            else:
                return self._tour_nav(
                    self._tour_active_target_x,
                    None,
                    self._tour_active_edge_id,
                    f"全图巡游使用传送门中：{self._tour_active_edge_id}",
                    {
                        "edge_action": "portal",
                        "edge_target_x": self._tour_active_target_x,
                    },
                )
        elif active is not None:
            self._clear_tour_active()

        # 无原子边动作却长时间完全没有位移：多半是误挂绳索/卡在障碍上，主动松绳跳离恢复
        # 寻路无解期间不适用：那时角色本来就该站着等重规划，误判成挂绳会让它反复松绳
        if (
            active is None
            and self._tour_no_path_since is None
            and now >= self._tour_recover_until
        ):
            ref = self._tour_recover_ref_xy
            if (
                ref is None
                or abs(snapshot.world_x - ref[0]) > 12.0
                or abs(snapshot.world_y - ref[1]) > 12.0
            ):
                self._tour_recover_ref_xy = (snapshot.world_x, snapshot.world_y)
                self._tour_recover_ref_at = now
            elif now - self._tour_recover_ref_at >= 4.0:
                logger.warning(
                    "全图巡游长时间无位移：world=(%.1f, %.1f) 目标=%s，执行松绳/跳离恢复",
                    snapshot.world_x,
                    snapshot.world_y,
                    waypoint.label,
                )
                self._tour_recover_ref_xy = (snapshot.world_x, snapshot.world_y)
                self._tour_recover_ref_at = now
                self._tour_recover_until = now + 3.0
                return self._tour_nav(
                    None,
                    None,
                    "rope_release",
                    "全图巡游卡滞恢复：松绳跳离",
                    {"edge_action": "rope_release"},
                )

        # 2) 到达当前航点：平台航点按位置判定；边覆盖任务必须实际经过该边才算完成
        if waypoint.edge_id is not None:
            waypoint_done = waypoint.edge_id in self._tour_covered_edges
        else:
            waypoint_done = self._tour_arrived(snapshot, node, waypoint, topology)
        if waypoint_done:
            if waypoint.edge_id is None and waypoint.node_id not in self._tour_covered_nodes:
                self._tour_covered_nodes.add(waypoint.node_id)
                total_nodes = sum(1 for item in topology.nodes if not item.decoration)
                logger.info(
                    "全图巡游覆盖平台 %s（%d/%d）",
                    waypoint.node_id,
                    len(self._tour_covered_nodes),
                    total_nodes,
                )
            already_covered = (
                waypoint.edge_id is not None
                and self._tour_edge_covered_lap.get(waypoint.edge_id) != self._tour_lap
            )
            self._tour_advance_waypoint()
            next_waypoint = self._tour_waypoints[self._tour_index]
            if already_covered:
                # 这条边在更早的圈次（或上次进程）就已覆盖，本轮航点里残留：别打成「到达」，
                # 否则日志里会在几十毫秒内连发一串到达，看起来像瞬间跑完好几条边
                logger.info(
                    "全图巡游跳过已覆盖 %s，下一站 %s（%d/%d）",
                    waypoint.label,
                    next_waypoint.label,
                    self._tour_index + 1,
                    len(self._tour_waypoints),
                )
            else:
                logger.info(
                    "全图巡游到达 %s，下一站 %s（%d/%d）",
                    waypoint.label,
                    next_waypoint.label,
                    self._tour_index + 1,
                    len(self._tour_waypoints),
                )
            self._tour_goal = waypoint = next_waypoint
            self._tour_stall_since = None
            self._tour_blocked_since = None
            self._tour_last_x = None
            self._tour_progress_x = None
            self._tour_progress_dir = 0
            self._tour_jump_until = 0.0
            latch.invalidate()
            self._tour_check_complete(ctx)

        # 3) 偏离路线检测：被怪物撞落/掉到别的平台时保留当前目标并重算回归路径
        current_node_id = node.node_id if node is not None else None
        if (
            self._tour_last_node_id is not None
            and current_node_id is not None
            and current_node_id != self._tour_last_node_id
            and current_node_id != waypoint.node_id
        ):
            logger.warning(
                "全图巡游偏离路线（可能被怪物撞落/掉落）：%s → %s，目标仍为 %s，world=(%.1f, %.1f)，自动重算回归路径",
                self._tour_last_node_id,
                current_node_id,
                waypoint.label,
                snapshot.world_x,
                snapshot.world_y,
            )
            latch.invalidate()
            self._clear_tour_active()
            self._tour_stall_since = None
            self._tour_blocked_since = None
            self._tour_last_x = None
            self._tour_progress_x = None
            self._tour_progress_dir = 0
            self._tour_jump_until = 0.0
        if current_node_id is not None:
            self._tour_last_node_id = current_node_id

        if node is None:
            self._tour_platform_since = None
            if self._tour_air_since is None:
                self._tour_air_since = now
            if now - self._tour_hold_log_at >= 1.0:
                self._tour_hold_log_at = now
                logger.info(
                    "全图巡游等待落地/重新吸附平台：world=(%.1f, %.1f) 目标=%s",
                    snapshot.world_x,
                    snapshot.world_y,
                    waypoint.label,
                )
            # 竖直方向长时间不动（vy≈0 且 y 稳定）说明脚下有可站物——可能是地图未收录的
            # 索桥/藤蔓桥；此时按"悬空"处理会一直按 down+跳原地空转，改为按目标 x 继续推进。
            if (
                self._tour_still_y is None
                or abs(snapshot.world_y - self._tour_still_y) > 8.0
            ):
                self._tour_still_y = snapshot.world_y
                self._tour_still_y_at = now
            steady_on_surface = (
                abs(snapshot.vy) <= 20.0 and now - self._tour_still_y_at >= 0.35
            )
            if steady_on_surface:
                # 边任务同样适用：坐标纵轴可能因小地图贴边钳制而偏高，
                # 但横轴仍可信，按目标 x 继续推进即可，不必反复松绳空转。
                steady_target_x = waypoint.x
                if steady_target_x is None and waypoint.edge_id is not None:
                    steady_edge = topology.edge(waypoint.edge_id)
                    if steady_edge is not None:
                        steady_target_x = (
                            steady_edge.trigger_x_min + steady_edge.trigger_x_max
                        ) / 2.0
                if steady_target_x is not None:
                    if now - self._tour_steady_log_at >= 2.0:
                        self._tour_steady_log_at = now
                        logger.warning(
                            "全图巡游：当前位置无平台记录但已站稳，按目标 x 继续推进 "
                            "world=(%.1f, %.1f) 目标=%s",
                            snapshot.world_x,
                            snapshot.world_y,
                            waypoint.label,
                        )
                    return self._tour_nav(
                        steady_target_x,
                        None,
                        waypoint.node_id,
                        "全图巡游：无平台记录但已站稳，按目标推进",
                    )
            if now - self._tour_air_since >= 1.2:
                # 正常跳跃/高台下落 1.2s 内必落地；仍悬空多半是误抓绳索挂住。
                # 每帧持续下发 rope_release 让执行器一直按住 down 顺绳下爬，
                # 直到重新吸附平台（不能再退回 hold，否则执行器每帧被重置只按一下）。
                if now - self._tour_air_log_at >= 1.0:
                    self._tour_air_log_at = now
                    logger.warning(
                        "全图巡游检测到持续悬空/挂绳：持续顺绳下爬恢复，world=(%.1f, %.1f)",
                        snapshot.world_x,
                        snapshot.world_y,
                    )
                return self._tour_nav(
                    None,
                    None,
                    "rope_release",
                    "全图巡游悬空/挂绳恢复：松绳落地",
                    {"edge_action": "rope_release"},
                )
            return self._tour_hold("全图巡游腾空中：等待落地后自动回归路线")
        # 连续稳定吸附平台 0.5s 后才清除悬空计时，避免黄点/锚点抖动瞬间吸附重置计时
        if self._tour_platform_since is None:
            self._tour_platform_since = now
        if now - self._tour_platform_since >= 0.5:
            self._tour_air_since = None

        # 2.5) 边覆盖任务：先规划到 from_node 的触发点，到位后强制经过指定边
        if waypoint.edge_id is not None:
            required_edge = topology.edge(waypoint.edge_id)
            if required_edge is None:
                logger.warning("全图巡游边覆盖任务引用了不存在的边 %s，跳过", waypoint.edge_id)
                self._tour_covered_edges.add(waypoint.edge_id)
                latch.invalidate()
                return self._tour_hold(f"全图巡游跳过不存在的边 {waypoint.edge_id}")
            if node.node_id == required_edge.from_node:
                edge_trigger_x = (required_edge.trigger_x_min + required_edge.trigger_x_max) / 2.0
                approach_tol = (
                    TOUR_PORTAL_APPROACH_TOL
                    if required_edge.action == "portal"
                    else TOUR_EDGE_TRIGGER_TOL
                )
                if abs(snapshot.world_x - edge_trigger_x) > approach_tol:
                    if now < self._tour_jump_until:
                        direction = self._tour_jump_dir or (
                            "right" if edge_trigger_x >= snapshot.world_x else "left"
                        )
                        return self._tour_jump_step_nav(
                            snapshot,
                            edge_trigger_x,
                            node.y,
                            required_edge.edge_id,
                            direction,
                        )
                    move_dir, stalled, abandoned = self._tour_progress_step(
                        snapshot.world_x, edge_trigger_x, now
                    )
                    if abandoned:
                        self._tour_abandon_waypoint(
                            ctx, waypoint, now, f"无法到达边 {required_edge.edge_id} 触发点"
                        )
                        return self._tour_hold(
                            f"全图巡游放弃卡住航点：边 {required_edge.edge_id}"
                        )
                    gap_intent = self._tour_gap_handle(
                        topology,
                        snapshot,
                        edge_trigger_x,
                        node.y,
                        required_edge.edge_id,
                        now,
                        f"前往边 {required_edge.edge_id} 触发点",
                        reference_node=node,
                    )
                    if gap_intent is not None:
                        return gap_intent
                    if stalled:
                        direction = "right" if move_dir > 0 else "left"
                        return self._tour_jump_step_intent(
                            snapshot,
                            edge_trigger_x,
                            node.y,
                            required_edge.edge_id,
                            waypoint,
                            direction,
                            now,
                            reason=f"边 {required_edge.edge_id} 触发点",
                        )
                    return self._tour_nav(
                        edge_trigger_x,
                        node.y,
                        required_edge.edge_id,
                        f"全图巡游前往边 {required_edge.edge_id} 触发点",
                    )
                if self._tour_edge_attempts.get(required_edge.edge_id, 0) >= TOUR_EDGE_MAX_ATTEMPTS:
                    logger.warning(
                        "全图巡游边 %s 连续 %d 次未完成，跳过该边并继续后续航点（最终会在报告中列出缺失）",
                        required_edge.edge_id,
                        TOUR_EDGE_MAX_ATTEMPTS,
                    )
                    self._tour_edge_attempts[required_edge.edge_id] = 0
                    self._tour_advance_waypoint()
                    next_waypoint = self._tour_waypoints[self._tour_index]
                    logger.info(
                        "全图巡游跳过未完成边 %s，下一站 %s（%d/%d）",
                        required_edge.edge_id,
                        next_waypoint.label,
                        self._tour_index + 1,
                        len(self._tour_waypoints),
                    )
                    self._tour_goal = waypoint = next_waypoint
                    self._tour_stall_since = None
                    self._tour_blocked_since = None
                    self._tour_last_x = None
                    self._tour_progress_x = None
                    self._tour_progress_dir = 0
                    self._tour_jump_until = 0.0
                    latch.invalidate()
                    self._tour_check_complete(ctx)
                    return self._tour_hold(f"全图巡游跳过未完成边 {required_edge.edge_id}")
                return self._tour_start_edge(
                    required_edge, snapshot, node, waypoint, latch, now, ctx=ctx
                )

        blocked = self._state.blocked_edges(now)
        planned = topology.plan_path(
            snapshot.world_x,
            snapshot.world_y,
            waypoint.x,
            waypoint.y,
            blocked_edges=blocked,
            start_node_id=node.node_id,
        )
        path = latch.update(
            waypoint.node_id,
            planned,
            blocked,
            now=now,
            goal_xy=(waypoint.x, waypoint.y),
        )
        if path and path[0].from_node != node.node_id:
            logger.warning(
                "全图巡游落地偏离：路径首边 %s 起点 %s，当前在 %s，world=(%.1f, %.1f)，自动重算回归目标 %s",
                path[0].edge_id,
                path[0].from_node,
                node.node_id,
                snapshot.world_x,
                snapshot.world_y,
                waypoint.label,
            )
            path = latch.rebase(
                topology,
                snapshot.world_x,
                snapshot.world_y,
                blocked,
                now=now,
                start_node_id=node.node_id,
            )

        if path is None:
            # 连续无解计时：之前只刷日志干等到航点硬时限（R3），这里主动放弃推进
            if self._tour_no_path_since is None:
                self._tour_no_path_since = now
            elif now - self._tour_no_path_since >= TOUR_NO_PATH_ABANDON_SEC:
                self._tour_no_path_since = None
                self._tour_abandon_waypoint(
                    ctx,
                    waypoint,
                    now,
                    f"连续 {TOUR_NO_PATH_ABANDON_SEC:.0f}s 寻路无解",
                )
                return self._tour_hold(f"全图巡游放弃无路可达的航点：{waypoint.label}")
            if now - self._tour_nopath_log_at >= 1.0:
                self._tour_nopath_log_at = now
                logger.warning(
                    "全图巡游寻路失败：当前平台 %s world=(%.1f, %.1f) 目标 %s"
                    "（已连续无解 %.1fs，超 %.0fs 将放弃该航点）",
                    node.node_id,
                    snapshot.world_x,
                    snapshot.world_y,
                    waypoint.label,
                    now - self._tour_no_path_since,
                    TOUR_NO_PATH_ABANDON_SEC,
                )
            return self._tour_hold(f"全图巡游无路可达：等待重规划到 {waypoint.label}")

        self._tour_no_path_since = None

        if not path:
            # 同平台走位；若前方有台阶/矮墙挡住，按一下跳并继续朝目标方向按住
            if now < self._tour_jump_until:
                direction = self._tour_jump_dir or (
                    "right" if waypoint.x >= snapshot.world_x else "left"
                )
                return self._tour_jump_step_nav(
                    snapshot,
                    waypoint.x,
                    waypoint.y,
                    waypoint.node_id,
                    direction,
                )
            if abs(snapshot.world_x - waypoint.x) <= TOUR_ARRIVE_X_TOL:
                self._tour_stall_since = None
                self._tour_blocked_since = None
                self._tour_last_x = snapshot.world_x
                return self._tour_nav(
                    snapshot.world_x,
                    waypoint.y,
                    waypoint.node_id,
                    f"全图巡游已在 {waypoint.label}，微调站位",
                )
            move_dir, stalled, abandoned = self._tour_progress_step(
                snapshot.world_x, waypoint.x, now
            )
            if abandoned:
                self._tour_abandon_waypoint(
                    ctx, waypoint, now, f"同平台走位无法到达 {waypoint.label}"
                )
                return self._tour_hold(f"全图巡游放弃卡住航点：{waypoint.label}")
            gap_intent = self._tour_gap_handle(
                topology,
                snapshot,
                waypoint.x,
                waypoint.y,
                waypoint.node_id,
                now,
                f"同平台走位前往 {waypoint.label}",
                reference_node=node,
            )
            if gap_intent is not None:
                return gap_intent
            if stalled:
                direction = "right" if move_dir > 0 else "left"
                return self._tour_jump_step_intent(
                    snapshot,
                    waypoint.x,
                    waypoint.y,
                    waypoint.node_id,
                    waypoint,
                    direction,
                    now,
                )
            return self._tour_nav(
                waypoint.x,
                waypoint.y,
                waypoint.node_id,
                f"全图巡游前往 {waypoint.label}",
            )

        edge = path[0]
        if edge.action == "walk":
            # 连续边界走边不是原子动作：直接继续朝航点走，跨过边界后由定位自然切到新平台
            gap_intent = self._tour_gap_handle(
                topology,
                snapshot,
                waypoint.x,
                waypoint.y,
                waypoint.node_id,
                now,
                f"跨连续边界 {edge.edge_id} 前往 {waypoint.label}",
                reference_node=node,
            )
            if gap_intent is not None:
                return gap_intent
            self._tour_stall_since = None
            self._tour_blocked_since = None
            self._tour_last_x = snapshot.world_x
            return self._tour_nav(
                waypoint.x,
                waypoint.y,
                waypoint.node_id,
                f"全图巡游跨连续边界 {edge.edge_id} 前往 {waypoint.label}",
            )
        return self._tour_start_edge(
            edge, snapshot, node, waypoint, latch, now, ctx=ctx
        )

    def _learn_climb_release_lead(
        self, rope_x: float | None, start_x: float | None, world_x: float
    ) -> None:
        """把「助跑冲过绳头」的实测过冲量回灌成空中提前收键的提前量。

        绳底常压在平台边沿：起跳后方向键松得太晚，角色会被惯性带过绳、越过边沿掉层
        （真机 climb_p45_p53_15 实测过冲 33.7px，多轮都拿不到这条绳）。提前量按实测
        过冲逐步加码并封顶，只影响真正冲过头的边，不动已经跑通的 35 条绳。
        """
        edge_id = self._tour_active_edge_id
        if edge_id is None or rope_x is None:
            return
        travel_dir = 1.0 if (start_x is None or rope_x >= start_x) else -1.0
        overshoot = (world_x - rope_x) * travel_dir
        if overshoot <= 0.0:
            return
        prev = self._tour_climb_release_lead.get(edge_id, 0.0)
        lead = min(
            TOUR_CLIMB_RELEASE_LEAD_MAX_PX,
            prev + max(TOUR_CLIMB_RELEASE_LEAD_STEP_PX, overshoot),
        )
        self._tour_climb_release_lead[edge_id] = lead
        logger.warning(
            "全图巡游爬绳过冲：边 %s 实测过冲 %.1fpx（落点 x=%.1f rope_x=%.1f），"
            "下次起跳提前 %.1fpx 松方向键（助跑+空中收键短跳）",
            edge_id,
            overshoot,
            world_x,
            rope_x,
            lead,
        )

    def _tour_start_edge(
        self,
        edge,
        snapshot: WorldSnapshot,
        node: PlatformNode,
        waypoint: TourWaypoint,
        latch: PathLatch,
        now: float,
        *,
        ctx: ArbiterContext | None = None,
    ) -> ActionIntent:
        """到达边触发点后启动原子边动作（爬绳/跳跃/横向跳/下跳/传送门）。"""
        self._last_planned_edge = edge.edge_id
        declared_trigger_x = (edge.trigger_x_min + edge.trigger_x_max) / 2.0
        trigger_x = declared_trigger_x
        prior = self._resolve_edge_prior(ctx, edge)
        prior_signature = (
            prior.source,
            round(float(prior.trigger_x_offset), 1),
            round(float(prior.release_lead), 1),
        )
        prior_logged = self._tour_prior_logged.get(edge.edge_id) == prior_signature
        if prior.trigger_x_offset:
            # 在线微调：叠加实测触发点偏移并夹回平台可站立区间，绝不越界
            trigger_x = declared_trigger_x + prior.trigger_x_offset
            if edge.from_node:
                src_node = (
                    ctx.topology if ctx is not None else self._context.topology
                ).node(edge.from_node)
                if src_node is not None:
                    trigger_x = min(max(trigger_x, src_node.x_min), src_node.x_max)
            if not prior_logged:
                logger.info(
                    "全图巡游边 %s 采用触发点先验：x %.1f → %.1f（来源 %s）",
                    edge.edge_id,
                    declared_trigger_x,
                    trigger_x,
                    prior.source,
                )
        if (
            edge.action == "climb_up"
            and prior.release_lead > 0.0
            and self._tour_climb_release_lead.get(edge.edge_id, 0.0) <= 0.0
        ):
            # 跨图/单图先验直接带入提前收键：新图遇到同类贴边绳不必再掉层几次重新学
            self._tour_climb_release_lead[edge.edge_id] = min(
                TOUR_CLIMB_RELEASE_LEAD_MAX_PX, float(prior.release_lead)
            )
            if not prior_logged:
                logger.info(
                    "全图巡游爬绳先验：边 %s 预先采用提前收键 %.1fpx（来源 %s）",
                    edge.edge_id,
                    self._tour_climb_release_lead[edge.edge_id],
                    prior.source,
                )
        self._tour_prior_logged[edge.edge_id] = prior_signature
        approach_tol = (
            TOUR_PORTAL_APPROACH_TOL if edge.action == "portal" else TOUR_EDGE_TRIGGER_TOL
        )
        if abs(snapshot.world_x - trigger_x) > approach_tol:
            # 先走到边触发点，避免在错误 x 处提前爬绳/下跳
            if now < self._tour_jump_until:
                direction = self._tour_jump_dir or (
                    "right" if trigger_x >= snapshot.world_x else "left"
                )
                return self._tour_jump_step_nav(
                    snapshot,
                    trigger_x,
                    node.y,
                    edge.edge_id,
                    direction,
                )
            move_dir, stalled, abandoned = self._tour_progress_step(
                snapshot.world_x, trigger_x, now
            )
            if abandoned and ctx is not None:
                self._tour_abandon_waypoint(
                    ctx, waypoint, now, f"无法到达边 {edge.edge_id} 触发点"
                )
                return self._tour_hold(f"全图巡游放弃卡住航点：边 {edge.edge_id}")
            # 去触发点的路上同样要探空：除下跳外任何缝隙都必须跳过去，否则会踩空掉层
            topology = self._context.topology if self._context is not None else None
            if topology is not None:
                gap_intent = self._tour_gap_handle(
                    topology,
                    snapshot,
                    trigger_x,
                    node.y,
                    edge.edge_id,
                    now,
                    f"前往边 {edge.edge_id} 触发点",
                    reference_node=node,
                )
                if gap_intent is not None:
                    return gap_intent
            if stalled:
                direction = "right" if move_dir > 0 else "left"
                return self._tour_jump_step_intent(
                    snapshot,
                    trigger_x,
                    node.y,
                    edge.edge_id,
                    waypoint,
                    direction,
                    now,
                    reason=f"边 {edge.edge_id} 触发点",
                )
            return self._tour_nav(
                trigger_x,
                node.y,
                edge.edge_id,
                f"全图巡游前往 {waypoint.label}：先到边 {edge.edge_id} 触发点",
            )
        attempts = self._tour_edge_attempts.get(edge.edge_id, 0)
        if attempts >= TOUR_EDGE_MAX_ATTEMPTS:
            # 普通路径边连续失败：按退避拉黑迫使寻路改走其他路线，避免原地无限重试
            ttl = self._block_edge_with_backoff(edge.edge_id, now)
            self._tour_edge_attempts[edge.edge_id] = 0
            self._tour_stall_since = None
            latch.invalidate()
            self._record_edge_event(
                edge.edge_id,
                "fail",
                action=edge.action,
                reason="repeated_stall",
                attempts=attempts,
                block_sec=ttl,
            )
            logger.warning(
                "全图巡游边 %s 连续 %d 次未完成，临时拉黑 %.0fs 并重算路径（目标 %s）",
                edge.edge_id,
                TOUR_EDGE_MAX_ATTEMPTS,
                ttl,
                waypoint.label,
            )
            return self._tour_hold(f"全图巡游暂时避开失败边 {edge.edge_id}")
        self._tour_edge_attempts[edge.edge_id] = attempts + 1
        # 所有边都只在真正完成时记覆盖，开始动作/中途休息不虚报覆盖
        topology = self._context.topology if self._context is not None else None
        target_node = topology.node(edge.to_node) if topology is not None else None
        land_y = edge.land_y
        if land_y is None and target_node is not None:
            local_y = target_node.height_at(edge.target_x)
            land_y = target_node.y if local_y is None else local_y
        self._tour_active_action = edge.action
        self._tour_active_edge_id = edge.edge_id
        self._tour_active_to_node = edge.to_node
        if edge.action == "climb_up" and topology is not None and attempts >= 1:
            # 第二次起改为「走到绳子正下方原地起跳」：实测 climb_p83_p88_29 按地图触发点
            # （x≈1018，绳在 1063）站定后起跳抓不到绳，还会从左边缘掉下去，连续 3 次判缺失。
            # 首次仍走地图给出的助跑起跳点，避免影响已经跑通的 31 条绳。
            # 例外：该边已被实测判为「助跑冲过绳头」（绳底贴边、惯性带出平台），此时原地
            # 站在绳正下方也站不住，必须保留助跑改走「空中提前收键」的短跳。
            rope_x = edge.land_x if edge.land_x is not None else edge.target_x
            src_node = topology.node(edge.from_node)
            base_y = src_node.height_at(rope_x) if (src_node is not None and rope_x is not None) else None
            if (
                self._tour_climb_release_lead.get(edge.edge_id, 0.0) <= 0.0
                and rope_x is not None
                and base_y is not None
                and abs(rope_x - trigger_x) > TOUR_CLIMB_ROPE_ALIGN_MIN_DX
            ):
                trigger_x = float(rope_x)
        self._tour_active_target_x = trigger_x
        self._tour_active_start_x = snapshot.world_x
        # 实测触发点相对地图声明值的偏差：成功/失败事件都会带出去，供下次微调
        self._tour_active_trigger_offset = (
            float(snapshot.world_x - declared_trigger_x)
            if edge.action in EDGE_MEMORY_ACTIONS
            else None
        )
        self._tour_active_land_y = land_y
        self._tour_active_land_x = edge.land_x
        self._tour_active_jump_dir = None
        self._tour_active_takeoff_x = edge.takeoff_x
        player_box = snapshot.player_box
        self._tour_active_player_x = (
            None
            if player_box is None
            else (float(player_box.x1) + float(player_box.x2)) / 2.0
        )
        self._tour_active_timeout_sec = TOUR_ACTIVE_TIMEOUT_SEC
        if edge.action == "jump_up":
            # 跳跃滞空不到 1.2s：跳不上去要尽快判失败退避，不能按 5s 干等
            self._tour_active_timeout_sec = TOUR_JUMP_ACTIVE_TIMEOUT_SEC
        if edge.action == "climb_up":
            length = abs((land_y or 0.0) - (edge.exit_y if edge.exit_y is not None else (land_y or 0.0)))
            self._tour_active_timeout_sec = max(
                TOUR_ACTIVE_TIMEOUT_SEC,
                length / TOUR_CLIMB_SPEED + TOUR_CLIMB_TIMEOUT_MARGIN_SEC,
            )
        if edge.action == "jump_across":
            if edge.land_x is not None and edge.takeoff_x is not None:
                self._tour_active_jump_dir = "right" if edge.land_x >= edge.takeoff_x else "left"
            else:
                self._tour_active_jump_dir = (
                    "right" if (edge.land_x or trigger_x) >= snapshot.world_x else "left"
                )
        self._tour_active_started_at = now
        self._tour_climb_top_since = None
        self._tour_active_start_y = snapshot.world_y
        # 绳顶高度直接使用地图真实落点高度：黄点纵向量化最多 ±8px，若用起点实测值做相对
        # 推算会把量化误差带入落点（曾导致落点偏高 25px 永远判不到顶、角色横穿平台坠落）。
        self._tour_active_delta_y = None
        self._tour_active_land_y = land_y
        self._tour_stall_since = None
        self._tour_blocked_since = None
        self._tour_last_x = snapshot.world_x
        meta = {"edge_action": edge.action, "edge_target_x": edge.target_x}
        if edge.action == "jump_across":
            meta["jump_dir"] = self._tour_active_jump_dir or "right"
            meta["takeoff_x"] = edge.takeoff_x if edge.takeoff_x is not None else edge.target_x
        if edge.action == "climb_up" and topology is not None:
            rope_x = edge.land_x if edge.land_x is not None else edge.target_x
            meta["rope_x"] = rope_x
            if edge.takeoff_x is not None:
                meta["jump_x"] = edge.takeoff_x
            if rope_x is not None:
                if rope_x > trigger_x + 1.0:
                    meta["jump_grab_dir"] = "right"
                elif rope_x < trigger_x - 1.0:
                    meta["jump_grab_dir"] = "left"
            lead = self._tour_climb_release_lead.get(edge.edge_id, 0.0)
            if lead > 0.0:
                meta["climb_release_lead"] = round(lead, 2)
        return self._tour_nav(
            trigger_x,
            node.y,
            edge.edge_id,
            f"全图巡游前往 {waypoint.label}：经边 {edge.edge_id}（{edge.action}）",
            meta,
        )

    def _choose_goal(
        self,
        ctx: ArbiterContext,
        snapshot: WorldSnapshot,
        node: PlatformNode | None,
        others: list[tuple[float, float]],
        monsters: list[tuple[float, float]],
        now: float,
    ) -> tuple[float, float] | None:
        cfg = ctx.config
        state = self._state
        if state.rest_destination is not None:
            _, rest_x, rest_y = state.rest_destination
            return (rest_x, rest_y)

        # 1) 避嫌：他人在场 → 优先换平台
        if node is not None and others:
            radius = cfg.safety.other_player_avoid_radius
            for other_x, other_y in others:
                if abs(other_x - snapshot.world_x) + abs(other_y - snapshot.world_y) <= radius:
                    alt = self._nearest_other_node(ctx, node)
                    if alt is not None:
                        logger.info("他人在场，避嫌换到 %s", alt.node_id)
                        return ((alt.x_min + alt.x_max) / 2.0, alt.y)
                    break

        # 2) 低精力不再是“只准本地”三档切换；效率与失误由连续精力曲线控制

        # 3) 经验热点（含跨层赶路成本）；空挥拉黑的区域先跳过
        if ctx.memory is not None:
            hotspots = ctx.memory.score_hotspots(
                now, None if node is None else node.node_id, ctx.topology
            )
            for zone, _score in hotspots:
                if state.is_whiff_blocked(zone.node_id, now):
                    continue
                target = ctx.topology.node(zone.node_id)
                if target is None:
                    continue
                center = (zone.bin_idx + 0.5) * ctx.memory.bin_width
                clamped = min(max(center, target.x_min), target.x_max)
                return (clamped, target.y)

        # 4) 外部指定目标
        if ctx.goal_x is not None and ctx.goal_y is not None:
            return (ctx.goal_x, ctx.goal_y)

        # 4.5) 可见窗口外怪物预估：当前视野无怪时，用全图刷怪记忆选择窗外/未探索平台
        if node is not None and not monsters and ctx.memory is not None:
            overview = ctx.memory.map_monster_overview(ctx.topology, now)
            best_key: tuple[float, str] | None = None
            best_node: PlatformNode | None = None
            best_est = None
            for estimate in overview.platforms:
                if estimate.visible or estimate.estimated_alive_count <= 0.0:
                    continue
                if state.is_whiff_blocked(estimate.node_id, now):
                    continue
                target_node = ctx.topology.node(estimate.node_id)
                if target_node is None:
                    continue
                travel_cost = ctx.topology.min_cost(node.node_id, estimate.node_id)
                if travel_cost is None:
                    continue
                score = estimate.estimated_alive_count - DEFAULT_TRAVEL_COST_WEIGHT * travel_cost
                if score <= 0.0:
                    continue
                key = (-score, estimate.node_id)
                if best_key is None or key < best_key:
                    best_key = key
                    best_node = target_node
                    best_est = estimate
            if best_node is not None and best_est is not None:
                center = min(
                    max((best_node.x_min + best_node.x_max) / 2.0, best_node.x_min),
                    best_node.x_max,
                )
                logger.info(
                    "可见窗口外怪物预估：前往 %s（预计存活 %.1f 只，来源=%s，全图周期=%s）",
                    best_node.node_id,
                    best_est.estimated_alive_count,
                    best_est.alive_source,
                    "未知" if overview.map_respawn_interval_sec is None else f"{overview.map_respawn_interval_sec:.1f}s",
                )
                return (center, best_node.y)

        # 5) AOE 站位：本平台看得见怪但任何技能都够不着 → 走到命中数最多的群攻站位
        if (
            monsters
            and node is not None
            and self._reachable_hits(ctx.skills, snapshot, monsters) == 0
        ):
            station = select_aoe_station(
                ctx.skills,
                node,
                monsters,
                snapshot.world_x,
                edge_margin=cfg.safety.edge_margin,
            )
            if station is not None:
                logger.info(
                    "AOE 站位：目标 x=%.1f 命中 %d 只（技能 %s 朝向 %d，怪堆 %d 只）",
                    station.goal_x,
                    station.expected_hits,
                    station.skill_id,
                    station.facing,
                    station.cluster_size,
                )
                return (station.goal_x, station.goal_y)

        # 6) 无怪且久未溜达：本平台顺路溜达点清地板捡漏
        if node is not None and not monsters:
            if state.patrol_sweep_due(now, SWEEP_INTERVAL_SEC):
                state.mark_sweep(now)
                margin = min(cfg.safety.edge_margin, (node.x_max - node.x_min) / 4.0)
                sweep_x = self._random.uniform(
                    node.x_min + margin, node.x_max - margin, stream="arbiter", tag="sweep_x"
                )
                logger.info("无怪溜达清地板：目标 x=%.1f", sweep_x)
                return (sweep_x, node.y)

        # 7) 就地巡游 / 站位微调
        if node is not None:
            return ((node.x_min + node.x_max) / 2.0, node.y)
        return None

    def _maybe_idle_pause(self, cfg: BotConfig, now: float) -> ActionIntent | None:
        """拟人走神停顿：10Hz 节流 + 疲劳系数，带冷却防连抽。

        - 概率 / 时长只在这里受疲劳系数影响（k_prob / k_dur）；
        - 停顿结束的那一帧补算精力（energy gap），发呆本身不计恢复；
        - 该逻辑只在 P4 战斗路径内，P0/P1/P2/P3 永不经过这里。
        """
        state = self._state
        humanize = cfg.humanize

        if state.idle_pause_active(now):
            return ActionIntent(
                P4_COMBAT, "hold", None, None, None, False, False, (), "拟人走神停顿中"
            )

        paused = state.end_idle_pause(now, humanize.idle_pause_cooldown_sec)
        if paused > 0.0:
            gap = state.apply_idle_energy_gap(paused, cfg.fatigue)
            logger.debug("走神停顿结束 %.2fs，补算精力 %.4f（发呆不计恢复）", paused, gap)

        if not state.idle_probe_due(now, humanize.idle_pause_probe_interval_sec):
            return None
        if not state.idle_pause_allowed(now):
            return None

        factors = self._factors
        probability = min(0.5, humanize.idle_pause_probability * factors.k_prob)
        if not self._random.chance(probability, stream="humanize", tag="idle_pause_prob"):
            return None
        low, high = humanize.idle_pause_duration
        duration = self._random.uniform(
            min(low, high), max(low, high), stream="humanize", tag="idle_pause_dur"
        ) * factors.k_dur
        if duration <= 0.0:
            return None
        state.start_idle_pause(now, duration)
        logger.debug("拟人走神停顿 %.2fs（k_dur=%.2f）", duration, factors.k_dur)
        return ActionIntent(
            P4_COMBAT,
            "hold",
            None,
            None,
            None,
            False,
            False,
            (),
            f"拟人走神停顿 {duration:.2f}s",
            debug_meta={
                "idle_pause_sec": round(duration, 4),
                "humanize_factor": self._factor_meta(factors),
            },
        )

    @staticmethod
    def _factor_meta(factors: FatigueFactors) -> dict[str, float]:
        return {
            "k_prob": round(factors.k_prob, 4),
            "k_dur": round(factors.k_dur, 4),
            "energy": round(factors.energy, 4),
            "efficiency": round(factors.efficiency, 4),
            "mistake_risk": round(factors.mistake_risk, 4),
        }

    def _reposition_goal(
        self,
        ctx: ArbiterContext,
        snapshot: WorldSnapshot,
        node: PlatformNode | None,
    ) -> tuple[float, float] | None:
        """空挥换点：优先换平台，没有其他平台就走到本平台另一端。"""
        if node is None:
            return None
        alt = self._nearest_other_node(ctx, node)
        if alt is not None:
            return ((alt.x_min + alt.x_max) / 2.0, alt.y)
        margin = min(ctx.config.safety.edge_margin, (node.x_max - node.x_min) / 4.0)
        center = (node.x_min + node.x_max) / 2.0
        other_x = node.x_min + margin if snapshot.world_x >= center else node.x_max - margin
        return (other_x, node.y)

    def _nearest_other_node(
        self, ctx: ArbiterContext, node: PlatformNode
    ) -> PlatformNode | None:
        best: tuple[float, str] | None = None
        best_node: PlatformNode | None = None
        for candidate in ctx.topology.nodes:
            if candidate.node_id == node.node_id:
                continue
            cost = ctx.topology.min_cost(node.node_id, candidate.node_id)
            if cost is None:
                continue
            key = (cost, candidate.node_id)
            if best is None or key < best:
                best = key
                best_node = candidate
        return best_node

    # ---------------- P5 ----------------

    def _decide_p5(
        self,
        snapshot: WorldSnapshot,
        ctx: ArbiterContext,
        node: PlatformNode | None,
        now: float,
    ) -> ActionIntent:
        state = self._state
        side = self._collect_side(ctx, now)
        if state.mode is FatigueMode.RESTING:
            return self._attach_side(
                ActionIntent(
                    P5_IDLE,
                    "rest",
                    None,
                    None,
                    None if node is None else node.node_id,
                    False,
                    False,
                    (),
                    f"就地休息：精力 {state.energy:.2f}，附近无怪且已站稳",
                ),
                side,
            )
        nudge = self._maybe_p5_nudge(ctx.config, now)
        if nudge is not None:
            return self._attach_side(nudge, side)
        return self._attach_side(
            ActionIntent(P5_IDLE, "idle", None, None, None, False, False, (), "待机：无战斗目标"),
            side,
        )

    def _maybe_p5_nudge(self, cfg: BotConfig, now: float) -> ActionIntent | None:
        """P5 微调脉冲：待机时偶尔轻点一下方向，降低机械感。

        脉冲时长 = 基础毫秒 × 疲劳系数 k_dur，经 debug_meta 交给 Executor；
        Executor 只读 debug_meta，绝不回读 Arbiter 状态。
        """
        state = self._state
        humanize = cfg.humanize
        if humanize.nudge_pulse_ms <= 0:
            return None
        if not state.p5_nudge_due(now, humanize.nudge_interval_sec):
            return None
        state.mark_p5_nudge(now)
        factors = self._factors
        key = "left" if self._random.chance(0.5, stream="humanize", tag="p5_nudge_dir") else "right"
        return ActionIntent(
            P5_IDLE,
            "idle",
            None,
            None,
            None,
            False,
            False,
            (),
            f"P5 微调脉冲 {key}（{humanize.nudge_pulse_ms}ms × k_dur={factors.k_dur:.2f}）",
            debug_meta={
                "nudge_key": key,
                "nudge_pulse_ms": int(humanize.nudge_pulse_ms),
                "humanize_k_dur": round(factors.k_dur, 4),
                "humanize_factor": self._factor_meta(factors),
            },
        )

    # ---------------- 状态机辅助 ----------------

    def _update_fatigue_mode(
        self,
        snapshot: WorldSnapshot,
        ctx: ArbiterContext,
        node: PlatformNode | None,
        monsters: list[tuple[float, float]],
        cfg: BotConfig,
        now: float,
        *,
        emergency: bool,
        damaged: bool,
        hp_known: bool,
    ) -> None:
        state = self._state
        fatigue = cfg.fatigue
        if state.mode is FatigueMode.RESTING:
            reason = self._rest_exit_reason(
                snapshot,
                monsters,
                node,
                cfg,
                emergency=emergency,
                damaged=damaged,
                hp_known=hp_known,
            )
            if reason is not None:
                if (
                    reason in ("monster", "damaged", "low_hp")
                    and ctx.memory is not None
                    and state.rest_spot is not None
                ):
                    spot_node, spot_x, _spot_y = state.rest_spot
                    ctx.memory.penalize_safe_spot(spot_node, spot_x, now=now)
                self._leave_rest(reason, cfg, now)
                return
            elapsed = state.rest_elapsed(now)
            target = (
                state.rest_target_sec
                if state.rest_target_sec is not None
                else fatigue.min_rest_sec
            )
            if elapsed < target:
                return  # 安全区随机休息时长未到：继续就地休息
            jitter = self._wake_jitter(fatigue)
            energy = state.wake_from_rest(fatigue, jitter)
            logger.info(
                "安全区休息 %.0fs 到期，精力恢复到 %.2f，结束就地休息", elapsed, energy
            )
            return
        if state.energy > fatigue.rest_energy_threshold:
            # 精力高于阈值：连续效率/失误曲线生效，不做三档行为切换
            state.set_mode(FatigueMode.ACTIVE)
            state.clear_rest_destination()
            return
        if state.rest_cooldown_active(now):
            # 打断后的"先清怪"共享冷却：继续活动，不立刻再睡
            logger.debug(
                "休息冷却中（剩余 %.1fs），暂不进入休息",
                state.rest_cooldown_remaining(now),
            )
            state.set_mode(FatigueMode.ACTIVE)
            state.clear_rest_destination()
            return
        if self._rest_gate_ok(snapshot, monsters, node):
            low_rest, high_rest = sorted(
                (max(0.0, float(fatigue.min_rest_sec)), max(0.0, float(fatigue.max_rest_sec)))
            )
            rest_duration = self._rest_random.uniform(
                low_rest, high_rest, stream="rest", tag="safe_rest_duration"
            )
            logger.info(
                "精力不足 %.2f，进入安全区随机休息 %.0fs（3~10 分钟区间，无怪、已站稳、未离地）",
                state.energy,
                rest_duration,
            )
            state.short_rest_until = 0.0
            state.clear_rest_destination()
            rest_place = (
                (node.node_id, snapshot.world_x, snapshot.world_y)
                if node is not None
                else None
            )
            state.enter_rest(rest_place, now, target_sec=rest_duration)
            return
        # 当前位置不安全/未站稳：前往已知安全区再休息，而不是原地干等或一直低效刷怪
        state.set_mode(FatigueMode.ACTIVE)
        spot: tuple[str, float, float] | None = None
        if ctx.memory is not None:
            spot = ctx.memory.pick_safe_rest_spot(
                snapshot.world_x, snapshot.world_y, ctx.topology, now=now
            )
        if spot is None:
            state.clear_rest_destination()
            return
        if (
            node is not None
            and spot[0] == node.node_id
            and abs(spot[1] - snapshot.world_x) <= 20.0
        ):
            # 已经站在选中安全点但环境不安全（来怪/未站稳），避免原地反复锁定
            state.clear_rest_destination()
            return
        if state.rest_destination != spot:
            logger.info(
                "精力低且当前位置不安全：前往安全区 %s (x=%.1f, y=%.1f) 休息",
                spot[0],
                spot[1],
                spot[2],
            )
        state.rest_destination = spot

    def _is_rope_safe_point(self, snapshot: WorldSnapshot) -> bool:
        """挂绳安全点：角色静止挂在绳上，不依赖地面平台节点。"""
        if bool(snapshot.debug_meta.get("airborne")):
            return False
        if not bool(snapshot.debug_meta.get("on_rope")):
            return False
        if abs(snapshot.vx) > SETTLE_SPEED or abs(snapshot.vy) > SETTLE_SPEED:
            return False
        return True

    def _should_settle_for_rest(
        self,
        snapshot: WorldSnapshot,
        node: PlatformNode | None,
        monsters: list[tuple[float, float]],
        cfg: BotConfig,
    ) -> bool:
        """低精力时是否应先松手站稳：脚下是安全地面、附近无怪，只是速度还没降下来。"""
        state = self._state
        if state.energy > cfg.fatigue.rest_energy_threshold:
            return False
        if abs(snapshot.vx) <= SETTLE_SPEED:
            return False
        if bool(snapshot.debug_meta.get("on_rope")) or bool(
            snapshot.debug_meta.get("airborne")
        ):
            return False
        if node is None or node.y_distance(snapshot.world_y) > SAME_FLOOR_TOLERANCE:
            return False
        for monster_x, monster_y in monsters:
            if (
                abs(monster_x - snapshot.world_x) + abs(monster_y - snapshot.world_y)
                <= REST_CLEAR_RADIUS
            ):
                return False
        return True

    def _rest_gate_ok(
        self,
        snapshot: WorldSnapshot,
        monsters: list[tuple[float, float]],
        node: PlatformNode | None,
    ) -> bool:
        """就地安全门控：优先地面平台安全区；没有安全区时挂绳可作为备选安全点。"""
        if self._is_rope_safe_point(snapshot):
            return True
        if abs(snapshot.vx) > SETTLE_SPEED:
            return False
        if not self._is_grounded(snapshot, node):
            return False
        for monster_x, monster_y in monsters:
            if (
                abs(monster_x - snapshot.world_x) + abs(monster_y - snapshot.world_y)
                <= REST_CLEAR_RADIUS
            ):
                return False
        return True

    def _short_rest_gap_ok(
        self,
        snapshot: WorldSnapshot,
        monsters: list[tuple[float, float]],
        node: PlatformNode | None,
    ) -> bool:
        """怪物刷新间隙判定：挂绳可直接作为安全点；地面则要求站稳且附近无怪。"""
        if self._is_rope_safe_point(snapshot):
            return True
        if bool(snapshot.debug_meta.get("on_rope")) or bool(snapshot.debug_meta.get("airborne")):
            return False
        if abs(snapshot.vy) > SETTLE_SPEED:
            return False
        if node is None or node.y_distance(snapshot.world_y) > SAME_FLOOR_TOLERANCE:
            return False
        for monster_x, monster_y in monsters:
            if (
                abs(monster_x - snapshot.world_x) + abs(monster_y - snapshot.world_y)
                <= REST_CLEAR_RADIUS
            ):
                return False
        return True

    def _schedule_next_short_rest(self, now: float, cfg: BotConfig) -> None:
        low, high = sorted(
            (
                max(0.0, float(cfg.fatigue.short_rest_interval_sec[0])),
                max(0.0, float(cfg.fatigue.short_rest_interval_sec[1])),
            )
        )
        wait = self._rest_random.uniform(low, high, stream="rest", tag="short_rest_interval")
        self._state.next_short_rest_at = float(now) + max(0.0, wait)

    def _maybe_short_rest(
        self,
        snapshot: WorldSnapshot,
        monsters: list[tuple[float, float]],
        node: PlatformNode | None,
        cfg: BotConfig,
        now: float,
    ) -> ActionIntent | None:
        """怪物刷新间隙随机插 1~10 秒短休息；不扣精力，不打断原子边动作。"""
        state = self._state
        fatigue = cfg.fatigue
        if state.short_rest_until > 0.0:
            if float(now) < state.short_rest_until:
                if self._short_rest_gap_ok(snapshot, monsters, node):
                    return ActionIntent(
                        P4_COMBAT,
                        "hold",
                        None,
                        None,
                        None if node is None else node.node_id,
                        False,
                        False,
                        (),
                        "短暂休息中：怪物刷新间隙",
                        debug_meta={"short_rest": True},
                    )
                state.short_rest_until = 0.0
                logger.info("怪物刷新间隙短暂休息被打断：环境不再安全")
                self._schedule_next_short_rest(now, cfg)
                return None
            state.short_rest_until = 0.0
            state.short_rest_completions += 1
            logger.info("怪物刷新间隙短暂休息结束，继续行动")
            self._schedule_next_short_rest(now, cfg)
            return None
        if state.next_short_rest_at is None:
            self._schedule_next_short_rest(now, cfg)
            return None
        if float(now) < state.next_short_rest_at:
            return None
        if self._tour_active_action is not None:
            return None
        if not self._short_rest_gap_ok(snapshot, monsters, node):
            return None
        low, high = sorted(
            (max(0.0, float(fatigue.short_rest_sec[0])), max(0.0, float(fatigue.short_rest_sec[1])))
        )
        duration = self._rest_random.uniform(low, high, stream="rest", tag="short_rest_duration")
        duration = max(0.0, float(duration))
        state.short_rest_until = float(now) + duration
        state.next_short_rest_at = None
        logger.info("怪物刷新间隙短暂休息 %.1fs", duration)
        return ActionIntent(
            P4_COMBAT,
            "hold",
            None,
            None,
            None if node is None else node.node_id,
            False,
            False,
            (),
            f"短暂休息中：怪物刷新间隙（{duration:.1f}s）",
            debug_meta={"short_rest": True},
        )

    def _rest_exit_reason(
        self,
        snapshot: WorldSnapshot,
        monsters: list[tuple[float, float]],
        node: PlatformNode | None,
        cfg: BotConfig,
        *,
        emergency: bool,
        damaged: bool,
        hp_known: bool,
    ) -> str | None:
        """四类退出：急停 / 低血 / 来怪（含受击）/ 离地。"""
        if emergency:
            return "emergency_stop"
        if hp_known and snapshot.hp_ratio < cfg.safety.potion_hp_threshold:
            return "low_hp"
        if damaged:
            return "monster"
        if self._is_rope_safe_point(snapshot):
            # 挂绳作为安全点：地面怪物不强制打断，受击/低血/急停仍会立即退出
            return None
        for monster_x, monster_y in monsters:
            if (
                abs(monster_x - snapshot.world_x) + abs(monster_y - snapshot.world_y)
                <= REST_ALERT_RADIUS
            ):
                return "monster"
        if not self._is_grounded(snapshot, node):
            return "airborne"
        return None

    def _is_grounded(self, snapshot: WorldSnapshot, node: PlatformNode | None) -> bool:
        """落地判定：在绳上/空中/脚点不在平台上都视为离地。"""
        if bool(snapshot.debug_meta.get("on_rope")):
            return False
        if bool(snapshot.debug_meta.get("airborne")):
            return False
        if abs(snapshot.vy) > SETTLE_SPEED:
            return False
        if node is None:
            return False
        return node.y_distance(snapshot.world_y) <= SAME_FLOOR_TOLERANCE

    def _leave_rest(self, reason: str, cfg: BotConfig, now: float) -> None:
        """离开就地休息：急停不补回（当帧起能量冻结）；其余按比例补回并进入清怪冷却。"""
        state = self._state
        if reason == "emergency_stop":
            # 不在这里锁存 freeze：decide() 已对本帧传 frozen=True，
            # 急停条件消失后精力会自动恢复结算，避免永久冻结。
            state.exit_rest()
            state.last_rest_exit_reason = reason
            logger.warning("急停打断就地休息：能量冻结，等待解除")
            return
        energy = state.interrupt_rest(now, cfg.fatigue, reason)
        low, high = cfg.fatigue.rest_interrupt_cooldown
        cooldown = self._random.uniform(low, high, stream="rest", tag="interrupt_cooldown")
        state.set_rest_cooldown(now + cooldown)
        logger.info(
            "就地休息被打断（%s）：按已休息时长补回精力至 %.2f，清怪冷却 %.1fs",
            reason,
            energy,
            cooldown,
        )

    def _wake_jitter(self, fatigue: FatigueTuning) -> float:
        """自然睡醒的随机抖动；下限恒为 0，因此回血值永远 >= recover 阈值。"""
        ceiling = float(fatigue.rest_wake_jitter)
        if ceiling <= 0.0:
            return 0.0
        return self._random.uniform(0.0, ceiling, stream="rest", tag="wake_jitter")

    def _advance_combo(self, skills: JobSkillProfile, cast_skill_id: str, now: float) -> None:
        state = self._state
        for rule in skills.combos:
            if rule.trigger_skill_id == cast_skill_id:
                if rule.kind is ComboKind.SEQUENCE:
                    state.open_combo_sequence(rule.rule_id, now, rule.window_sec)
                elif state.add_combo_stack(rule.rule_id, now, rule.required_stacks):
                    state.set_combo_unlock(rule.rule_id, now, rule.window_sec)
                    logger.info("组合技 %s 层数已满，解锁 %s", rule.rule_id, rule.followup_skill_id)
            if rule.followup_skill_id == cast_skill_id and rule.kind is ComboKind.SEQUENCE:
                # SEQUENCE 是一次性接招；STACK_UNLOCK 在窗口到期前允许连续释放 B
                state.close_combo_windows(rule.rule_id)

    def _collect_side(self, ctx: ArbiterContext, now: float) -> list[str]:
        feed = ctx.skills.pet_feed
        if feed is None or not feed.enabled:
            return []
        if self._state.pet_feed_due(now, feed.interval_sec, feed.jitter_sec):
            self._state.mark_pet_fed(now)
            return ["pet_feed"]
        return []

    def _reachable_hits(
        self,
        skills: JobSkillProfile,
        snapshot: WorldSnapshot,
        monsters: list[tuple[float, float]],
    ) -> int:
        """当前站位、两个朝向、所有攻击技能合计能打到多少只怪（用于判断是否需要挪位）。"""
        total = 0
        for facing in (1, -1):
            for skill in skills.attacks:
                total += skills.count_hits(
                    skill, snapshot.world_x, snapshot.world_y, facing, monsters
                )
        return total

    def _choose_facing(
        self,
        monsters: list[tuple[float, float]],
        snapshot: WorldSnapshot,
        skills: JobSkillProfile,
        cfg: BotConfig,
    ) -> int:
        state = self._state
        if state.last_target is not None and monsters:
            target_x, target_y = state.last_target
            for monster_x, monster_y in monsters:
                if (
                    abs(monster_x - target_x) <= STICKY_BAND
                    and abs(monster_y - target_y) <= STICKY_BAND
                    and abs(target_x - snapshot.world_x) > 1e-6
                ):
                    return 1 if target_x > snapshot.world_x else -1

        scores: dict[int, float] = {}
        for facing in (1, -1):
            total = 0.0
            for skill in skills.attacks:
                total += skill.damage_weight * skills.count_hits(
                    skill, snapshot.world_x, snapshot.world_y, facing, monsters
                )
            if facing == state.last_facing:
                total += cfg.humanize.direction_inertia
            scores[facing] = total
        if scores[1] == scores[-1]:
            return state.last_facing
        return 1 if scores[1] > scores[-1] else -1

    def _track_target(
        self,
        monsters: list[tuple[float, float]],
        snapshot: WorldSnapshot,
        facing: int,
    ) -> None:
        best: tuple[float, float] | None = None
        best_distance: float | None = None
        for monster_x, monster_y in monsters:
            forward = (monster_x - snapshot.world_x) * facing
            if forward < 0:
                continue
            distance = forward + abs(monster_y - snapshot.world_y)
            if best_distance is None or distance < best_distance:
                best = (monster_x, monster_y)
                best_distance = distance
        if best is not None:
            self._state.last_target = best

    def _is_safe(
        self,
        snapshot: WorldSnapshot,
        monsters: list[tuple[float, float]],
        radius: float,
    ) -> bool:
        for monster_x, monster_y in monsters:
            if (
                abs(monster_x - snapshot.world_x) + abs(monster_y - snapshot.world_y)
                <= radius
            ):
                return False
        return True

    # ---------------- 坐标换算 ----------------

    def _world_point(
        self, box: DetectionBox, snapshot: WorldSnapshot, ctx: ArbiterContext
    ) -> tuple[float, float] | None:
        anchor = snapshot.player_box
        if anchor is None:
            return None
        anchor_x = (anchor.x1 + anchor.x2) / 2.0
        anchor_y = (anchor.y1 + anchor.y2) / 2.0
        box_x = (box.x1 + box.x2) / 2.0
        box_y = (box.y1 + box.y2) / 2.0
        return (
            snapshot.world_x + (box_x - anchor_x) * ctx.pixel_scale_x,
            snapshot.world_y + (box_y - anchor_y) * ctx.pixel_scale_y,
        )

    def _monsters_world(
        self, snapshot: WorldSnapshot, ctx: ArbiterContext
    ) -> list[tuple[float, float]]:
        if snapshot.player_box is None and snapshot.targets:
            logger.warning("缺少 player_box 锚点，无法把检测框换算到世界坐标")
            return []
        points: list[tuple[float, float]] = []
        for box in snapshot.targets:
            if box.label not in MONSTER_LABELS:
                continue
            point = self._world_point(box, snapshot, ctx)
            if point is not None:
                points.append(point)
        return points

    def _other_players_world(
        self, snapshot: WorldSnapshot, ctx: ArbiterContext
    ) -> list[tuple[float, float]]:
        if snapshot.player_box is None:
            return []
        points: list[tuple[float, float]] = []
        for box in snapshot.targets:
            if box.label not in OTHER_PLAYER_LABELS:
                continue
            point = self._world_point(box, snapshot, ctx)
            if point is not None:
                points.append(point)
        return points

    @staticmethod
    def _attach_side(intent: ActionIntent, side: list[str]) -> ActionIntent:
        if not side:
            return intent
        return replace(intent, side_actions=tuple(intent.side_actions) + tuple(side))


_ACTIVITY_BY_INTENT = {
    "attack": "attack",
    "dash": "attack",
    "navigate": "move",
    "unstuck": "move",
    "rest": "rest",
}
