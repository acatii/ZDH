"""M4 拟人化与就地休息：随机源、休息闭环、微停顿、疲劳系数、预演与执行隔离。"""

from __future__ import annotations

import inspect
import json
import logging
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from arbiter.arbiter import Arbiter, ArbiterContext
from arbiter.humanize import FACTOR_MAX, FACTOR_MIN, fatigue_factors
from arbiter.state import ArbiterState, FatigueMode
from config.bot_config import BotConfig
from config.skill_profile import AttackKind, AttackSkillSpec, JobSkillProfile
from core.contracts import ActionIntent, DetectionBox, WorldSnapshot
from core.random_source import RandomSource
from executor import executor as executor_module
from executor.executor import Executor
from runtime.blackbox import BlackboxRecorder
from spatial.memory import MapExperienceMemory
from spatial.topology import MapTopology

MAP_ID = "henesys"
ROOT = Path(__file__).resolve().parents[1]

TOPO_DATA = {
    "map_id": MAP_ID,
    "nodes": [
        {"node_id": "p_left", "x_min": 0, "x_max": 200, "y": 0},
        {"node_id": "p_right", "x_min": 440, "x_max": 600, "y": 0},
    ],
    "edges": [
        {
            "edge_id": "e_walk",
            "from_node": "p_left",
            "to_node": "p_right",
            "action": "walk",
            "trigger_x_min": 180,
            "trigger_x_max": 190,
            "target_x": 460,
        }
    ],
}


def _topology() -> MapTopology:
    return MapTopology.from_dict(TOPO_DATA)


def _skills() -> JobSkillProfile:
    return JobSkillProfile(
        attacks=(
            AttackSkillSpec(
                skill_id="a_front",
                key="a",
                kind=AttackKind.FRONT_AOE,
                range_front=110.0,
                range_back=0.0,
                range_up=60.0,
                range_down=60.0,
                damage_weight=1.0,
                cooldown_sec=0.4,
                cast_lock_sec=0.1,
            ),
            AttackSkillSpec(
                skill_id="a_single",
                key="d",
                kind=AttackKind.FRONT_SINGLE,
                range_front=160.0,
                range_back=0.0,
                range_up=80.0,
                range_down=80.0,
                damage_weight=2.0,
                cooldown_sec=0.6,
                cast_lock_sec=0.2,
            ),
        )
    )


def _snapshot(
    monsters: tuple[tuple[float, float], ...] = (),
    world: tuple[float, float] = (50.0, 0.0),
    hp: float = 1.0,
    mp: float = 1.0,
    vx: float = 0.0,
    vy: float = 0.0,
    map_id: str = MAP_ID,
    stale: bool = False,
    lie: bool = False,
    **meta: object,
) -> WorldSnapshot:
    player = DetectionBox("player", 100, 100, 120, 140, 0.9, "test")
    targets: list[DetectionBox] = [player]
    for dx, dy in monsters:
        cx, cy = 110.0 + dx, 120.0 - dy
        targets.append(DetectionBox("monster", cx - 8, cy - 10, cx + 8, cy + 10, 0.8, "test"))
    return WorldSnapshot(
        frame_seq=0,
        captured_at=0.0,
        map_id=map_id,
        world_x=world[0],
        world_y=world[1],
        vx=vx,
        vy=vy,
        loc_source="test",
        is_blind=False,
        blind_duration=0.0,
        hp_ratio=hp,
        mp_ratio=mp,
        targets=tuple(targets),
        player_box=player,
        lie_detect_triggered=lie,
        frame_stale=stale,
        debug_meta=dict(meta),
    )


def _context(
    config: BotConfig | None = None,
    memory: MapExperienceMemory | None = None,
) -> ArbiterContext:
    skills = _skills()
    return ArbiterContext(
        topology=_topology(),
        skills=skills,
        config=config if config is not None else BotConfig.standard(MAP_ID, skills),
        memory=memory,
    )


def _rest_config(**overrides) -> BotConfig:
    base = {
        "fatigue.energy_drain_per_sec": 0.0,
        "humanize.idle_pause_probability": 0.0,
        "humanize.nudge_pulse_ms": 0,
    }
    base.update(overrides)
    return BotConfig.advanced(MAP_ID, _skills(), overrides=base)


