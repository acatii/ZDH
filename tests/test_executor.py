"""executor：非阻塞执行层验证——急停清态、惯性刹车、瞬移隔离、长按换气、边动作与旁路脉冲。"""

from __future__ import annotations

import random

from config.bot_config import BotConfig
from config.skill_profile import (
    AttackKind,
    AttackSkillSpec,
    DashKind,
    DashSkillSpec,
    JobSkillProfile,
    PetFeedSpec,
)
from core.contracts import ActionIntent, WorldSnapshot
from executor.executor import Executor

MAP_ID = "henesys"


def _skills() -> JobSkillProfile:
    return JobSkillProfile(
        attacks=(
            AttackSkillSpec(
                skill_id="a_hold",
                key="a",
                kind=AttackKind.FRONT_AOE,
                range_front=140.0,
                range_back=0.0,
                range_up=60.0,
                range_down=60.0,
                damage_weight=1.2,
                cooldown_sec=0.9,
                cast_lock_sec=0.2,
                can_hold=True,
            ),
            AttackSkillSpec(
                skill_id="a_pulse",
                key="s",
                kind=AttackKind.FRONT_SINGLE,
                range_front=160.0,
                range_back=0.0,
                range_up=60.0,
                range_down=60.0,
                damage_weight=2.4,
                cooldown_sec=0.6,
                cast_lock_sec=0.0,
                can_hold=False,
            ),
        ),
        dashes=(
            DashSkillSpec(
                skill_id="d_target",
                key="w",
                kind=DashKind.TARGET_BLINK,
                dash_distance=40.0,
                min_trigger_dist=20.0,
                max_trigger_dist=90.0,
                damage_weight=1.5,
                cooldown_sec=6.0,
            ),
        ),
        pet_feed=PetFeedSpec(key="f1", interval_sec=10.0, jitter_sec=0.0),
    )


def _executor(rng: random.Random | None = None) -> Executor:
    skills = _skills()
    return Executor(
        skills,
        BotConfig.standard(MAP_ID, skills),
        rng=rng if rng is not None else random.Random(7),
    )


def _snapshot(world: tuple[float, float] = (100.0, 0.0), vx: float = 0.0, vy: float = 0.0):
    return WorldSnapshot(
        frame_seq=0,
        captured_at=0.0,
        map_id=MAP_ID,
        world_x=world[0],
        world_y=world[1],
        vx=vx,
        vy=vy,
        loc_source="test",
        is_blind=False,
        blind_duration=0.0,
        hp_ratio=1.0,
        mp_ratio=1.0,
        targets=(),
        player_box=None,
        lie_detect_triggered=False,
        frame_stale=False,
    )


def _intent(
    intent_type: str = "navigate",
    target_x: float | None = None,
    target_y: float | None = None,
    target_id: str | None = None,
    side: tuple[str, ...] = (),
    debug: dict | None = None,
    force: bool = False,
) -> ActionIntent:
    return ActionIntent(
        priority=4,
        intent_type=intent_type,
        target_x=target_x,
        target_y=target_y,
        target_id=target_id,
        allow_preempt=True,
        force_preempt=force,
        side_actions=side,
        reason="",
        debug_meta={} if debug is None else debug,
    )


# ---------------- 急停与让权 ----------------

def test_emergency_stop_releases_all_and_clears_state():
    executor = _executor()
    moving = executor.step(_intent(target_x=300.0), _snapshot(), now=0.0)
    assert moving.desired_holds == frozenset({"right"})

    executor.step(_intent("dash", target_id="d_target", debug={"facing": 1}), _snapshot(), now=0.1)
    stopped = executor.step(_intent("emergency_stop"), _snapshot(), now=0.2)

    assert stopped.release_all is True
    assert stopped.desired_holds == frozenset()
    assert stopped.pulses == ()

    resumed = executor.step(_intent(target_x=300.0), _snapshot(), now=0.21)
    assert resumed.desired_holds == frozenset({"right"})


def test_yield_and_force_preempt_also_release_all():
    executor = _executor()

    yielded = executor.step(_intent("yield"), _snapshot(), now=0.0)
    forced = executor.step(_intent(target_x=300.0, force=True), _snapshot(), now=0.1)

    assert yielded.release_all is True
    assert forced.release_all is True