def _enter_rest(arbiter: Arbiter, ctx: ArbiterContext, now: float = 0.0) -> ActionIntent:
    intent = arbiter.decide(_snapshot(), now=now, context=ctx)
    assert arbiter.state.mode is FatigueMode.RESTING, intent.reason
    assert intent.intent_type == "rest"
    return intent


# ---------------- 就地休息 ----------------

def test_energy_efficiency_and_mistake_risk_change_continuously():
    full = fatigue_factors(1.0)
    half = fatigue_factors(0.5)
    empty = fatigue_factors(0.0)

    assert full.efficiency == pytest.approx(1.0)
    assert full.mistake_risk == pytest.approx(0.0)
    assert empty.efficiency == pytest.approx(0.55)
    assert empty.mistake_risk == pytest.approx(1.0)
    assert empty.efficiency < half.efficiency < full.efficiency
    assert 0.0 < half.mistake_risk < 1.0


def test_rest_is_in_place_without_safe_spot_walk():
    memory = MapExperienceMemory()
    for index in range(4):
        memory.observe("p_right", 520.0, [], now=float(index))
    arbiter = Arbiter(initial_energy=0.1)
    intent = _enter_rest(arbiter, _context(memory=memory))

    assert intent.target_x is None and intent.target_y is None
    assert intent.target_id == "p_left"
    assert "就地休息" in intent.reason


def test_rest_gate_blocks_when_monster_speed_or_ground_is_unsafe():
    ctx = _context(_rest_config())
    moving = Arbiter(initial_energy=0.1).decide(_snapshot(vx=50.0), now=0.0, context=ctx)
    airborne = Arbiter(initial_energy=0.1).decide(
        _snapshot(airborne=True), now=0.0, context=ctx
    )
    monster = Arbiter(initial_energy=0.1).decide(
        _snapshot(monsters=((40.0, 0.0),)), now=0.0, context=ctx
    )
    # 挂绳可算安全点：即使地面平台不安全也允许休息
    on_rope = Arbiter(initial_energy=0.1).decide(
        _snapshot(on_rope=True), now=0.0, context=ctx
    )

    for intent in (moving, airborne):
        assert intent.intent_type != "rest"
    assert monster.intent_type == "attack"
    assert on_rope.intent_type == "rest"


def test_rest_exits_on_low_hp_and_drinks():
    arbiter = Arbiter(initial_energy=0.1)
    ctx = _context(_rest_config())
    _enter_rest(arbiter, ctx)

    intent = arbiter.decide(_snapshot(hp=0.3), now=1.0, context=ctx)

    assert arbiter.state.mode is not FatigueMode.RESTING
    assert arbiter.state.last_rest_exit_reason == "low_hp"
    assert intent.intent_type == "potion"
    assert arbiter.state.rest_cooldown_active(1.0)


def test_rest_exits_on_monster_arrival():
    arbiter = Arbiter(initial_energy=0.1)
    ctx = _context(_rest_config())
    _enter_rest(arbiter, ctx)

    intent = arbiter.decide(_snapshot(monsters=((60.0, 0.0),)), now=1.0, context=ctx)

    assert arbiter.state.mode is not FatigueMode.RESTING
    assert arbiter.state.last_rest_exit_reason == "monster"
    assert intent.intent_type == "attack"
    assert arbiter.state.rest_interrupts == 1


def test_rest_exits_when_airborne():
    arbiter = Arbiter(initial_energy=0.1)
    ctx = _context(_rest_config())
    _enter_rest(arbiter, ctx)

    arbiter.decide(_snapshot(vy=90.0), now=1.0, context=ctx)

    assert arbiter.state.mode is not FatigueMode.RESTING
    assert arbiter.state.last_rest_exit_reason == "airborne"
    assert arbiter.state.rest_interrupts == 1


def test_rest_exit_on_emergency_freezes_energy_without_heal():
    arbiter = Arbiter(initial_energy=0.1)
    ctx = _context(_rest_config())
    _enter_rest(arbiter, ctx)
    energy_before = arbiter.state.energy

    intent = arbiter.decide(_snapshot(map_id="kerning"), now=1.0, context=ctx)

    assert intent.intent_type == "emergency_stop"
    assert arbiter.state.mode is not FatigueMode.RESTING
    assert arbiter.state.last_rest_exit_reason == "emergency_stop"
    assert arbiter.state.energy == pytest.approx(energy_before), "急停帧必须冻结能量"
    assert arbiter.state.rest_interrupts == 0
    assert arbiter.state.rest_cooldown_active(1.0) is False


def test_interrupted_rest_heals_by_elapsed_ratio_and_caps_below_recover_threshold():
    ctx = _context(_rest_config())
    config = ctx.config

    short = Arbiter(initial_energy=0.1)
    short.decide(_snapshot(), now=0.0, context=ctx)
    short.decide(_snapshot(monsters=((60.0, 0.0),)), now=3.0, context=ctx)
    partial = short.state.energy

    long = Arbiter(initial_energy=0.1)
    long.decide(_snapshot(), now=0.0, context=ctx)
    long.decide(_snapshot(monsters=((60.0, 0.0),)), now=7.0, context=ctx)
    longer = long.state.energy

    assert 0.1 < partial < longer
    assert longer <= config.fatigue.rest_recover_cap + 1e-9
    assert config.fatigue.rest_recover_cap < config.fatigue.recover_energy_threshold

    # 直接验证封顶：即便内部精力更高，打断补回也不得越过 0.85
    probe = ArbiterState(0.95)
    probe.enter_rest(None, now=0.0)
    healed = probe.interrupt_rest(config.fatigue.min_rest_sec * 2, config.fatigue, "monster")
    assert healed == pytest.approx(config.fatigue.rest_recover_cap)


def test_rest_reentry_cooldown_is_45_to_60_seconds_and_blocks_rest():
    arbiter = Arbiter(initial_energy=0.1)
    ctx = _context(_rest_config())
    _enter_rest(arbiter, ctx)

    arbiter.decide(_snapshot(monsters=((60.0, 0.0),)), now=1.0, context=ctx)
    remaining = arbiter.state.rest_cooldown_remaining(1.0)

    assert 45.0 <= remaining <= 60.0
    # 冷却期内即使无怪、精力不足也不能再睡
    again = arbiter.decide(_snapshot(), now=2.0, context=ctx)
    assert arbiter.state.mode is FatigueMode.PATROL
    assert again.intent_type != "rest"
    # 冷却结束后允许重新就地休息
    arbiter.state.energy = 0.1
    arbiter.state.reset_stuck()
    later = arbiter.decide(_snapshot(), now=1.0 + remaining + 1.0, context=ctx)
    assert arbiter.state.mode is FatigueMode.RESTING
    assert later.intent_type == "rest"


def test_natural_wake_energy_floor_is_recover_threshold():
    config = _rest_config(
        **{
            "fatigue.rest_wake_jitter": 0.08,
            "fatigue.min_rest_sec": 1.0,
            "fatigue.max_rest_sec": 1.0,
            "fatigue.energy_gain_per_sec": 12.0,
        }
    )
    fatigue = config.fatigue

    # 随机抖动只会在阈值之上加，绝不会让"睡醒"低于 recover 阈值
    state = ArbiterState(0.2)
    assert state.wake_from_rest(fatigue, 0.0) == pytest.approx(
        fatigue.recover_energy_threshold
    )
    for index in range(20):
        probe = ArbiterState(0.2)
        energy = probe.wake_from_rest(fatigue, 0.08 * index / 19.0)
        assert fatigue.recover_energy_threshold <= energy <= 1.0

    # 闭环：自然睡醒后下一帧不得再次进入 RESTING（不会"刚睡醒又要睡"）
    arbiter = Arbiter(initial_energy=0.2)
    ctx = _context(config)
    _enter_rest(arbiter, ctx)
    for moment in (0.5, 1.0, 1.05):
        intent = arbiter.decide(_snapshot(), now=moment, context=ctx)
    assert arbiter.state.mode is not FatigueMode.RESTING
    assert arbiter.state.energy >= fatigue.recover_energy_threshold
    assert intent.intent_type != "rest"