# ---------------- 惯性刹车 ----------------

def test_high_speed_brakes_earlier_than_standstill():
    executor = _executor()
    target = _intent(target_x=130.0)  # 前方 30

    still = executor.step(target, _snapshot(vx=0.0), now=0.0)
    fast = executor.step(target, _snapshot(vx=200.0), now=0.0)

    assert still.desired_holds == frozenset({"right"})
    assert fast.desired_holds == frozenset()


def test_left_right_are_never_held_together():
    executor = _executor()
    targets = [300.0, 20.0, 260.0, 40.0, 320.0, 30.0]

    for index, target_x in enumerate(targets):
        command = executor.step(_intent(target_x=target_x), _snapshot(), now=index * 0.1)
        assert not ("left" in command.desired_holds and "right" in command.desired_holds)


# ---------------- 瞬移隔离屏障 ----------------

def test_dash_isolates_stale_frame_reverse_steering():
    executor = _executor()

    dash = executor.step(_intent("dash", target_id="d_target", debug={"facing": 1}), _snapshot(), now=0.0)
    assert any(key == "w" for key, _ms in dash.pulses)

    stale = executor.step(_intent(target_x=-50.0), _snapshot(world=(100.0, 0.0)), now=0.1)
    assert stale.desired_holds == frozenset()

    resumed = executor.step(_intent(target_x=-50.0), _snapshot(world=(100.0, 0.0)), now=0.5)
    assert resumed.desired_holds == frozenset({"left"})


# ---------------- 长按攻击与换气 ----------------

def test_hold_attack_enters_holds_then_breathes():
    executor = _executor()
    attack = _intent("attack", target_id="a_hold", debug={"facing": 1, "can_hold": True, "cast_lock_sec": 0.2})

    frames = []
    for step in range(61):
        command = executor.step(attack, _snapshot(), now=step * 0.1)
        frames.append(command)

    assert frames[0].desired_holds == frozenset({"a"})
    assert sum(1 for frame in frames if "a" in frame.desired_holds) > 30
    assert any(frame.desired_holds == frozenset() and not frame.release_all for frame in frames)


def test_non_hold_attack_emits_single_pulse():
    executor = _executor()
    command = executor.step(
        _intent("attack", target_id="a_pulse", debug={"facing": 1, "can_hold": False}),
        _snapshot(),
        now=0.0,
    )

    assert command.desired_holds == frozenset()
    assert any(key == "s" for key, _ms in command.pulses)


# ---------------- 非阻塞边动作 ----------------

def test_drop_down_runs_down_then_jump_then_release():
    executor = _executor()
    intent = _intent(target_x=150.0, debug={"edge_action": "drop_down"})

    pressing = executor.step(intent, _snapshot(), now=0.0)
    jumping = executor.step(intent, _snapshot(), now=0.15)
    released = executor.step(intent, _snapshot(), now=0.30)

    assert pressing.desired_holds == frozenset({"down"})
    assert not any(key == "jump" for key, _ms in pressing.pulses)
    assert jumping.desired_holds == frozenset({"down"})
    assert any(key == "jump" for key, _ms in jumping.pulses)
    assert released.desired_holds == frozenset()


def test_climb_up_retries_sideways_when_y_does_not_rise():
    executor = _executor()
    intent = _intent(target_x=100.0, debug={"edge_action": "climb_up"})

    arrived = executor.step(intent, _snapshot(), now=0.0)
    after_guard = executor.step(intent, _snapshot(), now=0.2)
    stalled = executor.step(intent, _snapshot(), now=1.1)
    stalled_again = executor.step(intent, _snapshot(), now=2.0)
    exhausted = executor.step(intent, _snapshot(), now=2.9)

    assert arrived.desired_holds == frozenset()
    assert after_guard.desired_holds == frozenset({"up"})
    assert stalled.desired_holds == frozenset({"up"})
    assert any(key in ("left", "right") for key, _ms in stalled.pulses)
    assert any(key in ("left", "right") for key, _ms in stalled_again.pulses)
    assert "F007_CLIMB_RETRY_EXHAUSTED" in executor.pop_fail_codes()


def test_post_cast_conflict_emits_stable_fail_code():
    executor = _executor()
    holding = _intent(
        "attack", target_id="a_hold", debug={"facing": 1, "can_hold": True, "cast_lock_sec": 0.2}
    )
    executor.step(holding, _snapshot(), now=0.0)
    assert executor.pop_fail_codes() == ()

    blocked = executor.step(
        _intent("attack", target_id="a_pulse", debug={"facing": 1, "can_hold": False}),
        _snapshot(),
        now=0.1,
    )

    assert blocked.desired_holds == frozenset()
    assert blocked.pulses == ()
    assert "F008_POST_CAST_CONFLICT" in executor.pop_fail_codes()


# ---------------- 旁路脉冲 ----------------

def test_side_actions_emit_pulses_without_breaking_movement():
    executor = _executor()
    command = executor.step(
        _intent(target_x=300.0, side=("pet_feed", "1")), _snapshot(), now=0.0
    )

    assert command.desired_holds == frozenset({"right"})
    keys = [key for key, _ms in command.pulses]
    assert keys == ["f1", "1"]
    for _key, duration_ms in command.pulses:
        assert 45 <= duration_ms <= 85
    assert command.release_all is False


def test_unknown_skill_id_produces_no_attack_output():
    executor = _executor()
    command = executor.step(
        _intent("attack", target_id="not_exist", debug={"facing": 1}), _snapshot(), now=0.0
    )

    assert command.desired_holds == frozenset()
    assert command.pulses == ()


# ---------------- 喝药不抢占原子动作 ----------------

def _potion(side: tuple[str, ...] = ("1",)) -> ActionIntent:
    return _intent("potion", side=side, force=False)


def test_potion_waits_during_climb_and_fires_after_leaving_rope():
    executor = _executor()
    climb = _intent(target_x=100.0, debug={"edge_action": "climb_up"})
    executor.step(climb, _snapshot(), now=0.0)
    climbing = executor.step(climb, _snapshot(), now=0.2)
    assert climbing.desired_holds == frozenset({"up"})

    deferred = executor.step(_potion(), _snapshot(), now=0.3)

    assert deferred.release_all is False, "爬绳中喝药不得全释放"
    assert deferred.desired_holds == frozenset({"up"}), "爬绳持键必须保持"
    assert not any(key == "1" for key, _ms in deferred.pulses), "爬绳中不得提前喝药"
    assert executor._edge_action == "climb_up", "不得 reset 掉爬绳状态"

    executor.step(_intent(target_x=100.0), _snapshot(world=(100.0, 60.0)), now=0.4)
    landed = executor.step(_intent(target_x=100.0), _snapshot(world=(100.0, 60.0)), now=0.5)

    assert any(key == "1" for key, _ms in landed.pulses), "出绳后必须补喝药"
    assert landed.release_all is False


def test_potion_waits_while_airborne_and_fires_after_landing():
    executor = _executor()
    drop = _intent(target_x=150.0, debug={"edge_action": "drop_down"})
    executor.step(drop, _snapshot(), now=0.0)
    executor.step(drop, _snapshot(), now=0.15)
    executor.step(drop, _snapshot(), now=0.30)  # 释放 down 并进入滞空隔离窗

    deferred = executor.step(_potion(), _snapshot(), now=0.40)
    assert deferred.release_all is False, "滞空中喝药不得全释放"
    assert not any(key == "1" for key, _ms in deferred.pulses)

    landed = executor.step(_potion(), _snapshot(), now=0.56)
    assert any(key == "1" for key, _ms in landed.pulses), "落地后必须补喝药"
    assert landed.release_all is False


def test_potion_waits_during_post_cast_and_fires_after_recovery():
    executor = _executor()
    attack = _intent(
        "attack", target_id="a_hold", debug={"facing": 1, "can_hold": True, "cast_lock_sec": 0.2}
    )
    first = executor.step(attack, _snapshot(), now=0.0)
    assert first.desired_holds == frozenset({"a"})

    deferred = executor.step(_potion(), _snapshot(), now=0.1)
    assert deferred.release_all is False, "后摇中喝药不得全释放"
    assert not any(key == "1" for key, _ms in deferred.pulses)

    recovered = executor.step(_potion(), _snapshot(), now=0.25)
    assert any(key == "1" for key, _ms in recovered.pulses), "后摇结束必须补喝药"
    assert recovered.release_all is False