def test_default_energy_cycle_with_safe_rest_is_one_to_two_hours():
    config = BotConfig.standard(MAP_ID, _skills())
    fatigue = config.fatigue
    active = (1.0 - fatigue.rest_energy_threshold) / fatigue.energy_drain_per_sec
    assert 3600.0 <= active + fatigue.min_rest_sec <= 7200.0
    assert 3600.0 <= active + fatigue.max_rest_sec <= 7200.0
    # 安全区休息为 3~10 分钟、间隙短休息不超过 10 秒
    assert (fatigue.min_rest_sec, fatigue.max_rest_sec) == (180.0, 600.0)
    assert 0.0 < fatigue.short_rest_sec[0] <= fatigue.short_rest_sec[1] <= 10.0


def test_safe_rest_random_duration_is_between_3_and_10_minutes():
    ctx = _context(_rest_config())
    arbiter = Arbiter(initial_energy=0.1)
    intent = arbiter.decide(_snapshot(), now=0.0, context=ctx)
    assert intent.intent_type == "rest"
    target = arbiter.state.rest_target_sec
    assert target is not None and 180.0 <= target <= 600.0

    still = arbiter.decide(_snapshot(), now=target - 1.0, context=ctx)
    assert still.intent_type == "rest"
    awake = arbiter.decide(_snapshot(), now=target + 0.1, context=ctx)
    assert awake.intent_type != "rest"
    assert arbiter.state.mode is FatigueMode.FOCUSED
    assert arbiter.state.energy >= ctx.config.fatigue.recover_energy_threshold


def test_short_rest_in_monster_gap_lasts_within_10s_without_energy_drain():
    cfg = _rest_config(
        **{
            "fatigue.energy_drain_per_sec": 1.0,
            "fatigue.short_rest_sec": (1.0, 3.0),
            "fatigue.short_rest_interval_sec": (0.0, 0.0),
        }
    )
    ctx = _context(cfg)
    arbiter = Arbiter(initial_energy=1.0)
    arbiter.decide(_snapshot(), now=0.0, context=ctx)
    started = arbiter.decide(_snapshot(), now=0.1, context=ctx)
    assert started.intent_type == "hold"
    assert started.debug_meta.get("short_rest") is True
    until = arbiter.state.short_rest_until
    assert 0.1 + 1.0 <= until <= 0.1 + 3.0
    energy_before = arbiter.state.energy

    during = arbiter.decide(_snapshot(), now=0.5, context=ctx)
    assert during.intent_type == "hold"
    assert arbiter.state.energy == pytest.approx(energy_before), "短休息不消耗也不回复精力"

    # 怪物进入判定半径：短休息立即被打断
    interrupted = arbiter.decide(_snapshot(monsters=((40.0, 0.0),)), now=0.6, context=ctx)
    assert interrupted.intent_type != "hold"
    assert arbiter.state.short_rest_until == 0.0


def test_rope_is_safe_point_for_short_rest_even_with_ground_monster():
    cfg = _rest_config(
        **{
            "fatigue.short_rest_sec": (1.0, 2.0),
            "fatigue.short_rest_interval_sec": (0.0, 0.0),
        }
    )
    ctx = _context(cfg)
    arbiter = Arbiter(initial_energy=0.8)
    rope_with_monster = _snapshot(on_rope=True, monsters=((40.0, 0.0),))
    arbiter.decide(rope_with_monster, now=0.0, context=ctx)
    started = arbiter.decide(rope_with_monster, now=0.1, context=ctx)
    assert started.intent_type == "hold"
    assert started.debug_meta.get("short_rest") is True
    assert 0.1 + 1.0 <= arbiter.state.short_rest_until <= 0.1 + 2.0


def test_safe_rest_uses_rope_as_backup_when_ground_safe_zone_unavailable():
    ctx = _context(_rest_config())
    arbiter = Arbiter(initial_energy=0.1)
    rope_with_monster = _snapshot(on_rope=True, monsters=((40.0, 0.0),))
    started = arbiter.decide(rope_with_monster, now=0.0, context=ctx)
    assert started.intent_type == "rest"
    assert arbiter.state.mode is FatigueMode.RESTING

    # 挂在绳上时地面怪物不强制打断，继续安全区休息
    still = arbiter.decide(rope_with_monster, now=1.0, context=ctx)
    assert still.intent_type == "rest"
    assert arbiter.state.mode is FatigueMode.RESTING

    # 受击掉血仍必须立即退出
    damaged = arbiter.decide(
        _snapshot(on_rope=True, monsters=((40.0, 0.0),), hp=0.9), now=1.2, context=ctx
    )
    assert damaged.intent_type != "rest"
    assert arbiter.state.mode is not FatigueMode.RESTING


def test_energy_frozen_then_resumed_counts_only_new_time():
    arbiter = Arbiter(initial_energy=0.8)
    ctx = _context(_rest_config(**{"fatigue.energy_drain_per_sec": 1.0}))
    arbiter.decide(_snapshot(monsters=((50.0, 0.0),)), now=0.0, context=ctx)

    arbiter.freeze_energy(0.0)
    arbiter.decide(_snapshot(monsters=((50.0, 0.0),)), now=5.0, context=ctx)
    assert arbiter.state.energy == pytest.approx(0.8)

    arbiter.resume_energy(5.0)
    arbiter.decide(_snapshot(monsters=((50.0, 0.0),)), now=6.0, context=ctx)
    # dt 上限 0.5s，故最多扣 1.0×0.5
    assert 0.25 < arbiter.state.energy < 0.35


# ---------------- RandomSource ----------------

def test_random_source_same_seed_replays_identically():
    def sequence(seed: int) -> list[float]:
        source = RandomSource(seed=seed)
        values: list[float] = []
        for tick in range(1, 6):
            source.set_tick(tick)
            values.append(source.draw("humanize", "pause"))
            values.append(source.uniform(0.2, 0.6, "humanize", "dur"))
            values.append(float(source.randint(0, 100, "humanize", "n")))
        return values

    assert sequence(7) == sequence(7)
    assert sequence(7) != sequence(8)


def test_random_source_records_five_tuple_and_value_is_keyed_by_identity():
    source = RandomSource(seed=11)
    source.set_tick(3)
    first = source.draw("rest", "cooldown")
    second = source.draw("rest", "cooldown")
    third = source.uniform(45.0, 60.0, "rest", "cooldown")

    records = source.recent()
    assert len(records) == 3
    assert (records[0].seed, records[0].stream, records[0].tag, records[0].tick, records[0].index) == (
        11,
        "rest",
        "cooldown",
        3,
        0,
    )
    assert (records[1].index, records[2].index) == (1, 2)
    assert first == records[0].value
    assert second == records[1].value
    assert 45.0 <= third < 60.0
    assert "11:rest:cooldown:3:0=" in records[0].to_token()

    drained = source.drain()
    assert len(drained) == 3
    assert source.recent() == ()


def test_arbiter_same_seed_produces_identical_intents():
    def run(seed: int) -> list[tuple[str, str, float]]:
        arbiter = Arbiter(random_source=RandomSource(seed=seed))
        cfg = _rest_config(**{"humanize.idle_pause_probability": 0.5})
        ctx = _context(cfg)
        trace = []
        for tick in range(1, 40):
            intent = arbiter.decide(_snapshot(), now=tick * 0.2, context=ctx)
            trace.append((intent.intent_type, intent.reason, arbiter.state.energy))
        return trace

    assert run(3) == run(3)


# ---------------- 微停顿 ----------------

def test_idle_pause_probe_is_throttled_to_10hz():
    arbiter = Arbiter(random_source=RandomSource(seed=1))
    # 概率极低：探针只抽样不触发停顿，便于统计抽样次数
    ctx = _context(_rest_config(**{"humanize.idle_pause_probability": 0.02}))
    arbiter.decide(_snapshot(monsters=((50.0, 0.0),)), now=0.0, context=ctx)
    draws_before = arbiter.random_source.total_draws
    assert draws_before == 1

    for moment in (0.02, 0.04, 0.06, 0.08):
        arbiter.decide(_snapshot(monsters=((50.0, 0.0),)), now=moment, context=ctx)
    assert arbiter.random_source.total_draws == draws_before, "10Hz 内不得重复抽样"

    arbiter.decide(_snapshot(monsters=((50.0, 0.0),)), now=0.12, context=ctx)
    assert arbiter.random_source.total_draws == draws_before + 1