def test_jump_up_steers_then_jumps_and_clears_after_landing_higher():
    executor = _executor()
    intent = _intent(target_x=200.0, debug={"edge_action": "jump_up", "edge_target_x": 200.0})

    steering = executor.step(intent, _snapshot(world=(100.0, 100.0)), now=0.0)
    assert steering.desired_holds == frozenset({"right"})
    assert not any(key == "jump" for key, _ms in steering.pulses)

    settled = executor.step(intent, _snapshot(world=(200.0, 100.0)), now=0.20)
    assert settled.desired_holds == frozenset()
    assert not any(key == "jump" for key, _ms in settled.pulses)

    jumping = executor.step(intent, _snapshot(world=(200.0, 100.0)), now=0.35)
    assert any(key == "jump" for key, _ms in jumping.pulses)
    assert executor._edge_action == "jump_up"

    rising = executor.step(intent, _snapshot(world=(200.0, 80.0), vy=-50.0), now=0.50)
    assert not any(key == "jump" for key, _ms in rising.pulses)
    assert executor._edge_action == "jump_up", "还在空中时不得提前清掉跳跃状态"

    landed = executor.step(intent, _snapshot(world=(200.0, 60.0), vy=0.0), now=0.75)
    assert not any(key == "jump" for key, _ms in landed.pulses)
    assert executor._edge_action is None


def test_jump_step_holds_direction_while_jumping_over_step():
    executor = _executor()
    intent = _intent(
        target_x=300.0,
        debug={"edge_action": "jump_step", "jump_dir": "right"},
    )

    jumping = executor.step(intent, _snapshot(world=(100.0, 0.0)), now=0.0)
    assert jumping.desired_holds == frozenset({"right"})
    assert any(key == "jump" for key, _ms in jumping.pulses)

    airborne = executor.step(intent, _snapshot(world=(130.0, 0.0)), now=0.20)
    assert airborne.desired_holds == frozenset({"right"})
    assert not any(key == "jump" for key, _ms in airborne.pulses), "同一跳不得重复触发"

    finished = executor.step(intent, _snapshot(world=(160.0, 0.0)), now=0.50)
    assert finished.desired_holds == frozenset()
    assert executor._edge_action is None


def test_hold_keeps_drop_down_sequence_running():
    executor = _executor()
    drop = _intent(target_x=150.0, debug={"edge_action": "drop_down"})
    executor.step(drop, _snapshot(), now=0.0)

    hold = ActionIntent(0, "hold", None, None, None, False, False, (), "巡游下落中")
    pressing = executor.step(hold, _snapshot(), now=0.05)
    assert pressing.desired_holds == frozenset({"down"}), "hold 不得掐断已起手的下跳"

    jumping = executor.step(hold, _snapshot(), now=0.15)
    assert any(key == "jump" for key, _ms in jumping.pulses)
    assert executor._edge_action == "drop_down"

    finished = executor.step(hold, _snapshot(), now=0.30)
    assert finished.desired_holds == frozenset()
    assert executor._edge_action is None


def test_emergency_still_preempts_pending_potion_and_atomic_action():
    executor = _executor()
    climb = _intent(target_x=100.0, debug={"edge_action": "climb_up"})
    executor.step(climb, _snapshot(), now=0.0)
    executor.step(climb, _snapshot(), now=0.2)
    executor.step(_potion(), _snapshot(), now=0.3)

    stopped = executor.step(_intent("emergency_stop"), _snapshot(), now=0.31)

    assert stopped.release_all is True, "P0 急停必须立即抢占"
    assert executor._edge_action is None
    resumed = executor.step(_intent(target_x=100.0), _snapshot(), now=0.32)
    assert not any(key == "1" for key, _ms in resumed.pulses), "急停后不得补喝挂起的药"