def test_idle_pause_records_energy_gap_and_never_gains_energy():
    arbiter = Arbiter(random_source=RandomSource(seed=7))
    cfg = _rest_config(
        **{
            "humanize.idle_pause_probability": 0.5,
            "humanize.idle_pause_duration": (0.2, 0.2),
            "fatigue.energy_drain_per_sec": 1.5,
        }
    )
    ctx = _context(cfg)
    # 先打一帧（用不走神配置），让停顿前的活动类型是 attack（才会补算战斗消耗）
    warm_ctx = _context(
        _rest_config(
            **{
                "humanize.idle_pause_probability": 0.0,
                "fatigue.energy_drain_per_sec": 1.5,
            }
        )
    )
    arbiter.decide(_snapshot(monsters=((50.0, 0.0),)), now=-0.2, context=warm_ctx)
    start = arbiter.decide(_snapshot(monsters=((50.0, 0.0),)), now=0.0, context=ctx)
    assert start.intent_type == "hold"
    energy_at_pause = arbiter.state.energy

    during = arbiter.decide(_snapshot(monsters=((50.0, 0.0),)), now=0.1, context=ctx)
    assert during.intent_type == "hold"
    assert arbiter.state.energy == pytest.approx(energy_at_pause), "发呆不得补算恢复"

    after = arbiter.decide(_snapshot(monsters=((50.0, 0.0),)), now=0.5, context=ctx)
    assert after.intent_type != "hold"
    gap = after.debug_meta.get("energy_gap")
    assert gap is not None and gap > 0.0
    assert arbiter.state.energy == pytest.approx(energy_at_pause - gap)
    assert arbiter.state.energy_gap_total == pytest.approx(gap)


# ---------------- 疲劳系数 ----------------

def test_fatigue_factor_is_monotonic_never_faster_when_tired():
    energies = [index / 20.0 for index in range(21)]
    factors = [fatigue_factors(energy) for energy in energies]
    for previous, current in zip(factors, factors[1:]):
        assert current.k_prob <= previous.k_prob + 1e-12
        assert current.k_dur <= previous.k_dur + 1e-12
    assert all(FACTOR_MIN <= item.k_prob <= FACTOR_MAX for item in factors)
    tired = fatigue_factors(0.05)
    fresh = fatigue_factors(1.0)
    assert tired.k_prob > fresh.k_prob and tired.k_dur > fresh.k_dur


def test_fatigue_factor_only_scales_idle_probability_and_duration():
    ctx_fresh = _context(_rest_config(**{"humanize.idle_pause_probability": 0.4}))
    ctx_tired = _context(
        _rest_config(
            **{
                "humanize.idle_pause_probability": 0.4,
                "humanize.idle_pause_duration": (0.2, 0.2),
            }
        )
    )

    fresh = Arbiter(initial_energy=1.0, random_source=RandomSource(seed=1))
    tired = Arbiter(initial_energy=0.3, random_source=RandomSource(seed=1))
    fresh_intent = fresh.decide(_snapshot(monsters=((50.0, 0.0),)), now=0.0, context=ctx_fresh)
    tired_intent = tired.decide(_snapshot(monsters=((50.0, 0.0),)), now=0.0, context=ctx_tired)

    assert fresh_intent.intent_type == "hold"
    assert tired_intent.intent_type == "hold"
    fresh_factor = fresh_intent.debug_meta["humanize_factor"]
    tired_factor = tired_intent.debug_meta["humanize_factor"]
    assert tired_factor["k_dur"] > fresh_factor["k_dur"]
    assert tired_intent.debug_meta["idle_pause_sec"] > fresh_intent.debug_meta["idle_pause_sec"]


def test_safety_actions_are_immune_to_humanize_factor():
    ctx = _context(_rest_config())
    emergency = Arbiter(initial_energy=1.0).decide(
        _snapshot(map_id="kerning"), now=0.0, context=ctx
    )
    yield_intent = Arbiter(initial_energy=0.0).decide(
        _snapshot(monsters=((50.0, 0.0),), lie=True), now=0.0, context=ctx
    )
    potion = Arbiter(initial_energy=0.0).decide(_snapshot(hp=0.3), now=0.0, context=ctx)

    for intent in (emergency, yield_intent, potion):
        assert "humanize_factor" not in intent.debug_meta
        assert "nudge_pulse_ms" not in intent.debug_meta
    assert emergency.intent_type == "emergency_stop"
    assert yield_intent.intent_type == "yield"
    assert potion.intent_type == "potion"


def test_executor_never_reads_arbiter_state_and_applies_factor_from_meta():
    source = inspect.getsource(executor_module)
    assert "from arbiter" not in source and "import arbiter" not in source
    assert "Arbiter" not in source, "Executor 不得依赖 Arbiter 类型"
    executor = Executor(_skills(), BotConfig.standard(MAP_ID, _skills()))
    assert not any("arbiter" in name.lower() for name in vars(executor))

    snapshot = _snapshot()
    base = ActionIntent(
        5,
        "idle",
        None,
        None,
        None,
        False,
        False,
        (),
        "P5 微调",
        debug_meta={"nudge_key": "left", "nudge_pulse_ms": 60, "humanize_k_dur": 1.0},
    )
    tired = replace(base, debug_meta={**base.debug_meta, "humanize_k_dur": 1.5})

    first = executor.step(base, snapshot, now=0.0)
    second = executor.step(tired, snapshot, now=0.1)

    assert first.pulses[0] == ("left", 60)
    assert second.pulses[0] == ("left", 90)
    assert first.desired_holds == second.desired_holds == frozenset()


def test_p5_nudge_is_emitted_and_scaled_by_fatigue():
    cfg = _rest_config(
        **{"humanize.idle_pause_probability": 0.0, "humanize.nudge_pulse_ms": 60}
    )
    arbiter = Arbiter(initial_energy=0.4)
    ctx = _context(cfg)
    intent = None
    for moment in (0.0, 9.0):
        intent = arbiter.decide(_snapshot(world=(9999.0, 9999.0)), now=moment, context=ctx)

    assert intent is not None
    assert intent.intent_type == "idle"
    assert intent.debug_meta["nudge_key"] in ("left", "right")
    assert intent.debug_meta["nudge_pulse_ms"] == cfg.humanize.nudge_pulse_ms
    assert intent.debug_meta["humanize_k_dur"] > 1.0


def test_blackbox_records_energy_gap_and_random_draws():
    recorder = BlackboxRecorder()
    intent = ActionIntent(
        4,
        "hold",
        None,
        None,
        None,
        False,
        False,
        (),
        "走神",
        debug_meta={"energy_gap": 0.12, "random_draws": ["1:humanize:x:2:0=0.5"]},
    )
    recorder.record(_snapshot(), intent, executor_command())

    record = recorder.snapshot_records()[-1]
    assert record.energy_gap == pytest.approx(0.12)
    assert record.random_draws == ("1:humanize:x:2:0=0.5",)


def executor_command():
    from core.contracts import InputCommand

    return InputCommand(frozenset(), (), False, 0.0)


# ---------------- 预演脚本 ----------------

def test_rehearsal_script_smoke(tmp_path):
    sys.path.insert(0, str(ROOT))
    try:
        from tools import rehearse_humanize
    finally:
        sys.path.pop(0)

    result = rehearse_humanize.run_rehearsal(
        hours=0.02,
        seed=20240101,
        out_dir=tmp_path,
        map_path=ROOT / "maps" / "default_map.json",
        skills_path=ROOT / "config" / "skills" / "warrior.json",
        log_level=logging.WARNING,
    )

    required = {
        "fps",
        "step_ms_p95",
        "rest_ratio",
        "rest_interrupts",
        "false_estop",
        "log_bytes",
        "blackbox_bytes",
        "mode",
    }
    assert required <= set(result)
    assert result["mode"] == "offline-simulated"
    assert result["steps"] > 0
    assert 0.0 <= float(result["rest_ratio"]) <= 1.0
    assert (tmp_path / "summary.json").exists()
    payload = json.loads((tmp_path / "summary.json").read_text(encoding="utf-8"))
    assert payload["seed"] == 20240101
